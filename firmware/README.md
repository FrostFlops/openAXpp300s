# EEPROM wear fix for the AX PP300S firmware V1.4.4

The board itself (MCU, EEPROM, display wiring, the pins the firmware uses) is described in [BOARD.md](BOARD.md).

Firmware V1.4.4 sets its "parameter changed" flag for **every** valid serial frame, status queries included, and its
main loop then rewrites the front-panel field under the cursor (V-SET after power-up) in the external 24C02 EEPROM,
without comparing first and without wear levelling. A host that polls every 100 ms (the vendor PC app does) rewrites
the same EEPROM cells about ten times a second. This was found in the firmware disassembly (`docs/PROTOCOL.md`,
"EEPROM writes") and confirmed on the I2C bus with a logic analyzer: with the cursor on V-SET, one status query gives
two EEPROM byte writes (V-SET high and low byte at addresses 0x04 and 0x05, about 10 ms apart), ten queries give
twenty, and a setting frame for another field (OCP, for example) rewrites V-SET too, not the field that was sent.

`pp300s_eepromfix.py` patches **your own copy** of the vendor hex. This repository contains no vendor firmware; you need
the file `PP300S固件 V1.4.4.hex` from the vendor's package.

## What the patch changes

| | Address | Change |
|---|---|---|
| A | 0x0800090C | The UART frame parser no longer sets the "changed" flag for a status query (ID 0xFF). A query is still answered exactly as before; it just no longer triggers an EEPROM save and a redraw. Every other frame (settings, ON/OFF, lists, colours) sets the flag as before. |
| B | 0x08000384 | The EEPROM byte-write routine reads the byte first and skips the write, and its 10 ms wait, when the EEPROM already holds that value. Otherwise it does the original write, reads the byte back and writes again (at most three writes in all) until it reads back right. A read of 0xFF counts as "unknown" (an EEPROM still busy with a write cycle does not answer and reads as 0xFF), so 0xFF data is always written; its read-back, though, cannot tell a busy EEPROM from success. Addresses of 0x100 and above (reached only through an out-of-range Chinese-screen list index, which openaxpp300s refuses) get the original write with no compare. This covers every caller: serial setting frames, the knob, the menus, the colour save. |
| C | 0x08003F00 | The version text in the settings menu reads `(1.4.4E)` instead of `(V1.4.4)`, so you can see that the patched firmware runs. `--no-marker` leaves it. |

The rest of the image is unchanged, byte for byte. A and B each replace one 6-byte instruction sequence with a branch and
a NOP; the new code (92 bytes) sits in unused flash at 0x08015800, the first free 2 KB page after the image, so it
does not depend on the flash size of the part (the supply's MCU is a GD32F303RET6, Cortex-M4F, 512 KB flash). The
patched hex holds one contiguous block from 0x08000000 to 0x0801585C, with 0xFF between the image and the new code, so
a loader cannot drop the new code as a separate block: FlyMcu shows a code length of 0x1585C (the vendor hex: 0x1540C).
The calibration constants and all settings live in the external EEPROM, so flashing does not touch them.

If the EEPROM keeps refusing writes (missing, write-protected or worn out), each changed byte now takes up to about
32 ms instead of 10 ms (three tries), and the colour save about 0.7 s instead of 0.2 s. The firmware has no watchdog, so
this only slows the main loop (and its OPP/OTP checks) while it saves; a healthy EEPROM is faster than before, because
unchanged bytes are skipped.

Why B reads back: the vendor firmware's 10 ms wait after a write can end early (a timer interrupt shares the delay
timer), so the next byte can reach an EEPROM that is still busy and be lost. With the vendor firmware a host that
polls rewrites the cursor field again and again, which happens to repair such a loss; patch A removes that, and the
read-back in B makes up for it, for every save and not only the cursor field.

What stays as it was: the firmware clears its "changed" flag after a save, so a second change that arrives while the
first is being saved is not saved by itself; it is saved with the next change. The save also reads the value
separately for its high and its low byte, so a change that lands between the two can store a mix of the old high byte
and the new low byte: 30.00 V followed quickly by 2.50 V can be stored as 30.66 V. Only the value restored at the next
power-up is affected (the output is always off at power-up, but the screen shows that value). The vendor firmware
without a polling host has the same windows; a polling host used to repair them by accident. After a burst of changes
that must survive a power cycle, send the setting of the field under the cursor (V-SET by default) last, or once more.

