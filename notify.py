"""Lil Kifu & Lil Nao: Twitch and TikTok notifications for Discord, run by GitHub Actions.

Each run asks Twitch which streamers in config.toml are live, then posts, updates or ends their
messages through a Discord webhook (Lil Kifu). About every 15 minutes it also checks the TikTok
accounts in config.toml and announces new posts through a second webhook (Lil Nao). What it has
seen is remembered in state.json, which the workflow commits back whenever it changes.

Needs TWITCH_CLIENT_ID, TWITCH_CLIENT_SECRET, DISCORD_WEBHOOK_URL and, for TikTok,
DISCORD_TIKTOK_WEBHOOK_URL in the environment (repository secrets on GitHub, or a .env file next
to this script for local test runs).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import ssl
import sys
import time
import tomllib
import traceback
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from pathlib import Path

ROOT = Path(__file__).resolve().parent

TWITCH_TOKEN_URL = "https://id.twitch.tv/oauth2/token"
TWITCH_REVOKE_URL = "https://id.twitch.tv/oauth2/revoke"
TWITCH_API = "https://api.twitch.tv/helix"
TIKTOK_PROFILE_URL = "https://www.tiktok.com/@{}"
TIKTOK_EMBED_URL = "https://www.tiktok.com/embed/@{}"
DISCORD_API = "https://discord.com/api/v10"
USER_AGENT = "DiscordBot (https://github.com, 1.0) LilKifu"
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/130.0 Safari/537.36")

TWITCH_PURPLE = 0x9146FF
ENDED_GRAY = 0x57606A                # border colour of the "ended" embeds in the reference screenshot
TIKTOK_RED = 0xDB4263                # border colour of the TikTok embed in the reference screenshot
MISSES_TO_END = 2                    # checks in a row a stream must be missing before it counts as ended
RESTART_GAP = timedelta(minutes=10)  # a new stream this soon after the last one keeps the same message
TIKTOK_EVERY = 15                    # minutes between TikTok checks; TikTok blocks clients that ask often
LIST_KEEP = 20                       # newest videos looked at per TikTok account
SEEN_KEEP = 60                       # video ids remembered per TikTok account (must stay above LIST_KEEP)
MAX_POSTS_PER_CHECK = 3              # never flood the channel, e.g. after a long outage
TIKTOK_PAUSE = 3                     # seconds before each request to TikTok's embed pages
TIKTOK_BUDGET = 150                  # seconds a TikTok check may take: the whole job gets 5 minutes
MAX_NEW_AGE = timedelta(days=2)      # an older video that wasn't seen before (a pinned one) isn't new
ALARM_AFTER = timedelta(hours=3)     # this long without a readable video list fails one run (email)
# A new video has hardly any views yet, so its post is updated this long after posting.
STATS_REFRESH = (timedelta(hours=1), timedelta(hours=3), timedelta(hours=6), timedelta(hours=24))
KEEPALIVE = timedelta(days=25)       # commit at least this often; GitHub pauses idle schedules after 60 days
UNKNOWN_WEBHOOK, UNKNOWN_MESSAGE = 10015, 10008  # Discord error codes

_LOGIN_RE = re.compile(r"[A-Za-z0-9_]{1,25}")
_TIKTOK_RE = re.compile(r"[A-Za-z0-9_.]{2,24}")
_WEBHOOK_RE = re.compile(
    r"https://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/api(?:/v\d+)?/webhooks/(\d+)/([\w-]+)/?")


class ConfigError(Exception):
    """Something the repository owner has to fix: settings or secrets."""


class TikTokError(Exception):
    """A TikTok profile couldn't be read."""


class HttpError(Exception):
    def __init__(self, status: int, body: str, url: str) -> None:
        super().__init__(f"HTTP {status} from {url}: {body[:300]}")
        self.status = status
        self.body = body

    @property
    def discord_code(self) -> int | None:
        try:
            return json.loads(self.body).get("code")
        except (ValueError, AttributeError):
            return None


# --- HTTP ---------------------------------------------------------------------------------------

def http(method: str, url: str, *, headers: dict | None = None, form: dict | None = None,
         json_body: dict | None = None, text: bool = False):
    """Send a request and return the decoded JSON (or the text). Waits out short 429s."""
    headers = {"User-Agent": USER_AGENT, **(headers or {})}
    data = None
    if json_body is not None:
        data = json.dumps(json_body).encode()
        headers["Content-Type"] = "application/json"
    elif form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    for attempt in range(3):
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                raw = response.read()
            if text:
                return raw.decode("utf-8", errors="replace")
            return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            try:
                body = e.read().decode(errors="replace")
            except (HTTPException, OSError):  # the error page itself was cut off: the status code still counts
                body = ""
            wait = _retry_after(e, body)
            if e.code == 429 and wait is not None and wait <= 10 and attempt < 2:
                time.sleep(wait)
                continue
            raise HttpError(e.code, body, _redact(url)) from None
        except (HTTPException, ConnectionError, ssl.SSLError) as e:  # dropped or cut off: an outage, like a timeout
            raise urllib.error.URLError(f"{type(e).__name__}: {e}") from None
    raise AssertionError("unreachable")


def _retry_after(error: urllib.error.HTTPError, body: str) -> float | None:
    try:
        return float(json.loads(body)["retry_after"])
    except (ValueError, KeyError, TypeError):
        pass
    try:
        return float(error.headers["Retry-After"])
    except (KeyError, TypeError, ValueError):
        return None


def _redact(url: str) -> str:
    """Never print a webhook token: Actions logs of public repositories are public."""
    return re.sub(r"(/webhooks/\d+/)[^/?]+", r"\1***", url)


# --- Twitch, TikTok and Discord -----------------------------------------------------------------

