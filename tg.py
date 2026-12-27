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
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from telethon import TelegramClient, utils
from telethon.errors import AuthKeyDuplicatedError, AuthKeyNotFound, FloodWaitError, RPCError
from telethon.sessions import StringSession
from telethon.tl import functions as f
from telethon.tl import types as t

if os.name == "nt":
    import msvcrt
else:
    import fcntl

HERE = Path(__file__).resolve().parent
SECRETS = Path(os.environ.get("TG_READER_SECRETS") or Path.home() / ".tg-secrets" / "reader.json")
MARKS, SETTINGS = SECRETS.with_name("reader_marks.json"), HERE / "settings.json"
# Служебный чат, куда приходят коды входа в сам Telegram: ИИ его видеть не должен.  777000 — нынешний номер, 333000 и 42777 — старые.
# Чат «Verification Codes» (489000) с кодами других сервисов виден; чтобы скрыть и его, добавь номер сюда.
HIDDEN = {777000, 333000, 42777}
DEAD_LOGIN = (AuthKeyDuplicatedError, AuthKeyNotFound)     # Telegram больше не принимает этот вход
MANY = 3000                                                # столько сообщений подряд Telegram отдаёт без пауз, больше за раз не читаем
PART = 500                                                 # столько новых сообщений одного чата показывает new за раз

READ = {"GetDialogsRequest", "GetPinnedDialogsRequest", "GetPeerDialogsRequest", "GetHistoryRequest", "GetMessagesRequest", "GetRepliesRequest",
        "SearchRequest", "SearchGlobalRequest", "GetForumTopicsRequest", "GetUsersRequest", "GetChannelsRequest", "GetChatsRequest",
        "GetStateRequest", "GetDifferenceRequest"}
LOGIN = {"SendCodeRequest", "ResendCodeRequest", "SignInRequest", "GetPasswordRequest", "CheckPasswordRequest", "LogOutRequest",
         "GetConfigRequest"}                               # адреса серверов, нужны при входе из другого дата-центра


class Problem(Exception):
    """Понятная причина, почему команда не выполнена."""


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


@contextmanager
def alone(wait: float = 120):
    """Команды ждут друг друга: вход, с которым работают два соединения сразу, Telegram может отменить (AUTH_KEY_DUPLICATED)."""
    SECRETS.parent.mkdir(parents=True, exist_ok=True)
    with open(SECRETS.with_name("reader.lock"), "a+b") as lock:
        def hold(on: bool) -> None:
            lock.seek(0)
            if os.name == "nt":
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK if on else msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB if on else fcntl.LOCK_UN)
        end = time.monotonic() + wait
        while True:
            try:
                hold(True)
                break
            except OSError:
                if time.monotonic() > end:
                    raise Problem("Другая команда чтения ещё работает. Повтори позже.") from None
                time.sleep(0.2)
        try:
            yield
        finally:
            hold(False)


def client(kind, k: dict) -> TelegramClient:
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

def flat(x: str | None) -> str:
    return " ".join((x or "").split())


def local(x: datetime) -> str:
    return x.astimezone().isoformat(timespec="minutes")[:16]


def kind_of(d) -> str:
    return ("бот" if getattr(d.entity, "bot", False) else "личный") if d.is_user else "группа" if d.is_group else "канал"


def name_of(e) -> str:
    return utils.get_display_name(e) or ("удалённый аккаунт" if getattr(e, "deleted", False) else "?")


def attachment(m) -> str:
    """Что есть в сообщении кроме текста.  Карточка ссылки вложением не считается."""
    if isinstance(m.action, t.MessageActionPhoneCall):
        return f"звонок, {m.action.duration // 60} мин {m.action.duration % 60} с" if m.action.duration else "звонок без ответа"
    if m.action:
        return "служебное: " + type(m.action).__name__.removeprefix("MessageAction")
    if not m.media or isinstance(m.media, t.MessageMediaWebPage):
        return ""
    if m.poll:
        q = m.poll.poll.question
        return f"опрос «{getattr(q, 'text', q)}»"
    kinds = (("голосовое", m.voice), ("кружок", m.video_note), ("стикер", m.sticker), ("гифка", m.gif), ("видео", m.video), ("фото", m.photo), ("файл", m.document))
    name = next((n for n, there in kinds if there), type(m.media).__name__.removeprefix("MessageMedia"))
    return f"файл «{m.file.name}»" if name == "файл" and m.file and m.file.name else name


def topic_of(m) -> int:
    if isinstance(m.action, t.MessageActionTopicCreate):   # запись «тема создана» и есть начало темы
        return m.id
    h = m.reply_to
    return (h.reply_to_top_id or h.reply_to_msg_id) if h and getattr(h, "forum_topic", False) else 1


