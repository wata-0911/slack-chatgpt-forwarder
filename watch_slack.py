#!/usr/bin/env python3
"""
watch_slack.py — watch a Slack channel and forward completion reports to the
right existing ChatGPT conversation via send_to_chatgpt.py (Playwright).

The workflow this supports: a long-lived ChatGPT "development chat" launches
background work (another agent, a CI job, a script). When the work finishes, a
completion report is posted to a Slack channel. This watcher pairs each report
with the *launch record* that was posted when the work was started, and
forwards the report (by default just the launch key + a Slack permalink) into
the originating ChatGPT conversation — the one that has all the context.
The OpenAI API cannot do this: it would start a different conversation.

Reliability stance: when routing is ambiguous, hold the report instead of
guessing. A held report is visible in the log and can be reprocessed; a report
sent to the wrong chat, or sent twice, is much harder to undo.

Usage:
    pip install -r requirements.txt

    # 1) Create your config from the example
    cp watch_config.example.json watch_config.json   # then edit it

    # 2) Put the Slack token in the environment (never in git)
    export SLACK_BOT_TOKEN="xoxb-..."

    # 3) Dry run: show what would be sent, send nothing
    python watch_slack.py --once --dry-run

    # 4) Run once for real
    python watch_slack.py --once

    # 5) Run as a daemon (poll every 60s by default)
    python watch_slack.py --daemon --poll-seconds 60

See README.md for the full config reference, the launch-record / report
formats, and the matching rules.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "watch_config.json"
DEFAULT_STATE = HERE / ".watch_state.json"
SENDER = HERE / "send_to_chatgpt.py"


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def load_config(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


# ---------------------------------------------------------------------------
# Config-driven matching options
# ---------------------------------------------------------------------------
# Everything that used to be a personal-workflow assumption is an option here
# with a sensible default. See README.md ("Config reference").

DEFAULT_REPORT_LABELS = {
    # Canonical field -> label variants accepted at line start.
    # Japanese defaults are kept because the format was born in a Japanese
    # workflow; override "report_labels" in config for your own labels.
    "result": ["最終結果", "Final result", "Result"],
    "pr": ["PR名", "PR"],
    "filename": ["ZIPファイル名", "ファイル名", "ZIP名", "ZIP filename", "Filename"],
    # "個別URL" (without the Drive prefix) is a real variant seen in the wild.
    "url": ["Drive個別URL", "個別URL", "Artifact URL", "URL"],
    "sha256": ["SHA256"],
}

DEFAULT_LAUNCH_LABELS = {
    "key": ["起動キー", "Launch key"],
    "dest": ["宛先", "Destination"],
    "lane": ["レーン", "Lane"],
    "turn_id": ["実turn ID", "実turn", "Turn ID"],
}


def matching_options(cfg: dict | None) -> dict:
    """Normalize the matching-related config into one options dict."""
    cfg = cfg or {}
    labels = {k: list(v) for k, v in DEFAULT_REPORT_LABELS.items()}
    for k, v in (cfg.get("report_labels") or {}).items():
        labels[k] = list(v)
    launch_labels = {k: list(v) for k, v in DEFAULT_LAUNCH_LABELS.items()}
    for k, v in (cfg.get("launch_labels") or {}).items():
        launch_labels[k] = list(v)
    return {
        "report_labels": labels,
        "launch_labels": launch_labels,
        # Exact match: ZIP name == zip_prefix + launch key + ".zip".
        "zip_prefix": cfg.get("zip_prefix", "WORK-"),
        # Prefixes stripped from the launch key before core-containment
        # matching (e.g. ["ACME-YI-", "ACME-"] lets a key ACME-YI-B-... match
        # a ZIP named WORK-OTHER-B-... when the core is identical).
        "key_prefixes": list(cfg.get("key_prefixes", []) or []),
        "min_core_length": int(cfg.get("min_core_length", 12)),
        # Lanes allowed to match by INT number (e.g. ["B", "C"]).
        # None (default) = every lane except exact_only_lanes.
        "int_match_lanes": cfg.get("int_match_lanes"),
        # Lanes that may only match by exact launch key / ZIP name.
        "exact_only_lanes": list(cfg.get("exact_only_lanes", []) or []),
        # Extra lane-detection rules: [{"lane": "backend", "regex": "..."}]
        # applied to report text and ZIP stems before the generic rules.
        "lane_patterns": list(cfg.get("lane_patterns", []) or []),
        "routes": list(cfg.get("routes", []) or []),
    }


def route_url(route: dict) -> str:
    """A route's destination URL ("url"; legacy "chat_url" also accepted)."""
    return route.get("url") or route.get("chat_url") or ""


def route_names(route: dict) -> list:
    """Formal name plus aliases (old names that still resolve here)."""
    names = [route.get("name", "")]
    names += list(route.get("aliases", []) or [])
    return [n for n in names if n]


# ---------------------------------------------------------------------------
# Slack reading helpers
# ---------------------------------------------------------------------------

