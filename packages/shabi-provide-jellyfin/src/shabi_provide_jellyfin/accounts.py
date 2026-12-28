"""One local Jellyfin user and revocable, persistent device credentials."""

import asyncio
import hashlib
import json
import re
import secrets
from time import monotonic, time
from uuid import UUID

from starlette.exceptions import HTTPException

from .catalogue import timestamp, uid


def credentials(request):
    header = request.headers.get("Authorization") or request.headers.get("X-Emby-Authorization", "")
    attrs = {k.lower(): v[:256] for k, v in re.findall(r'(\w+)\s*=\s*"([^"]*)"', header)}
    token = (
        request.headers.get("X-Emby-Token")
        or request.headers.get("X-MediaBrowser-Token")
        or attrs.get("token")
        or next(
            (v for k, v in request.query_params.items() if k.lower() in {"api_key", "apikey"}), ""
        )
    )
    if header.lower().startswith("bearer "):
        token = header[7:]
    return hashlib.sha256(token.encode()).hexdigest(), attrs


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt.encode(), n=16384, r=8, p=1).hex()


def preference_id(key):
    # Jellyfin maps named preferences to a .NET Guid using UTF-16LE.
    try:
        return str(UUID(key))
    except ValueError:
        digest = hashlib.md5(key.encode("utf-16le"), usedforsecurity=False).digest()
        return str(UUID(bytes_le=digest))


