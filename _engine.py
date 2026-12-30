# -*- coding: utf-8 -*-
"""引擎适配层：自动发现 1.7.1 / 1.8.0 两套引擎，按模型选择，无需环境变量。

设计目标：朋友拿到包放进 ComfyUI 目录即可用，不设任何环境变量。
代际判定只看目录内容（neuroserver/neuroserver.exe = v18，neuroserver171/ = v17），
不认目录名——所以新包叫 TopazVideoEngine 或 topaz_engine 都能被识别。

候选扫描顺序（先命中先用）：
  1. TOPAZ_ENGINE_DIR（若设，兼容旧用法，最高优先）
  2. <ComfyUI>/TopazVideoEngine     → 通常 v18
  3. <ComfyUI>/topaz_engine         → 通常 v17

按模型路由（v18 优先、v17 兜底）：
  slf-3（Fast 3）      仅 v18（旧引擎不认这个模型名）
  astra 系列 4 个      仅 v17（1.8.0 包已清 Astra 权重）
  slp-26 / 插帧 3 个   v18 优先，v17 兜底

子进程环境差异（1.8.0 必须收紧 PATH；非 0 号卡 Triton 有 bug，映射逻辑 0）：
见 v18_env()。
"""
import os
import subprocess
from pathlib import Path

_NODE_DIR = Path(__file__).resolve().parent
_COMFY_ROOT = _NODE_DIR.parent.parent          # <ComfyUI>
_DEFAULT_ENGINE = _COMFY_ROOT / 'topaz_engine'  # 兼容旧调用

# 1.8.0 引擎包实际带权重的模型（Astra 系列权重已清，不可用）
SR_MODELS_V18 = ('slf-3', 'slp-26')
FI_MODELS_V18 = ('apo-8', 'chr-2', 'aion-1')
SR_MODELS_V17_ONLY = ('astra', 'astrahq', 'astrasharp', 'astrafast')


def _candidate_roots():
    """候选引擎根目录，按优先级顺序（去重在 discover 里做）。"""
    env = os.environ.get('TOPAZ_ENGINE_DIR', '').strip()
    if env:
        yield Path(env).expanduser()
    yield _COMFY_ROOT / 'TopazVideoEngine'
    yield _COMFY_ROOT / 'topaz_engine'


def gen_of(root):
    """判定一个目录的代际：'v18' / 'v17' / None（不是引擎目录）。"""
    r = Path(root)
    if (r / 'neuroserver' / 'neuroserver.exe').is_file():
        return 'v18'
    if (r / 'neuroserver171' / 'neuroserver.exe').is_file():
        return 'v17'
    return None


def discover():
    """返回所有发现的引擎 [{'root': Path, 'gen': 'v18'|'v17'}]，v18 优先。"""
    out = []
    seen = set()
    for r in _candidate_roots():
        key = str(r.resolve()).lower() if r.exists() else str(r).lower()
        if key in seen:
            continue
        seen.add(key)
        g = gen_of(r)
        if g:
            out.append({'root': r, 'gen': g})
    # v18 优先，其次保持扫描顺序
    return sorted(out, key=lambda e: 0 if e['gen'] == 'v18' else 1)


def engine_for(model_id, kind='sr'):
    """按模型选引擎，返回 {'root': Path, 'gen': ...} 或 None。

    kind 仅用于语义清晰；插帧模型与 slf-3 的归属判定与 kind 无关。
    """
    engines = discover()
    if not engines:
        return None
    v18 = next((e for e in engines if e['gen'] == 'v18'), None)
    v17 = next((e for e in engines if e['gen'] == 'v17'), None)
    if model_id == 'slf-3':
        return v18
    if model_id in SR_MODELS_V17_ONLY:
        return v17
    # slp-26 与插帧模型：v18 优先，v17 兜底
    return v18 or v17


# ---- 以下为兼容接口：旧代码无参调用仍可用；pipeline 已改为传显式 root ----

def engine_dir():
    """默认引擎根（兼容旧调用）。优先 v18，其次 v17，最后旧默认路径。"""
    engines = discover()
    return engines[0]['root'] if engines else _DEFAULT_ENGINE


def is_v18(root=None):
    r = Path(root) if root is not None else engine_dir()
    return gen_of(r) == 'v18'


