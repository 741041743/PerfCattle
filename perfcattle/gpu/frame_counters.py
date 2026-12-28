# -*- coding: utf-8 -*-
"""Frame-scoped Adreno GPU hardware counters around a capture window.

Uses the bundled ``gpu_counters`` helper (KGSL ioctl, same VBIF/GBIF/RB/SP/TP
counters Snapdragon Profiler exposes) to sample a fixed counter set before and
after an Android GPU capture window.  Per-frame values are derived by
subtracting the two readings and dividing by the captured frame count, so the
result is "hardware counters attributable to the captured frame(s)" — the
closest a GLES/Vulkan API layer can get to per-pass GPU timing without a GPU
trace capture, and the same data Snapdragon Profiler's System Profiler GPU
section charts.

Counter layout follows Mesa's freedreno a7xx register descriptions (group ids
match the KGSL perfcounter groups; selector values from ``*_perfcntrs.xml``):

* group 1 (RBBM): 0=always_count (cycles), 1=always_on
* group 10 (SP/Shader Processor): 0=busy, 1=alu working, 13=wave cycles,
  29=VS stage duration, 14=FS stage duration (approximate stage split)
* group 11 (RB/Render Backend): 16=total pass, 17=z-pass, 22=fragment
  invocations, 30=3d pixels
* group 9 (TP/Texture): 10=SP->TP transitions, 11=TP->SP, 13=l1 cacheline
  requests
* group 8 (UCHE/L2): 0=busy cycles, 5=VBIF read beats, 6=VBIF write beats

Availability rules on this helper (verified on SM-S9260 / Adreno 750,
Android 16): the GBIF bandwidth counters (group 13 selectors 34/35/46/47) own
all four VBIF hardware slots, so they cannot be sampled together with other
group-13 counters; group 12/13 are ``Resource busy`` whenever another holder
(the bandwidth sampler) is active.  This sampler therefore runs exclusively
during the capture window and skips devices where any core counter cannot be
acquired.
"""
import os
import re
import subprocess
from pathlib import Path

from logzero import logger

from perfcattle.core.adb_client import adb
from perfcattle.core.platform import Platform
from perfcattle.core.subprocess_utils import run_hidden

_BIN_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.realpath(__file__))),
    "assets", "bin", "android", "arm64",
)
_LOCAL_TOOL = os.path.join(_BIN_DIR, "gpu_counters")
_REMOTE_DIR = "/data/local/tmp/perfcattle"
_REMOTE_TOOL = f"{_REMOTE_DIR}/gpu_counters"

#: Counter triplets sampled around the capture window, partitioned into
#: ``--read`` invocations that contain **at most one selector per KGSL group**.
#: Requesting two selectors from the same group in one invocation aliases them
#: to the same hardware slot on Adreno (verified on SM-S9260 / Android 16) and
#: returns identical values, so same-group metrics must be read in separate
#: invocations.  Each invocation reads groups 1/8/9/10 plus one RB (group 11)
#: selector to keep the number of adb round-trips bounded.
COUNTER_INVOCATIONS = (
    # Primary pass: core blocks + fragment invocations.
    (
        (1, 0, "gpu_cycles"),            # RBBM always_count ≈ GPU cycles
        (10, 1, "sp_alu_cycles"),        # SP ALU working cycles
        (9, 13, "tp_l1_requests"),       # texture L1 cacheline requests
        (8, 5, "uche_read_beats"),       # L2 VBIF read beats (32B each)
        (11, 22, "rb_frag_invocations"), # fragment shader invocations
    ),
    # Secondary pass: RB z-pass + L2 write.
    (
        (8, 6, "uche_write_beats"),      # L2 VBIF write beats (32B each)
        (11, 16, "rb_total_pass"),       # depth-test total pass fragments
    ),
    # Tertiary pass: rendered pixels (RB group can host one more read).
    (
        (11, 30, "rb_3d_pixels"),        # rendered 3D pixels
    ),
)

#: Flat (group, selector, key) view of :data:`COUNTER_INVOCATIONS`.
FRAME_COUNTER_SET = tuple(
    (group, selector, key)
    for invocation in COUNTER_INVOCATIONS
    for (group, selector, key) in invocation
)

_DERIVED_METRICS = (
    # (key, numerator, denominator, scale) → value = num/den * scale.
    # Only same-unit ratios are derived: SP and RBBM cycle counters run on
    # different clock domains, so cycle percentages are meaningless.
    ("shader_invocations_per_pixel", "rb_frag_invocations", "rb_3d_pixels", 1.0),
    ("early_z_rejection_pct", "rb_total_pass", "rb_frag_invocations", 100.0),
    ("texture_fetch_per_pixel", "tp_l1_requests", "rb_3d_pixels", 1.0),
    ("l2_read_mb", "uche_read_beats", None, 32.0 / 1048576.0),
    ("l2_write_mb", "uche_write_beats", None, 32.0 / 1048576.0),
)

_READY = {}  # deviceId -> remote tool path available


def _decode(value):
    if isinstance(value, str):
        return value.strip()
    try:
        return value.decode("utf-8").strip()
    except UnicodeDecodeError:
        return value.decode("gbk", errors="replace").strip()


