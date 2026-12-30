# -*- coding: utf-8 -*-
"""Topaz Starlight pipeline - pure functions (testable outside ComfyUI).

Dual-engine support (2026-08-19):
  - neuroserver/      = 1.6.1 engine  -> 星光 2.5 (slp-25), fallback for Astra trio
  - neuroserver171/   = 1.7.1 engine  -> 星光 2.6 (slp-26), Astra family incl. Fast
Engine is chosen per model_id. Each engine uses its own ffmpeg (1.7.1 needs
its bundled build; 1.6.1 works with bin/ or system ffmpeg).
Astra-family models require >= 9 input frames on BOTH engines (short-clip path
is broken in both; verified 2026-08-19).
"""
import json, os, re, subprocess, sys, shutil, threading, time
import torch
from pathlib import Path
from . import _engine as eng_mod
from ._common import (NS_ENC, _node_ffmpeg, read_video_to_frames, read_video_to_tensor,
                      _env_no_cuda_limit, cuda_to_driver, cuda_name,
                      ProcessingCancelled, terminate_process_tree)

# <ComfyUI>/custom_nodes/ComfyUI-TopazStarlight/topaz_pipeline.py
_NODE_DIR  = Path(__file__).resolve().parent
_ENGINE    = Path(__file__).resolve().parent.parent.parent / 'topaz_engine'

_TVMD = _NODE_DIR / 'tvmd'          # 干净授权目录 (随节点分发, 1KB)

# 模型 -> 引擎目录 / ffmpeg 目录
MODEL_ENGINE = {
    'slp-26':      ('neuroserver171', 'bin171'),   # 星光 (2.5条目=2.6权重) -> 1.7.1 引擎
    'astra':       ('neuroserver171', 'bin171'),   # Astra 家族 -> 1.7.1 引擎
    'astrahq':     ('neuroserver171', 'bin171'),
    'astrasharp':  ('neuroserver171', 'bin171'),
    'astrafast':   ('neuroserver171', 'bin171'),
}
ASTRA_MODELS = ('astra', 'astrahq', 'astrasharp', 'astrafast')
MIN_FRAMES_ASTRA = 9   # Astra 家族最短帧数 (两版引擎均验证: <9 帧走坏路径)


def _ffmpeg_for(model_id):
    """返回 (ffmpeg.exe, ffprobe.exe) 绝对路径, 按模型选中的引擎取配套 ffmpeg."""
    sel = eng_mod.engine_for(model_id, 'sr')
    if sel is not None and sel['gen'] == 'v18':
        p = eng_mod.v18_paths(sel['root'])
        return str(p['ffmpeg']), str(p['bin'] / 'ffprobe.exe')
    root = sel['root'] if sel is not None else eng_mod.engine_dir()
    _, ff_dir = MODEL_ENGINE.get(model_id, ('neuroserver', 'bin'))
    cand = [
        root / ff_dir / 'ffmpeg.exe',
        root / 'bin' / 'ffmpeg.exe',
        Path(r'D:\APP\ffmpeg\bin\ffmpeg.exe'),
    ]
    for c in cand:
        if c.is_file():
            return str(c), str(c.with_name('ffprobe.exe'))
    w = shutil.which('ffmpeg')
    if w:
        return w, w.replace('ffmpeg.exe', 'ffprobe.exe')
    raise RuntimeError('ffmpeg not found - install ffmpeg or put it on PATH')


# --------------------------------------------------------------------------
# engine detection
# --------------------------------------------------------------------------

def _find_bundled(model_id='slp-26'):
    sel = eng_mod.engine_for(model_id, 'sr')
    if sel is None:
        return None
    root = sel['root']
    if sel['gen'] == 'v18':
        if model_id not in eng_mod.SR_MODELS_V18:
            return None  # 1.8.0 包仅含 Fast3 / 2.6 共用权重，Astra 系列无权重
        p = eng_mod.v18_paths(root)
        return {
            'name': 'bundled(v18)',
            'generation': 'v18',
            'root': str(root),
            'ns': str(p['neuro']),
            'model_store': str(p['store']),
            'tvai_dir': str(p['tvmd']),
            'lic': str(p['tvmd'] / 'VR.lic'),
        }
    eng_dir, _ = MODEL_ENGINE.get(model_id, ('neuroserver171', 'bin171'))
    ns = root / eng_dir / 'neuroserver.exe'
    if ns.is_file():
        tvmd = root / 'tvmd'
        return {
            'name': 'bundled(%s)' % eng_dir,
            'generation': 'v17',
            'root': str(root),
            'ns': str(ns),
            'model_store': str(root / 'models'),
            'tvai_dir': str(tvmd) if (tvmd / 'VR.lic').is_file() else str(_TVMD),
            'lic': str(_TVMD / 'VR.lic') if not (tvmd / 'VR.lic').is_file() else str(tvmd / 'VR.lic'),
        }
    return None


