#include <gtest/gtest.h>

#include "perfcattle_gpu.h"
#include "pipe_protocol.h"

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include <chrono>
#include <cstdint>
#include <string>
#include <thread>
#include <vector>

namespace {

using perfcattle::PipeMessage;
using perfcattle::PipeMessageType;

uint16_t read_le16(const std::vector<uint8_t>& bytes, size_t offset) {
  return static_cast<uint16_t>(bytes[offset]) |
         static_cast<uint16_t>(static_cast<uint16_t>(bytes[offset + 1]) << 8);
}

uint32_t read_le32(const std::vector<uint8_t>& bytes, size_t offset) {
  return static_cast<uint32_t>(bytes[offset]) |
         (static_cast<uint32_t>(bytes[offset + 1]) << 8) |
         (static_cast<uint32_t>(bytes[offset + 2]) << 16) |
         (static_cast<uint32_t>(bytes[offset + 3]) << 24);
}

void write_le16(std::vector<uint8_t>& bytes, size_t offset, uint16_t value) {
  bytes[offset] = static_cast<uint8_t>(value & 0xFFu);
  bytes[offset + 1] = static_cast<uint8_t>((value >> 8) & 0xFFu);
}

void write_le32(std::vector<uint8_t>& bytes, size_t offset, uint32_t value) {
  bytes[offset] = static_cast<uint8_t>(value & 0xFFu);
  bytes[offset + 1] = static_cast<uint8_t>((value >> 8) & 0xFFu);
  bytes[offset + 2] = static_cast<uint8_t>((value >> 16) & 0xFFu);
  bytes[offset + 3] = static_cast<uint8_t>((value >> 24) & 0xFFu);
}

std::vector<uint8_t> encode_ok(PipeMessageType type,
                               const std::vector<uint8_t>& payload) {
  std::vector<uint8_t> out;
  std::string error;
  EXPECT_TRUE(perfcattle::encode_pipe_message(type, payload, out, &error))
      << error;
  return out;
}

// Builds a syntactically valid header with an arbitrary declared payload length
// and an empty CRC so decode validation of length/type/version can be tested
// independently of CRC computation.
std::vector<uint8_t> header_only(uint16_t version, uint16_t type,
                                 uint32_t payload_length, uint32_t crc) {
  std::vector<uint8_t> bytes(perfcattle::kPipeMessageHeaderSize, 0);
  bytes[0] = 'P';
  bytes[1] = 'C';
  bytes[2] = 'G';
  bytes[3] = 'P';
  write_le16(bytes, 4, version);
  write_le16(bytes, 6, type);
  write_le32(bytes, 8, payload_length);
  write_le32(bytes, 12, crc);
  return bytes;
}

class PipePair {
 public:
  PipePair() {
    ok_ = CreatePipe(&read_end_, &write_end_, nullptr, 0) != FALSE;
  }
  ~PipePair() {
    if (write_end_ != nullptr) {
      CloseHandle(write_end_);
    }
    if (read_end_ != nullptr) {
      CloseHandle(read_end_);
    }
  }
  PipePair(const PipePair&) = delete;
  PipePair& operator=(const PipePair&) = delete;

  bool ok() const { return ok_; }
  HANDLE read_end() const { return read_end_; }
  HANDLE write_end() const { return write_end_; }
  void close_write_end() {
    if (write_end_ != nullptr) {
      CloseHandle(write_end_);
      write_end_ = nullptr;
    }
  }
  void close_read_end() {
    if (read_end_ != nullptr) {
      CloseHandle(read_end_);
      read_end_ = nullptr;
    }
  }

 private:
  HANDLE read_end_ = nullptr;
  HANDLE write_end_ = nullptr;
  bool ok_ = false;
};

}  // namespace

