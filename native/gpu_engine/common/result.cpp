#include "result.h"

namespace perfcattle {
namespace {

thread_local std::string g_last_error;

}  // namespace

void set_last_error(const std::string& message) {
  g_last_error = message.empty() ? "unknown error" : message;
}

void clear_last_error() {
  g_last_error.clear();
}

const char* last_error() {
  return g_last_error.c_str();
}

}  // namespace perfcattle
