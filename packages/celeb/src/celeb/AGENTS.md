# AGENTS.md — celeb

Shabi 使用的 actor 运行时：`BaseActor`（可从配置声明、可 start/stop/close 的节点）、`task`（受管的循环）、`pooled`（按显式 `id`
共享实例）。不含业务逻辑。

`actor.py` 是运行时（`celeb/__init__.py` 是空的）：`from celeb.actor import BaseActor, task, pooled`。
`BaseBehavioralActor` /
`be` 是实验分支，未进 `__all__`。`theatre` 是不依赖 UBW 的通用 Web 宿主（Auditorium 托管 Act），
模板、静态与使用规则见该目录的 `AGENTS.md`。

## 声明一个 actor

- `cls` 是判别键， **具体子类必须给它默认值**（`cls: Literal['foo'] = 'foo'`）：`id` 的 `default_factory` 读 `data['cls']`
  ，忘了默认值时报的是 `KeyError: 'cls'`，不是 ValidationError。
- 只有把 `cls` 注释成裸 `str` 的（未完成的）基类才走 `dispatch_by_cls_name`：它让 `cls` 在子类树里按名解析，或写成
  `module:Class` 完整导入路径（会 import，因此配置可以指名一个本来没被 import 的类）。
- 子 actor 一律当 **字段**放（含 list/tuple/set/dict 的值）：`start()` 扫 `model_fields` 收进 `_usable_actors`，不用手工登记。以
  `_` 开头的名字是 pydantic 私有属性、扫不到；运行期才造出来或事后赋值的子节点用 `await self.uses(child)`（幂等；父已在运行时立刻启动它）。
- 用 `@task` 标的方法在 `_start()` 之后各自 `create_task`，由 `join()` / `stop()` 统一管；同名 task 在 MRO 上覆盖。`_Task`
  类与 `ignored_types=(_Task,)` 是旧写法的残留，`@task` 只是打了个 `__is_task__` 标记。
- BaseActor 是 pydantic 模型，但没有 `extra='allow'`：写错的配置键会被静默忽略。

## 生命周期

- `start()`：计数 0→1 才真跑 `_start()`；并发 start 由 `_starting` shield 成同一趟，后来者 await 它。计数 ≥1 时只加计数。
- `stop()`：计数 1→0 才真停——先 `_stop()`（drain / 关闭资源的钩子），再 cancel 所有 task（非取消的异常收集起来），再逆序
  stop 已启动的子节点，异常汇成 `BaseExceptionGroup` 抛出。
- `close()`：一次性、不复活（close 后再 start 抛 `RuntimeError`）。 **没有**关闭计数：`_start_count > 0` 时 close 只是返回，真正的
  `_close()` 由之后那次 close 落地。
- 半启动失败：这一趟已经 +1 的节点（含自己）全部 −1，让计数始终等于「活跃使用者数」。
- `join()` 不计数，且 `_join()` **必须幂等**。共享节点的每个使用者各自等待。
  默认 `join_policy='all'` 等待自身任务、`_join()` 和所有子节点。`'self'` 等待自身全部任务和 `_join()`，
  子节点照常启停和关闭。`'any'` 等待任一工作完成，跳过空钩子和没有可等待工作的节点。
  取消等待不会取消共享节点的受管任务。子类可以用 `join_policy: JoinPolicy = 'self'` 改变默认策略。

## 独占资源

在 `_start()` 里用 `push_async_context_manager(cm)` / `push_context_manager(cm)` 登记，别自己写 try/finally：这些 context
在停止时（默认 `pop_at='stop'`，`'close'` 可延到关闭）按后进先出退出，退出时收到 `_stop()` / task 的异常三元组，`__exit__`
返回真即可吞掉它。

## 池（`pooled`）

- `Annotated[T, pooled(T)]` 默认只按显式 `id` 共享。字符串引用 `'$id'` 在代码里没有
  `$` 处理：字符串是按原样 id 查池。
- `pooled(T, first_as_default=True)` 将第一个成功注册的对象同时作为无名默认值，原 id 仍可用。
  空字符串、空表可引用默认值。带配置的表声明新实例。
  用 `Field(default=None, validate_default=True)` 在省略字段时查找默认值，查不到时用空表独立构造。
- 仅当该注解的值经过验证器时生效。默认工厂的结果通常不进池，除非开启 `validate_default`。
  每个 `pooled()` 有独立的进程池。Theatre 校验业务配置时通过 Pydantic 的 `context` 传入独立的
  `ActorPools`，先注册 Theatre 的宿主，再装配所有顶层及嵌套 actor。手动分派子类时应继续传递 `info.context`。
- 同一次 Theatre 装配中的宿主、顶层和嵌套 actor 共用一个命名空间。不同实例重名会报告两处路径和类型。
  配置要共享时先定义再用字符串引用，不可重复写同名表。Python 传入同一实例也可共享，同一实例不能在顶层重复登记。
- 各 `pooled` 注解的实例池和无名默认值仍然分离。字符串可引用本池或已声明且类型匹配的顶层 actor。
  Theatre 外的进程池也统一检查已入池对象的名字。

## 静态消息关联

`dialogue.py` 提供 `Voice`、`Ear` 和 `Dialogue`。用 `@cached_property` 为每个实例创建端口，
避免跨 actor 共享订阅。Theatre 在所有顶层 actor 装配后按 `id.端口名` 解析并校验方向与消息类型。
发送在接收端启动后交付，应从受管任务发送，避免两个 `_start()` 互相等待。关联不修改启动计数。
