#include "pipe_protocol.h"

#include <algorithm>
#include <chrono>
#include <system_error>
#include <thread>

namespace perfcattle {
namespace {

constexpr uint8_t kMagic0 = 'P';
constexpr uint8_t kMagic1 = 'C';
constexpr uint8_t kMagic2 = 'G';
constexpr uint8_t kMagic3 = 'P';

constexpr size_t kOffsetMagic = 0;
constexpr size_t kOffsetVersion = 4;
constexpr size_t kOffsetType = 6;
constexpr size_t kOffsetLength = 8;
constexpr size_t kOffsetCrc = 12;

uint16_t read_le16(const uint8_t* p) {
  return static_cast<uint16_t>(static_cast<uint16_t>(p[0]) |
                               (static_cast<uint16_t>(p[1]) << 8));
}

uint32_t read_le32(const uint8_t* p) {
  return static_cast<uint32_t>(p[0]) | (static_cast<uint32_t>(p[1]) << 8) |
         (static_cast<uint32_t>(p[2]) << 16) |
         (static_cast<uint32_t>(p[3]) << 24);
}

void write_le16(uint8_t* p, uint16_t value) {
  p[0] = static_cast<uint8_t>(value & 0xFFu);
  p[1] = static_cast<uint8_t>((value >> 8) & 0xFFu);
}

void write_le32(uint8_t* p, uint32_t value) {
  p[0] = static_cast<uint8_t>(value & 0xFFu);
  p[1] = static_cast<uint8_t>((value >> 8) & 0xFFu);
  p[2] = static_cast<uint8_t>((value >> 16) & 0xFFu);
  p[3] = static_cast<uint8_t>((value >> 24) & 0xFFu);
}

uint32_t crc32_update(uint32_t state, const uint8_t* data, size_t size) {
  for (size_t i = 0; i < size; ++i) {
    state ^= data[i];
    for (int bit = 0; bit < 8; ++bit) {
      const uint32_t mask = 0u - (state & 1u);
      state = (state >> 1) ^ (0xEDB88320u & mask);
    }
  }
  return state;
}

uint32_t compute_crc(uint16_t type, uint32_t payload_length,
                     const uint8_t* payload, size_t payload_size) {
  uint8_t type_bytes[2];
  write_le16(type_bytes, type);
  uint8_t length_bytes[4];
  write_le32(length_bytes, payload_length);

  uint32_t state = 0xFFFFFFFFu;
  state = crc32_update(state, type_bytes, sizeof(type_bytes));
  state = crc32_update(state, length_bytes, sizeof(length_bytes));
  if (payload_size > 0) {
    state = crc32_update(state, payload, payload_size);
  }
  return state ^ 0xFFFFFFFFu;
}

bool fail(std::string* error, const std::string& message) {
  if (error != nullptr) {
    *error = message;
  }
  return false;
}

void clear_error(std::string* error) {
  if (error != nullptr) {
    error->clear();
  }
}

std::string win32_error_string(DWORD code) {
  std::error_code ec(static_cast<int>(code), std::system_category());
  return std::to_string(code) + " (" + ec.message() + ")";
}

int64_t now_ms() {
  return std::chrono::duration_cast<std::chrono::milliseconds>(
             std::chrono::steady_clock::now().time_since_epoch())
      .count();
}

bool overlapped_transfer(HANDLE pipe, bool is_write, uint8_t* data, size_t size,
                         DWORD timeout_ms, DWORD& transferred,
                         std::string* error) {
  transferred = 0;
  if (size == 0) {
    return true;
  }
  HANDLE event = CreateEventW(nullptr, TRUE, FALSE, nullptr);
  if (event == nullptr) {
    return fail(error, "CreateEvent failed: " + win32_error_string(GetLastError()));
  }

  OVERLAPPED overlapped{};
  overlapped.hEvent = event;
  DWORD bytes = 0;
  const char* verb = is_write ? "WriteFile" : "ReadFile";
  const BOOL ok = is_write
                      ? WriteFile(pipe, data, static_cast<DWORD>(size), &bytes,
                                  &overlapped)
                      : ReadFile(pipe, data, static_cast<DWORD>(size), &bytes,
                                 &overlapped);
  if (ok) {
    transferred = bytes;
    CloseHandle(event);
    return true;
  }

  const DWORD immediate_error = GetLastError();
  if (immediate_error != ERROR_IO_PENDING) {
    CloseHandle(event);
    if (immediate_error == ERROR_BROKEN_PIPE ||
        immediate_error == ERROR_PIPE_NOT_CONNECTED ||
        immediate_error == ERROR_NO_DATA) {
      return fail(error, "pipe closed during control message I/O");
    }
    return fail(error, std::string(verb) + " failed: " +
                          win32_error_string(immediate_error));
  }

  const DWORD wait = WaitForSingleObject(event, timeout_ms);
  if (wait == WAIT_OBJECT_0) {
    DWORD completed = 0;
    if (GetOverlappedResult(pipe, &overlapped, &completed, FALSE)) {
      transferred = completed;
      CloseHandle(event);
      return true;
    }
    const DWORD io_error = GetLastError();
    CloseHandle(event);
    if (io_error == ERROR_BROKEN_PIPE || io_error == ERROR_PIPE_NOT_CONNECTED ||
        io_error == ERROR_NO_DATA) {
      return fail(error, "pipe closed during control message I/O");
    }
    return fail(error, std::string(verb) + " failed: " +
                          win32_error_string(io_error));
  }

  // Timeout or unexpected wait failure: cancel and reap the overlapped request
  // before the local OVERLAPPED/event go out of scope.
  CancelIoEx(pipe, &overlapped);
  DWORD ignored = 0;
  GetOverlappedResult(pipe, &overlapped, &ignored, TRUE);
  CloseHandle(event);
  if (wait == WAIT_TIMEOUT) {
    return fail(error, "timed out waiting for pipe I/O");
  }
  return fail(error, "wait for pipe I/O failed: " +
                        win32_error_string(static_cast<DWORD>(wait)));
}

bool read_exact(HANDLE pipe, uint8_t* buffer, size_t size, int64_t deadline_ms,
                std::string* error) {
  size_t total = 0;
  while (total < size) {
    DWORD available = 0;
    for (;;) {
      if (PeekNamedPipe(pipe, nullptr, 0, nullptr, &available, nullptr)) {
        if (available > 0) {
          break;
        }
      } else {
        const DWORD peek_error = GetLastError();
        if (peek_error == ERROR_BROKEN_PIPE ||
            peek_error == ERROR_PIPE_NOT_CONNECTED ||
            peek_error == ERROR_NO_DATA) {
          return fail(error, total == 0
                                 ? "pipe closed while reading control message"
                                 : "pipe closed mid-message");
        }
        return fail(error, "PeekNamedPipe failed: " +
                               win32_error_string(peek_error));
      }
      if (deadline_ms >= 0) {
        const int64_t remaining = deadline_ms - now_ms();
        if (remaining <= 0) {
          return fail(error, "timed out waiting for control message");
        }
        Sleep(static_cast<DWORD>(remaining < 5 ? remaining : 5));
      } else {
        Sleep(2);
      }
    }

    const size_t remaining_bytes = size - total;
    const DWORD chunk = static_cast<DWORD>(
        available < remaining_bytes ? available : remaining_bytes);
    DWORD io_timeout = INFINITE;
    if (deadline_ms >= 0) {
      const int64_t remaining = deadline_ms - now_ms();
      // Data is already buffered; allow a short grace period for the
      // asynchronous read to complete even if the deadline just elapsed.
      io_timeout = remaining > 0 ? static_cast<DWORD>(remaining) : 100u;
    }

    DWORD read_bytes = 0;
    if (!overlapped_transfer(pipe, false, buffer + total, chunk, io_timeout,
                             read_bytes, error)) {
      return false;
    }
    if (read_bytes == 0) {
      return fail(error, "pipe closed while reading control message");
    }
    total += read_bytes;
  }
  return true;
}

bool write_all(HANDLE pipe, const uint8_t* data, size_t size, DWORD timeout_ms,
               std::string* error) {
  size_t total = 0;
  while (total < size) {
    const size_t remaining = size - total;
    const DWORD chunk = static_cast<DWORD>(
        remaining > 65536u ? 65536u : remaining);
    DWORD written = 0;
    if (!overlapped_transfer(pipe, true, const_cast<uint8_t*>(data + total),
                             chunk, timeout_ms, written, error)) {
      return false;
    }
    if (written == 0) {
      return fail(error, "pipe closed while writing control message");
    }
    total += written;
  }
  return true;
}

}  // namespace

const char* pipe_message_type_name(PipeMessageType type) noexcept {
  switch (type) {
    case PipeMessageType::Ready:
      return "Ready";
    case PipeMessageType::Trigger:
      return "Trigger";
    case PipeMessageType::Stop:
      return "Stop";
    case PipeMessageType::Ack:
      return "Ack";
    case PipeMessageType::Error:
      return "Error";
  }
  return "Unknown";
}

bool is_valid_pipe_message_type(uint16_t raw) noexcept {
  return raw >= static_cast<uint16_t>(PipeMessageType::Ready) &&
         raw <= static_cast<uint16_t>(PipeMessageType::Error);
}

bool encode_pipe_message(PipeMessageType type,
                         const std::vector<uint8_t>& payload,
                         std::vector<uint8_t>& out,
                         std::string* error) {
  out.clear();
  if (!is_valid_pipe_message_type(static_cast<uint16_t>(type))) {
    return fail(error, "unknown control message type: " +
                           std::to_string(static_cast<uint16_t>(type)));
  }
  if (payload.size() > kPipeMaxPayloadSize) {
    return fail(error, "payload too large: " + std::to_string(payload.size()) +
                           " bytes exceeds limit of " +
                           std::to_string(kPipeMaxPayloadSize));
  }

  const uint16_t type_raw = static_cast<uint16_t>(type);
  const uint32_t payload_length = static_cast<uint32_t>(payload.size());
  std::vector<uint8_t> bytes(kPipeMessageHeaderSize + payload.size(), 0);
  bytes[kOffsetMagic + 0] = kMagic0;
  bytes[kOffsetMagic + 1] = kMagic1;
  bytes[kOffsetMagic + 2] = kMagic2;
  bytes[kOffsetMagic + 3] = kMagic3;
  write_le16(bytes.data() + kOffsetVersion, kPipeProtocolVersion);
  write_le16(bytes.data() + kOffsetType, type_raw);
  write_le32(bytes.data() + kOffsetLength, payload_length);
  if (!payload.empty()) {
    std::copy(payload.begin(), payload.end(),
              bytes.begin() + static_cast<std::ptrdiff_t>(kPipeMessageHeaderSize));
  }
  const uint32_t crc =
      compute_crc(type_raw, payload_length,
                  payload.empty() ? nullptr : payload.data(), payload.size());
  write_le32(bytes.data() + kOffsetCrc, crc);

  out = std::move(bytes);
  clear_error(error);
  return true;
}

bool decode_pipe_message(const uint8_t* data, size_t size, PipeMessage& out,
                         std::string* error) {
  if (data == nullptr || size < kPipeMessageHeaderSize) {
    return fail(error, "message too short: expected at least " +
                           std::to_string(kPipeMessageHeaderSize) +
                           " header bytes, got " + std::to_string(size));
  }
  if (data[kOffsetMagic + 0] != kMagic0 || data[kOffsetMagic + 1] != kMagic1 ||
      data[kOffsetMagic + 2] != kMagic2 || data[kOffsetMagic + 3] != kMagic3) {
    return fail(error, "invalid message magic");
  }
  const uint16_t version = read_le16(data + kOffsetVersion);
  if (version != kPipeProtocolVersion) {
    return fail(error, "unsupported protocol version: " +
                           std::to_string(version));
  }
  const uint16_t type_raw = read_le16(data + kOffsetType);
  if (!is_valid_pipe_message_type(type_raw)) {
    return fail(error, "unknown message type: " + std::to_string(type_raw));
  }
  const uint32_t payload_length = read_le32(data + kOffsetLength);
  if (payload_length > kPipeMaxPayloadSize) {
    return fail(error, "payload too large: " + std::to_string(payload_length) +
                           " bytes exceeds limit of " +
                           std::to_string(kPipeMaxPayloadSize));
  }
  const size_t expected_size = kPipeMessageHeaderSize + payload_length;
  if (size != expected_size) {
    return fail(error, "payload length mismatch: header declares " +
                           std::to_string(payload_length) + " payload bytes (" +
                           std::to_string(expected_size) + " total), buffer has " +
                           std::to_string(size) + " bytes");
  }
  const uint32_t declared_crc = read_le32(data + kOffsetCrc);
  const uint8_t* payload = payload_length > 0 ? data + kPipeMessageHeaderSize : nullptr;
  const uint32_t actual_crc =
      compute_crc(type_raw, payload_length, payload, payload_length);
  if (declared_crc != actual_crc) {
    return fail(error, "crc mismatch");
  }

  PipeMessage message;
  message.type = static_cast<PipeMessageType>(type_raw);
  if (payload_length > 0) {
    message.payload.assign(payload, payload + payload_length);
  }
  out = std::move(message);
  clear_error(error);
  return true;
}

bool decode_pipe_message(const std::vector<uint8_t>& bytes, PipeMessage& out,
                         std::string* error) {
  return decode_pipe_message(bytes.data(), bytes.size(), out, error);
}

bool encode_u32_payload(uint32_t value, std::vector<uint8_t>& out) {
  out.resize(4);
  write_le32(out.data(), value);
  return true;
}

bool decode_u32_payload(const std::vector<uint8_t>& payload, uint32_t& out,
                        std::string* error) {
  if (payload.size() != 4u) {
    return fail(error, "u32 payload must be exactly 4 bytes, got " +
                           std::to_string(payload.size()));
  }
  out = read_le32(payload.data());
  clear_error(error);
  return true;
}

bool send_pipe_message(HANDLE pipe, PipeMessageType type,
                       const std::vector<uint8_t>& payload, int timeout_ms,
                       std::string* error) {
  if (pipe == nullptr || pipe == INVALID_HANDLE_VALUE) {
    return fail(error, "cannot send control message on an invalid pipe handle");
  }
  std::vector<uint8_t> bytes;
  if (!encode_pipe_message(type, payload, bytes, error)) {
    return false;
  }
  const DWORD timeout = timeout_ms < 0 ? INFINITE : static_cast<DWORD>(timeout_ms);
  if (!write_all(pipe, bytes.data(), bytes.size(), timeout, error)) {
    return false;
  }
  clear_error(error);
  return true;
}

bool recv_pipe_message(HANDLE pipe, PipeMessage& out, int timeout_ms,
                       std::string* error) {
  if (pipe == nullptr || pipe == INVALID_HANDLE_VALUE) {
    return fail(error, "cannot receive control message from an invalid pipe handle");
  }
  const int64_t deadline_ms =
      timeout_ms < 0 ? -1 : now_ms() + static_cast<int64_t>(timeout_ms);

  uint8_t header[kPipeMessageHeaderSize];
  if (!read_exact(pipe, header, sizeof(header), deadline_ms, error)) {
    return false;
  }
  if (header[kOffsetMagic + 0] != kMagic0 || header[kOffsetMagic + 1] != kMagic1 ||
      header[kOffsetMagic + 2] != kMagic2 || header[kOffsetMagic + 3] != kMagic3) {
    return fail(error, "invalid message magic");
  }
  const uint16_t version = read_le16(header + kOffsetVersion);
  if (version != kPipeProtocolVersion) {
    return fail(error, "unsupported protocol version: " +
                           std::to_string(version));
  }
  const uint16_t type_raw = read_le16(header + kOffsetType);
  if (!is_valid_pipe_message_type(type_raw)) {
    return fail(error, "unknown message type: " + std::to_string(type_raw));
  }
  const uint32_t payload_length = read_le32(header + kOffsetLength);
  if (payload_length > kPipeMaxPayloadSize) {
    return fail(error, "payload too large: " + std::to_string(payload_length) +
                           " bytes exceeds limit of " +
                           std::to_string(kPipeMaxPayloadSize));
  }
  const uint32_t declared_crc = read_le32(header + kOffsetCrc);

  std::vector<uint8_t> payload(payload_length);
  if (payload_length > 0 &&
      !read_exact(pipe, payload.data(), payload.size(), deadline_ms, error)) {
    return false;
  }
  const uint32_t actual_crc = compute_crc(
      type_raw, payload_length, payload.empty() ? nullptr : payload.data(),
      payload.size());
  if (declared_crc != actual_crc) {
    return fail(error, "crc mismatch");
  }

  PipeMessage message;
  message.type = static_cast<PipeMessageType>(type_raw);
  message.payload = std::move(payload);
  out = std::move(message);
  clear_error(error);
  return true;
}

}  // namespace perfcattle
