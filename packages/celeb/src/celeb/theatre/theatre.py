"""一次运行共用一个 Theatre。业务模块只需请求宿主，无需导入命令入口。"""
import asyncio
import importlib
import logging
import secrets
import tomllib
from collections import deque
from contextlib import asynccontextmanager, nullcontext
from functools import partial
from html import escape
from importlib.resources import files
from pathlib import Path
from typing import Annotated, TypedDict

from PIL import Image, ImageDraw
from pydantic import (
    BaseModel, ConfigDict, Field, PrivateAttr, SkipValidation, TypeAdapter, ValidationInfo, WrapValidator,
    field_validator,
)
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route

from ..actor import ActorPools, BaseActor
from ..config import EnvSecret, merge_config, read_dotenv
from ..dialogue import Binding, Dialogue
from ..telemetry import init_sentry
from .auditorium import Act, Auditorium, sse_frame
from .tray import tray_icon

_logger = logging.getLogger(__name__)


def _register_root(item, handler, info: ValidationInfo) -> BaseActor:
    name, value = item
    if isinstance(value, dict):
        value = {'id': name, **value}
    actor = handler(value)
    pools = info.context[ActorPools]
    pools.register_tree(actor, f'actors[{name!r}]', root=True)
    return actor


# 分步校验时保留外层字段名，让错误路径从 hosting 或 actors 开始。
class _Host(TypedDict):
    hosting: Auditorium


class _Cast(TypedDict):
    actors: dict[str, Annotated[BaseActor, WrapValidator(_register_root)]]


_cast_auditorium = TypeAdapter(_Host)
_cast_actors = TypeAdapter(_Cast)


class RecentLogs(logging.Handler):
    def __init__(self, notify):
        super().__init__(logging.INFO)
        self.lines = deque(maxlen=150)
        self.loop = asyncio.get_running_loop()
        self.notify = notify
        self.version = 0
        self.pending = False
        self.setFormatter(logging.Formatter('%(asctime)s  %(levelname)s  %(name)s  %(message)s', '%H:%M:%S'))

    def emit(self, record):
        # 托盘等线程也会打日志，只在事件循环内修改视图。
        self.loop.call_soon_threadsafe(self.append, self.format(record)[:2000])

    def append(self, line):
        self.lines.appendleft(line)
        self.version += 1
        if not self.pending:
            self.pending = True
            self.loop.call_later(0.1, self.publish)

    def publish(self):
        self.pending = False
        self.notify()


class IconResource(BaseModel):
    """可导入的资源包和包内相对路径。"""
    model_config = ConfigDict(extra='forbid')
    package: str
    path: Path


