#include "target_process.h"

#include "gpu_api.h"
#include "pipe_protocol.h"
#include "result.h"

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cwctype>
#include <map>
#include <system_error>
#include <utility>
#include <vector>

namespace perfcattle {
namespace {

// Stop now runs full hook teardown plus capture finalization/flush inside the
// target before Ack, so allow a generous ack window. Healthy targets ack in
// milliseconds; this only bounds a wedged target before termination.
constexpr uint32_t kStopAckTimeoutMs = 5000;
constexpr uint32_t kTerminateReapTimeoutMs = 2000;
constexpr DWORD kPipeBufferSize = 65536;

std::atomic<uint32_t> g_session_id_counter{1};
std::atomic<uint32_t> g_pipe_counter{1};

int64_t now_ms() {
  return std::chrono::duration_cast<std::chrono::milliseconds>(
             std::chrono::steady_clock::now().time_since_epoch())
      .count();
}

uint32_t next_session_id() {
  uint32_t id = g_session_id_counter.fetch_add(1, std::memory_order_relaxed);
  if (id == 0) {
    id = g_session_id_counter.fetch_add(1, std::memory_order_relaxed);
  }
  return id;
}

std::wstring make_pipe_name() {
  const uint32_t counter = g_pipe_counter.fetch_add(1, std::memory_order_relaxed);
  return L"\\\\.\\pipe\\perfcattle_gpu_" +
         std::to_wstring(static_cast<unsigned long>(GetCurrentProcessId())) + L"_" +
         std::to_wstring(static_cast<unsigned long>(counter));
}

std::string win32_error_string(DWORD code) {
  std::error_code ec(static_cast<int>(code), std::system_category());
  return std::to_string(code) + " (" + ec.message() + ")";
}

std::string wide_to_utf8(const std::wstring& wide) {
  if (wide.empty()) {
    return std::string();
  }
  const int size = WideCharToMultiByte(CP_UTF8, 0, wide.data(),
                                       static_cast<int>(wide.size()), nullptr, 0,
                                       nullptr, nullptr);
  if (size <= 0) {
    return "<unconvertible>";
  }
  std::string out(static_cast<size_t>(size), '\0');
  WideCharToMultiByte(CP_UTF8, 0, wide.data(), static_cast<int>(wide.size()),
                      out.data(), size, nullptr, nullptr);
  return out;
}

std::wstring uppercase_wide(const std::wstring& value) {
  std::wstring out;
  out.reserve(value.size());
  for (wchar_t ch : value) {
    out.push_back(static_cast<wchar_t>(std::towupper(ch)));
  }
  return out;
}

bool build_target_environment(const std::wstring& pipe_name,
                              const std::wstring& capture_path,
                              const std::wstring& api_name,
                              std::vector<wchar_t>& block, std::string& error) {
  LPWCH environment = GetEnvironmentStringsW();
  if (environment == nullptr) {
    error = "GetEnvironmentStringsW failed: " +
            win32_error_string(GetLastError());
    return false;
  }

  // map keyed by upper-case name -> (original key, value). Hidden drive entries
  // such as "=C:" keep their leading '='.
  std::map<std::wstring, std::pair<std::wstring, std::wstring>> entries;
  const wchar_t* cursor = environment;
  while (*cursor != L'\0') {
    const std::wstring entry(cursor);
    cursor += entry.size() + 1;
    if (entry.empty()) {
      continue;
    }
    size_t separator = std::wstring::npos;
    if (entry[0] == L'=') {
      separator = entry.find(L'=', 1);
    } else {
      separator = entry.find(L'=');
    }
    if (separator == std::wstring::npos) {
      continue;
    }
    const std::wstring key = entry.substr(0, separator);
    const std::wstring value = entry.substr(separator + 1);
    entries[uppercase_wide(key)] = std::make_pair(key, value);
  }
  FreeEnvironmentStringsW(environment);

  entries[L"PERFCATTLE_GPU_PIPE"] =
      std::make_pair(std::wstring(L"PERFCATTLE_GPU_PIPE"), pipe_name);
  entries[L"PERFCATTLE_GPU_CAPTURE"] =
      std::make_pair(std::wstring(L"PERFCATTLE_GPU_CAPTURE"), capture_path);
  entries[L"PERFCATTLE_GPU_API"] =
      std::make_pair(std::wstring(L"PERFCATTLE_GPU_API"), api_name);

  size_t total_length = 0;
  for (const auto& item : entries) {
    total_length += item.second.first.size() + 1 + item.second.second.size() + 1;
  }
  block.clear();
  block.reserve(total_length + 1);
  for (const auto& item : entries) {
    block.insert(block.end(), item.second.first.begin(), item.second.first.end());
    block.push_back(L'=');
    block.insert(block.end(), item.second.second.begin(), item.second.second.end());
    block.push_back(L'\0');
  }
  block.push_back(L'\0');
  return true;
}

void cancel_overlapped(HANDLE pipe, OVERLAPPED& overlapped) {
  CancelIoEx(pipe, &overlapped);
  DWORD ignored = 0;
  GetOverlappedResult(pipe, &overlapped, &ignored, TRUE);
}

std::wstring full_path_w(const std::filesystem::path& path) {
  std::vector<wchar_t> buffer(32768);
  const DWORD length =
      GetFullPathNameW(path.c_str(), static_cast<DWORD>(buffer.size()),
                       buffer.data(), nullptr);
  if (length == 0 || length >= buffer.size()) {
    return path.wstring();
  }
  return std::wstring(buffer.data(), length);
}

/* Injects `dll_path` into `process` using VirtualAllocEx +
 * WriteProcessMemory + CreateRemoteThread(LoadLibraryW), then waits for the
 * load to finish and checks that LoadLibraryW returned a module handle.
 * Frees the remote string buffer before returning. */
bool inject_dll(HANDLE process, const std::filesystem::path& dll_path,
                uint32_t timeout_ms, std::string& error) {
  const std::wstring full_path = full_path_w(dll_path);
  const size_t byte_count = (full_path.size() + 1) * sizeof(wchar_t);

  void* remote_memory = VirtualAllocEx(process, nullptr, byte_count,
                                       MEM_COMMIT | MEM_RESERVE,
                                       PAGE_READWRITE);
  if (remote_memory == nullptr) {
    error = "VirtualAllocEx failed while injecting hook DLL '" +
            wide_to_utf8(full_path) + "': " +
            win32_error_string(GetLastError());
    return false;
  }

  bool success = false;
  if (!WriteProcessMemory(process, remote_memory, full_path.c_str(),
                          byte_count, nullptr)) {
    error = "WriteProcessMemory failed while injecting hook DLL '" +
            wide_to_utf8(full_path) + "': " +
            win32_error_string(GetLastError());
  } else {
    HMODULE kernel32 = GetModuleHandleW(L"kernel32.dll");
    FARPROC load_library =
        kernel32 != nullptr ? GetProcAddress(kernel32, "LoadLibraryW")
                            : nullptr;
    if (load_library == nullptr) {
      error = "failed to resolve LoadLibraryW: " +
              win32_error_string(GetLastError());
    } else {
      HANDLE remote_thread = CreateRemoteThread(
          process, nullptr, 0,
          reinterpret_cast<LPTHREAD_START_ROUTINE>(
              reinterpret_cast<void*>(load_library)),
          remote_memory, 0, nullptr);
      if (remote_thread == nullptr) {
        error = "CreateRemoteThread(LoadLibraryW) failed while injecting hook "
                "DLL '" +
                wide_to_utf8(full_path) + "': " +
                win32_error_string(GetLastError());
      } else {
        const DWORD wait = WaitForSingleObject(remote_thread, timeout_ms);
        if (wait == WAIT_TIMEOUT) {
          TerminateThread(remote_thread, 0);
          WaitForSingleObject(remote_thread, kTerminateReapTimeoutMs);
          error = "timed out waiting for hook DLL injection: " +
                  wide_to_utf8(full_path);
        } else if (wait != WAIT_OBJECT_0) {
          error = "failed waiting for hook DLL injection thread: " +
                  win32_error_string(static_cast<DWORD>(wait));
        } else {
          DWORD exit_code = 0;
          if (!GetExitCodeThread(remote_thread, &exit_code)) {
            error = "failed to read hook DLL injection result: " +
                    win32_error_string(GetLastError());
          } else if (exit_code == 0) {
            error = "LoadLibraryW returned NULL while injecting hook DLL '" +
                    wide_to_utf8(full_path) + "'";
          } else {
            success = true;
          }
        }
        CloseHandle(remote_thread);
      }
    }
  }

  VirtualFreeEx(process, remote_memory, 0, MEM_RELEASE);
  return success;
}

}  // namespace

bool target_session_active(const TargetSession& session) noexcept {
  return session.process != nullptr && session.process != INVALID_HANDLE_VALUE &&
         session.control_pipe != nullptr &&
         session.control_pipe != INVALID_HANDLE_VALUE;
}

void close_target_session(TargetSession& session) noexcept {
  if (session.control_pipe != nullptr &&
      session.control_pipe != INVALID_HANDLE_VALUE) {
    CloseHandle(session.control_pipe);
  }
  session.control_pipe = nullptr;

  if (session.process != nullptr && session.process != INVALID_HANDLE_VALUE) {
    if (WaitForSingleObject(session.process, 0) == WAIT_TIMEOUT) {
      TerminateProcess(session.process, 1);
      WaitForSingleObject(session.process, kTerminateReapTimeoutMs);
    }
    CloseHandle(session.process);
  }
  session.process = nullptr;
}

int launch_d3d11_target(const std::wstring& exe, const std::wstring& args,
                        const std::filesystem::path& capture_path,
                        TargetSession* out,
                        const TargetLaunchOptions& options) {
  if (out != nullptr) {
    *out = TargetSession{};
  }
  if (exe.empty()) {
    set_last_error("target executable path must not be empty");
    return PC_ERR_INVALID_ARGUMENT;
  }
  if (capture_path.empty()) {
    set_last_error("capture output path must not be empty");
    return PC_ERR_INVALID_ARGUMENT;
  }
  if (out == nullptr) {
    set_last_error("TargetSession output pointer must not be null");
    return PC_ERR_INVALID_ARGUMENT;
  }
  GpuBackend backend = GpuBackend::D3D11;
  std::string api_error;
  if (!resolve_gpu_backend_option(options.api, backend, api_error)) {
    set_last_error(api_error);
    return PC_ERR_INVALID_ARGUMENT;
  }
  const std::string api_name = gpu_backend_name(backend);
  if (!options.hook_dll.empty()) {
    std::error_code hook_ec;
    const bool hook_exists = std::filesystem::exists(options.hook_dll, hook_ec);
    if (hook_ec || !hook_exists ||
        !std::filesystem::is_regular_file(options.hook_dll, hook_ec)) {
      set_last_error("hook DLL not found: " + wide_to_utf8(
                                               options.hook_dll.wstring()));
      return PC_ERR_NOT_FOUND;
    }
  }

  HANDLE pipe = INVALID_HANDLE_VALUE;
  HANDLE process = nullptr;
  HANDLE thread = nullptr;
  HANDLE connect_event = nullptr;
  std::vector<wchar_t> env_block;
  std::vector<wchar_t> exe_buffer;
  std::vector<wchar_t> command_buffer;

  auto cleanup = [&]() {
    if (connect_event != nullptr) {
      CloseHandle(connect_event);
      connect_event = nullptr;
    }
    if (pipe != INVALID_HANDLE_VALUE) {
      CloseHandle(pipe);
      pipe = INVALID_HANDLE_VALUE;
    }
    if (thread != nullptr) {
      CloseHandle(thread);
      thread = nullptr;
    }
    if (process != nullptr) {
      if (WaitForSingleObject(process, 0) == WAIT_TIMEOUT) {
        TerminateProcess(process, 1);
      }
      WaitForSingleObject(process, kTerminateReapTimeoutMs);
      CloseHandle(process);
      process = nullptr;
    }
    *out = TargetSession{};
  };

  auto fail = [&](int code, const std::string& message) -> int {
    cleanup();
    set_last_error(message);
    return code;
  };

  const std::wstring pipe_name = make_pipe_name();
  pipe = CreateNamedPipeW(
      pipe_name.c_str(),
      PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED | FILE_FLAG_FIRST_PIPE_INSTANCE,
      PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
      1, kPipeBufferSize, kPipeBufferSize, 0, nullptr);
  if (pipe == INVALID_HANDLE_VALUE) {
    return fail(PC_ERR_IO, "failed to create control pipe '" +
                               wide_to_utf8(pipe_name) + "': " +
                               win32_error_string(GetLastError()));
  }

  const std::wstring api_wide(api_name.begin(), api_name.end());
  std::string env_error;
  if (!build_target_environment(pipe_name, capture_path.wstring(), api_wide,
                                env_block, env_error)) {
    return fail(PC_ERR_INTERNAL, "failed to build target environment: " +
                                     env_error);
  }

  std::wstring command_line = L"\"" + exe + L"\"";
  if (!args.empty()) {
    command_line += L" ";
    command_line += args;
  }
  command_buffer.assign(command_line.begin(), command_line.end());
  command_buffer.push_back(L'\0');
  exe_buffer.assign(exe.begin(), exe.end());
  exe_buffer.push_back(L'\0');

  STARTUPINFOW startup{};
  startup.cb = sizeof(startup);
  PROCESS_INFORMATION process_info{};
  const BOOL created = CreateProcessW(
      exe_buffer.data(), command_buffer.data(), nullptr, nullptr, FALSE,
      CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT, env_block.data(), nullptr,
      &startup, &process_info);
  if (!created) {
    const DWORD create_error = GetLastError();
    const int code = (create_error == ERROR_FILE_NOT_FOUND ||
                      create_error == ERROR_PATH_NOT_FOUND)
                         ? PC_ERR_NOT_FOUND
                         : PC_ERR_IO;
    return fail(code, "failed to create target process '" + wide_to_utf8(exe) +
                          "': " + win32_error_string(create_error));
  }
  process = process_info.hProcess;
  thread = process_info.hThread;

  const bool inject_hook = !options.hook_dll.empty();
  if (inject_hook) {
    // The main thread stays suspended while the hook DLL loads: its worker
    // thread connects to the control pipe and sends Ready before any target
    // code runs, so D3D11CreateDevice* can be intercepted before first use.
    std::string inject_error;
    // The caller-provided handshake timeout also bounds LoadLibrary injection
    // instead of imposing a fixed 5 s floor, so CLI --timeout-ms controls the
    // whole exchange.
    const uint32_t inject_timeout =
        options.handshake_timeout_ms == 0u ? 1u : options.handshake_timeout_ms;
    if (!inject_dll(process, options.hook_dll, inject_timeout,
                    inject_error)) {
      return fail(PC_ERR_INTERNAL,
                  "failed to inject hook DLL: " + inject_error);
    }
  } else if (ResumeThread(thread) == static_cast<DWORD>(-1)) {
    const DWORD resume_error = GetLastError();
    return fail(PC_ERR_INTERNAL,
                "failed to resume target process: " +
                    win32_error_string(resume_error));
  }
  if (!inject_hook) {
    CloseHandle(thread);
    thread = nullptr;
  }

  const int64_t handshake_deadline =
      now_ms() + static_cast<int64_t>(options.handshake_timeout_ms);

  connect_event = CreateEventW(nullptr, TRUE, FALSE, nullptr);
  if (connect_event == nullptr) {
    return fail(PC_ERR_INTERNAL,
                "failed to create pipe connect event: " +
                    win32_error_string(GetLastError()));
  }

  OVERLAPPED connect_overlapped{};
  connect_overlapped.hEvent = connect_event;
  BOOL connect_ok = ConnectNamedPipe(pipe, &connect_overlapped);
  DWORD connect_error = connect_ok ? 0 : GetLastError();
  if (!connect_ok && connect_error == ERROR_PIPE_CONNECTED) {
    connect_ok = TRUE;
  }

  bool connected = connect_ok != FALSE;
  if (!connect_ok && connect_error == ERROR_IO_PENDING) {
    for (;;) {
      const int64_t remaining = handshake_deadline - now_ms();
      if (remaining <= 0) {
        cancel_overlapped(pipe, connect_overlapped);
        return fail(PC_ERR_UNAVAILABLE,
                    "timed out waiting for target to connect to control pipe");
      }
      HANDLE waits[2] = {connect_event, process};
      const DWORD wait_timeout = static_cast<DWORD>(
          remaining > 0x7FFFFFFF ? 0x7FFFFFFF : remaining);
      const DWORD wait = WaitForMultipleObjects(2, waits, FALSE, wait_timeout);
      if (wait == WAIT_OBJECT_0) {
        DWORD bytes = 0;
        if (GetOverlappedResult(pipe, &connect_overlapped, &bytes, FALSE)) {
          connected = true;
          break;
        }
        const DWORD io_error = GetLastError();
        if (io_error == ERROR_PIPE_CONNECTED) {
          connected = true;
          break;
        }
        return fail(PC_ERR_IO, "ConnectNamedPipe failed: " +
                                   win32_error_string(io_error));
      }
      if (wait == WAIT_OBJECT_0 + 1) {
        cancel_overlapped(pipe, connect_overlapped);
        DWORD exit_code = 0;
        GetExitCodeProcess(process, &exit_code);
        return fail(PC_ERR_UNAVAILABLE,
                    "target process exited with code " +
                        std::to_string(exit_code) +
                        " before connecting to control pipe");
      }
      if (wait == WAIT_TIMEOUT) {
        continue;
      }
      cancel_overlapped(pipe, connect_overlapped);
      return fail(PC_ERR_IO, "failed while waiting for target to connect: " +
                                 win32_error_string(static_cast<DWORD>(wait)));
    }
  } else if (!connected) {
    return fail(PC_ERR_IO,
                "ConnectNamedPipe failed: " +
                    win32_error_string(connect_error));
  }

  CloseHandle(connect_event);
  connect_event = nullptr;

  for (;;) {
    DWORD available = 0;
    if (!PeekNamedPipe(pipe, nullptr, 0, nullptr, &available, nullptr)) {
      const DWORD peek_error = GetLastError();
      if (peek_error == ERROR_BROKEN_PIPE ||
          peek_error == ERROR_PIPE_NOT_CONNECTED) {
        DWORD exit_code = 0;
        GetExitCodeProcess(process, &exit_code);
        return fail(PC_ERR_UNAVAILABLE,
                    "control pipe closed before Ready (target exit code " +
                        std::to_string(exit_code) + ")");
      }
      return fail(PC_ERR_IO,
                  "PeekNamedPipe failed while waiting for Ready: " +
                      win32_error_string(peek_error));
    }
    if (available > 0) {
      const int64_t remaining = handshake_deadline - now_ms();
      const int timeout = remaining <= 0
                              ? 0
                              : static_cast<int>(remaining > 0x7FFFFFFF
                                                     ? 0x7FFFFFFF
                                                     : remaining);
      PipeMessage message;
      std::string recv_error;
      if (!recv_pipe_message(pipe, message, timeout, &recv_error)) {
        return fail(recv_error.find("timed out") != std::string::npos
                        ? PC_ERR_UNAVAILABLE
                        : PC_ERR_IO,
                    "failed to receive Ready message from target: " +
                        recv_error);
      }
      if (message.type == PipeMessageType::Ready) {
        if (!message.payload.empty()) {
          return fail(PC_ERR_IO,
                      "malformed Ready message from target: unexpected payload");
        }
        break;
      }
      if (message.type == PipeMessageType::Error) {
        const std::string text(message.payload.begin(), message.payload.end());
        return fail(PC_ERR_UNAVAILABLE,
                    "target reported an error during handshake: " + text);
      }
      return fail(PC_ERR_IO,
                  "unexpected control message from target before Ready: " +
                      std::string(pipe_message_type_name(message.type)));
    }

    if (WaitForSingleObject(process, 0) == WAIT_OBJECT_0) {
      DWORD exit_code = 0;
      GetExitCodeProcess(process, &exit_code);
      return fail(PC_ERR_UNAVAILABLE,
                  "target process exited with code " +
                      std::to_string(exit_code) + " before sending Ready");
    }

    const int64_t remaining = handshake_deadline - now_ms();
    if (remaining <= 0) {
      return fail(PC_ERR_UNAVAILABLE,
                  "timed out waiting for Ready message from target");
    }
    Sleep(static_cast<DWORD>(remaining < 5 ? remaining : 5));
  }

  if (inject_hook) {
    // Ready arrived from the injected hook worker; now let the target main
    // thread run.
    if (ResumeThread(thread) == static_cast<DWORD>(-1)) {
      const DWORD resume_error = GetLastError();
      return fail(PC_ERR_INTERNAL,
                  "failed to resume target process after hook injection: " +
                      win32_error_string(resume_error));
    }
    CloseHandle(thread);
    thread = nullptr;
  }

  TargetSession session;
  session.id = next_session_id();
  session.pid = static_cast<uint32_t>(process_info.dwProcessId);
  session.process = process;
  session.control_pipe = pipe;
  *out = session;
  process = nullptr;
  pipe = INVALID_HANDLE_VALUE;
  clear_last_error();
  return PC_OK;
}

int trigger_target(TargetSession& session, uint32_t frames,
                   uint32_t timeout_ms) {
  if (frames == 0u) {
    set_last_error("frame_count must be greater than zero");
    return PC_ERR_INVALID_ARGUMENT;
  }
  if (!target_session_active(session)) {
    set_last_error("capture session is not active");
    return PC_ERR_INVALID_ARGUMENT;
  }
  if (WaitForSingleObject(session.process, 0) == WAIT_OBJECT_0) {
    set_last_error("target process has exited");
    return PC_ERR_UNAVAILABLE;
  }

  std::vector<uint8_t> payload;
  encode_u32_payload(frames, payload);

  const uint32_t bounded_timeout =
      timeout_ms == 0u
          ? 1u
          : (timeout_ms > 0x7FFFFFFFu ? 0x7FFFFFFFu : timeout_ms);
  const int io_timeout = static_cast<int>(bounded_timeout);
  std::string error;
  if (!send_pipe_message(session.control_pipe, PipeMessageType::Trigger, payload,
                         io_timeout, &error)) {
    set_last_error("failed to send trigger to target: " + error);
    return PC_ERR_IO;
  }

  PipeMessage ack;
  if (!recv_pipe_message(session.control_pipe, ack, io_timeout, &error)) {
    set_last_error("failed to receive trigger acknowledgement: " + error);
    return error.find("timed out") != std::string::npos ? PC_ERR_UNAVAILABLE
                                                         : PC_ERR_IO;
  }
  if (ack.type != PipeMessageType::Ack) {
    set_last_error("unexpected control message while waiting for trigger "
                   "acknowledgement: " +
                   std::string(pipe_message_type_name(ack.type)));
    return PC_ERR_IO;
  }
  uint32_t result_code = 0;
  if (!decode_u32_payload(ack.payload, result_code, &error)) {
    set_last_error("malformed trigger acknowledgement: " + error);
    return PC_ERR_IO;
  }
  if (result_code == static_cast<uint32_t>(PC_OK)) {
    clear_last_error();
    return PC_OK;
  }
  const int mapped =
      (result_code >= static_cast<uint32_t>(PC_ERR_INVALID_ARGUMENT) &&
       result_code <= static_cast<uint32_t>(PC_ERR_INTERNAL))
          ? static_cast<int>(result_code)
          : static_cast<int>(PC_ERR_INTERNAL);
  set_last_error("target reported trigger failure: code " +
                 std::to_string(result_code));
  return mapped;
}

int stop_target(TargetSession& session) {
  if (!target_session_active(session)) {
    if (session.process != nullptr || session.control_pipe != nullptr) {
      close_target_session(session);
    }
    clear_last_error();
    return PC_OK;
  }

  std::string ignored;
  if (send_pipe_message(session.control_pipe, PipeMessageType::Stop, {},
                        static_cast<int>(kStopAckTimeoutMs), &ignored)) {
    PipeMessage ack;
    (void)recv_pipe_message(session.control_pipe, ack,
                            static_cast<int>(kStopAckTimeoutMs), nullptr);
  }

  if (session.control_pipe != nullptr) {
    CloseHandle(session.control_pipe);
    session.control_pipe = nullptr;
  }

  if (session.process != nullptr) {
    const DWORD wait = WaitForSingleObject(session.process, 1500);
    if (wait == WAIT_TIMEOUT) {
      TerminateProcess(session.process, 1);
      WaitForSingleObject(session.process, kTerminateReapTimeoutMs);
    }
    CloseHandle(session.process);
    session.process = nullptr;
  }
  clear_last_error();
  return PC_OK;
}

}  // namespace perfcattle
