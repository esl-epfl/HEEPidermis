#include <ArduinoBLE.h>
#include <ChaChaPoly.h>
#include <nrf.h>
#include "secrets.h"
#include "UartLineQueue.h"
#include "UartDmaRx.h"

// Keep these UUIDs and packet sizes in sync with protocol.py.
static const char SERVICE_UUID[] = "7e400001-b5a3-f393-e0a9-e50e24dcca9e";
static const char DATA_UUID[] = "7e400002-b5a3-f393-e0a9-e50e24dcca9e";
static const char MODE_UUID[] = "7e400003-b5a3-f393-e0a9-e50e24dcca9e";
static const char RAW_DATA_UUID[] = "7e400004-b5a3-f393-e0a9-e50e24dcca9e";
static const uint8_t MODE_ENCRYPTED = 0;
static const uint8_t MODE_RAW = 1;
static const uint8_t PROTOCOL_VERSION = 1;
// Reported to the host as the first message of every session, as an [i]
// informational line (see sw/gui/PROTOCOL.md). A macro so it can be
// concatenated into string literals.
#define FW_VERSION "1.2"
static const size_t MAX_PLAINTEXT = 128;
// Longest UART line kept in the queue. Lines longer than one frame's
// plaintext capacity are split over several encrypted frames by sendLine(),
// so this only bounds RAM (queue depth x MAX_LINE). The longest gui/iot line
// (an S packet of 2048 samples) is about 12.4 kB. Keep in sync with protocol.py.
static const size_t MAX_LINE = 13312;
static const size_t NONCE_SIZE = 12;
static const size_t TAG_SIZE = 16;
static const size_t CHUNK_SIZE = 16;  // 4-byte header + 16 bytes fits ATT MTU 23.
static const size_t UART_QUEUE_DEPTH = 8;
static const size_t RAW_BUFFER_SIZE = 4096;

BLEService forwarderService(SERVICE_UUID);
BLECharacteristic encryptedData(DATA_UUID, BLENotify, 20);
BLEByteCharacteristic uartMode(MODE_UUID, BLERead | BLEWrite);
BLECharacteristic rawData(RAW_DATA_UUID, BLENotify, 20);
uint8_t nextNonce[NONCE_SIZE];
uint16_t messageId = 0;

using UartQueue = UartLineQueue<MAX_LINE, UART_QUEUE_DEPTH>;
UartQueue uartLines;
uint32_t oversizedLines = 0;
uint32_t queueFullLines = 0;
bool rawMode = false;
uint8_t rawBuffer[RAW_BUFFER_SIZE];
size_t rawHead = 0;
size_t rawCount = 0;
uint32_t rawDroppedBytes = 0;
// Fresh-session forwarding state. A session starts when the receiver
// subscribes and ends at disconnect or unsubscribe; data received outside a
// session is never forwarded, so backlog cannot be replayed to a subscriber.
bool sessionActive = false;
// True while discarding a line that straddled a session/mode boundary, until
// its newline arrives. Raw mode has no line framing and never sets this.
bool discardToNewline = false;
bool sendVersionPending = false;
uint32_t staleBytes = 0;

// Drain and drop whatever the DMA banks still hold. Used at session/mode
// boundaries so bytes received before the boundary are never forwarded.
size_t flushDmaInput() {
  uint8_t scratch[256];
  size_t total = 0;
  while (true) {
    const size_t count = UartDmaRx::read(scratch, sizeof(scratch));
    if (count == 0) {
      break;
    }
    total += count;
  }
  return total;
}

void beginSession() {
  uartLines.clear();
  rawHead = 0;
  rawCount = 0;
  staleBytes += flushDmaInput();
  // A line may straddle the boundary: its beginning was already dropped with
  // the DMA backlog, so discard through the next newline instead of
  // forwarding a truncated line. Raw mode forwards every fresh byte exactly.
  discardToNewline = !rawMode;
  sendVersionPending = !rawMode;
  sessionActive = true;
}

void endSession() {
  uartLines.clear();  // never replay queued lines after a disconnect
  rawHead = 0;
  rawCount = 0;
  staleBytes += flushDmaInput();
  discardToNewline = !rawMode;
  sendVersionPending = false;
  sessionActive = false;
}