def resolve_channel_id(client, channel: str, state: dict) -> str:
    """Turn a channel name (#xxx) into an ID (C...). IDs pass through."""
    if channel.startswith("C"):
        return channel
    name = channel.lstrip("#")
    cached = state.get("channel_ids", {}).get(name)
    if cached:
        return cached
    resp = client.conversations_list(types="public_channel,private_channel", limit=200)
    for ch in resp.get("channels", []):
        if ch.get("name") == name:
            state.setdefault("channel_ids", {})[name] = ch["id"]
            return ch["id"]
    raise SystemExit(f"channel not found: {channel} (is the bot invited?)")


def message_matches(msg: dict, keyword: str, from_user: str, exclude_bots: bool,
                    allow_bot_users: tuple = ()) -> bool:
    if exclude_bots and (msg.get("bot_id") or msg.get("subtype") == "bot_message"):
        # Allowlisted bots (e.g. the bot that posts completion reports)
        # are still processed.
        if msg.get("user") not in allow_bot_users:
            return False
    text = msg.get("text", "")
    if keyword and keyword not in text:
        return False
    if from_user and msg.get("user") != from_user and msg.get("username") != from_user:
        return False
    return True


def route_for(text: str, routes: list, default_url: str) -> str:
    """Signal-based routing (only used when require_launch_record is false).

    First route whose regex/keyword matches wins; otherwise the fixed
    default destination. An empty default means "do not send".
    """
    for r in routes:
        url = route_url(r)
        if not url:
            continue
        if r.get("regex") and re.search(r["regex"], text):
            return url
        if r.get("keyword") and r["keyword"] in text:
            return url
    return default_url


# ---------------------------------------------------------------------------
# Report parsing: the five forwarded fields
# ---------------------------------------------------------------------------
# A completion report carries five fields: result sentence / PR name /
# ZIP filename / artifact URL / SHA256. Separators vary in practice
# (： / : / full-width space / ｜) and so do label variants, so all are
# accepted. If any field is missing the report is held, never forwarded
# partially. Fields are anchored to line start so a label mentioned inside
# the result sentence is not mistaken for the formal field.

_SEP = r"[：:｜　\s]+"
# Line-start anchor for formal labels: optional whitespace, then any mix of
# Slack quote markers ("> ", possibly repeated) and one bullet marker
# ("- " / "• " / "* "). Slack API text escapes ">" as "&gt;", so callers
# html.unescape() the text before matching (see _unescape).
_LINE = r"(?m)^[ \t　]*(?:>[ \t　]*|[-•*][ \t　]+)*"


def _unescape(text: str) -> str:
    """Undo Slack's HTML escaping (&gt; -> >, &amp; -> &, ...) so quoted
    launch records/reports match the same patterns as plain ones."""
    return html.unescape(text or "")


def _label_alt(labels: list) -> str:
    # Longest first so "Drive個別URL" wins over "個別URL", etc.
    return "(?:%s)" % "|".join(re.escape(x) for x in sorted(labels, key=len, reverse=True))


def _filename_occurrence_re(opts: dict) -> re.Pattern:
    label = _label_alt(opts["report_labels"]["filename"])
    return re.compile(rf"{_LINE}{label}(?=[：:｜　 \t\r]|$)(.*)$")


# After the separator, the whole rest of the line must be exactly one
# well-formed ZIP filename (surrounding whitespace aside).
_FILENAME_VALUE_RE = re.compile(r"^[：:｜　 \t]+([A-Za-z0-9\-_]+\.zip)[ \t　\r]*$")


def _formal_zip_name(text: str, opts: dict) -> str:
    """Return the ZIP name only if the formal filename field is unambiguous.

    Holds (empty string) when: the field occurs zero or multiple times
    (empty duplicate fields count), the value is on the next line, the
    field contains multiple ZIP names or trailing extra text, or the name
    has extra extensions (.zip.bak, .zip.zip).
    """
    rests = _filename_occurrence_re(opts).findall(_unescape(text))
    if len(rests) != 1:
        return ""
    m = _FILENAME_VALUE_RE.match(rests[0])
    return m.group(1) if m else ""


def extract_five_items(text: str, opts: dict | None = None) -> str | None:
    """Extract the five forwarded fields. None (= hold) if any is missing."""
    opts = opts or matching_options(None)
    text = _unescape(text)
    labels = opts["report_labels"]
    patterns = [
        ("result", rf"{_LINE}{_label_alt(labels['result'])}{_SEP}([^\n]+)"),
        ("pr", rf"{_LINE}{_label_alt(labels['pr'])}{_SEP}([^\n]+)"),
        ("url", rf"{_LINE}{_label_alt(labels['url'])}{_SEP}<?(https?://[^>\s|]+)"),
        ("sha256", rf"{_LINE}{_label_alt(labels['sha256'])}{_SEP}([0-9a-fA-F]{{64}})"),
    ]
    display = {"result": "最終結果", "pr": "PR名", "filename": "ファイル名",
               "url": "Drive個別URL", "sha256": "SHA256"}
    found = {}
    zip_name = _formal_zip_name(text, opts)
    if not zip_name:
        return None
    found["filename"] = zip_name
    for field, pattern in patterns:
        m = re.search(pattern, text)
        if not m:
            return None
        found[field] = m.group(1).strip()
    order = ["result", "pr", "filename", "url", "sha256"]
    return "\n".join(f"{display[f]}：{found[f]}" for f in order)


