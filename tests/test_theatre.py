import asyncio
import os
import tomllib
from functools import cached_property
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from celeb.actor import BaseActor, task
from celeb.theatre import Ear, Theatre, Voice
from pydantic import Field, PrivateAttr

CONFIG = Path(__file__).resolve().parents[1] / "celeb.toml"


class Sender(BaseActor):
    cls: Literal["test_sender"] = "test_sender"

    @cached_property
    def announcements(self):
        return Voice(str)

    @task
    async def announce(self):
        await self.announcements.emit("ready")


class Listener(BaseActor):
    cls: Literal["test_listener"] = "test_listener"
    messages: list[str] = Field(default_factory=list)
    _received: asyncio.Event = PrivateAttr(default_factory=asyncio.Event)

    @cached_property
    def inbox(self):
        return Ear(str, self.accept)

    async def accept(self, message):
        self.messages.append(message)
        self._received.set()

    async def _join(self):
        await self._received.wait()


class TheatreTests(IsolatedAsyncioTestCase):
    def test_shared_storage_requires_a_reference(self):
        data = tomllib.loads(CONFIG.read_text(encoding="utf-8"))
        actors = Theatre(**data).actors
        library = actors["library"]
        rss = actors["rss"]
        jellyfin = actors["jellyfin"]
        self.assertIs(rss.storage, library.storage)
        self.assertIs(jellyfin.storage, library.storage)
        self.assertIs(rss.scraper, rss.downloader.scraper)

        data["actors"]["jellyfin"]["storage"] = data["actors"]["library"]["storage"].copy()
        with self.assertRaises(ValueError) as error:
            Theatre(**data)
        for part in ("catalogue", "actors['library'].storage", "actors['jellyfin'].storage"):
            self.assertIn(part, str(error.exception))

    async def test_named_dialogue_and_disconnect(self):
        theatre = Theatre(
            management=False,
            tray=False,
            actors={"source": Sender(id="source"), "sink": Listener(id="sink")},
            dialogues=[{"voice": "source.announcements", "ear": "sink.inbox"}],
        )
        sender = theatre.actors["source"]
        listener = theatre.actors["sink"]
        await asyncio.wait_for(theatre.run(), timeout=5)
        await sender.announcements.emit("after shutdown")
        self.assertEqual(listener.messages, ["ready"])

    def test_theatre_settings_and_secrets_are_local(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        config = root / CONFIG.name
        config.write_bytes(CONFIG.read_bytes())
        config.with_suffix(".override.toml").write_text(
            'name = "Local"\n[hosting]\nbind_port = 0\n[sentry]\ndsn = {env = "TEST_DSN"}\n',
            encoding="utf-8",
        )
        (root / ".env").write_text("TEST_DSN=fixture-only\n", encoding="utf-8")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TEST_DSN", None)
            local = Theatre.load(config)
            self.assertEqual(local.sentry["dsn"].get_secret_value(), "fixture-only")
            self.assertNotIn("fixture-only", repr(local))
            self.assertNotIn("TEST_DSN", os.environ)
            os.environ["TEST_DSN"] = "from-process"
            self.assertEqual(Theatre.load(config).sentry["dsn"].get_secret_value(), "from-process")
        self.assertEqual(local.hosting.title, "Local")
        self.assertEqual(local.hosting.bind_port, 0)
        self.assertIs(local.actors["library"].hosting, local.hosting)
        public = Theatre.load(config, local=False)
        self.assertEqual(public.hosting.title, "Shabi")
        self.assertEqual(public.hosting.bind_port, 8765)
        self.assertIsNone(public.sentry)

    def test_sentry_only_initializes_with_a_dsn(self):
        with (
            patch("sentry_sdk.is_initialized", return_value=False),
            patch("sentry_sdk.init") as init,
        ):
            for settings in (None, {}, {"dsn": ""}):
                Theatre(actors={"sender": Sender()}, sentry=settings)._init_sentry()
            init.assert_not_called()
            with patch.dict(os.environ, TEST_DSN="from-process"):
                Theatre(
                    actors={"sender": Sender()},
                    sentry={"dsn": {"env": "TEST_DSN"}, "traces_sample_rate": 0.25},
                )._init_sentry()
            init.assert_called_once()
            self.assertEqual(init.call_args.kwargs["dsn"], "from-process")
            self.assertEqual(init.call_args.kwargs["traces_sample_rate"], 0.25)

    async def test_sentry_filters_bangumi_token(self):
        data = tomllib.loads(CONFIG.read_text(encoding="utf-8"))
        data["actors"]["rss"]["scraper"]["token"] = {"env": "TEST_BGM_TOKEN"}
        with patch.dict(os.environ, TEST_BGM_TOKEN="test/key"):
            theatre = Theatre(**data, sentry={"dsn": "test-dsn"})
        with (
            patch("sentry_sdk.is_initialized", return_value=False),
            patch("sentry_sdk.init") as init,
        ):
            theatre._init_sentry()
        options = init.call_args.kwargs
        self.assertEqual(options["dsn"], "test-dsn")
        scraper = theatre.actors["rss"].scraper
        with (
            patch("sentry_sdk.is_initialized", return_value=True),
            patch("sentry_sdk.get_client") as client,
        ):
            client.return_value.options = options
            async with scraper.context():
                await scraper._connect()
                header = scraper._client.headers["Authorization"]
        self.assertEqual(header, "Bearer test/key")
        for hook in ("before_send", "before_send_transaction"):
            event = {"values": [header, {"url": "?token=test%2Fkey"}]}
            self.assertEqual(
                options[hook](event, {}),
                {"values": ["Bearer [Filtered]", {"url": "?token=[Filtered]"}]},
            )
