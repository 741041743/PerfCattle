#include "d3d11_replay.h"

#include "capture_reader.h"
#include "result.h"

#include <nlohmann/json.hpp>

#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#endif

#include <exception>
#include <fstream>
#include <string>
#include <system_error>
#include <utility>

namespace perfcattle {
namespace {

constexpr const char* kUnsupportedReplayWarning =
    "D3D11 GPU command replay is not supported for capture format v1; "
    "exporting captured events and resources only";

const char* api_display_name(Api api) {
  switch (api) {
    case Api::D3D11:
      return "D3D11";
    case Api::Vulkan:
      return "Vulkan";
    case Api::GLES:
      return "GLES";
    case Api::D3D12:
      return "D3D12";
    default:
      return "GPU";
  }
}

/* Capture format v1 has no command stream for any API; keep the D3D11
 * wording byte-identical (existing fixtures/tests) and name the API for
 * other backends such as Vulkan. */
std::string unsupported_replay_warning(const CaptureDocument& document) {
  if (document.api == Api::D3D11) {
    return kUnsupportedReplayWarning;
  }
  return std::string(api_display_name(document.api)) +
         " GPU command replay is not supported for capture format v1; "
         "exporting captured events and resources only";
}
constexpr const char* kThumbnailWarning =
    "render-target thumbnail readback is unavailable because capture format v1 "
    "stores no pixel data";

/* Capture format v1 records events/resources and frame metadata only; there
 * is no command stream to re-execute and no render-target pixel data. */
constexpr const char* kUnsupportedGpuCommandReplay = "gpu_command_replay";
constexpr const char* kUnsupportedThumbnailReadback =
    "render_target_thumbnail_readback";

int read_capture_document(const std::filesystem::path& capture,
                          CaptureDocument* out) {
  std::error_code ec;
  const bool exists = std::filesystem::exists(capture, ec);
  if (ec) {
    set_last_error("failed to inspect capture path '" + capture.string() +
                   "': " + ec.message());
    return PC_ERR_IO;
  }
  if (!exists) {
    set_last_error("capture path not found: " + capture.string());
    return PC_ERR_NOT_FOUND;
  }
  try {
    *out = CaptureReader::read(capture);
  } catch (const std::exception& error) {
    set_last_error(std::string("invalid capture: ") + error.what());
    return PC_ERR_INVALID_ARGUMENT;
  }
  return PC_OK;
}

/* Deterministic summary + replay limitations derived purely from the capture
 * document. Shared by replay_capture() and export_capture_json(). */
ReplaySummary analyze_document(const CaptureDocument& document,
                               const ReplayOptions& options) {
  ReplaySummary summary;
  summary.api = api_to_string(document.api);
  summary.complete = document.complete;
  summary.replay_supported = false;
  summary.unsupported = {kUnsupportedGpuCommandReplay,
                         kUnsupportedThumbnailReadback};
  summary.warnings.push_back(unsupported_replay_warning(document));
  if (options.include_thumbnail) {
    summary.warnings.push_back(kThumbnailWarning);
  }

  summary.event_count = static_cast<uint64_t>(document.events.size());
  for (const EventRecord& event : document.events) {
    ++summary.events_by_kind[event.kind];
  }
  const auto draw_it = summary.events_by_kind.find("draw");
  summary.draw_calls = draw_it == summary.events_by_kind.end() ? 0 : draw_it->second;
  const auto dispatch_it = summary.events_by_kind.find("dispatch");
  summary.dispatches =
      dispatch_it == summary.events_by_kind.end() ? 0 : dispatch_it->second;

  summary.resource_count = static_cast<uint64_t>(document.resources.size());
  for (const ResourceRecord& resource : document.resources) {
    ++summary.resources_by_kind[resource.kind];
  }

  if (document.frame.end_ns >= document.frame.begin_ns) {
    summary.frame_duration_ns = document.frame.end_ns - document.frame.begin_ns;
  }
  summary.warning_count = static_cast<uint64_t>(document.warnings.size());
  return summary;
}

nlohmann::json kind_counts_to_json(
    const std::map<std::string, uint64_t>& counts) {
  nlohmann::json out = nlohmann::json::object();
  for (const auto& entry : counts) {
    out[entry.first] = entry.second;
  }
  return out;
}

nlohmann::json summary_to_json(const ReplaySummary& summary) {
  return nlohmann::json{
      {"api", summary.api},
      {"complete", summary.complete},
      {"event_count", summary.event_count},
      {"events_by_kind", kind_counts_to_json(summary.events_by_kind)},
      {"resource_count", summary.resource_count},
      {"resources_by_kind", kind_counts_to_json(summary.resources_by_kind)},
      {"draw_calls", summary.draw_calls},
      {"dispatches", summary.dispatches},
      {"frame_duration_ns", summary.frame_duration_ns},
      {"warning_count", summary.warning_count},
  };
}

nlohmann::json replay_section_to_json(const ReplaySummary& summary) {
  return nlohmann::json{
      {"supported", summary.replay_supported},
      {"summary", summary_to_json(summary)},
      {"unsupported", summary.unsupported},
      {"warnings", summary.warnings},
      /* Capture format v1 stores no pixel data, so no thumbnail is ever
       * fabricated. */
      {"thumbnail", nullptr},
  };
}

/* Atomically replaces `target` with the completed `source` file. On Windows
 * MoveFileExW with MOVEFILE_REPLACE_EXISTING swaps the existing target without
 * deleting it first, so a failed replace leaves the previous file intact. */
bool replace_file_atomically(const std::filesystem::path& source,
                             const std::filesystem::path& target,
                             std::string* error_message) {
#if defined(_WIN32)
  if (MoveFileExW(source.c_str(), target.c_str(),
                  MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH)) {
    return true;
  }
  const DWORD error = GetLastError();
  const std::error_code ec(static_cast<int>(error), std::system_category());
  *error_message =
      ec.message() + " (win32 error " + std::to_string(error) + ")";
  return false;
#else
  std::error_code ec;
  std::filesystem::rename(source, target, ec);
  if (!ec) {
    return true;
  }
  *error_message = ec.message();
  return false;
#endif
}

void clear_summary_counts(ReplaySummary& summary) {
  summary.event_count = 0;
  summary.events_by_kind.clear();
  summary.resource_count = 0;
  summary.resources_by_kind.clear();
  summary.draw_calls = 0;
  summary.dispatches = 0;
  summary.frame_duration_ns = 0;
  summary.warning_count = 0;
}

}  // namespace

int replay_capture(const std::filesystem::path& capture,
                   const ReplayOptions& options, ReplaySummary* out) {
  if (out == nullptr) {
    set_last_error("replay summary output must not be null");
    return PC_ERR_INVALID_ARGUMENT;
  }
  CaptureDocument document;
  const int read_result = read_capture_document(capture, &document);
  if (read_result != PC_OK) {
    return read_result;
  }

  ReplaySummary summary = analyze_document(document, options);
  if (!options.include_summary) {
    clear_summary_counts(summary);
  }
  *out = std::move(summary);
  clear_last_error();
  return PC_OK;
}

int export_capture_json(const std::filesystem::path& capture,
                        const std::filesystem::path& output_json) {
  if (output_json.empty()) {
    set_last_error("output JSON path must not be empty");
    return PC_ERR_INVALID_ARGUMENT;
  }
  CaptureDocument document;
  const int read_result = read_capture_document(capture, &document);
  if (read_result != PC_OK) {
    return read_result;
  }

  const ReplayOptions options;
  const ReplaySummary summary = analyze_document(document, options);

  std::string text;
  try {
    nlohmann::json output = to_json(document);
    output["replay"] = replay_section_to_json(summary);
    text = output.dump(2);
    text.push_back('\n');
  } catch (const std::exception& error) {
    set_last_error(std::string("failed to serialize replay JSON: ") +
                   error.what());
    return PC_ERR_INTERNAL;
  }

  const std::filesystem::path parent = output_json.parent_path();
  if (!parent.empty()) {
    std::error_code create_ec;
    std::filesystem::create_directories(parent, create_ec);
    std::error_code dir_ec;
    const bool parent_is_directory =
        std::filesystem::is_directory(parent, dir_ec);
    if (dir_ec || !parent_is_directory) {
      std::string reason;
      if (create_ec) {
        reason = create_ec.message();
      } else if (dir_ec) {
        reason = dir_ec.message();
      } else {
        reason = "path exists and is not a directory";
      }
      set_last_error("failed to create output directory '" + parent.string() +
                     "': " + reason);
      return PC_ERR_IO;
    }
  }

  std::filesystem::path temp_path = output_json;
  temp_path += ".tmp";
  {
    std::ofstream out(temp_path, std::ios::binary | std::ios::trunc);
    if (!out.is_open()) {
      set_last_error("failed to open output JSON for writing: " +
                     temp_path.string());
      return PC_ERR_IO;
    }
    out.write(text.data(), static_cast<std::streamsize>(text.size()));
    out.flush();
    const bool write_ok = out.good();
    out.close();
    if (!write_ok || !out.good()) {
      std::error_code remove_ec;
      std::filesystem::remove(temp_path, remove_ec);
      set_last_error("failed to write output JSON: " + temp_path.string());
      return PC_ERR_IO;
    }
  }

  // Atomically replace the target with the completed temporary file. On
  // failure the pre-existing target stays intact and the temp file is removed.
  std::string replace_error;
  if (!replace_file_atomically(temp_path, output_json, &replace_error)) {
    std::error_code cleanup_ec;
    std::filesystem::remove(temp_path, cleanup_ec);
    set_last_error("failed to finalize output JSON '" + output_json.string() +
                   "': " + replace_error);
    return PC_ERR_IO;
  }

  clear_last_error();
  return PC_OK;
}

}  // namespace perfcattle