void setUartMode(bool enabled) {
  if (rawMode != enabled) {
    // Do not reinterpret previously queued/partial lines as raw bytes.
    uartLines.clear();
    rawHead = 0;
    rawCount = 0;
    staleBytes += flushDmaInput();
    // A partial line from the previous mode is meaningless in the new one;
    // line mode resumes at the next newline.
    discardToNewline = !enabled;
    rawMode = enabled;
  }
  uartMode.writeValue(rawMode ? MODE_RAW : MODE_ENCRYPTED);
}

void updateUartMode() {
  if (uartMode.written()) {
    const uint8_t requested = uartMode.value();
    if (requested == MODE_ENCRYPTED || requested == MODE_RAW) {
      setUartMode(requested == MODE_RAW);
    } else {
      uartMode.writeValue(rawMode ? MODE_RAW : MODE_ENCRYPTED);
    }
  }
  if (rawMode && !BLE.connected()) {
    setUartMode(false);
  }
}

void readUart() {
  // Bound each pass so continuous UART traffic cannot starve BLE polling.
  uint8_t input[256];
  const size_t count = UartDmaRx::read(input, sizeof(input));
  for (size_t i = 0; i < count; ++i) {
    const uint8_t byte = input[i];
    if (!sessionActive) {
      // Outside a session nothing is buffered for later: the next subscriber
      // must only see data that arrives after it subscribes.
      ++staleBytes;
      continue;
    }
    if (rawMode) {
      if (rawCount < RAW_BUFFER_SIZE) {
        rawBuffer[(rawHead + rawCount) % RAW_BUFFER_SIZE] = static_cast<uint8_t>(byte);
        ++rawCount;
      } else {
        ++rawDroppedBytes;
      }
      continue;
    }
    if (discardToNewline) {
      // Drop the rest of the line that straddled the session/mode boundary.
      if (byte == '\n') {
        discardToNewline = false;
      }
      continue;
    }
    const UartQueue::Result result = uartLines.push(static_cast<uint8_t>(byte));
    if (result == UartQueue::Result::TooLong) {
      ++oversizedLines;
    } else if (result == UartQueue::Result::Full) {
      ++queueFullLines;
    }
  }
}

void reportDroppedInput() {
  static unsigned long lastReport = 0;
  static uint32_t reportedOversized = 0;
  static uint32_t reportedFull = 0;
  static uint32_t reportedRaw = 0;
  static uint32_t reportedDma = 0;
  static uint32_t reportedErrors = 0;
  static uint32_t reportedStale = 0;
  if (Serial && millis() - lastReport >= 1000 &&
      (oversizedLines != reportedOversized || queueFullLines != reportedFull ||
       rawDroppedBytes != reportedRaw || UartDmaRx::droppedBytes() != reportedDma ||
       UartDmaRx::errorEvents() != reportedErrors || staleBytes != reportedStale)) {
    Serial.print("UART discarded lines: too long=");
    Serial.print(oversizedLines);
    Serial.print(", queue full=");
    Serial.print(queueFullLines);
    Serial.print("; raw buffer overflow bytes=");
    Serial.print(rawDroppedBytes);
    Serial.print("; DMA overflow bytes=");
    Serial.print(UartDmaRx::droppedBytes());
    Serial.print("; UART error events=");
    Serial.print(UartDmaRx::errorEvents());
    Serial.print("; stale bytes dropped at session/mode boundaries=");
    Serial.println(staleBytes);
    reportedOversized = oversizedLines;
    reportedFull = queueFullLines;
    reportedRaw = rawDroppedBytes;
    reportedDma = UartDmaRx::droppedBytes();
    reportedErrors = UartDmaRx::errorEvents();
    reportedStale = staleBytes;
    lastReport = millis();
  }
}

void fatalError(const char *message) {
  unsigned long lastReport = millis() - 1000;
  while (true) {
    if (Serial && millis() - lastReport >= 1000) {
      Serial.println(message);
      lastReport = millis();
    }
    digitalWrite(LED_BUILTIN, !digitalRead(LED_BUILTIN));
    delay(150);
  }
}

