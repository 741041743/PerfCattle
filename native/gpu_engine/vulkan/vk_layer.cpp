/* PerfCattle Android Vulkan capture layer (observation only).
 *
 * Layer name: VK_LAYER_perfcattle_capture
 * Artifact:   libVkLayer_perfcattle_capture.so
 *
 * The layer chains to the next Vulkan layer / driver supplied by the Android
 * loader and forwards every call unchanged. It only records metadata into the
 * shared PerfCattle capture format (capture.pccap + capture.json) when the
 * Android system property debug.perfcattle.capture_dir is set. When the
 * property is absent or empty the layer is inert: device-level dispatch simply
 * forwards to the next implementation with no recording overhead.
 *
 * Control properties (capture_dir/frames/wait_trigger read once, lazily, on
 * first Vulkan call; trigger/cancel polled periodically with a short throttle
 * and always at Present boundaries):
 *   debug.perfcattle.capture_dir  capture output directory (empty = disabled)
 *   debug.perfcattle.frames       number of presents to capture (default 1)
 *   debug.perfcattle.wait_trigger truthy = wait for trigger before capturing
 *   debug.perfcattle.trigger      truthy = start capture at next Present
 *                                 boundary (wait_trigger mode only)
 *   debug.perfcattle.cancel       truthy = cancel active capture (incomplete
 *                                 with warning "capture cancelled by user") or
 *                                 abort waiting; no capture starts afterwards
 *
 * Wait-mode semantics: before the trigger no events are recorded, but
 * resources are still tracked and flushed when the capture opens. When a
 * trigger is observed the layer marks start_pending and begins recording only
 * after the NEXT successful Present boundary, skipping that Present so the
 * captured frames are complete. Cancel while waiting writes no capture files.
 *
 * Failure policy: capture is strictly best-effort. Any capture/writer error is
 * logged to logcat and swallowed so the target application keeps running.
 */

#include <vulkan/vulkan.h>

#include <android/log.h>
#include <sys/system_properties.h>

#include <cctype>
#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <exception>
#include <mutex>
#include <string>
#include <type_traits>
#include <unordered_map>

#include "capture_schema.h"
#include "vk_capture_state.h"
#include "vk_layer_negotiate.h"

