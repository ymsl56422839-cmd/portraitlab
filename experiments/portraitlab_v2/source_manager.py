"""Immutable developed sources and atomic redevelopment transactions.

SPDX-License-Identifier: AGPL-3.0-only
"""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

import numpy as np
from fastapi import HTTPException


class SourceManager:
    def __init__(self, store):
        self.store = store
        self.arrays = {}
        self._raw_outputs = {}

    def path(self, identifier, snapshot=None, *, linear=False, initial=False):
        p = snapshot if snapshot is not None else self.store.photos[identifier]
        spec = p.get('_initial_source' if initial else '_source', {})
        relative = spec.get('linear' if linear else 'proxy')
        root = self.store.folder(identifier).resolve()
        if not relative:
            return None if linear else root/'original.npy'
        path = (root/relative).resolve()
        if not path.is_relative_to(root):
            raise ValueError('显影底图路径无效。')
        return path

    def array(self, identifier, snapshot=None, *, linear=False, initial=False):
        path = self.path(identifier, snapshot, linear=linear, initial=initial)
        if path is None:
            from .workspace import to_linear
            return to_linear(self.array(identifier, snapshot, initial=initial))
        with self.store.lock:
            key = str(path)
            if key not in self.arrays:
                self.arrays[key] = np.load(path, mmap_mode='r', allow_pickle=False)
                while len(self.arrays) > 12:
                    self.arrays.pop(next(iter(self.arrays)))
            return self.arrays[key]

    def decode(self, path, recipe=None):
        from .raw_processing import decode_source, DecodedSource, RAW_EXTENSIONS, validate_recipe
        if Path(path).suffix.lower() not in RAW_EXTENSIONS:
            return decode_source(path, recipe)
        recipe = validate_recipe(recipe)
        folder=self.store.data/'cache'/'raw'/uuid.uuid4().hex
        folder.mkdir(parents=True)
        linear = proxy = None
        try:
            request=folder/'request.json'
            request.write_text(json.dumps({'source':str(Path(path).resolve()),'output_dir':str(folder/'decoded'),
                'recipe':recipe},ensure_ascii=False),encoding='utf-8')
            worker=Path(__file__).with_name('raw_worker.py')
            with (folder/'worker.log').open('w',encoding='utf-8') as log:
                process=subprocess.Popen([sys.executable,'-B',str(worker),'--request',str(request)],
                    cwd=self.store.data,env=self.store.worker_environment(),stdout=log,stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                try:code=process.wait(timeout=180)
                except subprocess.TimeoutExpired:
                    process.kill();process.wait()
                    raise ValueError('RAW 显影超时，原结果仍保留。')
            output=folder/'decoded'
            if code or not (output/'metadata.json').is_file():
                raise ValueError(self._worker_error(folder, code))
            if (output/'metadata.json').stat().st_size > 65536:
                raise ValueError('RAW 显影结果的元数据异常。')
            metadata=json.loads((output/'metadata.json').read_text(encoding='utf-8'))
            linear=np.load(output/'linear.npy',mmap_mode='r',allow_pickle=False)
            proxy=np.load(output/'proxy.npy',mmap_mode='r',allow_pickle=False)
            self._validate_decoded(linear, proxy, metadata, recipe)
            decoded=DecodedSource(linear,proxy,metadata,metadata['recipe'],True)
            self._raw_outputs[id(decoded)] = (decoded, folder)
            return decoded
        except Exception:
            for array in (linear, proxy):
                if isinstance(array, np.memmap):array._mmap.close()
            self._cleanup_decode(folder, keep_log=True)
            raise

    def _worker_error(self, folder, code):
        log=folder/'worker.log'
        with log.open('rb') as stream:
            stream.seek(max(0,log.stat().st_size-16384))
            lines=stream.read().decode('utf-8',errors='replace').splitlines()
        for line in reversed(lines):
            try:response=json.loads(line)
            except (ValueError, TypeError):continue
            if isinstance(response,dict) and response.get('ok') is False and isinstance(response.get('message'),str):
                return 'RAW 显影未完成：'+response['message'][:1000]
        detail=f'工作进程异常退出（退出码 {code}）' if code else '工作进程未返回完整结果'
        return f'RAW 显影未完成：{detail}。详细记录：{log}'

    @staticmethod
    def _validate_decoded(linear, proxy, metadata, recipe):
        from .raw_processing import MAX_PIXELS, PIPELINE_VERSION, validate_recipe
        if not isinstance(metadata,dict):raise ValueError('RAW 显影结果的元数据无效。')
        expected={'is_raw':True,'working_space':'linear-sRGB','working_dtype':'float32',
            'working_range':[0,1],'scene_hdr':False,'pipeline':PIPELINE_VERSION,
            'linear_file':'linear.npy','proxy_file':'proxy.npy'}
        if any(metadata.get(k)!=v for k,v in expected.items()) or metadata.get('is_raw') is not True:
            raise ValueError('RAW 显影结果的颜色空间或版本不匹配。')
        if not isinstance(metadata.get('recipe'),dict) or validate_recipe(metadata['recipe'])!=recipe:
            raise ValueError('RAW 显影结果与请求参数不一致。')
        width,height=metadata.get('width'),metadata.get('height')
        if type(width) is not int or type(height) is not int or min(width,height)<16 or width*height>MAX_PIXELS:
            raise ValueError('RAW 显影结果的尺寸无效。')
        if linear.dtype!=np.float32 or proxy.dtype!=np.uint8 or linear.shape!=(height,width,3) or proxy.shape!=linear.shape:
            raise ValueError('RAW 显影结果的位深或数组尺寸不匹配。')
        for top in range(0,height,128):
            block=linear[top:top+128]
            if not np.isfinite(block).all() or np.min(block)<0 or np.max(block)>1:
                raise ValueError('RAW 显影结果包含无效像素。')

    def _cleanup_decode(self, folder, *, keep_log):
        data=self.store.data.resolve()
        root=(data/'cache'/'raw').resolve()
        folder=Path(folder).resolve()
        if root!=data/'cache'/'raw' or folder.parent!=root or len(folder.name)!=32 or uuid.UUID(folder.name).hex!=folder.name:
            raise ValueError('RAW 临时目录超出允许的清理范围。')
        output=folder/'decoded'
        if output.exists():
            if output.resolve()!=folder/'decoded':
                raise ValueError('RAW 临时结果路径超出允许的清理范围。')
            shutil.rmtree(output)
        if not keep_log:
            for name in ('request.json','worker.log'):
                (folder/name).unlink(missing_ok=True)
            try:folder.rmdir()
            except OSError:pass  # Unexpected files are never swept up recursively.

    def release(self, decoded):
        owned=self._raw_outputs.pop(id(decoded),None)
        if owned is None:return
        for array in (decoded.linear,decoded.proxy):
            if isinstance(array,np.memmap):array._mmap.close()
        self._cleanup_decode(owned[1],keep_log=False)

    def save(self, directory, decoded):
        generation = uuid.uuid4().hex
        target = directory/'develop'/generation
        try:
            target.mkdir(parents=True)
            np.save(target/'linear.npy', decoded.linear, allow_pickle=False)
            np.save(target/'proxy.npy', decoded.proxy, allow_pickle=False)
        finally:
            self.release(decoded)
        return {'generation':generation, 'linear':f'develop/{generation}/linear.npy',
                'proxy':f'develop/{generation}/proxy.npy'}

    def develop(self, identifier, body):
        from .raw_processing import validate_recipe
        if set(body)-{'expected_version','recipe'}:
            raise ValueError('显影参数含未知字段。')
        recipe = validate_recipe(body.get('recipe'))
        with self.store.lock:
            p = self.store.photos[identifier]
            self.store.workspace.ensure_editable(p, body.get('expected_version'))
            if not p.get('_original_file'):
                raise ValueError('此旧项目未保留源文件。请重新导入原片以使用可撤销显影。')
            if recipe == p.get('development',{}).get('recipe'):
                return self.store.public(identifier)
            before = deepcopy(p)
            p['development'].update(status='running', message='正在重新显影并更新照片分析；完成前保持原结果。')
            try:
                self.store.persist()
                self.store.pool.submit(self._develop, identifier, before, recipe)
            except Exception:
                self.store.photos[identifier] = before
                self.store.persist()
                raise
        return self.store.public(identifier)

    def _develop(self, identifier, before, recipe):
        decoded=None
        try:
            from .workspace import defaults
            folder = self.store.folder(identifier)
            source = (folder/before['_original_file']).resolve()
            if not source.is_relative_to(folder.resolve()):
                raise ValueError('原片路径无效。')
            decoded = self.decode(source, recipe)
            if list(decoded.proxy.shape[:2]) != [before['height'],before['width']]:
                raise ValueError('新显影尺寸发生变化；为保护笔刷坐标，本次显影未应用。')
            candidate = deepcopy(before)
            candidate['_source'] = self.save(folder, decoded)
            candidate['source_revision'] = candidate['_source']['generation']
            candidate.update(selected_ids=[], candidates=[], analysis_generation='none',
                             analysis={'status':'idle','message':'显影已更新，瑕疵修补需要重新确认。'},
                             manual_requests={}, _assets={})
            # A repair delta is tied to its exact source. Preserve it in undo;
            # never silently attach it to pixels from a different development.
            invalidated = []
            if before.get('selected_ids'):
                invalidated.append('已确认的瑕疵修补')
            if before.get('candidates'):
                invalidated.append('瑕疵候选')
            if candidate['settings']['retouch'].get('mark_fade'):
                candidate['settings']['retouch']['mark_fade'] = 0
                invalidated.append('依赖候选范围的痘印色泽调整')
            candidate['preparation'] = {'status':'idle','analysis_ready':False,'skin_ready':False,'geometry_ready':False}
            requirements = self.store.workspace.requirements(candidate['settings'])
            for feature,key in [('analysis','analysis_ready'),('skin','skin_ready'),('lighting','geometry_ready')]:
                if before.get('preparation',{}).get(key): requirements.add(feature)
            if requirements:
                candidate = self.store.workspace._prepare_sync(identifier, list(requirements),
                    before.get('preparation',{}).get('device','auto'), before.get('face_index'),
                    snapshot=candidate, publish=False)
            message = '显影已更新，原始显影对照保持不变。'
            if invalidated:
                message += '需重新确认：'+'、'.join(invalidated)+'；可撤销显影恢复此前全部结果。'
            candidate['development'] = {'is_raw':decoded.is_raw, 'status':'ready', 'recipe':decoded.recipe,
                'metadata':decoded.metadata, 'message':message, 'invalidated_layers':invalidated}
            candidate['_edit_label'] = '重新显影'
            with self.store.lock:
                current = self.store.photos[identifier]
                if self.store.closing or current['version'] != before['version']:
                    raise ValueError('照片状态已经改变，本次显影未应用。')
                candidate['history'].append(self.store.snapshot(before))
                candidate['history'] = candidate['history'][-100:]
                candidate['redo'] = []
                candidate['version'] = before['version']+1
                self.store.photos[identifier] = candidate
                try:self.store.persist()
                except Exception:
                    self.store.photos[identifier] = current
                    raise
        except Exception as error:
            with self.store.lock:
                p = self.store.photos[identifier]
                if p['version'] == before['version']:
                    p['development'] = {**before['development'],'status':'error',
                        'message':'显影未应用，原结果仍保留：'+str(error)}
                    self.store.persist()
        finally:
            if decoded is not None:self.release(decoded)

    def close(self):
        for decoded,folder in list(self._raw_outputs.values()):
            self.release(decoded)
        self.arrays.clear()
