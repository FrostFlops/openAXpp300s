"""Patch the AX PP300S firmware V1.4.4 so that serial status queries no longer wear out its settings EEPROM.

Background (docs/PROTOCOL.md, "EEPROM writes"): firmware V1.4.4 sets its "parameter changed" flag (0x20000216) for
EVERY valid serial frame, status queries included, and its main loop then rewrites the front-panel field under the
cursor in the external 24C02 EEPROM -- no compare, no wear levelling. A host polling at 10 Hz writes the same cell ten
times a second (measured on the I2C bus: one status query = two writes, VSET hi/lo at 0x04/0x05).

This script applies three small in-place patches to YOUR OWN copy of the vendor hex. Nothing else moves: two 6-byte
instruction sequences become a branch (4 bytes) plus a NOP, and the new code lives in unused flash at 0x08015800, the
first free 2 KB page after the image (so it fits any part of the family).

  A  0x0800090C  the UART parser: do not set the "changed" flag for a status query (ID 0xFF). Queries then cause no
                 EEPROM save and no screen redraw. Every other frame behaves exactly as before.
  B  0x08000384  the EEPROM byte-write routine: read the byte first and skip the write (and its 10 ms wait) when it
                 already holds the value; otherwise write it as before, read it back and write again (up to three
                 writes in all) until it reads back right. A read of 0xFF is taken as "unknown" (an EEPROM busy with a
                 write cycle reads 0xFF), so 0xFF data is always written, but its read-back cannot tell a busy part
                 from success; addresses of 0x100 and above (reached only by an out-of-range Chinese-screen list
                 index) keep the original write. This covers every caller: serial setting frames, the knob,
                 the menus. Because status queries no longer rewrite the cursor field every time (which used to
                 repair a save lost when the firmware cut its 10 ms write wait short), the read-back makes up for it.
  C  0x08003F00  the version text in the settings menu: "(V1.4.4)" -> "(1.4.4E)" (same length), so the screen shows
                 that the patched firmware is running. Skip it with --no-marker.

Safety checks before anything is written: the input must be exactly the vendor V1.4.4 image (SHA-256 of the flash
contents), the original bytes at every patch site must match, no branch anywhere in the image may target the middle
of a replaced sequence, and the new code area must be blank and unreferenced. The output is a new hex file holding
one contiguous block (the image, 0xFF up to the new code, the new code), so no loader can drop the new code as a
separate block; the input is never modified. Flash it with the vendor procedure (FlyMcu, the white-screen boot mode); to undo, flash the original
hex the same way. The calibration lives in the external EEPROM and is not touched by flashing.

Usage:
    python firmware/pp300s_eepromfix.py "PP300S固件 V1.4.4.hex" [-o out.hex] [--no-marker]
"""
from __future__ import annotations

import argparse
import hashlib
import os
import struct
import sys

FLASH = 0x08000000
IMAGE_SHA256 = '2e68bb250d2c139297835c68bd79fe71b0738856b234bd97505c10cb39951cd1'   # flash contents of V1.4.4
IMAGE_LEN = 87052
PATCH_BASE = 0x08015800                     # first free 2 KB flash page after the image (ends at 0x0801540C)

# firmware addresses used by the patches (V1.4.4)
SITE_A = 0x0800090C                         # movs r0,#1; ldr r1,=0x20000216; strb r0,[r1]
SITE_A_ORIG = bytes.fromhex('0120d8490870')
RESUME_A = 0x08000912                       # ldr r0,=0x2000C8FE (frame buffer); dispatch on the ID
FRAME_BUF = 0x2000C8FE                      # [0] = frame ID
CHANGED_FLAG = 0x20000216
SITE_B = 0x08000384                         # eeprom_write(addr, data): push {r4,r5,r6,lr}; mov r4,r0; mov r6,r1
SITE_B_ORIG = bytes.fromhex('70b504460e46')
RESUME_B = 0x0800038A                       # bl i2c_start -- the rest of the original write
EEPROM_READ = 0x080002D8                    # eeprom_read(addr) -> byte in r0
SITE_C = 0x08003F00
SITE_C_ORIG = b'(V1.4.4)'
SITE_C_NEW = b'(1.4.4E)'


