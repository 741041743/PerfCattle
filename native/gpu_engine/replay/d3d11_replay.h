#ifndef PERFCATTLE_GPU_REPLAY_D3D11_REPLAY_H
#define PERFCATTLE_GPU_REPLAY_D3D11_REPLAY_H

#include "capture_schema.h"

#include <cstdint>
#include <filesystem>
#include <map>
#include <string>
#include <vector>

namespace perfcattle {

/* Options for replay_capture().
 *
 * include_summary: when true (default) the returned ReplaySummary is fully
 *   populated; when false only api/complete/replay_supported/unsupported/
 *   warnings are filled and the count fields stay zero.
 * include_thumbnail: when true the replay requests a render-target thumbnail
 *   readback. Capture format v1 stores no pixel data, so this adds an explicit
 *   warning instead of fabricating an image. */
struct ReplayOptions {
  bool include_summary = true;
  bool include_thumbnail = false;
};

/* Deterministic analysis of a capture document for the first vertical slice.
 *
 * Replay for capture format v1 is capture analysis/export, not GPU command
 * re-execution: the capture stores event/resource records and frame metadata
 * only, with no command stream or pixel data. replay_supported is therefore
 * false, unsupported lists the operations that cannot be replayed, and
 * warnings contains the explicit limitations. Counts are derived from the
 * capture document itself (no GPU work is performed). */
struct ReplaySummary {
  std::string api;
  bool complete = false;
  uint64_t event_count = 0;
  std::map<std::string, uint64_t> events_by_kind;
  uint64_t resource_count = 0;
  std::map<std::string, uint64_t> resources_by_kind;
  uint64_t draw_calls = 0;
  uint64_t dispatches = 0;
  uint64_t frame_duration_ns = 0;
  uint64_t warning_count = 0;
  bool replay_supported = false;
  std::vector<std::string> unsupported;
  std::vector<std::string> warnings;
};

/* Reads `capture` via CaptureReader and fills `out` with the replay analysis.
 *
 * Returns PC_OK on success. Returns PC_ERR_INVALID_ARGUMENT when `out` is
 * null or the capture is invalid/corrupt (last_error is set), PC_ERR_NOT_FOUND
 * when the capture path does not exist, and PC_ERR_INTERNAL for unexpected
 * failures. */
int replay_capture(const std::filesystem::path& capture,
                   const ReplayOptions& options, ReplaySummary* out);

/* Reads `capture`, validates it, and writes a self-contained JSON document to
 * `output_json`:
 *   - all schema v1 capture fields at top level (format, format_version, api,
 *     adapter, frame, resources, events, warnings, complete), so
 *     perfcattle.gpu.schema.validate_capture accepts the file as-is;
 *   - a top-level "replay" object with supported=false, summary, unsupported,
 *     warnings, and thumbnail=null.
 *
 * Missing parent directories of `output_json` are created. The file is
 * written to a temporary sibling and atomically replaces `output_json`
 * (MoveFileExW with MOVEFILE_REPLACE_EXISTING on Windows); on any failure the
 * temporary file is removed, no partial output is left behind, and any
 * pre-existing output is untouched. Returns PC_OK on success,
 * PC_ERR_NOT_FOUND when `capture` does not exist, PC_ERR_INVALID_ARGUMENT for
 * an empty output path or invalid capture, PC_ERR_IO for filesystem write/rename
 * failures, and PC_ERR_INTERNAL for serialization failures. last_error is set
 * on every non-OK return. */
int export_capture_json(const std::filesystem::path& capture,
                        const std::filesystem::path& output_json);

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_REPLAY_D3D11_REPLAY_H
