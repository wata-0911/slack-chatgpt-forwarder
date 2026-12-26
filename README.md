# slack-chatgpt-forwarder

English | [日本語](README.ja.md)

Forward completion reports from a Slack channel into the **specific existing
ChatGPT conversation** that launched the work — reliably, or not at all.

## The problem

A long-lived ChatGPT "development chat" accumulates the context for a project:
decisions, constraints, what's been tried. You launch background work from it
(another agent, a CI job, a script). When the work finishes, its completion
report needs to get back **into that same conversation**, because that's where
the context lives.

The OpenAI API can't do this — it starts a different conversation. Copy-pasting
reports by hand works until it doesn't: multiple works run in parallel, chats
hit their length limits and get replaced, reports arrive while you're away.

This tool watches a Slack channel where launch records and completion reports
are posted, pairs each report with the launch record that started the work, and
delivers it into the originating ChatGPT chat by driving your own logged-in
Chrome via Playwright.

## How it works

```
development chat ──launches work──▶ background work
        │                                │
        │ posts launch record            │ posts completion report
        ▼                                ▼
              Slack channel (#work-reports)
                        │
                        ▼
              watch_slack.py (polls, matches, holds if unsure)
                        │
                        ▼
              send_to_chatgpt.py (Playwright, dedicated Chrome profile)
                        │
                        ▼
              the originating ChatGPT conversation
```

**Launch record** (posted when work starts):

```text
起動キー: ACME-B-INT121-SOME-TASK-20260101
宛先: dev-chat-b
レーン: B
```

English labels work too (`Launch key:` / `Destination:` / `Lane:`), and both
label sets are configurable.

**Completion report** (posted when work finishes) — five fields:

```text
起動キー: ACME-B-INT121-SOME-TASK-20260101
最終結果: B121 done, all checks pass
PR名: example-pr
ZIP名: WORK-ACME-B-INT121-SOME-TASK.zip
Drive個別URL: https://example.com/artifact/1
SHA256: <64 hex chars>
```

By default the watcher forwards only the **launch key + a Slack permalink** to
the report (keeping the destination chat's context small; this assumes your
ChatGPT can read the linked Slack message via its Slack integration). If the
permalink can't be fetched, or you set `"forward_format": "full"`, it forwards
the five fields + launch key instead.

## Reliability design

The core stance: **when routing is ambiguous, hold the report instead of
guessing.** A held report is visible in the log and can be reprocessed. A
report sent to the wrong chat, or sent twice, is much harder to undo — and in
a long-lived development chat, a wrong report poisons the context.

Concretely:

- **Routing follows the launch record, never inference from report text.**
  A PR number or lane alone never decides the destination; several works can
  share one PR.
- **Matching is strict, in order:** exact launch-key/ZIP-name match
  (`ZIP = WORK- + launch key + .zip`, taken only from the formal filename
  field), then core-containment (key core verbatim inside the ZIP name despite
  a differing prefix), then INT-number matching for configured lanes
  (`B-INT121` ≡ `BINT121`, with `-R<n>` relaunch suffixes as distinct tokens).
  Lanes configured as exact-only never enter the fallback paths.
- **Uniqueness includes consumed records.** Two candidate launch records →
  `AMBIGUOUS` hold. A match against an already-consumed record → `CONSUMED`
  hold. Lane/destination contradictions and mixed-lane identifiers hold too.
- **Destination resolution is exact-only:** registered name/alias, full URL,
  or full conversation ID. ID fragments and unregistered names hold.
- **No auto-retry on unknown send results.** Before sending, a `send_intent`
  is persisted. If the send times out, crashes, or is rejected, the report is
  held for human confirmation — by message ID *and* launch key, so a repost
  doesn't slip through — and is never resent automatically. A crash mid-send
  is recovered as result-unknown on restart. If state can't be saved, the
  watcher stops rather than risk duplicates.
- **Mis-send guard in the sender.** If the destination conversation fails to
  load, ChatGPT can fall through to the new-chat screen where sending would
  "succeed" into the wrong conversation. The sender verifies the chat ID is
  still in the URL and conversation history is displayed, before typing and
  again immediately before sending; otherwise it aborts without sending.
  Destinations are existing chats with history, so a chat whose history
  never appears (including a brand-new empty chat) is treated as not opened.
- **Send acceptance is not arrival.** The watcher records "sent"; arrival is
  only confirmed when the destination shows the expected content.
- **First run doesn't resend history:** the read position advances to the
  latest message. Dry-run advances nothing.
