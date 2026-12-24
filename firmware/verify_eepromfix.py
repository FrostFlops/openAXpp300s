"""Differential emulation of the AX PP300S firmware V1.4.4: the vendor image against the image made by
pp300s_eepromfix.py. Needs `pip install unicorn capstone`. Runs the real firmware code in Unicorn (Thumb, M-class):

1. the UART frame parser (0x08000878, called once per received byte) for every frame ID 0x00..0xFF with several
   data words, plus bad frames: every RAM change and every byte the firmware sends (ACK) must be identical, except
   that the patched image leaves the "changed" flag 0x20000216 alone for a status query (ID 0xFF);
2. a random stream of query and setting frames, with the main loop's "flag consumed" emulated between frames;
3. the EEPROM byte-write routine (0x08000384) with the I2C primitives and the 10 ms delay stubbed and logged, and a
   small EEPROM model behind them (a write stores its byte; it can be told to lose the next N writes, like a write
   NACKed while the chip is still busy): when the EEPROM already holds the byte (and it is not 0xFF) the patched
   routine must only read it -- no I2C write, no 10 ms delay; otherwise it must read, do exactly the original write,
   read it back, and write again (at most three writes in all) until the read-back matches; addresses of 0x100 and
   above must get exactly the original write; callee-saved registers and SP must come back unchanged in every case;
4. the core: Unicorn's M-class mode always emulates a Cortex-M33 (ARMv8-M Mainline), whatever CPU model is asked
   for, while the supply's MCU (GD32F303RET6) is a Cortex-M4 (ARMv7E-M). Every instruction the tests above executed,
   in both images, is decoded with Capstone and must not be one that exists only on ARMv8-M; then both cores run it
   alike. Floating-point instructions are counted (the firmware is expected to have none).

    python firmware/verify_eepromfix.py ORIGINAL.hex PATCHED.hex
"""
from __future__ import annotations

import os
import random
import sys

from unicorn import UC_ARCH_ARM, UC_HOOK_CODE, UC_MODE_MCLASS, UC_MODE_THUMB, Uc
from unicorn.arm_const import (UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R4,
                               UC_ARM_REG_R5, UC_ARM_REG_R6, UC_ARM_REG_R7, UC_ARM_REG_R8, UC_ARM_REG_R9,
                               UC_ARM_REG_R10, UC_ARM_REG_R11, UC_ARM_REG_SP)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pp300s_eepromfix as P  # noqa: E402

FLASH, FLASH_SIZE = 0x08000000, 0x80000
RAM, RAM_SIZE = 0x20000000, 0x10000
SP0 = 0x2000CF90
RET = 0x0807FF00                     # return trap (mapped, never executed)
PARSER = 0x08000878
RX_STATE = 0x20000204
UART_SEND = 0x0800E33C
I2C = {0x080006BC: 'start', 0x080006EC: 'stop', 0x080007AC: 'send', 0x08000804: 'wait_ack', 0x0800075C: 'read_byte'}
DELAY = 0x0800D36C
CALLEE = (UC_ARM_REG_R4, UC_ARM_REG_R5, UC_ARM_REG_R6, UC_ARM_REG_R7, UC_ARM_REG_R8, UC_ARM_REG_R9, UC_ARM_REG_R10,
          UC_ARM_REG_R11)


# instructions that exist on ARMv8-M (Cortex-M33, what Unicorn runs) but not on ARMv7-M (Cortex-M4): load-acquire /
# store-release, TrustZone, and the ARMv8.1-M low-overhead loops, branch future and conditional select
V8M_ONLY = {'lda', 'ldab', 'ldah', 'ldaex', 'ldaexb', 'ldaexh', 'stl', 'stlb', 'stlh', 'stlex', 'stlexb', 'stlexh',
            'sg', 'tt', 'ttt', 'tta', 'ttat', 'bxns', 'blxns', 'le', 'letp', 'wls', 'wlstp', 'dls', 'dlstp', 'bf', 'bfx',
            'bfl', 'bflx', 'bfcsel', 'csel', 'csinc', 'csinv', 'csneg', 'cset', 'csetm', 'cinc', 'cinv', 'cneg'}


