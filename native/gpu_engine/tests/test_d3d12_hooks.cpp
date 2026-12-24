#include <gtest/gtest.h>

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include "capture_reader.h"
#include "d3d12_hook.h"
#include "d3d12_proxy.h"
#include "export_patch.h"
#include "gpu_api.h"
#include "safe_mem.h"

#include <atomic>
#include <cstdint>
#include <cstring>
#include <filesystem>
#include <string>
#include <system_error>
#include <vector>

namespace {

void fake_hook_slot() {}

struct FakeComObject {
  void** vptr = nullptr;
  const GUID* accepted_iid = nullptr;
  int qi_calls = 0;
  int release_calls = 0;
};

HRESULT STDMETHODCALLTYPE fake_query_interface(void* self, REFIID iid,
                                               void** out) {
  FakeComObject* object = static_cast<FakeComObject*>(self);
  ++object->qi_calls;
  if (object->accepted_iid != nullptr &&
      IsEqualGUID(iid, *object->accepted_iid) != 0) {
    if (out != nullptr) {
      *out = self;
    }
    return S_OK;
  }
  if (out != nullptr) {
    *out = nullptr;
  }
  return E_NOINTERFACE;
}

ULONG STDMETHODCALLTYPE fake_add_ref(void* /*self*/) { return 1; }

ULONG STDMETHODCALLTYPE fake_release(void* self) {
  static_cast<FakeComObject*>(self)->release_calls++;
  return 0;
}

void* fake_vtable[3] = {
    reinterpret_cast<void*>(&fake_query_interface),
    reinterpret_cast<void*>(&fake_add_ref),
    reinterpret_cast<void*>(&fake_release),
};

struct EnableGuard {
  ~EnableGuard() { perfcattle::set_d3d12_hooks_enabled(true); }
};

struct EnvVarGuard {
  std::wstring name;
  bool had_previous = false;
  std::wstring previous;

