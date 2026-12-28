from datetime import datetime
from time import time
from typing import TYPE_CHECKING

from celeb.theatre import Act, Auditorium
from celeb.theatre.forms import LocalForms
from jinja2 import PackageLoader
from pydantic import ValidationError
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.routing import Route

if TYPE_CHECKING:
    from . import BittorrentRssDownloader


def subscription_act(actor: "BittorrentRssDownloader", hosting: Auditorium) -> Act:
    templates = hosting.make_templates(PackageLoader(__package__, "templates"))
    forms = LocalForms(hosting)

    async def index(request: Request):
        forms.check_host(request)
        key = request.query_params.get("edit", "")
        form = {}
        message = error = ""
        if request.method == "POST":
            form = await forms.read(request)
            key = form.pop("key", "")
            action = form.pop("action", "save")
            if key and key not in actor.subscriptions:
                raise HTTPException(404)
            try:
                if action == "delete" and key:
                    actor.save(key, None)
                    message = "Subscription deleted. Existing downloads are unchanged."
                elif action == "check" and key:
                    actor.check_now(key)
                    message = "Feed check queued."
                elif action == "save":
                    actor.update_subscription(key, form)
                    message = "Subscription saved. Checking for new releases."
                else:
                    raise HTTPException(400)
                key, form = "", {}
            except ValidationError as exc:
                field = exc.errors()[0]["loc"][0]
                error = {
                    "filters": "Use date:2026Q1..2026Q2 or lang:has:简.",
                    "url": "Enter a valid HTTP or HTTPS feed URL.",
                    "bgm_url": "Use a Bangumi subject link such as https://bgm.tv/subject/123.",
                }.get(field, "Check the length of the name and title filter.")
            except ValueError:
                error = "This feed and title filter are already subscribed."
            except OSError:
                error = "Could not save subscriptions. Check storage."
        elif key:
            if key not in actor.subscriptions:
                raise HTTPException(404)
            form = actor.subscriptions[key].model_dump(mode="json", exclude_none=True)

        template = "subscriptions.html.jinja"
        if request.headers.get("HX-Request") == "true":
            template = "list.html.jinja" if request.query_params.get("list") else "panel.html.jinja"
        return templates.TemplateResponse(
            request,
            template,
            context={
                "title": "Subscriptions",
                "token": forms.token,
                "form": form,
                "editing": key,
                "message": message,
                "error": error,
                "feeds": list(actor.subscriptions.values()),
                "statuses": actor.statuses,
                "now": int(time()),
                "local_time": datetime.fromtimestamp,
            },
            headers={
                "Cache-Control": "no-store",
                "Vary": "HX-Request",
                "X-Frame-Options": "SAMEORIGIN",
            },
        )

    return Act(
        "/rss",
        "rss",
        "Subscriptions",
        routes=[Route("/", index, methods=["GET", "POST"], name="index")],
    )
