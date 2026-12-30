# -*- coding: utf-8 -*-
"""Unity 采集后端。

两种后端实现同一组语义：

- ``HelperBackend``   游戏内集成 PerfCattleCapture.cs，通过设备文件 + 本机端口命令
- ``ProtocolBackend`` 直接模拟 Unity Editor 的 PlayerConnection 协议

上层 ``UnityCapture`` 只负责选择后端、创建暂存目录、写 meta 和归档，
不关心具体是哪种传输方式。新增后端只需实现 ``start/snapshot/stop/close``。
"""
import json
import os
import posixpath
import socket
import subprocess
import threading
import time

from logzero import logger

from perfcattle.core.adb_client import adb
from perfcattle.core.subprocess_utils import run_hidden
from perfcattle.unity.frame_analysis import analyze_frame_debugger
from perfcattle.unity.frame_assets import encode_png
from perfcattle.unity.protocol import DEFAULT_CAPTURE_FLAGS, UnityProtocolSession
from perfcattle.unity.snapshot_parser import NewSnapshotReader, SnapshotParseError

DEVICE_DIR_TEMPLATE = "/sdcard/Android/data/{pkg}/files/perfcattle"
PROFILER_FILE = "profiler.raw"
PORT_FILE = "port.txt"
COMMAND_PORT = 39777

# Snapshot file headers (little-endian magic at byte 0).
#   .snap      CD CD AB AE (0xAEABCDCD) new snapshot format written by
#              Unity.Profiling.Memory.MemoryProfiler.TakeSnapshot; required for
#              Native Allocations / Memory Labels in Memory Profiler 1.1+
#   .snapshot  01 ED BC FA (0xFABCED01) legacy PlayerConnection snapshot
SNAPSHOT_MAGIC_NEW = b"\xcd\xcd\xab\xae"
SNAPSHOT_MAGIC_LEGACY = b"\x01\xed\xbc\xfa"
SNAPSHOT_FORMAT_NEW = "new"
SNAPSHOT_FORMAT_LEGACY = "legacy"
SNAPSHOT_FORMAT_UNKNOWN = "unknown"

# CaptureFlags used by the helper's TakeSnapshot call when the caller does not
# override them. Bits: ManagedObjects=1, NativeObjects=2, NativeAllocations=4,
# NativeAllocationSites=8, NativeStackTraces=16.
DEFAULT_SNAPSHOT_FLAGS = DEFAULT_CAPTURE_FLAGS


def _capture_flags(path, requested):
    # Development players can silently strip unsupported sites and call stacks.
    try:
        with NewSnapshotReader(path) as reader:
            actual, = reader._entry_single_typed('Metadata_CaptureFlags', 'I')
    except (OSError, SnapshotParseError):
        return requested, None
    if actual != requested:
        return actual, 'Requested flags {}, captured {}. Check snapshot coverage.'.format(requested, actual)
    return actual, None


def detect_snapshot_format(path):
    """Classify a snapshot file by its header magic."""
    try:
        with open(path, "rb") as fp:
            head = fp.read(4)
    except OSError:
        return SNAPSHOT_FORMAT_UNKNOWN
    if head.startswith(SNAPSHOT_MAGIC_NEW):
        return SNAPSHOT_FORMAT_NEW
    if head.startswith(SNAPSHOT_MAGIC_LEGACY):
        return SNAPSHOT_FORMAT_LEGACY
    return SNAPSHOT_FORMAT_UNKNOWN


def _run(args, timeout=None):
    """Run an adb command, return (returncode, stdout)."""
    try:
        proc = run_hidden(
            args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout
        )
        return proc.returncode, proc.stdout.decode("utf-8", errors="replace").strip()
    except subprocess.TimeoutExpired:
        return -1, "timeout"
    except Exception as e:
        return -1, str(e)


