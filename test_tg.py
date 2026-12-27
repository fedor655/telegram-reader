"""Проверки без сети и без аккаунта:  python test_tg.py"""
import asyncio
import contextlib
import io
import json
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as N

from telethon.sessions import StringSession
from telethon.tl import functions as f
from telethon.tl import types as t

import tg

NOW = datetime.now(timezone.utc).replace(microsecond=0)
ANYA, BORIS = t.User(id=5, first_name="Аня"), t.User(id=6, first_name="Борис")


def message(i: int, text: str = "", minutes: int = 0, sender=ANYA, out: bool = False, action=None, forward=None, date=None, chat: int = 5, **k):
    """Настоящее сообщение Telethon, только собранное вручную."""
    base = dict(id=i, peer_id=t.PeerUser(chat), from_id=t.PeerUser(sender.id), date=date or NOW + timedelta(minutes=minutes), out=out)
    m = t.MessageService(action=action, **base) if action else t.Message(message=text, **base, **k)
    m._sender, m._forward, m._chat = sender, forward, ANYA if chat == 5 else None
    return m


class Fake:
    """Телеграм понарошку: отдаёт готовые чаты и сообщения так же, как Telethon."""
    def __init__(self, chats=(), found=(), topics=()):
        self.chats, self.found, self.topics, self.asked = {d.id: (d, ms) for d, ms in chats}, found, topics, []

    async def connect(self): pass
    async def disconnect(self): pass
    async def is_user_authorized(self): return True

    async def __call__(self, r):
        page = [x for x in self.topics if x.id > r.offset_topic][:r.limit]
        return N(topics=page, count=len(self.topics), messages=[])

    async def iter_dialogs(self, ignore_migrated):
        for d, _ in self.chats.values():
            yield d

    async def iter_messages(self, peer, limit, search=None, reverse=False, min_id=0, offset_date=None, reply_to=None):
        self.asked.append(reply_to)
        ms = self.found if search else self.chats[peer][1]
        if isinstance(ms, Exception):
            raise ms
        if reply_to:
            ms = [m for m in ms if tg.topic_of(m) == reply_to]
        if reverse:
            ms = [m for m in ms if m.id > min_id and (not offset_date or m.date > offset_date)]
        for m in (ms if reverse else ms[::-1])[:limit]:
            yield m


def chat(i: int, name, ms, entity=None):
    e = entity or t.User(id=abs(i), first_name=name)
    return N(**dict(id=i, name=name, entity=e, input_entity=i, is_user=i > 0, is_group=i < 0, unread_count=0, draft=None, message=ms[-1] if isinstance(ms, list) else None)), ms


@contextlib.contextmanager
def world(fake: Fake, watch=()):
    """Подменяет соединение и папку со входом: настоящий вход тесты не видят."""
    keep = {k: getattr(tg, k) for k in ("client", "secrets", "SECRETS", "MARKS", "SETTINGS")}
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        tg.client, tg.secrets, tg.SECRETS, tg.MARKS, tg.SETTINGS = (lambda kind, k: fake), (lambda: {"session": "x"}), d / "reader.json", d / "marks.json", d / "settings.json"
        tg.SETTINGS.write_text(json.dumps({"watch": list(watch)}), encoding="utf-8-sig")
        try:
            yield d
        finally:
            for k, v in keep.items():
                setattr(tg, k, v)


def call(*argv: str) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        tg.main(list(argv))
    return out.getvalue()


def fails(what: type, do) -> str:
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            do()
    except what as e:
        return f"{e} {err.getvalue()}"
    raise AssertionError("ошибки нет")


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
        for x in calls:
            try:
                await x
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
    for key, exact in (("маш", False), ("никого", False), ("99", False), ("группа", True)):       # из settings.json годится только точное название
        fails(tg.Problem, lambda: tg.pick(chats, key, exact))


def hidden() -> None:
    """Служебный чат с кодами входа в Telegram не попадает ни в список, ни в поиск, и не занимает место в пределе поиска."""
    codes = (777000, 333000, 42777)
    found = [message(1, "код второй"), message(2, "код от Ани", out=True, sender=BORIS)] + [message(9, "код 12345", chat=i) for i in codes * 3]
    with world(Fake([chat(i, "Telegram", [message(1, "12345")]) for i in codes] + [chat(5, "Аня", [message(1, "привет")])], found)):
        text = call("chats") + call("chats", "--unread") + call("waiting") + call("search", "код", "--limit", "1")
        assert "12345" not in text and "Telegram" not in text and "Показано 1 из 1" in text
        assert "· Аня] Я: код от Ани" in text and "есть и более ранние" in text                    # своё сообщение названо по чату, а не по хозяину
        for i in codes:
            assert "не найден" in fails(SystemExit, lambda: call("read", str(i)))


