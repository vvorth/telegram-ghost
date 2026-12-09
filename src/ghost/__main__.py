"""CLI entry point: ghost {run,login,list-chats,list-topics,test-alert,check-config}."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

import httpx
from telethon import utils
from telethon.tl.types import Channel, Chat, User

from .config import ConfigError, TelegramCreds, load_config
from .notifiers import Alert, Dispatcher, build_notifiers


def _config_path(args: argparse.Namespace) -> str:
    return args.config or os.environ.get("GHOST_CONFIG") or "config.yaml"


async def cmd_run(args: argparse.Namespace) -> int:
    from .app import Ghost

    return await Ghost(load_config(_config_path(args)), TelegramCreds.from_env()).run()


async def cmd_login(args: argparse.Namespace) -> int:
    from .app import make_client

    creds = TelegramCreds.from_env()
    client = make_client(creds)
    await client.start(phone=creds.phone or (lambda: input("Phone number (international format, e.g. +491701234567): ")))
    me = await client.get_me()
    await client.disconnect()
    session_file = Path(creds.session if creds.session.endswith(".session") else creds.session + ".session")
    if session_file.exists():
        session_file.chmod(0o600)
    print(f"Logged in as {utils.get_display_name(me)} (id={me.id}). Session saved to {session_file}.")
    print("Keep that file secret: it grants full access to your Telegram account.")
    return 0


async def cmd_list_chats(args: argparse.Namespace) -> int:
    from .app import make_client

    client = make_client(TelegramCreds.from_env())
    await client.connect()
    if not await client.is_user_authorized():
        print("not logged in; run `ghost login` first", file=sys.stderr)
        return 2
    print(f"{'ID':>16}  {'TYPE':<10} {'USERNAME':<24} TITLE")
    async for d in client.iter_dialogs(limit=args.limit):
        e = d.entity
        kind = (
            "channel" if isinstance(e, Channel) and e.broadcast
            else "group" if isinstance(e, (Channel, Chat))
            else "bot" if isinstance(e, User) and e.bot
            else "user"
        )
        uname = f"@{e.username}" if getattr(e, "username", None) else ""
        print(f"{d.id:>16}  {kind:<10} {uname:<24} {utils.get_display_name(e)}")
    await client.disconnect()
    return 0


async def cmd_list_topics(args: argparse.Namespace) -> int:
    from .app import fetch_forum_topics, make_client

    client = make_client(TelegramCreds.from_env())
    await client.connect()
    if not await client.is_user_authorized():
        print("not logged in; run `ghost login` first", file=sys.stderr)
        return 2
    await client.get_dialogs()  # warm the entity cache so numeric ids resolve
    try:
        ref = int(args.chat) if args.chat.lstrip("-").isdigit() else args.chat
        entity = await client.get_entity(ref)
        if not (isinstance(entity, Channel) and entity.forum):
            print(f"{utils.get_display_name(entity)} is not a forum group (it has no topics)", file=sys.stderr)
            return 1
        print(f"{'TOPIC ID':>10}  TITLE")
        for tid, title in sorted((await fetch_forum_topics(client, entity)).items()):
            print(f"{tid:>10}  {title}")
    finally:
        await client.disconnect()
    return 0


async def cmd_test_alert(args: argparse.Namespace) -> int:
    cfg = load_config(_config_path(args))
    async with httpx.AsyncClient(timeout=20) as http:
        dispatcher = Dispatcher(build_notifiers(cfg.notifiers, http), attempts=1)
        results = await dispatcher.send(
            Alert("telegram-ghost test", f"This is a test alert (level={args.level}).", args.level),
            args.notifier or None,
        )
    for name, err in results.items():
        print(f"{name}: {'ok' if err is None else 'FAILED ' + err}")
    return 0 if all(e is None for e in results.values()) else 1


async def cmd_check_config(args: argparse.Namespace) -> int:
    cfg = load_config(_config_path(args))
    print(f"config OK: {len(cfg.rules)} rule(s), notifiers: {', '.join(cfg.notifiers.enabled())}")
    for r in cfg.rules:
        print(f"  - {r.name}: level={r.level} chats={r.chats}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="ghost", description=__doc__)
    parser.add_argument("-c", "--config", help="config file (default: $GHOST_CONFIG or ./config.yaml)")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("run", help="run the userbot (default)")
    sub.add_parser("login", help="interactive login; creates the session file")
    lc = sub.add_parser("list-chats", help="list your dialogs with their ids")
    lc.add_argument("--limit", type=int, default=None)
    lt = sub.add_parser("list-topics", help="list the topics of a forum group (for match.topics)")
    lt.add_argument("chat", help="@username, t.me link, or id from list-chats")
    ta = sub.add_parser("test-alert", help="send a test alert through the notifiers")
    ta.add_argument("--level", choices=["notify", "wake"], default="notify")
    ta.add_argument("--notifier", action="append", help="only this notifier (repeatable)")
    sub.add_parser("check-config", help="validate the config file")
    args = parser.parse_args()

    logging.basicConfig(
        level=os.environ.get("GHOST_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs URLs, which can contain bot tokens

    handlers = {
        None: cmd_run, "run": cmd_run, "login": cmd_login, "list-chats": cmd_list_chats, "list-topics": cmd_list_topics,
        "test-alert": cmd_test_alert, "check-config": cmd_check_config,
    }
    try:
        sys.exit(asyncio.run(handlers[args.command](args)))
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
