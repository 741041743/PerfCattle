#ifndef PERFCATTLE_GPU_REPLAY_CAPTURE_READER_H
#define PERFCATTLE_GPU_REPLAY_CAPTURE_READER_H

#include "capture_schema.h"

#include <filesystem>

namespace perfcattle {

/* Reads a GPU capture directory (capture.pccap + capture.json).
 *
 * The JSON sidecar is the source of the returned document; the binary file is
 * always parsed as well to verify framing and the end record. A truncated
 * binary capture never produces complete=true: the returned document has
 * complete=false and an explanatory warning. A missing sidecar also forces
 * complete=false (adapter/frame metadata is unavailable) while retaining the
 * records parsed from the binary, with a warning. Invalid magic, unsupported
 * format version, unsupported api code, a sidecar api that disagrees with the
 * binary header api, or a corrupt sidecar throw std::runtime_error.
 * Unknown binary record types are skipped with a warning (forward compatible);
 * unknown JSON fields are ignored. */
class CaptureReader {
 public:
  static CaptureDocument read(const std::filesystem::path& dir);
};

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_REPLAY_CAPTURE_READER_H
