#pragma once

// The node's end of the kHEEP Calm end-to-end layer: checks commands, seals
// frames. A C++ port of kheep-calm's kheep/node/node.py (the reference) and of
// docs/SECURITY.md section 6 there; frame layouts in PROTOCOL.md here.
//
// No Arduino dependency (only rweather's Crypto library), so the host tests
// in tests/ run the very code the board runs. The board supplies a Host:
// the clock, the session salt, where sealed frames go, and how to run the
// commands the node does not run itself.
//
//   node frame:    version | type | seq (u32 LE) | [salt (8), OPEN only] | ciphertext | tag (16)
//                  nonce = salt || seq (LE); AAD = node_id || session_id || version || type || seq
//   command frame: version | 0x10 | session_id (8) | counter (u32 LE) | nonce (12) | ciphertext | tag
//                  AAD = node_id || version || 0x10 || session_id || salt || counter
//                  salt = the open session's, or 8 zero bytes for SESSION_START
//
// Checks on a command, in order (a failure ignores it silently):
//   1. its clear session_id picks the salt: the open session's -> its salt,
//      any other -> the zero salt; the tag must verify under K_cmd with it;
//   2. SESSION_START (and only it) must have verified with the zero salt;
//   3. any other command: its counter must exceed the last accepted one.

#include <stddef.h>
#include <stdint.h>
#include <string.h>

#include <ChaChaPoly.h>

#include "kheep_protocol.h"

class KheepNode {
public:
  // Largest frame either way. Node frames carry at most MAX_PLAINTEXT bytes of
  // plaintext; 512 bytes are 32 BLE chunks of 16 bytes.
  static const size_t MAX_FRAME = 512;
  static const size_t MAX_PLAINTEXT = MAX_FRAME - KHEEP_OPEN_HEADER_SIZE - KHEEP_TAG_SIZE;
  static const size_t TIME_SIZE = 4;    // node_time (u32 LE, ms) opens every plaintext
  static const size_t PREFIX_SIZE = 8;  // node_time || counter, in OPEN / REPLY / CLOSE
  static const size_t MAX_RESULT = 32;  // REPLY result bytes
  static const size_t MAX_COMMAND = MAX_FRAME - KHEEP_CMD_HEADER_SIZE - KHEEP_TAG_SIZE;

  enum class Ignored : uint8_t { None, Malformed, BadTag, WrongSalt, OldCounter };

  class Host {
  public:
    virtual ~Host() {}
    virtual uint32_t millis() = 0;
    // A salt that never repeats for these keys (a fresh random one per session).
    virtual void newSalt(uint8_t salt[KHEEP_SALT_SIZE]) = 0;
    // A sealed frame, to send in order. False if it cannot be kept: the
    // frame is lost (its seq is used up; the operator reports the gap).
    virtual bool emit(const uint8_t *frame, size_t length) = 0;
    // Run an accepted command other than SESSION_START / SESSION_STOP.
    // Returns its status and writes up to MAX_RESULT result bytes.
    virtual uint8_t execute(uint8_t opcode, const uint8_t *args, size_t length,
                            uint8_t *result, size_t *resultLength) = 0;
    // The session opened (true) or closed (false): the host resets what it forwards.
    virtual void sessionChanged(bool open) = 0;
  };

  KheepNode(const uint8_t *nodeId, const uint8_t *kData, const uint8_t *kCmd, Host &host)
      : nodeId_(nodeId), kData_(kData), kCmd_(kCmd), host_(host) {}

  bool open() const { return open_; }
  uint32_t nextSeq() const { return seq_; }