def as_dict(m, topics: dict | None = None) -> dict:
    d = {"id": m.id, "time": local(m.date), "from": name_of(m.sender), "from_id": m.sender_id, "mine": bool(m.out),
         "text": m.raw_text or "", "attachment": attachment(m)}
    if m.forward:
        d["forwarded_from"] = m.forward.from_name or name_of(m.forward.sender or m.forward.chat)
    h = m.reply_to
    if getattr(h, "reply_to_msg_id", None) and not (getattr(h, "forum_topic", False) and not h.reply_to_top_id):      # иначе это не ответ, а место в теме
        d["reply_to"] = h.reply_to_msg_id
    links = [{"text": x, "url": e.url} for e, x in m.get_entities_text(t.MessageEntityTextUrl)]
    if links:
        d["links"] = links
    if topics:
        d["topic"] = topics.get(topic_of(m), "General" if topic_of(m) == 1 else f"тема {topic_of(m)}")
    return d


async def dialogs(c) -> list:
    return [d async for d in c.iter_dialogs(ignore_migrated=True) if d.id not in HIDDEN]


def pick(all_dialogs: list, key: str, exact: bool = False):
    """Чат по номеру или по названию: сначала точное совпадение, потом (если не exact) начало, потом любая часть."""
    k, name = key.casefold(), lambda d: (d.name or "").casefold()
    if key.lstrip("-").isdigit():
        found = [d for d in all_dialogs if d.id == int(key)]
    else:
        found = [d for d in all_dialogs if name(d) == k]
        if not exact:
            found = found or [d for d in all_dialogs if name(d).startswith(k)] or [d for d in all_dialogs if k in name(d)]
    if len(found) != 1:
        raise Problem(f"Чат «{key}» не найден" if not found else "Подходит несколько чатов, укажи номер:\n" + "\n".join(f"  {d.id}  {flat(d.name)}" for d in found[:15]))
    return found[0]


async def topics_of(c, d) -> dict:
    """Названия тем группы по номеру.  Telegram отдаёт их по сто."""
    names, start = {}, {"offset_date": None, "offset_id": 0, "offset_topic": 0}
    while getattr(d.entity, "forum", False):
        r = await c(f.messages.GetForumTopicsRequest(peer=d.input_entity, limit=100, **start))
        page = [x for x in r.topics if x.id not in names]
        names |= {x.id: getattr(x, "title", None) or f"тема {x.id}" for x in page}
        if not page or len(names) >= r.count or not getattr(page[-1], "top_message", None):
            break
        top = page[-1].top_message
        start = {"offset_date": next((m.date for m in r.messages if m.id == top), None), "offset_id": top, "offset_topic": page[-1].id}
    return names


async def latest(c, d, since: datetime | None, limit: int | None, topic: str | None = None) -> dict:
    """Последние сообщения, от старых к новым: не больше limit и не старше since.  more — раньше есть ещё, но они не показаны."""
    limit, names, wanted, out, seen, more = limit or (MANY if since else 50), await topics_of(c, d), None, [], 0, False
    if topic:
        wanted = next((i for i, x in names.items() if x.casefold() == topic.casefold()), None)
        if wanted is None:
            raise Problem("Тема не найдена. Есть: " + ", ".join(map(flat, names.values())))
    where = {"reply_to": wanted} if topic and wanted != 1 else {}                  # тему General отдельно не запросить: она отбирается из общей ленты
    async for m in c.iter_messages(d.input_entity, limit=MANY, **where):
        if since and m.date <= since:
            break
        if len(out) == limit:
            more = True
            break
        if where or not topic or topic_of(m) == 1:
            out.append(as_dict(m, names))
        seen += 1
        more = seen == MANY
    return {"chat": d.name, "chat_id": d.id, "messages": out[::-1], "more": more}


async def fresh(c, d, mark: int | None) -> dict:
    """Всё после отметки, от старых к новым.  Остаток сверх PART выдаст следующий запуск, поэтому ничего не теряется."""
    names = await topics_of(c, d)
    start = {"min_id": mark} if mark else {"offset_date": datetime.now(timezone.utc) - timedelta(days=7)}
    got = [m async for m in c.iter_messages(d.input_entity, reverse=True, limit=PART + 1, **start)]
    more, got = len(got) > PART, got[:PART]
    return {"chat": d.name, "chat_id": d.id, "messages": [as_dict(m, names) for m in got], "more": more,
            "mark": got[-1].id if got else mark or (d.message.id if d.message else 0)}


