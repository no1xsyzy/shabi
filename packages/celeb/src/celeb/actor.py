import asyncio
import functools
import importlib
import inspect
import logging
import sys
import uuid
from contextlib import asynccontextmanager
from functools import cached_property
from typing import get_args, Iterator, ClassVar, Callable, Self, Any, Literal, AsyncContextManager, ContextManager, \
    Annotated
from weakref import ref

from pydantic import (
    model_validator,
    BaseModel,
    ConfigDict,
    Field,
    ModelWrapValidatorHandler,
    ValidationInfo,
    ValidatorFunctionWrapHandler,
    WrapValidator,
)

__all__ = ('BaseActor', 'JoinPolicy', 'task', 'ActorPools', 'pooled')

JoinPolicy = Literal['all', 'any', 'self']


class _Task:
    def __init__(self, func):
        self.func = func


def task[T: Callable](func: T) -> T:
    func.__is_task__ = True
    return func


def _solve_import_path_to_discriminator[T](import_path: str) -> tuple[str, type[T]]:
    module_name, class_name = import_path.split(':', 1)
    importlib.import_module(module_name)
    klass: type[T] | None = getattr(sys.modules[module_name], class_name, None)
    if klass is None:
        raise TypeError(f"cannot find '{import_path}'")
    if not isinstance(klass, type) or not issubclass(klass, BaseActor):
        raise TypeError(f'{import_path} 不是 actor 类')
    args = get_args(klass.model_fields['cls'].annotation)
    if not args or not isinstance(args[0], str):
        raise TypeError(f'{import_path} 缺少 cls 的 Literal 判别值')
    return args[0], klass


