#ifndef PERFCATTLE_GPU_VULKAN_VK_LAYER_NEGOTIATE_H
#define PERFCATTLE_GPU_VULKAN_VK_LAYER_NEGOTIATE_H

#include <cstddef>
#include <cstdint>

namespace perfcattle {
namespace vk_negotiate {

/* Canonical loader-layer interface negotiation definitions, matching
 * Android NDK vulkan/vk_layer.h:
 *
 *   typedef enum VkNegotiateLayerStructType {
 *     LAYER_NEGOTIATE_UNINTIALIZED = 0,
 *     LAYER_NEGOTIATE_INTERFACE_STRUCT = 1,
 *   } VkNegotiateLayerStructType;
 *
 *   typedef struct VkNegotiateLayerInterface {
 *     VkNegotiateLayerStructType sType;
 *     void *pNext;
 *     uint32_t loaderLayerInterfaceVersion;
 *     PFN_vkGetInstanceProcAddr pfnGetInstanceProcAddr;
 *     PFN_vkGetDeviceProcAddr pfnGetDeviceProcAddr;
 *     PFN_GetPhysicalDeviceProcAddr pfnGetPhysicalDeviceProcAddr;
 *   } VkNegotiateLayerInterface;
 *
 * The plain types below keep this header host-compilable (for unit tests and
 * static_asserts) without requiring Vulkan headers on the build host; the
 * layout is ABI-identical on Android arm64 and host x64. */
inline constexpr int32_t kLayerNegotiateUninitialized = 0;
inline constexpr int32_t kLayerNegotiateInterfaceStruct = 1;
inline constexpr uint32_t kMinSupportedVersion = 1;
inline constexpr uint32_t kMaxSupportedVersion = 2;
inline constexpr int32_t kResultSuccess = 0;
inline constexpr int32_t kResultErrorInitializationFailed = -3;

using ProcAddress = void (*)();
using GetInstanceProcAddrFn = ProcAddress (*)(void* instance, const char* name);
using GetDeviceProcAddrFn = ProcAddress (*)(void* device, const char* name);
using GetPhysicalDeviceProcAddrFn = ProcAddress (*)(void* physical_device,
                                                    const char* name);

struct NegotiateLayerInterface {
  int32_t sType;
  void* pNext;
  uint32_t loaderLayerInterfaceVersion;
  GetInstanceProcAddrFn pfnGetInstanceProcAddr;
  GetDeviceProcAddrFn pfnGetDeviceProcAddr;
  GetPhysicalDeviceProcAddrFn pfnGetPhysicalDeviceProcAddr;
};

static_assert(sizeof(int32_t) == 4, "VkNegotiateLayerStructType must be 32-bit");
static_assert(offsetof(NegotiateLayerInterface, sType) == 0,
              "sType must be first");
#if UINTPTR_MAX == 0xffffffffffffffffULL
static_assert(offsetof(NegotiateLayerInterface, pNext) == 8,
              "pNext must follow sType with pointer alignment");
static_assert(offsetof(NegotiateLayerInterface, loaderLayerInterfaceVersion) ==
                  16,
              "loaderLayerInterfaceVersion must follow pNext");
static_assert(offsetof(NegotiateLayerInterface, pfnGetInstanceProcAddr) == 24,
              "pfnGetInstanceProcAddr offset must match canonical ABI");
static_assert(offsetof(NegotiateLayerInterface, pfnGetDeviceProcAddr) == 32,
              "pfnGetDeviceProcAddr offset must match canonical ABI");
static_assert(offsetof(NegotiateLayerInterface,
                       pfnGetPhysicalDeviceProcAddr) == 40,
              "pfnGetPhysicalDeviceProcAddr offset must match canonical ABI");
static_assert(sizeof(NegotiateLayerInterface) == 48,
              "VkNegotiateLayerInterface size must match canonical ABI");
#else
static_assert(offsetof(NegotiateLayerInterface, pNext) ==
                  offsetof(NegotiateLayerInterface, loaderLayerInterfaceVersion) -
                      sizeof(void*) ||
              offsetof(NegotiateLayerInterface, pNext) <
                  offsetof(NegotiateLayerInterface, loaderLayerInterfaceVersion),
              "pNext must precede loaderLayerInterfaceVersion");
#endif

/* Negotiates the loader-layer interface version.
 *
 * Returns kResultErrorInitializationFailed without modifying the struct when
 * pVersionStruct is null, sType is not LAYER_NEGOTIATE_INTERFACE_STRUCT, or
 * the loader requests a version below 1. Versions above 2 are clamped to 2.
 * Proc pointers are only written on success (version >= 1). */
inline int32_t Negotiate(NegotiateLayerInterface* version_struct,
                         GetInstanceProcAddrFn get_instance_proc_addr,
                         GetDeviceProcAddrFn get_device_proc_addr,
                         GetPhysicalDeviceProcAddrFn
                             get_physical_device_proc_addr) noexcept {
  if (version_struct == nullptr ||
      version_struct->sType != kLayerNegotiateInterfaceStruct) {
    return kResultErrorInitializationFailed;
  }
  uint32_t version = version_struct->loaderLayerInterfaceVersion;
  if (version < kMinSupportedVersion) {
    return kResultErrorInitializationFailed;
  }
  if (version > kMaxSupportedVersion) {
    version = kMaxSupportedVersion;
  }
  version_struct->loaderLayerInterfaceVersion = version;
  version_struct->pfnGetInstanceProcAddr = get_instance_proc_addr;
  version_struct->pfnGetDeviceProcAddr = get_device_proc_addr;
  version_struct->pfnGetPhysicalDeviceProcAddr =
      version >= 2u ? get_physical_device_proc_addr : nullptr;
  return kResultSuccess;
}

}  // namespace vk_negotiate
}  // namespace perfcattle

#endif  // PERFCATTLE_GPU_VULKAN_VK_LAYER_NEGOTIATE_H