TEST(PipeProtocol, RoundTripEncodeDecodeEveryMessageType) {
  const std::vector<uint8_t> error_text = {'b', 'o', 'o', 'm'};
  const std::vector<uint8_t> ack_payload = {static_cast<uint8_t>(PC_ERR_IO), 0, 0, 0};
  const std::vector<uint8_t> trigger_payload = {0x2a, 0, 0, 0};

  struct Case {
    PipeMessageType type;
    std::vector<uint8_t> payload;
  };
  const std::vector<Case> cases = {
      {PipeMessageType::Ready, {}},
      {PipeMessageType::Trigger, trigger_payload},
      {PipeMessageType::Stop, {}},
      {PipeMessageType::Ack, ack_payload},
      {PipeMessageType::Error, error_text},
  };

  for (const auto& test_case : cases) {
    const auto bytes = encode_ok(test_case.type, test_case.payload);
    ASSERT_EQ(bytes.size(), perfcattle::kPipeMessageHeaderSize + test_case.payload.size());
    EXPECT_EQ(bytes[0], 'P');
    EXPECT_EQ(bytes[1], 'C');
    EXPECT_EQ(bytes[2], 'G');
    EXPECT_EQ(bytes[3], 'P');
    EXPECT_EQ(read_le16(bytes, 4), 1u);
    EXPECT_EQ(read_le16(bytes, 4), perfcattle::kPipeProtocolVersion);
    EXPECT_EQ(read_le16(bytes, 6), static_cast<uint16_t>(test_case.type));
    EXPECT_EQ(read_le32(bytes, 8), test_case.payload.size());
    for (size_t i = 0; i < test_case.payload.size(); ++i) {
      EXPECT_EQ(bytes[perfcattle::kPipeMessageHeaderSize + i], test_case.payload[i]);
    }

    PipeMessage decoded;
    std::string error = "sentinel";
    ASSERT_TRUE(perfcattle::decode_pipe_message(bytes, decoded, &error));
    EXPECT_EQ(error, "");
    EXPECT_EQ(decoded.type, test_case.type);
    EXPECT_EQ(decoded.payload, test_case.payload);

    PipeMessage decoded_pointer;
    ASSERT_TRUE(perfcattle::decode_pipe_message(bytes.data(), bytes.size(),
                                                decoded_pointer, nullptr));
    EXPECT_EQ(decoded_pointer.type, test_case.type);
    EXPECT_EQ(decoded_pointer.payload, test_case.payload);
  }

  // Trigger payload is encoded as a little-endian u32.
  const auto trigger = encode_ok(PipeMessageType::Trigger, trigger_payload);
  EXPECT_EQ(trigger[16], 0x2a);
  EXPECT_EQ(trigger[17], 0x00);
  EXPECT_EQ(trigger[18], 0x00);
  EXPECT_EQ(trigger[19], 0x00);
}

TEST(PipeProtocol, U32PayloadHelpersValidateLength) {
  std::vector<uint8_t> payload;
  ASSERT_TRUE(perfcattle::encode_u32_payload(0x11223344u, payload));
  ASSERT_EQ(payload.size(), 4u);
  EXPECT_EQ(payload[0], 0x44);
  EXPECT_EQ(payload[1], 0x33);
  EXPECT_EQ(payload[2], 0x22);
  EXPECT_EQ(payload[3], 0x11);

  uint32_t value = 0;
  std::string error;
  EXPECT_TRUE(perfcattle::decode_u32_payload(payload, value, &error));
  EXPECT_EQ(value, 0x11223344u);
  EXPECT_EQ(error, "");

  for (const std::vector<uint8_t>& bad : std::vector<std::vector<uint8_t>>{
           {}, {1}, {1, 2, 3}, {1, 2, 3, 4, 5}}) {
    uint32_t ignored = 99;
    error.clear();
    EXPECT_FALSE(perfcattle::decode_u32_payload(bad, ignored, &error));
    EXPECT_FALSE(error.empty());
  }
}

TEST(PipeProtocol, EncodeRejectsInvalidTypeAndOversizedPayload) {
  std::vector<uint8_t> out;
  std::string error;
  EXPECT_FALSE(perfcattle::encode_pipe_message(
      static_cast<PipeMessageType>(0), {}, out, &error));
  EXPECT_FALSE(error.empty());

  error.clear();
  EXPECT_FALSE(perfcattle::encode_pipe_message(
      static_cast<PipeMessageType>(99), {}, out, &error));
  EXPECT_FALSE(error.empty());

  error.clear();
  const std::vector<uint8_t> too_large(perfcattle::kPipeMaxPayloadSize + 1u, 0);
  EXPECT_FALSE(perfcattle::encode_pipe_message(
      PipeMessageType::Error, too_large, out, &error));
  EXPECT_NE(error.find("large"), std::string::npos) << error;
}

TEST(PipeProtocol, MaxPayloadBoundaryRoundTrips) {
  std::vector<uint8_t> payload(perfcattle::kPipeMaxPayloadSize);
  for (size_t i = 0; i < payload.size(); ++i) {
    payload[i] = static_cast<uint8_t>(i & 0xFFu);
  }
  const auto bytes = encode_ok(PipeMessageType::Error, payload);
  ASSERT_EQ(bytes.size(), perfcattle::kPipeMessageHeaderSize + payload.size());
  PipeMessage decoded;
  std::string error;
  ASSERT_TRUE(perfcattle::decode_pipe_message(bytes, decoded, &error)) << error;
  EXPECT_EQ(decoded.type, PipeMessageType::Error);
  EXPECT_EQ(decoded.payload, payload);
}