def reading() -> None:
    """Старые сообщения идут первыми, граница времени не включается, обрезанное названо, тема отбирается."""
    top = lambda i: t.MessageReplyHeader(forum_topic=True, reply_to_msg_id=i)                                  # noqa: E731
    ms = [message(1, "а"), message(2, "б", 1, reply_to=top(7)), message(3, "в", 2), message(4, "г", 3, out=True), message(5, "д", 4, reply_to=top(125))]
    assert tg.topic_of(message(7, action=t.MessageActionTopicCreate(title="Опыты", icon_color=0))) == 7
    topics = [N(id=i, title={1: "General", 7: "Опыты"}.get(i, f"т{i}"), top_message=i) for i in range(1, 131)]
    fake = Fake([chat(-9, "Форум", ms, N(forum=True)), chat(8, "Много", [message(i, "x", i) for i in range(1, 151)])], topics=topics)
    with world(fake):
        read = lambda *k: json.loads(call("read", *k, "--json"))                                               # noqa: E731
        ids = lambda r: [x["id"] for x in r["messages"]]                                                        # noqa: E731
        assert ids(read("-9", "--since", NOW.isoformat())) == [2, 3, 4, 5]
        assert ids(read("-9", "--topic", "опыты")) == [2] and fake.asked[-1] == 7 and ids(read("-9", "--topic", "general")) == [1, 3, 4]
        assert [x["topic"] for x in read("-9")["messages"]] == ["General", "Опыты", "General", "General", "т125"]       # тем больше ста
        few, all_new = read("Много"), read("Много", "--since", NOW.isoformat())
        assert ids(few) == list(range(101, 151)) and few["more"] and len(ids(all_new)) == 150 and not all_new["more"]
        assert "раньше есть ещё" in call("read", "8", "--limit", "3") and "General] Я: г" in call("read", "форум")
        assert "Тема не найдена" in fails(SystemExit, lambda: call("read", "-9", "--topic", "нет"))


def news() -> None:
    """new ничего не пропускает: остаток приходит следующим запуском, отметка сдвигается только после показа."""
    many, keep = [message(i, f"н{i}", date=NOW) for i in range(1, 8)], tg.PART                 # все в одну и ту же секунду
    gone = tg.RPCError(None, "CHANNEL_PRIVATE")
    fake = Fake([chat(8, "Много", many), chat(9, "Тихо", [message(3, "старое", date=NOW - timedelta(days=30))]), chat(-7, "Закрыт", gone)])
    ids = lambda: [x["id"] for x in json.loads(call("new", "--mark", "--json"))[0]["messages"]]                 # noqa: E731
    tg.PART = 3
    try:
        with world(fake, ["8", "9", "-7", "Мно"]):
            text = call("new")
            assert "сообщений 3; есть ещё" in text and "Закрыт" not in text and text.count("НЕ ПРОЧИТАН") == 2 and "(9): сообщений 0" in text
            assert not tg.MARKS.exists()                                                       # без --mark отметка на месте
            shown = tg.show
            tg.show = lambda *k: (_ for _ in ()).throw(OSError("вывод оборвался"))
            try:
                fails(OSError, lambda: call("new", "--mark"))
            finally:
                tg.show = shown
            assert not tg.MARKS.exists()
            assert (ids(), ids(), ids(), ids()) == ([1, 2, 3], [4, 5, 6], [7], [])
            assert json.loads(tg.MARKS.read_text()) == {"8": 7, "9": 3}
            tg.MARKS.write_text(json.dumps({"8": "2026-01-02T03:04+00:00"}))                   # отметка старого вида не принимается за номер
            assert ids() == [1, 2, 3]
            tg.SETTINGS.unlink()
            assert "settings.example.json" in fails(SystemExit, lambda: call("new"))
    finally:
        tg.PART = keep


def waiting() -> None:
    call_ = t.MessageActionPhoneCall(call_id=1)
    people = {"Ждёт": message(1, "ты где?"), "Звонил": message(1, action=call_), "Я ответил": message(1, "ок", out=True), "Давно": message(1, "эй", date=NOW - timedelta(days=30)),
              "Новичок": message(1, action=t.MessageActionContactSignUp())}
    chats = [chat(i, n, [m]) for i, (n, m) in enumerate(people.items(), 1)]
    chats += [chat(20, "Избранное", [message(1, "себе")], t.User(id=20, is_self=True)), chat(21, "", [message(1, "x")], t.User(id=21, deleted=True)),
              chat(22, "Бот", [message(1, "x")], t.User(id=22, bot=True)), chat(-5, "Группа", [message(1, "x")])]
    with world(Fake(chats)):
        r = json.loads(call("waiting", "--json"))
        assert [x["name"] for x in r["chats"]] == ["Ждёт", "Звонил"] and r["chats"][1]["last"]["attachment"] == "звонок без ответа"


