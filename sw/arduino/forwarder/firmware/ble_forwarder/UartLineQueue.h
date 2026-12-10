#pragma once

#include <stddef.h>
#include <stdint.h>
#include <string.h>

// Collect LF/CRLF-delimited lines and retain completed lines during BLE sends.
// A full queue drops the newest line; it never overwrites the active front.
template <size_t MaxLength, size_t QueueDepth>
class UartLineQueue {
public:
  enum class Result { Pending, Queued, TooLong, Full };

  Result push(uint8_t byte) {
    if (byte != '\n') {
      if (!overflow_) {
        if (partialLength_ < sizeof(partial_)) {
          partial_[partialLength_++] = byte;
        } else {
          overflow_ = true;
        }
      }
      return Result::Pending;
    }

    // The extra byte lets a maximum-length line end in CRLF as well as LF.
    size_t length = partialLength_;
    if (length > 0 && partial_[length - 1] == '\r') {
      --length;
    }
    Result result;
    if (overflow_ || length > MaxLength) {
      result = Result::TooLong;
    } else if (count_ == QueueDepth) {
      result = Result::Full;
    } else {
      const size_t tail = (head_ + count_) % QueueDepth;
      memcpy(lines_[tail], partial_, length);
      lengths_[tail] = length;
      ++count_;
      result = Result::Queued;
    }
    partialLength_ = 0;
    overflow_ = false;
    return result;
  }

  bool empty() const { return count_ == 0; }
  const uint8_t *front() const { return lines_[head_]; }
  size_t frontLength() const { return lengths_[head_]; }

  void clear() {
    dropPartial();
    head_ = 0;
    count_ = 0;
  }

  // Forget the line being received, keep the queued ones.
  void dropPartial() {
    partialLength_ = 0;
    overflow_ = false;
  }

  void pop() {
    if (!empty()) {
      head_ = (head_ + 1) % QueueDepth;
      --count_;
    }
  }

private:
  uint8_t partial_[MaxLength + 1] = {};
  size_t partialLength_ = 0;
  bool overflow_ = false;
  uint8_t lines_[QueueDepth][MaxLength] = {};
  size_t lengths_[QueueDepth] = {};
  size_t head_ = 0;
  size_t count_ = 0;
};
