#include <gtest/gtest.h>

#include "capture_schema.h"
#include "capture_writer.h"
#include "capture_reader.h"

#include <nlohmann/json.hpp>

#include <array>
#include <atomic>
#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <stdexcept>
#include <string>
#include <system_error>
#include <vector>

namespace fs = std::filesystem;
using perfcattle::AdapterInfo;
using perfcattle::Api;
using perfcattle::CaptureDocument;
using perfcattle::CaptureReader;
using perfcattle::CaptureWriter;
using perfcattle::EventRecord;
using perfcattle::FrameInfo;
using perfcattle::ResourceRecord;
using perfcattle::ThumbnailInfo;

namespace {

class TempDir {
 public:
  explicit TempDir(const std::string& name) {
    static std::atomic<uint64_t> counter{0};
    const uint64_t sequence = counter.fetch_add(1, std::memory_order_relaxed);
    const uint64_t stamp = static_cast<uint64_t>(
        std::chrono::steady_clock::now().time_since_epoch().count());
    std::error_code ec;
    path_ = fs::temp_directory_path(ec) /
            ("perfcattle_task3_" + name + "_" + std::to_string(stamp) + "_" +
             std::to_string(sequence));
    fs::remove_all(path_, ec);
    fs::create_directories(path_, ec);
    EXPECT_FALSE(ec) << "failed to create temp dir: " << ec.message();
  }

  ~TempDir() {
    std::error_code ec;
    fs::remove_all(path_, ec);
  }

  TempDir(const TempDir&) = delete;
  TempDir& operator=(const TempDir&) = delete;

  const fs::path& path() const { return path_; }

 private:
  fs::path path_;
};

std::string read_file(const fs::path& path) {
  std::ifstream in(path, std::ios::binary);
  return std::string((std::istreambuf_iterator<char>(in)),
                     std::istreambuf_iterator<char>());
}

void write_file(const fs::path& path, const std::string& bytes) {
  std::ofstream out(path, std::ios::binary | std::ios::trunc);
  ASSERT_TRUE(out.good());
  out.write(bytes.data(), static_cast<std::streamsize>(bytes.size()));
  ASSERT_TRUE(out.good());
}

void append_u32(std::string& out, uint32_t value) {
  out.push_back(static_cast<char>(value & 0xFFu));
  out.push_back(static_cast<char>((value >> 8) & 0xFFu));
  out.push_back(static_cast<char>((value >> 16) & 0xFFu));
  out.push_back(static_cast<char>((value >> 24) & 0xFFu));
}

uint32_t read_u32(const std::string& bytes, size_t offset) {
  return static_cast<uint32_t>(static_cast<unsigned char>(bytes[offset])) |
         (static_cast<uint32_t>(static_cast<unsigned char>(bytes[offset + 1])) << 8) |
         (static_cast<uint32_t>(static_cast<unsigned char>(bytes[offset + 2])) << 16) |
         (static_cast<uint32_t>(static_cast<unsigned char>(bytes[offset + 3])) << 24);
}

void append_record(std::string& out, uint32_t type, const std::string& payload) {
  append_u32(out, type);
  append_u32(out, static_cast<uint32_t>(payload.size()));
  out.append(payload);
}

std::string make_header(uint32_t format_version, uint32_t api_code) {
  std::string header("PCGPUCAP", 8);
  append_u32(header, format_version);
  append_u32(header, api_code);
  return header;
}

ResourceRecord make_texture_resource() {
  ResourceRecord resource;
  resource.id = 1;
  resource.kind = "texture2d";
  resource.name = "albedo";
  resource.width = 1920;
  resource.height = 1080;
  resource.depth = 1;
  resource.format = "DXGI_FORMAT_R8G8B8A8_UNORM";
  resource.length = 0;
  resource.stride = 0;
  resource.details = {{"bind_flags", 32}};
  return resource;
}

CaptureDocument write_sample_capture(const fs::path& dir) {
  CaptureWriter writer;
  EXPECT_TRUE(writer.open(dir, Api::D3D11)) << writer.last_error();
  writer.set_adapter(AdapterInfo{0x10DE, 0x2484, "Synthetic GPU"});
  writer.set_frame(FrameInfo{7, 1000, 26000});
  EXPECT_TRUE(writer.write_resource(make_texture_resource())) << writer.last_error();
  EventRecord draw;
  draw.index = 0;
  draw.kind = "draw";
  draw.name = "draw indexed";
  draw.timestamp_ns = 3000;
  draw.details = {{"vertices", 0}, {"indices", 36}, {"instances", 1},
                  {"topology", "triangle_list"}};
  EXPECT_TRUE(writer.write_event(draw)) << writer.last_error();
  EXPECT_TRUE(writer.finish(true)) << writer.last_error();
  return CaptureReader::read(dir);
}

bool has_warning_containing(const CaptureDocument& doc, const std::string& needle) {
  for (const std::string& warning : doc.warnings) {
    if (warning.find(needle) != std::string::npos) {
      return true;
    }
  }
  return false;
}

}  // namespace

TEST(CaptureSchema, ApiNamesRoundTrip) {
  Api parsed = Api::Unknown;
  EXPECT_TRUE(perfcattle::api_from_string("d3d11", parsed));
  EXPECT_EQ(parsed, Api::D3D11);
  EXPECT_STREQ(perfcattle::api_to_string(parsed), "d3d11");

  EXPECT_TRUE(perfcattle::api_from_string("vulkan", parsed));
  EXPECT_EQ(parsed, Api::Vulkan);
  EXPECT_STREQ(perfcattle::api_to_string(parsed), "vulkan");

  EXPECT_TRUE(perfcattle::api_from_string("gles", parsed));
  EXPECT_EQ(parsed, Api::GLES);
  EXPECT_STREQ(perfcattle::api_to_string(parsed), "gles");

  EXPECT_TRUE(perfcattle::api_from_string("d3d12", parsed));
  EXPECT_EQ(parsed, Api::D3D12);
  EXPECT_STREQ(perfcattle::api_to_string(parsed), "d3d12");

  EXPECT_FALSE(perfcattle::api_from_string("metal", parsed));
  EXPECT_FALSE(perfcattle::api_from_string("", parsed));
}

