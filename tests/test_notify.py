import ast
import email.parser
import email.policy
import http.client
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

import notify
from notify import Config, ConfigError, HttpError

T0 = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
CHECK = timedelta(minutes=5)
CAROL = {"id": "1", "login": "carolinawwm", "display_name": "CarolinaWWM",
         "profile_image_url": "https://cdn/pfp.png"}
REAL_FETCH_IMAGE = notify.fetch_image  # every test gets a fake one (below): tests never download anything
REAL_LOAD_PILLOW = notify.load_pillow  # and none that installs anything: covers stay as they are (no_pillow, below)
JPEG, PNG = b"\xff\xd8\xff\xe0 a cover \r\n--not-a-boundary", b"\x89PNG\r\n\x1a\n a picture"


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    monkeypatch.setattr(notify, "TIKTOK_PAUSE", 0)
    monkeypatch.setattr(notify, "TEST_UPDATE_WAIT", 0)


class FakeImages:
    """TikTok's image servers: only the pictures a test puts in `images` can be downloaded."""

    def __init__(self):
        self.images, self.asked = {}, []

    def __call__(self, url):
        self.asked.append(url)
        if url not in self.images:
            raise ValueError("HTTP 403")
        return self.images[url]


@pytest.fixture(autouse=True)
def images(monkeypatch):
    fake = FakeImages()
    monkeypatch.setattr(notify, "fetch_image", fake)
    return fake


@pytest.fixture(autouse=True)
def no_pillow(monkeypatch):
    """Covers stay as they are, and nothing is installed, unless a test asks for Pillow."""
    monkeypatch.setattr(notify, "load_pillow", lambda: None)


@pytest.fixture
def pillow(monkeypatch):
    """The real Pillow, to trim covers with. Tests that need it are skipped without it: only GitHub's runner does."""
    pytest.importorskip("PIL.Image")
    import PIL.ImageChops
    import PIL.ImageOps
    monkeypatch.setattr(notify, "load_pillow", lambda: PIL)
    return PIL


def walk(components):
    for component in components:
        yield component
        yield from walk([component["accessory"]] if component.get("accessory") else [])
        yield from walk(component.get("components") or [])


def button_url(payload):
    """Where a post's button leads, for a card and for an embed alike."""
    [button] = [component for component in walk(payload.get("components") or []) if component["type"] == 2]
    return button["url"]


def card(payload):
    """What a card shows, in reading order. Never a profile picture: one picture, the cover, is the card's."""
    assert payload["flags"] == 1 << 15 and "embeds" not in payload and "content" not in payload
    parts = list(walk(payload["components"]))
    assert not [part for part in parts if part["type"] in (9, 11)]  # no section, no thumbnail
    covers = [item["media"]["url"] for part in parts if part["type"] == 12 for item in part["items"]]
    assert len(covers) <= 1
    return SimpleNamespace(texts=[part["content"] for part in parts if part["type"] == 10],
                           cover=covers[0] if covers else None)


def heading(name="BeagleMommy", account="BeagleMommy", profile="https://www.tiktok.com/@beaglemommy"):
    return f"## {name} uploaded a new TikTok!\n-# [@{account}]({profile})"


def stream(stream_id="s1", title="Ranked grind", game="VALORANT", started_at="2026-10-01T11:55:00Z"):
    return {"id": stream_id, "user_id": "1", "user_login": "carolinawwm", "user_name": "CarolinaWWM",
            "title": title, "game_name": game, "started_at": started_at,
            "thumbnail_url": "https://static-cdn.jtvnw.net/previews-ttv/live_user_carolinawwm-{width}x{height}.jpg"}


class FakeTwitch:
    def __init__(self):
        self.users_by_login = {"carolinawwm": CAROL}
        self.live = {}
        self.vod_ends = {}

    def users(self, logins):
        return {login: user for login, user in self.users_by_login.items() if login in logins}

    def streams(self, ids):
        return {user_id: s for user_id, s in self.live.items() if user_id in ids}

    def stream_end(self, user_id, stream_id):
        return self.vod_ends.get(stream_id)


class FakeWebhook:
    secret_name = "DISCORD_WEBHOOK_URL"

    def __init__(self):
        self.sent, self.edits, self.uploads = [], [], []
        self.fail_send = self.fail_edit = None  # an error for the next post, or a list of errors for the next ones
        self.hide_ids = False  # answer without the ids of the uploaded files
        self._next_id = 100

    def post(self, payload, files=None):
        if isinstance(self.fail_send, list) and self.fail_send:
            raise self.fail_send.pop(0)
        if self.fail_send and not isinstance(self.fail_send, list):
            error, self.fail_send = self.fail_send, None
            raise error
        if unlisted_attachments(payload):
            raise discord_error(400, 50035)
        self._next_id += 1
        self.sent.append(payload)
        self.uploads.append(files)
        ids = {name: f"{self._next_id}{number}" for number, (name, data) in enumerate(files or [])
               if not self.hide_ids}
        # As Discord answers: the pictures a card shows carry their ids, and aren't listed in "attachments"
        return {"id": str(self._next_id), "components": discord_saved(payload, ids), "attachments": []}

    def send(self, payload):
        return self.post(payload)["id"]

    def edit(self, message_id, payload):
        if self.fail_edit:
            raise self.fail_edit
        if unlisted_attachments(payload):
            raise discord_error(400, 50035)  # UNFURLED_MEDIA_ITEM_REFERENCED_ATTACHMENT_NOT_FOUND
        self.edits.append((message_id, payload))


def discord_saved(payload, files):
    """A card as Discord returns it: an attachment://<file> it has ({name: id}) becomes that file, with its id."""
    components = json.loads(json.dumps(payload.get("components") or []))
    for media in pictures(components):
        name = media["url"].removeprefix("attachment://")
        if media["url"].startswith("attachment://") and name in files:
            media.update(url=f"https://cdn.discordapp.com/attachments/1/{files[name]}/{name}?ex=1&hm=2",
                         attachment_id=files[name])
    return components


def unlisted_attachments(payload):
    """attachment://<file> references Discord can't resolve: it finds them by the filenames in "attachments"."""
    listed = {attachment.get("filename") for attachment in payload.get("attachments") or []}
    return [media["url"] for media in pictures(payload.get("components") or [])
            if media["url"].startswith("attachment://") and media["url"].removeprefix("attachment://") not in listed]


@pytest.fixture
def env():
    twitch, webhook, state = FakeTwitch(), FakeWebhook(), {"streams": {}}
    config = Config(streamers=("carolinawwm",), name="Lil Kifu")

    def run(at, cfg=None):
        return notify.check(cfg or config, state, twitch, webhook, at)

    return SimpleNamespace(twitch=twitch, webhook=webhook, state=state, run=run)


def discord_error(status, code):
    return HttpError(status, json.dumps({"message": "x", "code": code}), "https://discord.com/api/webhooks/1/***")


# --- the stream lifecycle -----------------------------------------------------------------------

def test_full_stream_lifecycle(env):
    env.twitch.live = {"1": stream()}
    assert env.run(T0) == ["CarolinaWWM went live"]
    [sent] = env.webhook.sent
    assert sent["content"] == "**CarolinaWWM** is live on Twitch!"
    assert sent["username"] == "Lil Kifu"
    assert sent["allowed_mentions"] == {"parse": []}
    embed = sent["embeds"][0]
    assert embed["author"] == {"name": "CarolinaWWM is live on Twitch", "url": "https://www.twitch.tv/carolinawwm"}
    assert (embed["title"], embed["description"]) == ("Ranked grind", "Playing **VALORANT**")
    assert embed["thumbnail"] == {"url": "https://cdn/pfp.png"}
    assert embed["image"]["url"] == (
        f"https://static-cdn.jtvnw.net/previews-ttv/live_user_carolinawwm-1280x720.jpg?t={int(T0.timestamp())}")
    assert (embed["color"], embed["timestamp"]) == (0x9146FF, "2026-10-01T11:55:00Z")
    assert sent["components"][0]["components"][0] == {
        "type": 2, "style": 5, "label": "Watch Stream", "url": "https://www.twitch.tv/carolinawwm"}

    # still live, nothing changed: no Discord calls and no state change (so no commit)
    before = json.dumps(env.state, sort_keys=True)
    assert env.run(T0 + CHECK) == []
    assert env.webhook.edits == [] and json.dumps(env.state, sort_keys=True) == before

    # title changed: only the embed is edited, the content (and its ping) stays
    env.twitch.live = {"1": stream(title="Road to Radiant")}
    assert env.run(T0 + 2 * CHECK) == ["CarolinaWWM changed title or game"]
    [(message_id, payload)] = env.webhook.edits
    assert message_id == "101" and set(payload) == {"embeds"}
    assert payload["embeds"][0]["title"] == "Road to Radiant"
    assert payload["embeds"][0]["timestamp"] == "2026-10-01T11:55:00Z"

    # offline: the first miss waits, the second ends it with the end time from the VOD
    env.twitch.live = {}
    env.twitch.vod_ends = {"s1": datetime(2026, 10, 1, 12, 13, 7, tzinfo=timezone.utc)}
    assert env.run(T0 + 3 * CHECK) == []
    assert env.state["streams"]["1"]["misses"] == 1
    assert env.run(T0 + 4 * CHECK) == ["CarolinaWWM's stream ended"]
    message_id, ended = env.webhook.edits[-1]
    assert message_id == "101"
    assert ended["content"] == "**CarolinaWWM** was live. The stream has ended."
    assert ended["embeds"] == [{
        "author": {"name": "CarolinaWWM was live on Twitch"},
        "title": "Stream ended",
        "url": "https://www.twitch.tv/carolinawwm",
        "description": "CarolinaWWM's stream has ended.",
        "color": 0x57606A,
        "timestamp": "2026-10-01T12:13:07+00:00",
    }]
    assert ended["components"] == [] and ended["allowed_mentions"] == {"parse": []}
    assert env.state["streams"] == {}
    assert len(env.webhook.sent) == 1


def test_end_time_falls_back_to_the_first_missed_check(env):
    env.twitch.live = {"1": stream()}
    env.run(T0)
    env.twitch.live = {}
    env.run(T0 + CHECK)
    env.run(T0 + 2 * CHECK)
    assert env.webhook.edits[-1][1]["embeds"][0]["timestamp"] == "2026-10-01T12:05:00+00:00"


def test_short_dropout_keeps_the_message(env):
    env.twitch.live = {"1": stream()}
    env.run(T0)
    env.twitch.live = {}
    env.run(T0 + CHECK)
    env.twitch.live = {"1": stream()}
    env.run(T0 + 2 * CHECK)
    assert len(env.webhook.sent) == 1 and env.webhook.edits == []
    assert env.state["streams"]["1"]["misses"] == 0 and env.state["streams"]["1"]["missing_since"] is None


def test_quick_restart_keeps_the_message(env):
    env.twitch.live = {"1": stream()}
    env.run(T0)
    env.twitch.live = {}
    env.run(T0 + CHECK)
    env.twitch.live = {"1": stream(stream_id="s2", started_at="2026-10-01T12:07:00Z")}
    env.run(T0 + 2 * CHECK)
    assert len(env.webhook.sent) == 1
    assert env.state["streams"]["1"]["stream_id"] == "s2"
    assert env.state["streams"]["1"]["started_at"] == "2026-10-01T11:55:00Z"  # message keeps the first start


def test_restart_between_two_checks_without_vod_keeps_the_message(env):
    env.twitch.live = {"1": stream()}
    env.run(T0)
    env.twitch.live = {"1": stream(stream_id="s2")}
    env.run(T0 + CHECK)
    assert len(env.webhook.sent) == 1 and env.state["streams"]["1"]["stream_id"] == "s2"


def test_new_stream_long_after_the_last_one_gets_a_new_message(env):
    env.twitch.live = {"1": stream()}
    env.run(T0)
    env.twitch.live = {"1": stream(stream_id="s2", started_at="2026-10-01T18:00:00Z")}
    env.twitch.vod_ends = {"s1": datetime(2026, 10, 1, 14, 0, tzinfo=timezone.utc)}
    assert env.run(T0 + timedelta(hours=6)) == ["CarolinaWWM's stream ended", "CarolinaWWM went live"]
    assert env.webhook.edits[-1][1]["embeds"][0]["timestamp"] == "2026-10-01T14:00:00+00:00"
    assert len(env.webhook.sent) == 2 and env.state["streams"]["1"]["message_id"] == "102"


def test_removed_streamer_still_gets_its_message_ended(env):
    env.twitch.live = {"1": stream()}
    env.run(T0)
    nobody = Config(streamers=())
    env.twitch.live = {"1": stream(stream_id="s2", started_at="2026-10-01T20:00:00Z")}
    env.twitch.vod_ends = {"s1": datetime(2026, 10, 1, 13, 0, tzinfo=timezone.utc)}
    assert env.run(T0 + timedelta(hours=8), nobody) == ["CarolinaWWM's stream ended"]
    assert len(env.webhook.sent) == 1 and env.state["streams"] == {}


def test_deleted_live_message_is_left_alone(env):
    env.twitch.live = {"1": stream()}
    env.run(T0)
    env.webhook.fail_edit = discord_error(404, notify.UNKNOWN_MESSAGE)
    env.twitch.live = {"1": stream(title="new title")}
    env.run(T0 + CHECK)
    assert env.state["streams"]["1"]["message_id"] is None
    env.webhook.fail_edit = None
    env.twitch.live = {}
    env.run(T0 + 2 * CHECK)
    env.run(T0 + 3 * CHECK)
    assert env.webhook.edits == [] and env.state["streams"] == {} and len(env.webhook.sent) == 1


def test_deleted_webhook_is_a_config_error(env):
    env.twitch.live = {"1": stream()}
    env.webhook.fail_send = discord_error(404, notify.UNKNOWN_WEBHOOK)
    with pytest.raises(ConfigError, match="webhook"):
        env.run(T0)


def test_discord_outage_is_retried_on_the_next_run(env, capsys):
    env.twitch.live = {"1": stream()}
    env.webhook.fail_send = HttpError(503, "upstream error", "https://discord.com/api/webhooks/1/***")
    assert env.run(T0) == []
    assert "::warning::CarolinaWWM: HTTP 503" in capsys.readouterr().out
    assert env.state["streams"] == {}
    assert env.run(T0 + CHECK) == ["CarolinaWWM went live"]


def test_watch_button_is_dropped_if_discord_refuses_it(env, capsys):
    env.twitch.live = {"1": stream()}
    env.webhook.fail_send = HttpError(400, '{"message": "Invalid Form Body"}', "x")
    assert env.run(T0) == ["CarolinaWWM went live"]
    assert "components" not in env.webhook.sent[0]
    assert "Watch Stream button" in capsys.readouterr().out


def test_pings(env):
    env.twitch.live = {"1": stream()}
    env.run(T0, Config(streamers=("carolinawwm",), ping="555"))
    assert env.webhook.sent[0]["content"] == "<@&555> **CarolinaWWM** is live on Twitch!"
    assert env.webhook.sent[0]["allowed_mentions"] == {"parse": [], "roles": ["555"]}
    payload = notify.live_message(Config(streamers=(), ping="everyone"), stream(), "", T0)
    assert payload["content"] == "@everyone **CarolinaWWM** is live on Twitch!"
    assert payload["allowed_mentions"] == {"parse": ["everyone"]}


def test_unknown_streamer_is_a_warning_not_a_crash(env, capsys):
    assert env.run(T0, Config(streamers=("nobody_here",))) == []
    assert "no Twitch user called 'nobody_here'" in capsys.readouterr().out


# --- small pieces -------------------------------------------------------------------------------

@pytest.mark.parametrize("text, login", [
    ("CarolinaWWM", "carolinawwm"), ("  @IIGreyl ", "iigreyl"),
    ("https://www.twitch.tv/Some_Streamer", "some_streamer"), ("not a name", None), ("", None),
])
def test_parse_login(text, login):
    assert notify.parse_login(text) == login


def test_parse_duration():
    assert notify.parse_duration("3h8m33s") == timedelta(hours=3, minutes=8, seconds=33)
    assert notify.parse_duration("45s") == timedelta(seconds=45)
    with pytest.raises(ValueError):
        notify.parse_duration("")


def test_markdown_is_escaped_where_it_renders():
    payload = notify.ended_message("Cool_Guy_", "cool_guy_", T0)
    assert payload["content"] == r"**Cool\_Guy\_** was live. The stream has ended."
    assert payload["embeds"][0]["author"]["name"] == "Cool_Guy_ was live on Twitch"
    assert payload["embeds"][0]["description"] == r"Cool\_Guy\_'s stream has ended."


def test_webhook_url():
    hook = notify.Webhook("https://discord.com/api/webhooks/123/abc-DEF_9")
    assert hook.base == "https://discord.com/api/v10/webhooks/123/abc-DEF_9"
    notify.Webhook("https://canary.discordapp.com/api/v9/webhooks/123/abc/")
    with pytest.raises(ConfigError):
        notify.Webhook("https://example.com/api/webhooks/123/abc")


def test_webhook_url_paste_mistakes_are_forgiven():
    for raw in ('"https://discord.com/api/webhooks/123/abc"', " https://discord.com/api/webhooks/123/abc \n",
                "DISCORD_TIKTOK_WEBHOOK_URL=https://discord.com/api/webhooks/123/abc",
                "https://discord.com/api/webhooks/123/abc?thread_id=5"):
        assert notify.Webhook(raw).base == "https://discord.com/api/v10/webhooks/123/abc"


@pytest.mark.parametrize("raw, hint", [
    ("", "empty"),
    ("https://discord.com/api/webhooks/123/a b", "spaces"),
    ("discord.com/api/webhooks/123/abc", "https://"),
    ("https://discord.com/channels/1/2", "isn't a webhook link"),
    ("https://discord.com/api/webhooks/abc", "<number>/<token>"),
])
def test_bad_webhook_urls_are_explained_without_echoing_them(raw, hint):
    with pytest.raises(ConfigError) as info:
        notify.Webhook(raw, "DISCORD_TIKTOK_WEBHOOK_URL")
    message = str(info.value)
    assert hint in message and message.startswith("DISCORD_TIKTOK_WEBHOOK_URL is not")
    assert not raw or raw.strip() not in message


def test_webhook_token_and_id_never_appear_in_errors(monkeypatch):
    """Actions logs of a public repository are public, and Discord's errors are printed there."""
    assert notify._redact("https://discord.com/api/v10/webhooks/1234/s3cret/messages/2?with_components=true") == (
        "https://discord.com/api/v10/webhooks/***/***/messages/2?with_components=true")
    # all of it: tokens are made of letters, digits, "_" and "-", and nothing after a "-" may be left either
    assert notify._redact("https://discord.com/api/v10/webhooks/1234/s3cret-T0ken_x/messages/2") == (
        "https://discord.com/api/v10/webhooks/***/***/messages/2")

    def urlopen(request, timeout):
        raise notify.urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(b'{"code": 50035}'))
    monkeypatch.setattr(notify.urllib.request, "urlopen", urlopen)
    hook = notify.Webhook("https://discord.com/api/webhooks/123456789012345678/s3cret-T0ken_x")
    for send in (lambda: hook.post({"flags": 1 << 15}, [("cover.jpg", JPEG)]),  # a post with uploads, an edit, a look
                 lambda: hook.edit("5", {"flags": 1 << 15}), lambda: notify.http("GET", hook.base)):
        with pytest.raises(HttpError) as caught:
            send()
        assert "123456789012345678" not in str(caught.value) and "s3cret" not in str(caught.value)
        assert "/webhooks/***/***" in str(caught.value)


def test_an_odd_message_id_never_puts_the_token_in_the_log(monkeypatch):
    monkeypatch.setattr(notify, "DISCORD_API", "http://127.0.0.1:9/api")  # refused before anything is sent
    hook = notify.Webhook("https://discord.com/api/webhooks/123/s3cretT0ken")
    with pytest.raises(notify.urllib.error.URLError) as error:
        hook.edit("777 x", {})
    assert "InvalidURL" in str(error.value) and "s3cretT0ken" not in str(error.value) and "/123/" not in str(error.value)
    # nor in a traceback, should one ever be printed: InvalidURL itself repeats the whole path
    assert "s3cretT0ken" not in "".join(traceback.format_exception(error.value))


def test_config(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        '[twitch]\nstreamers = ["CarolinaWWM", "twitch.tv/carolinawwm", "@IIGreyl"]\nping = "<@&123>"\n'
        '[tiktok]\naccounts = ["BeagleMommy", "https://www.tiktok.com/@beaglemommy", "@some.one_2"]\n'
        'name = "Lil Nao"\napi = "https://panel.example/"\n', encoding="utf-8")
    config = notify.load_config(path)
    assert config.streamers == ("carolinawwm", "iigreyl")
    assert (config.ping, config.name, config.watch_button) == ("123", "", True)
    assert config.tiktok.accounts == ("BeagleMommy", "some.one_2")
    assert (config.tiktok.ping, config.tiktok.name, config.tiktok.api) == ("", "Lil Nao", "https://panel.example")
    for bad in ('streamers = ["no spaces allowed"]', '[twitch]\nping = "mods"', "streamers = [",
                '[tiktok]\naccounts = ["no spaces"]', '[tiktok]\nping = "x"'):
        path.write_text(bad, encoding="utf-8")
        with pytest.raises(ConfigError):
            notify.load_config(path)


def test_config_without_sections_still_works(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('streamers = ["carolinawwm"]\nname = "Lil Kifu"\n', encoding="utf-8")
    config = notify.load_config(path)
    assert (config.streamers, config.name, config.tiktok.accounts) == (("carolinawwm",), "Lil Kifu", ())


# --- TikTok -------------------------------------------------------------------------------------

TIKTOK_CONFIG = notify.TikTokConfig(accounts=("BeagleMommy",), name="Lil Nao")


def no_list(handle):
    raise notify.TikTokError("the video list is off in this test")

ON_TIME = datetime(2026, 10, 1, 12, 2, tzinfo=timezone.utc)     # minute 2: a TikTok check is due
OFF_TIME = datetime(2026, 10, 1, 12, 7, tzinfo=timezone.utc)    # minute 7: not due


class FakeTikTok:
    def __init__(self, count=104):
        self.count = count
        self.fail = None
        self.calls = 0

    def __call__(self, handle):
        self.calls += 1
        assert handle == "beaglemommy"
        if self.fail:
            raise self.fail
        return {"video_count": self.count, "avatar": "https://cdn/avatar.jpg"}


def test_tiktok_lifecycle():
    state, hook, tiktok = {"streams": {}}, FakeWebhook(), FakeTikTok()
    run = lambda at, **kw: notify.check_tiktok(TIKTOK_CONFIG, state, hook, at, list_videos=no_list, fetch=tiktok, **kw)

    assert run(OFF_TIME) == []  # a new account is looked at right away, but only remembered
    assert state["tiktok"] == {"beaglemommy": {"video_count": 104}} and hook.sent == []

    tiktok.count = 105
    assert run(OFF_TIME) == [] and tiktok.calls == 1  # not due yet
    assert run(ON_TIME) == ["BeagleMommy uploaded a new TikTok"]
    assert hook.sent == [{
        "embeds": [{"title": "BeagleMommy uploaded a new TikTok!", "color": 0xDB4263,
                    "thumbnail": {"url": "https://cdn/avatar.jpg"}}],
        "components": [{"type": 1, "components": [
            {"type": 2, "style": 5, "label": "View on TikTok", "url": "https://www.tiktok.com/@beaglemommy"}]}],
        "allowed_mentions": {"parse": []},
        "username": "Lil Nao",
    }]

    tiktok.count = 104  # a video was deleted: follow the count down quietly
    assert run(ON_TIME) == [] and state["tiktok"]["beaglemommy"]["video_count"] == 104
    tiktok.count = 107
    assert run(OFF_TIME, force=True) == ["BeagleMommy uploaded a new TikTok"]
    assert hook.sent[-1]["embeds"][0]["title"] == "BeagleMommy uploaded 3 new TikToks!"


def test_tiktok_failures_are_retried():
    state, hook, tiktok = {"streams": {}, "tiktok": {"beaglemommy": {"video_count": 104}}}, FakeWebhook(), FakeTikTok(105)
    tiktok.fail = notify.TikTokError("blocked")
    assert notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, list_videos=no_list, fetch=tiktok) == []
    hook.fail_send = HttpError(503, "down", "x")
    tiktok.fail = None
    assert notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, list_videos=no_list, fetch=tiktok) == []
    assert state["tiktok"]["beaglemommy"]["video_count"] == 104  # not counted as announced
    assert notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, list_videos=no_list, fetch=tiktok) == ["BeagleMommy uploaded a new TikTok"]


