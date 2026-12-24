#ifndef PERFCATTLE_GPU_TEST_STUB_SYS_SYSTEM_PROPERTIES_H
#define PERFCATTLE_GPU_TEST_STUB_SYS_SYSTEM_PROPERTIES_H

#define PROP_VALUE_MAX 92

#ifdef __cplusplus
extern "C" {
#endif

int __system_property_get(const char* name, char* value);

#ifdef __cplusplus
}
#endif

#endif  // PERFCATTLE_GPU_TEST_STUB_SYS_SYSTEM_PROPERTIES_H
