"""celeb 与 Windows 无控制台入口 celebw。"""
import argparse
import asyncio
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from platformdirs import user_log_path

from .theatre import Theatre


def _main(gui: bool) -> int:
    if gui:
        path = user_log_path('celeb', appauthor=False, ensure_exists=True) / 'celebw.log'
        output = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=2, encoding='utf-8')
    else:
        output = logging.StreamHandler()
    # HTTPX logs full request URLs, including private query parameters, at INFO.
    logging.getLogger('httpx').setLevel(logging.WARNING)
    logging.basicConfig(level=logging.INFO, handlers=[output],
                        format='%(asctime)s %(levelname)s %(name)s %(message)s')
    parser = argparse.ArgumentParser(prog='celebw' if gui else 'celeb', description='从受信任的 TOML 启动 actor',
                                     exit_on_error=False)
    source = parser.add_mutually_exclusive_group()
    source.add_argument('-c', '--config', type=Path, help='运行配置文件，默认为 celeb.toml')
    source.add_argument('path', nargs='?', type=Path, help='配置文件路径')
    try:
        args = parser.parse_args()
    except argparse.ArgumentError as exc:
        logging.error('%s，%s', exc, parser.format_usage().strip())
        return 2
    path = args.config or args.path or Path('celeb.toml')
    try:
        asyncio.run(Theatre.load(path).run())
    except KeyboardInterrupt:
        return 130
    except Exception:
        logging.exception('运行失败：%s', path)
        return 1
    return 0


def main():
    return _main(False)


def windowed():
    return _main(True)
