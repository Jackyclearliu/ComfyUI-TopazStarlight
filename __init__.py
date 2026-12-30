# -*- coding: utf-8 -*-
from . import nodes, nodes_batch, media_loader

NODE_CLASS_MAPPINGS = {**nodes.NODE_CLASS_MAPPINGS,
                       **nodes_batch.BATCH_NODE_CLASS_MAPPINGS,
                       "TopazMediaLoader": media_loader.TopazMediaLoader}
NODE_DISPLAY_NAME_MAPPINGS = {**nodes.NODE_DISPLAY_NAME_MAPPINGS,
                              **nodes_batch.BATCH_NODE_DISPLAY_NAME_MAPPINGS,
                              "TopazMediaLoader": "Topaz 媒体加载器"}

# 目录浏览与媒体信息路由。PromptServer 在加载自定义节点前已实例化；
# 非 ComfyUI 环境（单测）静默跳过。
try:
    from . import batch_routes, media_routes
    batch_routes.register()
    media_routes.register()
except Exception as _e:  # pragma: no cover
    print(f'[TopazStarlight] 辅助路由注册失败: {_e}')

WEB_DIRECTORY = "./web"

__all__ = ['NODE_CLASS_MAPPINGS', 'NODE_DISPLAY_NAME_MAPPINGS', 'WEB_DIRECTORY']
