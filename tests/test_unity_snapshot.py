"""MemoryProfiler capture through Helper and PlayerConnection."""
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from perfcattle.unity.backends import (
    DEFAULT_SNAPSHOT_FLAGS,
    HelperBackend,
    ProtocolBackend,
    SNAPSHOT_FORMAT_LEGACY,
    SNAPSHOT_FORMAT_NEW,
    SNAPSHOT_FORMAT_UNKNOWN,
    detect_snapshot_format,
)
from perfcattle.unity.manager import UnityCapture

NEW_MAGIC = b"\xcd\xcd\xab\xae\x00\x00\x00\x00"
OLD_MAGIC = b"\x01\xed\xbc\xfa\x00\x00\x00\x00"


def test_detect_snapshot_format_by_magic(tmp_path):
    new_path = tmp_path / "new.snap"
    new_path.write_bytes(NEW_MAGIC)
    old_path = tmp_path / "old.snapshot"
    old_path.write_bytes(OLD_MAGIC)
    unknown_path = tmp_path / "other.snap"
    unknown_path.write_bytes(b"nope")

    assert detect_snapshot_format(str(new_path)) == SNAPSHOT_FORMAT_NEW
    assert detect_snapshot_format(str(old_path)) == SNAPSHOT_FORMAT_LEGACY
    assert detect_snapshot_format(str(unknown_path)) == SNAPSHOT_FORMAT_UNKNOWN
    assert detect_snapshot_format(str(tmp_path / "missing")) == SNAPSHOT_FORMAT_UNKNOWN


class _LineSocket(object):
    def __init__(self, lines):
        self.lines = list(lines)
        self.sent = b""
        self.closed = False

    def sendall(self, data):
        self.sent += data

    def recv(self, _size):
        if not self.lines:
            return b""
        return (self.lines.pop(0) + "\n").encode("utf-8")

    def settimeout(self, _timeout):
        pass

    def close(self):
        self.closed = True


def _helper(tmp_path):
    backend = HelperBackend(
        "device", "com.example.game", "1",
        "/sdcard/Android/data/com.example.game/files/perfcattle",
        str(tmp_path),
    )
    backend._ensure_channel = lambda: None
    backend._shell = lambda cmd, timeout=8: (0, "")
    return backend


def test_helper_snapshot_pulls_new_format_snap(tmp_path):
    backend = _helper(tmp_path)
    sock = _LineSocket([
        "started /sdcard/Android/data/com.example.game/files/perfcattle/memory_1.snap",
        "ok /sdcard/Android/data/com.example.game/files/perfcattle/memory_1.snap",
    ])
    backend._connect = lambda: sock

    def fake_pull(remote, local):
        with open(local, "wb") as fp:
            fp.write(NEW_MAGIC)
        return os.path.getsize(local)

    backend._pull = fake_pull

    result = backend.snapshot("memory_1")

    assert sock.sent == b"snapshot memory_1\n"
    assert result["name"] == "memory_1.snap"
    assert result["format"] == SNAPSHOT_FORMAT_NEW
    assert result["flags"] == DEFAULT_SNAPSHOT_FLAGS
    assert result["warning"] is None
    assert backend.files == [{"name": "memory_1.snap", "size": len(NEW_MAGIC)}]


def _write_pull(payload):
    def pull(remote, local):
        with open(local, "wb") as fp:
            fp.write(payload)
        return len(payload)

    return pull


def test_helper_snapshot_passes_capture_flags(tmp_path):
    backend = _helper(tmp_path)
    sock = _LineSocket([
        "started /remote/memory_1.snap",
        "ok /remote/memory_1.snap",
    ])
    backend._connect = lambda: sock
    backend._pull = _write_pull(NEW_MAGIC)

    result = backend.snapshot("memory_1", flags=12)

    assert sock.sent == b"snapshot memory_1 12\n"
    assert result["flags"] == 12
    assert result["format"] == SNAPSHOT_FORMAT_NEW


def test_helper_snapshot_warns_on_legacy_format(tmp_path):
    backend = _helper(tmp_path)
    backend._connect = lambda: _LineSocket([
        "started /remote/memory_1.snap",
        "ok /remote/memory_1.snap",
    ])
    backend._pull = _write_pull(OLD_MAGIC)

    result = backend.snapshot("memory_1")

    assert result["format"] == SNAPSHOT_FORMAT_LEGACY
    assert "legacy" in result["warning"]


