from datetime import datetime
from time import time
from typing import TYPE_CHECKING
from uuid import UUID

import httpx
from celeb.theatre import Act, Auditorium
from celeb.theatre.forms import LocalForms
from jinja2 import PackageLoader
from pydantic import ValidationError
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.routing import Route

from .transfers import Limits

if TYPE_CHECKING:
    from . import BittorrentDownloader


def transfer_act(actor: "BittorrentDownloader", hosting: Auditorium) -> Act:
    templates = hosting.make_templates(PackageLoader(__package__, "templates"))
    forms = LocalForms(hosting)

    async def index(request: Request):
        forms.check_host(request)
        message = error = ""
        template = "transfers.html.jinja"
        selected = None
        task_form = {}
        task_message = task_error = ""
        if "peers" in request.query_params:
            try:
                selected = UUID(request.query_params["peers"])
            except ValueError:
                raise HTTPException(404)
            if selected not in actor.transfers.entries:
                raise HTTPException(404)
            template = "peers.html.jinja"
            if request.method == "POST":
                data = await forms.read(request)
                address = data.get("address", "")
                try:
                    if data.get("action") == "recheck":
                        await actor.recheck(selected)
                        message = "Full file check requested."
                    elif actor.ban_peer(selected, address):
                        message = f"Banned {address} across all transfers."
                    else:
                        error = "Peer disconnected. No ban applied."
                except (OSError, RuntimeError, ValueError, httpx.HTTPError, httpx.InvalidURL):
                    if data.get("action") == "recheck":
                        error = "Could not start the check. Verify metadata and file access."
                    else:
                        error = "Could not save the peer ban. Check storage."
        elif request.method == "POST":
            data = await forms.read(request)
            if data.get("action") in {"pause", "resume"}:
                try:
                    await actor.set_paused(UUID(data.get("id", "")), data["action"] == "pause")
                except (KeyError, ValueError):
                    raise HTTPException(404)
                except (RuntimeError, OSError):
                    error = "Could not change transfer state. Check storage and try again."
                template = (
                    "rows.html.jinja" if request.headers.get("HX-Request") == "true" else template
                )
            elif data.get("action") == "new":
                try:
                    created = await actor.enqueue(
                        data.get("source", ""), data.get("title", ""), data.get("bgm_url", "")
                    )
                    task_message = (
                        "Transfer queued." if created else "Already in your library or queue."
                    )
                except (ValueError, RuntimeError, OverflowError):
                    task_form = data
                    task_error = (
                        "Check the magnet link or torrent URL and the optional subject URL."
                    )
                except OSError:
                    task_form = data
                    task_error = "Could not save this transfer. Check storage."
                if request.headers.get("HX-Request") == "true":
                    template = "new.html.jinja"
            else:
                try:
                    limits = Limits(ratio=data.get("ratio"), days=data.get("days"))
                    actor.set_limits(limits)
                    message = "Seeding limits saved."
                except ValidationError:
                    error = "Enter a non-negative number for each limit."
                except OSError:
                    error = "Cannot save limits. Check storage."
                if request.headers.get("HX-Request") == "true":
                    template = "limits.html.jinja"
        elif request.query_params.get("rows"):
            template = "rows.html.jinja"
        elif request.query_params.get("bans"):
            template = "bans.html.jinja"
        entries = actor.transfers.entries
        return templates.TemplateResponse(
            request,
            template,
            context={
                "title": "BitTorrent",
                "task_message": task_message,
                "task_error": task_error,
                "task_form": task_form,
                "token": forms.token,
                "limits": actor.transfers.limits,
                "rows": reversed(entries.items()),
                "active": sum(row.active for row in entries.values()),
                "stopped": sum(row.stopped or row.paused for row in entries.values()),
                "up": sum(row.upload_rate for row in entries.values()),
                "down": sum(row.rate for row in entries.values()),
                "selected": selected,
                "peers": [
                    peer
                    for peer in actor.guard.live
                    if selected and actor.same_transfer(peer.release, selected)
                ],
                "message": message,
                "error": error,
                "protection": actor.protection,
                "guard": actor.guard,
                "entries": entries,
                "now": int(time()),
                "local_time": datetime.fromtimestamp,
            },
            headers={"Cache-Control": "no-store", "X-Frame-Options": "SAMEORIGIN"},
        )

    return Act(
        "/bt", "bt", "BitTorrent", routes=[Route("/", index, methods=["GET", "POST"], name="index")]
    )