  // A whole command frame (reassembled from its BLE chunks).
  Ignored receive(const uint8_t *frame, size_t length) {
    if (length < KHEEP_CMD_HEADER_SIZE + KHEEP_TAG_SIZE ||
        length > KHEEP_CMD_HEADER_SIZE + MAX_COMMAND + KHEEP_TAG_SIZE ||
        frame[0] != KHEEP_VERSION || frame[1] != KHEEP_FRAME_CMD) {
      return Ignored::Malformed;
    }
    const uint8_t *sessionId = frame + 2;
    const uint32_t counter = readU32(frame + 2 + KHEEP_SESSION_ID_SIZE);
    const uint8_t *nonce = frame + 2 + KHEEP_SESSION_ID_SIZE + 4;
    const uint8_t *sealed = frame + KHEEP_CMD_HEADER_SIZE;
    const size_t textLength = length - KHEEP_CMD_HEADER_SIZE - KHEEP_TAG_SIZE;

    const bool own = open_ && memcmp(sessionId, sessionId_, KHEEP_SESSION_ID_SIZE) == 0;
    static const uint8_t ZERO_SALT[KHEEP_SALT_SIZE] = {0};
    const uint8_t *salt = own ? salt_ : ZERO_SALT;

    uint8_t aad[KHEEP_CMD_AAD_SIZE];
    memcpy(aad, nodeId_, KHEEP_NODE_ID_SIZE);
    aad[4] = KHEEP_VERSION;
    aad[5] = KHEEP_FRAME_CMD;
    memcpy(aad + 6, sessionId, KHEEP_SESSION_ID_SIZE);
    memcpy(aad + 14, salt, KHEEP_SALT_SIZE);
    writeU32(aad + 22, counter);

    uint8_t *plaintext = command_;  // a member: the loop's stack is small
    ChaChaPoly cipher;
    cipher.setKey(kCmd_, KHEEP_KEY_SIZE);
    cipher.setIV(nonce, KHEEP_NONCE_SIZE);
    cipher.addAuthData(aad, sizeof(aad));
    cipher.decrypt(plaintext, sealed, textLength);
    const bool authentic = cipher.checkTag(sealed + textLength, KHEEP_TAG_SIZE);
    cipher.clear();
    if (!authentic) {
      memset(command_, 0, sizeof(command_));  // never act on unverified bytes
      return Ignored::BadTag;
    }
    const bool isStart = textLength > 0 && plaintext[0] == KHEEP_OP_SESSION_START;
    if (isStart == own) {  // SESSION_START needs the zero salt, the rest the session's
      return Ignored::WrongSalt;
    }
    if (isStart) {
      start(sessionId, counter);
      return Ignored::None;
    }
    if (counter <= lastCounter_) {
      return Ignored::OldCounter;
    }
    lastCounter_ = counter;
    run(counter, plaintext, textLength);
    return Ignored::None;
  }

  // Seal a DATA frame: payload = kind || version || content. False without a
  // session, or if the payload is too long or the host cannot keep the frame.
  bool data(const uint8_t *payload, size_t length) {
    if (!open_ || TIME_SIZE + length > MAX_PLAINTEXT) {
      return false;
    }
    writeU32(text_, host_.millis());
    memcpy(text_ + TIME_SIZE, payload, length);
    return seal(KHEEP_FRAME_DATA, text_, TIME_SIZE + length);
  }

  // A reboot loses the session without CLOSE (nothing to do on the board: RAM is gone).
  void forget() {
    open_ = false;
    memset(salt_, 0, sizeof(salt_));
  }

  static uint32_t readU32(const uint8_t *p) {
    return uint32_t(p[0]) | (uint32_t(p[1]) << 8) | (uint32_t(p[2]) << 16) |
           (uint32_t(p[3]) << 24);
  }

  static void writeU32(uint8_t *p, uint32_t value) {
    p[0] = uint8_t(value);
    p[1] = uint8_t(value >> 8);
    p[2] = uint8_t(value >> 16);
    p[3] = uint8_t(value >> 24);
  }

private:
  void start(const uint8_t *sessionId, uint32_t counter) {
    if (open_) {
      close(counter, KHEEP_CLOSE_REPLACED);
    }
    memcpy(sessionId_, sessionId, KHEEP_SESSION_ID_SIZE);
    host_.newSalt(salt_);
    lastCounter_ = counter;
    seq_ = 0;
    open_ = true;
    host_.sessionChanged(true);
    uint8_t plaintext[PREFIX_SIZE];
    prefix(plaintext, counter);
    seal(KHEEP_FRAME_OPEN, plaintext, sizeof(plaintext));
  }

