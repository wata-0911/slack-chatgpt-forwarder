#!/usr/bin/env python3
"""
send_to_chatgpt.py — send a message into a specific existing ChatGPT chat.

Uses Playwright with a dedicated Chrome profile (your logged-in session) to
open the target conversation on chatgpt.com, type the message, and send it.
This exists because the OpenAI API cannot post into an existing ChatGPT
conversation — and the whole point is delivering into the chat that already
has the context.

Usage (see README.md):
    pip install -r requirements.txt
    playwright install chromium   # if not using installed Chrome

    # 1) One-time login into the dedicated profile
    python send_to_chatgpt.py --login-only

    # 2) Send to a specific chat
    python send_to_chatgpt.py --chat-url "https://chatgpt.com/c/xxxx..." \
        --message "hello"

    # Message from a file
    python send_to_chatgpt.py --chat-url "https://chatgpt.com/c/xxxx..." \
        --message-file message.txt

    # Check the composer opens, without sending
    python send_to_chatgpt.py --chat-url "https://chatgpt.com/c/xxxx..." \
        --message "test" --dry-run

Exit codes:
  - 0: sent (or --dry-run / --login-only completed).
  - 4: NOT sent — aborted before any text was typed (bad config, browser
    launch failure, page load failure, expired login, mis-send guard, or
    composer not found). Safe to retry; the watcher records an ordinary
    hold that --retry-held can reprocess.
  - 1: failure after typing started, or any other error; whether the
    message was sent is unknown, so the watcher holds it for human
    confirmation and never auto-retries.

Notes:
  - Runs on your own machine, in your own logged-in browser session.
  - If ChatGPT's UI changes, composer/send selectors may need updating;
    --debug-screenshot shows what the page looked like on failure.
  - If the session expires, run --login-only again.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

DEFAULT_CHAT_URL = os.environ.get("CHATGPT_CHAT_URL", "")

# Dedicated profile, separate from your everyday Chrome, so sending works
# while your normal Chrome stays open. Contains a live login session —
# never commit or share it.
DEFAULT_PROFILE_DIR = Path(__file__).resolve().parent / "chrome-profile"

# Aborted before any text was typed: definitely not sent, safe to retry.
EXIT_NOT_SENT = 4


def default_system_profile_dir() -> str:
    """Default location of the regular Chrome profile (--use-system-profile)."""
    if sys.platform == "darwin":
        return str(Path.home() / "Library" / "Application Support" / "Google" / "Chrome")
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "")
        return str(Path(local) / "Google" / "Chrome" / "User Data") if local else ""
    if sys.platform.startswith("linux"):
        return str(Path.home() / ".config" / "google-chrome")
    return ""


# Composer candidates (ChatGPT UI changes; tried in order, polled).
PROMPT_SELECTORS = [
    "#prompt-textarea",
    "div#prompt-textarea[contenteditable='true']",
    "textarea#prompt-textarea",
    "[data-testid='composer-input']",
    "div[contenteditable='true']#prompt-textarea",
    "[contenteditable='true'][role='textbox']",
    "div.ProseMirror[contenteditable='true']",
    "textarea[placeholder*='ChatGPT']",
    "textarea[placeholder*='メッセージ']",
    "div[contenteditable='true'][data-placeholder]",
    "div[contenteditable='true']",
]

SEND_SELECTORS = [
    "[data-testid='send-button']",
    "button[aria-label='Send prompt']",
    "button[aria-label*='送信']",
    "button[data-testid='composer-send-button']",
]


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Send a message to a specific ChatGPT chat")
    p.add_argument("--chat-url", default=DEFAULT_CHAT_URL,
                   help="destination chat URL (e.g. https://chatgpt.com/c/xxxx)")
    p.add_argument("--message", default="", help="message text (or use --message-file)")
    p.add_argument("--message-file", default="", help="file containing the message text")
    p.add_argument("--profile-dir", default=str(DEFAULT_PROFILE_DIR),
                   help="Playwright profile directory (default: ./chrome-profile)")
    p.add_argument("--use-system-profile", action="store_true",
                   help="use your regular Chrome profile (quit Chrome completely first)")
    p.add_argument("--system-profile-dir", default="",
                   help="path to Chrome's User Data folder (default: OS default)")
    p.add_argument("--profile-directory", default="Default",
                   help="Chrome profile name for --use-system-profile (e.g. Default, Profile 1)")
    p.add_argument("--login-only", action="store_true",
                   help="only log in and exit (first-time setup)")
    p.add_argument("--exit-after-send", action="store_true",
                   help="close the browser and exit after sending (for the watcher)")
    p.add_argument("--dry-run", action="store_true",
                   help="verify the composer opens; do not send")
    p.add_argument("--headless", action="store_true",
                   help="run without a visible window (not for login; note that "
                        "headless is commonly blocked by bot checks)")
    p.add_argument("--offscreen", action="store_true",
                   help="open the window offscreen and minimize it (headless alternative)")
    p.add_argument("--launch-timeout-ms", type=int, default=60000,
                   help="browser launch timeout in ms (default: 60000)")
    p.add_argument("--wait-seconds", type=int, default=8,
                   help="seconds to wait after sending (default: 8)")
    p.add_argument("--debug-screenshot", default="debug.png",
                   help="screenshot filename saved on failure")
    return p.parse_args()


def load_message(args: argparse.Namespace) -> str:
    if args.message_file:
        return Path(args.message_file).read_text(encoding="utf-8").strip()
    return args.message.strip()


def find_prompt(page, timeout_ms=60000):
    """Poll composer selector candidates until one is visible.

    Project chats can load slowly, so keep trying until the deadline.
    Placeholder-text search is deliberately not used: ChatGPT keeps a
    hidden textarea around, and grabbing it hangs the fill.
    """
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        for sel in PROMPT_SELECTORS:
            loc = page.locator(sel).first
            try:
                loc.wait_for(state="visible", timeout=500)
                return loc
            except Exception:
                continue
        # JS fallback: ChatGPT/Codex UI changes have made selector+visibility
        # checks miss a composer that is visibly on screen (2026-12-29).
        # Scan contenteditable elements, keep ones with a real on-screen box
        # in the lower half of the viewport, tag the best candidate.
        try:
            found = page.evaluate(
                """() => {
                  const els = [...document.querySelectorAll(
                    "div[contenteditable='true'], textarea")];
                  const vh = window.innerHeight || 900;
                  let best = null;
                  for (const el of els) {
                    const r = el.getBoundingClientRect();
                    if (r.width < 100 || r.height < 10) continue;
                    if (r.bottom < vh * 0.4) continue;
                    const style = getComputedStyle(el);
                    if (style.visibility === 'hidden' || style.display === 'none') continue;
                    if (!best || r.bottom > best.r.bottom) best = {el, r};
                  }
                  if (!best) return false;
                  best.el.setAttribute('data-wuse-composer', '1');
                  return true;
                }""")
            if found:
                return page.locator("[data-wuse-composer='1']").first
        except Exception:
            pass
        if time.monotonic() >= deadline:
            return None
        page.wait_for_timeout(700)


def find_send_button(page):
    for sel in SEND_SELECTORS:
        loc = page.locator(sel).first
        try:
            loc.wait_for(state="visible", timeout=2000)
            if loc.is_enabled():
                return loc
        except Exception:
            continue
    return None


def save_debug_screenshot(page, path) -> None:
    """Best-effort debug screenshot. Never let it change the exit code:
    a screenshot timeout in a not-sent path must not turn the result
    into send-unknown (2026-12-27 incident)."""
    try:
        page.screenshot(path=path, timeout=10000)
    except Exception as e:
        print(f"debug screenshot failed (ignored): {e}")


def main() -> int:
    args = parse_args()

    if args.use_system_profile:
        profile_dir = str(Path(args.system_profile_dir or default_system_profile_dir()).expanduser())
        if not args.system_profile_dir and not default_system_profile_dir():
            print("Could not locate your Chrome profile. Pass --system-profile-dir.")
            return EXIT_NOT_SENT
        print(f"Using regular Chrome profile: {profile_dir} / {args.profile_directory}")
        print("Quit Chrome completely first, or the profile will be locked.")
    else:
        profile_dir = str(Path(args.profile_dir).expanduser())

    if not args.login_only:
        if not args.chat_url:
            print("No --chat-url. Open the destination chat in ChatGPT and copy its URL.")
            return EXIT_NOT_SENT
        message = load_message(args)
        if not message and not args.dry_run:
            print('No message. Pass --message "..." or --message-file message.txt.')
            return EXIT_NOT_SENT
    else:
        message = ""

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright is not installed. Run:")
        print("  pip install -r requirements.txt")
        print("  playwright install chromium")
        return EXIT_NOT_SENT

    launch_args = ["--disable-blink-features=AutomationControlled"]
    if args.offscreen and not args.headless:
        launch_args += ["--window-position=-2400,-2400", "--window-size=1280,900"]
    if args.use_system_profile:
        launch_args.append(f"--profile-directory={args.profile_directory}")

    with sync_playwright() as pw:
        try:
            context = pw.chromium.launch_persistent_context(
                user_data_dir=profile_dir,
                headless=args.headless,
                channel="chrome",  # installed Chrome; remove to use Playwright's Chromium
                args=launch_args,
                timeout=args.launch_timeout_ms,
            )
            page = context.pages[0] if context.pages else context.new_page()
        except Exception as e:
            # Nothing was typed (e.g. a lingering process holds the
            # profile lock): not sent, safe to retry.
            print(f"Browser launch failed; nothing sent: {e}")
            return EXIT_NOT_SENT

        if args.offscreen and not args.headless:
            # macOS clamps --window-position into the visible screen, so
            # also minimize via CDP to get the window out of the way.
            try:
                cdp = context.new_cdp_session(page)
                win = cdp.send("Browser.getWindowForTarget")
                cdp.send("Browser.setWindowBounds", {
                    "windowId": win["windowId"],
                    "bounds": {"windowState": "minimized"},
                })
            except Exception as e:
                print(f"window minimize failed (continuing): {e}")

        if args.login_only:
            print("Opening chatgpt.com. Log in in the browser window,")
            print("then press Ctrl+C here when done.")
            page.goto("https://chatgpt.com/")
            try:
                while True:
                    time.sleep(5)
            except KeyboardInterrupt:
                print("\nDone. The login session is saved in the profile.")
            try:
                context.close()
            except Exception:
                pass  # browser may already be closed after Ctrl+C
            return 0

        print(f"Opening chat: {args.chat_url}")
        # A page-load timeout before any input must not become a
        # result-unknown hold: wait up to 60s and reopen once. Nothing has
        # been typed yet, so reopening cannot double-send.
        for attempt in range(2):
            try:
                page.goto(args.chat_url, wait_until="domcontentloaded", timeout=60000)
                break
            except Exception as e:
                if attempt == 1:
                    print(f"Page load failed; nothing sent: {e}")
                    try:
                        save_debug_screenshot(page, args.debug_screenshot)
                    except Exception:
                        pass
                    context.close()
                    return EXIT_NOT_SENT
                print("page load timed out; reopening once")
                page.wait_for_timeout(3000)
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        page.wait_for_timeout(2000)

        if "auth.openai.com" in page.url or "/auth/login" in page.url:
            print("Redirected to the login page; the session has expired.")
            print("  python send_to_chatgpt.py --login-only")
            save_debug_screenshot(page, args.debug_screenshot)
            context.close()
            return EXIT_NOT_SENT

        # Mis-send guard: if the destination conversation fails to load,
        # ChatGPT can fall through to the new-chat screen, where sending
        # would "succeed" into the wrong conversation. Verify the chat ID
        # is still in the URL and conversation history is displayed.
        chat_id = args.chat_url.rstrip("/").split("/")[-1]
        if chat_id:
            settled = False
            for _ in range(40):  # up to ~20s for navigation to settle
                if chat_id not in page.url:
                    break
                try:
                    # History indicators: ChatGPT's DOM testids change over
                    # time (conversation-turn disappeared by 2026-12), so
                    # accept any of several message markers. A new-chat
                    # screen has none of these.
                    if page.locator(
                        "[data-testid^='conversation-turn'], "
                        "[data-message-author-role], "
                        "article[data-testid], "
                        "main article"
                    ).count() > 0 or page.evaluate(
                        # Fallback: substantial visible text in <main> means
                        # history rendered even if message markers changed
                        # again (Codex UI, 2026-12). A new-chat screen's
                        # main area is nearly empty.
                        "() => (document.querySelector('main')?.innerText || '').length > 500"
                    ):
                        settled = True
                        break
                except Exception:
                    pass
                page.wait_for_timeout(500)
            if chat_id not in page.url:
                print("Destination chat did not open (fell through to new-chat screen).")
                print(f"  expected chat ID: {chat_id}")
                print(f"  current URL: {page.url}")
                print("Not sending, to avoid a mis-send.")
                save_debug_screenshot(page, args.debug_screenshot)
                context.close()
                return EXIT_NOT_SENT
            if not settled:
                # Destinations are existing chats with history. If no
                # conversation turn ever appears, the chat did not really
                # open (or is brand-new/empty); sending risks a mis-send,
                # so abort instead of continuing.
                print("Conversation history could not be confirmed; "
                      "not sending, to avoid a mis-send.")
                print(f"  current URL: {page.url}")
                save_debug_screenshot(page, args.debug_screenshot)
                context.close()
                return EXIT_NOT_SENT

        prompt = find_prompt(page)
        if prompt is None:
            print("Composer not found. The UI may have changed, or the chat did not open.")
            print(f"  current URL: {page.url}")
            try:
                print(f"  page title: {page.title()}")
            except Exception:
                pass
            print(f"Screenshot saved to {args.debug_screenshot}.")
            save_debug_screenshot(page, args.debug_screenshot)
            context.close()
            return EXIT_NOT_SENT

        if args.dry_run:
            print("Composer opened (dry-run; nothing sent).")
            context.close()
            return 0

        print(f"Typing message ({len(message)} chars)")
        try:
            prompt.click(timeout=8000)
        except Exception:
            # Click can hang on a heavy/minimized page even though the
            # composer is present (2026-12-29). Focus via JS instead;
            # typing has not started, so this stays pre-input.
            prompt.evaluate("el => el.focus()")
        try:
            tag = prompt.evaluate("el => el.tagName.toLowerCase()")
            is_ce = prompt.evaluate("el => !!el.isContentEditable")
        except Exception:
            tag, is_ce = "textarea", False
        filled = False
        if tag == "textarea" and not is_ce:
            try:
                prompt.fill(message, timeout=10000)
                filled = True
            except Exception:
                print("textarea fill failed; falling back to paste-style input.")
        if not filled:
            # In a contenteditable composer, keyboard.type turns newlines
            # into Enter = send, splitting the message line by line.
            # insert_text inserts the whole text without key events, so it
            # arrives as one message.
            inserted = False
            try:
                page.keyboard.insert_text(message)
                page.wait_for_timeout(600)
                if prompt.inner_text().strip():
                    inserted = True
            except Exception:
                inserted = False
            if not inserted:
                for i, line in enumerate(message.split("\n")):
                    if i:
                        page.keyboard.press("Shift+Enter")
                    if line:
                        page.keyboard.type(line, delay=2)

        # Re-verify the destination immediately before sending.
        chat_id = args.chat_url.rstrip("/").split("/")[-1]
        if chat_id and chat_id not in page.url:
            print("Page navigated away from the destination chat; not sending.")
            print(f"  current URL: {page.url}")
            save_debug_screenshot(page, args.debug_screenshot)
            context.close()
            return 1

        send = find_send_button(page)
        if send is not None:
            try:
                send.click(timeout=15000)
            except Exception:
                # Click may have landed despite the timeout; caller treats
                # the outcome as unknown, so just re-raise after a JS try
                # only if the composer still holds the message.
                try:
                    remaining = prompt.inner_text().strip()
                except Exception:
                    remaining = ""
                if remaining:
                    send.evaluate("el => el.click()")
                else:
                    raise
        else:
            print("Send button not found; sending with Enter.")
            page.keyboard.press("Enter")

        print(f"Sent. Waiting {args.wait_seconds}s…")
        page.wait_for_timeout(args.wait_seconds * 1000)
        if args.exit_after_send:
            print("Done (--exit-after-send; closing browser).")
            context.close()
            return 0
        print("Done. Leaving the browser open (Ctrl+C to close).")
        try:
            while True:
                time.sleep(10)
        except KeyboardInterrupt:
            print("\nClosing.")
        context.close()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
