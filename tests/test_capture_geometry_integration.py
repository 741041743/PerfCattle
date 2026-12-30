import json
from pathlib import Path

from perfcattle.gpu.analysis import capture_draw_analysis
from perfcattle.report.captures import capture_data
from perfcattle.report.unified_frames import archive_unified_frame, load_unified_frame
from tests.test_unified_frames_report import _make_sources


def test_unified_archive_and_history_refresh(tmp_path):
    scene, unity, gpu, sync = _make_sources(tmp_path)
    entry = archive_unified_frame(scene, capture_token='tok', unity_result=unity,
                                  gpu_entry=gpu, sync=sync, api='vulkan', package='game', device='dev')
    index = scene / entry['path']
    doc = json.loads(index.read_text(encoding='utf8'))
    assert doc['analysis']['correlation']['matches'] == []
    doc['analysis'] = {'correlation': {'status': 'timeline_only'}}
    index.write_text(json.dumps(doc), encoding='utf8')
    assert load_unified_frame(scene, entry['name'])['analysis']['correlation']['matches'] == []
    assert json.loads(index.read_text(encoding='utf8')) == doc


def test_old_unity_report_distinguishes_missing_geometry(tmp_path):
    path = tmp_path / 'test.frame-debugger.json'
    path.write_text(json.dumps({'events': [{'index': 0, 'type_name': 'Mesh', 'detail': {'mesh': {'name': 'tip'}}}]}))
    kind, doc = capture_data(path)
    assert kind == 'frame'
    assert doc['events'][0]['detail']['geometry']['status'] == 'unavailable'


def test_geometry_coverage_separate_from_draw_count():
    events = [{'kind': 'draw', 'details': {'geometry': {'status': status}}}
              for status in ('complete', 'partial', 'unavailable')]
    events.extend([{'kind': 'present'}, {'kind': 'draw', 'details': {}}])
    assert capture_draw_analysis(events, [])['geometry_coverage'] == {
        'complete': 1, 'partial': 1, 'unavailable': 2}