TEST(PipeProtocol, DecodeRejectsBadMagicVersionTypeAndCrc) {
  const auto base = encode_ok(PipeMessageType::Error,
                              std::vector<uint8_t>{'h', 'e', 'l', 'l', 'o'});

  {
    auto bytes = base;
    bytes[0] = 'X';
    PipeMessage msg;
    std::string error;
    EXPECT_FALSE(perfcattle::decode_pipe_message(bytes, msg, &error));
    EXPECT_NE(error.find("magic"), std::string::npos) << error;
  }
  {
    auto bytes = base;
    bytes[4] = 2;
    PipeMessage msg;
    std::string error;
    EXPECT_FALSE(perfcattle::decode_pipe_message(bytes, msg, &error));
    EXPECT_NE(error.find("version"), std::string::npos) << error;
  }
  {
    auto bytes = base;
    bytes[6] = 99;
    bytes[7] = 0;
    PipeMessage msg;
    std::string error;
    EXPECT_FALSE(perfcattle::decode_pipe_message(bytes, msg, &error));
    EXPECT_NE(error.find("type"), std::string::npos) << error;
  }
  {
    auto bytes = base;
    bytes.back() ^= 0x01u;
    PipeMessage msg;
    std::string error;
    EXPECT_FALSE(perfcattle::decode_pipe_message(bytes, msg, &error));
    EXPECT_NE(error.find("crc"), std::string::npos) << error;
  }
  {
    auto bytes = base;
    bytes[12] ^= 0x80u;
    PipeMessage msg;
    std::string error;
    EXPECT_FALSE(perfcattle::decode_pipe_message(bytes, msg, &error));
    EXPECT_NE(error.find("crc"), std::string::npos) << error;
  }
}

TEST(PipeProtocol, DecodeRejectsLengthErrorsAndTruncation) {
  const auto base = encode_ok(PipeMessageType::Error,
                              std::vector<uint8_t>{'h', 'e', 'l', 'l', 'o'});

  // Truncated payload: full header, missing final payload byte.
  {
    auto bytes = base;
    bytes.pop_back();
    PipeMessage msg;
    std::string error;
    EXPECT_FALSE(perfcattle::decode_pipe_message(bytes, msg, &error));
    EXPECT_NE(error.find("length"), std::string::npos) << error;
  }
  // Trailing garbage after payload: declared length does not match buffer.
  {
    auto bytes = base;
    bytes.push_back(0x00);
    PipeMessage msg;
    std::string error;
    EXPECT_FALSE(perfcattle::decode_pipe_message(bytes, msg, &error));
    EXPECT_NE(error.find("length"), std::string::npos) << error;
  }
  // Header declares more payload than the buffer contains.
  {
    auto bytes = base;
    write_le32(bytes, 8, static_cast<uint32_t>(bytes.size()));
    PipeMessage msg;
    std::string error;
    EXPECT_FALSE(perfcattle::decode_pipe_message(bytes, msg, &error));
    EXPECT_NE(error.find("length"), std::string::npos) << error;
  }
  // Buffer shorter than header.
  {
    std::vector<uint8_t> bytes = {'P', 'C', 'G'};
    PipeMessage msg;
    std::string error;
    EXPECT_FALSE(perfcattle::decode_pipe_message(bytes, msg, &error));
    EXPECT_NE(error.find("short"), std::string::npos) << error;
  }
  // Empty buffer.
  {
    std::vector<uint8_t> bytes;
    PipeMessage msg;
    std::string error;
    EXPECT_FALSE(perfcattle::decode_pipe_message(bytes.data(), bytes.size(), msg,
                                                 &error));
    EXPECT_NE(error.find("short"), std::string::npos) << error;
  }
  // Oversized declared payload is rejected before any payload allocation/copy.
  {
    auto bytes = header_only(perfcattle::kPipeProtocolVersion,
                             static_cast<uint16_t>(PipeMessageType::Error),
                             perfcattle::kPipeMaxPayloadSize + 1u, 0u);
    PipeMessage msg;
    std::string error;
    EXPECT_FALSE(perfcattle::decode_pipe_message(bytes, msg, &error));
    EXPECT_NE(error.find("large"), std::string::npos) << error;
  }
}

TEST(PipeProtocol, DecodeFailureDoesNotModifyOutputMessage) {
  auto bytes = encode_ok(PipeMessageType::Trigger, {1, 0, 0, 0});
  bytes.back() ^= 0xFFu;

  PipeMessage msg;
  msg.type = PipeMessageType::Stop;
  msg.payload = {9, 9};
  std::string error;
  EXPECT_FALSE(perfcattle::decode_pipe_message(bytes, msg, &error));
  EXPECT_EQ(msg.type, PipeMessageType::Stop);
  EXPECT_EQ(msg.payload, (std::vector<uint8_t>{9, 9}));
}

