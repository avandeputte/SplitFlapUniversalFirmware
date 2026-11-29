# Architecture

This document describes how the Split-Flap Universal Firmware is structured and why it is built the way it is. It is aimed at someone modifying the firmware or writing controller-side software against it. For the command reference and wiring, see `README.md`; for the build/upload toolchain, see `SETUP.md`.

> **Project format:** this is a **VSCode / PlatformIO** project. The firmware is a single C++ translation unit, `src/SplitFlapUniversalFirmware.cpp`, built per `platformio.ini` and uploaded over SerialUPDI. There is no longer an Arduino `.ino` sketch — PlatformIO's `.ino`→`.cpp` preprocessor mis-parses the single quotes in this firmware's comments, so the source is a plain `.cpp` that adds an explicit `#include <Arduino.h>` and a forward-declaration block (the work the Arduino auto-prototyper used to do implicitly).

## System context

A split-flap display is an array of character cells. Each cell is one self-contained module:

- an **ATtiny1616** microcontroller running this firmware (3.3 V logic rail),
- a **28BYJ-48** stepper motor turning the flap reel, driven through a **ULN2003** driver from a **separate 12 V motor supply** (the motor is *not* powered from the processor rail),
- a **Hall-effect sensor** that detects a magnet on the reel to establish the home position,
- a half-duplex **RS-485** transceiver, with the driver-enable (DE) line on a GPIO.