def marks() -> dict:
    """Номер последнего показанного сообщения в каждом чате."""
    return {k: v for k, v in json.loads(MARKS.read_text(encoding="utf8")).items() if isinstance(v, int)} if MARKS.exists() else {}


def watched() -> list[str]:
    if not SETTINGS.exists():
        raise Problem("Нет settings.json: скопируй settings.example.json и впиши чаты")
    return [str(x) for x in json.loads(SETTINGS.read_text(encoding="utf-8-sig"))["watch"]]


def may_wait(d, days: int) -> bool:
    """Личный чат, где последнее слово за живым собеседником: не бот, не «Избранное», не удалённый аккаунт, не «теперь в Telegram»."""
    m, e = d.message, d.entity
    return bool(d.is_user and m and not m.out and m.date > datetime.now(timezone.utc) - timedelta(days=days) and not (e.bot or e.is_self or e.deleted)
                and (not m.action or isinstance(m.action, t.MessageActionPhoneCall)))


async def run(a) -> object:
    k = secrets()
    if not k.get("session"):
        raise Problem("Входа ещё нет. Хозяин должен запустить: python tg.py login")
    c = client(Reader, k)
    try:
        await c.connect()
        if not await c.is_user_authorized():
            raise AuthKeyNotFound
        if a.command == "search":
            chat, found, more = pick(await dialogs(c), a.chat).input_entity if a.chat else None, [], False
            async for m in c.iter_messages(chat, search=a.text, limit=MANY):
                if m.chat_id in HIDDEN:
                    continue
                if len(found) == a.limit:
                    more = True
                    break
                found.append({**as_dict(m), "chat": name_of(m.chat), "chat_id": m.chat_id})
            return {"messages": found, "more": more}
        every = await dialogs(c)
        if a.command == "read":
            return await latest(c, pick(every, a.chat), a.since, a.limit, a.topic)
        if a.command == "new":
            out, seen = [], marks()
            for key in watched():
                try:                                       # один недоступный чат не мешает прочитать остальные
                    d = pick(every, key, exact=True)
                    out.append(await fresh(c, d, seen.get(str(d.id))))
                except DEAD_LOGIN:
                    raise
                except (Problem, RPCError) as e:
                    out.append({"chat": key, "error": str(e)})
            return out
        if a.command == "waiting":
            found = [d for d in every if may_wait(d, a.days)]
        else:
            found = [d for d in every if (not a.unread or d.unread_count) and (not a.find or a.find.casefold() in (d.name or "").casefold())]
        return {"total": len(found), "chats": [
            {"id": d.id, "kind": kind_of(d), "name": d.name or name_of(d.entity), "unread": d.unread_count, "last": as_dict(d.message) if d.message else None,
             "draft": bool(d.draft and not d.draft.is_empty)} for d in (found if a.command == "waiting" else found[:a.limit])]}
    except DEAD_LOGIN:
        raise Problem("Вход больше не действует. Хозяин должен запустить: python tg.py login") from None
    except FloodWaitError as e:
        raise Problem(f"Telegram просит подождать {e.seconds} с. Повтори позже.") from None
    except ConnectionError:
        raise Problem("Нет связи с Telegram.") from None
    finally:
        await c.disconnect()


# ---- вывод ----

def quoted(x: str) -> str:
    """Чужое имя или текст в кавычках.  Свои «ёлочки» внутри заменяются, чтобы их нельзя было закрыть раньше времени."""
    return "«" + flat(x).replace("«", '"').replace("»", '"') + "»"


def as_line(d: dict, twin: bool = False, answer_to: dict | None = None) -> str:
    """Одна запись.  Всё, что после двоеточия за именем, написал отправитель; его строки идут с отступом, поэтому за другую запись он себя не выдаст."""
    def who(x: dict) -> str:
        return "Я" if x["mine"] else quoted(x["from"])
    date = f"{d['time'][8:10]}.{d['time'][5:7]}" + ("" if d["time"][:4] == str(datetime.now().year) else "." + d["time"][:4])
    where = " · ".join(flat(x) for x in (f"{date} {d['time'][11:]}", d.get("chat"), d.get("topic")) if x)
    marks = [f"({d['from_id']})" if twin else "", f"(переслано от {quoted(d['forwarded_from'])})" if "forwarded_from" in d else "",
             f"(в ответ {who(answer_to)}, {quoted(answer_to['text'][:60] or answer_to['attachment'])})" if answer_to else "(в ответ на более раннее)" if "reply_to" in d else "",
             f"[{flat(d['attachment'])}]" if d["attachment"] else "", *(f"(ссылка {quoted(x['text'])} ведёт на {flat(x['url'])})" for x in d.get("links", ()))]
    return f"[{where}] {' '.join([who(d), *filter(None, marks)])}: " + "\n    ".join((d["text"] or "—").splitlines())