TEST(PipeProtocol, SendReceiveOverAnonymousPipe) {
  PipePair pipes;
  ASSERT_TRUE(pipes.ok());

  std::string error;
  ASSERT_TRUE(perfcattle::send_pipe_message(pipes.write_end(), PipeMessageType::Ready,
                                            {}, 1000, &error))
      << error;
  ASSERT_TRUE(perfcattle::send_pipe_message(pipes.write_end(), PipeMessageType::Trigger,
                                            {3, 0, 0, 0}, 1000, &error))
      << error;
  ASSERT_TRUE(perfcattle::send_pipe_message(pipes.write_end(), PipeMessageType::Stop, {},
                                            1000, &error))
      << error;

  PipeMessage msg;
  ASSERT_TRUE(perfcattle::recv_pipe_message(pipes.read_end(), msg, 1000, &error))
      << error;
  EXPECT_EQ(msg.type, PipeMessageType::Ready);
  EXPECT_TRUE(msg.payload.empty());

  ASSERT_TRUE(perfcattle::recv_pipe_message(pipes.read_end(), msg, 1000, &error))
      << error;
  EXPECT_EQ(msg.type, PipeMessageType::Trigger);
  EXPECT_EQ(msg.payload, (std::vector<uint8_t>{3, 0, 0, 0}));

  ASSERT_TRUE(perfcattle::recv_pipe_message(pipes.read_end(), msg, 1000, &error))
      << error;
  EXPECT_EQ(msg.type, PipeMessageType::Stop);
  EXPECT_TRUE(msg.payload.empty());
}

TEST(PipeProtocol, ReceiveTimesOutWhenNoDataArrives) {
  PipePair pipes;
  ASSERT_TRUE(pipes.ok());
  PipeMessage msg;
  std::string error;
  const auto start = std::chrono::steady_clock::now();
  EXPECT_FALSE(perfcattle::recv_pipe_message(pipes.read_end(), msg, 150, &error));
  const auto elapsed = std::chrono::duration_cast<std::chrono::milliseconds>(
                           std::chrono::steady_clock::now() - start)
                           .count();
  EXPECT_NE(error.find("timed out"), std::string::npos) << error;
  EXPECT_GE(elapsed, 100);
  EXPECT_LT(elapsed, 2000);
}

TEST(PipeProtocol, ReceiveDetectsClosedPipe) {
  PipePair pipes;
  ASSERT_TRUE(pipes.ok());
  pipes.close_write_end();

  PipeMessage msg;
  std::string error;
  const auto start = std::chrono::steady_clock::now();
  EXPECT_FALSE(perfcattle::recv_pipe_message(pipes.read_end(), msg, 1000, &error));
  const auto elapsed = std::chrono::duration_cast<std::chrono::milliseconds>(
                           std::chrono::steady_clock::now() - start)
                           .count();
  EXPECT_NE(error.find("closed"), std::string::npos) << error;
  EXPECT_LT(elapsed, 800);
}

TEST(PipeProtocol, ReceiveWaitsForDelayedSender) {
  PipePair pipes;
  ASSERT_TRUE(pipes.ok());

  bool sent = false;
  std::string send_error;
  std::thread sender([&]() {
    Sleep(80);
    sent = perfcattle::send_pipe_message(pipes.write_end(), PipeMessageType::Ready, {},
                                         1000, &send_error);
  });

  PipeMessage msg;
  std::string error;
  const bool received =
      perfcattle::recv_pipe_message(pipes.read_end(), msg, 2000, &error);
  sender.join();

  EXPECT_TRUE(received) << error;
  EXPECT_TRUE(sent) << send_error;
  EXPECT_EQ(msg.type, PipeMessageType::Ready);
}

TEST(PipeProtocol, LargePayloadHandlesPartialPipeIo) {
  PipePair pipes;
  ASSERT_TRUE(pipes.ok());

  std::vector<uint8_t> payload(200000);
  for (size_t i = 0; i < payload.size(); ++i) {
    payload[i] = static_cast<uint8_t>((i * 37u) & 0xFFu);
  }

  PipeMessage received;
  bool recv_ok = false;
  std::string recv_error;
  std::thread reader([&]() {
    recv_ok = perfcattle::recv_pipe_message(pipes.read_end(), received, 5000,
                                            &recv_error);
  });

  std::string send_error;
  const bool send_ok = perfcattle::send_pipe_message(
      pipes.write_end(), PipeMessageType::Error, payload, 5000, &send_error);
  reader.join();

  ASSERT_TRUE(send_ok) << send_error;
  ASSERT_TRUE(recv_ok) << recv_error;
  EXPECT_EQ(received.type, PipeMessageType::Error);
  EXPECT_EQ(received.payload, payload);
}

TEST(PipeProtocol, SendFailsOnClosedPipe) {
  PipePair pipes;
  ASSERT_TRUE(pipes.ok());
  pipes.close_read_end();

  std::string error;
  EXPECT_FALSE(perfcattle::send_pipe_message(pipes.write_end(), PipeMessageType::Stop,
                                             {}, 500, &error));
  EXPECT_FALSE(error.empty());
}
