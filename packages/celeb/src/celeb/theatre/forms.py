"""Local URL-encoded forms for Theatre Acts. No multipart parser is needed."""

import secrets
from urllib.parse import parse_qsl

from starlette.exceptions import HTTPException
from starlette.requests import Request

from .auditorium import Auditorium


class LocalForms:
    def __init__(self, hosting: Auditorium):
        self.hosting = hosting
        self.token = secrets.token_urlsafe()

    def check_host(self, request: Request):
        host = self.hosting.bind_host
        if host not in {"127.0.0.1", "localhost"} or request.headers.get("host") != (
            f"{host}:{self.hosting._apparent_bind_port}"
        ):
            raise HTTPException(403)

    async def read(self, request: Request) -> dict[str, str]:
        self.check_host(request)
        if (
            request.headers.get("content-type", "").split(";")[0]
            != "application/x-www-form-urlencoded"
        ):
            raise HTTPException(415)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 16384:
                raise HTTPException(413)
            body.extend(chunk)
        try:
            fields = dict(parse_qsl(body.decode(), keep_blank_values=True, max_num_fields=24))
        except ValueError as exc:
            raise HTTPException(400) from exc
        if not secrets.compare_digest(fields.pop("token", "").encode(), self.token.encode()):
            raise HTTPException(403)
        return fields
