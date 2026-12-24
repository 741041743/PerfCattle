#ifndef PERFCATTLE_GPU_COMMON_RESULT_H
#define PERFCATTLE_GPU_COMMON_RESULT_H

#include "perfcattle_gpu.h"

#include <string>

namespace perfcattle {

/* Thread-local last-error storage backing pc_gpu_last_error(). */
void set_last_error(const std::string& message);
void clear_last_error();
const char* last_error();

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_COMMON_RESULT_H