**Two driver boards (v36+).** They differ only in where the transceiver is. On the **v4** (Adam's board, and earlier) it is on PA5 TX, PA7 RX and PA6 DE, which the USART cannot reach, so the bus is bit-banged with SoftwareSerial. On the **v5** it is on PA1/PA2/PA4, USART0's alternate pins, and the USART drives DE itself. A v5 grounds PC0, which a v4 leaves unconnected. One source builds both (`SF_BOARD`, from the `v4` and `v5` environments in `platformio.ini`), each with its own bootloader, and an image runs only on its own board. On either board the other board's bus pins go to the IO header, so neither build ever drives them, and PC0 is never an output (on a v5 that would short it to ground).

All modules share one RS-485 bus. A controller (e.g. a Raspberry Pi or ESP) is the bus master; it sends commands and the addressed module(s) reply. Modules never initiate traffic except for unprovisioned-module advertisements (see *Provisioning*).

The firmware's job is to accept addressed commands over the bus, move the reel to the requested flap, maintain its calibration in EEPROM, and report hardware health on request.

## Design principles

The firmware is shaped by the constraints of the target and the deployment:

- **Tiny RAM.** The ATtiny1616 has ~2 KB of SRAM. The firmware avoids the Arduino `String` class and all heap allocation; every buffer is fixed-size and statically allocated. Where two large buffers are never used at the same time, they share one backing store (see *Memory strategy*).
- **No reverse motion.** The reel is mechanically one-way. Any "move backward" is actually a forward move of nearly a full revolution to reach the equivalent position. This shapes homing, nudging, and the calibration math.
- **Shared half-duplex bus.** Only one device may drive the bus at a time. Replies to broadcasts must be staggered in time so they do not collide (see *Bus and reply timing*).
- **Backward compatibility is mandatory.** The message format and EEPROM layout have been stable since v6. New features are added as new command letters or as append-only extensions to existing replies, never by changing the position or meaning of existing fields.
- **Fail safe, not silent.** A hardware watchdog resets a hung module so it re-homes itself rather than staying dead. Calibration and measurement loops are all bounded so a stuck sensor can never spin the motor forever.

## Code layout

The firmware is a single C++ file (`src/SplitFlapUniversalFirmware.cpp`). Reading top to bottom, it is organised as:

1. **Header documentation** — message format, full command reference, EEPROM map, and the version changelog, all in comments.
2. **`#include <Arduino.h>`, `enum PendingReply`, and the forward-declaration block** — the explicit prototypes that let later code call functions defined further down. `PendingReply` is declared before any function that takes it as a parameter. (In the old `.ino` the Arduino auto-prototyper generated these; the `.cpp` lists them by hand.)
3. **User configuration block** — pin assignments, mechanical constants (including `MAX_FLAPS`, the compile-time flap-count ceiling = 64), timing, and the watchdog timeout, fenced by clear `BEGIN`/`END` banners. This is the only region intended to be edited per-installation.
4. **Flap character set** — the compile-time PROGMEM default set, plus the runtime `flapCount` / `flapCharsCustom` state and `flapCharAt()` (reads the configured set from EEPROM, or the default from PROGMEM).
5. **Globals and fixed-size buffers** — calibration values, current position, the parser accumulators, and the deferred-reply state.
6. **Helper functions** — serial-number reading, supply-voltage measurement, EEPROM read/write/verify, ID formatting; the RS-485 transmit helpers (`txBegin`/`txEnd`/`sendLine`/`txReplyHeader`/`txNumField`).
7. **EEPROM persistence** — load on boot, save individual fields, the flap-set helpers (`loadFlapConfig`/`setFlapChars`/`applyFlapConfig`/`clearFlapMap`), dump and restore the whole configuration.
8. **Provisioning** — advertisement, version response, factory reset, restore-from-payload.
9. **Motor functions** — `applyStep`, `advance` (the single forward half-step primitive, formerly `stepBackward`), `releaseMotor`, `hallActive`, `nudge`, `homeModule`, `calibrateModule`.
10. **Diagnostics** — `hallSelfTest` (`T`), `reportDiagnostics` (`Q`), `mechanicalTest` (`M`).
11. **Movement** — `gotoRawStep`, `moveToIndex`, `moveToChar`.
12. **`setup()` and `loop()`** — boot sequence and the main parser/dispatch loop.

## Boot sequence

On reset, `setup()`:

1. Checks the board (since v36). `boardFromStrap()` reads PC0 with its pull-up, twice: two clear lows mean a v5, anything else a v4. On the wrong board the firmware calls `enterBootloader()` before it has touched a pin, so the module waits in update mode for the right image instead of driving the other board's IO header.
2. Captures the reset cause (so `Q` can later report *why* the module last reset) and increments a boot counter in EEPROM. megaTinyCore's startup has already read and cleared `RSTCTRL.RSTFR` and left the bits in `GPIOR0`, which is what the firmware reads; before v35 it read `RSTFR` and so always got 0. Before any of this, since v35, the [bootloader](bootloader/README.md) has checked the firmware image and started it.
3. Reads the ATtiny serial number from `SIGROW` and seeds the RNG from it.
4. Loads configuration from EEPROM. The first byte is a magic value: `0x5D` is current; `0x5E` is a v8/v9-era layout that is loaded and then rewritten to `0x5D`; anything else is treated as a blank chip and initialised to defaults with module ID 255 (unprovisioned). Loaded calibration values are sanity-clamped. The configurable flap count and "is the character set custom?" flag are loaded here too (`loadFlapConfig`), falling back to the 64-flap default when never set.
5. Waits a **staggered startup delay** so that a display full of modules powering on together does not all lurch at once (inrush). Provisioned modules use a delay derived from their ID; unprovisioned modules use a random delay seeded from their serial number.
6. Enables the **2-second watchdog**.
7. **Homes** (spin to the Hall sensor, then advance the stored offset to flap 0) or, if auto-home is disabled, restores the last saved step position from EEPROM.

## Main loop and the command parser

`loop()` is a byte-at-a-time state machine. Bytes arrive from the RS-485 port and drive `parseState` through a sequence of states. There is no blocking read; a partial command that stops arriving is flushed after a 50 ms idle timeout.

A message is `m <ADDR> <CMD> [data] \n`. Address parsing is a deliberately simple accumulator: digits accumulate into an ID buffer, `*` sets a broadcast-wildcard flag, `X` sets a provisioning flag, and the first character that is none of those is taken as the command letter. This single mechanism accepts every supported address form (`m38h`, `m5h`, `m**h`, `m*h`, `mXH…`) without special cases.

The command letter selects a handler. Simple commands act immediately; commands that take a numeric or string payload transition into a dedicated collecting state (for example, the optional rotation count on `m<id>M<n>` is gathered in its own state and run on the terminator or idle timeout). Long, motor-driven, or multi-line commands (`c`, `d`, `A`, `T`, `Q`, `M`) are **direct-addressed only** — they ignore the broadcast wildcard because they cannot be safely staggered across many modules.

### Why a hand-rolled state machine

The parser uses fixed accumulator buffers and explicit states rather than reading whole lines into a string. This keeps RAM flat and bounded regardless of input, tolerates partial/garbled frames on a noisy bus (the idle timeout recovers the parser), and lets a command begin acting the instant its terminator arrives.

### Surviving a busy module

Bytes are received by SoftwareSerial's interrupt (on the v5, by the `UsartBus` class's USART receive interrupt; see below) into a 128-byte ring (raised from the 64-byte default via `-D_SS_MAX_RX_BUFF=128` in `platformio.ini`, so every `N` flap-set frame fits even when the module cannot drain it). While the firmware is inside a multi-second move, calibration, or EEPROM burst it does not drain the ring, and anything beyond its capacity is dropped. The danger is not the lost bytes but the *splice*: the head of the cut frame followed by the tail of a later one, which a naive parser would happily commit to EEPROM as a truncated character set or flap map. `loop()` therefore checks SoftwareSerial's overflow flag before every byte it reads (the blocking work is usually the handler of the byte just parsed, so a once-per-pass check would miss it). If the flag is set, the ring is still full and everything in it is from before the gap — complete frames first, then the head of the one frame that was cut — so those bytes are parsed normally, but once the last of them is consumed any frame still open is abandoned (`resetParser()`) and what follows is discarded up to the next terminator, or until the bus has been silent for `RX_RESYNC_GAP_MS` (5 ms). A frame's bytes arrive back to back, so that silence means any spliced tail is over; in v32 the discard instead lasted up to 200 ms, and a clean frame sent soon after the junk had its own terminator spent on clearing the discard and was eaten whole. A reply's post-transmit drain (`txEnd`) applies the same rule if it finds the flag set, since the drain has just thrown away the cut frame's head.