# ---------------------------------------------------------------------------
# Launch records and matching
# ---------------------------------------------------------------------------
# When work is launched, a launch record is posted to the same channel:
#
#   起動キー: ACME-B-INT121-...        (the exact key used in the instruction)
#   宛先: dev-chat-a                   (a route name/alias from config,
#                                       or a full chat URL / conversation ID)
#   レーン: B                          (optional lane)
#   実turn ID: 01a...                  (optional)
#
# English labels (Launch key / Destination / Lane / Turn ID) work too, and
# both label sets are configurable.
#
# A completion report is matched to a launch record by, in order:
#   1) exact match: ZIP name == zip_prefix + launch key + ".zip"
#      (ZIP name taken only from the formal filename field)
#   2) core containment: the ZIP name contains the launch key's core
#      (key minus a configured prefix) verbatim, despite a differing prefix
#   3) INT-number match for configured lanes (B-INT121 == BINT121)
# There is deliberately no PR-number or lane-only fallback: several works
# can share one PR, and guessing sends reports to the wrong chat.
# Candidate uniqueness is judged including consumed records; multiple
# candidates, a consumed-only match, and lane/destination contradictions
# all hold the report.

AMBIGUOUS = "AMBIGUOUS"
CONSUMED = "CONSUMED"
LANE_MISMATCH = "LANE_MISMATCH"
MIXED = "MIXED"


def _int_tokens(text: str, opts: dict) -> set:
    """Normalize INT identifiers: B-INT121 / BINT121 -> BINT121.

    A relaunch suffix -R<n> is a distinct token (BINT188-R1 != BINT188),
    so a relaunched work does not collide with the stopped original.
    A leading "<lane><2+ digits>" in the result field (e.g. "B121 ...")
    also counts, but only for INT-match lanes — work names like F02 or
    C1-01 at the start of a result sentence must not become identifiers.
    """
    tokens = set()
    for m in re.finditer(r"(?<![A-Za-z])([A-Z])[-]?INT[-]?(\d+)(?:[-]?(R\d+))?", text or ""):
        tokens.add(f"{m.group(1)}INT{m.group(2)}" + (f"-{m.group(3)}" if m.group(3) else ""))
    int_lanes = opts["int_match_lanes"]
    result_labels = _label_alt(opts["report_labels"]["result"])
    for m in re.finditer(rf"{result_labels}[：:｜　\s]*([A-Z])(\d{{2,}})(?:[-]?(R\d+))?", text or ""):
        if int_lanes is not None and m.group(1) not in int_lanes:
            continue
        tokens.add(f"{m.group(1)}INT{m.group(2)}" + (f"-{m.group(3)}" if m.group(3) else ""))
    return tokens


def _lane_from_patterns(text: str, opts: dict) -> str:
    for rule in opts["lane_patterns"]:
        if rule.get("regex") and re.search(rule["regex"], text or ""):
            return rule.get("lane", "")
    return ""


def detect_lane(text: str, opts: dict) -> str:
    """Estimate a report's lane (matching aid only; never routes by itself).

    Configured lane_patterns win. Otherwise: an INT token's lane letter,
    or a leading "<lane><2+ digits>" in the result field. The 2+-digit
    rule keeps work names like C1-01 from reading as lane C.
    """
    lane = _lane_from_patterns(text, opts)
    if lane:
        return lane
    m = re.search(r"(?<![A-Za-z])([A-Z])[-]?INT\d+", text or "")
    if m:
        return m.group(1)
    result_labels = _label_alt(opts["report_labels"]["result"])
    m = re.search(rf"{result_labels}[：:｜　\s]*([A-Z])\d{{2,}}", text or "")
    if m:
        return m.group(1)
    return ""


def parse_launch_record(text: str, opts: dict | None = None) -> dict | None:
    """Parse a launch-record post. None if this is not one.

    Labels must be line-anchored (leading whitespace, Slack quote "> "
    prefixes, and bullet markers are allowed; "&gt;" escaping is undone
    first): a completion report whose PR name merely contains the word
    for "destination" is not a launch record. A text with a
    line-anchored result label is a report, never a launch record.
    """
    opts = opts or matching_options(None)
    text = _unescape(text)
    labels = opts["launch_labels"]
    anchor = _LINE
    if re.search(rf"{anchor}{_label_alt(opts['report_labels']['result'])}[：:｜　 \t]", text):
        return None
    key_m = re.search(rf"{anchor}{_label_alt(labels['key'])}[：:｜　\s]*([A-Za-z0-9\-_]+)", text)
    dest_m = re.search(rf"{anchor}{_label_alt(labels['dest'])}[：:｜　\s]*([^\n]+)", text)
    if "【起動記録】" not in text and not (key_m and dest_m):
        return None
    if not dest_m:
        return None
    lane_m = re.search(rf"{anchor}{_label_alt(labels['lane'])}[：:｜　\s]*([A-Za-z0-9_\-]+)", text)
    turn_m = re.search(rf"{anchor}{_label_alt(labels['turn_id'])}[：:｜　\s]*([0-9a-fA-F\-]{{8,}})", text)
    return {
        "key": key_m.group(1) if key_m else "",
        "dest_raw": dest_m.group(1).strip(),
        "lane": lane_m.group(1) if lane_m else "",
        "turn_id": turn_m.group(1) if turn_m else "",
        "raw": text,
        "consumed": False,
    }

