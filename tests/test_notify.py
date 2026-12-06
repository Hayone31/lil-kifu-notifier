import http.client
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

import notify
from notify import Config, ConfigError, HttpError

T0 = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
CHECK = timedelta(minutes=5)
CAROL = {"id": "1", "login": "carolinawwm", "display_name": "CarolinaWWM",
         "profile_image_url": "https://cdn/pfp.png"}


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    monkeypatch.setattr(notify, "TIKTOK_PAUSE", 0)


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
        self.sent, self.edits = [], []
        self.fail_send = self.fail_edit = None
        self._next_id = 100

    def send(self, payload):
        if self.fail_send:
            error, self.fail_send = self.fail_send, None
            raise error
        self._next_id += 1
        self.sent.append(payload)
        return str(self._next_id)

    def edit(self, message_id, payload):
        if self.fail_edit:
            raise self.fail_edit
        self.edits.append((message_id, payload))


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


def test_webhook_token_never_appears_in_errors():
    assert notify._redact("https://discord.com/api/v10/webhooks/1/s3cret/messages/2?with_components=true") == (
        "https://discord.com/api/v10/webhooks/1/***/messages/2?with_components=true")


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
        "embeds": [{"title": "BeagleMommy uploaded a new TikTok!", "color": 0xDB4263,
                    "description": r"Boss\_fight \*clip\*", "image": {"url": "https://cdn/cover2.jpg"},
                    "timestamp": uploaded(2)}],
        "components": [{"type": 1, "components": [{"type": 2, "style": 5, "label": "View on TikTok",
                                                   "url": "https://www.tiktok.com/@beaglemommy/video/7600000000000000002"}]}],
        "allowed_mentions": {"parse": []},
        "username": "Lil Nao",
    }]
    api.videos = [video(2)]  # a video was deleted: nothing to announce
    assert run() == []
    api.videos += [video(n) for n in range(3, 9)]  # a burst after an outage: only the newest three are posted
    assert run() == ["BeagleMommy uploaded a new TikTok"] * 3
    assert [p["embeds"][0]["image"]["url"] for p in hook.sent[-3:]] == [f"https://cdn/cover{n}.jpg" for n in (6, 7, 8)]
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