def test_tiktok_role_ping_and_removed_accounts():
    payload = notify.tiktok_message(notify.TikTokConfig(ping="555"), "BeagleMommy", "", 1)
    assert payload["content"] == "<@&555>" and payload["allowed_mentions"] == {"parse": [], "roles": ["555"]}
    assert "thumbnail" not in payload["embeds"][0] and "username" not in payload
    state = {"streams": {}, "tiktok": {"gone": {"video_count": 1}}}
    notify.check_tiktok(notify.TikTokConfig(), state, FakeWebhook(), ON_TIME, list_videos=no_list, fetch=FakeTikTok())
    assert state["tiktok"] == {}


CONNECTED = notify.TikTokConfig(accounts=("BeagleMommy",), name="Lil Nao", api="https://panel.example")


def video(number, caption="One More Level! #fy #soulslike", created=None):
    """Uploaded an hour before ON_TIME by default, so it is new enough to be announced."""
    return {"id": f"76{number:017d}", "caption": caption, "cover": f"https://cdn/cover{number}.jpg",
            "url": f"https://www.tiktok.com/@beaglemommy/video/76{number:017d}",
            "created": created or int(ON_TIME.timestamp()) - 3600 + number}


def uploaded(number):
    return notify.iso(datetime.fromtimestamp(video(number)["created"], timezone.utc))


class FakeVideos:
    def __init__(self, videos=None):
        self.videos = videos if videos is not None else [video(1)]
        self.fail = None

    def __call__(self, api, handle):
        assert (api, handle) == ("https://panel.example", "beaglemommy")
        if self.fail:
            raise self.fail
        return list(reversed(sorted(self.videos, key=lambda v: v["created"])))  # newest first, like TikTok


def test_tiktok_official_api_posts_caption_cover_and_link():
    state, hook, api = {"streams": {}}, FakeWebhook(), FakeVideos()
    run = lambda: notify.check_tiktok(CONNECTED, state, hook, ON_TIME, list_videos=no_list, fetch=FakeTikTok(), fetch_videos=api)

    assert run() == [] and hook.sent == []  # first look only remembers what's there
    api.videos.append(video(2, caption="Boss_fight *clip*"))
    assert run() == ["BeagleMommy uploaded a new TikTok"]
    assert hook.sent == [{
        "flags": 1 << 15,  # a Components V2 card: no message text, no embed
        "components": [{"type": 17, "accent_color": 0xDB4263, "components": [
            {"type": 10, "content": heading()},
            {"type": 10, "content": r"Boss\_fight \*clip\*"},
            {"type": 12, "items": [{"media": {"url": "https://cdn/cover2.jpg"},
                                    "description": "Cover of BeagleMommy's new TikTok"}]},
            {"type": 10, "content": f"-# <t:{video(2)['created']}:R>"},
            {"type": 1, "components": [{"type": 2, "style": 5, "label": "View on TikTok",
                                        "url": "https://www.tiktok.com/@beaglemommy/video/7600000000000000002"}]},
        ]}],
        "allowed_mentions": {"parse": []},
        "username": "Lil Nao",
    }]
    api.videos = [video(2)]  # a video was deleted: nothing to announce
    assert run() == []
    api.videos += [video(n) for n in range(3, 9)]  # a burst after an outage: only the newest three are posted
    assert run() == ["BeagleMommy uploaded a new TikTok"] * 3
    assert [card(p).cover for p in hook.sent[-3:]] == [f"https://cdn/cover{n}.jpg" for n in (6, 7, 8)]
    assert run() == []


def test_tiktok_official_api_failed_post_is_retried():
    state, hook, api = {"streams": {}}, FakeWebhook(), FakeVideos()
    run = lambda: notify.check_tiktok(CONNECTED, state, hook, ON_TIME, list_videos=no_list, fetch=FakeTikTok(), fetch_videos=api)
    run()
    api.videos.append(video(2))
    hook.fail_send = HttpError(503, "down", "x")
    assert run() == []
    assert run() == ["BeagleMommy uploaded a new TikTok"]


def test_tiktok_falls_back_to_counting_when_not_connected_or_api_is_down(capsys):
    state, hook, api, counts = {"streams": {}}, FakeWebhook(), FakeVideos(), FakeTikTok(104)
    run = lambda: notify.check_tiktok(CONNECTED, state, hook, ON_TIME, list_videos=no_list, fetch=counts, fetch_videos=api)
    api.fail = HttpError(502, '{"error": "approval expired"}', "x")
    assert run() == [] and state["tiktok"]["beaglemommy"] == {"video_count": 104}
    assert "the official API isn't answering" in capsys.readouterr().out
    counts.count = 105
    assert run() == ["BeagleMommy uploaded a new TikTok"]
    assert hook.sent[-1]["embeds"][0] == {"title": "BeagleMommy uploaded a new TikTok!", "color": 0xDB4263,
                                          "thumbnail": {"url": "https://cdn/avatar.jpg"}}
    not_connected = lambda api_url, handle: None
    counts.count = 106
    notify.check_tiktok(CONNECTED, state, hook, ON_TIME, list_videos=no_list, fetch=counts, fetch_videos=not_connected)
    assert hook.sent[-1]["embeds"][0]["title"] == "BeagleMommy uploaded a new TikTok!" and len(hook.sent) == 2


def test_switching_between_api_and_counting_never_reannounces():
    state, hook = {"streams": {}, "tiktok": {"beaglemommy": {"video_count": 104}}}, FakeWebhook()
    api, counts = FakeVideos([video(1), video(2)]), FakeTikTok(110)
    notify.check_tiktok(CONNECTED, state, hook, ON_TIME, list_videos=no_list, fetch=counts, fetch_videos=api)
    assert state["tiktok"]["beaglemommy"] == {"seen": ["7600000000000000002", "7600000000000000001"]}
    api.fail = HttpError(502, "{}", "x")
    notify.check_tiktok(CONNECTED, state, hook, ON_TIME, list_videos=no_list, fetch=counts, fetch_videos=api)
    # the history is kept for when the list comes back; counting starts from a fresh baseline
    assert state["tiktok"]["beaglemommy"] == {"seen": ["7600000000000000002", "7600000000000000001"],
                                              "video_count": 110, "counting_since": notify.iso(ON_TIME)}
    assert hook.sent == []


def embed_page(handle="renaissance.guild", items=(), owner=None, user=None, **extra):
    """TikTok's creator-profile embed as it really comes: the data sits in a script tag."""
    data = {"source": {"data": {f"/embed/@{handle}": {
        "isError": False, "pageName": "creator", "userInfo": {"uniqueId": owner or handle, **(user or {})},
        "videoList": list(items), **extra}},
        "strategy": {}}}
    return ('<html><body><div id="root"></div><script id="__FRONTITY_CONNECT_STATE__" type="application/json">'
            f'{json.dumps(data)}</script></body></html>')


def embed_item(video_id, desc="More than a guild #wwm", author="renaissance.guild", views=561, photo=False, **extra):
    return {"id": video_id, "desc": desc, "coverUrl": f"https://p16-sign.tiktokcdn.com/{video_id}.image?x-expires=1",
            "originCoverUrl": f"https://p19-sign.tiktokcdn.com/{video_id}-first-frame.jpeg", "playCount": views,
            "privateItem": False, "authorUniqueId": author,
            "playAddr": "" if photo else f"https://v16m.tiktokcdn.com/{video_id}.mp4", **extra}


def test_tiktok_embed_parsing(monkeypatch):
    page = embed_page(items=[
        embed_item("7600000000000000001", desc="pinned, from long ago"),  # pinned posts come first
        embed_item("7710671384497769761", desc="  a photo post ", photo=True, views=0),
        embed_item("7711111111111111111", privateItem=True),               # never announced
        embed_item("7712222222222222222", author="someone.else"),          # never ours
        embed_item("7702123634201988384", coverUrl=""),                    # then the first frame will have to do
        {"id": "not-a-number"}, "junk"])
    urls = []
    monkeypatch.setattr(notify, "http", lambda method, url, **kwargs: urls.append(url) or page)
    videos = notify.tiktok_embed_videos("renaissance.guild")
    assert urls == ["https://www.tiktok.com/embed/@renaissance.guild"]
    assert [v["id"] for v in videos] == ["7710671384497769761", "7702123634201988384", "7600000000000000001"]  # newest first
    assert videos[0] == {"id": "7710671384497769761", "created": 7710671384497769761 >> 32, "caption": "a photo post",
                         "url": "https://www.tiktok.com/@renaissance.guild/photo/7710671384497769761",
                         "cover": "https://p16-sign.tiktokcdn.com/7710671384497769761.image?x-expires=1",
                         "stats": {"views": 0}}
    assert videos[1]["url"] == "https://www.tiktok.com/@renaissance.guild/video/7702123634201988384"
    assert videos[1]["cover"] == "https://p19-sign.tiktokcdn.com/7702123634201988384-first-frame.jpeg"
    assert datetime.fromtimestamp(videos[1]["created"], timezone.utc).date().isoformat() == "2026-10-29"
    page = embed_page()  # an account without videos
    assert notify.tiktok_embed_videos("renaissance.guild") == []


def test_a_video_listed_twice_is_posted_once(monkeypatch):
    """A post that is pinned and also among the newest could come twice; urlebird's parser merged them too."""
    newest = str(int(ON_TIME.timestamp()) - 600 << 32 | 1)
    page = embed_page(items=[embed_item(newest, desc="pinned"), embed_item("7600000000000000001"),
                             embed_item(newest, desc="pinned")])
    monkeypatch.setattr(notify, "http", lambda *args, **kwargs: page)
    assert [v["id"] for v in notify.tiktok_embed_videos("renaissance.guild")] == [newest, "7600000000000000001"]
    state, hook = {"streams": {}, "tiktok": {"renaissance.guild": {"seen": ["7600000000000000001"]}}}, FakeWebhook()
    config = notify.TikTokConfig(accounts=("renaissance.guild",))
    assert notify.check_tiktok(config, state, hook, ON_TIME, fetch=FakeTikTok()) == ["renaissance.guild uploaded a new TikTok"]
    assert len(hook.sent) == 1 and state["tiktok"]["renaissance.guild"]["seen"] == [newest, "7600000000000000001"]


@pytest.mark.parametrize("page, message", [
    ("<html><title>Security Check</title></html>", "no video data"),  # e.g. a bot check instead of the card
    ('<script id="__FRONTITY_CONNECT_STATE__">not json</script>', "changed or reports an error"),
    ('<script id="__FRONTITY_CONNECT_STATE__">[1, 2]</script>', "changed or reports an error"),
    (embed_page(handle="someone.else"), "changed or reports an error"),  # the data is for another page
    (embed_page(owner="someone.else"), "another account"),
    (embed_page(isError=True), "reports an error"),
    (embed_page(videoList=None), "no video list"),
])
def test_a_tiktok_embed_that_cant_be_read_is_an_error_never_no_videos(monkeypatch, page, message):
    monkeypatch.setattr(notify, "http", lambda *args, **kwargs: page)
    with pytest.raises(notify.TikTokError, match=message):
        notify.tiktok_embed_videos("renaissance.guild")


class FakeListing:
    def __init__(self, *numbers):
        self.numbers = list(numbers)
        self.fail = None

    def __call__(self, handle):
        if self.fail:
            raise self.fail
        return [video(n) for n in sorted(self.numbers, reverse=True)]


def test_new_videos_post_caption_cover_and_link(capsys):
    state, hook, listing = {"streams": {}, "tiktok": {"beaglemommy": {"video_count": 104}}}, FakeWebhook(), FakeListing(1)
    failures = {}

    def details(handle, item):
        if item["id"] in failures:
            raise failures[item["id"]]
        if item["id"].endswith("3"):
            return None  # another account's video showed up on the page
        number = int(item["id"][-2:])
        return {**item, "caption": f"clip {number}", "cover": f"https://cdn/cover{number}.jpg",
                "url": f"https://www.tiktok.com/@beaglemommy/video/{item['id']}"}

    run = lambda: notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, fetch=FakeTikTok(), list_videos=listing,
                                      details=details)
    assert run() == [] and state["tiktok"]["beaglemommy"] == {"seen": [video(1)["id"]]}  # switch from counting: no repeat
    listing.numbers = [1, 2, 3]
    assert run() == ["BeagleMommy uploaded a new TikTok"]
    [post] = hook.sent
    assert card(post).texts == [heading(), "clip 2", f"-# <t:{video(2)['created']}:R>"]
    assert card(post).cover == "https://cdn/cover2.jpg"
    assert button_url(post) == f"https://www.tiktok.com/@beaglemommy/video/{video(2)['id']}"
    assert video(3)["id"] in state["tiktok"]["beaglemommy"]["seen"]  # skipped, not retried
    assert f"skipping video {video(3)['id']}, it belongs to another account" in capsys.readouterr().out  # never silently

    listing.numbers = [1, 2, 3, 4, 5]
    failures[video(4)["id"]] = HttpError(404, "{}", "x")  # any failure is tried again: a video is never lost to one
    failures[video(5)["id"]] = HttpError(503, "{}", "x")
    assert run() == []
    failures.clear()
    assert run() == ["BeagleMommy uploaded a new TikTok"] * 2
    assert [card(p).texts[1] for p in hook.sent[-2:]] == ["clip 4", "clip 5"]
    assert run() == []


def test_one_accounts_crash_doesnt_stop_the_others():
    config = notify.TikTokConfig(accounts=("Broken", "Fine"))
    state = {"streams": {}, "tiktok": {"broken": {"seen": []}, "fine": {"seen": []}}}
    hook = FakeWebhook()

    def details(handle, item):
        if handle == "broken":
            raise RuntimeError("an odd video")
        return {**item, "caption": "c", "url": "u"}
    with pytest.raises(RuntimeError, match="an odd video"):  # the run still fails, so the owner gets an email
        notify.check_tiktok(config, state, hook, ON_TIME, fetch=FakeTikTok(), list_videos=FakeListing(1), details=details)
    assert len(hook.sent) == 1 and state["tiktok"]["fine"]["seen"] == [video(1)["id"]]
    assert state["tiktok"]["broken"]["seen"] == []  # tried again next time


def test_an_unreadable_list_falls_back_to_counting(capsys):
    state, hook, listing, counts = {"streams": {}}, FakeWebhook(), FakeListing(1), FakeTikTok(104)
    listing.fail = HttpError(403, "Security Check", "x")
    assert notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, fetch=counts, list_videos=listing) == []
    assert state["tiktok"]["beaglemommy"] == {"video_count": 104}
    assert "the video list can't be read" in capsys.readouterr().out


def test_an_empty_list_is_only_trusted_for_an_account_known_to_have_no_videos(capsys):
    hook, counts, empty = FakeWebhook(), FakeTikTok(10), lambda handle: []
    state = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(1)["id"]]}}}  # it had videos: hidden from us?
    notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, fetch=counts, list_videos=empty)
    assert state["tiktok"]["beaglemommy"] == {"seen": [video(1)["id"]], "video_count": 10,
                                              "counting_since": notify.iso(ON_TIME)}
    assert "it lists no videos" in capsys.readouterr().out
    state = {"streams": {}}  # a new account is counted until its list shows something
    notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, fetch=counts, list_videos=empty)
    assert state["tiktok"]["beaglemommy"] == {"video_count": 10}
    state = {"streams": {}, "tiktok": {"beaglemommy": {"seen": []}}}  # known to have none
    notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, fetch=counts, list_videos=empty)
    assert state["tiktok"]["beaglemommy"] == {"seen": []} and hook.sent == []


def test_an_older_copy_of_the_list_changes_nothing():
    """Every change to state.json is a public commit: the same ids in another order aren't a change."""
    state = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(n)["id"] for n in (3, 2, 1)]}}}
    listing = FakeListing(1, 2, 3)
    run = lambda: notify.check_tiktok(TIKTOK_CONFIG, state, FakeWebhook(), ON_TIME, fetch=FakeTikTok(), list_videos=listing)
    before = json.dumps(state, sort_keys=True)
    for numbers in ([1, 2], [1, 2, 3]):  # a cached copy from before video 3, then the fresh one
        listing.numbers = numbers
        assert run() == [] and json.dumps(state, sort_keys=True) == before  # each change would be a commit
    listing.numbers = [1, 2, 3, 4]  # something really new is still remembered, newest first
    run()
    assert state["tiktok"]["beaglemommy"]["seen"] == [video(n)["id"] for n in (4, 3, 2, 1)]


def test_old_videos_are_never_new_even_when_pinned_again(capsys):
    state, hook = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(1)["id"]]}}}, FakeWebhook()
    pinned = video(3, created=int((ON_TIME - timedelta(days=400)).timestamp()))
    listing = lambda handle: [video(2), video(1), pinned]
    run = lambda: notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, fetch=FakeTikTok(), list_videos=listing)
    assert run() == ["BeagleMommy uploaded a new TikTok"]
    assert [button_url(p) for p in hook.sent] == [video(2)["url"]]
    assert f"not announcing video {video(3)['id']}, it is more than 2 days old" in capsys.readouterr().out
    assert run() == [] and capsys.readouterr().out == ""  # remembered: warned about once


def test_an_upload_from_just_before_counting_began_is_not_lost():
    """Regression: an upload between the last list read and the first count was skipped when the list came back."""
    state, hook = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(1)["id"]]}}}, FakeWebhook()
    listing, counts = FakeListing(1, 2), FakeTikTok(10)
    run = lambda at: notify.check_tiktok(TIKTOK_CONFIG, state, hook, at, force=True, fetch=counts, list_videos=listing)
    at = lambda unix: datetime.fromtimestamp(unix, timezone.utc)
    listing.fail = HttpError(503, "down", "x")
    run(at(video(2)["created"] + 1))  # video 2 is already in this first count, so no short notice will cover it
    listing.numbers.append(30)  # uploaded half a minute later
    counts.count = 11
    run(at(video(30)["created"] + 1))  # video 30 gets the short notice
    assert len(hook.sent) == 1 and "description" not in hook.sent[0]["embeds"][0]
    listing.fail = None
    run(at(video(30)["created"] + 60))  # the list is back: video 2 gets its post, video 30 isn't repeated
    assert [button_url(p) for p in hook.sent[1:]] == [video(2)["url"]]
    assert set(state["tiktok"]["beaglemommy"]) == {"seen"}


def test_a_slow_tiktok_never_runs_past_the_job_time_limit(monkeypatch, capsys):
    clock = [0, 10, 100, 200]
    monkeypatch.setattr(notify.time, "monotonic", lambda: clock.pop(0) if len(clock) > 1 else clock[0])
    looked = []
    listing = lambda handle: looked.append(handle) or [video(1)]
    config = notify.TikTokConfig(accounts=("One", "Two", "Three"))
    notify.check_tiktok(config, {"streams": {}}, FakeWebhook(), ON_TIME, fetch=FakeTikTok(), list_videos=listing)
    assert looked == ["one", "two"]
    assert "the next check starts with the accounts not looked at: @three" in capsys.readouterr().out


def test_a_new_account_without_videos_gets_its_first_upload_announced():
    """Regression: its empty list wasn't trusted, so the first upload was taken for the first look."""
    state, hook, counts, listing = {"streams": {}}, FakeWebhook(), FakeTikTok(0), FakeListing()
    run = lambda: notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, force=True, fetch=counts, list_videos=listing)
    run()  # its list is empty, the profile says 0 videos: nothing hidden, nothing to announce
    run()
    assert state["tiktok"]["beaglemommy"] == {"seen": []} and hook.sent == []
    assert "tiktok_trouble" not in state  # nothing failed this time: no outage is being timed
    listing.numbers.append(1)
    assert run() == ["BeagleMommy uploaded a new TikTok"]
    assert button_url(hook.sent[0]) == video(1)["url"]


def test_a_slow_tiktok_starts_the_next_check_where_it_stopped(monkeypatch, capsys):
    config = notify.TikTokConfig(accounts=("One", "Two", "Three", "Four"))
    state = {"streams": {}, "tiktok": {handle: {"seen": [video(1)["id"]]} for handle in ("one", "two", "three", "four")}}
    looked = []
    listing = lambda handle: looked.append(handle) or [video(1)]
    clock = [0, 10, 200]  # the budget runs out at the second account
    monkeypatch.setattr(notify.time, "monotonic", lambda: clock.pop(0) if len(clock) > 1 else clock[0])
    notify.check_tiktok(config, state, FakeWebhook(), ON_TIME, fetch=FakeTikTok(), list_videos=listing)
    assert looked == ["one"] and state["tiktok_resume"] == "two"
    assert "the next check starts with the accounts not looked at: @two, @three, @four" in capsys.readouterr().out
    notify.check_tiktok(config, state, FakeWebhook(), OFF_TIME, fetch=FakeTikTok(), list_videos=listing)  # not due
    assert state["tiktok_resume"] == "two"  # kept for the next real check
    clock[:] = [0]
    notify.check_tiktok(config, state, FakeWebhook(), ON_TIME, fetch=FakeTikTok(), list_videos=listing)
    assert looked == ["one", "two", "three", "four", "one"] and "tiktok_resume" not in state


def test_a_dropped_connection_is_an_outage_not_a_crash(monkeypatch):
    for error in (http.client.RemoteDisconnected("closed"), ConnectionResetError(10054, "reset"),
                  http.client.IncompleteRead(b"<html>half a page")):
        def urlopen(request, timeout):
            raise error
        monkeypatch.setattr(notify.urllib.request, "urlopen", urlopen)
        with pytest.raises(notify.urllib.error.URLError, match=type(error).__name__):
            notify.http("GET", "https://www.tiktok.com/embed/@beaglemommy", text=True)


def test_view_counts_and_covers_are_refreshed_from_the_list():
    """The way it runs for real: no details(), views only, a fresh cover link from TikTok each time."""
    state, hook = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(1)["id"]]}}}, FakeWebhook()
    views, looks = {"n": 0}, iter(range(100))
    listing = lambda handle: [{**video(n), "cover": f"https://cdn/fresh{next(looks)}.jpg", "stats": {"views": views["n"]}}
                              for n in sorted({1, 2, *extra}, reverse=True)]
    extra = set()
    run = lambda at: notify.check_tiktok(TIKTOK_CONFIG, state, hook, at, force=True, fetch=FakeTikTok(), list_videos=listing)
    assert run(ON_TIME) == ["BeagleMommy uploaded a new TikTok"]
    assert card(hook.sent[0]).texts[-1] == f"-# <t:{video(2)['created']}:R>"  # no views yet rather than a 0
    views["n"] = 300
    extra.add(3)  # and a new upload in the same run as the update
    assert run(ON_TIME + timedelta(hours=1)) == ["BeagleMommy uploaded a new TikTok"]
    [(message_id, payload)] = hook.edits
    assert message_id == "101" and payload == {
        "flags": 1 << 15,
        "components": [{"type": 17, "accent_color": 0xDB4263, "components": [
            {"type": 10, "content": heading()},
            {"type": 10, "content": video(2)["caption"]},
            {"type": 12, "items": [{"media": {"url": "https://cdn/fresh3.jpg"},  # TikTok's links expire: a fresh one
                                    "description": "Cover of BeagleMommy's new TikTok"}]},
            {"type": 10, "content": f"-# ▶️ 300 views · <t:{video(2)['created']}:R>"},
            {"type": 1, "components": [{"type": 2, "style": 5, "label": "View on TikTok", "url": video(2)["url"]}]},
        ]}],
        "allowed_mentions": {"parse": []},  # no name or avatar: an edit can't change them
    }
    followed = {post["id"]: post for post in state["tiktok"]["beaglemommy"]["posted"]}
    assert followed[video(2)["id"]] == {"id": video(2)["id"], "message_id": "101", "layout": "card",
                                        "posted_at": notify.iso(ON_TIME), "stats": {"views": 300}, "refreshes": 1}


