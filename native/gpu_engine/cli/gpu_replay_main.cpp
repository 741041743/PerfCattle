#include "perfcattle_gpu.h"

#include "d3d11_replay.h"
#include "result.h"

#include <nlohmann/json.hpp>

#include <filesystem>
#include <iostream>
#include <string>

namespace {

const char* kUsage =
    "usage: gpu_replay --version\n"
    "       gpu_replay --input <capture dir> [--json <output.json>]\n";

int replay_main(int argc, char** argv) {
  std::string input;
  std::string json_output;
  bool has_json = false;

  for (int i = 1; i < argc; ++i) {
    const std::string arg = argv[i];
    if (arg == "--input") {
      if (i + 1 >= argc) {
        std::cerr << "gpu_replay: missing value for --input\n" << kUsage;
        return 1;
      }
      input = argv[++i];
    } else if (arg == "--json") {
      if (i + 1 >= argc) {
        std::cerr << "gpu_replay: missing value for --json\n" << kUsage;
        return 1;
      }
      json_output = argv[++i];
      if (json_output.empty()) {
        std::cerr << "gpu_replay: empty value for --json\n" << kUsage;
        return 1;
      }
      has_json = true;
    } else {
      std::cerr << "gpu_replay: unknown argument: " << arg << "\n" << kUsage;
      return 1;
    }
  }

  if (input.empty()) {
    std::cerr << "gpu_replay: --input is required\n" << kUsage;
    return 1;
  }

  const std::filesystem::path capture_path(input);
  perfcattle::ReplayOptions options;
  perfcattle::ReplaySummary summary;
  const int replay_result =
      perfcattle::replay_capture(capture_path, options, &summary);
  if (replay_result != PC_OK) {
    std::cerr << "gpu_replay: failed to read capture: "
              << perfcattle::last_error() << " (code " << replay_result
              << ")\n";
    return 1;
  }

  if (has_json) {
    const int export_result = perfcattle::export_capture_json(
        capture_path, std::filesystem::path(json_output));
    if (export_result != PC_OK) {
      std::cerr << "gpu_replay: failed to export JSON: "
                << perfcattle::last_error() << " (code " << export_result
                << ")\n";
      return 1;
    }
  }

  nlohmann::json report = nlohmann::json::object();
  if (has_json) {
    report["json"] = json_output;
  }
  report["complete"] = summary.complete;
  report["events"] = summary.event_count;
  report["replay_supported"] = summary.replay_supported;
  std::cout << report.dump() << "\n";
  return 0;
}

}  // namespace

int main(int argc, char** argv) {
  if (argc == 2 && std::string(argv[1]) == "--version") {
    std::cout << PC_GPU_SCHEMA_VERSION << "\n";
    return 0;
  }
  return replay_main(argc, argv);
}
