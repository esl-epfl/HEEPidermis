# Encrypted Arduino → BLE → Python forwarder

For the **Arduino Nano 33 BLE Sense Rev2** and a Linux laptop with Bluetooth.
The Arduino receives newline-delimited strings on its **RX pin (500000 baud,
8N1)** using hardware DMA, encrypts each completed line using **ChaCha20-Poly1305**, and sends it
over BLE. Python authenticates and decrypts the message, then prints both the
encrypted bytes and decrypted text.

## Run

Once setup and flashing are complete:

```bash
.venv/bin/python receiver.py
```

The board advertises as `EncryptedUART`. As soon as the receiver subscribes,
the board sends a firmware version line, `[i] EncryptedUART FW <version>`, as
the first message of the session, then forwards a message whenever a UART line
ends in `\n`. Press **Ctrl+C** to stop. The onboard LED is on while subscribed.
USB supplies power; the receiver uses Bluetooth, not USB.

Example output (hex values change):

```text
Connected to EncryptedUART (...). Ctrl+C to stop.

[14:29:58] Encrypted (ciphertext + tag, hex): ...
Nonce (hex): ...
Decrypted: "[i] EncryptedUART FW 1.2"

[14:30:00] Encrypted (ciphertext + tag, hex): ...
Nonce (hex): ...
Decrypted: "temperature=23.5"
```

Useful options:

```bash
.venv/bin/python receiver.py --count 5          # Stop after five valid messages
.venv/bin/python receiver.py --raw              # Raw UART byte debugging
.venv/bin/python receiver.py --address AA:BB:CC:DD:EE:FF
.venv/bin/python receiver.py --help
```

The receiver automatically retries discovery and reconnects after a disconnect.
The `--address` option selects a specific board when more than one is nearby.

## Raw UART debugging

```bash
.venv/bin/python receiver.py --raw
```

This flag switches the **Arduino** to raw passthrough over BLE. Every received
byte is forwarded as-is, including CR/LF, NULs and invalid UTF-8. There is no
newline requirement, line-length check, trimming or encryption. Python displays
hex and an escaped byte-string representation, so even non-text bytes are
visible without executing terminal escape sequences. Raw mode needs no key file.

For example, receiving the bytes `41 00 ff 0d 0a` produces:

```text
Raw UART: 5 bytes (5 total)
Hex:  41 00 ff 0d 0a
Text: b'A\x00\xff\r\n'
```

BLE carries the stream in chunks of up to 20 bytes; those chunk boundaries have
no UART meaning. Raw mode uses a 4096-byte buffer in addition to the 8192-byte
DMA receive buffer, sends without the encrypted mode's 5 ms pacing, and reports
buffer-overflow byte counts over USB serial.
It is still limited by BLE throughput. `--count N` counts received chunks in
raw mode. Changing modes clears queued/partial input from the previous mode.
The board defaults to encrypted line mode on boot and after a raw connection
disconnects. Run without `--raw` to select encrypted line mode again. Raw
sessions also start fresh: raw bytes received before the subscription are
discarded, and the version line is encrypted-mode only, so raw output remains
exactly the UART byte stream.

UART remains **500000 baud, 8N1, RX pin** in both modes. Raw mode shows bytes
decoded by the UART peripheral, not the analog voltage or framing-error events.
A **1.2 V UART high is below the nRF52840's specified input-high threshold at
3.3 V**; use a suitable **1.2 V → 3.3 V logic-level translator** and a shared
ground for reliable reception. Software mode changes cannot fix that mismatch.
At 500000 baud each bit lasts only 2 microseconds; the level translator must
have fast enough edges. A simple saturated-transistor circuit with 10 kΩ
pull-ups is not guaranteed to work at this speed. Prefer a translator specified
for 1.2 V input and at least 500 kbit/s operation, such as the SN74AXC1T45.

## Set up / rebuild

```bash
./setup.sh
./flash.sh /dev/ttyACM0
.venv/bin/python receiver.py
```