def _run(device_id, args, timeout=None):
    try:
        proc = run_hidden(
            [adb.adb_path, "-s", device_id, *args],
            capture_output=True,
            timeout=timeout,
        )
        return proc.returncode, _decode(proc.stdout), _decode(proc.stderr)
    except subprocess.TimeoutExpired:
        return -1, "", "timeout"
    except Exception as e:
        return -1, "", str(e)


def _parse_counter_output(output):
    """Parse ``t_ms,gX_sY...`` CSV into ``(timestamp_ms, {key: value})``."""
    lines = [line for line in (output or "").splitlines() if "," in line]
    if len(lines) < 2:
        return None
    header = [part.strip() for part in lines[0].split(",")]
    if not header or header[0] != "t_ms":
        return None
    keys = []
    for column in header[1:]:
        # Column names look like "g<group>_s<selector>", e.g. "g10_s0".
        match = re.fullmatch(r"g(\d+)_s(\d+)", column)
        if match is None:
            return None
        keys.append((int(match.group(1)), int(match.group(2))))
    tail = lines[-1].split(",")
    if len(tail) != len(keys) + 1:
        return None
    try:
        stamp = int(float(tail[0]))
        values = {
            (group, selector): int(float(text))
            for (group, selector), text in zip(keys, tail[1:])
        }
    except ValueError:
        return None
    return stamp, values


class FrameGpuCounters(object):
    """Sample a fixed Adreno counter set before/after a capture window."""

    def __init__(self, device_id):
        self.device_id = device_id
        self._prepared = False
        self._unavailable_reason = ""

    def _shell(self, cmd, timeout=15):
        return _run(self.device_id, ["shell", cmd], timeout=timeout)

    def prepare(self):
        if self._prepared:
            return True
        if self.device_id in _READY:
            self._prepared = True
            return True
        if not os.path.exists(_LOCAL_TOOL):
            self._unavailable_reason = "gpu_counters helper binary missing"
            return False
        code, out, err = self._shell(
            f"/data/local/tmp/perfcattle/gpu_counters --info", timeout=15
        )
        if code != 0:
            self._unavailable_reason = (
                f"gpu_counters helper unavailable: {err or out or code}"
            )
            return False
        _READY[self.device_id] = True
        self._prepared = True
        return True

    def unavailable_reason(self):
        return self._unavailable_reason

    def _read_once(self):
        """Run every invocation once; return ``{key: value}`` (latest values)."""
        values = {}
        for invocation in COUNTER_INVOCATIONS:
            pairs = ",".join(f"{g}:{s}" for g, s, _k in invocation)
            code, out, err = self._shell(
                f"/data/local/tmp/perfcattle/gpu_counters --read {pairs} "
                f"--interval-ms 200 --count 1",
                timeout=20,
            )
            if code != 0:
                self._unavailable_reason = (
                    f"counter read failed: {err or out or code}"
                )
                return None
            parsed = _parse_counter_output(out)
            if parsed is None:
                self._unavailable_reason = "unexpected gpu_counters output"
                return None
            _stamp, parsed_values = parsed
            for group, selector, key in invocation:
                value = parsed_values.get((group, selector))
                if value is not None:
                    values[key] = value
        return values

    def sample_window(self, frames=1):
        """Read the counter set once; the capture window runs after this.

        Returns an opaque handle (or ``None`` when counters are unavailable).
        The caller invokes its capture work and then calls
        :meth:`finish_window`; per-frame attribution divides the counter deltas
        by the captured frame count.
        """
        if not self.prepare():
            return None
        try:
            frames_value = max(1, int(frames))
        except (TypeError, ValueError):
            frames_value = 1
        first = self._read_once()
        if first is None:
            return None
        return {"first": first, "frames": frames_value}

    def finish_window(self, handle):
        """Complete a window started by :meth:`sample_window`."""
        if handle is None:
            return None
        second = self._read_once()
        if second is None:
            return None
        first_values = handle["first"]
        second_values = second
        frames = max(1, int(handle.get("frames", 1)))
        per_frame = {}
        for _group, _selector, key in FRAME_COUNTER_SET:
            before = first_values.get(key)
            after = second_values.get(key)
            if before is None or after is None:
                continue
            delta = after - before
            if delta < 0:
                # Counter reset (GPU power collapse): attribute nothing rather
                # than reporting a garbage per-frame value.
                continue
            per_frame[key] = round(delta / float(frames), 2)
        return self._with_derived(per_frame)

    @staticmethod
    def _with_derived(per_frame):
        result = dict(per_frame)

        def numerator(key):
            return per_frame.get(key)

        for key, num, den, scale in _DERIVED_METRICS:
            top = numerator(num)
            if top is None:
                continue
            if den is None:
                result[key] = round(top * scale, 3)
                continue
            bottom = numerator(den)
            if not bottom:
                continue
            result[key] = round(top / bottom * scale, 3)
        return result


class FrameGpuCountersUnsupported(object):
    """Non-Android placeholder."""

    def __init__(self, *args, **kwargs):
        self._reason = "not supported on this platform"

    def prepare(self):
        return False

    def unavailable_reason(self):
        return self._reason

    def sample_window(self, frames=1):
        return None

    def finish_window(self, handle):
        return None


def create_frame_gpu_counters(device_id, platform=Platform.Android):
    if platform != Platform.Android:
        return FrameGpuCountersUnsupported()
    return FrameGpuCounters(device_id)