class BaseActor(BaseModel):
    cls: str
    join_policy: JoinPolicy = 'all'
    model_config = ConfigDict(ignored_types=(_Task,))
    id: Annotated[str, Field(default_factory=lambda data: f"{data['cls']}_{uuid.uuid4()}")]

    # 构造和启动时扫描字段，运行期由 uses() 补充。前 _used 个子 actor 由父逆序停止。
    _usable_actors: 'list[BaseActor]' = []
    _used: int = 0
    # 动态启动失败的子 actor 仍需在父关闭时清理，但不能占用已启动的位置或阻止重试。
    _failed_uses: 'dict[int, BaseActor]' = {}
    # 启动计数：start +1 / stop −1；0→1 真启动，1→0 真停止。
    _start_count: int = 0
    # 本趟启动的进行中：并发 start 由它等待，而不是各跑一遍 _start()。
    _starting: 'asyncio.Task | None' = None
    _stopping: asyncio.Event | None = None
    # 自 0→1 以来是否已经跑过 _start()；stop 归零时清掉，半启动失败的回滚也靠它。
    _started: bool = False
    # 是否曾经启动过。只用来区分「启动过又停止」与「从来没启动」的 close。
    _started_ever: bool = False
    # 一次性：close 过就不再复活。
    _closed: bool = False
    # 只影响 __rich_repr__：app_show 想看内部机制时在子类上打开（ClassVar，不进模型字段）
    verbose_repr: ClassVar[bool] = False

    _run_contexts: list[tuple[Literal['a'], AsyncContextManager] | tuple[Literal['s'], ContextManager]] = []
    _life_contexts: list[tuple[Literal['a'], AsyncContextManager] | tuple[Literal['s'], ContextManager]] = []

    @cached_property
    def _logger(self):
        return logging.getLogger(self.cls)

    @classmethod
    def actor_iter_subclasses[T](cls: T) -> Iterator[type[T]]:
        for subc in cls.__subclasses__():
            yield subc
            yield from subc.actor_iter_subclasses()

    @model_validator(mode='wrap')
    @classmethod
    def dispatch_by_cls_name(cls: type[Self], data: Any, handler: ModelWrapValidatorHandler[Self],
                             info: ValidationInfo) -> Self:
        """只有声明 cls: str 的基类才需要按配置选择具体子类。"""
        if not isinstance(data, dict) or cls.model_fields['cls'].annotation is not str:
            return handler(data)
        discriminator = data.get('cls')
        if not isinstance(discriminator, str):
            raise ValueError('需要字符串字段 cls')
        if ':' in discriminator:
            try:
                discriminator, klass = _solve_import_path_to_discriminator(discriminator)
            except (ImportError, TypeError, ValueError) as exc:
                raise ValueError(f'无法加载 {discriminator}，{exc}') from exc
            if not issubclass(klass, cls):
                raise ValueError(f'{klass} 不是 {cls} 的子类')
        else:
            matches = {c for c in cls.actor_iter_subclasses()
                       if discriminator in get_args(c.model_fields['cls'].annotation)}
            if not matches:
                raise ValueError(f'未知 actor {discriminator!r}，请检查 imports 或使用 module:Class')
            if len(matches) > 1:
                paths = sorted(f'{c.__module__}:{c.__qualname__}' for c in matches)
                raise ValueError(f'同名 actor {discriminator!r}，请指定完整路径 {paths}')
            klass, = matches
        return klass.model_validate({**data, 'cls': discriminator}, context=info.context)

    _task_functions: ClassVar[dict[str, Callable[[Any], Any]]] = {}
    _tasks: dict[str, asyncio.Task] = {}

    def actor_iter_subactors(self: Self) -> Iterator['BaseActor']:
        """按字段定义序，产出 ``model`` 上**当前**持有的子 actor（按身份去重，不含自己）。

        依据根 ``CONTEXT.md`` 的「使用」：字段出现（含传进来的实例与 ``default_factory`` 产物）即
        「我在用这个 actor」。因此 actor 不需要在自己的 ``_start()`` 里手工登记字段——``_usable_actors``
        的构建会走这里。只有**运行期**才产生、又不落在任何字段上的节点，才需要 ``uses()``。
        """
        seen = {id(self)}
        for _, item in self._actor_fields():
            if id(item) not in seen:
                seen.add(id(item))
                yield item

    def _actor_fields(self) -> Iterator[tuple[str, 'BaseActor']]:
        """保留字段名和容器下标，供生命周期扫描和配置冲突定位共用。"""
        for name in type(self).model_fields:
            value = getattr(self, name, None)
            if isinstance(value, BaseActor):
                yield name, value
            elif isinstance(value, (list, tuple, set, frozenset, dict)):
                items = value.items() if isinstance(value, dict) else enumerate(value)
                for key, item in items:
                    if isinstance(item, BaseActor):
                        yield f'{name}[{key!r}]', item

    def _register_actor(self, actor: 'BaseActor') -> bool:
        # 按身份判断：pydantic 模型的 __eq__ 会读字段，不能拿来判断「同一个 actor」。
        if actor is self or any(actor is used for used in self._usable_actors):
            return False
        self._failed_uses.pop(id(actor), None)
        self._usable_actors.append(actor)
        return True

    def model_post_init(self, context):
        for actor in self.actor_iter_subactors():
            self._register_actor(actor)

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs):
        super().__pydantic_init_subclass__(**kwargs)

        merged: dict[str, Callable[[Any], Any]] = {}
        for klass in reversed(cls.__mro__):
            for name, attr in [*vars(klass).items()]:
                if getattr(attr, '__is_task__', False):
                    merged[name] = attr
        cls._task_functions = merged

    async def uses(self, *actors: 'BaseActor') -> None:
        """登记运行期产生的子 actor，并（若本 actor 已在运行）立刻启动它。

        同一个子按身份只登记一次。启动失败或取消时撤销该次登记，允许重试。
        """
        for actor in actors:
            assert isinstance(actor, BaseActor), f"uses() expects actors, got {actor!r}"
            if not self._register_actor(actor) or not self._started:
                continue
            try:
                await actor.start()
            except BaseException:
                # 等待期间可能又登记了其他子 actor，只撤销当前实例。
                self._usable_actors = [a for a in self._usable_actors if a is not actor]
                self._failed_uses[id(actor)] = actor
                raise
            self._used += 1

    async def start(self):
        if self._stopping is not None:
            await self._stopping.wait()
        if self._closed:
            raise RuntimeError(f"{self.cls}: actor is closed and cannot be started again")
        self._start_count += 1
        if self._start_count == 1:
            self._starting = asyncio.create_task(self._start_once())
        starting = self._starting
        if starting is None:
            return
        try:
            await asyncio.shield(starting)
        except asyncio.CancelledError:
            # 被取消的启动者归还自己的一份。只剩它时要等启动协程回滚再关闭。
            if self._start_count == 1 and not starting.done():
                starting.cancel()
                await asyncio.gather(starting, return_exceptions=True)
                if starting.cancelled():
                    self._start_count = 0
            await self.stop()
            raise
        finally:
            if starting.done() and self._starting is starting:
                self._starting = None

    async def _start_once(self):
        """本趟启动的全部工作。任何一步失败都把这一趟已经 +1 的节点（含自己）全部 −1 再抛。"""
        assert not self._started, f"{self.cls}: _start_once() reentered"
        # 按索引遍历 `_usable_actors`：`_start()` 里新 uses() 进来的节点也落在本趟里被启动
        try:
            self._started = True
            self._started_ever = True
            for actor in self.actor_iter_subactors():
                self._register_actor(actor)
            while self._used < len(self._usable_actors):
                await self._usable_actors[self._used].start()
                self._used += 1
            await self._start()
            for n, tf in self._task_functions.items():
                name = f"{self.id}/{n}"
                self._logger.debug(f"start task {n}")
                self._tasks[n] = asyncio.create_task(tf(self), name=name)

        except BaseException:
            self._started = False
            self._start_count = 0
            await self._release([])
            raise

    def _join_children(self) -> Iterator['BaseActor']:
        """self 只缩小等待范围，子 actor 的启停与关闭仍由使用关系决定。"""
        if self.join_policy != 'self':
            yield from self._usable_actors

    def _has_work(self) -> bool:
        """仅持有资源的节点不应该让等待任一完成的父节点立即返回。"""
        return (bool(self._tasks) or type(self)._join is not BaseActor._join
                or type(self).join is not BaseActor.join
                or any(child._has_work() for child in self._join_children()))

    async def join(self):
        """等待者可以取消。真正的受管任务只由 stop 取消，共享节点的 _join 必须幂等。"""
        first = self.join_policy == 'any'
        waits = [asyncio.shield(t) for t in self._tasks.values()]
        if not first or type(self)._join is not BaseActor._join:
            waits.append(asyncio.create_task(self._join()))
        waits.extend(asyncio.create_task(child.join()) for child in self._join_children()
                     if not first or child._has_work())
        try:
            if first and waits:
                done, _ = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                await asyncio.gather(*done)
            else:
                await asyncio.gather(*waits)
        finally:
            for waiter in waits:
                waiter.cancel()
            await asyncio.gather(*waits, return_exceptions=True)

    async def stop(self):
        if self._start_count <= 0:
            return
        self._start_count -= 1
        if self._start_count > 0:
            return
        self._started = False
        self._stopping = asyncio.Event()
        try:
            excs = []
            try:
                await self._stop()
            except BaseException as e:
                excs.append(e)
            await self._release(excs)
        finally:
            self._stopping.set()
            self._stopping = None

    async def _release(self, excs: list[BaseException]):
        """启动回滚和正常停止都要释放已取得的资源。"""
        tasks = [*self._tasks.values()]
        self._tasks.clear()
        for t in tasks:
            t.cancel('stop')
        for returned in await asyncio.gather(*tasks, return_exceptions=True):
            if isinstance(returned, BaseException) \
                    and not isinstance(returned, asyncio.CancelledError):
                excs.append(returned)

        while self._used > 0:
            self._used -= 1
            try:
                await self._usable_actors[self._used].stop()
            except BaseExceptionGroup as e:
                excs.extend(e.exceptions)
            except BaseException as e:
                excs.append(e)

        exc: BaseException | None
        exc = BaseExceptionGroup(f"error in {self.id} stop()", tuple(excs)) if excs else None
        while self._run_contexts:
            sa, cm = self._run_contexts.pop()
            try:
                exc_triple = (None, None, None) if exc is None else (type(exc), exc, exc.__traceback__)
                if sa == 's':
                    res = cm.__exit__(*exc_triple)
                else:
                    res = await cm.__aexit__(*exc_triple)
                if res:
                    exc = None
            except BaseException as e:
                exc = e
        if exc is not None:
            raise exc

    async def close(self):
        # join 可能在 _stop 取消第一个任务时返回，此时子节点尚未停止。
        if self._stopping is not None:
            await self._stopping.wait()
        if self._closed:
            return
        if not self._started_ever:
            self._closed = True
            return
        if self._start_count > 0:
            # 还在运行：这个 close 是一次「仍在使用的使用者」的关闭请求，先记账
            self._logger.debug(f"{self.cls}: close() while still started (start_count={self._start_count})")
            return
        self._closed = True
        assert not self._tasks, f"{self.cls}: Not all tasks are stopped before close"
        excs = []
        try:
            await self._close()
        except BaseException as e:
            excs.append(e)
        for app in reversed([*self._usable_actors, *self._failed_uses.values()]):
            try:
                await app.close()
            except BaseException as e:
                excs.append(e)

        exc = BaseExceptionGroup(f"error in {self.id} close()", tuple(excs)) if excs else None
        while self._life_contexts:
            sa, cm = self._life_contexts.pop()
            try:
                exc_triple = (None, None, None) if exc is None else (type(exc), exc, exc.__traceback__)
                if sa == 's':
                    res = cm.__exit__(*exc_triple)
                else:
                    res = await cm.__aexit__(*exc_triple)
                if res:
                    exc = None
            except BaseException as e:
                exc = e
        if exc is not None:
            raise exc

    async def stop_and_close(self):
        try:
            await self.stop()
        finally:
            await self.close()

    async def _start(self):
        pass

    async def _join(self):
        pass

    async def _stop(self):
        pass

    async def _close(self):
        pass

    @asynccontextmanager
    async def context(self, close=True):
        try:
            await self.start()
            # 启动失败或取消时 start 已自行回滚，只有成功返回才需要配对 stop。
            try:
                yield self
            finally:
                await self.stop()
        finally:
            if close:
                await self.close()

    async def push_async_context_manager(self, acm: AsyncContextManager, pop_at: Literal['stop', 'close'] = 'stop'):
        (self._run_contexts if pop_at == 'stop' else self._life_contexts).append(('a', acm))
        return await acm.__aenter__()

    def push_context_manager(self, cm: ContextManager, pop_at: Literal['stop', 'close'] = 'stop'):
        (self._run_contexts if pop_at == 'stop' else self._life_contexts).append(('s', cm))
        return cm.__enter__()

    def __rich_repr__(self):
        # 1. 首先加载 Pydantic 默认的普通公开字段
        yield from super().__rich_repr__()
        yield 'start_count', self._start_count
        yield 'internal_id', id(self)


