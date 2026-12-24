# AX PP300S board notes

What is known about the supply's control board, for firmware work (the EEPROM patch here, or a rewrite later). Not
needed to use openaxpp300s. Evidence tags as in `docs/PROTOCOL.md`: MEASURED (seen on the board, probed on 2026-11-16),
FIRMWARE (vendor firmware V1.4.4 disassembly, with the address), VENDOR (the display maker's datasheet), INFERRED.

## MCU

GD32F303RET6, LQFP64: Cortex-M4F, 512 KB flash, 64 KB SRAM (MEASURED: part marking). The firmware is built on the
STM32F10x standard peripheral library (the GD32F303 keeps that peripheral register layout) and runs the core at 72 MHz,
below the part's 120 MHz (FIRMWARE). It uses no floating-point instructions (FIRMWARE, emulation and disassembly).

At start-up the firmware turns JTAG off and keeps SWD (`GPIO_Remap_SWJ_JTAGDisable` at `0x0800A8B8`), which frees PB3,
PB4 and PA15 (FIRMWARE). SWD on PA13/PA14 should therefore still work (INFERRED; not tried). Flashing goes over the ROM
bootloader on the serial port (see `README.md`).

## Power stage and measurement

Parts identified on the board (MEASURED, 2026-11-16):

- boost controller TPS43060 and buck controller LM5116 (how the two are arranged, boost then buck or the other way
  round, is not traced yet);
- an INA226 current and power monitor (I2C) on PC8/PC9;
- two GS8592-MR dual op-amps (EMI-hardened) between the circuit and the MCU's analog inputs (PA2, PA7, PB0, PB1, PC4,
  PC5).

### Two sets of sensors

The firmware measures the output twice, with different parts (FIRMWARE, traced 2026-11-16):

| Quantity | Reported over serial and on screen | Used by the protections |
|---|---|---|
| Output voltage | INA226 bus-voltage register | ADC on PB0 (OVP) |
| Output current | INA226 shunt-voltage register | ADC on PC5 (OCP) |
| Output power | computed from the two INA226 values | OPP uses the same computed power |

So `status` and the supply's OVP/OCP read different sensors, each with its own calibration. One case matters for a
host: with VSET at 0.30 V or below, the firmware throws away INA226 voltage readings above VSET + 30 mV and repeats
the last accepted value (`0x0800C42E` to `0x0800C47C`). A battery or charged capacitor on the terminals then does not
show in `status`, while OVP (PB0) sees it.

### INA226 (I2C on PC8/PC9)

- Bus: bit-banged I2C, SDA on PC8 (the only one of the two ever read), SCL on PC9 (always driven), about 150 kHz writing
  and 300 kHz reading; one device at 7-bit address 0x40 (0x80/0x81 on the wire). No other device on these pins, and no
  single-wire code anywhere in the firmware (FIRMWARE; a run of the firmware's bus code against a simulated INA226
  decodes only with SDA = PC8).
- Set-up: configuration register 0x00 = 0x4527 once at boot (16 averages, 1.1 ms conversions, continuous), nothing else
  written; the calibration, power, current and ID registers are never used (FIRMWARE).
- Reads: bus voltage (0x02) and shunt voltage (0x01), each every 100 ms in the TIM3 interrupt, stopped while the
  settings menu is open (FIRMWARE).
- Vout = bus-voltage raw x 1.25 mV, no calibration factor. Iout = shunt raw x 500 / K - 2 mA, where K is the current
  divisor in EEPROM 0x23/0x24 (default 1000, set by the menu's current calibration, which assumes exactly 10 A and
  accepts 951 to 1049). With K = 1000 that is 0.5 mA per 2.5 uV, so a nominal 5 mOhm shunt (INFERRED). A negative shunt
  voltage or more than 13 A reads 0.
- Besides `status` and the screen, the INA226 values feed the Ah/Wh counters, OPP, the Chinese-screen cut-off current,
  and a slow trim of up to +/-20 counts on the voltage reference PWM, so that the INA226 voltage meets VSET in CV.