- **Held reports can be reprocessed** with `--retry-held` (e.g. when a
  launch record arrived after its report). It never touches
  send-result-unknown holds — those need your explicit confirmation — and
  never resends an already-sent or already-consumed report; a report that
  still doesn't match is held again.
- **Pre-input aborts are not result-unknown.** The sender exits with code
  4 when it aborts before typing anything (mis-send guard, composer not
  found, expired login, page/browser launch failure): definitely not
  sent, so the watcher records an ordinary hold that `--retry-held` can
  reprocess. Exit 0 = sent; any other failure (including timeouts and
  failures after typing started) is result-unknown and held for human
  confirmation.
- **Paging:** each poll fetches *all* messages newer than the read position
  via cursor paging (up to 20 pages of 200), so sleep/downtime doesn't
  silently drop reports beyond a fixed window. If the cap is ever hit, the
  read position is not advanced past the gap and a warning is logged.

## Setup

Requirements: Python 3.10+, Chrome, a Slack workspace you can install an app
into. Developed and operated on macOS (launchd daemon); the watcher and sender
themselves are plain Python + Playwright.

```bash
git clone <this-repo>
cd slack-chatgpt-forwarder
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium   # if not using installed Chrome
```

### 1. Slack app

Create an app at <https://api.slack.com/apps>, add bot scopes
`channels:history` and `channels:read` (plus `groups:history` / `groups:read`
for private channels), install it to your workspace, invite the bot to the
report channel, and copy the Bot User OAuth Token (`xoxb-...`).

```bash
export SLACK_BOT_TOKEN="xoxb-..."
```

Never commit the token. The launchd setup stores it in
`~/.config/slack-chatgpt-forwarder/env` (mode 600).

### 2. Config

```bash
cp watch_config.example.json watch_config.json
```

Edit `watch_config.json`: set `channel` and your `routes` (destination name,
ChatGPT chat URL, lane, aliases). This file contains your chat URLs — it is
gitignored; keep it that way.

### 3. Log in to ChatGPT (dedicated profile)

```bash
.venv/bin/python send_to_chatgpt.py --login-only
```

Log in in the browser window that opens (passkey/Touch ID works), then Ctrl+C.
The session is saved in `./chrome-profile/` — a live login session; never
commit or share it. A dedicated profile means sending works while your
everyday Chrome stays open.

### 4. Try it

```bash
.venv/bin/python watch_slack.py --once --dry-run   # show, don't send
.venv/bin/python watch_slack.py --once             # run for real
```

### 5. Run as a daemon (macOS)

```bash
export SLACK_BOT_TOKEN="xoxb-..."
bash setup_launchd.sh
tail -f ~/Library/Logs/slack-chatgpt-forwarder.log
```

The daemon polls every 60s, starts at login, and restarts on failure. The
Slack app does not need to stay open. If the Mac sleeps, polling pauses and
resumes without losing reports — but avoid sleep *during* a send (~1 minute),
as that produces a result-unknown hold needing your confirmation.

With `"offscreen": true` (the example default), the sending window opens
offscreen and is immediately minimized, so it doesn't interrupt your work;
expect a brief flash. Headless mode exists (`"headless": true`) but is
commonly blocked by Cloudflare's bot check — offscreen is the practical
alternative.

### Switching destinations

ChatGPT conversations hit length limits. When you move a lane to a fresh chat:

```bash
python switch_destination.py --from dev-chat-b --to dev-chat-b2 \
    --url https://chatgpt.com/c/<new-conversation-id>
launchctl kickstart -k gui/$(id -u)/com.slack-chatgpt-forwarder
```

The old name is kept as an alias by default, so launch records already posted
under it still deliver. For lanes in `no_alias_lanes`, aliases are dropped and
old-name records hold instead. If a destination advances through an
intermediate chat before you switch, switch sequentially through each
intermediate name. A same-URL switch is refused (copy-paste guard), and a
timestamped config backup is written first. Verify the config actually
changed (`grep '"name"' watch_config.json`) before restarting — a verbal
"done" is not proof, and restarting mid-send creates result-unknown holds.

### Reprocessing held reports

If a report was held because its launch record arrived late (or a
destination was registered afterwards), stop the daemon and run:

```bash
launchctl bootout gui/$(id -u)/com.slack-chatgpt-forwarder
python watch_slack.py --retry-held
bash setup_launchd.sh   # restart the daemon (token exported)
```

`--retry-held` first registers any new launch records, then reprocesses
ordinary holds oldest-first. Send-result-unknown holds are never retried
this way; confirm arrival at the destination yourself first.