def _chat_id_of(url: str) -> str:
    """The full conversation ID after /c/ in a registered URL."""
    m = re.search(r"/c/([0-9a-fA-F\-]+)", url or "")
    return m.group(1) if m else ""


def resolve_dest(dest_raw: str, routes: list) -> str:
    """Resolve a launch record's destination notation to a URL.

    Only exact matches count: a registered formal name or alias, the full
    registered URL, or the full conversation ID. Fragments (partial IDs)
    never resolve. Unregistered destinations, and notations matching
    multiple different URLs, return "" (= hold). Aliases resolving to the
    same URL count as one.
    """
    dest_raw = (dest_raw or "").strip()
    if not dest_raw:
        return ""
    matches = []
    for r in routes:
        url = route_url(r)
        if not url:
            continue
        if dest_raw in route_names(r) or dest_raw == url or dest_raw == _chat_id_of(url):
            if url not in matches:
                matches.append(url)
    if len(matches) == 1:
        return matches[0]
    return ""


def _dest_lane(dest_raw: str, routes: list) -> str:
    """Lane of the route a destination notation refers to (from config).

    Exact name/alias/URL/ID first; otherwise the longest registered name
    contained in the notation (annotated destinations). This is only a
    contradiction check — routing itself uses resolve_dest's exact rules.
    """
    dest_raw = (dest_raw or "").strip()
    if not dest_raw:
        return ""
    for r in routes:
        url = route_url(r)
        if dest_raw in route_names(r) or (url and dest_raw in (url, _chat_id_of(url))):
            return r.get("lane", "")
    best = ""
    best_len = 0
    for r in routes:
        for name in route_names(r):
            if name and name in dest_raw and len(name) > best_len:
                best, best_len = r.get("lane", ""), len(name)
    return best


def _route_lane_for_url(url: str, routes: list) -> str:
    for r in routes:
        if route_url(r) == url:
            return r.get("lane", "")
    return ""


def _launch_lane(launch: dict, opts: dict) -> str:
    """Effective lane of a launch record: lane field, else inferred from
    its text, else from the destination route. Prevents a record with no
    lane field from slipping into fallback matching meant for other lanes."""
    return (launch.get("lane") or detect_lane(launch.get("raw", ""), opts)
            or _dest_lane(launch.get("dest_raw", ""), opts["routes"]))


def _zip_stem(text: str, opts: dict) -> str:
    """ZIP name minus extension, from the formal filename field only."""
    name = _formal_zip_name(text, opts)
    return name[: -len(".zip")] if name else ""


def _stem_lane(stem: str, opts: dict) -> str:
    """Estimate a lane from the ZIP stem (mixed-identifier detection)."""
    if not stem:
        return ""
    lane = _lane_from_patterns(stem, opts)
    if lane:
        return lane
    m = re.search(r"(?<![A-Za-z])([A-Z])[-]?INT\d+", stem)
    return m.group(1) if m else ""


def match_launch(report_text: str, launches: list, opts: dict | None = None):
    """Return the one launch record a completion report belongs to.

    Returns a launch dict, or None (no candidate) / AMBIGUOUS (several
    candidates) / CONSUMED (only match already consumed) / LANE_MISMATCH
    (lane vs report/destination contradiction) / MIXED (identifiers from
    different lanes in one report). Everything but a dict means: hold.
    """
    opts = opts or matching_options(None)
    report_text = _unescape(report_text)
    routes = opts["routes"]
    stem = _zip_stem(report_text, opts)
    stem_lane = _stem_lane(stem, opts)
    # INT identifiers come from the formal ZIP filename first. The result
    # sentence may start with a different work's number (e.g. "B161-02"
    # in a B163 report); using it too would create false ambiguity.
    stem_ints = _int_tokens(stem, opts)
    report_ints = stem_ints or _int_tokens(report_text, opts)
    report_lane = detect_lane(report_text, opts)

    def lane_ok(launch: dict) -> bool:
        ll = _launch_lane(launch, opts)
        return not (report_lane and ll and ll != report_lane)

    def dest_ok(launch: dict) -> bool:
        ll = launch.get("lane") or detect_lane(launch.get("raw", ""), opts)
        dl = _dest_lane(launch.get("dest_raw", ""), routes)
        return not (ll and dl and ll != dl)

    def judge(cands: list, check_report_lane: bool = True):
        """Uniqueness includes consumed records (duplicate-send guard).

        For exact/core matches, a lane merely inferred from report text
        (work names are easily misread as other lanes) does not hold the
        report; the launch-lane vs destination-lane check always applies.
        """
        if len(cands) > 1:
            return AMBIGUOUS
        if len(cands) == 1:
            launch = cands[0]
            if launch.get("consumed"):
                return CONSUMED
            if (check_report_lane and not lane_ok(launch)) or not dest_ok(launch):
                return LANE_MISMATCH
            return launch
        return None

    exact_only = set(opts["exact_only_lanes"])
    report_is_exact_only = report_lane in exact_only or stem_lane in exact_only

    def launch_is_exact_only(launch: dict) -> bool:
        return _launch_lane(launch, opts) in exact_only

    if stem:
        exact = judge([
            l for l in launches
            if l.get("key") and stem == f"{opts['zip_prefix']}{l['key']}"
        ], check_report_lane=False)
        if exact is not None:
            return exact
        # Core containment: the key's core (minus a configured prefix)
        # appears verbatim in the ZIP name despite a differing prefix,
        # for reports that carry no INT number.
        def key_core(key: str) -> str:
            for prefix in opts["key_prefixes"]:
                if key.startswith(prefix):
                    return key[len(prefix):]
            return key

        core_match = judge([
            l for l in launches
            if l.get("key") and len(key_core(l["key"])) >= opts["min_core_length"]
            and key_core(l["key"]) in stem
            and not launch_is_exact_only(l)
        ], check_report_lane=False)
        if core_match is not None:
            return core_match
        # No exact/core match: INT matching below is the only fallback.
    # Mixed-lane identifiers inside one report hold before INT matching.
    int_lanes = {t[0] for t in report_ints}
    if len(int_lanes) > 1:
        return MIXED
    if stem_lane and int_lanes and stem_lane not in int_lanes:
        return MIXED
    # INT matching. Exact-only lanes never enter it, on either side.
    int_allowed = opts["int_match_lanes"]
    if report_ints and not report_is_exact_only:
        if int_allowed is not None and not (int_lanes & set(int_allowed)):
            return None
        return judge([
            l for l in launches
            if not launch_is_exact_only(l)
            and (int_allowed is None or _launch_lane(l, opts) in int_allowed
                 or not _launch_lane(l, opts))
            and report_ints & _int_tokens(l.get("key", "") + " " + l.get("raw", ""), opts)
        ])
    return None