Overflow is only possible while the module is busy. An idle `loop()` reads each byte as it arrives, so a neighbour's 650 ms dump never overflows a listener's 128-byte ring however long it is; a module overflows when it is inside a move, a self-test or an EEPROM burst while traffic keeps arriving. The `Q` counter `rxOverflows` counts these events. This also fixes a display-level symptom on large walls: a full-wall update streams more bytes than the ring holds while the first modules are already moving, and the splice could read as a valid frame for the wrong module (`m1` from one frame plus `3-C` from another). A catch-all 200 ms idle timeout also resets *any* parser state, so a lone `m` from bus noise or a lost terminator can never leave the parser waiting to swallow the next frame's bytes into the current field.

Two other things are gated on the parser being idle (`parseState == 0`): the deferred broadcast reply, which would otherwise transmit on top of a frame already on the bus and — for an `A` reply — overwrite the shared work buffer under an incoming restore; and the unprovisioned-module advertisement, which used to flush the receive buffer before its carrier-sense check and could eat the middle of a restore addressed to that very board. An idle parser is not the same as a quiet bus, though: a neighbour's reply is skipped in state 0. So both also carrier-sense through `busQuiet()`: nothing waiting in the ring, and no byte read for `CSMA_LISTEN_MS`.

The idle timeouts are part of the same loop. A state that applies a command on its terminator (the numeric commands, the broadcast range, the `M` count and the `N` flap set) is fed a synthetic `\n` after 50 ms of silence, so a command sent without a terminator runs exactly the code a terminated one does; every other state is abandoned after 200 ms.

### The v5 bus: `UsartBus`

On the v5 the firmware's `rs485` is a small `UsartBus` class instead of SoftwareSerial, with the same calls and the same behaviour, so nothing else in the firmware differs between the boards: a 128-byte ring (127 usable) filled by the USART's receive interrupt, the same overflow flag (also set when the USART itself loses a byte), and `write()`/`print()`. `txBegin`/`txEnd` keep the same pacing on both boards; on the v5 they leave DE to the USART, and `txEnd` first waits for the last stop bit (`finish()`), because a USART write returns as soon as the byte is queued. Receiving takes a few microseconds of interrupt per byte instead of masking interrupts for the whole byte, which is also what makes `millis()` lose time on the v4 (see *Bus and reply timing*). The baud rate is corrected for the oscillator's factory-measured error (`SIGROW.OSC20ERR3V`).

So far the v5 build has started, and sent on the bus, on v5 modules; its receiving has not been tried yet.

### The bus rate (v37)

On a v5 the rate is a runtime setting, `B`, instead of a constant: 9600 (the default) up to 115200, from the table `BUS_RATES`. A v4 has a one-entry table, so the same code answers `9600` and never changes. Changing the USART's baud register (`UsartBus::setBaud()`) has one trap: the transmitter must stay enabled while it happens, because clearing `TXEN` makes the hardware turn the TX pin into an input for good, and the module then hears but can never answer. The hard part is not that, though; it is that a module at a rate the gateway is not using can never hear the command that would fix it. Two mechanisms close that:

- **Trial, then save.** A new rate starts on trial (`busTrial`, 10 s). The parser's address check (state 1) calls `busRateConfirm()` for every frame that is for this module, and the first one at the new rate saves it to EEPROM (`0xCE`). `busRateWatch()`, run from `loop()` after the received bytes, ends an unconfirmed trial by going back to the saved rate.
- **Drop back to 9600.** The receive interrupt scores framing errors (+4 each, −1 per clean byte, capped at 255) and flags a *clean line*: 3 or more bytes ending in a terminator with no framing error among them. `busRateWatch()` drops to 9600, and saves it, once framing errors have been arriving for 2 s with no clean line since the first, the latest within 0.5 s, and the score at 128 or more. Not counted while the module itself transmits.

Why those conditions: on a simulated receiver fed typical gateway traffic, a module at any faster rate listening to 9600 sees framing errors on 30–100% of the bytes it decodes and never a clean line, and its score reaches 128 within about 30–200 bytes. A collision between two replies at the right rate also produces framing errors, but the frames around it are clean, which restarts the 2 s. A short exchange at another rate (a gateway retrying one module) ends before the 2 s. Consecutive framing errors alone would not do: only 115200 against 9600 gives an unbroken run; other pairs mix in bytes that decode cleanly.

The bootloader stays at 9600 (it has 2 bytes to spare), so after `U` the gateway switches to 9600. The broadcast reply slots shrink with the rate (`busSlotMs()`): the frame part scales, a fixed margin (40 ms for `v`, 130 ms for `A`) stays, and at 9600 they are exactly the old 100 and 700 ms.

### Checksummed frames

The checksum is a layer in front of the parser, not a feature inside it. Many commands act before their frame has ended:
- a query replies on its command letter;
- `-` moves on its character;
- a number applies at its first non-digit.

A checksum can only be checked once the frame is complete, so threading verification through every state would have meant changing every command's timing. Instead, `loop()` decides at the frame boundary:
- **Collect.** A `~` arriving with the parser idle starts a checksummed frame, which is collected whole in the shared work buffer, up to its terminator or 50 ms of silence.
- **Check.** `runCrcFrame()` drops a frame addressed to another module unchecked, exactly as the parser would ignore it. For this module it checks the CRC-16.
- **Replay.** If the check passes, `runCrcFrame()` feeds the frame's bytes through the unchanged parser (`parseByte()`), as if they had just arrived plain, with `replyCrc` set.
- **Stop.** The replay stops as soon as the command has run, because its reply may already have reused the work buffer. Replies from the parser may overwrite the buffer only behind the replay position, which the `N` and `mXW` accumulators also respect.

A checksummed frame therefore runs exactly the code its plain twin would. Plain frames never enter the layer.

Replies follow the same idea: every reply is assembled in the work buffer and sent by `sendReply()`, which puts `~HHHH` in front when `replyCrc` is set. A staggered broadcast reply remembers whether its broadcast was checksummed (`pendingCrc`), because it goes out long after the frame that scheduled it.

Two interactions with the receive path:
- **The overflow skip.** A `~` ends the post-overflow skip, because a spliced frame cannot pass its own check.
- **The deferred broadcast reply** is held while a checksummed frame is being collected, because that frame is in the work buffer the reply would be assembled in.

## Addressing and the message format

Addresses may be two-digit zero-padded (`m05`, v6 style), variable-length decimal (`m138`, v7+), a broadcast wildcard (`m*` / `m**`), a provisioning address (`mX`, all modules regardless of ID), or a ranged broadcast for queries (`m*v0-49`). The `m`-prefix, command-letter vocabulary, and reply shapes are unchanged from v6; everything added since is either a new command letter or an append-only field, so older controllers keep working.

## Bus and reply timing

Because the bus is shared half-duplex, a module asserts DE (drive enable), transmits its reply as one tight burst, then releases DE. For a **direct** command this is immediate. For a **broadcast** query, every addressed module would otherwise answer simultaneously and collide, so replies are **staggered**: each module computes a reply time of

```
now + REPLY_LEADIN_MS + (moduleId − rangeLo) × slotWidth
```