def test_an_account_known_to_have_no_videos_doesnt_hide_an_outage():
    """TikTok answering every embed with an empty list looks normal for the one account that has no videos."""
    config = notify.TikTokConfig(accounts=("BeagleMommy", "Quiet"))
    state = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(1)["id"]]}, "quiet": {"seen": []}}}
    run = lambda at: notify.check_tiktok(config, state, FakeWebhook(), at, force=True, fetch=lambda handle: {
        "video_count": 0 if handle == "quiet" else 10, "avatar": ""}, list_videos=lambda handle: [])
    run(ON_TIME)
    with pytest.raises(ConfigError, match="hasn't been able to read any TikTok video list"):
        run(ON_TIME + timedelta(hours=3))


def test_hours_without_a_readable_list_fail_one_run():
    state, hook = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(1)["id"]]}}}, FakeWebhook()
    listing = FakeListing(1)
    listing.fail = HttpError(403, "Security Check", "x")
    run = lambda at: notify.check_tiktok(TIKTOK_CONFIG, state, hook, at, force=True, fetch=FakeTikTok(10),
                                         list_videos=listing)
    run(ON_TIME)
    assert state["tiktok_trouble"] == {"since": notify.iso(ON_TIME)}
    run(ON_TIME + timedelta(hours=2, minutes=59))
    with pytest.raises(ConfigError, match="hasn't been able to read any TikTok video list since"):
        run(ON_TIME + timedelta(hours=3))  # GitHub emails the owner about the failed run
    run(ON_TIME + timedelta(hours=9))  # once is enough
    listing.fail = None
    run(ON_TIME + timedelta(hours=10))  # it works again: a later outage gets its own email
    assert "tiktok_trouble" not in state


def test_posts_counted_differently_are_left_as_they_are():
    """Posts made with urlebird's likes and comments aren't rewritten to show views only."""
    posted = {"id": video(1)["id"], "message_id": "55", "posted_at": notify.iso(ON_TIME - timedelta(hours=2)),
              "stats": {"likes": 3, "comments": 1, "views": 50}, "refreshes": 0}
    state = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(1)["id"]], "posted": [posted]}}}
    hook = FakeWebhook()
    listing = lambda handle: [{**video(1), "stats": {"views": 90}}]
    notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, fetch=FakeTikTok(), list_videos=listing)
    assert hook.edits == [] and "posted" not in state["tiktok"]["beaglemommy"]


def test_a_cut_off_error_page_still_reports_its_status(monkeypatch):
    for failure in (http.client.IncompleteRead(b"<html>half a page"), ConnectionResetError(10054, "reset")):
        class CutOff(notify.urllib.error.HTTPError):
            def read(self, *args):
                raise failure

        def urlopen(request, timeout):
            raise CutOff(request.full_url, 503, "Service Unavailable", {}, None)
        monkeypatch.setattr(notify.urllib.request, "urlopen", urlopen)
        with pytest.raises(HttpError) as caught:
            notify.http("GET", "https://www.tiktok.com/embed/@beaglemommy", text=True)
        assert caught.value.status == 503


@pytest.mark.parametrize("error", [
    notify.urllib.error.URLError("RemoteDisconnected: closed"),
    discord_error(429, 0),  # a long rate limit: only a 400 means Discord will never take the update
    HttpError(503, "upstream connect error", "x"),
])
def test_a_refresh_discord_doesnt_answer_is_tried_again_without_failing_the_run(capsys, error):
    """Regression: a dropped edit failed the run and cost the account its new uploads until the next check."""
    posted = {"id": video(1)["id"], "message_id": "55", "posted_at": notify.iso(ON_TIME - timedelta(hours=2)),
              "stats": {"views": 50}, "refreshes": 0}
    state = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(1)["id"]], "posted": [posted]}}}
    hook = FakeWebhook()
    listing = lambda handle: [{**video(n), "stats": {"views": 90}} for n in (2, 1)]
    run = lambda: notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, fetch=FakeTikTok(), list_videos=listing)
    hook.fail_edit = error
    assert run() == ["BeagleMommy uploaded a new TikTok"]  # video 2 still gets its post
    assert "couldn't refresh the counts" in capsys.readouterr().out
    assert state["tiktok"]["beaglemommy"]["posted"][0]["refreshes"] == 0  # not counted as done
    hook.fail_edit = None
    assert run() == []
    assert [message_id for message_id, payload in hook.edits] == ["55"]


def test_checks_between_the_quarter_hours_dont_time_outages():
    """Regression: a new account that couldn't be read at all switched the outage timer on and off (a commit each)."""
    config = notify.TikTokConfig(accounts=("BeagleMommy", "Broken"))
    state = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(1)["id"]]}}}

    def listing(handle):
        if handle == "broken":
            raise HttpError(403, "Security Check", "x")
        return [video(1)]

    def no_profile(handle):
        raise notify.TikTokError("its profile can't be read either")
    notify.check_tiktok(config, state, FakeWebhook(), OFF_TIME, fetch=no_profile, list_videos=listing)
    assert "tiktok_trouble" not in state and "broken" not in state["tiktok"]  # looked at, but nothing to remember
    notify.check_tiktok(config, state, FakeWebhook(), ON_TIME, fetch=no_profile, list_videos=listing)
    assert "tiktok_trouble" not in state  # beaglemommy's list was read


def test_a_slow_check_between_the_quarter_hours_keeps_where_the_last_real_one_stopped(monkeypatch, capsys):
    config = notify.TikTokConfig(accounts=("One", "New", "Newer"))
    state = {"streams": {}, "tiktok": {"one": {"seen": [video(1)["id"]]}}, "tiktok_resume": "one"}
    clock = [0, 200]  # out of time by the first new account
    monkeypatch.setattr(notify.time, "monotonic", lambda: clock.pop(0) if len(clock) > 1 else clock[0])
    notify.check_tiktok(config, state, FakeWebhook(), OFF_TIME, fetch=FakeTikTok(), list_videos=lambda handle: [video(1)])
    assert state["tiktok_resume"] == "one"
    assert "the next check starts with the accounts not looked at: @new, @newer" in capsys.readouterr().out


def test_removing_every_tiktok_account_forgets_its_outage_timer():
    state = {"streams": {}, "tiktok": {"beaglemommy": {"seen": []}},
             "tiktok_trouble": {"since": notify.iso(ON_TIME - timedelta(days=9))}, "tiktok_resume": "beaglemommy"}
    assert notify.run_tiktok(Config(streamers=()), state, ON_TIME, force=True) == []
    assert state == {"streams": {}}  # an account added later doesn't inherit a 9-day-old outage


def test_a_first_upload_announced_while_counting_isnt_repeated_when_the_list_lags():
    """Regression: an account with no videos trusted its empty list even after its count had gone up."""
    state, hook = {"streams": {}, "tiktok": {"beaglemommy": {"seen": []}}}, FakeWebhook()
    listing, counts = FakeListing(), FakeTikTok(0)
    run = lambda at: notify.check_tiktok(TIKTOK_CONFIG, state, hook, at, force=True, fetch=counts, list_videos=listing)
    listing.fail = HttpError(503, "down", "x")
    run(ON_TIME - timedelta(hours=2))  # counting begins at 0 videos
    counts.count = 1
    run(ON_TIME)  # the first upload gets the short notice
    assert len(hook.sent) == 1 and "description" not in hook.sent[0]["embeds"][0]
    listing.fail = None
    run(ON_TIME + timedelta(minutes=15))  # the list is back but doesn't show the upload yet
    assert "lite_announced_at" in state["tiktok"]["beaglemommy"]
    listing.numbers.append(1)
    run(ON_TIME + timedelta(minutes=30))
    assert len(hook.sent) == 1 and state["tiktok"]["beaglemommy"] == {"seen": [video(1)["id"]]}


def test_a_failed_send_in_a_batch_doesnt_repeat_the_ones_already_posted():
    state, hook = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(1)["id"]]}}}, FakeWebhook()
    listing = FakeListing(1, 2, 3)
    details = lambda handle, item: {**item, "caption": "c", "url": f"https://x/{item['id']}"}
    real_post, attempts = hook.post, []

    def flaky_post(payload, files=None):
        attempts.append(payload)
        if len(attempts) == 2:
            raise TimeoutError("timed out")  # the second video's post times out
        return real_post(payload, files)
    hook.post = flaky_post
    run = lambda: notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, fetch=FakeTikTok(), list_videos=listing,
                                      details=details)
    assert run() == ["BeagleMommy uploaded a new TikTok"]
    assert run() == ["BeagleMommy uploaded a new TikTok"]  # only the one that timed out
    assert [button_url(p) for p in hook.sent] == [f"https://x/{video(2)['id']}", f"https://x/{video(3)['id']}"]
    assert len(attempts) == 3  # a timeout is never answered with the same video in another layout

    listing.numbers += [4, 5]  # a crash halfway through still remembers what was posted
    hook.post = lambda payload, files=None: (real_post(payload, files) if len(hook.sent) < 3
                                             else (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        run()
    seen = state["tiktok"]["beaglemommy"]["seen"]
    assert video(4)["id"] in seen and video(5)["id"] not in seen


def test_long_pages_dont_bring_old_videos_back():
    state, hook, listing = {"streams": {}}, FakeWebhook(), FakeListing(*range(1, 32))  # 31 videos on the page
    run = lambda: notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, fetch=FakeTikTok(), list_videos=listing,
                                      details=lambda handle, item: {**item, "caption": "", "url": "u"})
    for _ in range(4):
        assert run() == []
    assert hook.sent == []


def test_other_accounts_videos_dont_hide_a_real_new_one():
    state, hook = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(1)["id"]]}}}, FakeWebhook()
    listing = FakeListing(1, 2, 3, 4, 5)  # 2 is the account's new video; 3, 4 and 5 are someone else's, and newer

    def details(handle, item):
        return None if int(item["id"][-2:]) >= 3 else {**item, "caption": "mine", "url": "u"}
    assert notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, fetch=FakeTikTok(), list_videos=listing,
                               details=details) == ["BeagleMommy uploaded a new TikTok"]
    assert card(hook.sent[0]).texts[1] == "mine"


def test_a_video_list_outage_neither_loses_nor_repeats_announcements():
    state, hook = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(1)["id"]]}}}, FakeWebhook()
    listing, counts = FakeListing(1), FakeTikTok(10)
    details = lambda handle, item: {**item, "caption": "full post", "url": "u"}
    run = lambda at: notify.check_tiktok(TIKTOK_CONFIG, state, hook, at, force=True, fetch=counts,
                                         list_videos=listing, details=details)
    at = lambda unix: datetime.fromtimestamp(unix, timezone.utc)
    listing.fail = HttpError(503, "down", "x")
    run(at(video(1)["created"] + 0.5))  # the list goes down: the video count takes over, history is kept
    assert state["tiktok"]["beaglemommy"] == {"seen": [video(1)["id"]], "video_count": 10,
                                              "counting_since": notify.iso(at(video(1)["created"] + 0.5))}
    listing.numbers.append(2)
    counts.count = 11
    run(at(video(2)["created"]))  # an upload during the outage gets the short announcement
    assert len(hook.sent) == 1 and "description" not in hook.sent[0]["embeds"][0]
    listing.fail = None
    listing.numbers.append(3)  # another upload, after that announcement
    run(at(video(3)["created"] + 60))  # the list is back: video 2 isn't repeated, video 3 gets the full post
    assert len(hook.sent) == 2 and card(hook.sent[1]).texts[1] == "full post"
    assert {video(2)["id"], video(3)["id"]} <= set(state["tiktok"]["beaglemommy"]["seen"])
    assert set(state["tiktok"]["beaglemommy"]) == {"seen"}  # no counting leftovers


def test_a_new_webhook_starts_clean_in_the_new_channel(monkeypatch):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/1/a")
    monkeypatch.setenv("DISCORD_TIKTOK_WEBHOOK_URL", "https://discord.com/api/webhooks/2/b")
    state = {"streams": {"9": {"name": "X"}}, "tiktok": {"x": {"seen": ["1"], "posted": [{"id": "1"}]}}}
    notify.follow_webhook_changes(state)  # the first time it only notes which webhooks are in use
    assert state["streams"] and state["tiktok"]["x"]["posted"]
    assert all(len(value) == 12 for value in state["webhooks"].values())
    assert {"1", "2", "a", "b"}.isdisjoint(state["webhooks"].values())  # only hashes end up in public state
    notify.follow_webhook_changes(state)
    assert state["streams"]
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/3/c")  # Lil Kifu moved channel
    notify.follow_webhook_changes(state)
    assert state["streams"] == {} and state["tiktok"]["x"]["posted"]
    monkeypatch.setenv("DISCORD_TIKTOK_WEBHOOK_URL", "https://discord.com/api/webhooks/4/d")  # so did Lil Nao
    notify.follow_webhook_changes(state)
    assert "posted" not in state["tiktok"]["x"] and state["tiktok"]["x"]["seen"] == ["1"]


def test_tiktok_footer_shows_the_counts_there_are_and_the_upload_time():
    embed = notify.tiktok_video_embed("X", {"caption": "c", "stats": {"likes": 28, "comments": 7, "views": 561}})
    assert embed["footer"] == {"text": "❤️ 28 · 💬 7"}
    assert notify.tiktok_video_embed("X", {"stats": {"views": 15300}})["footer"] == {"text": "▶️ 15.3K views"}
    assert notify.tiktok_video_embed("X", {"stats": {"views": 1}})["footer"] == {"text": "▶️ 1 view"}
    assert "footer" not in notify.tiktok_video_embed("X", {"stats": {"views": 0}})  # never a misleading 0
    assert "footer" not in notify.tiktok_video_embed("X", {"caption": "c"})
    embed = notify.tiktok_video_embed("X", {"created": 7715854372013444385 >> 32})  # uploaded 2026-12-05 16:15 UTC
    assert embed["timestamp"].startswith("2026-12-05T16:15") and "timestamp" not in notify.tiktok_video_embed("X", {})
    assert [notify.compact(n) for n in (0, 999, 1000, 1234, 15300, 999_949, 999_999, 1_500_000, 999_999_999,
                                        2_000_000_000)] == [
        "0", "999", "1K", "1.2K", "15.3K", "999.9K", "1M", "1.5M", "1B", "2B"]  # never "1000K"


def test_counts_are_refreshed_after_1_3_6_and_24_hours():
    state, hook = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(1)["id"]]}}}, FakeWebhook()
    stats = {"likes": 0, "comments": 0}
    listing = lambda handle: [{"id": video(n)["id"], "created": video(n)["created"], "stats": dict(stats)} for n in (2, 1)]
    covers = iter(range(100))

    def details(handle, item):
        return {**item, "caption": "clip", "cover": f"https://cdn/fresh{next(covers)}.jpg",
                "url": f"https://www.tiktok.com/@beaglemommy/video/{item['id']}"}

    t0 = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
    run = lambda at: notify.check_tiktok(TIKTOK_CONFIG, state, hook, at, force=True, fetch=FakeTikTok(),
                                         list_videos=listing, details=details)
    uploaded_at = f"<t:{video(2)['created']}:R>"
    assert run(t0) == ["BeagleMommy uploaded a new TikTok"]
    assert card(hook.sent[0]).texts[-1] == f"-# ❤️ 0 · 💬 0 · {uploaded_at}"
    [post] = state["tiktok"]["beaglemommy"]["posted"]
    assert (post["message_id"], post["refreshes"], post["layout"]) == ("101", 0, "card")

    stats.update(likes=12, comments=3)
    run(t0 + timedelta(minutes=30))
    assert hook.edits == []  # too early
    run(t0 + timedelta(hours=1))
    [(message_id, payload)] = hook.edits
    assert message_id == "101" and card(payload).texts[-1] == f"-# ❤️ 12 · 💬 3 · {uploaded_at}"
    assert card(payload).cover == "https://cdn/fresh1.jpg"  # a fresh cover link
    run(t0 + timedelta(hours=3))  # nothing changed: no edit, but the 3-hour update is done
    assert len(hook.edits) == 1 and state["tiktok"]["beaglemommy"]["posted"][0]["refreshes"] == 2
    stats.update(likes=1500)
    run(t0 + timedelta(hours=6))
    assert card(hook.edits[-1][1]).texts[-1] == f"-# ❤️ 1.5K · 💬 3 · {uploaded_at}"
    hook.fail_edit = HttpError(404, json.dumps({"code": notify.UNKNOWN_MESSAGE}), "x")  # someone deleted the post
    stats.update(likes=2000)
    run(t0 + timedelta(hours=24))
    assert "posted" not in state["tiktok"]["beaglemommy"]
    assert len(hook.sent) == 1


def test_tiktok_videos_asks_the_panel(monkeypatch):
    def fake_http(method, url, **kwargs):
        if "nobody" in url:
            raise HttpError(404, '{"connected": false}', url)
        assert url == "https://panel.example/tiktok/videos?account=beaglemommy"
        return {"connected": True, "videos": [video(1)]}
    monkeypatch.setattr(notify, "http", fake_http)
    assert notify.tiktok_videos("https://panel.example", "beaglemommy") == [video(1)]
    assert notify.tiktok_videos("https://panel.example", "nobody") is None


def test_tiktok_profile_page_parsing(monkeypatch):
    data = {"__DEFAULT_SCOPE__": {"webapp.user-detail": {"statusCode": 0, "userInfo": {
        "user": {"uniqueId": "beaglemommy", "avatarLarger": "https://cdn/big.jpg"},
        "stats": {"videoCount": 104}, "itemList": []}}}}
    page = f'<html><script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">{json.dumps(data)}</script></html>'
    monkeypatch.setattr(notify, "http", lambda *a, **kw: page)
    assert notify.tiktok_profile("beaglemommy") == {"video_count": 104, "avatar": "https://cdn/big.jpg"}
    data["__DEFAULT_SCOPE__"]["webapp.user-detail"]["statusCode"] = 10221
    page = f'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">{json.dumps(data)}</script>'
    with pytest.raises(notify.TikTokError, match="10221"):
        notify.tiktok_profile("beaglemommy")
    page = "<html>captcha</html>"
    with pytest.raises(notify.TikTokError, match="no data"):
        notify.tiktok_profile("beaglemommy")


def test_parse_tiktok():
    assert notify.parse_tiktok("@BeagleMommy") == "BeagleMommy"
    assert notify.parse_tiktok("https://www.tiktok.com/@some.one_2?lang=en") == "some.one_2"
    assert notify.parse_tiktok("two words") is None


def test_state_is_only_written_when_it_changes(tmp_path):
    path = tmp_path / "state.json"
    state = notify.load_state(path)
    assert state == {"streams": {}}
    assert notify.save_state(state, path) is True
    assert notify.save_state(notify.load_state(path), path) is False


# --- TikTok cards: layout, pictures, fallbacks ----------------------------------------------------

def test_the_embed_list_tells_who_posted_by_their_tiktok_name(monkeypatch):
    controls = "".join(chr(c) for c in (*range(0x202A, 0x202F), *range(0x2066, 0x206A)))  # all nine of them
    page = embed_page(items=[embed_item("7710671384497769761")],
                      user={"nickname": f"  Nova \n ✨{controls} ", "avatarThumbUrl": "https://p16-sign.tiktokcdn.com/nova.jpeg"})
    monkeypatch.setattr(notify, "http", lambda *args, **kwargs: page)
    [listed] = notify.tiktok_embed_videos("renaissance.guild")
    # and without the direction controls, which would turn the rest of the heading around
    assert listed["nickname"] == "Nova ✨"
    assert "avatar" not in listed  # the profile picture isn't shown, so it isn't kept (or downloaded) either


def test_a_card_shows_who_posted_a_short_caption_and_the_cover():
    words = "word " * 60  # 300 characters
    posted = {**video(2, caption=words), "nickname": "Nova ✨", "stats": {"views": 1}}
    config = notify.TikTokConfig(ping="555", name="Lil Nao", avatar_url="https://cdn/nao.png")
    payload = notify.tiktok_card(config, "BeagleMommy", posted, cover="https://cdn/c.jpg")
    assert payload["components"][0] == {"type": 10, "content": "<@&555>"}  # no message text: the ping goes on top
    assert payload["allowed_mentions"] == {"parse": [], "roles": ["555"]}
    assert (payload["username"], payload["avatar_url"]) == ("Lil Nao", "https://cdn/nao.png")
    # the heading, the caption, the cover, the counts, the button: no profile picture next to the cover
    assert [part["type"] for part in payload["components"][1]["components"]] == [10, 10, 12, 10, 1]
    ping, title, caption = card(payload).texts[:3]
    assert title == heading("Nova ✨")  # the TikTok name, with the account as config.toml spells it under it
    assert caption == ("word " * 39).strip() + "…" and len(caption) <= notify.CAPTION_LIMIT  # cut at a word
    assert card(payload).cover == "https://cdn/c.jpg"
    assert card(payload).texts[-1] == f"-# ▶️ 1 view · <t:{posted['created']}:R>"
    assert button_url(payload) == posted["url"]
    long_name = card(notify.tiktok_card(notify.TikTokConfig(), "x", {"nickname": "N" * 80})).texts[0]
    assert long_name.startswith("## " + "N" * 63 + "… uploaded a new TikTok!")


def test_a_card_footer_shows_every_count_there_is():
    footer = notify._card_footer({"stats": {"likes": 1500, "comments": 3, "views": 999_999}, "created": 5})
    assert footer == "-# ❤️ 1.5K · 💬 3 · ▶️ 1M views · <t:5:R>"
    assert notify._card_footer({"stats": {"views": 0}}) == ""  # never a misleading 0


def test_a_card_without_cover_or_caption_still_says_who_posted():
    payload = notify.tiktok_card(notify.TikTokConfig(), "some.one_2", {"caption": " \n "})
    [container] = payload["components"]
    assert [part["type"] for part in container["components"]] == [10, 1]  # the heading and the button
    # Discord shows a backslash inside a link's [text] as it is, and one "_" can't make italics there
    assert card(payload).texts == [r"## some.one\_2 uploaded a new TikTok!" + "\n" +
                                   "-# [@some.one_2](https://www.tiktok.com/@some.one_2)"]
    assert button_url(payload) == "https://www.tiktok.com/@some.one_2"
    assert "username" not in payload and "avatar_url" not in payload
    # two can (_b_), so such an account is written out, escaped, without the link
    assert card(notify.tiktok_card(notify.TikTokConfig(), "a_b_c", {})).texts[0].endswith("\n" + r"-# \@a\_b\_c")


def test_a_caption_of_only_hashtags_is_small_and_grey():
    def caption_of(text):
        return card(notify.tiktok_card(notify.TikTokConfig(), "x", {"caption": text})).texts[1:]
    assert caption_of("#wherewindsmeetgame #wwm\n\n#wherewindsmeet ") == ["-# #wherewindsmeetgame #wwm #wherewindsmeet"]
    assert caption_of("#a" + chr(0x3000) + "#b\t#c\r\n#d") == ["-# #a #b #c #d"]  # on one line: subtext is one line
    hostile = "#a*b* #@everyone #<@1> ## #[x](https://evil.example)"
    assert caption_of(hostile) == ["-# " + notify._card_caption(hostile)]  # escaped as any caption
    assert caption_of(hostile)[0].startswith(r"-# #a\*b\* #\@everyone #\<@1\> ## #\[x\]")
    assert caption_of("## #wwm") == [r"-# \## #wwm"]  # never a heading, at the start of the line either
    many = " ".join(f"#tag{n}" for n in range(60))
    [shown] = caption_of(many)
    assert shown.startswith("-# #tag0 #tag1 ") and shown.endswith("…") and len(shown) <= 3 + notify.CAPTION_LIMIT
    # with any other word it is a caption like any other, and a lone "#" is no hashtag
    assert caption_of("new build #wwm") == ["new build #wwm"]
    assert caption_of("#wwm @friend") == ["#wwm @friend"]
    assert caption_of("# big news") == [r"\# big news"]
    assert caption_of("#wwm # #fyp") == ["#wwm # #fyp"]
    assert caption_of(" \n ") == []


def test_an_account_starting_like_here_or_everyone_is_still_a_link_and_never_a_mention():
    """Discord draws no link whose text starts like @here or @everyone (in any case), and a bare @here is a mention."""
    def account_line(account):
        return card(notify.tiktok_card(notify.TikTokConfig(), account, {})).texts[0].split("\n")[1]
    for account in ("heretic", "Hereford", "HERE", "here", "everyone", "Everyone.fan", "here_x"):
        assert account_line(account) == f"-# @[{account}](https://www.tiktok.com/@{account.lower()})"
    for account, shown in (("here_we_go", r"-# \@here\_we\_go"), ("everyone__x", r"-# \@everyone\_\_x")):
        assert account_line(account) == shown
    assert account_line("spearhere") == "-# [@spearhere](https://www.tiktok.com/@spearhere)"