TEST(CaptureSchema, WriteAndReadCompleteCaptureRoundTrips) {
  TempDir dir("write_read");
  {
    CaptureWriter writer;
    ASSERT_TRUE(writer.open(dir.path(), Api::D3D11)) << writer.last_error();
    writer.set_adapter(AdapterInfo{0x10DE, 0x2484, "Synthetic GPU"});
    writer.set_frame(FrameInfo{7, 1000, 26000});

    ASSERT_TRUE(writer.write_resource(make_texture_resource())) << writer.last_error();
    ResourceRecord buffer;
    buffer.id = 2;
    buffer.kind = "buffer";
    buffer.name = "vertex_buffer";
    buffer.length = 4096;
    buffer.stride = 32;
    buffer.details = {{"bind_flags", 1}};
    ASSERT_TRUE(writer.write_resource(buffer)) << writer.last_error();

    EventRecord bind;
    bind.index = 0;
    bind.kind = "bind";
    bind.name = "bind rtv";
    bind.timestamp_ns = 2000;
    bind.details = {{"slot", 0}};
    ASSERT_TRUE(writer.write_event(bind)) << writer.last_error();

    EventRecord draw;
    draw.index = 1;
    draw.kind = "draw";
    draw.name = "draw indexed";
    draw.timestamp_ns = 3000;
    draw.details = {{"vertices", 0}, {"indices", 36}, {"instances", 1},
                    {"topology", "triangle_list"}};
    ASSERT_TRUE(writer.write_event(draw)) << writer.last_error();

    ASSERT_TRUE(writer.write_warning("synthetic warning")) << writer.last_error();
    ASSERT_TRUE(writer.finish(true)) << writer.last_error();
    EXPECT_FALSE(writer.is_open());
  }

  const fs::path binary_path = dir.path() / "capture.pccap";
  const fs::path sidecar_path = dir.path() / "capture.json";
  ASSERT_TRUE(fs::exists(binary_path));
  ASSERT_TRUE(fs::exists(sidecar_path));

  const std::string binary = read_file(binary_path);
  ASSERT_GE(binary.size(), 16u);
  EXPECT_EQ(binary.substr(0, 8), "PCGPUCAP");
  EXPECT_EQ(read_u32(binary, 8), 1u);
  EXPECT_EQ(read_u32(binary, 12), 1u);

  const CaptureDocument doc = CaptureReader::read(dir.path());
  EXPECT_TRUE(doc.complete);
  EXPECT_EQ(doc.format, "perfcattle-gpu-capture");
  EXPECT_EQ(doc.format_version, 1u);
  EXPECT_EQ(doc.api, Api::D3D11);
  EXPECT_EQ(doc.adapter.vendor_id, 0x10DEu);
  EXPECT_EQ(doc.adapter.device_id, 0x2484u);
  EXPECT_EQ(doc.adapter.description, "Synthetic GPU");
  EXPECT_EQ(doc.frame.index, 7u);
  EXPECT_EQ(doc.frame.begin_ns, 1000u);
  EXPECT_EQ(doc.frame.end_ns, 26000u);

  ASSERT_EQ(doc.resources.size(), 2u);
  EXPECT_EQ(doc.resources[0].id, 1u);
  EXPECT_EQ(doc.resources[0].kind, "texture2d");
  EXPECT_EQ(doc.resources[0].name, "albedo");
  EXPECT_EQ(doc.resources[0].width, 1920u);
  EXPECT_EQ(doc.resources[0].height, 1080u);
  EXPECT_EQ(doc.resources[0].depth, 1u);
  EXPECT_EQ(doc.resources[0].format, "DXGI_FORMAT_R8G8B8A8_UNORM");
  EXPECT_EQ(doc.resources[0].length, 0u);
  EXPECT_EQ(doc.resources[0].stride, 0u);
  EXPECT_EQ(doc.resources[0].details.at("bind_flags"), 32);
  EXPECT_EQ(doc.resources[1].id, 2u);
  EXPECT_EQ(doc.resources[1].kind, "buffer");
  EXPECT_EQ(doc.resources[1].length, 4096u);
  EXPECT_EQ(doc.resources[1].stride, 32u);

  ASSERT_EQ(doc.events.size(), 2u);
  EXPECT_EQ(doc.events[0].index, 0u);
  EXPECT_EQ(doc.events[0].kind, "bind");
  EXPECT_EQ(doc.events[0].name, "bind rtv");
  EXPECT_EQ(doc.events[0].timestamp_ns, 2000u);
  EXPECT_EQ(doc.events[0].details.at("slot"), 0);
  EXPECT_EQ(doc.events[1].index, 1u);
  EXPECT_EQ(doc.events[1].kind, "draw");
  EXPECT_EQ(doc.events[1].timestamp_ns, 3000u);
  EXPECT_EQ(doc.events[1].details.at("indices"), 36);
  EXPECT_EQ(doc.events[1].details.at("topology"), "triangle_list");

  ASSERT_EQ(doc.warnings.size(), 1u);
  EXPECT_EQ(doc.warnings[0], "synthetic warning");

  const nlohmann::json sidecar = nlohmann::json::parse(read_file(sidecar_path));
  ASSERT_TRUE(sidecar.is_object());
  EXPECT_EQ(sidecar.at("format"), "perfcattle-gpu-capture");
  EXPECT_EQ(sidecar.at("format_version"), 1);
  EXPECT_EQ(sidecar.at("api"), "d3d11");
  EXPECT_EQ(sidecar.at("adapter").at("vendor_id"), 0x10DE);
  EXPECT_EQ(sidecar.at("adapter").at("device_id"), 0x2484);
  EXPECT_EQ(sidecar.at("adapter").at("description"), "Synthetic GPU");
  EXPECT_EQ(sidecar.at("frame").at("index"), 7);
  EXPECT_EQ(sidecar.at("frame").at("begin_ns"), 1000);
  EXPECT_EQ(sidecar.at("frame").at("end_ns"), 26000);
  ASSERT_EQ(sidecar.at("resources").size(), 2u);
  EXPECT_EQ(sidecar.at("resources")[1].at("kind"), "buffer");
  ASSERT_EQ(sidecar.at("events").size(), 2u);
  EXPECT_EQ(sidecar.at("events")[1].at("details").at("topology"), "triangle_list");
  ASSERT_EQ(sidecar.at("warnings").size(), 1u);
  EXPECT_EQ(sidecar.at("warnings")[0], "synthetic warning");
  EXPECT_EQ(sidecar.at("complete"), true);
}