and waits for its slot before transmitting. The slot width depends on the reply size — short version replies (`v`) use a 100 ms slot, large combined dumps (`A`) use a 700 ms slot, both at 9600 baud and shorter at a faster rate (v37, see *The bus rate*). The optional ID range on a broadcast query (`m*v0-49`) lets a controller poll a large bus in batches and re-issue only the ranges that came back incomplete, which is far more robust at scale than one all-or-nothing sweep. A runtime variable records which reply type a staggered broadcast should produce, so the shared scheduling state can serve either kind.

The deferred reply is **non-blocking**: the module records *when* it should answer and continues running its loop, rather than busy-waiting, so it stays responsive.

Three timing details matter on wide walls:

- **The slot clock starts when the module parses the broadcast's terminator** (or 50 ms of silence, if the query has none). Idle modules parse it within a fraction of a millisecond of each other; a busy module parses it from its backlog, late, and its slot is late by the same amount.
- **Carrier sense (v33).** When the slot comes round, the reply still waits until the bus has been quiet for `CSMA_LISTEN_MS` (20 ms). A slot on time always sees that much quiet (30 ms lead-in for the first, ≥ 50 ms after the previous reply for the rest), so on a healthy bus nothing moves. A late module therefore defers instead of transmitting over the next slot, and the module behind it defers in turn. `Q` reports `bcastSent` and `bcastLate`.
- **`millis()` runs slow while the bus is busy (v4 board).** SoftwareSerial masks interrupts for about 0.97 ms per received byte (the whole byte is sampled inside the pin-change interrupt) and about 0.94 ms per transmitted byte, longer than megaTinyCore's 0.82 ms TCD0 millis tick. When two ticks fall inside one masked window only one is counted, so the clock loses about 15% of the time bytes are on the bus. Every module hears the same traffic and a later slot hears more of it, so the lag grows with slot position: it spreads replies apart and cannot make two of them meet, but a controller has to wait somewhat longer than the nominal window for the last slots (about 1.5 s extra for the 16th reply of an `A` batch). The v5's USART receive interrupt takes microseconds, so there its clock should keep time (not yet measured).

## Persistence and the EEPROM layout

Calibration and identity live in EEPROM so they survive power cycles and (with the correct fuse) reflashing.

| Addr | Size | Field |
|------|------|-------|
| 0x00 | 1 | Magic byte (layout version marker) |
| 0x01 | 2 | Home offset (steps from Hall trigger to flap 0) |
| 0x03 | 2 | Total steps per revolution |
| 0x05 | 1 | Module ID (255 = unprovisioned) |
| 0x06 | 1 | Auto-home flag |
| 0x07 | 2 | Saved step position (used when auto-home is off) |
| 0x09 | 1 | Saved flap index |
| 0x0A | 1 | Boot counter (diagnostics) |
| 0x0B | 1 | EEPROM health-check scratch byte |
| 0x0C | 128 | Flap map: 64 × `uint16_t` calibrated positions, `0xFFFF` = uncalibrated |
| 0x8C | 1 | Hall sensor active level (v30): `0`/`1`, `0xFF` = not yet auto-detected |
| 0x8D | 1 | Flap count (v31): `1`–`64`, `0xFF`/out-of-range = default 64 |
| 0x8E | 64 | Flap character set (v31): one byte per flap, `0xFF` in byte 0 = use the PROGMEM default |
| 0xCE | 1 | Bus rate (v37): index into `BUS_RATES`, `0xFF`/out-of-range = 9600; kept by `F` and a restore |

This layout has been stable since v6. The boot-counter and scratch bytes at `0x0A`/`0x0B` were reserved padding in the original layout and were put to use without moving any existing field; the Hall-polarity byte (`0x8C`, v30) and the flap-set fields (`0x8D`–`0xCD`, v31) sit in the previously-unused tail past the flap map. Only the magic byte has varied between firmware generations, and all known values are migrated automatically on first boot. A field a module has never written reads back as `0xFF`/`0xFFFF` and falls back to its compile-time default, so modules flashed from older firmware degrade gracefully (e.g. a pre-v31 module simply uses the default 64-flap set until the `N` command configures it).

