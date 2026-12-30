# -*- coding: utf-8 -*-
"""批量节点辅助路由：浏览器内目录选择（GET /topaz/ls）。

只列目录 + 每个目录里的视频数量，不返回文件内容。
路径规则与节点一致：相对路径按 ComfyUI/input 解析；路径不存在/是文件时
回退到其父目录或 input 目录，保证前端永远拿到一个可展示的目录。
"""
import os
from pathlib import Path

from . import batch_core as bc


def _scan_entry(dir_path):
    """返回 (视频数, 子目录数)。"""
    videos = subdirs = 0
    try:
        with os.scandir(dir_path) as it:
            for f in it:
                try:
                    if f.is_dir(follow_symlinks=False):
                        subdirs += 1
                    elif f.is_file() and os.path.splitext(f.name)[1].lower() in bc.VIDEO_EXTS:
                        videos += 1
                except OSError:
                    continue
    except OSError:
        pass
    return videos, subdirs


def list_dir(raw_path=''):
    """返回 {path, parent, dirs:[{name,path,videos}], videos, drives}。"""
    p = Path(str(raw_path)).expanduser() if str(raw_path or '').strip() else bc.input_dir()
    if not p.is_absolute():
        p = bc.input_dir() / p
    try:
        p = p.resolve()
    except Exception:
        pass
    if p.is_file():
        p = p.parent
    if not p.is_dir():
        p = bc.input_dir()

    dirs, videos = [], 0
    try:
        with os.scandir(p) as it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name.startswith('.'):
                            continue
                        v, s = _scan_entry(entry.path)
                        dirs.append({'name': entry.name,
                                     'path': entry.path,
                                     'videos': v,
                                     'subdirs': s})
                    elif entry.is_file():
                        if os.path.splitext(entry.name)[1].lower() in bc.VIDEO_EXTS:
                            videos += 1
                except OSError:
                    continue
    except OSError as e:
        return {'error': str(e), 'path': str(p), 'parent': None, 'dirs': [],
                'videos': 0, 'drives': []}

    dirs.sort(key=lambda d: d['name'].lower())

    drives = []
    if os.name == 'nt':
        for letter in 'CDEFGHIJKLMNOPQRSTUVWXYZAB':
            root = f'{letter}:\\'
            if os.path.isdir(root):
                drives.append(root)

    parent = None
    try:
        if p.parent != p:
            parent = str(p.parent)
    except Exception:
        parent = None

    return {'path': str(p), 'parent': parent, 'dirs': dirs,
            'videos': videos, 'drives': drives}


def register():
    """挂到 ComfyUI 的 aiohttp 路由上；非 ComfyUI 环境静默跳过。"""
    try:
        from server import PromptServer
        from aiohttp import web
    except Exception:
        return False
    instance = getattr(PromptServer, 'instance', None)
    routes = getattr(instance, 'routes', None) if instance is not None else None
    if routes is None:
        return False

    @routes.get('/topaz/ls')
    async def topaz_ls(request):
        try:
            data = list_dir(request.query.get('path', ''))
        except Exception as e:
            return web.json_response({'error': str(e)}, status=500)
        return web.json_response(data)

    return True