## Config reference

| Key | Default | Meaning |
|---|---|---|
| `channel` | — | Channel to watch, `#name` or ID |
| `routes` | `[]` | Destinations: `{name, url, lane, aliases, note?, regex?, keyword?}` |
| `chat_url` | `""` | Fixed destination for signal routing / single-chat setups |
| `require_launch_record` | `true` | Hold reports with no matching launch record. `false` falls back to route regex/keyword signal routing (not recommended) |
| `forward_format` | `"link"` | `"link"` = launch key + Slack permalink (falls back to full text); `"full"` = five fields + key |
| `exclude_bots` | `true` | Ignore bot posts… |
| `allow_bot_users` | `[]` | …except these bot user IDs (e.g. the bot posting reports) |
| `keyword` / `from_user` | `""` | Optional message filters |
| `poll_seconds` | `60` | Daemon poll interval |
| `headless` / `offscreen` | `false` / `false` | Sender window mode (see Setup) |
| `zip_prefix` | `"WORK-"` | Prefix for exact ZIP-name matching |
| `key_prefixes` | `[]` | Prefixes stripped from launch keys for core-containment matching |
| `min_core_length` | `12` | Minimum core length for core-containment |
| `int_match_lanes` | `null` (all) | Lanes allowed INT-number matching |
| `exact_only_lanes` | `[]` | Lanes allowed exact matching only |
| `no_alias_lanes` | `[]` | Lanes whose aliases are dropped on destination switch |
| `lane_patterns` | `[]` | Extra lane detection: `[{lane, regex}]`, checked before generic rules |
| `report_labels` | JA+EN defaults | Label variants per report field (`result`, `pr`, `filename`, `url`, `sha256`) |
| `launch_labels` | JA+EN defaults | Label variants per launch-record field (`key`, `dest`, `lane`, `turn_id`) |
| `slack_token_env` | — | Name of an alternative env var holding the Slack token |

## Tests

```bash
python tests/test_matching.py   # or: pytest tests/
```

Synthetic cases cover exact/INT/core matching, ZIP-INT priority over the
result sentence, `-R<n>` relaunch tokens, ambiguous/consumed/lane-mismatch
holds, fragment/unregistered destination holds, five-field extraction
(including the bare `個別URL` label variant and malformed filename fields),
and send-result-unknown state.

## Limitations and honest caveats

- **ChatGPT UI automation is a grey area.** This drives the ChatGPT web UI in
  your own logged-in browser, on your own machine, for your own conversations.
  It is not an official API, and automated access may conflict with OpenAI's
  terms. Use it at your own risk, at human scale.
- **Headless is blocked** by Cloudflare's bot check in practice; offscreen +
  minimize is the workaround, with a brief window flash.
- **macOS/launchd focus.** The daemon setup is macOS-only; elsewhere, run
  `watch_slack.py --daemon` under your own supervisor.
- **UI selectors break** when ChatGPT changes its frontend. The sender polls
  several selector candidates and saves `debug.png` on failure.
- **Link format assumes** your ChatGPT can read the Slack permalink (Slack
  integration). Otherwise use `"forward_format": "full"`.
- Paging is capped at 20 pages × 200 messages per poll; beyond that the
  read position stops advancing (with a logged warning) rather than
  silently skipping the gap.
- Arrival confirmation is manual by design: "sent" ≠ "arrived and readable".

## 日本語概要

Slackチャンネルに投稿される「起動記録」と「完了報告」を照合し、完了報告を
起動元のChatGPT開発チャットへ自動転送するツールです。OpenAI APIでは既存の
会話に投稿できないため、Playwrightで自分のログイン済みChromeを操作します。

設計の核は「曖昧なら送らずに保留する」ことです。照合候補が複数・消費済み・
レーン矛盾・宛先未登録（ID断片含む）はすべて保留し、送信結果が不明な場合は
自動再試行せず本人確認待ちにします。宛先チャットが開けず新規チャット画面に
落ちた場合の誤送信ガードも入っています。既定では起動キー＋Slackリンクだけを
転送し、リンクが取れなければ5項目＋起動キーにフォールバックします。

セットアップは上記 Setup を参照してください（Slackアプリ作成 → config編集 →
`--login-only` でログイン → dry-run → launchd常駐）。ChatGPTのUI自動操作は
OpenAIの規約上グレーな領域です。自己責任で、人間的な頻度で使ってください。

## License

MIT — see [LICENSE](LICENSE).
