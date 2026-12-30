import json
import os

from comfy_api.latest import io

from .media_processing import (
    build_frames,
    build_video_audio,
    concatenate_audio,
    create_video_objects,
    parse_media_state,
    resolve_media_path,
    rounded_frame_rate,
    TopazVideoFromList,
)


class TopazMediaLoader(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="TopazMediaLoader",
            display_name="Topaz 媒体加载器",
            category="Topaz Starlight",
            description="上传、截取、排序并拼接视频和音频素材。",
            inputs=[
                io.String.Input(
                    "media_state", default="", optional=True,
                    extra_dict={"hidden": True},
                ),
                io.Combo.Input(
                    "output_mode",
                    options=["视频 + 帧序列", "仅完整视频", "仅帧序列"],
                    default="视频 + 帧序列",
                    tooltip="仅完整视频用于 Save Video 等 VIDEO 消费节点，可避免长视频生成 IMAGE 帧张量。",
                ),
            ],
            outputs=[
                io.Video.Output(display_name="视频"),
                io.Image.Output(display_name="图像"),
                io.Audio.Output(display_name="音频"),
                io.Int.Output(display_name="帧率"),
            ],
        )

    @classmethod
    def execute(cls, media_state="", output_mode="视频 + 帧序列"):
        state = parse_media_state(media_state)
        video_entries = state["videos"]
        audio_entries = state["audios"]
        if not video_entries and not audio_entries:
            raise ValueError("请至少上传一段视频或音频")
        video = images = None
        fps = 0
        if video_entries:
            sources = create_video_objects(video_entries)
            if output_mode != "仅帧序列":
                complete_audio = build_video_audio(video_entries, sources)
                video = TopazVideoFromList(sources, complete_audio)
            if output_mode != "仅完整视频":
                images = build_frames(sources)
            fps = rounded_frame_rate(sources[0])
        audio = concatenate_audio(audio_entries)
        return io.NodeOutput(video, images, audio, fps)

    @classmethod
    def validate_inputs(cls, media_state=""):
        try:
            state = parse_media_state(media_state)
            for entry in state["videos"] + state["audios"]:
                resolve_media_path(entry["name"])
            return True
        except (ValueError, OSError) as error:
            return str(error)

    @classmethod
    def fingerprint_inputs(cls, media_state=""):
        state = parse_media_state(media_state)
        canonical = json.dumps(state, ensure_ascii=False, sort_keys=True)
        versions = []
        for entry in state["videos"] + state["audios"]:
            path = resolve_media_path(entry["name"])
            versions.append((entry["id"], os.stat(path).st_mtime_ns))
        return canonical, tuple(versions)