TEST(CaptureSchema, FinishFalseMarksCaptureIncomplete) {
  TempDir dir("finish_false");
  {
    CaptureWriter writer;
    ASSERT_TRUE(writer.open(dir.path(), Api::Vulkan)) << writer.last_error();
    writer.set_adapter(AdapterInfo{1, 2, "Vulkan adapter"});
    writer.set_frame(FrameInfo{0, 500, 500});
    ASSERT_TRUE(writer.write_event(EventRecord{0, "present", "present", 600, {}}))
        << writer.last_error();
    ASSERT_TRUE(writer.finish(false)) << writer.last_error();
  }

  const CaptureDocument doc = CaptureReader::read(dir.path());
  EXPECT_FALSE(doc.complete);
  EXPECT_EQ(doc.api, Api::Vulkan);
  ASSERT_EQ(doc.events.size(), 1u);
  EXPECT_EQ(doc.events[0].kind, "present");

  const nlohmann::json sidecar =
      nlohmann::json::parse(read_file(dir.path() / "capture.json"));
  EXPECT_EQ(sidecar.at("complete"), false);
}

TEST(CaptureWriter, RejectsOperationsBeforeOpen) {
  CaptureWriter writer;
  ResourceRecord resource = make_texture_resource();
  EventRecord event{0, "draw", "draw", 1, {}};
  EXPECT_FALSE(writer.write_resource(resource));
  EXPECT_FALSE(writer.write_event(event));
  EXPECT_FALSE(writer.write_warning("not open"));
  EXPECT_FALSE(writer.finish(true));
  EXPECT_FALSE(writer.last_error().empty());
}

TEST(CaptureReader, TruncatedEndRecordIsReportedIncomplete) {
  TempDir dir("truncated_end");
  write_sample_capture(dir.path());

  const fs::path binary_path = dir.path() / "capture.pccap";
  std::string binary = read_file(binary_path);
  ASSERT_GT(binary.size(), 5u);
  binary.resize(binary.size() - 3);  // cut inside the end record payload
  write_file(binary_path, binary);

  const CaptureDocument doc = CaptureReader::read(dir.path());
  EXPECT_FALSE(doc.complete);
  ASSERT_FALSE(doc.warnings.empty());
  EXPECT_TRUE(has_warning_containing(doc, "truncat") ||
              has_warning_containing(doc, "incomplete"));
  // The sidecar still supplies the records that were captured.
  EXPECT_EQ(doc.resources.size(), 1u);
  EXPECT_EQ(doc.events.size(), 1u);
}

TEST(CaptureReader, TruncatedRecordKeepsEarlierRecords) {
  TempDir dir("truncated_record");
  {
    CaptureWriter writer;
    ASSERT_TRUE(writer.open(dir.path(), Api::D3D11)) << writer.last_error();
    ASSERT_TRUE(writer.write_resource(make_texture_resource()));
    ResourceRecord second;
    second.id = 2;
    second.kind = "buffer";
    second.name = "second";
    second.length = 128;
    ASSERT_TRUE(writer.write_resource(second));
    ASSERT_TRUE(writer.finish(true));
  }

  const fs::path binary_path = dir.path() / "capture.pccap";
  const fs::path sidecar_path = dir.path() / "capture.json";
  std::string binary = read_file(binary_path);
  ASSERT_GT(binary.size(), 24u);
  const uint32_t first_payload_length = read_u32(binary, 20);
  const size_t second_record_start = 16u + 8u + first_payload_length;
  ASSERT_LT(second_record_start + 10u, binary.size());
  binary.resize(second_record_start + 10u);  // cut inside the second payload
  write_file(binary_path, binary);
  std::error_code ec;
  fs::remove(sidecar_path, ec);
  ASSERT_FALSE(fs::exists(sidecar_path));

  const CaptureDocument doc = CaptureReader::read(dir.path());
  EXPECT_FALSE(doc.complete);
  ASSERT_FALSE(doc.warnings.empty());
  ASSERT_EQ(doc.resources.size(), 1u);
  EXPECT_EQ(doc.resources[0].name, "albedo");
}

TEST(CaptureReader, UnknownRecordTypeIsSkippedWithWarning) {
  TempDir dir("unknown_record");
  ResourceRecord resource = make_texture_resource();
  EventRecord event{3, "draw", "draw triangles", 4000, {{"vertices", 3}}};

  std::string binary = make_header(1, 1);
  append_record(binary, 1, perfcattle::to_json(resource).dump());
  append_record(binary, 42, "{\"future_record\":true}");
  append_record(binary, 2, perfcattle::to_json(event).dump());
  append_record(binary, 4, "{\"complete\":true}");
  write_file(dir.path() / "capture.pccap", binary);

  const CaptureDocument doc = CaptureReader::read(dir.path());
  EXPECT_FALSE(doc.complete);
  ASSERT_EQ(doc.resources.size(), 1u);
  EXPECT_EQ(doc.resources[0].name, "albedo");
  ASSERT_EQ(doc.events.size(), 1u);
  EXPECT_EQ(doc.events[0].kind, "draw");
  EXPECT_EQ(doc.events[0].details.at("vertices"), 3);
  EXPECT_TRUE(has_warning_containing(doc, "unknown record type") ||
              has_warning_containing(doc, "42"));
  EXPECT_TRUE(has_warning_containing(doc, "adapter and frame metadata"));
}