# ------------------------------------------------------------------------------------------------ Thumb encoder
def _h(v):
    return struct.pack('<H', v)


def b_w(src, dst):
    """B.W (T4) at src to dst."""
    off = dst - (src + 4)
    assert off % 2 == 0 and -(1 << 24) <= off < (1 << 24)
    s = 1 if off < 0 else 0
    off &= (1 << 25) - 1
    i1, i2 = (off >> 23) & 1, (off >> 22) & 1
    imm10, imm11 = (off >> 12) & 0x3FF, (off >> 1) & 0x7FF
    j1, j2 = (1 - i1) ^ s, (1 - i2) ^ s
    return _h(0xF000 | (s << 10) | imm10) + _h(0x9000 | (j1 << 13) | (j2 << 11) | imm11)


def bl(src, dst):
    """BL (T1) at src to dst."""
    raw = bytearray(b_w(src, dst))
    raw[3] |= 0x40                          # 0x9000 -> 0xD000 (BL)
    return bytes(raw)


def ldr_lit(src, rt, lit_addr):
    """LDR rt, [pc, #imm] (T1), lit_addr word aligned and after src."""
    base = (src + 4) & ~3
    imm = lit_addr - base
    assert lit_addr % 4 == 0 and 0 <= imm <= 1020 and imm % 4 == 0
    return _h(0x4800 | (rt << 8) | (imm >> 2))


def b_cond(src, cond, dst):
    """B<cond> (T1), cond 0 = EQ, 1 = NE."""
    off = dst - (src + 4)
    assert off % 2 == 0 and -256 <= off <= 254
    return _h(0xD000 | (cond << 8) | ((off >> 1) & 0xFF))


NOP = _h(0xBF00)
EQ, NE, HI = 0, 1, 8


class Asm:
    def __init__(self, base):
        self.base = base
        self.code = bytearray()
        self.fix = []                       # (offset, kind, args) resolved in finish()
        self.labels = {}

    @property
    def pc(self):
        return self.base + len(self.code)

    def emit(self, b):
        self.code += b

    def label(self, name):
        self.labels[name] = self.pc

    def later(self, kind, size, *args):
        self.fix.append((len(self.code), kind, args))
        self.code += b'\x00' * size

    def align4(self):
        if len(self.code) % 4:
            self.emit(NOP)

    def finish(self):
        for off, kind, args in self.fix:
            src = self.base + off
            if kind == 'ldr':
                enc = ldr_lit(src, args[0], self.labels[args[1]])
            elif kind == 'bcond':
                enc = b_cond(src, args[0], self.labels[args[1]])
            elif kind == 'bl':
                enc = bl(src, self.labels[args[0]])
            else:
                raise ValueError(kind)
            self.code[off:off + len(enc)] = enc
        return bytes(self.code)


