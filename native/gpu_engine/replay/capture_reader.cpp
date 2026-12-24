#include "capture_reader.h"

#include <nlohmann/json.hpp>

#include <cstdint>
#include <cstring>
#include <exception>
#include <fstream>
#include <iterator>
#include <stdexcept>
#include <string>
#include <system_error>
#include <vector>

namespace perfcattle {
namespace {

uint32_t read_u32(const char* data) {
  const auto* bytes = reinterpret_cast<const unsigned char*>(data);
  return static_cast<uint32_t>(bytes[0]) |
         (static_cast<uint32_t>(bytes[1]) << 8) |
         (static_cast<uint32_t>(bytes[2]) << 16) |
         (static_cast<uint32_t>(bytes[3]) << 24);
}

struct BinaryParseResult {
  CaptureDocument document;
  bool saw_header = false;
  bool saw_end = false;
  bool end_complete = false;
  bool integrity_ok = true;
  std::vector<std::string> parse_warnings;
};

bool parse_json_object(const std::string& payload, nlohmann::json& out) {
  try {
    out = nlohmann::json::parse(payload);
  } catch (const std::exception&) {
    return false;
  }
  return out.is_object();
}

BinaryParseResult parse_binary(const std::filesystem::path& binary_path,
                               uint64_t file_size) {
  BinaryParseResult result;
  result.document.format = kCaptureFormat;
  result.document.format_version = kCaptureFormatVersion;

  std::ifstream in(binary_path, std::ios::binary);
  if (!in.is_open()) {
    throw std::runtime_error("failed to open capture binary: " +
                             binary_path.string());
  }

  char header[16] = {};
  in.read(header, sizeof(header));
  const std::streamsize header_bytes = in.gcount();
  if (header_bytes >= 8 && std::memcmp(header, kPccapMagic, 8) != 0) {
    throw std::runtime_error("invalid capture magic in '" + binary_path.string() +
                             "'");
  }
  if (header_bytes < 16) {
    result.integrity_ok = false;
    result.parse_warnings.push_back(
        "capture binary header is truncated (" +
        std::to_string(static_cast<long long>(header_bytes)) +
        " of 16 bytes)");
    return result;
  }

  const uint32_t format_version = read_u32(header + 8);
  if (format_version != kCaptureFormatVersion) {
    throw std::runtime_error(
        "unsupported capture format version " + std::to_string(format_version) +
        " in '" + binary_path.string() + "'");
  }
  const uint32_t api_code = read_u32(header + 12);
  Api api = Api::Unknown;
  if (!api_from_code(api_code, api)) {
    throw std::runtime_error("unsupported capture api code " +
                             std::to_string(api_code) + " in '" +
                             binary_path.string() + "'");
  }
  result.document.api = api;
  result.saw_header = true;

  uint64_t offset = 16;
  while (true) {
    if (offset >= file_size) {
      result.integrity_ok = false;
      result.parse_warnings.push_back(
          "capture binary ends without an end record (offset " +
          std::to_string(offset) + ")");
      break;
    }
    const uint64_t remaining = file_size - offset;
    if (remaining < 8) {
      result.integrity_ok = false;
      result.parse_warnings.push_back(
          "capture binary record header is truncated at offset " +
          std::to_string(offset) + " (" + std::to_string(remaining) +
          " bytes available)");
      break;
    }

    char record_header[8];
    in.read(record_header, sizeof(record_header));
    if (in.gcount() != static_cast<std::streamsize>(sizeof(record_header))) {
      result.integrity_ok = false;
      result.parse_warnings.push_back(
          "capture binary record header is truncated at offset " +
          std::to_string(offset));
      break;
    }
    const uint32_t record_type = read_u32(record_header);
    const uint32_t payload_length = read_u32(record_header + 4);
    const uint64_t record_offset = offset;
    offset += 8;

    const uint64_t payload_available = file_size - offset;
    if (payload_length > payload_available) {
      result.integrity_ok = false;
      result.parse_warnings.push_back(
          "capture binary record payload is truncated at offset " +
          std::to_string(record_offset) + " (type " +
          std::to_string(record_type) + ", needs " +
          std::to_string(payload_length) + " bytes, " +
          std::to_string(payload_available) + " available)");
      break;
    }

    std::string payload(payload_length, '\0');
    if (payload_length > 0) {
      in.read(payload.data(), static_cast<std::streamsize>(payload_length));
      if (in.gcount() != static_cast<std::streamsize>(payload_length)) {
        result.integrity_ok = false;
        result.parse_warnings.push_back(
            "capture binary record payload is truncated at offset " +
            std::to_string(record_offset));
        break;
      }
    }
    offset += payload_length;

    if (record_type == kRecordEnd) {
      result.saw_end = true;
      nlohmann::json end_json;
      if (!parse_json_object(payload, end_json) ||
          !end_json.contains("complete") ||
          !end_json["complete"].is_boolean()) {
        result.integrity_ok = false;
        result.end_complete = false;
        result.document.complete = false;
        result.parse_warnings.push_back(
            "invalid end record at offset " + std::to_string(record_offset));
      } else {
        result.end_complete = end_json["complete"].get<bool>();
        result.document.complete = result.end_complete;
      }
      if (offset < file_size) {
        result.integrity_ok = false;
        result.parse_warnings.push_back(
            "capture binary has trailing data after the end record at offset " +
            std::to_string(offset));
      }
      break;
    }

    if (record_type == kRecordResource || record_type == kRecordEvent ||
        record_type == kRecordWarning) {
      nlohmann::json record_json;
      if (!parse_json_object(payload, record_json)) {
        result.integrity_ok = false;
        result.parse_warnings.push_back(
            "record at offset " + std::to_string(record_offset) +
            " (type " + std::to_string(record_type) +
            ") does not contain a JSON object");
        continue;
      }
      try {
        if (record_type == kRecordResource) {
          result.document.resources.push_back(resource_from_json(record_json));
        } else if (record_type == kRecordEvent) {
          result.document.events.push_back(event_from_json(record_json));
        } else {
          const auto message_it = record_json.find("message");
          if (message_it == record_json.end() || !message_it->is_string()) {
            result.integrity_ok = false;
            result.parse_warnings.push_back(
                "invalid warning record at offset " +
                std::to_string(record_offset));
          } else {
            result.document.warnings.push_back(message_it->get<std::string>());
          }
        }
      } catch (const std::exception& error) {
        result.integrity_ok = false;
        result.parse_warnings.push_back(
            "invalid record at offset " + std::to_string(record_offset) +
            " (type " + std::to_string(record_type) + "): " + error.what());
      }
      continue;
    }

    result.parse_warnings.push_back(
        "skipped unknown record type " + std::to_string(record_type) +
        " at offset " + std::to_string(record_offset));
  }

  return result;
}

}  // namespace

CaptureDocument CaptureReader::read(const std::filesystem::path& path) {
  std::error_code ec;
  if (!std::filesystem::exists(path, ec) || ec) {
    throw std::runtime_error("capture path not found: " + path.string());
  }

  std::filesystem::path directory = path;
  std::error_code dir_ec;
  if (!std::filesystem::is_directory(directory, dir_ec) || dir_ec) {
    std::error_code file_ec;
    if (std::filesystem::is_regular_file(directory, file_ec) && !file_ec) {
      if (directory.filename() != kCaptureBinaryFilename) {
        throw std::runtime_error(
            "capture path is a regular file that is not " +
            std::string(kCaptureBinaryFilename) + ": " + directory.string());
      }
      directory = directory.parent_path();
      if (directory.empty()) {
        directory = ".";
      }
    } else {
      throw std::runtime_error("capture path is not a directory: " +
                               path.string());
    }
  }
  if (!std::filesystem::is_directory(directory, dir_ec) || dir_ec) {
    throw std::runtime_error("capture path is not a directory: " +
                             directory.string());
  }

  const std::filesystem::path binary_path = directory / kCaptureBinaryFilename;
  if (!std::filesystem::exists(binary_path, ec) || ec) {
    throw std::runtime_error("capture binary not found: " + binary_path.string());
  }
  const uint64_t file_size = std::filesystem::file_size(binary_path, ec);
  if (ec) {
    throw std::runtime_error("failed to inspect capture binary '" +
                             binary_path.string() + "': " + ec.message());
  }

  BinaryParseResult binary = parse_binary(binary_path, file_size);
  const bool binary_complete =
      binary.saw_end && binary.end_complete && binary.integrity_ok;

  const std::filesystem::path sidecar_path = directory / kCaptureSidecarFilename;
  std::error_code sidecar_ec;
  const bool has_sidecar =
      std::filesystem::exists(sidecar_path, sidecar_ec) && !sidecar_ec &&
      std::filesystem::is_regular_file(sidecar_path, sidecar_ec) && !sidecar_ec;

  CaptureDocument document;
  if (has_sidecar) {
    std::ifstream in(sidecar_path, std::ios::binary);
    if (!in.is_open()) {
      throw std::runtime_error("failed to open capture sidecar: " +
                               sidecar_path.string());
    }
    const std::string text((std::istreambuf_iterator<char>(in)),
                           std::istreambuf_iterator<char>());
    nlohmann::json sidecar_json;
    try {
      sidecar_json = nlohmann::json::parse(text);
    } catch (const std::exception& error) {
      throw std::runtime_error("invalid capture sidecar JSON '" +
                               sidecar_path.string() + "': " + error.what());
    }
    if (!sidecar_json.is_object()) {
      throw std::runtime_error("capture sidecar must be a JSON object: " +
                               sidecar_path.string());
    }
    try {
      document = document_from_json(sidecar_json);
    } catch (const std::exception& error) {
      throw std::runtime_error("invalid capture sidecar '" +
                               sidecar_path.string() + "': " + error.what());
    }

    if (binary.saw_header && document.api != binary.document.api) {
      throw std::runtime_error(
          "capture sidecar api '" + std::string(api_to_string(document.api)) +
          "' does not match capture binary api '" +
          std::string(api_to_string(binary.document.api)) + "' in '" +
          directory.string() + "'");
    }

    for (const std::string& warning : binary.parse_warnings) {
      document.warnings.push_back(warning);
    }
    if (!binary_complete) {
      const bool sidecar_claimed_complete = document.complete;
      document.complete = false;
      if (sidecar_claimed_complete && binary.parse_warnings.empty()) {
        document.warnings.push_back(
            "capture binary is incomplete; sidecar complete flag ignored");
      }
    }
  } else {
    document = binary.document;
    /* The binary format only stores the API and records; adapter and frame
     * metadata live exclusively in the JSON sidecar, so a capture without the
     * sidecar cannot be considered complete. */
    document.complete = false;
    for (const std::string& warning : binary.parse_warnings) {
      document.warnings.push_back(warning);
    }
    document.warnings.push_back(
        "capture sidecar missing: capture.json not found; adapter and frame "
        "metadata is unavailable; document reconstructed from binary records");
  }

  return document;
}

}  // namespace perfcattle
