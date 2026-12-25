#include "capture_schema.h"

#include <limits>
#include <stdexcept>
#include <string>
#include <utility>

namespace perfcattle {
namespace {

constexpr uint64_t kU32Max = std::numeric_limits<uint32_t>::max();
constexpr uint64_t kU64Max = std::numeric_limits<uint64_t>::max();

uint64_t parse_unsigned_integer(const nlohmann::json& value,
                                const std::string& path,
                                uint64_t maximum) {
  if (value.is_number_unsigned()) {
    const uint64_t parsed = value.get<uint64_t>();
    if (parsed > maximum) {
      throw std::runtime_error(path + " is out of range: " +
                               std::to_string(parsed));
    }
    return parsed;
  }
  if (value.is_number_integer()) {
    const int64_t parsed = value.get<int64_t>();
    if (parsed < 0) {
      throw std::runtime_error(path + " must be >= 0, got " +
                               std::to_string(parsed));
    }
    if (static_cast<uint64_t>(parsed) > maximum) {
      throw std::runtime_error(path + " is out of range: " +
                               std::to_string(parsed));
    }
    return static_cast<uint64_t>(parsed);
  }
  throw std::runtime_error(path + " must be an integer");
}

const nlohmann::json& require_field(const nlohmann::json& source,
                                    const char* key, const std::string& path) {
  const auto it = source.find(key);
  if (it == source.end() || it->is_null()) {
    throw std::runtime_error("missing required field: " + path);
  }
  return *it;
}

uint32_t required_u32(const nlohmann::json& source, const char* key,
                      const std::string& path) {
  return static_cast<uint32_t>(
      parse_unsigned_integer(require_field(source, key, path), path, kU32Max));
}

uint64_t required_u64(const nlohmann::json& source, const char* key,
                      const std::string& path) {
  return parse_unsigned_integer(require_field(source, key, path), path, kU64Max);
}

std::string required_string(const nlohmann::json& source, const char* key,
                            const std::string& path, bool allow_empty = true) {
  const nlohmann::json& value = require_field(source, key, path);
  if (!value.is_string()) {
    throw std::runtime_error(path + " must be a string");
  }
  std::string parsed = value.get<std::string>();
  if (!allow_empty && parsed.empty()) {
    throw std::runtime_error(path + " must not be empty");
  }
  return parsed;
}

bool required_bool(const nlohmann::json& source, const char* key,
                   const std::string& path) {
  const nlohmann::json& value = require_field(source, key, path);
  if (!value.is_boolean()) {
    throw std::runtime_error(path + " must be a boolean");
  }
  return value.get<bool>();
}

uint32_t optional_u32(const nlohmann::json& source, const char* key,
                      const std::string& path, uint32_t fallback) {
  const auto it = source.find(key);
  if (it == source.end() || it->is_null()) {
    return fallback;
  }
  return static_cast<uint32_t>(parse_unsigned_integer(*it, path, kU32Max));
}

uint64_t optional_u64(const nlohmann::json& source, const char* key,
                      const std::string& path, uint64_t fallback) {
  const auto it = source.find(key);
  if (it == source.end() || it->is_null()) {
    return fallback;
  }
  return parse_unsigned_integer(*it, path, kU64Max);
}

std::string optional_string(const nlohmann::json& source, const char* key,
                            const std::string& path, std::string fallback) {
  const auto it = source.find(key);
  if (it == source.end() || it->is_null()) {
    return fallback;
  }
  if (!it->is_string()) {
    throw std::runtime_error(path + " must be a string");
  }
  return it->get<std::string>();
}

nlohmann::json optional_details(const nlohmann::json& source, const char* key,
                                const std::string& path) {
  const auto it = source.find(key);
  if (it == source.end() || it->is_null()) {
    return nlohmann::json::object();
  }
  if (!it->is_object()) {
    throw std::runtime_error(path + " must be a JSON object");
  }
  return *it;
}

nlohmann::json normalized_details(const nlohmann::json& details) {
  return details.is_null() ? nlohmann::json::object() : details;
}

}  // namespace

const char* api_to_string(Api api) noexcept {
  switch (api) {
    case Api::D3D11:
      return "d3d11";
    case Api::Vulkan:
      return "vulkan";
    case Api::GLES:
      return "gles";
    case Api::D3D12:
      return "d3d12";
    case Api::Unknown:
    default:
      return "unknown";
  }
}

bool api_from_string(const std::string& name, Api& out) noexcept {
  if (name == "d3d11") {
    out = Api::D3D11;
    return true;
  }
  if (name == "vulkan") {
    out = Api::Vulkan;
    return true;
  }
  if (name == "gles") {
    out = Api::GLES;
    return true;
  }
  if (name == "d3d12") {
    out = Api::D3D12;
    return true;
  }
  return false;
}

bool api_from_code(uint32_t code, Api& out) noexcept {
  switch (code) {
    case static_cast<uint32_t>(Api::D3D11):
      out = Api::D3D11;
      return true;
    case static_cast<uint32_t>(Api::Vulkan):
      out = Api::Vulkan;
      return true;
    case static_cast<uint32_t>(Api::GLES):
      out = Api::GLES;
      return true;
    case static_cast<uint32_t>(Api::D3D12):
      out = Api::D3D12;
      return true;
    default:
      return false;
  }
}

nlohmann::json to_json(const AdapterInfo& adapter) {
  nlohmann::json out = nlohmann::json::object();
  out["vendor_id"] = adapter.vendor_id;
  out["device_id"] = adapter.device_id;
  out["description"] = adapter.description;
  return out;
}

AdapterInfo adapter_from_json(const nlohmann::json& source) {
  if (!source.is_object()) {
    throw std::runtime_error("adapter must be a JSON object");
  }
  AdapterInfo adapter;
  adapter.vendor_id = required_u32(source, "vendor_id", "adapter.vendor_id");
  adapter.device_id = required_u32(source, "device_id", "adapter.device_id");
  adapter.description =
      required_string(source, "description", "adapter.description");
  return adapter;
}

nlohmann::json to_json(const FrameInfo& frame) {
  nlohmann::json out = nlohmann::json::object();
  out["index"] = frame.index;
  out["begin_ns"] = frame.begin_ns;
  out["end_ns"] = frame.end_ns;
  return out;
}

FrameInfo frame_from_json(const nlohmann::json& source) {
  if (!source.is_object()) {
    throw std::runtime_error("frame must be a JSON object");
  }
  FrameInfo frame;
  frame.index = required_u32(source, "index", "frame.index");
  frame.begin_ns = required_u64(source, "begin_ns", "frame.begin_ns");
  frame.end_ns = required_u64(source, "end_ns", "frame.end_ns");
  return frame;
}

nlohmann::json to_json(const ResourceRecord& resource) {
  nlohmann::json out = nlohmann::json::object();
  out["id"] = resource.id;
  out["kind"] = resource.kind;
  out["name"] = resource.name;
  out["width"] = resource.width;
  out["height"] = resource.height;
  out["depth"] = resource.depth;
  out["format"] = resource.format;
  out["length"] = resource.length;
  out["stride"] = resource.stride;
  out["details"] = normalized_details(resource.details);
  return out;
}

ResourceRecord resource_from_json(const nlohmann::json& source) {
  if (!source.is_object()) {
    throw std::runtime_error("resource record must be a JSON object");
  }
  ResourceRecord resource;
  resource.id = required_u32(source, "id", "resource.id");
  resource.kind = required_string(source, "kind", "resource.kind", false);
  resource.name = optional_string(source, "name", "resource.name", "");
  resource.width = optional_u32(source, "width", "resource.width", 0);
  resource.height = optional_u32(source, "height", "resource.height", 0);
  resource.depth = optional_u32(source, "depth", "resource.depth", 0);
  resource.format = optional_string(source, "format", "resource.format", "");
  resource.length = optional_u64(source, "length", "resource.length", 0);
  resource.stride = optional_u32(source, "stride", "resource.stride", 0);
  resource.details = optional_details(source, "details", "resource.details");
  return resource;
}

nlohmann::json to_json(const EventRecord& event) {
  nlohmann::json out = nlohmann::json::object();
  out["index"] = event.index;
  out["kind"] = event.kind;
  out["name"] = event.name;
  out["timestamp_ns"] = event.timestamp_ns;
  out["details"] = normalized_details(event.details);
  return out;
}

EventRecord event_from_json(const nlohmann::json& source) {
  if (!source.is_object()) {
    throw std::runtime_error("event record must be a JSON object");
  }
  EventRecord event;
  event.index = required_u32(source, "index", "event.index");
  event.kind = required_string(source, "kind", "event.kind", false);
  event.name = optional_string(source, "name", "event.name", "");
  event.timestamp_ns = required_u64(source, "timestamp_ns", "event.timestamp_ns");
  event.details = optional_details(source, "details", "event.details");
  return event;
}

nlohmann::json to_json(const ThumbnailInfo& thumbnail) {
  nlohmann::json out = nlohmann::json::object();
  out["file"] = thumbnail.file;
  out["width"] = thumbnail.width;
  out["height"] = thumbnail.height;
  out["format"] = thumbnail.format;
  return out;
}

ThumbnailInfo thumbnail_from_json(const nlohmann::json& source) {
  if (!source.is_object()) {
    throw std::runtime_error("thumbnail must be a JSON object");
  }
  ThumbnailInfo thumbnail;
  thumbnail.file = required_string(source, "file", "thumbnail.file", false);
  thumbnail.width = required_u32(source, "width", "thumbnail.width");
  if (thumbnail.width == 0u) {
    throw std::runtime_error("thumbnail.width must be greater than zero");
  }
  thumbnail.height = required_u32(source, "height", "thumbnail.height");
  if (thumbnail.height == 0u) {
    throw std::runtime_error("thumbnail.height must be greater than zero");
  }
  thumbnail.format = required_string(source, "format", "thumbnail.format");
  if (thumbnail.format != "rgba8" && thumbnail.format != "png") {
    throw std::runtime_error("unsupported thumbnail format: " +
                             thumbnail.format);
  }
  return thumbnail;
}

nlohmann::json to_json(const CaptureDocument& document) {
  nlohmann::json out = nlohmann::json::object();
  out["format"] = document.format;
  out["format_version"] = document.format_version;
  out["api"] = api_to_string(document.api);
  out["adapter"] = to_json(document.adapter);
  out["frame"] = to_json(document.frame);
  out["resources"] = nlohmann::json::array();
  for (const ResourceRecord& resource : document.resources) {
    out["resources"].push_back(to_json(resource));
  }
  out["events"] = nlohmann::json::array();
  for (const EventRecord& event : document.events) {
    out["events"].push_back(to_json(event));
  }
  out["warnings"] = document.warnings;
  out["complete"] = document.complete;
  if (document.thumbnail.has_value()) {
    out["thumbnail"] = to_json(*document.thumbnail);
  }
  return out;
}

CaptureDocument document_from_json(const nlohmann::json& source) {
  if (!source.is_object()) {
    throw std::runtime_error("capture document must be a JSON object");
  }

  CaptureDocument document;
  document.format = required_string(source, "format", "format");
  if (document.format != kCaptureFormat) {
    throw std::runtime_error("unsupported capture format: " + document.format);
  }

  document.format_version = required_u32(source, "format_version",
                                          "format_version");
  if (document.format_version != kCaptureFormatVersion) {
    throw std::runtime_error("unsupported capture format_version: " +
                             std::to_string(document.format_version));
  }

  const std::string api_name = required_string(source, "api", "api");
  Api api = Api::Unknown;
  if (!api_from_string(api_name, api)) {
    throw std::runtime_error("unsupported capture api: " + api_name);
  }
  document.api = api;

  document.adapter = adapter_from_json(require_field(source, "adapter", "adapter"));

  document.frame = frame_from_json(require_field(source, "frame", "frame"));

  const nlohmann::json& resources = require_field(source, "resources", "resources");
  if (!resources.is_array()) {
    throw std::runtime_error("capture resources must be an array");
  }
  for (const auto& item : resources) {
    document.resources.push_back(resource_from_json(item));
  }

  const nlohmann::json& events = require_field(source, "events", "events");
  if (!events.is_array()) {
    throw std::runtime_error("capture events must be an array");
  }
  for (const auto& item : events) {
    document.events.push_back(event_from_json(item));
  }

  const nlohmann::json& warnings = require_field(source, "warnings", "warnings");
  if (!warnings.is_array()) {
    throw std::runtime_error("capture warnings must be an array");
  }
  for (const auto& item : warnings) {
    if (!item.is_string()) {
      throw std::runtime_error("capture warnings must contain strings");
    }
    document.warnings.push_back(item.get<std::string>());
  }

  document.complete = required_bool(source, "complete", "complete");

  const auto thumbnail_it = source.find("thumbnail");
  if (thumbnail_it != source.end() && !thumbnail_it->is_null()) {
    document.thumbnail = thumbnail_from_json(*thumbnail_it);
  }
  return document;
}

}  // namespace perfcattle
