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
 * layout is ABI-identical on Android arm64/armv7 and host x64. */
inline constexpr int32_t kLayerNegotiateUninitialized = 0;
inline constexpr int32_t kLayerNegotiateInterfaceStruct = 1;
inline constexpr uint32_t kMinSupportedVersion = 1;
inline constexpr uint32_t kMaxSupportedVersion = 2;
inline constexpr int32_t kResultSuccess = 0;
inline constexpr int32_t kResultErrorInitializationFailed = -3;

/* On 32-bit ARM, Vulkan entry points use the hard-float calling convention
 * (VKAPI_PTR in the Vulkan headers). The negotiation struct fields hold Vulkan
 * entry points, so the host-compilable types below must carry the same
 * convention to avoid an ABI mismatch on armeabi-v7a. */
#if defined(__arm__) && !defined(__aarch64__)
#define PC_VK_NEGOTIATE_PCS __attribute__((pcs("aapcs-vfp")))
#else
#define PC_VK_NEGOTIATE_PCS
#endif

using ProcAddress = void(PC_VK_NEGOTIATE_PCS*)(void);
using GetInstanceProcAddrFn = ProcAddress(PC_VK_NEGOTIATE_PCS*)(void* instance,
                                                                 const char* name);
using GetDeviceProcAddrFn = ProcAddress(PC_VK_NEGOTIATE_PCS*)(void* device,
                                                               const char* name);
using GetPhysicalDeviceProcAddrFn =
    ProcAddress(PC_VK_NEGOTIATE_PCS*)(void* physical_device, const char* name);
#undef PC_VK_NEGOTIATE_PCS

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
#elif UINTPTR_MAX == 0xffffffffU
static_assert(offsetof(NegotiateLayerInterface, pNext) == 4,
              "pNext must follow sType with pointer alignment");
static_assert(offsetof(NegotiateLayerInterface, loaderLayerInterfaceVersion) ==
                  8,
              "loaderLayerInterfaceVersion must follow pNext");
static_assert(offsetof(NegotiateLayerInterface, pfnGetInstanceProcAddr) == 12,
              "pfnGetInstanceProcAddr offset must match canonical ABI");
static_assert(offsetof(NegotiateLayerInterface, pfnGetDeviceProcAddr) == 16,
              "pfnGetDeviceProcAddr offset must match canonical ABI");
static_assert(offsetof(NegotiateLayerInterface,
                       pfnGetPhysicalDeviceProcAddr) == 20,
              "pfnGetPhysicalDeviceProcAddr offset must match canonical ABI");
static_assert(sizeof(NegotiateLayerInterface) == 24,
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
