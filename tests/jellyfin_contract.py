"""Offline checks for the subset of Jellyfin OpenAPI used by the player flow."""

import json
import re
from datetime import datetime
from pathlib import Path
from uuid import UUID

from shabi_provide_jellyfin.api import VERSION


class Contract:
    def __init__(self, file):
        self.spec = json.loads(Path(file).read_bytes())
        assert self.spec["info"]["version"] == VERSION
        self.checked = set()
        self.errors = set()

    def validate(self, value, rule, where):
        if value is None and rule.get("nullable"):
            return
        if "$ref" in rule:
            name = rule["$ref"].split("/")[-1]
            self.validate(value, self.spec["components"]["schemas"][name], name)
            return
        for other in rule.get("allOf", []):
            self.validate(value, other, where)
        if "enum" in rule and value not in rule["enum"]:
            self.errors.add(f"{where}: invalid enum")
        kind = rule.get("type")
        types = {
            "array": (list,),
            "object": (dict,),
            "integer": (int,),
            "number": (int, float),
            "boolean": (bool,),
            "string": (str,),
        }
        if kind and type(value) not in types[kind]:
            self.errors.add(f"{where}: expected {kind}, got {type(value).__name__}")
            return
        if kind == "array":
            for element in value:
                self.validate(element, rule["items"], where + "[]")
        if kind == "object":
            for key, field in rule.get("properties", {}).items():
                if key in value:
                    self.validate(value[key], field, f"{where}.{key}")
                # Generated clients can also require non-nullable fields omitted from required.
                elif key in rule.get("required", []) or not field.get("nullable"):
                    self.errors.add(f"{where}.{key}: missing")
            if isinstance(rule.get("additionalProperties"), dict):
                for field in value.values():
                    self.validate(field, rule["additionalProperties"], where + ".*")
        if kind == "string":
            try:
                if rule.get("format") == "uuid":
                    UUID(value)
                if rule.get("format") == "date-time":
                    datetime.fromisoformat(value)
            except ValueError:
                self.errors.add(f"{where}: invalid {rule['format']}")

    async def check(self, response):
        method = response.request.method.lower()
        path = response.request.url.path
        # Static routes such as /Items/Latest take precedence over /Items/{itemId}.
        for route in sorted(self.spec["paths"], key=lambda r: (r.count("{"), -len(r))):
            pattern = re.sub(r"\{[^}]+\}", r"[^/]+", route.replace(".", r"\."))
            if re.fullmatch(pattern, path, re.IGNORECASE):
                break
        else:
            raise AssertionError(f"Unknown Jellyfin path {path}")
        operation = self.spec["paths"][route][method]
        self.checked.add(operation["operationId"])
        status = str(response.status_code)
        expected = operation["responses"]
        assert status in expected, (method, route, status)
        await response.aread()
        if status == "204" or method == "head":
            assert not response.content
        elif response.headers.get("content-type", "").startswith("text/") and route in {
            "/System/Ping",
            "/Branding/Css",
            "/Branding/Css.css",
        }:
            # ASP.NET's string formatter serves the ping as literal text.
            if route == "/System/Ping":
                assert response.text == "Jellyfin Server"
        elif "application/json" in expected[status].get("content", {}):
            assert response.headers["content-type"].startswith("application/json"), route
            self.validate(
                response.json(), expected[status]["content"]["application/json"]["schema"], route
            )

    def report(self):
        print(f"Jellyfin {VERSION} checked {len(self.checked)} distinct OpenAPI operations")
        assert not self.errors, sorted(self.errors)
