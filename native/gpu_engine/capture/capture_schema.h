#ifndef PERFCATTLE_GPU_CAPTURE_CAPTURE_SCHEMA_H
#define PERFCATTLE_GPU_CAPTURE_CAPTURE_SCHEMA_H

#include <cstdint>
#include <optional>
#include <string>
#include <vector>

#include <nlohmann/json.hpp>

namespace perfcattle {

/* Schema version 1 identifiers and on-disk file names. */
inline constexpr const char* kCaptureFormat = "perfcattle-gpu-capture";
inline constexpr uint32_t kCaptureFormatVersion = 1u;
inline constexpr char kPccapMagic[8] = {'P', 'C', 'G', 'P', 'U', 'C', 'A', 'P'};
inline constexpr const char* kCaptureBinaryFilename = "capture.pccap";
inline constexpr const char* kCaptureSidecarFilename = "capture.json";
inline constexpr const char* kCaptureThumbnailRgbaFilename = "thumbnail.rgba";
inline constexpr const char* kCaptureThumbnailPngFilename = "thumbnail.png";

/* Binary record type tags in capture.pccap. */
inline constexpr uint32_t kRecordResource = 1u;
inline constexpr uint32_t kRecordEvent = 2u;
inline constexpr uint32_t kRecordWarning = 3u;
inline constexpr uint32_t kRecordEnd = 4u;

/* API codes are stable on-disk header values (1=d3d11, 2=vulkan, 3=gles,
 * 4=d3d12). Unknown is only used for in-memory/truncated documents. */
enum class Api : uint32_t {
  Unknown = 0,
  D3D11 = 1,
  Vulkan = 2,
  GLES = 3,
  D3D12 = 4,
};

const char* api_to_string(Api api) noexcept;
bool api_from_string(const std::string& name, Api& out) noexcept;
bool api_from_code(uint32_t code, Api& out) noexcept;

struct AdapterInfo {
  uint32_t vendor_id = 0;
  uint32_t device_id = 0;
  std::string description;
};

struct FrameInfo {
  uint32_t index = 0;
  uint64_t begin_ns = 0;
  uint64_t end_ns = 0;
};

struct ResourceRecord {
  uint32_t id = 0;
  std::string kind;  /* e.g. texture2d, buffer, rtv, dsv, shader, swapchain */
  std::string name;
  uint32_t width = 0;
  uint32_t height = 0;
  uint32_t depth = 0;
  std::string format;
  uint64_t length = 0;
  uint32_t stride = 0;
  nlohmann::json details = nlohmann::json::object();
};

struct EventRecord {
  uint32_t index = 0;
  std::string kind;  /* e.g. clear, draw, dispatch, copy, resolve, present, bind */
  std::string name;
  uint64_t timestamp_ns = 0;
  nlohmann::json details = nlohmann::json::object();
};

/* Optional backbuffer thumbnail stored next to the capture files. Raw RGBA8
 * files are top-down rows, 4 bytes per pixel. */
struct ThumbnailInfo {
  std::string file;
  uint32_t width = 0;
  uint32_t height = 0;
  std::string format = "rgba8"; /* "rgba8" or "png" */
};

struct CaptureDocument {
  std::string format = kCaptureFormat;
  uint32_t format_version = kCaptureFormatVersion;
  Api api = Api::Unknown;
  AdapterInfo adapter;
  FrameInfo frame;
  std::vector<ResourceRecord> resources;
  std::vector<EventRecord> events;
  std::vector<std::string> warnings;
  bool complete = false;
  std::optional<ThumbnailInfo> thumbnail;
};

/* JSON conversion helpers. Required fields must be present and non-null and
 * are type/range checked (u32/u64 bounds match the structs); unknown JSON
 * fields are ignored when reading. Missing optional fields fall back to their
 * struct defaults. */
nlohmann::json to_json(const AdapterInfo& adapter);
AdapterInfo adapter_from_json(const nlohmann::json& json);

nlohmann::json to_json(const FrameInfo& frame);
FrameInfo frame_from_json(const nlohmann::json& json);

nlohmann::json to_json(const ResourceRecord& resource);
ResourceRecord resource_from_json(const nlohmann::json& json);

nlohmann::json to_json(const EventRecord& event);
EventRecord event_from_json(const nlohmann::json& json);

nlohmann::json to_json(const ThumbnailInfo& thumbnail);
ThumbnailInfo thumbnail_from_json(const nlohmann::json& json);

nlohmann::json to_json(const CaptureDocument& document);
CaptureDocument document_from_json(const nlohmann::json& json);

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_CAPTURE_CAPTURE_SCHEMA_H