@pytest.mark.parametrize('conversion', ['ok', 'error', 'missing', 'native'])
def test_protocol_snapshot(tmp_path, monkeypatch, conversion):
    backend = ProtocolBackend('device', 'com.example.game', '1', str(tmp_path))
    payload = NEW_MAGIC if conversion == 'native' else OLD_MAGIC
    backend.session.take_snapshot = Mock(side_effect=lambda path, **kw: Path(path).write_bytes(payload))

    def convert(source, target):
        assert Path(source).read_bytes() == OLD_MAGIC
        Path(target).write_bytes(NEW_MAGIC)
        if conversion == 'error':
            raise ValueError('bad stream')

    module = SimpleNamespace(convert_snapshot=Mock(side_effect=convert))
    monkeypatch.setitem(sys.modules, 'perfcattle.unity.snapshot_stream',
                        None if conversion == 'missing' else module)
    data = backend.snapshot('memory_1', flags=12, timeout=5)
    assert backend.session.take_snapshot.call_args.kwargs == {'flags': 12, 'timeout': 5}
    assert module.convert_snapshot.call_count == int(conversion in ('ok', 'error'))
    legacy = conversion in ('error', 'missing')
    assert data['format'] == ('legacy' if legacy else 'new')
    assert bool(data['warning']) == legacy
    assert data['name'] == ('memory_1.snapshot' if legacy else 'memory_1.snap')
    assert list(tmp_path.iterdir()) == [Path(data['file'])]
    assert Path(data['file']).read_bytes() == (OLD_MAGIC if legacy else NEW_MAGIC)
    assert backend.files == [{'name': data['name'], 'size': len(payload)}]


def _session():
    session = ProtocolBackend('d', 'app', '1', 'unused').session
    session.sock = object()
    session._running = True
    session.profile = SimpleNamespace(supports=lambda feature: True, message=lambda *args: '0' * 32)
    return session


def _feed(session, sequence):
    for guid in sequence:
        session._on_snapshot_frame(guid, b'chunk', 'b', 'c', 'e', 't')


def test_chunk_stream_is_temporary_and_stops_at_end(tmp_path):
    session = _session()
    target = tmp_path / 'memory.snapshot'

    def send(packet):
        _feed(session, 'bcc')
        assert not target.exists() and len(list(tmp_path.iterdir())) == 1
        _feed(session, 'ec')

    session._send = send
    data = session.take_snapshot(str(target), timeout=0)
    assert target.read_bytes() == b'chunkchunk'
    assert data['chunks'] == 2 and data['size'] == 10
    assert session._snap_state is None


@pytest.mark.parametrize('sequence', ['bct', 'be', 'bc', 'disconnect', 'send_error'])
def test_failed_stream_cleanup(tmp_path, sequence):
    from perfcattle.unity.protocol import UnityProtocolError
    session = _session()

    def send(packet):
        if sequence == 'disconnect':
            with patch('select.select', return_value=([session.sock], [], [])), \
                    patch('perfcattle.unity.protocol.read_frame', return_value=None):
                session._reader_loop()
            assert session._snap_state is None or session._snap_state['done'].is_set()
        elif sequence == 'send_error':
            raise OSError('broken socket')
        else:
            _feed(session, sequence)

    session._send = send
    path = str(tmp_path / 'memory.snapshot')
    with pytest.raises((UnityProtocolError, OSError)):
        session.take_snapshot(path, timeout=0)
    assert session._snap_state is None and not list(tmp_path.iterdir())
    if sequence == 'bc':
        session._send = lambda packet: _feed(session, 'cebce')
        with pytest.raises(UnityProtocolError):
            session.take_snapshot(path, timeout=0)
        _feed(session, 'ce')
        session._send = lambda packet: _feed(session, 'bce')
        assert session.take_snapshot(path, timeout=0)['size'] == 5


def test_busy_and_disk_error_do_not_replace_or_mix_snapshots(tmp_path):
    from perfcattle.unity.protocol import UnityProtocolError
    session = _session()
    target = tmp_path / 'old.snapshot'
    target.write_bytes(b'previous')

    def send(packet):
        _feed(session, 'b')
        with pytest.raises(UnityProtocolError, match='in progress'):
            session.take_snapshot(str(tmp_path / 'other.snapshot'), timeout=0)
        with patch.object(session._snap_state['file'], 'write', side_effect=OSError('disk full')):
            _feed(session, 'cce')

    session._send = send
    with pytest.raises(UnityProtocolError, match='disk full'):
        session.take_snapshot(str(target), timeout=0)
    assert list(tmp_path.iterdir()) == [target]
    assert target.read_bytes() == b'previous'
    assert session._snap_state is None and not session._snap_draining