void seedNonce() {
  // Use the nRF52840 hardware RNG, never Arduino random() or analogRead().
  // Use the peripheral only BEFORE BLE owns it. This also avoids the Mbed
  // TRNG API's dependency on separately initialized CryptoCell platform state.
  NRF_RNG->TASKS_STOP = 1;
  NRF_RNG->SHORTS = 0;
  NRF_RNG->INTENCLR = RNG_INTENCLR_VALRDY_Msk;
  NRF_RNG->CONFIG = RNG_CONFIG_DERCEN_Enabled << RNG_CONFIG_DERCEN_Pos;
  NRF_RNG->EVENTS_VALRDY = 0;
  NRF_RNG->TASKS_START = 1;
  const unsigned long started = millis();
  for (size_t i = 0; i < sizeof(nextNonce); ++i) {
    while (NRF_RNG->EVENTS_VALRDY == 0) {
      if (millis() - started > 1000) {
        NRF_RNG->TASKS_STOP = 1;
        fatalError("Hardware random-number generator timed out.");
      }
      delay(1);
    }
    nextNonce[i] = static_cast<uint8_t>(NRF_RNG->VALUE);
    NRF_RNG->EVENTS_VALRDY = 0;
  }
  NRF_RNG->TASKS_STOP = 1;
  NRF_RNG->EVENTS_VALRDY = 0;
}

bool advanceNonce() {
  // A random 96-bit starting value on each boot, incremented as a big-endian
  // integer. Consume a nonce even if transmission later fails.
  for (int i = NONCE_SIZE - 1; i >= 0; --i) {
    if (++nextNonce[i] != 0) {
      return true;
    }
  }
  return false;
}

bool sendEncryptedMessage(const uint8_t *plaintext, size_t length) {
  if (rawMode || length > MAX_PLAINTEXT || !BLE.connected() || !encryptedData.subscribed()) {
    return false;
  }

  // Frame: version (authenticated AAD) | nonce | ciphertext | Poly1305 tag.
  uint8_t frame[1 + NONCE_SIZE + MAX_PLAINTEXT + TAG_SIZE];
  frame[0] = PROTOCOL_VERSION;
  memcpy(frame + 1, nextNonce, NONCE_SIZE);
  if (!advanceNonce()) {
    fatalError("Nonce space exhausted; restart the device.");
  }

  ChaChaPoly cipher;
  if (!cipher.setKey(SHARED_KEY, sizeof(SHARED_KEY)) || !cipher.setIV(frame + 1, NONCE_SIZE)) {
    fatalError("Cipher initialization failed.");
  }
  cipher.addAuthData(frame, 1);
  cipher.encrypt(frame + 1 + NONCE_SIZE, plaintext, length);
  cipher.computeTag(frame + 1 + NONCE_SIZE + length, TAG_SIZE);
  cipher.clear();

  const size_t frameLength = 1 + NONCE_SIZE + length + TAG_SIZE;
  const uint8_t chunkCount = (frameLength + CHUNK_SIZE - 1) / CHUNK_SIZE;
  const uint16_t id = messageId++;
  for (uint8_t index = 0; index < chunkCount; ++index) {
    readUart();
    BLE.poll();
    updateUartMode();
    if (rawMode || !BLE.connected() || !encryptedData.subscribed()) {
      return false;
    }
    const size_t offset = index * CHUNK_SIZE;
    const size_t remaining = frameLength - offset;
    const size_t count = remaining < CHUNK_SIZE ? remaining : CHUNK_SIZE;
    uint8_t chunk[20] = {uint8_t(id), uint8_t(id >> 8), index, chunkCount};
    memcpy(chunk + 4, frame + offset, count);
    if (!encryptedData.writeValue(chunk, count + 4)) {
      return false;
    }
    // Allow notifications to drain instead of overrunning the BLE controller.
    // DMA continues receiving while BLE is serviced. Five ms replaces the
    // original 20 ms delay to accommodate this source's stream of records.
    const unsigned long started = millis();
    while (millis() - started < 5) {
      readUart();
      BLE.poll();
      updateUartMode();
      if (rawMode || !BLE.connected() || !encryptedData.subscribed()) {
        return false;
      }
      delay(1);
    }
  }
  return true;
}

void beginUart() {
  if (!UartDmaRx::begin(static_cast<uint32_t>(digitalPinToPinName(PIN_SERIAL_RX)))) {
    fatalError("Could not initialize DMA UART at 500000 baud.");
  }
}

