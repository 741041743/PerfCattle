/* Minimal Vulkan NativeActivity used to validate the PerfCattle Android
 * Vulkan capture layer end-to-end. It creates a swapchain, a triangle
 * pipeline with a vertex buffer, clears + draws a triangle for ~60 frames,
 * presents each frame and then exits cleanly.
 *
 * Package: com.perfcattle.vulkantest
 * Library: libgputest.so
 */

#define VK_USE_PLATFORM_ANDROID_KHR

#include <android/log.h>
#include <android_native_app_glue.h>
#include <sys/system_properties.h>
#include <vulkan/vulkan.h>
#include <vulkan/vulkan_android.h>

#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <vector>

#include "shaders_spv.h"

namespace {

constexpr const char* kLogTag = "PerfCattleVkTest";
constexpr int kMaxFrames = 60;
constexpr int kMaxTestFrames = 600;

/* Optional app-only property debug.perfcattle.test_frames overrides the frame
 * limit (clamped 1..600) so wait-trigger/cancel tests can keep the app alive
 * longer. Unset/invalid keeps the fast default. */
int read_frame_limit() {
  char buffer[PROP_VALUE_MAX] = {};
  const int length =
      __system_property_get("debug.perfcattle.test_frames", buffer);
  if (length <= 0) {
    return kMaxFrames;
  }
  const int value = std::atoi(buffer);
  if (value <= 0) {
    return kMaxFrames;
  }
  return value > kMaxTestFrames ? kMaxTestFrames : value;
}

void log_info(const char* message) {
  __android_log_print(ANDROID_LOG_INFO, kLogTag, "%s", message);
}

void log_error(const char* message) {
  __android_log_print(ANDROID_LOG_ERROR, kLogTag, "%s", message);
}

struct VulkanState {
  bool initialized = false;
  bool window_ready = false;
  bool failed = false;
  bool needs_recreate = false;
  bool exiting = false;
  int frame_count = 0;

  VkInstance instance = VK_NULL_HANDLE;
  VkSurfaceKHR surface = VK_NULL_HANDLE;
  VkPhysicalDevice physical_device = VK_NULL_HANDLE;
  VkPhysicalDeviceMemoryProperties memory_properties{};
  uint32_t queue_family = 0;
  VkDevice device = VK_NULL_HANDLE;
  VkQueue queue = VK_NULL_HANDLE;

  VkFormat format = VK_FORMAT_B8G8R8A8_UNORM;
  VkColorSpaceKHR color_space = VK_COLOR_SPACE_SRGB_NONLINEAR_KHR;
  VkExtent2D extent{0, 0};
  VkSwapchainKHR swapchain = VK_NULL_HANDLE;
  std::vector<VkImage> images;
  std::vector<VkImageView> image_views;
  std::vector<VkFramebuffer> framebuffers;

  VkRenderPass render_pass = VK_NULL_HANDLE;
  VkPipelineLayout pipeline_layout = VK_NULL_HANDLE;
  VkPipeline pipeline = VK_NULL_HANDLE;
  VkShaderModule vert_module = VK_NULL_HANDLE;
  VkShaderModule frag_module = VK_NULL_HANDLE;

  VkCommandPool command_pool = VK_NULL_HANDLE;
  VkCommandBuffer command_buffer = VK_NULL_HANDLE;
  VkSemaphore image_available = VK_NULL_HANDLE;
  VkSemaphore render_finished = VK_NULL_HANDLE;
  VkFence in_flight = VK_NULL_HANDLE;

