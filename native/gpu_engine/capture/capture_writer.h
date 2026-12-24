#ifndef PERFCATTLE_GPU_CAPTURE_CAPTURE_WRITER_H
#define PERFCATTLE_GPU_CAPTURE_CAPTURE_WRITER_H

#include "capture_schema.h"

#include <filesystem>
#include <fstream>
#include <string>

namespace perfcattle {

/* Writes a GPU capture directory containing:
 *   capture.pccap - length-prefixed binary records (schema version 1)
 *   capture.json  - full JSON sidecar document, finalized by finish()
 *
 * open() creates the directory if needed and writes the 16-byte binary header.
 * finish() appends the end record and writes the sidecar. If finish() is never
 * called the directory is left without a sidecar/end record so CaptureReader
 * reports it as incomplete rather than silently accepting it. */
class CaptureWriter {
 public:
  CaptureWriter();
  ~CaptureWriter();

  CaptureWriter(const CaptureWriter&) = delete;
  CaptureWriter& operator=(const CaptureWriter&) = delete;

  bool open(const std::filesystem::path& dir, Api api);
  void set_adapter(const AdapterInfo& adapter);
  void set_frame(const FrameInfo& frame);

  bool write_resource(const ResourceRecord& resource);
  bool write_event(const EventRecord& event);
  bool write_warning(const std::string& message);
  bool finish(bool complete);

  bool is_open() const noexcept;
  const std::filesystem::path& directory() const noexcept;
  const CaptureDocument& document() const noexcept;
  const std::string& last_error() const noexcept;

 private:
  bool write_record(uint32_t type, const nlohmann::json& payload);
  bool fail(const std::string& message);

  std::filesystem::path directory_;
  std::ofstream binary_;
  CaptureDocument document_;
  bool open_ = false;
  bool finished_ = false;
  std::string last_error_;
};

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_CAPTURE_CAPTURE_WRITER_H