TEST(CaptureReader, UnknownJsonFieldsInSidecarAreTolerated) {
  TempDir dir("unknown_fields_sidecar");
  write_sample_capture(dir.path());

  const fs::path sidecar_path = dir.path() / "capture.json";
  nlohmann::json sidecar = nlohmann::json::parse(read_file(sidecar_path));
  sidecar["future_top_level"] = {{"nested", {1, 2, 3}}};
  sidecar["adapter"]["future_adapter_field"] = "ignored";
  sidecar["frame"]["future_frame_field"] = true;
  sidecar["resources"][0]["future_resource_field"] = {{"x", 1}};
  sidecar["events"][0]["future_event_field"] = {1, 2, 3};
  {
    std::ofstream out(sidecar_path, std::ios::binary | std::ios::trunc);
    ASSERT_TRUE(out.good());
    out << sidecar.dump(2);
  }

  const CaptureDocument doc = CaptureReader::read(dir.path());
  EXPECT_TRUE(doc.complete);
  EXPECT_TRUE(doc.warnings.empty());
  ASSERT_EQ(doc.resources.size(), 1u);
  EXPECT_EQ(doc.resources[0].name, "albedo");
  ASSERT_EQ(doc.events.size(), 1u);
  EXPECT_EQ(doc.events[0].name, "draw indexed");
}

TEST(CaptureReader, UnknownJsonFieldsInBinaryRecordsAreTolerated) {
  TempDir dir("unknown_fields_binary");
  ResourceRecord resource = make_texture_resource();
  nlohmann::json resource_json = perfcattle::to_json(resource);
  resource_json["future_resource_field"] = {{"x", 1}};
  EventRecord event{0, "dispatch", "dispatch", 10, {{"groups_x", 4}}};
  nlohmann::json event_json = perfcattle::to_json(event);
  event_json["future_event_field"] = "ignored";

  std::string binary = make_header(1, 1);
  append_record(binary, 1, resource_json.dump());
  append_record(binary, 2, event_json.dump());
  append_record(binary, 4, "{\"complete\":true}");
  write_file(dir.path() / "capture.pccap", binary);

  const CaptureDocument doc = CaptureReader::read(dir.path());
  EXPECT_FALSE(doc.complete);
  ASSERT_EQ(doc.resources.size(), 1u);
  EXPECT_EQ(doc.resources[0].kind, "texture2d");
  ASSERT_EQ(doc.events.size(), 1u);
  EXPECT_EQ(doc.events[0].kind, "dispatch");
  EXPECT_EQ(doc.events[0].details.at("groups_x"), 4);
  EXPECT_TRUE(has_warning_containing(doc, "adapter and frame metadata"));
}

TEST(CaptureReader, InvalidMagicThrows) {
  TempDir dir("invalid_magic");
  std::string binary("BADMAGIC", 8);
  append_u32(binary, 1);
  append_u32(binary, 1);
  append_record(binary, 4, "{\"complete\":true}");
  write_file(dir.path() / "capture.pccap", binary);

  EXPECT_THROW(CaptureReader::read(dir.path()), std::runtime_error);
}

TEST(CaptureReader, UnsupportedFormatVersionThrows) {
  TempDir dir("unsupported_version");
  std::string binary = make_header(2, 1);
  append_record(binary, 4, "{\"complete\":true}");
  write_file(dir.path() / "capture.pccap", binary);

  EXPECT_THROW(CaptureReader::read(dir.path()), std::runtime_error);
}

TEST(CaptureReader, UnsupportedApiCodeThrows) {
  TempDir dir("unsupported_api");
  std::string binary = make_header(1, 99);
  append_record(binary, 4, "{\"complete\":true}");
  write_file(dir.path() / "capture.pccap", binary);

  EXPECT_THROW(CaptureReader::read(dir.path()), std::runtime_error);
}

TEST(CaptureReader, UnsupportedSidecarVersionThrows) {
  TempDir dir("unsupported_sidecar_version");
  write_sample_capture(dir.path());

  const fs::path sidecar_path = dir.path() / "capture.json";
  nlohmann::json sidecar = nlohmann::json::parse(read_file(sidecar_path));
  sidecar["format_version"] = 2;
  {
    std::ofstream out(sidecar_path, std::ios::binary | std::ios::trunc);
    ASSERT_TRUE(out.good());
    out << sidecar.dump(2);
  }

  EXPECT_THROW(CaptureReader::read(dir.path()), std::runtime_error);
}

TEST(CaptureWriter, OpenRemovesStaleSidecarFromPreviousCapture) {
  TempDir dir("stale_sidecar_open");
  {
    CaptureWriter writer;
    ASSERT_TRUE(writer.open(dir.path(), Api::D3D11)) << writer.last_error();
    ASSERT_TRUE(writer.write_event(EventRecord{0, "clear", "Clear", 100, {{}}}));
    ASSERT_TRUE(writer.finish(true)) << writer.last_error();
  }
  const fs::path sidecar_path = dir.path() / "capture.json";
  ASSERT_TRUE(fs::exists(sidecar_path));

  CaptureWriter second;
  ASSERT_TRUE(second.open(dir.path(), Api::Vulkan)) << second.last_error();
  // The stale complete sidecar must be gone while the new capture is open.
  EXPECT_FALSE(fs::exists(sidecar_path));
  ASSERT_TRUE(second.write_event(EventRecord{0, "draw", "Draw", 200, {{}}}));
  ASSERT_TRUE(second.finish(false)) << second.last_error();
  const nlohmann::json sidecar =
      nlohmann::json::parse(read_file(sidecar_path));
  EXPECT_EQ(sidecar.at("api"), "vulkan");
  EXPECT_EQ(sidecar.at("complete"), false);
}