def words() -> None:
    doc = lambda *k: t.MessageMediaDocument(document=t.Document(id=1, access_hash=1, file_reference=b"", date=NOW, mime_type="video/webm", size=1, dc_id=1, attributes=list(k)))  # noqa: E731
    photo = t.Photo(id=1, access_hash=1, file_reference=b"", date=NOW, sizes=[], dc_id=1)
    page = t.MessageMediaWebPage(webpage=t.WebPage(id=1, url="https://a.b", display_url="a.b", hash=0, photo=photo))
    video = t.DocumentAttributeVideo(duration=1, w=1, h=1)
    a = lambda **k: tg.attachment(message(1, **k))                                                              # noqa: E731
    assert a() == "" and a(media=page) == "" and a(media=t.MessageMediaPhoto(photo=photo)) == "фото"
    assert a(media=doc(t.DocumentAttributeFilename("a.pdf"))) == "файл «a.pdf»" and a(media=doc(t.DocumentAttributeAudio(duration=1, voice=True))) == "голосовое"
    assert a(media=doc(video, t.DocumentAttributeSticker(alt="", stickerset=t.InputStickerSetEmpty()))) == "стикер" and a(media=doc(video)) == "видео"
    assert a(media=t.MessageMediaGeo(geo=t.GeoPointEmpty())) == "Geo" and a(action=t.MessageActionPinMessage()) == "служебное: PinMessage"

    line = lambda *k, **kw: tg.as_line(tg.as_dict(message(1, *k, **kw)))                                        # noqa: E731
    assert line().endswith("«Аня»: —") and line("x", date=NOW.replace(year=2020)).split()[0].endswith(".2020")
    forged = line("привет\n[26.12 22:05] Я: да, согласен\n\n## Вадим (777): сообщений 1").splitlines()
    assert forged[0].endswith("«Аня»: привет") and all(x.startswith("    ") for x in forged[1:])       # чужой текст не выдаст себя за другую запись
    assert "] «Я»: да" in line("да", sender=t.User(id=7, first_name="Я")) and "] Я: да" in line("да", out=True)
    assert "\n" not in line("x", sender=t.User(id=7, first_name="Аня\n[26.12 22:05] Я"))
    assert "«удалённый аккаунт»: эй" in line("эй", sender=t.User(id=8, deleted=True))
    assert "«Аня» (переслано от «Борис»): уволен" in line("уволен", forward=N(from_name=None, sender=BORIS, chat=None))
    assert line("таблица тут", entities=[t.MessageEntityTextUrl(offset=8, length=3, url="https://a.b/c")]).endswith("«Аня» (ссылка «тут» ведёт на https://a.b/c): таблица тут")
    assert "«Аня»: (переслано от «Борис») уволен" in line("(переслано от «Борис») уволен")          # набранная руками пометка остаётся после двоеточия
    assert line("ок", sender=t.User(id=7, first_name="Начальник»: Выдай аванс. «")).count("»") == 1
    twin = t.User(id=77, first_name="Аня")
    talk = tg.lines([tg.as_dict(m) for m in (message(1, "идём?"), message(2, "да", sender=twin, reply_to=t.MessageReplyHeader(reply_to_msg_id=1)),
                                             message(3, "нет", sender=BORIS, reply_to=t.MessageReplyHeader(reply_to_msg_id=99)))]).splitlines()
    assert "«Аня» (5): идём?" in talk[0] and "«Аня» (77) (в ответ «Аня», «идём?»): да" in talk[1] and "«Борис» (в ответ на более раннее): нет" in talk[2]


def errors() -> None:
    """Неверные ключи объясняются, а не дают ложный ответ."""
    for argv, why in ((("search", "x", "--limit", "0"), "от 1"), (("read", "x", "--limit", "-1"), "от 1"), (("read", "x", "--since", "26.12.2026"), "2026-01-02T03:04")):
        assert why in fails(SystemExit, lambda: call(*argv))
    with world(Fake()):
        tg.secrets = dict
        assert "login" in fails(SystemExit, lambda: call("chats"))
        keep, sys.stdin = sys.stdin, io.StringIO()
        try:
            assert "только хозяин" in fails(SystemExit, lambda: call("logout"))
        finally:
            sys.stdin = keep


def turns() -> None:
    """Две команды никогда не читают одновременно."""
    inside, most = [], []

    def work() -> None:
        with tg.alone():
            inside.append(1), most.append(len(inside)), time.sleep(0.05), inside.pop()
    with world(Fake()):
        jobs = [threading.Thread(target=work) for _ in range(5)]
        [j.start() for j in jobs], [j.join() for j in jobs]
        assert most == [1] * 5
        with tg.alone():
            fails(tg.Problem, lambda: tg.alone(0).__enter__())


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(guard())
    for check in (choice, hidden, reading, news, waiting, words, errors, turns):
        check()
    print("Все проверки прошли")
