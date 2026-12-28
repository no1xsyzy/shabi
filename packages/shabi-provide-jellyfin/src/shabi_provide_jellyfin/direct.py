"""File-scoped Infuse URLs. Only hexadecimal characters and a real extension."""

import hmac
import re
from time import time

from starlette.exceptions import HTTPException

# A single filename avoids escaping and query handling in the playback client.
DIRECT_FILE = re.compile(r"/([0-9a-f]{32})([0-9a-f]{8})([0-9a-f]{32})\.([a-z0-9]{2,5})")


def is_infuse(session):
    return session["Client"].casefold().split("-", 1)[0] == "infuse"


def signature(key, source, expiry):
    # The session token digest stays server-side. Bind the permission to the
    # selected revision too, since the default source ID survives replacements.
    message = f"shabi-media-v1/{source['Id']}/{source['ETag']}/{source['Container']}/{expiry}"
    return hmac.digest(bytes.fromhex(key), message.encode("ascii"), "sha256")[:16].hex()


class DirectLinks:
    def __init__(self, accounts):
        self.accounts = accounts
        self.issued = None

    def url(self, source, owner, origin):
        # Use one issuance time for adjacent list/detail/PlaybackInfo requests.
        # A refresh never revokes a still-valid URL cached by another request.
        now = int(time())
        if self.issued is None or not 0 <= now - self.issued < 60:
            self.issued = now
        expires = f"{self.issued + 12 * 3600:08x}"
        proof = signature(owner, source, expires)
        return f"{origin}/{source['Id']}{expires}{proof}.{source['Container']}"

    def project(self, data, session, origin, *, primary=None):
        if not is_infuse(session) or not (data.get("MediaSources") or primary):
            return data
        # Only the digest, never the public session ID, can sign a file URL.
        owner = next((k for k, v in self.accounts.devices.items() if v is session), None)
        if owner is None:
            raise HTTPException(401)
        result = data.copy()
        if "MediaSources" in data:
            sources = []
            for source in data["MediaSources"]:
                url = self.url(source, owner, origin)
                sources.append(dict(source, Path=url, Protocol="Http", IsRemote=True))
            result["MediaSources"] = sources
            if "Path" in data:
                result["Path"] = sources[0]["Path"]
        elif primary:
            result["Path"] = self.url(primary, owner, origin)
        return result

    def authorize(self, match, source):
        sid, expiry, proof, container = match.groups()
        if sid == source["Id"] and container == source["Container"] and int(expiry, 16) > time():
            # Revoked sessions stop working even if the player cached PlaybackInfo.
            for key in self.accounts.devices:
                if hmac.compare_digest(signature(key, source, expiry), proof):
                    return
        raise HTTPException(401)