class Twitch:
    def __init__(self, client_id: str, client_secret: str) -> None:
        self.client_id = client_id
        body = http("POST", TWITCH_TOKEN_URL, form={
            "client_id": client_id, "client_secret": client_secret, "grant_type": "client_credentials"})
        self.token = body["access_token"]

    def _get(self, path: str, params: list[tuple[str, str]]) -> list[dict]:
        url = f"{TWITCH_API}/{path}?{urllib.parse.urlencode(params)}"
        body = http("GET", url, headers={"Client-Id": self.client_id, "Authorization": f"Bearer {self.token}"})
        return body.get("data") or []

    def users(self, logins: list[str]) -> dict[str, dict]:
        logins = sorted(set(logins))
        found = {}
        for start in range(0, len(logins), 100):
            for user in self._get("users", [("login", login) for login in logins[start:start + 100]]):
                found[user["login"]] = user
        return found

    def streams(self, user_ids: set[str]) -> dict[str, dict]:
        """Streams that are live right now, by user id. Offline users are simply missing."""
        ids = sorted(user_ids)
        live = {}
        for start in range(0, len(ids), 100):
            params = [("user_id", user_id) for user_id in ids[start:start + 100]] + [("type", "live"), ("first", "100")]
            for stream in self._get("streams", params):
                live[stream["user_id"]] = stream
        return live

    def stream_end(self, user_id: str, stream_id: str) -> datetime | None:
        """When a finished stream ended, read from its VOD (only works if the streamer keeps VODs)."""
        for video in self._get("videos", [("user_id", user_id), ("type", "archive"), ("first", "5")]):
            if video.get("stream_id") == stream_id:
                return parse_time(video["created_at"]) + parse_duration(video["duration"])
        return None

    def close(self) -> None:
        """Revoke this run's app token, so tokens don't pile up across thousands of runs."""
        try:
            http("POST", TWITCH_REVOKE_URL, form={"client_id": self.client_id, "token": self.token})
        except (HttpError, urllib.error.URLError, TimeoutError):
            pass


def tiktok_embed_videos(handle: str) -> list[dict]:
    """Recent public videos of a TikTok account, newest first, from TikTok's creator-profile embed.

    That is the card websites show when they embed a creator: up to three pinned posts and about
    the ten newest. Its data isn't a documented API, so anything unexpected is an error, never "no
    videos". A TikTok video id carries its upload time in the upper 32 bits.
    """
    time.sleep(TIKTOK_PAUSE)
    html = http("GET", TIKTOK_EMBED_URL.format(handle), text=True,
                headers={"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"})
    found = re.search(r'<script id="__FRONTITY_CONNECT_STATE__"[^>]*>(.*?)</script>', html, re.S)
    if not found:
        raise TikTokError("TikTok's embed page has no video data (blocked or changed?)")
    try:
        page = json.loads(found[1])["source"]["data"][f"/embed/@{handle}"]
        owner, items = page["userInfo"]["uniqueId"], page["videoList"]
    except (ValueError, KeyError, TypeError) as e:
        raise TikTokError(f"TikTok's embed data changed or reports an error ({type(e).__name__}: {e})") from None
    if page.get("isError") or str(owner).lower() != handle.lower() or not isinstance(items, list):
        raise TikTokError("TikTok's embed page reports an error, another account or no video list")
    videos, listed = [], set()
    for item in items:
        video_id = str(item.get("id", "")) if isinstance(item, dict) else ""
        if (not video_id.isdigit() or video_id in listed or item.get("privateItem")
                or str(item.get("authorUniqueId", "")).lower() != handle.lower()):
            continue  # private, someone else's, unreadable, or already listed (pinned and among the newest)
        listed.add(video_id)
        kind = "video" if item.get("playAddr") else "photo"  # photo posts have no video file
        video = {"id": video_id, "created": int(video_id) >> 32, "caption": str(item.get("desc") or "").strip(),
                 "url": f"https://www.tiktok.com/@{handle}/{kind}/{video_id}"}
        if cover := item.get("coverUrl") or item.get("originCoverUrl"):  # the origin one can be a black first frame
            video["cover"] = str(cover)
        if isinstance(item.get("playCount"), int):
            video["stats"] = {"views": item["playCount"]}
        videos.append(video)
    return sorted(videos, key=lambda video: int(video["id"]), reverse=True)


def tiktok_profile(handle: str) -> dict:
    """Video count and avatar from a public TikTok profile page.

    TikTok hides the list of videos from data-centre IPs such as GitHub's, but the profile page
    still carries the account's stats, so a growing video count is how new posts are spotted.
    """
    html = http("GET", TIKTOK_PROFILE_URL.format(handle), text=True,
                headers={"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"})
    match = re.search(r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', html, re.S)
    if not match:
        raise TikTokError("the profile page has no data (TikTok changed it or blocked the request)")
    detail = json.loads(match.group(1)).get("__DEFAULT_SCOPE__", {}).get("webapp.user-detail") or {}
    if detail.get("statusCode") != 0:
        raise TikTokError(f"TikTok answered with status {detail.get('statusCode')} (account missing or private?)")
    user, stats = detail["userInfo"]["user"], detail["userInfo"]["stats"]
    return {
        "video_count": int(stats["videoCount"]),
        "avatar": user.get("avatarLarger") or user.get("avatarMedium") or "",
    }


class Webhook:
    def __init__(self, url: str, secret_name: str = "DISCORD_WEBHOOK_URL") -> None:
        url = _clean_webhook_url(url)
        match = _WEBHOOK_RE.fullmatch(url)
        if not match:
            raise ConfigError(f"{secret_name} is not a Discord webhook URL: {_webhook_hint(url)}. Copy it again "
                              "from Discord (channel settings > Integrations > Webhooks > Copy Webhook URL)")
        self.secret_name = secret_name
        self.base = f"{DISCORD_API}/webhooks/{match[1]}/{match[2]}"

    def send(self, payload: dict) -> str:
        return http("POST", f"{self.base}?wait=true&with_components=true", json_body=payload)["id"]

    def edit(self, message_id: str, payload: dict) -> None:
        http("PATCH", f"{self.base}/messages/{message_id}?with_components=true", json_body=payload)


def _clean_webhook_url(raw: str) -> str:
    """Forgive common paste mistakes: quotes, a leading NAME=, a query string."""
    url = raw.strip().strip("\"'").strip()
    if "=" in url.split("://", 1)[0]:
        url = url.split("=", 1)[1].strip().strip("\"'").strip()
    return url.split("?", 1)[0].split("#", 1)[0]


def _webhook_hint(url: str) -> str:
    """Say what is wrong without ever echoing the secret itself."""
    if not url:
        return "it is empty"
    if any(char.isspace() for char in url):
        return "it contains spaces or line breaks"
    if not url.startswith("https://"):
        return "it doesn't start with https://"
    if "/api/webhooks/" not in url and "/api/v" not in url:
        return "it isn't a webhook link (those contain /api/webhooks/)"
    return "the part after /api/webhooks/ should be <number>/<token>"


# --- Settings and state -------------------------------------------------------------------------

@dataclass(frozen=True)
class TikTokConfig:
    accounts: tuple[str, ...] = ()  # spelled as in config.toml; that spelling is shown in Discord
    ping: str = ""
    name: str = ""
    avatar_url: str = ""
    api: str = ""  # the panel Worker, which reads TikTok's official API for connected accounts


@dataclass(frozen=True)
class Config:
    streamers: tuple[str, ...]
    ping: str = ""           # "", "everyone" or a role id
    name: str = ""           # overrides the webhook's name when set
    avatar_url: str = ""     # overrides the webhook's avatar when set
    watch_button: bool = True
    tiktok: TikTokConfig = field(default_factory=TikTokConfig)


def parse_login(text: str) -> str | None:
    """Turn 'Name', '@Name' or 'https://twitch.tv/Name' into a login, or None if it can't be one."""
    text = text.strip()
    match = re.search(r"twitch\.tv/(?:popout/)?([A-Za-z0-9_]+)", text, re.IGNORECASE)
    if match:
        text = match.group(1)
    text = text.lstrip("@")
    return text.lower() if _LOGIN_RE.fullmatch(text) else None


def parse_tiktok(text: str) -> str | None:
    """Turn 'Name', '@Name' or a tiktok.com/@Name link into a handle, keeping its spelling."""
    text = text.strip()
    match = re.search(r"tiktok\.com/@([A-Za-z0-9_.]+)", text, re.IGNORECASE)
    if match:
        text = match.group(1)
    text = text.lstrip("@")
    return text if _TIKTOK_RE.fullmatch(text) else None


def _parse_ping(value: object, section: str) -> str:
    ping = re.sub(r"[<@&>\s]", "", str(value or "")).lower()
    if ping not in ("", "everyone") and not ping.isdigit():
        raise ConfigError(f'config.toml [{section}]: ping must be "", "everyone" or a role ID')
    return ping


def load_config(path: Path | None = None) -> Config:
    path = path or ROOT / "config.toml"
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"config.toml has a syntax error: {e}") from None
    twitch = raw.get("twitch", raw)  # older files kept the Twitch settings at the top level
    streamers: list[str] = []
    for item in twitch.get("streamers", []):
        login = parse_login(str(item))
        if login is None:
            raise ConfigError(f"config.toml: {item!r} is not a Twitch username")
        if login not in streamers:
            streamers.append(login)

    tiktok = raw.get("tiktok", {})
    accounts: list[str] = []
    for item in tiktok.get("accounts", []):
        handle = parse_tiktok(str(item))
        if handle is None:
            raise ConfigError(f"config.toml: {item!r} is not a TikTok username")
        if handle.lower() not in {account.lower() for account in accounts}:
            accounts.append(handle)

    return Config(
        streamers=tuple(streamers),
        ping=_parse_ping(twitch.get("ping"), "twitch"),
        name=str(twitch.get("name", "")).strip()[:80],
        avatar_url=str(twitch.get("avatar_url", "")).strip(),
        watch_button=bool(twitch.get("watch_button", True)),
        tiktok=TikTokConfig(
            accounts=tuple(accounts),
            ping=_parse_ping(tiktok.get("ping"), "tiktok"),
            name=str(tiktok.get("name", "")).strip()[:80],
            avatar_url=str(tiktok.get("avatar_url", "")).strip(),
            api=str(tiktok.get("api", "")).strip().rstrip("/"),
        ),
    )


