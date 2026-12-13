#!/usr/bin/env python3
#@ jellyfin playback as discord rich presence

import os
import time
from typing import Optional, Tuple

import requests
from pypresence import ActivityType, Presence, StatusDisplayType

JELLYFIN_URL      = os.environ.get("JELLYFIN_URL", "https://jellyfin.elara.boo")
JELLYFIN_USERNAME = os.environ.get("JELLYFIN_USERNAME", "elara")
JELLYFIN_API_KEY_FILE = os.environ.get(
    "JELLYFIN_API_KEY_FILE", os.path.expanduser("~/.config/jellyfin-api-key")
)
TMDB_API_KEY_FILE = os.environ.get(
    "TMDB_API_KEY_FILE", os.path.expanduser("~/.config/tmdb-api-key")
)
# shared "Jellyfin" discord application used by the (now archived) jellyfin-rpc project
CLIENT_ID = os.environ.get("DRPC_CLIENT_ID", "1053747938519679018")
POLL_INTERVAL = 5

# seconds of timestamp drift tolerated before we bother resending an identical payload
TIMESTAMP_SLOP = 2
# resend an unchanged payload this often anyway, so presence self-heals
REFRESH_INTERVAL = 60

TICKS_PER_SECOND = 10_000_000
TMDB_API = "https://api.themoviedb.org/3"
TMDB_IMAGE = "https://image.tmdb.org/t/p/w500"

_tmdb_cache: dict = {}


def read_secret(path: str) -> str:
    with open(path) as f:
        return f.read().strip()


class DiscordLink:
    """presence connection that survives discord restarting under us"""

    def __init__(self, client_id: str):
        self.client_id = client_id
        self.rpc: Optional[Presence] = None
        self.last_payload: Optional[dict] = None
        self.last_sent = 0.0
        self._warned = False

    def _drop(self, reason: str):
        print(f"Lost Discord connection: {reason}", flush=True)
        if self.rpc is not None:
            try:
                self.rpc.close()
            except Exception:
                pass
        self.rpc = None
        self.last_payload = None
        self._warned = False

    def ensure(self) -> bool:
        if self.rpc is not None:
            return True
        # close() shuts the event loop down, so a reconnect needs a fresh client
        rpc = Presence(self.client_id)
        try:
            rpc.connect()
        except Exception as e:
            if not self._warned:
                print(f"Waiting for Discord: {e}", flush=True)
                self._warned = True
            return False
        self.rpc = rpc
        self.last_payload = None
        self._warned = False
        print("Connected to Discord.", flush=True)
        return True

    def _unchanged(self, payload: dict) -> bool:
        prev = self.last_payload
        if prev is None:
            return False
        if time.time() - self.last_sent >= REFRESH_INTERVAL:
            return False
        drifting = ("start", "end")
        if {k: v for k, v in prev.items() if k not in drifting} != {
            k: v for k, v in payload.items() if k not in drifting
        }:
            return False
        for key in drifting:
            if (key in prev) != (key in payload):
                return False
            if key in payload and abs(payload[key] - prev[key]) > TIMESTAMP_SLOP:
                return False
        return True

    def update(self, payload: dict):
        if not self.ensure():
            return
        if self._unchanged(payload):
            return
        try:
            self.rpc.update(**payload)
        except Exception as e:
            self._drop(str(e))
            return
        self.last_payload = payload
        self.last_sent = time.time()

    def clear(self):
        if self.rpc is None or self.last_payload is None:
            return
        try:
            self.rpc.clear()
        except Exception as e:
            self._drop(str(e))
            return
        self.last_payload = None


