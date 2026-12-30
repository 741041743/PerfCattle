"""Index standalone Unity captures and archived report artifacts without a database."""
import datetime
import json
import re
from functools import lru_cache
from pathlib import Path

from perfcattle.unity.frame_analysis import DRAW_TYPES, analyze_frame_debugger
from perfcattle.unity.protocol import enrich_frame_debugger_geometry
from perfcattle.unity.snapshot_parser import NewSnapshotReader, SnapshotParseError, write_snapshot_json

SUFFIXES = {'frame': ('.frame-debugger.json',), 'memory': ('.snap', '.snapshot')}


def capture_folder(root, scene):
    if not scene or scene in ('.', '..') or any(c in scene for c in '/\\:\0'):
        return None
    root = Path(root).resolve()
    folder = (root / scene).resolve()
    if folder.parent != root or not folder.is_dir():
        return None
    archived = (folder / 'unity').resolve()
    if archived.parent == folder and archived.is_dir():
        return archived
    if re.fullmatch(r'unity_(?:capture|(?:orphan_)?\d{8}_\d{6}(?:_\w+)?)', scene):
        return folder
    return None


def capture_path(root, scene, name):
    folder = capture_folder(root, scene)
    if not folder or not name or any(c in name for c in '/\\:\0'):
        return None
    path = folder / name
    if path.is_file() and path.resolve().parent == folder and not path.is_symlink():
        return path
    return None


def _json(path):
    if path.is_symlink():
        raise ValueError('Invalid capture link')
    with path.open(encoding='utf-8-sig') as fp:
        data = json.load(fp, parse_constant=lambda _: None)
    if not isinstance(data, dict):
        raise ValueError('Expected a JSON object')
    return data


def _optional(path):
    try:
        return _json(path)
    except (ValueError, OSError):
        return {}


def frame_summary(data):
    events = data.get('events')
    if not isinstance(events, list) or not all(isinstance(e, dict) for e in events):
        raise ValueError('Missing frame events')
    draws = [event.get('detail') or {} for event in events if event.get('type_name') in DRAW_TYPES]
    if not all(isinstance(d, dict) for d in draws):
        raise ValueError('Invalid draw detail')

    def total(field):
        values = [d.get(field) for d in draws]
        if all(isinstance(n, int) and n >= 0 for n in values):
            return sum(values)
        return None

    passes = [(d.get('real_shader_name') or d.get('original_shader_name'),
               d.get('sub_shader_index'), d.get('shader_pass_index'), d.get('pass_name')) for d in draws]
    complete = all(p[0] and (p[2] is not None or p[3]) for p in passes)
    return {'event_count': len(events), 'draw_calls': total('draw_call_count'),
            'vertices': total('vertex_count'), 'indices': total('index_count'),
            'instances': total('instance_count'), 'setpass': data.get('setpass_calls'),
            'pass_switches': sum(a != b for a, b in zip(passes, passes[1:])) if complete else None}


@lru_cache(maxsize=256)
def _frame_info(path, mtime_ns, size):
    data = _json(path)
    return data.get('captured_at'), data.get('product_name'), frame_summary(data)


def _memory_info(path):
    summary = {'total_pss_kb': _optional(Path(str(path) + '.pss.json')).get('total_kb')}
    if path.suffix.lower() == '.snap':
        with NewSnapshotReader(path) as reader:
            summary['unity_used_mb'] = reader._memory_stats_section().get('total_used_mb')
            if reader.has_entry('NativeAllocations_Size'):
                summary['allocation_count'] = reader._entry('NativeAllocations_Size').count
    else:
        cached = _optional(Path(str(path) + '.json'))
        summary['unity_used_mb'] = cached.get('memory_stats', {}).get('total_used_mb')
        summary['allocation_count'] = cached.get('native_allocations', {}).get('count')
    return summary


def list_captures(root, kind):
    items = []
    for scene in Path(root).iterdir():
        if not scene.is_dir() or scene.is_symlink():
            continue
        folder = capture_folder(root, scene.name)
        if not folder:
            continue
        meta = _optional(folder / 'meta.json')
        report = _optional(scene / 'result.json')
        for path in folder.glob('*'):
            if not path.name.lower().endswith(SUFFIXES[kind]) or path.is_symlink() or not path.is_file():
                continue
            if kind == 'frame' and path.name.startswith('unified_frame_'):
                # Strict unified frames are listed as one "unified" capture.
                continue
            try:
                stat = path.stat()
            except OSError:
                continue  # session moved during finalization
            stamp = product = None
            try:
                if kind == 'frame':
                    stamp, product, summary = _frame_info(path, stat.st_mtime_ns, stat.st_size)
                else:
                    summary = _memory_info(path)
            except (OSError, ValueError, AttributeError, IndexError, OverflowError, SnapshotParseError):
                summary = {}
            if not isinstance(stamp, str):
                match = re.search(r'(\d{4})(\d\d)(\d\d)_(\d\d)(\d\d)(\d\d)', path.name)
                stamp = ('{}-{}-{} {}:{}:{}'.format(*match.groups()) if match else
                         datetime.datetime.fromtimestamp(stat.st_mtime).isoformat(timespec='seconds'))
            items.append({'scene': scene.name, 'name': path.name, 'size': stat.st_size,
                          'captured_at': stamp.replace('T', ' '), 'summary': summary,
                          'app': meta.get('app') or report.get('app') or meta.get('product_name') or product,
                          'device': meta.get('device') or report.get('devices')})
    return sorted(items, key=lambda row: row['captured_at'], reverse=True)


def capture_data(path):
    if path.name.lower().endswith(SUFFIXES['frame']):
        data = _json(path)
        raw_path = path.with_suffix('.raw')
        enrich_frame_debugger_geometry(data, raw_path)
        analyze_frame_debugger(data)
        data['summary'] = frame_summary(data)
        data['summary']['draw_types'] = sorted(DRAW_TYPES)
        return 'frame', data
    if not path.name.lower().endswith(SUFFIXES['memory']):
        raise ValueError('unsupported capture file: {}'.format(path.name))
    data = _json(Path(write_snapshot_json(str(path))))
    data['pss'] = _optional(Path(str(path) + '.pss.json')) or None
    return 'memory', data
