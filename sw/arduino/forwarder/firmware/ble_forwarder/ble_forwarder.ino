// kHEEP node: the Arduino Nano 33 BLE in front of the HEEPidermis.
//
// It is one end of the kHEEP Calm end-to-end layer (kheep-calm docs/SECURITY.md
// section 6): it opens sessions, checks every command, and seals every frame
// it sends with the node's keys (kheep_keys.h, made by kHEEP Calm's
// provisioning). What it forwards is the HEEPidermis' own UART output, as
// DATA frames of kind device_text: it never parses the packets, so the
// device can change them without a new firmware here. See PROTOCOL.md.
//
// BLE: one service, two characteristics, 20-byte chunks (BleChunks.h):
//   DATA     notify  node frames (OPEN, DATA, REPLY, CLOSE)
//   COMMAND  write   command frames, checked with K_cmd before anything runs
//
// Commands the node runs itself: SESSION_START / SESSION_STOP (KheepNode.h),
// START / STOP (forward the UART or not), READY. Commands for the HEEPidermis
// (opcodes 0x10-0x7F, but SET_BLE) cannot reach it from here (UART TX is not
// wired): the node checks them and answers OK ("accepted"), and its host (the
// HEEPidermis GUI, which holds the session's keys) runs them over JTAG.

#include <ArduinoBLE.h>
#include <ChaCha.h>
#include <nrf.h>

#include "kheep_keys.h"  // NODE_ID, K_DATA, K_CMD: secret, from provision_key.py
#include "kheep_protocol.h"
#include "BleChunks.h"
#include "KheepNode.h"
#include "TextPieces.h"
#include "UartDmaRx.h"
#include "UartLineQueue.h"

// Keep in sync with protocol.py.
static const char SERVICE_UUID[] = "7e400001-b5a3-f393-e0a9-e50e24dcca9e";
static const char DATA_UUID[] = "7e400002-b5a3-f393-e0a9-e50e24dcca9e";
static const char COMMAND_UUID[] = "7e400005-b5a3-f393-e0a9-e50e24dcca9e";
// Macros, so they can be joined into string literals.
#define FW_VERSION "2.0"
#define DEVICE_NAME "kHEEP node"

// Longest UART line kept (an S packet of 2048 samples is about 12.4 kB).
static const size_t MAX_LINE = 13312;
static const size_t UART_QUEUE_DEPTH = 8;
static const size_t OUTBOX_DEPTH = 6;
static const unsigned long CHUNK_GAP_MS = 5;  // lets notifications drain from the BLE controller
static const uint8_t DEVICE_TEXT_HEAD = 2 + 4;  // kind, version, offset (u32 LE)
static const size_t PIECE_CAPACITY =
    KheepNode::MAX_PLAINTEXT - KheepNode::TIME_SIZE - DEVICE_TEXT_HEAD;
static const uint8_t BATTERY_PERCENT = 100;  // no battery gauge on this board: always "full"

BLEService nodeService(SERVICE_UUID);
BLECharacteristic dataCharacteristic(DATA_UUID, BLENotify, chunks::SIZE);
BLECharacteristic commandCharacteristic(COMMAND_UUID, BLEWrite | BLEWriteWithoutResponse,
                                        chunks::SIZE);

using UartQueue = UartLineQueue<MAX_LINE, UART_QUEUE_DEPTH>;
UartQueue uartLines;
TextPieces<UartQueue> pieces;
FrameOutbox<KheepNode::MAX_FRAME, OUTBOX_DEPTH> outbox;
ChunkReassembler<KheepNode::MAX_FRAME> commandChunks;
uint8_t pendingCommand[KheepNode::MAX_FRAME];
size_t pendingCommandLength = 0;  // 0: none waiting

bool measuring = false;         // START .. STOP: the UART is forwarded
bool discardToNewline = true;   // the partial line at a START or a session change is dropped
bool infoPending = false;       // the node's "[i]" line, first in the stream after START
uint16_t messageId = 0;
uint8_t chunkIndex = 0;         // next chunk of the outbox's front frame
unsigned long lastChunkAt = 0;

uint8_t saltSeed[32];           // from the hardware RNG at boot; salts are ChaCha20(seed, n)
uint64_t saltCounter = 0;

uint32_t oversizedLines = 0, queueFullLines = 0, staleBytes = 0, lostFrames = 0;
uint32_t ignoredCommands = 0, rejectedChunks = 0;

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

// Use the nRF52840 hardware RNG only BEFORE BLE owns it (the BLE stack uses
// the peripheral too), never Arduino random() or analogRead().
void seedSalts() {
  NRF_RNG->TASKS_STOP = 1;
  NRF_RNG->SHORTS = 0;
  NRF_RNG->INTENCLR = RNG_INTENCLR_VALRDY_Msk;
  NRF_RNG->CONFIG = RNG_CONFIG_DERCEN_Enabled << RNG_CONFIG_DERCEN_Pos;
  NRF_RNG->EVENTS_VALRDY = 0;
  NRF_RNG->TASKS_START = 1;
  const unsigned long started = millis();
  for (size_t i = 0; i < sizeof(saltSeed); ++i) {
    while (NRF_RNG->EVENTS_VALRDY == 0) {
      if (millis() - started > 1000) {
        NRF_RNG->TASKS_STOP = 1;
        fatalError("Hardware random-number generator timed out.");
      }
      delay(1);
    }
    saltSeed[i] = static_cast<uint8_t>(NRF_RNG->VALUE);
    NRF_RNG->EVENTS_VALRDY = 0;
  }
  NRF_RNG->TASKS_STOP = 1;
  NRF_RNG->EVENTS_VALRDY = 0;
}

