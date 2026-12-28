"""Local Theatre controls. No account management on the player-facing API."""

from celeb.theatre import Act
from celeb.theatre.forms import LocalForms
from jinja2 import PackageLoader
from starlette.routing import Route


def settings(provider):
    host = provider.hosting
    forms = LocalForms(host)
    templates = host.make_templates(PackageLoader(__package__, "templates"))
    accounts = provider._accounts

    async def index(request):
        forms.check_host(request)
        message = ""
        if request.method == "POST":
            form = await forms.read(request)
            if form.get("action") == "revoke":
                await accounts.revoke(form.get("device"), whole_device=True)
                message = "Device signed out."
            elif form.get("action") == "password":
                password = form.get("password", "")
                if not password or len(password) > 256:
                    message = "Enter a password of up to 256 characters."
                else:
                    await accounts.change_password(password)
                    message = "Password saved. Sign in again on each device."
            elif form.get("action") == "clear":
                await accounts.change_password("")
                message = "Password removed. All devices signed out."
        return templates.TemplateResponse(
            request,
            "settings.html.jinja",
            context={
                "title": "Jellyfin",
                "name": provider.friendly_name,
                "port": provider.port,
                "hosts": provider.hosts,
                "lan": provider.lan_interface,
                "username": accounts.username,
                "protected": bool(accounts.data.get("password")),
                "devices": accounts.signed_in(),
                "token": forms.token,
                "message": message,
            },
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": "frame-ancestors 'self'",
            },
        )

    return Act(
        "/jellyfin",
        "jellyfin",
        "Jellyfin",
        routes=[Route("/", index, name="index", methods=["GET", "POST"])],
    )
