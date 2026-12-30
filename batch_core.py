# -*- coding: utf-8 -*-
"""批量视频处理核心（P0）：扫描 / 探测 / 归一化 / 命名 / 音频 / 报告。

设计约束
  - 批量链路是「文件进、文件出」，不经过 IMAGE 张量，内存与视频时长无关。
  - 纯函数 + 常量，不依赖 ComfyUI 也能直接 import 测试（folder_paths 可选）。
  - 所有中间文件统一 topazbatch_ 前缀，交给 nodes._cleanup_stale_temp 清理。
  - 输出命名幂等（镜像源目录 + 固定后缀），配合「跳过已存在」= 断点续跑。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
import uuid
from datetime import datetime
from pathlib import Path

from ._common import _node_ffmpeg


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

VIDEO_EXTS = ('.mp4', '.mov', '.mkv', '.webm', '.avi', '.m4v',
              '.ts', '.flv', '.wmv', '.mpg', '.mpeg', '.mts', '.m2ts')

# 引擎能稳定直读的编码/像素格式；其余先归一化，避免批量跑到第 17 个才炸
_SAFE_CODECS = ('h264', 'hevc')
_SAFE_PIXFMT = ('yuv420p', 'yuvj420p', 'nv12')

# 本插件产物的后缀，扫描时排除，防止自我递归：
#   超分 _x2 / _x1.78
#   插帧 _60fps，慢动作 _slow2x_60fps（新格式）或 _60fps_slow2x（旧格式，兼容）
_OUTPUT_SUFFIX_RE = re.compile(
    r'_(?:x\d+(?:\.\d+)?|\d+(?:\.\d+)?fps)(?:_slow\d+(?:\.\d+)?x)?$', re.IGNORECASE)

# 插帧产物（比 _OUTPUT_SUFFIX_RE 窄：只认 fps 后缀，保留上游的 _x2）
_FPS_SUFFIX_RE = re.compile(
    r'_\d+(?:\.\d+)?fps(?:_slow\d+(?:\.\d+)?x)?$', re.IGNORECASE)

_NAT_RE = re.compile(r'(\d+)')


# ---------------------------------------------------------------------------
# ComfyUI 目录（可脱离 ComfyUI 运行）
# ---------------------------------------------------------------------------

def _folder_paths():
    try:
        import folder_paths  # noqa: F401  ComfyUI 平铺结构
        return folder_paths
    except Exception:
        pass
    try:
        from comfy import folder_paths  # noqa: F401
        return folder_paths
    except Exception:
        return None


def temp_dir() -> Path:
    fp = _folder_paths()
    try:
        d = fp.get_temp_directory() if fp is not None else None
    except Exception:
        d = None
    if not d:
        import tempfile
        d = tempfile.gettempdir()
    return Path(d)


def input_dir() -> Path:
    fp = _folder_paths()
    try:
        d = fp.get_input_directory() if fp is not None else None
    except Exception:
        d = None
    return Path(d) if d else Path.cwd() / 'input'


def output_dir_root() -> Path:
    fp = _folder_paths()
    try:
        d = fp.get_output_directory() if fp is not None else None
    except Exception:
        d = None
    return Path(d) if d else Path.cwd() / 'output'


def temp_file(prefix: str, ext: str = '.mp4') -> Path:
    d = temp_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d / f'topazbatch_{prefix}_{uuid.uuid4().hex[:10]}{ext}'


def resolve_input_path(p) -> Path:
    """相对路径按 ComfyUI/input 解析（用户最常把素材放那里）。"""
    q = Path(str(p)).expanduser()
    if q.is_absolute():
        return q
    return input_dir() / q


def output_root(user_dir: str, date_sub: bool = True) -> Path:
    p = output_dir_root()
    if user_dir and str(user_dir).strip():
        p = p / str(user_dir).strip().strip('/\\')
    if date_sub:
        p = p / datetime.now().strftime('%Y-%m-%d')
    return p


# ---------------------------------------------------------------------------
# 扫描
# ---------------------------------------------------------------------------

def _split_patterns(patterns) -> list:
    parts = [s for s in re.split(r'[;,\s]+', patterns or '') if s.strip()]
    return parts or ['*.mp4']


def _natural_key(s: str):
    return [int(t) if t.isdigit() else t for t in _NAT_RE.split(s.lower())]


def _dedup_sorted(files) -> list:
    seen, out = set(), []
    for f in files:
        try:
            k = str(Path(f).resolve()).lower()
        except Exception:
            k = str(f).lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(Path(f))
    out.sort(key=lambda x: _natural_key(str(x)))
    return out


def _name_stem(name: str) -> str:
    """文件名主体；顺手去掉失败残留的 .part（clip_x2.part.mp4 -> clip_x2）。"""
    return re.sub(r'\.part$', '', Path(name).stem, flags=re.IGNORECASE)


def is_plugin_output(name: str) -> bool:
    """文件名是否为本插件的产物（_x2 / _1.78x / _60fps，含 .part 半成品）。"""
    return bool(_OUTPUT_SUFFIX_RE.search(_name_stem(name)))


def is_fps_output(name: str) -> bool:
    """插帧产物（_60fps / _slow2x_60fps / 旧格式 _60fps_slow2x，含 .part）。

    批量插帧扫描时只排除它自己，保留上游的 _x2。
    """
    return bool(_FPS_SUFFIX_RE.search(_name_stem(name)))


def scan_videos(folder, patterns='*.mp4', recursive=True,
                exclude_outputs=False, exclude=None) -> list:
    """返回排序后的视频路径列表。

    folder 可以是文件夹，也可以是 .txt 清单（每行一个路径，相对清单目录）。
    """
    p = resolve_input_path(folder)
    if not p.exists():
        raise FileNotFoundError(f'源路径不存在: {p}')

    if p.is_file():
        if p.suffix.lower() != '.txt':
            raise ValueError(f'源路径既不是文件夹也不是 .txt 清单: {p}')
        files = []
        for line in p.read_text(encoding='utf-8', errors='replace').splitlines():
            line = line.strip().strip('"').strip("'")
            if not line or line.startswith('#'):
                continue
            q = Path(line)
            if not q.is_absolute():
                q = p.parent / q
            if q.is_file():
                files.append(q)
        out = _dedup_sorted(files)
    else:
        pats = _split_patterns(patterns)
        found = []
        for pat in pats:
            it = p.rglob(pat) if recursive else p.glob(pat)
            found.extend(x for x in it if x.is_file())
        # 只保留视频扩展名（防止 *. * 把 json/png 也吃进来）
        found = [f for f in found if f.suffix.lower() in VIDEO_EXTS]
        out = _dedup_sorted(found)

    if exclude_outputs:
        out = [f for f in out if not is_plugin_output(f.name)]
    if exclude is not None:
        out = [f for f in out if not exclude(f.name)]
    return out


# ---------------------------------------------------------------------------
# 探测
# ---------------------------------------------------------------------------

def parse_rate(s) -> float:
    if not s:
        return 0.0
    s = str(s)
    try:
        if '/' in s:
            a, b = s.split('/', 1)
            b = float(b)
            return float(a) / b if b else 0.0
        return float(s)
    except Exception:
        return 0.0


def probe_video(path, ffprobe=None) -> dict:
    """ffprobe 读元数据（不数帧，长视频也是毫秒级）。"""
    if ffprobe is None:
        ffprobe = _node_ffmpeg()[1]
    r = subprocess.run(
        [ffprobe, '-v', 'error', '-print_format', 'json',
         '-show_streams', '-show_format', _lp(str(path))],
        capture_output=True, text=True, encoding='utf-8',
        errors='replace', timeout=120)
    if r.returncode != 0:
        raise RuntimeError('ffprobe 失败: ' + (r.stderr or '').strip()[:300])
    return parse_probe(json.loads(r.stdout or '{}'), path)


def parse_probe(info: dict, path=None) -> dict:
    fmt = info.get('format') or {}
    streams = info.get('streams') or []
    v = next((s for s in streams if s.get('codec_type') == 'video'), None)
    if v is None:
        raise RuntimeError('没有视频流')
    has_audio = any(s.get('codec_type') == 'audio' for s in streams)

    w = int(v.get('width') or 0)
    h = int(v.get('height') or 0)
    r_fps = parse_rate(v.get('r_frame_rate'))
    a_fps = parse_rate(v.get('avg_frame_rate'))
    fps = a_fps or r_fps

    duration = 0.0
    try:
        duration = float(v.get('duration') or fmt.get('duration') or 0)
    except Exception:
        duration = 0.0

    nf = v.get('nb_frames')
    if str(nf).isdigit() and int(nf) > 0:
        frames = int(nf)
    elif fps > 0 and duration > 0:
        frames = int(round(duration * fps))
    else:
        frames = 0

    rotation = 0
    for sd in (v.get('side_data_list') or []):
        if 'rotation' in sd:
            try:
                rotation = int(float(sd['rotation']))
            except Exception:
                pass
    if not rotation:
        try:
            rotation = int(float((v.get('tags') or {}).get('rotate', 0) or 0))
        except Exception:
            rotation = 0

    # VFR 粗判：r_frame_rate 与 avg 偏离，或 r 是大分母的异常值（如 1000/1）
    vfr = False
    if r_fps and a_fps and abs(r_fps - a_fps) > max(0.05, 0.01 * a_fps):
        vfr = True
    if r_fps > 240 or (r_fps and r_fps < 1):
        vfr = True

    return {
        'path': str(path) if path else '',
        'width': w,
        'height': h,
        'fps': fps,
        'r_fps': r_fps,
        'avg_fps': a_fps,
        'vfr': vfr,
        'codec': str(v.get('codec_name') or ''),
        'pix_fmt': str(v.get('pix_fmt') or ''),
        'duration': duration,
        'frames': frames,
        'has_audio': has_audio,
        'rotation': rotation,
        'size': int(fmt.get('size') or 0),
    }


def normalize_reason(info: dict) -> list:
    """返回需要归一化的原因列表；空列表 = 可以直读。"""
    rs = []
    w, h = info.get('width', 0), info.get('height', 0)
    if w and h and (w % 2 or h % 2):
        rs.append(f'奇数尺寸 {w}x{h}')
    if info.get('vfr'):
        rs.append('可变帧率')
    if info.get('rotation'):
        rs.append(f"旋转 {info['rotation']}°")
    if info.get('pix_fmt') and info['pix_fmt'] not in _SAFE_PIXFMT:
        rs.append(f"像素格式 {info['pix_fmt']}")
    if info.get('codec') and info['codec'] not in _SAFE_CODECS:
        rs.append(f"编码 {info['codec']}")
    return rs


# ---------------------------------------------------------------------------
# 视频处理小工具
# ---------------------------------------------------------------------------

def _lp(p) -> str:
    r"""Windows 长路径：加 \\?\ 前缀（>=240 字符才加）。"""
    s = str(p)
    if os.name != 'nt' or s.startswith('\\\\?\\'):
        return s
    if len(s) >= 240 and os.path.isabs(s):
        return '\\\\?\\' + s
    return s


def run_ffmpeg(args, timeout=None, label='ffmpeg'):
    r = subprocess.run(args, capture_output=True, text=True,
                       encoding='utf-8', errors='replace', timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(
            f'{label} 失败 (exit {r.returncode}):\n'
            + (r.stderr or '')[-800:].strip())
    return r


def _even_scale_filter() -> str:
    return 'scale=trunc(iw/2)*2:trunc(ih/2)*2'


def encode_args(qp=14) -> list:
    """统一编码参数（GPU）。拼接/切分/归一化必须完全一致，否则 -c copy 拼不起来。"""
    return ['-c:v', 'h264_nvenc', '-preset', 'p7', '-tune', 'hq',
            '-rc', 'constqp', '-qp', str(int(qp)), '-pix_fmt', 'yuv420p']


def encode_args_cpu(qp=14) -> list:
    return ['-c:v', 'libx264', '-crf', str(int(qp)), '-preset', 'medium',
            '-pix_fmt', 'yuv420p']


def encode_to(base_args, dst, qp=14, label='编码'):
    """base_args 已含输入与滤镜；先试 NVENC，失败回退 CPU。"""
    try:
        run_ffmpeg(list(base_args) + encode_args(qp) + [_lp(str(dst))], label=label)
    except Exception as e:
        print(f'  [{label}] GPU 编码不可用，回退 CPU: {str(e)[:120]}')
        run_ffmpeg(list(base_args) + encode_args_cpu(qp) + [_lp(str(dst))],
                   label=f'{label}(CPU)')


def normalize_video(src, dst, fps, qp=14, log=print, no_audio=False) -> Path:
    """把源归一化为引擎能直读的 CFR / 偶数尺寸 / 8bit / yuv420p。

    只在 normalize_reason() 非空时调用。音频一并转 aac 保住（后面还要 mux）。
    no_audio=True 时彻底不写音轨（合并批处理用：拼接要求所有段流结构一致，
    且各文件音轨最后都从源文件单独合并）。
    """
    ff, _ = _node_ffmpeg()
    fps_s = f'{float(fps):.6f}'.rstrip('0').rstrip('.') if fps else '24'
    vf = f'{_even_scale_filter()},fps={fps_s},format=yuv420p'
    base = [ff, '-y', '-loglevel', 'error', '-i', _lp(str(src)),
            '-map', '0:v:0',
            '-vf', vf,
            '-movflags', '+faststart']
    if no_audio:
        base.append('-an')
    else:
        base += ['-map', '0:a?', '-c:a', 'aac', '-b:a', '192k']
    log(f'  [归一化] {Path(src).name}: {vf}{" (无音轨)" if no_audio else ""}')
    encode_to(base, dst, qp, label='归一化')
    return Path(dst)


def mux_audio(video, audio_src, dst, log=print) -> str:
    """把 audio_src 的音轨合进 video（视频流 copy，不二次编码）。

    返回最终音频模式 'copy' / 'aac'。不加 -shortest：音轨偏短时保留完整视频。
    """
    ff, _ = _node_ffmpeg()
    base = [ff, '-y', '-loglevel', 'error',
            '-i', _lp(str(video)), '-i', _lp(str(audio_src)),
            '-map', '0:v:0', '-map', '1:a:0?',
            '-c:v', 'copy', '-movflags', '+faststart']
    last = None
    for mode, ac in (('copy', ['-c:a', 'copy']),
                     ('aac', ['-c:a', 'aac', '-b:a', '192k'])):
        try:
            run_ffmpeg(base + ac + [_lp(str(dst))], label='音轨合并')
            return mode
        except Exception as e:
            last = e
            log(f'  [音轨] {mode} 失败，尝试降级: {str(e)[-200:]}')
    raise last


def set_fps_copy(src, dst, fps):
    """容器帧率与源不一致时，用 -c copy -r 修正时间基（不重编码）。"""
    ff, _ = _node_ffmpeg()
    run_ffmpeg([ff, '-y', '-loglevel', 'error', '-i', _lp(str(src)),
                '-c', 'copy', '-r', f'{float(fps):.6f}'.rstrip('0').rstrip('.'),
                '-movflags', '+faststart', _lp(str(dst))], label='帧率修正')


def is_valid_video(path) -> bool:
    p = Path(path)
    try:
        if not p.is_file() or p.stat().st_size == 0:
            return False
        probe_video(p)
        return True
    except Exception:
        return False


def safe_replace(src, dst):
    """优先原子 replace；跨盘时退化为 copy+delete。自动建父目录。"""
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(_lp(str(src)), _lp(str(dst)))
    except OSError:
        import shutil
        shutil.move(str(src), str(dst))


def cleanup_files(paths):
    for p in paths or ():
        try:
            if p and os.path.isfile(_lp(str(p))):
                os.remove(_lp(str(p)))
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 命名 / 报告 / 进度
# ---------------------------------------------------------------------------

def _relative_to_safe(path: Path, root: Path):
    """path 相对 root 的目录；无法安全表示（跨盘 / .. / 非子路径）时返回 None。"""
    try:
        rel = path.resolve().relative_to(root.resolve())
    except Exception:
        return None
    if '..' in rel.parts:
        return None
    return rel


def mirror_target(src, src_root, out_root, suffix='') -> Path:
    """输出路径 = 输出根 / 源相对目录镜像 / {stem}{suffix}.mp4。

    .txt 清单里可能有跨盘、上级目录（..）或不在清单根下的文件：
    这类路径无法安全镜像，统一收进 _external/<父目录哈希>/，
    保证输出不会逃出 out_root，也避免不同目录的同名文件互相覆盖。
    """
    src = Path(src)
    rel = _relative_to_safe(src.parent, Path(src_root))
    if rel is None:
        key = str(src.parent.resolve()).lower().encode('utf-8', 'replace')
        rel = Path('_external') / hashlib.md5(key).hexdigest()[:8]
    stem = src.stem
    if suffix:
        stem = f'{stem}{suffix}'
    return Path(out_root) / rel / f'{stem}.mp4'


def write_report(out_root, payload) -> Path:
    out_root = Path(out_root)
    out_root.mkdir(parents=True, exist_ok=True)
    p = out_root / f'_batch_report_{datetime.now().strftime("%Y%m%d_%H%M%S")}.json'
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
    return p


# ---------------------------------------------------------------------------
# 合并短片批处理（把 N 次引擎启动压成 1 次）
# ---------------------------------------------------------------------------

def group_key(info, fps=None) -> tuple:
    """同组 = 同分辨率 + 同帧率（引擎一次调用的输入必须一致）。"""
    return (int(info.get('width') or 0),
            int(info.get('height') or 0),
            round(float(fps or info.get('fps') or 0), 2))


def group_items(items, max_size=10) -> list:
    """按 (宽,高,帧率) 分组，组内保持原顺序，每组不超过 max_size。"""
    max_size = max(1, int(max_size or 1))
    buckets, order = {}, []
    for it in items:
        info = it.get('info') or {}
        k = group_key(info, it.get('fps_in') or info.get('fps'))
        if k not in buckets:
            buckets[k] = []
            order.append(k)
        buckets[k].append(it)
    groups = []
    for k in order:
        lst = buckets[k]
        for i in range(0, len(lst), max_size):
            groups.append(lst[i:i + max_size])
    return groups


def _concat_escape(p) -> str:
    return "'" + str(p).replace("'", "'\\''") + "'"


def concat_videos(entries, out_path, fps, width, height, qp=14,
                  gap_frames=2, log=print):
    """把同规格视频拼成一个文件。

    entries: [(path, frames), ...]（必须已归一化成同样的编码参数）
    gap_frames: 每段之间插入的间隙帧数，给时序模型留出边界；切分时丢弃。
    返回 (ranges, total)：每个源的 (start, end) 帧区间（不含间隙）与总帧数。
    """
    ff, _ = _node_ffmpeg()
    fps_s = f'{float(fps):.6f}'.rstrip('0').rstrip('.')
    gap = None
    if gap_frames > 0 and len(entries) > 1:
        gap = temp_file('gap', '.mp4')
        encode_to([ff, '-y', '-loglevel', 'error',
                   '-f', 'lavfi', '-i', f'color=c=black:s={width}x{height}:r={fps_s}',
                   '-frames:v', str(int(gap_frames))], gap, qp, label='间隙帧')
        # 间隙帧必须与正片参数完全一致，否则 -c copy 拼不起来
        gp = probe_video(gap)
        actual = int(gp.get('frames') or 0)
        if actual != gap_frames:
            log(f'  [合并] 间隙帧数量异常 {actual}（期望 {gap_frames}），按实际帧数继续')
            if actual > 0:
                # ranges 与插入位置都按 gap_frames 计算，必须同步成真实值
                gap_frames = actual
            else:
                gap_frames = 0
                cleanup_files([gap])
                gap = None

    lst = temp_file('concat', '.txt')
    lines = []
    for i, (p, _n) in enumerate(entries):
        lines.append(f'file {_concat_escape(p)}')
        if gap is not None and i != len(entries) - 1:
            lines.append(f'file {_concat_escape(gap)}')
    lst.write_text('\n'.join(lines) + '\n', encoding='utf-8')

    try:
        try:
            run_ffmpeg([ff, '-y', '-loglevel', 'error', '-f', 'concat', '-safe', '0',
                        '-i', _lp(str(lst)), '-c', 'copy', '-movflags', '+faststart',
                        _lp(str(out_path))], label='拼接')
        except Exception as e:
            log(f'  [合并] copy 拼接失败，回退重编码：{str(e)[-200:]}')
            encode_to([ff, '-y', '-loglevel', 'error', '-f', 'concat', '-safe', '0',
                       '-i', _lp(str(lst)), '-movflags', '+faststart'],
                      out_path, qp, label='拼接(重编码)')
        ranges, cur = [], 0
        for i, (_p, n) in enumerate(entries):
            n = int(n)
            ranges.append((cur, cur + n))
            cur += n
            if gap is not None and i != len(entries) - 1:
                cur += int(gap_frames)
        return ranges, cur
    finally:
        cleanup_files([gap, lst])


def extract_frames(src, dst, start_frame, end_frame, fps, qp=14):
    """按帧区间切出片段（重编码一次，保证帧精确）。

    显式 -an：拼接输入的音轨是整条的，不能跟着每一段走；
    每段的音轨由调用方从各自的源文件合并。
    """
    ff, _ = _node_ffmpeg()
    fps_s = f'{float(fps):.6f}'.rstrip('0').rstrip('.')
    base = [ff, '-y', '-loglevel', 'error', '-i', _lp(str(src)),
            '-vf', (f'trim=start_frame={int(start_frame)}:end_frame={int(end_frame)},'
                    'setpts=PTS-STARTPTS'),
            '-an',
            '-r', fps_s]
    encode_to(base, dst, qp, label='切分')
    return Path(dst)


def hms(seconds) -> str:
    seconds = int(max(0, round(seconds)))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f'{h}h{m:02d}m{s:02d}s'
    if m:
        return f'{m}m{s:02d}s'
    return f'{s}s'


def human_size(n) -> str:
    n = float(n or 0)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or unit == 'TB':
            return f'{n:.0f}{unit}' if unit == 'B' else f'{n:.1f}{unit}'
        n /= 1024
    return f'{n:.1f}TB'


def interrupted() -> bool:
    """ComfyUI 的取消按钮。非 ComfyUI 环境恒为 False。"""
    try:
        import comfy.model_management as mm
        return bool(mm.processing_interrupted())
    except Exception:
        return False


def now_iso() -> str:
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')
