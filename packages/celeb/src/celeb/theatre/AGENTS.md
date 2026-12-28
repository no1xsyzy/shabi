# AGENTS.md — celeb.theatre

单端口 Web 宿主：Auditorium 持有 HTTP 服务，Act 只把自己的路由与资源挂上来。持有关系被反转——Act
不是宿主的字段，而是运行期由 `install()` 放进路由表的一项。

- `auditorium.py`：`_Auditorium`（Auditorium 的具体 actor）、`Act`（`starlette.routing.Mount` 的浅封装）、别名 `Auditorium`。
- `__init__.py` 导出 `Act, Auditorium, Theatre, Dialogue, Voice, Ear, sse_frame`。字段注解用 `Auditorium`（带共享池元数据），不要裸写 `_Auditorium`。
- 宿主不引入 `ubw`，提供外壳 `/`、Act 挂载点 `/act` 与通用资源 `/static`。
- `theatre.py` 在启用管理页时安装 `/act/management/`，集中展示侦听地址、已注册 Act、actor 状态和日志。
  htmx 通过 SSE 接收 HTML 片段。停止时先通知所有连接退出，再关闭宿主。
- Theatre 首先注册顶层 `hosting`。声明 `hosting: Auditorium = Field(default=None, validate_default=True)`
  即可默认复用它。业务 actor 按普通子 actor 启停并等待宿主。启用管理页时 Theatre 也持有一份启动计数。
  若需要在自身全部任务和 `_join()` 完成时结束，可选择 `join_policy='self'`，默认的 `'all'` 会继续等待常驻宿主。
- `actors` 是按声明顺序装配的字典。`[actors.名称]` 按名称逐层覆盖，省略 `id` 时用名称作为 `id`。已有实例保留原 `id`。
  字符串引用和 Dialogue 仍按 `id` 解析。
- `Theatre.load()` 读取主配置和同名覆盖文件。`name` 用于托盘、默认通知标题和默认网页标题。
  `notify_desktop()` 请求系统通知，`notify()` 只唤醒管理页。图标由 Theatre 读取包资源或生成，交给宿主和托盘。
- 测试加载仓库配置时使用 `local=False`，避免依赖开发者的本地配置。
- Shabi 的 `sentry.dsn` 支持字符串和 `{ env = "变量名" }`，留空或省略即可禁用。
  发请求前用 `celeb.telemetry.request_secret()` 解开 `SecretStr`，让 Theatre 初始化的 Sentry 客户端在事件和事务中替换该值。

## 写一个 Act

- Act 的 `name` 是导航键与路由名的一部分，须在 Auditorium 内唯一。`title` 只用于显示。
  导航按安装顺序排列，默认打开第一个 Act，可用 `?act=<name>` 指定。
- 首页路由必须 `name='index'`：外壳用 `request.url_for(f"act:{act.name}:index")` 反查 URL。
  其他 URL 同样使用 `act:<name>:<route_name>`。
- 在 `_start()` 里 `hosting.install(act)`，`_stop()` 里 `uninstall(act)`。

## 模板

宿主调用 `Auditorium.make_templates()` 加载外壳与 Act 文档骨架。业务 Act 只需提供自己的
Jinja loader，并在该 Act 内缓存返回的 `Jinja2Templates`。例如在控制器中定义：

```python
@cached_property
def templates(self) -> Jinja2Templates:
    return self.hosting.make_templates(jinja2.PackageLoader(__package__, 'templates'))
```

每次调用工厂都会创建独立环境，包括过滤器、全局变量、测试函数和嵌套的 JSON 渲染策略。
Act 可以在加载模板前给自己的 `templates.env` 注册扩展。不同 Act 各自调用工厂，不共享模板对象。

工厂使用 `ChoiceLoader`，先查宿主模板，再查传入的 loader。业务模板可以
`{% extends 'act_base.html.jinja' %}`，但无法用同名文件覆盖宿主骨架。环境启用自动转义和
`StrictUndefined`。渲染页面时调用 `self.templates.TemplateResponse(request, 模板名, context=...)`。
骨架中的 `url_for` 需要带路由上下文的请求，测试也要传入。没有 URL 反查的独立片段可直接渲染。

具体 Act 的脚本、样式、记录渲染等都不进通用骨架。共享前端库从宿主的 `root_static` 加载。

## 静态资源

- 宿主 URL `/static` 的路由名是 `root_static`，只装本包的通用文件与共享前端库（htmx 及其 SSE 扩展在
  这里）。外壳与文档骨架用 `url_for('root_static', path=...)` 引用它；Act 也可以显式引用同一路由来
  加载宿主提供的共享库，但不应借此把业务专用资源搬进根目录。
- Act 的补充资源通过 `Act(..., static=StaticFiles(...))` 挂载。构造器把它以相对路径 `/static`、
  路由名 `static` 放进 Act 的路由表，随 Act 一起安装和卸载。完整地址是 `/act/<slug>/static/...`，
  其中 `<slug>` 是 Act 的挂载路径段；模板用 `url_for('act:<name>:static', path=...)` 生成地址。
- 仅在传入 `static` 时保留路由名 `static` 和 Act 内的 `/static` 路径段。若同时传入 ASGI app、
  存在同名路由，或已有路由显式声明 `/static`、`/static/` 或其子路径，构造器抛出 `ValueError`。
  `/static2` 等相邻路径仍可使用。不传 `static` 时，Act 可以自行管理这组路径和名称。
  通配路由按 Starlette 的顺序匹配，静态挂载优先。
- 资源用包资源方式提供，例如 `StaticFiles(packages=[(包名, 'static')])`，不要依赖当前目录。Act 的
  静态不能从宿主 `/static` 访问，宿主也不汇总它们。

## 生命周期

`_start()` 调用 `server.startup()`，受管任务 `server_main_loop` 运行 `server.main_loop()`。
`_stop()` 设置 `should_exit`，最多等待主循环 3 秒，再调用 `server.shutdown()`。
`lifespan='off'` 是这套拆法的一部分，`_close()` 弹掉 `_server` 缓存属性。