def generation(root=None):
    return 'v18' if is_v18(root) else 'v17'


def v18_paths(root=None):
    r = Path(root) if root is not None else engine_dir()
    return {
        'root': r,
        'bin': r / 'bin',
        'models': r / 'models',
        'store': r / 'models' / 'models',
        'meta': r / 'models' / 'meta',
        'weights': r / 'models' / 'weights',
        'tvmd': r / 'tvmd',
        'neuro': r / 'neuroserver' / 'neuroserver.exe',
        'ffmpeg': r / 'bin' / 'ffmpeg.exe',
    }


def _clean_path(bin_dir):
    """干净 PATH：bin + 系统目录，屏蔽宿主第三方 DLL 冲突。"""
    win = os.environ.get('SystemRoot', r'C:\Windows')
    return os.pathsep.join([str(bin_dir), os.path.join(win, 'System32'), win])


def v18_env(kind, gpu_index, root=None):
    """1.8.0 子进程环境。

    kind: 'sr'（超分）或 'fi'（插帧）
    gpu_index: CUDA 设备号（与 torch / 引擎 --device 同语义）。CUDA_VISIBLE_DEVICES
               按 CUDA 枚举解释，不能传 nvidia-smi 的物理号，否则双卡选反。
    root: 显式引擎根；不传时用默认引擎（兼容旧调用）
    """
    p = v18_paths(root)
    lic = p['tvmd'] / 'VR.lic'
    if not lic.is_file():
        raise RuntimeError(f'1.8.0 引擎缺少授权文件: {lic}')
    env = os.environ.copy()
    env['PATH'] = _clean_path(p['bin'])
    env['CUDA_VISIBLE_DEVICES'] = str(int(gpu_index))
    env['TOPAZ_MODEL_STORE'] = str(p['store'])
    env['TOPAZLABS_LICENSE'] = str(lic)
    if kind == 'sr':
        env['TVAI_MODEL_DIR'] = str(p['tvmd'])
        env.pop('TVAI_MODEL_DATA_DIR', None)
    else:
        env['TVAI_MODEL_DIR'] = str(p['meta'])
        env['TVAI_MODEL_DATA_DIR'] = str(p['weights'])
    return env


def vram_limit_for(gpu_index, requested=96.0):
    """1.8.0 显存上限：96（=不设限）时按所选卡显存留 1.5 GiB 余量，其余显式值直接用。"""
    if requested is not None and requested < 96.0:
        return max(4, int(round(requested)))
    try:
        out = subprocess.check_output(
            ['nvidia-smi', f'--id={gpu_index}',
             '--query-gpu=memory.total', '--format=csv,noheader,nounits'],
            text=True, timeout=15)
        total_gb = float(out.strip().splitlines()[0]) / 1024.0
        return min(96, max(4, int(total_gb - 1.5)))
    except Exception:
        return 12


def sr_model_choices():
    """超分下拉：合并所有已发现引擎中"实际有权重"的模型。v18 优先。

    v17 便携包可能只有部分 Astra 权重（本机 astrahq/astrasharp 目录为空），
    列出跑不了的模型是误导，故按权重目录非空过滤。
    """
    engines = discover()
    out = []
    if any(e['gen'] == 'v18' for e in engines):
        out += ['星光 Fast 3', '星光 2.6']
    for e in engines:
        if e['gen'] != 'v17':
            continue
        store = e['root'] / 'models'
        # 星光 2.6 兜底：v18 不在时由 v17 提供
        if '星光 2.6' not in out and any((store / d).is_dir() and list((store / d).iterdir())
                                      for d in ('slp26', 'slp25')):
            out.append('星光 2.6')
        for label, mid in (('Astra', 'astra'), ('Astra HQ', 'astrahq'),
                           ('Astra Fast', 'astrafast'), ('Astra Sharp', 'astrasharp')):
            d = store / mid
            if d.is_dir() and list(d.iterdir()) and label not in out:
                out.append(label)
    return out or ['星光 2.6']   # 无引擎时也给出默认值，运行时再报错


def describe_engines():
    """诊断用：列出所有发现的引擎。"""
    return [(e['gen'], str(e['root'])) for e in discover()]
