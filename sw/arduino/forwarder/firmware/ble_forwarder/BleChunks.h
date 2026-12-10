#pragma once

// Whole frames over 20-byte BLE writes / notifications (ATT MTU 23), both ways:
//
//   message_id (u16 LE) | index (u8) | count (u8) | up to 16 frame bytes
//
// Every chunk but the last carries exactly 16 bytes; chunks come in order.
// The same format as kheep-calm's gateway/links/chunks.py.

#include <stddef.h>
#include <stdint.h>
#include <string.h>

namespace chunks {

static const size_t HEADER = 4;
static const size_t DATA = 16;
static const size_t SIZE = HEADER + DATA;

inline uint8_t countFor(size_t frameLength) {
  return uint8_t((frameLength + DATA - 1) / DATA);
}

// Chunk ``index`` of ``frame``: writes it to ``out`` (SIZE bytes) and returns its length.
inline size_t make(const uint8_t *frame, size_t frameLength, uint16_t messageId, uint8_t index,
                   uint8_t *out) {
  const size_t offset = size_t(index) * DATA;
  const size_t remaining = frameLength - offset;
  const size_t count = remaining < DATA ? remaining : DATA;
  out[0] = uint8_t(messageId);
  out[1] = uint8_t(messageId >> 8);
  out[2] = index;
  out[3] = countFor(frameLength);
  memcpy(out + HEADER, frame + offset, count);
  return HEADER + count;
}

}  // namespace chunks

// Puts whole frames back together; a chunk out of place drops the frame being built.
template <size_t MaxFrame>
class ChunkReassembler {
public:
  enum class Result { Pending, Complete, Rejected };

  Result feed(const uint8_t *chunk, size_t length, uint32_t now) {
    if (length < chunks::HEADER + 1 || length > chunks::SIZE) {
      return reject();
    }
    const uint16_t id = uint16_t(chunk[0] | (chunk[1] << 8));
    const uint8_t index = chunk[2];
    const uint8_t count = chunk[3];
    const size_t data = length - chunks::HEADER;
    if (count == 0 || index >= count || size_t(count) * chunks::DATA > MaxFrame + chunks::DATA - 1 ||
        (index + 1 < count && data != chunks::DATA)) {
      return reject();
    }
    if (index == 0) {
      id_ = id;
      count_ = count;
      next_ = 0;
      length_ = 0;
      started_ = now;
      building_ = true;
    }
    if (!building_ || id != id_ || count != count_ || index != next_ ||
        now - started_ > TIMEOUT_MS || length_ + data > MaxFrame) {
      return reject();
    }
    memcpy(frame_ + length_, chunk + chunks::HEADER, data);
    length_ += data;
    ++next_;
    if (next_ < count_) {
      return Result::Pending;
    }
    building_ = false;
    return Result::Complete;
  }

  void reset() { building_ = false; }
  const uint8_t *frame() const { return frame_; }
  size_t length() const { return length_; }

private:
  static const uint32_t TIMEOUT_MS = 3000;

  Result reject() {
    building_ = false;
    return Result::Rejected;
  }

  uint8_t frame_[MaxFrame] = {0};
  size_t length_ = 0;
  uint16_t id_ = 0;
  uint8_t count_ = 0;
  uint8_t next_ = 0;
  uint32_t started_ = 0;
  bool building_ = false;
};

// Sealed frames waiting for BLE, in order. A frame stays at the front until
// every chunk of it was handed to the BLE stack.
template <size_t MaxFrame, size_t Depth>
class FrameOutbox {
public:
  bool push(const uint8_t *frame, size_t length) {
    if (count_ == Depth || length > MaxFrame) {
      return false;
    }
    const size_t tail = (head_ + count_) % Depth;
    memcpy(frames_[tail], frame, length);
    lengths_[tail] = length;
    ++count_;
    return true;
  }

  bool empty() const { return count_ == 0; }
  bool full() const { return count_ == Depth; }
  size_t size() const { return count_; }
  const uint8_t *front() const { return frames_[head_]; }
  size_t frontLength() const { return lengths_[head_]; }

  void pop() {
    if (count_) {
      head_ = (head_ + 1) % Depth;
      --count_;
    }
  }

private:
  uint8_t frames_[Depth][MaxFrame] = {};
  size_t lengths_[Depth] = {};
  size_t head_ = 0;
  size_t count_ = 0;
};