void sendRawBytes() {
  if (!rawMode || !BLE.connected() || !rawData.subscribed() || rawCount == 0) {
    return;
  }
  // Each notification is just the original UART bytes, without a protocol
  // header, encryption, text decoding, trimming or newline detection.
  uint8_t chunk[20];
  const size_t count = rawCount < sizeof(chunk) ? rawCount : sizeof(chunk);
  for (size_t i = 0; i < count; ++i) {
    chunk[i] = rawBuffer[(rawHead + i) % RAW_BUFFER_SIZE];
  }
  if (rawData.writeValue(chunk, count)) {
    rawHead = (rawHead + count) % RAW_BUFFER_SIZE;
    rawCount -= count;
  }
}

// Send one UART line, splitting it over several encrypted frames when it is
// longer than one frame's plaintext capacity. UartLineQueue strips the line's
// newline, so it is re-added to the final piece: the receiver concatenates
// the decrypted stream and splits it on newlines, and line boundaries
// survive the split.
void sendLine(const uint8_t *line, size_t length) {
  const size_t piece_capacity = MAX_PLAINTEXT - 1;  // Room for the newline.
  size_t offset = 0;
  while (offset < length) {
    const size_t available = length - offset;
    const size_t piece_size = piece_capacity < available ? piece_capacity : available;
    uint8_t piece[MAX_PLAINTEXT];
    memcpy(piece, line + offset, piece_size);
    const bool last = offset + piece_size >= length;
    size_t count = piece_size;
    if (last) {
      piece[count++] = '\n';
    }
    if (!sendEncryptedMessage(piece, count)) {
      if (offset > 0) {
        // Earlier pieces were already delivered: retrying the whole line
        // would duplicate them. Drop the line and flush the receiver's
        // partial line with a bare newline so it shows up as a parse error
        // instead of corrupting the next line.
        uartLines.pop();
        const uint8_t newline = '\n';
        sendEncryptedMessage(&newline, 1);
      }
      return;  // First piece failed: keep the line and retry it whole.
    }
    offset += count;
  }
  uartLines.pop();
}

void setup() {
  pinMode(LED_BUILTIN, OUTPUT);
  Serial.begin(115200);
  // Do not wait for a USB serial monitor; the board can run on USB power alone.
  seedNonce();
  if (!BLE.begin()) {
    fatalError("BLE initialization failed.");
  }
  BLE.setLocalName("EncryptedUART");
  BLE.setDeviceName("EncryptedUART");
  BLE.setConnectionInterval(6, 12);  // Request 7.5-15 ms intervals.
  BLE.setAdvertisedService(forwarderService);
  forwarderService.addCharacteristic(encryptedData);
  forwarderService.addCharacteristic(uartMode);
  forwarderService.addCharacteristic(rawData);
  BLE.addService(forwarderService);
  uartMode.writeValue(MODE_ENCRYPTED);
  if (!BLE.advertise()) {
    fatalError("BLE advertising failed.");
  }
  beginUart();
  if (Serial) {
    Serial.print("EncryptedUART ready (FW " FW_VERSION "): RX DMA 500000 8N1; "
                 "receiver.py --raw selects byte passthrough.\n");
  }
}

void loop() {
  BLE.poll();
  updateUartMode();
  readUart();
  const bool subscribed = BLE.connected() &&
                          (rawMode ? rawData.subscribed() : encryptedData.subscribed());
  digitalWrite(LED_BUILTIN, subscribed ? HIGH : LOW);

  // A subscription change starts a fresh session; nothing received before it
  // (DMA backlog, queued or partial lines, raw bytes) is ever forwarded.
  if (subscribed && !sessionActive) {
    beginSession();
  } else if (!subscribed && sessionActive) {
    endSession();
  }

  // First message of every session: the firmware version, as an [i]
  // informational line. Failed sends are retried before any data line.
  if (subscribed && sendVersionPending) {
    const char version[] = "[i] EncryptedUART FW " FW_VERSION "\n";
    if (sendEncryptedMessage(reinterpret_cast<const uint8_t *>(version), strlen(version))) {
      sendVersionPending = false;
    }
  }

  if (rawMode) {
    sendRawBytes();
  } else if (subscribed && !sendVersionPending && !uartLines.empty()) {
    sendLine(uartLines.front(), uartLines.frontLength());
  }
  reportDroppedInput();
  delay(1);
}
