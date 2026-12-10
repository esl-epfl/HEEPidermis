// Host tests of the firmware's text pieces and BLE chunks (no crypto, no Arduino).
//   c++ -std=c++11 -Wall -Wextra -Werror tests/test_node_core.cpp -o .tools/test_node_core

#include "../firmware/ble_forwarder/BleChunks.h"
#include "../firmware/ble_forwarder/TextPieces.h"
#include "../firmware/ble_forwarder/UartLineQueue.h"

#include <cassert>
#include <iostream>
#include <string>

using Queue = UartLineQueue<64, 4>;

static void push(Queue &queue, const std::string &text) {
  for (unsigned char byte : text) queue.push(byte);
}

static std::string piece(TextPieces<Queue> &pieces, Queue &queue, size_t capacity) {
  uint8_t out[128];
  const size_t n = pieces.next(queue, out, capacity);
  return std::string(reinterpret_cast<char *>(out), n);
}

static void textPieces() {
  Queue queue;
  TextPieces<Queue> pieces;
  push(queue, "C,2,8\r\nS,@1,1\n");
  assert(piece(pieces, queue, 100) == "C,2,8\nS,@1,1\n");  // lines packed, CR dropped
  assert(pieces.offset() == 13 && queue.empty());

  push(queue, "abcdef\nxy\n");
  assert(piece(pieces, queue, 4) == "abcd");  // a piece may end inside a line
  assert(pieces.insideLine());
  assert(piece(pieces, queue, 2) == "ef");    // the newline does not fit: next piece
  assert(piece(pieces, queue, 100) == "\nxy\n");
  assert(pieces.offset() == 23 && !pieces.insideLine());

  uint8_t out[16];
  assert(pieces.text("[i] hi\n", out, sizeof(out)) == 7 && pieces.offset() == 30);
  pieces.restart();
  assert(pieces.offset() == 0);

  push(queue, "partial");
  queue.dropPartial();
  push(queue, "whole\n");
  assert(piece(pieces, queue, 100) == "whole\n");
}

static void chunksRoundTrip() {
  uint8_t frame[100];
  for (size_t i = 0; i < sizeof(frame); ++i) frame[i] = uint8_t(i * 7);
  ChunkReassembler<512> reassembler;
  const uint8_t count = chunks::countFor(sizeof(frame));
  assert(count == 7);
  for (uint8_t index = 0; index < count; ++index) {
    uint8_t chunk[chunks::SIZE];
    const size_t length = chunks::make(frame, sizeof(frame), 0x1234, index, chunk);
    assert(chunk[0] == 0x34 && chunk[1] == 0x12 && chunk[2] == index && chunk[3] == count);
    const auto result = reassembler.feed(chunk, length, 0);
    assert(result == (index + 1 == count ? decltype(result)::Complete : decltype(result)::Pending));
  }
  assert(reassembler.length() == sizeof(frame) && memcmp(reassembler.frame(), frame, 100) == 0);

  // Out of order: rejected; a late chunk too.
  uint8_t chunk[chunks::SIZE];
  size_t length = chunks::make(frame, sizeof(frame), 1, 1, chunk);
  assert(reassembler.feed(chunk, length, 0) == decltype(reassembler)::Result::Rejected);
  length = chunks::make(frame, sizeof(frame), 2, 0, chunk);
  assert(reassembler.feed(chunk, length, 0) == decltype(reassembler)::Result::Pending);
  length = chunks::make(frame, sizeof(frame), 2, 1, chunk);
  assert(reassembler.feed(chunk, length, 5000) == decltype(reassembler)::Result::Rejected);

  // A frame larger than the reassembler's maximum is refused at its first chunk.
  ChunkReassembler<32> small;
  length = chunks::make(frame, sizeof(frame), 3, 0, chunk);
  assert(small.feed(chunk, length, 0) == decltype(small)::Result::Rejected);
}

static void outbox() {
  FrameOutbox<8, 2> box;
  const uint8_t a[] = {1, 2}, b[] = {3}, c[] = {4};
  assert(box.push(a, 2) && box.push(b, 1) && !box.push(c, 1) && box.full());
  assert(box.frontLength() == 2 && box.front()[1] == 2);
  box.pop();
  assert(box.frontLength() == 1 && box.front()[0] == 3);
}

int main() {
  textPieces();
  chunksRoundTrip();
  outbox();
  std::cout << "node core tests passed\n";
  return 0;
}
