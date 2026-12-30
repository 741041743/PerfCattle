import os
import json

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from perfcattle.desktop.widgets.capture_detail import CaptureDetail
from perfcattle.desktop.widgets.gpu_capture_detail import GpuCaptureDetail


def _app():
    return QApplication.instance() or QApplication([])


def test_frame_detail_exposes_searchable_event_path_mesh_texture_and_missing_reason():
    _app()
    detail = CaptureDetail()
    detail.set_document({
        "format": "perfcattle-frame-debugger",
        "events": [{
            "index": 3,
            "name": "Opaque/Characters/Hero",
            "type_name": "Mesh",
            "path": "Opaque/Characters/Hero",
            "detail": {
                "mesh": {"name": "HeroMesh", "submesh_count": 2, "submeshes": [{"first_index":42}]},
                "shader_info": {"textures": [{"texture_name": "hero_albedo"}]},
                "geometry": {"status": "unavailable", "reason": "native data not captured"},
            },
        }, {"index": 10, "detail_missing_reason":"timeout"}],
    }, kind="frame")
    assert detail.tables["events"].item(0, 0).text() == "3"
    assert detail.tables["events"].item(0, 5).text() == "HeroMesh"
    assert hasattr(detail, "event_search")
    assert hasattr(detail, "event_detail_table")
    table = detail.tables['events']
    for query in ('opaque/characters', 'HeroMesh', 'hero_albedo', '42'):
        detail.event_search.setText(query)
        assert not table.isRowHidden(0) and table.isRowHidden(1)
    assert 'hero_albedo' in text(table) and '42' in text(detail.event_detail_table)
    assert 'native data not captured' in detail.geometry_preview.text()
    assert "#10" in detail.notes_label.text()
    assert detail.seek_event(10)
    assert not table.isRowHidden(1) and 'timeout' in text(detail.event_detail_table)
    detail.clear()
    assert detail.event_search.isHidden()


def text(table):
    return ' '.join(table.item(r, c).text() for r in range(table.rowCount())
                    for c in range(table.columnCount()))


def test_gpu_detail_exposes_buffer_geometry_and_real_coordinate_preview():
    _app()
    detail = GpuCaptureDetail()
    detail.set_document({
        "format": "perfcattle-gpu-capture",
        "events": [{
            "index": 1, "kind": "draw", "name": "Draw",
            "details": {
                "buffer": {"name": "vertex_buffer", "size": 128},
                "geometry": {
                    "status": "complete", "reason": "",
                    "positions": [[1, 2, 3], [4, 5, 6]],
                    "indices": [0, 1], "attributes": ["POSITION"],
                },
            },
        }, {"kind":"draw", "details": {"geometry":{"status":"unavailable", "reason":"no bytes"}}},
            {"kind":"draw", "details":{}}],
        "resources": [{"id": 71, "kind": "buffer", "name": "vb"}], "complete": True,
    })
    assert hasattr(detail, "event_detail_table")
    assert "vertex_buffer" in detail.event_detail_table.item(0, 1).text()
    assert "(1, 2, 3)" in detail.geometry_preview.text()


    assert len(detail.geometry_preview.points) == 2 and not detail.geometry_preview.grab().isNull()
    assert 'vb' in text(detail.buffers_table)
    detail.events_table.setCurrentCell(1, 0)
    assert 'no bytes' in detail.geometry_preview.text() and not detail.geometry_preview.points
    detail.events_table.setCurrentCell(2, 0)
    assert '未采集' in detail.geometry_preview.text() and not detail.geometry_preview.points
    detail.clear()
    assert not detail.buffers_table.rowCount()


def test_correlation_uses_original_positions_not_event_ids(tmp_path):
    _app()
    for side, events in [('unity.frame-debugger.json', [{'index': 12}, {'index': 91}]), ('gpu', [{'index': 77}, {'index': 8}])]:
        (tmp_path / side).write_text(json.dumps({'events': events}), encoding='utf-8')
    data = {'sync': {'status': 'unverified'}, 'unity': {'json': 'unity.frame-debugger.json'}, 'gpu': {'capture_json': 'gpu'},
            'analysis': {'correlation': {'status': 'heuristic', 'matches': [
                {'unity_index': 1, 'gpu_index': 0, 'confidence': 'medium', 'mesh_name': 'HeroMesh',
                 'evidence': ['vertex count', 'draw order']}]}}}
    detail = CaptureDetail()
    report = {'scene': tmp_path.name, 'path': str(tmp_path)}
    detail.set_document(data, kind='unified', report=report)
    assert not detail.error
    table = detail.tables['correlation']
    assert 'medium' in text(table) and 'vertex count' in text(table)
    for column, child, index in [(0, detail.unified_unity_detail, 91), (1, detail.unified_gpu_detail, 77)]:
        table.cellClicked.emit(0, column)
        assert detail.tabs.currentWidget() is child and child.current_event_index == index
    detail.unified_gpu_detail.tables['events'].cellDoubleClicked.emit(0, 1)
    assert detail.tabs.currentWidget() is detail.unified_unity_detail
    detail.unified_unity_detail.tables['events'].cellDoubleClicked.emit(1, 0)
    assert detail.tabs.currentWidget() is detail.unified_gpu_detail
    data['analysis']['correlation'] = {'status': 'timeline_only', 'reason': 'no mapping'}
    detail.set_document(data, kind='unified', report=report)
    assert 'correlation' not in detail.tables and 'no mapping' in text(detail.tables['unified_sync'])


def test_partial_unity_geometry_shows_only_valid_captured_points():
    _app()
    detail = CaptureDetail()
    detail.set_document({'events': [{'detail': {'geometry': {
        'status': 'partial', 'reason': 'sample only', 'positions': [[2, 3, 4], [1, 2], [None, 3, 4]],
    }}}]}, kind='frame')
    assert detail.geometry_preview.points == [(2, 3, 4)]
    assert 'sample only' in detail.geometry_preview.text()
    detail.set_document({'events': [{'detail': {'vertex_count': 3}}]}, kind='frame')
    assert not detail.geometry_preview.points
