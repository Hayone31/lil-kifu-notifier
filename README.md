# Lil Kifu & Lil Nao

Discord notifications for your community's streamers, with no server to run. GitHub Actions does the
checking and posts through Discord webhooks:

- **Lil Kifu** posts when a Twitch streamer goes live and edits the same message when the stream ends.
- **Lil Nao** posts when a TikTok account uploads something new.

| Lil Kifu, while live | Lil Kifu, after the stream | Lil Nao |
|---|---|---|
| **CarolinaWWM** is live on Twitch!<br>stream title, game, profile picture, live preview, `Watch Stream` button | **CarolinaWWM** was live. The stream has ended.<br>"Stream ended" with the time it ended | **BeagleMommy uploaded a new TikTok!**<br>a card with the creator's TikTok name, the caption, a large cover (black bars trimmed off where that shows it larger), the view count and how long ago it was uploaded, `View on TikTok` button linking to the video |

## Admin commands in Discord

Server admins (members with **Manage Server**) can manage both lists without leaving Discord. Only
the admin who runs a command sees the answer.

| Command | What it does |
|---|---|
| `/twitch add <streamer>` | Lil Kifu announces this Twitch streamer. The name is checked on Twitch first. |
| `/twitch remove <streamer>` | Stop announcing them. The current list is offered as suggestions. |
| `/twitch list` | The Twitch list, showing who is live right now. |
| `/tiktok add <account>` | Lil Nao announces this TikTok account. The name is checked on TikTok first. |
| `/tiktok remove <account>` | Stop announcing it. |
| `/tiktok list` | The TikTok list. |

The commands are answered by a small Cloudflare Worker in [`panel/`](panel). It commits each
change to `config.toml`, and that commit starts a check right away. Nothing runs on anyone's PC.

The same Worker also starts the notification check every 5 minutes, because GitHub's own scheduler
often starts 5-minute workflows late or not at all. GitHub's schedule stays on as a backup, every
30 minutes.

The Worker's secrets are kept in Cloudflare, never in this repository: `DISCORD_PUBLIC_KEY`,
`ALLOWED_GUILD_IDS`, `GITHUB_TOKEN` (a fine-grained token for this repository only, with *Contents*
and *Actions* set to read and write), `TWITCH_CLIENT_ID` and `TWITCH_CLIENT_SECRET`.

Setting it up:
1. In `panel/`, run `npx wrangler@4 deploy`.
2. Run `node --env-file=<file with DISCORD_TOKEN> register.mjs <worker URL>`. It registers the
   commands and points Discord at the Worker.
3. Add the server's ID to `ALLOWED_GUILD_IDS`. A server that isn't allowed yet sees its own ID when
   someone uses a command there.

## Add or remove accounts by hand

Edit [`config.toml`](config.toml) on GitHub (pencil icon) and commit. A check runs right away.

- `[twitch] streamers`: the Twitch usernames Lil Kifu watches.
- `[tiktok] accounts`: the TikTok usernames Lil Nao watches. Write each one the way it should
  appear in Discord, e.g. `"BeagleMommy"`. A post's heading shows the creator's TikTok name, with
  the account written this way under it.

Each section also sets who gets pinged (nobody by default), the name and avatar of the messages, and
Twitch's Watch Stream button.

## Setup

1. **Discord webhooks:** in the channel settings, go to **Integrations → Webhooks → New Webhook**.
   Create one named *Lil Kifu* and one named *Lil Nao*, give them their avatars and copy both URLs.
   They can post in the same channel or in different ones. You can move a webhook to another channel
   later without its URL changing.
2. **Twitch app:** at https://dev.twitch.tv/console/apps, click **Register Your Application**. Use
   OAuth redirect `http://localhost`, category *Application Integration* and client type
   *Confidential*. Copy the Client ID and click **New Secret**.
3. **Repository secrets:** go to **Settings → Secrets and variables → Actions → New repository secret**
   and add these four:
   - `DISCORD_WEBHOOK_URL`: the Lil Kifu webhook
   - `DISCORD_TIKTOK_WEBHOOK_URL`: the Lil Nao webhook
   - `TWITCH_CLIENT_ID`
   - `TWITCH_CLIENT_SECRET`
4. **First run:** go to **Actions → Twitch notifications → Run workflow**. After that, it runs every
   5 minutes on its own.

## Test posts

**Actions → Test notifications → Run workflow** posts samples that look exactly like real posts, and
pings nobody. Fill in a Twitch streamer, a TikTok account or both; with neither, nothing is posted.
- For a Twitch streamer, a live notification. It turns into "ended" after a minute.
- For a TikTok account, its latest upload. The card is updated once, the way view counts are. The
  run fails unless the cover was uploaded and is still there after the update. If TikTok lists no
  cover for that video, the run warns that it couldn't check that.

By default the samples go to a private test channel. To set that up, create a webhook in a channel
only you can see and add its URL as the secret `DISCORD_TEST_WEBHOOK_URL`. If that secret is missing,
or its webhook posts in Lil Kifu's or Lil Nao's channel, nothing is posted. Choose *The real channels*
to post through Lil Kifu's and Lil Nao's own webhooks instead. Nothing a test posts is saved, so the
real checks never hear of it.

## How it works

- **Twitch:** each run gets a Twitch app token, asks which streamers are live, updates Discord and
  revokes the token.
  - A stream counts as ended after it has been missing on two checks in a row. A crash and a quick
    reconnect keep the same message.
  - The end time shown comes from the stream's VOD when the streamer keeps VODs.