class BaseBehavioralActor(BaseActor):
    """experimental. uses behavior instead of method.
    there MUST be one and only one executor task running for the actor.
    when behavior is called, it is queued for executor task. you don't need to await it or create_task.
    all exposed interfaces SHOULD be behaviors.

    example:
        class Adder(BaseBehavioralActor):
            @be
            async def add(self, a, b):
                return a + b

            # @task will raise

        adder = Adder()
        g = adder.add(1, 2)  # g is asyncio.Future; it starts and calculates
        adder.add(3, 4)  # you can drop it, it still runs
        await g  # it is possible to use await to get the result
    """

    @functools.cached_property
    def _behavior_queue(self) -> asyncio.Queue:
        return asyncio.Queue()

    @task
    async def main_loop(self):
        while True:
            meth, args, kwargs, future_ref = await self._behavior_queue.get()
            future_ref: ref[asyncio.Future]
            try:
                result = await meth(self, *args, **kwargs)
            except Exception as e:
                future = future_ref()  # delayed unpack weakref
                if future is not None:
                    future.set_exception(e)
                else:
                    self._logger.warning(f"result-ignored behavior '{meth.__name__}' raised exception", exc_info=e)
            else:
                future = future_ref()  # delayed unpack weakref
                if future is not None:
                    future.set_result(result)
                # else: result future is dereferenced, result is ignored, no op

    def append(self, meth, args, kwargs, fut: asyncio.Future):
        self._behavior_queue.put_nowait((meth, args, kwargs, ref(fut)))

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs):
        super().__pydantic_init_subclass__(**kwargs)
        assert len(cls._task_functions) == 1, "Defining more tasks is prohibited on BehavioralActor"