### MCU analog inputs (ADC1)

| Pin | Channel | Signal (FIRMWARE scaling; the circuit is INFERRED) |
|---|---|---|
| PA2 | 2 | Temperature: an NTC, 10 kOhm at 25 C, B 3380, against 10 kOhm to 3.3 V (about 1.65 V at 25 C). The only temperature source: the reply, the screen, OTP and the fan use it. Sampled once per second; the conversion runs in the screen loops, so it freezes while the menu is open. |
| PA7 | 7 | A second input-side voltage, nominal 1:21: Vin when PC4 reads under 2.00 V, and the PC6 output gate (PC6 can turn on only above about 16.00 V on this node). Whether it senses the DC5525 jack or the bus feeding the buck is open. |
| PB0 | 8 | Output voltage for OVP, about Vout / 10 + 32 mV, with its own calibration (EEPROM 0x28 to 0x2A); also drives PB12/PB13/PB14 decisions. Not the voltage in `status`. |
| PB1 | 9 | CC flag (status byte 11): 1 below 3600 counts (about 2.90 V), every 1 ms. Probably the output of the CC error amplifier. |
| PC4 | 14 | Vin, nominal 1:11 (36.3 V full scale), used when it reads 2.00 V or more; probably the Type-C input. |
| PC5 | 15 | Output current for OCP, about 0.105 V/A + 64 mV, scaled with K; probably an amplifier across the same shunt. Not the current in `status`. |

### Control outputs

