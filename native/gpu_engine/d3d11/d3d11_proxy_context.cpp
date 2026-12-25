#include "d3d11_proxy_context.h"

#include "d3d11_proxy_device.h"

#include <d3d11_4.h>

#include <mutex>
#include <vector>

namespace perfcattle {
namespace {

/* Slot counts of each context interface level (Windows SDK vtable layouts). */
constexpr size_t kContextBaseVtableSlots = 115u;
const InterfaceVtableLevel kContextLevels[] = {
    {"ID3D11DeviceContext4", IID_ID3D11DeviceContext4, 149u},
    {"ID3D11DeviceContext3", IID_ID3D11DeviceContext3, 147u},
    {"ID3D11DeviceContext2", IID_ID3D11DeviceContext2, 144u},
    {"ID3D11DeviceContext1", IID_ID3D11DeviceContext1, 134u},
    {"ID3D11DeviceContext", IID_ID3D11DeviceContext, 115u},
};

constexpr size_t kSlotPSSetShaderResources = 8u;
constexpr size_t kSlotPSSetShader = 9u;
constexpr size_t kSlotVSSetShader = 11u;
constexpr size_t kSlotDrawIndexed = 12u;
constexpr size_t kSlotDraw = 13u;
constexpr size_t kSlotIASetInputLayout = 17u;
constexpr size_t kSlotIASetVertexBuffers = 18u;
constexpr size_t kSlotIASetIndexBuffer = 19u;
constexpr size_t kSlotDrawIndexedInstanced = 20u;
constexpr size_t kSlotDrawInstanced = 21u;
constexpr size_t kSlotIASetPrimitiveTopology = 24u;
constexpr size_t kSlotOMSetRenderTargets = 33u;
constexpr size_t kSlotDispatch = 41u;
constexpr size_t kSlotClearRenderTargetView = 50u;
constexpr size_t kSlotClearDepthStencilView = 53u;
constexpr size_t kSlotCSSetShaderResources = 67u;
constexpr size_t kSlotCSSetShader = 69u;

std::mutex g_context_install_mutex;

using ClearRenderTargetViewFn = void(STDMETHODCALLTYPE*)(
    ID3D11DeviceContext*, ID3D11RenderTargetView*, const FLOAT[4]);
using ClearDepthStencilViewFn = void(STDMETHODCALLTYPE*)(
    ID3D11DeviceContext*, ID3D11DepthStencilView*, UINT, FLOAT, UINT8);
using OMSetRenderTargetsFn = void(STDMETHODCALLTYPE*)(
    ID3D11DeviceContext*, UINT, ID3D11RenderTargetView* const*,
    ID3D11DepthStencilView*);
using IASetInputLayoutFn = void(STDMETHODCALLTYPE*)(ID3D11DeviceContext*,
                                                    ID3D11InputLayout*);
using IASetVertexBuffersFn = void(STDMETHODCALLTYPE*)(
    ID3D11DeviceContext*, UINT, UINT, ID3D11Buffer* const*, const UINT*,
    const UINT*);
using IASetIndexBufferFn = void(STDMETHODCALLTYPE*)(ID3D11DeviceContext*,
                                                    ID3D11Buffer*, DXGI_FORMAT,
                                                    UINT);
using SetVertexShaderFn = void(STDMETHODCALLTYPE*)(
    ID3D11DeviceContext*, ID3D11VertexShader*, ID3D11ClassInstance* const*,
    UINT);
using SetPixelShaderFn = void(STDMETHODCALLTYPE*)(
    ID3D11DeviceContext*, ID3D11PixelShader*, ID3D11ClassInstance* const*,
    UINT);
using SetComputeShaderFn = void(STDMETHODCALLTYPE*)(
    ID3D11DeviceContext*, ID3D11ComputeShader*, ID3D11ClassInstance* const*,
    UINT);
using SetShaderResourcesFn = void(STDMETHODCALLTYPE*)(
    ID3D11DeviceContext*, UINT, UINT, ID3D11ShaderResourceView* const*);
using DrawFn = void(STDMETHODCALLTYPE*)(ID3D11DeviceContext*, UINT, UINT);
using DrawIndexedFn = void(STDMETHODCALLTYPE*)(ID3D11DeviceContext*, UINT, UINT,
                                               INT);
using DrawInstancedFn = void(STDMETHODCALLTYPE*)(ID3D11DeviceContext*, UINT,
                                                 UINT, UINT, UINT);
using DrawIndexedInstancedFn = void(STDMETHODCALLTYPE*)(
    ID3D11DeviceContext*, UINT, UINT, UINT, INT, UINT);
using DispatchFn = void(STDMETHODCALLTYPE*)(ID3D11DeviceContext*, UINT, UINT,
                                            UINT);
using IASetPrimitiveTopologyFn = void(STDMETHODCALLTYPE*)(
    ID3D11DeviceContext*, D3D11_PRIMITIVE_TOPOLOGY);

ClearRenderTargetViewFn g_orig_clear_rtv = nullptr;
ClearDepthStencilViewFn g_orig_clear_dsv = nullptr;
OMSetRenderTargetsFn g_orig_om_set_render_targets = nullptr;
IASetInputLayoutFn g_orig_ia_set_input_layout = nullptr;
IASetVertexBuffersFn g_orig_ia_set_vertex_buffers = nullptr;
IASetIndexBufferFn g_orig_ia_set_index_buffer = nullptr;
SetVertexShaderFn g_orig_vs_set_shader = nullptr;
SetPixelShaderFn g_orig_ps_set_shader = nullptr;
SetComputeShaderFn g_orig_cs_set_shader = nullptr;
SetShaderResourcesFn g_orig_ps_set_shader_resources = nullptr;
SetShaderResourcesFn g_orig_cs_set_shader_resources = nullptr;
DrawFn g_orig_draw = nullptr;
DrawIndexedFn g_orig_draw_indexed = nullptr;
DrawInstancedFn g_orig_draw_instanced = nullptr;
DrawIndexedInstancedFn g_orig_draw_indexed_instanced = nullptr;
DispatchFn g_orig_dispatch = nullptr;
IASetPrimitiveTopologyFn g_orig_ia_set_primitive_topology = nullptr;

void STDMETHODCALLTYPE Hook_ClearRenderTargetView(
    ID3D11DeviceContext* self, ID3D11RenderTargetView* rtv,
    const FLOAT color[4]) {
  if (g_orig_clear_rtv == nullptr) {
    return;
  }
  g_orig_clear_rtv(self, rtv, color);
  if (d3d11_internal_call_suppressed()) {
    return;
  }
  try {
    global_d3d11_capture_state().record_clear_rtv(
        resource_id_for_pointer(rtv), color);
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_ClearDepthStencilView(
    ID3D11DeviceContext* self, ID3D11DepthStencilView* dsv, UINT clear_flags,
    FLOAT depth, UINT8 stencil) {
  if (g_orig_clear_dsv == nullptr) {
    return;
  }
  g_orig_clear_dsv(self, dsv, clear_flags, depth, stencil);
  if (d3d11_internal_call_suppressed()) {
    return;
  }
  try {
    global_d3d11_capture_state().record_clear_dsv(
        resource_id_for_pointer(dsv), clear_flags, depth, stencil);
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_OMSetRenderTargets(
    ID3D11DeviceContext* self, UINT num_views,
    ID3D11RenderTargetView* const* rtvs, ID3D11DepthStencilView* dsv) {
  if (g_orig_om_set_render_targets == nullptr) {
    return;
  }
  g_orig_om_set_render_targets(self, num_views, rtvs, dsv);
  if (d3d11_internal_call_suppressed()) {
    return;
  }
  try {
    std::vector<uint32_t> ids;
    ids.reserve(num_views);
    for (UINT i = 0; i < num_views; ++i) {
      ids.push_back(rtvs != nullptr ? resource_id_for_pointer(rtvs[i]) : 0u);
    }
    global_d3d11_capture_state().bind_render_targets(
        ids, resource_id_for_pointer(dsv));
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_IASetInputLayout(ID3D11DeviceContext* self,
                                             ID3D11InputLayout* layout) {
  if (g_orig_ia_set_input_layout == nullptr) {
    return;
  }
  g_orig_ia_set_input_layout(self, layout);
  if (d3d11_internal_call_suppressed()) {
    return;
  }
  try {
    global_d3d11_capture_state().bind_input_layout(
        resource_id_for_pointer(layout));
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_IASetVertexBuffers(
    ID3D11DeviceContext* self, UINT start_slot, UINT num_buffers,
    ID3D11Buffer* const* buffers, const UINT* strides, const UINT* offsets) {
  if (g_orig_ia_set_vertex_buffers == nullptr) {
    return;
  }
  g_orig_ia_set_vertex_buffers(self, start_slot, num_buffers, buffers, strides,
                               offsets);
  if (d3d11_internal_call_suppressed()) {
    return;
  }
  try {
    std::vector<D3D11VertexBufferBinding> bindings;
    bindings.reserve(num_buffers);
    for (UINT i = 0; i < num_buffers; ++i) {
      D3D11VertexBufferBinding binding;
      binding.slot = start_slot + i;
      binding.id = buffers != nullptr ? resource_id_for_pointer(buffers[i]) : 0u;
      binding.stride = strides != nullptr ? strides[i] : 0u;
      binding.offset = offsets != nullptr ? offsets[i] : 0u;
      bindings.push_back(binding);
    }
    global_d3d11_capture_state().bind_vertex_buffers(start_slot, bindings);
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_IASetIndexBuffer(ID3D11DeviceContext* self,
                                             ID3D11Buffer* buffer,
                                             DXGI_FORMAT format,
                                             UINT offset) {
  if (g_orig_ia_set_index_buffer == nullptr) {
    return;
  }
  g_orig_ia_set_index_buffer(self, buffer, format, offset);
  if (d3d11_internal_call_suppressed()) {
    return;
  }
  try {
    global_d3d11_capture_state().bind_index_buffer(
        resource_id_for_pointer(buffer), static_cast<uint32_t>(format), offset);
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_VSSetShader(
    ID3D11DeviceContext* self, ID3D11VertexShader* shader,
    ID3D11ClassInstance* const* class_instances, UINT num_class_instances) {
  if (g_orig_vs_set_shader == nullptr) {
    return;
  }
  g_orig_vs_set_shader(self, shader, class_instances, num_class_instances);
  if (d3d11_internal_call_suppressed()) {
    return;
  }
  try {
    global_d3d11_capture_state().bind_vertex_shader(
        resource_id_for_pointer(shader));
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_PSSetShader(
    ID3D11DeviceContext* self, ID3D11PixelShader* shader,
    ID3D11ClassInstance* const* class_instances, UINT num_class_instances) {
  if (g_orig_ps_set_shader == nullptr) {
    return;
  }
  g_orig_ps_set_shader(self, shader, class_instances, num_class_instances);
  if (d3d11_internal_call_suppressed()) {
    return;
  }
  try {
    global_d3d11_capture_state().bind_pixel_shader(
        resource_id_for_pointer(shader));
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_CSSetShader(
    ID3D11DeviceContext* self, ID3D11ComputeShader* shader,
    ID3D11ClassInstance* const* class_instances, UINT num_class_instances) {
  if (g_orig_cs_set_shader == nullptr) {
    return;
  }
  g_orig_cs_set_shader(self, shader, class_instances, num_class_instances);
  if (d3d11_internal_call_suppressed()) {
    return;
  }
  try {
    global_d3d11_capture_state().bind_compute_shader(
        resource_id_for_pointer(shader));
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_PSSetShaderResources(
    ID3D11DeviceContext* self, UINT start_slot, UINT num_views,
    ID3D11ShaderResourceView* const* views) {
  if (g_orig_ps_set_shader_resources == nullptr) {
    return;
  }
  g_orig_ps_set_shader_resources(self, start_slot, num_views, views);
  if (d3d11_internal_call_suppressed()) {
    return;
  }
  try {
    std::vector<uint32_t> ids;
    ids.reserve(num_views);
    for (UINT i = 0; i < num_views; ++i) {
      ids.push_back(views != nullptr ? resource_id_for_pointer(views[i]) : 0u);
    }
    global_d3d11_capture_state().bind_ps_shader_resources(start_slot, ids);
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_CSSetShaderResources(
    ID3D11DeviceContext* self, UINT start_slot, UINT num_views,
    ID3D11ShaderResourceView* const* views) {
  if (g_orig_cs_set_shader_resources == nullptr) {
    return;
  }
  g_orig_cs_set_shader_resources(self, start_slot, num_views, views);
  if (d3d11_internal_call_suppressed()) {
    return;
  }
  try {
    std::vector<uint32_t> ids;
    ids.reserve(num_views);
    for (UINT i = 0; i < num_views; ++i) {
      ids.push_back(views != nullptr ? resource_id_for_pointer(views[i]) : 0u);
    }
    global_d3d11_capture_state().bind_cs_shader_resources(start_slot, ids);
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_Draw(ID3D11DeviceContext* self,
                                 UINT vertex_count, UINT start_vertex) {
  if (g_orig_draw == nullptr) {
    return;
  }
  g_orig_draw(self, vertex_count, start_vertex);
  if (d3d11_internal_call_suppressed()) {
    return;
  }
  try {
    global_d3d11_capture_state().record_draw(
        "Draw", vertex_count, 0u, start_vertex, 0u, 0, 1u, 0u);
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_DrawIndexed(ID3D11DeviceContext* self,
                                        UINT index_count, UINT start_index,
                                        INT base_vertex) {
  if (g_orig_draw_indexed == nullptr) {
    return;
  }
  g_orig_draw_indexed(self, index_count, start_index, base_vertex);
  if (d3d11_internal_call_suppressed()) {
    return;
  }
  try {
    global_d3d11_capture_state().record_draw(
        "DrawIndexed", 0u, index_count, 0u, start_index, base_vertex, 1u, 0u);
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_DrawInstanced(ID3D11DeviceContext* self,
                                          UINT vertex_count,
                                          UINT instance_count,
                                          UINT start_vertex,
                                          UINT start_instance) {
  if (g_orig_draw_instanced == nullptr) {
    return;
  }
  g_orig_draw_instanced(self, vertex_count, instance_count, start_vertex,
                        start_instance);
  if (d3d11_internal_call_suppressed()) {
    return;
  }
  try {
    global_d3d11_capture_state().record_draw("DrawInstanced", vertex_count, 0u,
                                             start_vertex, 0u, 0,
                                             instance_count, start_instance);
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_DrawIndexedInstanced(
    ID3D11DeviceContext* self, UINT index_count, UINT instance_count,
    UINT start_index, INT base_vertex, UINT start_instance) {
  if (g_orig_draw_indexed_instanced == nullptr) {
    return;
  }
  g_orig_draw_indexed_instanced(self, index_count, instance_count, start_index,
                                base_vertex, start_instance);
  if (d3d11_internal_call_suppressed()) {
    return;
  }
  try {
    global_d3d11_capture_state().record_draw(
        "DrawIndexedInstanced", 0u, index_count, 0u, start_index, base_vertex,
        instance_count, start_instance);
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_Dispatch(ID3D11DeviceContext* self, UINT x, UINT y,
                                     UINT z) {
  if (g_orig_dispatch == nullptr) {
    return;
  }
  g_orig_dispatch(self, x, y, z);
  if (d3d11_internal_call_suppressed()) {
    return;
  }
  try {
    global_d3d11_capture_state().record_dispatch("Dispatch", x, y, z);
  } catch (...) {
  }
}

void STDMETHODCALLTYPE Hook_IASetPrimitiveTopology(
    ID3D11DeviceContext* self, D3D11_PRIMITIVE_TOPOLOGY topology) {
  if (g_orig_ia_set_primitive_topology == nullptr) {
    return;
  }
  g_orig_ia_set_primitive_topology(self, topology);
  if (d3d11_internal_call_suppressed()) {
    return;
  }
  try {
    global_d3d11_capture_state().bind_primitive_topology(
        static_cast<uint32_t>(topology));
  } catch (...) {
  }
}

}  // namespace

void install_context_hooks(ID3D11DeviceContext* context) {
  if (context == nullptr || !d3d11_hooks_enabled()) {
    return;
  }
  std::lock_guard<std::mutex> lock(g_context_install_mutex);
  if (!d3d11_hooks_enabled()) {
    return;
  }
  void** vtable = *reinterpret_cast<void***>(context);
  if (vtable == nullptr) {
    return;
  }
  if (g_orig_clear_rtv == nullptr) {
    g_orig_clear_rtv = reinterpret_cast<ClearRenderTargetViewFn>(
        vtable[kSlotClearRenderTargetView]);
    g_orig_clear_dsv = reinterpret_cast<ClearDepthStencilViewFn>(
        vtable[kSlotClearDepthStencilView]);
    g_orig_om_set_render_targets = reinterpret_cast<OMSetRenderTargetsFn>(
        vtable[kSlotOMSetRenderTargets]);
    g_orig_ia_set_input_layout = reinterpret_cast<IASetInputLayoutFn>(
        vtable[kSlotIASetInputLayout]);
    g_orig_ia_set_vertex_buffers = reinterpret_cast<IASetVertexBuffersFn>(
        vtable[kSlotIASetVertexBuffers]);
    g_orig_ia_set_index_buffer = reinterpret_cast<IASetIndexBufferFn>(
        vtable[kSlotIASetIndexBuffer]);
    g_orig_vs_set_shader =
        reinterpret_cast<SetVertexShaderFn>(vtable[kSlotVSSetShader]);
    g_orig_ps_set_shader =
        reinterpret_cast<SetPixelShaderFn>(vtable[kSlotPSSetShader]);
    g_orig_cs_set_shader =
        reinterpret_cast<SetComputeShaderFn>(vtable[kSlotCSSetShader]);
    g_orig_ps_set_shader_resources = reinterpret_cast<SetShaderResourcesFn>(
        vtable[kSlotPSSetShaderResources]);
    g_orig_cs_set_shader_resources = reinterpret_cast<SetShaderResourcesFn>(
        vtable[kSlotCSSetShaderResources]);
    g_orig_draw = reinterpret_cast<DrawFn>(vtable[kSlotDraw]);
    g_orig_draw_indexed =
        reinterpret_cast<DrawIndexedFn>(vtable[kSlotDrawIndexed]);
    g_orig_draw_instanced =
        reinterpret_cast<DrawInstancedFn>(vtable[kSlotDrawInstanced]);
    g_orig_draw_indexed_instanced = reinterpret_cast<DrawIndexedInstancedFn>(
        vtable[kSlotDrawIndexedInstanced]);
    g_orig_dispatch = reinterpret_cast<DispatchFn>(vtable[kSlotDispatch]);
    g_orig_ia_set_primitive_topology =
        reinterpret_cast<IASetPrimitiveTopologyFn>(
            vtable[kSlotIASetPrimitiveTopology]);
  }

  const std::vector<std::pair<size_t, void*>> overrides = {
      {kSlotPSSetShaderResources,
       reinterpret_cast<void*>(&Hook_PSSetShaderResources)},
      {kSlotPSSetShader, reinterpret_cast<void*>(&Hook_PSSetShader)},
      {kSlotVSSetShader, reinterpret_cast<void*>(&Hook_VSSetShader)},
      {kSlotDrawIndexed, reinterpret_cast<void*>(&Hook_DrawIndexed)},
      {kSlotDraw, reinterpret_cast<void*>(&Hook_Draw)},
      {kSlotIASetInputLayout, reinterpret_cast<void*>(&Hook_IASetInputLayout)},
      {kSlotIASetVertexBuffers,
       reinterpret_cast<void*>(&Hook_IASetVertexBuffers)},
      {kSlotIASetIndexBuffer, reinterpret_cast<void*>(&Hook_IASetIndexBuffer)},
      {kSlotDrawIndexedInstanced,
       reinterpret_cast<void*>(&Hook_DrawIndexedInstanced)},
      {kSlotDrawInstanced, reinterpret_cast<void*>(&Hook_DrawInstanced)},
      {kSlotIASetPrimitiveTopology,
       reinterpret_cast<void*>(&Hook_IASetPrimitiveTopology)},
      {kSlotOMSetRenderTargets,
       reinterpret_cast<void*>(&Hook_OMSetRenderTargets)},
      {kSlotDispatch, reinterpret_cast<void*>(&Hook_Dispatch)},
      {kSlotClearRenderTargetView,
       reinterpret_cast<void*>(&Hook_ClearRenderTargetView)},
      {kSlotClearDepthStencilView,
       reinterpret_cast<void*>(&Hook_ClearDepthStencilView)},
      {kSlotCSSetShaderResources,
       reinterpret_cast<void*>(&Hook_CSSetShaderResources)},
      {kSlotCSSetShader, reinterpret_cast<void*>(&Hook_CSSetShader)},
  };

  ResourceRecord record;
  record.kind = "context";
  record.name = "immediate_context";
  record.details = nlohmann::json::object();
  record.details["type"] = "immediate";
  global_d3d11_capture_state().register_resource(
      static_cast<uint64_t>(reinterpret_cast<uintptr_t>(context)), record);

  const VtableSizeSelection selection = probe_interface_vtable_size(
      context, kContextLevels,
      sizeof(kContextLevels) / sizeof(kContextLevels[0]),
      kContextBaseVtableSlots, "ID3D11DeviceContext");
  interpose_vtable(context, selection.slots, overrides);
}

}  // namespace perfcattle
