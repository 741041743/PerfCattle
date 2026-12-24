#include <gtest/gtest.h>

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include "d3d12_hook.h"
#include "d3d12_proxy.h"
#include "export_patch.h"
#include "gpu_api.h"
#include "safe_mem.h"

#include <cstdint>
#include <cstring>
#include <string>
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

  // Restoring must not touch unmapped memory; it records warnings instead.
  registry.restore();
  EXPECT_GE(registry.warnings().size(), 2u);
  EXPECT_EQ(registry.verify_restored(), 0u);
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
  EXPECT_EQ(registry.verify_restored(), 1u);
  ASSERT_TRUE(VirtualFree(page, 0, MEM_RELEASE) != FALSE);
}

TEST(D3D12FunctionHooks, InstallIsIdempotentAndRestoresPatches) {
  std::string error;
  ASSERT_TRUE(perfcattle::d3d12_install_function_hooks(&error)) << error;
  size_t iat_first = 0;
  size_t export_first = 0;
  perfcattle::d3d12_function_patch_counts(&iat_first, &export_first);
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
  // Restoring again is safe.
  perfcattle::d3d12_restore_function_hooks();
  EXPECT_EQ(perfcattle::d3d12_verify_function_hooks_restored(), 0u);
}
