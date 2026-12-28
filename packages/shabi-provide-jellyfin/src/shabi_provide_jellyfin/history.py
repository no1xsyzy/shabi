"""Single household playback profile. Jellyfin reports positions in 100 ns ticks."""

import asyncio
import json
from datetime import datetime
from time import time

from starlette.exceptions import HTTPException

from .catalogue import timestamp


def update_state(state, body):
    # Only writable profile fields. The URL determines the item, never the body.
    for key in ("IsFavorite", "Likes", "Played"):
        value = body.get(key.lower())
        if value is not None:
            if type(value) is not bool:
                raise HTTPException(400)
            state[key] = value
    for key, bound in [("PlaybackPositionTicks", 2**63), ("PlayCount", 2**31)]:
        value = body.get(key.lower())
        if value is not None:
            if type(value) is not int or not 0 <= value < bound:
                raise HTTPException(400)
            state[key] = value
    if (rating := body.get("rating")) is not None:
        if type(rating) not in (int, float) or not 0 <= rating <= 10:
            raise HTTPException(400)
        state["Rating"] = rating
    if (date := body.get("lastplayeddate")) is not None:
        try:
            parsed = datetime.fromisoformat(date)
            if parsed.tzinfo is None:
                raise ValueError
            state["LastPlayedDate"] = timestamp(parsed.timestamp())
        except (ValueError, TypeError, OSError, OverflowError) as exc:
            raise HTTPException(400) from exc
    elif body.get("playbackpositionticks") or body.get("played"):
        state["LastPlayedDate"] = timestamp(time())


class History:
    def __init__(self, storage):
        self.storage = storage
        self.lock = asyncio.Lock()
        self.data = json.loads(storage.read_state("jellyfin.progress") or b"{}")
        self.legacy = json.loads(storage.read_state("plex.progress") or b"{}")

    def state(self, cat, item):
        key = item["Id"]
        if key in self.data:
            return self.data[key].copy()
        old = self.legacy.get(cat.old_keys.get(key), {})
        if not old:
            return {}
        return {
            "Played": bool(old.get("viewCount")),
            "PlayCount": old.get("viewCount", 0),
            "PlaybackPositionTicks": old.get("viewOffset", 0) * 10000,
            "LastPlayedDate": timestamp(old.get("lastViewedAt", 0)),
        }

    def user_data(self, cat, item):
        key = item["Id"]
        state = {
            "Key": key,
            "ItemId": key,
            "PlaybackPositionTicks": 0,
            "Played": False,
            "IsFavorite": False,
            "PlayCount": 0,
        }
        state.update(self.state(cat, item))
        if item["IsFolder"]:
            media = [self.state(cat, leaf) for leaf in cat.descendants(key) if not leaf["IsFolder"]]
            remaining = sum(not v.get("Played") for v in media)
            state.update(UnplayedItemCount=remaining, Played=bool(media) and not remaining)
            if media:
                state["PlayedPercentage"] = 100 * (len(media) - remaining) / len(media)
        elif duration := item.get("RunTimeTicks"):
            state["PlayedPercentage"] = (
                100
                if state["Played"]
                else min(100, 100 * state["PlaybackPositionTicks"] / duration)
            )
        return state

    async def change(self, cat, item, action, body=None):
        async with self.lock:
            updated = self.data.copy()
            targets = [item]
            if item["IsFolder"] and action in {"played", "unplayed"}:
                targets = [x for x in cat.descendants(item["Id"]) if not x["IsFolder"]]
            for target in targets:
                state = self.state(cat, target)
                if action == "update":
                    update_state(state, body)
                elif action == "rating":
                    if body["likes"]:
                        state["Likes"] = body["likes"] == "true"
                    else:
                        state.pop("Likes", None)
                elif action in {"favorite", "unfavorite"}:
                    state["IsFavorite"] = action == "favorite"
                elif action == "unplayed":
                    state.update(Played=False, PlaybackPositionTicks=0, PlayCount=0)
                    state.pop("LastPlayedDate", None)
                else:
                    duration = target.get("RunTimeTicks", 0)
                    if body:
                        sid = body.get("mediasourceid")
                        duration = next(
                            (
                                s.get("RunTimeTicks", duration)
                                for s in target["MediaSources"]
                                if s["Id"] == sid
                            ),
                            duration,
                        )
                    position = (body or {}).get("positionticks") or 0
                    if type(position) is not int or not 0 <= position < 2**63:
                        raise HTTPException(400)
                    finished = action == "played" or (
                        action == "stopped"
                        and duration
                        and position >= 0.9 * duration
                        and not body.get("failed")
                    )
                    if finished:
                        state.update(
                            Played=True,
                            PlaybackPositionTicks=0,
                            PlayCount=max(1, state.get("PlayCount", 0)),
                        )
                    elif position:
                        state["PlaybackPositionTicks"] = min(duration or position, position)
                    else:
                        continue
                    state["LastPlayedDate"] = timestamp(time())
                updated[target["Id"]] = state
            if self.data != updated:
                await asyncio.to_thread(
                    self.storage.write_state, "jellyfin.progress", json.dumps(updated).encode()
                )
                self.data = updated
        return self.user_data(cat, item)
