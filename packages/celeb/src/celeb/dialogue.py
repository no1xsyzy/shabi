"""静态消息关联。端口属于各自的 actor 实例，关联不改变双方的启动计数。"""
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from pydantic import BaseModel, ConfigDict

from .actor import BaseActor


@dataclass(eq=False)
class Ear[T]:
    """接收一个指定类型的消息。处理及排队策略由接收方决定。"""
    message_type: type[T]
    receive: Callable[[T], Awaitable[None]]


class Voice[T]:
    """把同一条消息并发交给所有接收方，等待各方接收完成。"""

    def __init__(self, message_type: type[T]):
        self.message_type = message_type
        self._ears: list[Ear[T]] = []

    def compatible_with(self, ear: Ear) -> bool:
        return issubclass(self.message_type, ear.message_type)

    def connect(self, ear: Ear[T]):
        if not self.compatible_with(ear):
            raise ValueError('Voice 和 Ear 的消息类型不匹配')
        self._ears.append(ear)

    def disconnect(self, ear: Ear[T]):
        self._ears.remove(ear)

    async def emit(self, message: T, *, return_exceptions: bool = False):
        await asyncio.gather(*(ear.receive(message) for ear in self._ears),
                             return_exceptions=return_exceptions)


class Dialogue(BaseModel):
    """用「顶层 actor id.端口名」指定单向关联。"""
    model_config = ConfigDict(extra='forbid', frozen=True)
    voice: str
    ear: str

    def resolve(self, actors: dict[str, BaseActor]) -> 'Binding':
        def endpoint(ref, kind):
            ident, _, name = ref.rpartition('.')
            if not ident or not name.isidentifier() or name.startswith('_'):
                raise ValueError(f'端口应为 actor_id.端口名，收到 {ref!r}')
            if ident not in actors:
                raise ValueError(f'未知 actor {ident!r}')
            port = getattr(actors[ident], name, None)
            if not isinstance(port, kind):
                raise ValueError(f'{ref!r} 不是 {kind.__name__} 端口')
            return ident, port

        source, voice = endpoint(self.voice, Voice)
        target, ear = endpoint(self.ear, Ear)
        if not voice.compatible_with(ear):
            raise ValueError(f'{self.voice} 与 {self.ear} 的消息类型不匹配')
        return Binding(source, target, voice, ear)


@dataclass
class Binding:
    """先绑定再启动。快速发送者等待接收端就绪，启动回滚也要唤醒等待者。"""
    source: str
    target: str
    voice: Voice
    ear: Ear
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    _relay: Ear | None = None

    def connect(self):
        self._relay = Ear(self.ear.message_type, self._deliver)
        self.voice.connect(self._relay)

    async def _deliver(self, message):
        await self.ready.wait()
        if self._relay is not None:
            await self.ear.receive(message)

    def disconnect(self):
        if self._relay is not None:
            self.voice.disconnect(self._relay)
            self._relay = None
            self.ready.set()