  explicit EnvVarGuard(const wchar_t* variable) : name(variable) {
    const DWORD needed = GetEnvironmentVariableW(name.c_str(), nullptr, 0);
    if (needed > 0) {
      std::wstring value(needed, L'\0');
      const DWORD written =
          GetEnvironmentVariableW(name.c_str(), value.data(), needed);
      if (written > 0 && written < needed) {
        value.resize(written);
        previous = value;
        had_previous = true;
      }
    }
  }
  ~EnvVarGuard() {
    SetEnvironmentVariableW(name.c_str(),
                            had_previous ? previous.c_str() : nullptr);
  }
  void set(const wchar_t* value) {
    SetEnvironmentVariableW(name.c_str(), value);
  }
};

void* allocate_page() {
  return VirtualAlloc(nullptr, 4096, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
}

std::filesystem::path unique_temp_dir(const wchar_t* prefix) {
  static std::atomic<uint32_t> counter{0};
  const uint32_t index = counter.fetch_add(1);
  return std::filesystem::temp_directory_path() /
         (std::wstring(prefix) + L"_" +
          std::to_wstring(static_cast<unsigned long>(GetCurrentProcessId())) +
          L"_" + std::to_wstring(index));
}

struct TempDir {
  std::filesystem::path path = unique_temp_dir(L"perfcattle_d3d12_hooks");
  TempDir() {
    std::error_code ec;
    std::filesystem::remove_all(path, ec);
  }
  ~TempDir() {
    std::error_code ec;
    std::filesystem::remove_all(path, ec);
  }
  TempDir(const TempDir&) = delete;
  TempDir& operator=(const TempDir&) = delete;
};

/* ------------------------------------------------- fake command list */
struct FakeListCalls {
  D3D12_CPU_DESCRIPTOR_HANDLE clear_rtv = {};
  float clear_color[4] = {};
  UINT clear_rect_count = 0;
  const D3D12_RECT* clear_rects = nullptr;
  UINT om_count = 0;
  D3D12_CPU_DESCRIPTOR_HANDLE om_first = {};
  BOOL om_single = FALSE;
  UINT draw_indexed_count = 0;
  UINT dispatch_x = 0;
} g_fake_list_calls;

void fake_dummy_slot() {}

HRESULT STDMETHODCALLTYPE fake_list_qi(void*, REFIID, void** out) {
  if (out != nullptr) {
    *out = nullptr;
  }
  return E_NOINTERFACE;
}
ULONG STDMETHODCALLTYPE fake_list_add_ref(void*) { return 1; }
ULONG STDMETHODCALLTYPE fake_list_release(void*) { return 0; }

void STDMETHODCALLTYPE fake_list_draw_instanced(void*, UINT, UINT, UINT, UINT) {}
void STDMETHODCALLTYPE fake_list_draw_indexed(
    void*, UINT index_count, UINT, UINT, INT, UINT) {
  g_fake_list_calls.draw_indexed_count = index_count;
}
void STDMETHODCALLTYPE fake_list_dispatch(void*, UINT x, UINT, UINT) {
  g_fake_list_calls.dispatch_x = x;
}
void STDMETHODCALLTYPE fake_list_om_set(
    void*, UINT count, const D3D12_CPU_DESCRIPTOR_HANDLE* rtvs, BOOL single,
    const D3D12_CPU_DESCRIPTOR_HANDLE*) {
  g_fake_list_calls.om_count = count;
  g_fake_list_calls.om_single = single;
  if (rtvs != nullptr && count > 0) {
    g_fake_list_calls.om_first = rtvs[0];
  }
}
void STDMETHODCALLTYPE fake_list_clear_rtv(
    void*, D3D12_CPU_DESCRIPTOR_HANDLE rtv, const FLOAT color[4], UINT num_rects,
    const D3D12_RECT* rects) {
  g_fake_list_calls.clear_rtv = rtv;
  for (int i = 0; i < 4; ++i) {
    g_fake_list_calls.clear_color[i] =
        color != nullptr ? color[i] : 0.0f;
  }
  g_fake_list_calls.clear_rect_count = num_rects;
  g_fake_list_calls.clear_rects = rects;
}

void** fake_command_list_vtable() {
  static void* slots[60] = {};
  static bool initialized = false;
  if (!initialized) {
    for (size_t i = 0; i < 60; ++i) {
      slots[i] = reinterpret_cast<void*>(&fake_dummy_slot);
    }
    slots[0] = reinterpret_cast<void*>(&fake_list_qi);
    slots[1] = reinterpret_cast<void*>(&fake_list_add_ref);
    slots[2] = reinterpret_cast<void*>(&fake_list_release);
    slots[12] = reinterpret_cast<void*>(&fake_list_draw_instanced);
    slots[13] = reinterpret_cast<void*>(&fake_list_draw_indexed);
    slots[14] = reinterpret_cast<void*>(&fake_list_dispatch);
    slots[46] = reinterpret_cast<void*>(&fake_list_om_set);
    slots[48] = reinterpret_cast<void*>(&fake_list_clear_rtv);
    initialized = true;
  }
  return slots;
}

/* ----------------------------------------------------- fake device */
void* g_fake_device_list_target = nullptr;

HRESULT STDMETHODCALLTYPE fake_device_create_command_list(
    void*, UINT, D3D12_COMMAND_LIST_TYPE, ID3D12CommandAllocator*,
    ID3D12PipelineState*, REFIID, void** ppCommandList) {
  if (ppCommandList != nullptr) {
    *ppCommandList = g_fake_device_list_target;
  }
  return S_OK;
}

UINT STDMETHODCALLTYPE fake_device_descriptor_increment_size(
    void*, D3D12_DESCRIPTOR_HEAP_TYPE) {
  return 64u;
}

void** fake_device_vtable() {
  static void* slots[44] = {};
  static bool initialized = false;
  if (!initialized) {
    for (size_t i = 0; i < 44; ++i) {
      slots[i] = reinterpret_cast<void*>(&fake_dummy_slot);
    }
    slots[0] = reinterpret_cast<void*>(&fake_list_qi);
    slots[1] = reinterpret_cast<void*>(&fake_list_add_ref);
    slots[2] = reinterpret_cast<void*>(&fake_list_release);
    slots[12] = reinterpret_cast<void*>(&fake_device_create_command_list);
    slots[15] = reinterpret_cast<void*>(&fake_device_descriptor_increment_size);
    initialized = true;
  }
  return slots;
}

perfcattle::ResourceRecord make_record(const char* kind, const char* name) {
  perfcattle::ResourceRecord record;
  record.kind = kind;
  record.name = name;
  return record;
}

}  // namespace

TEST(D3D12ExportPatch, ComputeTrampolineDeltaRejectsBelowBaseAndOutOfRange) {
  using perfcattle::compute_export_trampoline_delta;
  void* base = reinterpret_cast<void*>(static_cast<uintptr_t>(0x10000000ull));
  uint32_t delta = 0;
  void* above = reinterpret_cast<void*>(static_cast<uintptr_t>(0x10000120ull));
  EXPECT_TRUE(compute_export_trampoline_delta(base, above, &delta));
  EXPECT_EQ(delta, 0x120u);

  void* below = reinterpret_cast<void*>(static_cast<uintptr_t>(0x0FFFFF00ull));
  EXPECT_FALSE(compute_export_trampoline_delta(base, below, &delta));
  void* too_far = reinterpret_cast<void*>(
      static_cast<uintptr_t>(0x10000000ull + 0x100000000ull));
  EXPECT_FALSE(compute_export_trampoline_delta(base, too_far, &delta));
  EXPECT_FALSE(compute_export_trampoline_delta(nullptr, above, &delta));
  EXPECT_FALSE(compute_export_trampoline_delta(base, nullptr, &delta));
}

TEST(D3D12ApiSelection, ResolvesSupportedBackendsAndRejectsOthers) {
  using perfcattle::GpuBackend;
  using perfcattle::parse_gpu_backend;
  using perfcattle::resolve_gpu_backend_option;
  using perfcattle::resolve_hook_api_from_environment;

  GpuBackend backend = GpuBackend::D3D12;
  std::string error;

  // Empty option defaults to D3D11 for backward compatibility.
  EXPECT_TRUE(resolve_gpu_backend_option("", backend, error));
  EXPECT_EQ(backend, GpuBackend::D3D11);
  EXPECT_TRUE(resolve_gpu_backend_option("d3d11", backend, error));
  EXPECT_EQ(backend, GpuBackend::D3D11);
  EXPECT_TRUE(resolve_gpu_backend_option(" D3D12 ", backend, error));
  EXPECT_EQ(backend, GpuBackend::D3D12);

  error.clear();
  EXPECT_FALSE(resolve_gpu_backend_option("   ", backend, error));
  EXPECT_NE(error.find("unsupported GPU API"), std::string::npos) << error;

  for (const char* unsupported : {"gles", "vulkan", "metal", "opengl"}) {
    error.clear();
    EXPECT_FALSE(resolve_gpu_backend_option(unsupported, backend, error))
        << unsupported;
    EXPECT_NE(error.find("unsupported GPU API"), std::string::npos)
        << error;
    EXPECT_NE(error.find(unsupported), std::string::npos) << error;
  }
  EXPECT_FALSE(parse_gpu_backend("vulkan", backend));
  EXPECT_FALSE(parse_gpu_backend("", backend));

  EnvVarGuard env(L"PERFCATTLE_GPU_API");
  env.set(nullptr);
  EXPECT_TRUE(resolve_hook_api_from_environment(backend, error));
  EXPECT_EQ(backend, GpuBackend::D3D11);
  env.set(L"d3d11");
  EXPECT_TRUE(resolve_hook_api_from_environment(backend, error));
  EXPECT_EQ(backend, GpuBackend::D3D11);
  env.set(L"D3D12");
  EXPECT_TRUE(resolve_hook_api_from_environment(backend, error));
  EXPECT_EQ(backend, GpuBackend::D3D12);
  env.set(L"gles");
  error.clear();
  EXPECT_FALSE(resolve_hook_api_from_environment(backend, error));
  EXPECT_NE(error.find("unsupported GPU API"), std::string::npos) << error;
  env.set(L"   ");
  error.clear();
  EXPECT_FALSE(resolve_hook_api_from_environment(backend, error));
  EXPECT_NE(error.find("unsupported GPU API"), std::string::npos) << error;
  env.set(L"");
  EXPECT_TRUE(resolve_hook_api_from_environment(backend, error));
  EXPECT_EQ(backend, GpuBackend::D3D11);
}

TEST(D3D12VtableProbe, SelectsHighestSupportedLevelAndReleasesReference) {
  using perfcattle::D3D12InterfaceVtableLevel;
  using perfcattle::D3D12VtableSizeSelection;
  using perfcattle::d3d12_probe_interface_vtable_size;

  GUID high_iid = {0x11111111, 0x2222, 0x3333, {1, 2, 3, 4, 5, 6, 7, 8}};
  GUID low_iid = {0x44444444, 0x5555, 0x6666, {8, 7, 6, 5, 4, 3, 2, 1}};
  const D3D12InterfaceVtableLevel levels[] = {
      {"High", high_iid, 79u},
      {"Low", low_iid, 44u},
  };

  FakeComObject object;
  object.vptr = fake_vtable;
  object.accepted_iid = &low_iid;
  D3D12VtableSizeSelection selection = d3d12_probe_interface_vtable_size(
      &object, levels, 2, 44u, "Fallback");
  EXPECT_EQ(selection.slots, 44u);
  EXPECT_STREQ(selection.interface_name, "Low");
  EXPECT_EQ(object.qi_calls, 2);
  EXPECT_EQ(object.release_calls, 1);

  object = FakeComObject{};
  object.vptr = fake_vtable;
  object.accepted_iid = &high_iid;
  selection = d3d12_probe_interface_vtable_size(&object, levels, 2, 44u,
                                                "Fallback");
  EXPECT_EQ(selection.slots, 79u);
  EXPECT_STREQ(selection.interface_name, "High");
  EXPECT_EQ(object.qi_calls, 1);
  EXPECT_EQ(object.release_calls, 1);

  object = FakeComObject{};
  object.vptr = fake_vtable;
  object.accepted_iid = nullptr;
  selection = d3d12_probe_interface_vtable_size(&object, levels, 2, 44u,
                                                "Fallback");
  EXPECT_EQ(selection.slots, 44u);
  EXPECT_STREQ(selection.interface_name, "Fallback");
  EXPECT_EQ(object.qi_calls, 2);
  EXPECT_EQ(object.release_calls, 0);
}

TEST(D3D12VtableInterpose, ReinterposesAfterPointerReuseAndRestores) {
  EnableGuard enable_guard;
  perfcattle::d3d12_reset_object_hook_registry_for_testing();
  perfcattle::set_d3d12_hooks_enabled(true);

  void* vtable_a[5] = {
      reinterpret_cast<void*>(static_cast<uintptr_t>(0x11)),
      reinterpret_cast<void*>(static_cast<uintptr_t>(0x12)),
      reinterpret_cast<void*>(static_cast<uintptr_t>(0x13)),
      reinterpret_cast<void*>(static_cast<uintptr_t>(0x14)),
      reinterpret_cast<void*>(static_cast<uintptr_t>(0x15)),
  };
  void* vtable_b[5] = {
      reinterpret_cast<void*>(static_cast<uintptr_t>(0x21)),
      reinterpret_cast<void*>(static_cast<uintptr_t>(0x22)),
      reinterpret_cast<void*>(static_cast<uintptr_t>(0x23)),
      reinterpret_cast<void*>(static_cast<uintptr_t>(0x24)),
      reinterpret_cast<void*>(static_cast<uintptr_t>(0x25)),
  };
  void* vtable_c[5] = {
      reinterpret_cast<void*>(static_cast<uintptr_t>(0x31)),
      reinterpret_cast<void*>(static_cast<uintptr_t>(0x32)),
      reinterpret_cast<void*>(static_cast<uintptr_t>(0x33)),
      reinterpret_cast<void*>(static_cast<uintptr_t>(0x34)),
      reinterpret_cast<void*>(static_cast<uintptr_t>(0x35)),
  };
  void* hook = reinterpret_cast<void*>(&fake_hook_slot);

  void* object_storage[1] = {vtable_a};
  void* object = object_storage;

  ASSERT_TRUE(perfcattle::d3d12_interpose_vtable(object, 5u, {{2u, hook}}));
  void** hooked_a = *reinterpret_cast<void***>(object);
  ASSERT_NE(hooked_a, vtable_a);
  EXPECT_EQ(hooked_a[0], vtable_a[0]);
  EXPECT_EQ(hooked_a[2], hook);
  EXPECT_EQ(hooked_a[4], vtable_a[4]);
  EXPECT_EQ(perfcattle::d3d12_patched_object_count(), 1u);

  // Same object, same hooked table: idempotent no-op (no double hooks).
  EXPECT_FALSE(perfcattle::d3d12_interpose_vtable(object, 5u, {{2u, hook}}));
  EXPECT_EQ(*reinterpret_cast<void***>(object), static_cast<void*>(hooked_a));
  EXPECT_EQ(perfcattle::d3d12_patched_object_count(), 1u);

  // Address reused by a new object: re-interpose against the new table.
  object_storage[0] = vtable_b;
  EXPECT_TRUE(perfcattle::d3d12_interpose_vtable(object, 5u, {{2u, hook}}));
  void** hooked_b = *reinterpret_cast<void***>(object);
  ASSERT_NE(hooked_b, hooked_a);
  ASSERT_NE(hooked_b, vtable_b);
  EXPECT_EQ(hooked_b[1], vtable_b[1]);
  EXPECT_EQ(hooked_b[2], hook);

  perfcattle::set_d3d12_hooks_enabled(false);
  perfcattle::d3d12_restore_object_hooks();
  EXPECT_EQ(object_storage[0], static_cast<void*>(vtable_b));
  EXPECT_EQ(perfcattle::d3d12_verify_object_vtables_restored(), 0u);

  // Restoring again is idempotent.
  perfcattle::d3d12_restore_object_hooks();
  EXPECT_EQ(object_storage[0], static_cast<void*>(vtable_b));

  // While disabled no new interposition happens.
  object_storage[0] = vtable_c;
  EXPECT_FALSE(perfcattle::d3d12_interpose_vtable(object, 5u, {{2u, hook}}));
  EXPECT_EQ(object_storage[0], static_cast<void*>(vtable_c));
  perfcattle::d3d12_reset_object_hook_registry_for_testing();
}

TEST(D3D12VtableInterpose, RestoreSkipsFreedObjectWithRecordedWarning) {
  EnableGuard enable_guard;
  perfcattle::d3d12_reset_object_hook_registry_for_testing();
  perfcattle::set_d3d12_hooks_enabled(true);

  const size_t warnings_before = perfcattle::d3d12_teardown_warning_count();

  void* vtable[3] = {
      reinterpret_cast<void*>(&fake_query_interface),
      reinterpret_cast<void*>(&fake_add_ref),
      reinterpret_cast<void*>(&fake_release),
  };
  void* hook = reinterpret_cast<void*>(&fake_hook_slot);
  void* page = allocate_page();
  ASSERT_NE(page, nullptr);
  void** object = static_cast<void**>(page);
  object[0] = vtable;
  ASSERT_TRUE(perfcattle::d3d12_interpose_vtable(object, 3u, {{1u, hook}}));
  ASSERT_TRUE(VirtualFree(page, 0, MEM_RELEASE) != FALSE);

  perfcattle::set_d3d12_hooks_enabled(false);
  perfcattle::d3d12_restore_object_hooks();
  EXPECT_GT(perfcattle::d3d12_teardown_warning_count(), warnings_before);
  EXPECT_EQ(perfcattle::d3d12_verify_object_vtables_restored(), 0u);
  perfcattle::d3d12_reset_object_hook_registry_for_testing();
}

TEST(D3D12VtableInterpose, RestoreSkipsReusedHeapObjectWithoutMismatch) {
  EnableGuard enable_guard;
  perfcattle::d3d12_reset_object_hook_registry_for_testing();
  perfcattle::set_d3d12_hooks_enabled(true);

  void* vtable_a[3] = {
      reinterpret_cast<void*>(&fake_query_interface),
      reinterpret_cast<void*>(&fake_add_ref),
      reinterpret_cast<void*>(&fake_release),
  };
  void* vtable_b[3] = {
      reinterpret_cast<void*>(static_cast<uintptr_t>(0x41)),
      reinterpret_cast<void*>(static_cast<uintptr_t>(0x42)),
      reinterpret_cast<void*>(static_cast<uintptr_t>(0x43)),
  };
  void* hook = reinterpret_cast<void*>(&fake_hook_slot);

  // Freed heap memory usually stays committed; simulate allocator reuse with a
  // different object vtable at the same address.
  HANDLE heap = HeapCreate(0, 0x1000, 0x1000);
  ASSERT_NE(heap, nullptr);
  void** object = static_cast<void**>(HeapAlloc(heap, 0, 64));
  ASSERT_NE(object, nullptr);
  object[0] = vtable_a;
  ASSERT_TRUE(perfcattle::d3d12_interpose_vtable(object, 3u, {{1u, hook}}));
  ASSERT_TRUE(HeapFree(heap, 0, object) != FALSE);
  object[0] = vtable_b;

  const size_t warnings_before = perfcattle::d3d12_teardown_warning_count();
  perfcattle::set_d3d12_hooks_enabled(false);
  perfcattle::d3d12_restore_object_hooks();
  EXPECT_EQ(object[0], static_cast<void*>(vtable_b));
  EXPECT_GT(perfcattle::d3d12_teardown_warning_count(), warnings_before);
  EXPECT_EQ(perfcattle::d3d12_verify_object_vtables_restored(), 0u);

  perfcattle::d3d12_reset_object_hook_registry_for_testing();
  HeapDestroy(heap);
}

TEST(D3D12SafeMemory, RejectsInaccessiblePagesAndHandlesReadOnlyWrites) {
  using perfcattle::is_memory_accessible;
  using perfcattle::safe_read_pointer;
  using perfcattle::safe_write_pointer;

  EXPECT_FALSE(is_memory_accessible(nullptr, sizeof(void*), false));
  EXPECT_FALSE(is_memory_accessible(
      reinterpret_cast<void*>(static_cast<uintptr_t>(0x1000)),
      sizeof(void*), false));

  void* inaccessible =
      VirtualAlloc(nullptr, 4096, MEM_COMMIT | MEM_RESERVE, PAGE_NOACCESS);
  ASSERT_NE(inaccessible, nullptr);
  EXPECT_FALSE(is_memory_accessible(inaccessible, sizeof(void*), false));
  void* out = reinterpret_cast<void*>(static_cast<uintptr_t>(0x1234));
  EXPECT_FALSE(safe_read_pointer(inaccessible, out));
  EXPECT_EQ(out, reinterpret_cast<void*>(static_cast<uintptr_t>(0x1234)));
  ASSERT_TRUE(VirtualFree(inaccessible, 0, MEM_RELEASE) != FALSE);

  void* freed = allocate_page();
  ASSERT_NE(freed, nullptr);
  ASSERT_TRUE(VirtualFree(freed, 0, MEM_RELEASE) != FALSE);
  EXPECT_FALSE(is_memory_accessible(freed, sizeof(void*), false));
  EXPECT_FALSE(safe_read_pointer(freed, out));

  void* page = allocate_page();
  ASSERT_NE(page, nullptr);
  *static_cast<void**>(page) =
      reinterpret_cast<void*>(static_cast<uintptr_t>(0xAAAA));
  DWORD old_protect = 0;
  ASSERT_TRUE(VirtualProtect(page, 4096, PAGE_READONLY, &old_protect) != FALSE);
  EXPECT_TRUE(is_memory_accessible(page, sizeof(void*), false));
  EXPECT_FALSE(is_memory_accessible(page, sizeof(void*), true));
  EXPECT_TRUE(safe_read_pointer(page, out));
  EXPECT_EQ(out, reinterpret_cast<void*>(static_cast<uintptr_t>(0xAAAA)));
  EXPECT_TRUE(safe_write_pointer(
      page, reinterpret_cast<void*>(static_cast<uintptr_t>(0xBBBB))));
  EXPECT_EQ(*static_cast<void**>(page),
            reinterpret_cast<void*>(static_cast<uintptr_t>(0xBBBB)));
  MEMORY_BASIC_INFORMATION info{};
  ASSERT_EQ(VirtualQuery(page, &info, sizeof(info)), sizeof(info));
  EXPECT_EQ(info.Protect, PAGE_READONLY);
  ASSERT_TRUE(VirtualFree(page, 0, MEM_RELEASE) != FALSE);

  int local = 0;
  EXPECT_FALSE(perfcattle::is_address_in_loaded_module(&local));
  EXPECT_TRUE(perfcattle::is_address_in_loaded_module(
      reinterpret_cast<void*>(&fake_hook_slot)));
}

TEST(D3D12PatchRegistry, PatchesRestoresAndRejectsDoublePatch) {
  perfcattle::D3D12PatchRegistry registry(false);
  void* page = allocate_page();
  ASSERT_NE(page, nullptr);
  ULONGLONG* slot = static_cast<ULONGLONG*>(page);
  void* original = reinterpret_cast<void*>(static_cast<uintptr_t>(0x1111));
  void* replacement = reinterpret_cast<void*>(static_cast<uintptr_t>(0x2222));
  *slot = reinterpret_cast<ULONGLONG>(original);

  ASSERT_TRUE(registry.patch_iat_slot(slot, original, replacement));
  EXPECT_EQ(*slot, reinterpret_cast<ULONGLONG>(replacement));
  EXPECT_EQ(registry.iat_patch_count(), 1u);
  // A second patch is rejected because the slot no longer holds the original.
  EXPECT_FALSE(registry.patch_iat_slot(slot, original, replacement));
  EXPECT_EQ(registry.iat_patch_count(), 1u);

  DWORD* entry = reinterpret_cast<DWORD*>(static_cast<uint8_t*>(page) + 64);
  *entry = 0x100u;
  ASSERT_TRUE(registry.patch_export_rva(entry, 0x100u, 0x200u));
  EXPECT_EQ(*entry, 0x200u);
  EXPECT_EQ(registry.export_patch_count(), 1u);
  EXPECT_FALSE(registry.patch_export_rva(entry, 0x100u, 0x200u));
  EXPECT_EQ(registry.export_patch_count(), 1u);

  registry.restore();
  EXPECT_EQ(*slot, reinterpret_cast<ULONGLONG>(original));
  EXPECT_EQ(*entry, 0x100u);
  EXPECT_EQ(registry.verify_restored(), 0u);

  // Restore/verify are idempotent and record no warnings.
  registry.restore();
  EXPECT_EQ(registry.verify_restored(), 0u);
  EXPECT_TRUE(registry.warnings().empty());
  ASSERT_TRUE(VirtualFree(page, 0, MEM_RELEASE) != FALSE);
}

TEST(D3D12PatchRegistry, RestoreSkipsFreedSlotWithWarning) {
  perfcattle::D3D12PatchRegistry registry(false);
  void* page = allocate_page();
  ASSERT_NE(page, nullptr);
  ULONGLONG* slot = static_cast<ULONGLONG*>(page);
  void* original = reinterpret_cast<void*>(static_cast<uintptr_t>(0x1111));
  void* replacement = reinterpret_cast<void*>(static_cast<uintptr_t>(0x2222));
  *slot = reinterpret_cast<ULONGLONG>(original);
  ASSERT_TRUE(registry.patch_iat_slot(slot, original, replacement));
  DWORD* entry = reinterpret_cast<DWORD*>(static_cast<uint8_t*>(page) + 64);
  *entry = 0x10u;
  ASSERT_TRUE(registry.patch_export_rva(entry, 0x10u, 0x20u));

  ASSERT_TRUE(VirtualFree(page, 0, MEM_RELEASE) != FALSE);

  // Restoring must not touch unmapped memory; skipped restores are recorded
  // as warnings AND counted as verification failures.
  registry.restore();
  EXPECT_GE(registry.warnings().size(), 2u);
  EXPECT_EQ(registry.verify_restored(), 2u);
}

TEST(D3D12PatchRegistry, RestoreLeavesExternallyChangedSlotAlone) {
  perfcattle::D3D12PatchRegistry registry(false);
  void* page = allocate_page();
  ASSERT_NE(page, nullptr);
  ULONGLONG* slot = static_cast<ULONGLONG*>(page);
  void* original = reinterpret_cast<void*>(static_cast<uintptr_t>(0x1111));
  void* replacement = reinterpret_cast<void*>(static_cast<uintptr_t>(0x2222));
  *slot = reinterpret_cast<ULONGLONG>(original);
  ASSERT_TRUE(registry.patch_iat_slot(slot, original, replacement));
  // Another component replaced the slot again; restore must not clobber it.
  void* other = reinterpret_cast<void*>(static_cast<uintptr_t>(0x3333));
  *slot = reinterpret_cast<ULONGLONG>(other);
  registry.restore();
  EXPECT_EQ(*slot, reinterpret_cast<ULONGLONG>(other));
  // The restore was skipped (slot no longer matched our patch); verify must
  // report it as a failure rather than passing.
  EXPECT_EQ(registry.verify_restored(), 1u);
  ASSERT_TRUE(VirtualFree(page, 0, MEM_RELEASE) != FALSE);
}

TEST(D3D12FunctionHooks, InstallIsIdempotentAndRestoresPatches) {
  std::string error;
  ASSERT_TRUE(perfcattle::d3d12_install_function_hooks(&error)) << error;
  size_t iat_first = 0;
  size_t export_first = 0;
  perfcattle::d3d12_function_patch_counts(&iat_first, &export_first);
  EXPECT_GT(export_first, 0u);
  EXPECT_GT(iat_first, 0u);
  EXPECT_GT(iat_first + export_first, 0u);
  // While installed every patched slot differs from its original value.
  EXPECT_EQ(perfcattle::d3d12_verify_function_hooks_restored(),
            iat_first + export_first);

  // A second install must not double-patch or allocate new patches.
  ASSERT_TRUE(perfcattle::d3d12_install_function_hooks(&error)) << error;
  size_t iat_second = 0;
  size_t export_second = 0;
  perfcattle::d3d12_function_patch_counts(&iat_second, &export_second);
  EXPECT_EQ(iat_second, iat_first);
  EXPECT_EQ(export_second, export_first);

  perfcattle::d3d12_restore_function_hooks();
  EXPECT_EQ(perfcattle::d3d12_verify_function_hooks_restored(), 0u);
  // Patch records are retained until verification/next install so teardown
  // verification can re-read every slot.
  size_t iat_after_restore = 0;
  size_t export_after_restore = 0;
  perfcattle::d3d12_function_patch_counts(&iat_after_restore,
                                         &export_after_restore);
  EXPECT_EQ(iat_after_restore, iat_first);
  EXPECT_EQ(export_after_restore, export_first);
  // Restoring again is safe.
  perfcattle::d3d12_restore_function_hooks();
  EXPECT_EQ(perfcattle::d3d12_verify_function_hooks_restored(), 0u);

  // Re-installing after restore clears stale records and patches the same
  // surface again.
  ASSERT_TRUE(perfcattle::d3d12_install_function_hooks(&error)) << error;
  size_t iat_reinstalled = 0;
  size_t export_reinstalled = 0;
  perfcattle::d3d12_function_patch_counts(&iat_reinstalled,
                                         &export_reinstalled);
  EXPECT_EQ(iat_reinstalled, iat_first);
  EXPECT_EQ(export_reinstalled, export_first);
  EXPECT_EQ(perfcattle::d3d12_verify_function_hooks_restored(),
            iat_reinstalled + export_reinstalled);
  perfcattle::d3d12_restore_function_hooks();
  EXPECT_EQ(perfcattle::d3d12_verify_function_hooks_restored(), 0u);
}

TEST(D3D12CommandListHooks,
     ForwardsArgumentsBindsInitialPsoAndSingleHandleRts) {
  EnableGuard enable_guard;
  perfcattle::d3d12_reset_object_hook_registry_for_testing();
  perfcattle::set_d3d12_hooks_enabled(true);
  g_fake_list_calls = FakeListCalls{};

  TempDir dir;
  auto& state = perfcattle::global_d3d12_capture_state();

  D3D12_CPU_DESCRIPTOR_HANDLE handle0{};
  handle0.ptr = static_cast<SIZE_T>(0x500000ull);
  D3D12_CPU_DESCRIPTOR_HANDLE handle1{};
  handle1.ptr = static_cast<SIZE_T>(0x500040ull);
  const uint32_t rtv0_id = state.register_resource(
      static_cast<uint64_t>(handle0.ptr), make_record("rtv", "rtv0"));
  const uint32_t rtv1_id = state.register_resource(
      static_cast<uint64_t>(handle1.ptr), make_record("rtv", "rtv1"));
  ASSERT_NE(rtv0_id, 0u);
  ASSERT_NE(rtv1_id, 0u);
  ASSERT_NE(rtv0_id, rtv1_id);

  auto* fake_pso =
      reinterpret_cast<ID3D12PipelineState*>(static_cast<uintptr_t>(0x600000));
  const uint32_t pso_id = state.register_resource(
      perfcattle::d3d12_pointer_key(fake_pso),
      make_record("pipeline_state", "pso"));
  ASSERT_NE(pso_id, 0u);
  const uint32_t swap_id = state.register_resource(
      0x700000ull, make_record("swapchain", "swapchain"));
  ASSERT_NE(swap_id, 0u);

  void* list_storage[1] = {fake_command_list_vtable()};
  void* list_object = list_storage;
  g_fake_device_list_target = list_object;
  const uint32_t list_id = state.register_resource(
      perfcattle::d3d12_pointer_key(list_object),
      make_record("command_list", "list"));
  ASSERT_NE(list_id, 0u);

  void* device_storage[1] = {fake_device_vtable()};
  void* device_object = device_storage;
  perfcattle::d3d12_install_device_hooks(
      reinterpret_cast<ID3D12Device*>(device_object));

  state.set_capture_directory(dir.path);
  ASSERT_TRUE(state.begin_capture(1u)) << state.last_error();

  void* created = nullptr;
  ID3D12Device* device = reinterpret_cast<ID3D12Device*>(device_object);
  const HRESULT create_hr = device->CreateCommandList(
      0, D3D12_COMMAND_LIST_TYPE_DIRECT, nullptr, fake_pso,
      IID_ID3D12GraphicsCommandList, &created);
  ASSERT_EQ(create_hr, S_OK);
  ASSERT_EQ(created, list_object);

  ID3D12GraphicsCommandList* list =
      reinterpret_cast<ID3D12GraphicsCommandList*>(list_object);

  // ClearRenderTargetView must forward num_rects and the rect list.
  const float clear_color[4] = {0.25f, 0.5f, 0.75f, 1.0f};
  D3D12_RECT clear_rects[2] = {{0, 0, 64, 64}, {64, 64, 128, 128}};
  list->ClearRenderTargetView(handle0, clear_color, 2, clear_rects);
  EXPECT_EQ(g_fake_list_calls.clear_rtv.ptr, handle0.ptr);
  for (int i = 0; i < 4; ++i) {
    EXPECT_FLOAT_EQ(g_fake_list_calls.clear_color[i], clear_color[i]);
  }
  EXPECT_EQ(g_fake_list_calls.clear_rect_count, 2u);
  EXPECT_EQ(g_fake_list_calls.clear_rects, clear_rects);

  // With RTsSingleHandleToDescriptorRange only rtvs[0] is a valid pointer;
  // subsequent descriptors are derived using the RTV increment size (64).
  D3D12_CPU_DESCRIPTOR_HANDLE bogus_second{};
  bogus_second.ptr = static_cast<SIZE_T>(0xDEADBEEFull);
  D3D12_CPU_DESCRIPTOR_HANDLE single_range[2] = {handle0, bogus_second};
  list->OMSetRenderTargets(2, single_range, TRUE, nullptr);
  EXPECT_EQ(g_fake_list_calls.om_count, 2u);
  EXPECT_EQ(g_fake_list_calls.om_single, TRUE);
  EXPECT_EQ(g_fake_list_calls.om_first.ptr, handle0.ptr);

  // The initial PSO from CreateCommandList must be bound; no SetPipelineState.
  list->DrawInstanced(3, 1, 0, 0);

  list->DrawIndexedInstanced(6, 2, 1, 3, 4);
  EXPECT_EQ(g_fake_list_calls.draw_indexed_count, 6u);

  list->Dispatch(4, 2, 1);
  EXPECT_EQ(g_fake_list_calls.dispatch_x, 4u);

  state.record_present(swap_id, 0u, 0u);

  perfcattle::CaptureDocument doc;
  ASSERT_NO_THROW(doc = perfcattle::CaptureReader::read(dir.path));
  ASSERT_EQ(doc.events.size(), 5u);
  const auto& clear = doc.events[0];
  EXPECT_EQ(clear.kind, "clear");
  EXPECT_EQ(clear.details.at("rtv").get<uint32_t>(), rtv0_id);
  EXPECT_EQ(clear.details.value("num_rects", 0u), 2u);

  const auto& draw = doc.events[1];
  EXPECT_EQ(draw.name, "DrawInstanced");
  EXPECT_EQ(draw.details.at("pipeline_state").get<uint32_t>(), pso_id);
  EXPECT_EQ(draw.details.at("command_list").get<uint32_t>(), list_id);
  EXPECT_EQ(draw.details.at("render_targets"),
            nlohmann::json::array({rtv0_id, rtv1_id}));

  const auto& indexed = doc.events[2];
  EXPECT_EQ(indexed.name, "DrawIndexedInstanced");
  EXPECT_EQ(indexed.details.at("index_count").get<uint32_t>(), 6u);
  EXPECT_EQ(indexed.details.at("instance_count").get<uint32_t>(), 2u);
  EXPECT_EQ(indexed.details.at("start_index").get<uint32_t>(), 1u);
  EXPECT_EQ(indexed.details.at("base_vertex").get<int32_t>(), 3);
  EXPECT_EQ(indexed.details.at("start_instance").get<uint32_t>(), 4u);
  EXPECT_EQ(indexed.details.at("pipeline_state").get<uint32_t>(), pso_id);
  EXPECT_EQ(indexed.details.at("render_targets"),
            nlohmann::json::array({rtv0_id, rtv1_id}));

  const auto& dispatch = doc.events[3];
  EXPECT_EQ(dispatch.kind, "dispatch");
  EXPECT_EQ(dispatch.details.at("thread_group_count_x").get<uint32_t>(), 4u);
  EXPECT_EQ(dispatch.details.at("thread_group_count_y").get<uint32_t>(), 2u);
  EXPECT_EQ(dispatch.details.at("thread_group_count_z").get<uint32_t>(), 1u);
  EXPECT_EQ(dispatch.details.at("pipeline_state").get<uint32_t>(), pso_id);

  perfcattle::set_d3d12_hooks_enabled(false);
  perfcattle::d3d12_restore_object_hooks();
  perfcattle::set_d3d12_hooks_enabled(true);
  perfcattle::d3d12_reset_object_hook_registry_for_testing();
}