@pytest.mark.parametrize("caption, shown", [
    ("see https://youtube.com/@my_channel *now* <https://x.y/a_b> @here",
     r"see https://youtube.com/@my\_channel \*now\* \<https://x.y/a\_b\> \@here"),
    # Discord's own channel, message and file links end where their ids do, and the rest is read as text
    ("https://discord.com/channels/1/2/3[Free_Nitro](https://evil.example/claim)",
     r"https://discord.com/channels/1/2/3\[Free\_Nitro\](https://evil.example/claim)"),
    ("https://discord.com/channels/@me/@everyone", r"https://discord.com/channels/@me/\@everyone"),
    ("https://cdn.discordapp.com/attachments/1/2/a.png@here||x||",
     r"https://cdn.discordapp.com/attachments/1/2/a.png\@here\|\|x\|\|"),
    # a link ends at U+FEFF, a space to Discord (JavaScript's \s) but not to Python
    ("https://youtu.be/abc\ufeff@everyone [x](https://evil.example)",
     "https://youtu.be/abc\ufeff\\@everyone \\[x\\](https://evil.example)"),
    # Discord's link takes in the backslash of a "\<" after it: that "<" can start an autolink, never a mention
    ("https://a.com<https://>[x](https://evil.example)", r"https://a.com\<https://\>\[x\](https://evil.example)"),
    ("https://x.y/a<@123>", r"https://x.y/a\<@123\>"),
])
def test_a_link_in_a_caption_is_escaped_like_the_rest_of_it(caption, shown):
    """No part of a caption is left as typed, not even a link: Discord ends some links early, and whatever a link
    left raw would be read as markdown ([masked](links), @everyone pills). The price: a "_" or "*" in a link gets
    a backslash, which Discord turns into a "/" of the address."""
    assert card(notify.tiktok_card(notify.TikTokConfig(), "x", {"caption": caption})).texts[1] == shown
    heading_line = card(notify.tiktok_card(notify.TikTokConfig(), "x", {"nickname": caption})).texts[0].split("\n")[0]
    assert "://" not in heading_line  # and a name never becomes a link at all


def test_card_text_cant_make_headings_lists_mentions_or_links():
    caption = ("# Big\n  -# small\n\n\n\n<@123> <t:1:R> [free](https://evil.example) *bold* #wwm\n## also big\r# cr\r\n"
               "- # in a list\n+ item\n* star\n3. three\n\ufeff#\ufeffbig\n@everyone @here hi")
    payload = notify.tiktok_card(notify.TikTokConfig(), "x", {"caption": caption, "nickname": "### Boss <@&1>"})
    title, text = card(payload).texts
    assert title.startswith(r"## \### Boss \<@&1\> uploaded a new TikTok!")
    assert text == "\n".join([r"\# Big", r"  \-# small", "",
                              r"\<@123\> \<t:1:R\> \[free\](https://evil.example) \*bold\* #wwm", r"\## also big",
                              r"\# cr", r"\- # in a list", r"\+ item", r"\* star", r"3\. three",
                              "\ufeff\\#\ufeffbig", r"\@everyone \@here hi"])
    assert payload["allowed_mentions"] == {"parse": []}
    for nickname, shown in (("#", r"## \# uploaded"), ("https://evil.example/claim", r"## https:\/\/evil.example/claim"),
                            ("http://evil.example/login", r"## http:\/\/evil.example/login")):
        assert card(notify.tiktok_card(notify.TikTokConfig(), "x", {"nickname": nickname})).texts[0].startswith(shown)


def test_card_text_cant_make_an_everyone_or_here_pill_at_the_start_of_a_longer_word():
    """Discord's mention rule ^@(?:everyone|here) has no word boundary: left as typed, "@heretic" is drawn as an
    @here pill followed by "tic", in a caption as in a name."""
    caption = "@everyones fav @hereandnow ok@heretic @everyone1"
    assert notify._card_caption(caption) == r"\@everyones fav \@hereandnow ok\@heretic \@everyone1"
    title = card(notify.tiktok_card(notify.TikTokConfig(), "x", {"nickname": "@heretic"})).texts[0]
    assert title.startswith(r"## \@heretic uploaded")


@pytest.mark.parametrize("caption, shown", [
    ("hi @\feveryone @he\fre", r"hi \@everyone \@here"),  # Discord deletes form feeds before reading a message
    ("1\f. first\n2\f. second", "1\\. first\n2\\. second"),
    ("#\f big", r"\# big"),
    # after an empty line, one backslash as anywhere else: two would show one of them
    ("outfit\n\n- top\n+ cheap\n\n# big\n\n3. three", "outfit\n\n\\- top\n\\+ cheap\n\n\\# big\n\n3\\. three"),
])
def test_form_feeds_and_empty_lines_cant_get_markdown_past_the_escaping(caption, shown):
    assert notify._card_caption(caption) == shown


def test_card_text_cant_make_spoilers_strikethrough_code_or_a_link_or_mention_behind_a_backslash():
    """A typed backslash is escaped too: left as it is, it would escape the backslash put in front of a "[" or
    "@", and Discord would read what follows as a [masked](link) or an @everyone pill."""
    caption = "||spoiler|| ~~gone~~ `code` \\[free nitro](https://evil.example/claim) \\@everyone"
    text = card(notify.tiktok_card(notify.TikTokConfig(), "x", {"caption": caption})).texts[1]
    assert text == r"\|\|spoiler\|\| \~\~gone\~\~ \`code\` \\\[free nitro\](https://evil.example/claim) \\\@everyone"
    title = card(notify.tiktok_card(notify.TikTokConfig(), "x", {"nickname": "\\[x](tel:5551234)"})).texts[0]
    assert title.startswith(r"## \\\[x\](tel:5551234) uploaded")  # a tel: link has no "://" to break


def test_card_text_cant_make_lists_or_headings_with_long_numbers_indents_or_tabs():
    caption = "\n".join(["#\tbig", "10. ten", " 3. three", "3.\tthree", "\t- item", "\t4. four"])
    assert notify._card_caption(caption) == "\n".join(
        ["\\#\tbig", r"10\. ten", r" 3\. three", "3\\.\tthree", "\t\\- item", "\t4\\. four"])


@pytest.mark.parametrize("caption, shown", [
    # Discord's heading rule takes any JavaScript \s after the "#": a no-break or an ideographic space too
    ("big news\n#\u00a0part 2 out now", "big news\n\\#\u00a0part 2 out now"),
    ("\u3000##\u3000x", "\\##\u3000x"),
    ("x\n###\u2003y", "x\n\\###\u2003y"),
    # and a line break, which makes the next line the heading
    ("rate it 1-10\n#\nfollow for more", "rate it 1-10\n\\#\nfollow for more"),
])
def test_a_heading_cant_start_with_other_spaces_or_a_line_break_after_its_hash(caption, shown):
    assert notify._card_caption(caption) == shown


@pytest.mark.parametrize("caption, shown", [
    # Discord turns a tab into four spaces before it looks for lists: "-<tab>top" is a bullet
    ("outfit details\n-\ttop: zara\n-\tjeans: levis", "outfit details\n\\-\ttop: zara\n\\-\tjeans: levis"),
    ("+\ty", "\\+\ty"),
])
def test_a_bullet_followed_by_a_tab_is_no_list(caption, shown):
    assert notify._card_caption(caption) == shown


def test_a_long_caption_is_cut_between_words_or_whole_characters():
    limit = notify.CAPTION_LIMIT
    assert notify._card_caption("x" * limit) == "x" * limit  # exactly the limit: nothing cut
    assert notify._card_caption("x" * (limit + 1)) == "x" * (limit - 1) + "…"
    early = "a " + "x" * 300  # the only space comes early: cutting there would leave almost nothing
    assert notify._card_caption(early) == early[:limit - 1] + "…"
    family = "x" * (limit - 3) + "👨\u200d👩\u200d👧" + "y" * 50  # three emoji joined into one, cut in the middle
    assert notify._card_caption(family) == "x" * (limit - 3) + "…"
    flag = "x" * (limit - 2) + "🇹🇷🇺🇸"  # cut between the two letters of a flag
    assert notify._card_caption(flag) == "x" * (limit - 2) + "…"
    accent = "x" * (limit - 2) + "e\u0301" + "y" * 50  # an e and its accent, as two characters: kept together
    assert notify._card_caption(accent) == "x" * (limit - 2) + "…"
    tone = "x" * (limit - 2) + "\U0001F44D\U0001F3FD" + "y" * 50  # a thumbs-up and its skin tone
    assert notify._card_caption(tone) == "x" * (limit - 2) + "…"
    england = "\U0001F3F4\U000E0067\U000E0062\U000E0065\U000E006E\U000E0067\U000E007F"  # a flag spelled in tags
    assert notify._card_caption("x" * (limit - 3) + england + "y" * 50) == "x" * (limit - 3) + "…"
    turkey, usa = "\U0001F1F9\U0001F1F7", "\U0001F1FA\U0001F1F8"  # a whole flag before the cut stays
    assert notify._card_caption("x" * (limit - 3) + turkey + usa + "y" * 50) == "x" * (limit - 3) + turkey + "…"
    assert notify._card_caption("x" * (limit - 2) + "\U0001F1FF\U0001F1E6" + "y" * 50) == "x" * (limit - 2) + "…"


def test_a_long_caption_is_cut_at_line_breaks_too_and_never_before_its_middle():
    limit = notify.CAPTION_LIMIT
    tags = "\n".join(f"#tag{n:03d}" for n in range(40))  # no spaces: a line break is the only break
    assert notify._card_caption(tags) == tags[:tags.rfind("\n", 0, limit - 1)] + "…"
    for at, cut_there in ((limit // 2, False), (limit // 2 + 1, True)):  # a break past the middle is used
        text = "a" * at + " " + "b" * 300
        assert notify._card_caption(text) == (text[:at] if cut_there else text[:limit - 1]) + "…"
    assert notify._card_caption("x" * 150 + "  " + "y" * 100) == "x" * 150 + "…"  # no space before the "…"
    assert notify._card_caption("a\r\r\r\rb") == "a\n\nb"  # a lone \r is a line break too


def test_the_cover_is_uploaded_so_it_outlives_tiktoks_link(images):
    """TikTok's cover links expire after about two days; a card shows a copy uploaded to Discord."""
    state, hook = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(1)["id"]]}}}, FakeWebhook()
    views = {"n": 5}
    listing = lambda handle: [{**video(n), "nickname": "Beagle", "avatar": "https://cdn/avatar.jpg",
                               "stats": {"views": views["n"]}} for n in (2, 1)]
    images.images = {video(2)["cover"]: (JPEG, "jpg"), "https://cdn/avatar.jpg": (PNG, "png")}
    run = lambda at: notify.check_tiktok(TIKTOK_CONFIG, state, hook, at, force=True, fetch=FakeTikTok(),
                                         list_videos=listing)
    assert run(ON_TIME) == ["BeagleMommy uploaded a new TikTok"]
    [post], [files] = hook.sent, hook.uploads
    assert files == [("cover.jpg", JPEG)] and images.asked == [video(2)["cover"]]  # never a profile picture
    assert card(post).cover == "attachment://cover.jpg"
    assert post["attachments"] == [{"id": 0, "filename": "cover.jpg"}]
    [followed] = state["tiktok"]["beaglemommy"]["posted"]
    assert followed["files"] == {"cover.jpg": "1010"}  # Discord's id for it

    views["n"] = 90
    images.images.clear()  # updates never download anything again
    run(ON_TIME + timedelta(hours=1))
    [(message_id, update)] = hook.edits
    # kept as it is: Discord finds attachment://<file> on an edit by the filename listed with the id
    assert message_id == "101" and update["attachments"] == [{"id": "1010", "filename": "cover.jpg"}]
    assert card(update).cover == "attachment://cover.jpg"
    assert card(update).texts[-1].startswith("-# ▶️ 90 views")
    assert hook.uploads == [files]  # and nothing uploaded again
    pinged = notify.TikTokConfig(ping="everyone")
    assert notify.tiktok_card_update(pinged, "BeagleMommy", video(2), followed)["allowed_mentions"] == {"parse": []}


def test_a_cover_that_cant_be_downloaded_is_linked_instead(images, capsys):
    hook = FakeWebhook()  # TikTok's image server refuses the download
    posted = notify.post_tiktok_video(TIKTOK_CONFIG, hook, "BeagleMommy", video(2))
    assert posted == {"message_id": "101", "layout": "card"} and hook.uploads == [None]
    assert card(hook.sent[0]).cover == video(2)["cover"]
    assert "couldn't download the cover (HTTP 403), so it is linked instead" in capsys.readouterr().out


def test_without_time_left_the_cover_is_linked(images, capsys):
    """Downloads are what can make a check outlast the job, so they stop once the TikTok budget is spent."""
    images.images = {video(2)["cover"]: (JPEG, "jpg")}
    entry, hook = {"seen": [video(1)["id"]]}, FakeWebhook()
    notify.announce_videos(TIKTOK_CONFIG, entry, "BeagleMommy", [video(2), video(1)], hook, deadline=0)
    assert images.asked == [] and hook.uploads == [None] and card(hook.sent[0]).cover == video(2)["cover"]
    assert "no time left to download the cover, so it is linked instead" in capsys.readouterr().out
    notify.announce_videos(TIKTOK_CONFIG, entry, "BeagleMommy", [video(3), video(2)], hook,
                           deadline=time.monotonic() + 60)
    assert images.asked == [video(3)["cover"]]
    notify.post_tiktok_video(TIKTOK_CONFIG, hook, "BeagleMommy", {**video(4), "cover": ""}, deadline=0)
    assert "no time left" not in capsys.readouterr().out  # nothing to download, nothing to say


def test_a_cover_downloaded_only_past_the_deadline_is_uploaded_untrimmed(monkeypatch, capsys):
    """Trimming may install Pillow first: begun only within the check's budget, it fits the job's time limit."""
    clock = [100.0]

    def download(url):
        clock[0] += 5  # the check's budget runs out meanwhile
        return JPEG, "jpg"
    trimmed = []
    monkeypatch.setattr(notify.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(notify, "fetch_image", download)
    monkeypatch.setattr(notify, "trim_cover", lambda data, extension, account: trimmed.append(data) or (PNG, "png"))
    hook = FakeWebhook()
    notify.post_tiktok_video(TIKTOK_CONFIG, hook, "BeagleMommy", video(2), deadline=103)
    assert trimmed == [] and hook.uploads == [[("cover.jpg", JPEG)]]
    assert "TikTok @BeagleMommy: no time left to trim the cover, so it is uploaded as it is" in capsys.readouterr().out
    notify.post_tiktok_video(TIKTOK_CONFIG, hook, "BeagleMommy", video(3), deadline=clock[0] + 10)  # 5 s to spare
    assert trimmed == [JPEG] and hook.uploads[-1] == [("cover.png", PNG)]


@pytest.mark.parametrize("config, sources", [
    (TIKTOK_CONFIG, {"list_videos": FakeListing(1, 2, 3)}),  # the embed's list
    (CONNECTED, {"list_videos": no_list, "fetch_videos": FakeVideos([video(1), video(2), video(3)])}),  # official API
])
def test_downloads_stop_once_the_checks_time_budget_is_spent(monkeypatch, images, capsys, config, sources):
    """A download can take IMAGE_TIMEOUT: past TIKTOK_BUDGET covers are linked, so the job ends in time (one
    cancelled at its time limit never saves what it posted, and the next run posts it again). Decided per video."""
    images.images = {video(n)["cover"]: (JPEG, "jpg") for n in (2, 3)}
    state, hook = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(1)["id"]]}}}, FakeWebhook()
    clock = [0, 1, 1, notify.TIKTOK_BUDGET + 1]  # the check starts, looks at the account, posts video 2, then 3
    monkeypatch.setattr(notify.time, "monotonic", lambda: clock.pop(0) if len(clock) > 1 else clock[0])
    assert notify.check_tiktok(config, state, hook, ON_TIME, fetch=FakeTikTok(), **sources) == [
        "BeagleMommy uploaded a new TikTok"] * 2
    assert hook.uploads == [[("cover.jpg", JPEG)], None] and images.asked == [video(2)["cover"]]
    assert "no time left to download the cover, so it is linked instead" in capsys.readouterr().out


@pytest.mark.parametrize("error", [TypeError("an answer nobody expected"), AttributeError("'list' has no 'get'"),
                                   KeyError("components"), RecursionError("maximum recursion depth exceeded")])
def test_whatever_reading_discords_answer_raises_the_post_still_counts(monkeypatch, images, error):
    """The post is out: a failure after it would leave the video unseen, and the next check would post it again."""
    images.images = {video(2)["cover"]: (JPEG, "jpg")}

    def unreadable(message, filenames):
        raise error
    monkeypatch.setattr(notify, "_attachment_ids", unreadable)
    entry, hook = {"seen": [video(1)["id"]]}, FakeWebhook()
    listed = [{**video(2), "stats": {"views": 5}}, video(1)]
    assert notify.announce_videos(TIKTOK_CONFIG, entry, "BeagleMommy", listed, hook, now=ON_TIME) == [
        "BeagleMommy uploaded a new TikTok"]
    assert video(2)["id"] in entry["seen"] and "posted" not in entry and len(hook.sent) == 1  # posted, not followed


def test_ids_listed_only_under_attachments_are_found_too(images):
    """Should Discord list the uploads under "attachments" rather than on the card's pictures, they are still kept."""
    images.images = {video(2)["cover"]: (JPEG, "jpg")}
    hook = FakeWebhook()
    real_post = hook.post

    def post(payload, files=None):
        message = real_post(payload, files)
        for media in pictures(message["components"]):
            media.pop("attachment_id", None)
        message["attachments"] = [{"id": 777, "filename": "cover.jpg"}, {"id": 778, "filename": "other.png"}, "odd"]
        return message
    hook.post = post
    assert notify.post_tiktok_video(TIKTOK_CONFIG, hook, "BeagleMommy", video(2)) == {
        "message_id": "101", "layout": "card", "files": {"cover.jpg": "777"}}


def test_a_post_whose_uploads_discord_doesnt_show_is_never_updated(images, capsys, monkeypatch):
    """An update lists the files to keep; without the cover's id, it would remove the cover."""
    images.images = {video(2)["cover"]: (JPEG, "jpg")}
    state, hook = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(1)["id"]]}}}, FakeWebhook()
    hook.hide_ids = True
    listing = lambda handle: [{**video(n), "stats": {"views": 5}} for n in (2, 1)]
    assert notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, fetch=FakeTikTok(),
                               list_videos=listing) == ["BeagleMommy uploaded a new TikTok"]
    assert state["tiktok"]["beaglemommy"] == {"seen": [video(2)["id"], video(1)["id"]]}  # posted, not followed
    assert "Discord's answer doesn't show where cover.jpg went" in capsys.readouterr().out

    def unreadable(message, filenames):
        raise TypeError("an answer nobody expected")
    monkeypatch.setattr(notify, "_attachment_ids", unreadable)
    hook = FakeWebhook()  # the post is out: reading the answer must not fail, or the next check posts it again
    assert notify.post_tiktok_video(TIKTOK_CONFIG, hook, "BeagleMommy", video(2)) == {
        "message_id": "101", "layout": "card", "files": {}, "follow": False}


def test_what_discord_refuses_is_posted_with_links_then_as_an_embed(images, capsys):
    """A refusal means nothing was posted, so another layout is safe; anything else is retried at the next check."""
    images.images = {video(2)["cover"]: (JPEG, "jpg")}
    for refusal in (discord_error(400, 50035), discord_error(413, 40005), discord_error(415, 0)):
        hook = FakeWebhook()
        hook.fail_send = [refusal]  # the upload is refused
        assert notify.post_tiktok_video(TIKTOK_CONFIG, hook, "BeagleMommy", video(2)) == {"message_id": "101",
                                                                                         "layout": "card"}
        assert card(hook.sent[0]).cover == video(2)["cover"] and hook.uploads == [None]
        assert "Discord refused the uploaded cover" in (out := capsys.readouterr().out)
        assert "posting with a link to it instead" in out

    hook = FakeWebhook()
    hook.fail_send = [discord_error(413, 40005), discord_error(400, 50035)]  # the card isn't taken either
    caption = "@everyones x\n# FREE NITRO\n- step one\n1. claim"  # an embed draws headings, lists and pills too
    assert notify.post_tiktok_video(TIKTOK_CONFIG, hook, "BeagleMommy", {**video(2), "caption": caption}) == {
        "message_id": "101"}
    assert hook.sent[0]["embeds"][0]["image"] == {"url": video(2)["cover"]}  # the embed from before cards
    assert hook.sent[0]["embeds"][0]["description"] == "\\@everyones x\n\\# FREE NITRO\n\\- step one\n1\\. claim"
    assert "posting a plain embed instead" in capsys.readouterr().out

    hook = FakeWebhook()
    hook.fail_send = [discord_error(400, 50035)] * 3
    with pytest.raises(HttpError):  # refused in every layout: the post is tried again at the next check
        notify.post_tiktok_video(TIKTOK_CONFIG, hook, "BeagleMommy", video(2))
    for error in (HttpError(502, "Bad Gateway", "x"), discord_error(429, 0), discord_error(404, notify.UNKNOWN_WEBHOOK)):
        hook = FakeWebhook()
        hook.fail_send = [error]
        with pytest.raises(HttpError):  # maybe posted after all, or a problem no other layout solves
            notify.post_tiktok_video(TIKTOK_CONFIG, hook, "BeagleMommy", video(2))
        assert hook.fail_send == [] and hook.sent == []  # tried once


# --- Trimming a cover's black bars -------------------------------------------------------------------

def raster(width, height, top, bottom, black=0, light=200, lines=None):
    """The brightest of R, G and B of each pixel of a letterboxed cover: `top` and `bottom` rows of `black`,
    the picture's rows `light` in between, and any rows `lines` gives ({row: bytes}) instead."""
    rows = [bytes([black]) * width] * top + [bytes([light]) * width] * (height - top - bottom)
    rows += [bytes([black]) * width] * bottom
    for row, line in (lines or {}).items():
        rows[row] = line
    return b"".join(rows)


def test_black_bars_above_and_below_a_picture_are_found():
    # a 16:9 clip in a 9:16 frame: 656 rows of black above it and below it
    assert notify.find_bars(raster(1080, 1920, 656, 656), 1080, 1920) == (656, 1264)
    assert notify.find_bars(raster(1080, 1920, 650, 662), 1080, 1920) == (650, 1258)  # a few rows off centre
    # video black is 0, or 16 in the TV range; JPEG makes it a little lighter at times, never grey
    for black in (16, 24):
        assert notify.find_bars(raster(1080, 1920, 656, 656, black=black), 1080, 1920) == (656, 1264)
    assert notify.find_bars(raster(1080, 1920, 656, 656, black=25), 1080, 1920) is None


def test_the_black_of_a_bar_is_the_middle_shade_of_its_outer_rows():
    """JPEG's noise makes a bar's black uneven. Its black is the middle shade of its four outermost rows: not
    its darkest or its brightest pixels, nor one odd row at the edge."""
    noisy = bytes([12, 16, 20]) * 360  # TV black, give or take 4
    lines = {row: noisy for row in [*range(656), *range(1264, 1920)]}
    assert notify.find_bars(raster(1080, 1920, 656, 656, lines=lines), 1080, 1920) == (656, 1264)
    edge = bytes([10, 22]) * 540  # 16 on average, but no pixel of it is
    lines = {0: edge, 1919: edge}
    assert notify.find_bars(raster(1080, 1920, 656, 656, black=16, lines=lines), 1080, 1920) == (656, 1264)


def test_only_a_pair_of_bars_counts():
    """One dark side alone, or one much thicker than the other, is part of the picture: a night sky, say."""
    assert notify.find_bars(raster(100, 1000, 300, 0), 100, 1000) is None
    assert notify.find_bars(raster(100, 1000, 0, 300), 100, 1000) is None
    assert notify.find_bars(raster(100, 1000, 300, 224), 100, 1000) is None  # under 3/4 of the other one
    assert notify.find_bars(raster(100, 1000, 300, 225), 100, 1000) == (300, 775)
    assert notify.find_bars(raster(100, 1000, 225, 300), 100, 1000) == (225, 700)
    both = raster(100, 1000, 300, 300)
    tinted = both[:-300 * 100] + bytes([5]) * 300 * 100  # the bottom one a different black
    assert notify.find_bars(tinted, 100, 1000) is None
    assert notify.find_bars(both[:-300 * 100] + bytes([4]) * 300 * 100, 100, 1000) == (300, 700)


