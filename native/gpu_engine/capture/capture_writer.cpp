#include "capture_writer.h"

#include <cstdint>
#include <exception>
#include <limits>
#include <system_error>

namespace perfcattle {
namespace {

void append_u32(std::string& out, uint32_t value) {
  out.push_back(static_cast<char>(value & 0xFFu));
  out.push_back(static_cast<char>((value >> 8) & 0xFFu));
  out.push_back(static_cast<char>((value >> 16) & 0xFFu));
  out.push_back(static_cast<char>((value >> 24) & 0xFFu));
}

bool write_bytes(std::ofstream& stream, const char* data, std::size_t size) {
  stream.write(data, static_cast<std::streamsize>(size));
  return stream.good();
}

}  // namespace

CaptureWriter::CaptureWriter() = default;

CaptureWriter::~CaptureWriter() {
  if (binary_.is_open()) {
    binary_.close();
  }
}

bool CaptureWriter::open(const std::filesystem::path& dir, Api api) {
  last_error_.clear();
  if (open_) {
    return fail("capture writer is already open");
  }
  if (dir.empty()) {
    return fail("capture directory must not be empty");
  }
  Api normalized = Api::Unknown;
  if (!api_from_code(static_cast<uint32_t>(api), normalized) || normalized != api) {
    return fail(std::string("unsupported capture api: ") + api_to_string(api));
  }

  std::error_code ec;
  std::filesystem::create_directories(dir, ec);
  if (ec) {
    return fail("failed to create capture directory '" + dir.string() +
                "': " + ec.message());
  }
  if (!std::filesystem::is_directory(dir, ec) || ec) {
    return fail("capture path is not a directory: " + dir.string());
  }

  const std::filesystem::path binary_path = dir / kCaptureBinaryFilename;
  binary_.open(binary_path, std::ios::binary | std::ios::trunc);
  if (!binary_.is_open()) {
    return fail("failed to open capture binary for writing: " +
                binary_path.string());
  }

  std::string header(kPccapMagic, sizeof(kPccapMagic));
  append_u32(header, kCaptureFormatVersion);
  append_u32(header, static_cast<uint32_t>(api));
  if (!write_bytes(binary_, header.data(), header.size())) {
    binary_.close();
    return fail("failed to write capture header: " + binary_path.string());
  }
  binary_.flush();
  if (!binary_.good()) {
    binary_.close();
    return fail("failed to flush capture header: " + binary_path.string());
  }

  directory_ = dir;
  document_ = CaptureDocument{};
  document_.api = api;
  open_ = true;
  finished_ = false;
  last_error_.clear();
  return true;
}

void CaptureWriter::set_adapter(const AdapterInfo& adapter) {
  if (open_ && !finished_) {
    document_.adapter = adapter;
  }
}

void CaptureWriter::set_frame(const FrameInfo& frame) {
  if (open_ && !finished_) {
    document_.frame = frame;
  }
}

bool CaptureWriter::write_resource(const ResourceRecord& resource) {
  if (!write_record(kRecordResource, to_json(resource))) {
    return false;
  }
  document_.resources.push_back(resource);
  return true;
}

bool CaptureWriter::write_event(const EventRecord& event) {
  if (!write_record(kRecordEvent, to_json(event))) {
    return false;
  }
  document_.events.push_back(event);
  return true;
}

bool CaptureWriter::write_warning(const std::string& message) {
  const nlohmann::json payload = {{"message", message}};
  if (!write_record(kRecordWarning, payload)) {
    return false;
  }
  document_.warnings.push_back(message);
  return true;
}

bool CaptureWriter::finish(bool complete) {
  if (!open_ || finished_) {
    return fail("capture writer is not open");
  }

  const nlohmann::json end_payload = {{"complete", complete}};
  if (!write_record(kRecordEnd, end_payload)) {
    binary_.close();
    open_ = false;
    finished_ = true;
    return false;
  }

  document_.complete = complete;
  binary_.flush();
  const bool binary_ok = binary_.good();
  binary_.close();
  open_ = false;
  finished_ = true;
  if (!binary_ok) {
    return fail("failed to finalize capture binary: " +
                (directory_ / kCaptureBinaryFilename).string());
  }

  const std::filesystem::path sidecar_path = directory_ / kCaptureSidecarFilename;
  std::string text;
  try {
    text = to_json(document_).dump(2);
  } catch (const std::exception& error) {
    return fail(std::string("failed to serialize capture sidecar: ") + error.what());
  }
  text.push_back('\n');

  std::ofstream sidecar(sidecar_path, std::ios::binary | std::ios::trunc);
  if (!sidecar.is_open()) {
    return fail("failed to open capture sidecar for writing: " +
                sidecar_path.string());
  }
  if (!write_bytes(sidecar, text.data(), text.size())) {
    return fail("failed to write capture sidecar: " + sidecar_path.string());
  }
  sidecar.flush();
  if (!sidecar.good()) {
    return fail("failed to flush capture sidecar: " + sidecar_path.string());
  }
  sidecar.close();

  last_error_.clear();
  return true;
}

bool CaptureWriter::is_open() const noexcept {
  return open_ && !finished_;
}

const std::filesystem::path& CaptureWriter::directory() const noexcept {
  return directory_;
}

const CaptureDocument& CaptureWriter::document() const noexcept {
  return document_;
}

const std::string& CaptureWriter::last_error() const noexcept {
  return last_error_;
}

bool CaptureWriter::write_record(uint32_t type, const nlohmann::json& payload) {
  if (!open_ || finished_) {
    return fail("capture writer is not open");
  }
  std::string body;
  try {
    body = payload.dump();
  } catch (const std::exception& error) {
    return fail(std::string("failed to serialize capture record: ") + error.what());
  }
  if (body.size() > std::numeric_limits<uint32_t>::max()) {
    return fail("capture record payload is too large");
  }

  std::string header;
  append_u32(header, type);
  append_u32(header, static_cast<uint32_t>(body.size()));
  if (!write_bytes(binary_, header.data(), header.size()) ||
      !write_bytes(binary_, body.data(), body.size())) {
    return fail("failed to write capture record to binary file");
  }
  binary_.flush();
  if (!binary_.good()) {
    return fail("failed to flush capture record to binary file");
  }
  return true;
}

bool CaptureWriter::fail(const std::string& message) {
  last_error_ = message.empty() ? "unknown error" : message;
  return false;
}

}  // namespace perfcattle
