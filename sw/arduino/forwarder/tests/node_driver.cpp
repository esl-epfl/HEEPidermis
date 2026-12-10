// Runs the firmware's KheepNode on the host, for tests/test_node_firmware.py.
//
//   node_driver <node_id hex> <k_data hex> <k_cmd hex> <salt hex>
//
// stdin, one request per line:   cmd <frame hex>   |   data <payload hex>
// stdout, per request:            frame <hex>  (each frame the node emitted, in order)
//                                 ignored <reason>  |  ok
// The clock is the request number (ms); every salt is the one given.

#include <iostream>
#include <sstream>
#include <string>
#include <vector>

#include "../firmware/ble_forwarder/KheepNode.h"

static std::vector<uint8_t> unhex(const std::string &hex) {
  std::vector<uint8_t> out;
  for (size_t i = 0; i + 1 < hex.size(); i += 2) {
    out.push_back(uint8_t(std::stoi(hex.substr(i, 2), nullptr, 16)));
  }
  return out;
}

static std::string hexOf(const uint8_t *data, size_t length) {
  static const char digits[] = "0123456789abcdef";
  std::string out;
  for (size_t i = 0; i < length; ++i) {
    out += digits[data[i] >> 4];
    out += digits[data[i] & 15];
  }
  return out;
}

class TestHost : public KheepNode::Host {
public:
  explicit TestHost(std::vector<uint8_t> salt) : salt_(salt) {}
  uint32_t now = 0;
  uint32_t millis() override { return now; }
  void newSalt(uint8_t salt[KHEEP_SALT_SIZE]) override {
    memcpy(salt, salt_.data(), KHEEP_SALT_SIZE);
  }
  bool emit(const uint8_t *frame, size_t length) override {
    std::cout << "frame " << hexOf(frame, length) << "\n";
    return true;
  }
  uint8_t execute(uint8_t opcode, const uint8_t *, size_t length, uint8_t *result,
                  size_t *resultLength) override {
    if (opcode == KHEEP_OP_READY) {
      result[0] = 0;
      result[1] = 100;
      *resultLength = 2;
      return KHEEP_STATUS_OK;
    }
    if (opcode == KHEEP_OP_START || opcode == KHEEP_OP_STOP) {
      return length ? KHEEP_STATUS_BAD_ARGUMENT : KHEEP_STATUS_OK;
    }
    if (opcode == KHEEP_OP_SET_BLE) return KHEEP_STATUS_FAILED;
    return opcode >= 0x10 && opcode <= 0x7F ? KHEEP_STATUS_OK : KHEEP_STATUS_UNKNOWN_COMMAND;
  }
  void sessionChanged(bool open) override { std::cout << "session " << (open ? 1 : 0) << "\n"; }

private:
  std::vector<uint8_t> salt_;
};

int main(int argc, char **argv) {
  if (argc != 5) {
    std::cerr << "usage: node_driver node_id k_data k_cmd salt\n";
    return 2;
  }
  const std::vector<uint8_t> nodeId = unhex(argv[1]), kData = unhex(argv[2]),
                             kCmd = unhex(argv[3]);
  TestHost host(unhex(argv[4]));
  KheepNode node(nodeId.data(), kData.data(), kCmd.data(), host);
  static const char *const REASONS[] = {"none", "malformed", "bad_tag", "wrong_salt",
                                        "old_counter"};
  std::string line;
  while (std::getline(std::cin, line)) {
    std::istringstream words(line);
    std::string verb, hex;
    words >> verb >> hex;
    ++host.now;
    const std::vector<uint8_t> bytes = unhex(hex);
    if (verb == "cmd") {
      const KheepNode::Ignored why = node.receive(bytes.data(), bytes.size());
      std::cout << (why == KheepNode::Ignored::None ? "ok" : std::string("ignored ") +
                                                              REASONS[int(why)])
                << "\n";
    } else if (verb == "data") {
      std::cout << (node.data(bytes.data(), bytes.size()) ? "ok" : "ignored no_session") << "\n";
    }
    std::cout.flush();
  }
  return 0;
}
