import json
import math
import os
import subprocess
from typing import Any

import av
import folder_paths
import torch
from comfy_api.latest import VideoFromComponents, VideoFromFile, VideoFromList
from comfy_api.latest._input_impl.video_types import conformed_frame_indices, conformed_waveform
from comfy_api.util import VideoCodec, VideoComponents, VideoContainer
from comfy_extras import nodes_audio

from ._common import _node_ffmpeg
from .topaz_save import _choose_encoder


def _finite_seconds(value, field):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{field} 必须是有限秒数")
    return float(value)


def parse_media_state(raw: str) -> dict[str, list[dict[str, Any]]]:
    data = json.loads(raw or "{}")
    if not isinstance(data, dict):
        raise ValueError("媒体状态必须是 JSON 对象")
    result = {}
    seen_ids = set()
    for collection, kind in (("videos", "video"), ("audios", "audio")):
        entries = data.get(collection, [])
        if not isinstance(entries, list):
            raise ValueError(f"{collection} 必须是列表")
        result[collection] = []
        for item in entries:
            if not isinstance(item, dict) or item.get("kind") != kind:
                raise ValueError(f"{collection} 包含无效素材")
            entry_id = item.get("id")
            name = item.get("name")
            if not isinstance(entry_id, str) or not entry_id or not isinstance(name, str) or not name:
                raise ValueError("素材 ID 和文件名不能为空")
            if entry_id in seen_ids:
                raise ValueError(f"素材 ID 重复: {entry_id}")
            seen_ids.add(entry_id)
            start = _finite_seconds(item.get("trimStart", 0), "trimStart")
            raw_end = item.get("trimEnd")
            end = None if raw_end is None else _finite_seconds(raw_end, "trimEnd")
            if start < 0 or (end is not None and end <= start):
                raise ValueError(f"无效截取区间: {start} - {end}")
            result[collection].append({
                "id": entry_id,
                "kind": kind,
                "name": name,
                "displayName": str(item.get("displayName") or os.path.basename(name)),
                "sourceId": item.get("sourceId") if isinstance(item.get("sourceId"), str) else None,
                "muted": bool(item.get("muted", False)),
                "trimStart": start,
                "trimEnd": end,
            })
    return result


def resolve_media_path(name: str) -> str:
    path = folder_paths.get_annotated_filepath(name)
    if not os.path.isfile(path):
        raise ValueError(f"媒体文件不存在: {name}")
    return path


def slice_audio(audio, start, end):
    sample_rate = int(audio["sample_rate"])
    first = round(start * sample_rate)
    last = audio["waveform"].shape[-1] if end is None else round(end * sample_rate)
    last = min(last, audio["waveform"].shape[-1])
    if first < 0 or last <= first:
        raise ValueError("音频截取区间超出有效采样范围")
    return {"waveform": audio["waveform"][..., first:last], "sample_rate": sample_rate}


def decode_trimmed_audio(entry, required=True):
    path = resolve_media_path(entry["name"])
    with av.open(path) as container:
        if not container.streams.audio:
            if required:
                raise ValueError(f"{entry['displayName']}: 没有音轨")
            return None
    try:
        waveform, sample_rate = nodes_audio.load(path)
    except (ValueError, av.FFmpegError) as error:
        raise ValueError(f"{entry['displayName']}: 音频解码失败: {error}") from error
    audio = {"waveform": waveform.unsqueeze(0), "sample_rate": sample_rate}
    return slice_audio(audio, entry["trimStart"], entry["trimEnd"])


def concatenate_audio(entries):
    if not entries:
        return None
    clips = [decode_trimmed_audio(entry, required=True) for entry in entries]
    sample_rate = int(clips[0]["sample_rate"])
    channels = clips[0]["waveform"].shape[1]
    waveform = torch.cat([
        conformed_waveform(clip, sample_rate, channels) for clip in clips
    ], dim=-1)
    return {"waveform": waveform, "sample_rate": sample_rate}


def _fit_audio_duration(waveform, sample_rate, duration):
    channels = waveform.shape[1]
    target = round(duration * sample_rate)
    current = waveform.shape[-1]
    if current < target:
        padding = torch.zeros((1, channels, target - current), dtype=waveform.dtype)
        waveform = torch.cat([waveform, padding], dim=-1)
    return waveform[..., :target]


def build_video_audio(entries, videos):
    clips = [
        None if entry.get("muted", False) else decode_trimmed_audio(entry, required=False)
        for entry in entries
    ]
    first = next((clip for clip in clips if clip is not None), None)
    if first is None:
        return None
    sample_rate = int(first["sample_rate"])
    channels = first["waveform"].shape[1]
    result = []
    for clip, video in zip(clips, videos):
        duration = video.get_duration()
        if clip is None:
            clip = {"waveform": torch.zeros((1, channels, 0)), "sample_rate": sample_rate}
        conformed = conformed_waveform(clip, sample_rate, channels)
        result.append(_fit_audio_duration(conformed, sample_rate, duration))
    return {"waveform": torch.cat(result, dim=-1), "sample_rate": sample_rate}


