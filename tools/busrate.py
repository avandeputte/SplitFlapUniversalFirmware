#!/usr/bin/env python3
"""Change the bus rate of a wall of v5 split-flap modules (v37+, README → B).

    python3 tools/busrate.py PORT 115200 --id 3 --id 4 --id 5
    python3 tools/busrate.py PORT 9600 --from 115200 --id 3 --id 4 --id 5
    python3 tools/busrate.py PORT 57600 --reset --id 3 --id 4 --id 5

PORT is a USB-RS485 adapter on the modules' bus, with nothing else talking
(unplug the gateway).  Name every module on the bus: a rate only works if the
whole bus uses it, so the tool refuses unless every one of them is a v5 board
with v37 or later.  Leave the reels still while it runs: a module that is busy
turning parses the switch late and can miss the frame that confirms it.

--from R  the rate the wall is at now (default 9600)
--reset   first talk at 9600 for 4 s.  Every module at another rate hears
          framing errors and drops back to 9600 by itself, so the wall is at
          9600 whatever state it was in; the switch then starts from there.

The procedure, which a gateway follows the same way:
 1. At the current rate, ask each module for 'v': it must report board 5 and
    version 37 or later.
 2. Send ~<CRC>m*B<rate>.  Every module switches, on trial.
 3. Switch the port, and send m*v999: a broadcast that no module answers, but
    every module that switched hears at its new rate, which confirms and saves
    the rate.
 4. Ask each module m<id>B; the reply B:<rate> at the new rate means done.
 5. A module that does not answer is at the old rate 10 s after step 2 (its
    trial ended, or it never switched), or at 9600 if it heard 2 s of the new
    rate meanwhile.  There, send it m<id>B<rate>, which it answers before
    switching, and confirm it at the new rate with m<id>B.  Keep each exchange
    at another rate short and follow it with a line at the new rate: modules
    drop back to 9600 only after 2 s of nothing but another rate.  Up to 3
    tries.

Needs pyserial: pip install pyserial
"""
import argparse
import binascii
import re
import sys
import time

try:
    import serial
except ImportError:
    sys.exit('pyserial is needed: pip install pyserial')

RATES = (9600, 19200, 38400, 57600, 115200)
TRIAL = 10.0                      # BUS_TRIAL_MS
REPLY_WAIT = 0.25                 # a direct reply starts ~30 ms after the frame
RESET_TIME = 4.0                  # > FERR_QUIET_MS, with plenty of bytes


def crc16(data):
    return binascii.crc_hqx(bytes(data), 0xFFFF)    # CRC-16/CCITT-FALSE


class Bus:
    def __init__(self, port, rate):
        self.s = serial.Serial(port, rate, timeout=0.02)
        self.done_at = time.time()

    def rate(self, rate):
        self.idle(0.005)
        self.s.baudrate = rate

    def idle(self, gap):
        """Wait until `gap` seconds after the last byte sent is on the wire."""
        delay = self.done_at + gap - time.time()
        if delay > 0:
            time.sleep(delay)

    def send(self, text, checksum=False):
        body = text.encode()
        line = (b'~%04X' % crc16(body) if checksum else b'') + body + b'\n'
        self.idle(0.02)
        self.s.reset_input_buffer()               # also an adapter's echo of earlier frames
        start = time.time()
        self.s.write(line)
        self.done_at = start + len(line) * 10 / self.s.baudrate

    def reply(self, pattern, wait=REPLY_WAIT):
        """The first line matching `pattern` until `wait` s after the frame, or None.
        A checksummed reply must check out."""
        end, rx = self.done_at + wait, b''
        while time.time() < end:
            rx += self.s.read(256)
            while b'\n' in rx:
                line, rx = rx.split(b'\n', 1)
                line = line.strip().decode('ascii', 'replace')
                if line.startswith('~'):
                    if len(line) < 5 or line[1:5].upper() != '%04X' % crc16(line[5:].encode()):
                        continue
                    line = line[5:]
                m = re.match(pattern, line)
                if m:
                    return m
        return None


def ask_rate(bus, mid):
    """The rate module mid reports for m<id>B, or None."""
    bus.send(f'm{mid}B')
    m = bus.reply(rf'^m0*{mid}B:(\d+)$')
    return int(m.group(1)) if m else None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('port')
    ap.add_argument('rate', type=int, choices=RATES)
    ap.add_argument('--id', type=int, action='append', required=True, help='a module on the bus')
    ap.add_argument('--from', dest='old', type=int, choices=RATES, default=9600,
                    help='the rate the wall is at now (default 9600)')
    ap.add_argument('--reset', action='store_true', help='bring the wall to 9600 first')
    args = ap.parse_args()
    ids, new = args.id, args.rate
    old = 9600 if args.reset else args.old
    bus = Bus(args.port, old)

    if args.reset:
        print(f'At 9600 for {RESET_TIME:.0f} s: every module drops back to 9600')
        end = time.time() + RESET_TIME
        while time.time() < end:
            bus.send('m*v999')                    # a broadcast that nobody answers
            bus.idle(0.05)

    print(f'Checking the modules at {old}')
    bad = []
    for mid in ids:
        bus.send(f'm{mid}v')
        m = bus.reply(rf'^m0*{mid}v:(\d+):\d+:[0-9A-F]+(?::(\d))?$')
        if not m:
            bad.append(f'module {mid} does not answer at {old}')
        elif int(m.group(1)) < 37 or m.group(2) != '5':
            bad.append(f'module {mid} is v{m.group(1)} on board v{m.group(2) or 4}')
        else:
            print(f'  module {mid}: v{m.group(1)}, board v5')
    if bad:
        sys.exit('Nothing changed: ' + '; '.join(bad) + '.  Every module on the bus must be a '
                 'v5 board with v37 or later (--reset if the wall may be at another rate).')
    if new == old:
        sys.exit(f'The wall is at {old} already.')

    print(f'Switching to {new}')
    bus.send(f'm*B{new}', checksum=True)
    started = bus.done_at
    bus.rate(new)
    bus.send('m*v999')                            # confirms every module that switched
    todo = [mid for mid in ids if ask_rate(bus, mid) != new]

    # One module at a time, each exchange at the old rate kept short and followed
    # at once by a line at the new rate: the modules already there then never
    # hear 2 s of traffic at another rate, which would bring them back to 9600.
    # A module that is not at the old rate may have dropped to 9600 meanwhile.
    for attempt in range(1, 4):
        if not todo:
            break
        print(f'  not at {new} yet: {todo}; retry {attempt}')
        bus.idle(max(0.0, started + TRIAL + 0.5 - bus.done_at))     # their trials are over
        left = []
        for mid in todo:
            for r in dict.fromkeys((old, 9600)):
                bus.rate(r)
                bus.send(f'm{mid}B{new}', checksum=True)
                if bus.reply(rf'^m0*{mid}B:{new}$'):
                    break
            else:
                print(f'  module {mid} does not answer at {old}' + ('' if old == 9600 else ' or 9600'))
            bus.rate(new)
            if ask_rate(bus, mid) != new:         # confirms it, and is the line at the new rate
                left.append(mid)
            started = bus.done_at
        todo = left

    if todo:
        sys.exit(f'Modules {todo} are not at {new}.  The others are.  Run again with --reset '
                 f'to bring the whole wall to 9600 and start over.')
    print(f'Done: every module is at {new}, saved.  Set the gateway to {new}.')


if __name__ == '__main__':
    main()