namespace {

constexpr const char* kLayerName = "VK_LAYER_perfcattle_capture";
constexpr const char* kLogTag = "PerfCattleVkLayer";

void log_info(const char* message) noexcept {
  __android_log_print(ANDROID_LOG_INFO, kLogTag, "%s",
                      message == nullptr ? "" : message);
}

void log_info(const std::string& message) noexcept {
  __android_log_print(ANDROID_LOG_INFO, kLogTag, "%s", message.c_str());
}

void log_error(const char* message) noexcept {
  __android_log_print(ANDROID_LOG_ERROR, kLogTag, "%s",
                      message == nullptr ? "" : message);
}

void log_error(const std::string& message) noexcept {
  __android_log_print(ANDROID_LOG_ERROR, kLogTag, "%s", message.c_str());
}

/* ---------------------------------------------- loader chain structures */

typedef PFN_vkVoidFunction(VKAPI_PTR* PFN_GetPhysicalDeviceProcAddr)(
    VkPhysicalDevice physicalDevice, const char* pName);

/* VK_STRUCTURE_TYPE_LOADER_INSTANCE_CREATE_INFO is 47, LOADER_DEVICE 48. */
constexpr VkStructureType kStructureTypeLoaderInstanceCreateInfo =
    static_cast<VkStructureType>(47);
constexpr VkStructureType kStructureTypeLoaderDeviceCreateInfo =
    static_cast<VkStructureType>(48);

enum class LayerFunction : uint32_t {
  kLinkInfo = 0,
};

struct LayerInstanceLink {
  LayerInstanceLink* pNext;
  PFN_vkGetInstanceProcAddr pfnNextGetInstanceProcAddr;
};

struct LayerInstanceCreateInfo {
  VkStructureType sType;
  const void* pNext;
  LayerFunction function;
  union {
    LayerInstanceLink* pLayerInfo;
    void* pData;
  } u;
};

struct LayerDeviceLink {
  LayerDeviceLink* pNext;
  PFN_vkGetInstanceProcAddr pfnNextGetInstanceProcAddr;
  PFN_vkGetDeviceProcAddr pfnNextGetDeviceProcAddr;
};

struct LayerDeviceCreateInfo {
  VkStructureType sType;
  const void* pNext;
  LayerFunction function;
  union {
    LayerDeviceLink* pLayerInfo;
    void* pData;
  } u;
};

LayerInstanceCreateInfo* find_instance_chain(const void* p_next) {
  const VkBaseInStructure* current =
      reinterpret_cast<const VkBaseInStructure*>(p_next);
  while (current != nullptr) {
    if (current->sType == kStructureTypeLoaderInstanceCreateInfo) {
      LayerInstanceCreateInfo* chain = const_cast<LayerInstanceCreateInfo*>(
          reinterpret_cast<const LayerInstanceCreateInfo*>(current));
      if (chain->function == LayerFunction::kLinkInfo &&
          chain->u.pLayerInfo != nullptr) {
        return chain;
      }
    }
    current = current->pNext;
  }
  return nullptr;
}

LayerDeviceCreateInfo* find_device_chain(const void* p_next) {
  const VkBaseInStructure* current =
      reinterpret_cast<const VkBaseInStructure*>(p_next);
  while (current != nullptr) {
    if (current->sType == kStructureTypeLoaderDeviceCreateInfo) {
      LayerDeviceCreateInfo* chain = const_cast<LayerDeviceCreateInfo*>(
          reinterpret_cast<const LayerDeviceCreateInfo*>(current));
      if (chain->function == LayerFunction::kLinkInfo &&
          chain->u.pLayerInfo != nullptr) {
        return chain;
      }
    }
    current = current->pNext;
  }
  return nullptr;
}

/* ---------------------------------------------------------- global state */

std::mutex g_mutex;
perfcattle::VulkanCaptureState g_state;
bool g_configured = false;
bool g_enabled = false;
uint32_t g_requested_frames = 1;
bool g_capture_started = false;
bool g_capture_start_failed = false;
bool g_finished_logged = false;
std::string g_capture_dir;
/* Remote control state (debug.perfcattle.wait_trigger/trigger/cancel). */
bool g_wait_trigger = false;
bool g_wait_logged = false;
bool g_trigger_seen = false;
bool g_start_pending = false;
bool g_cancelled = false;
std::chrono::steady_clock::time_point g_last_control_poll{};
constexpr std::chrono::milliseconds kControlPollInterval{25};

PFN_vkGetInstanceProcAddr g_next_gipa = nullptr;
PFN_GetPhysicalDeviceProcAddr g_next_gpdpa = nullptr;
PFN_vkGetDeviceProcAddr g_next_gdpa = nullptr;
VkInstance g_last_instance = VK_NULL_HANDLE;
VkDevice g_last_device = VK_NULL_HANDLE;

/* Loader dispatch keys (first pointer word of a dispatchable handle) map to
 * the next layer's functions and to the owning VkDevice. */
std::unordered_map<uint64_t, std::unordered_map<std::string, PFN_vkVoidFunction>>
    g_instance_procs;
std::unordered_map<uint64_t, std::unordered_map<std::string, PFN_vkVoidFunction>>
    g_device_procs;
std::unordered_map<uint64_t, VkDevice> g_device_handles;

struct PhysicalDeviceInfo {
  VkInstance instance = VK_NULL_HANDLE;
};
std::unordered_map<uint64_t, PhysicalDeviceInfo> g_physical_devices;

struct SwapchainMeta {
  uint32_t id = 0;
  uint32_t width = 0;
  uint32_t height = 0;
  VkFormat format = VK_FORMAT_UNDEFINED;
};
std::unordered_map<uint64_t, SwapchainMeta> g_swapchains;

template <typename Handle>
uint64_t handle_key(Handle handle) {
  if constexpr (std::is_pointer<Handle>::value) {
    return static_cast<uint64_t>(reinterpret_cast<uintptr_t>(handle));
  } else {
    return static_cast<uint64_t>(handle);
  }
}

/* First pointer-sized word of a dispatchable handle (loader dispatch table
 * pointer). Standard Vulkan layer mechanism for finding per-device state from
 * handle types such as VkCommandBuffer and VkQueue. The first word is a
 * pointer, so read it as uintptr_t (4 bytes on armeabi-v7a, 8 on arm64/x64)
 * instead of over-reading a 64-bit value past the table's first slot. */
uint64_t dispatch_key(const void* dispatchable) {
  if (dispatchable == nullptr) {
    return 0u;
  }
  return static_cast<uint64_t>(
      *reinterpret_cast<const uintptr_t*>(dispatchable));
}

std::string read_android_property(const char* name) {
  char buffer[PROP_VALUE_MAX] = {};
  const int length = __system_property_get(name, buffer);
  if (length <= 0) {
    return std::string();
  }
  if (length > PROP_VALUE_MAX) {
    return std::string(buffer, PROP_VALUE_MAX);
  }
  return std::string(buffer, static_cast<size_t>(length));
}

uint32_t parse_frames(const std::string& value) {
  if (value.empty()) {
    return 1u;
  }
  const char* text = value.c_str();
  while (*text != '\0' && std::isspace(static_cast<unsigned char>(*text))) {
    ++text;
  }
  if (*text == '\0' || *text == '-') {
    return 1u;
  }
  char* end = nullptr;
  const unsigned long parsed = std::strtoul(text, &end, 10);
  if (end == text || parsed == 0ul) {
    return 1u;
  }
  if (parsed > 1000ul) {
    return 1000u;
  }
  return static_cast<uint32_t>(parsed);
}

/* Parses a boolean-like system property: truthy when non-empty and not one of
 * "0", "false", "no", "off" (case-insensitive, surrounding whitespace ignored).
 */
bool parse_truthy_property(const std::string& value) {
  size_t begin = 0;
  size_t end = value.size();
  while (begin < end &&
         std::isspace(static_cast<unsigned char>(value[begin])) != 0) {
    ++begin;
  }
  while (end > begin &&
         std::isspace(static_cast<unsigned char>(value[end - 1])) != 0) {
    --end;
  }
  if (begin == end) {
    return false;
  }
  std::string lowered;
  lowered.reserve(end - begin);
  for (size_t i = begin; i < end; ++i) {
    lowered.push_back(static_cast<char>(
        std::tolower(static_cast<unsigned char>(value[i]))));
  }
  return !(lowered == "0" || lowered == "false" || lowered == "no" ||
           lowered == "off");
}

/* Polls debug.perfcattle.trigger/cancel at a bounded rate. Must be called with
 * g_mutex held. A cancel observed while a capture is active finalizes it
 * incomplete with the "capture cancelled by user" warning; cancel while
 * waiting/not started disables any future start for this process. */
void poll_control_properties_locked(bool force) {
  if (!g_enabled) {
    return;
  }
  const auto now = std::chrono::steady_clock::now();
  if (!force && now - g_last_control_poll < kControlPollInterval) {
    return;
  }
  g_last_control_poll = now;
  if (!g_cancelled &&
      parse_truthy_property(read_android_property("debug.perfcattle.cancel"))) {
    g_cancelled = true;
    g_start_pending = false;
    if (g_state.capture_active()) {
      g_state.cancel_capture();
      log_info("PerfCattle Vulkan layer capture cancelled by user (incomplete)");
    } else {
      log_info(
          "PerfCattle Vulkan layer cancel observed; capture disabled for this "
          "process");
    }
    return;
  }
  if (!g_cancelled && g_wait_trigger && !g_trigger_seen &&
      !g_capture_start_failed &&
      parse_truthy_property(read_android_property("debug.perfcattle.trigger"))) {
    g_trigger_seen = true;
    g_start_pending = true;
    log_info(
        "PerfCattle Vulkan layer trigger observed; capture will start at next "
        "Present boundary");
  }
}

/* Reads the capture control properties once. Never throws. */
void ensure_configured() {
  std::lock_guard<std::mutex> lock(g_mutex);
  if (g_configured) {
    return;
  }
  g_configured = true;
  try {
    g_capture_dir = read_android_property("debug.perfcattle.capture_dir");
    g_requested_frames =
        parse_frames(read_android_property("debug.perfcattle.frames"));
    g_wait_trigger = parse_truthy_property(
        read_android_property("debug.perfcattle.wait_trigger"));
    g_enabled = !g_capture_dir.empty();
    if (g_enabled) {
      g_state.set_capture_directory(g_capture_dir);
      log_info(std::string("PerfCattle Vulkan layer enabled: dir=") +
               g_capture_dir + " frames=" +
               std::to_string(g_requested_frames) +
               " wait_trigger=" + (g_wait_trigger ? "1" : "0"));
    }
  } catch (...) {
    g_enabled = false;
    g_capture_dir.clear();
  }
}

bool layer_enabled() {
  std::lock_guard<std::mutex> lock(g_mutex);
  return g_enabled;
}

/* Latches a capture failure and logs it without ever throwing or allocating in
 * the caller. Keeps start state consistent when a poll or begin_capture
 * throws. */
void latch_capture_failure(const char* message) noexcept {
  try {
    std::lock_guard<std::mutex> lock(g_mutex);
    g_capture_start_failed = true;
    g_start_pending = false;
    g_capture_started = false;
  } catch (...) {
  }
  log_error(message == nullptr ? "" : message);
}

void latch_capture_failure(const std::string& message) noexcept {
  latch_capture_failure(message.c_str());
}

/* True while resources/commands should be recorded: enabled, capture not
 * failed to start, and either armed or not yet finished. Lock order is always
 * g_mutex -> g_state mutex. Short-circuits once cancelled/finished so no
 * property reads happen after the capture window closes. */
bool tracking_enabled() {
  try {
    std::lock_guard<std::mutex> lock(g_mutex);
    if (!g_enabled || g_capture_start_failed || g_cancelled) {
      return false;
    }
    if (g_state.capture_finished()) {
      return false;
    }
    poll_control_properties_locked(false);
    if (g_cancelled) {
      return false;
    }
    return g_state.capture_active() || !g_state.capture_finished();
  } catch (const std::exception& error) {
    try {
      latch_capture_failure(
          std::string(
              "PerfCattle Vulkan layer tracking check failed (exception): ") +
          error.what());
    } catch (...) {
      latch_capture_failure(
          "PerfCattle Vulkan layer tracking check failed (exception)");
    }
    return false;
  } catch (...) {
    latch_capture_failure(
        "PerfCattle Vulkan layer tracking check failed (exception)");
    return false;
  }
}

/* The writer can only be armed once the physical device / adapter is known
 * (around vkCreateDevice). Called from the layer with g_mutex NOT held. In
 * wait_trigger mode this only records the adapter and logs waiting; the
 * capture begins at the first Present boundary after a trigger is observed. */
void ensure_capture_started(const perfcattle::AdapterInfo* adapter) {
  bool started_now = false;
  bool failed_now = false;
  bool waiting_now = false;
  std::string failure;
  try {
    {
      std::lock_guard<std::mutex> lock(g_mutex);
      if (!g_enabled || g_capture_start_failed || g_cancelled ||
          g_state.capture_finished()) {
        return;
      }
      poll_control_properties_locked(false);
      if (g_cancelled) {
        return;
      }
      if (adapter != nullptr) {
        g_state.set_adapter(*adapter);
      }
      if (g_wait_trigger) {
        if (!g_wait_logged) {
          g_wait_logged = true;
          waiting_now = true;
        }
      } else if (!g_capture_started) {
        g_capture_started = true;
        if (!g_state.capture_active() && !g_state.capture_finished()) {
          if (!g_state.begin_capture(g_requested_frames)) {
            g_capture_start_failed = true;
            g_capture_started = false;
            failed_now = true;
            failure = g_state.last_error();
          } else {
            started_now = true;
          }
        }
      }
    }
    if (failed_now) {
      log_error("PerfCattle Vulkan layer failed to open capture: " + failure);
    } else if (started_now) {
      log_info("PerfCattle Vulkan layer capture started");
    } else if (waiting_now) {
      log_info("PerfCattle Vulkan layer waiting for trigger");
    }
  } catch (const std::exception& error) {
    try {
      std::lock_guard<std::mutex> lock(g_mutex);
      g_capture_start_failed = true;
      g_start_pending = false;
      g_capture_started = false;
    } catch (...) {
    }
    try {
      log_error(
          std::string(
              "PerfCattle Vulkan layer failed to start capture (exception): ") +
          error.what());
    } catch (...) {
    }
  } catch (...) {
    try {
      std::lock_guard<std::mutex> lock(g_mutex);
      g_capture_start_failed = true;
      g_start_pending = false;
      g_capture_started = false;
    } catch (...) {
    }
    try {
      log_error("PerfCattle Vulkan layer failed to start capture (exception)");
    } catch (...) {
    }
  }
}

enum class PresentBoundaryAction { kContinue, kStartedCapture, kCancelled };

/* Runs at a successful Present boundary (after the real present). Polls
 * trigger/cancel without throttling; in wait_trigger mode begins recording
 * after the boundary when a trigger was observed (the caller must not record
 * this Present). Never throws: exceptions latch a start failure and log. */
PresentBoundaryAction handle_present_boundary() {
  try {
    std::lock_guard<std::mutex> lock(g_mutex);
    if (!g_enabled || g_capture_start_failed) {
      return PresentBoundaryAction::kContinue;
    }
    if (g_cancelled) {
      return PresentBoundaryAction::kCancelled;
    }
    if (g_state.capture_finished()) {
      return PresentBoundaryAction::kContinue;
    }
    poll_control_properties_locked(true);
    if (g_cancelled) {
      return PresentBoundaryAction::kCancelled;
    }
    if (!g_wait_trigger) {
      return PresentBoundaryAction::kContinue;
    }
    if (!g_start_pending || g_capture_started) {
      return PresentBoundaryAction::kContinue;
    }
    g_start_pending = false;
    g_capture_started = true;
    if (g_state.capture_active() || g_state.capture_finished()) {
      return PresentBoundaryAction::kContinue;  // benign race
    }
    try {
      if (!g_state.begin_capture(g_requested_frames, true)) {
        const std::string failure = g_state.last_error();
        g_capture_start_failed = true;
        g_capture_started = false;
        log_error("PerfCattle Vulkan layer failed to open capture: " +
                  failure);
        return PresentBoundaryAction::kContinue;
      }
      log_info("PerfCattle Vulkan layer capture started at trigger boundary");
      return PresentBoundaryAction::kStartedCapture;
    } catch (const std::exception& error) {
      g_capture_start_failed = true;
      g_capture_started = false;
      try {
        log_error(
            std::string(
                "PerfCattle Vulkan layer failed to open capture (exception): ") +
            error.what());
      } catch (...) {
      }
      return PresentBoundaryAction::kContinue;
    } catch (...) {
      g_capture_start_failed = true;
      g_capture_started = false;
      try {
        log_error(
            "PerfCattle Vulkan layer failed to open capture (exception)");
      } catch (...) {
      }
      return PresentBoundaryAction::kContinue;
    }
  } catch (const std::exception& error) {
    try {
      latch_capture_failure(
          std::string(
              "PerfCattle Vulkan layer present boundary failed (exception): ") +
          error.what());
    } catch (...) {
      latch_capture_failure(
          "PerfCattle Vulkan layer present boundary failed (exception)");
    }
    return PresentBoundaryAction::kContinue;
  } catch (...) {
    latch_capture_failure(
        "PerfCattle Vulkan layer present boundary failed (exception)");
    return PresentBoundaryAction::kContinue;
  }
}

PFN_vkVoidFunction lookup_instance_proc(VkInstance instance,
                                       const char* name) {
  const uint64_t key = handle_key(instance);
  {
    std::lock_guard<std::mutex> lock(g_mutex);
    const auto instance_it = g_instance_procs.find(key);
    if (instance_it != g_instance_procs.end()) {
      const auto proc_it = instance_it->second.find(name);
      if (proc_it != instance_it->second.end()) {
        return proc_it->second;
      }
    }
  }
  PFN_vkGetInstanceProcAddr gipa = nullptr;
  {
    std::lock_guard<std::mutex> lock(g_mutex);
    gipa = g_next_gipa;
  }
  if (gipa == nullptr) {
    return nullptr;
  }
  const PFN_vkVoidFunction proc = gipa(instance, name);
  {
    std::lock_guard<std::mutex> lock(g_mutex);
    g_instance_procs[key][name] = proc;
  }
  return proc;
}

PFN_vkVoidFunction lookup_device_proc(VkDevice device, const char* name) {
  if (device == VK_NULL_HANDLE) {
    return nullptr;
  }
  const uint64_t key = dispatch_key(device);
  const uint64_t cache_key = key != 0u ? key : handle_key(device);
  {
    std::lock_guard<std::mutex> lock(g_mutex);
    const auto device_it = g_device_procs.find(cache_key);
    if (device_it != g_device_procs.end()) {
      const auto proc_it = device_it->second.find(name);
      if (proc_it != device_it->second.end()) {
        return proc_it->second;
      }
    }
  }
  PFN_vkGetDeviceProcAddr gdpa = nullptr;
  {
    std::lock_guard<std::mutex> lock(g_mutex);
    gdpa = g_next_gdpa;
  }
  if (gdpa == nullptr) {
    return nullptr;
  }
  const PFN_vkVoidFunction proc = gdpa(device, name);
  {
    std::lock_guard<std::mutex> lock(g_mutex);
    g_device_procs[cache_key][name] = proc;
  }
  return proc;
}

VkDevice device_for_dispatchable(const void* dispatchable) {
  const uint64_t key = dispatch_key(dispatchable);
  std::lock_guard<std::mutex> lock(g_mutex);
  const auto it = g_device_handles.find(key);
  if (it != g_device_handles.end()) {
    return it->second;
  }
  return g_last_device;
}

template <typename Fn>
Fn next_instance_function(VkInstance instance, const char* name) {
  return reinterpret_cast<Fn>(lookup_instance_proc(instance, name));
}

template <typename Fn>
Fn next_device_function(VkDevice device, const char* name) {
  return reinterpret_cast<Fn>(lookup_device_proc(device, name));
}

template <typename Fn>
Fn next_device_handle_function(const void* dispatchable, const char* name) {
  return reinterpret_cast<Fn>(
      lookup_device_proc(device_for_dispatchable(dispatchable), name));
}

/* ------------------------------------------------------ resource helpers */

const char* vk_format_name(VkFormat format) {
  switch (format) {
    case VK_FORMAT_R8G8B8A8_UNORM:
      return "VK_FORMAT_R8G8B8A8_UNORM";
    case VK_FORMAT_R8G8B8A8_SRGB:
      return "VK_FORMAT_R8G8B8A8_SRGB";
    case VK_FORMAT_B8G8R8A8_UNORM:
      return "VK_FORMAT_B8G8R8A8_UNORM";
    case VK_FORMAT_B8G8R8A8_SRGB:
      return "VK_FORMAT_B8G8R8A8_SRGB";
    case VK_FORMAT_R16G16B16A16_SFLOAT:
      return "VK_FORMAT_R16G16B16A16_SFLOAT";
    case VK_FORMAT_R16G16B16A16_UNORM:
      return "VK_FORMAT_R16G16B16A16_UNORM";
    case VK_FORMAT_R32G32B32A32_SFLOAT:
      return "VK_FORMAT_R32G32B32A32_SFLOAT";
    case VK_FORMAT_D32_SFLOAT:
      return "VK_FORMAT_D32_SFLOAT";
    case VK_FORMAT_D24_UNORM_S8_UINT:
      return "VK_FORMAT_D24_UNORM_S8_UINT";
    case VK_FORMAT_D16_UNORM:
      return "VK_FORMAT_D16_UNORM";
    default:
      return "VK_FORMAT_UNKNOWN";
  }
}

uint32_t resource_id_for(uint64_t key) { return g_state.find_resource(key); }

uint32_t swapchain_resource_id(VkSwapchainKHR swapchain) {
  if (swapchain == VK_NULL_HANDLE) {
    return 0u;
  }
  const uint64_t key = handle_key(swapchain);
  const uint32_t id = g_state.find_resource(key);
  if (id != 0u) {
    return id;
  }
  std::lock_guard<std::mutex> lock(g_mutex);
  const auto it = g_swapchains.find(key);
  return it == g_swapchains.end() ? 0u : it->second.id;
}

}  // namespace