| Pin | Function (FIRMWARE logic; the attached hardware is INFERRED) |
|---|---|
| PB6 (TIM4 CH1) | Voltage reference PWM: 7.2 kHz, 10000 steps. CCR1 = 3 x VSET(10 mV) x gain / 1000 + 0.3 x offset + 95, plus the INA226 trim (gain/offset from EEPROM 0x25 to 0x27). 0 when the output is off with CV first and on entering the menu. |
| PB7 (TIM4 CH2) | Current reference PWM: CCR2 = 3.182 x ISET(10 mA) x gain / 1000 + 0.318 x offset + 193 (EEPROM 0x2E to 0x30, written by the menu's current calibration). 0 when off with CC first, held at the 0.01 A step for 1 s after ON with CC first (the soft start), 1000 (about 2.5 A) on entering the menu. |
| PB8 | Set up for TIM4 CH3 but carries no PWM: the vendor code passes TIM3 instead of TIM4 when enabling channel 3 (`0x0800CB32`). Probably meant for a passive buzzer. |
| PC6 | Output enable, driven high in one place only: byte 12 = 1, the PA7 node above about 16 V, and not the Chinese-screen list-edit state (`0x0800B2EA`). Driven low at start-up, by OFF, by every trip and by both cut-offs. What it switches (controller EN, a MOSFET) is open. |
| PB13 | Output discharge: high whenever the output is off (also with the menu open); with the output on, high only in CV while Vout (PB0) is more than 0.30 V above VSET and below 25 V, so it pulls the output down after VSET is lowered. |
| PB12 | High while Vout (PB0) is below 0.50 V, whatever the output state. Role unknown. |
| PB14 | High while Vout (PB0) is strictly between 3.00 V and 10.00 V. Role unknown. |
| PA1 | Fan: on above 50.0 C, off below 45.0 C; only updated in the screen loops. |
| PA8 | Buzzer (active, since PB8 is dead): a 20 ms pulse per knob step with key beep on, 1 s on / 1 s off while a trip is latched, cleared by a key press. Cut-offs are silent. |

There are only two references (PB6 and PB7), so CV/CC selection and the hand-over between the boost (TPS43060) and
the buck (LM5116) are done in hardware.

### Things to probe (measure only)

- PC8/PC9: at power-up `S 80 00 45 27 P`, then every 100 ms a read of register 0x02 and one of 0x01; nothing while the
  menu is open. INA226 A0/A1 tied to GND, where ALERT goes, pull-ups on the bus.
- The INA226 analog side: which side of the shunt VBUS taps (before or after the output switch and the PB13
  discharge), the shunt marking (expect about 5 mOhm), and whether the amplifier feeding PC5 sits across the same shunt
  (expect about 64 mV at 0 A plus about 105 mV per A).
- PA2: a 10 kOhm resistor to 3.3 V and a two-lead NTC to GND (about 1.65 V at 25 C).
- PA7 and PC6 on Type-C power with the output on: about 0.9 V or more on PA7 with PC6 high means PA7 senses the bus
  feeding the buck; about 0 V with PC6 low means it senses the DC5525 jack. Then follow PC6 to what it switches.
  PC4 should read about 1.80 V at 19.8 V in.
- PB1: 2.9 V or more in CV, lower in CC, during the first second after ON, and with the output off.
- PB6/PB7 on a scope (7.2 kHz): VSET 5.00 V gives about 16 % duty, ISET 1.00 A about 5 %. PB0 about 1.03 V at 10 V out.
- PB13 high with the output off and as a pulse after lowering VSET; PB12/PB14 at 0.3, 2, 5 and 12 V out
  (expect PB12 1/0/0/0 and PB14 0/0/1/0); PB8 static; PA8 pulses per knob step; PA1 to the fan.
- VDDA and the 3.3 V rail with a meter (every ADC value scales with it), and the crystal marking (expect 8 MHz: the
  firmware runs the PLL at x9 from it for 72 MHz, `0x0800AC90`).

## Configuration EEPROM

A 24C02 (256 bytes), SDA on PA11, SCL on PA12 (MEASURED). PA11/PA12 are the MCU's USB pins and have no I2C function; a
CH340 does USB here, so they are free. The firmware bit-bangs the bus: both pins push-pull outputs (`0x08000684`), SDA
switched to input with pull-down to read (`0x08000330`), bit timing in software, SCL about 109 kHz (FIRMWARE and
MEASURED). Because SDA is driven push-pull, it briefly fights the EEPROM when the EEPROM pulls the line low to
acknowledge (FIRMWARE); a rewrite should use open-drain outputs. Write behaviour and wear: `docs/PROTOCOL.md`, section 9.

## Display

YT280S030-D (EYA): 2.8 inch TFT, 240 x 320, RGB565, ST7789V controller, 4-wire SPI, transmissive (nothing is visible
without the backlight), best viewed from the 12 o'clock side (VENDOR).

| Panel pin | Connected to | Evidence |
|---|---|---|
| SCL (SPI clock) | PB3 = SPI1_SCK, remapped | MEASURED; FIRMWARE `GPIO_Remap_SPI1` and PB3/PB5 alternate-function push-pull at `0x0800A8AC` |
| SDA (SPI data in) | PB5 = SPI1_MOSI, remapped | MEASURED; FIRMWARE as above |
| D/C (low = command, high = data or parameter) | PA6 | MEASURED; FIRMWARE: low in the command writer `0x0800E35C`, high in the data writer `0x0800E374` (bit-band alias of PA6) |
| RESET (active low) | PA3 | MEASURED; FIRMWARE `0x0800D404`: low, 20 ms, high, 120 ms before the first command |
| CSX (chip select, active low) | GND, always selected | MEASURED; the display code drives no chip-select pin (FIRMWARE) |
| SDO (SPI data out) | not connected | MEASURED; PB4 (SPI1_MISO when remapped) is not set up |
| VDD | 3.3 V | MEASURED (rail value INFERRED) |
| LEDA (backlight anode) | VDD through 33 Ohm | MEASURED |
| LEDK1..LEDK4 (backlight cathodes) | GND | MEASURED |

SPI1 settings (FIRMWARE, `0x0800A8AC` and `0x0800A970`): master, 8-bit, MSB first (the order the panel expects,
VENDOR), clock idle high and data taken on the second edge (SPI mode 3), software NSS. It starts at f/256 and is set to
f/2 = 36 MHz before drawing. Pixel data goes out by DMA1 channel 3 (SPI1_TX) from a 36,000-byte RAM buffer at
`0x20000764` (FIRMWARE, `0x0800D46E`); 36,000 bytes are 240 x 75 pixels in RGB565, so the screen is probably drawn in
strips (INFERRED).

With CSX tied low the controller is always selected, so it can only re-align to byte boundaries after a reset: a stray
clock edge (noise, a glitch at power-up) shifts every byte that follows until the next hardware reset (INFERRED from
how the ST7789V serial interface frames bytes). A rewrite that sees a garbled screen should pulse RESET and
re-initialise rather than resend data.

Backlight: four white LEDs in parallel, rated about 3.1 V (3.0 to 3.3 V) at 60 mA in total; the maker asks for a series
resistor that keeps the total at or below 60 mA (VENDOR). Here the anode sits on the 3.3 V rail through 33 Ohm, with no
transistor, so the firmware cannot dim or switch it off. Only a few tenths of a volt are left across the resistor, so
the current is well below the rating (roughly 5 to 20 mA in total, depending on the LEDs' forward voltage at that
current; INFERRED) and the screen runs dimmer than the rated brightness. To know the real value, measure the voltage
across the 33 Ohm resistor and divide by 33.

## Other pins the firmware sets up

Every pin configured through the library's `GPIO_Init` (FIRMWARE, the call sites are listed). Pins set up by direct
register writes, if any, are not in this list. The roles are explained in the sections above.

| Pins | Mode | Set up at | Role |
|---|---|---|---|
| PA9 | alternate-function push-pull | `0x0800E2C4` | USART1 TX, the serial protocol to the CH340 (FIRMWARE: the protocol code sends through USART1) |
| PA10 | input, floating | `0x0800E2DA` | USART1 RX (as above) |
| PA2, PA7, PB0, PB1, PC4, PC5 | analog input | `0x080003D4` (ADC1) | temperature, input voltage, OVP voltage, CC flag, input voltage, OCP current (see "MCU analog inputs") |
| PB6, PB7 | alternate-function push-pull | `0x0800CAAC` (TIM4 channels 1 and 2) | voltage and current reference PWM (see "Control outputs") |
| PB8 | alternate-function push-pull | `0x0800CAAC` | no PWM: channel 3 is enabled on TIM3 by mistake (see "Control outputs") |
| PA0, PB2, PB9, PC0, PC1, PC2, PC3 | input, pull-up | `0x08007D4C`, `0x08008F98` | front-panel keys and the rotary encoder; with PA11 and PC8 the only inputs the firmware ever reads (FIRMWARE) |
| PC8, PC9 | both outputs (`0x08008C68`); PC8 also switched to input with pull-up (`0x08008EE4`) and back (`0x08008F0C`) | | INA226 I2C: SDA PC8, SCL PC9 (MEASURED part; pin roles FIRMWARE) |
| PA1 | push-pull output | `0x08008934` | fan (see "Control outputs") |
| PA8 | push-pull output | `0x0800084C` | buzzer (see "Control outputs") |
| PC6, PB12, PB13, PB14 | push-pull output, driven low at start-up | `0x08009C24` | output enable, two unknown threshold outputs, output discharge (see "Control outputs") |
| PA3, PA6 | push-pull output | `0x0800D404` | display RESET and D/C (above) |
| PB3, PB5 | alternate-function push-pull | `0x0800A8AC` | display SPI (above) |
| PA11, PA12 | push-pull output; PA11 also input with pull-down | `0x08000684`, `0x08000330`, `0x08000358` | EEPROM I2C (above) |

Not configured by `GPIO_Init` anywhere: PA4, PA5, PA13 to PA15, PB4, PB10, PB11, PB15, PC7, PC10 to PC15, PD2.