TEST(CaptureWriter, OpenRejectsUnsupportedApi) {
  TempDir dir("unsupported_writer_api");
  CaptureWriter writer;
  EXPECT_FALSE(writer.open(dir.path(), Api::Unknown));
  EXPECT_FALSE(writer.last_error().empty());
  EXPECT_FALSE(writer.open(dir.path(), static_cast<Api>(99)));
  EXPECT_FALSE(writer.is_open());
}

TEST(CaptureReader, TruncatedHeaderIsReportedIncomplete) {
  TempDir dir("truncated_header");
  std::string binary = make_header(1, 1);
  binary.resize(10);  // magic + partial format version
  write_file(dir.path() / "capture.pccap", binary);

  const CaptureDocument doc = CaptureReader::read(dir.path());
  EXPECT_FALSE(doc.complete);
  ASSERT_FALSE(doc.warnings.empty());
  EXPECT_TRUE(has_warning_containing(doc, "truncated"));
  EXPECT_TRUE(has_warning_containing(doc, "adapter and frame metadata"));
}

TEST(CaptureReader, TrailingBytesAfterEndAreReportedIncomplete) {
  TempDir dir("trailing_bytes");
  write_sample_capture(dir.path());

  const fs::path binary_path = dir.path() / "capture.pccap";
  std::string binary = read_file(binary_path);
  binary.append("trailing-garbage");
  write_file(binary_path, binary);

  const CaptureDocument doc = CaptureReader::read(dir.path());
  EXPECT_FALSE(doc.complete);
  EXPECT_TRUE(has_warning_containing(doc, "trailing"));
  EXPECT_EQ(doc.resources.size(), 1u);
  EXPECT_EQ(doc.events.size(), 1u);
}

TEST(CaptureReader, MissingSidecarIsIncompleteAndWarns) {
  TempDir dir("missing_sidecar");
  write_sample_capture(dir.path());

  const fs::path sidecar_path = dir.path() / "capture.json";
  std::error_code ec;
  fs::remove(sidecar_path, ec);
  ASSERT_FALSE(fs::exists(sidecar_path));

  const CaptureDocument doc = CaptureReader::read(dir.path());
  EXPECT_FALSE(doc.complete);
  EXPECT_TRUE(has_warning_containing(doc, "capture sidecar missing"));
  EXPECT_TRUE(has_warning_containing(doc, "adapter and frame metadata"));
  // Records read from the binary are preserved.
  ASSERT_EQ(doc.resources.size(), 1u);
  EXPECT_EQ(doc.resources[0].name, "albedo");
  ASSERT_EQ(doc.events.size(), 1u);
  EXPECT_EQ(doc.events[0].kind, "draw");
  // Adapter/frame metadata is not available in the binary format.
  EXPECT_EQ(doc.adapter.vendor_id, 0u);
  EXPECT_EQ(doc.frame.index, 0u);
}

TEST(CaptureReader, SidecarApiMismatchWithBinaryThrows) {
  TempDir dir("sidecar_api_mismatch");
  write_sample_capture(dir.path());

  const fs::path sidecar_path = dir.path() / "capture.json";
  nlohmann::json sidecar = nlohmann::json::parse(read_file(sidecar_path));
  sidecar["api"] = "vulkan";
  {
    std::ofstream out(sidecar_path, std::ios::binary | std::ios::trunc);
    ASSERT_TRUE(out.good());
    out << sidecar.dump(2);
  }

  EXPECT_THROW(CaptureReader::read(dir.path()), std::runtime_error);
}

TEST(CaptureReader, RejectsRegularFileNotNamedCapturePccap) {
  TempDir dir("regular_file");
  const fs::path other = dir.path() / "other.bin";
  write_file(other, "not a capture");

  EXPECT_THROW(CaptureReader::read(other), std::runtime_error);
}

namespace {

nlohmann::json make_valid_document_json() {
  CaptureDocument document;
  document.api = Api::D3D11;
  document.adapter = AdapterInfo{1, 2, "Synthetic GPU"};
  document.frame = FrameInfo{0, 10, 20};
  document.resources.push_back(make_texture_resource());
  EventRecord event;
  event.index = 0;
  event.kind = "draw";
  event.name = "draw";
  event.timestamp_ns = 15;
  document.events.push_back(event);
  document.complete = true;
  return perfcattle::to_json(document);
}

}  // namespace

TEST(CaptureSchema, DocumentFromJsonRequiresAllTopLevelFields) {
  const char* fields[] = {"format",    "format_version", "api",
                          "adapter",   "frame",          "resources",
                          "events",    "warnings",       "complete"};
  for (const char* field : fields) {
    nlohmann::json missing = make_valid_document_json();
    missing.erase(field);
    EXPECT_THROW(perfcattle::document_from_json(missing), std::runtime_error)
        << "missing field: " << field;

    nlohmann::json nulled = make_valid_document_json();
    nulled[field] = nullptr;
    EXPECT_THROW(perfcattle::document_from_json(nulled), std::runtime_error)
        << "null field: " << field;
  }
}