def fetch_tmdb_poster(media_type: str, title: str) -> Optional[str]:
    if media_type not in ("Episode", "Movie"):
        return None

    cache_key = (media_type, title)
    if cache_key in _tmdb_cache:
        return _tmdb_cache[cache_key]

    endpoint = "tv" if media_type == "Episode" else "movie"
    try:
        resp = requests.get(
            f"{TMDB_API}/search/{endpoint}",
            params={"api_key": TMDB_API_KEY, "query": title},
            timeout=10,
        )
        resp.raise_for_status()
        results = resp.json().get("results") or []
        poster_path = results[0].get("poster_path") if results else None
        poster_url = f"{TMDB_IMAGE}{poster_path}" if poster_path else None
    except Exception:
        poster_url = None

    _tmdb_cache[cache_key] = poster_url
    return poster_url


def get_now_playing(api_key: str) -> Optional[dict]:
    try:
        resp = requests.get(
            f"{JELLYFIN_URL}/Sessions",
            params={"api_key": api_key},
            timeout=5,
        )
        resp.raise_for_status()
        for session in resp.json():
            if session.get("UserName") != JELLYFIN_USERNAME:
                continue
            if "NowPlayingItem" in session:
                return session
        return None
    except requests.RequestException:
        return None


def describe(session: dict) -> Tuple[str, Optional[str], ActivityType, str]:
    item = session["NowPlayingItem"]
    media_type = item.get("Type")

    if media_type == "Episode":
        name = item.get("SeriesName") or item.get("Name")
        season = item.get("ParentIndexNumber")
        episode = item.get("IndexNumber")
        if season is not None and episode is not None:
            state = f"S{season:02d}E{episode:02d} - {item.get('Name')}"
        else:
            state = item.get("Name")
        return name, state, ActivityType.WATCHING, media_type

    if media_type == "Audio":
        name = item.get("Name")
        artists = item.get("Artists") or []
        state = ", ".join(artists) if artists else item.get("Album")
        return name, state, ActivityType.LISTENING, media_type

    name = item.get("Name")
    year = item.get("ProductionYear")
    state = str(year) if year else None
    return name, state, ActivityType.WATCHING, media_type


def timestamps(session: dict) -> Tuple[Optional[int], Optional[int]]:
    item = session["NowPlayingItem"]
    play_state = session.get("PlayState", {})

    position_ticks = play_state.get("PositionTicks") or 0
    runtime_ticks = item.get("RunTimeTicks")

    now = time.time()
    start = int(now - position_ticks / TICKS_PER_SECOND)
    end = int(start + runtime_ticks / TICKS_PER_SECOND) if runtime_ticks else None
    return start, end


def run():
    global TMDB_API_KEY
    api_key = read_secret(JELLYFIN_API_KEY_FILE)
    TMDB_API_KEY = read_secret(TMDB_API_KEY_FILE)

    link = DiscordLink(CLIENT_ID)
    link.ensure()
    print("Watching Jellyfin sessions...", flush=True)

    current_item_id: Optional[str] = None
    currently_paused = False

    while True:
        session = get_now_playing(api_key)

        if session is None:
            if current_item_id is not None:
                print("Stopped.", flush=True)
                current_item_id = None
                currently_paused = False
            link.clear()
            time.sleep(POLL_INTERVAL)
            continue

        item_id = session["NowPlayingItem"].get("Id")
        is_paused = session.get("PlayState", {}).get("IsPaused", False)

        if is_paused:
            if not currently_paused:
                currently_paused = True
                print("Paused.", flush=True)
            link.clear()
            time.sleep(POLL_INTERVAL)
            continue

        if currently_paused:
            currently_paused = False
            print("Resumed.", flush=True)

        name, state, activity_type, media_type = describe(session)

        if item_id != current_item_id:
            current_item_id = item_id
            print(f"Playing: {name}" + (f" - {state}" if state else ""), flush=True)

        poster = fetch_tmdb_poster(media_type, name)

        start, end = timestamps(session)
        payload = dict(
            activity_type=activity_type,
            status_display_type=StatusDisplayType.DETAILS,
            name=name,
            details=name,
            large_text=name,
        )
        if poster:
            payload["large_image"] = poster
        if state:
            payload["state"] = state
        if start and end:
            payload["start"] = start
            payload["end"] = end

        link.update(payload)

        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    run()