- **TikTok:** about every 15 minutes Lil Nao reads each account's recent videos from TikTok's
  creator-profile embed, the card websites show when they embed a creator (up to three pinned posts
  and about the ten newest).
  - A post is a card in Discord's newer message layout. It shows the creator's TikTok name, the
    caption (long ones are shortened, and a caption of only hashtags is small and grey), the cover
    as large as Discord shows pictures, the view count and how long ago the video was uploaded,
    with a link to the video. The view count is updated 1, 3, 6 and 24 hours after posting.
    TikTok's embeds don't include likes and comments.
  - The cover is uploaded with the post, because TikTok's links to covers stop working after about
    two days. GitHub's runner downloads it from TikTok's own image servers only, keeps it in memory
    and uploads it to Discord; nothing else stores it. If the download fails or takes too long, the
    card links the cover instead. If Discord refuses the card, the post is a plain embed.
  - A wide clip in a tall video comes with black bars above and below it. Before uploading the
    cover, the runner trims those bars off, so that Discord shows the clip larger, and uploads it as
    a PNG. It trims only a pair of bars of the same black at the top and the bottom, and only when
    the picture then shows clearly larger; anything else keeps the cover as it is, and so does
    trimming that takes over 10 seconds or starts after the check's time budget. The trimming uses
    Pillow, which the runner installs in each run that needs it: only the version that
    [`requirements-covers.txt`](requirements-covers.txt) names, as a ready-made package that
    matches one of its hashes. If installing it fails, covers keep their bars. To update Pillow,
    change the version there and replace the hashes with those of the new version's files.
  - Only the account's own public videos count, and a video more than two days old is never
    announced as new (pinned posts are usually old ones). It posts at most 3 videos per check.
  - The embed's data isn't a documented API. If it can't be read, Lil Nao counts videos instead (see
    below). After three hours of only that, one check fails on purpose, so GitHub emails the
    repository owner.
- **TikTok, connected accounts (optional, not set up):** this needs a TikTok for Developers app,
  `WITH_TIKTOK_CONNECT=1` when running `register.mjs`, and `api = "<worker URL>"` under `[tiktok]`.
  After an admin runs `/tiktok connect <account>`, the account's owner opens the link once, logs in
  to TikTok and allows access. That uses TikTok's official API.
  - The panel Worker keeps the tokens in Cloudflare and refreshes them. The approval lasts a year.
  - It checks that the person logging in really is that account. Each link works once, for 24 hours.
  - Lil Nao then posts each new video with its caption, cover and a direct link, about every 15
    minutes.
  - The Worker needs `TIKTOK_CLIENT_KEY` and `TIKTOK_CLIENT_SECRET` from a TikTok for Developers app.
    The app uses Login Kit with the scopes `user.info.basic`, `user.info.profile` and `video.list`,
    and the redirect URI `<worker>/tiktok/callback`. Its terms and privacy pages are served at
    `<worker>/terms` and `<worker>/privacy`.
- **TikTok, counting videos:** when an account's embed can't be read (or a connected account's API
  isn't answering), Lil Nao reads the video count on the account's public profile and posts when it
  goes up.
  - Such a message has no caption or cover. Its button opens the profile, where the newest video
    comes right after any pinned ones.
  - If a video is deleted and a new one is posted between two checks, the count stays the same and
    that post is missed.
  - TikTok can change its pages at any time. Until the code is adjusted, TikTok checks log warnings.
    Twitch keeps working either way.
- `state.json` remembers open live messages and which TikTok videos were already seen. The workflow commits
  it when something changes, so the commit history doubles as a log. Don't edit it by hand. Only the
  step that commits it gets a token that can write to the repository: the checkout keeps none, so the
  check itself, which downloads TikTok's pictures, runs without one.
- **Errors:**
  - When Twitch, TikTok or Discord is down, the run logs a warning and the next run tries again.
  - Wrong or missing secrets fail the run, and GitHub emails you about failed runs.
  - A missing `DISCORD_TIKTOK_WEBHOOK_URL` only skips TikTok.

## Limits

- Checks run every 5 minutes, so a notification can arrive up to about 5 minutes after the stream
  starts. If the panel Worker is down, only GitHub's 30-minute backup schedule is left.
- GitHub pauses scheduled workflows in repositories with no activity for 60 days. The workflow
  commits `state.json` at least every 25 days to prevent that. If it is ever paused, re-enable it in
  the Actions tab.
- The repository is public because GitHub Actions minutes are free and unlimited only in public
  repositories. Secrets stay private. `config.toml` and `state.json` are visible to anyone.

## Local test run

For test posts from a PC, put the secrets in a `.env` file next to `notify.py`, one `NAME=value` per
line. Add `DISCORD_TEST_WEBHOOK_URL` and `TEST_TWITCH`, `TEST_TIKTOK` or both, then run
`python notify.py --test`. It posts the same samples as **Test notifications**, in the private test
channel unless `.env` also has `TEST_CHANNEL=The real channels`, and saves nothing. A local run never
downloads covers; its TikTok cards link them.

`python notify.py` alone is the real check that GitHub runs, and it posts in the real channels. Don't
run it on a PC with Lil Kifu's and Lil Nao's webhooks. The PC's `state.json` doesn't know what GitHub
posted, and GitHub never hears what the PC posts, so posts would come twice. It refuses to run while
`.env` has a `TEST_TWITCH`, `TEST_TIKTOK`, `TEST_CHANNEL`, `SAY_TEXT` or `SAY_AS` line.

Run the tests with `python -m pytest`. They need pytest and never download anything. The tests that
trim covers also need Pillow, and are skipped without it.
