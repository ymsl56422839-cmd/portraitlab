"""Integration contracts for the new neutral-gray editor (model-free)."""
from copy import deepcopy
import io
import json
from pathlib import Path
import sys

import cv2
import numpy as np
from PIL import Image
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from experiments.portraitlab_v2 import dodge_burn as db
from experiments.portraitlab_v2 import geometry_v2 as geometry
from experiments.portraitlab_v2.server import Store, create_app
from experiments.portraitlab_v2.workspace import defaults, protection_mask, to_srgb


def photo(width=733, height=541):
    yy, xx = np.indices((height, width))
    return np.stack([65+xx%98, 58+yy%93, 48+(xx+yy)%107], -1).astype(np.uint8)


@pytest.fixture
def scene(tmp_path):
    path = tmp_path/'source.png'
    rgb = photo()
    Image.fromarray(rgb).save(path)
    store = Store(tmp_path/'data')
    identifier = store.import_path(path)['id']
    yield store, identifier, rgb
    store.close()
    db.clear_cache()


def stroke(**values):
    return {'mode':'dodge', 'points':[[356, 249], [420, 289]], 'radius':38,
            'flow':.3, 'opacity':.8, 'hardness':.2, **values}


def test_legacy_history_without_gray_layer_can_accept_new_strokes(scene):
    store, identifier, _ = scene
    p=store.photos[identifier]
    old=store.snapshot(p)
    old['settings'].pop('dodge_burn')
    p['history'].append(old)
    restored=store.history(identifier,'undo',p['version'])
    assert restored['settings']['dodge_burn']['strokes']==[]
    edited=store.workspace.add_stroke(identifier,{'expected_version':restored['version'],'stroke':stroke()})
    assert len(edited['draft']['settings']['dodge_burn']['strokes'])==1


def add(store, identifier, **values):
    p = store.public(identifier)
    body = {'expected_version':p['version'], 'stroke':stroke(**values)}
    if p['draft']:body['preview_id'] = p['draft']['id']
    return store.workspace.add_stroke(identifier, body)


def commit(store, identifier):
    p = store.public(identifier)
    return store.workspace.commit(identifier, {'expected_version':p['version'], 'preview_id':p['draft']['id']})


def preview(store, identifier, settings):
    return store.workspace.preview(identifier, {'expected_version':store.photos[identifier]['version'], 'settings':settings})


def whole(store, identifier, **kwargs):
    p = store.photos[identifier]
    return store.region(identifier, (0, 0, p['width'], p['height']), **kwargs)


