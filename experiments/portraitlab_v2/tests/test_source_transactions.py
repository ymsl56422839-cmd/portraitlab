"""High-bit-depth source generations and reversible development transactions."""
from copy import deepcopy
import io
import json
from pathlib import Path
import sys
import threading
import time

import numpy as np
from PIL import Image
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from experiments.portraitlab_v2 import raw_processing as raw
from experiments.portraitlab_v2.server import Store, create_app
from experiments.portraitlab_v2.workspace import defaults


def tiff_source(path):
    yy, xx = np.indices((64, 96))
    # Thousands of distinct source levels, including values within one 8-bit bin.
    values = np.stack([12000+xx*13+yy*113, 19000+xx*29+yy*83, 23000+xx*37+yy*97], -1).astype(np.uint16)
    raw._dependency('tifffile').imwrite(path, values, photometric='rgb', metadata=None)
    return values


@pytest.fixture
def source_scene(tmp_path):
    path = tmp_path/'高位深原片.tif'
    values = tiff_source(path)
    store = Store(tmp_path/'data')
    identifier = store.import_path(path)['id']
    yield store, identifier, path, values
    store.close()


def wait_developed(store, identifier):
    deadline = time.monotonic()+10
    while store.photos[identifier]['development']['status'] == 'running':
        if time.monotonic() > deadline:raise TimeoutError('development worker')
        time.sleep(.01)
    return store.public(identifier)


def develop(store, identifier, exposure):
    store.sources.develop(identifier, {'expected_version':store.photos[identifier]['version'],
                                      'recipe':{'exposure':exposure}})
    return wait_developed(store, identifier)


def pixels(store, identifier, kind='result'):
    return np.asarray(Image.open(io.BytesIO(store.tile(identifier, kind, 0, 0, 0))))


def test_high_bit_source_redevelopment_original_undo_redo_reset_and_restart(source_scene):
    store, identifier, source_path, values = source_scene
    before = deepcopy(store.photos[identifier])
    master = store.linear(identifier).copy()
    assert master.dtype == np.float32 and len(np.unique(master[..., 0])) > 1000
    np.testing.assert_allclose(master, raw.srgb_to_linear(values.astype(np.float32)/65535), atol=0, rtol=0)
    assert store.photos[identifier]['development']['metadata']['source_bits'] == 16
    preserved = store.folder(identifier)/store.photos[identifier]['_original_file']
    assert preserved.read_bytes() == source_path.read_bytes()
    original = pixels(store, identifier, 'original').copy()
    initial_source = deepcopy(before['_source'])
    result = develop(store, identifier, 1.)
    assert result['version'] == 1 and result['development']['status'] == 'ready'
    assert store.photos[identifier]['_source'] != initial_source
    updated_source = deepcopy(store.photos[identifier]['_source'])
    np.testing.assert_allclose(store.linear(identifier), np.clip(master*2, 0, 1), rtol=0, atol=0)
    assert np.array_equal(pixels(store, identifier, 'original'), original)
    changed = pixels(store, identifier).copy()
    assert np.any(changed != original)
    assert np.array_equal(pixels(store, identifier, 'developed'), changed)
    store.history(identifier, 'undo', 1)
    assert store.photos[identifier]['_source'] == initial_source
    assert np.array_equal(store.linear(identifier), master)
    store.history(identifier, 'redo', 2)
    assert store.photos[identifier]['_source'] == updated_source
    assert np.array_equal(pixels(store, identifier), changed)
    store.workspace.reset(identifier, {'expected_version':3})
    assert store.photos[identifier]['_source'] == initial_source
    assert store.photos[identifier]['development']['recipe'] == before['development']['recipe']
    assert np.array_equal(pixels(store, identifier), original)
    store.history(identifier, 'undo', 4)
    assert store.photos[identifier]['_source'] == updated_source
    assert np.array_equal(pixels(store, identifier), changed)
    other = Store(store.data)
    try:
        assert other.photos[identifier]['_source'] == updated_source
        assert np.array_equal(pixels(other, identifier), changed)
        assert np.array_equal(pixels(other, identifier, 'original'), original)
    finally:other.close()


