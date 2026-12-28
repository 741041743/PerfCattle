# -*- encoding: utf-8 -*-
"""Frame-scoped Adreno hardware counter sampler tests."""
from perfcattle.gpu.frame_counters import (
    COUNTER_INVOCATIONS,
    FRAME_COUNTER_SET,
    FrameGpuCounters,
    _parse_counter_output,
    create_frame_gpu_counters,
)
from perfcattle.core.platform import Platform


def _invocation_groups(invocation):
    return [group for group, _selector, _key in invocation]


def test_invocations_never_repeat_a_group():
    """Same-group selectors alias on Adreno; each invocation must be unique."""
    for invocation in COUNTER_INVOCATIONS:
        groups = _invocation_groups(invocation)
        assert len(groups) == len(set(groups))
    # And every counter is covered exactly once.
    keys = [key for _g, _s, key in FRAME_COUNTER_SET]
    assert len(keys) == len(set(keys))


def test_parse_counter_output_handles_crlf_and_groups():
    payload = (
        "t_ms,g1_s0,g10_s13\r\n"
        "95981877,173392480960,1092386591803\r\n"
    )
    parsed = _parse_counter_output(payload)
    assert parsed is not None
    stamp, values = parsed
    assert stamp == 95981877
    assert values[(1, 0)] == 173392480960
    assert values[(10, 13)] == 1092386591803
    assert _parse_counter_output("no csv here") is None
    assert _parse_counter_output("t_ms\n123\n") is None


class _FakeSampler(FrameGpuCounters):
    def __init__(self, first, second):
        super().__init__("device")
        self._first = first
        self._second = second

    def prepare(self):
        return True

    def _read_once(self):
        if self._first is not None:
            values = self._first
            self._first = None
            return dict(values)
        return dict(self._second)


def test_sample_window_divides_deltas_by_frames():
    sampler = _FakeSampler(
        {"rb_frag_invocations": 1000, "rb_3d_pixels": 400},
        {"rb_frag_invocations": 1600, "rb_3d_pixels": 500},
    )
    handle = sampler.sample_window(2)
    values = sampler.finish_window(handle)
    assert values["rb_frag_invocations"] == 300.0
    assert values["rb_3d_pixels"] == 50.0
    assert values["shader_invocations_per_pixel"] == 6.0


def test_counter_reset_yields_no_negative_per_frame_value():
    sampler = _FakeSampler(
        {"rb_frag_invocations": 900, "tp_l1_requests": 500},
        {"rb_frag_invocations": 100, "tp_l1_requests": 800},
    )
    values = sampler.finish_window(sampler.sample_window(1))
    assert "rb_frag_invocations" not in values
    assert values["tp_l1_requests"] == 300.0
    # Derived metrics that depend on the reset counter are omitted too.
    assert "texture_fetch_per_pixel" not in values


def test_unsupported_platform_returns_placeholder():
    sampler = create_frame_gpu_counters("device", platform=Platform.iOS)
    assert sampler.sample_window(1) is None
    assert sampler.finish_window(None) is None
    assert not sampler.prepare()