TEST(CaptureSchema, DocumentFromJsonRejectsWrongTypesAndRanges) {
  const auto rejects = [](void (*mutate)(nlohmann::json&), const char* label) {
    nlohmann::json document = make_valid_document_json();
    mutate(document);
    EXPECT_THROW(perfcattle::document_from_json(document), std::runtime_error)
        << label;
  };
  rejects([](nlohmann::json& d) { d["format"] = 123; }, "format int");
  rejects([](nlohmann::json& d) { d["format"] = "other"; }, "format other");
  rejects([](nlohmann::json& d) { d["format_version"] = "1"; },
          "format_version string");
  rejects([](nlohmann::json& d) { d["format_version"] = true; },
          "format_version bool");
  rejects([](nlohmann::json& d) { d["format_version"] = 2; },
          "format_version 2");
  rejects([](nlohmann::json& d) { d["api"] = 5; }, "api int");
  rejects([](nlohmann::json& d) { d["api"] = "metal"; }, "api metal");
  rejects([](nlohmann::json& d) { d["adapter"] = nlohmann::json::array(); },
          "adapter array");
  rejects([](nlohmann::json& d) { d["frame"] = "frame"; }, "frame string");
  rejects([](nlohmann::json& d) { d["resources"] = nlohmann::json::object(); },
          "resources object");
  rejects([](nlohmann::json& d) { d["events"] = "events"; }, "events string");
  rejects([](nlohmann::json& d) { d["warnings"] = "warnings"; },
          "warnings string");
  rejects([](nlohmann::json& d) { d["warnings"] = nlohmann::json::array({1}); },
          "warnings item int");
  rejects([](nlohmann::json& d) { d["complete"] = "true"; },
          "complete string");
  rejects([](nlohmann::json& d) { d["complete"] = 1; }, "complete int");
}

TEST(CaptureSchema, AdapterAndFrameRequireFieldsAndRanges) {
  nlohmann::json adapter = {{"vendor_id", 1},
                            {"device_id", 2},
                            {"description", "gpu"}};
  nlohmann::json missing_vendor = adapter;
  missing_vendor.erase("vendor_id");
  EXPECT_THROW(perfcattle::adapter_from_json(missing_vendor),
               std::runtime_error);
  nlohmann::json null_vendor = adapter;
  null_vendor["vendor_id"] = nullptr;
  EXPECT_THROW(perfcattle::adapter_from_json(null_vendor), std::runtime_error);
  nlohmann::json negative_vendor = adapter;
  negative_vendor["vendor_id"] = -1;
  EXPECT_THROW(perfcattle::adapter_from_json(negative_vendor),
               std::runtime_error);
  nlohmann::json overflow_vendor = adapter;
  overflow_vendor["vendor_id"] = 4294967296ULL;
  EXPECT_THROW(perfcattle::adapter_from_json(overflow_vendor),
               std::runtime_error);
  nlohmann::json missing_description = adapter;
  missing_description.erase("description");
  EXPECT_THROW(perfcattle::adapter_from_json(missing_description),
               std::runtime_error);

  nlohmann::json frame = {{"index", 0}, {"begin_ns", 0}, {"end_ns", 0}};
  nlohmann::json missing_begin = frame;
  missing_begin.erase("begin_ns");
  EXPECT_THROW(perfcattle::frame_from_json(missing_begin), std::runtime_error);
  nlohmann::json negative_begin = frame;
  negative_begin["begin_ns"] = -1;
  EXPECT_THROW(perfcattle::frame_from_json(negative_begin), std::runtime_error);
  nlohmann::json overflow_index = frame;
  overflow_index["index"] = 4294967296ULL;
  EXPECT_THROW(perfcattle::frame_from_json(overflow_index), std::runtime_error);
  nlohmann::json string_end = frame;
  string_end["end_ns"] = "10";
  EXPECT_THROW(perfcattle::frame_from_json(string_end), std::runtime_error);
}

TEST(CaptureSchema, ResourceRecordRequiresIdAndKind) {
  nlohmann::json resource = {{"id", 1}, {"kind", "texture2d"}};
  EXPECT_NO_THROW(perfcattle::resource_from_json(resource));

  nlohmann::json missing_id = resource;
  missing_id.erase("id");
  EXPECT_THROW(perfcattle::resource_from_json(missing_id), std::runtime_error);

  nlohmann::json null_id = resource;
  null_id["id"] = nullptr;
  EXPECT_THROW(perfcattle::resource_from_json(null_id), std::runtime_error);

  nlohmann::json missing_kind = resource;
  missing_kind.erase("kind");
  EXPECT_THROW(perfcattle::resource_from_json(missing_kind), std::runtime_error);

  nlohmann::json empty_kind = resource;
  empty_kind["kind"] = "";
  EXPECT_THROW(perfcattle::resource_from_json(empty_kind), std::runtime_error);

  for (const char* bad : {"\"1\"", "-1", "true"}) {
    nlohmann::json value = resource;
    value["id"] = nlohmann::json::parse(bad);
    EXPECT_THROW(perfcattle::resource_from_json(value), std::runtime_error)
        << bad;
  }

  nlohmann::json overflow = resource;
  overflow["id"] = 4294967296ULL;
  EXPECT_THROW(perfcattle::resource_from_json(overflow), std::runtime_error);

  nlohmann::json bad_width = resource;
  bad_width["width"] = "1920";
  EXPECT_THROW(perfcattle::resource_from_json(bad_width), std::runtime_error);

  nlohmann::json bad_length = resource;
  bad_length["length"] = -1;
  EXPECT_THROW(perfcattle::resource_from_json(bad_length), std::runtime_error);

  nlohmann::json bad_details = resource;
  bad_details["details"] = nlohmann::json::array();
  EXPECT_THROW(perfcattle::resource_from_json(bad_details), std::runtime_error);
}

