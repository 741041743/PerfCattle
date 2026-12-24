// Test helper used by Task 4 controller tests. It connects to the controller's
// named pipe (no DLL injection yet), performs the Ready/Trigger/Stop handshake,
// and optionally records the injected environment for assertions.

#include "perfcattle_gpu.h"
#include "pipe_protocol.h"

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <string>
#include <vector>

namespace {

std::wstring get_env_wide(const wchar_t* name) {
  DWORD required = GetEnvironmentVariableW(name, nullptr, 0);
  if (required == 0) {
    return std::wstring();
  }
  std::vector<wchar_t> buffer(required);
  const DWORD written = GetEnvironmentVariableW(name, buffer.data(), required);
  if (written == 0 || written >= required) {
    return std::wstring();
  }
  return std::wstring(buffer.data(), written);
}

std::string wide_to_utf8(const std::wstring& wide) {
  if (wide.empty()) {
    return std::string();
  }
  const int size = WideCharToMultiByte(CP_UTF8, 0, wide.data(),
                                       static_cast<int>(wide.size()), nullptr, 0,
                                       nullptr, nullptr);
  if (size <= 0) {
    return std::string();
  }
  std::string out(static_cast<size_t>(size), '\0');
  WideCharToMultiByte(CP_UTF8, 0, wide.data(), static_cast<int>(wide.size()),
                      out.data(), size, nullptr, nullptr);
  return out;
}

void write_record(const std::string& path, const std::wstring& pipe_name,
                  const std::wstring& capture_path) {
  if (path.empty()) {
    return;
  }
  std::ofstream out(path, std::ios::binary | std::ios::trunc);
  if (!out.good()) {
    return;
  }
  out << "pid=" << static_cast<unsigned long>(GetCurrentProcessId()) << "\n";
  out << "pipe=" << wide_to_utf8(pipe_name) << "\n";
  out << "capture=" << wide_to_utf8(capture_path) << "\n";
  out.flush();
}

HANDLE connect_pipe(const std::wstring& pipe_name, uint32_t timeout_ms) {
  const auto deadline = std::chrono::steady_clock::now() +
                        std::chrono::milliseconds(timeout_ms);
  while (std::chrono::steady_clock::now() < deadline) {
    HANDLE pipe = CreateFileW(pipe_name.c_str(), GENERIC_READ | GENERIC_WRITE, 0,
                              nullptr, OPEN_EXISTING, FILE_FLAG_OVERLAPPED,
                              nullptr);
    if (pipe != INVALID_HANDLE_VALUE) {
      return pipe;
    }
    const DWORD error = GetLastError();
    if (error == ERROR_PIPE_BUSY) {
      WaitNamedPipeW(pipe_name.c_str(), 50);
    } else {
      Sleep(10);
    }
  }
  return INVALID_HANDLE_VALUE;
}

bool send_ack(HANDLE pipe, uint32_t result_code) {
  std::vector<uint8_t> payload;
  if (!perfcattle::encode_u32_payload(result_code, payload)) {
    return false;
  }
  return perfcattle::send_pipe_message(pipe, perfcattle::PipeMessageType::Ack,
                                       payload, 5000, nullptr);
}

}  // namespace

int main(int argc, char** argv) {
  bool exit_immediately = false;
  bool no_connect = false;
  bool no_ack = false;
  std::string record_path;

  for (int i = 1; i < argc; ++i) {
    const std::string arg = argv[i];
    if (arg == "--exit-immediately") {
      exit_immediately = true;
    } else if (arg == "--no-connect") {
      no_connect = true;
    } else if (arg == "--no-ack") {
      no_ack = true;
    } else if (arg == "--record" && i + 1 < argc) {
      record_path = argv[++i];
    }
  }

  const std::wstring pipe_name = get_env_wide(L"PERFCATTLE_GPU_PIPE");
  const std::wstring capture_path = get_env_wide(L"PERFCATTLE_GPU_CAPTURE");
  write_record(record_path, pipe_name, capture_path);

  if (exit_immediately) {
    return 3;
  }
  if (no_connect) {
    Sleep(60000);
    return 0;
  }
  if (pipe_name.empty()) {
    std::cerr << "pipe_client_helper: PERFCATTLE_GPU_PIPE is not set\n";
    return 2;
  }

  HANDLE pipe = connect_pipe(pipe_name, 5000);
  if (pipe == INVALID_HANDLE_VALUE) {
    std::cerr << "pipe_client_helper: failed to connect to control pipe\n";
    return 2;
  }

  if (!perfcattle::send_pipe_message(pipe, perfcattle::PipeMessageType::Ready, {},
                                     5000, nullptr)) {
    CloseHandle(pipe);
    return 4;
  }

  for (;;) {
    perfcattle::PipeMessage message;
    std::string error;
    if (!perfcattle::recv_pipe_message(pipe, message, 30000, &error)) {
      CloseHandle(pipe);
      return 4;
    }

    switch (message.type) {
      case perfcattle::PipeMessageType::Trigger: {
        uint32_t frames = 0;
        std::string decode_error;
        if (!perfcattle::decode_u32_payload(message.payload, frames,
                                            &decode_error)) {
          CloseHandle(pipe);
          return 5;
        }
        if (no_ack) {
          break;
        }
        if (!send_ack(pipe, PC_OK)) {
          CloseHandle(pipe);
          return 6;
        }
        break;
      }
      case perfcattle::PipeMessageType::Stop: {
        (void)send_ack(pipe, PC_OK);
        CloseHandle(pipe);
        return 0;
      }
      default:
        CloseHandle(pipe);
        return 7;
    }
  }
}