`setup.sh` targets Linux x86-64 with Python 3.10+ and `curl`/`tar`. It installs:

- Arduino CLI 1.6.0 into `.tools/` if no CLI is available.
- Arduino Mbed OS Nano core 4.2.1 into the standard Arduino core cache.
- ArduinoBLE 1.4.1 and Crypto 0.4.0 into `.arduino/libraries/`.
- The pinned Python dependencies into `.venv/`.

It then provisions the key. Re-running setup/flash reuses that key.
`flash.sh` builds for `arduino:mbed_nano:nano33ble` and uploads over USB. You can
edit `firmware/ble_forwarder/ble_forwarder.ino` and re-run it.

If the serial port changes, find it with `.tools/arduino-cli board list`.
If discovery fails, check `bluetoothctl show` and enable the adapter using
`bluetoothctl power on`. Close other BLE clients connected to the board; this
project uses one receiver at a time. If uploading cannot enter the bootloader,
double-tap RESET and use the bootloader's serial port with `flash.sh`.

## Key provisioning

`provision_key.py` generates a cryptographically random 256-bit key and writes:

- `shared_key.hex`: loaded by Python, relative to the script's directory.
- `firmware/ble_forwarder/secrets.h`: compiled into the Arduino firmware.

Both files have owner-only permissions and are ignored by Git, along with build
artifacts containing the key. The key reaches the board as part of USB flashing;
it is never sent over BLE. BLE pairing is not required. The key is stored in the
firmware and laptop files, not in a secure element.

To change the key on both ends:

```bash
python3 provision_key.py --rotate
./flash.sh /dev/ttyACM0
```

Restart the receiver after rotating. A different key or a modified packet causes
authentication to fail; no plaintext is displayed for that packet.

## Wire format

Service UUID: `7e400001-b5a3-f393-e0a9-e50e24dcca9e`  
Encrypted notify characteristic: `7e400002-b5a3-f393-e0a9-e50e24dcca9e`  
Read/write mode characteristic: `7e400003-b5a3-f393-e0a9-e50e24dcca9e` (`0` = encrypted lines, `1` = raw bytes)  
Raw notify characteristic: `7e400004-b5a3-f393-e0a9-e50e24dcca9e`

Raw notifications contain only UART bytes. The format below applies to encrypted mode.

An encrypted frame is:

| Field | Bytes |
| --- | ---: |
| Version (`1`), authenticated as associated data | 1 |
| ChaCha20-Poly1305 nonce | 12 |
| Ciphertext, same length as the UTF-8 plaintext | 0–128 |
| Authentication tag | 16 |

The nRF52840 hardware RNG supplies a random 96-bit initial nonce on each boot.
The firmware increments it for every message, including failed transmissions,
and stops if it overflows. Nonces are public and accompany the ciphertext.
The receiver rejects repeated/backwards nonces within each connection; this
project does not maintain replay state across reconnects or receiver restarts.

Frames are split into notifications of at most **20 bytes**, compatible with
the minimum ATT MTU of 23:

```text
message ID (2 bytes, little-endian) | chunk index (1) | chunk count (1) | up to 16 frame bytes
```

Indices start at zero. Non-final chunks contain exactly 16 frame bytes.
Reassembly checks order, bounds and a three-second deadline. Decryption occurs
only after the complete frame arrives and the authentication tag verifies.
Missing/malformed frames are discarded; subsequent messages can still arrive.
There are no application-level delivery acknowledgements.

The GUI also checks nonce continuity across decrypted frames. A lost or
rejected frame discards the incomplete UART line through its next newline,
preventing concatenation of unrelated fragments. The forwarder treats UART
content as opaque bytes: the timed `S,@1,...` batches in
[`../../gui/PROTOCOL.md`](../../gui/PROTOCOL.md) need no Arduino reflash.
Those batches carry capture time and identity from `gui/iot`; the GUI can
preserve missing-batch gaps without consulting another signal source.

## UART input