TEST(CaptureSchema, EventRecordRequiresIndexKindTimestamp) {
  nlohmann::json event = {{"index", 0}, {"kind", "draw"},
                          {"timestamp_ns", 5}};
  EXPECT_NO_THROW(perfcattle::event_from_json(event));

  for (const char* field : {"index", "kind", "timestamp_ns"}) {
    nlohmann::json missing = event;
    missing.erase(field);
    EXPECT_THROW(perfcattle::event_from_json(missing), std::runtime_error)
        << field;

    nlohmann::json nulled = event;
    nulled[field] = nullptr;
    EXPECT_THROW(perfcattle::event_from_json(nulled), std::runtime_error)
        << field;
  }

  nlohmann::json empty_kind = event;
  empty_kind["kind"] = "";
  EXPECT_THROW(perfcattle::event_from_json(empty_kind), std::runtime_error);

  nlohmann::json string_index = event;
  string_index["index"] = "0";
  EXPECT_THROW(perfcattle::event_from_json(string_index), std::runtime_error);

  nlohmann::json overflow_index = event;
  overflow_index["index"] = 4294967296ULL;
  EXPECT_THROW(perfcattle::event_from_json(overflow_index), std::runtime_error);

  nlohmann::json negative_timestamp = event;
  negative_timestamp["timestamp_ns"] = -5;
  EXPECT_THROW(perfcattle::event_from_json(negative_timestamp),
               std::runtime_error);

  nlohmann::json bad_details = event;
  bad_details["details"] = "details";
  EXPECT_THROW(perfcattle::event_from_json(bad_details), std::runtime_error);
}

TEST(CaptureSchema, GeneratesCrossLanguageFixtureWhenRequested) {
  TempDir dir("cross_language_fixture");
  const CaptureDocument doc = write_sample_capture(dir.path());
  ASSERT_TRUE(doc.complete);

  const char* fixture_dir = std::getenv("PERFCATTLE_FIXTURE_DIR");
  if (fixture_dir == nullptr || *fixture_dir == '\0') {
    return;
  }
  std::error_code ec;
  fs::create_directories(fixture_dir, ec);
  ASSERT_FALSE(ec) << ec.message();
  fs::copy_file(dir.path() / "capture.json",
                fs::path(fixture_dir) / "gpu_capture_v1.json",
                fs::copy_options::overwrite_existing, ec);
  ASSERT_FALSE(ec) << ec.message();
}

TEST(CaptureSchema, ThumbnailRoundTripsAndValidationRejectsBadFields) {
  ThumbnailInfo info;
  info.file = "thumbnail.rgba";
  info.width = 320;
  info.height = 180;
  info.format = "rgba8";
  const nlohmann::json encoded = perfcattle::to_json(info);
  EXPECT_EQ(encoded.at("file"), "thumbnail.rgba");
  EXPECT_EQ(encoded.at("width"), 320u);
  EXPECT_EQ(encoded.at("height"), 180u);
  EXPECT_EQ(encoded.at("format"), "rgba8");
  const ThumbnailInfo decoded = perfcattle::thumbnail_from_json(encoded);
  EXPECT_EQ(decoded.file, info.file);
  EXPECT_EQ(decoded.width, info.width);
  EXPECT_EQ(decoded.height, info.height);
  EXPECT_EQ(decoded.format, info.format);

  nlohmann::json png = encoded;
  png["format"] = "png";
  EXPECT_EQ(perfcattle::thumbnail_from_json(png).format, "png");

  auto rejects = [](nlohmann::json value) {
    EXPECT_THROW(perfcattle::thumbnail_from_json(value), std::runtime_error);
  };
  rejects(nlohmann::json::array());
  rejects(nlohmann::json{{"width", 1}, {"height", 1}, {"format", "rgba8"}});
  rejects(
      nlohmann::json{{"file", ""}, {"width", 1}, {"height", 1},
                     {"format", "rgba8"}});
  rejects(
      nlohmann::json{{"file", 5}, {"width", 1}, {"height", 1},
                     {"format", "rgba8"}});
  rejects(
      nlohmann::json{{"file", "t.rgba"}, {"width", 0}, {"height", 1},
                     {"format", "rgba8"}});
  rejects(
      nlohmann::json{{"file", "t.rgba"}, {"width", 1}, {"height", 0},
                     {"format", "rgba8"}});
  rejects(
      nlohmann::json{{"file", "t.rgba"}, {"width", -1}, {"height", 1},
                     {"format", "rgba8"}});
  rejects(
      nlohmann::json{{"file", "t.rgba"}, {"width", 1}, {"height", 1},
                     {"format", "jpeg"}});
  rejects(nlohmann::json{{"file", "t.rgba"}, {"width", 1}, {"height", 1}});

  // Document-level: optional thumbnail is serialized only when present, and a
  // null thumbnail is tolerated as absent for forward/backward compatibility.
  CaptureDocument document;
  document.format = perfcattle::kCaptureFormat;
  document.api = Api::D3D11;
  document.complete = true;
  nlohmann::json without = perfcattle::to_json(document);
  EXPECT_FALSE(without.contains("thumbnail"));
  document.thumbnail = info;
  nlohmann::json with = perfcattle::to_json(document);
  ASSERT_TRUE(with.contains("thumbnail"));
  const CaptureDocument parsed = perfcattle::document_from_json(with);
  ASSERT_TRUE(parsed.thumbnail.has_value());
  EXPECT_EQ(parsed.thumbnail->file, "thumbnail.rgba");
  EXPECT_EQ(parsed.thumbnail->width, 320u);
  nlohmann::json null_thumbnail = without;
  null_thumbnail["thumbnail"] = nullptr;
  EXPECT_FALSE(
      perfcattle::document_from_json(null_thumbnail).thumbnail.has_value());
}