def _find_installed():
    """Detect a user-installed Topaz Video (registry InstallDir + common paths)."""
    candidates = []
    try:
        import winreg
        for hive, sub in ((winreg.HKEY_CURRENT_USER, r'Software\Topaz Labs LLC\Topaz Video'),
                          (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Topaz Labs LLC\Topaz Video')):
            try:
                with winreg.OpenKey(hive, sub) as k:
                    val, _ = winreg.QueryValueEx(k, 'InstallDir')
                    if val:
                        candidates.append(Path(val))
            except OSError:
                pass
    except Exception:
        pass
    for base in (Path(os.environ.get('ProgramFiles', 'C:\\Program Files')),
                 Path(os.environ.get('ProgramFiles(x86)', 'C:\\Program Files (x86)')),
                 Path('C:/Program Files'), Path('D:/')):
        candidates.append(base / 'Topaz Labs LLC' / 'Topaz Video')

    for cand in candidates:
        ns = cand / 'neuroserver' / 'neuroserver.exe'
        if not ns.is_file():
            continue
        model_store = None
        for m in (cand / 'models' / 'models', cand / 'models',
                  Path('C:/ProgramData/Topaz Labs LLC/Topaz Video/models')):
            if (m / 'slp25').is_dir():
                model_store = str(m)
                break
        if model_store is None:
            continue
        return {
            'name': 'installed@%s' % cand,
            'ns': str(ns),
            'model_store': model_store,
            'tvai_dir': None,
            'lic': None,
        }
    return None


def _resolve_engine(model_id='slp-26'):
    mode = os.environ.get('TOPAZ_ENGINE_MODE', '').lower()
    sel = eng_mod.engine_for(model_id, 'sr')
    if sel is not None and sel['gen'] == 'v18':
        e = _find_bundled(model_id)  # 1.8.0 便携包完全自洽，不回退安装版
    elif mode == 'detected':
        e = _find_installed() or _find_bundled(model_id)
    else:  # bundled first
        e = _find_bundled(model_id) or _find_installed()
    if e is None:
        if model_id == 'slf-3':
            hint = '星光 Fast 3 需要 1.8.0 引擎包: 请把 TopazVideoEngine 放在 ComfyUI 目录下'
        elif model_id in eng_mod.SR_MODELS_V17_ONLY:
            hint = 'Astra 系列需要 1.7.1 引擎包: 请把 topaz_engine 放在 ComfyUI 目录下'
        else:
            hint = ('当前引擎包不含该模型权重（仅星光 Fast 3 / 2.6）'
                    if sel is not None and sel['gen'] == 'v18' else
                    '未找到星光引擎: 请把 topaz_engine 或 TopazVideoEngine 放在 ComfyUI 目录下')
        raise RuntimeError(hint)
    return e


def _ensure_tvmd():
    if not (_TVMD / 'VR.lic').is_file():
        _TVMD.mkdir(parents=True, exist_ok=True)
        for cand in (_ENGINE / 'tvmd',):
            if (cand / 'VR.lic').is_file():
                shutil.copy(cand / 'VR.lic', _TVMD / 'VR.lic')
                shutil.copy(cand / 'VR.lic', _TVMD / 'Topaz.lic')
                break


def engine_info(model_id='slp-26'):
    e = _resolve_engine(model_id)
    return e['name'], e['ns'], e['model_store']


def write_frames_to_video(frames_uint8, fps, path, qp=14):
    """frames_uint8: (B,H,W,3) uint8 RGB -> h264 mp4 (nvenc, high quality)."""
    ffmpeg, _ = _node_ffmpeg()
    b, h, w, c = frames_uint8.shape
    cmd = [ffmpeg, '-y', '-loglevel', 'error',
           '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-s', f'{w}x{h}', '-r', str(fps), '-i', '-',
           '-c:v', 'h264_nvenc', '-preset', 'p7', '-tune', 'hq',
           '-rc', 'constqp', '-qp', str(qp), '-pix_fmt', 'yuv420p', path]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    # memoryview 零复制直写 pipe，避免 tobytes() 全量副本（大视频时省一份完整内存）
    _, err = p.communicate(input=memoryview(frames_uint8))
    if p.returncode != 0:
        raise RuntimeError(f'ffmpeg encode failed: {err.decode(errors="replace")[:300]}')


def run_starlight(in_path, out_path, scale, frames, w, h, strength=1.0, model_id='slp-26', log=print,
                  max_gpu_mem=16, on_progress=None, device=None, should_stop=None):
    """Run the Topaz neuroserver on a video file (engine chosen per model_id).
    on_progress(pct): optional callback, receives 0-100 int as engine reports it.
    device: CUDA 设备号（--device，默认 None=引擎默认 gpu_id 0）。
    should_stop: 可选回调，每 0.5s 轮询一次；返回 True 时杀掉引擎并抛
                 ProcessingCancelled（批量任务取消用）。"""
    if model_id in ASTRA_MODELS and frames < MIN_FRAMES_ASTRA:
        raise RuntimeError(
            f'Astra 系列模型需要至少 {MIN_FRAMES_ASTRA} 帧输入 (当前 {frames} 帧), '
            '两版引擎的短视频路径均存在缺陷。请用更长的视频 (或提高帧率)。')

    eng = _resolve_engine(model_id)
    ffmpeg, ffprobe = _ffmpeg_for(model_id)
    is18 = eng.get('generation') == 'v18'
    if is18:
        # 1.8.0: 把所选卡暴露为 CUDA_VISIBLE_DEVICES 中唯一的逻辑 0（规避 Triton 非0卡 bug）。
        # 节点传来的 device 是 CUDA 号；CVD 也按 CUDA 枚举解释，必须直传，
        # 转成 nvidia-smi 物理号会在这台双卡机上选反（CUDA0=4070TiS, 物理0=4060Ti）。
        cuda_idx = 0 if device is None else int(device)
        env = eng_mod.v18_env('sr', cuda_idx, eng['root'])
        # nvidia-smi 按物理号查显存，这里才做 CUDA→物理 转换
        limit = eng_mod.vram_limit_for(cuda_to_driver(cuda_idx), max_gpu_mem)
        filters = json.dumps([{"model": model_id, "enhancement_strength": strength}])
    else:
        env = _env_no_cuda_limit()
        # 神经服务器内部也会调 ffmpeg/ffprobe，子进程 PATH 必须能找到 (1.7.1 必须自带版)
        env['PATH'] = str(Path(ffmpeg).parent) + os.pathsep + env.get('PATH', '')
        env['TOPAZ_MODEL_STORE'] = eng['model_store']
        if eng['tvai_dir']:
            env['TVAI_MODEL_DIR'] = eng['tvai_dir']
            env['TOPAZLABS_LICENSE'] = eng['lic']
        else:
            env.pop('TVAI_MODEL_DIR', None)
            env.pop('TOPAZLABS_LICENSE', None)
        limit = max_gpu_mem
        if model_id == 'slp-26':
            # 1.7.1 GUI 原版参数: 星光带 softness(默认1), Astra 家族不带
            filters = '[{"model": "%s", "enhancement_strength": %s, "softness": 1}]' % (model_id, strength)
        else:
            filters = '[{"model": "%s", "enhancement_strength": %s}]' % (model_id, strength)
    log('  [Topaz] 模型: %s' % model_id)
    # 输出尺寸取整并对齐到偶数（h264/yuv420p 要求偶数宽高）
    ow = int(round(w * scale)); ow += ow % 2
    oh = int(round(h * scale)); oh += oh % 2
    cmd = [eng['ns'], '--once',
           '--input-path', in_path,
           '--output-path', out_path,
           '--start-frame-idx', '0',
           '--end-frame-idx', str(frames),
           '--max-gpu-mem', str(limit),
           '--filters', filters,
           '--output-width', str(ow),
           '--output-height', str(oh),
           '--upscale-factor', str(scale),
           '--ffmpeg-encoding', NS_ENC]
    if is18:
        cmd += ['--device', '0']
    elif device is not None:
        cmd += ['--device', str(device)]
    log('  [Topaz] 引擎: %s' % eng['name'])
    log('  [Topaz] 模型目录: %s' % eng['model_store'])
    log('  [Topaz] GPU: %s' % (
        'CUDA%d %s->逻辑0' % (cuda_idx, cuda_name(cuda_idx)) if is18 else
        ('默认(0)' if device is None else str(device))))
    log('  [Topaz] 开始处理 ...')
    proc = subprocess.Popen(cmd, env=env, cwd=str(Path(eng['ns']).parent),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding='utf-8', errors='replace',
                            start_new_session=os.name != 'nt')
    # 取消看门狗: neuroserver 静默时也能及时响应 ComfyUI 的取消按钮
    cancelled = threading.Event()
    if should_stop is not None:
        def _watch():
            while proc.poll() is None:
                if should_stop():
                    cancelled.set()
                    try:
                        terminate_process_tree(proc)
                    except Exception:
                        pass
                    return
                time.sleep(0.5)
        threading.Thread(target=_watch, daemon=True).start()
    for line in proc.stdout:
        line = line.rstrip()
        if line:
            log('  [Topaz] ' + line)
            # 解析进度 (神经服务器逐帧输出 progress 字段)
            if on_progress is not None:
                m = re.search(r'"progress"\s*:\s*(\d+)', line)
                if m:
                    on_progress(int(m.group(1)))
    proc.wait()
    if cancelled.is_set():
        raise ProcessingCancelled('批量任务已取消（超分阶段）')
    if proc.returncode != 0:
        raise RuntimeError(f'neuroserver failed (exit {proc.returncode})')
    if not os.path.isfile(out_path):
        raise RuntimeError('neuroserver produced no output file')