def build_trampolines():
    """-> (code bytes at PATCH_BASE, entry A, entry B)."""
    a = Asm(PATCH_BASE)
    # ---- A: parser, after checksum and tail passed. Original: flag = 1 for every frame. New: not for ID 0xFF.
    entry_a = a.pc
    a.later('ldr', 2, 0, 'lit_buf')          # ldr  r0, =FRAME_BUF
    a.emit(_h(0x7800))                       # ldrb r0, [r0]          ; frame ID
    a.later('ldr', 2, 1, 'lit_flag')         # ldr  r1, =CHANGED_FLAG ; r1 as the original leaves it
    a.emit(_h(0x28FF))                       # cmp  r0, #0xFF
    a.later('bcond', 2, EQ, 'a_skip')        # beq  a_skip            ; status query: no flag
    a.emit(_h(0x2001))                       # movs r0, #1
    a.emit(_h(0x7008))                       # strb r0, [r1]
    a.label('a_skip')
    a.emit(b_w(a.pc, RESUME_A))              # b.w  RESUME_A          ; r0 is reloaded there
    a.align4()
    a.label('lit_buf')
    a.emit(struct.pack('<I', FRAME_BUF))
    a.label('lit_flag')
    a.emit(struct.pack('<I', CHANGED_FLAG))
    # ---- B: eeprom_write(addr r0, data r1): compare first, verify after.
    entry_b = a.pc
    a.emit(_h(0xB570))                       # push {r4, r5, r6, lr}  ; same frame as the original
    a.emit(_h(0x4604))                       # mov  r4, r0            ; addr
    a.emit(_h(0x460E))                       # mov  r6, r1            ; data
    a.emit(_h(0x2CFF))                       # cmp  r4, #0xFF
    a.later('bcond', 2, HI, 'b_plain')       # bhi  b_plain           ; addr >= 0x100: original write only
    a.emit(bl(a.pc, EEPROM_READ))            # bl   eeprom_read       ; r0 = byte at addr
    a.emit(_h(0xB2C0))                       # uxtb r0, r0
    a.emit(_h(0xB2F1))                       # uxtb r1, r6
    a.emit(_h(0x28FF))                       # cmp  r0, #0xFF         ; 0xFF: erased, or busy: write anyway
    a.later('bcond', 2, EQ, 'b_write')       # beq  b_write
    a.emit(_h(0x4288))                       # cmp  r0, r1
    a.later('bcond', 2, NE, 'b_write')       # bne  b_write
    a.emit(_h(0xBD70))                       # pop  {r4, r5, r6, pc}  ; same value: no write, no 10 ms wait
    a.label('b_write')
    a.emit(_h(0x2503))                       # movs r5, #3            ; at most three writes
    a.label('b_again')
    a.later('bl', 4, 'b_body')               # bl   b_body            ; the original write (with its 10 ms wait)
    a.emit(_h(0x4620))                       # mov  r0, r4
    a.emit(bl(a.pc, EEPROM_READ))            # bl   eeprom_read       ; read it back
    a.emit(_h(0xB2C0))                       # uxtb r0, r0
    a.emit(_h(0xB2F1))                       # uxtb r1, r6
    a.emit(_h(0x4288))                       # cmp  r0, r1
    a.later('bcond', 2, EQ, 'b_done')        # beq  b_done
    a.emit(_h(0x3D01))                       # subs r5, #1
    a.later('bcond', 2, NE, 'b_again')       # bne  b_again
    a.label('b_done')
    a.emit(_h(0xBD70))                       # pop  {r4, r5, r6, pc}
    a.label('b_body')                        # a call frame for the original body, which ends in pop {r4,r5,r6,pc}
    a.emit(_h(0xB570))                       # push {r4, r5, r6, lr}  ; lr = back into b_again
    a.label('b_plain')                       # (b_plain enters here with the outer frame already pushed)
    a.emit(_h(0x4620))                       # mov  r0, r4
    a.emit(_h(0x4631))                       # mov  r1, r6
    a.emit(b_w(a.pc, RESUME_B))              # b.w  RESUME_B          ; the original write, then its pop
    return a.finish(), entry_a, entry_b


# ------------------------------------------------------------------------------------------------ hex I/O
def read_hex(path):
    segs, base, start = {}, 0, None
    with open(path) as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            if not line.startswith(':'):
                raise SystemExit('%s line %d: not an Intel hex record' % (path, n))
            b = bytes.fromhex(line[1:])
            if sum(b) & 0xFF:
                raise SystemExit('%s line %d: bad record checksum' % (path, n))
            cnt, addr, typ, data = b[0], (b[1] << 8) | b[2], b[3], b[4:4 + b[0]]
            if len(data) != cnt:
                raise SystemExit('%s line %d: bad record length' % (path, n))
            if typ == 0:
                segs[base + addr] = data
            elif typ == 4:
                base = ((data[0] << 8) | data[1]) << 16
            elif typ == 2:
                base = ((data[0] << 8) | data[1]) << 4
            elif typ == 5:
                start = struct.unpack('>I', data)[0]
            elif typ == 1:
                break
    return segs, start


