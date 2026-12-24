#ifndef PERFCATTLE_GPU_COMMON_EXPORT_PATCH_H
#define PERFCATTLE_GPU_COMMON_EXPORT_PATCH_H

#include <cstdint>

namespace perfcattle {

/* Export Address Table entries store 32-bit unsigned RVAs relative to the
 * module base, so an absolute-jump trampoline used to replace a module export
 * must live *above* the module base at a delta in (0, 0xFFFFFFFF].
 * Returns false (leaving *out_delta untouched) for below-base or
 * out-of-range addresses instead of letting the unsigned subtraction wrap. */
inline bool compute_export_trampoline_delta(void* module_base,
                                            void* trampoline,
                                            uint32_t* out_delta) {
  if (module_base == nullptr || trampoline == nullptr) {
    return false;
  }
  const uintptr_t base = reinterpret_cast<uintptr_t>(module_base);
  const uintptr_t target = reinterpret_cast<uintptr_t>(trampoline);
  if (target <= base) {
    return false;
  }
  const uint64_t delta = static_cast<uint64_t>(target - base);
  if (delta > 0xFFFFFFFFull) {
    return false;
  }
  if (out_delta != nullptr) {
    *out_delta = static_cast<uint32_t>(delta);
  }
  return true;
}

}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_COMMON_EXPORT_PATCH_H
