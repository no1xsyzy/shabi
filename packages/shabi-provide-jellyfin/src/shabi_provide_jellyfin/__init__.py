"""Local Jellyfin-compatible Direct Play provider."""

import asyncio
import json
import socket
from contextlib import ExitStack
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
from typing import Literal

import uvicorn
from celeb.actor import task
from celeb.theatre import Act, Auditorium
from pydantic import Field, PrivateAttr, field_validator
from shabi_core import ProvideActor, Release, Storage
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from .accounts import Accounts
from .api import Api, RequestLog
from .catalogue import Catalogue
from .history import History
from .posters import Posters
from .streams import Streams
from .ui import settings


class Discovery(asyncio.DatagramProtocol):
    def __init__(self, actor, host):
        self.actor = actor
        self.message = json.dumps(
            {
                "Address": f"http://{host}:{actor.port}",
                "Id": actor._accounts.server,
                "Name": actor.friendly_name,
            }
        ).encode()

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        if data.strip().lower() == b"who is jellyfinserver?" and self.actor.allowed(addr[0]):
            self.transport.sendto(self.message, addr)


class JellyfinProvider(ProvideActor):
    cls: Literal["shabi_provide_jellyfin"] = "shabi_provide_jellyfin"
    storage: Storage
    hosting: Auditorium | None = None
    bind_host: Literal["127.0.0.1"] = "127.0.0.1"
    bind_port: int = Field(default=8096, ge=0, le=65535)
    lan_interface: IPv4Interface | None = None
    discovery_port: int = Field(default=7359, ge=0, le=65535)
    friendly_name: str = "Shabi"
    username: str = Field(default="Shabi", min_length=1, max_length=64)
    _server: uvicorn.Server
    _accounts: Accounts
    _history: History
    _streams: Streams
    _posters: Posters
    _api: Api
    _act: Act
    _udp: list = PrivateAttr(default_factory=list)
    _lock: asyncio.Lock = PrivateAttr(default_factory=asyncio.Lock)
    _expires: float = 0
    _catalogue: Catalogue

    @field_validator("lan_interface")
    @classmethod
    def _validate_lan(cls, value):
        if value is not None and not any(
            value.network.subnet_of(IPv4Network(block))
            for block in ("192.168.0.0/16", "172.16.0.0/12", "10.0.0.0/8")
        ):
            raise ValueError("The entire Jellyfin LAN must be a private IPv4 subnet")
        return value

    @property
    def port(self) -> int:
        return self._server.servers[0].sockets[0].getsockname()[1]

    @property
    def hosts(self):
        return [srv.sockets[0].getsockname()[0] for srv in self._server.servers]

    async def _start(self):
        self._expires = 0
        self._accounts = await asyncio.to_thread(Accounts, self.storage, self.username)
        self._history = await asyncio.to_thread(History, self.storage)
        self._streams = Streams(self.storage)
        self._posters = Posters(self.storage, self._streams.probe)
        self._api = Api(self)
        app = Starlette(
            routes=[
                WebSocketRoute("/{path:path}", self.websocket),
                Route("/{path:path}", self._api.request, methods=["GET", "POST", "DELETE", "PUT"]),
            ]
        )
        config = uvicorn.Config(
            RequestLog(app),
            host=self.bind_host,
            port=self.bind_port,
            lifespan="off",
            log_config=None,
            ws="websockets-sansio",
            access_log=False,
            proxy_headers=False,
            timeout_graceful_shutdown=3,
        )
        config.load()
        self._server = uvicorn.Server(config)
        self._server.lifespan = config.lifespan_class(config)
        try:
            if self.lan_interface:
                with ExitStack() as stack:
                    local = stack.enter_context(
                        socket.create_server((self.bind_host, self.bind_port))
                    )
                    port = local.getsockname()[1]
                    address = str(self.lan_interface.ip)
                    listeners = [local]
                    try:
                        listeners.append(stack.enter_context(socket.create_server((address, port))))
                    except OSError as exc:
                        self._logger.warning(
                            "Jellyfin LAN %s:%d unavailable (%s). Serving locally only.",
                            address,
                            port,
                            exc,
                        )
                    else:
                        self._logger.info("Jellyfin LAN listening on %s:%d", address, port)
                    await self._server.startup(sockets=listeners)
                    stack.pop_all()  # asyncio now owns the listeners
            else:
                await self._server.startup()
        except SystemExit as exc:
            raise RuntimeError(
                f"Cannot bind Jellyfin on {self.bind_host}:{self.bind_port}"
            ) from exc
        self._logger.info("Jellyfin API listening on %s:%d", self.bind_host, self.port)

        if self.discovery_port:
            for host in self.hosts:
                try:
                    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                        lambda host=host: Discovery(self, host),
                        local_addr=(host, self.discovery_port),
                    )
                    self._udp.append(transport)
                except OSError as exc:
                    self._logger.warning("Jellyfin discovery unavailable on %s (%s)", host, exc)
        if self.hosting:
            self._act = settings(self)
            self.hosting.install(self._act)

    @task
    async def serve(self):
        await self._server.main_loop()

    async def _stop(self):
        if self.hosting:
            self.hosting.uninstall(self._act)
        for transport in self._udp:
            transport.close()
        self._udp.clear()
        self._server.should_exit = True
        try:
            await asyncio.wait({self._tasks["serve"]}, timeout=3)
        finally:
            await self._server.shutdown()

    async def provide(self, release: Release) -> Release:
        cat = await asyncio.to_thread(Catalogue.build, [release], self.storage)
        if not cat.parts:
            raise ValueError("No playable media available")
        release.metadata[self.cls] = {"ids": list(cat.old_keys)}
        await self.storage.store(release)
        self._expires = 0
        return release

    async def index(self):
        async with self._lock:
            now = asyncio.get_running_loop().time()
            if now >= self._expires:
                self._catalogue = await asyncio.to_thread(
                    Catalogue.build, await self.storage.releases(), self.storage
                )
                self._expires = now + 3
            return self._catalogue

    def in_scope(self, request: Request | WebSocket) -> bool:
        if not request.client:
            return False
        return self.allowed(request.client.host)

    def allowed(self, host):
        try:
            peer = IPv4Address(host)
        except ValueError:
            return False
        return peer.is_loopback or bool(self.lan_interface and peer in self.lan_interface.network)

    async def websocket(self, ws: WebSocket):
        # Cache parsed credentials before Uvicorn logs the handshake URL.
        _ = ws.query_params
        ws.scope["query_string"] = b""
        if not self.in_scope(ws) or ws.url.path.lower().rstrip("/") not in {
            "/socket",
            "/emby/socket",
            "/jellyfin/socket",
        }:
            await ws.close(code=1008)
            return
        try:
            self._accounts.require(ws)
            await ws.accept()
            await ws.send_json({"MessageType": "ForceKeepAlive", "Data": 60})
            while True:
                await ws.receive_text()
                self._accounts.require(ws)
                await ws.send_json({"MessageType": "KeepAlive"})
        except HTTPException:
            await ws.close(code=1008)
        except WebSocketDisconnect:
            return
