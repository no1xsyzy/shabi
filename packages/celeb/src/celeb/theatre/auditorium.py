"""让多个 Act 共用一个 Web 端口的宿主。

Auditorium 持有 HTTP 服务，Act 只把自己的路由挂上来。持有关系被反转：Act 不是宿主的字段，
而是在运行期由 ``install()`` 放进路由表的一项。宿主提供外壳与通用静态资源。
"""
import asyncio
from copy import deepcopy
from functools import cached_property
from io import BytesIO
from typing import Annotated, Literal

import jinja2
import uvicorn
from PIL.Image import Image
from pydantic import PrivateAttr
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Mount, Route, Router
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from celeb.actor import BaseActor, pooled, task


def sse_frame(event: str, html: str) -> bytes:
    """模板可以跨行，SSE 每一行都要带 data 前缀。"""
    data = html.replace('\r\n', '\n').replace('\r', '\n').replace('\n', '\ndata: ')
    return f'event: {event}\ndata: {data}\n\n'.encode()


class Act(Mount):
    """一个可安装的页面及其路由，附带给导航使用的人类可读标题。

    ``name`` 同时是导航键与 URL 路由名的一部分，须在同一个 Auditorium 内唯一。``title``
    只用于显示。传入 ``static`` 时，它会被挂到本 Act 的 ``/static``，完整地址随 Act
    的挂载点变化，并由 Act 一起安装、卸载。此时路由名 ``static`` 和 ``/static`` 子树保留。
    """
    name: str

    def __init__(self, path, name, title: str, app=None, routes=None,
                 *, middleware=None, max_body_size=None,
                 static: StaticFiles | None = None) -> None:
        if static is not None:
            if app is not None:
                raise ValueError('Act 不能同时挂 ASGI app 和使用 static')
            route_list = list(routes or ())
            for route in route_list:
                if getattr(route, 'name', None) == 'static':
                    raise ValueError("Act 内的路由名 'static' 保留给静态资源")
                route_path = getattr(route, 'path', '')
                if route_path == '/static' or route_path.startswith('/static/'):
                    raise ValueError(f"Act 内的路由 {route_path!r} 与静态资源路径 '/static' 冲突")
            routes = [Mount('/static', name='static', app=static), *route_list]
        super().__init__(path, app, routes, name, middleware=middleware, max_body_size=max_body_size)
        self.title = title


class _Auditorium(BaseActor):
    """共享端口的 Auditorium 实现。"""
    cls: Literal['celeb_theatre'] = 'celeb_theatre'

    bind_host: str = 'localhost'
    bind_port: int = 0
    title: str = 'Drama'
    _act_routes: list[Act] = PrivateAttr(default_factory=list)
    _changed: asyncio.Event = PrivateAttr(default_factory=asyncio.Event)
    _favicon_png: bytes | None = None

    def set_icon(self, image: Image) -> None:
        """只在设置图标时编码一次，网页统一使用 PNG。"""
        buffer = BytesIO()
        image.save(buffer, format='PNG')
        self._favicon_png = buffer.getvalue()

    async def _favicon(self, request: Request):
        if self._favicon_png is None:
            # 独立运行的 Auditorium 没有 Theatre 为它装配图标。
            from .theatre import Theatre
            self.set_icon(Theatre.default_icon())
        return Response(self._favicon_png, media_type='image/png')

    def notify(self):
        """唤醒等待本次变更的所有连接，慢连接可直接获取最新视图。"""
        self._changed.set()
        self._changed = asyncio.Event()

    def make_templates(self, loader: jinja2.BaseLoader | None = None) -> Jinja2Templates:
        """每次为调用方创建独立的模板环境。宿主模板优先，Act 可继承但不能覆盖骨架。"""
        loaders: list[jinja2.BaseLoader] = [jinja2.PackageLoader(__package__, 'templates')]
        if loader is not None:
            loaders.append(loader)

        env = jinja2.Environment(
            loader=jinja2.ChoiceLoader(loaders),
            autoescape=jinja2.select_autoescape(('jinja', 'html', 'xml')),
            trim_blocks=True,
            lstrip_blocks=True,
            undefined=jinja2.StrictUndefined,
        )
        # Jinja 新建环境时只浅拷贝默认策略，json.dumps_kwargs 等嵌套字典仍会共享。
        env.policies = deepcopy(env.policies)
        return Jinja2Templates(env=env)

    @cached_property
    def _templates(self) -> Jinja2Templates:
        return self.make_templates()

    async def _page_shell(self, request: Request):
        active = request.query_params.get('act')
        if not any(act.name == active for act in self._act_routes):
            active = self._act_routes[0].name if self._act_routes else None
        return self._templates.TemplateResponse(
            request, 'shell.html.jinja',
            context={
                'title': self.title,
                'pages': [{'name': act.name,
                           'title': act.title,
                           'url': request.url_for(f"act:{act.name}:index")}
                          for act in self._act_routes],
                'active': active,
                'keep_alive': True,
            },
        )

    @property
    def _apparent_bind_port(self) -> int:
        servers = getattr(self._server, 'servers', [])
        if servers and servers[0].sockets:
            return servers[0].sockets[0].getsockname()[1]
        return self.bind_port

    @cached_property
    def _base_routes(self):
        return [
            Route('/', name='shell', endpoint=self._page_shell, methods=['GET']),
            Route('/favicon.png', name='favicon', endpoint=self._favicon, methods=['GET']),
            Mount('/static', name='root_static', app=StaticFiles(
                packages=[('celeb.theatre', 'static')])),
        ]

    @cached_property
    def _app(self):
        return Starlette(routes=[*self._base_routes, Mount('/act', name='act', routes=self._act_routes[:])])

    def dispatch(self, scope, receive, send):
        return self._app(scope, receive, send)

    @cached_property
    def _server(self) -> uvicorn.Server:
        config = uvicorn.Config(
            self.dispatch,
            interface='asgi3',
            host=self.bind_host,
            port=self.bind_port,
            lifespan='off',
            log_config=None,
            access_log=False,
            timeout_graceful_shutdown=3,
        )
        if not config.loaded:
            config.load()
        server = uvicorn.Server(config)
        server.lifespan = config.lifespan_class(config)
        return server

    def install(self, act: Act):
        if any(item.name == act.name or item.path == act.path for item in self._act_routes):
            raise ValueError(f'Act 名称或路径重复：{act.name} {act.path}')
        self._act_routes.append(act)
        self.__dict__.pop('_app', None)
        self.notify()

    def uninstall(self, act: Act):
        self._act_routes.remove(act)
        self.__dict__.pop('_app', None)
        self.notify()

    async def _start(self):
        try:
            await self._server.startup()
        except SystemExit as exc:
            raise RuntimeError(f'无法监听 {self.bind_host}:{self.bind_port}') from exc
        self._logger.info('serving at http://%s:%s', self.bind_host, self._apparent_bind_port)

    async def _stop(self):
        if self._server.started:
            self._server.should_exit = True
            main_loop_task = self._tasks.get('server_main_loop')
            try:
                if main_loop_task is not None:
                    await asyncio.wait({main_loop_task}, timeout=3)
            finally:
                await self._server.shutdown()

    @task
    async def server_main_loop(self):
        await self._server.main_loop()

    async def _close(self):
        self.__dict__.pop('_server', None)


Auditorium = Annotated[_Auditorium, pooled(_Auditorium, first_as_default=True)]