class Theatre(BaseModel):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)
    imports: list[str] = Field(default_factory=list)
    name: str = Field(default='Theatre', min_length=1)
    sentry: dict | None = None
    management: bool = True
    tray: bool = True
    icon_resource: IconResource | None = None
    # 宿主和业务 actor 在 model_post_init 中共用同一份装配上下文。
    hosting: SkipValidation[Auditorium] = Field(default_factory=dict)
    actors: dict[str, SkipValidation[BaseActor]] = Field(min_length=1)
    dialogues: list[Dialogue] = Field(default_factory=list)
    _bindings: list[Binding] = PrivateAttr(default_factory=list)
    _stops: asyncio.Queue = PrivateAttr(default_factory=asyncio.Queue)
    _states: dict[str, str] = PrivateAttr(default_factory=dict)
    _icon_image: Image.Image
    _icon: object | None = None
    _closing: bool = False
    _token: str = PrivateAttr(default_factory=secrets.token_urlsafe)

    @field_validator('sentry')
    @classmethod
    def _check_sentry(cls, options):
        if options and options.get('dsn') is not None and not isinstance(options['dsn'], str):
            raise ValueError('sentry.dsn 应为项目 DSN 字符串，留空可禁用上报')
        return options

    @field_validator('imports')
    @classmethod
    def load_modules(cls, names):
        for name in names:
            try:
                importlib.import_module(name)
            except ImportError as exc:
                raise ValueError(f'无法导入 {name}，{exc}') from exc
        return names

    def model_post_init(self, context):
        pools = ActorPools(check_at_root=True)
        context = {**(context or {}), ActorPools: pools, 'theatre': self}
        hosting = self.hosting
        if isinstance(hosting, dict):
            hosting = {'title': self.name, 'bind_host': '127.0.0.1', **hosting}
        self.hosting = _cast_auditorium.validate_python({'hosting': hosting}, context=context)['hosting']
        pools.register_tree(self.hosting, 'hosting')

        # 字典值的验证器拿不到键，将名称和原值一起传给它。
        items = {name: (name, value) for name, value in self.actors.items()}
        self.actors = _cast_actors.validate_python({'actors': items}, context=context)['actors']
        if len(set(self.dialogues)) != len(self.dialogues):
            raise ValueError('重复的 Dialogue')
        self._bindings = [dialogue.resolve(pools.roots) for dialogue in self.dialogues]
        self._icon_image = self._load_icon()
        self.hosting.set_icon(self._icon_image)

    def _load_icon(self) -> Image.Image:
        resource = self.icon_resource
        if resource is None:
            return self.default_icon()
        if resource.path.anchor or '..' in resource.path.parts:
            raise ValueError('icon_resource.path 必须是包内相对路径')
        try:
            path = files(resource.package).joinpath(*resource.path.parts)
            with path.open('rb') as stream, Image.open(stream) as image:
                return image.convert('RGBA')
        except (ImportError, OSError) as exc:
            raise ValueError(f'无法加载图标 {resource.package}:{resource.path}，{exc}') from exc

    @staticmethod
    def default_icon() -> Image.Image:
        image = Image.new('RGBA', (64, 64))
        pen = ImageDraw.Draw(image)
        pen.rounded_rectangle((1, 1, 63, 63), radius=14, fill='#0f6ab4')
        pen.arc((14, 14, 50, 50), 40, 320, fill='white', width=8)
        return image

    def notify(self):
        if self.management:
            self.hosting.notify()

    @property
    def icon(self):
        """已启用的托盘实例。无桌面或图标尚未就绪时返回 None。"""
        return self._icon if self._icon is not None and self._icon.visible else None

    @property
    def url(self) -> str:
        return f'http://{self.hosting.bind_host}:{self.hosting._apparent_bind_port}/?act=management'

    def notify_desktop(self, message: str, title: str | None = None) -> bool:
        """尝试发送一条系统通知。返回值表示托盘后端是否接受请求。"""
        icon = self.icon
        if icon is None or not icon.HAS_NOTIFICATION:
            return False
        try:
            icon.notify(message, title or self.name)
        except Exception:
            _logger.warning('无法发送系统通知', exc_info=True)
            return False
        return True

    def _management(self, logs: RecentLogs) -> Act:
        templates = self.hosting.make_templates()
        panel = templates.get_template('management_panel.html.jinja')

        def snapshot():
            return dict(actors=self.snapshot(), closing=self._closing,
                        address=f'http://{self.hosting.bind_host}:{self.hosting._apparent_bind_port}',
                        pages=[act.title for act in self.hosting._act_routes])

        async def stream():
            previous = None
            version = -1
            while True:
                changed = self.hosting._changed
                current = snapshot()
                if current != previous:
                    yield sse_frame('panel', panel.render(current))
                    previous = current
                if version != logs.version:
                    version = logs.version
                    yield sse_frame('logs', escape('\n'.join(logs.lines)))
                if current['closing']:
                    yield sse_frame('close', '')
                    return
                try:
                    async with asyncio.timeout(15):
                        await changed.wait()
                except TimeoutError:
                    yield b': keep-alive\n\n'

        async def manage(request: Request, *, events=False):
            # 只接受本机宿主。写操作还要求页面持有本次运行专属的令牌。
            if request.headers.get('host') != f'{self.hosting.bind_host}:{self.hosting._apparent_bind_port}':
                return Response(status_code=403)
            headers = {'Cache-Control': 'no-store', 'X-Frame-Options': 'SAMEORIGIN'}
            if events:
                return StreamingResponse(stream(), media_type='text/event-stream', headers=headers)
            if request.method == 'POST':
                token = request.headers.get('x-celeb-token', '')
                if not token.isascii() or not secrets.compare_digest(token, self._token):
                    return Response(status_code=403)
                target = request.query_params.get('stop', '')
                if target == 'all':
                    self.request_stop()
                elif target.isascii() and target.isdigit() and len(target) < 10 and int(target) < len(self.snapshot()):
                    self.request_stop(int(target))
                else:
                    return Response(status_code=400)
                return Response(status_code=202)
            return templates.TemplateResponse(request, 'management.html.jinja',
                                              context=dict(title='运行管理', token=self._token, **snapshot()),
                                              headers=headers)

        return Act('/management', 'management', '运行管理', routes=[
            Route('/', manage, name='index', methods=['GET', 'POST']),
            Route('/events', partial(manage, events=True), name='events', methods=['GET']),
        ])

    @asynccontextmanager
    async def context(self):
        if self.management and self.hosting.bind_host not in ('127.0.0.1', 'localhost'):
            raise ValueError('运行管理页仅支持本机监听')
        root = logging.getLogger()
        act = None
        if self.management:
            logs = RecentLogs(self.notify)
            act = self._management(logs)
            self.hosting.install(act)
            root.addHandler(logs)
        try:
            async with (self.hosting.context() if act else nullcontext()) as hosting:
                if act:
                    _logger.info('运行管理 %s', self.url)
                loop = asyncio.get_running_loop()
                with tray_icon(self.tray, self.url if act else None,
                               lambda: loop.call_soon_threadsafe(self.request_stop),
                               self._icon_image, self.name) as icon:
                    self._icon = icon
                    try:
                        yield hosting
                    finally:
                        self._icon = None
                        # 先结束 SSE，再让 uvicorn 等待连接退出。
                        self._closing = True
                        self.notify()
        finally:
            if act:
                root.removeHandler(logs)
                logs.close()
                self.hosting.uninstall(act)

    @classmethod
    def load(cls, path: Path = Path('celeb.toml'), *, local: bool = True):
        with path.open('rb') as stream:
            config = tomllib.load(stream)
        override = path.with_suffix('.override.toml')
        if local and override.exists():
            with override.open('rb') as stream:
                config = merge_config(config, tomllib.load(stream))
        dotenv = read_dotenv(path.parent / '.env') if local else {}
        return cls.model_validate(config, context={'dotenv': dotenv})

    def snapshot(self) -> list[dict[str, str]]:
        return [dict(id=self.actors[name].id, cls=self.actors[name].cls, state=state)
                for name, state in self._states.items()]

    def request_stop(self, index: str | int | None = None):
        """按配置名或管理页的显示序号停止单个 actor，省略时停止全部。"""
        if isinstance(index, int):
            if not 0 <= index < len(self.actors):
                return
            index = tuple(self.actors)[index]
        self._stops.put_nowait(index)

    def _set_state(self, name: str, state: str):
        self._states[name] = state
        self.notify()

    async def _supervise(self, hosting):
        ready = asyncio.Event()
        stop_after_start = set()

        async def execute(name: str, actor: BaseActor):
            await actor.start()
            for binding in self._bindings:
                if binding.target == actor.id:
                    binding.ready.set()
            self._set_state(name, '运行中')
            _logger.info('%s 已启动', actor.id)
            if '启动中' not in self._states.values():
                ready.set()
                for target in stop_after_start:
                    self.request_stop(target)
            await actor.join()
            # 失败立即上报。正常完成先等其他根取得共享依赖，再释放本节点。
            await ready.wait()

        joins = {name: asyncio.create_task(execute(name, actor), name=actor.id)
                 for name, actor in self.actors.items()}
        host = asyncio.create_task(hosting.join()) if hosting else None
        request = asyncio.create_task(self._stops.get())
        try:
            while joins:
                pending = [*joins.values(), request]
                if host:
                    pending.append(host)
                done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if host in done:
                    host.result()
                    raise RuntimeError('Theatre 服务意外退出')
                for name, waiter in list(joins.items()):
                    if waiter in done:
                        waiter.result()
                        del joins[name]
                        await self._finish(name, '已完成')
                if request in done:
                    name = request.result()
                    if name is None:
                        return
                    if not ready.is_set():
                        stop_after_start.add(name)
                    elif name in joins:
                        waiter = joins.pop(name)
                        waiter.cancel()
                        await asyncio.gather(waiter, return_exceptions=True)
                        await self._finish(name, '已停止')
                    request = asyncio.create_task(self._stops.get())
        finally:
            tasks = [*joins.values(), request]
            if host:
                tasks.append(host)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _finish(self, name: str, state: str):
        actor = self.actors[name]
        self._set_state(name, '停止中')
        for binding in self._bindings:
            if actor.id in (binding.source, binding.target):
                binding.disconnect()
        await actor.stop_and_close()
        self._set_state(name, state)
        _logger.info('%s %s', actor.id, state)

    def _init_sentry(self):
        if not self.sentry or not self.sentry.get('dsn'):
            return
        import sentry_sdk

        if not sentry_sdk.is_initialized():
            init_sentry(self.sentry)

    async def run(self):
        self._init_sentry()
        self._states = dict.fromkeys(self.actors, '启动中')
        errors = []
        async with self.context() as hosting:
            try:
                for binding in self._bindings:
                    binding.connect()
                await self._supervise(hosting)
            except BaseException as exc:
                errors.append(exc)
            finally:
                for binding in self._bindings:
                    binding.disconnect()
                # 串行回收，防止一个根 close 正在被另一个根 stop 的共享节点。
                for name in reversed(self.actors):
                    if self._states[name] in ('启动中', '运行中'):
                        try:
                            await self._finish(name, '已停止')
                        except BaseException as exc:
                            errors.append(exc)
            if len(errors) == 1:
                raise errors[0]
            if errors:
                raise BaseExceptionGroup('运行或清理失败', errors)