def load(path):
    segs, start = P.read_hex(path)
    flash = bytearray(b'\xff' * FLASH_SIZE)
    for a, d in segs.items():
        flash[a - FLASH:a - FLASH + len(d)] = d
    return bytes(flash)


class Emu:
    def __init__(self, flash, stub_eeprom=False):
        self.uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
        self.uc.mem_map(FLASH, FLASH_SIZE)
        self.uc.mem_write(FLASH, flash)
        self.uc.mem_map(RAM, RAM_SIZE)
        self.uc.mem_map(0x40000000, 0x40000)          # peripherals (dummy)
        self.uc.mem_map(0x42000000, 0x2000000)        # bit-band alias (dummy)
        self.uc.mem_map(0xE0000000, 0x100000)         # system control space (dummy)
        self.log = []
        self.sent = []
        self.eeprom = {}
        self.lose = 0                                 # the next N writes are lost (chip busy)
        self._i2c = []                                # bytes sent since the last START
        self.stub_eeprom = stub_eeprom
        self.flash = flash
        self.executed = set()                         # (address, size) of every instruction run
        self.uc.hook_add(UC_HOOK_CODE, self._hook)

    def _ret(self, value=None):
        if value is not None:
            self.uc.reg_write(UC_ARM_REG_R0, value)
        self.uc.reg_write(UC_ARM_REG_PC, self.uc.reg_read(UC_ARM_REG_LR))

    def _hook(self, uc, addr, size, _):
        self.executed.add((addr, size))
        if addr == UART_SEND:
            self.sent.append(uc.reg_read(UC_ARM_REG_R0) & 0xFF)
            self._ret()
        elif self.stub_eeprom:
            if addr == 0x080002D8:
                a = uc.reg_read(UC_ARM_REG_R0)
                self.log.append(('eeprom_read', a))
                self._ret(self.eeprom.get(a, 0xFF))
            elif addr in I2C:
                name = I2C[addr]
                if name == 'start':
                    self._i2c = []
                elif name == 'send':
                    self._i2c.append(uc.reg_read(UC_ARM_REG_R0) & 0xFF)
                elif name == 'stop' and len(self._i2c) == 3 and not self._i2c[0] & 1:
                    dev, lo, data = self._i2c
                    if self.lose:
                        self.lose -= 1
                    else:
                        self.eeprom[((dev >> 1) & 7) << 8 | lo] = data
                self.log.append((name, uc.reg_read(UC_ARM_REG_R0) & 0xFF) if name == 'send' else (name,))
                self._ret(0)
            elif addr == DELAY:
                self.log.append(('delay_ms', uc.reg_read(UC_ARM_REG_R0)))
                self._ret()

    def call(self, fn, *args, sentinels=True):
        uc = self.uc
        for r, v in zip((UC_ARM_REG_R0, UC_ARM_REG_R1), args):
            uc.reg_write(r, v)
        if sentinels:
            for k, r in enumerate(CALLEE):
                uc.reg_write(r, 0x11110000 + k)
        uc.reg_write(UC_ARM_REG_SP, SP0)
        uc.reg_write(UC_ARM_REG_LR, RET | 1)
        uc.emu_start(fn | 1, RET, timeout=2_000_000, count=200_000)
        if uc.reg_read(UC_ARM_REG_PC) != RET:
            raise RuntimeError('function 0x%08X did not return (pc 0x%08X)' % (fn, uc.reg_read(UC_ARM_REG_PC)))
        sp_ok = uc.reg_read(UC_ARM_REG_SP) == SP0
        if not sentinels:
            return sp_ok
        regs = [uc.reg_read(r) for r in CALLEE]
        return regs == [0x11110000 + k for k in range(len(CALLEE))] and sp_ok

    def reset_ram(self):
        self.uc.mem_write(RAM, b'\x00' * RAM_SIZE)
        self.uc.mem_write(RX_STATE, b'\x01')          # parser: hunting for A5 (its .data initial value)

    def ram(self):
        return bytes(self.uc.mem_read(RAM, RAM_SIZE))


def frame(i, d):
    lo, hi = d & 0xFF, d >> 8
    return bytes([0xA5, i, lo, hi, (i + lo + hi) & 0xFF, 0x5A])


