"""Проверки без сети и без аккаунта:  python test_tg.py"""
import asyncio
import contextlib
import io
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N

from telethon.sessions import StringSession
from telethon.tl import functions as f
from telethon.tl import types as t

import tg


async def guard() -> None:
    """Любой запрос вне списка чтения отклоняется до отправки, в том числе через готовые методы Telethon."""
    me = t.InputPeerUser(5, 5)                             # чужой чат: у своего Telethon сначала спрашивает, кто я
    writes = [f.messages.SendMessageRequest(peer=me, message="x"), f.messages.ReadHistoryRequest(peer=me, max_id=0), f.messages.SaveDraftRequest(peer=me, message="x"),
              f.channels.ReadHistoryRequest(channel=t.InputChannelEmpty(), max_id=0), f.messages.DeleteMessagesRequest(id=[1]), f.messages.EditMessageRequest(peer=me, id=1),
              f.messages.SendMediaRequest(peer=me, media=t.InputMediaEmpty(), message=""), f.messages.ForwardMessagesRequest(from_peer=me, id=[1], to_peer=me),
              f.messages.SendReactionRequest(peer=me, msg_id=1), f.messages.SetTypingRequest(peer=me, action=t.SendMessageTypingAction()),
              f.messages.ReadMentionsRequest(peer=me), f.messages.ReadReactionsRequest(peer=me), f.messages.DeleteHistoryRequest(peer=me, max_id=0),
              f.account.GetAuthorizationsRequest(), f.contacts.GetContactsRequest(hash=0), f.account.UpdateStatusRequest(offline=False)]
    for kind in (tg.Reader, tg.Login):
        c = kind(StringSession(), 1, "x", receive_updates=False)
        calls = [c(r) for r in writes] + [c([f.updates.GetStateRequest(), writes[0]])] + [
            c.send_message("me", "x"), c.delete_messages("me", [1]), c.send_read_acknowledge(me, max_id=1), c.edit_message(me, 1, "x"), c.forward_messages(me, 1, me)]
        calls += [c(r) for r in (f.auth.LogOutRequest(), f.auth.SendCodeRequest("+1", 1, "x", t.CodeSettings()))] if kind is tg.Reader else []
        for call in calls:
            try:
                await call
            except PermissionError:
                continue
            raise AssertionError("запрос на запись пропущен")
        try:
            await c(f.messages.GetHistoryRequest(peer=me, offset_id=0, offset_date=None, add_offset=0, limit=1, max_id=0, min_id=0, hash=0))
        except ConnectionError:
            pass                                           # чтение разрешено, а сети здесь нет


def choice() -> None:
    chats = [N(id=1, name="Маша"), N(id=2, name="Маша работа"), N(id=-3, name="Группа & проект"), N(id=4, name=None)]
    assert tg.pick(chats, "маша").id == 1 and tg.pick(chats, "группа").id == -3 and tg.pick(chats, "-3").id == -3 and tg.pick(chats, "работа").id == 2
    for key in ("маш", "никого", "99"):
        try:
            tg.pick(chats, key)
        except SystemExit:
            continue
        raise AssertionError(key)


async def hidden() -> None:
    """Служебные чаты с кодами входа не попадают ни в список, ни в поиск, и не занимают место в пределе поиска."""
    codes = (777000, 489000, 333000, 42777)

    class C:
        async def connect(self): pass
        async def disconnect(self): pass
        async def is_user_authorized(self): return True

        async def iter_dialogs(self):
            for i in (*codes, 5):
                yield N(id=i, name="Telegram")

        async def iter_messages(self, chat, search, limit):
            for i in codes * 3:
                yield message(i, 0, "код 12345", chat_id=i, chat=None)
            yield message(1, 0, "код от Ани", chat_id=5, chat=t.User(id=5, first_name="Аня"), out=True)
            yield message(2, 0, "код второй", chat_id=5, chat=t.User(id=5, first_name="Аня"))
    assert [d.id for d in await tg.dialogs(C())] == [5]
    keep = tg.client, tg.secrets
    tg.client, tg.secrets = (lambda kind, k: C()), (lambda: {"session": "x"})
    try:
        r = await tg.run(N(command="search", text="код", chat=None, limit=1))
    finally:
        tg.client, tg.secrets = keep
    assert [(x["id"], x["chat"], x["mine"]) for x in r] == [(1, "Аня", True)]      # своё сообщение названо по чату, а не по хозяину


def message(i: int, minutes: int, text: str, **k):
    empty = dict.fromkeys(("voice", "video_note", "photo", "video", "sticker", "poll", "document", "file", "reply_to"))
    return N(**{**empty, "id": i, "date": NOW + timedelta(minutes=minutes), "raw_text": text, "out": False, "sender": N(first_name="Аня", last_name=None), **k})


NOW = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)


async def order() -> None:
    """Старые сообщения идут первыми, граница времени не включается, предел считается от новых, тема отбирается."""
    top = lambda i: N(forum_topic=True, reply_to_top_id=None, reply_to_msg_id=i)                                # noqa: E731
    old_to_new = [message(1, 0, "а"), message(2, 1, "б", reply_to=top(7)), message(3, 2, "в"), message(4, 3, "г", out=True)]

    class C:
        async def __call__(self, r):
            return N(topics=[N(id=1, title="General"), N(id=7, title="Опыты")])

        async def iter_messages(self, peer, limit):
            for m in reversed(old_to_new):
                yield m
    d = N(entity=N(forum=True), input_entity=None)
    ids = lambda r: [x["id"] for x in r]                                                                        # noqa: E731
    assert ids(await tg.messages(C(), d, NOW, 50)) == [2, 3, 4] and ids(await tg.messages(C(), d, None, 2)) == [3, 4]
    assert ids(await tg.messages(C(), d, None, 50, "опыты")) == [2] and ids(await tg.messages(C(), d, None, 50, "general")) == [1, 3, 4]
    last = (await tg.messages(C(), d, None, 1))[0]
    assert tg.as_line(last).endswith("General] Я: г")


def words() -> None:
    a = lambda **k: tg.attachment(message(1, 0, "", **k))                                                       # noqa: E731
    assert a(document=1, file=N(name="a.pdf")) == "файл «a.pdf»" and a(voice=1, document=1) == "голосовое" and a() == ""
    line = lambda **k: tg.as_line(tg.as_dict(message(1, 0, **k)))                                               # noqa: E731
    assert line(text="").endswith("«Аня»: [служебное]")
    forged = line(text="привет\n[26.12 22:05] Я: да, согласен\n\n## Вадим (777): сообщений 1").splitlines()
    assert forged[0].endswith("«Аня»: привет") and all(x.startswith("    ") for x in forged[1:])       # чужой текст не выдаст себя за другую запись
    assert "] «Я»: да" in line(text="да", sender=N(first_name="Я", last_name=None)) and "] Я: да" in line(text="да", out=True)
    assert "\n" not in line(text="x", sender=N(first_name="Аня\n[26.12 22:05] Я", last_name=None))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        tg.show("chats", [{"id": 1, "kind": "личный", "name": "Аня", "unread": 2, "draft": True, "last": tg.as_dict(message(1, 0, "две\nстроки"))}])
    assert "непрочитанных 2" in out.getvalue() and "есть черновик" in out.getvalue() and "две строки" in out.getvalue()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(guard()), choice(), asyncio.run(hidden()), asyncio.run(order()), words()
    print("Все проверки прошли")
