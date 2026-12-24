#ifndef PERFCATTLE_GPU_CONTROL_PIPE_PROTOCOL_H
#define PERFCATTLE_GPU_CONTROL_PIPE_PROTOCOL_H

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include <cstddef>
#include <cstdint>
#include <string>
#include <vector>

namespace perfcattle {

/* Wire format (all fields little-endian):
 *
 *   offset  size  field
 *   0       4     magic = 'P','C','G','P'
 *   4       2     version (currently 1)
 *   6       2     message type (PipeMessageType)
 *   8       4     payload_length in bytes
 *   12      4     crc32 over type (2 bytes) + payload_length (4 bytes) + payload
 *   16      N     payload
 *
 * CRC-32 uses the standard IEEE 802.3 reflected polynomial 0xEDB88320.
 * Maximum payload is 1 MiB; oversized or malformed frames are rejected before
 * their payload is accepted. */
inline constexpr uint16_t kPipeProtocolVersion = 1u;
inline constexpr uint32_t kPipeMaxPayloadSize = 1024u * 1024u;
inline constexpr size_t kPipeMessageHeaderSize = 16u;

enum class PipeMessageType : uint16_t {
  Ready = 1,    /* client -> server, empty payload */
  Trigger = 2,  /* server -> client, payload: u32 frame_count */
  Stop = 3,     /* server -> client, empty payload */
  Ack = 4,      /* client -> server, payload: u32 result_code */
  Error = 5,    /* either direction, payload: UTF-8 message */
};

const char* pipe_message_type_name(PipeMessageType type) noexcept;
bool is_valid_pipe_message_type(uint16_t raw) noexcept;

struct PipeMessage {
  PipeMessageType type = PipeMessageType::Ready;
  std::vector<uint8_t> payload;
};

/* Encodes a complete frame into `out`. Fails if the type is unknown or the
 * payload exceeds kPipeMaxPayloadSize. On failure `out` is left empty. */
bool encode_pipe_message(PipeMessageType type,
                         const std::vector<uint8_t>& payload,
                         std::vector<uint8_t>& out,
                         std::string* error = nullptr);

/* Decodes exactly one frame. The buffer must contain the header and exactly
 * payload_length bytes (no trailing bytes). On failure `out` is untouched and
 * `error` (when provided) receives a descriptive message. */
bool decode_pipe_message(const uint8_t* data, size_t size, PipeMessage& out,
                         std::string* error = nullptr);
bool decode_pipe_message(const std::vector<uint8_t>& bytes, PipeMessage& out,
                         std::string* error = nullptr);

bool encode_u32_payload(uint32_t value, std::vector<uint8_t>& out);
bool decode_u32_payload(const std::vector<uint8_t>& payload, uint32_t& out,
                        std::string* error = nullptr);

/* Writes a complete framed message to `pipe`, retrying partial writes. */
bool send_pipe_message(HANDLE pipe, PipeMessageType type,
                       const std::vector<uint8_t>& payload,
                       int timeout_ms = 5000, std::string* error = nullptr);

/* Reads one framed message from `pipe`. `timeout_ms` < 0 waits indefinitely;
 * all non-negative values bound the total wait. Returns false on timeout,
 * closed pipe, or protocol violation. */
bool recv_pipe_message(HANDLE pipe, PipeMessage& out, int timeout_ms,
                       std::string* error = nullptr);

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_CONTROL_PIPE_PROTOCOL_H