def test_development_invalidates_candidates_marks_and_rebuilds_assets_atomically(source_scene, monkeypatch):
    store, identifier, _, _ = source_scene
    p = store.photos[identifier]
    p.update(candidates=[{'id':'spot', 'kind':'manual', 'bounds':[8, 8, 16, 16], 'patch':'spot.npz'}],
             selected_ids=['spot'], analysis_generation='old-analysis',
             _assets={'test_generation':'old'},
             preparation={'status':'ready', 'analysis_ready':True, 'skin_ready':False, 'geometry_ready':False})
    p['settings']['retouch']['mark_fade'] = .4
    p['settings']['protection'] = [{'mode':'protect', 'radius':4, 'points':[[20, 20]]}]
    before = deepcopy(p)
    calls = []
    def rebuild(ident, features, device, face_index=None, *, snapshot=None, publish=True):
        assert ident == identifier and not publish and features == ['analysis']
        assert store.photos[identifier]['_source'] == before['_source']
        assert store.photos[identifier]['_assets'] == before['_assets']
        assert snapshot['selected_ids'] == [] and snapshot['candidates'] == []
        calls.append(snapshot['source_revision'])
        snapshot['_assets'] = {'test_generation':'new'}
        snapshot['preparation'] = {**snapshot['preparation'], 'status':'ready', 'analysis_ready':True}
        return snapshot
    monkeypatch.setattr(store.workspace, '_prepare_sync', rebuild)
    result = develop(store, identifier, .7)
    assert result['development']['status'] == 'ready' and len(calls) == 1
    assert result['selected_ids'] == [] and result['candidates'] == []
    assert result['settings']['retouch']['mark_fade'] == 0
    assert result['settings']['protection'] == before['settings']['protection']
    assert set(result['development']['invalidated_layers']) == {
        '已确认的瑕疵修补', '瑕疵候选', '依赖候选范围的痘印色泽调整'}
    assert '重新确认' in result['development']['message']
    new_source = deepcopy(store.photos[identifier]['_source'])
    assert store.photos[identifier]['_assets'] == {'test_generation':'new'}
    store.history(identifier, 'undo', 1)
    for key in ('_source', '_assets', 'selected_ids', 'candidates', 'analysis_generation', 'settings'):
        assert store.photos[identifier][key] == before[key]
    store.history(identifier, 'redo', 2)
    assert store.photos[identifier]['_source'] == new_source
    assert store.photos[identifier]['_assets'] == {'test_generation':'new'}
    assert store.photos[identifier]['selected_ids'] == []


@pytest.mark.parametrize('failure', ['decode', 'shape', 'analysis', 'persist'])
def test_failed_development_preserves_source_settings_assets_and_history(source_scene, monkeypatch, failure):
    store, identifier, _, _ = source_scene
    p = store.photos[identifier]
    p['_assets'] = {'test_generation':'old'}
    before = deepcopy(p)
    original = pixels(store, identifier).copy()
    if failure == 'decode':
        def fail_decode(*args, **kwargs):raise ValueError('simulated decoder failure')
        monkeypatch.setattr(store.sources, 'decode', fail_decode)
    elif failure == 'shape':
        original_decode = store.sources.decode
        def changed_shape(*args, **kwargs):
            value = original_decode(*args, **kwargs)
            return raw.DecodedSource(value.linear[:-1], value.proxy[:-1], value.metadata, value.recipe, value.is_raw)
        monkeypatch.setattr(store.sources, 'decode', changed_shape)
    elif failure == 'analysis':
        p['preparation']['analysis_ready'] = True
        before = deepcopy(p)
        def fail_analysis(*args, **kwargs):raise ValueError('simulated analysis failure')
        monkeypatch.setattr(store.workspace, '_prepare_sync', fail_analysis)
    else:
        persist = store.persist
        def fail_new_source():
            if store.photos[identifier]['_source'] != before['_source']:raise OSError('simulated state write failure')
            return persist()
        monkeypatch.setattr(store, 'persist', fail_new_source)
    result = develop(store, identifier, .6)
    assert result['development']['status'] == 'error' and result['version'] == before['version']
    assert '原结果仍保留' in result['development']['message']
    for key in ('_source', 'source_revision', '_assets', 'settings', 'history', 'redo', 'candidates', 'selected_ids'):
        assert store.photos[identifier][key] == before[key]
    assert np.array_equal(pixels(store, identifier), original)
    saved = json.loads(store.state_path.read_text(encoding='utf-8'))[identifier]
    assert saved['_source'] == before['_source'] and saved['development']['status'] == 'error'


