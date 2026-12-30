import av

from .media_processing import probe_media


def register():
    try:
        from server import PromptServer
        from aiohttp import web
    except ImportError:
        return False
    instance = getattr(PromptServer, "instance", None)
    routes = getattr(instance, "routes", None) if instance is not None else None
    if routes is None:
        return False

    @routes.get("/topaz/media/info")
    async def media_info(request):
        try:
            return web.json_response(probe_media(request.query.get("name", "")))
        except (ValueError, OSError, av.FFmpegError) as error:
            return web.json_response({"error": str(error)}, status=400)
    return True
