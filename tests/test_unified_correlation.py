from copy import deepcopy

import pytest

from perfcattle.unity import unified_capture as unified


def _capture(counts=(3540, 1968, 264), *, normal=False, vulkan=False):
    api = 'vulkan' if vulkan else 'gles'
    unity_events = [{'type_name': 'ClearAll', 'detail': {}}]
    gpu_events = []
    for i, count in enumerate(counts):
        instances = 3 if i == 1 else 1
        unity_events.append({
            'index': i + 80, 'type_name': 'InstancedMesh' if i == 1 else 'Mesh',
            'detail': {'index_count': count, 'instance_count': 3 if i == 1 else 0,
                       'draw_call_count': 1, 'frame_event_index': i + 80,
                       'mesh': {'name': 'rock_{}'.format(i)}},
        })
        gpu_events.append({
            'kind': 'draw', 'index': i + 7,
            'name': 'DrawIndexed' if vulkan else 'glDrawElementsInstanced' if i == 1 else 'glDrawElements',
            'details': {'index_count': count, 'instance_count': instances,
                        **({'kind': 'draw_indexed'} if vulkan else {'indexed': True})},
        })
    gpu_events.append({'kind': 'present'})
    unity = {'format': unified.FRAME_DEBUGGER_FORMAT, 'frame_hash': 424242, 'events': unity_events}
    gpu = {'format': unified.CAPTURE_FORMAT, 'api': api, 'frame': {'index': 7},
           'complete': True, 'events': gpu_events}
    index = unified.build_unified_frame_document(
        capture_token='tok', api=api, package='app', device='phone',
        unity_summary={'frame_hash': 424242, 'event_count': len(unity_events)},
        gpu_summary={'frame_index': 7, 'event_count': len(gpu_events)},
        unity_paths={'json': 'unity/f.json'}, gpu_paths={'capture_json': 'gpu/g/capture.json'},
    )
    if normal:
        index['sync'].update(status='unverified', mode='normal_trigger_window')
    return index, unity, gpu


def _correlation(*args):
    return unified.reanalyze_unified_frame(*args)['analysis']['correlation']


@pytest.mark.parametrize('normal,vulkan', [(False, False), (False, True), (True, False)])
def test_historical_reanalysis_uses_original_positions_and_preserves_inputs(normal, vulkan):
    args = _capture(normal=normal, vulkan=vulkan)
    args[0]['analysis']['other'] = 123
    before = deepcopy(args)
    assert hasattr(unified, 'reanalyze_unified_frame')
    result = unified.reanalyze_unified_frame(*args)
    assert args == before
    assert result['analysis']['other'] == 123
    assert result['sync'] == before[0]['sync']
    correlation = result['analysis']['correlation']
    assert correlation['status'] == 'heuristic'
    matches = correlation['matches']
    assert [(m['unity_index'], m['gpu_index'], m['mesh_name']) for m in matches] == [
        (1, 0, 'rock_0'), (2, 1, 'rock_1'), (3, 2, 'rock_2')]
    assert all(m['confidence'] == ('medium' if normal else 'high') for m in matches)
    assert all(len(m['evidence']) >= 3 for m in matches)
    assert unified.reanalyze_unified_frame(result, *args[1:]) == result


@pytest.mark.parametrize('change', [
    lambda i, u, g: i.update(capture_token=''),
    lambda i, u, g: u.update(capture_token='other'),
    lambda i, u, g: i['gpu'].update(capture_json='gpu/unified_frame_other/capture.json'),
    lambda i, u, g: i['unity'].update(json='unity/unified_frame_other.frame-debugger.json'),
    lambda i, u, g: i['sync'].update(mode='normal_trigger_window'),
    lambda i, u, g: g['events'][0].update(frame_index=8),
    lambda i, u, g: g.update(session_id='a') or u.update(session_id='b'),
    lambda i, u, g: g.update(api='vulkan'),
    lambda i, u, g: u.update(frame_hash=5),
    lambda i, u, g: g['frame'].update(index=8),
    lambda i, u, g: u.update(frame_index=8),
    lambda i, u, g: i['sync'].update(status='different_frame'),
    lambda i, u, g: i['sync'].update(same_frame=False),
    lambda i, u, g: i['sync']['gpu'].update(event_count=999),
])
def test_conflicts_clear_stale_matches(change):
    args = _capture()
    args[0]['analysis']['correlation']['matches'] = [{'mesh_name': 'stale'}]
    change(*args)
    correlation = _correlation(*args)
    assert correlation['status'] == 'timeline_only'
    assert correlation['matches'] == []
    assert correlation['reason']


@pytest.mark.parametrize('change', [
    lambda u, g: u.update(type_name='SRPBatch'),
    lambda u, g: u['detail'].update(draw_call_count=2),
    lambda u, g: u['detail'].update(frame_event_index=0),
    lambda u, g: u['detail']['mesh'].update(name='<NotAvailable>'),
    lambda u, g: u['detail'].update(instance_count=None),
    lambda u, g: g['details'].update(instance_count=1),
    lambda u, g: g['details'].update(indexed=False),
    lambda u, g: g['details'].update(draw_count=2),
    lambda u, g: g['details'].update(index_count=None, count=1968),
    lambda u, g: g.update(name='glMultiDrawElements'),
])
def test_invalid_middle_draw_cannot_anchor_or_bridge_neighbors(change):
    index, unity, gpu = _capture()
    change(unity['events'][2], gpu['events'][1])
    assert not _correlation(index, unity, gpu)['matches']


def test_reject_isolated_repeated_or_reordered_draws():
    assert not _correlation(*_capture((36,)))['matches']
    assert not _correlation(*_capture((36, 72), normal=True))['matches']
    assert not _correlation(*_capture((36, 72, 36)))['matches']
    index, unity, gpu = _capture((36, 72, 96, 120))
    draws = gpu['events']
    draws[:4] = draws[2:4] + draws[:2]
    assert not _correlation(index, unity, gpu)['matches']


def test_repeated_signature_on_one_side_cannot_claim_a_name():
    index, unity, gpu = _capture((36, 72, 96, 120))
    gpu['events'][3]['details']['index_count'] = 36
    matches = _correlation(index, unity, gpu)['matches']
    assert [m['gpu_index'] for m in matches] == [1, 2]