  VkBuffer vertex_buffer = VK_NULL_HANDLE;
  VkDeviceMemory vertex_memory = VK_NULL_HANDLE;
};

VkShaderModule create_shader_module(VkDevice device, const uint32_t* code,
                                    size_t word_count) {
  VkShaderModuleCreateInfo create_info{};
  create_info.sType = VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO;
  create_info.codeSize = word_count * sizeof(uint32_t);
  create_info.pCode = code;
  VkShaderModule module = VK_NULL_HANDLE;
  const VkResult result =
      vkCreateShaderModule(device, &create_info, nullptr, &module);
  if (result != VK_SUCCESS) {
    log_error("vkCreateShaderModule failed");
    return VK_NULL_HANDLE;
  }
  return module;
}

bool create_instance(VulkanState& state) {
  const char* extensions[] = {
      VK_KHR_SURFACE_EXTENSION_NAME,
      VK_KHR_ANDROID_SURFACE_EXTENSION_NAME,
  };
  VkApplicationInfo app_info{};
  app_info.sType = VK_STRUCTURE_TYPE_APPLICATION_INFO;
  app_info.pApplicationName = "PerfCattleVulkanTest";
  app_info.applicationVersion = 1;
  app_info.pEngineName = "PerfCattleTest";
  app_info.engineVersion = 1;
  app_info.apiVersion = VK_API_VERSION_1_0;

  VkInstanceCreateInfo create_info{};
  create_info.sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO;
  create_info.pApplicationInfo = &app_info;
  create_info.enabledExtensionCount =
      static_cast<uint32_t>(sizeof(extensions) / sizeof(extensions[0]));
  create_info.ppEnabledExtensionNames = extensions;

  const VkResult result =
      vkCreateInstance(&create_info, nullptr, &state.instance);
  if (result != VK_SUCCESS) {
    log_error("vkCreateInstance failed");
    return false;
  }
  return true;
}

bool create_surface(VulkanState& state, ANativeWindow* window) {
  VkAndroidSurfaceCreateInfoKHR create_info{};
  create_info.sType = VK_STRUCTURE_TYPE_ANDROID_SURFACE_CREATE_INFO_KHR;
  create_info.window = window;
  const VkResult result = vkCreateAndroidSurfaceKHR(
      state.instance, &create_info, nullptr, &state.surface);
  if (result != VK_SUCCESS) {
    log_error("vkCreateAndroidSurfaceKHR failed");
    return false;
  }
  return true;
}

bool pick_physical_device(VulkanState& state) {
  uint32_t device_count = 0;
  if (vkEnumeratePhysicalDevices(state.instance, &device_count, nullptr) !=
          VK_SUCCESS ||
      device_count == 0) {
    log_error("no Vulkan physical devices");
    return false;
  }
  std::vector<VkPhysicalDevice> devices(device_count);
  if (vkEnumeratePhysicalDevices(state.instance, &device_count,
                                 devices.data()) != VK_SUCCESS) {
    log_error("vkEnumeratePhysicalDevices failed");
    return false;
  }

  for (VkPhysicalDevice device : devices) {
    uint32_t extension_count = 0;
    vkEnumerateDeviceExtensionProperties(device, nullptr, &extension_count,
                                         nullptr);
    std::vector<VkExtensionProperties> extensions(extension_count);
    vkEnumerateDeviceExtensionProperties(device, nullptr, &extension_count,
                                         extensions.data());
    bool has_swapchain = false;
    for (const VkExtensionProperties& extension : extensions) {
      if (std::strcmp(extension.extensionName,
                      VK_KHR_SWAPCHAIN_EXTENSION_NAME) == 0) {
        has_swapchain = true;
        break;
      }
    }
    if (!has_swapchain) {
      continue;
    }

    uint32_t family_count = 0;
    vkGetPhysicalDeviceQueueFamilyProperties(device, &family_count, nullptr);
    std::vector<VkQueueFamilyProperties> families(family_count);
    vkGetPhysicalDeviceQueueFamilyProperties(device, &family_count,
                                             families.data());
    for (uint32_t i = 0; i < family_count; ++i) {
      if ((families[i].queueFlags & VK_QUEUE_GRAPHICS_BIT) == 0) {
        continue;
      }
      VkBool32 present_supported = VK_FALSE;
      vkGetPhysicalDeviceSurfaceSupportKHR(device, i, state.surface,
                                           &present_supported);
      if (present_supported == VK_TRUE) {
        state.physical_device = device;
        state.queue_family = i;
        break;
      }
    }
    if (state.physical_device != VK_NULL_HANDLE) {
      break;
    }
  }
  if (state.physical_device == VK_NULL_HANDLE) {
    log_error("no suitable Vulkan physical device/queue family");
    return false;
  }

  VkPhysicalDeviceProperties properties{};
  vkGetPhysicalDeviceProperties(state.physical_device, &properties);
  __android_log_print(ANDROID_LOG_INFO, kLogTag, "Using GPU: %s",
                      properties.deviceName);
  vkGetPhysicalDeviceMemoryProperties(state.physical_device,
                                      &state.memory_properties);

  // Pick surface format.
  uint32_t format_count = 0;
  vkGetPhysicalDeviceSurfaceFormatsKHR(state.physical_device, state.surface,
                                       &format_count, nullptr);
  if (format_count == 0) {
    log_error("surface has no formats");
    return false;
  }
  std::vector<VkSurfaceFormatKHR> formats(format_count);
  vkGetPhysicalDeviceSurfaceFormatsKHR(state.physical_device, state.surface,
                                       &format_count, formats.data());
  state.format = formats[0].format;
  state.color_space = formats[0].colorSpace;
  if (format_count == 1 && formats[0].format == VK_FORMAT_UNDEFINED) {
    state.format = VK_FORMAT_R8G8B8A8_UNORM;
    state.color_space = VK_COLOR_SPACE_SRGB_NONLINEAR_KHR;
  } else {
    for (const VkSurfaceFormatKHR& candidate : formats) {
      if ((candidate.format == VK_FORMAT_B8G8R8A8_UNORM ||
           candidate.format == VK_FORMAT_R8G8B8A8_UNORM) &&
          candidate.colorSpace == VK_COLOR_SPACE_SRGB_NONLINEAR_KHR) {
        state.format = candidate.format;
        state.color_space = candidate.colorSpace;
        break;
      }
    }
  }
  return true;
}

bool create_device(VulkanState& state) {
  const float priority = 1.0f;
  VkDeviceQueueCreateInfo queue_info{};
  queue_info.sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO;
  queue_info.queueFamilyIndex = state.queue_family;
  queue_info.queueCount = 1;
  queue_info.pQueuePriorities = &priority;

  const char* extensions[] = {VK_KHR_SWAPCHAIN_EXTENSION_NAME};
  VkDeviceCreateInfo create_info{};
  create_info.sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO;
  create_info.queueCreateInfoCount = 1;
  create_info.pQueueCreateInfos = &queue_info;
  create_info.enabledExtensionCount = 1;
  create_info.ppEnabledExtensionNames = extensions;

  const VkResult result =
      vkCreateDevice(state.physical_device, &create_info, nullptr, &state.device);
  if (result != VK_SUCCESS) {
    log_error("vkCreateDevice failed");
    return false;
  }
  vkGetDeviceQueue(state.device, state.queue_family, 0, &state.queue);
  return true;
}

VkExtent2D choose_extent(VulkanState& state, ANativeWindow* window) {
  VkSurfaceCapabilitiesKHR caps{};
  vkGetPhysicalDeviceSurfaceCapabilitiesKHR(state.physical_device,
                                            state.surface, &caps);
  if (caps.currentExtent.width != 0xFFFFFFFFu) {
    return caps.currentExtent;
  }
  VkExtent2D extent{};
  extent.width = static_cast<uint32_t>(ANativeWindow_getWidth(window));
  extent.height = static_cast<uint32_t>(ANativeWindow_getHeight(window));
  if (extent.width == 0) {
    extent.width = 720;
  }
  if (extent.height == 0) {
    extent.height = 1280;
  }
  if (extent.width < caps.minImageExtent.width) {
    extent.width = caps.minImageExtent.width;
  }
  if (extent.width > caps.maxImageExtent.width) {
    extent.width = caps.maxImageExtent.width;
  }
  if (extent.height < caps.minImageExtent.height) {
    extent.height = caps.minImageExtent.height;
  }
  if (extent.height > caps.maxImageExtent.height) {
    extent.height = caps.maxImageExtent.height;
  }
  return extent;
}

bool create_swapchain(VulkanState& state, ANativeWindow* window) {
  VkSurfaceCapabilitiesKHR caps{};
  vkGetPhysicalDeviceSurfaceCapabilitiesKHR(state.physical_device,
                                            state.surface, &caps);
  state.extent = choose_extent(state, window);
  if (state.extent.width == 0 || state.extent.height == 0) {
    log_error("swapchain extent is zero");
    return false;
  }
  uint32_t image_count = caps.minImageCount + 1;
  if (caps.maxImageCount > 0 && image_count > caps.maxImageCount) {
    image_count = caps.maxImageCount;
  }

  VkSurfaceTransformFlagBitsKHR transform =
      (caps.supportedTransforms & VK_SURFACE_TRANSFORM_IDENTITY_BIT_KHR) != 0
          ? VK_SURFACE_TRANSFORM_IDENTITY_BIT_KHR
          : caps.currentTransform;
  VkCompositeAlphaFlagBitsKHR composite_alpha = VK_COMPOSITE_ALPHA_OPAQUE_BIT_KHR;
  if ((caps.supportedCompositeAlpha & VK_COMPOSITE_ALPHA_OPAQUE_BIT_KHR) == 0) {
    const VkCompositeAlphaFlagBitsKHR candidates[] = {
        VK_COMPOSITE_ALPHA_PRE_MULTIPLIED_BIT_KHR,
        VK_COMPOSITE_ALPHA_POST_MULTIPLIED_BIT_KHR,
        VK_COMPOSITE_ALPHA_INHERIT_BIT_KHR,
    };
    for (VkCompositeAlphaFlagBitsKHR candidate : candidates) {
      if ((caps.supportedCompositeAlpha & candidate) != 0) {
        composite_alpha = candidate;
        break;
      }
    }
  }

  VkSwapchainCreateInfoKHR create_info{};
  create_info.sType = VK_STRUCTURE_TYPE_SWAPCHAIN_CREATE_INFO_KHR;
  create_info.surface = state.surface;
  create_info.minImageCount = image_count;
  create_info.imageFormat = state.format;
  create_info.imageColorSpace = state.color_space;
  create_info.imageExtent = state.extent;
  create_info.imageArrayLayers = 1;
  create_info.imageUsage = VK_IMAGE_USAGE_COLOR_ATTACHMENT_BIT;
  create_info.imageSharingMode = VK_SHARING_MODE_EXCLUSIVE;
  create_info.preTransform = transform;
  create_info.compositeAlpha = composite_alpha;
  create_info.presentMode = VK_PRESENT_MODE_FIFO_KHR;
  create_info.clipped = VK_TRUE;
  create_info.oldSwapchain = VK_NULL_HANDLE;

  const VkResult result = vkCreateSwapchainKHR(state.device, &create_info,
                                               nullptr, &state.swapchain);
  if (result != VK_SUCCESS) {
    log_error("vkCreateSwapchainKHR failed");
    return false;
  }

  uint32_t actual_count = 0;
  vkGetSwapchainImagesKHR(state.device, state.swapchain, &actual_count,
                          nullptr);
  state.images.resize(actual_count);
  vkGetSwapchainImagesKHR(state.device, state.swapchain, &actual_count,
                          state.images.data());
  state.image_views.assign(actual_count, VK_NULL_HANDLE);
  for (uint32_t i = 0; i < actual_count; ++i) {
    VkImageViewCreateInfo view_info{};
    view_info.sType = VK_STRUCTURE_TYPE_IMAGE_VIEW_CREATE_INFO;
    view_info.image = state.images[i];
    view_info.viewType = VK_IMAGE_VIEW_TYPE_2D;
    view_info.format = state.format;
    view_info.components.r = VK_COMPONENT_SWIZZLE_IDENTITY;
    view_info.components.g = VK_COMPONENT_SWIZZLE_IDENTITY;
    view_info.components.b = VK_COMPONENT_SWIZZLE_IDENTITY;
    view_info.components.a = VK_COMPONENT_SWIZZLE_IDENTITY;
    view_info.subresourceRange.aspectMask = VK_IMAGE_ASPECT_COLOR_BIT;
    view_info.subresourceRange.baseMipLevel = 0;
    view_info.subresourceRange.levelCount = 1;
    view_info.subresourceRange.baseArrayLayer = 0;
    view_info.subresourceRange.layerCount = 1;
    if (vkCreateImageView(state.device, &view_info, nullptr,
                          &state.image_views[i]) != VK_SUCCESS) {
      log_error("vkCreateImageView failed");
      return false;
    }
  }
  return true;
}

bool create_render_pass(VulkanState& state) {
  VkAttachmentDescription attachment{};
  attachment.format = state.format;
  attachment.samples = VK_SAMPLE_COUNT_1_BIT;
  attachment.loadOp = VK_ATTACHMENT_LOAD_OP_CLEAR;
  attachment.storeOp = VK_ATTACHMENT_STORE_OP_STORE;
  attachment.stencilLoadOp = VK_ATTACHMENT_LOAD_OP_DONT_CARE;
  attachment.stencilStoreOp = VK_ATTACHMENT_STORE_OP_DONT_CARE;
  attachment.initialLayout = VK_IMAGE_LAYOUT_UNDEFINED;
  attachment.finalLayout = VK_IMAGE_LAYOUT_PRESENT_SRC_KHR;

  VkAttachmentReference color_ref{};
  color_ref.attachment = 0;
  color_ref.layout = VK_IMAGE_LAYOUT_COLOR_ATTACHMENT_OPTIMAL;

  VkSubpassDescription subpass{};
  subpass.pipelineBindPoint = VK_PIPELINE_BIND_POINT_GRAPHICS;
  subpass.colorAttachmentCount = 1;
  subpass.pColorAttachments = &color_ref;

  VkSubpassDependency dependency{};
  dependency.srcSubpass = VK_SUBPASS_EXTERNAL;
  dependency.dstSubpass = 0;
  dependency.srcStageMask = VK_PIPELINE_STAGE_COLOR_ATTACHMENT_OUTPUT_BIT;
  dependency.srcAccessMask = 0;
  dependency.dstStageMask = VK_PIPELINE_STAGE_COLOR_ATTACHMENT_OUTPUT_BIT;
  dependency.dstAccessMask = VK_ACCESS_COLOR_ATTACHMENT_WRITE_BIT;

  VkRenderPassCreateInfo create_info{};
  create_info.sType = VK_STRUCTURE_TYPE_RENDER_PASS_CREATE_INFO;
  create_info.attachmentCount = 1;
  create_info.pAttachments = &attachment;
  create_info.subpassCount = 1;
  create_info.pSubpasses = &subpass;
  create_info.dependencyCount = 1;
  create_info.pDependencies = &dependency;
  const VkResult result =
      vkCreateRenderPass(state.device, &create_info, nullptr, &state.render_pass);
  if (result != VK_SUCCESS) {
    log_error("vkCreateRenderPass failed");
    return false;
  }
  return true;
}

bool create_framebuffers(VulkanState& state) {
  state.framebuffers.assign(state.image_views.size(), VK_NULL_HANDLE);
  for (size_t i = 0; i < state.image_views.size(); ++i) {
    VkFramebufferCreateInfo create_info{};
    create_info.sType = VK_STRUCTURE_TYPE_FRAMEBUFFER_CREATE_INFO;
    create_info.renderPass = state.render_pass;
    create_info.attachmentCount = 1;
    create_info.pAttachments = &state.image_views[i];
    create_info.width = state.extent.width;
    create_info.height = state.extent.height;
    create_info.layers = 1;
    if (vkCreateFramebuffer(state.device, &create_info, nullptr,
                            &state.framebuffers[i]) != VK_SUCCESS) {
      log_error("vkCreateFramebuffer failed");
      return false;
    }
  }
  return true;
}

bool create_pipeline(VulkanState& state) {
  state.vert_module = create_shader_module(
      state.device, kTriangleVertSpv,
      sizeof(kTriangleVertSpv) / sizeof(kTriangleVertSpv[0]));
  state.frag_module = create_shader_module(
      state.device, kTriangleFragSpv,
      sizeof(kTriangleFragSpv) / sizeof(kTriangleFragSpv[0]));
  if (state.vert_module == VK_NULL_HANDLE ||
      state.frag_module == VK_NULL_HANDLE) {
    return false;
  }

  VkPipelineShaderStageCreateInfo stages[2]{};
  stages[0].sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO;
  stages[0].stage = VK_SHADER_STAGE_VERTEX_BIT;
  stages[0].module = state.vert_module;
  stages[0].pName = "main";
  stages[1].sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO;
  stages[1].stage = VK_SHADER_STAGE_FRAGMENT_BIT;
  stages[1].module = state.frag_module;
  stages[1].pName = "main";

  VkVertexInputBindingDescription binding{};
  binding.binding = 0;
  binding.stride = 2 * sizeof(float);
  binding.inputRate = VK_VERTEX_INPUT_RATE_VERTEX;

  VkVertexInputAttributeDescription attribute{};
  attribute.location = 0;
  attribute.binding = 0;
  attribute.format = VK_FORMAT_R32G32_SFLOAT;
  attribute.offset = 0;

  VkPipelineVertexInputStateCreateInfo vertex_input{};
  vertex_input.sType =
      VK_STRUCTURE_TYPE_PIPELINE_VERTEX_INPUT_STATE_CREATE_INFO;
  vertex_input.vertexBindingDescriptionCount = 1;
  vertex_input.pVertexBindingDescriptions = &binding;
  vertex_input.vertexAttributeDescriptionCount = 1;
  vertex_input.pVertexAttributeDescriptions = &attribute;

  VkPipelineInputAssemblyStateCreateInfo input_assembly{};
  input_assembly.sType =
      VK_STRUCTURE_TYPE_PIPELINE_INPUT_ASSEMBLY_STATE_CREATE_INFO;
  input_assembly.topology = VK_PRIMITIVE_TOPOLOGY_TRIANGLE_LIST;
  input_assembly.primitiveRestartEnable = VK_FALSE;

  VkPipelineViewportStateCreateInfo viewport_state{};
  viewport_state.sType = VK_STRUCTURE_TYPE_PIPELINE_VIEWPORT_STATE_CREATE_INFO;
  viewport_state.viewportCount = 1;
  viewport_state.scissorCount = 1;

  VkPipelineRasterizationStateCreateInfo raster{};
  raster.sType = VK_STRUCTURE_TYPE_PIPELINE_RASTERIZATION_STATE_CREATE_INFO;
  raster.depthClampEnable = VK_FALSE;
  raster.rasterizerDiscardEnable = VK_FALSE;
  raster.polygonMode = VK_POLYGON_MODE_FILL;
  raster.cullMode = VK_CULL_MODE_NONE;
  raster.frontFace = VK_FRONT_FACE_CLOCKWISE;
  raster.depthBiasEnable = VK_FALSE;
  raster.lineWidth = 1.0f;

  VkPipelineMultisampleStateCreateInfo multisample{};
  multisample.sType =
      VK_STRUCTURE_TYPE_PIPELINE_MULTISAMPLE_STATE_CREATE_INFO;
  multisample.rasterizationSamples = VK_SAMPLE_COUNT_1_BIT;
  multisample.sampleShadingEnable = VK_FALSE;

  VkPipelineColorBlendAttachmentState blend_attachment{};
  blend_attachment.colorWriteMask =
      VK_COLOR_COMPONENT_R_BIT | VK_COLOR_COMPONENT_G_BIT |
      VK_COLOR_COMPONENT_B_BIT | VK_COLOR_COMPONENT_A_BIT;
  blend_attachment.blendEnable = VK_FALSE;

  VkPipelineColorBlendStateCreateInfo color_blend{};
  color_blend.sType = VK_STRUCTURE_TYPE_PIPELINE_COLOR_BLEND_STATE_CREATE_INFO;
  color_blend.logicOpEnable = VK_FALSE;
  color_blend.attachmentCount = 1;
  color_blend.pAttachments = &blend_attachment;

  const VkDynamicState dynamic_states[] = {VK_DYNAMIC_STATE_VIEWPORT,
                                           VK_DYNAMIC_STATE_SCISSOR};
  VkPipelineDynamicStateCreateInfo dynamic_state{};
  dynamic_state.sType = VK_STRUCTURE_TYPE_PIPELINE_DYNAMIC_STATE_CREATE_INFO;
  dynamic_state.dynamicStateCount = 2;
  dynamic_state.pDynamicStates = dynamic_states;

  VkPipelineLayoutCreateInfo layout_info{};
  layout_info.sType = VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO;
  if (vkCreatePipelineLayout(state.device, &layout_info, nullptr,
                             &state.pipeline_layout) != VK_SUCCESS) {
    log_error("vkCreatePipelineLayout failed");
    return false;
  }

  VkGraphicsPipelineCreateInfo create_info{};
  create_info.sType = VK_STRUCTURE_TYPE_GRAPHICS_PIPELINE_CREATE_INFO;
  create_info.stageCount = 2;
  create_info.pStages = stages;
  create_info.pVertexInputState = &vertex_input;
  create_info.pInputAssemblyState = &input_assembly;
  create_info.pViewportState = &viewport_state;
  create_info.pRasterizationState = &raster;
  create_info.pMultisampleState = &multisample;
  create_info.pColorBlendState = &color_blend;
  create_info.pDynamicState = &dynamic_state;
  create_info.layout = state.pipeline_layout;
  create_info.renderPass = state.render_pass;
  create_info.subpass = 0;

  const VkResult result = vkCreateGraphicsPipelines(
      state.device, VK_NULL_HANDLE, 1, &create_info, nullptr, &state.pipeline);
  if (result != VK_SUCCESS) {
    log_error("vkCreateGraphicsPipelines failed");
    return false;
  }
  return true;
}

bool create_vertex_buffer(VulkanState& state) {
  const float vertices[] = {
      0.0f,  -0.6f,
      0.6f,  0.6f,
      -0.6f, 0.6f,
  };
  VkBufferCreateInfo buffer_info{};
  buffer_info.sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO;
  buffer_info.size = sizeof(vertices);
  buffer_info.usage = VK_BUFFER_USAGE_VERTEX_BUFFER_BIT;
  buffer_info.sharingMode = VK_SHARING_MODE_EXCLUSIVE;
  if (vkCreateBuffer(state.device, &buffer_info, nullptr,
                     &state.vertex_buffer) != VK_SUCCESS) {
    log_error("vkCreateBuffer failed");
    return false;
  }

  VkMemoryRequirements requirements{};
  vkGetBufferMemoryRequirements(state.device, state.vertex_buffer,
                                &requirements);
  uint32_t memory_type = UINT32_MAX;
  for (uint32_t i = 0; i < state.memory_properties.memoryTypeCount; ++i) {
    const VkMemoryType& type = state.memory_properties.memoryTypes[i];
    if ((requirements.memoryTypeBits & (1u << i)) != 0 &&
        (type.propertyFlags & VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT) != 0 &&
        (type.propertyFlags & VK_MEMORY_PROPERTY_HOST_COHERENT_BIT) != 0) {
      memory_type = i;
      break;
    }
  }
  if (memory_type == UINT32_MAX) {
    log_error("no host visible coherent memory type for vertex buffer");
    return false;
  }

  VkMemoryAllocateInfo allocate_info{};
  allocate_info.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO;
  allocate_info.allocationSize = requirements.size;
  allocate_info.memoryTypeIndex = memory_type;
  if (vkAllocateMemory(state.device, &allocate_info, nullptr,
                       &state.vertex_memory) != VK_SUCCESS) {
    log_error("vkAllocateMemory failed");
    return false;
  }
  if (vkBindBufferMemory(state.device, state.vertex_buffer,
                         state.vertex_memory, 0) != VK_SUCCESS) {
    log_error("vkBindBufferMemory failed");
    return false;
  }
  void* mapped = nullptr;
  if (vkMapMemory(state.device, state.vertex_memory, 0, sizeof(vertices), 0,
                  &mapped) != VK_SUCCESS) {
    log_error("vkMapMemory failed");
    return false;
  }
  std::memcpy(mapped, vertices, sizeof(vertices));
  vkUnmapMemory(state.device, state.vertex_memory);
  return true;
}

bool create_commands_and_sync(VulkanState& state) {
  VkCommandPoolCreateInfo pool_info{};
  pool_info.sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO;
  pool_info.flags = VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT;
  pool_info.queueFamilyIndex = state.queue_family;
  if (vkCreateCommandPool(state.device, &pool_info, nullptr,
                          &state.command_pool) != VK_SUCCESS) {
    log_error("vkCreateCommandPool failed");
    return false;
  }
  VkCommandBufferAllocateInfo alloc_info{};
  alloc_info.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO;
  alloc_info.commandPool = state.command_pool;
  alloc_info.level = VK_COMMAND_BUFFER_LEVEL_PRIMARY;
  alloc_info.commandBufferCount = 1;
  if (vkAllocateCommandBuffers(state.device, &alloc_info,
                               &state.command_buffer) != VK_SUCCESS) {
    log_error("vkAllocateCommandBuffers failed");
    return false;
  }

  VkSemaphoreCreateInfo semaphore_info{};
  semaphore_info.sType = VK_STRUCTURE_TYPE_SEMAPHORE_CREATE_INFO;
  if (vkCreateSemaphore(state.device, &semaphore_info, nullptr,
                        &state.image_available) != VK_SUCCESS ||
      vkCreateSemaphore(state.device, &semaphore_info, nullptr,
                        &state.render_finished) != VK_SUCCESS) {
    log_error("vkCreateSemaphore failed");
    return false;
  }
  VkFenceCreateInfo fence_info{};
  fence_info.sType = VK_STRUCTURE_TYPE_FENCE_CREATE_INFO;
  fence_info.flags = VK_FENCE_CREATE_SIGNALED_BIT;
  if (vkCreateFence(state.device, &fence_info, nullptr, &state.in_flight) !=
      VK_SUCCESS) {
    log_error("vkCreateFence failed");
    return false;
  }
  return true;
}

bool recreate_swapchain(VulkanState& state, ANativeWindow* window) {
  if (vkDeviceWaitIdle(state.device) != VK_SUCCESS) {
    log_error("vkDeviceWaitIdle failed during swapchain recreation");
    return false;
  }
  for (VkFramebuffer framebuffer : state.framebuffers) {
    if (framebuffer != VK_NULL_HANDLE) {
      vkDestroyFramebuffer(state.device, framebuffer, nullptr);
    }
  }
  state.framebuffers.clear();
  for (VkImageView view : state.image_views) {
    if (view != VK_NULL_HANDLE) {
      vkDestroyImageView(state.device, view, nullptr);
    }
  }
  state.image_views.clear();
  state.images.clear();
  if (state.swapchain != VK_NULL_HANDLE) {
    vkDestroySwapchainKHR(state.device, state.swapchain, nullptr);
    state.swapchain = VK_NULL_HANDLE;
  }
  if (!create_swapchain(state, window)) {
    return false;
  }
  return create_framebuffers(state);
}

bool initialize_vulkan(VulkanState& state, ANativeWindow* window) {
  if (!create_instance(state)) {
    return false;
  }
  if (!create_surface(state, window)) {
    return false;
  }
  if (!pick_physical_device(state)) {
    return false;
  }
  if (!create_device(state)) {
    return false;
  }
  if (!create_swapchain(state, window)) {
    return false;
  }
  if (!create_render_pass(state)) {
    return false;
  }
  if (!create_framebuffers(state)) {
    return false;
  }
  if (!create_pipeline(state)) {
    return false;
  }
  if (!create_vertex_buffer(state)) {
    return false;
  }
  if (!create_commands_and_sync(state)) {
    return false;
  }
  log_info("Vulkan initialized");
  return true;
}

bool draw_frame(VulkanState& state, ANativeWindow* window) {
  if (state.needs_recreate) {
    state.needs_recreate = false;
    if (!recreate_swapchain(state, window)) {
      return false;
    }
  }
  if (vkWaitForFences(state.device, 1, &state.in_flight, VK_TRUE, UINT64_MAX) !=
      VK_SUCCESS) {
    log_error("vkWaitForFences failed");
    return false;
  }

  uint32_t image_index = 0;
  VkResult result = vkAcquireNextImageKHR(
      state.device, state.swapchain, UINT64_MAX, state.image_available,
      VK_NULL_HANDLE, &image_index);
  if (result == VK_ERROR_OUT_OF_DATE_KHR) {
    return recreate_swapchain(state, window);
  }
  if (result != VK_SUCCESS && result != VK_SUBOPTIMAL_KHR) {
    log_error("vkAcquireNextImageKHR failed");
    return false;
  }
  if (result == VK_SUBOPTIMAL_KHR) {
    state.needs_recreate = true;
  }
  if (image_index >= state.framebuffers.size()) {
    log_error("swapchain image index out of range");
    return false;
  }

  if (vkResetFences(state.device, 1, &state.in_flight) != VK_SUCCESS ||
      vkResetCommandBuffer(state.command_buffer, 0) != VK_SUCCESS) {
    log_error("failed to reset fence/command buffer");
    return false;
  }

  VkCommandBufferBeginInfo begin_info{};
  begin_info.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO;
  begin_info.flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT;
  if (vkBeginCommandBuffer(state.command_buffer, &begin_info) != VK_SUCCESS) {
    log_error("vkBeginCommandBuffer failed");
    return false;
  }

  const float phase = static_cast<float>(state.frame_count % 60) / 60.0f;
  VkClearValue clear_value{};
  clear_value.color.float32[0] = 0.1f;
  clear_value.color.float32[1] = 0.2f + 0.3f * std::fabs(std::sin(phase * 3.14f));
  clear_value.color.float32[2] = 0.3f;
  clear_value.color.float32[3] = 1.0f;

  VkRenderPassBeginInfo pass_begin{};
  pass_begin.sType = VK_STRUCTURE_TYPE_RENDER_PASS_BEGIN_INFO;
  pass_begin.renderPass = state.render_pass;
  pass_begin.framebuffer = state.framebuffers[image_index];
  pass_begin.renderArea.offset = {0, 0};
  pass_begin.renderArea.extent = state.extent;
  pass_begin.clearValueCount = 1;
  pass_begin.pClearValues = &clear_value;
  vkCmdBeginRenderPass(state.command_buffer, &pass_begin,
                       VK_SUBPASS_CONTENTS_INLINE);
  vkCmdBindPipeline(state.command_buffer, VK_PIPELINE_BIND_POINT_GRAPHICS,
                    state.pipeline);
  const VkDeviceSize offset = 0;
  vkCmdBindVertexBuffers(state.command_buffer, 0, 1, &state.vertex_buffer,
                         &offset);
  VkViewport viewport{};
  viewport.x = 0.0f;
  viewport.y = 0.0f;
  viewport.width = static_cast<float>(state.extent.width);
  viewport.height = static_cast<float>(state.extent.height);
  viewport.minDepth = 0.0f;
  viewport.maxDepth = 1.0f;
  vkCmdSetViewport(state.command_buffer, 0, 1, &viewport);
  VkRect2D scissor{};
  scissor.offset = {0, 0};
  scissor.extent = state.extent;
  vkCmdSetScissor(state.command_buffer, 0, 1, &scissor);
  vkCmdDraw(state.command_buffer, 3, 1, 0, 0);
  vkCmdEndRenderPass(state.command_buffer);
  if (vkEndCommandBuffer(state.command_buffer) != VK_SUCCESS) {
    log_error("vkEndCommandBuffer failed");
    return false;
  }

  const VkPipelineStageFlags wait_stage =
      VK_PIPELINE_STAGE_COLOR_ATTACHMENT_OUTPUT_BIT;
  VkSubmitInfo submit{};
  submit.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO;
  submit.waitSemaphoreCount = 1;
  submit.pWaitSemaphores = &state.image_available;
  submit.pWaitDstStageMask = &wait_stage;
  submit.commandBufferCount = 1;
  submit.pCommandBuffers = &state.command_buffer;
  submit.signalSemaphoreCount = 1;
  submit.pSignalSemaphores = &state.render_finished;
  result = vkQueueSubmit(state.queue, 1, &submit, state.in_flight);
  if (result != VK_SUCCESS) {
    log_error("vkQueueSubmit failed");
    return false;
  }

  VkPresentInfoKHR present{};
  present.sType = VK_STRUCTURE_TYPE_PRESENT_INFO_KHR;
  present.waitSemaphoreCount = 1;
  present.pWaitSemaphores = &state.render_finished;
  present.swapchainCount = 1;
  present.pSwapchains = &state.swapchain;
  present.pImageIndices = &image_index;
  result = vkQueuePresentKHR(state.queue, &present);
  vkQueueWaitIdle(state.queue);
  if (result == VK_ERROR_OUT_OF_DATE_KHR || result == VK_SUBOPTIMAL_KHR) {
    return recreate_swapchain(state, window);
  }
  if (result != VK_SUCCESS) {
    log_error("vkQueuePresentKHR failed");
    return false;
  }
  return true;
}

void cleanup_vulkan(VulkanState& state) {
  if (state.device != VK_NULL_HANDLE) {
    vkDeviceWaitIdle(state.device);
  }
  if (state.device != VK_NULL_HANDLE) {
    if (state.in_flight != VK_NULL_HANDLE) {
      vkDestroyFence(state.device, state.in_flight, nullptr);
    }
    if (state.image_available != VK_NULL_HANDLE) {
      vkDestroySemaphore(state.device, state.image_available, nullptr);
    }
    if (state.render_finished != VK_NULL_HANDLE) {
      vkDestroySemaphore(state.device, state.render_finished, nullptr);
    }
    if (state.command_pool != VK_NULL_HANDLE) {
      vkDestroyCommandPool(state.device, state.command_pool, nullptr);
    }
    if (state.vertex_buffer != VK_NULL_HANDLE) {
      vkDestroyBuffer(state.device, state.vertex_buffer, nullptr);
    }
    if (state.vertex_memory != VK_NULL_HANDLE) {
      vkFreeMemory(state.device, state.vertex_memory, nullptr);
    }
    if (state.pipeline != VK_NULL_HANDLE) {
      vkDestroyPipeline(state.device, state.pipeline, nullptr);
    }
    if (state.pipeline_layout != VK_NULL_HANDLE) {
      vkDestroyPipelineLayout(state.device, state.pipeline_layout, nullptr);
    }
    if (state.vert_module != VK_NULL_HANDLE) {
      vkDestroyShaderModule(state.device, state.vert_module, nullptr);
    }
    if (state.frag_module != VK_NULL_HANDLE) {
      vkDestroyShaderModule(state.device, state.frag_module, nullptr);
    }
    for (VkFramebuffer framebuffer : state.framebuffers) {
      if (framebuffer != VK_NULL_HANDLE) {
        vkDestroyFramebuffer(state.device, framebuffer, nullptr);
      }
    }
    for (VkImageView view : state.image_views) {
      if (view != VK_NULL_HANDLE) {
        vkDestroyImageView(state.device, view, nullptr);
      }
    }
    if (state.render_pass != VK_NULL_HANDLE) {
      vkDestroyRenderPass(state.device, state.render_pass, nullptr);
    }
    if (state.swapchain != VK_NULL_HANDLE) {
      vkDestroySwapchainKHR(state.device, state.swapchain, nullptr);
    }
    vkDestroyDevice(state.device, nullptr);
  }
  if (state.surface != VK_NULL_HANDLE && state.instance != VK_NULL_HANDLE) {
    vkDestroySurfaceKHR(state.instance, state.surface, nullptr);
  }
  if (state.instance != VK_NULL_HANDLE) {
    vkDestroyInstance(state.instance, nullptr);
  }
  state = VulkanState{};
}

void handle_cmd(android_app* app, int32_t cmd) {
  auto* state = static_cast<VulkanState*>(app->userData);
  if (state == nullptr) {
    return;
  }
  switch (cmd) {
    case APP_CMD_INIT_WINDOW:
      if (app->window != nullptr) {
        state->window_ready = true;
        log_info("window ready");
      }
      break;
    case APP_CMD_TERM_WINDOW:
      state->window_ready = false;
      log_info("window terminated");
      break;
    case APP_CMD_WINDOW_RESIZED:
    case APP_CMD_CONTENT_RECT_CHANGED:
      if (state->initialized) {
        state->needs_recreate = true;
      }
      break;
    case APP_CMD_DESTROY:
      state->exiting = true;
      break;
    default:
      break;
  }
}

}  // namespace

