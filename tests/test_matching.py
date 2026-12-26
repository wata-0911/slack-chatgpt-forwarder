#!/usr/bin/env python3
"""Synthetic tests for matching, extraction, destination resolution, and
send-result state. All data is fictional.

Run with pytest, or directly:  python tests/test_matching.py
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import watch_slack as w  # noqa: E402

ROUTES = [
    {"name": "dev-chat-a", "url": "https://chatgpt.com/c/00000000-0000-4000-8000-0000000000a1",
     "lane": "A", "aliases": ["dev-chat-a-old"]},
    {"name": "dev-chat-b", "url": "https://chatgpt.com/c/00000000-0000-4000-8000-0000000000b1",
     "lane": "B", "aliases": []},
    {"name": "dev-chat-c", "url": "https://chatgpt.com/c/00000000-0000-4000-8000-0000000000c1",
     "lane": "C", "aliases": []},
    {"name": "strict-chat-d", "url": "https://chatgpt.com/c/00000000-0000-4000-8000-0000000000d1",
     "lane": "D", "aliases": []},
]

OPTS = w.matching_options({
    "routes": ROUTES,
    "key_prefixes": ["ACME-YI-", "ACME-"],
    "int_match_lanes": ["B", "C"],
    "exact_only_lanes": ["D", "E", "F"],
})

SHA = "a" * 64


def launch(key, dest="dev-chat-b", lane="B", consumed=False):
    return {"key": key, "dest_raw": dest, "lane": lane, "turn_id": "",
            "raw": f"起動キー: {key}\n宛先: {dest}\nレーン: {lane}",
            "consumed": consumed}


def report(zip_name, result="done", url_label="Drive個別URL"):
    return (
        f"最終結果: {result}\n"
        "PR名: example-pr\n"
        f"ZIP名: {zip_name}\n"
        f"{url_label}: https://example.com/artifact/1\n"
        f"SHA256: {SHA}\n"
    )


# --- exact / core / INT matching -------------------------------------------

def test_exact_match():
    key = "ACME-B-TASK-ONE-20260101"
    l = launch(key)
    assert w.match_launch(report(f"WORK-{key}.zip"), [l], OPTS) is l


def test_exact_match_requires_zip_prefix():
    # For exact-only lanes there is no core-containment fallback, so a ZIP
    # named exactly like the key (no WORK- prefix) does not match.
    key = "ACME-D-D01-DESIGN-20260101"
    l = launch(key, dest="strict-chat-d", lane="D")
    assert w.match_launch(report(f"{key}.zip"), [l], OPTS) is None


def test_core_containment():
    # Key prefix differs from the ZIP prefix, core is verbatim, no INT.
    key = "ACME-YI-B-C1-ASTRA-DESIGN-AUDIT-20260101"
    l = launch(key)
    rep = report("WORK-ACME-PLANNER-B-C1-ASTRA-DESIGN-AUDIT-20260101.zip")
    assert w.match_launch(rep, [l], OPTS) is l


def test_core_containment_multiple_candidates_hold():
    key = "ACME-YI-B-C1-ASTRA-DESIGN-AUDIT-20260101"
    rep = report("WORK-ACME-PLANNER-B-C1-ASTRA-DESIGN-AUDIT-20260101.zip")
    assert w.match_launch(rep, [launch(key), launch(key)], OPTS) == w.AMBIGUOUS


def test_int_match():
    l = launch("ACME-YI-BINT121-SOME-TASK-20260101")
    rep = report("WORK-ACME-B-INT121-SOME-TASK.zip", result="B121 done")
    assert w.match_launch(rep, [l], OPTS) is l


def test_zip_int_priority_over_result_sentence():
    # Result sentence starts with another work's number (B161-02);
    # the formal ZIP filename's INT163 must win.
    l163 = launch("ACME-YI-BINT163-TASK-20260101")
    l161 = launch("ACME-YI-BINT161-OTHER-20260101")
    rep = report("WORK-ACME-B-INT163-TASK.zip", result="B161-02 follow-up done")
    assert w.match_launch(rep, [l161, l163], OPTS) is l163


def test_relaunch_suffix_is_distinct_token():
    original = launch("ACME-YI-BINT188-TASK-20260101")
    relaunch = launch("ACME-YI-BINT188-R1-TASK-20260101")
    rep = report("WORK-ACME-B-INT188-R1-TASK.zip", result="B188-R1 done")
    assert w.match_launch(rep, [original, relaunch], OPTS) is relaunch


def test_duplicate_int_holds_ambiguous():
    a = launch("ACME-YI-BINT153-FIRST-20260101")
    b = launch("ACME-YI-BINT153-SECOND-20260101")
    rep = report("WORK-ACME-B-INT153-TASK.zip", result="B153 done")
    assert w.match_launch(rep, [a, b], OPTS) == w.AMBIGUOUS


def test_consumed_match_holds():
    key = "ACME-B-TASK-ONE-20260101"
    l = launch(key, consumed=True)
    assert w.match_launch(report(f"WORK-{key}.zip"), [l], OPTS) == w.CONSUMED


def test_exact_only_lane_no_int_fallback():
    # Lane D: INT-shaped report must not match by INT number.
    l = launch("ACME-DINT101-TASK-20260101", dest="strict-chat-d", lane="D")
    rep = report("WORK-ACME-D-INT101-TASK.zip", result="D101 done")
    assert w.match_launch(rep, [l], OPTS) is None


def test_exact_only_lane_exact_match_still_works():
    key = "ACME-D-D01-DESIGN-20260101"
    l = launch(key, dest="strict-chat-d", lane="D")
    assert w.match_launch(report(f"WORK-{key}.zip"), [l], OPTS) is l


def test_work_name_not_misread_as_lane():
    # "C1-01" at the start of the result is a work name, not lane C;
    # the exact match must not hold for lane mismatch.
    key = "ACME-YI-B-C1-01-AUDIT-20260101"
    l = launch(key)
    rep = report(f"WORK-{key}.zip", result="C1-01 audit done")
    assert w.match_launch(rep, [l], OPTS) is l


def test_lane_mismatch_holds():
    # Launch record says lane B but names the lane-A destination.
    l = launch("ACME-YI-BINT140-TASK-20260101", dest="dev-chat-a", lane="B")
    rep = report("WORK-ACME-B-INT140-TASK.zip", result="B140 done")
    assert w.match_launch(rep, [l], OPTS) == w.LANE_MISMATCH


def test_no_launch_record_no_match():
    rep = report("WORK-ACME-B-INT121-TASK.zip", result="B121 done")
    assert w.match_launch(rep, [], OPTS) is None


# --- destination resolution -------------------------------------------------

def test_resolve_dest_by_name_alias_url_and_id():
    url_b = ROUTES[1]["url"]
    assert w.resolve_dest("dev-chat-b", ROUTES) == url_b
    assert w.resolve_dest("dev-chat-a-old", ROUTES) == ROUTES[0]["url"]
    assert w.resolve_dest(url_b, ROUTES) == url_b
    assert w.resolve_dest("00000000-0000-4000-8000-0000000000b1", ROUTES) == url_b


def test_resolve_dest_fragment_and_unregistered_hold():
    assert w.resolve_dest("00000000", ROUTES) == ""          # ID fragment
    assert w.resolve_dest("dev-chat", ROUTES) == ""          # name fragment
    assert w.resolve_dest("some-other-chat", ROUTES) == ""   # unregistered
    assert w.resolve_dest("", ROUTES) == ""


# --- five-field extraction ---------------------------------------------------

def test_extract_five_items():
    five = w.extract_five_items(report("WORK-ACME-B-TASK.zip"), OPTS)
    assert five is not None
    assert "WORK-ACME-B-TASK.zip" in five
    assert SHA in five


def test_extract_five_items_bare_url_label():
    # "個別URL" without the Drive prefix is accepted.
    five = w.extract_five_items(
        report("WORK-ACME-B-TASK.zip", url_label="個別URL"), OPTS)
    assert five is not None
    assert "https://example.com/artifact/1" in five


def test_extract_five_items_missing_field_holds():
    text = report("WORK-ACME-B-TASK.zip").replace(f"SHA256: {SHA}\n", "")
    assert w.extract_five_items(text, OPTS) is None


def test_extract_five_items_malformed_filename_holds():
    # Duplicate filename field, trailing junk, and extra extension all hold.
    dup = report("WORK-ACME-B-TASK.zip") + "ZIP名: WORK-OTHER.zip\n"
    assert w.extract_five_items(dup, OPTS) is None
    junk = report("WORK-ACME-B-TASK.zip extra")
    assert w.extract_five_items(junk, OPTS) is None
    bak = report("WORK-ACME-B-TASK.zip.bak")
    assert w.extract_five_items(bak, OPTS) is None


# --- launch-record parsing ---------------------------------------------------

def test_parse_launch_record_japanese_and_english():
    ja = w.parse_launch_record(
        "起動キー: ACME-B-1\n宛先: dev-chat-b\nレーン: B\n", OPTS)
    assert ja["key"] == "ACME-B-1" and ja["dest_raw"] == "dev-chat-b"
    assert ja["lane"] == "B"
    en = w.parse_launch_record(
        "Launch key: ACME-B-2\nDestination: dev-chat-b\nLane: B\n", OPTS)
    assert en["key"] == "ACME-B-2" and en["lane"] == "B"
    assert w.parse_launch_record("just a chat message", OPTS) is None


# --- send-result state -------------------------------------------------------

def test_send_unknown_hold_not_resent():
    with tempfile.TemporaryDirectory() as d:
        state_file = Path(d) / ".watch_state.json"
        state = {}
        ok = w.process_send(state, state_file, "100.1", "KEY-1",
                            "https://chatgpt.com/c/x", lambda: False)
        assert ok == "unknown"
        assert w.is_send_unknown_hold(state, "100.1")
        # Same launch key reposted under a different message also holds.
        assert w.is_send_unknown_hold(state, "200.2", "KEY-1")
        assert "100.1" not in state.get("sent_ts", [])


def test_send_success_consumes_launch_once():
    with tempfile.TemporaryDirectory() as d:
        state_file = Path(d) / ".watch_state.json"
        state = {}
        l = launch("KEY-2")
        ok = w.process_send(state, state_file, "100.1", "KEY-2",
                            "https://chatgpt.com/c/x", lambda: True, launch=l)
        assert ok == "sent"
        assert l["consumed"] is True and l["report_ts"] == "100.1"
        assert state["sent_ts"] == ["100.1"]
        assert "send_intent" not in state


def test_crash_mid_send_recovers_as_unknown():
    state = {"send_intent": {"ts": "100.1", "key": "KEY-3",
                             "dest": "https://chatgpt.com/c/x", "at": "t"}}
    assert w.recover_send_intent(state) == "100.1"
    assert w.is_send_unknown_hold(state, "100.1", "KEY-3")


def test_report_with_destination_word_in_pr_name_is_not_launch_record():
    report = (
        "起動キー: ACME-YI-BINT121-ABC-20261226\n"
        "最終結果: PASS\n"
        "PR名: fix 宛先 bug\n"
        "ZIP名: WORK-ACME-YI-BINT121-ABC-20261226.zip\n"
        "個別URL: https://drive.google.com/file/d/x/view\n"
        f"SHA256: {SHA}"
    )
    assert w.parse_launch_record(report, OPTS) is None


def test_launch_record_labels_must_be_line_anchored():
    # "宛先" only mid-line: not a launch record.
    assert w.parse_launch_record(
        "起動キー: KEY-1 メモ 宛先: dev-chat-b", OPTS) is None
    rec = w.parse_launch_record(
        "起動キー: KEY-1\n宛先: dev-chat-b\nレーン: B", OPTS)
    assert rec["key"] == "KEY-1" and rec["dest_raw"] == "dev-chat-b"
    assert rec["lane"] == "B"


def test_quoted_and_marked_launch_records_parse():
    rec = w.parse_launch_record(
        "> 起動キー: KEY-1\n> 宛先: dev-chat-b\n> レーン: B", OPTS)
    assert rec["key"] == "KEY-1" and rec["dest_raw"] == "dev-chat-b"
    rec = w.parse_launch_record(
        "【起動記録】\n起動キー: KEY-1\n宛先: dev-chat-b", OPTS)
    assert rec["dest_raw"] == "dev-chat-b"


def test_retryable_held_excludes_send_unknown_and_sent():
    state = {"held_ts": ["3.0", "1.0", "2.0", "1.0"],
             "send_unknown_ts": ["2.0"], "sent_ts": ["3.0"]}
    assert w.retryable_held_ts(state) == ["1.0"]


def test_fetch_new_messages_pages_with_cursor():
    class FakeClient:
        def __init__(self):
            self.cursors = []

        def conversations_history(self, **kwargs):
            self.cursors.append(kwargs.get("cursor", ""))
            if not kwargs.get("cursor"):
                return {"messages": [{"ts": "3.0"}, {"ts": "2.0"}],
                        "has_more": True,
                        "response_metadata": {"next_cursor": "c1"}}
            return {"messages": [{"ts": "1.0"}], "has_more": False,
                    "response_metadata": {"next_cursor": ""}}

    client = FakeClient()
    messages, truncated = w.fetch_new_messages(client, "C1", "0")
    assert [m["ts"] for m in messages] == ["1.0", "2.0", "3.0"]
    assert truncated is False
    assert client.cursors == ["", "c1"]



# --- pre-input abort (exit code 4) -------------------------------------------

def test_classify_send_result():
    assert w.classify_send_result(0) == "sent"
    assert w.classify_send_result(4) == "not_sent"
    assert w.classify_send_result(1) == "unknown"
    assert w.classify_send_result(3) == "unknown"
    assert w.classify_send_result(None) == "unknown"  # timeout


def test_pre_input_abort_is_ordinary_retryable_hold():
    with tempfile.TemporaryDirectory() as d:
        state_file = Path(d) / ".watch_state.json"
        state = {}
        result = w.process_send(state, state_file, "100.1", "KEY-4",
                                "https://chatgpt.com/c/x", lambda: "not_sent")
        assert result == "not_sent"
        assert state["held_ts"] == ["100.1"]
        assert "send_intent" not in state
        assert not w.is_send_unknown_hold(state, "100.1", "KEY-4")
        assert "100.1" not in state.get("sent_ts", [])
        # --retry-held may reprocess it.
        assert w.retryable_held_ts(state) == ["100.1"]


# --- quoted / bulleted / escaped posts ----------------------------------------

def test_escaped_quoted_launch_record_parses():
    # Slack API text escapes ">" as "&gt;".
    rec = w.parse_launch_record(
        "&gt; 起動キー: KEY-1\n&gt; 宛先: dev-chat-b\n&gt; レーン: B", OPTS)
    assert rec["key"] == "KEY-1" and rec["dest_raw"] == "dev-chat-b"
    assert rec["lane"] == "B"
    # Repeated quote markers work too.
    rec = w.parse_launch_record(
        "&gt; &gt; 起動キー: KEY-1\n&gt;&gt; 宛先: dev-chat-b", OPTS)
    assert rec["key"] == "KEY-1" and rec["dest_raw"] == "dev-chat-b"


def test_bulleted_launch_record_parses():
    for bullet in ("- ", "• ", "* "):
        rec = w.parse_launch_record(
            f"{bullet}起動キー: KEY-1\n{bullet}宛先: dev-chat-b\n"
            f"{bullet}レーン: B", OPTS)
        assert rec["key"] == "KEY-1" and rec["dest_raw"] == "dev-chat-b"
        assert rec["lane"] == "B"


def test_escaped_quoted_report_is_not_launch_record():
    rep = (
        "&gt; 起動キー: ACME-YI-BINT121-ABC-20261226\n"
        "&gt; 最終結果: PASS\n"
        "&gt; PR名: fix 宛先 bug\n"
        "&gt; ZIP名: WORK-ACME-YI-BINT121-ABC-20261226.zip\n"
        "&gt; 個別URL: https://drive.google.com/file/d/x/view\n"
        f"&gt; SHA256: {SHA}"
    )
    assert w.parse_launch_record(rep, OPTS) is None


def test_quoted_five_items_extract():
    quoted = "\n".join(
        "&gt; " + line
        for line in report("WORK-ACME-B-TASK.zip").strip().split("\n"))
    five = w.extract_five_items(quoted, OPTS)
    assert five is not None
    assert "WORK-ACME-B-TASK.zip" in five and SHA in five
    # Strictness is unchanged: trailing junk on a quoted filename line holds.
    junk = quoted.replace("WORK-ACME-B-TASK.zip", "WORK-ACME-B-TASK.zip extra")
    assert w.extract_five_items(junk, OPTS) is None

if __name__ == "__main__":
    tests = [(name, fn) for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}: {e!r}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    raise SystemExit(1 if failed else 0)

