#include "capture_schema.h"

#include <stdexcept>
#include <utility>

namespace perfcattle {
namespace {

uint32_t json_u32(const nlohmann::json& source, const char* key, uint32_t fallback) {
  const auto it = source.find(key);
  if (it == source.end() || it->is_null()) {
    return fallback;
  }
  return it->get<uint32_t>();
}

uint64_t json_u64(const nlohmann::json& source, const char* key, uint64_t fallback) {
  const auto it = source.find(key);
  if (it == source.end() || it->is_null()) {
    return fallback;
  }
  return it->get<uint64_t>();
}

std::string json_string(const nlohmann::json& source, const char* key,
                        std::string fallback) {
  const auto it = source.find(key);
  if (it == source.end() || it->is_null()) {
    return fallback;
  }
  return it->get<std::string>();
}

nlohmann::json json_details(const nlohmann::json& source, const char* key) {
  const auto it = source.find(key);
  if (it == source.end() || it->is_null()) {
    return nlohmann::json::object();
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
  adapter.vendor_id = json_u32(source, "vendor_id", 0);
  adapter.device_id = json_u32(source, "device_id", 0);
  adapter.description = json_string(source, "description", "");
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
  frame.index = json_u32(source, "index", 0);
  frame.begin_ns = json_u64(source, "begin_ns", 0);
  frame.end_ns = json_u64(source, "end_ns", 0);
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
  resource.id = json_u32(source, "id", 0);
  resource.kind = json_string(source, "kind", "");
  resource.name = json_string(source, "name", "");
  resource.width = json_u32(source, "width", 0);
  resource.height = json_u32(source, "height", 0);
  resource.depth = json_u32(source, "depth", 0);
  resource.format = json_string(source, "format", "");
  resource.length = json_u64(source, "length", 0);
  resource.stride = json_u32(source, "stride", 0);
  resource.details = json_details(source, "details");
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
  event.index = json_u32(source, "index", 0);
  event.kind = json_string(source, "kind", "");
  event.name = json_string(source, "name", "");
  event.timestamp_ns = json_u64(source, "timestamp_ns", 0);
  event.details = json_details(source, "details");
  return event;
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
  return out;
}

CaptureDocument document_from_json(const nlohmann::json& source) {
  if (!source.is_object()) {
    throw std::runtime_error("capture document must be a JSON object");
  }

  CaptureDocument document;
  if (const auto it = source.find("format"); it != source.end() && !it->is_null()) {
    if (!it->is_string()) {
      throw std::runtime_error("capture format must be a string");
    }
    document.format = it->get<std::string>();
  }
  if (document.format != kCaptureFormat) {
    throw std::runtime_error("unsupported capture format: " + document.format);
  }

  if (const auto it = source.find("format_version");
      it != source.end() && !it->is_null()) {
    if (!it->is_number_integer() && !it->is_number_unsigned()) {
      throw std::runtime_error("capture format_version must be an integer");
    }
    document.format_version = it->get<uint32_t>();
  }
  if (document.format_version != kCaptureFormatVersion) {
    throw std::runtime_error("unsupported capture format_version: " +
                             std::to_string(document.format_version));
  }

  const auto api_it = source.find("api");
  if (api_it == source.end() || !api_it->is_string()) {
    throw std::runtime_error("capture document is missing a string api field");
  }
  const std::string api_name = api_it->get<std::string>();
  Api api = Api::Unknown;
  if (!api_from_string(api_name, api)) {
    throw std::runtime_error("unsupported capture api: " + api_name);
  }
  document.api = api;

  if (const auto it = source.find("adapter"); it != source.end() && !it->is_null()) {
    document.adapter = adapter_from_json(*it);
  }
  if (const auto it = source.find("frame"); it != source.end() && !it->is_null()) {
    document.frame = frame_from_json(*it);
  }

  if (const auto it = source.find("resources"); it != source.end() && !it->is_null()) {
    if (!it->is_array()) {
      throw std::runtime_error("capture resources must be an array");
    }
    for (const auto& item : *it) {
      document.resources.push_back(resource_from_json(item));
    }
  }
  if (const auto it = source.find("events"); it != source.end() && !it->is_null()) {
    if (!it->is_array()) {
      throw std::runtime_error("capture events must be an array");
    }
    for (const auto& item : *it) {
      document.events.push_back(event_from_json(item));
    }
  }
  if (const auto it = source.find("warnings"); it != source.end() && !it->is_null()) {
    if (!it->is_array()) {
      throw std::runtime_error("capture warnings must be an array");
    }
    for (const auto& item : *it) {
      if (!item.is_string()) {
        throw std::runtime_error("capture warnings must contain strings");
      }
      document.warnings.push_back(item.get<std::string>());
    }
  }
  if (const auto it = source.find("complete"); it != source.end() && !it->is_null()) {
    if (!it->is_boolean()) {
      throw std::runtime_error("capture complete must be a boolean");
    }
    document.complete = it->get<bool>();
  }
  return document;
}

}  // namespace perfcattle