def test_a_bar_ends_at_the_first_row_with_text_a_logo_or_a_light():
    def row(*lit, level=0, value=255):
        line = bytearray([level]) * 1080
        for x in lit:
            line[x] = value
        return bytes(line)
    found = lambda line: notify.find_bars(raster(1080, 1920, 656, 656, lines={500: line}), 1080, 1920)
    assert found(row(10, 20, 30, 40)) == (500, 1264)  # 4 lit pixels of 1080: text, kept with the picture
    assert found(row(10, 20, 30)) == (656, 1264)  # 3 (0.3 %) are JPEG's noise
    assert found(row(10, 20, 30, 40, value=12)) == (656, 1264)  # no brighter than black + 12: noise
    assert found(row(10, 20, 30, 40, value=13)) == (500, 1264)
    assert found(row(level=3)) == (656, 1264)  # a row a shade lighter is still bar
    assert found(row(level=4)) == (500, 1264)  # a lighter one is picture
    # a bar stops at the picture, however dark the picture is
    assert notify.find_bars(raster(1080, 1920, 656, 656, light=4), 1080, 1920) == (656, 1264)


def test_a_black_or_tiny_cover_is_left_as_it_is():
    assert notify.find_bars(bytes(1080 * 1920), 1080, 1920) is None  # a black first frame
    assert notify.find_bars(bytes(1080 * 1921), 1080, 1921) is None
    assert notify.find_bars(bytes([200]), 1, 1) is None


def test_bars_are_only_trimmed_when_discord_then_shows_the_picture_larger():
    # Discord fits a card's picture into 550 x 350: a tall one is as tall as that, whatever its bars
    assert notify.find_bars(raster(100, 1000, 101, 101), 100, 1000) == (101, 899)  # 1.253 times larger
    assert notify.find_bars(raster(100, 1000, 100, 99), 100, 1000) is None  # 1.248 times
    # a wide frame is as wide as Discord shows it already: its letterbox stays
    assert notify.find_bars(raster(1920, 1080, 138, 138), 1920, 1080) is None
    # and a wide picture is at most 550 wide: trimmed, it gains only up to that width
    assert notify.find_bars(raster(1000, 820, 92, 92), 1000, 820) == (92, 728)  # 1.29 times larger
    assert notify.find_bars(raster(1000, 780, 150, 150), 1000, 780) is None  # 1.23 times
    # Discord never enlarges a picture: a small cover gains only up to its own size
    assert notify.find_bars(raster(360, 640, 160, 160), 360, 640) == (160, 480)
    assert notify.find_bars(raster(200, 280, 20, 20), 200, 280) is None  # 200 x 240 is already shown as it is
    assert notify.find_bars(raster(200, 400, 60, 60), 200, 400) is None  # 200 x 280 only 1.14 times larger


def test_what_is_left_must_still_look_like_a_video():
    assert notify.find_bars(raster(1000, 2000, 800, 800), 1000, 2000) == (800, 1200)  # 2.5 : 1
    assert notify.find_bars(raster(1000, 2000, 800, 801), 1000, 2000) is None  # a strip: a title on black, say


def letterboxed(size=(540, 960), picture=(0, 300, 540, 660), mode="RGB", fmt="JPEG", **save):
    """A cover with black bars: a frame of `size`, black, with a picture where the box `picture` says."""
    from PIL import Image, ImageDraw
    image = Image.new("RGB", size)
    clip = Image.new("RGB", (picture[2] - picture[0], picture[3] - picture[1]), (40, 90, 160))
    draw = ImageDraw.Draw(clip)
    for x in range(0, clip.width, 20):  # some edges, for JPEG to blur
        draw.line((x, 0, x, clip.height), fill=(220, 180, 60), width=3)
    for y in range(7, clip.height, 25):  # and no two rows alike
        draw.line((0, y, clip.width, y + 9), fill=(250, 250, 250), width=2)
    image.paste(clip, picture[:2])
    out = io.BytesIO()
    image.convert(mode).save(out, fmt, **save)
    return out.getvalue()


def picture_of(data):
    from PIL import Image
    with Image.open(io.BytesIO(data)) as image:
        image.load()
        return image


def test_a_cover_is_uploaded_without_its_black_bars(pillow, capsys):
    data = letterboxed(fmt="PNG")
    trimmed, extension = notify.trim_cover(data, "png", "BeagleMommy")
    assert extension == "png" and picture_of(trimmed).size == (540, 360)  # exactly the picture
    assert picture_of(trimmed).tobytes() == picture_of(data).crop((0, 300, 540, 660)).tobytes()  # not resized
    assert "TikTok @BeagleMommy: trimmed the black bars off the cover (540x960 -> 540x360)" in capsys.readouterr().out
    for extension, fmt, save in (("jpg", "JPEG", {"quality": 75}), ("webp", "WEBP", {"quality": 80})):
        data = letterboxed(fmt=fmt, **save)
        trimmed, new_extension = notify.trim_cover(data, extension, "BeagleMommy")
        source, shown = picture_of(data).convert("RGB"), picture_of(trimmed)
        assert new_extension == "png" and shown.format == "PNG" and shown.width == 540
        # JPEG's noise may leave a few rows of bar, never takes a row of the picture; and the pixels are the same
        [top] = [top for top in range(280, 301) if source.crop((0, top, 540, top + shown.height)).tobytes() ==
                 shown.tobytes()]
        assert top + shown.height in range(660, 681)


def test_a_cover_without_bars_or_with_one_dark_side_stays_as_it_is(pillow, capsys):
    plain = letterboxed(picture=(0, 0, 540, 960))
    assert notify.trim_cover(plain, "jpg", "BeagleMommy") == (plain, "jpg")
    night = letterboxed(picture=(0, 400, 540, 960))  # a black sky above, nothing below
    assert notify.trim_cover(night, "jpg", "BeagleMommy") == (night, "jpg")
    out = capsys.readouterr().out
    assert out.count("TikTok @BeagleMommy: the cover has no black bars worth trimming") == 2 and "::" not in out


def test_a_dark_blue_sky_is_picture_not_bar(pillow):
    """A bar is black in red, green and blue: a deep blue night sky is picture, however dark it looks."""
    from PIL import Image
    image = Image.new("RGB", (540, 960))
    image.paste((0, 0, 26), (0, 300, 540, 660))  # as dark as 3 in grey
    out = io.BytesIO()
    image.save(out, "PNG")
    trimmed, extension = notify.trim_cover(out.getvalue(), "png", "BeagleMommy")
    assert extension == "png" and picture_of(trimmed).size == (540, 360)


def test_the_bars_are_found_the_way_discord_shows_the_cover(pillow):
    """A photo can be stored lying on its side, with a note to turn it (EXIF). Discord turns it, and so does this."""
    from PIL import Image
    exif = Image.Exif()
    exif[0x0112] = 6  # turn it a quarter clockwise to show it
    lying = letterboxed(size=(960, 540), picture=(300, 0, 660, 540), quality=90, exif=exif.tobytes())
    trimmed, extension = notify.trim_cover(lying, "jpg", "BeagleMommy")
    assert extension == "png" and picture_of(trimmed).width == 540 and picture_of(trimmed).height in range(360, 401)
    assert 0x0112 not in picture_of(trimmed).getexif()  # nothing turns it a second time


def test_a_cover_keeps_its_colours(pillow):
    icc = b"an RGB colour profile"
    trimmed, _ = notify.trim_cover(letterboxed(fmt="PNG", icc_profile=icc), "png", "BeagleMommy")
    assert picture_of(trimmed).info.get("icc_profile") == icc
    # a profile for CMYK colours doesn't fit the RGB of the trimmed cover
    trimmed, _ = notify.trim_cover(letterboxed(mode="CMYK", quality=90, icc_profile=icc), "jpg", "BeagleMommy")
    assert picture_of(trimmed).mode == "RGB" and "icc_profile" not in picture_of(trimmed).info


def test_some_covers_are_never_trimmed(pillow, monkeypatch, capsys):
    from PIL import Image
    gif = b"GIF89a an animated cover"
    monkeypatch.setattr(notify, "load_pillow", lambda: pytest.fail("a GIF needs no Pillow"))
    assert notify.trim_cover(gif, "gif", "BeagleMommy") == (gif, "gif")
    monkeypatch.setattr(notify, "load_pillow", lambda: pillow)
    frames = [picture_of(letterboxed(fmt="PNG")), Image.new("RGB", (540, 960), (90, 90, 90))]
    out = io.BytesIO()
    frames[0].save(out, "PNG", save_all=True, append_images=frames[1:])  # an animated PNG
    animated = out.getvalue()
    assert notify.trim_cover(animated, "png", "BeagleMommy") == (animated, "png")
    see_through = letterboxed(mode="RGBA", fmt="PNG")  # its transparency would be lost
    assert notify.trim_cover(see_through, "png", "BeagleMommy") == (see_through, "png")
    deep = Image.new("I;16", (540, 960))  # 16-bit grey would turn white
    deep.paste(20000, (0, 300, 540, 660))
    out = io.BytesIO()
    deep.save(out, "PNG")
    deep = out.getvalue()
    assert picture_of(deep).mode.startswith("I") and notify.trim_cover(deep, "png", "BeagleMommy") == (deep, "png")
    monkeypatch.setattr(notify, "MAX_COVER_PIXELS", 540 * 960 - 1)
    big = letterboxed()
    assert notify.trim_cover(big, "jpg", "BeagleMommy") == (big, "jpg")
    message = "the cover is animated, very large or not a plain picture, so it isn't trimmed"
    assert capsys.readouterr().out.count(message) == 4


def test_a_cover_pillow_cant_trim_is_uploaded_as_it_is(pillow, monkeypatch, capsys):
    assert notify.trim_cover(JPEG, "jpg", "BeagleMommy") == (JPEG, "jpg")  # cut off, or no picture at all
    assert re.fullmatch(r"::warning::TikTok @BeagleMommy: couldn't trim the cover \((OSError|UnidentifiedImageError)\), "
                        r"so it is uploaded as it is\n", capsys.readouterr().out)
    data = letterboxed(fmt="PNG")
    assert notify.trim_cover(data, "jpg", "BeagleMommy") == (data, "jpg")  # only what fetch_image said it is
    capsys.readouterr()
    monkeypatch.setattr(notify, "MAX_IMAGE_BYTES", 1000)  # what Discord is sent stays within the limit
    assert notify.trim_cover(data, "png", "BeagleMommy") == (data, "png")
    assert "::warning::TikTok @BeagleMommy: the trimmed cover is too big, so it is uploaded as it was" in (
        capsys.readouterr().out)
    monkeypatch.setattr(pillow.Image, "MAX_IMAGE_PIXELS", 1000)  # Pillow's own refusal is no OSError
    assert notify.trim_cover(data, "png", "BeagleMommy") == (data, "png")
    assert capsys.readouterr().out == ("::warning::TikTok @BeagleMommy: couldn't trim the cover "
                                       "(DecompressionBombError), so it is uploaded as it is\n")


def test_trimming_that_takes_too_long_is_given_up(pillow, monkeypatch, capsys):
    """A JPEG can make decoding it take minutes (any number of passes over the picture): given up after
    TRIM_TIMEOUT, the cover is uploaded as it is, long before the job's time limit."""
    release = threading.Event()
    monkeypatch.setattr(notify, "find_bars", lambda *args: release.wait(5) and None)  # stuck until released
    monkeypatch.setattr(notify, "TRIM_TIMEOUT", 0.2)
    data = letterboxed(fmt="PNG")
    try:
        started = time.monotonic()
        assert notify.trim_cover(data, "png", "BeagleMommy") == (data, "png")
        assert time.monotonic() - started < 2
    finally:
        release.set()
    assert capsys.readouterr().out == ("::warning::TikTok @BeagleMommy: couldn't trim the cover (it took too long), "
                                       "so it is uploaded as it is\n")


def test_a_trimmed_cover_is_uploaded_as_a_png_and_kept_by_updates(pillow, images):
    images.images = {video(2)["cover"]: (letterboxed(quality=80), "jpg")}
    hook = FakeWebhook()
    posted = notify.post_tiktok_video(TIKTOK_CONFIG, hook, "BeagleMommy", {**video(2), "stats": {"views": 5}})
    [[(name, uploaded)]] = hook.uploads
    assert name == "cover.png" and picture_of(uploaded).size[0] == 540 and picture_of(uploaded).size[1] < 400
    assert card(hook.sent[0]).cover == "attachment://cover.png"
    assert hook.sent[0]["attachments"] == [{"id": 0, "filename": "cover.png"}]
    assert posted == {"message_id": "101", "layout": "card", "files": {"cover.png": "1010"}}
    update = notify.tiktok_card_update(TIKTOK_CONFIG, "BeagleMommy", video(2), posted)
    assert card(update).cover == "attachment://cover.png"
    assert update["attachments"] == [{"id": "1010", "filename": "cover.png"}]
    # the cover by its name, not its place (state.json keeps a post's files sorted); every file is kept
    two = {"message_id": "101", "layout": "card", "files": {"avatar.png": "1011", "cover.jpg": "1010"}}
    update = notify.tiktok_card_update(TIKTOK_CONFIG, "BeagleMommy", video(2), two)
    assert card(update).cover == "attachment://cover.jpg"
    assert update["attachments"] == [{"id": "1011", "filename": "avatar.png"}, {"id": "1010", "filename": "cover.jpg"}]


@pytest.fixture
def real_load_pillow(monkeypatch):
    """load_pillow as it is, with Pillow missing until pip (faked) installs it. Returns the calls to pip."""
    monkeypatch.setattr(notify, "load_pillow", REAL_LOAD_PILLOW)
    monkeypatch.setattr(sys, "path", list(sys.path))
    have, calls = {"pillow": False}, []

    def import_pillow():
        if not have["pillow"]:
            raise ImportError("No module named 'PIL'")
        return "PIL"

    def run(command, **options):
        calls.append((command, options))
        have["pillow"] = True
    monkeypatch.setattr(notify, "_import_pillow", import_pillow)
    monkeypatch.setattr(notify.subprocess, "run", run)
    REAL_LOAD_PILLOW.cache_clear()
    yield SimpleNamespace(calls=calls, have=have)
    REAL_LOAD_PILLOW.cache_clear()


def test_pillow_is_installed_on_githubs_runner_only_and_only_once(real_load_pillow, runner, monkeypatch, tmp_path,
                                                                 capsys):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    path = list(sys.path)
    assert notify.load_pillow() == "PIL" and notify.load_pillow() == "PIL"
    [(command, options)] = real_load_pillow.calls  # once a run
    target = str(tmp_path / "pillow")
    assert command == [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--no-input",
                       "--no-deps", "--only-binary=:all:", "--require-hashes", "--target", target,
                       "-r", str(Path(notify.__file__).parent / "requirements-covers.txt")]
    assert options == {"check": True, "capture_output": True, "timeout": notify.PILLOW_TIMEOUT}
    assert sys.path == path + [target]  # after everything else: it can't stand in for another module
    assert capsys.readouterr().out == ""


def test_pillow_is_never_installed_on_a_pc_or_when_its_there(real_load_pillow, runner, monkeypatch, tmp_path):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    real_load_pillow.have["pillow"] = True
    assert notify.load_pillow() == "PIL" and real_load_pillow.calls == []
    notify.load_pillow.cache_clear()
    real_load_pillow.have["pillow"] = False
    for unset in ("GITHUB_ACTIONS", "RUNNER_TEMP"):
        with monkeypatch.context() as changed:
            changed.delenv(unset)
            assert notify.load_pillow() is None and real_load_pillow.calls == []
            notify.load_pillow.cache_clear()


@pytest.mark.parametrize("trouble, said", [
    (subprocess.CalledProcessError(1, "pip", stderr=b"Collecting pillow==13.0.0\n"
                                   b"ERROR: Could not find a version that satisfies the requirement pillow==13.0.0\n\n"),
     "ERROR: Could not find a version that satisfies the requirement pillow==13.0.0"),
    (subprocess.CalledProcessError(1, "pip", stderr=(
        b"Collecting pillow==13.0.0\n  Downloading pillow-13.0.0-cp314-cp314-manylinux_2_27_x86_64.whl (7.0 MB)\n"
        b"ERROR: THESE PACKAGES DO NOT MATCH THE HASHES FROM THE REQUIREMENTS FILE. If you have updated the package "
        b"versions, please update the hashes. Otherwise, examine the package contents carefully; someone may have "
        b"tampered with them.\n    pillow==13.0.0 from https://files.pythonhosted.org/x.whl:\n"
        b"        Expected sha256 42d63be3\n             Got        ba0d02aa\n\n")),
     "ERROR: THESE PACKAGES DO NOT MATCH THE HASHES FROM THE REQUIREMENTS FILE. If you have updated the package "
     "versions, please update the hashes. Otherwise, examine the package contents carefully; someon…"),
    (subprocess.CalledProcessError(1, "pip", stderr=b"  a last line, no ERROR line\n\n"), "a last line, no ERROR line"),
    (subprocess.CalledProcessError(1, "pip", stderr=None), "CalledProcessError"),
    (subprocess.TimeoutExpired("pip", 60), "TimeoutExpired"),
    (FileNotFoundError(2, "No such file or directory"), "FileNotFoundError"),
    (None, "ImportError"),  # pip did its part, and still no Pillow
])
def test_without_pillow_covers_keep_their_bars(real_load_pillow, runner, monkeypatch, tmp_path, capsys, trouble, said):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))

    def run(command, **options):
        real_load_pillow.calls.append(command)
        if trouble:
            raise trouble
    monkeypatch.setattr(notify.subprocess, "run", run)
    assert notify.load_pillow() is None and notify.load_pillow() is None
    assert len(real_load_pillow.calls) == 1  # tried once a run
    assert capsys.readouterr().out == (f"::warning::Lil Nao: couldn't install Pillow ({said}), so covers keep "
                                       "their black bars\n")
    assert notify.trim_cover(b"\xff\xd8\xff a cover", "jpg", "x") == (b"\xff\xd8\xff a cover", "jpg")


def test_pillow_is_one_version_checked_by_its_hashes():
    text = (Path(notify.__file__).parent / "requirements-covers.txt").read_text(encoding="utf-8")
    lines = [line for line in text.replace("\\\n", " ").splitlines() if line.strip() and not line.startswith("#")]
    [requirement] = lines
    name, *hashes = requirement.split()
    assert re.fullmatch(r"pillow==\d+\.\d+\.\d+", name) and len(hashes) >= 1
    assert all(re.fullmatch(r"--hash=sha256:[0-9a-f]{64}", option) for option in hashes)


GONE = [discord_error(404, notify.UNKNOWN_WEBHOOK), discord_error(401, 50027)]  # deleted, or a new token


@pytest.mark.parametrize("error", GONE)
def test_a_webhook_gone_while_refreshing_counts_is_a_config_error(error):
    posted = {"id": video(2)["id"], "message_id": "55", "posted_at": notify.iso(ON_TIME - timedelta(hours=2)),
              "stats": {"views": 50}, "refreshes": 0, "layout": "card"}
    state = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(2)["id"], video(1)["id"]], "posted": [posted]}}}
    hook = FakeWebhook()
    hook.fail_edit = error
    listing = lambda handle: [{**video(n), "stats": {"views": 90}} for n in (2, 1)]
    with pytest.raises(ConfigError, match="Discord doesn't accept the webhook anymore"):
        notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, fetch=FakeTikTok(), list_videos=listing)


@pytest.mark.parametrize("error", GONE)
def test_a_webhook_gone_when_a_new_tiktok_is_posted_is_a_config_error(error):
    state, hook = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(1)["id"]]}}}, FakeWebhook()
    hook.fail_send = [error]
    with pytest.raises(ConfigError, match="Discord doesn't accept the webhook anymore"):
        notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, fetch=FakeTikTok(), list_videos=FakeListing(1, 2))
    assert video(2)["id"] not in state["tiktok"]["beaglemommy"]["seen"]  # posted once the webhook is replaced


def test_a_webhook_gone_when_a_short_notice_is_posted_is_a_config_error():
    state, hook = {"streams": {}, "tiktok": {"beaglemommy": {"video_count": 104}}}, FakeWebhook()
    hook.fail_send = discord_error(404, notify.UNKNOWN_WEBHOOK)
    with pytest.raises(ConfigError, match="Discord doesn't accept the webhook anymore"):
        notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, fetch=FakeTikTok(105), list_videos=no_list)
    assert state["tiktok"]["beaglemommy"]["video_count"] == 104


def test_an_update_keeps_the_card_as_posted_without_renaming_or_pinging():
    config = notify.TikTokConfig(ping="555", name="Lil Nao", avatar_url="https://cdn/nao.png")
    posted = {**video(2), "stats": {"views": 5}}
    update = notify.tiktok_card_update(config, "BeagleMommy", posted, {"message_id": "1", "layout": "card"})
    assert update["components"] == notify.tiktok_card(config, "BeagleMommy", posted, cover=posted["cover"])["components"]
    assert update["components"][0] == {"type": 10, "content": "<@&555>"}  # the ping's line stays on top
    assert update["allowed_mentions"] == {"parse": []} and "username" not in update and "avatar_url" not in update


def test_an_embed_post_and_its_updates_stay_embeds():
    """Posts from before cards, or ones Discord refused as cards, are updated the way they were posted."""
    posted = {"id": video(2)["id"], "message_id": "55", "posted_at": notify.iso(ON_TIME - timedelta(hours=2)),
              "stats": {"views": 50}, "refreshes": 0}
    state = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(2)["id"], video(1)["id"]], "posted": [posted]}}}
    hook = FakeWebhook()
    listing = lambda handle: [{**video(n), "stats": {"views": 90}} for n in (2, 1)]
    notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, fetch=FakeTikTok(), list_videos=listing)
    [(message_id, update)] = hook.edits
    assert message_id == "55" and update["embeds"][0]["footer"] == {"text": "▶️ 90 views"} and "flags" not in update


def test_an_update_discord_refuses_leaves_the_post_alone(capsys):
    posted = {"id": video(2)["id"], "message_id": "55", "posted_at": notify.iso(ON_TIME - timedelta(hours=2)),
              "stats": {"views": 50}, "refreshes": 0, "layout": "card", "files": {"cover.jpg": "9"}}
    state = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(2)["id"], video(1)["id"]], "posted": [posted]}}}
    hook = FakeWebhook()
    hook.fail_edit = discord_error(400, 50035)
    listing = lambda handle: [{**video(n), "stats": {"views": 90}} for n in (2, 1)]
    run = lambda: notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, fetch=FakeTikTok(), list_videos=listing)
    run()
    assert "posted" not in state["tiktok"]["beaglemommy"]  # not asked again every quarter hour
    assert f"Discord refused to update the counts of video {video(2)['id']}" in capsys.readouterr().out
    hook.fail_edit = None
    run()
    assert hook.edits == []


class FakeAnswer(io.BytesIO):
    """An image server's answer. length: the bytes its Content-Length promised that never came."""

    def __init__(self, data, length=None):
        super().__init__(data)
        self.length, self.asked = length, []

    def read(self, size=-1):
        self.asked.append(size)
        return super().read(size)


class FakeOpener:
    """What TikTok's image servers answer: some bytes, or an error, maybe after a while."""

    def __init__(self, data=b"", error=None, length=None, delay=0.0, answer=None):
        self.data, self.error, self.length, self.delay, self.answer = data, error, length, delay, answer
        self.requests, self.answers = [], []

    def open(self, request, timeout):
        self.requests.append((request, timeout))
        time.sleep(self.delay)
        if self.error:
            raise self.error
        self.answers.append(self.answer() if self.answer else FakeAnswer(self.data, self.length))
        return self.answers[-1]


