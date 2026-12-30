# -*- coding: utf-8 -*-
"""批量节点：文件夹进、文件夹出，不经过 IMAGE 张量。

P1 = TopazBatchSuperRes（批量星光超分）
P2 = TopazBatchInterp（批量 Apollo/Aion/Chronos 插帧）

共用约定：
  - 幂等命名 + 跳过已存在 = 断点续跑
  - 仅预检 = 只列清单、算总帧数，不做任何编码
  - 逐文件 try/except，失败隔离，最后写 JSON 报告
  - 响应 ComfyUI 取消按钮（pipeline 的 should_stop 看门狗）
"""
import shutil
import time
import traceback
from pathlib import Path

from . import batch_core as bc
from . import _engine as eng_mod
from ._common import resolve_gpu, ProcessingCancelled
from .nodes import _gpu_options, STARLIGHT_MODEL_IDS, FI_MODEL_IDS
from .topaz_pipeline import run_starlight
from .topaz_fi_pipeline import run_topaz_fi

try:
    from comfy.utils import ProgressBar
except Exception:  # 脱离 ComfyUI 测试时
    ProgressBar = None


class TopazBatchSuperRes:
    """批量星光超分：把一个文件夹里的视频逐个超分，输出目录镜像源目录。"""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "源文件夹": ("STRING", {"default": "TopazBatch/in",
                    "tooltip": "绝对路径，或相对 ComfyUI/input 的路径；也可以填 .txt 清单（每行一个视频）"}),
                "包含子文件夹": ("BOOLEAN", {"default": True,
                    "tooltip": "递归扫描子目录；输出目录会镜像源相对结构，避免同名文件互相覆盖"}),
                "文件匹配": ("STRING", {"default": "*.mp4 *.mov *.mkv",
                    "tooltip": "空格/逗号分隔多个 glob，如 *.mp4 *.mov；只取视频扩展名"}),
                "输出目录": ("STRING", {"default": "TopazBatch/out",
                    "tooltip": "相对 ComfyUI/output 的子目录"}),
                "日期子文件夹": ("BOOLEAN", {"default": True,
                    "tooltip": "开启则输出到 output/{输出目录}/{日期}/"}),
                "跳过已存在": ("BOOLEAN", {"default": True,
                    "tooltip": "目标文件已存在且能正常读出视频则跳过。重跑 = 断点续跑"}),
                "模型": (eng_mod.sr_model_choices(),
                         {"default": "星光 2.6",
                          "tooltip": "星光2.6/Fast 3=1.8.0引擎(共用一份权重)；Astra系列需≥9帧；Fast需Intel核显"}),
                "显存上限": ("FLOAT", {"default": 96.0, "min": 4.0, "max": 96.0, "step": 0.1,
                    "tooltip": "神经服务器显存上限(GiB)。默认96=不设限（分享通用）"}),
                "放大倍数": ("FLOAT", {"default": 2.00, "min": 1.00, "max": 4.00, "step": 0.01,
                    "tooltip": "输出放大倍数，支持两位小数；内部对齐到偶数像素"}),
                "增强强度": ("FLOAT", {"default": 1.0, "min": 0.5, "max": 1.5, "step": 0.1,
                    "tooltip": "细节增强力度：0.7柔和 / 1.0默认 / 1.3最猛"}),
                "输入质量": ("INT", {"default": 14, "min": 0, "max": 40,
                    "tooltip": "归一化中间件的编码质量(NVENC constqp，越小越无损)"}),
                "GPU选择": (_gpu_options(), {"default": _gpu_options()[0],
                    "tooltip": "批量串行跑在一张卡上；Auto=ComfyUI 主卡"}),
                "出错即停": ("BOOLEAN", {"default": False,
                    "tooltip": "关=单个文件失败跳过继续（推荐挂机）；开=遇到第一个错误就停（会关闭合并模式）"}),
                "保留中间文件": ("BOOLEAN", {"default": False,
                    "tooltip": "保留归一化后的中间件到 输出/_intermediate/，方便排查；默认删"}),
                "仅预检": ("BOOLEAN", {"default": False,
                    "tooltip": "只扫描 + 探测 + 打印输出路径/总帧数，不做任何编码（先用它验证文件清单）"}),
                # 新增参数一律追加在末尾：widgets_values 按顺序序列化，
                # 插在中间会让已保存工作流的参数整体错位
                "合并短片处理": ("BOOLEAN", {"default": False,
                    "tooltip": "同分辨率/帧率的文件自动拼成一条再送引擎，把每条约 23 秒的模型加载压成每组合一次；组失败自动回退逐文件。短片多时收益最大"}),
                "合并组大小": ("INT", {"default": 10, "min": 1, "max": 50,
                    "tooltip": "每组最多几个文件。越大越省启动时间，单组失败牵连范围也越大"}),
            },
            "hidden": {"unique_id": "UNIQUE_ID"},
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("输出文件夹",)
    FUNCTION = "run"
    OUTPUT_NODE = True
    CATEGORY = "Topaz"

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        # 批量节点读写磁盘、支持断点续跑，参数不变也必须真实执行：
        # ComfyUI 对没有 IS_CHANGED 的节点会直接判为未变更、复用上次结果缓存，
        # 导致“修好坏文件后再运行”根本不执行、仅预检也被缓存。
        # 返回 NaN（NaN != NaN）让每次队列都视为已变更。
        return float("NaN")

    # ------------------------------------------------------------------
    def run(self, 源文件夹, 包含子文件夹, 文件匹配, 输出目录, 日期子文件夹, 跳过已存在,
            模型, 显存上限, 放大倍数, 增强强度, 输入质量, GPU选择,
            合并短片处理=False, 合并组大小=10,
            出错即停=False, 保留中间文件=False, 仅预检=False, unique_id=None):

        src = bc.resolve_input_path(源文件夹)
        if not src.exists():
            raise FileNotFoundError(f'源路径不存在: {src}')

        files = bc.scan_videos(源文件夹, 文件匹配, 包含子文件夹, exclude_outputs=True)
        if not files:
            msg = f'[批量超分] 未找到视频：{src}（匹配 {文件匹配}）'
            print(msg)
            return {"ui": {"text": [msg]}, "result": ("",)}

        src_root = src if src.is_dir() else src.parent
        out_root = bc.output_root(输出目录, 日期子文件夹)
        model_id = STARLIGHT_MODEL_IDS.get(模型, 'slp-26')
        gpu_cuda, _ = resolve_gpu(GPU选择)
        device = None if str(GPU选择).startswith('Auto') else gpu_cuda
        suffix = f'_x{float(放大倍数):g}'

        # ---- 预检：探测 + 规划输出路径 ----
        plan, total_frames = [], 0
        for f in files:
            item = {'src': f, 'status': 'pending'}
            try:
                info = bc.probe_video(f)
                item['info'] = info
                item['reasons'] = bc.normalize_reason(info)
                item['target'] = bc.mirror_target(f, src_root, out_root, suffix)
                if 跳过已存在 and bc.is_valid_video(item['target']):
                    item['status'] = 'skipped'
                total_frames += max(info['frames'], 1)
            except Exception as e:
                item['status'] = 'failed'
                item['error'] = f'探测失败: {e}'
            plan.append(item)

        print(f'\n[批量超分] 源: {src}')
        print(f'[批量超分] 输出: {out_root}')
        print(f'[批量超分] 模型 {模型}({model_id}) x{放大倍数:g}  共 {len(plan)} 个文件，'
              f'约 {total_frames} 帧')
        for i, it in enumerate(plan, 1):
            if it.get('info'):
                inf = it['info']
                tags = []
                if it['status'] == 'skipped':
                    tags.append('跳过(已存在)')
                if it['reasons']:
                    tags.append('归一化[' + '/'.join(it['reasons']) + ']')
                if inf['has_audio']:
                    tags.append('有声')
                print(f"  {i:>3}. {it['src'].name}  {inf['width']}x{inf['height']} "
                      f"{inf['fps']:.3f}fps {inf['duration']:.2f}s {inf['frames']}帧  "
                      + ' '.join(tags))
                print(f"       -> {it['target']}")
            else:
                print(f"  {i:>3}. {it['src'].name}  [{it['status']}] {it.get('error', '')}")

        n_skip = sum(1 for x in plan if x['status'] == 'skipped')
        n_bad = sum(1 for x in plan if x['status'] == 'failed')
        preview_groups = []
        if 合并短片处理 and not 出错即停:
            pending_preview = [x for x in plan if x['status'] == 'pending']
            if len(pending_preview) > 1:
                preview_groups = bc.group_items(pending_preview, 合并组大小)
                print(f'[合并] 将分 {len(preview_groups)} 组（每组≤{合并组大小} 个）：')
                for gi, g in enumerate(preview_groups, 1):
                    k = bc.group_key(g[0]['info'], g[0]['info']['fps'])
                    print(f'  组{gi}: {len(g)} 个  {k[0]}x{k[1]}@{k[2]:g}fps')
        if 仅预检:
            summary = (f'预检：{len(plan)} 个文件，约 {total_frames} 帧\n'
                       f'待处理 {len(plan) - n_skip - n_bad} / 跳过 {n_skip} / 异常 {n_bad}\n'
                       + (f'合并模式：分 {len(preview_groups)} 组\n' if preview_groups else '')
                       + f'输出: {out_root}')
            print(summary)
            return {"ui": {"text": [summary]}, "result": (str(out_root),)}

        # ---- 正式处理 ----
        pbar = ProgressBar(total=max(total_frames, 1), node_id=unique_id) if ProgressBar else None
        t0 = time.time()
        ctx = {
            'pbar': pbar, 'done': 0, 'total': total_frames, 't0': t0,
            'out_root': out_root, '输入质量': 输入质量,
            '放大倍数': 放大倍数, '增强强度': 增强强度,
            '显存上限': 显存上限, 'model_id': model_id, 'device': device,
            '保留中间文件': 保留中间文件,
            'ok': 0, 'skip': 0, 'fail': 0, 'failures': [], 'cancelled': False,
        }

        pending = []
        for it in plan:
            if it['status'] == 'skipped':
                ctx['skip'] += 1
                ctx['done'] += max(it['info']['frames'], 1)
            elif it['status'] == 'failed':
                ctx['fail'] += 1
                ctx['failures'].append((it['src'], it.get('error', '')))
            else:
                pending.append(it)
        if pbar:
            pbar.update_absolute(min(ctx['done'], total_frames))

        use_groups = 合并短片处理 and len(pending) > 1 and not 出错即停
        if use_groups:
            groups = bc.group_items(pending, 合并组大小)
            print(f'[合并] {len(pending)} 个待处理文件分 {len(groups)} 组')
            for gi, g in enumerate(groups, 1):
                if bc.interrupted():
                    ctx['cancelled'] = True
                    break
                print(f'[合并] 第 {gi}/{len(groups)} 组：{len(g)} 个文件')
                try:
                    self._run_group(g, ctx)
                except ProcessingCancelled:
                    ctx['cancelled'] = True
                    for it in g:
                        it['status'] = 'cancelled'
                    break
                except Exception as e:
                    print(f'[合并] 组失败，回退逐文件：{str(e)[-400:]}')
                    for it in g:
                        if it['status'] == 'ok':
                            continue
                        if bc.interrupted():
                            ctx['cancelled'] = True
                            break
                        self._run_file(it, ctx, label='(回退)')
                if ctx['cancelled']:
                    break
        else:
            for idx, it in enumerate(pending, 1):
                if bc.interrupted():
                    ctx['cancelled'] = True
                    it['status'] = 'cancelled'
                    break
                self._run_file(it, ctx, label=f'({idx}/{len(pending)})')
                if 出错即停 and it['status'] == 'failed':
                    break

        ok_cnt, skip_cnt, fail_cnt = ctx['ok'], ctx['skip'], ctx['fail']
        failures, cancelled = ctx['failures'], ctx['cancelled']

        elapsed = time.time() - t0
        payload = {
            'node': 'TopazBatchSuperRes',
            'started': bc.now_iso(),
            'elapsed': round(elapsed, 2),
            'params': {'模型': 模型, 'model_id': model_id, '放大倍数': 放大倍数,
                       '增强强度': 增强强度, '显存上限': 显存上限,
                       '输入质量': 输入质量, 'GPU': GPU选择,
                       '合并短片处理': 合并短片处理, '合并组大小': 合并组大小,
                       '源文件夹': str(src), '输出目录': 输出目录},
            'totals': {'files': len(plan), 'ok': ok_cnt, 'skipped': skip_cnt,
                       'failed': fail_cnt, 'cancelled': cancelled},
            'items': [{k: (str(v) if isinstance(v, Path) else v)
                       for k, v in it.items() if k != 'info'} for it in plan],
        }
        try:
            report = bc.write_report(out_root, payload)
        except Exception as e:
            report = None
            print(f'[批量超分] 报告写入失败: {e}')

        head = '批量超分已取消' if cancelled else '批量超分完成'
        summary = (f'{head}：成功 {ok_cnt} / 跳过 {skip_cnt} / 失败 {fail_cnt}'
                   f'（共 {len(plan)} 个，用时 {bc.hms(elapsed)}）\n'
                   f'输出: {out_root}')
        if report:
            summary += f'\n报告: {report}'
        if failures:
            summary += '\n失败:\n' + '\n'.join(
                f'  - {Path(p).name}: {str(e)[:200]}' for p, e in failures[:10])
            if len(failures) > 10:
                summary += f'\n  ...（共 {len(failures)} 个）'
        print('\n' + summary)
        return {"ui": {"text": [summary]}, "result": (str(out_root),)}

    # ------------------------------------------------------------------
    def _run_file(self, it, ctx, label=''):
        """处理单个文件（逐文件模式 / 合并失败后的回退）。"""
        srcf, info, target = it['src'], it['info'], it['target']
        est = max(info['frames'], 1)
        pbar = ctx['pbar']
        t_file, temps = time.time(), []
        try:
            print(f"\n[批量超分] {label + ' ' if label else ''}{srcf.name}  "
                  f"{info['width']}x{info['height']} {info['fps']:.3f}fps {est}帧")

            in_path = srcf
            if it['reasons']:
                nrm = bc.temp_file('nrm', '.mp4')
                temps.append(nrm)
                bc.normalize_video(srcf, nrm, info['fps'] or 24, ctx['输入质量'], log=print)
                in_path = nrm
                info2 = bc.probe_video(nrm)
                info = {**info, **{k: info2[k] for k in
                                   ('frames', 'fps', 'width', 'height', 'has_audio')}}
                it['info'] = info
                est = max(info['frames'], 1)

            out_tmp = bc.temp_file('sr', '.mp4')
            temps.append(out_tmp)

            def _cb(pct, base=ctx['done'], est=est):
                if pbar:
                    pbar.update_absolute(min(ctx['total'], base + int(est * pct / 100)))

            run_starlight(str(in_path), str(out_tmp), ctx['放大倍数'], int(info['frames']),
                          info['width'], info['height'], ctx['增强强度'], ctx['model_id'],
                          max_gpu_mem=ctx['显存上限'], on_progress=_cb,
                          device=ctx['device'], should_stop=bc.interrupted)

            out_info = bc.probe_video(out_tmp)
            # 引擎若改了容器帧率，播放速度会不对；copy 修正（不重编码）
            if info['fps'] and abs(out_info['fps'] - info['fps']) > max(0.05, 0.005 * info['fps']):
                fixed = bc.temp_file('fps', '.mp4')
                temps.append(fixed)
                bc.set_fps_copy(out_tmp, fixed, info['fps'])
                out_tmp = fixed
                out_info = bc.probe_video(out_tmp)
                print(f"  [帧率] 输出 {out_info['fps']:.3f} -> 修正为 {info['fps']:.3f}")

            target.parent.mkdir(parents=True, exist_ok=True)
            part = target.with_name(f'{target.stem}.part{target.suffix}')
            if info['has_audio']:
                mode = bc.mux_audio(out_tmp, srcf, part, log=print)
                print(f'  [音轨] 已合并（{mode}）')
            else:
                bc.safe_replace(out_tmp, part)
            bc.safe_replace(part, target)

            if ctx['保留中间文件'] and in_path != srcf:
                keep_dir = Path(ctx['out_root']) / '_intermediate'
                keep_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(in_path, keep_dir / f'{srcf.stem}_norm.mp4')

            it.update(status='ok',
                      out_w=out_info['width'], out_h=out_info['height'],
                      out_fps=round(out_info['fps'], 3),
                      out_frames=out_info['frames'],
                      seconds=round(time.time() - t_file, 2))
            ctx['ok'] += 1
            print(f"  [完成] {bc.human_size(target.stat().st_size)}  "
                  f"{bc.hms(time.time() - t_file)}  -> {target}")

        except ProcessingCancelled:
            it['status'] = 'cancelled'
            ctx['cancelled'] = True
        except Exception as e:
            it['status'] = 'failed'
            it['error'] = str(e)
            ctx['fail'] += 1
            ctx['failures'].append((srcf, str(e)))
            print(f'  [失败] {srcf.name}: {str(e)[-600:]}')
            traceback.print_exc()
        finally:
            bc.cleanup_files(temps)

        if it['status'] != 'cancelled':
            ctx['done'] += est
            if pbar:
                pbar.update_absolute(min(ctx['total'], ctx['done']))
            elapsed = time.time() - ctx['t0']
            rate = ctx['done'] / elapsed if elapsed > 0 else 0
            if rate > 0 and ctx['done'] < ctx['total']:
                print(f"  [进度] {ctx['done']}/{ctx['total']} 帧，{rate:.1f} 帧/s，"
                      f"剩余约 {bc.hms((ctx['total'] - ctx['done']) / rate)}")

    # ------------------------------------------------------------------
    def _run_group(self, group, ctx):
        """把同规格的一组文件拼成一条，只启动一次引擎，再按帧区间切回。"""
        pbar = ctx['pbar']
        first = group[0]['info']
        w, h = int(first['width']), int(first['height'])
        fps = float(first['fps'] or 24)
        temps = []
        t_grp = time.time()
        print(f"[合并] 组规格 {w}x{h}@{fps:.3f}fps，逐条归一化 ...")
        try:
            entries = []
            for k, it in enumerate(group, 1):
                nrm = bc.temp_file('gnrm', '.mp4')
                temps.append(nrm)
                bc.normalize_video(it['src'], nrm, fps, ctx['输入质量'], log=print,
                                   no_audio=True)
                inf = bc.probe_video(nrm)
                if inf['frames'] <= 0:
                    raise RuntimeError(f'{it["src"].name} 归一化后帧数为 0')
                it['info'] = {**it['info'], **{k2: inf[k2] for k2 in
                                               ('frames', 'fps', 'width', 'height')}}
                # 注意：不要用归一化产物的 has_audio 覆盖源文件的判断——
                # 合并模式中间件是 -an 的，音轨信息只能来自源文件
                entries.append((nrm, inf['frames']))
                print(f"  [{k}/{len(group)}] {it['src'].name} -> {inf['frames']} 帧")

            cat_in = bc.temp_file('gcat', '.mp4')
            temps.append(cat_in)
            ranges, total = bc.concat_videos(entries, cat_in, fps, w, h,
                                             qp=ctx['输入质量'], log=print)
            print(f'[合并] 拼接完成：{total} 帧（含间隙），开始超分 ...')

            out_tmp = bc.temp_file('gsr', '.mp4')
            temps.append(out_tmp)
            base_done = ctx['done']

            def _cb(pct, base=base_done, est=total):
                if pbar:
                    pbar.update_absolute(min(ctx['total'], base + int(est * pct / 100)))

            run_starlight(str(cat_in), str(out_tmp), ctx['放大倍数'], total, w, h,
                          ctx['增强强度'], ctx['model_id'], max_gpu_mem=ctx['显存上限'],
                          on_progress=_cb, device=ctx['device'], should_stop=bc.interrupted)

            out_frames = bc.probe_video(out_tmp)['frames']
            if out_frames < total - 2:
                raise RuntimeError(f'引擎输出帧数不足: {out_frames}/{total}')

            for it, (a, b) in zip(group, ranges):
                seg = bc.temp_file('gseg', '.mp4')
                temps.append(seg)
                # 与单文件路径保持一致：最终切分段也按用户的「输入质量」重编码
                bc.extract_frames(out_tmp, seg, a, b, fps, qp=ctx['输入质量'])
                target = it['target']
                target.parent.mkdir(parents=True, exist_ok=True)
                part = target.with_name(f'{target.stem}.part{target.suffix}')
                if it['info']['has_audio']:
                    bc.mux_audio(seg, it['src'], part, log=print)
                else:
                    bc.safe_replace(seg, part)
                bc.safe_replace(part, target)
                oi = bc.probe_video(target)
                it.update(status='ok',
                          out_w=oi['width'], out_h=oi['height'],
                          out_fps=round(oi['fps'], 3),
                          out_frames=oi['frames'],
                          seconds=None)
                ctx['ok'] += 1
                ctx['done'] += max(it['info']['frames'], 1)
                if pbar:
                    pbar.update_absolute(min(ctx['total'], ctx['done']))
                print(f"  [完成] {it['src'].name}  {oi['frames']}帧  -> {target}")
            print(f'[合并] 本组用时 {bc.hms(time.time() - t_grp)}')
        finally:
            bc.cleanup_files(temps)