class Accounts:
    def __init__(self, storage, username):
        self.storage = storage
        self.server = storage.identity("media")
        self.username = username
        self.user_id = uid(self.server + "/user")
        self.lock = asyncio.Lock()
        self.data = json.loads(storage.read_state("jellyfin.account") or b'{"devices":{}}')
        self.preferences = json.loads(storage.read_state("jellyfin.preferences") or b"{}")
        self.failures = {}

    @property
    def devices(self):
        return self.data["devices"]

    def signed_in(self):
        """An Infuse device may hold separate tokens for concurrent requests."""
        latest = {}
        for session in reversed(self.devices.values()):
            latest.setdefault((session["UserId"], session["DeviceId"]), session)
        return list(latest.values())

    def user(self):
        password = bool(self.data.get("password"))
        return {
            "Id": self.user_id,
            "ServerId": self.server,
            "Name": self.username,
            "HasPassword": password,
            "HasConfiguredPassword": password,
            "HasConfiguredEasyPassword": False,
            "EnableAutoLogin": False,
            "Configuration": {
                "DisplayMissingEpisodes": False,
                "DisplayCollectionsView": False,
                "EnableLocalPassword": False,
                "HidePlayedInLatest": True,
                "RememberAudioSelections": True,
                "RememberSubtitleSelections": True,
                "PlayDefaultAudioTrack": True,
                "SubtitleMode": "Default",
                "EnableNextEpisodeAutoPlay": True,
                "OrderedViews": [],
                "GroupedFolders": [],
                "LatestItemsExcludes": [],
                "MyMediaExcludes": [],
                **self.preferences.get("configuration", {}),
            },
            "Policy": {
                "AuthenticationProviderId": "Shabi.LocalAuthentication",
                "PasswordResetProviderId": "Shabi.LocalPasswordReset",
                "EnableCollectionManagement": False,
                "EnableSubtitleManagement": False,
                "EnableLyricManagement": False,
                "EnableRemoteControlOfOtherUsers": False,
                "EnableSharedDeviceControl": False,
                "EnableLiveTvManagement": False,
                "EnableLiveTvAccess": False,
                "ForceRemoteSourceTranscoding": False,
                "EnableSyncTranscoding": False,
                "EnableMediaConversion": False,
                "EnableAllChannels": True,
                "EnablePublicSharing": False,
                "RemoteClientBitrateLimit": 0,
                "InvalidLoginAttemptCount": 0,
                "LoginAttemptsBeforeLockout": -1,
                "MaxActiveSessions": 0,
                "SyncPlayAccess": "None",
                "BlockedTags": [],
                "AllowedTags": [],
                "AccessSchedules": [],
                "BlockUnratedItems": [],
                "EnabledDevices": [],
                "EnabledChannels": [],
                "EnabledFolders": [],
                "EnableContentDeletionFromFolders": [],
                "BlockedMediaFolders": [],
                "BlockedChannels": [],
                "IsAdministrator": False,
                "IsDisabled": False,
                "IsHidden": False,
                "EnableAllFolders": True,
                "EnableAllDevices": True,
                "EnableMediaPlayback": True,
                "EnableContentDownloading": True,
                "EnableRemoteAccess": False,
                "EnableAudioPlaybackTranscoding": False,
                "EnableVideoPlaybackTranscoding": False,
                "EnablePlaybackRemuxing": False,
                "EnableContentDeletion": False,
                "EnableUserPreferenceAccess": True,
            },
        }

    async def preferences_for(self, key, client, body=None):
        if key is None:
            ident = "configuration"
            defaults = self.user()["Configuration"]
            defaults.update(AudioLanguagePreference="", SubtitleLanguagePreference="")
        else:
            key = preference_id(key)
            ident = json.dumps([key, client])
            defaults = {
                "Id": key,
                "Client": client,
                "SortBy": "SortName",
                "SortOrder": "Ascending",
                "ViewType": "",
                "IndexBy": "",
                "CustomPrefs": {
                    "chromecastVersion": "stable",
                    "skipForwardLength": "30000",
                    "skipBackLength": "10000",
                    "enableNextVideoInfoOverlay": "False",
                },
                "ScrollDirection": "Horizontal",
                "ShowBackdrop": True,
                "ShowSidebar": False,
                "RememberIndexing": False,
                "RememberSorting": False,
                "PrimaryImageHeight": 250,
                "PrimaryImageWidth": 150,
            }
        if body is None:
            saved = self.preferences.get(ident, {})
            return (
                defaults
                | saved
                | {"CustomPrefs": defaults["CustomPrefs"] | saved.get("CustomPrefs", {})}
            )
        allowed = {
            "ScrollDirection": ("Horizontal", "Vertical"),
            "SortOrder": ("Ascending", "Descending"),
            "SubtitleMode": ("Default", "Always", "OnlyForced", "None", "Smart"),
        }
        changes = {}
        for field, default in defaults.items():
            value = body.get(field.lower())
            if value is None or field in {"Id", "Client", "EnableLocalPassword"}:
                continue
            if (
                type(value) is not type(default)
                or (field in allowed and value not in allowed[field])
                or (isinstance(value, list) and not all(isinstance(x, str) for x in value))
                or (
                    isinstance(value, dict)
                    and not all(x is None or isinstance(x, str) for x in value.values())
                )
            ):
                raise HTTPException(400)
            changes[field] = value
        async with self.lock:
            data = self.preferences | {ident: self.preferences.get(ident, {}) | changes}
            encoded = json.dumps(data).encode()
            if len(data) > 129 or len(encoded) > 2 << 20:
                raise HTTPException(413)
            await asyncio.to_thread(self.storage.write_state, "jellyfin.preferences", encoded)
            self.preferences = data

    def session_info(self, session):
        """Include the same capability defaults for new and persisted sessions."""
        media = session["PlayableMediaTypes"]
        return {
            **session,
            "LastPlaybackCheckIn": session["LastActivityDate"],
            "SupportsMediaControl": False,
            "HasCustomDeviceName": False,
            "SupportedCommands": [],
            "NowPlayingQueue": [],
            "Capabilities": {
                "PlayableMediaTypes": media,
                "SupportedCommands": [],
                "SupportsMediaControl": False,
                "SupportsPersistentIdentifier": True,
            },
            "PlayState": {
                "CanSeek": False,
                "IsPaused": False,
                "IsMuted": False,
                "RepeatMode": "RepeatNone",
                "PlaybackOrder": "Default",
            },
        }

    async def save(self, data):
        await asyncio.to_thread(
            self.storage.write_state, "jellyfin.account", json.dumps(data).encode()
        )
        self.data = data

    async def change_password(self, password):
        if len(password) > 256:
            raise ValueError("Password too long")
        async with self.lock:
            data = {"devices": {}}
            if password:
                salt = secrets.token_hex(16)
                data.update(
                    salt=salt, password=await asyncio.to_thread(password_hash, password, salt)
                )
            await self.save(data)
            self.failures.clear()

    async def revoke(self, ident, *, whole_device=False):
        async with self.lock:
            target = next((s for s in self.devices.values() if s["Id"] == ident), None)
            if not target:
                return
            devices = {
                key: s
                for key, s in self.devices.items()
                if s["Id"] != ident
                and not (
                    whole_device
                    and s["UserId"] == target["UserId"]
                    and s["DeviceId"] == target["DeviceId"]
                )
            }
            await self.save(dict(self.data, devices=devices))

    def require(self, request):
        key, _ = credentials(request)
        if key not in self.devices:
            raise HTTPException(401)
        return self.devices[key]

    async def _verify(self, peer, body):
        password = body.get("pw") or body.get("password") or ""
        if not isinstance(password, str) or len(password) > 256:
            raise HTTPException(400)
        attempts, until = self.failures.get(peer, (0, 0))
        if until <= monotonic():
            attempts, until = 0, monotonic() + 60
        if attempts >= 10:
            raise HTTPException(429)
        valid = str(body.get("username", "")).casefold() == self.username.casefold()
        if self.data.get("password"):
            hashed = await asyncio.to_thread(password_hash, password, self.data["salt"])
            valid = valid and secrets.compare_digest(hashed, self.data["password"])
        if not valid:
            self.failures[peer] = (attempts + 1, until)
            raise HTTPException(401)
        self.failures.pop(peer, None)

    async def login(self, request, body):
        _, attrs = credentials(request)
        async with self.lock:
            await self._verify(request.client.host, body)
            token = secrets.token_hex(32)
            device_id = attrs.get("deviceid") or secrets.token_hex(16)
            session = {
                "Id": secrets.token_hex(16),
                "ServerId": self.server,
                "DeviceId": device_id,
                "DeviceName": attrs.get("device", "Player"),
                "Client": attrs.get("client", "Jellyfin"),
                "ApplicationVersion": attrs.get("version", ""),
                "UserId": self.user_id,
                "UserName": self.username,
                "LastActivityDate": timestamp(time()),
                "IsActive": True,
                "SupportsRemoteControl": False,
                "PlayState": {},
                "AdditionalUsers": [],
                "PlayableMediaTypes": ["Video", "Audio"],
            }
            devices = dict(self.devices)
            # Bound repeated sign-ins without invalidating the previous request in flight.
            prior = [
                k
                for k, v in devices.items()
                if v["DeviceId"] == device_id and v["UserId"] == self.user_id
            ]
            for old in prior[:-3]:
                del devices[old]
            if len(devices) >= 128:
                devices.pop(next(iter(devices)))
            devices[hashlib.sha256(token.encode()).hexdigest()] = session
            await self.save(dict(self.data, devices=devices))
        return {
            "User": self.user(),
            "SessionInfo": self.session_info(session),
            "AccessToken": token,
            "ServerId": self.server,
        }