# ---------------------------------------------------------------------------
# Sending and send-result state
# ---------------------------------------------------------------------------

# Sender exit code 4 = aborted before any text was typed (mis-send guard,
# composer not found, expired login, page/browser launch failure).
# Definitely not sent, so it is an ordinary hold, not result-unknown.
EXIT_NOT_SENT = 4


def classify_send_result(returncode: int | None) -> str:
    """Map a sender exit code to "sent" / "not_sent" / "unknown".

    None means the subprocess timed out: the send may already have
    happened, so the result is unknown. Only exit code 4 (pre-input
    abort) counts as definitely not sent; every other nonzero exit is
    unknown.
    """
    if returncode == 0:
        return "sent"
    if returncode == EXIT_NOT_SENT:
        return "not_sent"
    return "unknown"


def send_via_playwright(chat_url: str, text: str, use_system_profile: bool, dry_run: bool,
                        headless: bool = False, offscreen: bool = False) -> str:
    """Run the sender; return "sent" / "not_sent" / "unknown"."""
    if dry_run:
        log("dry-run: not sending")
        print(text)
        return "sent"
    with tempfile.NamedTemporaryFile(
        "w", suffix=".txt", delete=False, encoding="utf-8"
    ) as f:
        f.write(text)
        tmp = f.name
    try:
        cmd = [
            sys.executable, str(SENDER),
            "--chat-url", chat_url,
            "--message-file", tmp,
            "--exit-after-send",
        ]
        if use_system_profile:
            cmd.append("--use-system-profile")
        if headless:
            cmd.append("--headless")
        if offscreen:
            cmd.append("--offscreen")
        log(f"calling send_to_chatgpt.py: {' '.join(cmd)}")
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        except subprocess.TimeoutExpired:
            # The send itself may already have happened. Treat the result
            # as unknown and hold; never auto-retry (duplicate risk).
            log("send timed out (may already be sent; holding as result-unknown)")
            return classify_send_result(None)
        result = classify_send_result(r.returncode)
        if result == "not_sent":
            log(f"sender aborted before typing (exit code {r.returncode}); "
                "not sent, held for retry")
            print(r.stdout[-2000:])
            print(r.stderr[-2000:])
        elif result != "sent":
            log(f"send failed (exit code {r.returncode})")
            print(r.stdout[-2000:])
            print(r.stderr[-2000:])
        return result
    finally:
        os.unlink(tmp)