@pytest.fixture
def runner(monkeypatch):
    """A run on one of GitHub's own runners: the only place pictures are ever downloaded."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")


def test_pictures_are_never_downloaded_off_githubs_runner(monkeypatch, tmp_path):
    opener = FakeOpener(JPEG)
    monkeypatch.setattr(notify, "_IMAGE_OPENER", opener)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("RUNNER_ENVIRONMENT", raising=False)
    (tmp_path / ".env").write_text("GITHUB_ACTIONS=true\nRUNNER_ENVIRONMENT=github-hosted\nLIL_TEST_KEY=1\n",
                                   encoding="utf-8")
    monkeypatch.setenv("LIL_TEST_KEY", "")  # so monkeypatch removes what load_dotenv sets
    monkeypatch.delenv("LIL_TEST_KEY")
    notify.load_dotenv(tmp_path / ".env")  # a .env can't make a PC pass for the runner
    assert notify.os.environ["LIL_TEST_KEY"] == "1" and "GITHUB_ACTIONS" not in notify.os.environ
    for actions, kind in ((None, None), ("true", "self-hosted")):  # a PC, or a runner of one's own
        if actions:
            monkeypatch.setenv("GITHUB_ACTIONS", actions)
            monkeypatch.setenv("RUNNER_ENVIRONMENT", kind)
        with pytest.raises(ValueError, match="only downloaded on GitHub's runner"):
            REAL_FETCH_IMAGE("https://p16-sign.tiktokcdn.com/a.jpeg")
    assert opener.requests == []


@pytest.mark.parametrize("actions, kind", [
    ("true", None),           # what nektos/act sets on a PC: GITHUB_ACTIONS=true, never RUNNER_ENVIRONMENT
    (None, "github-hosted"),  # one of the two alone isn't GitHub's runner
])
def test_downloads_need_both_of_githubs_runner_variables(monkeypatch, actions, kind):
    opener = FakeOpener(JPEG)
    monkeypatch.setattr(notify, "_IMAGE_OPENER", opener)
    for name, value in (("GITHUB_ACTIONS", actions), ("RUNNER_ENVIRONMENT", kind)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match="only downloaded on GitHub's runner"):
        REAL_FETCH_IMAGE("https://p16-sign.tiktokcdn.com/a.jpeg")
    assert opener.requests == []


def test_a_dotenv_in_any_letter_case_cant_make_a_pc_pass_for_the_runner(monkeypatch, tmp_path):
    """Windows reads environment names in any case: github_actions in a .env would be GITHUB_ACTIONS there."""
    lines = {"github_actions": "true", "Runner_Environment": "github-hosted", "gıthub_actıons": "true",  # ı: dotless
             "RUNNER_ENVIRONMENT": "github-hosted"}
    for name in ("GITHUB_ACTIONS", *lines):
        monkeypatch.setenv(name, "")  # so monkeypatch removes whatever load_dotenv sets
        monkeypatch.delenv(name)
    (tmp_path / ".env").write_text("".join(f"{key}={value}\n" for key, value in lines.items()), encoding="utf-8")
    notify.load_dotenv(tmp_path / ".env")
    assert not notify.on_github_runner()
    assert not any(name in notify.os.environ for name in ("GITHUB_ACTIONS", *lines))


def test_pictures_only_come_from_tiktoks_image_servers(monkeypatch, runner):
    opener = FakeOpener(JPEG)
    monkeypatch.setattr(notify, "_IMAGE_OPENER", opener)
    for url in ("http://p16-sign.tiktokcdn.com/a.jpeg",  # not https
                "https://evil.example/a.jpeg", "https://tiktokcdn.com.evil.example/a.jpeg", "https://eviltiktokcdn.com/a",
                "https://169.254.169.254/latest/meta-data", "file:///etc/passwd", "attachment://cover.jpg", "",
                "https:///a.jpeg", "https://:443/a.jpeg"):  # no host at all: refused, not a crash
        with pytest.raises(ValueError, match="isn't on TikTok's image servers"):
            REAL_FETCH_IMAGE(url)
    assert opener.requests == []  # none of them was even asked
    for url in ("https://p16-common-sign.tiktokcdn.com/a~tplv.image?x-expires=1",
                "https://p16-sign-va.tiktokcdn-us.com/a.jpeg", "https://p16-sign.tiktokcdn-eu.com/a.jpeg"):
        assert REAL_FETCH_IMAGE(url) == (JPEG, "jpg")
    [(request, timeout)] = opener.requests[:1]
    assert request.get_header("User-agent").startswith("Mozilla/5.0") and timeout == notify.IMAGE_TIMEOUT
    # most covers end in .image, so TikTok's servers pick the format: only ones Discord shows are asked for
    assert {kind.strip() for kind in request.get_header("Accept").split(",")} == set(notify.IMAGE_TYPES.values())
    assert opener.answers[0].asked == [notify.MAX_IMAGE_BYTES + 1]  # never more than the limit is read
    redirect = notify._TikTokImagesOnly()  # and a redirect only to another of them
    asked = notify.urllib.request.Request("https://p16-sign.tiktokcdn.com/a.jpeg")
    assert redirect.redirect_request(asked, None, 302, "Found", {}, "https://evil.example/a.jpeg") is None
    assert redirect.redirect_request(asked, None, 302, "Found", {}, "http://p19-sign.tiktokcdn.com/a.jpeg") is None
    followed = redirect.redirect_request(asked, None, 302, "Found", {}, "https://p19-sign.tiktokcdn.com/a.jpeg")
    assert followed.full_url == "https://p19-sign.tiktokcdn.com/a.jpeg"


def test_the_download_really_goes_through_the_redirect_guard(monkeypatch, runner):
    """The real opener, with only the network replaced: a redirect elsewhere is an error, never a request."""
    opened, target = [], {}

    def answer(handler, request):
        opened.append(request.full_url)
        moved = request.full_url == "https://p16-sign.tiktokcdn.com/a.jpeg"
        headers = http.client.HTTPMessage()
        if moved:
            headers["Location"] = target["url"]
        response = notify.urllib.response.addinfourl(io.BytesIO(b"" if moved else JPEG), headers, request.full_url,
                                                    302 if moved else 200)
        response.msg = "Found" if moved else "OK"
        return response
    for handler, method in ((notify.urllib.request.HTTPSHandler, "https_open"),
                            (notify.urllib.request.HTTPHandler, "http_open"),  # nothing may reach the network
                            (notify.urllib.request.FTPHandler, "ftp_open")):
        monkeypatch.setattr(handler, method, answer)
    for elsewhere in ("https://evil.example/a.jpeg", "http://p19-sign.tiktokcdn.com/a.jpeg",
                      "ftp://p19-sign.tiktokcdn.com/a.jpeg", "https://169.254.169.254/latest/meta-data"):
        opened.clear()
        target["url"] = elsewhere
        with pytest.raises(ValueError, match="HTTP 302"):
            REAL_FETCH_IMAGE("https://p16-sign.tiktokcdn.com/a.jpeg")
        assert opened == ["https://p16-sign.tiktokcdn.com/a.jpeg"]
    opened.clear()
    target["url"] = "https://p19-sign.tiktokcdn.com/b.jpeg"
    assert REAL_FETCH_IMAGE("https://p16-sign.tiktokcdn.com/a.jpeg") == (JPEG, "jpg")
    assert opened == ["https://p16-sign.tiktokcdn.com/a.jpeg", "https://p19-sign.tiktokcdn.com/b.jpeg"]


def test_a_download_gets_a_time_limit_in_all(monkeypatch, runner):
    """A socket timeout limits each step: a server sending a byte at a time could hold the check for minutes."""
    workers = []

    class Thread(threading.Thread):
        def join(self, timeout=None):
            workers.append((self, timeout))
            super().join(timeout)
    monkeypatch.setattr(notify, "threading", SimpleNamespace(Thread=Thread))
    monkeypatch.setattr(notify, "IMAGE_TIMEOUT", 0.2)
    monkeypatch.setattr(notify, "_IMAGE_OPENER", FakeOpener(JPEG, delay=5))
    started = time.monotonic()
    with pytest.raises(ValueError, match="took too long"):
        REAL_FETCH_IMAGE("https://p16-sign.tiktokcdn.com/a.image")
    assert time.monotonic() - started < 2
    # and the download is left behind: Python waits for its other threads before it exits, so a stuck one could
    # keep the job running to its time limit, and a job cancelled there never saves what it posted
    [(worker, waited)] = workers
    assert worker.daemon and waited == notify.IMAGE_TIMEOUT


def test_downloads_and_trimming_fit_in_the_jobs_time_limit():
    """The last video posted within TIKTOK_BUDGET may still download its cover, and trim it if the download
    ended within the budget too (installing Pillow first, in the run's first trim)."""
    workflow = (Path(notify.__file__).parent / ".github" / "workflows" / "notify.yml").read_text(encoding="utf-8")
    job_limit = int(re.search(r"timeout-minutes: (\d+)", workflow)[1]) * 60
    after_budget = max(notify.IMAGE_TIMEOUT, notify.PILLOW_TIMEOUT + notify.TRIM_TIMEOUT)
    # the rest of the job (setting up, Twitch, posting, saving state.json) keeps at least two minutes
    assert notify.TIKTOK_BUDGET + after_budget <= job_limit - 120


class FakeSocket:
    def __init__(self, raw):
        self.raw = raw

    def makefile(self, mode):
        return io.BytesIO(self.raw)


def test_a_picture_cut_off_on_the_way_is_not_taken(monkeypatch, runner):
    """http.client returns what came when a connection ends early; a half picture would stay on the post for good."""
    def answer(raw):
        response = http.client.HTTPResponse(FakeSocket(raw))
        response.begin()
        return response
    cut_off = b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n" + JPEG
    monkeypatch.setattr(notify, "_IMAGE_OPENER", FakeOpener(answer=lambda: answer(cut_off)))
    with pytest.raises(ValueError, match="cut off"):
        REAL_FETCH_IMAGE("https://p16-sign.tiktokcdn.com/a.image")
    whole = f"HTTP/1.1 200 OK\r\nContent-Length: {len(JPEG)}\r\n\r\n".encode() + JPEG
    monkeypatch.setattr(notify, "_IMAGE_OPENER", FakeOpener(answer=lambda: answer(whole)))
    assert REAL_FETCH_IMAGE("https://p16-sign.tiktokcdn.com/a.image") == (JPEG, "jpg")
    chunked = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + f"{len(JPEG):x}\r\n".encode() + JPEG + b"\r\n0\r\n\r\n"
    monkeypatch.setattr(notify, "_IMAGE_OPENER", FakeOpener(answer=lambda: answer(chunked)))
    assert REAL_FETCH_IMAGE("https://p16-sign.tiktokcdn.com/a.image") == (JPEG, "jpg")
    # reading stops past MAX_IMAGE_BYTES, so the rest of a huge picture never comes either: its size is the reason
    monkeypatch.setattr(notify, "MAX_IMAGE_BYTES", 64)
    huge = b"HTTP/1.1 200 OK\r\nContent-Length: 10000\r\n\r\n" + JPEG + b"x" * 100
    monkeypatch.setattr(notify, "_IMAGE_OPENER", FakeOpener(answer=lambda: answer(huge)))
    with pytest.raises(ValueError, match="too big"):
        REAL_FETCH_IMAGE("https://p16-sign.tiktokcdn.com/a.image")


@pytest.mark.parametrize("answer, result", [
    (PNG, (PNG, "png")),
    (b"RIFF\x10\x00\x00\x00WEBPVP8 ", (b"RIFF\x10\x00\x00\x00WEBPVP8 ", "webp")),
    (b"GIF89a...", (b"GIF89a...", "gif")),
    (b"GIF87a...", (b"GIF87a...", "gif")),
    (JPEG + b"x" * (64 - len(JPEG)), (JPEG + b"x" * (64 - len(JPEG)), "jpg")),  # exactly the limit
    (b"<html><title>Security Check</title></html>", "isn't a JPEG, PNG, WebP or GIF"),
    (b"\x00\x00\x00\x18ftypheic", "isn't a JPEG, PNG, WebP or GIF"),  # an iPhone photo Discord wouldn't show
    (b"", "isn't a JPEG, PNG, WebP or GIF"),
    (b"\xff\xd8\x00 almost a JPEG", "isn't a JPEG"),
    (b"\x89PNG\r\n\x00\x00 almost a PNG", "isn't a JPEG"),
    (b"RIFF\x10\x00\x00\x00WAVEfmt ", "isn't a JPEG"),  # a sound, not a WebP
    (b"RIFX\x10\x00\x00\x00WEBPVP8 ", "isn't a JPEG"),  # WEBP, but without its RIFF header
    (b"GIF90a...", "isn't a JPEG"),
    (JPEG + b"x" * (65 - len(JPEG)), "too big"),
])
def test_only_pictures_discord_shows_are_downloaded_and_never_huge_ones(monkeypatch, runner, answer, result):
    monkeypatch.setattr(notify, "_IMAGE_OPENER", FakeOpener(answer))
    monkeypatch.setattr(notify, "MAX_IMAGE_BYTES", 64)
    if isinstance(result, tuple):
        assert REAL_FETCH_IMAGE("https://p16-sign.tiktokcdn.com/a.image") == result
    else:
        with pytest.raises(ValueError, match=result):
            REAL_FETCH_IMAGE("https://p16-sign.tiktokcdn.com/a.image")


@pytest.mark.parametrize("error, reason", [
    (notify.urllib.error.HTTPError("https://p16-sign.tiktokcdn.com/a", 403, "Forbidden", {}, io.BytesIO(b"")), "HTTP 403"),
    (TimeoutError("timed out"), "TimeoutError"),
    (http.client.RemoteDisconnected("closed"), "RemoteDisconnected"),
    (http.client.IncompleteRead(b"half"), "IncompleteRead"),  # a chunked answer cut off
    (http.client.BadStatusLine("garbage"), "BadStatusLine"),
    (notify.urllib.error.URLError("no route"), "URLError"),
    (ConnectionResetError(10054, "reset"), "ConnectionResetError"),
    (UnicodeError("label too long"), "UnicodeError"),  # an odd host name
])
def test_a_download_that_fails_says_why_without_crashing(monkeypatch, runner, error, reason):
    monkeypatch.setattr(notify, "_IMAGE_OPENER", FakeOpener(error=error))
    with pytest.raises(ValueError, match=reason):
        REAL_FETCH_IMAGE("https://p16-sign.tiktokcdn.com/a.image")


@pytest.mark.parametrize("data, content_type", [
    (JPEG, "image/jpeg"), (PNG, "image/png"), (b"RIFF\x10\x00\x00\x00WEBPVP8 ", "image/webp"), (b"GIF89a...", "image/gif"),
])
def test_every_kind_of_picture_downloaded_can_be_uploaded(monkeypatch, runner, data, content_type):
    """The file extension fetch_image gives names the upload and sets its type: each needs one Discord shows."""
    monkeypatch.setattr(notify, "_IMAGE_OPENER", FakeOpener(data))
    fetched, extension = REAL_FETCH_IMAGE("https://p16-sign.tiktokcdn.com/a.image")
    body, multipart_type = notify._multipart({}, [(f"cover.{extension}", fetched)])
    field = parse_multipart(body, multipart_type)["files[0]"]
    assert (field.filename, field.type, field.data) == (f"cover.{extension}", content_type, data)


def test_uploads_reach_discord_byte_for_byte(monkeypatch):
    sent = []

    class Answer(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def urlopen(request, timeout):
        sent.append(request)
        return Answer(b'{"id": "1"}')
    monkeypatch.setattr(notify.urllib.request, "urlopen", urlopen)
    payload = {"components": [], "attachments": [{"id": 0, "filename": "cover.jpg"}], "note": "ünïcode ✨"}
    files = [("cover.jpg", JPEG), ("other.png", PNG)]
    assert notify.http("POST", "https://discord.com/api/webhooks/1/x?wait=true", json_body=payload, files=files) == {"id": "1"}
    [request] = sent
    fields = parse_multipart(request.data, request.get_header("Content-type"))
    assert json.loads(fields["payload_json"].data) == payload and fields["payload_json"].type == "application/json"
    assert [(name, field.filename, field.type, field.data) for name, field in fields.items() if name != "payload_json"] == [
        ("files[0]", "cover.jpg", "image/jpeg", JPEG), ("files[1]", "other.png", "image/png", PNG)]
    # and a standard parser reads it the same way
    form = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
        b"Content-Type: " + request.get_header("Content-type").encode() + b"\r\n\r\n" + request.data)
    assert [part.get_filename() for part in form.iter_parts()] == [None, "cover.jpg", "other.png"]


def test_the_upload_boundary_never_occurs_inside_a_file(monkeypatch):
    drawn = iter(["c0ffee", "facade"])
    monkeypatch.setattr(notify.secrets, "token_hex", lambda size: next(drawn))
    body, content_type = notify._multipart({}, [("cover.jpg", JPEG + b"--c0ffee")])  # the first one is in the cover
    assert content_type == "multipart/form-data; boundary=facade"
    assert parse_multipart(body, content_type)["files[0]"].data == JPEG + b"--c0ffee"
    drawn = iter(["c0ffee", "facade"])  # nor in the message, which carries TikTok's caption
    payload = {"components": [{"type": 10, "content": "a caption with --c0ffee in it"}]}
    body, content_type = notify._multipart(payload, [("cover.jpg", JPEG)])
    assert content_type == "multipart/form-data; boundary=facade"
    assert json.loads(parse_multipart(body, content_type)["payload_json"].data) == payload


# --- the whole run against fake Twitch and Discord servers --------------------------------------

def parse_multipart(raw, content_type):
    """Read an upload byte for byte: {field name: its content type, file name and data}."""
    boundary = content_type.split("boundary=", 1)[1].encode()
    parts = raw.split(b"--" + boundary)
    assert parts[0] == b"" and parts[-1] == b"--\r\n"
    fields = {}
    for part in parts[1:-1]:
        assert part.startswith(b"\r\n") and part.endswith(b"\r\n")
        head, _, data = part[2:-2].partition(b"\r\n\r\n")
        headers = dict(line.split(": ", 1) for line in head.decode().split("\r\n"))
        disposition = headers["Content-Disposition"]
        filename = re.search(r'filename="([^"]+)"', disposition)
        fields[re.search(r'name="([^"]+)"', disposition)[1]] = SimpleNamespace(
            type=headers["Content-Type"], filename=filename and filename[1], data=data)
    return fields


def pictures(components):
    for component in walk(components):
        if component["type"] == 11:
            yield component["media"]
        if component["type"] == 12:
            yield from (item["media"] for item in component["items"])


@pytest.fixture
def apis():
    calls = []
    live = {"1": stream()}
    tiktok = SimpleNamespace(count=104, videos=None, embed=None, user={})
    # files: what Discord keeps of Lil Nao's uploads, {attachment id: file name}. The others: ways Discord
    # could let the card down (refuse uploads, refuse cards, answer without the ids, drop files on an edit).
    # channels: where webhooks 1 (Lil Kifu), 2 (Lil Nao) and 3 (the private test channel) post; None: deleted.
    # Anything else than a channel id is the whole answer to reading the webhook, a web page if it starts with "<"
    # or is bytes (sent as they are).
    discord = SimpleNamespace(failing_edits=0, uploads=[], files={}, forget_files=False, refuse_uploads=False,
                              refuse_cards=False, hide_ids=False, channels={"1": "100", "2": "200", "3": "300"})
    cards = ("/api/webhooks/2/tiktoktoken", "/api/webhooks/3/testtoken")  # Lil Nao's cards are posted there
    refusal = {"code": 50035, "message": "Invalid Form Body"}

    def saved(payload, files):
        return discord_saved(payload, {} if discord.hide_ids else files)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, payload, content_type="application/json"):
            if payload is None:
                raw = b""
            elif isinstance(payload, bytes):
                raw = payload
            else:
                raw = (payload if isinstance(payload, str) else json.dumps(payload)).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def body(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            content_type = self.headers.get("Content-Type", "")
            if not content_type.startswith("multipart/form-data"):
                return raw.decode()
            fields = parse_multipart(raw, content_type)
            assert fields["payload_json"].type == "application/json"
            discord.uploads.append([(field.filename, field.type, field.data)
                                    for name, field in fields.items() if name.startswith("files[")])
            return fields["payload_json"].data.decode()

        def gone(self):
            """Whether this posts or edits through a deleted webhook: then it is answered the way Discord does."""
            if not self.path.startswith("/api/webhooks/") or discord.channels.get(self.path.split("/")[3]) is not None:
                return False
            self.reply(404, {"message": "Unknown Webhook", "code": notify.UNKNOWN_WEBHOOK})
            return True

        def do_POST(self):
            body = self.body()
            calls.append(("POST", self.path, body))
            if self.gone():
                return
            if self.path == "/oauth2/token":
                form = parse_qs(body)
                if form.get("client_secret") != ["secret"]:
                    return self.reply(403, {"status": 403, "message": "invalid client secret"})
                assert form["grant_type"] == ["client_credentials"]
                return self.reply(200, {"access_token": "tok", "expires_in": 3600, "token_type": "bearer"})
            if self.path == "/oauth2/revoke":
                return self.reply(200, None)
            if self.path in [f"{hook}?wait=true&with_components=true" for hook in cards]:
                payload, uploaded = json.loads(body), {}
                if self.headers.get("Content-Type", "").startswith("multipart/form-data"):
                    if discord.refuse_uploads:
                        return self.reply(400, refusal)
                    for name, _, _ in discord.uploads[-1]:
                        attachment_id = f"55{len(discord.files)}"
                        discord.files[attachment_id] = name
                        uploaded[name] = attachment_id
                if (discord.refuse_cards and payload.get("flags")) or unlisted_attachments(payload):
                    return self.reply(400, refusal)
                # the pictures a card shows carry their ids there, and aren't listed in "attachments"
                return self.reply(200, {"id": "777", "components": saved(payload, uploaded), "attachments": []})
            assert self.path == "/api/webhooks/1/hooktoken?wait=true&with_components=true"
            if sum(1 for call in calls if call[1].startswith("/api/webhooks/1/")) == 1:
                return self.reply(429, {"message": "You are being rate limited.", "retry_after": 0.05})
            return self.reply(200, {"id": "999"})

        def do_PATCH(self):
            body = self.body()
            calls.append(("PATCH", self.path, body))
            if self.gone():
                return
            if discord.failing_edits:
                discord.failing_edits -= 1
                return self.reply(502, {"message": "Bad Gateway"})
            if self.path.startswith(cards):  # files it doesn't list are gone, the listed ones stay
                payload = json.loads(body)
                if unlisted_attachments(payload):
                    return self.reply(400, refusal)  # UNFURLED_MEDIA_ITEM_REFERENCED_ATTACHMENT_NOT_FOUND
                if "attachments" in payload:
                    keep = {str(attachment["id"]) for attachment in payload["attachments"]}
                    discord.files = {i: n for i, n in discord.files.items() if i in keep and not discord.forget_files}
                kept = {name: i for i, name in discord.files.items()}
                return self.reply(200, {"id": "777", "components": saved(payload, kept), "attachments": []})
            return self.reply(200, {"id": "999"})

        def do_HEAD(self):
            calls.append(("HEAD", self.path, ""))
            if self.path == "/frames/v2-320x180.jpg":  # Twitch only has the small size of this frame
                return self.reply(200, None, "image/jpeg")
            return self.reply(404, None)

        def do_GET(self):
            calls.append(("GET", self.path, ""))
            if self.path.startswith("/api/webhooks/"):  # a webhook's own link reads which channel it posts in
                number = self.path.split("/")[3]
                answer = discord.channels.get(number)
                if answer is None:
                    return self.reply(404, {"message": "Unknown Webhook", "code": notify.UNKNOWN_WEBHOOK})
                if isinstance(answer, bytes) or isinstance(answer, str) and answer.startswith("<"):
                    return self.reply(200, answer, "text/html")
                if isinstance(answer, str):
                    answer = {"id": number, "type": 1, "channel_id": answer, "token": "t"}
                return self.reply(200, answer)
            if self.path == "/embed/@beaglemommy":
                if tiktok.embed is None:
                    return self.reply(404, None)
                items = [embed_item(i, desc=f"caption of {i}", author="beaglemommy", views=9) for i in tiktok.embed]
                return self.reply(200, embed_page("beaglemommy", items, user=tiktok.user), "text/html")
            if self.path.startswith("/tiktok/videos?account="):
                if tiktok.videos is None:
                    return self.reply(404, {"connected": False})
                return self.reply(200, {"connected": True, "videos": tiktok.videos})
            if self.path == "/@beaglemommy":
                assert self.headers["User-Agent"].startswith("Mozilla/5.0")
                data = {"__DEFAULT_SCOPE__": {"webapp.user-detail": {"statusCode": 0, "userInfo": {
                    "user": {"avatarLarger": "https://cdn/beagle.jpg"}, "stats": {"videoCount": tiktok.count}}}}}
                page = f'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">{json.dumps(data)}</script>'
                return self.reply(200, page, "text/html; charset=utf-8")
            assert self.headers["Authorization"] == "Bearer tok" and self.headers["Client-Id"] == "cid"
            url = urlparse(self.path)
            query = parse_qs(url.query)
            if url.path == "/helix/users":
                return self.reply(200, {"data": [CAROL] if "carolinawwm" in query.get("login", []) else []})
            if url.path == "/helix/streams":
                return self.reply(200, {"data": [live[i] for i in query.get("user_id", []) if i in live]})
            if url.path == "/helix/channels" and query["broadcaster_id"] == ["1"]:
                return self.reply(200, {"data": [{"broadcaster_id": "1", "title": "Chill ranked", "game_name": "VALORANT"}]})
            if url.path == "/helix/videos":
                base = f"http://127.0.0.1:{self.server.server_address[1]}"
                return self.reply(200, {"data": [
                    {"thumbnail_url": "https://vod-secure.twitch.tv/_404/404_processing_%{width}x%{height}.png"},
                    {"thumbnail_url": f"{base}/frames/v2-%{{width}}x%{{height}}.jpg"}]})
            return self.reply(404, {"message": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield SimpleNamespace(base=f"http://127.0.0.1:{server.server_address[1]}", calls=calls, live=live, tiktok=tiktok,
                          discord=discord)
    server.shutdown()


@pytest.fixture
def repo(tmp_path, monkeypatch, apis):
    (tmp_path / "config.toml").write_text(
        '[twitch]\nstreamers = ["carolinawwm"]\n[tiktok]\naccounts = ["BeagleMommy"]\nname = "Lil Nao"\n',
        encoding="utf-8")
    monkeypatch.setattr(notify, "ROOT", tmp_path)
    monkeypatch.setattr(notify, "TWITCH_TOKEN_URL", f"{apis.base}/oauth2/token")
    monkeypatch.setattr(notify, "TWITCH_REVOKE_URL", f"{apis.base}/oauth2/revoke")
    monkeypatch.setattr(notify, "TWITCH_API", f"{apis.base}/helix")
    monkeypatch.setattr(notify, "TIKTOK_PROFILE_URL", f"{apis.base}/@{{}}")
    monkeypatch.setattr(notify, "TIKTOK_EMBED_URL", f"{apis.base}/embed/@{{}}")
    monkeypatch.setattr(notify, "DISCORD_API", f"{apis.base}/api")
    monkeypatch.setenv("TWITCH_CLIENT_ID", "cid")
    monkeypatch.setenv("TWITCH_CLIENT_SECRET", "secret")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/1/hooktoken")
    monkeypatch.setenv("DISCORD_TIKTOK_WEBHOOK_URL", "https://discord.com/api/webhooks/2/tiktoktoken")
    monkeypatch.setenv("DISCORD_TEST_WEBHOOK_URL", "https://discord.com/api/webhooks/3/testtoken")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    monkeypatch.delenv("RUN_SOURCE", raising=False)
    return tmp_path


def recent_id(minutes_ago, number):
    """A TikTok video id for an upload that many minutes ago (the upload time is in its upper 32 bits)."""
    return str(((int(time.time()) - minutes_ago * 60) << 32) | number)


def webhook_posts(apis, number):
    return [json.loads(call[2]) for call in apis.calls
            if call[0] == "POST" and call[1].startswith(f"/api/webhooks/{number}/")]


def test_main_posts_and_saves_state(repo, apis, monkeypatch):
    assert notify.main() == 0
    state = json.loads((repo / "state.json").read_text(encoding="utf-8"))
    assert state["streams"]["1"]["message_id"] == "999"
    assert state["tiktok"] == {"beaglemommy": {"video_count": 104}}  # first look: remembered, not announced
    assert "keepalive" in state
    assert (repo / "output").read_text(encoding="utf-8") == "changed=true\nsummary=CarolinaWWM went live\n"
    summary = (repo / "summary.md").read_text(encoding="utf-8")
    assert "| carolinawwm | 🔴 live |" in summary and "| TikTok @BeagleMommy | 104 videos |" in summary
    assert len(webhook_posts(apis, 1)) == 2  # the first one got a 429 and was retried
    assert webhook_posts(apis, 2) == []
    assert ("POST", "/oauth2/revoke") in [call[:2] for call in apis.calls]  # the run's token is revoked

    # next run: still live, nothing to do, nothing to commit
    assert notify.main() == 0
    assert (repo / "output").read_text(encoding="utf-8").endswith("changed=false\nsummary=Update state\n")

    # a new TikTok, checked right away because the run was started by hand
    apis.tiktok.count = 105
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    assert notify.main() == 0
    [post] = webhook_posts(apis, 2)
    assert post["username"] == "Lil Nao" and post["embeds"][0]["title"] == "BeagleMommy uploaded a new TikTok!"
    assert post["allowed_mentions"] == {"parse": []} and "content" not in post
    assert (repo / "output").read_text(encoding="utf-8").endswith(
        "changed=true\nsummary=BeagleMommy uploaded a new TikTok\n")


def test_main_finds_new_tiktoks_through_the_embed(repo, apis, monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    first, second = recent_id(60, 1), recent_id(5, 2)
    apis.tiktok.embed = [first]
    assert notify.main() == 0
    assert json.loads((repo / "state.json").read_text(encoding="utf-8"))["tiktok"] == {"beaglemommy": {"seen": [first]}}
    apis.tiktok.embed = [first, second]
    apis.tiktok.user = {"nickname": "Beagle  Mommy\n", "avatarThumbUrl": "https://p16-sign.tiktokcdn.com/beagle.jpeg"}
    assert notify.main() == 0
    [post] = webhook_posts(apis, 2)
    assert card(post).texts == [heading("Beagle Mommy", profile=f"{apis.base}/@beaglemommy"), f"caption of {second}",
                                f"-# ▶️ 9 views · <t:{int(second) >> 32}:R>"]
    # TikTok's image servers don't answer in this test, so the cover is linked instead of uploaded
    assert card(post).cover == f"https://p16-sign.tiktokcdn.com/{second}.image?x-expires=1"
    assert button_url(post) == f"https://www.tiktok.com/@beaglemommy/video/{second}"
    assert post["username"] == "Lil Nao" and post["allowed_mentions"] == {"parse": []}
    [followed] = json.loads((repo / "state.json").read_text(encoding="utf-8"))["tiktok"]["beaglemommy"]["posted"]
    assert (followed["id"], followed["message_id"], followed["stats"], followed["layout"]) == (
        second, "777", {"views": 9}, "card")
    assert "files" not in followed


def test_main_fails_once_when_tiktok_stays_unreadable(repo, apis, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")  # TikTok is looked at whatever the minute
    since = notify.iso(datetime.now(timezone.utc) - timedelta(hours=4))
    (repo / "state.json").write_text(json.dumps({"streams": {}, "tiktok_trouble": {"since": since},
                                                 "tiktok": {"beaglemommy": {"seen": ["1"], "video_count": 104}}}),
                                     encoding="utf-8")
    assert notify.main() == 1  # the embed answers 404 here: still unreadable, four hours on
    assert "::error::Lil Nao hasn't been able to read any TikTok video list since" in capsys.readouterr().out
    state = json.loads((repo / "state.json").read_text(encoding="utf-8"))
    assert state["tiktok_trouble"] == {"since": since, "alerted": True}  # saved, so the next run doesn't fail again
    assert notify.main() == 0


def test_main_with_tiktoks_official_api(repo, apis, monkeypatch):
    (repo / "config.toml").write_text(
        f'[twitch]\nstreamers = []\n[tiktok]\naccounts = ["BeagleMommy"]\nname = "Lil Nao"\napi = "{apis.base}"\n',
        encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    apis.tiktok.videos = [video(1)]
    assert notify.main() == 0
    assert json.loads((repo / "state.json").read_text(encoding="utf-8"))["tiktok"] == {
        "beaglemommy": {"seen": ["7600000000000000001"]}}
    apis.tiktok.videos = [video(2, caption="New clip"), video(1)]
    assert notify.main() == 0
    [post] = webhook_posts(apis, 2)
    assert card(post).texts[1] == "New clip"
    assert button_url(post).endswith("/video/7600000000000000002")
    assert "| TikTok @BeagleMommy | watching new videos |" in (repo / "summary.md").read_text(encoding="utf-8")


def test_timer_runs_keep_tiktok_at_its_own_pace(repo, apis, monkeypatch):
    assert notify.main() == 0  # first look at the account
    apis.tiktok.count = 105
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("RUN_SOURCE", "timer")
    monkeypatch.setattr(notify, "tiktok_due", lambda now: False)  # whatever minute the test runs at
    assert notify.main() == 0
    assert webhook_posts(apis, 2) == []
    monkeypatch.setenv("RUN_SOURCE", "manual")
    assert notify.main() == 0
    assert len(webhook_posts(apis, 2)) == 1


def test_github_backup_schedule_always_looks_at_tiktok(repo, apis, monkeypatch):
    """Regression: with the panel's timer down, GitHub's late runs almost never fell on a quarter hour."""
    monkeypatch.setattr(notify, "tiktok_due", lambda now: False)
    monkeypatch.setenv("RUN_SOURCE", "manual")
    assert notify.main() == 0  # first look at the account
    apis.tiktok.count = 105
    monkeypatch.setenv("RUN_SOURCE", "schedule")
    assert notify.main() == 0
    assert len(webhook_posts(apis, 2)) == 1


def test_say_posts_through_the_chosen_webhook_without_pinging(repo, apis, monkeypatch, capsys):
    assert notify.say("hi love @everyone", "tiktok") == 0
    assert webhook_posts(apis, 2) == [
        {"content": "hi love @everyone", "allowed_mentions": {"parse": []}, "username": "Lil Nao"}]
    assert notify.say("hello", "twitch") == 0
    assert webhook_posts(apis, 1)[-1]["content"] == "hello"
    monkeypatch.delenv("DISCORD_TIKTOK_WEBHOOK_URL")
    assert notify.say("hi", "tiktok") == 1
    assert "::error::DISCORD_TIKTOK_WEBHOOK_URL is not set" in capsys.readouterr().out


def test_send_test_posts_samples_without_pinging_or_saving(runner, repo, apis, images):
    (repo / "config.toml").write_text(
        '[twitch]\nstreamers = []\nping = "everyone"\nname = "Lil Kifu"\n'
        '[tiktok]\naccounts = ["BeagleMommy"]\nping = "everyone"\nname = "Lil Nao"\n', encoding="utf-8")
    newest = recent_id(5, 2)
    apis.tiktok.embed = [recent_id(60, 1), newest]
    images.images = {f"https://p16-sign.tiktokcdn.com/{newest}.image?x-expires=1": (JPEG, "jpg")}
    assert notify.send_test("CarolinaWWM", "@beaglemommy", wait=0, channel=notify.REAL_CHANNELS) == 0
    assert webhook_posts(apis, 3) == []  # in the real channels, through Lil Kifu's and Lil Nao's own webhooks

    live = webhook_posts(apis, 1)[-1]
    assert live["content"] == "**CarolinaWWM** is live on Twitch!" and live["allowed_mentions"] == {"parse": []}
    embed = live["embeds"][0]
    assert (embed["title"], embed["description"]) == ("Chill ranked", "Playing **VALORANT**")
    # the processing placeholder is skipped, and the frame comes in the size Twitch has
    assert embed["image"] == {"url": f"{apis.base}/frames/v2-320x180.jpg"}
    assert [call[1] for call in apis.calls if call[0] == "HEAD"] == ["/frames/v2-1280x720.jpg", "/frames/v2-320x180.jpg"]
    [(path, ended)] = [(call[1], json.loads(call[2])) for call in apis.calls
                       if call[0] == "PATCH" and call[1].startswith("/api/webhooks/1/")]
    assert path == "/api/webhooks/1/hooktoken/messages/999?with_components=true"
    assert ended["content"] == "**CarolinaWWM** was live. The stream has ended." and ended["components"] == []

    [post] = webhook_posts(apis, 2)
    assert card(post).texts == [heading(profile=f"{apis.base}/@beaglemommy"),  # spelled as in config.toml
                                f"caption of {newest}",  # the newest upload
                                f"-# ▶️ 9 views · <t:{int(newest) >> 32}:R>"]
    assert post["allowed_mentions"] == {"parse": []} and len(post["components"]) == 1  # no ping on top
    [update] = [json.loads(call[2]) for call in apis.calls if call[0] == "PATCH" and "/webhooks/2/" in call[1]]
    assert card(update).texts == card(post).texts  # updated once, the way the counts are
    assert not (repo / "state.json").exists()  # the real checks never hear of it
    assert ("POST", "/oauth2/revoke") in [call[:2] for call in apis.calls]


@pytest.mark.parametrize("channel", ["", "Private test channel"])  # nothing chosen, and test.yml's default
def test_send_test_posts_only_in_the_private_test_channel_unless_told_otherwise(runner, repo, apis, images, capsys,
                                                                                channel):
    (repo / "config.toml").write_text('[twitch]\nstreamers = []\nname = "Lil Kifu"\n'
                                      '[tiktok]\naccounts = ["BeagleMommy"]\nname = "Lil Nao"\n', encoding="utf-8")
    newest = recent_id(5, 2)
    apis.tiktok.embed = [newest]
    images.images = {f"https://p16-sign.tiktokcdn.com/{newest}.image?x-expires=1": (JPEG, "jpg")}
    assert notify.send_test("CarolinaWWM", "beaglemommy", wait=0, channel=channel) == 0
    assert webhook_posts(apis, 1) == [] and webhook_posts(apis, 2) == []
    live, post = webhook_posts(apis, 3)  # both, the way Lil Kifu and Lil Nao post them
    assert (live["content"], live["username"]) == ("**CarolinaWWM** is live on Twitch!", "Lil Kifu")
    assert card(post).texts[0] == heading(profile=f"{apis.base}/@beaglemommy") and post["username"] == "Lil Nao"
    assert [call[1] for call in apis.calls if call[0] == "PATCH"] == [  # turned into "ended", then updated once
        "/api/webhooks/3/testtoken/messages/777?with_components=true"] * 2
    # checked first: the test channel is none of the real ones
    assert [call[1] for call in apis.calls if call[1].startswith("/api/webhooks/")][:3] == [
        "/api/webhooks/3/testtoken", "/api/webhooks/1/hooktoken", "/api/webhooks/2/tiktoktoken"]
    assert "Posting in the private test channel (DISCORD_TEST_WEBHOOK_URL)" in capsys.readouterr().out


SAME_CHANNEL = "DISCORD_TEST_WEBHOOK_URL posts in the same channel as Lil Kifu or Lil Nao"


@pytest.mark.parametrize("names", [("CarolinaWWM", "beaglemommy"), ("CarolinaWWM", ""), ("", "beaglemommy")])
@pytest.mark.parametrize("trouble, error", [
    ("unset", "DISCORD_TEST_WEBHOOK_URL is not set, so nothing was posted"),
    ("Lil Nao's webhook", SAME_CHANNEL),
    ("in Lil Kifu's channel", SAME_CHANNEL),
    ("in Lil Nao's channel", SAME_CHANNEL),
    ("in Lil Nao's channel, no Lil Kifu", SAME_CHANNEL),
    ("deleted", "Couldn't check which channel DISCORD_TEST_WEBHOOK_URL posts in (HTTP 404"),
    ("Lil Nao's deleted", "Couldn't check which channel DISCORD_TIKTOK_WEBHOOK_URL posts in (HTTP 404"),
    ("no channel named", "Discord didn't say which channel DISCORD_TEST_WEBHOOK_URL posts in"),
    ("none named for Lil Kifu", "Discord didn't say which channel DISCORD_WEBHOOK_URL posts in"),
    ("an odd answer for Lil Nao", "Couldn't check which channel DISCORD_TIKTOK_WEBHOOK_URL posts in ('list'"),
    ("a web page", "Couldn't check which channel DISCORD_TEST_WEBHOOK_URL posts in (Expecting value"),
    ("a page that isn't UTF-8", "Couldn't check which channel DISCORD_TEST_WEBHOOK_URL posts in ('utf-8' codec"),
    ("a lookalike", "DISCORD_TEST_WEBHOOK_URL is not a Discord webhook URL"),
])
def test_send_test_never_posts_in_the_real_channels_instead(repo, apis, monkeypatch, capsys, trouble, error, names):
    """The private test channel is chosen so that nobody else sees the posts: if it can't be used, nothing is
    posted, whichever test runs. Lil Kifu and Lil Nao post in channels of their own here (100 and 200)."""
    if trouble == "unset":
        monkeypatch.delenv("DISCORD_TEST_WEBHOOK_URL")
    elif trouble == "Lil Nao's webhook":
        monkeypatch.setenv("DISCORD_TEST_WEBHOOK_URL", "https://discord.com/api/webhooks/2/tiktoktoken")
    elif trouble == "a lookalike":  # Python's \w takes the "ö", http.client wouldn't
        monkeypatch.setenv("DISCORD_TEST_WEBHOOK_URL", "https://discord.com/api/webhooks/3/testt\u00f6ken")
    else:
        if trouble == "in Lil Nao's channel, no Lil Kifu":
            monkeypatch.delenv("DISCORD_WEBHOOK_URL")
        apis.discord.channels.update({
            "in Lil Kifu's channel": {"1": "300"}, "in Lil Nao's channel": {"2": "300"},
            "in Lil Nao's channel, no Lil Kifu": {"2": "300"}, "deleted": {"3": None}, "Lil Nao's deleted": {"2": None},
            "no channel named": {"3": {"id": "3", "type": 1, "channel_id": None}},  # how Discord would say it
            "none named for Lil Kifu": {"1": {"id": "1", "type": 1}},
            "an odd answer for Lil Nao": {"2": []},
            "a web page": {"3": "<!doctype html><title>Just a moment...</title>"},
            "a page that isn't UTF-8": {"3": "<html>café</html>".encode("latin-1")},
        }[trouble])
    apis.tiktok.embed = [recent_id(5, 2)]
    assert notify.send_test(*names, wait=0) == 1
    out = capsys.readouterr().out
    assert f"::error::{error}" in out
    assert all(token not in out for token in ("hooktoken", "tiktoktoken", "testtoken", "testt\u00f6ken"))
    assert not [call for call in apis.calls if call[0] in ("POST", "PATCH")]  # nothing, not even a Twitch token


def test_the_test_workflow_offers_the_private_test_channel_first():
    workflow = (Path(notify.__file__).parent / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
    options = re.search(r"options: \[(.*)\]", workflow)[1]
    assert [option.strip().strip('"') for option in options.split(",")] == ["Private test channel", notify.REAL_CHANNELS]
    assert 'default: "Private test channel"' in workflow and "TEST_CHANNEL: ${{ inputs.channel }}" in workflow
    assert "DISCORD_TEST_WEBHOOK_URL: ${{ secrets.DISCORD_TEST_WEBHOOK_URL }}" in workflow


def test_only_the_step_that_saves_state_gets_a_token_that_can_push():
    """No workflow's checkout keeps a token: the check, which downloads TikTok's pictures, runs without one.
    notify.yml gives one to Save state alone, through a credential helper git asks when it pushes."""
    for path in sorted(WORKFLOWS.glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        checkouts = re.findall(r"- uses: actions/checkout@\S+\n((?: {8}.*\n)*)", text)
        assert checkouts and all(re.search(r"^ +persist-credentials: false\b", step, re.M) for step in checkouts), path
    workflow = (WORKFLOWS / "notify.yml").read_text(encoding="utf-8")
    save = workflow[workflow.index("- name: Save state"):]  # the last step
    assert re.findall(r"github\.token|secrets\.GITHUB_TOKEN|token:", workflow) == ["github.token"]
    lines = {line.strip() for line in save.splitlines()}  # whole lines: "credential.helperx" is no helper
    assert {"GH_TOKEN: ${{ github.token }}", 'GIT_CONFIG_COUNT: "1"', "GIT_CONFIG_KEY_0: credential.helper"} <= lines
    assert """GIT_CONFIG_VALUE_0: '!f() { echo username=x-access-token; echo "password=$GH_TOKEN"; }; f'""" in lines


WORKFLOWS = Path(notify.__file__).parent / ".github" / "workflows"
SECRETS = ("TWITCH_CLIENT_ID", "TWITCH_CLIENT_SECRET", "DISCORD_WEBHOOK_URL", "DISCORD_TIKTOK_WEBHOOK_URL",
           "DISCORD_TEST_WEBHOOK_URL")
FORM_NAMES = ("TEST_TWITCH", "TEST_TIKTOK", "TEST_CHANNEL", "SAY_TEXT", "SAY_AS")  # test.yml's and say.yml's forms


def run_entry_point():
    """notify.py's own `if __name__ == "__main__":` lines, run inside this notify. Never a new process: a fresh
    notify would use the real addresses of Discord, Twitch and TikTok, not the fake ones."""
    source = Path(notify.__file__).read_text(encoding="utf-8")
    start = source.index('if __name__ == "__main__":')
    # `python3 notify.py` runs these lines before anything below them exists (here, in the imported notify, it would)
    assert ast.parse(source).body[-1].lineno == source[:start].count("\n") + 1, "code below the __main__ block"
    with pytest.raises(SystemExit) as stopped:
        exec(compile("\n" * source[:start].count("\n") + source[start:], notify.__file__, "exec"),
             {**vars(notify), "__name__": "__main__"})
    return stopped.value.code


def run_workflow(monkeypatch, workflow, inputs=None, unset=()):
    """A run of one of the workflows started with "Run workflow": its form filled in (the rest as the form comes
    up), the step's own variables and secrets and nothing else, then the step's own command."""
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    # nothing this reading can't see: a second python step, variables set for the whole job or workflow
    assert len(re.findall("python", text)) == 1 and set(re.findall(r"^( *)env:", text, re.M)) == {" " * 8}
    form = {name: (re.search(r'^ +default: "?(.*?)"?(?:[ \t]+#.*)?$', body, re.M) or [None, ""])[1]
            for name, body in re.findall(r"^      (\w+):\n((?: {8}.*\n)+)", text, re.M)}
    form.update(inputs or {})
    step = text[text.index("run: python3 notify.py"):]
    passed = re.findall(r"^ +(\w+): \$\{\{ (inputs|secrets)\.(\w+)( \|\| github\.event_name)? \}\}$", step, re.M)
    names = (*FORM_NAMES, "RUN_SOURCE", *SECRETS)
    assert {key for key, *_ in passed} <= set(names)  # exactly as notify.py spells them: Linux, unlike Windows, minds
    for name in names:
        if name not in [key for key, *_ in passed]:
            monkeypatch.delenv(name, raising=False)  # a step's env holds only what the step passes
    for key, kind, name, or_event in passed:
        if kind == "inputs":
            monkeypatch.setenv(key, form[name] or ("workflow_dispatch" if or_event else ""))
    for name in unset:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    # a comment starts at a "#" after a space (YAML and bash alike): "--test#x" reaches notify.py whole
    monkeypatch.setattr(sys, "argv", re.match(r"run: python3 (notify\.py.*?)(?:[ \t]+#.*)?$", step, re.M)[1].split())
    return run_entry_point()


@pytest.fixture
def committed(repo, apis):
    """main's state.json, while a stream went live and a TikTok came out since the last real check."""
    old, new = recent_id(600, 1), recent_id(10, 2)
    text = json.dumps({"keepalive": notify.iso(datetime.now(timezone.utc)), "streams": {},
                       "tiktok": {"beaglemommy": {"seen": [old]}}}, indent=2, sort_keys=True) + "\n"
    (repo / "state.json").write_text(text, encoding="utf-8")
    apis.live["1"] = stream(started_at=notify.iso(datetime.now(timezone.utc) - timedelta(minutes=2)))
    apis.tiktok.embed = [new, old]
    return text


@pytest.mark.parametrize("inputs, unset", [
    ({}, ()),                                  # "Run workflow" with the form as it comes up
    ({"twitch": " ", "tiktok": "\t"}, ()),     # blanks are nothing too
    ({"channel": notify.REAL_CHANNELS}, ()),   # nothing to post there either
    ({}, ("DISCORD_TEST_WEBHOOK_URL",)),       # without the test channel's secret
])
def test_the_test_workflow_with_nothing_filled_in_posts_nothing(monkeypatch, capsys, repo, apis, committed, inputs,
                                                                 unset):
    """Such a run once ran the real check: real posts the next real check (which never heard of them) repeated."""
    assert run_workflow(monkeypatch, "test.yml", inputs, unset) == 1
    assert "::error::Enter a Twitch streamer, a TikTok account or both, so nothing was posted" in capsys.readouterr().out
    assert apis.calls == []  # nothing at all: no Twitch token, no webhook looked up
    assert (repo / "state.json").read_text(encoding="utf-8") == committed


@pytest.mark.parametrize("channel", ["as the form comes up", notify.REAL_CHANNELS, "not given"])
def test_the_test_workflow_posts_where_its_form_says(runner, monkeypatch, repo, apis, images, channel):
    newest = recent_id(5, 2)
    apis.tiktok.embed = [newest]
    images.images = {f"https://p16-sign.tiktokcdn.com/{newest}.image?x-expires=1": (JPEG, "jpg")}
    monkeypatch.setattr(notify.time, "sleep", lambda seconds: None)  # the sample's minute before "ended"
    inputs = {"twitch": "CarolinaWWM", "tiktok": "beaglemommy"}
    if channel == notify.REAL_CHANNELS:
        inputs["channel"] = channel
    assert run_workflow(monkeypatch, "test.yml", inputs, ("TEST_CHANNEL",) if channel == "not given" else ()) == 0
    if channel == notify.REAL_CHANNELS:
        assert webhook_posts(apis, 1) and len(webhook_posts(apis, 2)) == 1 and webhook_posts(apis, 3) == []
    else:  # an older form without the choice included
        assert webhook_posts(apis, 1) == [] and webhook_posts(apis, 2) == [] and len(webhook_posts(apis, 3)) == 2


def test_the_other_workflows_still_do_their_jobs(monkeypatch, capsys, repo, apis, committed):
    assert run_workflow(monkeypatch, "notify.yml") == 0  # the real check
    assert webhook_posts(apis, 1)[-1]["content"] == "**CarolinaWWM** is live on Twitch!"
    assert len(webhook_posts(apis, 2)) == 1
    assert run_workflow(monkeypatch, "say.yml", {"text": " hello all "}) == 0
    assert webhook_posts(apis, 2)[-1] == {"content": "hello all", "allowed_mentions": {"parse": []},
                                          "username": "Lil Nao"}
    calls = len(apis.calls)
    assert run_workflow(monkeypatch, "say.yml", {"text": " \n "}) == 1  # nothing to say: not the real check either
    assert "::error::The text is empty, so nothing was posted" in capsys.readouterr().out
    assert len(apis.calls) == calls


def test_a_failed_real_check_fails_its_run(monkeypatch, capsys, repo, apis):
    """A failed run is what makes GitHub email the owner."""
    monkeypatch.setenv("TWITCH_CLIENT_SECRET", "wrong")
    assert run_workflow(monkeypatch, "notify.yml") == 1
    assert "::error::Twitch rejected" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [["--tset"], ["test"], ["-t"], ["--test", "--say"], ["--test", ""], ["--TEST"]])
def test_an_unknown_command_line_posts_nothing(monkeypatch, capsys, repo, apis, argv):
    monkeypatch.setattr(sys, "argv", ["notify.py", *argv])
    assert run_entry_point() == 2
    assert f"::error::notify.py takes --test, --say or nothing, not {' '.join(argv)!r}" in capsys.readouterr().out
    assert apis.calls == []


TEST_REFUSED = "Enter a Twitch streamer, a TikTok account or both, so nothing was posted"
SAY_REFUSED = "The text is empty, so nothing was posted"


@pytest.mark.parametrize("name", FORM_NAMES)
def test_any_form_variable_keeps_a_run_without_arguments_off_the_real_check(monkeypatch, capsys, repo, apis, committed,
                                                                            name):
    """The variables alone, without --test or --say: any one of them, even blank, is enough."""
    for other in FORM_NAMES:
        monkeypatch.delenv(other, raising=False)
    monkeypatch.setenv(name, "")
    monkeypatch.setattr(sys, "argv", ["notify.py"])
    assert run_entry_point() == 1
    assert f"::error::{TEST_REFUSED if name.startswith('TEST_') else SAY_REFUSED}" in capsys.readouterr().out
    assert apis.calls == [] and (repo / "state.json").read_text(encoding="utf-8") == committed


@pytest.mark.parametrize("workflow, error", [("test.yml", TEST_REFUSED), ("say.yml", SAY_REFUSED)])
def test_the_run_line_alone_keeps_a_test_or_say_run_off_the_real_check(monkeypatch, capsys, repo, apis, committed,
                                                                       workflow, error):
    """The run line alone: its --test or --say, with none of the form's variables reaching notify.py."""
    assert run_workflow(monkeypatch, workflow, unset=FORM_NAMES) == 1
    assert f"::error::{error}" in capsys.readouterr().out  # the exit code alone can't tell: a real check fails here too
    assert apis.calls == [] and (repo / "state.json").read_text(encoding="utf-8") == committed


def test_the_say_workflow_offers_whom_notify_py_knows():
    options = re.search(r"options: \[(.*)\]", (WORKFLOWS / "say.yml").read_text(encoding="utf-8"))[1]
    assert [option.strip().strip('"') for option in options.split(",")] == list(notify.SAY_AS)


@pytest.mark.parametrize("who, webhook", [("Lil Nao (TikTok)", 2), ("Lil Kifu (Twitch)", 1)])
def test_the_say_workflow_posts_as_whoever_its_form_names(monkeypatch, repo, apis, who, webhook):
    assert run_workflow(monkeypatch, "say.yml", {"text": "hi", "as": who}) == 0
    posted = {(call[1].split("/")[3], json.loads(call[2])["content"]) for call in apis.calls if call[0] == "POST"}
    assert posted == {(str(webhook), "hi")}  # through that webhook only (Lil Kifu's answers a 429 first)


def test_the_say_workflow_posts_nothing_as_someone_it_doesnt_know(monkeypatch, capsys, repo, apis):
    """A choice renamed in say.yml alone: never a guess at whose channel the text goes to."""
    assert run_workflow(monkeypatch, "say.yml", {"text": "hi", "as": "Lil Kifu"}) == 2
    assert "::error::SAY_AS is none of Lil Nao (TikTok), Lil Kifu (Twitch), so nothing" in capsys.readouterr().out
    assert apis.calls == []


DOTENV = ("TWITCH_CLIENT_ID=cid\nTWITCH_CLIENT_SECRET=secret\n"
          "DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/1/hooktoken\n"
          "DISCORD_TIKTOK_WEBHOOK_URL=https://discord.com/api/webhooks/2/tiktoktoken\n"
          "DISCORD_TEST_WEBHOOK_URL=https://discord.com/api/webhooks/3/testtoken\n")


@pytest.fixture
def pc(monkeypatch, repo):
    """A PC: no GitHub variables, the secrets only in .env next to notify.py, pictures never downloaded. Returns a
    function that writes .env and runs notify.py with the given arguments."""
    github = ("GITHUB_ACTIONS", "RUNNER_ENVIRONMENT", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY", "GITHUB_EVENT_NAME",
              "RUN_SOURCE")
    for name in (*FORM_NAMES, *SECRETS, *github):
        monkeypatch.setenv(name, "")  # known to monkeypatch, so whatever .env sets is removed after the test
        monkeypatch.delenv(name)
    monkeypatch.setattr(notify, "fetch_image", REAL_FETCH_IMAGE)  # the real one: it never downloads on a PC
    monkeypatch.setattr(notify.time, "sleep", lambda seconds: None)  # the sample's minute before "ended"
    monkeypatch.setattr(notify, "tiktok_due", lambda now: True)  # a real check looks at TikTok too

    def run(extra, *args):
        (repo / ".env").write_text(DOTENV + extra, encoding="utf-8")
        monkeypatch.setattr(sys, "argv", ["notify.py", *args])
        return run_entry_point()
    return run


def test_a_test_run_on_a_pc_takes_the_names_from_dotenv(pc, capsys, repo, apis, committed):
    assert pc("TEST_TWITCH=CarolinaWWM\nTEST_TIKTOK=beaglemommy\n", "--test") == 0
    assert "Posting in the private test channel" in capsys.readouterr().out
    assert webhook_posts(apis, 1) == [] and webhook_posts(apis, 2) == []
    live, post = webhook_posts(apis, 3)  # both samples, in the private test channel
    assert live["content"] == "**CarolinaWWM** is live on Twitch!" and post["flags"] == 1 << 15
    assert apis.discord.uploads == []  # linked, never downloaded
    assert (repo / "state.json").read_text(encoding="utf-8") == committed  # nothing saved


def test_say_on_a_pc_takes_the_text_from_dotenv(pc, repo, apis, committed):
    assert pc("SAY_TEXT=hello all\nSAY_AS=Lil Kifu (Twitch)\n", "--say") == 0
    assert webhook_posts(apis, 1)[-1]["content"] == "hello all" and webhook_posts(apis, 2) == []
    assert (repo / "state.json").read_text(encoding="utf-8") == committed


@pytest.mark.parametrize("extra", ["TEST_TWITCH=CarolinaWWM\n", "TEST_TIKTOK=beaglemommy\n",
                                   "TEST_CHANNEL=Private test channel\n", "SAY_TEXT=hello\n", "SAY_AS=Lil Nao (TikTok)\n",
                                   "test_twitch=CarolinaWWM\n", "TEST_TWITCH=\n"])
def test_the_real_check_refuses_while_dotenv_holds_a_form_name(pc, capsys, repo, apis, committed, extra):
    """Such a .env asks for a test or a message: plain notify.py would have run the real check in the real channels."""
    assert pc(extra) == 2
    assert "::error::.env holds " in capsys.readouterr().out
    assert apis.calls == [] and (repo / "state.json").read_text(encoding="utf-8") == committed


def test_a_pc_with_only_the_secrets_in_dotenv_runs_the_real_check(pc, capsys, repo, apis, committed):
    assert pc("") == 0
    assert "CarolinaWWM went live" in capsys.readouterr().out
    assert webhook_posts(apis, 1) and len(webhook_posts(apis, 2)) == 1 and webhook_posts(apis, 3) == []
    assert (repo / "state.json").read_text(encoding="utf-8") != committed


def test_names_from_the_shell_win_over_dotenv_and_blanks_still_refuse(pc, monkeypatch, capsys, apis):
    assert pc("TEST_TWITCH= \nTEST_TIKTOK=\n", "--test") == 1
    assert f"::error::{TEST_REFUSED}" in capsys.readouterr().out
    monkeypatch.setenv("TEST_TWITCH", "")  # as test.yml passes an empty field: .env can't fill it in
    monkeypatch.setenv("TEST_TIKTOK", "")
    assert pc("TEST_TWITCH=CarolinaWWM\n", "--test") == 1
    assert apis.calls == []


def test_the_readme_runs_tests_on_a_pc_with_the_flag():
    readme = (Path(notify.__file__).parent / "README.md").read_text(encoding="utf-8")
    section = readme[readme.index("## Local test run"):]
    assert "`python notify.py --test`" in section and "`python notify.py` alone is the real check" in section


def run_script(tmp_path, argv, env):
    """notify.py as GitHub starts it: a new process, `python3 notify.py ...`, in a folder of its own. No secret is
    set, so no request is ever made (the proxy variables point at a closed local port, just in case)."""
    folder = tmp_path / "workspace"
    folder.mkdir()
    (folder / "notify.py").write_text(Path(notify.__file__).read_text(encoding="utf-8"), encoding="utf-8")
    (folder / "config.toml").write_text('[twitch]\nstreamers = ["carolinawwm"]\n[tiktok]\naccounts = ["BeagleMommy"]\n',
                                        encoding="utf-8")
    base = {key: value for key, value in os.environ.items()
            if key.upper() in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "WINDIR", "COMSPEC")}
    base.update({"HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9", "NO_PROXY": ""})
    done = subprocess.run([sys.executable, "-I", "-X", "utf8", "notify.py", *argv], cwd=folder, env={**base, **env},
                          capture_output=True, text=True, encoding="utf-8", timeout=60)
    return done.returncode, done.stdout + done.stderr, (folder / "state.json").exists()


@pytest.mark.parametrize("argv, env, code, says, real_check", [
    (["--test"], {"TEST_TWITCH": "", "TEST_TIKTOK": "", "TEST_CHANNEL": "Private test channel"}, 1, TEST_REFUSED, False),
    (["--say"], {"SAY_TEXT": " \n ", "SAY_AS": "Lil Nao (TikTok)"}, 1, SAY_REFUSED, False),
    (["--tset"], {}, 2, "notify.py takes --test, --say or nothing", False),
    ([], {"TEST_CHANNEL": "Private test channel"}, 1, TEST_REFUSED, False),  # the variables alone
    ([], {"RUN_SOURCE": "timer"}, 1, "DISCORD_WEBHOOK_URL is not set", True),  # notify.yml: the real check
])
def test_the_real_entry_point_in_a_new_process(tmp_path, argv, env, code, says, real_check):
    returncode, output, saved = run_script(tmp_path, argv, env)
    assert returncode == code and says in output and "Traceback" not in output, output
    assert saved == real_check  # only the real check writes state.json


def test_send_test_uploads_the_cover_and_checks_it_survives_an_update(runner, repo, apis, images, capsys):
    newest = recent_id(5, 2)
    cover = f"https://p16-sign.tiktokcdn.com/{newest}.image?x-expires=1"
    apis.tiktok.embed = [newest]
    apis.tiktok.user = {"nickname": "Beagle", "avatarThumbUrl": "https://p16-sign.tiktokcdn.com/beagle.jpeg"}
    images.images = {cover: (JPEG, "jpg"), "https://p16-sign.tiktokcdn.com/beagle.jpeg": (PNG, "png")}
    assert notify.send_test("", "beaglemommy", wait=0) == 0
    [post] = webhook_posts(apis, 3)
    assert card(post).cover == "attachment://cover.jpg" and post["attachments"] == [{"id": 0, "filename": "cover.jpg"}]
    assert apis.discord.uploads == [[("cover.jpg", "image/jpeg", JPEG)]]  # intact
    assert images.asked == [cover]  # the profile picture isn't even downloaded
    [update] = [json.loads(call[2]) for call in apis.calls if call[0] == "PATCH"]
    assert update["attachments"] == [{"id": "550", "filename": "cover.jpg"}]  # kept as it is, not uploaded again
    assert card(update).cover == "attachment://cover.jpg"
    assert apis.discord.uploads == [[("cover.jpg", "image/jpeg", JPEG)]]
    out = capsys.readouterr().out
    assert "as a card with cover.jpg uploaded" in out and "::warning::" not in out
    assert "after an update, cover.jpg still shows" in out


def test_send_test_checks_a_trimmed_cover_the_same_way(runner, repo, apis, images, pillow, capsys):
    newest = recent_id(5, 2)
    cover = f"https://p16-sign.tiktokcdn.com/{newest}.image?x-expires=1"
    apis.tiktok.embed = [newest]
    images.images = {cover: (letterboxed(quality=80), "jpg")}
    assert notify.send_test("", "beaglemommy", wait=0) == 0
    [post] = webhook_posts(apis, 3)
    assert card(post).cover == "attachment://cover.png" and post["attachments"] == [{"id": 0, "filename": "cover.png"}]
    [[(name, kind, uploaded)]] = apis.discord.uploads
    assert (name, kind, picture_of(uploaded).width) == ("cover.png", "image/png", 540)
    assert picture_of(uploaded).height < 400  # the bars are gone
    [update] = [json.loads(call[2]) for call in apis.calls if call[0] == "PATCH"]
    assert update["attachments"] == [{"id": "550", "filename": "cover.png"}] and card(update).cover == "attachment://cover.png"
    out = capsys.readouterr().out
    assert "trimmed the black bars off the cover (540x960 -> 540x" in out and "::warning::" not in out
    assert "as a card with cover.png uploaded" in out and "after an update, cover.png still shows" in out


@pytest.mark.parametrize("trouble, error", [
    ("download", "the cover didn't end up as an uploaded file"),  # TikTok's server refuses
    ("refuse_uploads", "the cover didn't end up as an uploaded file"),
    ("hide_ids", "the cover didn't end up as an uploaded file"),
    ("refuse_cards", "Discord refused the card"),
])
def test_send_test_fails_unless_the_cover_is_uploaded(runner, repo, apis, images, capsys, trouble, error):
    """The test run is the one check against the real Discord: it passes only if real posts would keep their cover."""
    newest = recent_id(5, 2)
    apis.tiktok.embed = [newest]
    if trouble != "download":
        images.images = {f"https://p16-sign.tiktokcdn.com/{newest}.image?x-expires=1": (JPEG, "jpg")}
        setattr(apis.discord, trouble, True)
    assert notify.send_test("", "beaglemommy", wait=0) == 1
    out = capsys.readouterr().out
    assert f"::error::Lil Nao: {error}" in out and "::warning::" in out  # and the warning above says why
    assert not [call for call in apis.calls if call[0] == "PATCH"]  # no update: it could remove the cover


def test_send_test_fails_when_an_update_loses_the_cover(runner, repo, apis, images, capsys):
    newest = recent_id(5, 2)
    apis.tiktok.embed = [newest]
    images.images = {f"https://p16-sign.tiktokcdn.com/{newest}.image?x-expires=1": (JPEG, "jpg")}
    apis.discord.forget_files = True  # what a Discord that drops the files on an edit would look like
    assert notify.send_test("", "beaglemommy", wait=0) == 1
    assert "after an update, cover.jpg NO LONGER SHOWS" in capsys.readouterr().out


def test_send_test_says_when_tiktok_gave_it_no_cover_to_check(runner, repo, apis, images, capsys, monkeypatch):
    """A green run is no proof that covers are uploaded if TikTok listed none for the test post."""
    listed = notify.tiktok_embed_videos
    monkeypatch.setattr(notify, "tiktok_embed_videos",
                        lambda handle: [{**video, "cover": ""} for video in listed(handle)])
    apis.tiktok.embed = [recent_id(5, 2)]
    assert notify.send_test("", "beaglemommy", wait=0) == 0
    out = capsys.readouterr().out
    assert "::warning::Lil Nao: TikTok listed no cover for this video, so uploading one wasn't checked" in out
    assert "::error::" not in out and len([call for call in apis.calls if call[0] == "PATCH"]) == 1  # still updated


def test_a_test_run_on_a_pc_says_the_upload_check_needs_githubs_runner(repo, apis, monkeypatch, capsys):
    """A PC never downloads the cover, so its test post links it: that is no reason to report a failure."""
    monkeypatch.setattr(notify, "fetch_image", REAL_FETCH_IMAGE)  # the real one: it never downloads on a PC
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("RUNNER_ENVIRONMENT", raising=False)
    newest = recent_id(5, 2)
    apis.tiktok.embed = [newest]
    apis.tiktok.user = {"nickname": "Beagle", "avatarThumbUrl": "https://p16-sign.tiktokcdn.com/beagle.jpeg"}
    assert notify.send_test("", "beaglemommy", wait=0) == 0
    out = capsys.readouterr().out
    assert "Covers are only uploaded on GitHub's runner" in out and "::error::" not in out
    [post] = webhook_posts(apis, 3)
    assert card(post).cover == f"https://p16-sign.tiktokcdn.com/{newest}.image?x-expires=1"
    assert apis.discord.uploads == []
    assert not [call for call in apis.calls if call[0] == "PATCH"]
    listed = notify.tiktok_embed_videos  # and without a cover, it doesn't claim to have linked one
    monkeypatch.setattr(notify, "tiktok_embed_videos", lambda handle: [{**video, "cover": ""} for video in listed(handle)])
    assert notify.send_test("", "beaglemommy", wait=0) == 0
    out = capsys.readouterr().out
    assert "as a card without a cover: TikTok listed none for this video" in out and "linked" not in out


def test_send_test_keeps_trying_to_end_the_sample(repo, apis, monkeypatch):
    monkeypatch.setattr(notify.time, "sleep", lambda seconds: None)
    apis.discord.failing_edits = 2
    assert notify.send_test("carolinawwm", "", wait=60) == 0
    assert [call[0] for call in apis.calls].count("PATCH") == 3
    assert webhook_posts(apis, 1) == [] and webhook_posts(apis, 2) == [] and len(webhook_posts(apis, 3)) == 1


def test_send_test_reports_what_it_couldnt_do(repo, apis, capsys):
    assert notify.send_test("nobody_here", "beaglemommy", wait=0) == 1  # the embed answers 404 here
    out = capsys.readouterr().out
    assert "::error::There's no Twitch user called 'nobody_here'" in out
    assert "::error::TikTok test: HTTP 404" in out
    assert webhook_posts(apis, 1) == [] and webhook_posts(apis, 2) == [] and webhook_posts(apis, 3) == []


def test_markdown_links_in_captions_are_not_clickable():
    embed = notify.tiktok_video_embed("X", {"caption": "free nitro [click](https://evil.example) *now*"})
    assert embed["description"] == r"free nitro \[click\](https://evil.example) \*now\*"


def test_an_embeds_caption_stays_within_discords_limit_once_escaped():
    """Every "*" gets a backslash: 5000 of them would make 10000 characters, and Discord takes 4096."""
    description = notify.tiktok_video_embed("X", {"caption": "*" * 5000})["description"]
    assert description == "\\*" * 2047 + "…" and len(description) <= 4096


def test_a_crash_after_posting_still_saves_what_was_posted(repo, apis, monkeypatch, capsys):
    def broken(*args, **kwargs):
        raise RuntimeError("TikTok changed something")
    monkeypatch.setattr(notify, "check_tiktok", broken)
    assert notify.main() == 1
    state = json.loads((repo / "state.json").read_text(encoding="utf-8"))
    assert state["streams"]["1"]["message_id"] == "999"  # the Twitch post is remembered
    assert (repo / "output").read_text(encoding="utf-8").startswith("changed=true")
    assert "::error::Unexpected RuntimeError: TikTok changed something" in capsys.readouterr().out
    assert notify.main() == 1  # still broken, but the stream isn't announced a second time
    assert len(webhook_posts(apis, 1)) == 2  # the first post (retried once after a 429), nothing more


def test_main_without_tiktok_webhook_still_does_twitch(repo, monkeypatch, capsys):
    monkeypatch.delenv("DISCORD_TIKTOK_WEBHOOK_URL")
    assert notify.main() == 0
    assert "DISCORD_TIKTOK_WEBHOOK_URL is not set" in capsys.readouterr().out
    state = json.loads((repo / "state.json").read_text(encoding="utf-8"))
    assert state["streams"]["1"]["message_id"] == "999" and "tiktok" not in state


def test_main_reports_wrong_twitch_secret(repo, monkeypatch, capsys):
    monkeypatch.setenv("TWITCH_CLIENT_SECRET", "wrong")
    assert notify.main() == 1
    assert "::error::Twitch rejected" in capsys.readouterr().out


def test_main_reports_missing_secrets(repo, monkeypatch, capsys):
    monkeypatch.delenv("DISCORD_WEBHOOK_URL")
    assert notify.main() == 1
    assert "::error::DISCORD_WEBHOOK_URL is not set" in capsys.readouterr().out


def test_main_fails_and_names_lil_naos_secret_when_its_webhook_is_gone(repo, apis, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    (repo / "state.json").write_text(json.dumps({"streams": {}, "tiktok": {"beaglemommy": {"video_count": 104}}}),
                                     encoding="utf-8")
    apis.tiktok.count, apis.discord.channels["2"] = 105, None  # an upload, and Lil Nao's webhook was deleted
    assert notify.main() == 1  # a failed run: GitHub emails the owner
    out = capsys.readouterr().out
    assert ("::error::Discord doesn't accept the webhook anymore. Create a new one and update the "
            "DISCORD_TIKTOK_WEBHOOK_URL secret") in out and "tiktoktoken" not in out
    assert json.loads((repo / "state.json").read_text(encoding="utf-8"))["tiktok"]["beaglemommy"]["video_count"] == 104
