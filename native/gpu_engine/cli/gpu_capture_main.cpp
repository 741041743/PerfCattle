#include "perfcattle_gpu.h"

#include <iostream>
#include <string>

int main(int argc, char** argv) {
  if (argc != 2 || std::string(argv[1]) != "--probe-d3d11") {
    std::cerr << "usage: gpu_capture --probe-d3d11\n";
    return 1;
  }

  const int result = pc_gpu_probe_d3d11();
  if (result == PC_OK) {
    std::cout << "{\"available\": true}\n";
    return 0;
  }
  if (result == PC_ERR_UNAVAILABLE) {
    std::cout << "{\"available\": false}\n";
    return 0;
  }

  std::cerr << "gpu_capture: D3D11 probe failed: " << pc_gpu_last_error()
            << " (code " << result << ")\n";
  return 2;
}