class StateSaveError(RuntimeError):
    """State file could not be saved; stop rather than risk duplicates."""


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _save_state(state_file: Path, state: dict) -> None:
    try:
        tmp = state_file.with_suffix(state_file.suffix + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(state_file)
    except Exception as e:  # noqa: BLE001
        raise StateSaveError(f"failed to save state file: {e}") from e


def record_send_unknown(state: dict, ts: str, key: str, dest: str, reason: str) -> None:
    """Persist a send-result-unknown report as a hold needing human review.

    It is not treated as sent, arrived, or consumed, and existing
    sent/launch/held history is never erased.
    """
    if not ts:
        return
    unknown_ts = state.setdefault("send_unknown_ts", [])
    if ts not in unknown_ts:
        unknown_ts.append(ts)
    state.setdefault("send_unknown", {})[ts] = {
        "key": key,
        "dest": dest,
        "reason": reason,
        "at": _now_iso(),
        "needs_user_confirmation": True,
    }
    if key:
        # Hold by launch key as well as message ID, so the same report
        # reposted under a different Slack message is not forwarded.
        unknown_keys = state.setdefault("send_unknown_keys", [])
        if key not in unknown_keys:
            unknown_keys.append(key)
    held = state.setdefault("held_ts", [])
    if ts not in held:
        held.append(ts)


def send_unknown_keys(state: dict) -> set:
    keys = set(state.get("send_unknown_keys", []))
    for rec in state.get("send_unknown", {}).values():
        if isinstance(rec, dict) and rec.get("key"):
            keys.add(rec["key"])
    return keys


def is_send_unknown_hold(state: dict, ts: str, key: str = "") -> bool:
    if ts in state.get("send_unknown_ts", []):
        return True
    return bool(key) and key in send_unknown_keys(state)


MAX_HISTORY_PAGES = 20


def fetch_new_messages(client, channel_id: str, oldest: str) -> tuple[list, bool]:
    """All messages newer than `oldest`, oldest first, via cursor paging.

    Returns (messages, truncated). truncated is True when the page cap
    was hit with more pages remaining; the caller must then not advance
    the read position past the gap.
    """
    messages: list = []
    cursor = ""
    for _ in range(MAX_HISTORY_PAGES):
        kwargs = dict(channel=channel_id, oldest=oldest, limit=200,
                      inclusive=False)
        if cursor:
            kwargs["cursor"] = cursor
        resp = client.conversations_history(**kwargs)
        messages.extend(resp.get("messages", []))
        cursor = (resp.get("response_metadata") or {}).get("next_cursor", "")
        if not resp.get("has_more") or not cursor:
            messages.sort(key=lambda m: float(m.get("ts", "0")))
            return messages, False
    messages.sort(key=lambda m: float(m.get("ts", "0")))
    return messages, True


def retryable_held_ts(state: dict) -> list:
    """Held ts that --retry-held may reprocess, oldest first.

    Send-result-unknown holds are NEVER auto-retried (they need explicit
    human confirmation), and already-sent reports are never resent.
    """
    unknown = set(state.get("send_unknown_ts", []))
    sent = set(state.get("sent_ts", []))
    held = {ts for ts in state.get("held_ts", [])
            if ts not in unknown and ts not in sent}
    return sorted(held, key=float)


def process_send(state: dict, state_file: Path, ts: str, key: str, dest: str, send_fn,
                 launch: dict | None = None) -> str:
    """One send's state transition. Returns "sent" / "not_sent" / "unknown".

    A send_intent is persisted before sending, so a crash mid-send is
    recovered as result-unknown on restart. "sent" is returned only when
    the send succeeded and was recorded. A pre-input abort ("not_sent",
    sender exit code 4) becomes an ordinary hold that --retry-held can
    reprocess; the send_intent is cleared and no send-unknown record is
    made. On timeout/abnormal exit the result is "unknown": held for
    human confirmation, never auto-retried. If the state cannot be
    saved, StateSaveError is raised and nothing is sent. On success,
    sent history and the launch record's consumed flag are persisted in
    a single save.
    """
    state["send_intent"] = {"ts": ts, "key": key, "dest": dest, "at": _now_iso()}
    _save_state(state_file, state)  # cannot persist -> do not send
    try:
        result = send_fn()
    except Exception:  # noqa: BLE001 - abnormal exit = result unknown
        result = "unknown"
    if result is True:
        result = "sent"
    elif result not in ("sent", "not_sent"):
        result = "unknown"
    state.pop("send_intent", None)
    if result == "not_sent":
        held = state.setdefault("held_ts", [])
        if ts not in held:
            held.append(ts)
        _save_state(state_file, state)
        return "not_sent"
    if result == "sent":
        sent = state.setdefault("sent_ts", [])
        if ts not in sent:
            sent.append(ts)
        if launch is not None:
            launch["consumed"] = True
            launch["report_ts"] = ts
        _save_state(state_file, state)
        return "sent"
    record_send_unknown(
        state, ts, key, dest,
        "send result unknown (timeout / abnormal exit / rejection). "
        "Not auto-retried; human confirmation required",
    )
    _save_state(state_file, state)
    return "unknown"


def recover_send_intent(state: dict) -> str:
    """Move a leftover send_intent (crash mid-send) to a result-unknown
    hold. Returns the report ts, or "" if there was none."""
    intent = state.pop("send_intent", None)
    if not intent:
        return ""
    record_send_unknown(
        state, intent.get("ts", ""), intent.get("key", ""), intent.get("dest", ""),
        "process died during send; result unknown. "
        "Not auto-retried; human confirmation required",
    )
    return intent.get("ts", "")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Watch a Slack channel and forward reports to ChatGPT chats")
    p.add_argument("--config", default=str(DEFAULT_CONFIG),
                   help="config file (default: watch_config.json)")
    p.add_argument("--channel", default="", help="channel to watch (ID or #name)")
    p.add_argument("--chat-url", default="", help="fixed destination ChatGPT chat URL")
    p.add_argument("--keyword", default=None, help="only forward messages containing this")
    p.add_argument("--from-user", default=None,
                   help="only forward this user's posts (user ID / display name)")
    p.add_argument("--once", action="store_true", help="check once and exit")
    p.add_argument("--retry-held", action="store_true",
                   help="reprocess held reports (never send-result-unknown holds); "
                        "stop the daemon first")
    p.add_argument("--daemon", action="store_true", help="keep polling")
    p.add_argument("--poll-seconds", type=int, default=None, help="daemon poll interval")
    p.add_argument("--dry-run", action="store_true",
                   help="show what would be sent; send nothing, advance nothing")
    p.add_argument("--use-system-profile", action="store_true",
                   help="let send_to_chatgpt.py use your regular Chrome profile "
                        "(not recommended for the daemon; quit Chrome first)")
    p.add_argument("--state-file", default=str(DEFAULT_STATE),
                   help="read-position/state file (default: .watch_state.json)")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    cfg = load_config(Path(args.config))
    channel = args.channel or cfg.get("channel", "")
    chat_url = args.chat_url or cfg.get("chat_url", "") or os.environ.get("CHATGPT_CHAT_URL", "")
    routes = cfg.get("routes", []) or []
    keyword = args.keyword if args.keyword is not None else cfg.get("keyword", "")
    from_user = args.from_user if args.from_user is not None else cfg.get("from_user", "")
    exclude_bots = cfg.get("exclude_bots", True)
    allow_bot_users = tuple(cfg.get("allow_bot_users", []) or [])
    poll_seconds = args.poll_seconds or cfg.get("poll_seconds", 60)
    require_launch = cfg.get("require_launch_record", True)
    headless = bool(cfg.get("headless", False))
    offscreen = bool(cfg.get("offscreen", False))
    # "link": forward only launch key + Slack permalink (keeps the
    # destination chat small; assumes ChatGPT can read the Slack link via
    # its Slack integration). "full": forward the five fields + key.
    forward_format = cfg.get("forward_format", "link")
    opts = matching_options(cfg)

    if not channel:
        print("No channel configured. Set --channel or \"channel\" in watch_config.json.")
        return 2
    if not chat_url and not routes:
        print("No destination configured. Set \"chat_url\" (one fixed chat) or "
              "\"routes\" in watch_config.json.")
        return 2
    token = (os.environ.get("SLACK_BOT_TOKEN") or os.environ.get("SLACK_USER_TOKEN")
             or (cfg.get("slack_token_env") and os.environ.get(cfg["slack_token_env"])))
    if not token:
        print("No Slack token. Set SLACK_BOT_TOKEN (or SLACK_USER_TOKEN) in the environment.")
        return 2
    if not SENDER.exists():
        print(f"send_to_chatgpt.py not found: {SENDER}")
        return 2

    try:
        from slack_sdk import WebClient
        from slack_sdk.errors import SlackApiError
    except ImportError:
        print("slack_sdk is not installed. Run: pip install -r requirements.txt")
        return 2

    state_file = Path(args.state_file)
    state: dict = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
    if not args.dry_run and state.get("send_intent"):
        recovered_ts = recover_send_intent(state)
        try:
            _save_state(state_file, state)
        except StateSaveError as e:
            print(f"{e}. Stopping for safety.")
            return 1
        log(f"ts={recovered_ts}: previous send result unknown; held for human confirmation")
    client = WebClient(token=token)

    try:
        channel_id = resolve_channel_id(client, channel, state)
    except Exception as e:  # noqa: BLE001 - surface the Slack error as-is
        print(f"failed to resolve channel: {e}")
        return 1
    log(f"watching {channel} ({channel_id})")

    def check_once() -> None:
        last_ts = state.get("last_ts", "0")
        try:
            messages, truncated = fetch_new_messages(client, channel_id, last_ts)
        except SlackApiError as e:
            log(f"Slack read failed: {e.response.get('error', e)}")
            return
        if truncated:
            log(f"more than {MAX_HISTORY_PAGES} pages of new messages; "
                "processing what was fetched without advancing the read "
                "position (older messages may still be missing)")
        if not messages:
            log("no new messages")
            return
        if not state.get("initialized") and not args.dry_run and not truncated:
            # First run: do not resend the existing backlog; just advance
            # the read position to the latest message. Dry-run skips this
            # guard so routing can be inspected against past reports.
            state["last_ts"] = max(m.get("ts", "0") for m in messages)
            state["initialized"] = True
            _save_state(state_file, state)
            log(f"first run: skipped {len(messages)} existing messages, "
                "advanced read position to latest")
            return
        process_messages(messages, advance_last_ts=not truncated)

    def process_messages(messages: list, advance_last_ts: bool = True) -> None:
        for msg in messages:
            ts = msg.get("ts", "0")
            if advance_last_ts:
                state["last_ts"] = max(state.get("last_ts", "0"), ts, key=float)
            if not message_matches(msg, keyword, from_user, exclude_bots, allow_bot_users):
                continue
            if ts in state.get("sent_ts", []):
                continue  # never resend the same formal report
            if is_send_unknown_hold(state, ts):
                continue  # result-unknown hold; no auto-resend
            raw = msg.get("text", "")
            launch = parse_launch_record(raw, opts)
            if launch is not None:
                if any(l.get("ts") == ts for l in state.get("launches", [])):
                    continue  # do not register the same launch record twice
                launch["ts"] = ts
                state.setdefault("launches", []).append(launch)
                log(f"ts={ts}: registered launch record "
                    f"(key: {launch['key'] or 'none'} / dest: {launch['dest_raw']})")
                continue
            five = extract_five_items(raw, opts)
            launch_used = None
            ambiguous = False
            hold_reason = ""
            dest = ""
            if require_launch:
                matched = match_launch(raw, state.get("launches", []), opts)
                if matched == AMBIGUOUS:
                    ambiguous = True
                elif matched in (CONSUMED, LANE_MISMATCH, MIXED):
                    hold_reason = matched
                elif matched is not None:
                    launch_used = matched
                    dest = resolve_dest(launch_used["dest_raw"], routes)
                    if dest:
                        # Even for URL/ID destination notation, a lane
                        # contradiction with the registered route holds.
                        ll = _launch_lane(launch_used, opts)
                        dl = _route_lane_for_url(dest, routes)
                        if ll and dl and ll != dl:
                            hold_reason = LANE_MISMATCH
                            dest = ""
            else:
                dest = route_for(raw, routes, chat_url)
            if not dest or five is None:
                # Unknown linkage / incomplete report: hold, never reroute.
                if five is None:
                    reason = "five fields incomplete"
                elif ambiguous:
                    reason = "multiple matching launch records (ambiguous)"
                elif hold_reason == CONSUMED:
                    reason = "matching launch record already consumed"
                elif hold_reason == LANE_MISMATCH:
                    reason = "launch lane contradicts report/destination"
                elif hold_reason == MIXED:
                    reason = "identifiers from different lanes mixed in one report"
                elif require_launch and launch_used is None:
                    reason = "no matching launch record (linkage unknown)"
                else:
                    reason = "destination unknown"
                log(f"ts={ts}: held, not sent ({reason})")
                held = state.setdefault("held_ts", [])
                if ts not in held:
                    held.append(ts)
                continue
            if launch_used is not None and is_send_unknown_hold(
                    state, ts, launch_used.get("key", "")):
                log(f"ts={ts}: launch key {launch_used['key']} is held as "
                    "send-result-unknown; not sending")
                held = state.setdefault("held_ts", [])
                if ts not in held:
                    held.append(ts)
                continue
            key = launch_used["key"] if launch_used else ""
            message = five + (f"\n起動キー：{key}" if key else "")
            if forward_format == "link":
                try:
                    permalink = client.chat_getPermalink(
                        channel=channel_id, message_ts=ts,
                    ).get("permalink", "")
                except Exception:  # noqa: BLE001 - fall back to full text
                    permalink = ""
                if permalink:
                    message = (f"起動キー：{key}\n" if key else "") + \
                        f"完了報告（Slack）：{permalink}"
                else:
                    log(f"ts={ts}: no Slack permalink; sending five fields + key")
            log(f"new report (ts={ts}); sending to {dest}"
                + (f" (launch key: {key})" if key else ""))
            if args.dry_run:
                send_via_playwright(dest, message, args.use_system_profile,
                                    True, headless, offscreen)
                continue
            send_result = process_send(
                state, state_file, ts, key, dest,
                lambda: send_via_playwright(dest, message, args.use_system_profile,
                                            False, headless, offscreen),
                launch=launch_used,
            )
            if send_result == "sent":
                log("sent (arrival is only confirmed when the destination "
                    "shows the expected content; send acceptance is not proof)")
            elif send_result == "not_sent":
                log(f"ts={ts}: not sent (aborted before typing); held for "
                    "--retry-held")
            else:
                log(f"ts={ts}: send result unknown; held, not auto-retried "
                    "(human confirmation required)")
        if not args.dry_run:
            # Dry-run must not advance the read position.
            _save_state(state_file, state)

    def retry_held() -> None:
        """Reprocess ordinary holds (e.g. a launch record arrived late).

        Send-result-unknown holds are never touched. Each hold is cleared
        before reprocessing; if it still does not match (or its launch
        record is already consumed) it is held again, never resent.
        """
        targets = retryable_held_ts(state)
        skipped = len(state.get("held_ts", [])) - len(targets)
        log(f"retry-held: {len(targets)} held report(s) to reprocess"
            + (f" ({skipped} skipped: send-result-unknown or already sent)"
               if skipped else ""))
        for ts in targets:
            try:
                resp = client.conversations_history(
                    channel=channel_id, latest=ts, limit=1, inclusive=True)
            except SlackApiError as e:
                log(f"ts={ts}: Slack read failed: {e.response.get('error', e)}")
                continue
            msgs = resp.get("messages", [])
            if not msgs or msgs[0].get("ts") != ts:
                log(f"ts={ts}: held message not found in Slack; keeping the hold")
                continue
            held = state.setdefault("held_ts", [])
            if ts in held:
                held.remove(ts)
            process_messages([msgs[0]], advance_last_ts=False)

    if args.retry_held:
        try:
            check_once()  # register any late launch records first
            retry_held()
        except StateSaveError as e:
            print(f"{e}. Stopping for safety.")
            return 1
    elif args.daemon:
        log(f"daemon mode ({poll_seconds}s interval)")
        while True:
            try:
                check_once()
            except StateSaveError as e:
                log(f"{e}. Stopping daemon for safety.")
                return 1
            except Exception as e:  # noqa: BLE001 - one failure must not kill the daemon
                log(f"error during check (daemon continues): {e}")
            time.sleep(poll_seconds)
    else:
        try:
            check_once()
        except StateSaveError as e:
            print(f"{e}. Stopping for safety.")
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