def create_video_objects(entries):
    videos = []
    for entry in entries:
        path = resolve_media_path(entry["name"])
        start = entry["trimStart"]
        raw = VideoFromFile(path)
        raw_duration = raw.get_duration()
        if start >= raw_duration:
            raise ValueError(f"{entry['displayName']}: 截取开始时间超出视频时长")
        end = raw_duration if entry["trimEnd"] is None else min(entry["trimEnd"], raw_duration)
        videos.append(VideoFromFile(path, start_time=start, duration=end - start))
    return videos


def probe_media(name):
    path = resolve_media_path(name)
    with av.open(path) as container:
        video = container.streams.video[0] if container.streams.video else None
        duration = float(container.duration / av.time_base) if container.duration else 0.0
        return {
            "duration": duration,
            "hasAudio": bool(container.streams.audio),
            "width": video.width if video else None,
            "height": video.height if video else None,
            "fps": float(video.average_rate) if video and video.average_rate else None,
        }


def build_frames(videos, target=None):
    components = [video.get_components() for video in videos]
    if target is None:
        target = (components[0].frame_rate, components[0].images.shape[1], components[0].images.shape[2])
    target_rate, target_height, target_width = target
    results = []
    for component in components:
        images = component.images
        if component.frame_rate != target_rate:
            indices = conformed_frame_indices(len(images), component.frame_rate, target_rate)
            images = images[indices]
        if images.shape[1] != target_height or images.shape[2] != target_width:
            channels_first = images.permute(0, 3, 1, 2)
            channels_first = torch.nn.functional.interpolate(
                channels_first,
                size=(target_height, target_width),
                mode="bilinear",
                align_corners=False,
            )
            images = channels_first.permute(0, 2, 3, 1).contiguous()
        results.append(images)
    return torch.cat(results, dim=0)


def rounded_frame_rate(video):
    return round(float(video.get_frame_rate()))


def _save_normalized_with_ffmpeg(videos, complete_audio, output_path, codec):
    ffmpeg, _ = _node_ffmpeg()
    args = [ffmpeg, '-v', 'info', '-y']
    filters = []
    has_audio = complete_audio is not None
    target_rate = float(videos[0].get_frame_rate())
    width, height = videos[0].get_dimensions()
    for index, video in enumerate(videos):
        start, duration = video.get_active_trim_window()
        args += ['-ss', str(start)]
        if duration:
            args += ['-t', str(duration)]
        args += ['-i', os.fspath(video.get_stream_source())]
        filters.append(f'[{index}:v]scale={width}:{height}:flags=bilinear,'
                       f'fps={target_rate},setsar=1,setpts=PTS-STARTPTS[v{index}]')
    labels = ''.join(f'[v{index}]' for index in range(len(videos)))
    filters.append(f'{labels}concat=n={len(videos)}:v=1:a=0[vout]')
    audio_data = None
    if has_audio:
        sample_rate = int(complete_audio['sample_rate'])
        waveform = complete_audio['waveform']
        channels = waveform.shape[1]
        args += ['-f', 'f32le', '-ar', str(sample_rate), '-ac', str(channels), '-i', 'pipe:0']
        audio_data = waveform[0].transpose(0, 1).contiguous().numpy().tobytes()
    args += ['-filter_complex', ';'.join(filters), '-map', '[vout]']
    _, encoder_args = _choose_encoder(ffmpeg, VideoCodec(codec) in (VideoCodec.AUTO, VideoCodec.H264))
    args += ['-r', str(target_rate)] + encoder_args
    if has_audio:
        args += ['-map', f'{len(videos)}:a', '-c:a', 'aac', '-b:a', '192k']
    args += [output_path]
    result = subprocess.run(args, input=audio_data, capture_output=True)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.decode(errors='replace')[-2000:] + '\n命令行:\n' + ' '.join(args))


class TopazVideoFromList(VideoFromList):
    def get_dimensions(self):
        return self.videos[0].get_dimensions()

    def get_components(self):
        return VideoComponents(
            images=build_frames(self.videos),
            frame_rate=self.get_frame_rate(),
            audio=self.complete_audio,
        )

    def save_to(self, path, format=VideoContainer.AUTO, codec=VideoCodec.AUTO, metadata=None,
                bit_depth=None, crf=None, color_space=None, preset=None, chroma_subsampling=None):
        dimensions = self.videos[0].get_dimensions()
        if any(video.get_dimensions() != dimensions for video in self.videos[1:]):
            if (isinstance(path, (str, os.PathLike))
                    and format in (VideoContainer.AUTO, VideoContainer.MP4)
                    and VideoCodec(codec) in (VideoCodec.AUTO, VideoCodec.H264)):
                _save_normalized_with_ffmpeg(self.videos, self.complete_audio, os.fspath(path), codec)
                return
            normalized = []
            for video in self.videos:
                components = VideoComponents(
                    images=build_frames([video], target=(self.get_frame_rate(), dimensions[1], dimensions[0])),
                    frame_rate=self.get_frame_rate(),
                )
                normalized.append(VideoFromList([VideoFromComponents(components)], codec=VideoCodec(codec)))
            VideoFromList(normalized, self.complete_audio, VideoCodec(codec)).save_to(
                path, format, codec, metadata, bit_depth, crf, color_space, preset, chroma_subsampling)
            return
        super().save_to(path, format, codec, metadata, bit_depth, crf, color_space, preset, chroma_subsampling)