void android_main(android_app* app) {
  VulkanState state;
  app->userData = &state;
  app->onAppCmd = handle_cmd;
  const int frame_limit = read_frame_limit();

  log_info("android_main started");

  while (!app->destroyRequested && !state.exiting) {
    int events = 0;
    android_poll_source* source = nullptr;
    const int timeout = state.window_ready ? 0 : -1;
    while (ALooper_pollOnce(timeout, nullptr, &events,
                            reinterpret_cast<void**>(&source)) >= 0) {
      if (source != nullptr) {
        source->process(app, source);
      }
      if (app->destroyRequested) {
        break;
      }
      // Poll only once per loop iteration once the window is ready so the
      // render loop can make progress.
      break;
    }
    if (app->destroyRequested || state.exiting) {
      break;
    }
    if (!state.window_ready || app->window == nullptr) {
      continue;
    }
    if (state.failed) {
      state.exiting = true;
      ANativeActivity_finish(app->activity);
      break;
    }
    if (!state.initialized) {
      if (!initialize_vulkan(state, app->window)) {
        log_error("Vulkan initialization failed; exiting");
        state.failed = true;
        state.exiting = true;
        ANativeActivity_finish(app->activity);
        break;
      }
      state.initialized = true;
    }
    if (!draw_frame(state, app->window)) {
      log_error("draw_frame failed; exiting");
      state.failed = true;
      state.exiting = true;
      ANativeActivity_finish(app->activity);
      break;
    }
    ++state.frame_count;
    if (state.frame_count >= frame_limit) {
      log_info("reached frame limit; exiting");
      state.exiting = true;
      ANativeActivity_finish(app->activity);
    }
  }

  cleanup_vulkan(state);
  log_info("android_main exiting");
}