def to_image(segs, lo, hi):
    img = bytearray(b'\xff' * (hi - lo))
    for a, d in segs.items():
        if lo <= a and a + len(d) <= hi:
            img[a - lo:a - lo + len(d)] = d
        elif a < hi and a + len(d) > lo:
            raise SystemExit('hex data at 0x%08X crosses the image bounds' % a)
    return img


def write_hex(path, blocks, start):
    """blocks: list of (address, bytes)."""
    out = []

    def rec(typ, addr, data):
        b = bytes([len(data), (addr >> 8) & 0xFF, addr & 0xFF, typ]) + data
        out.append(':' + (b + bytes([(-sum(b)) & 0xFF])).hex().upper())
    for addr0, data in blocks:
        upper = None
        for k in range(0, len(data), 16):
            a = addr0 + k
            if a >> 16 != upper:
                upper = a >> 16
                rec(4, 0, struct.pack('>H', upper))
            rec(0, a & 0xFFFF, data[k:k + 16])
    if start is not None:
        rec(5, 0, struct.pack('>I', start))
    rec(1, 0, b'')
    with open(path, 'w', newline='\r\n') as f:
        f.write('\n'.join(out) + '\n')


# ------------------------------------------------------------------------------------------------ checks
def branch_targets(img):
    """Targets of every B/BL/B<cond>/CBZ/CBNZ decodable at any halfword of the image (conservative superset)."""
    t = set()
    n = len(img)
    for k in range(0, n - 1, 2):
        h1 = struct.unpack_from('<H', img, k)[0]
        pc = FLASH + k + 4
        if (h1 & 0xF000) == 0xD000 and (h1 & 0x0F00) < 0x0E00:                      # B<cond> T1
            off = (h1 & 0xFF) << 1
            t.add(pc + (off - 0x200 if off & 0x100 else off))
        elif (h1 & 0xF800) == 0xE000:                                                # B T2
            off = (h1 & 0x7FF) << 1
            t.add(pc + (off - 0x1000 if off & 0x800 else off))
        elif (h1 & 0xF500) == 0xB100:                                                # CBZ/CBNZ
            t.add(pc + ((((h1 >> 9) & 1) << 6) | (((h1 >> 3) & 0x1F) << 1)))
        if k + 3 < n and (h1 & 0xF800) == 0xF000:
            h2 = struct.unpack_from('<H', img, k + 2)[0]
            if (h2 & 0xD000) in (0x9000, 0xD000):                                    # B.W T4 / BL
                s = (h1 >> 10) & 1
                j1, j2 = (h2 >> 13) & 1, (h2 >> 11) & 1
                i1, i2 = 1 - (j1 ^ s), 1 - (j2 ^ s)
                off = (s << 24) | (i1 << 23) | (i2 << 22) | ((h1 & 0x3FF) << 12) | ((h2 & 0x7FF) << 1)
                t.add(pc + (off - (1 << 25) if s else off))
            elif (h2 & 0xD000) == 0x8000 and (h1 & 0x0380) != 0x0380:                # B<cond>.W T3
                s = (h1 >> 10) & 1
                j1, j2 = (h2 >> 13) & 1, (h2 >> 11) & 1
                off = (s << 20) | (j2 << 19) | (j1 << 18) | ((h1 & 0x3F) << 12) | ((h2 & 0x7FF) << 1)
                t.add(pc + (off - (1 << 21) if s else off))
    return t