def test_running_development_keeps_old_pixels_and_blocks_conflicting_edits(source_scene, monkeypatch):
    store, identifier, _, _ = source_scene
    before = deepcopy(store.photos[identifier])
    old = pixels(store, identifier).copy()
    entered, release = threading.Event(), threading.Event()
    decode = store.sources.decode
    def delayed_decode(*args, **kwargs):
        entered.set()
        if not release.wait(5):raise TimeoutError('test did not release decoder')
        return decode(*args, **kwargs)
    monkeypatch.setattr(store.sources, 'decode', delayed_decode)
    try:
        store.sources.develop(identifier, {'expected_version':0, 'recipe':{'exposure':.5}})
        assert entered.wait(2)
        assert store.photos[identifier]['development']['status'] == 'running'
        assert store.photos[identifier]['_source'] == before['_source']
        assert np.array_equal(pixels(store, identifier), old)
        with pytest.raises(HTTPException):store.workspace.preview(identifier, {'expected_version':0, 'settings':defaults()})
        with pytest.raises(HTTPException):store.history(identifier, 'undo', 0)
    finally:release.set()
    assert wait_developed(store, identifier)['development']['status'] == 'ready'


def test_http_source_snapshots_restore_exact_generations_and_are_undoable(tmp_path):
    source = tmp_path/'snapshot-source.tif'; tiff_source(source)
    app = create_app(tmp_path/'http')
    with TestClient(app, base_url='http://127.0.0.1:18891') as client:
        headers = {'X-PortraitLab-Token':client.get('/api/bootstrap').json()['token']}
        response = client.post('/api/import', headers=headers, files={'files':('source.tif', source.read_bytes(), 'image/tiff')})
        identifier = response.json()['photos'][0]['id']
        original = client.get(f'/api/photos/{identifier}/tiles/original/0/0/0.png').content
        snapshot = client.post(f'/api/photos/{identifier}/snapshots', headers=headers,
                               json={'expected_version':0, 'name':'初始显影'})
        assert snapshot.status_code == 200, snapshot.text
        snapshot_id = snapshot.json()['snapshots'][0]['id']
        assert snapshot.json()['version'] == 0
        changed = client.post(f'/api/photos/{identifier}/develop', headers=headers,
                              json={'expected_version':0, 'recipe':{'exposure':1.}})
        assert changed.status_code == 200, changed.text
        state = wait_developed(app.state.store, identifier)
        assert state['version'] == 1 and state['development']['status'] == 'ready'
        bright = client.get(f'/api/photos/{identifier}/tiles/result/0/0/0.png?v=1').content
        assert bright != original
        assert client.get(f'/api/photos/{identifier}/tiles/original/0/0/0.png').content == original
        assert client.post(f'/api/photos/{identifier}/snapshots/{snapshot_id}/restore', headers=headers,
                           json={'expected_version':0}).status_code == 409
        restored = client.post(f'/api/photos/{identifier}/snapshots/{snapshot_id}/restore', headers=headers,
                               json={'expected_version':1})
        assert restored.status_code == 200, restored.text
        assert restored.json()['version'] == 2 and restored.json()['development']['recipe']['exposure'] == 0
        assert client.get(f'/api/photos/{identifier}/tiles/result/0/0/0.png?v=2').content == original
        undo = client.post(f'/api/photos/{identifier}/undo', headers=headers, json={'expected_version':2})
        assert undo.status_code == 200 and undo.json()['development']['recipe']['exposure'] == 1
        assert client.get(f'/api/photos/{identifier}/tiles/result/0/0/0.png?v=3').content == bright
        history = client.get(f'/api/photos/{identifier}/history').json()
        assert history['snapshots'][0]['name'] == '初始显影'
        assert client.post(f'/api/photos/{identifier}/snapshots/missing/restore', headers=headers,
                           json={'expected_version':3}).status_code == 404