size_t flushDmaInput() {
  uint8_t scratch[256];
  size_t total = 0;
  size_t count;
  while ((count = UartDmaRx::read(scratch, sizeof(scratch))) != 0) {
    total += count;
  }
  return total;
}

// A new session: its stream starts empty, at offset 0, between two lines.
void restartForwarding() {
  uartLines.clear();
  pieces.restart();
  staleBytes += flushDmaInput();
  discardToNewline = true;
}

// START: bytes received while stopped are never sent; lines queued before the
// STOP still are (they belong to the stream), and the line cut by STOP is dropped.
void resumeForwarding() {
  uartLines.dropPartial();
  staleBytes += flushDmaInput();
  discardToNewline = true;
}

class Board : public KheepNode::Host {
public:
  uint32_t millis() override { return ::millis(); }

  void newSalt(uint8_t salt[KHEEP_SALT_SIZE]) override {
    uint8_t iv[8];
    for (size_t i = 0; i < sizeof(iv); ++i) {
      iv[i] = uint8_t(saltCounter >> (8 * i));
    }
    ++saltCounter;
    const uint8_t zeros[KHEEP_SALT_SIZE] = {0};
    ChaCha keystream;
    keystream.setKey(saltSeed, sizeof(saltSeed));
    keystream.setIV(iv, sizeof(iv));
    keystream.encrypt(salt, zeros, KHEEP_SALT_SIZE);
    keystream.clear();
  }

  bool emit(const uint8_t *frame, size_t length) override {
    if (outbox.push(frame, length)) {
      return true;
    }
    ++lostFrames;
    return false;
  }

  uint8_t execute(uint8_t opcode, const uint8_t *args, size_t length, uint8_t *result,
                  size_t *resultLength) override {
    switch (opcode) {
      case KHEEP_OP_START:
        if (length) return KHEEP_STATUS_BAD_ARGUMENT;
        if (!measuring) {
          measuring = true;
          resumeForwarding();
          infoPending = true;
        }
        return KHEEP_STATUS_OK;
      case KHEEP_OP_STOP:
        if (length) return KHEEP_STATUS_BAD_ARGUMENT;
        measuring = false;
        return KHEEP_STATUS_OK;
      case KHEEP_OP_READY:
        if (length) return KHEEP_STATUS_BAD_ARGUMENT;
        result[0] = measuring ? 1 : 0;
        result[1] = BATTERY_PERCENT;
        *resultLength = 2;
        return KHEEP_STATUS_OK;
      case KHEEP_OP_SET_BLE:
        // ArduinoBLE cannot change the parameters of an open connection.
        return KHEEP_STATUS_FAILED;
      default:
        // For the HEEPidermis: its host runs it (see the top of this file).
        return opcode >= 0x10 && opcode <= 0x7F ? KHEEP_STATUS_OK : KHEEP_STATUS_UNKNOWN_COMMAND;
    }
  }

  void sessionChanged(bool) override {
    measuring = false;  // a new session waits for its START
    infoPending = false;
    restartForwarding();
  }
};

Board board;
KheepNode node(NODE_ID, K_DATA, K_CMD, board);

void onCommandChunk(BLEDevice, BLECharacteristic characteristic) {
  using Result = ChunkReassembler<KheepNode::MAX_FRAME>::Result;
  const Result result = commandChunks.feed(characteristic.value(), characteristic.valueLength(),
                                           millis());
  if (result == Result::Rejected) {
    ++rejectedChunks;
  } else if (result == Result::Complete) {
    if (pendingCommandLength == 0) {  // one at a time; the operator waits for each answer
      memcpy(pendingCommand, commandChunks.frame(), commandChunks.length());
      pendingCommandLength = commandChunks.length();
    } else {
      ++ignoredCommands;
    }
  }
}

void readUart() {
  // Bounded per pass so a busy UART cannot starve BLE polling.
  uint8_t input[256];
  const size_t count = UartDmaRx::read(input, sizeof(input));
  for (size_t i = 0; i < count; ++i) {
    const uint8_t byte = input[i];
    if (!measuring) {
      ++staleBytes;  // nothing is kept for later outside START .. STOP
      continue;
    }
    if (discardToNewline) {
      discardToNewline = byte != '\n';
      continue;
    }
    const UartQueue::Result result = uartLines.push(byte);
    if (result == UartQueue::Result::TooLong) {
      ++oversizedLines;
    } else if (result == UartQueue::Result::Full) {
      ++queueFullLines;  // a whole line: the stream itself stays intact
    }
  }
}