EEPROM writes go through an `update`-style helper that reads first and only writes changed bytes, to spare the limited write-endurance of the cells. The helper also pulses the watchdog on every call: a full restore or factory reset on a fully calibrated module is roughly 300 back-to-back byte writes, close enough to the 2 s watchdog that a reset mid-restore (map cleared, half rewritten) was a real risk. A small write-read-verify check (using the scratch byte) backs the `eepromOk` field in the `Q` diagnostics; it costs two write cycles on that cell, so it runs on the first `Q` after boot and then at most hourly, with the cached result reported in between — a controller can poll `Q` freely without wearing the cell out.

Two details of the boot path protect against half-written state. On a blank or unrecognised chip the magic byte is written *last*, after every default field, so a power loss midway leaves "not initialised" rather than a valid magic over `0xFF` fields (which would, among other things, read as auto-home disabled). And the saved step position at `0x07` is read and written as the 2-byte field the layout defines; `currentStepPos` itself is a `long`, and writing it directly used to spill over the saved index and boot counter, then read those bytes back into the position so the restore-on-boot clamp rejected it every time. Calibration scalars loaded at boot or supplied by a restore go through one shared sanity clamp, so a garbled payload can never persist a zero-length revolution.

> **Brown-out detection:** the fuses enable BOD at 2.6 V in active mode. At 10 MHz the part needs 2.7 V; with BOD disabled it starts executing at the ~1.6 V power-on-reset threshold and keeps running down to it on power-off, and in that band flash and EEPROM reads are unreliable and a wild jump can trigger an EEPROM write. Every AVR datasheet names this as the cause of EEPROM corruption and BOD as the fix. Holding the chip in reset until the rail is good is what makes the boot-time magic-byte read trustworthy.

