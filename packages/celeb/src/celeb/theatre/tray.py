"""Windows 托盘的消息循环驻留在单独的线程，退出请求交回 asyncio。"""
import logging
import sys
import threading
import webbrowser
from contextlib import contextmanager

from PIL.Image import Image

_logger = logging.getLogger(__name__)


def _make_icon(url, request_stop, image: Image, name: str):
    if sys.platform != 'win32':
        raise OSError('此平台未安装托盘后端')
    import ctypes
    if not ctypes.windll.user32.FindWindowW('Shell_TrayWnd', None):
        raise OSError('当前桌面没有系统托盘')
    from pystray import Icon, Menu, MenuItem

    items = [MenuItem('退出', request_stop)]
    if url:
        items.insert(0, MenuItem('打开运行管理', lambda: webbrowser.open(url), default=True))
    return Icon(name, image, f'{name} · 运行中', Menu(*items))


@contextmanager
def tray_icon(enabled, url, request_stop, image: Image, name: str):
    if not enabled:
        yield
        return
    closed = threading.Event()

    def ready(icon):
        try:
            icon.visible = True
        except Exception as exc:
            _logger.warning('无法显示系统托盘，继续运行：%s', exc)
            icon.stop()
        if closed.is_set():
            icon.stop()

    def run():
        try:
            icon.run(setup=ready)
        except Exception as exc:
            _logger.warning('托盘不可用，继续运行：%s', exc)

    try:
        icon = _make_icon(url, request_stop, image, name)
        thread = threading.Thread(target=run, name=f'{name}-tray', daemon=True)
        thread.start()
    except Exception as exc:
        _logger.warning('托盘不可用，继续运行：%s', exc)
        yield
        return
    try:
        yield icon
    finally:
        closed.set()
        icon.stop()
        thread.join(timeout=2)