/* ===================================================== internal wrappers */

namespace {

VKAPI_ATTR VkResult VKAPI_CALL LayerCreateInstance(
    const VkInstanceCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkInstance* pInstance);

VKAPI_ATTR VkResult VKAPI_CALL LayerEnumeratePhysicalDevices(
    VkInstance instance, uint32_t* pPhysicalDeviceCount,
    VkPhysicalDevice* pPhysicalDevices);

VKAPI_ATTR VkResult VKAPI_CALL LayerCreateDevice(
    VkPhysicalDevice physicalDevice, const VkDeviceCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkDevice* pDevice);

VKAPI_ATTR void VKAPI_CALL LayerDestroyDevice(
    VkDevice device, const VkAllocationCallbacks* pAllocator);

VKAPI_ATTR VkResult VKAPI_CALL LayerCreateSwapchainKHR(
    VkDevice device, const VkSwapchainCreateInfoKHR* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkSwapchainKHR* pSwapchain);

VKAPI_ATTR VkResult VKAPI_CALL LayerGetSwapchainImagesKHR(
    VkDevice device, VkSwapchainKHR swapchain, uint32_t* pSwapchainImageCount,
    VkImage* pSwapchainImages);

VKAPI_ATTR VkResult VKAPI_CALL LayerCreateBuffer(
    VkDevice device, const VkBufferCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkBuffer* pBuffer);

VKAPI_ATTR VkResult VKAPI_CALL LayerCreateImage(
    VkDevice device, const VkImageCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkImage* pImage);

VKAPI_ATTR VkResult VKAPI_CALL LayerCreateRenderPass(
    VkDevice device, const VkRenderPassCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkRenderPass* pRenderPass);

VKAPI_ATTR VkResult VKAPI_CALL LayerCreateFramebuffer(
    VkDevice device, const VkFramebufferCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkFramebuffer* pFramebuffer);

VKAPI_ATTR VkResult VKAPI_CALL LayerCreateGraphicsPipelines(
    VkDevice device, VkPipelineCache pipelineCache, uint32_t createInfoCount,
    const VkGraphicsPipelineCreateInfo* pCreateInfos,
    const VkAllocationCallbacks* pAllocator, VkPipeline* pPipelines);

VKAPI_ATTR VkResult VKAPI_CALL LayerCreateComputePipelines(
    VkDevice device, VkPipelineCache pipelineCache, uint32_t createInfoCount,
    const VkComputePipelineCreateInfo* pCreateInfos,
    const VkAllocationCallbacks* pAllocator, VkPipeline* pPipelines);

VKAPI_ATTR VkResult VKAPI_CALL LayerBeginCommandBuffer(
    VkCommandBuffer commandBuffer, const VkCommandBufferBeginInfo* pBeginInfo);

VKAPI_ATTR VkResult VKAPI_CALL LayerResetCommandBuffer(
    VkCommandBuffer commandBuffer, VkCommandBufferResetFlags flags);

VKAPI_ATTR void VKAPI_CALL LayerCmdBindPipeline(
    VkCommandBuffer commandBuffer, VkPipelineBindPoint pipelineBindPoint,
    VkPipeline pipeline);

VKAPI_ATTR void VKAPI_CALL LayerCmdDraw(VkCommandBuffer commandBuffer,
                                        uint32_t vertexCount,
                                        uint32_t instanceCount,
                                        uint32_t firstVertex,
                                        uint32_t firstInstance);

VKAPI_ATTR void VKAPI_CALL LayerCmdDrawIndexed(
    VkCommandBuffer commandBuffer, uint32_t indexCount,
    uint32_t instanceCount, uint32_t firstIndex, int32_t vertexOffset,
    uint32_t firstInstance);

VKAPI_ATTR void VKAPI_CALL LayerCmdDispatch(VkCommandBuffer commandBuffer,
                                            uint32_t groupCountX,
                                            uint32_t groupCountY,
                                            uint32_t groupCountZ);

VKAPI_ATTR void VKAPI_CALL LayerCmdBeginRenderPass(
    VkCommandBuffer commandBuffer, const VkRenderPassBeginInfo* pRenderPassBegin,
    VkSubpassContents contents);

VKAPI_ATTR void VKAPI_CALL LayerCmdEndRenderPass(VkCommandBuffer commandBuffer);

VKAPI_ATTR VkResult VKAPI_CALL LayerAcquireNextImageKHR(
    VkDevice device, VkSwapchainKHR swapchain, uint64_t timeout,
    VkSemaphore semaphore, VkFence fence, uint32_t* pImageIndex);

VKAPI_ATTR VkResult VKAPI_CALL LayerQueueSubmit(
    VkQueue queue, uint32_t submitCount, const VkSubmitInfo* pSubmits,
    VkFence fence);

VKAPI_ATTR VkResult VKAPI_CALL LayerQueuePresentKHR(
    VkQueue queue, const VkPresentInfoKHR* pPresentInfo);

VKAPI_ATTR VkResult VKAPI_CALL LayerEnumerateInstanceLayerProperties(
    uint32_t* pPropertyCount, VkLayerProperties* pProperties);

VKAPI_ATTR VkResult VKAPI_CALL LayerEnumerateInstanceExtensionProperties(
    const char* pLayerName, uint32_t* pPropertyCount,
    VkExtensionProperties* pProperties);

PFN_vkVoidFunction lookup_layer_device_entry(const char* pName);
VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL LayerGetInstanceProcAddr(VkInstance instance,
                                                      const char* pName);
VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL LayerGetDeviceProcAddr(VkDevice device,
                                                    const char* pName);
VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL LayerGetPhysicalDeviceProcAddr(
    VkPhysicalDevice physicalDevice, const char* pName);

/* --------------------------------------------------------- instance */

VKAPI_ATTR VkResult VKAPI_CALL LayerCreateInstance(
    const VkInstanceCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkInstance* pInstance) {
  ensure_configured();
  LayerInstanceCreateInfo* chain = find_instance_chain(pCreateInfo->pNext);
  if (chain == nullptr) {
    log_error("PerfCattle Vulkan layer: missing loader instance chain info");
    return VK_ERROR_INITIALIZATION_FAILED;
  }
  LayerInstanceLink* link = chain->u.pLayerInfo;
  const PFN_vkGetInstanceProcAddr next_gipa = link->pfnNextGetInstanceProcAddr;
  chain->u.pLayerInfo = link->pNext;
  {
    std::lock_guard<std::mutex> lock(g_mutex);
    g_next_gipa = next_gipa;
    g_next_gpdpa = nullptr;
  }
  const auto next_create = reinterpret_cast<PFN_vkCreateInstance>(
      next_gipa(nullptr, "vkCreateInstance"));
  if (next_create == nullptr) {
    log_error("PerfCattle Vulkan layer: next vkCreateInstance not found");
    return VK_ERROR_INITIALIZATION_FAILED;
  }
  const VkResult result = next_create(pCreateInfo, pAllocator, pInstance);
  if (result == VK_SUCCESS && pInstance != nullptr) {
    std::lock_guard<std::mutex> lock(g_mutex);
    g_last_instance = *pInstance;
  }
  return result;
}

VKAPI_ATTR VkResult VKAPI_CALL LayerEnumeratePhysicalDevices(
    VkInstance instance, uint32_t* pPhysicalDeviceCount,
    VkPhysicalDevice* pPhysicalDevices) {
  ensure_configured();
  const auto next_fn = next_instance_function<PFN_vkEnumeratePhysicalDevices>(
      instance, "vkEnumeratePhysicalDevices");
  if (next_fn == nullptr) {
    return VK_ERROR_INITIALIZATION_FAILED;
  }
  const VkResult result =
      next_fn(instance, pPhysicalDeviceCount, pPhysicalDevices);
  if ((result == VK_SUCCESS || result == VK_INCOMPLETE) &&
      pPhysicalDevices != nullptr && pPhysicalDeviceCount != nullptr) {
    try {
      std::lock_guard<std::mutex> lock(g_mutex);
      for (uint32_t i = 0; i < *pPhysicalDeviceCount; ++i) {
        PhysicalDeviceInfo& info =
            g_physical_devices[handle_key(pPhysicalDevices[i])];
        info.instance = instance;
      }
    } catch (...) {
      log_error("PerfCattle Vulkan layer: failed to track physical devices");
    }
  }
  return result;
}

VKAPI_ATTR VkResult VKAPI_CALL LayerCreateDevice(
    VkPhysicalDevice physicalDevice, const VkDeviceCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkDevice* pDevice) {
  ensure_configured();
  LayerDeviceCreateInfo* chain = find_device_chain(pCreateInfo->pNext);
  if (chain == nullptr) {
    log_error("PerfCattle Vulkan layer: missing loader device chain info");
    return VK_ERROR_INITIALIZATION_FAILED;
  }
  LayerDeviceLink* link = chain->u.pLayerInfo;
  const PFN_vkGetInstanceProcAddr next_gipa = link->pfnNextGetInstanceProcAddr;
  const PFN_vkGetDeviceProcAddr next_gdpa = link->pfnNextGetDeviceProcAddr;
  chain->u.pLayerInfo = link->pNext;

  VkInstance instance = VK_NULL_HANDLE;
  {
    std::lock_guard<std::mutex> lock(g_mutex);
    if (next_gipa != nullptr) {
      g_next_gipa = next_gipa;
    }
    g_next_gdpa = next_gdpa;
    const auto it = g_physical_devices.find(handle_key(physicalDevice));
    if (it != g_physical_devices.end()) {
      instance = it->second.instance;
    }
    if (instance == VK_NULL_HANDLE) {
      instance = g_last_instance;
    }
  }
  PFN_vkGetDeviceProcAddr effective_gdpa = next_gdpa;
  if (effective_gdpa == nullptr && next_gipa != nullptr) {
    effective_gdpa = reinterpret_cast<PFN_vkGetDeviceProcAddr>(
        next_gipa(instance, "vkGetDeviceProcAddr"));
    std::lock_guard<std::mutex> lock(g_mutex);
    if (g_next_gdpa == nullptr) {
      g_next_gdpa = effective_gdpa;
    }
  }

  const auto next_create = reinterpret_cast<PFN_vkCreateDevice>(
      next_gipa != nullptr ? next_gipa(instance, "vkCreateDevice") : nullptr);
  if (next_create == nullptr) {
    log_error("PerfCattle Vulkan layer: next vkCreateDevice not found");
    return VK_ERROR_INITIALIZATION_FAILED;
  }
  const VkResult result =
      next_create(physicalDevice, pCreateInfo, pAllocator, pDevice);
  if (result != VK_SUCCESS) {
    return result;
  }

  if (pDevice != nullptr && *pDevice != VK_NULL_HANDLE) {
    const uint64_t dk = dispatch_key(*pDevice);
    std::lock_guard<std::mutex> lock(g_mutex);
    g_last_device = *pDevice;
    if (dk != 0u) {
      g_device_handles[dk] = *pDevice;
    }
  }

  if (layer_enabled()) {
    try {
      perfcattle::AdapterInfo adapter;
      bool have_adapter = false;
      const auto next_props =
          next_instance_function<PFN_vkGetPhysicalDeviceProperties>(
              instance, "vkGetPhysicalDeviceProperties");
      if (next_props != nullptr) {
        VkPhysicalDeviceProperties properties{};
        next_props(physicalDevice, &properties);
        adapter.vendor_id = properties.vendorID;
        adapter.device_id = properties.deviceID;
        adapter.description = properties.deviceName;
        have_adapter = true;
      }
      ensure_capture_started(have_adapter ? &adapter : nullptr);
    } catch (...) {
      log_error("PerfCattle Vulkan layer: failed to start capture on device");
    }
  }
  return result;
}

VKAPI_ATTR void VKAPI_CALL LayerDestroyDevice(
    VkDevice device, const VkAllocationCallbacks* pAllocator) {
  try {
    g_state.stop_capture();
    const uint64_t key = dispatch_key(device);
    std::lock_guard<std::mutex> lock(g_mutex);
    if (g_last_device == device) {
      g_last_device = VK_NULL_HANDLE;
    }
    g_device_handles.erase(key);
    g_device_procs.erase(key);
    g_swapchains.clear();
  } catch (...) {
    log_error("PerfCattle Vulkan layer: error while destroying device");
  }
  const auto next_fn =
      next_device_function<PFN_vkDestroyDevice>(device, "vkDestroyDevice");
  if (next_fn != nullptr) {
    next_fn(device, pAllocator);
  }
}

/* --------------------------------------------------------- swapchain */

VKAPI_ATTR VkResult VKAPI_CALL LayerCreateSwapchainKHR(
    VkDevice device, const VkSwapchainCreateInfoKHR* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkSwapchainKHR* pSwapchain) {
  const auto next_fn = next_device_function<PFN_vkCreateSwapchainKHR>(
      device, "vkCreateSwapchainKHR");
  if (next_fn == nullptr) {
    return VK_ERROR_INITIALIZATION_FAILED;
  }
  const VkResult result = next_fn(device, pCreateInfo, pAllocator, pSwapchain);
  if (result == VK_SUCCESS && pSwapchain != nullptr &&
      *pSwapchain != VK_NULL_HANDLE && pCreateInfo != nullptr &&
      tracking_enabled()) {
    try {
      perfcattle::ResourceRecord record;
      record.kind = "swapchain";
      record.name = "swapchain";
      record.width = pCreateInfo->imageExtent.width;
      record.height = pCreateInfo->imageExtent.height;
      record.format = vk_format_name(pCreateInfo->imageFormat);
      record.details = {
          {"min_image_count", pCreateInfo->minImageCount},
          {"image_format", static_cast<uint32_t>(pCreateInfo->imageFormat)},
          {"image_color_space",
           static_cast<uint32_t>(pCreateInfo->imageColorSpace)},
          {"image_usage", static_cast<uint32_t>(pCreateInfo->imageUsage)},
          {"present_mode", static_cast<uint32_t>(pCreateInfo->presentMode)},
          {"composite_alpha",
           static_cast<uint32_t>(pCreateInfo->compositeAlpha)},
          {"pre_transform", static_cast<uint32_t>(pCreateInfo->preTransform)},
          {"clipped", pCreateInfo->clipped == VK_TRUE},
      };
      const uint64_t key = handle_key(*pSwapchain);
      const uint32_t id = g_state.register_resource(key, record);
      std::lock_guard<std::mutex> lock(g_mutex);
      SwapchainMeta meta;
      meta.id = id;
      meta.width = pCreateInfo->imageExtent.width;
      meta.height = pCreateInfo->imageExtent.height;
      meta.format = pCreateInfo->imageFormat;
      g_swapchains[key] = meta;
    } catch (...) {
      log_error("PerfCattle Vulkan layer: failed to record swapchain");
    }
  }
  return result;
}

VKAPI_ATTR VkResult VKAPI_CALL LayerGetSwapchainImagesKHR(
    VkDevice device, VkSwapchainKHR swapchain, uint32_t* pSwapchainImageCount,
    VkImage* pSwapchainImages) {
  const auto next_fn = next_device_function<PFN_vkGetSwapchainImagesKHR>(
      device, "vkGetSwapchainImagesKHR");
  if (next_fn == nullptr) {
    return VK_ERROR_INITIALIZATION_FAILED;
  }
  const VkResult result =
      next_fn(device, swapchain, pSwapchainImageCount, pSwapchainImages);
  if ((result == VK_SUCCESS || result == VK_INCOMPLETE) &&
      pSwapchainImages != nullptr && pSwapchainImageCount != nullptr &&
      tracking_enabled()) {
    try {
      const uint64_t swapchain_key = handle_key(swapchain);
      SwapchainMeta meta;
      {
        std::lock_guard<std::mutex> lock(g_mutex);
        const auto it = g_swapchains.find(swapchain_key);
        if (it != g_swapchains.end()) {
          meta = it->second;
        }
      }
      for (uint32_t i = 0; i < *pSwapchainImageCount; ++i) {
        const VkImage image = pSwapchainImages[i];
        if (image == VK_NULL_HANDLE) {
          continue;
        }
        perfcattle::ResourceRecord record;
        record.kind = "image";
        record.name = "swapchain_image_" + std::to_string(i);
        record.width = meta.width;
        record.height = meta.height;
        record.format = vk_format_name(meta.format);
        record.details = {
            {"swapchain", meta.id},
            {"image_index", i},
        };
        g_state.register_resource(handle_key(image), record);
      }
    } catch (...) {
      log_error("PerfCattle Vulkan layer: failed to record swapchain images");
    }
  }
  return result;
}

/* -------------------------------------------------------- resources */

VKAPI_ATTR VkResult VKAPI_CALL LayerCreateBuffer(
    VkDevice device, const VkBufferCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkBuffer* pBuffer) {
  const auto next_fn =
      next_device_function<PFN_vkCreateBuffer>(device, "vkCreateBuffer");
  if (next_fn == nullptr) {
    return VK_ERROR_INITIALIZATION_FAILED;
  }
  const VkResult result = next_fn(device, pCreateInfo, pAllocator, pBuffer);
  if (result == VK_SUCCESS && pBuffer != nullptr && *pBuffer != VK_NULL_HANDLE &&
      pCreateInfo != nullptr && tracking_enabled()) {
    try {
      perfcattle::ResourceRecord record;
      record.kind = "buffer";
      record.name = "buffer";
      record.length = pCreateInfo->size;
      record.details = {
          {"usage", static_cast<uint32_t>(pCreateInfo->usage)},
          {"flags", static_cast<uint32_t>(pCreateInfo->flags)},
          {"sharing_mode", static_cast<uint32_t>(pCreateInfo->sharingMode)},
      };
      g_state.register_resource(handle_key(*pBuffer), record);
    } catch (...) {
      log_error("PerfCattle Vulkan layer: failed to record buffer");
    }
  }
  return result;
}

VKAPI_ATTR VkResult VKAPI_CALL LayerCreateImage(
    VkDevice device, const VkImageCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkImage* pImage) {
  const auto next_fn =
      next_device_function<PFN_vkCreateImage>(device, "vkCreateImage");
  if (next_fn == nullptr) {
    return VK_ERROR_INITIALIZATION_FAILED;
  }
  const VkResult result = next_fn(device, pCreateInfo, pAllocator, pImage);
  if (result == VK_SUCCESS && pImage != nullptr && *pImage != VK_NULL_HANDLE &&
      pCreateInfo != nullptr && tracking_enabled()) {
    try {
      perfcattle::ResourceRecord record;
      record.kind = "image";
      record.name = "image";
      record.width = pCreateInfo->extent.width;
      record.height = pCreateInfo->extent.height;
      record.depth = pCreateInfo->extent.depth;
      record.format = vk_format_name(pCreateInfo->format);
      record.details = {
          {"image_type", static_cast<uint32_t>(pCreateInfo->imageType)},
          {"format", static_cast<uint32_t>(pCreateInfo->format)},
          {"mip_levels", pCreateInfo->mipLevels},
          {"array_layers", pCreateInfo->arrayLayers},
          {"samples", static_cast<uint32_t>(pCreateInfo->samples)},
          {"tiling", static_cast<uint32_t>(pCreateInfo->tiling)},
          {"usage", static_cast<uint32_t>(pCreateInfo->usage)},
          {"initial_layout", static_cast<uint32_t>(pCreateInfo->initialLayout)},
      };
      g_state.register_resource(handle_key(*pImage), record);
    } catch (...) {
      log_error("PerfCattle Vulkan layer: failed to record image");
    }
  }
  return result;
}

VKAPI_ATTR VkResult VKAPI_CALL LayerCreateRenderPass(
    VkDevice device, const VkRenderPassCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkRenderPass* pRenderPass) {
  const auto next_fn = next_device_function<PFN_vkCreateRenderPass>(
      device, "vkCreateRenderPass");
  if (next_fn == nullptr) {
    return VK_ERROR_INITIALIZATION_FAILED;
  }
  const VkResult result =
      next_fn(device, pCreateInfo, pAllocator, pRenderPass);
  if (result == VK_SUCCESS && pRenderPass != nullptr &&
      *pRenderPass != VK_NULL_HANDLE && pCreateInfo != nullptr &&
      tracking_enabled()) {
    try {
      perfcattle::ResourceRecord record;
      record.kind = "render_pass";
      record.name = "render_pass";
      record.details = {
          {"attachment_count", pCreateInfo->attachmentCount},
          {"subpass_count", pCreateInfo->subpassCount},
          {"dependency_count", pCreateInfo->dependencyCount},
      };
      g_state.register_resource(handle_key(*pRenderPass), record);
    } catch (...) {
      log_error("PerfCattle Vulkan layer: failed to record render pass");
    }
  }
  return result;
}

VKAPI_ATTR VkResult VKAPI_CALL LayerCreateFramebuffer(
    VkDevice device, const VkFramebufferCreateInfo* pCreateInfo,
    const VkAllocationCallbacks* pAllocator, VkFramebuffer* pFramebuffer) {
  const auto next_fn = next_device_function<PFN_vkCreateFramebuffer>(
      device, "vkCreateFramebuffer");
  if (next_fn == nullptr) {
    return VK_ERROR_INITIALIZATION_FAILED;
  }
  const VkResult result =
      next_fn(device, pCreateInfo, pAllocator, pFramebuffer);
  if (result == VK_SUCCESS && pFramebuffer != nullptr &&
      *pFramebuffer != VK_NULL_HANDLE && pCreateInfo != nullptr &&
      tracking_enabled()) {
    try {
      perfcattle::ResourceRecord record;
      record.kind = "framebuffer";
      record.name = "framebuffer";
      record.width = pCreateInfo->width;
      record.height = pCreateInfo->height;
      record.depth = pCreateInfo->layers;
      record.details = {
          {"render_pass", resource_id_for(handle_key(pCreateInfo->renderPass))},
          {"attachment_count", pCreateInfo->attachmentCount},
          {"layers", pCreateInfo->layers},
      };
      g_state.register_resource(handle_key(*pFramebuffer), record);
    } catch (...) {
      log_error("PerfCattle Vulkan layer: failed to record framebuffer");
    }
  }
  return result;
}

VKAPI_ATTR VkResult VKAPI_CALL LayerCreateGraphicsPipelines(
    VkDevice device, VkPipelineCache pipelineCache, uint32_t createInfoCount,
    const VkGraphicsPipelineCreateInfo* pCreateInfos,
    const VkAllocationCallbacks* pAllocator, VkPipeline* pPipelines) {
  const auto next_fn = next_device_function<PFN_vkCreateGraphicsPipelines>(
      device, "vkCreateGraphicsPipelines");
  if (next_fn == nullptr) {
    return VK_ERROR_INITIALIZATION_FAILED;
  }
  const VkResult result = next_fn(device, pipelineCache, createInfoCount,
                                  pCreateInfos, pAllocator, pPipelines);
  if ((result == VK_SUCCESS || result == VK_PIPELINE_COMPILE_REQUIRED_EXT) &&
      pPipelines != nullptr && pCreateInfos != nullptr && tracking_enabled()) {
    try {
      for (uint32_t i = 0; i < createInfoCount; ++i) {
        if (pPipelines[i] == VK_NULL_HANDLE) {
          continue;
        }
        perfcattle::ResourceRecord record;
        record.kind = "pipeline";
        record.name = "graphics_pipeline";
        record.details = {
            {"pipeline_type", "graphics"},
            {"stage_count", pCreateInfos[i].stageCount},
            {"subpass", pCreateInfos[i].subpass},
            {"render_pass",
             resource_id_for(handle_key(pCreateInfos[i].renderPass))},
        };
        g_state.register_resource(handle_key(pPipelines[i]), record);
      }
    } catch (...) {
      log_error("PerfCattle Vulkan layer: failed to record graphics pipelines");
    }
  }
  return result;
}

VKAPI_ATTR VkResult VKAPI_CALL LayerCreateComputePipelines(
    VkDevice device, VkPipelineCache pipelineCache, uint32_t createInfoCount,
    const VkComputePipelineCreateInfo* pCreateInfos,
    const VkAllocationCallbacks* pAllocator, VkPipeline* pPipelines) {
  const auto next_fn = next_device_function<PFN_vkCreateComputePipelines>(
      device, "vkCreateComputePipelines");
  if (next_fn == nullptr) {
    return VK_ERROR_INITIALIZATION_FAILED;
  }
  const VkResult result = next_fn(device, pipelineCache, createInfoCount,
                                  pCreateInfos, pAllocator, pPipelines);
  if ((result == VK_SUCCESS || result == VK_PIPELINE_COMPILE_REQUIRED_EXT) &&
      pPipelines != nullptr && pCreateInfos != nullptr && tracking_enabled()) {
    try {
      for (uint32_t i = 0; i < createInfoCount; ++i) {
        if (pPipelines[i] == VK_NULL_HANDLE) {
          continue;
        }
        perfcattle::ResourceRecord record;
        record.kind = "pipeline";
        record.name = "compute_pipeline";
        record.details = {
            {"pipeline_type", "compute"},
            {"stage", static_cast<uint32_t>(pCreateInfos[i].stage.stage)},
        };
        g_state.register_resource(handle_key(pPipelines[i]), record);
      }
    } catch (...) {
      log_error("PerfCattle Vulkan layer: failed to record compute pipelines");
    }
  }
  return result;
}

/* --------------------------------------------------------- commands */

VKAPI_ATTR VkResult VKAPI_CALL LayerBeginCommandBuffer(
    VkCommandBuffer commandBuffer, const VkCommandBufferBeginInfo* pBeginInfo) {
  if (tracking_enabled()) {
    try {
      g_state.clear_command_buffer(handle_key(commandBuffer));
    } catch (...) {
    }
  }
  const auto next_fn = next_device_handle_function<PFN_vkBeginCommandBuffer>(
      commandBuffer, "vkBeginCommandBuffer");
  if (next_fn == nullptr) {
    return VK_ERROR_INITIALIZATION_FAILED;
  }
  return next_fn(commandBuffer, pBeginInfo);
}

VKAPI_ATTR VkResult VKAPI_CALL LayerResetCommandBuffer(
    VkCommandBuffer commandBuffer, VkCommandBufferResetFlags flags) {
  if (tracking_enabled()) {
    try {
      g_state.clear_command_buffer(handle_key(commandBuffer));
    } catch (...) {
    }
  }
  const auto next_fn = next_device_handle_function<PFN_vkResetCommandBuffer>(
      commandBuffer, "vkResetCommandBuffer");
  if (next_fn == nullptr) {
    return VK_ERROR_INITIALIZATION_FAILED;
  }
  return next_fn(commandBuffer, flags);
}

VKAPI_ATTR void VKAPI_CALL LayerCmdBindPipeline(
    VkCommandBuffer commandBuffer, VkPipelineBindPoint pipelineBindPoint,
    VkPipeline pipeline) {
  const auto next_fn = next_device_handle_function<PFN_vkCmdBindPipeline>(
      commandBuffer, "vkCmdBindPipeline");
  if (next_fn != nullptr) {
    next_fn(commandBuffer, pipelineBindPoint, pipeline);
  }
  if (tracking_enabled()) {
    try {
      const uint32_t id = resource_id_for(handle_key(pipeline));
      g_state.bind_pipeline(handle_key(commandBuffer), id);
    } catch (...) {
    }
  }
}

VKAPI_ATTR void VKAPI_CALL LayerCmdDraw(VkCommandBuffer commandBuffer,
                                        uint32_t vertexCount,
                                        uint32_t instanceCount,
                                        uint32_t firstVertex,
                                        uint32_t firstInstance) {
  const auto next_fn = next_device_handle_function<PFN_vkCmdDraw>(
      commandBuffer, "vkCmdDraw");
  if (next_fn != nullptr) {
    next_fn(commandBuffer, vertexCount, instanceCount, firstVertex,
            firstInstance);
  }
  if (tracking_enabled()) {
    try {
      g_state.record_draw(handle_key(commandBuffer), vertexCount, instanceCount,
                          firstVertex, firstInstance);
    } catch (...) {
      log_error("PerfCattle Vulkan layer: failed to record draw");
    }
  }
}

VKAPI_ATTR void VKAPI_CALL LayerCmdDrawIndexed(
    VkCommandBuffer commandBuffer, uint32_t indexCount,
    uint32_t instanceCount, uint32_t firstIndex, int32_t vertexOffset,
    uint32_t firstInstance) {
  const auto next_fn = next_device_handle_function<PFN_vkCmdDrawIndexed>(
      commandBuffer, "vkCmdDrawIndexed");
  if (next_fn != nullptr) {
    next_fn(commandBuffer, indexCount, instanceCount, firstIndex, vertexOffset,
            firstInstance);
  }
  if (tracking_enabled()) {
    try {
      g_state.record_draw_indexed(handle_key(commandBuffer), indexCount,
                                  instanceCount, firstIndex, vertexOffset,
                                  firstInstance);
    } catch (...) {
      log_error("PerfCattle Vulkan layer: failed to record indexed draw");
    }
  }
}

VKAPI_ATTR void VKAPI_CALL LayerCmdDispatch(VkCommandBuffer commandBuffer,
                                            uint32_t groupCountX,
                                            uint32_t groupCountY,
                                            uint32_t groupCountZ) {
  const auto next_fn = next_device_handle_function<PFN_vkCmdDispatch>(
      commandBuffer, "vkCmdDispatch");
  if (next_fn != nullptr) {
    next_fn(commandBuffer, groupCountX, groupCountY, groupCountZ);
  }
  if (tracking_enabled()) {
    try {
      g_state.record_dispatch(handle_key(commandBuffer), groupCountX,
                              groupCountY, groupCountZ);
    } catch (...) {
      log_error("PerfCattle Vulkan layer: failed to record dispatch");
    }
  }
}

VKAPI_ATTR void VKAPI_CALL LayerCmdBeginRenderPass(
    VkCommandBuffer commandBuffer, const VkRenderPassBeginInfo* pRenderPassBegin,
    VkSubpassContents contents) {
  const auto next_fn = next_device_handle_function<PFN_vkCmdBeginRenderPass>(
      commandBuffer, "vkCmdBeginRenderPass");
  if (next_fn != nullptr) {
    next_fn(commandBuffer, pRenderPassBegin, contents);
  }
  if (tracking_enabled() && pRenderPassBegin != nullptr) {
    try {
      const uint32_t render_pass_id =
          resource_id_for(handle_key(pRenderPassBegin->renderPass));
      const uint32_t framebuffer_id =
          resource_id_for(handle_key(pRenderPassBegin->framebuffer));
      g_state.record_render_pass_begin(
          handle_key(commandBuffer), render_pass_id, framebuffer_id,
          pRenderPassBegin->renderArea.extent.width,
          pRenderPassBegin->renderArea.extent.height);
    } catch (...) {
      log_error("PerfCattle Vulkan layer: failed to record render pass begin");
    }
  }
}

VKAPI_ATTR void VKAPI_CALL LayerCmdEndRenderPass(VkCommandBuffer commandBuffer) {
  const auto next_fn = next_device_handle_function<PFN_vkCmdEndRenderPass>(
      commandBuffer, "vkCmdEndRenderPass");
  if (next_fn != nullptr) {
    next_fn(commandBuffer);
  }
  if (tracking_enabled()) {
    try {
      g_state.record_render_pass_end(handle_key(commandBuffer), 0u);
    } catch (...) {
      log_error("PerfCattle Vulkan layer: failed to record render pass end");
    }
  }
}

/* ------------------------------------------------------- queues / present */

VKAPI_ATTR VkResult VKAPI_CALL LayerAcquireNextImageKHR(
    VkDevice device, VkSwapchainKHR swapchain, uint64_t timeout,
    VkSemaphore semaphore, VkFence fence, uint32_t* pImageIndex) {
  const auto next_fn = next_device_function<PFN_vkAcquireNextImageKHR>(
      device, "vkAcquireNextImageKHR");
  if (next_fn == nullptr) {
    return VK_ERROR_INITIALIZATION_FAILED;
  }
  const VkResult result =
      next_fn(device, swapchain, timeout, semaphore, fence, pImageIndex);
  if ((result == VK_SUCCESS || result == VK_SUBOPTIMAL_KHR) &&
      pImageIndex != nullptr && tracking_enabled()) {
    try {
      g_state.record_acquire_next_image(swapchain_resource_id(swapchain),
                                        *pImageIndex);
    } catch (...) {
      log_error("PerfCattle Vulkan layer: failed to record acquire");
    }
  }
  return result;
}

VKAPI_ATTR VkResult VKAPI_CALL LayerQueueSubmit(
    VkQueue queue, uint32_t submitCount, const VkSubmitInfo* pSubmits,
    VkFence fence) {
  const auto next_fn = next_device_handle_function<PFN_vkQueueSubmit>(
      queue, "vkQueueSubmit");
  if (next_fn == nullptr) {
    return VK_ERROR_INITIALIZATION_FAILED;
  }
  const VkResult result = next_fn(queue, submitCount, pSubmits, fence);
  if (result == VK_SUCCESS && tracking_enabled()) {
    try {
      g_state.record_queue_submit(handle_key(queue), submitCount);
    } catch (...) {
      log_error("PerfCattle Vulkan layer: failed to record submit");
    }
  }
  return result;
}

VKAPI_ATTR VkResult VKAPI_CALL LayerQueuePresentKHR(
    VkQueue queue, const VkPresentInfoKHR* pPresentInfo) {
  const auto next_fn = next_device_handle_function<PFN_vkQueuePresentKHR>(
      queue, "vkQueuePresentKHR");
  if (next_fn == nullptr) {
    return VK_ERROR_INITIALIZATION_FAILED;
  }
  const VkResult result = next_fn(queue, pPresentInfo);
  if ((result == VK_SUCCESS || result == VK_SUBOPTIMAL_KHR) &&
      pPresentInfo != nullptr && pPresentInfo->swapchainCount > 0 &&
      pPresentInfo->pSwapchains != nullptr) {
    try {
      // The Present boundary handles wait_trigger start and cancel. When the
      // capture starts here (or a cancel was observed), this Present is not
      // recorded.
      if (handle_present_boundary() == PresentBoundaryAction::kContinue &&
          tracking_enabled()) {
        const uint32_t image_index =
            pPresentInfo->pImageIndices != nullptr
                ? pPresentInfo->pImageIndices[0]
                : 0u;
        g_state.record_present(
            swapchain_resource_id(pPresentInfo->pSwapchains[0]), image_index);
        bool finished_now = false;
        {
          std::lock_guard<std::mutex> lock(g_mutex);
          if (g_state.capture_complete() && !g_finished_logged) {
            g_finished_logged = true;
            finished_now = true;
          }
        }
        if (finished_now) {
          log_info("PerfCattle Vulkan layer capture finished complete=true");
        }
      }
    } catch (...) {
      log_error("PerfCattle Vulkan layer: failed to record present");
    }
  }
  return result;
}

/* -------------------------------------------------- enumeration exports */

VKAPI_ATTR VkResult VKAPI_CALL LayerEnumerateInstanceLayerProperties(
    uint32_t* pPropertyCount, VkLayerProperties* pProperties) {
  if (pPropertyCount == nullptr) {
    return VK_ERROR_INITIALIZATION_FAILED;
  }
  if (pProperties == nullptr) {
    *pPropertyCount = 1;
    return VK_SUCCESS;
  }
  if (*pPropertyCount == 0) {
    *pPropertyCount = 1;
    return VK_INCOMPLETE;
  }
  VkLayerProperties properties{};
  std::strncpy(properties.layerName, kLayerName,
               sizeof(properties.layerName) - 1);
  std::strncpy(properties.description,
               "PerfCattle Vulkan capture layer (observation only)",
               sizeof(properties.description) - 1);
  properties.implementationVersion = 1;
  properties.specVersion = VK_API_VERSION_1_0;
  pProperties[0] = properties;
  *pPropertyCount = 1;
  return VK_SUCCESS;
}

VKAPI_ATTR VkResult VKAPI_CALL LayerEnumerateInstanceExtensionProperties(
    const char* pLayerName, uint32_t* pPropertyCount,
    VkExtensionProperties* pProperties) {
  if (pLayerName != nullptr && std::strcmp(pLayerName, kLayerName) != 0) {
    return VK_ERROR_LAYER_NOT_PRESENT;
  }
  if (pPropertyCount == nullptr) {
    return VK_ERROR_INITIALIZATION_FAILED;
  }
  *pPropertyCount = 0;
  (void)pProperties;
  return VK_SUCCESS;
}

VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL LayerGetPhysicalDeviceProcAddr(
    VkPhysicalDevice physicalDevice, const char* pName) {
  PFN_GetPhysicalDeviceProcAddr gpdpa = nullptr;
  VkInstance instance = VK_NULL_HANDLE;
  {
    std::lock_guard<std::mutex> lock(g_mutex);
    gpdpa = g_next_gpdpa;
    const auto it = g_physical_devices.find(handle_key(physicalDevice));
    if (it != g_physical_devices.end()) {
      instance = it->second.instance;
    }
    if (instance == VK_NULL_HANDLE) {
      instance = g_last_instance;
    }
  }
  if (gpdpa != nullptr) {
    return gpdpa(physicalDevice, pName);
  }
  if (instance != VK_NULL_HANDLE && pName != nullptr) {
    return lookup_instance_proc(instance, pName);
  }
  return nullptr;
}

VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL LayerGetInstanceProcAddr(VkInstance instance,
                                                      const char* pName) {
  if (pName == nullptr) {
    return nullptr;
  }
  ensure_configured();
  if (std::strcmp(pName, "vkCreateInstance") == 0) {
    return reinterpret_cast<PFN_vkVoidFunction>(LayerCreateInstance);
  }
  if (std::strcmp(pName, "vkGetInstanceProcAddr") == 0) {
    return reinterpret_cast<PFN_vkVoidFunction>(LayerGetInstanceProcAddr);
  }
  if (std::strcmp(pName, "vkGetDeviceProcAddr") == 0) {
    return reinterpret_cast<PFN_vkVoidFunction>(LayerGetDeviceProcAddr);
  }
  if (std::strcmp(pName, "vkEnumerateInstanceLayerProperties") == 0) {
    return reinterpret_cast<PFN_vkVoidFunction>(
        LayerEnumerateInstanceLayerProperties);
  }
  if (std::strcmp(pName, "vkEnumerateInstanceExtensionProperties") == 0) {
    return reinterpret_cast<PFN_vkVoidFunction>(
        LayerEnumerateInstanceExtensionProperties);
  }
  if (std::strcmp(pName, "vkEnumeratePhysicalDevices") == 0) {
    return reinterpret_cast<PFN_vkVoidFunction>(LayerEnumeratePhysicalDevices);
  }
  if (std::strcmp(pName, "vkCreateDevice") == 0) {
    return reinterpret_cast<PFN_vkVoidFunction>(LayerCreateDevice);
  }
  if (instance == VK_NULL_HANDLE) {
    PFN_vkGetInstanceProcAddr gipa = nullptr;
    {
      std::lock_guard<std::mutex> lock(g_mutex);
      gipa = g_next_gipa;
    }
    if (gipa == nullptr) {
      return nullptr;
    }
    return gipa(nullptr, pName);
  }
  // Device-level commands resolved via vkGetInstanceProcAddr(instance, name)
  // must also go through the layer wrappers rather than bypassing them via the
  // driver's instance proc address lookup.
  if (layer_enabled()) {
    if (PFN_vkVoidFunction entry = lookup_layer_device_entry(pName)) {
      return entry;
    }
  }
  return lookup_instance_proc(instance, pName);
}

PFN_vkVoidFunction lookup_layer_device_entry(const char* pName) {
  if (pName == nullptr) {
    return nullptr;
  }
  struct Entry {
    const char* name;
    PFN_vkVoidFunction function;
  };
  static const Entry kEntries[] = {
      {"vkDestroyDevice", reinterpret_cast<PFN_vkVoidFunction>(LayerDestroyDevice)},
      {"vkCreateSwapchainKHR",
       reinterpret_cast<PFN_vkVoidFunction>(LayerCreateSwapchainKHR)},
      {"vkGetSwapchainImagesKHR",
       reinterpret_cast<PFN_vkVoidFunction>(LayerGetSwapchainImagesKHR)},
      {"vkCreateBuffer",
       reinterpret_cast<PFN_vkVoidFunction>(LayerCreateBuffer)},
      {"vkCreateImage", reinterpret_cast<PFN_vkVoidFunction>(LayerCreateImage)},
      {"vkCreateRenderPass",
       reinterpret_cast<PFN_vkVoidFunction>(LayerCreateRenderPass)},
      {"vkCreateFramebuffer",
       reinterpret_cast<PFN_vkVoidFunction>(LayerCreateFramebuffer)},
      {"vkCreateGraphicsPipelines",
       reinterpret_cast<PFN_vkVoidFunction>(LayerCreateGraphicsPipelines)},
      {"vkCreateComputePipelines",
       reinterpret_cast<PFN_vkVoidFunction>(LayerCreateComputePipelines)},
      {"vkBeginCommandBuffer",
       reinterpret_cast<PFN_vkVoidFunction>(LayerBeginCommandBuffer)},
      {"vkResetCommandBuffer",
       reinterpret_cast<PFN_vkVoidFunction>(LayerResetCommandBuffer)},
      {"vkCmdBindPipeline",
       reinterpret_cast<PFN_vkVoidFunction>(LayerCmdBindPipeline)},
      {"vkCmdDraw", reinterpret_cast<PFN_vkVoidFunction>(LayerCmdDraw)},
      {"vkCmdDrawIndexed",
       reinterpret_cast<PFN_vkVoidFunction>(LayerCmdDrawIndexed)},
      {"vkCmdDispatch", reinterpret_cast<PFN_vkVoidFunction>(LayerCmdDispatch)},
      {"vkCmdBeginRenderPass",
       reinterpret_cast<PFN_vkVoidFunction>(LayerCmdBeginRenderPass)},
      {"vkCmdEndRenderPass",
       reinterpret_cast<PFN_vkVoidFunction>(LayerCmdEndRenderPass)},
      {"vkAcquireNextImageKHR",
       reinterpret_cast<PFN_vkVoidFunction>(LayerAcquireNextImageKHR)},
      {"vkQueueSubmit", reinterpret_cast<PFN_vkVoidFunction>(LayerQueueSubmit)},
      {"vkQueuePresentKHR",
       reinterpret_cast<PFN_vkVoidFunction>(LayerQueuePresentKHR)},
  };
  for (const Entry& entry : kEntries) {
    if (std::strcmp(pName, entry.name) == 0) {
      return entry.function;
    }
  }
  return nullptr;
}

VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL LayerGetDeviceProcAddr(VkDevice device,
                                                    const char* pName) {
  if (pName == nullptr) {
    return nullptr;
  }
  ensure_configured();
  if (std::strcmp(pName, "vkGetDeviceProcAddr") == 0) {
    return reinterpret_cast<PFN_vkVoidFunction>(LayerGetDeviceProcAddr);
  }
  if (std::strcmp(pName, "vkGetInstanceProcAddr") == 0) {
    return reinterpret_cast<PFN_vkVoidFunction>(LayerGetInstanceProcAddr);
  }
  if (!layer_enabled()) {
    return lookup_device_proc(device, pName);
  }
  if (PFN_vkVoidFunction entry = lookup_layer_device_entry(pName)) {
    return entry;
  }
  return lookup_device_proc(device, pName);
}

}  // namespace

