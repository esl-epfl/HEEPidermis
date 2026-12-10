#include "../firmware/ble_forwarder/UartLineQueue.h"

#include <cassert>
#include <iostream>
#include <string>

using Queue = UartLineQueue<128, 16>;

Queue::Result feed(Queue &queue, const std::string &text) {
  Queue::Result result = Queue::Result::Pending;
  for (unsigned char byte : text) {
    result = queue.push(byte);
  }
  return result;
}

std::string take(Queue &queue) {
  assert(!queue.empty());
  const std::string result(reinterpret_cast<const char *>(queue.front()), queue.frontLength());
  queue.pop();
  return result;
}

int main() {
  Queue queue;
  assert(feed(queue, "partial") == Queue::Result::Pending);
  assert(queue.empty());
  assert(feed(queue, " line\n") == Queue::Result::Queued);
  assert(take(queue) == "partial line");

  feed(queue, "first\nsecond\r\n\n\r\n  spaces  \nembedded\rcarriage\n");
  assert(take(queue) == "first");
  assert(take(queue) == "second");
  assert(take(queue).empty());
  assert(take(queue).empty());
  assert(take(queue) == "  spaces  ");
  assert(take(queue) == "embedded\rcarriage");
  assert(queue.empty());

  for (const std::string ending : {"\n", "\r\n"}) {
    assert(feed(queue, std::string(128, 'x') + ending) == Queue::Result::Queued);
    assert(take(queue) == std::string(128, 'x'));
    assert(feed(queue, std::string(129, 'x') + ending) == Queue::Result::TooLong);
    assert(queue.empty());
  }
  assert(feed(queue, std::string(10000, 'x') + "\n") == Queue::Result::TooLong);
  feed(queue, "recovered\n");
  assert(take(queue) == "recovered");

  // Filling the queue while its front is being transmitted keeps that front
  // stable; overflow drops the newest line and ring wrap preserves order.
  feed(queue, "active\n");
  const uint8_t *active = queue.front();
  for (int i = 1; i < 16; ++i) {
    assert(feed(queue, std::to_string(i) + "\n") == Queue::Result::Queued);
  }
  assert(feed(queue, "dropped\n") == Queue::Result::Full);
  assert(active == queue.front());
  assert(take(queue) == "active");
  assert(feed(queue, "wrapped\n") == Queue::Result::Queued);
  for (int i = 1; i < 16; ++i) {
    assert(take(queue) == std::to_string(i));
  }
  assert(take(queue) == "wrapped");
  assert(queue.empty());

  // A mode change must discard both complete lines and partial/oversized input.
  feed(queue, "queued\n" + std::string(1000, 'x'));
  queue.clear();
  assert(queue.empty());
  feed(queue, "fresh\n");
  assert(take(queue) == "fresh");

  std::cout << "UART line tests passed: delimiters, partial lines, size limits, overflow, recovery, queue order.\n";
}