  void run(uint32_t counter, const uint8_t *plaintext, size_t length) {
    if (length == 0) {
      reply(counter, KHEEP_STATUS_BAD_ARGUMENT, nullptr, 0);
      return;
    }
    if (plaintext[0] == KHEEP_OP_SESSION_STOP) {
      close(counter, KHEEP_CLOSE_STOPPED);
      return;
    }
    uint8_t result[MAX_RESULT];
    size_t resultLength = 0;
    const uint8_t status =
        host_.execute(plaintext[0], plaintext + 1, length - 1, result, &resultLength);
    reply(counter, status, result, resultLength > MAX_RESULT ? MAX_RESULT : resultLength);
  }

  void reply(uint32_t counter, uint8_t status, const uint8_t *result, size_t length) {
    uint8_t plaintext[PREFIX_SIZE + 1 + MAX_RESULT];
    prefix(plaintext, counter);
    plaintext[PREFIX_SIZE] = status;
    if (length) {
      memcpy(plaintext + PREFIX_SIZE + 1, result, length);
    }
    seal(KHEEP_FRAME_REPLY, plaintext, PREFIX_SIZE + 1 + length);
  }

  void close(uint32_t counter, uint8_t reason) {
    uint8_t plaintext[PREFIX_SIZE + 1];
    prefix(plaintext, counter);
    plaintext[PREFIX_SIZE] = reason;
    seal(KHEEP_FRAME_CLOSE, plaintext, sizeof(plaintext));
    forget();
    host_.sessionChanged(false);
  }

  void prefix(uint8_t *plaintext, uint32_t counter) {
    writeU32(plaintext, host_.millis());
    writeU32(plaintext + 4, counter);
  }

  bool seal(uint8_t type, const uint8_t *plaintext, size_t length) {
    uint8_t *frame = frame_;
    size_t header = KHEEP_NODE_HEADER_SIZE;
    frame[0] = KHEEP_VERSION;
    frame[1] = type;
    writeU32(frame + 2, seq_);
    if (type == KHEEP_FRAME_OPEN) {
      memcpy(frame + header, salt_, KHEEP_SALT_SIZE);
      header += KHEEP_SALT_SIZE;
    }
    uint8_t nonce[KHEEP_NONCE_SIZE];
    memcpy(nonce, salt_, KHEEP_SALT_SIZE);
    writeU32(nonce + KHEEP_SALT_SIZE, seq_);
    uint8_t aad[KHEEP_NODE_AAD_SIZE];
    memcpy(aad, nodeId_, KHEEP_NODE_ID_SIZE);
    memcpy(aad + 4, sessionId_, KHEEP_SESSION_ID_SIZE);
    memcpy(aad + 12, frame, KHEEP_NODE_HEADER_SIZE);  // version || type || seq

    ChaChaPoly cipher;
    cipher.setKey(kData_, KHEEP_KEY_SIZE);
    cipher.setIV(nonce, KHEEP_NONCE_SIZE);
    cipher.addAuthData(aad, sizeof(aad));
    cipher.encrypt(frame + header, plaintext, length);
    cipher.computeTag(frame + header + length, KHEEP_TAG_SIZE);
    cipher.clear();
    ++seq_;  // used up even if the host cannot keep the frame: a nonce is never reused
    return host_.emit(frame, header + length + KHEEP_TAG_SIZE);
  }

  const uint8_t *nodeId_;
  const uint8_t *kData_;
  const uint8_t *kCmd_;
  Host &host_;
  bool open_ = false;
  uint8_t sessionId_[KHEEP_SESSION_ID_SIZE] = {0};
  uint8_t salt_[KHEEP_SALT_SIZE] = {0};
  uint32_t seq_ = 0;
  uint32_t lastCounter_ = 0;
  uint8_t command_[MAX_COMMAND] = {0};
  uint8_t text_[MAX_PLAINTEXT] = {0};
  uint8_t frame_[MAX_FRAME] = {0};
};