> **Reflashing:** preserving EEPROM across a UPDI flash requires the `EESAVE` fuse to be set. With PlatformIO that means `board_hardware.eesave = yes` plus running `pio run -t fuses` once per chip (the equivalent of the Arduino IDE's *Burn Bootloader*). Without it, each flash erases calibration and identity, and the module reverts to unprovisioned with default calibration.

## Memory strategy

SRAM is the scarcest resource. Two deliberate choices keep it under control:

- **No `String`, no heap.** All parsing and reply assembly use fixed `char` buffers sized to their worst case.
- **One shared work buffer.** The incoming restore payload (`mXW`) and the outgoing dump assembly (`d` / `A`) are both large but never needed at the same instant, so they share a single statically-allocated buffer. This reclaimed roughly 600 bytes and cleared the IDE's low-memory warning.

The per-call stack cost of the diagnostics is bounded too — for example, the mechanical test's per-rotation array is sized to the maximum requestable rotation count and lives only on the stack during the test.

**Flash is the binding constraint.** Since v35 the firmware shares the ATtiny1616's 16 KB with a 1 KB [bootloader](bootloader/README.md): it is linked at `0x0400` and, since v36, has 15,356 bytes (the last four hold the board tag, a reserved byte and the image CRC). The v4 build uses 14,749 of them (96.0%; v32 used 99% of the whole 16 KB), so new features have to be paid for by removing duplication elsewhere. The v5 build, with `UsartBus` instead of SoftwareSerial, uses 13,675, but a feature has to fit both. v35 made the room for the bootloader by replacing `strtol`/`atol` with `parseDecimal()`.

v33 recovered about 1.5 KB that way, and spent about 0.4 KB of it on checksums:
- the idle timeouts stopped being hand-copied twins of each command's terminator handling (they feed the parser a synthetic `\n`);
- the replies stopped using `snprintf` and Arduino's number printing, which took the ~1 KB printf library and its build flags out of the image.

The configurable flap set (v31), for instance, only fit after the repeated RS-485 transmit framing was factored into `txBegin`/`txEnd`/`sendLine`/`txReplyHeader`/`txNumField` (since v33 just `txBegin`/`txEnd`/`sendReply`), the dump assembly into `appendMsgId`/`appendFlapMap`, the flap-map erase into `clearFlapMap`, the `g` move into `gotoRawStep`, and the seven parameterless serial-number provisioning commands (`H`/`D`/`A`/`T`/`Q`/`M`/`F`) into a single shared parse state dispatched by a stored command letter. That is why the configured character set is read one byte at a time from EEPROM via `flapCharAt()` rather than mirrored into a RAM buffer — it saves both SRAM and the flash of the copy loops. `platformio.ini` builds with `-Os -flto`. Don't bring a `printf`-family call back: one call links the whole library again. When adding code, build and watch the `Flash:` figure, and look for a repeated sequence to factor before assuming a feature won't fit.

## Motion model

All movement is forward-only, in half-steps, through `advance(n)` — the single motion primitive. Each step pulses the watchdog, walks the half-step phase, and tracks the absolute step position, wrapping at one revolution. A Hall transition seen mid-move re-synchronises the absolute position to the known home location.

- **Homing** spins until the Hall sensor trips, then advances the stored home offset to land on flap 0. If the sensor never trips within a bounded search, homing fails honestly and marks the position unknown (forcing a re-home on the next move) rather than pretending to be homed.
- **Moving to a flap** computes the forward distance from the current position to the target (consulting the calibrated flap map where present, else an evenly-spaced estimate `index × totalSteps / flapCount`) and steps it, homing first if the current position is unknown. The valid index range is `0`–`flapCount−1`. Moving to a *character* (`-`) looks the byte up in the active flap set; a character not on the reel **homes** the module rather than doing nothing, giving a visible, predictable response.
- **Nudging** fine-tunes the home offset; a negative nudge is realised as a forward move of nearly a full revolution to the equivalent position, with the stored offset wrapped accordingly.
- **Calibration** measures the steps in one revolution by counting between Hall edges, sanity-checks the result, and stores it.

Every wait-for-sensor loop in the motion and calibration code is bounded by a safety counter, so a disconnected or stuck sensor can never cause an unbounded spin — the loop exits and the higher-level operation reports failure.

## Diagnostics subsystem

Three commands let a controller assess module health over the bus without physical inspection. They are designed to be run in order, because each depends on the previous being sound:

1. **`Q` — snapshot (no movement).** Reports reset cause, boot count, supply voltage, EEPROM health, current index and, since v33, four bus counters (receive overflows, broadcast replies sent, how many of those had to wait for the bus, and checksummed frames that failed their check). Fast and safe to poll. Check this first: an unexpected reset cause or a climbing boot count points to a module resetting in the field.
2. **`T` — Hall sensor self-test.** Steps one revolution and classifies the sensor: healthy, stuck active, dead/disconnected, multiple regions (noise), or inverted polarity. The mechanical test observes motion *through* this sensor, so the sensor must be proven healthy before the mechanical result can be trusted.
3. **`M` — mechanical self-test.** Drives the motor across several revolutions and reports per-rotation step counts plus summary statistics (min, max, spread) and gate observations. The spread and the raw per-rotation trend distinguish a one-off glitch from a progressive fault; the gate fields make a "no motion" result diagnosable (sensor never fired vs. reel under-rotated vs. parked on the magnet). The number of rotations is requestable (`m<id>M<n>`) for better statistics on rare intermittent faults.

A central design point: the mechanical test's "did it move?" check drives a **full** revolution and requires the sensor to see the magnet both enter and leave. An earlier quarter-revolution check produced false "no motion" results whenever the reel happened to start with the magnet far from the sensor — the motor turned correctly but the sensor never changed state within the short window. Reasoning about *what the sensor can observe*, not just *what the motor was told to do*, is the key to that part of the code.

## Extending the firmware

When adding features, preserve the two compatibility contracts:

- **Protocol:** add a new command letter, or append new fields to the *end* of an existing reply. Never move or repurpose an existing field's position — controllers parse by index. If a reply's last field is variable-length (like the flap map), think carefully before appending after it, because "the rest of the line" parsers will be affected. The v31 `A` dump shows the pattern: `:<flapCount>:<flapChars>` was appended *after* the variable-length map, and because the map contains no `:`, a controller can still locate the new fields by colon position while `<flapChars>` (which may contain `:`) is read as the final to-end-of-line field.
- **EEPROM:** add new fields after the existing layout (past the flap-set fields at `0x8E`+), and treat an unwritten value (`0xFF` / `0xFFFF`) as "unknown" so modules flashed from older firmware degrade gracefully.

Keep new wait-for-hardware loops bounded, pulse the watchdog inside any long motor move, and keep `PendingReply` (and any type used in a function signature) declared before its first use — the `.cpp` relies on the explicit forward-declaration block near the top rather than auto-generated prototypes. Watch the `Flash:` figure (see *Memory strategy*): if a change overflows, factor a repeated sequence rather than dropping the feature. Verify changes compile (`pio run`) and that braces balance before flashing.