bool linkReady() {
  return BLE.connected() && dataCharacteristic.subscribed();
}

// The next piece of text, sealed into a DATA frame, while the outbox has room.
// Only while connected: lines wait in the UART queue meanwhile. After STOP,
// what is queued is still sent (readUart keeps nothing new).
void sealText() {
  if (!node.open() || !linkReady() || outbox.full()) {
    return;
  }
  uint8_t payload[DEVICE_TEXT_HEAD + PIECE_CAPACITY];
  payload[0] = KHEEP_KIND_DEVICE_TEXT;
  payload[1] = KHEEP_DEVICE_TEXT_VERSION;
  KheepNode::writeU32(payload + 2, pieces.offset());
  size_t length;
  if (infoPending && !pieces.insideLine()) {
    length = pieces.text("[i] " DEVICE_NAME " FW " FW_VERSION ": forwarding\n",
                         payload + DEVICE_TEXT_HEAD, PIECE_CAPACITY);
    infoPending = false;
  } else {
    length = pieces.next(uartLines, payload + DEVICE_TEXT_HEAD, PIECE_CAPACITY);
  }
  if (length) {
    node.data(payload, DEVICE_TEXT_HEAD + length);
  }
}

// One chunk of the outbox's front frame, if the gap since the last one is over.
void pumpOutbox() {
  if (!linkReady()) {
    chunkIndex = 0;  // a frame cut by a disconnect is sent again whole
    return;
  }
  if (outbox.empty() || millis() - lastChunkAt < CHUNK_GAP_MS) {
    return;
  }
  uint8_t chunk[chunks::SIZE];
  const size_t length =
      chunks::make(outbox.front(), outbox.frontLength(), messageId, chunkIndex, chunk);
  if (!dataCharacteristic.writeValue(chunk, length)) {
    return;  // the controller is busy: the same chunk again next time
  }
  lastChunkAt = millis();
  if (++chunkIndex == chunks::countFor(outbox.frontLength())) {
    outbox.pop();
    chunkIndex = 0;
    ++messageId;
  }
}

void runCommand() {
  if (pendingCommandLength == 0) {
    return;
  }
  if (node.receive(pendingCommand, pendingCommandLength) != KheepNode::Ignored::None) {
    ++ignoredCommands;  // silently: the sender learns nothing
  }
  pendingCommandLength = 0;
}

void reportCounters() {
  static unsigned long lastReport = 0;
  static uint32_t reported = 0;
  const uint32_t sum = oversizedLines + queueFullLines + lostFrames + ignoredCommands +
                       rejectedChunks + UartDmaRx::droppedBytes() + UartDmaRx::errorEvents();
  if (Serial && sum != reported && millis() - lastReport >= 1000) {
    Serial.print("lines too long=");
    Serial.print(oversizedLines);
    Serial.print(", queue full=");
    Serial.print(queueFullLines);
    Serial.print("; frames lost=");
    Serial.print(lostFrames);
    Serial.print("; commands ignored=");
    Serial.print(ignoredCommands);
    Serial.print(", chunks rejected=");
    Serial.print(rejectedChunks);
    Serial.print("; DMA overflow bytes=");
    Serial.print(UartDmaRx::droppedBytes());
    Serial.print(", UART errors=");
    Serial.print(UartDmaRx::errorEvents());
    Serial.print("; stale bytes=");
    Serial.println(staleBytes);
    reported = sum;
    lastReport = millis();
  }
}

void setup() {
  pinMode(LED_BUILTIN, OUTPUT);
  Serial.begin(115200);  // diagnostics only; the board runs without a monitor
  seedSalts();
  if (!BLE.begin()) {
    fatalError("BLE initialization failed.");
  }
  BLE.setLocalName(DEVICE_NAME);
  BLE.setDeviceName(DEVICE_NAME);
  BLE.setConnectionInterval(6, 12);  // 7.5-15 ms
  BLE.setAdvertisedService(nodeService);
  nodeService.addCharacteristic(dataCharacteristic);
  nodeService.addCharacteristic(commandCharacteristic);
  commandCharacteristic.setEventHandler(BLEWritten, onCommandChunk);
  BLE.addService(nodeService);
  if (!BLE.advertise()) {
    fatalError("BLE advertising failed.");
  }
  if (!UartDmaRx::begin(static_cast<uint32_t>(digitalPinToPinName(PIN_SERIAL_RX)))) {
    fatalError("Could not initialize DMA UART at 500000 baud.");
  }
  if (Serial) {
    Serial.print(DEVICE_NAME " FW " FW_VERSION ", node " KHEEP_NODE_ID_HEX
                 ": UART RX 500000 8N1, waiting for SESSION_START\n");
  }
}

void loop() {
  BLE.poll();  // runs onCommandChunk for every write
  if (!BLE.connected()) {
    commandChunks.reset();
  }
  readUart();
  runCommand();
  sealText();
  pumpOutbox();
  digitalWrite(LED_BUILTIN, linkReady() && node.open() ? HIGH : LOW);
  reportCounters();
  delay(1);
}
