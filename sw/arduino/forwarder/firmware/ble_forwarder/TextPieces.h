#pragma once

// The device's text stream, cut into pieces for DATA frames (payload kind
// device_text, PROTOCOL.md): queued UART lines, each followed by "\n", packed
// back to back. A piece may end inside a line; the next piece continues it.
// ``offset`` counts the bytes of the session's stream, so a receiver can tell
// a lost piece from a short one.

#include <stddef.h>
#include <stdint.h>
#include <string.h>

template <class Queue>
class TextPieces {
public:
  // Moves up to ``capacity`` bytes of the stream from ``lines`` into ``out``.
  size_t next(Queue &lines, uint8_t *out, size_t capacity) {
    size_t n = 0;
    while (n < capacity && !lines.empty()) {
      const size_t length = lines.frontLength();
      if (position_ < length) {
        const size_t left = length - position_;
        const size_t take = left < capacity - n ? left : capacity - n;
        memcpy(out + n, lines.front() + position_, take);
        n += take;
        position_ += take;
      }
      if (position_ == length) {
        if (n == capacity) {
          break;  // the newline goes first in the next piece
        }
        out[n++] = '\n';
        lines.pop();
        position_ = 0;
      }
    }
    offset_ += uint32_t(n);
    return n;
  }

  // Bytes of text that are not the stream's (the node's own "[i]" messages) go through here too.
  size_t text(const char *message, uint8_t *out, size_t capacity) {
    size_t n = strlen(message);
    n = n < capacity ? n : capacity;
    memcpy(out, message, n);
    offset_ += uint32_t(n);
    return n;
  }

  uint32_t offset() const { return offset_; }
  bool insideLine() const { return position_ > 0; }

  // A new session: the stream starts again at offset 0, between two lines.
  void restart() {
    offset_ = 0;
    position_ = 0;
  }

private:
  size_t position_ = 0;  // bytes of the front line already sent
  uint32_t offset_ = 0;  // of the next byte
};
