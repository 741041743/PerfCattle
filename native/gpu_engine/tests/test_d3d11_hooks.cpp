#include <gtest/gtest.h>

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include "d3d11_patch.h"
#include "d3d11_proxy_device.h"

#include <cstdint>
#include <cstring>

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
  ~EnableGuard() { perfcattle::set_d3d11_hooks_enabled(true); }
};

}  // namespace

TEST(D3D11ExportPatch, ComputeTrampolineDeltaRejectsBelowBaseAndOutOfRange) {
  using perfcattle::compute_export_trampoline_delta;
  void* base = reinterpret_cast<void*>(static_cast<uintptr_t>(0x10000000ull));
  uint32_t delta = 0;

  void* above =
      reinterpret_cast<void*>(static_cast<uintptr_t>(0x10000120ull));
  EXPECT_TRUE(compute_export_trampoline_delta(base, above, &delta));
  EXPECT_EQ(delta, 0x120u);

  void* below =
      reinterpret_cast<void*>(static_cast<uintptr_t>(0x0FFFFF00ull));
  EXPECT_FALSE(compute_export_trampoline_delta(base, below, &delta));
  EXPECT_EQ(delta, 0x120u);  // untouched on failure

  void* same = base;
  EXPECT_FALSE(compute_export_trampoline_delta(base, same, &delta));

  void* too_far = reinterpret_cast<void*>(
      static_cast<uintptr_t>(0x10000000ull + 0x100000000ull));
  EXPECT_FALSE(compute_export_trampoline_delta(base, too_far, &delta));

  EXPECT_FALSE(compute_export_trampoline_delta(nullptr, above, &delta));
  EXPECT_FALSE(compute_export_trampoline_delta(base, nullptr, &delta));
}

TEST(D3D11VtableProbe, SelectsHighestSupportedLevelAndReleasesReference) {
  using perfcattle::InterfaceVtableLevel;
  using perfcattle::probe_interface_vtable_size;
  using perfcattle::VtableSizeSelection;

  GUID high_iid = {0x11111111, 0x2222, 0x3333, {1, 2, 3, 4, 5, 6, 7, 8}};
  GUID low_iid = {0x44444444, 0x5555, 0x6666, {8, 7, 6, 5, 4, 3, 2, 1}};
  const InterfaceVtableLevel levels[] = {
      {"High", high_iid, 149u},
      {"Low", low_iid, 115u},
  };

  FakeComObject object;
  object.vptr = fake_vtable;

  object.accepted_iid = &low_iid;
  VtableSizeSelection selection = probe_interface_vtable_size(
      &object, levels, 2, 43u, "Fallback");
  EXPECT_EQ(selection.slots, 115u);
  EXPECT_STREQ(selection.interface_name, "Low");
  EXPECT_EQ(object.qi_calls, 2);
  EXPECT_EQ(object.release_calls, 1);

  object = FakeComObject{};
  object.vptr = fake_vtable;
  object.accepted_iid = &high_iid;
  selection = probe_interface_vtable_size(&object, levels, 2, 43u, "Fallback");
  EXPECT_EQ(selection.slots, 149u);
  EXPECT_STREQ(selection.interface_name, "High");
  EXPECT_EQ(object.qi_calls, 1);
  EXPECT_EQ(object.release_calls, 1);

  object = FakeComObject{};
  object.vptr = fake_vtable;
  object.accepted_iid = nullptr;
  selection = probe_interface_vtable_size(&object, levels, 2, 43u, "Fallback");
  EXPECT_EQ(selection.slots, 43u);
  EXPECT_STREQ(selection.interface_name, "Fallback");
  EXPECT_EQ(object.qi_calls, 2);
  EXPECT_EQ(object.release_calls, 0);
}

TEST(D3D11VtableInterpose, ReinterposesAfterPointerReuseAndRestores) {
  EnableGuard enable_guard;
  perfcattle::set_d3d11_hooks_enabled(true);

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

  ASSERT_TRUE(perfcattle::interpose_vtable(object, 5u, {{2u, hook}}));
  void** hooked_a = *reinterpret_cast<void***>(object);
  ASSERT_NE(hooked_a, vtable_a);
  EXPECT_EQ(hooked_a[0], vtable_a[0]);
  EXPECT_EQ(hooked_a[1], vtable_a[1]);
  EXPECT_EQ(hooked_a[2], hook);
  EXPECT_EQ(hooked_a[3], vtable_a[3]);
  EXPECT_EQ(hooked_a[4], vtable_a[4]);
  EXPECT_EQ(perfcattle::d3d11_patched_object_count(), 1u);

  // Same object, same hooked table: idempotent no-op.
  EXPECT_FALSE(perfcattle::interpose_vtable(object, 5u, {{2u, hook}}));
  EXPECT_EQ(*reinterpret_cast<void***>(object), static_cast<void*>(hooked_a));

  // Address reused by a new object: its vtable changed, so re-interpose.
  object_storage[0] = vtable_b;
  EXPECT_TRUE(perfcattle::interpose_vtable(object, 5u, {{2u, hook}}));
  void** hooked_b = *reinterpret_cast<void***>(object);
  ASSERT_NE(hooked_b, hooked_a);
  ASSERT_NE(hooked_b, vtable_b);
  EXPECT_EQ(hooked_b[0], vtable_b[0]);
  EXPECT_EQ(hooked_b[1], vtable_b[1]);
  EXPECT_EQ(hooked_b[2], hook);
  EXPECT_EQ(hooked_b[3], vtable_b[3]);
  EXPECT_EQ(hooked_b[4], vtable_b[4]);

  perfcattle::set_d3d11_hooks_enabled(false);
  perfcattle::restore_d3d11_object_hooks();
  EXPECT_EQ(object_storage[0], static_cast<void*>(vtable_b));
  EXPECT_EQ(perfcattle::d3d11_verify_object_vtables_restored(), 0u);

  // Restoring again is idempotent.
  perfcattle::restore_d3d11_object_hooks();
  EXPECT_EQ(object_storage[0], static_cast<void*>(vtable_b));

  // While disabled no new interposition happens.
  object_storage[0] = vtable_c;
  EXPECT_FALSE(perfcattle::interpose_vtable(object, 5u, {{2u, hook}}));
  EXPECT_EQ(object_storage[0], static_cast<void*>(vtable_c));
}