def tile_array(store, identifier, kind='result', **kwargs):
    p = store.photos[identifier]
    result = np.zeros((p['height'], p['width'], 3), np.uint8)
    for y in range(0, p['height'], 512):
        for x in range(0, p['width'], 512):
            tile = np.asarray(Image.open(io.BytesIO(store.tile(identifier, kind, 0, x//512, y//512, **kwargs))))
            result[y:y+tile.shape[0], x:x+tile.shape[1]] = tile
    return result


def test_neutral_gray_draft_ids_atomic_commit_undo_and_export(scene):
    store, identifier, original = scene
    first = add(store, identifier)
    assert first['version'] == 0 and first['settings']['dodge_burn']['strokes'] == []
    one_id = first['draft']['settings']['dodge_burn']['strokes'][0]
    immutable = (store.folder(identifier)/'dodge-burn'/f'{one_id}.json').read_bytes()
    second = add(store, identifier, mode='burn', points=[[200, 160]])
    ids = second['draft']['settings']['dodge_burn']['strokes']
    assert len(ids) == 2 and ids[0] == one_id
    assert (store.folder(identifier)/'dodge-burn'/f'{one_id}.json').read_bytes() == immutable
    assert np.array_equal(whole(store, identifier), original)
    with pytest.raises(HTTPException):store.export(identifier, 0)
    with pytest.raises(HTTPException):store.tile(identifier, 'preview', 0, 0, 0, 0, first['draft']['id'])
    # Draft undo/redo modifies only ID references, not the immutable records.
    settings = deepcopy(second['draft']['settings'])
    settings['dodge_burn']['strokes'].pop()
    undone = preview(store, identifier, settings)
    assert undone['draft']['settings']['dodge_burn']['strokes'] == [one_id]
    preview(store, identifier, second['draft']['settings'])
    current = store.public(identifier)
    proposed = tile_array(store, identifier, 'preview', expected_version=0, draft=current['draft']['id'])
    assert np.any(proposed != original)
    final = commit(store, identifier)
    assert final['version'] == 1 and final['draft'] is None and final['undo_label'] == '中性灰精修'
    assert np.array_equal(whole(store, identifier), proposed)
    assert np.array_equal(np.asarray(Image.open(store.export(identifier, 1)['path'])), proposed)
    assert np.array_equal(tile_array(store, identifier, 'original'), original)
    store.history(identifier, 'undo', 1)
    assert np.array_equal(whole(store, identifier), original)
    store.history(identifier, 'redo', 2)
    assert np.array_equal(whole(store, identifier), proposed)


def test_neutral_gray_geometry_protection_native_tiles_and_export(scene):
    store, identifier, original = scene
    settings = defaults()
    settings['geometry']['strokes'] = [{'mode':'push', 'x':.5, 'y':.5, 'dx':.025, 'dy':-.015,
                                       'radius':.24, 'strength':.9}]
    settings['protection'] = [{'mode':'protect', 'radius':15, 'points':[[370, 270]]}]
    preview(store, identifier, settings)
    proposed = add(store, identifier, rect=[330, 220, 440, 310], feather=6)
    records = store.workspace.stroke_records(identifier, proposed['draft']['settings'])
    assert records[0]['mapping']['operations']
    size = original.shape[1], original.shape[0]
    bounds = (0, 0, *size)
    gray = db.gray_region(bounds, records, size)
    original_linear = store.linear(identifier)
    expected = db.blend_gray(original_linear, gray)
    mask = protection_mask(bounds, settings['protection'])
    expected += (original_linear-expected)*mask[..., None]
    expected = geometry.render_region(expected, bounds, settings['geometry'])
    commit(store, identifier)
    actual = whole(store, identifier, linear_output=True)
    np.testing.assert_allclose(actual, expected, atol=1e-7, rtol=1e-6)
    assert np.array_equal(tile_array(store, identifier), to_srgb(actual))
    exported = np.asarray(Image.open(store.export(identifier, 1)['path']))
    assert np.array_equal(exported, to_srgb(actual))
    output16 = store.export(identifier, 1, format='tiff16')['path']
    tiff = cv2.cvtColor(cv2.imread(output16, cv2.IMREAD_UNCHANGED), cv2.COLOR_BGR2RGB)
    assert tiff.dtype == np.uint16
    assert np.any(tiff % 257 != 0)


def test_gray_observation_does_not_leak_into_original_or_export(scene):
    store, identifier, original = scene
    proposed = add(store, identifier)
    gray = tile_array(store, identifier, 'preview_gray', expected_version=0, draft=proposed['draft']['id'])
    assert gray.min() == 128 and gray.max() > 128
    assert np.array_equal(gray[..., 0], gray[..., 1])
    assert np.array_equal(tile_array(store, identifier, 'original'), original)
    commit(store, identifier)
    result = tile_array(store, identifier)
    assert np.array_equal(tile_array(store, identifier, 'gray'), gray)
    assert not np.array_equal(result, gray)
    exported = np.asarray(Image.open(store.export(identifier, 1)['path']))
    assert np.array_equal(exported, result)


def test_discard_clear_layer_reset_and_rectangle_freeze(scene):
    store, identifier, original = scene
    first = add(store, identifier, rect=[350, 240, 410, 300], feather=4)
    record = deepcopy(store.workspace.stroke_records(identifier, first['draft']['settings']))
    store.workspace.discard(identifier, {'expected_version':0, 'preview_id':first['draft']['id']})
    assert store.public(identifier)['draft'] is None and np.array_equal(whole(store, identifier), original)
    first = add(store, identifier, rect=[350, 240, 410, 300], feather=4)
    settings = deepcopy(first['draft']['settings'])
    settings['local']['rect'] = [10, 10, 50, 50]
    settings['local']['enabled'] = True
    preview(store, identifier, settings)
    assert store.workspace.stroke_records(identifier, settings) == record
    commit(store, identifier)
    edited = whole(store, identifier)
    assert np.array_equal(edited[:200], original[:200]) and np.any(edited != original)
    clear = deepcopy(settings); clear['dodge_burn']['strokes'] = []
    preview(store, identifier, clear); commit(store, identifier)
    assert np.array_equal(whole(store, identifier), original)
    store.history(identifier, 'undo', 2)
    assert np.array_equal(whole(store, identifier), edited)
    store.workspace.reset(identifier, {'expected_version':3})
    assert np.array_equal(whole(store, identifier), original)
    store.history(identifier, 'undo', 4)
    assert np.array_equal(whole(store, identifier), edited)


def test_proxy_reads_native_strokes_without_polluting_final_tiles(tmp_path):
    width, height = 1601, 1001
    path = tmp_path/'large.png'
    Image.new('RGB', (width, height), (90, 110, 130)).save(path)
    store = Store(tmp_path/'data')
    try:
        identifier = store.import_path(path)['id']
        p = add(store, identifier, points=[[650, 450], [1000, 600]], radius=80,
                rect=[650, 400, 1100, 650], feather=15)
        settings = p['draft']['settings']
        frame = store.proxy.frame(store.photos[identifier], settings)
        source = store.linear(identifier)
        small = cv2.resize(source, (frame.shape[1], frame.shape[0]), interpolation=cv2.INTER_AREA)
        records = store.workspace.stroke_records(identifier, settings)
        gray = db.gray_region((0, 0, frame.shape[1], frame.shape[0]), records, (width, height),
                              render_size=(frame.shape[1], frame.shape[0]))
        assert np.array_equal(frame, to_srgb(db.blend_gray(small, gray)))
        native = tile_array(store, identifier, 'preview', expected_version=0, draft=p['draft']['id'])
        # Interactive requests use disposable proxy caching; native remains exact.
        store.tile(identifier, 'preview', 1, 0, 0, 0, p['draft']['id'], 'interactive')
        assert np.array_equal(tile_array(store, identifier, 'preview', expected_version=0, draft=p['draft']['id']), native)
        commit(store, identifier)
        assert np.array_equal(np.asarray(Image.open(store.export(identifier, 1)['path'])), native)
    finally:store.close()


def test_http_brush_stale_revision_recovery_and_commit(tmp_path):
    data = tmp_path/'http'
    app = create_app(data)
    with TestClient(app, base_url='http://127.0.0.1:18891') as client:
        headers = {'X-PortraitLab-Token':client.get('/api/bootstrap').json()['token']}
        stream = io.BytesIO(); Image.fromarray(photo(200, 160)).save(stream, format='PNG')
        uploaded = client.post('/api/import', headers=headers, files={'files':('p.png', stream.getvalue(), 'image/png')})
        identifier = uploaded.json()['photos'][0]['id']
        endpoint = f'/api/photos/{identifier}/dodge-burn/strokes'
        payload = {'expected_version':0, 'stroke':stroke(points=[[90, 75]], radius=25)}
        assert client.post(endpoint, json=payload).status_code == 403
        first = client.post(endpoint, headers=headers, json=payload)
        assert first.status_code == 200, first.text
        p = first.json(); draft = p['draft']['id']
        assert client.post(endpoint, headers=headers, json=payload).status_code == 409
        before = client.get(f'/api/photos/{identifier}/tiles/preview/0/0/0.png?v=0&draft={draft}').content
        assert client.post(f'/api/photos/{identifier}/export', headers=headers, json={'expected_version':0}).status_code == 409
    # Reopen from persisted source, immutable stroke JSON and draft references.
    app2 = create_app(data)
    with TestClient(app2, base_url='http://127.0.0.1:18891') as client:
        bootstrap = client.get('/api/bootstrap').json()
        headers = {'X-PortraitLab-Token':bootstrap['token']}
        p = client.get(f'/api/photos/{identifier}').json()
        assert p['draft']['recovered'] and p['draft']['id'] == draft
        assert client.get(f'/api/photos/{identifier}/tiles/preview/0/0/0.png?v=0&draft={draft}').content == before
        result = client.post(f'/api/photos/{identifier}/commit', headers=headers,
                             json={'expected_version':0, 'preview_id':draft})
        assert result.status_code == 200, result.text
        assert result.json()['version'] == 1 and result.json()['draft'] is None
        final = client.get(f'/api/photos/{identifier}/tiles/result/0/0/0.png?v=1').content
        assert final == before
        assert client.post(f'/api/photos/{identifier}/undo', headers=headers, json={'expected_version':1}).status_code == 200
        assert client.post(f'/api/photos/{identifier}/redo', headers=headers, json={'expected_version':2}).status_code == 200
        assert client.get(f'/api/photos/{identifier}/tiles/result/0/0/0.png?v=3').content == before


def test_invalid_or_cross_photo_stroke_references_cannot_be_previewed(scene, tmp_path):
    store, identifier, _ = scene
    p = add(store, identifier)
    settings = deepcopy(p['draft']['settings'])
    path = tmp_path/'other.png'; Image.new('RGB', (733, 541)).save(path)
    other = store.import_path(path)['id']
    with pytest.raises(ValueError):preview(store, other, settings)
    assert store.public(other)['draft'] is None
    settings['dodge_burn']['strokes'] = ['../outside']
    with pytest.raises(ValueError):preview(store, other, settings)
    assert store.public(other)['draft'] is None


def test_gray_cache_draft_changes_disable_opacity_and_empty_layer(scene):
    store, identifier, original = scene
    p = add(store, identifier)
    settings = deepcopy(p['draft']['settings'])
    gray = tile_array(store, identifier, 'preview_gray', expected_version=0, draft=p['draft']['id'])
    full = tile_array(store, identifier, 'preview', expected_version=0, draft=p['draft']['id'])
    for key, value in [('opacity', 0.), ('enabled', False), ('opacity', .4), ('opacity', 1.)]:
        settings['dodge_burn']['enabled'] = True
        settings['dodge_burn'][key] = value
        p = preview(store, identifier, settings)
        result = tile_array(store, identifier, 'preview', expected_version=0, draft=p['draft']['id'])
        current_gray = tile_array(store, identifier, 'preview_gray', expected_version=0, draft=p['draft']['id'])
        assert np.array_equal(current_gray, gray)  # View layer contents independently of strength.
        if value in (0., False):assert np.array_equal(result, original)
        elif value == 1.:assert np.array_equal(result, full)
        else:
            assert np.any(result != original) and np.any(result != full)
    settings['dodge_burn']['strokes'] = []
    p = preview(store, identifier, settings)
    empty = tile_array(store, identifier, 'preview_gray', expected_version=0, draft=p['draft']['id'])
    assert np.all(empty == 128)
    assert np.array_equal(tile_array(store, identifier, 'preview', expected_version=0, draft=p['draft']['id']), original)


def test_corrupt_saved_stroke_is_rejected_before_replacing_draft(scene):
    store, identifier, _ = scene
    p = add(store, identifier)
    settings = deepcopy(p['draft']['settings'])
    stroke_id = settings['dodge_burn']['strokes'][0]
    path = store.folder(identifier)/'dodge-burn'/f'{stroke_id}.json'
    payload = json.loads(path.read_text(encoding='utf-8'))
    payload['mode'] = 'invalid'
    path.write_text(json.dumps(payload), encoding='utf-8')
    with pytest.raises(ValueError):preview(store, identifier, settings)
    assert store.public(identifier)['draft']['id'] == p['draft']['id']


def test_http_stroke_request_is_idempotent_and_rejects_conflict_or_undone_retry(tmp_path):
    app = create_app(tmp_path/'http-idempotent')
    with TestClient(app, base_url='http://127.0.0.1:18891') as client:
        headers = {'X-PortraitLab-Token':client.get('/api/bootstrap').json()['token']}
        stream = io.BytesIO(); Image.fromarray(photo(200, 160)).save(stream, format='PNG')
        identifier = client.post('/api/import', headers=headers,
            files={'files':('p.png', stream.getvalue(), 'image/png')}).json()['photos'][0]['id']
        endpoint = f'/api/photos/{identifier}/dodge-burn/strokes'
        payload = {'expected_version':0, 'request_id':'gesture-1', 'stroke':stroke(points=[[90, 75]], radius=25)}
        first = client.post(endpoint, headers=headers, json=payload)
        assert first.status_code == 200, first.text
        state = first.json()
        duplicate = client.post(endpoint, headers=headers, json=payload)
        assert duplicate.status_code == 200, duplicate.text
        assert duplicate.json()['draft']['id'] == state['draft']['id']
        assert len(duplicate.json()['draft']['settings']['dodge_burn']['strokes']) == 1
        conflicting = deepcopy(payload); conflicting['stroke']['mode'] = 'burn'
        assert client.post(endpoint, headers=headers, json=conflicting).status_code == 409
        settings = deepcopy(state['draft']['settings'])
        settings['dodge_burn']['strokes'] = []
        undone = client.post(f'/api/photos/{identifier}/preview', headers=headers,
                            json={'expected_version':0, 'settings':settings})
        assert undone.status_code == 200, undone.text
        payload['preview_id'] = undone.json()['draft']['id']
        assert client.post(endpoint, headers=headers, json=payload).status_code == 409
        p = client.get(f'/api/photos/{identifier}').json()
        assert p['draft']['settings']['dodge_burn']['strokes'] == []


def test_failed_add_or_preview_persistence_restores_previous_draft(scene, monkeypatch):
    store, identifier, _ = scene
    p = add(store, identifier)
    previous = deepcopy(store.workspace.drafts[identifier])
    def fail():raise OSError('simulated disk write failure')
    with monkeypatch.context() as scoped:
        scoped.setattr(store.workspace, 'persist_drafts', fail)
        with pytest.raises(OSError):add(store, identifier, mode='burn')
        assert store.workspace.drafts[identifier] == previous
        changed = deepcopy(p['draft']['settings']); changed['dodge_burn']['opacity'] = .3
        with pytest.raises(OSError):preview(store, identifier, changed)
        assert store.workspace.drafts[identifier] == previous
    assert json.loads(store.workspace.draft_path.read_text(encoding='utf-8'))[identifier] == previous