/* ====================================================== exported symbols */

static_assert(VK_SUCCESS == perfcattle::vk_negotiate::kResultSuccess,
              "VkResult success value mismatch");
static_assert(VK_ERROR_INITIALIZATION_FAILED ==
                  perfcattle::vk_negotiate::kResultErrorInitializationFailed,
              "VkResult error value mismatch");
using PerfCattleNegotiateLayerInterface =
    perfcattle::vk_negotiate::NegotiateLayerInterface;

#if defined(__GNUC__) || defined(__clang__)
#define PC_VK_LAYER_EXPORT __attribute__((visibility("default")))
#elif defined(_WIN32)
#define PC_VK_LAYER_EXPORT __declspec(dllexport)
#else
#define PC_VK_LAYER_EXPORT
#endif

extern "C" {

PC_VK_LAYER_EXPORT VKAPI_ATTR VkResult VKAPI_CALL
vkEnumerateInstanceLayerProperties(
    uint32_t* pPropertyCount, VkLayerProperties* pProperties) {
  return LayerEnumerateInstanceLayerProperties(pPropertyCount, pProperties);
}

PC_VK_LAYER_EXPORT VKAPI_ATTR VkResult VKAPI_CALL
vkEnumerateInstanceExtensionProperties(
    const char* pLayerName, uint32_t* pPropertyCount,
    VkExtensionProperties* pProperties) {
  return LayerEnumerateInstanceExtensionProperties(pLayerName, pPropertyCount,
                                                   pProperties);
}

/* Legacy device-layer enumeration is still called by Android's layer
 * discovery (AddLayerLibrary) for each library it loads; without this export
 * the loader dereferences a null function pointer. */
PC_VK_LAYER_EXPORT VKAPI_ATTR VkResult VKAPI_CALL
vkEnumerateDeviceLayerProperties(VkPhysicalDevice physicalDevice,
                                 uint32_t* pPropertyCount,
                                 VkLayerProperties* pProperties) {
  (void)physicalDevice;
  return LayerEnumerateInstanceLayerProperties(pPropertyCount, pProperties);
}

PC_VK_LAYER_EXPORT VKAPI_ATTR VkResult VKAPI_CALL
vkEnumerateDeviceExtensionProperties(VkPhysicalDevice physicalDevice,
                                     const char* pLayerName,
                                     uint32_t* pPropertyCount,
                                     VkExtensionProperties* pProperties) {
  (void)physicalDevice;
  (void)pProperties;
  if (pLayerName != nullptr && std::strcmp(pLayerName, kLayerName) != 0) {
    return VK_ERROR_LAYER_NOT_PRESENT;
  }
  if (pPropertyCount == nullptr) {
    return VK_ERROR_INITIALIZATION_FAILED;
  }
  *pPropertyCount = 0;
  return VK_SUCCESS;
}

PC_VK_LAYER_EXPORT VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL vkGetInstanceProcAddr(
    VkInstance instance, const char* pName) {
  return LayerGetInstanceProcAddr(instance, pName);
}

PC_VK_LAYER_EXPORT VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL vkGetDeviceProcAddr(
    VkDevice device, const char* pName) {
  return LayerGetDeviceProcAddr(device, pName);
}

PC_VK_LAYER_EXPORT VKAPI_ATTR VkResult VKAPI_CALL
vkNegotiateLoaderLayerInterfaceVersion(
    PerfCattleNegotiateLayerInterface* pVersionStruct) {
  const int32_t result = perfcattle::vk_negotiate::Negotiate(
      pVersionStruct,
      reinterpret_cast<perfcattle::vk_negotiate::GetInstanceProcAddrFn>(
          &LayerGetInstanceProcAddr),
      reinterpret_cast<perfcattle::vk_negotiate::GetDeviceProcAddrFn>(
          &LayerGetDeviceProcAddr),
      reinterpret_cast<
          perfcattle::vk_negotiate::GetPhysicalDeviceProcAddrFn>(
          &LayerGetPhysicalDeviceProcAddr));
  return static_cast<VkResult>(result);
}

}  // extern "C"