def embed_page(handle="renaissance.guild", items=(), owner=None, **extra):
    """TikTok's creator-profile embed as it really comes: the data sits in a script tag."""
    data = {"source": {"data": {f"/embed/@{handle}": {
        "isError": False, "pageName": "creator", "userInfo": {"uniqueId": owner or handle}, "videoList": list(items), **extra}},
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
    assert post["embeds"][0] == {"title": "BeagleMommy uploaded a new TikTok!", "color": 0xDB4263,
                                 "description": "clip 2", "image": {"url": "https://cdn/cover2.jpg"},
                                 "timestamp": uploaded(2)}
    assert post["components"][0]["components"][0]["url"] == f"https://www.tiktok.com/@beaglemommy/video/{video(2)['id']}"
    assert video(3)["id"] in state["tiktok"]["beaglemommy"]["seen"]  # skipped, not retried
    assert f"skipping video {video(3)['id']}, it belongs to another account" in capsys.readouterr().out  # never silently

    listing.numbers = [1, 2, 3, 4, 5]
    failures[video(4)["id"]] = HttpError(404, "{}", "x")  # any failure is tried again: a video is never lost to one
    failures[video(5)["id"]] = HttpError(503, "{}", "x")
    assert run() == []
    failures.clear()
    assert run() == ["BeagleMommy uploaded a new TikTok"] * 2
    assert [p["embeds"][0]["description"] for p in hook.sent[-2:]] == ["clip 4", "clip 5"]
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
    assert [p["components"][0]["components"][0]["url"] for p in hook.sent] == [video(2)["url"]]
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
    assert [p["components"][0]["components"][0]["url"] for p in hook.sent[1:]] == [video(2)["url"]]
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
    assert hook.sent[0]["components"][0]["components"][0]["url"] == video(1)["url"]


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
    assert "footer" not in hook.sent[0]["embeds"][0]  # no views yet: no footer rather than a 0
    views["n"] = 300
    extra.add(3)  # and a new upload in the same run as the update
    assert run(ON_TIME + timedelta(hours=1)) == ["BeagleMommy uploaded a new TikTok"]
    [(message_id, payload)] = hook.edits
    assert message_id == "101" and payload == {"embeds": [{
        "title": "BeagleMommy uploaded a new TikTok!", "color": 0xDB4263, "description": video(2)["caption"],
        "image": {"url": "https://cdn/fresh3.jpg"}, "footer": {"text": "▶️ 300 views"}, "timestamp": uploaded(2)}]}
    followed = {post["id"]: post for post in state["tiktok"]["beaglemommy"]["posted"]}
    assert followed[video(2)["id"]]["stats"] == {"views": 300} and followed[video(2)["id"]]["refreshes"] == 1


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


def test_a_refresh_discord_doesnt_answer_is_tried_again_without_failing_the_run(capsys):
    """Regression: a dropped edit failed the run and cost the account its new uploads until the next check."""
    posted = {"id": video(1)["id"], "message_id": "55", "posted_at": notify.iso(ON_TIME - timedelta(hours=2)),
              "stats": {"views": 50}, "refreshes": 0}
    state = {"streams": {}, "tiktok": {"beaglemommy": {"seen": [video(1)["id"]], "posted": [posted]}}}
    hook = FakeWebhook()
    listing = lambda handle: [{**video(n), "stats": {"views": 90}} for n in (2, 1)]
    run = lambda: notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, fetch=FakeTikTok(), list_videos=listing)
    hook.fail_edit = notify.urllib.error.URLError("RemoteDisconnected: closed")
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
    real_send, attempts = hook.send, []

    def flaky_send(payload):
        attempts.append(payload)
        if len(attempts) == 2:
            raise TimeoutError("timed out")  # the second video's post times out
        return real_send(payload)
    hook.send = flaky_send
    run = lambda: notify.check_tiktok(TIKTOK_CONFIG, state, hook, ON_TIME, fetch=FakeTikTok(), list_videos=listing,
                                      details=details)
    assert run() == ["BeagleMommy uploaded a new TikTok"]
    assert run() == ["BeagleMommy uploaded a new TikTok"]  # only the one that timed out
    assert [p["components"][0]["components"][0]["url"] for p in hook.sent] == [
        f"https://x/{video(2)['id']}", f"https://x/{video(3)['id']}"]

    listing.numbers += [4, 5]  # a crash halfway through still remembers what was posted
    hook.send = lambda payload: real_send(payload) if len(hook.sent) < 3 else (_ for _ in ()).throw(RuntimeError("boom"))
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
    assert hook.sent[0]["embeds"][0]["description"] == "mine"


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
    assert len(hook.sent) == 2 and hook.sent[1]["embeds"][0]["description"] == "full post"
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
    assert [notify.compact(n) for n in (0, 999, 1000, 1234, 15300, 1_500_000, 2_000_000_000)] == [
        "0", "999", "1K", "1.2K", "15.3K", "1.5M", "2B"]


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
    assert run(t0) == ["BeagleMommy uploaded a new TikTok"]
    assert hook.sent[0]["embeds"][0]["footer"] == {"text": "❤️ 0 · 💬 0"}
    [post] = state["tiktok"]["beaglemommy"]["posted"]
    assert (post["message_id"], post["refreshes"]) == ("101", 0)

    stats.update(likes=12, comments=3)
    run(t0 + timedelta(minutes=30))
    assert hook.edits == []  # too early
    run(t0 + timedelta(hours=1))
    [(message_id, payload)] = hook.edits
    assert message_id == "101" and payload["embeds"][0]["footer"] == {"text": "❤️ 12 · 💬 3"}
    assert payload["embeds"][0]["image"]["url"] == "https://cdn/fresh1.jpg"  # a fresh cover link
    run(t0 + timedelta(hours=3))  # nothing changed: no edit, but the 3-hour update is done
    assert len(hook.edits) == 1 and state["tiktok"]["beaglemommy"]["posted"][0]["refreshes"] == 2
    stats.update(likes=1500)
    run(t0 + timedelta(hours=6))
    assert hook.edits[-1][1]["embeds"][0]["footer"] == {"text": "❤️ 1.5K · 💬 3"}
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


# --- the whole run against fake Twitch and Discord servers --------------------------------------

@pytest.fixture
def apis():
    calls = []
    live = {"1": stream()}
    tiktok = SimpleNamespace(count=104, videos=None, embed=None)
    discord = SimpleNamespace(failing_edits=0)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, payload, content_type="application/json"):
            if payload is None:
                raw = b""
            else:
                raw = (payload if isinstance(payload, str) else json.dumps(payload)).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def body(self):
            return self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()

        def do_POST(self):
            body = self.body()
            calls.append(("POST", self.path, body))
            if self.path == "/oauth2/token":
                form = parse_qs(body)
                if form.get("client_secret") != ["secret"]:
                    return self.reply(403, {"status": 403, "message": "invalid client secret"})
                assert form["grant_type"] == ["client_credentials"]
                return self.reply(200, {"access_token": "tok", "expires_in": 3600, "token_type": "bearer"})
            if self.path == "/oauth2/revoke":
                return self.reply(200, None)
            if self.path == "/api/webhooks/2/tiktoktoken?wait=true&with_components=true":
                return self.reply(200, {"id": "777"})
            assert self.path == "/api/webhooks/1/hooktoken?wait=true&with_components=true"
            if sum(1 for call in calls if call[1].startswith("/api/webhooks/1/")) == 1:
                return self.reply(429, {"message": "You are being rate limited.", "retry_after": 0.05})
            return self.reply(200, {"id": "999"})

        def do_PATCH(self):
            calls.append(("PATCH", self.path, self.body()))
            if discord.failing_edits:
                discord.failing_edits -= 1
                return self.reply(502, {"message": "Bad Gateway"})
            return self.reply(200, {"id": "999"})

        def do_HEAD(self):
            calls.append(("HEAD", self.path, ""))
            if self.path == "/frames/v2-320x180.jpg":  # Twitch only has the small size of this frame
                return self.reply(200, None, "image/jpeg")
            return self.reply(404, None)

        def do_GET(self):
            calls.append(("GET", self.path, ""))
            if self.path == "/embed/@beaglemommy":
                if tiktok.embed is None:
                    return self.reply(404, None)
                items = [embed_item(i, desc=f"caption of {i}", author="beaglemommy", views=9) for i in tiktok.embed]
                return self.reply(200, embed_page("beaglemommy", items), "text/html")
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
    assert notify.main() == 0
    [post] = webhook_posts(apis, 2)
    assert post["embeds"][0] == {"title": "BeagleMommy uploaded a new TikTok!", "color": 0xDB4263,
                                 "description": f"caption of {second}",
                                 "image": {"url": f"https://p16-sign.tiktokcdn.com/{second}.image?x-expires=1"},
                                 "footer": {"text": "▶️ 9 views"},
                                 "timestamp": notify.iso(datetime.fromtimestamp(int(second) >> 32, timezone.utc))}
    assert post["components"][0]["components"][0]["url"] == f"https://www.tiktok.com/@beaglemommy/video/{second}"
    assert post["username"] == "Lil Nao" and post["allowed_mentions"] == {"parse": []}
    [followed] = json.loads((repo / "state.json").read_text(encoding="utf-8"))["tiktok"]["beaglemommy"]["posted"]
    assert (followed["id"], followed["message_id"], followed["stats"]) == (second, "777", {"views": 9})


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
    assert post["embeds"][0]["description"] == "New clip"
    assert post["components"][0]["components"][0]["url"].endswith("/video/7600000000000000002")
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