def feed(emu, data):
    emu.sent.clear()
    for b in data:
        ok = emu.call(PARSER, b, sentinels=False)
        assert ok, 'parser broke SP'
    return list(emu.sent)


def diff(a, b):
    return {RAM + k: (a[k], b[k]) for k in range(len(a)) if a[k] != b[k]}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2:
        print(__doc__)
        return 2
    orig, patched = load(argv[0]), load(argv[1])
    eo, ep = Emu(orig), Emu(patched)
    problems = []
    flag = P.CHANGED_FLAG

    # ---- 1. every ID with several data words, plus bad frames
    datas = (0x0000, 0x0001, 0x1234, 0x00FF, 0x0201, 0x0302, 0x8000, 0xFFFF)
    cases = [frame(i, d) for i in range(256) for d in datas]
    bad = [frame(0x00, 100)[:4] + b'\x00\x5a', frame(0x08, 1)[:5] + b'\x00', b'\x11\x5a\xa5' + frame(0xFF, 0),
           frame(0x00, 100)[:3], b'\x00\x01\x02']
    n_query = n_same = 0
    for data in cases + bad:
        res = []
        for emu in (eo, ep):
            emu.reset_ram()
            before = emu.ram()
            sent = feed(emu, data)
            res.append((diff(before, emu.ram()), sent))
        (do, so), (dp, sp) = res
        # any valid frame with ID 0xFF is a status query (the firmware ignores its data word)
        is_query = (len(data) == 6 and data[0] == 0xA5 and data[1] == 0xFF and data[5] == 0x5A
                    and data[4] == (data[1] + data[2] + data[3]) & 0xFF)
        if is_query:
            n_query += 1
            want = dict(do)
            want.pop(flag, None)
            if flag not in do or flag in dp or want != dp or so != sp:
                problems.append(('query', data.hex(' '), do, dp, so, sp))
        else:
            if do != dp or so != sp:
                problems.append(('frame', data.hex(' '), do, dp, so, sp))
            else:
                n_same += 1
    print('1. parser: %d frames identical, %d status queries without the flag%s'
          % (n_same, n_query, '' if not problems else ' -- %d PROBLEMS' % len(problems)))

    # ---- 2. random stream; the main loop consumes the flag after each frame
    rnd = random.Random(300)
    stream = []
    for _ in range(400):
        stream.append(frame(0xFF, 0) if rnd.random() < 0.6 else frame(rnd.choice([0, 1, 2, 3, 6, 7, 8, 0x10, 0x50]),
                                                                       rnd.randrange(0, 0x10000)))
    for emu in (eo, ep):
        emu.reset_ram()
    seen = {'o': [], 'p': []}
    for f in stream:
        for key, emu in (('o', eo), ('p', ep)):
            sent = feed(emu, f)
            seen[key].append((emu.uc.mem_read(flag, 1)[0], tuple(sent)))
            emu.uc.mem_write(flag, b'\x00')
    ro, rp = eo.ram(), ep.ram()
    stream_ok = ro == rp
    flags_o = sum(x[0] for x in seen['o'])
    flags_p = sum(x[0] for x in seen['p'])
    n_q = sum(1 for f in stream if f[1] == 0xFF)
    acks_ok = [x[1] for x in seen['o']] == [x[1] for x in seen['p']]
    if not (stream_ok and acks_ok and flags_o == len(stream) and flags_p == len(stream) - n_q):
        problems.append(('stream', stream_ok, acks_ok, flags_o, flags_p, len(stream), n_q))
    print('2. stream of %d frames (%d queries): final RAM %s, ACKs %s, flag set %d (original) vs %d (patched)'
          % (len(stream), n_q, 'identical' if stream_ok else 'DIFFERENT', 'identical' if acks_ok else 'DIFFERENT',
             flags_o, flags_p))

    # ---- 3. the EEPROM write routine
    wo, wp = Emu(orig, stub_eeprom=True), Emu(patched, stub_eeprom=True)
    n3 = 0
    example = None

    def run(emu, addr, data, stored, lose):
        emu.reset_ram()
        emu.log.clear()
        emu.eeprom = {} if stored is None else {addr: stored}
        emu.lose = lose
        ok = emu.call(P.SITE_B, addr, data)
        return ok, list(emu.log), dict(emu.eeprom)

    for addr in (0x04, 0x05, 0x0E, 0x3B, 0x7E, 0x91, 0x125, 0x1FF):
        for data in (0x00, 0x01, 0x5A, 0xA5, 0xFE, 0xFF):
            for stored in (data, data ^ 0xFF, (data + 1) & 0xFF, None):
                for lose in (0, 1, 2, 3, 5):
                    ok_o, lo, eo_ = run(wo, addr, data, stored, 0)        # the original never verifies
                    ok_p, lp, ep_ = run(wp, addr, data, stored, lose)
                    write = lo                                            # one original write, as a call sequence
                    rd = ('eeprom_read', addr)
                    cur = 0xFF if stored is None else stored
                    if addr > 0xFF:
                        want = list(lo)                                   # original write only, no compare
                        want_val = data if lose == 0 else cur
                    elif cur == data and cur != 0xFF:
                        want = [rd]                                       # unchanged: read only
                        want_val = cur
                    else:                                         # write, read back, up to three writes
                        want, val, left = [rd], cur, lose
                        for _ in range(3):
                            want += write + [rd]
                            if left:
                                left -= 1                         # this write is lost: the old byte stays
                            else:
                                val = data
                            if val == data:                       # the read-back matches (0xFF data over an
                                break                             # erased 0xFF cell matches at once)
                        want_val = val
                    good = (ok_o and ok_p and lp == want and ep_.get(addr, 0xFF) == want_val
                            and ('delay_ms', 10) in lo and ('send', data) in lo and eo_.get(addr) == data)
                    if not good:
                        problems.append(('write', hex(addr), hex(data), stored, lose, lo, lp, ep_, ok_o, ok_p))
                    elif addr == 0x04 and data == 0x5A and stored == 0xA5 and lose == 1:
                        example = lp
                    n3 += 1
    print('3. EEPROM write: %d cases (address x data x stored value x lost writes): unchanged -> one read, no write, '
          'no delay; changed / 0xFF / erased -> read, original write, read back, up to 3 writes until it matches; '
          'address >= 0x100 -> original write only; registers and stack preserved' % n3)
    print('   original, one call  : %s' % lo)
    print('   patched, 1 lost write: %s' % example)

    # ---- 4. no instruction that exists only on ARMv8-M (Unicorn runs a Cortex-M33; the supply has a Cortex-M4)
    try:
        from capstone import CS_ARCH_ARM, CS_MODE_MCLASS, CS_MODE_THUMB, CS_MODE_V8, Cs
    except ImportError:
        print('4. core check skipped: pip install capstone')
    else:
        md = Cs(CS_ARCH_ARM, CS_MODE_THUMB | CS_MODE_MCLASS | CS_MODE_V8)
        mnemonics, n_ins, n_fp = set(), 0, 0
        for emu in (eo, ep, wo, wp):
            for addr, size in sorted(emu.executed):
                if not FLASH <= addr < FLASH + FLASH_SIZE:
                    continue
                ins = next(md.disasm(emu.flash[addr - FLASH:addr - FLASH + size], addr), None)
                if ins is None or ins.size != size:
                    problems.append(('undecodable', hex(addr), size))
                    continue
                n_ins += 1
                m = ins.mnemonic.split('.')[0]
                mnemonics.add(m)
                if m in V8M_ONLY:
                    problems.append(('ARMv8-M only instruction', hex(addr), ins.mnemonic, ins.op_str))
                if m.startswith('v'):
                    n_fp += 1
        print('4. core: %d instructions executed (both images, tests 1-3), %d different mnemonics, none of them '
              'ARMv8-M only; floating-point instructions: %d' % (n_ins, len(mnemonics), n_fp))

    if problems:
        print('\nPROBLEMS (%d):' % len(problems))
        for p in problems[:20]:
            print('  ', p)
        return 1
    print('\nall checks passed')
    return 0


if __name__ == '__main__':
    sys.exit(main())
