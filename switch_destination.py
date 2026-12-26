#!/usr/bin/env python3
"""
switch_destination.py — switch a destination chat in watch_config.json.

Destination URLs live only in the local config (never in git), so when a
ChatGPT conversation hits its length limit and you move to a fresh chat,
this rewrites the config in one command:

    # Keep the old name as an alias (launch records already posted under
    # the old name still deliver to the new chat)
    python switch_destination.py --from dev-chat-a --to dev-chat-a2 \
        --url https://chatgpt.com/c/<new-conversation-id>

    # No alias (records naming the old destination will hold instead)
    python switch_destination.py --from strict-chat --to strict-chat2 \
        --url https://chatgpt.com/c/<new-conversation-id> --no-alias

    # Preview only
    python switch_destination.py --from dev-chat-a --to dev-chat-a2 \
        --url https://chatgpt.com/c/<new-conversation-id> --dry-run

By default the old name is kept as an alias, except for routes whose lane
is listed in the config's "no_alias_lanes" (lanes where silently following
an old destination is not acceptable). --alias/--no-alias override.

If a destination advances through an intermediate chat before you switch,
run this sequentially through each intermediate name; a direct jump leaves
no alias for the intermediate name, and records naming it will hold.

A timestamped backup of the config is written before any change.
Restart the daemon afterwards so it picks up the new config.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
from datetime import datetime
from pathlib import Path

URL_RE = re.compile(r"^https://chatgpt\.com/(?:g/[^/]+/)?c/([0-9a-fA-F\-]+)/?$")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Switch a destination in watch_config.json")
    p.add_argument("--from", dest="from_name", required=True,
                   help="current destination name (e.g. dev-chat-a)")
    p.add_argument("--to", dest="to_name", required=True,
                   help="new destination name (e.g. dev-chat-a2)")
    p.add_argument("--url", required=True, help="new destination chat URL")
    p.add_argument("--config", default="watch_config.json",
                   help="config file (default: watch_config.json)")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--alias", action="store_true",
                       help="keep the old name as an alias to the new destination")
    group.add_argument("--no-alias", action="store_true",
                       help="do not keep an alias (old-name records will hold)")
    p.add_argument("--dry-run", action="store_true",
                   help="show the change without writing")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    if not URL_RE.match(args.url.strip()):
        print(f"URL does not look like a ChatGPT conversation URL: {args.url}")
        print("Expected https://chatgpt.com/.../c/<conversation-id>")
        return 2
    new_url = args.url.strip().rstrip("/")
    config_path = Path(args.config)
    if not config_path.exists():
        print(f"config file not found: {config_path}")
        return 2
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    routes = cfg.get("routes", [])

    mains = [r for r in routes if r.get("name") == args.from_name]
    if len(mains) != 1:
        print(f"destination \"{args.from_name}\" found {len(mains)} times "
              "(must be exactly 1; not switching).")
        return 1
    if any(r.get("name") == args.to_name for r in routes):
        print(f"new destination name \"{args.to_name}\" already exists.")
        return 1
    main_route = mains[0]
    old_url = main_route.get("url") or main_route.get("chat_url", "")
    if new_url == old_url:
        print("New URL equals the current destination URL. "
              "Probable copy-paste mistake; aborting.")
        return 1

    if args.alias:
        keep_alias = True
    elif args.no_alias:
        keep_alias = False
    else:
        keep_alias = main_route.get("lane", "") not in (cfg.get("no_alias_lanes") or [])

    today = datetime.now().strftime("%Y-%m-%d")
    actions = []
    aliases = list(main_route.get("aliases", []) or [])
    main_route["name"] = args.to_name
    main_route["url"] = new_url
    main_route.pop("chat_url", None)
    main_route["note"] = f"{args.to_name} (moved from {args.from_name} on {today})"
    actions.append(f"destination: {args.from_name} -> {args.to_name} ({new_url})")

    if keep_alias:
        if args.from_name not in aliases:
            aliases.append(args.from_name)
        main_route["aliases"] = aliases
        actions.append(f"alias kept: {args.from_name} -> {args.to_name} "
                       "(records posted under the old name still deliver)")
    else:
        # Drop every alias: records naming any old destination hold.
        dropped = aliases
        main_route["aliases"] = []
        actions.append(f"no alias: records naming {args.from_name} will hold")
        for name in dropped:
            actions.append(f"alias dropped: {name}")

    for a in actions:
        print(a)
    if args.dry_run:
        print("dry-run: nothing written.")
        return 0

    backup = config_path.with_suffix(
        config_path.suffix + ".bak-" + datetime.now().strftime("%Y%m%d%H%M%S"))
    shutil.copy2(config_path, backup)
    config_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"written (backup: {backup})")
    print("Restart the daemon so it picks up the new config.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
