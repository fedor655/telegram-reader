"""telegram-reader: даёт ИИ читать Telegram хозяина.  Только чтение: писать, удалять и отмечать прочитанным он не может.

    python tg.py chats [--find имя] [--unread] [--limit 40]     список чатов: номер, вид, название, непрочитанные, чьё последнее слово
    python tg.py read <номер или часть названия> [--since 2026-01-02T03:04] [--limit 50] [--topic имя]
    python tg.py new [--mark]                                   что появилось в чатах из settings.json после отметки; --mark сдвигает отметку
    python tg.py waiting [--days 14]                            личные чаты, где последнее слово не за хозяином: возможно, там ждут ответа
    python tg.py search <текст> [--chat имя] [--limit 30]
    python tg.py login | logout                                 вход и выход; их запускает только сам хозяин

Ключ --json у команд чтения печатает ответ для программы.  Время местное.
Вход лежит в ~/.tg-secrets/reader.json и открывает весь аккаунт: этот файл никому не давать и в git не класть.
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from telethon import TelegramClient, utils
from telethon.errors import AuthKeyDuplicatedError, AuthKeyNotFound
from telethon.sessions import StringSession
from telethon.tl import functions as f

HERE = Path(__file__).resolve().parent
SECRETS = Path(os.environ.get("TG_READER_SECRETS") or Path.home() / ".tg-secrets" / "reader.json")
MARKS, SETTINGS = SECRETS.with_name("reader_marks.json"), HERE / "settings.json"
# Служебные чаты, куда приходят коды входа: ИИ их видеть не должен.  777000 — сам Telegram, 489000 — «Verification Codes»
# (коды других сервисов), 333000 и 42777 — старые номера уведомлений.
HIDDEN = {777000, 489000, 333000, 42777}
DEAD_LOGIN = (AuthKeyDuplicatedError, AuthKeyNotFound)     # Telegram больше не принимает этот вход

READ = {"GetDialogsRequest", "GetPinnedDialogsRequest", "GetPeerDialogsRequest", "GetHistoryRequest", "GetMessagesRequest", "GetRepliesRequest",
        "SearchRequest", "SearchGlobalRequest", "GetForumTopicsRequest", "GetUsersRequest", "GetChannelsRequest", "GetChatsRequest",
        "GetStateRequest", "GetDifferenceRequest"}
LOGIN = {"SendCodeRequest", "ResendCodeRequest", "SignInRequest", "GetPasswordRequest", "CheckPasswordRequest", "LogOutRequest",
         "GetConfigRequest"}                               # адреса серверов, нужны при входе из другого дата-центра


class Reader(TelegramClient):
    """Пропускает к Telegram только запросы из списка READ.  Всё остальное отклоняется до отправки."""
    allowed = READ

    async def __call__(self, request, ordered=False, flood_sleep_threshold=None):
        for r in request if isinstance(request, (list, tuple)) else [request]:
            if type(r).__name__ not in self.allowed:
                raise PermissionError(f"запрещено: {type(r).__name__}. Это приложение только читает")
        return await super().__call__(request, ordered=ordered, flood_sleep_threshold=flood_sleep_threshold)


class Login(Reader):
    allowed = READ | LOGIN


def secrets() -> dict:
    return json.loads(SECRETS.read_text(encoding="utf8")) if SECRETS.exists() else {}


def save_secrets(k: dict) -> None:
    """Сначала пустой файл закрывается от других пользователей, потом в него пишется вход."""
    SECRETS.parent.mkdir(parents=True, exist_ok=True)
    SECRETS.touch(mode=0o600)
    if os.name == "nt":
        sid = re.search(rb"S-1-[\d-]+", subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True).stdout)
        done = sid and subprocess.run(["icacls", str(SECRETS), "/inheritance:r", "/grant:r", f"*{sid[0].decode()}:F"], capture_output=True).returncode == 0
        if not done:
            print(f"Внимание: не удалось закрыть {SECRETS} от других пользователей этого компьютера.")
    else:
        SECRETS.chmod(0o600)
    SECRETS.write_text(json.dumps(k), encoding="utf8")


def client(kind, k: dict) -> TelegramClient:
    # вход держится в памяти, поэтому несколько программ могут читать одновременно
    return kind(StringSession(k.get("session", "")), k["api_id"], k["api_hash"], receive_updates=False)


# ---- вход и выход: только хозяин ----

async def login() -> None:
    k = secrets()
    if "api_id" not in k:
        print("Ключи берутся на https://my.telegram.org, раздел «API development tools».")
        k = {"api_id": int(input("api_id: ")), "api_hash": getpass.getpass("api_hash (ввод не виден): ").strip()}
    ask = dict(phone=lambda: input("Телефон, как в Telegram: "), code_callback=lambda: input("Код из Telegram: "),
               password=lambda: getpass.getpass("Облачный пароль, если есть (ввод не виден): "))
    c = client(Login, k)
    try:
        await c.start(**ask)
    except DEAD_LOGIN:                                     # старый вход Telegram больше не принимает: начать заново
        await c.disconnect()
        c = client(Login, {**k, "session": ""})
        await c.start(**ask)
    save_secrets({**k, "session": c.session.save()})
    await c.disconnect()
    print("Вход выполнен.")


async def logout() -> None:
    k, done = secrets(), False
    if k.get("session"):
        c = client(Login, k)
        try:
            await c.connect()
            done = await c.log_out()
        except DEAD_LOGIN:
            done = True
        finally:
            await c.disconnect()
    SECRETS.unlink(missing_ok=True)
    print("Файл с входом стёрт." + ("" if done else " Но Telegram выход не подтвердил: закрой его сам, Настройки → Устройства."))


# ---- чтение ----

def kind_of(d) -> str:
    return ("бот" if getattr(d.entity, "bot", False) else "личный") if d.is_user else "группа" if d.is_group else "канал"


def local(t: datetime) -> str:
    return t.astimezone().isoformat(timespec="minutes")[:16]


def attachment(m) -> str:
    name = next((n for n, there in (("голосовое", m.voice), ("кружок", m.video_note), ("фото", m.photo), ("видео", m.video), ("стикер", m.sticker),
                                    ("опрос", m.poll), ("файл", m.document)) if there), "")
    return f"{name} «{m.file.name}»" if name == "файл" and m.file and m.file.name else name


def person(m) -> str:
    s = m.sender
    return " ".join(x for x in (getattr(s, "first_name", None), getattr(s, "last_name", None)) if x) or getattr(s, "title", None) or "?"


def topic_id(m) -> int:
    h = m.reply_to
    return (h.reply_to_top_id or h.reply_to_msg_id) if h and getattr(h, "forum_topic", False) else 1


def as_dict(m, topics: dict | None = None) -> dict:
    d = {"id": m.id, "time": local(m.date), "from": person(m), "mine": bool(m.out), "text": m.raw_text or "", "attachment": attachment(m)}
    if topics:
        d["topic"] = topics.get(topic_id(m), "General")
    return d


def flat(x: str | None) -> str:
    return " ".join((x or "").split())


def as_line(d: dict) -> str:
    """Одна запись.  Чужой текст не может выдать себя за другую: его строки идут с отступом, чужие имена стоят в кавычках."""
    when = f"{d['time'][8:10]}.{d['time'][5:7]} {d['time'][11:]}"
    where = " · ".join(flat(x) for x in (when, d.get("chat"), d.get("topic")) if x)
    body = " ".join(x for x in (f"[{flat(d['attachment'])}]" if d["attachment"] else "", d["text"]) if x) or "[служебное]"
    return f"[{where}] {'Я' if d['mine'] else '«' + flat(d['from']) + '»'}: " + "\n    ".join(body.splitlines())


async def dialogs(c) -> list:
    return [d async for d in c.iter_dialogs() if d.id not in HIDDEN]


def pick(all_dialogs: list, key: str):
    """Чат по номеру или по названию: сначала точное совпадение, потом начало, потом любая часть."""
    if key.lstrip("-").isdigit():
        found = [d for d in all_dialogs if d.id == int(key)]
    else:
        k, name = key.casefold(), lambda d: (d.name or "").casefold()
        found = [d for d in all_dialogs if name(d) == k] or [d for d in all_dialogs if name(d).startswith(k)] or [d for d in all_dialogs if k in name(d)]
    if len(found) != 1:
        sys.exit(f"Чат «{key}» не найден" if not found else "Подходит несколько чатов, укажи номер:\n" + "\n".join(f"  {d.id}  {d.name}" for d in found[:15]))
    return found[0]


async def topics_of(c, d) -> dict:
    if not getattr(d.entity, "forum", False):
        return {}
    r = await c(f.messages.GetForumTopicsRequest(peer=d.input_entity, offset_date=None, offset_id=0, offset_topic=0, limit=100))
    return {t.id: t.title for t in r.topics if hasattr(t, "title")}


async def messages(c, d, since: datetime | None, limit: int, topic: str | None = None) -> list[dict]:
    """Сообщения чата от старых к новым: не больше limit последних и не старше since."""
    names, out = await topics_of(c, d), []
    if topic and topic.casefold() not in {t.casefold() for t in names.values()}:
        sys.exit("Тема не найдена. Есть: " + ", ".join(names.values()))
    async for m in c.iter_messages(d.input_entity, limit=None):
        if len(out) >= limit or (since and m.date <= since):
            break
        x = as_dict(m, names)
        if not topic or x.get("topic", "").casefold() == topic.casefold():
            out.append(x)
    return out[::-1]


async def run(a) -> object:
    k = secrets()
    if not k.get("session"):
        sys.exit("Входа ещё нет. Хозяин должен запустить: python tg.py login")
    c = client(Reader, k)
    try:
        await c.connect()
        if not await c.is_user_authorized():
            raise AuthKeyNotFound
        if a.command == "search":
            chat = pick(await dialogs(c), a.chat).input_entity if a.chat else None
            found = []
            async for m in c.iter_messages(chat, search=a.text, limit=None):
                if len(found) >= a.limit:
                    break
                if m.chat_id not in HIDDEN:
                    found.append({**as_dict(m), "chat": utils.get_display_name(m.chat) or "?", "chat_id": m.chat_id})
            return found
        every = await dialogs(c)
        if a.command == "read":
            d = pick(every, a.chat)
            return {"chat": d.name, "chat_id": d.id, "messages": await messages(c, d, a.since, a.limit, a.topic)}
        if a.command == "new":
            watch = json.loads(SETTINGS.read_text(encoding="utf8"))["watch"] if SETTINGS.exists() else sys.exit("Нет settings.json: скопируй settings.example.json и впиши чаты")
            marks, out = json.loads(MARKS.read_text(encoding="utf8")) if MARKS.exists() else {}, []
            for key in watch:
                d = pick(every, key)
                since = datetime.fromisoformat(marks[str(d.id)]) if str(d.id) in marks else datetime.now(timezone.utc) - timedelta(days=7)
                got = await messages(c, d, since, 500)
                out.append({"chat": d.name, "chat_id": d.id, "since": local(since), "messages": got})
                if d.message:
                    marks[str(d.id)] = max(since, d.message.date).isoformat()
            if a.mark:
                MARKS.write_text(json.dumps(marks, indent=1), encoding="utf8")
            return out
        rows = [{"id": d.id, "kind": kind_of(d), "name": d.name, "unread": d.unread_count, "last": as_dict(d.message) if d.message else None,
                 "draft": bool(d.draft and not d.draft.is_empty)} for d in every]
        if a.command == "waiting":
            after = datetime.now() - timedelta(days=a.days)
            return [r for r in rows if r["kind"] == "личный" and r["last"] and not r["last"]["mine"] and datetime.fromisoformat(r["last"]["time"]) > after]
        return [r for r in rows if (not a.unread or r["unread"]) and (not a.find or a.find.casefold() in (r["name"] or "").casefold())][:a.limit]
    except DEAD_LOGIN:
        sys.exit("Вход больше не действует. Хозяин должен запустить: python tg.py login")
    finally:
        await c.disconnect()


def show(command: str, r) -> None:
    if command in ("chats", "waiting"):
        for x in r:
            last = flat(as_line(x["last"]))[:220] if x["last"] else ""
            print(f"{x['id']:>15}  {x['kind']:7s} {flat(x['name'])}" + (f"  непрочитанных {x['unread']}" if x["unread"] else "") + ("  есть черновик" if x["draft"] else "") + f"\n                 {last}")
        print(f"Всего: {len(r)}")
    elif command == "search":
        print("\n".join(map(as_line, r)) or "Ничего не найдено")
    else:
        for x in r if isinstance(r, list) else [r]:
            print(f"## {flat(x['chat'])} ({x['chat_id']}): сообщений {len(x['messages'])}" + (f", после {x['since'].replace('T', ' ')}" if "since" in x else ""))
            print("\n".join(map(as_line, x["messages"])) + "\n" if x["messages"] else "")


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8"), sys.stderr.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="Чтение Telegram для ИИ. Только чтение.")
    s = p.add_subparsers(dest="command", required=True)
    when = lambda t: datetime.fromisoformat(t).astimezone()                                                    # noqa: E731
    q = s.add_parser("chats", help="список чатов")
    q.add_argument("--find"), q.add_argument("--unread", action="store_true"), q.add_argument("--limit", type=int, default=40)
    q = s.add_parser("read", help="сообщения одного чата")
    q.add_argument("chat"), q.add_argument("--since", type=when), q.add_argument("--limit", type=int, default=50), q.add_argument("--topic")
    q = s.add_parser("new", help="новое в отмеченных чатах")
    q.add_argument("--mark", action="store_true")
    q = s.add_parser("waiting", help="где, возможно, ждут ответа")
    q.add_argument("--days", type=int, default=14)
    q = s.add_parser("search", help="поиск по тексту")
    q.add_argument("text"), q.add_argument("--chat"), q.add_argument("--limit", type=int, default=30)
    for x in s.choices.values():
        x.add_argument("--json", action="store_true")
    s.add_parser("login", help="вход, только хозяин"), s.add_parser("logout", help="выход, только хозяин")
    a = p.parse_args()
    if a.command in ("login", "logout"):
        if not sys.stdin.isatty():
            sys.exit("login и logout запускает только хозяин, сам и в своём терминале")
        asyncio.run(login() if a.command == "login" else logout())
        return
    r = asyncio.run(run(a))
    print(json.dumps(r, ensure_ascii=False, indent=1)) if a.json else show(a.command, r)


if __name__ == "__main__":
    main()
