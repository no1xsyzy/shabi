import json
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from uuid import NAMESPACE_URL, uuid4, uuid5

import httpx
from celeb.theatre import Theatre
from shabi_core import Episode, MediaFile, MediaRef, Release, ReleaseGroup
from shabi_provide_jellyfin.catalogue import Catalogue
from shabi_storage_filesystem import FilesystemStorage
from shabi_storage_filesystem.library import storage_groups
from starlette.exceptions import HTTPException


class StorageTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.storage = FilesystemStorage(root=self.root)

    def test_cache_binding_and_manifest(self):
        ident = uuid4()
        cache = self.storage.local_fs_cache(ident, "first")
        self.assertFalse(cache.available())
        cache.folder.mkdir(parents=True)
        (cache.folder / "clip.mp4").write_bytes(b"video")
        reopened = FilesystemStorage(root=self.root)
        other = reopened.local_fs_cache(ident, "first")
        self.assertTrue(other.matches(cache.location))
        self.assertEqual(other.reference().names, ["clip.mp4"])
        stamp, missing = other.stamps(["clip.mp4", "absent.mp4"])
        self.assertEqual(stamp[0], 5)
        self.assertEqual(missing, [-1, -1])
        with self.assertRaises(ValueError):
            reopened.local_fs_cache(ident, "second")
        with self.assertRaises(ValueError):
            cache.stamps(["../../private.mp4"])
        (self.root / "private.mp4").write_bytes(b"private")
        with self.assertRaises(HTTPException) as error:
            self.storage.serve(MediaFile(f"{ident}/../../private.mp4", "private.mp4", 7, 0))
        self.assertEqual(error.exception.status_code, 404)

    async def test_existing_library_and_subscription_owner(self):
        book = Theatre.load(Path(__file__).resolve().parents[1] / "celeb.toml", local=False)
        library = book.actors["library"]
        rss = book.actors["rss"]
        jellyfin = book.actors["jellyfin"]
        storage = library.storage
        storage.root = self.root
        self.assertIs(storage, rss.storage)
        self.assertIs(storage, jellyfin.storage)
        self.assertIs(storage, rss.downloader.storage)
        subscriptions = self.root / "subscriptions.json"
        subscriptions.write_bytes(b"[]")
        self.assertEqual(storage.read_state(rss.state_key), b"[]")
        self.assertEqual(rss.owner, uuid5(NAMESPACE_URL, subscriptions.resolve().as_uri()).hex)
        release = Release(title="Clip", group=ReleaseGroup(title="Show"))
        folder = self.root / "media" / str(release.id)
        folder.mkdir(parents=True)
        (folder / "clip.mp4").write_bytes(b"video")
        record = self.root / "releases" / f"{release.id}.json"
        record.parent.mkdir()
        data = release.model_dump(mode="json", exclude={"media"})
        data["media_path"] = str(folder)
        original = json.dumps(data).encode()
        record.write_bytes(original)
        loaded = await storage.load(release.id)
        self.assertEqual(loaded.media, MediaRef(id=release.id, names=["clip.mp4"]))
        self.assertEqual(record.read_bytes(), original)
        self.assertEqual(len(Catalogue.build([loaded], storage).parts), 1)
        await storage.store(loaded)
        self.assertNotIn("media_path", json.loads(record.read_bytes()))
        self.assertEqual((await storage.load(release.id)).media, loaded.media)

    async def test_group_playlist_prefers_available_revisions_and_serves_ranges(self):
        library = Theatre.load(
            Path(__file__).resolve().parents[1] / "celeb.toml", local=False
        ).actors["library"]
        library.hosting.bind_port = 0
        library.storage.root = self.root
        group = ReleaseGroup(title="Title\r\nhttp://untrusted.example")
        for number, revision, ready in [(2, 1, True), (2, 2, False), (1, 1, True), (1, 2, True)]:
            item = Release(
                group=group,
                title=f"Edition {number}v{revision}",
                episode=Episode(number=number, revision=revision),
            )
            if ready:
                cache = library.storage.local_fs_cache(item.id, "test")
                cache.folder.mkdir(parents=True)
                (cache.folder / "clip.mp4").write_bytes(f"{number}v{revision}".encode())
                (cache.folder / "sidecar.txt").write_bytes(b"private")
                item.media = cache.reference()
            await library.storage.store(item)

        async with library.context(), httpx.AsyncClient(trust_env=False) as client:
            base = f"http://127.0.0.1:{library.hosting._apparent_bind_port}/act/library/"
            page = (await client.get(base, params={"q": "2v2"})).raise_for_status()
            links = re.findall(r'href="([^"]+\.m3u)"', page.text)
            self.assertEqual(len(links), 1)
            lines = (await client.get(links[0])).raise_for_status().text.splitlines()
            self.assertEqual(len(lines), 5)
            self.assertEqual(lines[0], "#EXTM3U")
            self.assertTrue(lines[2].startswith(base + "media/"))
            self.assertEqual((await client.get(lines[2])).content, b"1v2")
            result = await client.get(lines[4], headers={"Range": "bytes=0-1"})
            self.assertEqual((result.status_code, result.content), (206, b"2v"))
            self.assertEqual((await client.get(lines[2][:-3] + "txt")).status_code, 404)
            self.assertEqual(
                (await client.get(links[0], headers={"Host": "example.org"})).status_code, 403
            )

    def test_group_sizes_count_each_allocation_once(self):
        first = Release(title="One", group=ReleaseGroup(title="Z"))
        first.media = MediaRef(id=first.id)
        alias = Release(title="Alias", group=first.group, media=first.media)
        pending = Release(title="Partial", group=ReleaseGroup(title="A"))
        ready = self.storage.local_fs_cache(first.id, "writer")
        partial = self.storage.local_fs_cache(pending.id, "writer")
        ready.folder.mkdir(parents=True)
        partial.folder.mkdir(parents=True)
        (ready.folder / "movie.mp4").write_bytes(b"a" * 16384)
        (partial.folder / "partial.mp4").write_bytes(b"b" * 4096)
        space = self.storage.usage()
        records = [first, alias, pending]
        groups, available, downloading = storage_groups(records, space, "size")
        self.assertEqual([group.group.title for group in groups], ["Z", "A"])
        self.assertEqual(groups[0].ready, 2)
        self.assertEqual(space.files, 2)
        self.assertEqual(space.logical, 20480)
        self.assertEqual(available, 16384)
        self.assertEqual(downloading, 4096)
        self.assertEqual(available + downloading, space.media)
        self.assertEqual(storage_groups(records, space, "title")[0][0].group.title, "A")

    def test_hard_links_do_not_add_disk_usage(self):
        cache = self.storage.local_fs_cache(uuid4(), "writer")
        cache.folder.mkdir(parents=True)
        media = cache.folder / "movie.mp4"
        media.write_bytes(b"a" * 16384)
        before = self.storage.usage()
        try:
            os.link(media, cache.folder / "alias.mp4")
        except PermissionError:
            self.skipTest("Hard links disabled by the host")
        after = self.storage.usage()
        self.assertEqual(after.logical, 2 * before.logical)
        self.assertEqual(after.media, before.media)

    async def test_invalid_catalogue_aborts_before_stopping_transfers(self):
        from unittest.mock import AsyncMock

        release = Release(title="One", group=ReleaseGroup(title="Season"))
        await self.storage.store(release)
        hook = AsyncMock(return_value=set())
        self.storage.on_removal(hook)
        (self.root / "releases" / f"{uuid4()}.json").write_bytes(b"{")
        with self.assertRaises(ValueError):
            await self.storage.delete(frozenset({release.id}))
        hook.assert_not_awaited()
        self.assertFalse(self.storage.removed(release.id))
        self.assertIsNotNone(await self.storage.load(release.id))

    async def test_removal_scopes_and_shared_media(self):
        from shabi_storage_filesystem.library import fingerprint

        library = Theatre.load(
            Path(__file__).resolve().parents[1] / "celeb.toml", local=False
        ).actors["library"]
        library.storage.root = self.root
        library.hosting.bind_port = 0
        group = ReleaseGroup(title="Season")
        a, b, c = [
            Release(group=group, title=title, episode=Episode(number=number))
            for title, number in [("First", 1), ("Revised", 1), ("Another", 2)]
        ]
        cache = self.storage.local_fs_cache(a.id, "test")
        cache.folder.mkdir(parents=True)
        (cache.folder / "shared.mp4").write_bytes(b"Video")
        for item in (a, b, c):
            item.media = cache.reference()
            await self.storage.store(item)
        async with library.context(), httpx.AsyncClient(trust_env=False) as web:
            url = f"http://127.0.0.1:{library.hosting._apparent_bind_port}/act/library/"
            page = await web.get(url, params={"q": "First"})
            self.assertIn("Delete entire group (3)", page.text)
            self.assertIn("Delete all versions of this episode (2)", page.text)
            self.assertIn("contextmenu", page.text)
            token = re.search('name="token" value="([^"]+)"', page.text)[1]
            form = {"scope": "episode", "id": str(a.id), "selection": fingerprint([a.id])}
            self.assertEqual((await web.post(url, data=form)).status_code, 403)
            form["token"] = token
            self.assertIn("selection changed", (await web.post(url, data=form)).text)
            form["selection"] = fingerprint([a.id, b.id])
            self.assertIn("Deleted 2 release", (await web.post(url, data=form)).text)
            self.assertTrue(cache.available())
            self.assertTrue(self.storage.removed(a.id))
            await self.storage.store(a)
            self.assertIsNone(await self.storage.load(a.id))
            form.update(scope="group", id=str(group.id), selection=fingerprint([c.id]))
            self.assertIn("Deleted 1 release", (await web.post(url, data=form)).text)
            self.assertFalse(cache.available())

    def test_provider_uses_opaque_media_keys(self):
        clip = MediaFile("opaque key", "clip.mp4", 5, 123)

        class RemoteStorage:
            def identity(self, key):
                return "test"

            def media_files(self, media):
                return [clip]

        release = Release(title="One", group=ReleaseGroup(title="Z"), media=MediaRef(id=uuid4()))
        catalogue = Catalogue.build([release], RemoteStorage())
        self.assertEqual(list(catalogue.parts.values()), [clip])