def test_send_test_posts_samples_without_pinging_or_saving(repo, apis):
    (repo / "config.toml").write_text(
        '[twitch]\nstreamers = []\nping = "everyone"\nname = "Lil Kifu"\n'
        '[tiktok]\naccounts = ["BeagleMommy"]\nping = "everyone"\nname = "Lil Nao"\n', encoding="utf-8")
    newest = recent_id(5, 2)
    apis.tiktok.embed = [recent_id(60, 1), newest]
    assert notify.send_test("CarolinaWWM", "@beaglemommy", wait=0) == 0

    live = webhook_posts(apis, 1)[-1]
    assert live["content"] == "**CarolinaWWM** is live on Twitch!" and live["allowed_mentions"] == {"parse": []}
    embed = live["embeds"][0]
    assert (embed["title"], embed["description"]) == ("Chill ranked", "Playing **VALORANT**")
    # the processing placeholder is skipped, and the frame comes in the size Twitch has
    assert embed["image"] == {"url": f"{apis.base}/frames/v2-320x180.jpg"}
    assert [call[1] for call in apis.calls if call[0] == "HEAD"] == ["/frames/v2-1280x720.jpg", "/frames/v2-320x180.jpg"]
    [(path, ended)] = [(call[1], json.loads(call[2])) for call in apis.calls if call[0] == "PATCH"]
    assert path == "/api/webhooks/1/hooktoken/messages/999?with_components=true"
    assert ended["content"] == "**CarolinaWWM** was live. The stream has ended." and ended["components"] == []

    [post] = webhook_posts(apis, 2)
    assert post["embeds"][0]["title"] == "BeagleMommy uploaded a new TikTok!"  # spelled as in config.toml
    assert post["embeds"][0]["description"] == f"caption of {newest}"  # the newest upload
    assert post["embeds"][0]["footer"] == {"text": "▶️ 9 views"}
    assert "content" not in post and post["allowed_mentions"] == {"parse": []}
    assert not (repo / "state.json").exists()  # the real checks never hear of it
    assert ("POST", "/oauth2/revoke") in [call[:2] for call in apis.calls]


def test_send_test_keeps_trying_to_end_the_sample(repo, apis, monkeypatch):
    monkeypatch.setattr(notify.time, "sleep", lambda seconds: None)
    apis.discord.failing_edits = 2
    assert notify.send_test("carolinawwm", "", wait=60) == 0
    assert [call[0] for call in apis.calls].count("PATCH") == 3
    assert webhook_posts(apis, 2) == []


def test_send_test_reports_what_it_couldnt_do(repo, apis, capsys):
    assert notify.send_test("nobody_here", "beaglemommy", wait=0) == 1  # the embed answers 404 here
    out = capsys.readouterr().out
    assert "::error::There's no Twitch user called 'nobody_here'" in out
    assert "::error::TikTok test: HTTP 404" in out
    assert webhook_posts(apis, 1) == [] and webhook_posts(apis, 2) == []


def test_markdown_links_in_captions_are_not_clickable():
    embed = notify.tiktok_video_embed("X", {"caption": "free nitro [click](https://evil.example) *now*"})
    assert embed["description"] == r"free nitro \[click\](https://evil.example) \*now\*"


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