TEST(CaptureWriter, ThumbnailIsStoredDownscaledAndRoundTrips) {
  TempDir dir("writer_thumbnail");
  CaptureWriter writer;
  ASSERT_TRUE(writer.open(dir.path(), Api::D3D11)) << writer.last_error();

  constexpr uint32_t kWidth = 640;
  constexpr uint32_t kHeight = 480;
  std::vector<uint8_t> pixels(static_cast<size_t>(kWidth) * kHeight * 4u);
  for (uint32_t y = 0u; y < kHeight; ++y) {
    for (uint32_t x = 0u; x < kWidth; ++x) {
      uint8_t* p = pixels.data() + (static_cast<size_t>(y) * kWidth + x) * 4u;
      p[0] = static_cast<uint8_t>(x & 0xFFu);
      p[1] = static_cast<uint8_t>(y & 0xFFu);
      p[2] = static_cast<uint8_t>((x ^ y) & 0xFFu);
      p[3] = 0xFFu;
    }
  }
  ASSERT_TRUE(writer.write_thumbnail_rgba(kWidth, kHeight, pixels))
      << writer.last_error();
  // Max width 480 with an integer nearest-neighbour step of 2 -> 320x240.
  ASSERT_TRUE(writer.finish(true)) << writer.last_error();

  const nlohmann::json sidecar =
      nlohmann::json::parse(read_file(dir.path() / "capture.json"));
  ASSERT_TRUE(sidecar.contains("thumbnail"));
  EXPECT_EQ(sidecar.at("thumbnail").at("file"), "thumbnail.rgba");
  EXPECT_EQ(sidecar.at("thumbnail").at("width"), 320u);
  EXPECT_EQ(sidecar.at("thumbnail").at("height"), 240u);
  EXPECT_EQ(sidecar.at("thumbnail").at("format"), "rgba8");

  const std::string thumb = read_file(dir.path() / "thumbnail.rgba");
  ASSERT_EQ(thumb.size(), 320u * 240u * 4u);
  auto pixel_at = [&thumb](uint32_t x, uint32_t y) {
    const size_t offset = (static_cast<size_t>(y) * 320u + x) * 4u;
    return std::array<uint8_t, 4>{
        static_cast<uint8_t>(thumb[offset]),
        static_cast<uint8_t>(thumb[offset + 1]),
        static_cast<uint8_t>(thumb[offset + 2]),
        static_cast<uint8_t>(thumb[offset + 3])};
  };
  auto source_at = [&pixels](uint32_t x, uint32_t y) {
    const size_t offset = (static_cast<size_t>(y) * 640u + x) * 4u;
    return std::array<uint8_t, 4>{
        pixels[offset], pixels[offset + 1], pixels[offset + 2],
        pixels[offset + 3]};
  };
  // Nearest-neighbour sampling picks source (x*2, y*2).
  EXPECT_EQ(pixel_at(0, 0), source_at(0, 0));
  EXPECT_EQ(pixel_at(7, 9), source_at(14, 18));
  EXPECT_EQ(pixel_at(319, 239), source_at(638, 478));

  const CaptureDocument doc = CaptureReader::read(dir.path());
  EXPECT_TRUE(doc.complete);
  ASSERT_TRUE(doc.thumbnail.has_value());
  EXPECT_EQ(doc.thumbnail->file, "thumbnail.rgba");
  EXPECT_EQ(doc.thumbnail->width, 320u);
  EXPECT_EQ(doc.thumbnail->height, 240u);
  EXPECT_EQ(doc.thumbnail->format, "rgba8");
}

TEST(CaptureWriter, OpenRemovesStaleThumbnailFilesFromPreviousCapture) {
  TempDir dir("stale_thumbnail_open");
  write_file(dir.path() / "thumbnail.rgba", "stale-rgba");
  write_file(dir.path() / "thumbnail.png", "stale-png");
  write_file(dir.path() / "capture.json.tmp", "stale-sidecar-tmp");
  write_file(dir.path() / "thumbnail.rgba.tmp", "stale-rgba-tmp");
  write_file(dir.path() / "thumbnail.png.tmp", "stale-png-tmp");

  CaptureWriter writer;
  ASSERT_TRUE(writer.open(dir.path(), Api::D3D11)) << writer.last_error();
  EXPECT_FALSE(fs::exists(dir.path() / "thumbnail.rgba"));
  EXPECT_FALSE(fs::exists(dir.path() / "thumbnail.png"));
  EXPECT_FALSE(fs::exists(dir.path() / "capture.json.tmp"));
  EXPECT_FALSE(fs::exists(dir.path() / "thumbnail.rgba.tmp"));
  EXPECT_FALSE(fs::exists(dir.path() / "thumbnail.png.tmp"));

  std::vector<uint8_t> pixels(4u * 4u * 4u, 0x7Fu);
  ASSERT_TRUE(writer.write_thumbnail_rgba(4u, 4u, pixels))
      << writer.last_error();
  ASSERT_TRUE(writer.finish(true)) << writer.last_error();
  EXPECT_TRUE(fs::exists(dir.path() / "thumbnail.rgba"));
  EXPECT_FALSE(fs::exists(dir.path() / "thumbnail.png"));
}

TEST(CaptureWriter, ThumbnailFailureWarnsWithoutFailingCapture) {
  TempDir dir("thumbnail_failure_warning");
  CaptureWriter writer;
  ASSERT_TRUE(writer.open(dir.path(), Api::D3D11)) << writer.last_error();
  ASSERT_FALSE(writer.write_thumbnail_rgba(4u, 4u, std::vector<uint8_t>(3u)));
  ASSERT_TRUE(writer.finish(true)) << writer.last_error();

  const nlohmann::json sidecar =
      nlohmann::json::parse(read_file(dir.path() / "capture.json"));
  EXPECT_EQ(sidecar.at("complete"), true);
  EXPECT_FALSE(sidecar.contains("thumbnail"));
  ASSERT_TRUE(sidecar.at("warnings").is_array());
  bool found = false;
  for (const auto& warning : sidecar.at("warnings")) {
    if (warning.is_string() &&
        warning.get<std::string>().find("thumbnail") != std::string::npos) {
      found = true;
    }
  }
  EXPECT_TRUE(found) << sidecar.at("warnings").dump();
  EXPECT_FALSE(fs::exists(dir.path() / "thumbnail.rgba"));
}