class HelperBackend(object):
    """采集后端：游戏内 PerfCattleCapture 组件。"""

    mode = "helper"

    def __init__(self, device_id, pkg_name, pid, device_dir, staging_dir):
        self.device = device_id
        self.pkg = pkg_name
        self.pid = pid
        self.device_dir = device_dir
        self.staging_dir = staging_dir
        self.local_port = None
        self.remote_port = None
        self.remote_log = None
        self.unity_version = None
        self.product_name = None
        self.available = False
        self.files = []
        self.deep_profiling = False
        self.areas = None
        self.enabled_categories = None
        self.ignored_options = []
        self.metrics_supported = None
        self.metrics_reason = None
        self.last_stats = None

    # ------------------------------------------------------------- adb

    def _shell(self, cmd, timeout=8):
        return _run(
            [adb.adb_path, "-s", self.device, "shell", cmd], timeout=timeout
        )

    def _forward(self, remote_port):
        code, out = _run(
            [adb.adb_path, "-s", self.device, "forward", "tcp:0",
             "tcp:{}".format(remote_port)],
            timeout=10,
        )
        if code != 0 or not out.isdigit():
            raise RuntimeError("adb forward failed: {}".format(out))
        return int(out)

    def _unforward(self):
        if self.local_port:
            _run(
                [adb.adb_path, "-s", self.device, "forward", "--remove",
                 "tcp:{}".format(self.local_port)],
                timeout=10,
            )
            self.local_port = None

    def _device_file_size(self, path):
        code, out = self._shell('stat -c %s "{}"'.format(path))
        if code == 0 and out.isdigit():
            return int(out)
        return -1

    def _pull(self, remote, local):
        os.makedirs(os.path.dirname(local), exist_ok=True)
        code, out = _run([adb.adb_path, "-s", self.device, "pull", remote, local])
        if code != 0 or not os.path.exists(local):
            raise RuntimeError("adb pull failed: {}".format(out))
        return os.path.getsize(local)

    def _read_port(self):
        code, out = self._shell(
            'cat "{}"'.format(posixpath.join(self.device_dir, PORT_FILE))
        )
        if code != 0 or not out.strip().isdigit():
            return None
        return int(out.strip())

    # --------------------------------------------------------- channel

    def _connect(self):
        sock = socket.create_connection(("127.0.0.1", self.local_port), timeout=8)
        sock.settimeout(8)
        return sock

    def _readline(self, sock):
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        return buf.decode("utf-8", errors="replace").strip()

    def _command(self, command, timeout=8):
        sock = self._connect()
        try:
            sock.settimeout(timeout)
            sock.sendall((command + "\n").encode("utf-8"))
            return self._readline(sock)
        finally:
            sock.close()

    def _open_channel(self):
        port = self._read_port()
        if not port:
            raise RuntimeError(
                "PerfCattleCapture helper not found in {}".format(self.device_dir)
            )
        if self.remote_port != port or self.local_port is None:
            self._unforward()
            self.local_port = self._forward(port)
            self.remote_port = port

    def _ensure_channel(self):
        if self.local_port is None:
            self._open_channel()
            return
        try:
            reply = self._command("ping", timeout=5)
            if reply.startswith("ok"):
                return
        except OSError:
            pass
        self._open_channel()

    # ----------------------------------------------------- game stats

    @staticmethod
    def _parse_stats_reply(reply):
        """Parse ``ok <json>`` from the helper's stats command."""
        text = (reply or "").strip()
        if text.startswith("err"):
            reason = text[3:].strip() or "helper_error"
            return {
                "available": False,
                "reason": "helper_outdated" if "unknown_command" in reason else reason,
            }
        _, _, payload = text.partition(" ")
        if not payload.strip().startswith("{"):
            return {"available": False, "reason": "invalid_stats_reply"}
        try:
            data = json.loads(payload)
        except ValueError:
            return {"available": False, "reason": "invalid_stats_json"}
        if not isinstance(data, dict):
            return {"available": False, "reason": "invalid_stats_json"}
        data.setdefault("available", False)
        return data

    def _detect_stats(self):
        try:
            reply = self._command("stats", timeout=5)
        except OSError as e:
            self.metrics_supported = None
            self.metrics_reason = "stats_channel_error: {}".format(e)
            return
        data = self._parse_stats_reply(reply)
        if (reply or "").strip().startswith("err"):
            self.metrics_supported = False
            self.metrics_reason = data.get("reason", "helper_error")
            return
        if data.get("reason") == "invalid_stats_reply":
            self.metrics_supported = False
            self.metrics_reason = "invalid_stats_reply"
            return
        self.metrics_supported = True
        self.metrics_reason = None
        self.last_stats = data

    def stats(self):
        """Return live Unity counters reported by the in-game helper."""
        if not self.available:
            return {"available": False, "reason": "not_running"}
        if self.metrics_supported is False:
            return {"available": False, "reason": self.metrics_reason}
        try:
            self._ensure_channel()
            reply = self._command("stats", timeout=5)
        except OSError as e:
            return {"available": False, "reason": "helper_unreachable", "msg": str(e)}
        data = self._parse_stats_reply(reply)
        if data.get("reason") == "helper_outdated":
            self.metrics_supported = False
            self.metrics_reason = "helper_outdated"
        self.last_stats = data
        return data

    # ------------------------------------------------------------- api

    def start(self, deep_profiling=False, areas=None):
        self._open_channel()
        reply = self._command("ping", timeout=6)
        if not reply.startswith("ok"):
            raise RuntimeError("unexpected helper reply: {}".format(reply))
        parts = reply.split(" ")
        self.unity_version = parts[1] if len(parts) > 1 else "unknown"
        self.product_name = parts[2] if len(parts) > 2 else ""
        stamp = os.path.basename(self.staging_dir).replace("unity_", "")
        self.remote_log = None
        rotate = self._command("start unity_{}".format(stamp), timeout=10)
        if rotate.startswith("ok") and len(rotate.split()) > 1:
            self.remote_log = rotate.split()[1]
        elif rotate.startswith("err"):
            # The helper could not rotate the log (main thread timeout, missing
            # permissions). Failing here is better than recording nothing and
            # reporting a successful empty capture.
            raise RuntimeError(
                "helper could not start the profiler log: {}".format(
                    rotate[4:].strip() or rotate
                )
            )
        self.available = True
        self._detect_stats()
        # The in-game helper captures in managed code and has no PlayerConnection
        # channel, so deep profiling / category selection cannot be applied here.
        self.deep_profiling = False
        self.areas = None
        self.ignored_options = []
        if deep_profiling:
            self.ignored_options.append("deep_profiling")
        if areas is not None:
            self.ignored_options.append("areas")
        if self.ignored_options:
            logger.warning(
                "[Unity] helper backend ignores options: {}".format(
                    ", ".join(self.ignored_options)
                )
            )
        logger.info(
            "[Unity] helper backend attached: {} (port {})".format(
                self.unity_version, self.remote_port
            )
        )
        return {
            "unity_version": self.unity_version,
            "product_name": self.product_name,
            "port": self.remote_port,
            "deep_profiling": False,
            "areas": None,
            "ignored_options": self.ignored_options,
        }

    def set_options(self, deep_profiling=None, areas=None):
        raise RuntimeError(
            "helper backend cannot change deep profiling or profiler modules"
        )

    def begin_record(self):
        """Rotate the on-device profiler log at recording start.

        Attaching only needs the stats channel; the binary log that is
        archived with the report must begin at the Start click. Rotating the
        helper log discards the frames captured while only the panel was
        live, so ``profiler.raw`` matches the system-metric timeline.
        """
        import time

        if not self.available:
            return None
        stamp = "record_{}".format(
            time.strftime("%Y%m%d_%H%M%S", time.localtime())
        )
        try:
            reply = self._command("start unity_{}".format(stamp), timeout=10)
        except OSError as e:
            logger.warning("[Unity] cannot rotate helper log: {}".format(e))
            return None
        parts = (reply or "").split()
        if not reply.startswith("ok") or len(parts) < 2:
            logger.warning(
                "[Unity] helper did not rotate log: {}".format(reply)
            )
            return None
        previous = self.remote_log
        self.remote_log = parts[1]
        if previous and previous != self.remote_log:
            self._shell('rm -f "{}"'.format(previous))
        logger.info("[Unity] recording started: {}".format(self.remote_log))
        return self.remote_log

    def snapshot(self, name, flags=None):
        self._ensure_channel()
        command = "snapshot {}".format(name)
        if flags is not None:
            command += " {}".format(int(flags))
        sock = None
        try:
            sock = self._connect()
            sock.sendall((command + "\n").encode("utf-8"))
            first = self._readline(sock)
            if not first.startswith("started"):
                if first.startswith("ok"):
                    raise RuntimeError("helper did not report a snapshot path")
                raise RuntimeError(first or "snapshot request failed")
            sock.settimeout(300)
            final = self._readline(sock)
        finally:
            if sock is not None:
                sock.close()

        if not final.startswith("ok"):
            raise RuntimeError(final or "snapshot failed")
        parts = final.split()
        remote = parts[1] if len(parts) > 1 else posixpath.join(
            self.device_dir, "{}.snap".format(name)
        )
        local = os.path.join(self.staging_dir, posixpath.basename(remote))
        size = self._pull(remote, local)
        self._shell('rm -f "{}"'.format(remote))
        fmt = detect_snapshot_format(local)
        effective_flags = DEFAULT_SNAPSHOT_FLAGS if flags is None else int(flags)
        warning = None
        if fmt == SNAPSHOT_FORMAT_NEW:
            effective_flags, warning = _capture_flags(local, effective_flags)
        elif fmt == SNAPSHOT_FORMAT_LEGACY:
            warning = (
                "helper returned a legacy-format snapshot; update "
                "PerfCattleCapture.cs and use a Unity 2022.2+ Development Build "
                "to capture Native Allocations / Memory Labels"
            )
        elif fmt == SNAPSHOT_FORMAT_UNKNOWN:
            warning = "unrecognized snapshot header; verify it opens in Memory Profiler"
        self.files.append({"name": os.path.basename(local), "size": size})
        return {
            "file": local,
            "name": os.path.basename(local),
            "size": size,
            "format": fmt,
            "flags": effective_flags,
            "warning": warning,
        }

    def stop(self, discard=False):
        result = {"status": 1, "files": []}
        try:
            if self.available:
                try:
                    self._command("stop", timeout=10)
                except OSError:
                    pass
                # Poll the device file until it stops growing instead of
                # guessing with a fixed sleep; a long capture can still be
                # flushing when 0.8 s have passed.
                self._wait_file_settled()
            remote = self.remote_log or posixpath.join(self.device_dir, PROFILER_FILE)
            if discard:
                # Auto-connect closed before recording: drop the device log
                # instead of pulling a potentially large file.
                self._shell('rm -f "{}"'.format(remote))
                result["profiler_size"] = 0
                return result
            size = self._device_file_size(remote)
            if size > 0:
                local = os.path.join(self.staging_dir, posixpath.basename(remote))
                pulled = self._pull(remote, local)
                self.files.append({"name": os.path.basename(local), "size": pulled})
                result["profiler_size"] = pulled
                result["files"].append(
                    {"name": os.path.basename(local), "size": pulled}
                )
            else:
                result["profiler_size"] = 0
        finally:
            self.close()
            self.available = False
        result["files"] = self.files
        return result

    def _wait_file_settled(self, timeout=8.0, idle=0.4):
        """Wait until the device profiler log stops growing."""
        import time

        remote = self.remote_log
        if not remote:
            time.sleep(idle)
            return
        deadline = time.monotonic() + timeout
        last_size = -1
        stable_since = time.monotonic()
        while time.monotonic() < deadline:
            size = self._device_file_size(remote)
            if size != last_size:
                last_size = size
                stable_since = time.monotonic()
            elif time.monotonic() - stable_since >= idle:
                return
            time.sleep(0.1)

    def close(self):
        self._unforward()

    def _pause_command(self, command, timeout=8):
        self._ensure_channel()
        reply = self._command(command, timeout=timeout)
        if not (reply or "").startswith("ok"):
            raise RuntimeError(reply or "helper pause command failed")
        return reply

    def pause(self, timeout=8):
        self._pause_command("pause", timeout=timeout)
        return True

    def resume(self, timeout=8):
        self._pause_command("resume", timeout=timeout)
        return True

    def step(self, frames=1, timeout=8):
        try:
            frames = int(frames)
        except (TypeError, ValueError):
            raise ValueError("frames must be an integer")
        if frames < 1:
            raise ValueError("frames must be positive")
        self._pause_command("step {}".format(frames), timeout=timeout)
        return True

    def status(self):
        return {
            "unity_version": self.unity_version,
            "product_name": self.product_name,
            "port": self.remote_port,
            "bytes": None,
            "deep_profiling": self.deep_profiling,
            "areas": self.areas,
            "enabled_categories": self.enabled_categories,
            "ignored_options": self.ignored_options,
            "metrics_supported": self.metrics_supported,
            "metrics_reason": self.metrics_reason,
        }