def tbb_targets(img):
    """Targets of the dispatcher's TBB tables (the only jump tables near the patch sites)."""
    out = set()
    for tbb_pc, entries in ((0x0800091E, 45), (0x080009A2, 6)):
        table = tbb_pc + 4
        for e in range(entries):
            out.add(table + 2 * img[table - FLASH + e])
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description='Patch AX PP300S firmware V1.4.4: no EEPROM write for status queries, '
                                 'compare before every EEPROM write.')
    ap.add_argument('hex', help='the vendor hex, "PP300S固件 V1.4.4.hex"')
    ap.add_argument('-o', '--out', help='output hex (default: <input>_eepromfix.hex next to the input)')
    ap.add_argument('--no-marker', action='store_true', help='keep the version text "(V1.4.4)" in the settings menu')
    a = ap.parse_args(argv)
    segs, start = read_hex(a.hex)
    lo = min(segs)
    hi = max(k + len(v) for k, v in segs.items())
    if lo != FLASH or hi - lo != IMAGE_LEN:
        raise SystemExit('not the V1.4.4 image: spans 0x%08X..0x%08X' % (lo, hi))
    img = to_image(segs, lo, hi)
    original = bytes(img)
    digest = hashlib.sha256(img).hexdigest()
    if digest != IMAGE_SHA256:
        raise SystemExit('not the vendor V1.4.4 image (SHA-256 %s); refusing to patch' % digest)
    for name, site, orig in (('A', SITE_A, SITE_A_ORIG), ('B', SITE_B, SITE_B_ORIG), ('C', SITE_C, SITE_C_ORIG)):
        have = bytes(img[site - FLASH:site - FLASH + len(orig)])
        if have != orig:
            raise SystemExit('patch site %s at 0x%08X holds %s, expected %s' % (name, site, have.hex(), orig.hex()))
    # no branch may land inside a replaced sequence (only its first byte may be a target)
    targets = branch_targets(img) | tbb_targets(img)
    for name, site in (('A', SITE_A), ('B', SITE_B)):
        inner = [x for x in targets if site < x < site + 6]
        if inner:
            raise SystemExit('a branch targets the inside of patch site %s: %s' % (name, [hex(x) for x in inner]))
    code, entry_a, entry_b = build_trampolines()
    if PATCH_BASE < hi:
        raise SystemExit('patch area overlaps the image')
    refs = [k for k in range(0, len(img) - 3, 2)
            if PATCH_BASE <= struct.unpack_from('<I', img, k)[0] < PATCH_BASE + len(code)]
    if refs:
        raise SystemExit('the image refers to the patch area at %s' % [hex(FLASH + k) for k in refs])
    # apply
    img[SITE_A - FLASH:SITE_A - FLASH + 6] = b_w(SITE_A, entry_a) + NOP
    img[SITE_B - FLASH:SITE_B - FLASH + 6] = b_w(SITE_B, entry_b) + NOP
    if not a.no_marker:
        img[SITE_C - FLASH:SITE_C - FLASH + len(SITE_C_NEW)] = SITE_C_NEW
    out = a.out or os.path.splitext(a.hex)[0] + '_eepromfix.hex'
    if os.path.abspath(out) == os.path.abspath(a.hex):
        raise SystemExit('refusing to overwrite the input')
    full = flat_image(img, code)
    write_hex(out, [(FLASH, full)], start)
    # read the result back and confirm it is exactly what was meant
    segs2, start2 = read_hex(out)
    assert min(segs2) == FLASH and max(k + len(v) for k, v in segs2.items()) == FLASH + len(full)
    assert to_image(segs2, FLASH, FLASH + len(full)) == full and start2 == start
    changed = [FLASH + k for k in range(len(img)) if img[k] != original[k]]
    print('patched: %s' % out)
    print('  A 0x%08X -> b.w 0x%08X (status query: no "changed" flag)' % (SITE_A, entry_a))
    print('  B 0x%08X -> b.w 0x%08X (EEPROM write: compare first, read back after)' % (SITE_B, entry_b))
    print('  C 0x%08X %s' % (SITE_C, 'version text "(1.4.4E)"' if not a.no_marker else 'unchanged (--no-marker)'))
    print('  %d bytes changed in the image, %d bytes of new code at 0x%08X' % (len(changed), len(code), PATCH_BASE))
    print('  one block 0x%08X..0x%08X (code length 0x%X), flash SHA-256 %s'
          % (FLASH, FLASH + len(full), len(full), hashlib.sha256(full).hexdigest()))
    return 0


def flat_image(img, code):
    """The flash contents the patched hex holds: the image, 0xFF up to PATCH_BASE, then the new code."""
    assert FLASH + len(img) <= PATCH_BASE
    return bytes(img) + b'\xff' * (PATCH_BASE - FLASH - len(img)) + bytes(code)


if __name__ == '__main__':
    sys.exit(main())