The script refuses to run unless the input is exactly the vendor V1.4.4 image (SHA-256 of the flash contents), the
original bytes at every patch site match, no branch in the image targets the inside of a replaced sequence, and the new
code area is blank and unreferenced. It writes a new hex next to the input and never modifies the input.

## Make the patched hex

```
python firmware/pp300s_eepromfix.py "path/to/PP300S固件 V1.4.4.hex"
```

This writes `PP300S固件 V1.4.4_eepromfix.hex` next to the input (or use `-o FILE`).

Optional: compare the two images in an emulator (needs `pip install unicorn capstone`):

```
python firmware/verify_eepromfix.py "path/to/PP300S固件 V1.4.4.hex" "path/to/PP300S固件 V1.4.4_eepromfix.hex"
```

It runs the real firmware code of both images in Unicorn: the frame parser for every frame ID with several data words
and malformed frames, a random stream of 400 frames, and the EEPROM write routine against a small EEPROM model that can
lose writes on purpose (960 cases). Expected: identical behaviour everywhere except that status queries leave the
flag alone, that an unchanged byte is only read, not written, and that a lost write is retried (at most three writes).
The script prints `all checks passed` and exits with 0; any difference is listed and the exit code is 1.

The patcher prints the SHA-256 of the flash contents the new hex describes (image, 0xFF gap, new code); for V1.4.4 with
the marker it is `a46f45cd23a024d37fc9494a86d1727d51c3891bd3af3696c2e7bf1c55c6b848`. Keep it with the hex you flash.

## Flash it

Use the vendor's procedure (FlyMcu over the chip's ROM bootloader):

1. Connect the supply's serial Type-C port to the PC with a data cable.
2. Hold the output key and the settings key, then plug in the power. Release them when the screen turns white (the ROM
   bootloader is running).
3. In FlyMcu: choose the CH340 port, 115200 baud, select the patched hex, tick "校验" (verify) and "编程后执行" (run
   after programming). Leave "编程到FLASH时写选项字节" (write option bytes) unticked; FlyMcu remembers the last session,
   so check it even if you never ticked it. Keep the bottom setting the same as for the last successful flash (the
   vendor tutorial uses "DTR的高电平复位,RTS高电平进BootLoader"). Start programming; the log should show a code length
   of 0x1585C and a passed verify.
4. First checks, with the output off (it always is after power-up) and nothing connected to the output:
   - open the settings menu: the title shows `(1.4.4E)`; leave the menu again (leaving it saves 7 bytes through
     patch B);
   - `openaxpp300s status` answers (a status query goes through patch A);
   - one `openaxpp300s set --voltage 5` answers (a setting frame, and the cursor-field save through patch B).

   If the screen freezes or `status` reports `NO_REPLY`, switch the supply off and flash the original vendor hex. Only
   connect a load and switch the output on after these checks pass.

To undo, flash the original vendor hex the same way. The ROM bootloader cannot be erased, so the supply can always be
reflashed.

## Check it

Verified on a real supply on 2026-11-16 (MEASURED, logic analyzer on the 24C02, the patched hex above, cursor on
V-SET, VSET 5.00 V):

- 10 status queries at 10 Hz: no I2C traffic at all in a 16 s window (the vendor firmware wrote 20 bytes);
- `set --voltage 5` (unchanged): two reads, `A0 04 / A1 -> 01` and `A0 05 / A1 -> F4`, 0.34 ms apart, no write;
- `set --voltage 5.01`, then back to 5.00: read 0x04 (equal), read 0x05 (different), one write of 0x05, and 10.28 ms
  later a read-back of 0x05 that matched; one byte written instead of two;
- `openaxpp300s selftest` 9 of 9, `status` as before.

To repeat the check:

- `openaxpp300s selftest` passes as before; `openaxpp300s status` answers as before.
- With a logic analyzer on the EEPROM's I2C lines (SDA on PA11, SCL on PA12; the firmware bit-bangs them), poll with
  `openaxpp300s watch --every 0.1 --for 10s`: the original firmware shows a write burst after every query, the patched one
  no I2C traffic at all.
- Send a setting (for example `openaxpp300s set --voltage 5 --ovp 5.5` with the front-panel cursor on V-SET): you see a
  short read; a write follows only when the stored value changes.

The patch fits V1.4.4 only. A later vendor version needs its own patch; the script refuses any other image.
