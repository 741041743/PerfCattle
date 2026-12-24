#include "perfcattle_gpu.h"

#include <iostream>
#include <string>

int main(int argc, char** argv) {
  if (argc == 2 && std::string(argv[1]) == "--version") {
    std::cout << PC_GPU_SCHEMA_VERSION << "\n";
    return 0;
  }

  std::cerr << "usage: gpu_replay --version\n";
  return 1;
}