def be(meth):
    """turn a method into a behavior, which means it does not actually run at call but append to scenes.
    returns awaitable to get the result easily.
    it will simply deadlock when `await self.another_behavior()` in it, since
    however, it is not possible to detect it, so please pay attention."""
    assert inspect.iscoroutinefunction(meth), "sync method cannot be behavior"

    @functools.wraps(meth)
    def wrapper(self: BaseBehavioralActor, *args, **kwargs):
        assert isinstance(self, BaseBehavioralActor)
        future = asyncio.Future()
        self.append(meth, args, kwargs, future)
        return future

    wrapper.__is_behavior__ = True
    return wrapper


class ActorPools:
    """同一次装配共用一张名字表，各个 pooled 注解保留独立的实例池和默认值。"""

    def __init__(self, *, check_at_root: bool = False):
        self.check_at_root = check_at_root
        self._objects: dict[object, dict[str | None, BaseActor]] = {}
        self._names: dict[str, tuple[BaseActor, str]] = {}
        self.roots: dict[str, BaseActor] = {}

    def register(self, actor: BaseActor, path: str, *, root: bool = False) -> bool:
        previous = self._names.get(actor.id)
        if previous is not None:
            first, origin = previous
            if first is actor and not (root and actor.id in self.roots):
                return False
            raise ValueError(
                f'重复的 actor id {actor.id!r}：{origin} ({first.cls}) 与 {path} ({actor.cls}) 冲突。'
                '请使用不同的 id，共享实例时请在定义后用字符串引用'
            )
        self._names[actor.id] = actor, path
        return True

    def register_tree(self, actor: BaseActor, path: str, *, root: bool = False):
        """按实际字段路径检查整棵树，包括未标 pooled 的字段和预先构造的实例。"""
        new = self.register(actor, path, root=root)
        if root:
            self.roots[actor.id] = actor
        if not new:
            return
        for name, child in actor._actor_fields():
            self.register_tree(child, f'{path}.{name}')

    def resolve(self, ident: str, expected: type[BaseActor], objects: dict) -> BaseActor:
        if ident in objects:
            return objects[ident]
        if ident in self.roots and isinstance(self.roots[ident], expected):
            return self.roots[ident]
        if ident in self._names:
            actor, origin = self._names[ident]
            raise ValueError(f'无法引用 actor {ident!r}：{origin} ({actor.cls}) 不属于当前 {expected.__name__} 池')
        raise ValueError(f'未知 actor 引用 {ident!r}，需要先定义 {expected.__name__} 再引用')


