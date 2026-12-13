"""Decode-process failures, temporary mapping lifetime, and immutable import staging."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import uuid

import numpy as np
from PIL import Image
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
from experiments.portraitlab_v2 import raw_processing as raw
from experiments.portraitlab_v2 import source_manager as sources
from experiments.portraitlab_v2.server import Store


@pytest.fixture
def manager(tmp_path):
    data=tmp_path/'data'
    data.mkdir()
    manager=sources.SourceManager(SimpleNamespace(data=data,worker_environment=lambda:os.environ.copy()))
    yield manager
    manager.close()


@pytest.fixture
def worker(monkeypatch):
    config={}
    instances=[]
    class FakeWorker:
        def __init__(self,arguments,**kwargs):
            instances.append(self)
            self.killed=False
            request=json.loads(Path(arguments[-1]).read_text(encoding='utf-8'))
            self.folder=Path(request['output_dir']).parent
            output=Path(request['output_dir']);output.mkdir()
            linear=np.full((32,48,3),.234567,np.float32)
            proxy=raw.to_proxy(linear)
            metadata={'width':48,'height':32,'is_raw':True,'recipe':request['recipe'],
                'working_space':'linear-sRGB','working_dtype':'float32','working_range':[0,1],
                'scene_hdr':False,'pipeline':raw.PIPELINE_VERSION,
                'linear_file':'linear.npy','proxy_file':'proxy.npy'}
            bad=config.get('bad')
            if bad=='float64':linear=linear.astype(np.float64)
            elif bad=='nan':linear[0,0,0]=np.nan
            elif bad=='range':linear[0,0,0]=1.01
            elif bad=='proxy-dtype':proxy=proxy.astype(np.uint16)
            elif bad=='proxy-shape':proxy=proxy[:16]
            elif bad=='metadata-size':metadata['width']=49
            elif bad=='metadata-space':metadata['working_space']='sRGB'
            elif bad=='metadata-recipe':metadata['recipe']={**request['recipe'],'exposure':1}
            elif bad=='metadata-missing':metadata.pop('recipe')
            np.save(output/'linear.npy',linear,allow_pickle=False)
            np.save(output/'proxy.npy',proxy,allow_pickle=False)
            (output/'metadata.json').write_text(json.dumps(metadata),encoding='utf-8')
            if config.get('missing'):(output/'metadata.json').unlink()
            if config.get('structured_error'):
                kwargs['stdout'].write('native warning line\n'+json.dumps({'ok':False,'message':'不支持此相机压缩方式。'},ensure_ascii=True)+'\n')
            else:kwargs['stdout'].write('native worker diagnostic\n')
            kwargs['stdout'].flush()
        def wait(self,timeout=None):
            if config.get('timeout') and not self.killed:
                raise subprocess.TimeoutExpired('worker',timeout)
            return config.get('code',0)
        def kill(self):self.killed=True
    monkeypatch.setattr(sources.subprocess,'Popen',FakeWorker)
    return config,instances


def test_success_save_releases_mappings_and_removes_duplicate_cache(manager,worker,tmp_path):
    decoded=manager.decode(tmp_path/'source.CR2')
    linear_mapping=decoded.linear._mmap
    proxy_mapping=decoded.proxy._mmap
    assert not linear_mapping.closed
    result=manager.save(tmp_path/'photo',decoded)
    assert linear_mapping.closed and proxy_mapping.closed
    assert not list((manager.store.data/'cache'/'raw').iterdir())
    saved=np.load(tmp_path/'photo'/result['linear'],allow_pickle=False)
    assert saved.dtype==np.float32 and saved[0,0,0]==np.float32(.234567)
    assert not manager._raw_outputs
    manager.release(decoded)  # Safe to call from the owning transaction's finally.


@pytest.mark.parametrize('bad',['float64','nan','range','proxy-dtype','proxy-shape',
    'metadata-size','metadata-space','metadata-recipe','metadata-missing'])
def test_invalid_worker_result_cannot_enter_master(manager,worker,tmp_path,bad):
    config,instances=worker;config['bad']=bad
    with pytest.raises(ValueError):manager.decode(tmp_path/'source.CR2')
    folder=instances[0].folder
    assert not (folder/'decoded').exists()
    assert (folder/'worker.log').is_file()
    assert not manager._raw_outputs


def test_worker_json_error_is_readable_chinese_and_cleans_payload(manager,worker,tmp_path):
    config,instances=worker;config.update(code=1,structured_error=True)
    with pytest.raises(ValueError) as failure:manager.decode(tmp_path/'source.CR2')
    assert '不支持此相机压缩方式。' in str(failure.value)
    assert '\\u' not in str(failure.value) and 'native warning' not in str(failure.value)
    assert not (instances[0].folder/'decoded').exists()


@pytest.mark.parametrize('code,missing',[(3221225477,False),(0,True)])
def test_native_crash_or_missing_commit_is_not_success(manager,worker,tmp_path,code,missing):
    config,instances=worker;config.update(code=code,missing=missing)
    with pytest.raises(ValueError) as failure:manager.decode(tmp_path/'source.CR2')
    assert 'worker.log' in str(failure.value)
    assert not (instances[0].folder/'decoded').exists()


def test_timeout_kills_worker_before_removing_partial_output(manager,worker,tmp_path):
    config,instances=worker;config['timeout']=True
    with pytest.raises(ValueError,match='超时'):manager.decode(tmp_path/'source.CR2')
    assert instances[0].killed and not (instances[0].folder/'decoded').exists()


def test_failed_save_still_releases_worker_cache(manager,worker,tmp_path,monkeypatch):
    decoded=manager.decode(tmp_path/'source.CR2')
    mapping=decoded.linear._mmap
    def fail(*args,**kwargs):raise OSError('simulated disk full')
    monkeypatch.setattr(sources.np,'save',fail)
    with pytest.raises(OSError):manager.save(tmp_path/'photo',decoded)
    assert mapping.closed and not list((manager.store.data/'cache'/'raw').iterdir())


def test_cleanup_refuses_paths_outside_exact_uuid_cache(manager,tmp_path):
    outside=tmp_path/'unrelated'/uuid.uuid4().hex
    (outside/'decoded').mkdir(parents=True)
    keep=outside/'decoded'/'keep.npy';keep.write_bytes(b'keep')
    with pytest.raises(ValueError):manager._cleanup_decode(outside,keep_log=False)
    assert keep.read_bytes()==b'keep'
    raw_root=manager.store.data/'cache'/'raw';raw_root.mkdir(parents=True)
    with pytest.raises(ValueError):manager._cleanup_decode(raw_root,keep_log=False)
    assert raw_root.is_dir()


def test_import_decodes_and_hashes_retained_original_even_if_external_changes(tmp_path,monkeypatch):
    external=tmp_path/'external.png'
    Image.new('RGB',(32,48),'#557799').save(external)
    original=external.read_bytes()
    store=Store(tmp_path/'data')
    decode=store.sources.decode
    def change_external_after_copy(path,recipe=None):
        assert Path(path).resolve()!=external.resolve()
        assert Path(path).read_bytes()==original
        Image.new('RGB',(32,48),'#aabbcc').save(external)
        return decode(path,recipe)
    monkeypatch.setattr(store.sources,'decode',change_external_after_copy)
    try:
        photo=store.import_path(external)
        state=store.photos[photo['id']]
        retained=store.folder(photo['id'])/state['_original_file']
        assert retained.read_bytes()==original
        assert state['original_sha256']==hashlib.sha256(original).hexdigest()
        assert np.array_equal(store.original(photo['id'])[0,0],[0x55,0x77,0x99])
    finally:store.close()


def test_failed_import_rolls_back_own_photo_folder_and_preserves_source(tmp_path,monkeypatch):
    external=tmp_path/'external.png'
    Image.new('RGB',(32,48),'#557799').save(external)
    original=external.read_bytes()
    store=Store(tmp_path/'data')
    def fail(*args,**kwargs):raise ValueError('simulated bad source')
    monkeypatch.setattr(store.sources,'decode',fail)
    try:
        with pytest.raises(ValueError):store.import_path(external)
        assert not store.photos and not list((store.data/'photos').iterdir())
        assert external.read_bytes()==original
    finally:store.close()


def test_real_raw_import_leaves_no_worker_payload_and_valid_thumbnail(tmp_path):
    sample=os.environ.get('PORTRAITLAB_TEST_RAW_SAMPLE')
    if not sample:pytest.skip('Set PORTRAITLAB_TEST_RAW_SAMPLE to a licensed local camera RAW')
    original_hash=hashlib.sha256(Path(sample).read_bytes()).hexdigest()
    store=Store(tmp_path/'data')
    try:
        photo=store.import_path(sample)
        assert photo['development']['is_raw'] is True
        assert not list((store.data/'cache'/'raw').iterdir())
        with Image.open(store.folder(photo['id'])/'thumbnail.png') as image:
            assert max(image.size)<=240
        assert store.photos[photo['id']]['original_sha256']==original_hash
        assert store.linear(photo['id']).dtype==np.float32
        assert hashlib.sha256(Path(sample).read_bytes()).hexdigest()==original_hash
    finally:store.close()