class _SnapshotBackend(object):
    mode = "helper"

    def __init__(self):
        self.files = []
        self.calls = []

    def status(self):
        return {}

    def snapshot(self, name, flags=None):
        self.calls.append((name, flags))
        return {
            "file": os.path.join("staging", name + ".snap"),
            "name": name + ".snap",
            "size": 16,
            "format": SNAPSHOT_FORMAT_NEW,
            "flags": 31 if flags is None else flags,
            "warning": None,
        }


def test_manager_snapshot_records_format_and_flags(tmp_path):
    capture = UnityCapture()
    capture.available = True
    capture.staging_dir = str(tmp_path)
    capture.backend = _SnapshotBackend()

    result = capture.snapshot()
    assert result["status"] == 1
    assert result["format"] == SNAPSHOT_FORMAT_NEW
    assert result["flags"] == 31
    assert capture.snapshots == [
        {"name": result["name"], "format": SNAPSHOT_FORMAT_NEW, "flags": 31}
    ]

    meta = json.loads((tmp_path / "meta.json").read_text(encoding="utf-8"))
    assert meta["snapshots"][0]["format"] == SNAPSHOT_FORMAT_NEW
    assert meta["snapshots"][0]["flags"] == 31

    assert capture.snapshot(flags=12)["flags"] == 12
    assert capture.snapshot(flags=99)["status"] == 0


def test_pss_uses_package_when_pid_missing_and_rejects_other_process():
    capture = UnityCapture()
    capture.device, capture.pkg = 'serial', 'game.app'
    output = '** MEMINFO in pid 8 [game.app] **\nApp Summary\n Java Heap: 33\n TOTAL: 33'
    with patch('perfcattle.collector.base.adb_read_optional', return_value=output) as read:
        assert capture._sample_pss()['parts_kb'] == {'Java Heap': 33}
        assert read.call_args.kwargs['cmd'] == 'dumpsys meminfo game.app'
        capture.pid = '9'
        assert capture._sample_pss() is None
        capture.pid, capture.pkg = '8', 'other.app'
        assert capture._sample_pss() is None


def test_standalone_pss_frame_and_unique_names(tmp_path):
    capture = UnityCapture()
    capture.available = True
    capture.staging_dir = str(tmp_path)
    capture.device, capture.pkg, capture.pid = 'serial', 'game.app', '123'
    capture.mode = 'protocol'
    backend = capture.backend = ProtocolBackend('serial', 'game.app', '123', str(tmp_path))
    backend.session.capture_frame_debugger = lambda *a, **kw: {'size': 0}
    summary = '''Native Heap: 999
    App Summary
                       Pss(KB)   Rss(KB)
      Native Heap:        10       40
    Private Other:         5       20
           System:         3
        TOTAL PSS:        18    TOTAL RSS: 60
    Objects
       Activities: 2'''
    with patch('perfcattle.collector.base.adb_read_optional', side_effect=[summary, OSError()]) as read:
        def take(path, **kwargs):
            assert read.called
            Path(path).write_bytes(NEW_MAGIC)
        backend.session.take_snapshot = take
        first = capture.snapshot()
        assert read.call_args.kwargs['deviceId'] == 'serial'
        assert read.call_args.kwargs['cmd'] == 'dumpsys meminfo 123'
        second = capture.snapshot()
    assert first['status'] == second['status'] == 1 and first['name'] != second['name']
    pss = json.loads((tmp_path / (first['name'] + '.pss.json')).read_text())
    assert pss['parts_kb'] == {'Native Heap': 10, 'Private Other': 5, 'System': 3}
    assert pss['total_kb'] == 18 and pss['sampled_at']
    assert not (tmp_path / (second['name'] + '.pss.json')).exists()
    frame = capture.frame_debugger_capture()
    assert frame['name'] != capture.frame_debugger_capture()['name']
    meta = json.loads((tmp_path / 'meta.json').read_text(encoding='utf8'))
    assert meta['files'] == backend.files and len(meta['snapshots']) == 2
    assert frame['json_name'] in {item['name'] for item in meta['files']}