def lines(ms: list[dict]) -> str:
    """Записи подряд.  У тёзок виден номер, у ответов — на что они."""
    ids, by_id = {}, {}
    for m in ms:
        ids.setdefault(m["from"], set()).add(m["from_id"])
        by_id[m.get("chat_id"), m["id"]] = m
    return "\n".join(as_line(m, len(ids[m["from"]]) > 1 and not m["mine"], by_id.get((m.get("chat_id"), m.get("reply_to")))) for m in ms)


def show(command: str, r) -> None:
    if command in ("chats", "waiting"):
        for x in r["chats"]:
            print(f"{x['id']:>15}  {x['kind']:7s} {flat(x['name'])}" + (f"  непрочитанных {x['unread']}" if x["unread"] else "") + ("  есть черновик" if x["draft"] else "")
                  + "\n                 " + (flat(as_line(x["last"]))[:220] if x["last"] else ""))
        print(f"Показано {len(r['chats'])} из {r['total']}")
    elif command == "search":
        print(lines(r["messages"]) or "Ничего не найдено")
        if r["more"]:
            print("Показаны не все: есть и более ранние, увеличь --limit")
    else:
        for x in r if isinstance(r, list) else [r]:
            if "error" in x:
                print(f"## {flat(x['chat'])}: НЕ ПРОЧИТАН. {x['error']}\n")
                continue
            rest = "" if not x["more"] else "; есть ещё, повтори команду с --mark" if command == "new" else "; раньше есть ещё, увеличь --limit или дай --since"
            print(f"## {flat(x['chat'])} ({x['chat_id']}): сообщений {len(x['messages'])}{rest}")
            print(lines(x["messages"]) + "\n" if x["messages"] else "")


def moment(x: str) -> datetime:
    try:
        return datetime.fromisoformat(x).astimezone()
    except (ValueError, OSError, OverflowError):
        raise argparse.ArgumentTypeError("нужна дата вида 2026-01-02 или 2026-01-02T03:04") from None


def count(x: str) -> int:
    if not x.isdecimal() or int(x) < 1:
        raise argparse.ArgumentTypeError("нужно целое число от 1")
    return int(x)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Чтение Telegram для ИИ. Только чтение.")
    s = p.add_subparsers(dest="command", required=True)
    q = s.add_parser("chats", help="список чатов")
    q.add_argument("--find"), q.add_argument("--unread", action="store_true"), q.add_argument("--limit", type=count, default=40)
    q = s.add_parser("read", help="сообщения одного чата")
    q.add_argument("chat", help="номер или часть названия"), q.add_argument("--topic", help="тема группы")
    q.add_argument("--since", type=moment, help="только новее, например 2026-01-02T03:04"), q.add_argument("--limit", type=count, help="без --since показываются последние 50")
    q = s.add_parser("new", help="новое в отмеченных чатах")
    q.add_argument("--mark", action="store_true", help="после показа сдвинуть отметку")
    q = s.add_parser("waiting", help="где, возможно, ждут ответа")
    q.add_argument("--days", type=count, default=14)
    q = s.add_parser("search", help="поиск по тексту, от новых к старым")
    q.add_argument("text"), q.add_argument("--chat"), q.add_argument("--limit", type=count, default=30)
    for x in s.choices.values():
        x.add_argument("--json", action="store_true")
    s.add_parser("login", help="вход, только хозяин"), s.add_parser("logout", help="выход, только хозяин")
    a = p.parse_args(argv)
    try:
        if a.command in ("login", "logout"):
            if not sys.stdin.isatty():
                raise Problem("login и logout запускает только хозяин, сам и в своём терминале (окно Git Bash не подходит, нужен PowerShell)")
            with alone():
                asyncio.run(login() if a.command == "login" else logout())
            return
        with alone():
            r = asyncio.run(run(a))
            print(json.dumps(r, ensure_ascii=False, indent=1)) if a.json else show(a.command, r)
            sys.stdout.flush()
            if a.command == "new" and a.mark:              # отметка сдвигается только после того, как всё показано
                MARKS.write_text(json.dumps({**marks(), **{str(x["chat_id"]): x["mark"] for x in r if "mark" in x}}, indent=1), encoding="utf8")
    except Problem as e:
        sys.exit(str(e))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8"), sys.stderr.reconfigure(encoding="utf-8")
    main()
