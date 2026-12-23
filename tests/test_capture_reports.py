import json

import pytest
from flask import Flask

from perfcattle.view import unity_api
from tests.snapshot_fixture import build_snapshot, const, make_snapshot_entries


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(unity_api.f, 'report_dir', str(tmp_path))
    app = Flask('perfcattle')
    app.register_blueprint(unity_api.unity_api)
    return app.test_client()


BASE = '/apm/unity/captures'


def test_standalone_frame_and_archive(client, tmp_path):
    folder = tmp_path / 'unity_20261223_100603'
    folder.mkdir()
    name = 'a.frame-debugger.json'
    draw = {'draw_call_count': 4, 'vertex_count': 20, 'index_count': 30,
            'real_shader_name': '</script><script>alert(1)</script>', 'pass_name': 'Forward'}
    events = [{'type_name': 'ClearAll', 'detail': {'draw_call_count': 1}},
              {'type_name': 'SRPBatch', 'detail': draw}]
    (folder / name).write_text(json.dumps({'events': events, 'total_draw_calls': 2}))
    query = dict(scene=folder.name, file=name)
    rows = client.get(BASE + '?kind=frame').json['items']
    assert len(rows) == 1 and rows[0]['summary']['draw_calls'] == 4
    data = client.get(BASE + '/data', query_string=query).json
    assert data['summary']['vertices'] == 20
    assert data['summary']['setpass'] is None
    assert len(data['events']) == 2
    assert client.get('/apm/unity/download', query_string=query).status_code == 200
    export = client.get(BASE + '/export', query_string=query)
    assert export.status_code == 200 and b'<script>alert(1)' not in export.data
    assert 'attachment' in export.headers['Content-Disposition']
    (tmp_path / 'apm_test').mkdir()
    folder.rename(tmp_path / 'apm_test' / 'unity')
    assert [x['scene'] for x in client.get(BASE + '?kind=frame').json['items']] == ['apm_test']


def test_memory_report_handles_unrooted_and_pss(client, tmp_path):
    folder = tmp_path / 'scene' / 'unity'
    folder.mkdir(parents=True)
    name = 'test.snap'
    entries = make_snapshot_entries()
    entries[35] = const('q', [0, 2, 3])
    entries[40] = const('q', [0, 0, 2, 3])
    build_snapshot(str(folder / name), entries)
    (folder / (name + '.pss.json')).write_text(json.dumps({'total_kb': 200, 'parts_kb': {'Graphics': 200}}))
    (folder / 'broken.snap').write_bytes(b'bad')
    assert len(client.get(BASE + '?kind=memory').json['items']) == 2
    data = client.get(BASE + '/data?scene=scene&file=test.snap').json
    assert data['pss']['total_kb'] == 200
    assert data['native_areas'][0]['area'] == '<unrooted>'
    assert data['capture']['platform'] == 'Android'
    assert client.get(BASE + '/view?scene=scene&file=test.snap').status_code == 200
    assert client.get(BASE + '/data?scene=scene&file=broken.snap').status_code == 422


@pytest.mark.parametrize('route', [BASE + '/data', '/apm/unity/download', '/apm/unity/snapshot/summary'])
def test_capture_cannot_leave_report_root(client, tmp_path, route):
    (tmp_path / 'scene' / 'unity').mkdir(parents=True)
    build_snapshot(str(tmp_path / 'scene' / 'unity' / 'a.snap'))
    response = client.get(route, query_string={'scene': str(tmp_path / 'scene'), 'file': 'a.snap'})
    assert response.status_code == 404


def test_real_protocol_backend_reports_actual_flags(tmp_path):
    from perfcattle.unity.backends import ProtocolBackend
    from tests.test_snapshot_stream import stream
    from pathlib import Path

    backend = ProtocolBackend('device', 'game', None, str(tmp_path))
    backend.session.take_snapshot = lambda path, **kw: Path(path).write_bytes(stream())
    result = backend.snapshot('memory_1', flags=31)
    assert result['flags'] == 7 and result['warning']
    assert result['name'] == 'memory_1.snap'
    assert Path(result['file']).read_bytes()[:4] == bytes.fromhex('cdcdabae')
