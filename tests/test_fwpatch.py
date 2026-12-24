"""The firmware patcher (firmware/pp300s_eepromfix.py): its hand-made Thumb-2 encoder and the exact bytes it writes.

No vendor firmware is needed (and none is in the repository): these tests pin the encoder against known encodings and
the new code against the bytes that were verified by differential emulation (firmware/verify_eepromfix.py), by a
24Cxx bus model with a busy EEPROM and by review. If one of them changes, re-run that verification on the vendor image
before anyone flashes the result.
"""
import os
import struct
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'firmware'))
import pp300s_eepromfix as P  # noqa: E402

# the new code at 0x08015800 as verified (A: 0x08015800, B: 0x0801581C; 92 bytes)
TRAMPOLINES = bytes.fromhex(
    '04480078' '0449ff28' '01d00120' '0870ebf7' '80b800bf' 'fec80020' '16020020'      # A + its two literals
    '70b50446' '0e46ff2c' '16d8eaf7' '57fdc0b2' 'f1b2ff28' '02d08842' '00d170bd'      # B: compare first
    '032500f0' '0af82046' 'eaf74afd' 'c0b2f1b2' '884201d0' '013df4d1' '70bd70b5'      # write, read back, retry
    '20463146' 'eaf797bd')                                                            # the original write


def test_b_w_and_bl_encodings():
    assert P.b_w(0x0800090C, 0x08015800) + P.NOP == bytes.fromhex('14f078bf00bf')
    assert P.b_w(0x08000384, 0x0801581C) + P.NOP == bytes.fromhex('15f04aba00bf')
    assert P.b_w(0x0801580E, 0x08000912) == bytes.fromhex('ebf780b8')
    assert P.b_w(0x08015858, 0x0800038A) == bytes.fromhex('eaf797bd')
    assert P.bl(0x08015826, 0x080002D8) == bytes.fromhex('eaf757fd')
    assert P.bl(0x0801583A, 0x08015852) == bytes.fromhex('00f00af8')        # forward BL inside the new code
    # an original BL of the firmware (0x0800038A: bl 0x080006BC) re-encodes identically
    assert P.bl(0x0800038A, 0x080006BC) == bytes.fromhex('00f097f9')


def test_ldr_literal_and_conditional_branch():
    assert P.ldr_lit(0x08015800, 0, 0x08015814) == bytes.fromhex('0448')
    assert P.ldr_lit(0x08015804, 1, 0x08015818) == bytes.fromhex('0449')
    with pytest.raises(AssertionError):
        P.ldr_lit(0x08015800, 0, 0x08015816)              # not word aligned
    assert P.b_cond(0x08015808, P.EQ, 0x0801580E) == bytes.fromhex('01d0')
    assert P.b_cond(0x08015824, P.HI, 0x08015854) == bytes.fromhex('16d8')
    assert P.b_cond(0x08015834, P.NE, 0x08015838) == bytes.fromhex('00d1')
    assert P.b_cond(0x0801584E, P.NE, 0x0801583A) == bytes.fromhex('f4d1')   # backward: the retry loop


def test_trampolines_are_the_verified_bytes():
    code, entry_a, entry_b = P.build_trampolines()
    assert P.PATCH_BASE == 0x08015800                     # inside the first 128 KB, the page after the image
    assert (entry_a, entry_b) == (0x08015800, 0x0801581C)
    assert code == TRAMPOLINES
    assert struct.unpack_from('<II', code, 0x14) == (P.FRAME_BUF, P.CHANGED_FLAG)


def test_branch_scanner_sees_bl_and_tbb_targets():
    img = bytearray(b'\xff' * 0x1000)
    img[0x100:0x104] = P.bl(P.FLASH + 0x100, P.FLASH + 0x384)
    img[0x200:0x202] = P.b_cond(P.FLASH + 0x200, P.NE, P.FLASH + 0x210)
    t = P.branch_targets(bytes(img))
    assert P.FLASH + 0x384 in t and P.FLASH + 0x210 in t


def test_hex_round_trip(tmp_path):
    blocks = [(P.FLASH, bytes(range(256)) * 3 + b'\x01\x02'), (P.PATCH_BASE, TRAMPOLINES)]
    out = tmp_path / 'x.hex'
    P.write_hex(str(out), blocks, 0x08000131)
    segs, start = P.read_hex(str(out))
    assert start == 0x08000131
    assert P.to_image({k: v for k, v in segs.items() if k < P.PATCH_BASE}, P.FLASH, P.FLASH + 770) == blocks[0][1]
    assert P.to_image({k: v for k, v in segs.items() if k >= P.PATCH_BASE}, P.PATCH_BASE,
                      P.PATCH_BASE + len(TRAMPOLINES)) == TRAMPOLINES


def test_output_is_one_contiguous_block(tmp_path):
    img = bytes(range(256)) * (P.IMAGE_LEN // 256) + b'\x00' * (P.IMAGE_LEN % 256)
    full = P.flat_image(img, TRAMPOLINES)
    assert len(full) == P.PATCH_BASE - P.FLASH + len(TRAMPOLINES) == 0x1585C   # FlyMcu's "code length"
    assert full[:P.IMAGE_LEN] == img and full[-len(TRAMPOLINES):] == TRAMPOLINES
    assert set(full[P.IMAGE_LEN:P.PATCH_BASE - P.FLASH]) == {0xFF}               # the gap, as erased flash
    out = tmp_path / 'one.hex'
    P.write_hex(str(out), [(P.FLASH, full)], 0x08000131)
    segs, _ = P.read_hex(str(out))
    assert P.to_image(segs, P.FLASH, P.FLASH + len(full)) == full


def test_refuses_a_wrong_image(tmp_path):
    out = tmp_path / 'other.hex'
    P.write_hex(str(out), [(P.FLASH, b'\x00' * P.IMAGE_LEN)], None)
    with pytest.raises(SystemExit, match='not the vendor V1.4.4 image'):
        P.main([str(out), '-o', str(tmp_path / 'y.hex')])