- Connect the source's **TX → Arduino pin labelled RX**, and connect **GND → GND**.
- Use **3.3 V UART logic, 500000 baud, 8 data bits, no parity, 1 stop bit**.
  The Arduino TX pin is unused. The driver programs the nRF52840 baud register
  to `0x08000000` for exact 500000 baud: the Mbed 4.2.1 core otherwise rounds
  this request to 460800.
- Send UTF-8 text ending in **LF (`\n`)** or **CRLF (`\r\n`)**. For example,
  `temperature=23.5\n` arrives (decrypted) as `temperature=23.5` followed by a
  newline. Empty lines are forwarded too.
- A partial line waits for LF; there is no timer-based transmission.
- Lines can contain up to **13312 bytes**, excluding LF or CRLF. Longer lines
  are discarded in full, and parsing resumes after their terminating LF.
- A line longer than one frame's 128-byte plaintext capacity is split over
  several encrypted frames (at most 127 bytes each); the line's newline is
  re-added to the final frame. Receivers concatenate the decrypted stream
  and split it on newlines, so the original line is restored exactly.
- Up to **8 completed lines** are queued in RAM while BLE is busy within a
  session. They are forwarded in order once the receiver can take them.

## Fresh-session forwarding

Data is only forwarded during an active subscription session; a session
starts when the receiver subscribes and ends at disconnect, unsubscribe, or a
raw/encrypted mode change. At every session start the board discards
everything received before it — DMA backlog, queued and partial lines (in
line mode it resumes at the next newline), and raw bytes — so stale data
accumulated while disconnected is never replayed to a subscriber. Each
session's first message is the `[i] EncryptedUART FW <version>` line. Within
a session, buffering stays bounded (8 lines or the 4096-byte raw buffer) and
loss is reported over USB serial, including a cumulative count of bytes
dropped at session/mode boundaries. Raw mode has no line framing: fresh bytes
after the session starts are forwarded exactly, without newline discarding.
- Hardware DMA receives UART throughout BLE transmission. Encrypted frames
  use 5 ms pacing between notifications instead of the original 20 ms, and
  the board requests a 7.5–15 ms BLE connection interval. Sustained input must
  still fit the BLE link's throughput; a continuous fully utilized 500 kbaud
  stream is not guaranteed to fit this BLE protocol. There is no UART flow control.

`firmware/ble_forwarder/UartDmaRx.cpp` replaces the core's per-byte UART
interrupt buffering with two 4096-byte EasyDMA banks. A hardware counter
tracks incoming bytes so even short bursts can be forwarded without waiting
for a DMA bank to fill. This board-specific driver owns **UARTE1, TIMER4 and
one allocated PPI channel**; do not start `Serial1` alongside it. It uses the
same RX pin as `Serial1` (`PIN_SERIAL_RX`, nRF52840 P1.10).

`Serial` is USB-only diagnostic output, not the UART input. Connect a USB serial
monitor at 115200 to see cumulative counts of discarded oversized/queue-full
lines, buffer overflow bytes and UART hardware error events. USB diagnostic
baud is separate from the 500000-baud input. The firmware runs without a USB
serial monitor.

## Checks

```bash
.venv/bin/python -m unittest discover -s tests -v
c++ -std=c++11 -Wall -Wextra -Werror tests/test_uart_lines.cpp -o .tools/test_uart_lines
.tools/test_uart_lines
.venv/bin/python receiver.py --count 5
```

Python tests cover raw-mode negotiation and binary display, encrypted-mode
negotiation, boundary sizes, UTF-8, incorrect keys, tampered ciphertext,
nonce/tag changes, missing/duplicate fragments, timeouts and reassembly recovery.
The C++ tests cover UART delimiters, partial lines, length boundaries, overflow
recovery and queue order. For the last command, send five newline-terminated
lines into RX to check the full UART-to-BLE-to-Python path on real hardware.

Live validation at 500000 baud received 50 consecutive 14-field `R,...`
records in raw mode and another 50 in encrypted mode, with no malformed
records, reassembly/authentication failures or sequence gaps in either run.