class ProtocolBackend(object):
    """采集后端：直接使用 Unity PlayerConnection 协议。"""

    mode = "protocol"

    def __init__(self, device_id, pkg_name, pid, staging_dir):
        self.device = device_id
        self.pkg = pkg_name
        self.pid = pid
        self.staging_dir = staging_dir
        self.session = UnityProtocolSession(device_id, pkg_name, pid)
        self.remote_log = None
        self.unity_version = None
        self.product_name = None
        self.available = False
        self.files = []
        self.deep_profiling = False
        self.areas = None
        self.enabled_categories = None
        self.ignored_options = []
        self.metrics_supported = True
        self.metrics_reason = None
        self._helper_lock = threading.Lock()
        self._helper_local_port = None
        self._helper_remote_port = None
        self._helper_missing = False

    def start(self, deep_profiling=False, areas=None):
        info = self.session.attach()
        self.unity_version = info.label
        self.product_name = info.project
        self.remote_log = os.path.join(self.staging_dir, PROFILER_FILE)
        normalized = self.session.profile.normalize_areas(areas)
        # Attach without a raw file: the stream feeds the live panel, while
        # the archived file starts at the recording start (begin_record).
        self.session.start_profiler(
            None, deep_profiling=deep_profiling, areas=normalized
        )
        self.deep_profiling = self.session.deep_profiling
        self.areas = normalized
        self.enabled_categories = self.session.enabled_categories
        self.available = True
        logger.info(
            "[Unity] protocol backend attached: {} (port {})".format(
                self.unity_version, info.port
            )
        )
        return {
            "unity_version": self.unity_version,
            "product_name": self.product_name,
            "port": info.port,
            "features": sorted(self.session.profile.features),
            "deep_profiling": self.deep_profiling,
            "areas": self.areas,
            "enabled_categories": self.enabled_categories,
        }

    def set_options(self, deep_profiling=None, areas=None):
        """Apply Deep Profiling and/or a module subset on the live connection."""
        if not self.available:
            raise RuntimeError("unity capture is not running")
        if deep_profiling is not None:
            self.session.set_deep_profiling(deep_profiling)
            self.deep_profiling = self.session.deep_profiling
        if areas is not None:
            normalized = self.session.profile.normalize_areas(areas)
            self.session.set_areas(normalized)
            self.areas = normalized
            self.enabled_categories = self.session.enabled_categories
        return {
            "deep_profiling": self.deep_profiling,
            "areas": self.areas,
            "enabled_categories": self.enabled_categories,
        }

    def snapshot(self, name, flags=None, timeout=300):
        flags = DEFAULT_SNAPSHOT_FLAGS if flags is None else int(flags)
        source = os.path.join(self.staging_dir, name + ".snapshot")
        target = os.path.join(self.staging_dir, name + ".snap")
        self.session.take_snapshot(source, flags=flags, timeout=timeout)
        fmt = detect_snapshot_format(source)
        warning = None
        if fmt == SNAPSHOT_FORMAT_NEW:
            os.replace(source, target)
        elif fmt == SNAPSHOT_FORMAT_LEGACY:
            try:
                from perfcattle.unity.snapshot_stream import convert_snapshot

                convert_snapshot(source, target)
            except Exception as exc:
                if os.path.isfile(target):
                    os.remove(target)
                warning = "Snapshot conversion failed; kept .snapshot for report: {}".format(exc)
                logger.warning("[Unity] %s", warning)
            else:
                fmt = SNAPSHOT_FORMAT_NEW
                os.remove(source)
        else:
            warning = "Unrecognized snapshot header; kept raw .snapshot for inspection"
        local = target if fmt == SNAPSHOT_FORMAT_NEW else source
        if fmt == SNAPSHOT_FORMAT_NEW:
            flags, warning = _capture_flags(local, flags)
        size = os.path.getsize(local)
        filename = os.path.basename(local)
        self.files.append({"name": filename, "size": size})
        return {
            "file": local, "name": filename, "size": size, "format": fmt,
            "flags": flags, "warning": warning,
        }

    def frame_debugger(self, name, timeout=10):
        raw_path = os.path.join(self.staging_dir, name + ".frame-debugger.raw")
        data = self.session.capture_frame_debugger(raw_path, timeout=timeout)
        json_path = os.path.join(self.staging_dir, name + ".frame-debugger.json")
        events = data.get("events", [])
        detail_count = data.get("detail_count")
        if detail_count is None:
            detail_count = sum(1 for event in events if event.get("detail"))
        details_complete = data.get("details_complete")
        if details_complete is None:
            details_complete = detail_count == len(events)
        document = {
            "format": "perfcattle-frame-debugger",
            "format_version": 1,
            "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
            "unity_version": self.unity_version,
            "product_name": self.product_name,
            "protocol_version": data.get("protocol_version", 21),
            "frame_hash": data.get("frame_hash"),
            "draw_call_limit": data.get("draw_call_limit"),
            "total_draw_calls": data.get("total_draw_calls"),
            "event_count": data.get("event_count", len(events)),
            "detail_count": detail_count,
            "details_complete": details_complete,
            "raw_messages": data.get("messages", 0),
            "events": events,
        }
        assets = []
        preview = data.get("preview")
        if preview and preview.get("rgba") and preview.get("width") and preview.get("height"):
            screenshot_path = os.path.join(
                self.staging_dir, name + ".screenshot.png"
            )
            try:
                png = encode_png(
                    preview["rgba"], int(preview["width"]), int(preview["height"])
                )
                with open(screenshot_path, "wb") as fp:
                    fp.write(png)
                size = os.path.getsize(screenshot_path)
                screenshot_name = os.path.basename(screenshot_path)
                self.files.append({"name": screenshot_name, "size": size})
                assets.append({"name": screenshot_name, "size": size})
                document["preview"] = {
                    "file": screenshot_name,
                    "width": int(preview["width"]),
                    "height": int(preview["height"]),
                    "event_index": preview.get("event_index"),
                }
            except (OSError, ValueError) as exc:
                logger.warning("[Unity] cannot write frame preview: %s", exc)
        preview_map = {}
        preview_entries = []
        for item in data.get("event_previews") or []:
            try:
                index = int(item["index"])
            except (KeyError, TypeError, ValueError):
                continue
            thumb_name = "{}.event_{:04d}.png".format(name, index)
            thumb_path = os.path.join(self.staging_dir, thumb_name)
            try:
                with open(thumb_path, "wb") as fp:
                    fp.write(item["png"])
                size = os.path.getsize(thumb_path)
            except (OSError, KeyError) as exc:
                logger.warning("[Unity] cannot write event preview %s: %s", index, exc)
                continue
            self.files.append({"name": thumb_name, "size": size})
            assets.append({"name": thumb_name, "size": size})
            meta = {
                "file": thumb_name,
                "width": item.get("width"),
                "height": item.get("height"),
            }
            preview_map[index] = meta
            preview_entries.append({"index": index, **meta})
        if preview_map:
            document["event_previews"] = preview_entries
            for event in events:
                meta = preview_map.get(event.get("index"))
                if meta:
                    event["preview"] = meta
        if data.get("warning"):
            document["warning"] = data["warning"]
        analyze_frame_debugger(document)
        with open(json_path, "w", encoding="utf-8") as fp:
            json.dump(document, fp, ensure_ascii=False, indent=2)
        raw_size = data["size"]
        json_size = os.path.getsize(json_path)
        self.files.append({"name": os.path.basename(raw_path), "size": raw_size})
        self.files.append({"name": os.path.basename(json_path), "size": json_size})
        result = {
            "file": raw_path,
            "name": os.path.basename(raw_path),
            "size": raw_size,
            "json_file": json_path,
            "json_name": os.path.basename(json_path),
            "json_size": json_size,
            "frame_hash": document["frame_hash"],
            "missing_detail_indices": document["analysis"]["missing_detail_indices"],
            "messages": data.get("messages", 0),
            "event_count": document["event_count"],
            "detail_count": detail_count,
            "details_complete": details_complete,
            "events": events,
            "assets": assets,
        }
        if document.get("preview"):
            result["preview"] = document["preview"]
        if data.get("warning"):
            result["warning"] = data["warning"]
        return result

    def begin_record(self):
        """Restart capture so ``profiler.raw`` starts at the recording start.

        Attaching only streams for the live panel; the restarted stream brings
        a fresh PD3U header and marker metadata, so the archived file is a
        self-contained profiler capture.
        """
        self.session.begin_record(self.remote_log)
        return self.remote_log

    def stats(self):
        """Parse live counters out of the raw profiler stream."""
        if not self.available:
            return {"available": False, "reason": "not_running"}
        data = self.session.stats_snapshot()
        data.setdefault("mode", self.mode)
        return data

    def stop(self, discard=False):
        result = {"status": 1, "files": []}
        try:
            self.session.stop_profiler()
            size = 0
            if self.remote_log and os.path.exists(self.remote_log):
                size = os.path.getsize(self.remote_log)
            result["raw_complete"] = self.session.raw_complete
            if self.session.error:
                result["stream_error"] = self.session.error
            if discard:
                if self.remote_log and os.path.exists(self.remote_log):
                    try:
                        os.remove(self.remote_log)
                    except OSError:
                        pass
                result["profiler_size"] = 0
                return result
            if size > 0:
                self.files.append({"name": PROFILER_FILE, "size": size})
                result["files"].append({"name": PROFILER_FILE, "size": size})
            result["profiler_size"] = size
        finally:
            self.session.close()
            self._helper_unforward()
            self.available = False
        result["files"] = self.files
        return result

    # ------------------------------------------- helper pause/step channel

    def _helper_device_dir(self):
        return DEVICE_DIR_TEMPLATE.format(pkg=self.pkg)

    def _helper_open_channel(self):
        with self._helper_lock:
            if self._helper_local_port is not None:
                return True
            if self._helper_missing:
                return False
            path = posixpath.join(self._helper_device_dir(), PORT_FILE)
            code, out = _run(
                [
                    adb.adb_path,
                    "-s",
                    self.device,
                    "shell",
                    'cat "{}"'.format(path),
                ],
                timeout=5,
            )
            text = (out or "").strip()
            if code != 0 or not text.isdigit():
                self._helper_missing = True
                return False
            code, out = _run(
                [
                    adb.adb_path,
                    "-s",
                    self.device,
                    "forward",
                    "tcp:0",
                    "tcp:{}".format(int(text)),
                ],
                timeout=10,
            )
            local = (out or "").strip()
            if code != 0 or not local.isdigit():
                self._helper_missing = True
                return False
            self._helper_local_port = int(local)
            self._helper_remote_port = int(text)
            return True

    def _helper_unforward(self):
        with self._helper_lock:
            local = self._helper_local_port
            self._helper_local_port = None
            self._helper_remote_port = None
        if local:
            _run(
                [
                    adb.adb_path,
                    "-s",
                    self.device,
                    "forward",
                    "--remove",
                    "tcp:{}".format(local),
                ],
                timeout=10,
            )

    def _helper_command(self, command, timeout=8):
        if not self._helper_open_channel():
            raise RuntimeError(
                "PerfCattleCapture helper control channel is not available"
            )
        sock = socket.create_connection(
            ("127.0.0.1", self._helper_local_port), timeout=min(timeout, 8)
        )
        try:
            sock.settimeout(timeout)
            sock.sendall((command + "\n").encode("utf-8"))
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
            return buf.decode("utf-8", errors="replace").strip()
        finally:
            sock.close()

    def pause(self, timeout=8):
        reply = self._helper_command("pause", timeout=timeout)
        if not (reply or "").startswith("ok"):
            raise RuntimeError(reply or "helper pause failed")
        return True

    def resume(self, timeout=8):
        reply = self._helper_command("resume", timeout=timeout)
        if not (reply or "").startswith("ok"):
            raise RuntimeError(reply or "helper resume failed")
        return True

    def step(self, frames=1, timeout=8):
        try:
            frames = int(frames)
        except (TypeError, ValueError):
            raise ValueError("frames must be an integer")
        if frames < 1:
            raise ValueError("frames must be positive")
        reply = self._helper_command(
            "step {}".format(frames), timeout=timeout
        )
        if not (reply or "").startswith("ok"):
            raise RuntimeError(reply or "helper step failed")
        return True

    def close(self):
        self.session.close()
        self._helper_unforward()

    def status(self):
        return {
            "unity_version": self.unity_version,
            "product_name": self.product_name,
            "port": self.session.remote_port,
            "bytes": self.session.raw_bytes,
            "deep_profiling": self.session.deep_profiling,
            "areas": self.areas,
            "enabled_categories": self.session.enabled_categories,
            "ignored_options": [],
            "metrics_supported": True,
            "metrics_reason": None,
            "raw_complete": self.session.raw_complete,
            "stream_error": self.session.error,
        }