def load_state(path: Path) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        state = {}
    state.setdefault("streams", {})
    return state


def save_state(state: dict, path: Path) -> bool:
    """Write state.json. False if nothing changed, so there is nothing to commit."""
    text = json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.write_text(text, encoding="utf-8")
    return True


def parse_time(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_duration(text: str) -> timedelta:
    """Twitch VOD durations look like '3h8m33s'."""
    match = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", text or "")
    if not text or not match:
        raise ValueError(f"unexpected duration {text!r}")
    hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return timedelta(hours=hours, minutes=minutes, seconds=seconds)


# --- What the messages look like ----------------------------------------------------------------

def escape(text: str) -> str:
    """Show text as typed: no bold/italics, quotes or [masked](links) from names, titles or captions."""
    return re.sub(r"([\\*_~`|>\[\]])", r"\\\1", text)


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def channel_url(login: str) -> str:
    return f"https://www.twitch.tv/{login}"


def ping_text(ping: str) -> str:
    if not ping:
        return ""
    return "@everyone" if ping == "everyone" else f"<@&{ping}>"


def allowed_mentions(ping: str) -> dict:
    """Only the configured ping may notify anyone; names or titles can never trigger a mention."""
    if ping == "everyone":
        return {"parse": ["everyone"]}
    if ping:
        return {"parse": [], "roles": [ping]}
    return {"parse": []}


def _link_button(label: str, url: str) -> list[dict]:
    return [{"type": 1, "components": [{"type": 2, "style": 5, "label": label, "url": url}]}]


def live_embed(stream: dict, started_at: str, profile: str, now: datetime) -> dict:
    name, login = stream["user_name"], stream["user_login"]
    embed = {
        "author": {"name": _cut(f"{name} is live on Twitch", 256), "url": channel_url(login)},
        "title": _cut((stream.get("title") or "").strip() or "Untitled stream", 256),
        "url": channel_url(login),
        "color": TWITCH_PURPLE,
        "timestamp": started_at,
    }
    if stream.get("game_name"):
        embed["description"] = f"Playing **{escape(stream['game_name'])}**"
    if profile:
        embed["thumbnail"] = {"url": profile}
    if stream.get("thumbnail_url"):
        # The query string makes Discord fetch a fresh preview instead of a cached one.
        preview = stream["thumbnail_url"].replace("{width}", "1280").replace("{height}", "720")
        embed["image"] = {"url": f"{preview}?t={int(now.timestamp())}"}
    return embed


def live_message(config: Config, stream: dict, profile: str, now: datetime) -> dict:
    text = f"**{escape(stream['user_name'])}** is live on Twitch!"
    payload = {
        "content": f"{ping_text(config.ping)} {text}" if config.ping else text,
        "embeds": [live_embed(stream, stream["started_at"], profile, now)],
        "allowed_mentions": allowed_mentions(config.ping),
    }
    if config.watch_button:
        payload["components"] = _link_button("Watch Stream", channel_url(stream["user_login"]))
    if config.name:
        payload["username"] = config.name
    if config.avatar_url:
        payload["avatar_url"] = config.avatar_url
    return payload


def ended_message(name: str, login: str, ended_at: datetime) -> dict:
    return {
        "content": f"**{escape(name)}** was live. The stream has ended.",
        "embeds": [{
            "author": {"name": _cut(f"{name} was live on Twitch", 256)},
            "title": "Stream ended",
            "url": channel_url(login),
            "description": f"{escape(name)}'s stream has ended.",
            "color": ENDED_GRAY,
            "timestamp": iso(ended_at),
        }],
        "components": [],
        "allowed_mentions": {"parse": []},
    }


def tiktok_message(config: TikTokConfig, account: str, avatar: str, new_posts: int) -> dict:
    """Without TikTok's official API: only that something was uploaded, with the profile picture."""
    what = "a new TikTok" if new_posts == 1 else f"{new_posts} new TikToks"
    embed = {"title": _cut(f"{account} uploaded {what}!", 256), "color": TIKTOK_RED}
    if avatar:
        embed["thumbnail"] = {"url": avatar}
    return _tiktok_payload(config, embed, TIKTOK_PROFILE_URL.format(account.lower()))


def tiktok_video_message(config: TikTokConfig, account: str, video: dict) -> dict:
    """The video's caption, cover, counts, upload time and a direct link."""
    return _tiktok_payload(config, tiktok_video_embed(account, video),
                           video.get("url") or TIKTOK_PROFILE_URL.format(account.lower()))


def tiktok_video_embed(account: str, video: dict) -> dict:
    embed = {"title": _cut(f"{account} uploaded a new TikTok!", 256), "color": TIKTOK_RED}
    caption = (video.get("caption") or "").strip()
    if caption:
        embed["description"] = _cut(escape(caption), 4096)
    if video.get("cover"):
        embed["image"] = {"url": video["cover"]}  # full width under the caption, not the small corner thumbnail
    stats = video.get("stats") or {}
    if "likes" in stats or "comments" in stats:  # shown under the cover
        embed["footer"] = {"text": f"❤️ {compact(stats.get('likes', 0))} · 💬 {compact(stats.get('comments', 0))}"}
    elif stats.get("views"):  # all TikTok's embed has; no footer rather than a misleading 0
        embed["footer"] = {"text": f"▶️ {compact(stats['views'])} view{'' if stats['views'] == 1 else 's'}"}
    if video.get("created"):  # Discord shows it next to the footer, in each reader's own time zone
        embed["timestamp"] = iso(datetime.fromtimestamp(video["created"], timezone.utc))
    return embed


def compact(number: int) -> str:
    """1234 -> 1.2K, 1500000 -> 1.5M"""
    for size, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if number >= size:
            return f"{number / size:.1f}".rstrip("0").rstrip(".") + suffix
    return str(number)


def _tiktok_payload(config: TikTokConfig, embed: dict, link: str) -> dict:
    payload = {
        "embeds": [embed],
        "components": _link_button("View on TikTok", link),
        "allowed_mentions": allowed_mentions(config.ping),
    }
    if config.ping:
        payload["content"] = ping_text(config.ping)
    if config.name:
        payload["username"] = config.name
    if config.avatar_url:
        payload["avatar_url"] = config.avatar_url
    return payload


# --- Twitch check -------------------------------------------------------------------------------

def check(config: Config, state: dict, twitch: Twitch, webhook: Webhook, now: datetime) -> list[str]:
    """Compare who is live with state.json and update Discord. Returns a line per visible change."""
    changes: list[str] = []
    entries: dict[str, dict] = state["streams"]
    users = twitch.users(list(config.streamers)) if config.streamers else {}
    for login in config.streamers:
        if login not in users:
            warn(f"There's no Twitch user called {login!r} (check config.toml)")
    tracked = {user["id"]: user for user in users.values()}
    ids = set(tracked) | set(entries)  # removed streamers stay watched until their live message is ended
    live = twitch.streams(ids) if ids else {}

    for user_id in sorted(ids):
        stream, entry, user = live.get(user_id), entries.get(user_id), tracked.get(user_id)
        name = (stream or {}).get("user_name") or (entry or {}).get("name") or (user or {}).get("display_name")
        try:
            if stream is None:
                if entry is not None:
                    # Twitch hiccups and stream crashes make streams vanish briefly; wait for a second miss.
                    entry["misses"] = entry.get("misses", 0) + 1
                    entry["missing_since"] = entry.get("missing_since") or iso(now)
                    if entry["misses"] >= MISSES_TO_END:
                        end_message(twitch, webhook, user_id, entry, now)
                        del entries[user_id]
                        changes.append(f"{name}'s stream ended")
            elif entry is None:
                if user is not None:
                    entries[user_id] = post_message(config, webhook, stream, user, now)
                    changes.append(f"{name} went live")
            elif stream["id"] == entry["stream_id"] or is_restart(twitch, user_id, entry, stream):
                if update_message(webhook, entry, stream, now):
                    changes.append(f"{name} changed title or game")
            else:
                end_message(twitch, webhook, user_id, entry, now)
                del entries[user_id]
                changes.append(f"{name}'s stream ended")
                if user is not None:
                    entries[user_id] = post_message(config, webhook, stream, user, now)
                    changes.append(f"{name} went live")
        except HttpError as e:
            _raise_if_webhook_gone(e, webhook)
            warn(f"{name}: {e} (trying again next run)")
        except (urllib.error.URLError, TimeoutError) as e:
            warn(f"{name}: {e} (trying again next run)")
    return changes


def post_message(config: Config, webhook: Webhook, stream: dict, user: dict, now: datetime) -> dict:
    profile = user.get("profile_image_url") or ""
    payload = live_message(config, stream, profile, now)
    try:
        message_id = webhook.send(payload)
    except HttpError as e:
        if e.status != 400 or "components" not in payload:
            raise
        warn("Discord refused the Watch Stream button; posting without it")
        del payload["components"]
        message_id = webhook.send(payload)
    return {
        "message_id": message_id,
        "stream_id": stream["id"],
        "login": stream["user_login"],
        "name": stream["user_name"],
        "title": stream.get("title") or "",
        "game": stream.get("game_name") or "",
        "profile": profile,
        "started_at": stream["started_at"],
        "misses": 0,
        "missing_since": None,
    }


def update_message(webhook: Webhook, entry: dict, stream: dict, now: datetime) -> bool:
    """Keep a live message in sync with the stream. True if the message was edited."""
    current = (stream.get("title") or "", stream.get("game_name") or "", stream["user_name"])
    changed = current != (entry["title"], entry["game"], entry["name"])
    if changed and entry.get("message_id"):
        try:
            webhook.edit(entry["message_id"], {"embeds": [live_embed(stream, entry["started_at"], entry["profile"], now)]})
        except HttpError as e:
            if e.discord_code != UNKNOWN_MESSAGE:
                raise
            entry["message_id"] = None  # someone deleted it: leave the stream alone until it ends
    entry.update(stream_id=stream["id"], login=stream["user_login"], name=current[2], title=current[0],
                 game=current[1], misses=0, missing_since=None)
    return changed


def end_message(twitch: Twitch, webhook: Webhook, user_id: str, entry: dict, now: datetime) -> None:
    ended_at = _stream_end(twitch, user_id, entry["stream_id"])
    if ended_at is None:
        ended_at = parse_time(entry["missing_since"]) if entry.get("missing_since") else now
    if entry.get("message_id"):
        try:
            webhook.edit(entry["message_id"], ended_message(entry["name"], entry["login"], ended_at))
        except HttpError as e:
            if e.discord_code != UNKNOWN_MESSAGE:
                raise


def is_restart(twitch: Twitch, user_id: str, entry: dict, stream: dict) -> bool:
    """A new stream id: a quick restart keeps the old message, a later new stream gets a new one."""
    if entry.get("misses"):
        return True  # it was gone for a check, so this is the reconnect
    old_end = _stream_end(twitch, user_id, entry["stream_id"])
    return old_end is None or parse_time(stream["started_at"]) - old_end <= RESTART_GAP


def _stream_end(twitch: Twitch, user_id: str, stream_id: str) -> datetime | None:
    try:
        return twitch.stream_end(user_id, stream_id)
    except (HttpError, urllib.error.URLError, TimeoutError, ValueError, KeyError):
        return None


def _raise_if_webhook_gone(error: HttpError, webhook: Webhook) -> None:
    if error.discord_code == UNKNOWN_WEBHOOK or error.status == 401:
        raise ConfigError(f"Discord doesn't accept the webhook anymore. Create a new one and update the "
                          f"{webhook.secret_name} secret") from None


# --- TikTok check -------------------------------------------------------------------------------

def tiktok_due(now: datetime) -> bool:
    """TikTok is looked at during the first five minutes of every quarter hour."""
    return now.minute % TIKTOK_EVERY < 5


def tiktok_videos(api: str, handle: str) -> list[dict] | None:
    """Latest videos from the panel Worker, or None when the account isn't connected to TikTok's API."""
    try:
        body = http("GET", f"{api}/tiktok/videos?{urllib.parse.urlencode({'account': handle})}")
    except HttpError as e:
        if e.status == 404:
            return None
        raise
    return body.get("videos") or []


def announce_videos(config: TikTokConfig, entry: dict, account: str, videos: list[dict], webhook: Webhook,
                    details=None, now: datetime | None = None) -> list[str]:
    """Post the videos that weren't there last time. The first look only remembers what is there.

    details(video) fills in what the list lacks; it returns None for a video that turns out to
    belong to another account. With now, a video older than MAX_NEW_AGE is never new (a pinned old
    one, say), and posts with counts are remembered so refresh_tiktok_stats can update them later.
    """
    entry.pop("video_count", None)  # if this source goes away, counting starts fresh instead of re-announcing
    counting_since = entry.pop("counting_since", None)
    videos = videos[:LIST_KEEP]  # newest first; a long page would otherwise outgrow what is remembered
    ids = [video["id"] for video in videos]
    seen = entry.get("seen")
    if seen is None:
        entry["seen"] = ids[:SEEN_KEEP]
        entry.pop("lite_announced_at", None)
        return []
    new = sorted((video for video in videos if video["id"] not in seen), key=lambda video: video.get("created") or 0)
    lite_announced_at = entry.pop("lite_announced_at", None)
    if lite_announced_at:  # uploads from when counting began until then were already announced (briefly)
        start = parse_time(counting_since).timestamp() if counting_since else float("-inf")
        cutoff = parse_time(lite_announced_at).timestamp()
        new = [video for video in new if not start < (video.get("created") or 0) <= cutoff]
    if now is not None:
        too_old = (now - MAX_NEW_AGE).timestamp()
        for video in [video for video in new if video.get("created") and video["created"] < too_old]:
            warn(f"TikTok @{account}: not announcing video {video['id']}, it is more than "
                 f"{MAX_NEW_AGE.days} days old (pinned again?)")
            new.remove(video)
    unsettled = {video["id"] for video in new}  # ids not posted yet; they stay unseen so a later check retries
    changes: list[str] = []
    try:
        chosen = []
        for video in reversed(new):  # newest first, until enough of the account's own videos are found
            if len(chosen) == MAX_POSTS_PER_CHECK:
                break
            if details is None:
                chosen.append(video)
                continue
            try:
                described = details(video)
            except (HttpError, urllib.error.URLError, TimeoutError, ValueError) as e:
                warn(f"TikTok @{account}: {e} (trying again later)")
                continue
            if described:
                chosen.append(described)
            else:  # the one way a new video goes unposted, so it always leaves a trace in the log
                warn(f"TikTok @{account}: skipping video {video['id']}, it belongs to another account")
                unsettled.discard(video["id"])
        if len(chosen) == MAX_POSTS_PER_CHECK:  # older extras, never looked at, count as seen without a post
            oldest_chosen = min(video.get("created") or 0 for video in chosen)
            unsettled -= {video["id"] for video in new if (video.get("created") or 0) < oldest_chosen}
        for video in reversed(chosen):  # oldest first, so the channel reads in upload order
            try:
                message_id = webhook.send(tiktok_video_message(config, account, video))
            except HttpError as e:
                _raise_if_webhook_gone(e, webhook)
                warn(f"TikTok @{account}: {e} (trying again later)")
                continue
            except (urllib.error.URLError, TimeoutError) as e:
                warn(f"TikTok @{account}: {e} (trying again later)")
                continue
            unsettled.discard(video["id"])  # remembered at once, even if something fails after this
            changes.append(f"{account} uploaded a new TikTok")
            if now is not None and video.get("stats"):
                entry.setdefault("posted", []).append({"id": video["id"], "message_id": message_id,
                                                       "posted_at": iso(now), "stats": video["stats"], "refreshes": 0})
    finally:
        updated = ([i for i in ids if i not in unsettled] + [i for i in seen if i not in ids])[:SEEN_KEEP]
        if set(updated) != set(seen):  # the same ids in another order (an older copy of the list) aren't worth a commit
            entry["seen"] = updated
    return changes


def refresh_tiktok_stats(entry: dict, account: str, videos: list[dict], webhook: Webhook, now: datetime,
                         details) -> None:
    """Update the counts (and the expiring cover link) of recent posts 1, 3, 6 and 24 hours after posting."""
    listed = {video["id"]: video for video in videos}
    following = []
    for post in entry.get("posted", []):
        done, age = post.get("refreshes", 0), now - parse_time(post["posted_at"])
        if done >= len(STATS_REFRESH) or age > STATS_REFRESH[-1] + timedelta(hours=6):
            continue  # all updates done, or the video stayed off the page: stop following it
        following.append(post)
        video = listed.get(post["id"])
        if age < STATS_REFRESH[done] or not video or not video.get("stats"):
            continue
        if not set(post.get("stats") or {}) <= set(video["stats"]):
            following.pop()  # posted with counts this list doesn't have (an older source): leave it as it is
            continue
        if video["stats"] != post.get("stats"):
            try:
                described = details(video)  # fresh caption, cover link (TikTok's links expire) and post link
            except (HttpError, urllib.error.URLError, TimeoutError, ValueError) as e:
                warn(f"TikTok @{account}: couldn't refresh the counts ({e}); trying again later")
                continue
            if not described:
                continue
            try:
                webhook.edit(post["message_id"], {"embeds": [tiktok_video_embed(account, described)]})
            except HttpError as e:
                if e.discord_code == UNKNOWN_MESSAGE:
                    following.pop()  # someone deleted the post
                    continue
                _raise_if_webhook_gone(e, webhook)
                warn(f"TikTok @{account}: couldn't refresh the counts ({e}); trying again later")
                continue
            except (urllib.error.URLError, TimeoutError) as e:  # Discord didn't answer: not worth failing the run
                warn(f"TikTok @{account}: couldn't refresh the counts ({e}); trying again later")
                continue
            post["stats"] = video["stats"]
        post["refreshes"] = done + 1
    if following:
        entry["posted"] = following
    else:
        entry.pop("posted", None)


def check_tiktok(config: TikTokConfig, state: dict, webhook: Webhook, now: datetime, *,
                 force: bool = False, fetch=tiktok_profile, fetch_videos=tiktok_videos,
                 list_videos=tiktok_embed_videos, details=None) -> list[str]:
    """Announce new TikTok posts. Accounts are looked at about every TIKTOK_EVERY minutes.

    New videos come from TikTok's creator-profile embed, so each post shows the caption, cover,
    views, upload time and a direct link. Accounts connected to TikTok's official API (optional,
    through the panel Worker) use that instead. If neither works, the video count on the public
    profile page still tells that something new was uploaded, and after ALARM_AFTER of nothing but
    that, one run fails so that GitHub emails the owner.
    """
    entries: dict[str, dict] = state.setdefault("tiktok", {})
    wanted = {account.lower(): account for account in config.accounts}
    for handle in list(entries):
        if handle not in wanted:
            del entries[handle]
    due = force or tiktok_due(now)
    changes: list[str] = []
    unexpected = None
    lists_read = lists_empty = lists_unreadable = 0
    order = list(wanted)
    if due and (resume := state.pop("tiktok_resume", None)) in wanted:  # the last check ran out of time there
        order = order[order.index(resume):] + order[:order.index(resume)]
    started = time.monotonic()
    for position, handle in enumerate(order):
        account = wanted[handle]
        if not due and handle in entries:
            continue
        if time.monotonic() - started > TIKTOK_BUDGET:
            if due:  # between the quarter hours only new accounts are looked at, and the next check does that anyway
                state["tiktok_resume"] = handle
            warn("TikTok is slow right now, so the next check starts with the accounts not looked at: "
                 + ", ".join("@" + skipped for skipped in order[position:] if due or skipped not in entries))
            break
        if config.api:
            try:
                videos = fetch_videos(config.api, handle)
            except (HttpError, urllib.error.URLError, TimeoutError, ValueError) as e:
                warn(f"TikTok @{handle}: the official API isn't answering ({e}); counting videos instead")
                videos = None
            if videos is not None:
                changes += announce_videos(config, entries.setdefault(handle, {}), account, videos, webhook)
                continue
        try:
            listed = list_videos(handle)
            known = entries.get(handle, {})
            if not listed and (known.get("seen") != [] or "lite_announced_at" in known):
                # Only an account known to have no videos may list none, and not after its count went up.
                raise TikTokError("it lists no videos (hidden from this IP?)")
        except (HttpError, urllib.error.URLError, TimeoutError, TikTokError, ValueError) as e:
            lists_unreadable += 1
            warn(f"TikTok @{handle}: the video list can't be read ({e}); counting videos instead")
        else:
            if listed:
                lists_read += 1
            else:
                lists_empty += 1
            describe = (lambda video, handle=handle: details(handle, video)) if details else None
            entry = entries.setdefault(handle, {})
            try:
                refresh_tiktok_stats(entry, account, listed, webhook, now, describe or (lambda video: video))
                changes += announce_videos(config, entry, account, listed, webhook, details=describe, now=now)
            except ConfigError:
                raise
            except Exception as e:  # noqa: BLE001 - one odd video must not cost the other accounts their check
                unexpected = unexpected or e
            continue
        try:
            profile = fetch(handle)
        except (HttpError, urllib.error.URLError, TimeoutError, TikTokError, ValueError, KeyError) as e:
            warn(f"TikTok @{handle}: {e} (trying again later)")
            continue
        entry = entries.setdefault(handle, {})  # keeps "seen" and "posted" for when the video list comes back
        if "seen" not in entry and profile["video_count"] == 0:  # the profile agrees there is nothing yet: its
            entry["seen"] = []  # empty list can be trusted, and its first upload is announced as new
        if "video_count" not in entry:  # first count: remember where it stands, announce nothing
            entry["video_count"] = profile["video_count"]
            if "seen" in entry:  # the short notices announce uploads after this count, not the ones in it
                entry["counting_since"] = iso(now + timedelta(seconds=time.monotonic() - started))
            continue
        new_posts = profile["video_count"] - entry["video_count"]
        if new_posts > 0:
            try:
                webhook.send(tiktok_message(config, account, profile["avatar"], new_posts))
            except (urllib.error.URLError, TimeoutError) as e:
                warn(f"TikTok @{handle}: {e} (trying again later)")
                continue
            except HttpError as e:
                _raise_if_webhook_gone(e, webhook)
                warn(f"TikTok @{handle}: {e} (trying again later)")
                continue  # the count stays as it was, so the next check announces it
            changes.append(f"{account} uploaded a new TikTok")
            if "seen" in entry:  # once the video list is back, don't announce these uploads a second time
                # The run's start, not the time of this count: an upload made in between may not be counted
                # yet (TikTok's counter can lag), and posting it twice beats never posting it.
                entry["lite_announced_at"] = iso(now)
        entry["video_count"] = profile["video_count"]  # also follows deleted videos down
    # Between the quarter hours only new accounts are looked at: too few to say whether TikTok is readable.
    alarm = _tiktok_alarm(state, now, lists_read, lists_empty, lists_unreadable) if due else None
    if unexpected:
        raise unexpected  # now that everyone was checked: it fails the run, so the owner hears of it
    if alarm:
        raise ConfigError(alarm)
    return changes


def _tiktok_alarm(state: dict, now: datetime, read: int, empty: int, unreadable: int) -> str | None:
    """Remember since when no video list could be read. Once that is ALARM_AFTER ago, say so, once.

    An empty list only counts as fine when nothing else failed: it is also what a soft block looks like.
    """
    if read or (empty and not unreadable):
        state.pop("tiktok_trouble", None)
        return None
    if not unreadable:
        return None  # nothing was looked at this time
    trouble = state.setdefault("tiktok_trouble", {"since": iso(now)})
    if trouble.get("alerted") or now - parse_time(trouble["since"]) < ALARM_AFTER:
        return None
    trouble["alerted"] = True
    return (f"Lil Nao hasn't been able to read any TikTok video list since {trouble['since']}, so it only posts "
            "short 'uploaded a new TikTok' notices (the warnings above say why). This run fails once so that "
            "GitHub emails the owner; it won't fail for this again until the lists are back.")


# --- Entry point --------------------------------------------------------------------------------

def warn(message: str) -> None:
    print(f"::warning::{message}")


def load_dotenv(path: Path) -> None:
    """Local test runs: read KEY=value lines from .env. Real environment variables win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


def webhook_fingerprint(secret_name: str) -> str | None:
    """A short hash of the webhook's id: enough to notice a new webhook, useless to anyone reading state.json."""
    match = _WEBHOOK_RE.fullmatch(_clean_webhook_url(os.environ.get(secret_name, "")))
    return hashlib.sha256(match[1].encode()).hexdigest()[:12] if match else None


def follow_webhook_changes(state: dict) -> None:
    """A new webhook means a new channel, and messages in the old one can't be edited any more."""
    known = state.setdefault("webhooks", {})
    using = {"twitch": webhook_fingerprint("DISCORD_WEBHOOK_URL"),
             "tiktok": webhook_fingerprint("DISCORD_TIKTOK_WEBHOOK_URL")}
    if using["twitch"] and known.get("twitch") not in (None, using["twitch"]):
        print("Lil Kifu's webhook changed: live messages in the old channel stay as they are, "
              "streamers who are live right now get a new message")
        state["streams"] = {}
    if using["tiktok"] and known.get("tiktok") not in (None, using["tiktok"]):
        print("Lil Nao's webhook changed: posts in the old channel are no longer updated")
        for entry in state.get("tiktok", {}).values():
            entry.pop("posted", None)
    known.update({name: fingerprint for name, fingerprint in using.items() if fingerprint})


def required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is not set (Settings > Secrets and variables > Actions)")
    return value


def run_twitch(config: Config, state: dict, now: datetime) -> list[str]:
    """Raises ConfigError for things the owner must fix; outages only produce warnings."""
    webhook = Webhook(required_env("DISCORD_WEBHOOK_URL"))
    client_id, client_secret = required_env("TWITCH_CLIENT_ID"), required_env("TWITCH_CLIENT_SECRET")
    try:
        twitch = Twitch(client_id, client_secret)
    except HttpError as e:
        if e.status in (400, 401, 403):
            raise ConfigError("Twitch rejected TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET") from None
        warn(f"Twitch is unreachable right now ({e}); trying again next run")
        return []
    except (urllib.error.URLError, TimeoutError) as e:
        warn(f"Twitch is unreachable right now ({e}); trying again next run")
        return []
    try:
        return check(config, state, twitch, webhook, now)
    except (HttpError, urllib.error.URLError, TimeoutError) as e:
        # Nothing was posted yet when the Twitch lookups fail, so it's safe to just try again later.
        warn(f"Couldn't ask Twitch who is live ({e}); trying again next run")
        return []
    finally:
        twitch.close()


def run_tiktok(config: Config, state: dict, now: datetime, force: bool) -> list[str]:
    if not config.tiktok.accounts:
        for key in ("tiktok", "tiktok_trouble", "tiktok_resume"):  # nothing left over for accounts added later
            state.pop(key, None)
        return []
    url = os.environ.get("DISCORD_TIKTOK_WEBHOOK_URL", "").strip()
    if not url:
        warn("DISCORD_TIKTOK_WEBHOOK_URL is not set, so TikTok accounts are skipped")
        return []
    webhook = Webhook(url, "DISCORD_TIKTOK_WEBHOOK_URL")
    return check_tiktok(config.tiktok, state, webhook, now, force=force)


def report(config: Config, state: dict, changes: list[str], changed: bool) -> None:
    for line in changes:
        print(line)
    summary = ("; ".join(changes) or "Update state").replace("\n", " ")[:200]
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as f:
            f.write(f"changed={'true' if changed else 'false'}\nsummary={summary}\n")
    if step_summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        live = {entry["login"] for entry in state["streams"].values()}
        rows = [f"| {login} | {'🔴 live' if login in live else 'offline'} |" for login in config.streamers]
        for account in config.tiktok.accounts:
            entry = state.get("tiktok", {}).get(account.lower(), {})
            status = "watching new videos" if "seen" in entry else f"{entry.get('video_count', '?')} videos"
            rows.append(f"| TikTok @{account} | {status} |")
        with open(step_summary, "a", encoding="utf-8") as f:
            f.write("\n".join(["| Account | Status |", "|---|---|", *rows]) + "\n")


def main() -> int:
    load_dotenv(ROOT / ".env")
    now = datetime.now(timezone.utc)
    state_path = ROOT / "state.json"
    try:
        config = load_config()
    except ConfigError as e:
        print(f"::error::{e}")
        return 1
    state = load_state(state_path)
    follow_webhook_changes(state)
    exit_code = 0
    changes: list[str] = []
    # Only the 5-minute timer keeps to the quarter hours. Everything else looks at TikTok right away:
    # GitHub's backup schedule starts at no predictable minute and may be all that is left running.
    source = os.environ.get("RUN_SOURCE") or os.environ.get("GITHUB_EVENT_NAME", "")
    force_tiktok = source in ("manual", "push", "workflow_dispatch", "schedule")
    for run in (lambda: run_twitch(config, state, now), lambda: run_tiktok(config, state, now, force_tiktok)):
        try:
            changes += run()
        except ConfigError as e:
            print(f"::error::{e}")
            exit_code = 1
        except Exception as e:  # noqa: BLE001 - state must still be saved below
            # Messages posted before the crash are already in state; saving it keeps the next run
            # from posting them again (every 5 minutes, until the bug is fixed).
            traceback.print_exc()
            print(f"::error::Unexpected {type(e).__name__}: {e}")
            exit_code = 1

    if not state.get("keepalive") or now - parse_time(state["keepalive"]) >= KEEPALIVE:
        state["keepalive"] = iso(now)
    report(config, state, changes, save_state(state, state_path))
    return exit_code


def say(text: str, voice: str) -> int:
    """Post a plain message through one of the webhooks (the "Say something" workflow)."""
    load_dotenv(ROOT / ".env")
    try:
        config = load_config()
        if voice == "twitch":
            secret, name, avatar = "DISCORD_WEBHOOK_URL", config.name, config.avatar_url
        else:
            secret, name, avatar = "DISCORD_TIKTOK_WEBHOOK_URL", config.tiktok.name, config.tiktok.avatar_url
        webhook = Webhook(required_env(secret), secret)
    except ConfigError as e:
        print(f"::error::{e}")
        return 1
    payload = {"content": text[:2000], "allowed_mentions": {"parse": []}}  # never pings anyone
    if name:
        payload["username"] = name
    if avatar:
        payload["avatar_url"] = avatar
    try:
        webhook.send(payload)
    except (HttpError, urllib.error.URLError, TimeoutError) as e:
        print(f"::error::Discord didn't take the message: {e}")
        return 1
    print(f"Posted as {name or 'the webhook'}")
    return 0


def send_test(twitch_name: str, tiktok_name: str, wait: float = 60) -> int:
    """The "Test notifications" workflow: real-looking posts through both webhooks, never pinging anyone.

    The Twitch one uses the streamer's real profile, last title and game, and turns into "ended"
    after `wait` seconds so nobody takes it for a stream that is on right now. The TikTok one is
    the account's latest upload. Nothing is saved, so the real checks are not affected.
    """
    load_dotenv(ROOT / ".env")
    try:
        config = load_config()
    except ConfigError as e:
        print(f"::error::{e}")
        return 1
    exit_code = 0
    if twitch_name.strip():
        try:
            exit_code |= _test_twitch(config, twitch_name, wait)
        except (ConfigError, HttpError, urllib.error.URLError, TimeoutError) as e:
            print(f"::error::Twitch test: {e}")
            exit_code = 1
    if tiktok_name.strip():
        try:
            exit_code |= _test_tiktok(config, tiktok_name)
        except (ConfigError, HttpError, TikTokError, urllib.error.URLError, TimeoutError, ValueError) as e:
            print(f"::error::TikTok test: {e}")
            exit_code = 1
    return exit_code


def _test_twitch(config: Config, name: str, wait: float) -> int:
    login = parse_login(name)
    if not login:
        raise ConfigError(f"{name!r} is not a Twitch username")
    webhook = Webhook(required_env("DISCORD_WEBHOOK_URL"))
    twitch = Twitch(required_env("TWITCH_CLIENT_ID"), required_env("TWITCH_CLIENT_SECRET"))
    try:
        user = twitch.users([login]).get(login)
        if user is None:
            print(f"::error::There's no Twitch user called {login!r}")
            return 1
        channel = (twitch._get("channels", [("broadcaster_id", user["id"])]) or [{}])[0]
        videos = twitch._get("videos", [("user_id", user["id"]), ("first", "5")])
    finally:
        twitch.close()
    now = datetime.now(timezone.utc)
    stream = {"id": "test", "user_id": user["id"], "user_login": user["login"], "user_name": user["display_name"],
              "title": channel.get("title") or "Test stream", "game_name": channel.get("game_name") or "",
              "started_at": iso(now)}
    payload = live_message(replace(config, ping=""), stream, user.get("profile_image_url") or "", now)
    if frame := _broadcast_frame(videos):  # an offline channel has no live preview to show
        payload["embeds"][0]["image"] = {"url": frame}
    message_id = webhook.send(payload)
    print(f"Lil Kifu: posted a sample live notification for {user['display_name']}; "
          f"it turns into 'ended' in {wait:g}s")
    time.sleep(wait)
    ended = ended_message(user["display_name"], user["login"], datetime.now(timezone.utc))
    for attempt in range(3):  # a sample "is live" post must not stay up because of a network blip
        try:
            webhook.edit(message_id, ended)
            break
        except (HttpError, urllib.error.URLError, TimeoutError):
            if attempt == 2:
                raise
            time.sleep(5)
    print("Lil Kifu: turned it into 'ended'")
    return 0


def _broadcast_frame(videos: list[dict]) -> str:
    """A frame of a recent broadcast, full size if Twitch has it (its docs only promise 320x180)."""
    for video in videos:
        template = video.get("thumbnail_url") or ""
        if not template or template.rsplit("/", 1)[-1].startswith("404"):  # still processing, or gone
            continue
        for width, height in (("1280", "720"), ("320", "180")):
            url = template.replace("%{width}", width).replace("%{height}", height)
            if _image_ok(url):
                return url
    return ""


def _image_ok(url: str) -> bool:
    """Whether there is an image at url (Twitch answers missing ones with an error or a 404 picture)."""
    try:
        request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": BROWSER_UA})
        with urllib.request.urlopen(request, timeout=10) as response:
            return (response.headers.get_content_type().startswith("image/")
                    and not response.geturl().rsplit("/", 1)[-1].startswith("404"))
    except (urllib.error.URLError, TimeoutError, ValueError):
        return False


def _test_tiktok(config: Config, name: str) -> int:
    handle = parse_tiktok(name)
    if not handle:
        raise ConfigError(f"{name!r} is not a TikTok username")
    label = next((account for account in config.tiktok.accounts if account.lower() == handle.lower()), handle)
    webhook = Webhook(required_env("DISCORD_TIKTOK_WEBHOOK_URL"), "DISCORD_TIKTOK_WEBHOOK_URL")
    videos = tiktok_embed_videos(handle.lower())
    if not videos:
        print(f"::error::Couldn't find a video of @{handle} to post")
        return 1
    webhook.send(tiktok_video_message(replace(config.tiktok, ping=""), label, videos[0]))  # the newest
    print(f"Lil Nao: posted the latest TikTok of @{handle} as a test")
    return 0


if __name__ == "__main__":
    if os.environ.get("TEST_TWITCH", "").strip() or os.environ.get("TEST_TIKTOK", "").strip():
        sys.exit(send_test(os.environ.get("TEST_TWITCH", ""), os.environ.get("TEST_TIKTOK", "")))
    if text := os.environ.get("SAY_TEXT", "").strip():
        sys.exit(say(text, "twitch" if "twitch" in os.environ.get("SAY_AS", "").lower() else "tiktok"))
    sys.exit(main())