class TopazBatchInterp:
    """批量插帧：逐个文件跑 tvai_fi（文件进文件出，不重编码中间视频）。

    与超分节点串联时，把「输出文件夹」接到本节点的「输入文件夹」即可；
    命名会自动叠加：clip → clip_x2 → clip_x2_48fps。
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "输入文件夹": ("STRING", {"default": "TopazBatch/out",
                    "tooltip": "绝对路径，或相对 ComfyUI/input 的路径；也可以填 .txt 清单；可接上游批量节点的输出文件夹"}),
                "包含子文件夹": ("BOOLEAN", {"default": True}),
                "文件匹配": ("STRING", {"default": "*.mp4 *.mov *.mkv"}),
                "输出目录": ("STRING", {"default": "TopazBatch/fi"}),
                "日期子文件夹": ("BOOLEAN", {"default": True}),
                "跳过已存在": ("BOOLEAN", {"default": True,
                    "tooltip": "目标文件已存在且能读出视频则跳过 = 断点续跑"}),
                "模型": (["Apollo (推荐)", "Aion 补帧", "Chronos"],
                         {"default": "Apollo (推荐)",
                          "tooltip": "Apollo=官方插帧主力；Aion=光流补帧(去重复帧)；Chronos=老版备选"}),
                "帧率跟随源": ("BOOLEAN", {"default": True,
                    "tooltip": "开=每个文件用自己的源帧率（批量推荐）；关=统一用下面的输入帧率"}),
                "输入帧率": ("INT", {"default": 24, "min": 1, "max": 120,
                    "tooltip": "仅在「帧率跟随源」关闭时生效"}),
                "输出帧率": ("INT", {"default": 60, "min": 2, "max": 240,
                    "tooltip": "目标帧率，必须大于源帧率（或把慢动作倍数设为>1）"}),
                "慢动作倍数": ("FLOAT", {"default": 1.0, "min": 1.0, "max": 8.0, "step": 0.1,
                    "tooltip": "1.0=不慢放；2.0=时长翻倍。慢放时音轨对不上，会自动丢弃"}),
                "并行实例": ("INT", {"default": 2, "min": 0, "max": 3,
                    "tooltip": "同卡多实例并行；实测 2 比 1 快约 31%（16G 卡够）"}),
                "显存占用": ("FLOAT", {"default": 0.85, "min": 0.1, "max": 1.0, "step": 0.05,
                    "tooltip": "插帧模型显存占用比例；与超分串行跑，0.85 留余量"}),
                "重复帧检测": ("BOOLEAN", {"default": True}),
                "重复帧敏感性": ("INT", {"default": 5, "min": 1, "max": 100,
                    "tooltip": "1-100，越大检出越多重复帧。内部 rdt=0.2×s/100"}),
                "场景检测": ("BOOLEAN", {"default": False,
                    "tooltip": "硬切镜头多时建议开，避免切点误判"}),
                "保留音轨": ("BOOLEAN", {"default": True,
                    "tooltip": "从输入文件原样复制音轨（copy 失败退 aac）。慢动作倍数>1 时强制丢弃"}),
                "GPU选择": (_gpu_options(), {"default": _gpu_options()[0],
                    "tooltip": "插帧用驱动枚举，内部已自动换算；Auto=主卡"}),
                "出错即停": ("BOOLEAN", {"default": False}),
                "仅预检": ("BOOLEAN", {"default": False,
                    "tooltip": "只扫描 + 探测 + 打印输出路径/预计输出帧数，不做编码"}),
            },
            "hidden": {"unique_id": "UNIQUE_ID"},
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("输出文件夹",)
    FUNCTION = "run"
    OUTPUT_NODE = True
    CATEGORY = "Topaz"

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        # 批量节点读写磁盘、支持断点续跑，参数不变也必须真实执行：
        # ComfyUI 对没有 IS_CHANGED 的节点会直接判为未变更、复用上次结果缓存，
        # 导致“修好坏文件后再运行”根本不执行、仅预检也被缓存。
        # 返回 NaN（NaN != NaN）让每次队列都视为已变更。
        return float("NaN")

    # ------------------------------------------------------------------
    def run(self, 输入文件夹, 包含子文件夹, 文件匹配, 输出目录, 日期子文件夹, 跳过已存在,
            模型, 帧率跟随源, 输入帧率, 输出帧率, 慢动作倍数, 并行实例, 显存占用,
            重复帧检测, 重复帧敏感性, 场景检测, 保留音轨, GPU选择,
            出错即停=False, 仅预检=False, unique_id=None):

        src = bc.resolve_input_path(输入文件夹)
        if not src.exists():
            raise FileNotFoundError(f'输入路径不存在: {src}')

        files = bc.scan_videos(输入文件夹, 文件匹配, 包含子文件夹,
                               exclude=bc.is_fps_output)
        if not files:
            msg = f'[批量插帧] 未找到视频：{src}（匹配 {文件匹配}）'
            print(msg)
            return {"ui": {"text": [msg]}, "result": ("",)}

        src_root = src if src.is_dir() else src.parent
        out_root = bc.output_root(输出目录, 日期子文件夹)
        model_id = FI_MODEL_IDS.get(模型, 'apo-8')
        _, gpu_driver = resolve_gpu(GPU选择)
        # fps 放在末尾：_slow2x_60fps 能被 is_fps_output / _OUTPUT_SUFFIX_RE
        # 稳定识别，否则慢动作产物会被再次扫描处理，后缀无限叠加
        if 慢动作倍数 > 1.0:
            suffix = f'_slow{float(慢动作倍数):g}x_{int(输出帧率)}fps'
        else:
            suffix = f'_{int(输出帧率)}fps'

        # ---- 预检：探测 + 规划 ----
        plan, total_out = [], 0
        for f in files:
            item = {'src': f, 'status': 'pending'}
            try:
                info = bc.probe_video(f)
                fps_in = info['fps'] if 帧率跟随源 and info['fps'] > 0 else float(输入帧率)
                item['info'] = info
                item['fps_in'] = round(fps_in, 3)
                item['reasons'] = bc.normalize_reason(info)
                item['target'] = bc.mirror_target(f, src_root, out_root, suffix)
                est = int(round(info['frames'] / fps_in * 慢动作倍数 * 输出帧率)) if fps_in else 0
                item['est'] = max(est, 1)
                if 输出帧率 < fps_in:
                    raise ValueError(f'输出帧率 {输出帧率} < 源帧率 {fps_in:.3f}')
                if abs(输出帧率 - fps_in) < 1e-6 and 慢动作倍数 <= 1.0:
                    raise ValueError('输出帧率等于源帧率且慢动作=1，无意义')
                if 跳过已存在 and bc.is_valid_video(item['target']):
                    item['status'] = 'skipped'
                total_out += item['est']
            except Exception as e:
                item['status'] = 'failed'
                item['error'] = f'跳过：{e}'
            plan.append(item)

        print(f'\n[批量插帧] 输入: {src}')
        print(f'[批量插帧] 输出: {out_root}')
        print(f'[批量插帧] 模型 {模型}({model_id}) {输出帧率}fps 慢放{慢动作倍数:g}x  '
              f'共 {len(plan)} 个文件，预计输出约 {total_out} 帧')
        for i, it in enumerate(plan, 1):
            if it.get('info'):
                inf = it['info']
                tags = []
                if it['status'] == 'skipped':
                    tags.append('跳过(已存在)')
                if it['reasons']:
                    tags.append('归一化[' + '/'.join(it['reasons']) + ']')
                if inf['has_audio']:
                    tags.append('有声')
                print(f"  {i:>3}. {it['src'].name}  {inf['width']}x{inf['height']} "
                      f"{it['fps_in']:.3f}->{输出帧率}fps {inf['frames']}帧 -> ~{it['est']}帧  "
                      + ' '.join(tags))
                print(f"       -> {it['target']}")
            else:
                print(f"  {i:>3}. {it['src'].name}  [{it['status']}] {it.get('error', '')}")

        n_skip = sum(1 for x in plan if x['status'] == 'skipped')
        n_bad = sum(1 for x in plan if x['status'] == 'failed')
        if 仅预检:
            summary = (f'预检：{len(plan)} 个文件，预计输出约 {total_out} 帧\n'
                       f'待处理 {len(plan) - n_skip - n_bad} / 跳过 {n_skip} / 异常 {n_bad}\n'
                       f'输出: {out_root}')
            print(summary)
            return {"ui": {"text": [summary]}, "result": (str(out_root),)}

        # ---- 正式处理 ----
        pbar = ProgressBar(total=max(total_out, 1), node_id=unique_id) if ProgressBar else None
        done = 0
        t0 = time.time()
        ok_cnt = skip_cnt = fail_cnt = 0
        failures = []
        cancelled = False

        for idx, it in enumerate(plan, 1):
            if bc.interrupted():
                cancelled = True
                it['status'] = 'cancelled'
                break

            if it['status'] == 'skipped':
                skip_cnt += 1
                done += it['est']
                if pbar:
                    pbar.update_absolute(done)
                continue
            if it['status'] == 'failed':
                fail_cnt += 1
                failures.append((it['src'], it.get('error', '')))
                if 出错即停:
                    break
                continue

            srcf = it['src']
            info = it['info']
            target = it['target']
            est = it['est']
            t_file = time.time()
            temps = []
            try:
                print(f"\n[批量插帧] ({idx}/{len(plan)}) {srcf.name}  "
                      f"{info['width']}x{info['height']} {it['fps_in']:.3f}->{输出帧率}fps "
                      f"{info['frames']}帧")

                in_path = srcf
                fps_in = it['fps_in']
                if it['reasons']:
                    nrm = bc.temp_file('finrm', '.mp4')
                    temps.append(nrm)
                    bc.normalize_video(srcf, nrm, fps_in, 14, log=print)
                    in_path = nrm
                    info2 = bc.probe_video(nrm)
                    fps_in = info2['fps'] or fps_in
                    est = max(int(round(info2['frames'] / fps_in * 慢动作倍数 * 输出帧率)), 1)
                    info = {**info, **{k: info2[k] for k in
                                       ('frames', 'fps', 'width', 'height', 'has_audio')}}
                    it['fps_in'] = round(fps_in, 3)

                out_tmp = bc.temp_file('fi', '.mp4')
                temps.append(out_tmp)

                def _cb(pct, base=done, est=est):
                    if pbar:
                        pbar.update_absolute(min(base + est, base + int(est * pct / 100)))

                run_topaz_fi(str(in_path), str(out_tmp), fps_in, 输出帧率,
                             model=model_id, slowmo=慢动作倍数,
                             device=gpu_driver, vram=显存占用, instances=并行实例,
                             log=print, on_progress=_cb, frames_in=int(info['frames']),
                             remove_dup=重复帧检测,
                             sensitivity=0.2 * 重复帧敏感性 / 100,
                             scene_detect=场景检测, should_stop=bc.interrupted)

                out_info = bc.probe_video(out_tmp)
                if abs(out_info['fps'] - 输出帧率) > 0.05:
                    fixed = bc.temp_file('fps', '.mp4')
                    temps.append(fixed)
                    bc.set_fps_copy(out_tmp, fixed, 输出帧率)
                    out_tmp = fixed
                    out_info = bc.probe_video(out_tmp)
                    print(f"  [帧率] 输出 {out_info['fps']:.3f} -> 修正为 {输出帧率}")

                target.parent.mkdir(parents=True, exist_ok=True)
                part = target.with_name(f'{target.stem}.part{target.suffix}')
                keep_audio = (保留音轨 and info['has_audio'] and 慢动作倍数 <= 1.0)
                if keep_audio:
                    mode = bc.mux_audio(out_tmp, srcf, part, log=print)
                    print(f'  [音轨] 已合并（{mode}）')
                else:
                    if info['has_audio']:
                        why = '慢动作模式' if 慢动作倍数 > 1.0 else '按设置'
                        print(f'  [音轨] {why}，丢弃音轨')
                    bc.safe_replace(out_tmp, part)
                bc.safe_replace(part, target)

                it.update(status='ok',
                          out_w=out_info['width'], out_h=out_info['height'],
                          out_fps=round(out_info['fps'], 3),
                          out_frames=out_info['frames'],
                          out_audio=bool(keep_audio or out_info['has_audio']),
                          seconds=round(time.time() - t_file, 2))
                ok_cnt += 1
                print(f"  [完成] {bc.human_size(target.stat().st_size)}  "
                      f"{bc.hms(time.time() - t_file)}  {out_info['frames']}帧  -> {target}")

            except ProcessingCancelled:
                it['status'] = 'cancelled'
                cancelled = True
            except Exception as e:
                it['status'] = 'failed'
                it['error'] = str(e)
                fail_cnt += 1
                failures.append((srcf, str(e)))
                print(f'  [失败] {srcf.name}: {str(e)[-600:]}')
                traceback.print_exc()
            finally:
                bc.cleanup_files(temps)

            if cancelled:
                break

            done += est
            if pbar:
                pbar.update_absolute(done)
            elapsed = time.time() - t0
            rate = done / elapsed if elapsed > 0 else 0
            if rate > 0 and done < total_out:
                print(f'  [进度] {done}/{total_out} 帧，'
                      f'{rate:.1f} 帧/s，剩余约 {bc.hms((total_out - done) / rate)}')
            if 出错即停 and it['status'] == 'failed':
                break

        elapsed = time.time() - t0
        payload = {
            'node': 'TopazBatchInterp',
            'started': bc.now_iso(),
            'elapsed': round(elapsed, 2),
            'params': {'模型': 模型, 'model_id': model_id, '输出帧率': 输出帧率,
                       '慢动作倍数': 慢动作倍数, '并行实例': 并行实例,
                       '显存占用': 显存占用, '保留音轨': 保留音轨, 'GPU': GPU选择,
                       '输入文件夹': str(src), '输出目录': 输出目录},
            'totals': {'files': len(plan), 'ok': ok_cnt, 'skipped': skip_cnt,
                       'failed': fail_cnt, 'cancelled': cancelled},
            'items': [{k: (str(v) if isinstance(v, Path) else v)
                       for k, v in it.items() if k != 'info'} for it in plan],
        }
        try:
            report = bc.write_report(out_root, payload)
        except Exception as e:
            report = None
            print(f'[批量插帧] 报告写入失败: {e}')

        head = '批量插帧已取消' if cancelled else '批量插帧完成'
        summary = (f'{head}：成功 {ok_cnt} / 跳过 {skip_cnt} / 失败 {fail_cnt}'
                   f'（共 {len(plan)} 个，用时 {bc.hms(elapsed)}）\n'
                   f'输出: {out_root}')
        if report:
            summary += f'\n报告: {report}'
        if failures:
            summary += '\n失败:\n' + '\n'.join(
                f'  - {Path(p).name}: {str(e)[:200]}' for p, e in failures[:10])
            if len(failures) > 10:
                summary += f'\n  ...（共 {len(failures)} 个）'
        print('\n' + summary)
        return {"ui": {"text": [summary]}, "result": (str(out_root),)}


BATCH_NODE_CLASS_MAPPINGS = {
    "TopazBatchSuperRes": TopazBatchSuperRes,
    "TopazBatchInterp": TopazBatchInterp,
}
BATCH_NODE_DISPLAY_NAME_MAPPINGS = {
    "TopazBatchSuperRes": "Topaz 批量超分 (文件夹)",
    "TopazBatchInterp": "Topaz 批量插帧 (文件夹)",
}