_process_pools = ActorPools()


def pooled[T: BaseActor](t: type[T] = BaseActor, *, first_as_default: bool = False) -> WrapValidator:
    """字符串引用已声明的实例。表始终声明新实例，默认值只在所属池中查找。"""
    def pool_wrapper(v: Any, handler: ValidatorFunctionWrapHandler, info: ValidationInfo) -> Any:
        pools = info.context.get(ActorPools) if isinstance(info.context, dict) else None
        pools = pools or _process_pools
        objects = pools._objects.setdefault(pool_wrapper, {})
        if first_as_default and (v is None or v == '' or v == {}):
            if None in objects:
                return objects[None]
            if v is None:
                # 省略字段且没有默认宿主时，独立构造，不将兜底对象设为全局默认值。
                return handler({})
            v = {}
        if isinstance(v, str):
            return pools.resolve(v, t, objects)
        if not isinstance(v, (dict, t)):
            raise ValueError(f'无法用 {type(v)} 注册或引用 actor')
        actor = handler(v)
        if isinstance(actor, BaseActor):
            # Theatre 会在每个顶层 actor 装配完成后按完整字段路径检查重名。
            if not pools.check_at_root:
                pools.register(actor, info.field_name or t.__name__)
            objects.setdefault(actor.id, actor)
            if first_as_default:
                objects.setdefault(None, actor)
        return actor

    return WrapValidator(pool_wrapper)
