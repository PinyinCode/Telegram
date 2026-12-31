"""Smart Học Tập: xem tài liệu từ các nhóm Telegram được bố mẹ chọn (đăng nhập tài khoản Telegram).
Python 3.8+, telethon và pywebview. Giao diện chạy tại 127.0.0.1 (chỉ máy này).
Bấm X hoặc thu nhỏ: hiện nút nổi ở góc màn hình, ứng dụng vẫn nhận tin; muốn tắt hẳn thì bấm "Thoát"."""
import asyncio
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote

if getattr(sys, "frozen", False) and os.environ.get("LOCALAPPDATA"):
    # bản cài đặt: dữ liệu để riêng, cập nhật hay cài lại không bị mất
    BASE = Path(os.environ["LOCALAPPDATA"]) / "GocHocTap"
    BASE.mkdir(parents=True, exist_ok=True)
else:
    BASE = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
CONFIG, HISTORY, FILES = BASE / "config.json", BASE / "history.jsonl", BASE / "tai_lieu"
PORT = int(os.environ.get("TV_PORT", 8765))
URL = f"http://127.0.0.1:{PORT}/"
VERSION = "3.19"  # tăng số này mỗi lần phát hành bản mới
SETUP = "SmartHocTap-Setup.exe"
GREETING = "Chúc chị Ngọc học tốt!"  # lời chúc mặc định, bố mẹ sửa được
REPO = "PinyinCode/Telegram"  # kho GitHub chứa bản cập nhật
SESSION = BASE / "telegram.session"  # ai có tệp này là vào được tài khoản
FAST_CHECK = 3  # giây giữa hai lần hỏi tin mới
LIMIT = 100 * 1024 * 1024  # không tự tải tệp lớn hơn mức này
# Chỉ tải/mở các loại tệp học tập, không bao giờ mở chương trình
SAFE = set(".pdf .doc .docx .xls .xlsx .ppt .pptx .odt .ods .odp .txt .csv .rtf .epub "
           ".jpg .jpeg .png .gif .webp .mp3 .m4a .ogg .oga .wav .mp4 .mov .webm".split())

lock = threading.RLock()
config, messages, groups = {}, {}, {}
READ = BASE / "da_doc.json"
SHOTS = BASE / "bai_lam"  # ảnh chụp bài làm
seen_keys = set()
state = {"status": "Đang kết nối", "seen": time.time(), "rev": 0, "update": None, "note": "", "shot": None}
tg = {"client": None, "loop": None, "wake": None, "lock": None, "login": None, "delete_handler": None, "delete_chats": (), "sync_lock": None, "reconciling": False}
app = {"window": None, "mini": None, "minimized": False, "hidden": False, "quitting": False, "full": False, "opened": 0}


def changed_data():
    state["rev"] += 1


def save_config():
    with lock:
        changed_data()
        CONFIG.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")


def mark_read(keys, read=True):
    with lock:
        seen_keys.update(keys) if read else seen_keys.difference_update(keys)
        READ.write_text(json.dumps(sorted(seen_keys)), encoding="utf-8")
        changed_data()


def load():
    if READ.exists():
        seen_keys.update(json.loads(READ.read_text(encoding="utf-8")))
    if CONFIG.exists():
        config.update(json.loads(CONFIG.read_text(encoding="utf-8")))
    # bỏ cài đặt bot của bản cũ (giữ lại nhóm đã chọn và tin nhắn)
    if "chat_id" in config:
        config["chats"] = [config.pop("chat_id")]
    for old in ("token", "tokens", "last_online", "gap"):
        config.pop(old, None)
    if HISTORY.exists():
        lines = HISTORY.read_text(encoding="utf-8").splitlines()
        for n, line in enumerate(lines):
            try:
                m = json.loads(line)
                m.setdefault("id", -n - 1)
                messages[f"{m['chat_id']}:{m['id']}"] = m
                groups[str(m["chat_id"])] = m["group"]
            except (ValueError, KeyError):
                pass
        if len(lines) > len(messages) * 1.2 + 50:
            write_history()


def parse(msg, chat_id, title, sender):
    """Đổi một tin Telethon thành bản ghi của ứng dụng, hoặc None nếu bỏ qua."""
    if getattr(msg, "action", None) or getattr(msg, "sticker", None):
        return None
    text = msg.raw_text or ""
    media = type(msg.media).__name__
    kind, name = "text", None
    if media == "MessageMediaPhoto":
        kind, name = "image", "anh.jpg"
    elif media == "MessageMediaDocument" and msg.file:
        for attr, k, default in (("voice", "media", "ghi_am.ogg"), ("video_note", "media", "video.mp4"),
                                 ("video", "media", "video.mp4"), ("audio", "media", "nhac.mp3")):
            if getattr(msg, attr, None):
                kind, name = k, msg.file.name or default
                break
        else:
            kind, name = "doc", msg.file.name or "tai_lieu" + (msg.file.ext or "")
    if not text and not name:
        return None
    out = {"id": msg.id, "chat_id": chat_id, "group": title, "sender": sender,
           "text": text, "time": int(msg.date.timestamp()), "kind": kind,
           "edited": bool(msg.edit_date)}
    if name:
        out.update(media=True, name=name, size=(msg.file.size if msg.file else 0) or 0)
    return out


def local_path(m):
    """Đường dẫn an toàn trên máy cho tệp đính kèm, hoặc None nếu không được phép."""
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", m.get("name", "")).strip(" .")
    stem, ext = os.path.splitext(name)
    if not (m.get("media") or m.get("file_id")) or ext.lower() not in SAFE:
        return None
    return FILES / f"{abs(m['chat_id'])}_{abs(m['id'])}_{stem[:80]}{ext}"


async def get_client():
    """Kết nối Telegram, dùng lại kết nối đang có."""
    from telethon import TelegramClient
    async with tg["lock"]:
        if tg["client"] is None:
            tg["client"] = TelegramClient(str(SESSION.with_suffix("")), int(config["api_id"]),
                                          config["api_hash"], receive_updates=True)
        if not tg["client"].is_connected():
            await tg["client"].connect()
        return tg["client"]


async def fetch(m, msg=None):
    """Tải tệp đính kèm về máy, trả về đường dẫn hoặc None."""
    path = local_path(m)
    if not path or m.get("size", 0) > LIMIT:
        return None
    if path.exists():
        return path
    if m["chat_id"] not in config.get("chats", []):
        return None
    part = path.with_name(f"{path.name}.{secrets.token_hex(4)}.part")
    try:
        client = await get_client()
        msg = msg or await client.get_messages(m["chat_id"], ids=m["id"])
        FILES.mkdir(exist_ok=True)
        if not msg or not await client.download_media(msg, file=str(part)):
            return None
        part.replace(path)
        changed_data()
    except Exception:
        return None
    finally:
        if part.exists():
            part.unlink()
    return path


def save_copy(path, name):
    """Chép tệp ra thư mục Tải xuống, không ghi đè tệp đã có."""
    folder = Path.home() / "Downloads"
    folder.mkdir(exist_ok=True)
    stem, ext = os.path.splitext(re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" ."))
    ext = path.suffix  # đuôi đã được kiểm tra an toàn
    target, n = folder / f"{stem[:80]}{ext}", 1
    while target.exists():
        target, n = folder / f"{stem[:80]} ({n}){ext}", n + 1
    shutil.copyfile(path, target)
    return target


def run(coro):
    """Chạy một việc Telegram từ luồng giao diện và chờ kết quả."""
    return asyncio.run_coroutine_threadsafe(coro, tg["loop"]).result(120)


def write_history():
    temp = HISTORY.with_suffix(".tmp")
    temp.write_text("".join(json.dumps(m, ensure_ascii=False) + "\n" for m in messages.values()),
                    encoding="utf-8")
    temp.replace(HISTORY)


def newer(version):
    number = lambda v: tuple(int(x) for x in v.split("."))
    return number(version) > number(VERSION)


def fetch_url(name):
    """Mở một tệp trong bản phát hành mới nhất trên GitHub (chỉ HTTPS)."""
    url = f"https://github.com/{config.get('repo', REPO)}/releases/latest/download/{name}"
    res = urllib.request.urlopen(url, timeout=60)
    if not res.geturl().startswith("https://"):
        raise ValueError("Địa chỉ không an toàn")
    return res


def check_update():
    """Trả về (phiên bản, sha256) nếu có bản mới."""
    with fetch_url("version.json") as res:
        info = json.loads(res.read(10000).decode("utf-8-sig"))
    found = (info["version"], info["sha256"].lower()) if newer(info["version"]) else None
    state["update"] = found[0] if found else None
    return found


def install_update(found):
    """Tải bộ cài, đối chiếu sha256 rồi cài ngầm. Bộ cài tự mở lại ứng dụng."""
    version, expected = found
    if os.name != "nt" or not getattr(sys, "frozen", False):
        raise RuntimeError("Chỉ cập nhật được bản đã cài trên Windows")
    path = BASE / "cap_nhat" / SETUP
    path.parent.mkdir(exist_ok=True)
    digest = hashlib.sha256()
    with fetch_url(SETUP) as res, path.open("wb") as f:
        total, done, shown = int(res.headers.get("Content-Length") or 0), 0, -1
        while block := res.read(1 << 16):
            digest.update(block)
            f.write(block)
            done += len(block)
            if total and (percent := done * 100 // total) // 5 != shown:
                shown = percent // 5
                state["note"] = f"Đang tải bản mới... {percent}%"
    if digest.hexdigest() != expected:
        path.unlink()
        raise ValueError("Tệp tải về không khớp mã kiểm tra")
    with lock:
        config["tried"] = version  # không tự cài lại mãi nếu bản này bị lỗi
        save_config()
    state["note"] = "Đang cài đặt, ứng dụng sẽ tự mở lại..."
    subprocess.Popen([str(path), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
                      "/BG=--background" if app["hidden"] else "/BG="],
                     env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"))


updating = threading.Lock()


def update(manual=False, install=False):
    """Kiểm tra bản mới. Cài khi được bấm, hoặc tự cài lúc cửa sổ đang ẩn."""
    if not config.get("repo", REPO):
        state["note"] = "Chưa đặt nguồn cập nhật (bố mẹ vào Cài đặt nhóm)." if manual else ""
        return
    if not updating.acquire(blocking=False):
        return
    try:
        if manual:
            state["note"] = "Đang kiểm tra cập nhật..."
        found = check_update()
        if found and (install or (not manual and app["hidden"] and config.get("tried") != found[0])):
            state["note"] = "Đang tải bản mới..."
            install_update(found)
        elif manual:
            state["note"] = f"Có bản mới {found[0]}." if found else "Đang dùng bản mới nhất."
    except urllib.error.HTTPError as e:
        state["note"] = ("Không tìm thấy bản phát hành trên GitHub." if e.code == 404
                         else f"GitHub báo lỗi {e.code}.") if manual else ""
    except Exception as e:
        state["note"] = f"Chưa cập nhật được: {e}" if manual else ""
    finally:
        updating.release()


def update_loop():
    time.sleep(20)
    while True:
        update()
        time.sleep(3 * 3600)


def delete(ids):
    """Xoá tin và tệp đã tải trên máy này (tin trên Telegram vẫn còn)."""
    with lock:
        gone = set(config.get("deleted", []))
        for key in ids:
            m = messages.pop(key, None)
            if not m:
                continue
            gone.add(key)  # để tin không hiện lại khi người gửi sửa nó
            path = local_path(m)
            if path:
                try:
                    path.unlink()
                except OSError:
                    pass  # chưa tải, hoặc tệp đang được mở
        config["deleted"] = sorted(gone)
        save_config()
        write_history()


def remove_remote_messages(chat, ids):
    """Đồng bộ tin đã bị xoá trên Telegram khỏi lịch sử và tệp cục bộ."""
    keys = [f"{chat}:{int(mid)}" for mid in ids]
    removed = False
    with lock:
        for key in keys:
            m = messages.pop(key, None)
            if not m:
                continue
            removed = True
            seen_keys.discard(key)
            path = local_path(m)
            if path:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        if removed:
            READ.write_text(json.dumps(sorted(seen_keys)), encoding="utf-8")
            write_history()
            changed_data()
    return removed


async def register_delete_updates(client):
    """Nhận cập nhật xoá tin realtime cho các nhóm đang được chọn."""
    from telethon import events
    chats = tuple(sorted(int(x) for x in config.get("chats", [])))
    if tg.get("delete_chats") == chats and tg.get("delete_handler"):
        return

    old = tg.get("delete_handler")
    if old:
        try:
            client.remove_event_handler(old)
        except Exception:
            pass

    if not chats:
        tg.update(delete_handler=None, delete_chats=())
        return

    async def on_deleted(event):
        chat = event.chat_id
        if chat is not None and int(chat) in chats:
            remove_remote_messages(int(chat), event.deleted_ids)

    handler = on_deleted
    client.add_event_handler(handler, events.MessageDeleted(chats=list(chats)))
    tg.update(delete_handler=handler, delete_chats=chats)


async def register_message_updates(client):
    """Đăng ký nhận tin mới và tin chỉnh sửa ngay qua Telegram updates."""
    from telethon import events
    chats = tuple(sorted(int(x) for x in config.get("chats", [])))
    if tg.get("message_chats") == chats and tg.get("message_handlers"):
        return

    for handler in tg.get("message_handlers", []):
        try:
            client.remove_event_handler(handler)
        except Exception:
            pass
    tg["message_handlers"] = []
    tg["message_chats"] = chats
    if not chats:
        return

    async def on_message(event):
        chat = event.chat_id
        if chat is None or int(chat) not in chats:
            return
        msg = event.message
        try:
            from telethon.utils import get_display_name
            sender = get_display_name(msg.sender) if msg.sender else msg.post_author or "Thành viên"
        except Exception:
            sender = msg.post_author or "Thành viên"
        item = parse(msg, int(chat), groups.get(str(chat), "Nhóm"), sender)
        if not item:
            return
        result = store(item)
        if result == "new":
            notify()
        if item.get("media"):
            asyncio.create_task(fetch(item, msg))

    new_handler = on_message
    edit_handler = on_message
    client.add_event_handler(new_handler, events.NewMessage(chats=list(chats)))
    client.add_event_handler(edit_handler, events.MessageEdited(chats=list(chats)))
    tg["message_handlers"] = [new_handler, edit_handler]

def store(m):
    """Lưu một tin. Trả về "new", "edited" hoặc None nếu không có gì đổi."""
    key = f"{m['chat_id']}:{m['id']}"
    with lock:
        if m["chat_id"] not in config.get("chats", []) or key in config.get("deleted", []):
            return None
        old = messages.get(key)
        if old and (old["text"], old.get("name")) == (m["text"], m.get("name")):
            if old.get("media") or "name" not in m:
                return None
        # nhóm thường: mã tin của bot cũ khác mã tin của tài khoản, tránh hiện hai lần
        twin = None if old else next(
            (k for k, o in messages.items() if "bot" in o and o["chat_id"] == m["chat_id"]
             and (o["time"], o["text"]) == (m["time"], m["text"])), None)
        if twin:
            if twin in seen_keys:
                mark_read([key])
            messages.pop(twin)
        messages[key] = m
        changed = old and (old["text"], old.get("name")) != (m["text"], m.get("name"))
        if changed:
            mark_read([key], False)  # nội dung đổi: báo lại
        with HISTORY.open("a", encoding="utf-8") as f:
            f.write(json.dumps(m, ensure_ascii=False) + "\n")
        changed_data()
    return "edited" if changed else None if old or twin else "new"


async def sync(client, chat):
    """Lấy mọi tin mới của một nhóm đã chọn, kể cả tin gửi lúc ứng dụng tắt."""
    from telethon.utils import get_display_name
    last = config.get("last_id", {}).get(str(chat))
    if last is None and chat <= -10**12:  # nhóm lớn: tiếp tục từ lịch sử đã có
        last = max((m["id"] for m in messages.values() if m["chat_id"] == chat), default=None)
    # Luôn tải 100 tin gần nhất để phát hiện tin bị xoá khi PC mất kết nối.
    found = {x.id: x for x in await client.get_messages(chat, limit=100)}
    if last:
        async for x in client.iter_messages(chat, min_id=last, reverse=True):
            found[x.id] = x

    # Tin cục bộ nằm trong cửa sổ đã kiểm tra nhưng không còn trên Telegram: gỡ khỏi PC.
    if found:
        low, high = min(found), max(found)
        with lock:
            stale = [m["id"] for m in messages.values()
                     if m["chat_id"] == chat and low <= m["id"] <= high and m["id"] not in found]
        if stale:
            remove_remote_messages(chat, stale)

    title = groups.get(str(chat), "Nhóm")
    pending, popup = [], False
    for x in sorted(found.values(), key=lambda x: x.id):
        sender = get_display_name(x.sender) if x.sender else ""
        m = parse(x, chat, title, sender or x.post_author or title)
        if m:
            popup |= store(m) == "new"
            if f"{chat}:{x.id}" in messages and m.get("media"):
                pending.append((m, x))
    with lock:
        if found:
            config.setdefault("last_id", {})
            newest = max(max(found), last or 0)
            if config["last_id"].get(str(chat)) != newest:
                config["last_id"][str(chat)] = newest
                save_config()
    if popup:
        notify()
    for m, x in pending:
        await fetch(m, x)


async def pull_new(client, chat):
    """Hỏi nhanh các tin mới hơn mốc đã đồng bộ, phòng khi Telegram đẩy cập nhật trễ."""
    from telethon.utils import get_display_name
    last = config.get("last_id", {}).get(str(chat))
    if not last:  # chưa có mốc: để sync() lo lần đầu
        return
    popup, pending = False, []
    for x in reversed(list(await client.get_messages(chat, min_id=last, limit=30))):
        sender = get_display_name(x.sender) if x.sender else ""
        title = groups.get(str(chat), "Nhóm")
        m = parse(x, chat, title, sender or x.post_author or title)
        if m and store(m) == "new":
            popup = True
            if m.get("media"):
                pending.append((m, x))
    if popup:
        notify()  # báo trước, tải tệp sau
    for m, x in pending:
        asyncio.create_task(fetch(m, x))
    # không ghi last_id ở đây: sync() vẫn quét đủ để không sót tin


async def fast_loop():
    """Cứ 3 giây kiểm tra tin mới của các nhóm đã chọn."""
    while not app["quitting"]:
        delay = FAST_CHECK
        client = tg["client"]
        if config.get("logged_in") and client and client.is_connected():
            try:
                for chat in list(config.get("chats", [])):
                    if tg.get("reconciling"):
                        break
                    async with tg["sync_lock"]:
                        await pull_new(client, chat)
            except Exception:
                delay = 30  # mất mạng hoặc Telegram yêu cầu chờ: giãn ra
        await asyncio.sleep(delay)


async def reconcile_all():
    """Đối chiếu toàn bộ lịch sử các nhóm đã chọn với Telegram (Telegram là nguồn chuẩn)."""
    client = await get_client()
    if not await client.is_user_authorized():
        raise RuntimeError("Tài khoản Telegram chưa đăng nhập.")
    chats = list(config.get("chats", []))
    if not chats:
        raise RuntimeError("Chưa chọn nhóm Telegram.")

    checked = restored = removed = edited = 0
    async with tg["sync_lock"]:
        tg["reconciling"] = True
        try:
            for index, chat in enumerate(chats, 1):
                title = groups.get(str(chat), "Nhóm")
                state["status"] = f"Đang đối chiếu {index}/{len(chats)}: {title}"
                changed_data()

                # Bỏ dấu xoá cục bộ để tin còn trên Telegram có thể được khôi phục.
                prefix = f"{chat}:"
                with lock:
                    old_deleted = config.get("deleted", [])
                    config["deleted"] = [key for key in old_deleted if not str(key).startswith(prefix)]
                    if config["deleted"] != old_deleted:
                        save_config()

                remote_ids = set()
                pending = []
                from telethon.utils import get_display_name
                async for msg in client.iter_messages(chat):
                    remote_ids.add(msg.id)
                    checked += 1
                    sender = get_display_name(msg.sender) if msg.sender else ""
                    item = parse(msg, chat, title, sender or msg.post_author or title)
                    if item:
                        key = f"{chat}:{msg.id}"
                        result = store(item)
                        if result == "new":
                            restored += 1
                        elif result == "edited":
                            edited += 1
                        if key in messages and item.get("media"):
                            path = local_path(item)
                            if path and not path.exists() and item.get("size", 0) <= LIMIT:
                                pending.append((item, msg))
                    if checked % 100 == 0:
                        state["status"] = f"Đang đối chiếu {title}: {checked} tin..."
                        changed_data()

                # Telegram là nguồn chuẩn: gỡ khỏi PC tin không còn tồn tại trên Telegram.
                with lock:
                    stale = [m["id"] for m in messages.values()
                             if m["chat_id"] == chat and m["id"] not in remote_ids]
                if stale:
                    removed += len(stale)
                    remove_remote_messages(chat, stale)

                for item, msg in pending:
                    await fetch(item, msg)

                if remote_ids:
                    with lock:
                        config.setdefault("last_id", {})[str(chat)] = max(remote_ids)
                        save_config()

            state["status"] = "online"
            state["note"] = (f"Đối chiếu xong: {checked} tin đã kiểm tra, "
                             f"{restored} tin khôi phục, {edited} tin cập nhật, "
                             f"{removed} tin đã xoá khỏi PC theo Telegram.")
        finally:
            tg["reconciling"] = False
            changed_data()


def manual_reconcile():
    """Chạy đối chiếu từ luồng HTTP mà không chặn giao diện."""
    try:
        future = asyncio.run_coroutine_threadsafe(reconcile_all(), tg["loop"])
        future.result(3600)
    except Exception as e:
        tg["reconciling"] = False
        state["status"] = "Không đối chiếu được Telegram"
        state["note"] = f"Đối chiếu thất bại: {type(e).__name__}: {e}"
        changed_data()


async def load_groups(client):
    """Danh sách tên nhóm của tài khoản (chỉ tên, không đọc tin)."""
    found = {}
    async for d in client.iter_dialogs():
        if d.is_group and not getattr(d.entity, "migrated_to", None):
            found[str(d.id)] = d.name
    if any(groups.get(k) != v for k, v in found.items()):
        groups.update(found)
        changed_data()
    return found


async def worker():
    """Nhận tin realtime; quét dự phòng mỗi 60 giây để bù khi mất kết nối."""
    listed = False
    while not app["quitting"]:
        tg["wake"].clear()
        if config.get("logged_in"):
            try:
                client = await get_client()
                await register_delete_updates(client)
                await register_message_updates(client)
                if not await client.is_user_authorized():
                    config["logged_in"] = False
                    save_config()
                else:
                    if not listed:
                        await load_groups(client)
                        listed = True
                    failed = []
                    for chat in list(config.get("chats", [])):
                        try:
                            async with tg["sync_lock"]:
                                if tg.get("reconciling"):
                                    break
                                await sync(client, chat)
                        except (OSError, asyncio.TimeoutError):
                            raise
                        except Exception:
                            failed.append(groups.get(str(chat), str(chat)))
                    if not tg.get("reconciling"):
                        state["status"] = "Không đọc được: " + ", ".join(failed) if failed else "online"
            except ImportError:
                state["status"] = "Thiếu thư viện telethon"
            except Exception:
                state["status"] = "Mất mạng, đang thử lại"
        try:
            await asyncio.wait_for(tg["wake"].wait(), 60)
        except asyncio.TimeoutError:
            pass


def start_telegram():
    ready = threading.Event()

    async def main_loop():
        tg.update(loop=asyncio.get_running_loop(), wake=asyncio.Event(), lock=asyncio.Lock(), sync_lock=asyncio.Lock())
        ready.set()
        fast = asyncio.create_task(fast_loop())
        try:
            await worker()
        finally:
            fast.cancel()

    threading.Thread(target=lambda: asyncio.run(main_loop()), daemon=True).start()
    ready.wait()


def wake():
    tg["loop"].call_soon_threadsafe(tg["wake"].set)


def hash_pin(pin, salt):
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 100000).hex()


def pin_ok(pin):
    saved = config.get("pin")
    ok = bool(saved) and hmac.compare_digest(hash_pin(str(pin), saved[0]), saved[1])
    if saved and not ok:
        time.sleep(1)  # làm chậm việc đoán mã
    return ok


async def send_code(data):
    if tg["client"]:
        await tg["client"].disconnect()
        tg["client"] = None
    config.update(api_id=int(data["api_id"]), api_hash=data["api_hash"].strip())
    client = await get_client()
    phone = data["phone"].replace(" ", "")
    sent = await client.send_code_request(phone)
    tg["login"] = (phone, sent.phone_code_hash)


async def sign_in(data):
    from telethon.errors import SessionPasswordNeededError
    client = await get_client()
    try:
        if data.get("password"):
            await client.sign_in(password=data["password"])
        else:
            phone, code_hash = tg["login"]
            await client.sign_in(phone, data["code"].strip(), phone_code_hash=code_hash)
    except SessionPasswordNeededError:
        return False
    return True


async def list_groups():
    return await load_groups(await get_client())


async def log_out():
    client = await get_client()
    await client.log_out()
    tg["client"] = None


def toggle_fullscreen():
    try:  # Windows: gửi lệnh sang luồng giao diện để tránh treo cửa sổ
        from System import Action
        form = app["window"].native
        form.BeginInvoke(Action(form.toggle_fullscreen))
    except Exception:
        app["window"].toggle_fullscreen()


def show_window():
    """Hiện lại cửa sổ nếu đang ẩn hoặc thu nhỏ, và cất nút nổi."""
    window = app["window"]
    if not window:
        return
    if app["hidden"] or app["minimized"]:
        app["opened"] += 1  # giao diện sẽ kéo tới tin mới nhất
        window.show()
        if app["minimized"]:
            window.restore()
    app["hidden"] = app["minimized"] = False
    if app["mini"]:
        app["mini"].hide()


def place_mini():
    """Đưa nút nổi xuống góc dưới bên phải, ngay trên thanh tác vụ."""
    try:
        from System import Action
        from System.Drawing import Point
        from System.Windows.Forms import Screen
        form = app["mini"].native

        def move():
            area = Screen.PrimaryScreen.WorkingArea
            form.Location = Point(area.Right - form.Width - 12, area.Bottom - form.Height - 12)

        form.BeginInvoke(Action(move))
    except Exception:
        pass


def show_mini():
    if app["mini"] and not app["quitting"] and (app["hidden"] or app["minimized"]):
        app["mini"].show()
        place_mini()


def notify():
    """Có tin mới lúc cửa sổ đang cất: kêu một tiếng và hiện nút nổi."""
    if not app["mini"]:
        return show_window()
    if app["hidden"] or app["minimized"]:
        show_mini()
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONASTERISK)
        except ImportError:
            pass


def grab_screen(path):
    """Chụp màn hình đang có con trỏ chuột (Windows, dùng .NET có sẵn)."""
    import clr
    clr.AddReference("System.Drawing")
    clr.AddReference("System.Windows.Forms")
    from System.Drawing import Bitmap, Graphics
    from System.Drawing.Imaging import ImageFormat
    from System.Windows.Forms import Cursor, Screen
    area = Screen.FromPoint(Cursor.Position).Bounds
    bitmap = Bitmap(area.Width, area.Height)
    graphics = Graphics.FromImage(bitmap)
    try:
        graphics.CopyFromScreen(area.X, area.Y, 0, 0, bitmap.Size)
        bitmap.Save(str(path), ImageFormat.Png)
    finally:
        graphics.Dispose()
        bitmap.Dispose()


capturing = threading.Lock()


def capture():
    """Cất các cửa sổ của ứng dụng, chụp màn hình rồi mở khung xem trước."""
    if not capturing.acquire(blocking=False):
        return
    try:
        if app["mini"]:
            app["mini"].hide()
        if app["window"] and not app["minimized"]:
            app["window"].hide()
            app["hidden"] = True
        time.sleep(0.6)  # chờ cửa sổ biến mất hẳn
        SHOTS.mkdir(exist_ok=True)
        path = SHOTS / time.strftime("bai_%Y%m%d_%H%M%S.png")
        try:
            grab_screen(path)
            state.update(shot=path.name)
        except Exception:
            state.update(shot="")  # "" = chụp lỗi
        changed_data()
        show_window()
    finally:
        capturing.release()


async def send_work(chat, path, caption):
    """Gửi tin nhắn (kèm ảnh bài làm nếu có) vào một nhóm bố mẹ đã chọn."""
    client = await get_client()
    alias = config.get("aliases", {}).get(str(chat), "")
    if alias:  # tên gửi kèm: Telegram vẫn hiện tên tài khoản, nên ghi tên con ở đầu tin
        caption = f"{alias}:\n{caption}" if caption else alias
    if path:
        sent = await client.send_file(chat, str(path), caption=caption, parse_mode=None)
    else:
        sent = await client.send_message(chat, caption, parse_mode=None)
    m = parse(sent, chat, groups.get(str(chat), "Nhóm"), alias or "Con")
    if m:
        store(m)
        mark_read([f"{chat}:{m['id']}"])  # tin của con, không báo là chưa đọc
        # Không bắt giao diện chờ tải lại ảnh vừa gửi: tải bản xem trước ở nền.
        if m.get("media"):
            asyncio.create_task(fetch(m, sent))


autostart_cache = []


def autostart(on=None):
    """Đọc hoặc đặt chế độ tự chạy khi bật máy (Windows). None nếu không hỗ trợ."""
    try:
        import winreg
    except ImportError:
        return None
    where, name = r"Software\Microsoft\Windows\CurrentVersion\Run", "GocHocTap"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, where, 0,
                        winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
        if on:
            if getattr(sys, "frozen", False):
                command = f'"{sys.executable}" --background'
            else:
                pythonw = Path(sys.executable).with_name("pythonw.exe")
                command = f'"{pythonw}" "{Path(__file__).resolve()}" --background'
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, command)
        elif on is not None:
            try:
                winreg.DeleteValue(key, name)
            except FileNotFoundError:
                pass
        try:
            winreg.QueryValueEx(key, name)
            return True
        except FileNotFoundError:
            return False


def public(m):
    path = local_path(m)
    item = {k: v for k, v in m.items() if k not in ("file_id", "bot", "media")}
    item["key"] = f"{m['chat_id']}:{m['id']}"
    item["unread"] = item["key"] not in seen_keys
    item["allowed"] = bool(path) and m.get("size", 0) <= LIMIT
    item["file"] = "/file/" + quote(path.name) if path and path.exists() else None
    return item


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, body, ctype="application/json", code=200):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def local(self):
        return self.headers.get("Host") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def do_GET(self):
        if not self.local():
            return self.send({}, code=403)
        if self.path == "/":
            self.send(PAGE.encode(), "text/html; charset=utf-8")
        elif self.path == "/mini":
            self.send(MINI.encode(), "text/html; charset=utf-8")
        elif self.path == "/api/mini":
            with lock:
                unread = sum(1 for k, m in messages.items()
                             if m["chat_id"] in config.get("chats", []) and k not in seen_keys)
            self.send({"unread": unread, "capture": os.name == "nt"})
        elif self.path.startswith("/shot/"):
            path = SHOTS / Path(unquote(self.path[6:])).name
            if path.suffix == ".png" and path.is_file():
                self.send(path.read_bytes(), "image/png")
            else:
                self.send({}, code=404)
        elif self.path.split("?")[0] == "/api/state":
            state["seen"] = time.time()
            if not autostart_cache:
                autostart_cache.append(autostart())
            with lock:
                sig = hashlib.md5(json.dumps([state["rev"], state["status"], state["update"], state["note"],
                                              app["opened"], bool(app["window"]),
                                              state["shot"]]).encode()).hexdigest()[:12]
                if self.path.endswith("?v=" + sig):  # không có gì mới
                    return self.send(b"", code=204)
                chats = config.get("chats", [])
                items = []
                for chat in chats:
                    items += sorted((m for m in messages.values() if m["chat_id"] == chat),
                                    key=lambda m: m["time"])[-500:]
                items.sort(key=lambda m: m["time"])
                # chỉ gửi tên của những nhóm đã chọn ra giao diện
                titles = {str(c): groups.get(str(c), "Nhóm") for c in chats}
                names = config.get("names", {})
                self.send({"setup": bool(config.get("logged_in")), "has_pin": "pin" in config,
                           "chats": [str(c) for c in chats], "original": titles,
                           "groups": {k: names.get(k, v) for k, v in titles.items()},
                           "status": state["status"], "app": bool(app["window"]),
                           "autostart": autostart_cache[0], "opened": app["opened"],
                           "sig": sig, "version": VERSION, "repo": config.get("repo", REPO),
                           "update": state["update"], "note": state["note"],
                           "shot": state["shot"], "allow_send": not config.get("send_off"), "aliases": config.get("aliases", {}),
                           "greeting": config.get("greeting", GREETING),
                           "capture": os.name == "nt" and bool(app["window"]),
                           "items": [public(m) for m in items]})
        elif self.path.startswith("/file/"):
            path = FILES / Path(unquote(self.path[6:])).name
            if path.suffix.lower() in SAFE and path.is_file():
                size = path.stat().st_size
                start, end, code = 0, size - 1, 200
                part = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
                if part and int(part[1]) < size:
                    start, code = int(part[1]), 206
                    end = min(int(part[2]), end) if part[2] else end
                    end = max(end, start)
                self.send_response(code)
                ctype = ("application/pdf" if path.suffix.lower() == ".pdf"
                         else mimetypes.guess_type(path.name)[0] or "application/octet-stream")
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(end - start + 1))
                self.send_header("Accept-Ranges", "bytes")
                if code == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "private, max-age=86400")
                self.end_headers()
                try:
                    with path.open("rb") as f:
                        f.seek(start)
                        left = end - start + 1
                        while left > 0 and (block := f.read(min(left, 1 << 16))):
                            self.wfile.write(block)
                            left -= len(block)
                except ConnectionError:
                    pass
            else:
                self.send({}, code=404)
        else:
            self.send({}, code=404)

    def do_POST(self):
        # Header riêng ngăn trang web khác gửi lệnh vào ứng dụng
        if not self.local() or self.headers.get("X-App") != "1":
            return self.send({}, code=403)
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or "{}")
        if self.path == "/api/login/code":
            if "pin" in config and not pin_ok(data.get("pin", "")):
                return self.send({"error": "Sai mã PIN."})
            if len(str(data.get("pin", ""))) < 4:
                return self.send({"error": "Mã PIN cần ít nhất 4 ký tự."})
            if config.get("logged_in"):
                return self.send({"error": "Đã đăng nhập rồi."})
            try:
                run(send_code(data))
            except Exception as e:
                return self.send({"error": f"Không gửi được mã: {type(e).__name__} {e}"})
        elif self.path == "/api/login":
            if ("pin" in config and not pin_ok(data.get("pin", ""))) or len(str(data.get("pin", ""))) < 4:
                return self.send({"error": "Sai mã PIN."})
            try:
                if not run(sign_in(data)):
                    return self.send({"need_password": True})
            except Exception as e:
                return self.send({"error": f"Đăng nhập chưa được: {type(e).__name__}"})
            with lock:
                salt = secrets.token_hex(16)
                config.update(logged_in=True, pin=[salt, hash_pin(str(data["pin"]), salt)])
                save_config()
            wake()
        elif self.path in ("/api/unlock", "/api/groups", "/api/logout"):
            if not pin_ok(data.get("pin", "")):
                return self.send({"error": "Sai mã PIN."})
            try:
                if self.path == "/api/unlock":
                    return self.send({"groups": run(list_groups())})
                if self.path == "/api/logout":
                    run(log_out())
                    with lock:
                        config["logged_in"] = False
                        save_config()
                    groups.clear()
                    return self.send({})
            except Exception:
                return self.send({"error": "Chưa kết nối được Telegram, thử lại sau."})
            chats = [int(c) for c in data.get("chats", []) if str(c) in groups]
            if not chats:
                return self.send({"error": "Hãy chọn ít nhất một nhóm."})
            with lock:
                config["chats"] = chats  # thứ tự trong danh sách là thứ tự tab
                config["greeting"] = " ".join(str(data.get("greeting", GREETING)).split())[:80]
                config["send_off"] = not data.get("allow_send", True)
                config["names"] = {str(k): str(v).strip()[:60] for k, v in data.get("names", {}).items()
                                   if str(k) in groups and str(v).strip()}
                config["aliases"] = {str(k): " ".join(str(v).split())[:40] for k, v in data.get("aliases", {}).items()
                                     if str(k) in groups and str(v).strip()}
                save_config()
            wake()
        elif self.path == "/api/read":
            mark_read([str(k) for k in data.get("keys", []) if str(k) in messages],
                      bool(data.get("read", True)))
        elif self.path == "/api/delete":
            delete(data.get("ids", []))
        elif self.path == "/api/fetch":  # tải ảnh để xem ngay trong ứng dụng
            with lock:
                m = messages.get(str(data.get("id")))
            path = run(fetch(m)) if m and m["chat_id"] in config.get("chats", []) else None
            return self.send({"file": "/file/" + quote(path.name)} if path
                             else {"error": "Chưa tải được ảnh này."})
        elif self.path == "/api/reconcile":
            if tg.get("reconciling"):
                return self.send({"error": "Đang đối chiếu Telegram, vui lòng chờ."})
            tg["reconciling"] = True
            state["status"] = "Đang chuẩn bị đối chiếu Telegram..."
            changed_data()
            threading.Thread(target=manual_reconcile, daemon=True).start()
            return self.send({"started": True})
        elif self.path == "/api/update":
            threading.Thread(target=update, args=(True, bool(data.get("install"))), daemon=True).start()
        elif self.path == "/api/link":
            url = str(data.get("url", ""))
            # chỉ mở địa chỉ web có trong tin của nhóm đã chọn
            with lock:
                known = url.startswith(("http://", "https://")) and any(
                    url in m["text"] for m in messages.values() if m["chat_id"] in config.get("chats", []))
            if not known or not webbrowser.open(url):
                return self.send({"error": "Chưa mở được liên kết."})
        elif self.path == "/api/save":
            with lock:
                m = messages.get(str(data.get("id")))
            path = run(fetch(m)) if m and m["chat_id"] in config.get("chats", []) else None
            if not path:
                return self.send({"error": "Chưa tải được tệp này."})
            try:
                return self.send({"saved": str(save_copy(path, m["name"]))})
            except OSError:
                return self.send({"error": "Không lưu được vào thư mục Tải xuống."})
        elif self.path == "/api/capture":
            threading.Thread(target=capture, daemon=True).start()
        elif self.path == "/api/shot/close":
            state["shot"] = None
            changed_data()
        elif self.path == "/api/send":
            chat = next((c for c in config.get("chats", []) if str(c) == str(data.get("chat"))), None)
            shot, text = str(data.get("shot", "")), str(data.get("caption", "")).strip()
            path = SHOTS / Path(shot).name if shot else None
            if config.get("send_off"):
                return self.send({"error": "Bố mẹ đã tắt quyền gửi tin."})
            if chat is None:
                return self.send({"error": "Hãy chọn nhóm."})
            if path and (path.suffix != ".png" or not path.is_file()):
                return self.send({"error": "Hãy chụp lại bài."})
            if not path and not text:
                return self.send({"error": "Con chưa viết gì."})
            try:
                run(send_work(chat, path, text[:500 if path else 4000]))
            except Exception as e:
                return self.send({"error": f"Chưa gửi được: {type(e).__name__}"})
            if path:
                state["shot"] = None
            changed_data()
        elif self.path == "/api/show":
            if app["window"]:
                show_window()
                app["opened"] += 1
            else:
                open_window()
        elif self.path == "/api/repo":
            if not pin_ok(data.get("pin", "")):
                return self.send({"error": "Sai mã PIN."})
            repo = str(data.get("repo", "")).strip().removeprefix("https://github.com/").strip("/").removesuffix(".git")
            if repo and not re.fullmatch(r"[\w-]+/[\w.-]+", repo):
                return self.send({"error": "Nhập dạng tài_khoản/tên_kho."})
            with lock:
                config["repo"] = repo
                config.pop("tried", None)
                save_config()
            state.update(update=None, note="")
        elif self.path == "/api/fullscreen":
            if app["window"] and bool(data.get("on")) != app["full"]:
                app["full"] = not app["full"]
                toggle_fullscreen()
        elif self.path == "/api/open":
            with lock:
                m = messages.get(str(data.get("id")))
                if m and m["chat_id"] not in config.get("chats", []):
                    m = None
            path = run(fetch(m)) if m else None
            if not path:
                return self.send({"error": "Chưa mở được tệp này."})
            if hasattr(os, "startfile"):
                os.startfile(path)
            else:
                subprocess.Popen(["xdg-open", str(path)])
        elif self.path == "/api/gap":
            with lock:
                config.pop("gap", None)
                save_config()
        elif self.path == "/api/autostart":
            autostart_cache[:] = [autostart(bool(data.get("on")))]
            changed_data()
        elif self.path == "/api/quit":
            self.send({})
            app["quitting"] = True
            for name in ("mini", "window"):
                if app[name]:
                    app[name].destroy()
            threading.Thread(target=self.server.shutdown).start()
            return
        self.send({})


def open_window():
    for root in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        edge = Path(root or "_") / "Microsoft/Edge/Application/msedge.exe"
        if edge.is_file():
            subprocess.Popen([str(edge), f"--app={URL}"])
            return
    webbrowser.open(URL)


class Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"
    daemon_threads = True


PAGE = r"""<!doctype html>
<html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Smart Học Tập</title><link rel="icon" href="data:image/png;base64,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"><style>
:root{--bg:#f5f6fa;--card:#fff;--text:#1c2030;--mute:#6b7186;--line:#e4e6ef;--accent:#4656d6;--soft:#eceefc}
.dark{color-scheme:dark;--bg:#12141b;--card:#1b1e28;--text:#e8eaf2;--mute:#9aa0b4;--line:#2b2f3d;--accent:#8b98ff;--soft:#262b45}
*{box-sizing:border-box}body{margin:0;font:16px/1.55 "Segoe UI",system-ui,sans-serif;background:var(--bg);color:var(--text)}
.app{display:grid;grid-template-columns:var(--sidebar-width,250px) minmax(0,1fr);min-height:100vh}
aside{background:var(--card);border-right:1px solid var(--line);padding:22px 14px;position:sticky;top:0;height:100vh;display:flex;flex-direction:column;gap:6px}
h1{font-size:20px;margin:0 8px 16px}button{font:inherit;color:inherit;background:none;border:0;border-radius:10px;padding:10px 12px;cursor:pointer;text-align:left}
button:hover{background:var(--soft)}nav button{display:flex;justify-content:space-between}nav button.on{background:var(--soft);color:var(--accent);font-weight:600}
nav{display:flex;flex-direction:column;gap:4px}.foot{margin-top:auto;display:flex;flex-direction:column}
main{padding:24px 32px;max-width:900px;width:100%;margin:0 auto}
header{display:flex;justify-content:space-between;align-items:baseline;gap:12px;flex-wrap:wrap}h2{margin:0;font-size:22px}
.status,.meta,.day{color:var(--mute);font-size:13px}
input{font:inherit;color:inherit;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 16px;width:100%}
.tools{display:flex;gap:8px;margin:16px 0 4px}.tools input{flex:1;min-width:0}select{font:inherit;color:inherit;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:0 10px}mark{background:#ffe27a;color:#1c2030;border-radius:3px}.day{text-align:center;margin:22px 0 10px}
article{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px 18px;margin-bottom:10px}
article p{margin:6px 0 0;white-space:pre-wrap;overflow-wrap:anywhere}article img{display:block;max-width:100%;max-height:360px;border-radius:10px;margin-top:10px;cursor:pointer}
.file{display:flex;align-items:center;gap:12px;margin-top:10px;width:100%;background:var(--soft)}
.ext{background:var(--accent);color:var(--card);border-radius:8px;padding:6px 8px;font-size:12px;font-weight:700}
.file span:last-child{overflow-wrap:anywhere}a{color:var(--accent)}
.bar{display:flex;align-items:center;gap:8px;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:8px 14px;margin-top:8px}.bar span{margin-right:auto}.bar[hidden]{display:none}
.danger{background:#c6362f;color:#fff}.danger:hover{background:#a92c26}
article.picking{cursor:pointer;position:relative;padding-left:48px}article.picking>input{position:absolute;left:16px;top:18px;width:18px;height:18px;padding:0}article.chosen{border-color:var(--accent);background:var(--soft)}
.tabs{display:flex;gap:6px;overflow-x:auto;margin-top:14px}.tabs[hidden]{display:none}.tabs button{white-space:nowrap;border:1px solid var(--line);background:var(--card)}.tabs button.on{background:var(--accent);border-color:var(--accent);color:var(--card)}
label.pick{display:flex;gap:10px;align-items:center;border-radius:10px;padding:10px 12px;cursor:pointer}label.pick input{width:18px;height:18px}
.theme{display:flex;gap:2px;border:1px solid var(--line);border-radius:12px;padding:3px;margin:4px 0}.theme button{flex:1;text-align:center;padding:6px 4px;font-size:13px;white-space:nowrap}.theme button.on{background:var(--accent);color:var(--card)}
.row{display:flex;gap:6px;align-items:center;margin-top:8px}.row>input:not([type=checkbox]){flex:1;min-width:0;padding:8px 10px}.row>span{flex:1}.row>input[type=checkbox]{width:18px;height:18px;flex:none}button:disabled{opacity:.3;cursor:default}
.box{max-width:520px;margin:6vh auto;padding:28px;background:var(--card);border:1px solid var(--line);border-radius:16px}
.primary{background:var(--accent);color:var(--card);margin-top:12px}.primary:hover{background:var(--accent);opacity:.9}
.pick{display:block;width:100%;margin-top:8px;border:1px solid var(--line)}
@media(max-width:700px){.app{grid-template-columns:1fr}aside{position:static;height:auto}main{padding:16px}}

/* giao diện cho bé */
:root{--bg:#eef7ff;--card:#fff;--text:#26304d;--mute:#5d6785;--line:#d5e6f7;--accent:#5b4be0;--soft:#eeeaff}
.dark{--bg:#161a2e;--card:#20263f;--text:#f0f2ff;--mute:#adb4d6;--line:#343c60;--accent:#a99cff;--soft:#2f3358}
body{font-family:"Nunito","Quicksand","Segoe UI",system-ui,sans-serif;font-size:17px}
.app{grid-template-columns:var(--sidebar-width,250px) minmax(0,1fr)}aside{border-right:3px solid var(--line);overflow-y:auto}h1{font-size:23px}
button,input,select{border-radius:18px}nav button,.foot button{font-weight:700;padding:11px 14px}
nav button.on{background:var(--accent);color:var(--card)}
article{border:3px solid var(--line);border-radius:22px}
article.unread{border-color:#ff9f43;box-shadow:0 0 0 4px #ff9f4333}
.new{float:right;background:#ffcf33;color:#4a3200;border-radius:20px;padding:2px 12px;font-size:13px;font-weight:800}
.mark{display:block;margin:12px 0 0 auto;font-size:14px;color:var(--mute);border:2px solid var(--line)}
.mark.todo{background:#1f8a4c;border-color:#1f8a4c;color:#fff;font-size:17px;font-weight:800}.mark.todo:hover{background:#176b3a}
.alert{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:14px;padding:12px 18px;border-radius:22px;background:#fff0c2;color:#5a3b00;border:3px solid #ffbe2e}
.alert strong{margin-right:auto;font-size:19px}.alert button{background:#5b4be0;color:#fff;font-weight:800}.alert button:hover{background:#4738bd}
.alert.done{background:#dcf7e5;border-color:#7ed59b;color:#145c30}.alert[hidden]{display:none}
.tabs button{border:3px solid var(--line);font-weight:700}.badge{display:inline-block;margin-left:8px;min-width:24px;padding:0 6px;border-radius:12px;background:#d92d5b;color:#fff;font-size:13px;text-align:center}
#search,select{border:3px solid var(--line)}summary{cursor:pointer;padding:10px 14px;color:var(--mute);font-size:14px}details button{display:block;width:100%}
.file{padding:14px}.ext{font-size:14px;padding:10px}.theme{border-radius:20px}.theme button{padding:6px 2px}.day{font-weight:800}
.brand{display:flex;align-items:center;gap:10px;font-size:21px}.brand img{width:40px;height:40px}
/* co giãn theo cửa sổ: nội dung không bao giờ đẩy trang rộng quá màn hình */
.app{grid-template-columns:var(--sidebar-width,250px) minmax(0,1fr)}main{min-width:0}.tabs{max-width:100%}
aside{height:calc(100vh / var(--zoom,1))}.app{min-height:calc(100vh / var(--zoom,1))}aside>*{flex-shrink:0}
article,.alert,.file{min-width:0;max-width:100%}.meta,.day{overflow-wrap:anywhere}article img{height:auto}.tools select{max-width:45%}
@media(max-width:1000px){.app{grid-template-columns:var(--sidebar-width,224px) minmax(0,1fr)}main{padding:12px}aside{padding:14px 8px}.brand{font-size:17px}.brand img{width:32px;height:32px}.theme button{flex:auto;padding:5px 2px;font-size:11px}summary{padding:8px 6px;font-size:13px}body{font-size:16px}nav button,.foot button{padding:8px 10px}.tabs button{padding:7px 10px}article{padding:12px}}
@media(max-height:720px) and (min-width:701px){aside{gap:2px;padding-top:10px}h1{margin-bottom:6px}nav{gap:0}nav button,.foot button{padding-top:6px;padding-bottom:6px}}
/* thanh trên gọn, ô nhắn tin ghim dưới */
main{padding-top:0;padding-bottom:0;display:flex;flex-direction:column}main>*{flex-shrink:0}
.sticky{padding:10px 0 8px;border-bottom:2px solid var(--line);margin-bottom:8px}.sticky:not(:has(>:not([hidden]))){display:flex}
.sticky header{align-items:center;justify-content:flex-start;gap:10px}.sticky h2{font-size:19px;overflow-wrap:anywhere}
.sticky .alert{margin:0 0 0 auto;padding:3px 5px 3px 12px;border-width:2px;border-radius:999px;gap:6px;flex-wrap:nowrap}.sticky .alert[hidden]{display:none}.sticky .alert strong{font-size:14px;white-space:nowrap}.sticky .alert button{padding:3px 10px;font-size:13px;border-radius:999px;white-space:nowrap}.sticky .alert.done{padding:4px 12px}
.sticky .tools{margin:8px 0 0}.sticky #search,.sticky .tools select{border-width:2px;border-radius:999px;padding:7px 14px;font-size:15px;background:var(--card)}
.compose{position:sticky;bottom:0;z-index:20;margin-top:auto;background:var(--bg);border-top:2px solid var(--line);padding:8px 0 10px}.compose[hidden]{display:none}.crow{display:flex;gap:6px;align-items:flex-end}
.compose textarea{flex:1;min-width:0;resize:none;font:inherit;color:inherit;background:var(--card);border:2px solid var(--line);border-radius:20px;padding:8px 14px}.compose select{max-width:30%;border:2px solid var(--line);padding:9px 8px;font-size:14px}.compose select[hidden]{display:none}
.compose button{border:2px solid var(--line);background:var(--card);white-space:nowrap}.compose button[hidden]{display:none}.compose .send{background:var(--accent);border-color:var(--accent);color:var(--card);font-weight:800}.row.group{flex-wrap:wrap;padding-bottom:8px;border-bottom:1px solid var(--line)}.row.group>input.alias{order:5;flex-basis:100%;margin-left:24px}.cnote:empty{display:none}.cnote{padding:0 6px 4px}
/* nhóm đang chọn to và đậm, nhóm khác nhỏ lại */
aside .tabs button,.sticky .tabs button{font-size:12.5px;font-weight:600;padding:4px 10px;opacity:.85}
aside .tabs button.on,.sticky .tabs button.on{font-size:14px;font-weight:800;padding:9px 10px;opacity:1;box-shadow:0 3px 10px #0003}
.tabs .label{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.tabs .badge{flex:none}aside .tabs .badge{margin-left:4px}
.brand>div{min-width:0}.greet{font-size:13px;font-weight:600;line-height:1.35;color:var(--accent);margin-top:2px;animation:hello .8s ease-out}.greet[hidden]{display:none}
@keyframes hello{from{opacity:0;transform:translateY(6px)}}
@media(max-width:1000px) and (min-width:701px){aside .tabs button.on{font-size:13.5px;padding:9px 8px}}
@media(max-width:700px){.greet{font-size:12px}.sticky h2,.sticky .status{display:none}.sticky .alert{margin:0 auto}.crow{flex-wrap:wrap}.compose select{max-width:100%;flex-basis:100%}
.app{grid-template-columns:minmax(0,1fr);align-content:start}aside{position:static;height:auto;border-right:0;border-bottom:3px solid var(--line);padding:8px}h1{margin-bottom:4px}nav{flex-direction:row;flex-wrap:wrap}nav button{gap:8px;padding:5px 9px;font-size:14px}.foot{flex-direction:row;flex-wrap:wrap;align-items:center;margin-top:0}.foot button{padding:5px 9px;font-size:14px}.foot details{flex-basis:100%}.foot summary{padding:4px 9px}main{padding:8px}}
article{box-shadow:0 2px 10px #1c20300d;transition:box-shadow .2s}article:hover{box-shadow:0 8px 24px #1c203022}article img{cursor:zoom-in}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:12px;align-items:start}.grid .day{grid-column:1/-1}.grid article{margin:0;padding:12px}.grid article img{width:100%;height:170px;object-fit:cover}
.viewer{position:fixed;inset:0;z-index:100;background:#0b0c10;color:#fff;user-select:none}
.stage{position:absolute;inset:0;overflow:hidden;touch-action:none}.stage.can{cursor:grab}.stage.can:active{cursor:grabbing}
.stage img{position:absolute;left:50%;top:50%;max-width:none;pointer-events:none}.stage img[hidden]{display:none}
.viewer button{color:#fff;background:#ffffff1f;text-align:center;min-width:44px}.viewer button:hover{background:#ffffff40}
.vtop{position:absolute;left:0;right:0;top:0;display:flex;gap:12px;align-items:center;justify-content:space-between;padding:12px 16px;background:linear-gradient(#000c,#0000)}.vinfo{overflow-wrap:anywhere}
.vbar{position:absolute;left:50%;bottom:16px;transform:translateX(-50%);display:flex;gap:4px;padding:6px;border-radius:24px;background:#1c1e27e6;white-space:nowrap;max-width:100%;overflow-x:auto}
.viewer .nav{position:absolute;top:50%;transform:translateY(-50%);width:52px;height:72px;font-size:36px}.prev{left:12px}.next{right:12px}
.vnote{position:absolute;left:0;right:0;top:45%;text-align:center;pointer-events:none}
.head{margin:10px 8px 2px;color:var(--mute);font-size:12px;font-weight:800;letter-spacing:.06em}.head[hidden]{display:none}
aside .tabs{flex-direction:column;overflow-x:hidden;overflow-y:auto;flex:0 1 auto;min-height:150px;margin:0;gap:4px}aside .tabs[hidden]{display:none}
aside .tabs button{display:flex;align-items:center;justify-content:space-between;flex:none;text-align:left;white-space:nowrap;font-size:14px;line-height:1.3;padding:8px 10px;border-width:2px}
.reader{position:fixed;inset:0;z-index:95;display:flex;flex-direction:column;background:var(--bg)}.rtop{display:flex;flex-wrap:wrap;gap:8px;align-items:center;padding:8px 12px;background:var(--card);border-bottom:2px solid var(--line)}.rtop strong{margin-right:auto;overflow-wrap:anywhere}.rtop button{border:2px solid var(--line)}
.doc{flex:1;min-height:0;display:flex;align-items:center;justify-content:center;padding:8px;overflow:auto}.doc iframe{width:100%;height:100%;border:0;background:#fff}.doc video{max-width:100%;max-height:100%}.doc audio{width:min(520px,100%)}.doc pre{align-self:stretch;width:100%;margin:0;white-space:pre-wrap;overflow-wrap:anywhere}
.modal{position:fixed;inset:0;z-index:90;background:#000a;display:flex;padding:12px;overflow:auto}.modal .box{margin:auto;width:100%;max-width:640px;padding:16px}.modal img{display:block;max-width:100%;max-height:45vh;margin:8px auto;border:2px solid var(--line);border-radius:10px}.modal select{width:100%;padding:10px}.modal input{margin-top:8px}.modal .row{flex-wrap:wrap}
.sticky{position:sticky;top:0;z-index:20;background:var(--bg);padding:8px 0}.sticky .tabs{margin-top:0}.sticky:not(:has(>:not([hidden]))){display:none}
/* tay nắm kéo rộng/thu hẹp thanh công cụ bên trái trên PC */
.sidebar-resize{position:absolute;z-index:8;top:0;right:0;width:12px;height:100%;padding:0;border:0;border-radius:0;background:transparent;cursor:col-resize;touch-action:none}
.sidebar-resize:after{content:"";position:absolute;top:0;bottom:0;left:5px;width:2px;background:transparent;transition:background .15s}
.sidebar-resize:hover:after,.sidebar-resize:focus-visible:after{background:var(--accent)}
.sidebar-resize:focus-visible{outline:2px solid var(--accent);outline-offset:-2px}
body.resizing-sidebar{cursor:col-resize!important;user-select:none!important}
@media(max-width:700px){.sidebar-resize{display:none}}
/* Giữ đủ ba nút giao diện khi thanh bên thu hẹp */
aside .theme{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));width:100%;min-width:0;gap:2px}
aside .theme button{min-width:0;width:100%;padding:5px 0;font-size:11px;white-space:nowrap;overflow:hidden;text-overflow:clip}

.down{position:fixed;right:20px;bottom:20px;z-index:30;width:56px;height:56px;padding:0;border-radius:50%;text-align:center;font-size:30px;font-weight:800;background:var(--accent);color:var(--card);box-shadow:0 6px 20px #0005}.down:hover{background:var(--accent);filter:brightness(1.1)}.down[hidden]{display:none}
/* thanh kéo: vạch mảnh, tay nắm ở giữa; đứng yên khi thanh bên cuộn */
@media(min-width:701px){aside{z-index:25;border-right-width:1px}
.sidebar-resize{position:fixed;top:0;bottom:0;right:auto;left:calc(var(--sidebar-width,250px) - 6px);width:12px;height:auto}
.sidebar-resize:before{content:"";position:absolute;top:50%;left:50%;width:6px;height:44px;transform:translate(-50%,-50%);border-radius:6px;background:var(--mute);opacity:.45;z-index:1;transition:height .15s,opacity .15s,background .15s}
.sidebar-resize:hover:before,.sidebar-resize:focus-visible:before,body.resizing-sidebar .sidebar-resize:before{height:64px;opacity:1;background:var(--accent)}
body.resizing-sidebar .sidebar-resize:after{background:var(--accent)}}
@media(min-width:701px) and (max-width:1000px){.sidebar-resize{left:calc(var(--sidebar-width,224px) - 6px)}}
aside,aside .tabs{scrollbar-width:thin;scrollbar-color:var(--line) transparent}
/* tin đã đọc thu gọn để tin chưa đọc nổi bật */
article:not(.unread){padding:8px 14px;margin-bottom:6px;border-width:1px;border-radius:14px;font-size:13.5px;line-height:1.4;box-shadow:none}
article:not(.unread) .meta{font-size:11.5px}article:not(.unread) p{margin-top:2px}
article:not(.unread) img,.grid article:not(.unread) img{max-height:120px;margin-top:6px}.grid article:not(.unread) img{height:100px}
article:not(.unread) .file{margin-top:6px;padding:6px 10px}article:not(.unread) .ext{font-size:11px;padding:3px 6px}
article:not(.unread) .mark{margin-top:2px;padding:2px 8px;border:0;font-size:11.5px}
article.picking:not(.unread){padding-left:48px}article.chosen:not(.unread){border-color:var(--accent)}
/* nhóm không chọn nhỏ hẳn lại */
aside .tabs button:not(.on),.sticky .tabs button:not(.on){font-size:11.5px;font-weight:600;padding:2px 10px;border-width:1px;opacity:.7}
aside .tabs button:not(.on):hover,aside .tabs button:not(.on):has(.badge),.sticky .tabs button:not(.on):has(.badge){opacity:1}
aside .tabs button.on,.sticky .tabs button.on{font-size:15px;padding:11px 12px}
.tabs button:not(.on) .badge{font-size:11px;min-width:18px;padding:0 4px}
.row.group:has(>input[type=checkbox]:not(:checked)){margin-top:2px;padding-bottom:2px;opacity:.6;flex-wrap:nowrap}
.row.group:has(>input[type=checkbox]:not(:checked))>input:not([type=checkbox]){padding:2px 8px;font-size:12px}
.row.group:has(>input[type=checkbox]:not(:checked))>input.alias{display:none}
.row.group:has(>input[type=checkbox]:not(:checked))>button{padding:2px 8px;font-size:12px}
/* tên nhóm đang chọn: một dòng, cỡ chữ tự co cho vừa (fitTab) */
aside .tabs button.on{font-size:14.5px;padding:11px 10px}
@media(min-width:701px){aside .tabs{flex:none;min-height:auto;max-height:none;overflow:visible}}
/* chữ to: thu gọn khoảng cách để không bị thưa, đỡ tốn chỗ */
.big aside{padding:10px 8px;gap:2px}.big .brand{margin-bottom:4px}
.big nav{gap:0}.big nav button,.big .foot button{padding:6px 10px}.big summary{padding:5px 6px}
.big aside .tabs{gap:3px;margin:0}.big aside .tabs button.on{padding:8px 10px}
.big main{padding-top:8px;padding-left:12px;padding-right:12px}.big .tools{margin:8px 0 2px}.big input{padding:8px 14px}
.big .day{margin:12px 0 6px}.big article{padding:10px 14px;margin-bottom:7px;line-height:1.4}.big article:not(.unread){padding:6px 12px;margin-bottom:4px}
.big article.picking{padding-left:48px}
/* thanh bên: một hệ chữ, biểu tượng nét, khoảng cách đều */
.ico:before{content:"";display:inline-block;width:17px;height:17px;margin-right:10px;vertical-align:-3px;flex:none;background:currentColor;-webkit-mask:var(--i) center/contain no-repeat;mask:var(--i) center/contain no-repeat}
@media(min-width:701px){
aside{padding:16px 12px;gap:2px;border-right-width:1px}
aside .brand{display:flex;align-items:center;gap:10px;margin:0 4px 6px;font-size:16px;line-height:1.25}aside .brand img{width:36px;height:36px}aside .greet{font-size:11.5px;font-weight:500;color:var(--mute)}
aside .head{margin:14px 10px 4px;font-size:11px;letter-spacing:.09em}
aside button{border-radius:10px}
aside .tabs button:not(.on),.sticky .tabs button:not(.on){border-color:transparent;font-size:12.5px;padding:5px 10px;opacity:.8}
aside .tabs button.on{font-size:13.5px;font-weight:700;padding:9px 10px;box-shadow:none}
aside nav{gap:1px}aside nav button,aside .foot button{font-size:13.5px;font-weight:500;padding:8px 10px}
aside nav button.on{font-weight:700}aside nav button>span:last-child{font-size:12px;opacity:.7;font-variant-numeric:tabular-nums}
aside .foot{gap:1px;padding-top:10px}
aside .foot button.i-shot{text-align:center;border:1px solid var(--accent);color:var(--accent);font-weight:700;margin-bottom:6px}
aside .foot summary{font-size:13px;padding:8px 10px}
aside .theme{border-radius:10px;margin:8px 0;background:var(--soft);border:0}aside .theme button{border-radius:8px;font-size:12px;font-weight:600}
aside .foot button.i-quit:hover{color:#d92d5b}
}
.i-all{--i:url("data:image/svg+xml,%3Csvg%20xmlns%3D%27http%3A//www.w3.org/2000/svg%27%20viewBox%3D%270%200%2024%2024%27%20fill%3D%27none%27%20stroke%3D%27black%27%20stroke-width%3D%272%27%20stroke-linecap%3D%27round%27%20stroke-linejoin%3D%27round%27%3E%3Cpath%20d%3D%27M3%2011l9-8%209%208M5%2010v10h14V10%27/%3E%3C/svg%3E")}
.i-unread{--i:url("data:image/svg+xml,%3Csvg%20xmlns%3D%27http%3A//www.w3.org/2000/svg%27%20viewBox%3D%270%200%2024%2024%27%20fill%3D%27none%27%20stroke%3D%27black%27%20stroke-width%3D%272%27%20stroke-linecap%3D%27round%27%20stroke-linejoin%3D%27round%27%3E%3Cpath%20d%3D%27M18%209a6%206%200%200%200-12%200c0%207-3%208-3%208h18s-3-1-3-8M10%2021h4%27/%3E%3C/svg%3E")}
.i-doc{--i:url("data:image/svg+xml,%3Csvg%20xmlns%3D%27http%3A//www.w3.org/2000/svg%27%20viewBox%3D%270%200%2024%2024%27%20fill%3D%27none%27%20stroke%3D%27black%27%20stroke-width%3D%272%27%20stroke-linecap%3D%27round%27%20stroke-linejoin%3D%27round%27%3E%3Cpath%20d%3D%27M6%202h8l5%205v15H6zM14%202v6h5M9%2013h7M9%2017h7%27/%3E%3C/svg%3E")}
.i-image{--i:url("data:image/svg+xml,%3Csvg%20xmlns%3D%27http%3A//www.w3.org/2000/svg%27%20viewBox%3D%270%200%2024%2024%27%20fill%3D%27none%27%20stroke%3D%27black%27%20stroke-width%3D%272%27%20stroke-linecap%3D%27round%27%20stroke-linejoin%3D%27round%27%3E%3Cpath%20d%3D%27M3%204h18v16H3zM3%2017l5-5%205%205%203-3%205%205M15%209h.1%27/%3E%3C/svg%3E")}
.i-media{--i:url("data:image/svg+xml,%3Csvg%20xmlns%3D%27http%3A//www.w3.org/2000/svg%27%20viewBox%3D%270%200%2024%2024%27%20fill%3D%27none%27%20stroke%3D%27black%27%20stroke-width%3D%272%27%20stroke-linecap%3D%27round%27%20stroke-linejoin%3D%27round%27%3E%3Cpath%20d%3D%27M3%205h18v14H3zM10%209l5%203-5%203z%27/%3E%3C/svg%3E")}
.i-link{--i:url("data:image/svg+xml,%3Csvg%20xmlns%3D%27http%3A//www.w3.org/2000/svg%27%20viewBox%3D%270%200%2024%2024%27%20fill%3D%27none%27%20stroke%3D%27black%27%20stroke-width%3D%272%27%20stroke-linecap%3D%27round%27%20stroke-linejoin%3D%27round%27%3E%3Cpath%20d%3D%27M10%2014a4%204%200%200%200%206%200l3-3a4%204%200%200%200-6-6l-1%201M14%2010a4%204%200%200%200-6%200l-3%203a4%204%200%200%200%206%206l1-1%27/%3E%3C/svg%3E")}
.i-shot{--i:url("data:image/svg+xml,%3Csvg%20xmlns%3D%27http%3A//www.w3.org/2000/svg%27%20viewBox%3D%270%200%2024%2024%27%20fill%3D%27none%27%20stroke%3D%27black%27%20stroke-width%3D%272%27%20stroke-linecap%3D%27round%27%20stroke-linejoin%3D%27round%27%3E%3Cpath%20d%3D%27M3%207h4l2-3h6l2%203h4v13H3zM12%2017a3.5%203.5%200%201%200%200-7%203.5%203.5%200%200%200%200%207%27/%3E%3C/svg%3E")}
.i-zoom{--i:url("data:image/svg+xml,%3Csvg%20xmlns%3D%27http%3A//www.w3.org/2000/svg%27%20viewBox%3D%270%200%2024%2024%27%20fill%3D%27none%27%20stroke%3D%27black%27%20stroke-width%3D%272%27%20stroke-linecap%3D%27round%27%20stroke-linejoin%3D%27round%27%3E%3Cpath%20d%3D%27M11%2018a7%207%200%201%200%200-14%207%207%200%200%200%200%2014zM16%2016l5%205M8%2011h6M11%208v6%27/%3E%3C/svg%3E")}
.i-quit{--i:url("data:image/svg+xml,%3Csvg%20xmlns%3D%27http%3A//www.w3.org/2000/svg%27%20viewBox%3D%270%200%2024%2024%27%20fill%3D%27none%27%20stroke%3D%27black%27%20stroke-width%3D%272%27%20stroke-linecap%3D%27round%27%20stroke-linejoin%3D%27round%27%3E%3Cpath%20d%3D%27M10%204H4v16h6M16%208l4%204-4%204M20%2012H9%27/%3E%3C/svg%3E")}
.launch{position:fixed;inset:0;z-index:200;display:flex;align-items:center;justify-content:center;padding:16px;background:#1c2030b3;cursor:wait}
.launch-card{background:var(--card);border:3px solid var(--accent);border-radius:28px;padding:24px 32px;max-width:360px;text-align:center;animation:pop .25s ease-out}
.launch-card strong{display:block;font-size:20px;color:var(--accent)}.launch-card p{margin:8px 0 14px}
.rocket{font-size:64px;line-height:1.3;animation:fly 1.1s ease-in-out infinite}
.dots i{display:inline-block;width:12px;height:12px;margin:0 4px;border-radius:50%;background:#ff9f43;animation:hop .9s infinite}
.dots i:nth-child(2){background:#5b4be0;animation-delay:.15s}.dots i:nth-child(3){background:#1f8a4c;animation-delay:.3s}
@keyframes fly{50%{transform:translateY(-14px) rotate(8deg)}}@keyframes hop{40%{transform:translateY(-10px)}}@keyframes pop{from{opacity:0;transform:scale(.85)}}
@media(prefers-reduced-motion:reduce){.launch *{animation:none!important}}
</style></head><body><div id="root"></div><script>
const $=(tag,props={},...kids)=>{const e=Object.assign(document.createElement(tag),props);e.append(...kids);return e};
const post=(url,data={})=>fetch(url,{method:"POST",headers:{"X-App":"1","Content-Type":"application/json"},body:JSON.stringify(data)}).then(r=>r.json());
const store={get(k){try{return localStorage.getItem(k)}catch(e){return null}},set(k,v){try{localStorage.setItem(k,v)}catch(e){}}};
const FILTERS={all:["🏠 Tất cả",m=>true],unread:["🔔 Chưa đọc",m=>m.unread],doc:["📚 Tài liệu",m=>m.kind=="doc"],image:["🖼️ Hình ảnh",m=>m.kind=="image"],media:["🎬 Video, nhạc",m=>m.kind=="media"],link:["🔗 Liên kết",m=>/https?:\/\//.test(m.text)]};
const PAGE_SIZE=100;let limit=PAGE_SIZE,typing,sig="",tab="all",choosing=false,draft=null,drawn="",picking=false,picked=new Set(),data,filter="all",query="",last="",known=null,ui;
const systemDark=matchMedia("(prefers-color-scheme: dark)");
const theme=()=>store.get("theme")||(store.get("dark")=="1"?"dark":"auto");
function applyTheme(){const t=theme();document.documentElement.classList.toggle("dark",t=="dark"||(t=="auto"&&systemDark.matches))}
systemDark.addEventListener("change",applyTheme);applyTheme();
function themePicker(){
 const box=$("div",{className:"theme",role:"group",ariaLabel:"Giao diện"});
 const draw=()=>box.replaceChildren(...[["light","Sáng"],["dark","Tối"],["auto","Auto"]].map(([k,t])=>$("button",{textContent:t,className:theme()==k?"on":"",onclick:()=>{store.set("theme",k);applyTheme();draw()}})));
 draw();return box}
function setBig(big){const r=document.documentElement;r.style.zoom=big?1.15:1;r.style.setProperty("--zoom",big?1.15:1);r.classList.toggle("big",!!big)}
setBig(store.get("big")=="1");

const SORTS={old:"Cũ → mới",new:"Mới → cũ",important:"Quan trọng trước",subject:"Theo môn học"};
let sort=SORTS[store.get("sort")]?store.get("sort"):"old";
// bỏ dấu tiếng Việt: gõ "toan" vẫn tìm được "Toán"
const norm=t=>t.normalize("NFD").replace(/[\u0300-\u036f]/g,"").replace(/đ/g,"d").replace(/Đ/g,"D").toLowerCase();
const words=()=>norm(query).split(/\s+/).filter(Boolean);
const day=m=>new Date(m.time*1000).toLocaleDateString("vi-VN",{weekday:"long",day:"numeric",month:"numeric",year:"numeric"});
const KIND={doc:"tai lieu tep file",image:"hinh anh",media:"video am thanh",text:"tin nhan"};
const haystack=m=>m._h??=norm([m.text,m.name||"",m.sender,data.groups[m.chat_id]||"",KIND[m.kind],day(m)].join(" "));
// khớp nguyên từ: có dấu với nội dung tin, không dấu với tên tệp
const clean=t=>" "+t.toLowerCase().normalize("NFC").split(/[^\p{L}\p{N}]+/u).join(" ")+" ";
const has=(m,list)=>list.some(k=>clean(m.text).includes(" "+k+" ")||clean(norm(m.name||"")).includes(" "+norm(k)+" "));
const URGENT=["kiểm tra","thi","hạn nộp","nộp bài","gấp","quan trọng","lưu ý","ngày mai"],HOMEWORK=["bài tập","đề cương","ôn tập","homework","chuẩn bị"];
const SUBJECTS=[["Toán",["toán"]],["Tiếng Việt, Ngữ văn",["tiếng việt","ngữ văn","tập làm văn","chính tả"]],["Tiếng Anh",["tiếng anh","english","unit"]],["Khoa học",["khoa học"]],["Lịch sử, Địa lí",["lịch sử","địa lí","địa lý"]],["Tin học",["tin học"]]];
const score=m=>(has(m,URGENT)?4:0)+(has(m,HOMEWORK)?2:0)+(m.name&&m.allowed?1:0);
const subject=m=>(SUBJECTS.find(x=>has(m,x[1]))||["Khác"])[0];
const relevance=m=>{const q=words(),name=norm(m.name||""),text=norm(m.text);return (text.includes(q.join(" "))?5:0)+q.reduce((n,w)=>n+(name.includes(w)?3:0)+(text.includes(w)?1:0),0)};
function ordered(items){
 const newest=(a,b)=>b.time-a.time;
 if(sort=="new")return items.sort(newest);
 if(sort=="important")return items.sort((a,b)=>score(b)-score(a)||newest(a,b));
 if(sort=="subject"){const rank=m=>{const i=SUBJECTS.findIndex(x=>x[0]==subject(m));return i<0?99:i};return items.sort((a,b)=>rank(a)-rank(b)||newest(a,b))}
 if(words().length)return items.sort((a,b)=>relevance(b)-relevance(a)||newest(a,b));
 return items}
const section=m=>sort=="important"?(score(m)>=4?"Cần chú ý":score(m)>=2?"Bài tập, ôn tập":"Tin khác"):sort=="subject"?subject(m):sort=="old"&&words().length?"Kết quả phù hợp nhất":day(m);
// tô sáng từ tìm được
function mark(text){
 const q=words(),out=$("span");if(!q.length){out.textContent=text;return out}
 const chars=[...text];let flat="";const at=[];
 chars.forEach((c,i)=>{const n=norm(c);flat+=n;for(let k=0;k<n.length;k++)at.push(i)});
 const hit=new Set();
 for(const w of q)for(let i=flat.indexOf(w);i>=0;i=flat.indexOf(w,i+1))for(let k=i;k<i+w.length;k++)hit.add(at[k]);
 let run="",on=false;const flush=()=>{if(run)out.append(on?$("mark",{textContent:run}):run);run=""};
 chars.forEach((c,i)=>{if(hit.has(i)!=on){flush();on=hit.has(i)}run+=c});flush();return out}
function linkify(text){const p=$("p");text.split(/(https?:\/\/\S+)/).forEach((s,i)=>p.append(i%2?$("a",{href:s,href_raw:s,textContent:s,target:"_blank",rel:"noopener noreferrer"}):mark(s)));return p}
async function setRead(items,read){if(!items.length)return;await post("/api/read",{keys:items.map(m=>m.key),read});last="";await refresh()}
const isImage=m=>m.kind=="image"||/\.(jpe?g|png|gif|webp)$/i.test(m.name||"");
let viewer=null;
// trình xem ảnh: lăn chuột/chụm tay để zoom, kéo để di chuyển, ← → để chuyển ảnh
function openViewer(start){
 if(viewer)return;
 const items=shown().filter(m=>isImage(m)&&m.allowed);
 let i=items.findIndex(m=>m.key==start.key);if(i<0){items.splice(0,items.length,start);i=0}
 let s=1,x=0,y=0,r=0,fitted=true,token=0,full=false;const points=new Map();
 const img=$("img",{alt:"Ảnh trong nhóm",draggable:false}),stage=$("div",{className:"stage"},img),info=$("div",{className:"vinfo"}),note=$("div",{className:"vnote"}),percent=$("button",{title:"Kích thước thật (1)",onclick:()=>zoom(1)});
 const sizes=()=>r%180?[img.naturalHeight,img.naturalWidth]:[img.naturalWidth,img.naturalHeight];
 const fitScale=()=>{const [w,h]=sizes();return w?Math.min(stage.clientWidth/w,stage.clientHeight/h,1):1};
 function draw(){
  const [w,h]=sizes(),mx=Math.max(0,(w*s-stage.clientWidth)/2),my=Math.max(0,(h*s-stage.clientHeight)/2);
  x=Math.min(mx,Math.max(-mx,x));y=Math.min(my,Math.max(-my,y));
  img.style.transform=`translate(-50%,-50%) translate(${x}px,${y}px) rotate(${r}deg) scale(${s})`;
  percent.textContent=Math.round(s*100)+"%";stage.classList.toggle("can",mx>0||my>0)}
 function fit(){s=fitScale();x=y=0;fitted=true;draw()}
 // zoom quanh điểm (cx,cy) tính từ giữa khung
 function zoom(next,cx=0,cy=0){next=Math.min(8,Math.max(Math.min(fitScale(),.1),next));x=cx-(cx-x)*next/s;y=cy-(cy-y)*next/s;s=next;fitted=false;draw()}
 const at=e=>{const b=stage.getBoundingClientRect();return [(e.clientX-b.left)/b.width*stage.clientWidth-stage.clientWidth/2,(e.clientY-b.top)/b.height*stage.clientHeight-stage.clientHeight/2]};
 async function load(){
  const m=items[i],mine=++token;r=0;img.hidden=true;note.textContent="Đang tải ảnh...";
  info.textContent=m.sender+" · "+new Date(m.time*1000).toLocaleString("vi-VN")+(items.length>1?" · "+(i+1)+"/"+items.length:"");
  prev.disabled=i==0;next.disabled=i==items.length-1;
  let src=m.file;if(!src){const res=await post("/api/fetch",{id:m.key});if(mine!=token)return;if(res.error){note.textContent=res.error;return}src=res.file}
  img.onload=()=>{if(mine!=token)return;img.hidden=false;note.textContent="";fit()};
  img.onerror=()=>{note.textContent="Không hiển thị được ảnh."};
  img.src=src;if(m.unread)seen.add(m)}
 const seen=new Set();
 const go=d=>{if(items[i+d]){i+=d;load()}};
 async function fullscreen(on){full=on;if(data.app)await post("/api/fullscreen",{on});else try{await(on?box.requestFullscreen():document.fullscreenElement&&document.exitFullscreen())}catch(e){}}
 function close(){if(full)fullscreen(false);removeEventListener("keydown",key,true);removeEventListener("resize",resize);box.remove();document.body.style.overflow="";viewer=null;img.removeAttribute("src");setRead([...seen],true)}
 function key(e){
  const k={Escape:close,ArrowLeft:()=>go(-1),ArrowRight:()=>go(1),"+":()=>zoom(s*1.25),"=":()=>zoom(s*1.25),"-":()=>zoom(s/1.25),"0":fit,"1":()=>zoom(1),r:rotate,f:()=>fullscreen(!full)}[e.key];
  if(k){e.preventDefault();k()}}
 const resize=()=>fitted?fit():draw(),rotate=()=>{r=(r+90)%360;fit()};
 const tool=(text,title,f)=>$("button",{textContent:text,title,ariaLabel:title,onclick:f});
 const prev=tool("‹","Ảnh trước (←)",()=>go(-1)),next=tool("›","Ảnh sau (→)",()=>go(1));prev.className="nav prev";next.className="nav next";
 const box=$("div",{className:"viewer",role:"dialog",ariaLabel:"Xem ảnh"},stage,
  $("div",{className:"vtop"},info,tool("✕","Đóng (Esc)",close)),prev,next,note,
  $("div",{className:"vbar"},tool("−","Thu nhỏ (-)",()=>zoom(s/1.25)),percent,tool("+","Phóng to (+)",()=>zoom(s*1.25)),tool("Vừa khung","Vừa khung (0)",fit),tool("⟳","Xoay (R)",rotate),tool("⛶","Toàn màn hình (F)",()=>fullscreen(!full)),tool("↗","Mở bằng ứng dụng khác",()=>openFile(items[i]))));
 stage.addEventListener("wheel",e=>{e.preventDefault();zoom(s*Math.exp(-e.deltaY*.0015),...at(e))},{passive:false});
 stage.ondblclick=e=>fitted?zoom(Math.max(1,fitScale()*2.5),...at(e)):fit();
 stage.onpointerdown=e=>{stage.setPointerCapture(e.pointerId);points.set(e.pointerId,at(e))};
 stage.onpointerup=stage.onpointercancel=e=>points.delete(e.pointerId);
 stage.onpointermove=e=>{
  if(!points.has(e.pointerId))return;
  const before=[...points.values()],old=points.get(e.pointerId),now=at(e);points.set(e.pointerId,now);
  if(points.size==1){x+=now[0]-old[0];y+=now[1]-old[1];draw()}
  else{const after=[...points.values()],dist=p=>Math.hypot(p[0][0]-p[1][0],p[0][1]-p[1][1]);zoom(s*dist(after)/(dist(before)||1),(after[0][0]+after[1][0])/2,(after[0][1]+after[1][1])/2)}};
 if(store.get("big")=="1")box.style.zoom=1/1.15;
 addEventListener("keydown",key,true);addEventListener("resize",resize);
 document.body.append(box);document.body.style.overflow="hidden";viewer=box;load()}
// màn chờ khi mở ứng dụng ngoài: chỉ cho mở một lần, ẩn khi ứng dụng hiện lên (hoặc sau 8 giây)
let launching=false;
async function launch(m,url,body){
 if(launching)return;launching=true;
 const start=Date.now(),sub=$("p",{textContent:"Con chờ một chút, không cần bấm thêm nhé!"}),
  box=$("div",{className:"launch",role:"status"},$("div",{className:"launch-card"},
   $("div",{className:"rocket",textContent:"🚀"}),$("strong",{textContent:"Đang mở cho con đây..."}),sub,
   $("div",{className:"dots"},$("i"),$("i"),$("i"))));
 let timer,away=false;
 const hide=()=>{clearTimeout(timer);removeEventListener("blur",left);box.remove();launching=false},
  left=()=>{away=true;clearTimeout(timer);timer=setTimeout(hide,Math.max(1500,3000-(Date.now()-start)))};
 addEventListener("blur",left);
 (document.fullscreenElement||document.body).append(box);
 let r;try{r=await post(url,body)}catch(e){r={error:"Không liên lạc được với ứng dụng."}}
 if(r.error){hide();alert(r.error);return}
 if(!away)timer=setTimeout(hide,8000);
 setTimeout(()=>{sub.textContent="Sắp xong rồi, chờ thêm tí xíu!"},4000);
 if(m.unread)setRead([m],true)}
function openFile(m){return launch(m,"/api/open",{id:m.key})}
// xem tệp ngay trong ứng dụng: PDF, video, nhạc, văn bản; loại khác thì mở ngoài hoặc tải về
async function openDoc(m){
 if(viewer)return;
 const ext=(m.name.split(".").pop()||"").toLowerCase(),body=$("div",{className:"doc"}),err=$("span",{className:"meta"});
 const close=()=>{removeEventListener("keydown",key,true);box.remove();document.body.style.overflow="";viewer=null;if(m.unread)setRead([m],true)};
 const key=e=>{if(e.key=="Escape"){e.preventDefault();close()}};
 const save=$("button",{textContent:"⬇️ Tải về",onclick:async()=>{err.textContent="Đang tải...";const r=await post("/api/save",{id:m.key});err.textContent=r.error||"Đã lưu: "+r.saved}});
 const box=$("div",{className:"reader",role:"dialog",ariaLabel:"Xem tệp"},
  $("div",{className:"rtop"},$("strong",{textContent:m.name}),save,$("button",{textContent:"↗ Mở bằng ứng dụng",onclick:()=>openFile(m)}),$("button",{textContent:"✕ Đóng",onclick:close}),err),body);
 viewer=box;document.body.append(box);document.body.style.overflow="hidden";addEventListener("keydown",key,true);
 const say=t=>body.replaceChildren($("p",{textContent:t}));
 const video=["mp4","webm","mov"].includes(ext),audio=["mp3","m4a","ogg","oga","wav"].includes(ext),plain=["txt","csv"].includes(ext);
 if(!(ext=="pdf"||video||audio||plain))return say("Loại tệp ."+ext+" chưa xem trực tiếp được. Con bấm “Mở bằng ứng dụng” hoặc “Tải về” nhé.");
 say("Đang tải tệp...");
 let src=m.file;
 if(!src){const r=await post("/api/fetch",{id:m.key});if(viewer!==box)return;if(r.error)return say("Chưa tải được tệp này.");src=r.file}
 if(plain){const text=await(await fetch(src)).text();body.replaceChildren($("pre",{textContent:text.slice(0,200000)}))}
 else body.replaceChildren(video?$("video",{src,controls:true}):audio?$("audio",{src,controls:true}):$("iframe",{src,title:m.name}))}
function openLink(e,m,url){e.preventDefault();return launch(m,"/api/link",{url})}
// khung xem lại ảnh bài làm trước khi gửi
let modal=null,shotName=null;
function shotDialog(){
 if(data.shot===shotName)return;shotName=data.shot;modal?.remove();modal=null;
 if(shotName===null)return;
 const err=$("p",{className:"meta"});
 const shut=async()=>{await post("/api/shot/close");last="";refresh()};
 const again=$("button",{textContent:"📸 Chụp lại",onclick:async()=>{await shut();post("/api/capture")}});
 const cancel=$("button",{textContent:"Đóng",onclick:shut});
 const box=$("div",{className:"box",role:"dialog",ariaLabel:"Gửi bài làm"},$("h2",{textContent:"📸 Bài làm của con"}));
 if(!shotName)box.append($("p",{textContent:"Chưa chụp được màn hình. Con thử lại nhé."}),$("div",{className:"row"},again,cancel));
 else{
  box.append($("img",{src:"/shot/"+shotName,alt:"Ảnh vừa chụp"}));
  if(!data.allow_send)box.append($("p",{textContent:"Ảnh đã lưu trên máy. Bố mẹ đang tắt quyền gửi vào nhóm."}),$("div",{className:"row"},again,cancel));
  else{
   const chat=$("select",{ariaLabel:"Gửi vào nhóm"},$("option",{value:"",textContent:"— Chọn nhóm để gửi —"}),...data.chats.map(id=>$("option",{value:id,textContent:data.groups[id]||"Nhóm"})));
   if(data.chats.includes(tab))chat.value=tab;
   const caption=$("input",{placeholder:"Lời nhắn, ví dụ: Con nộp bài Toán ạ",maxLength:500,ariaLabel:"Lời nhắn"});
   const send=$("button",{className:"primary",textContent:"📤 Gửi vào nhóm",onclick:async()=>{
    if(!chat.value){err.textContent="Con chọn nhóm trước nhé.";return}
    if(!confirm("Gửi ảnh này vào nhóm “"+chat.selectedOptions[0].textContent+"”? Mọi người trong nhóm sẽ thấy."))return;
    send.disabled=true;err.textContent="Đang gửi...";
    let r;try{r=await post("/api/send",{shot:shotName,chat:chat.value,caption:caption.value})}catch(e){r={error:"Không liên lạc được với ứng dụng."}}
    send.disabled=false;err.textContent=r.error||"";if(!r.error){last="";await refresh();alert("Đã gửi bài. Giỏi lắm!")}}});
   const who=$("p",{className:"meta"}),sign=()=>who.textContent=data.aliases[chat.value]?"Gửi với tên: "+data.aliases[chat.value]:"";
   chat.onchange=sign;sign();
   box.append(chat,who,caption,$("div",{className:"row"},send,again,cancel),err)}}
 modal=$("div",{className:"modal"},box);document.body.append(modal)}
function inTab(){return data.items.filter(m=>tab=="all"||String(m.chat_id)==tab)}
function shown(){return ordered(inTab().filter(m=>{const h=haystack(m);return FILTERS[filter][1](m)&&words().every(w=>h.includes(w))}))}
function setPicking(on){picking=on;picked.clear();list()}
function toggle(id){picked.has(id)?picked.delete(id):picked.add(id);list()}
async function remove(){
 if(!picked.size||!confirm("Xoá "+picked.size+" tin khỏi máy này? Không khôi phục được."))return;
 await post("/api/delete",{ids:[...picked]});picking=false;picked.clear();last="";await refresh();list()}
// thu chữ của tab đang chọn cho vừa một dòng; tên quá dài mới hiện dấu …
function fitTab(){
 const t=ui?.tabs.querySelector(".on .label");if(!t)return;t.style.fontSize="";
 let size=parseFloat(getComputedStyle(t).fontSize);
 while(t.scrollWidth>t.clientWidth&&size>10.5)t.style.fontSize=(size-=.5)+"px"}
function unreadAlert(){
 const n=data.items.filter(m=>m.unread).length,tabs=id=>data.items.filter(m=>m.unread&&(id=="all"||String(m.chat_id)==id)).length;
 document.title=(n?"("+n+") ":"")+"Smart Học Tập";
 ui.alert.hidden=picking;ui.alert.classList.toggle("done",!n);
 ui.alertText.textContent=n?"🔔 "+n+" tin chưa đọc":"🎉 Đã đọc hết";
 ui.see.hidden=ui.readAll.hidden=!n;
 [...ui.tabs.children].forEach(b=>{const c=tabs(b.dataset.id);if(c)b.append($("b",{className:"badge",textContent:c}))});
 fitTab()}
function card(m){
 const time=new Date(m.time*1000).toLocaleTimeString("vi-VN",{hour:"2-digit",minute:"2-digit"});
 const a=$("article",{},$("div",{className:"meta",textContent:m.sender+(tab=="all"&&data.chats.length>1?" · "+(data.groups[m.chat_id]||m.group):"")+" · "+time+(sort=="important"||sort=="subject"||words().length?" · "+new Date(m.time*1000).toLocaleDateString("vi-VN"):"")+(m.edited?" · đã sửa":"")}));
 if(m.text)a.append(linkify(m.text));
 if(m.kind=="image"&&m.file)a.append($("img",{loading:"lazy",decoding:"async",src:m.file,alt:"Ảnh trong nhóm",onclick:()=>openViewer(m)}));
 else if(m.name){
  const ext=(m.name.split(".").pop()||"?").slice(0,4).toUpperCase();
  const note=m.allowed?"👉 Bấm vào đây để xem hoặc tải về":m.size>104857600?"Tệp quá 100 MB, hãy nhờ bố mẹ tải giúp":"Loại tệp này bị chặn để an toàn";
  a.append($("button",{className:"file",onclick:()=>m.allowed&&(isImage(m)?openViewer(m):openDoc(m))},$("span",{className:"ext",textContent:ext}),$("span",{},mark(m.name),$("div",{className:"meta",textContent:note}))));
 }
 if(m.unread){a.classList.add("unread");a.prepend($("span",{className:"new",textContent:"MỚI"}))}
 a.querySelectorAll("a").forEach(l=>l.addEventListener("click",e=>openLink(e,m,l.href_raw)));
 if(!picking)a.append($("button",{className:"mark"+(m.unread?" todo":""),textContent:m.unread?"✓ Con đọc rồi":"Đã đọc ✓",title:m.unread?"":"Bấm để đánh dấu chưa đọc",onclick:()=>setRead([m],m.unread)}));
 if(picking){
  a.classList.add("picking");if(picked.has(m.key))a.classList.add("chosen");
  a.prepend($("input",{type:"checkbox",checked:picked.has(m.key),ariaLabel:"Chọn tin"}));
  a.addEventListener("click",e=>{e.preventDefault();e.stopPropagation();setTimeout(()=>toggle(m.key))},true)}
 return a}

function list(){
 const items=shown();
 const name=id=>data.groups[id]||"Nhóm";
 ui.title.textContent=tab=="all"?(data.chats.length>1?"Tất cả nhóm":name(data.chats[0])):name(tab);
 ui.tabs.hidden=ui.groupHead.hidden=data.chats.length<2;
 ui.tabs.replaceChildren(...["all",...data.chats].map(id=>$("button",{className:id==tab?"on":"",title:id=="all"?"":name(id),value:id,onclick:()=>{tab=id;limit=PAGE_SIZE;picked.clear();list();scrollTo(0,document.body.scrollHeight)}},$("span",{className:"label",textContent:id=="all"?"Tất cả nhóm":name(id)}))));
 [...ui.tabs.children].forEach(b=>b.dataset.id=b.value);unreadAlert();
 { // giữ nhóm đang chọn luôn nằm trong khung danh sách
  const on=ui.tabs.querySelector(".on"),a=on?.getBoundingClientRect(),b=ui.tabs.getBoundingClientRect();
  if(a&&(a.top<b.top||a.bottom>b.bottom))ui.tabs.scrollTop+=a.top-b.top-4}
 ui.bar.hidden=!picking;
 ui.count.textContent="Đã chọn "+picked.size;
 ui.list.className=filter=="image"?"grid":"";
 ui.list.replaceChildren();let day="";
 // chỉ vẽ một phần để mở nhanh; luôn gồm tin mới nhất
 const asc=sort=="old"&&!words().length,seq=asc?[...items].reverse():items;
 let newest=0;seq.forEach((m,i)=>{if(m.time>seq[newest].time)newest=i});
 const count=Math.max(limit,newest+1),part=seq.slice(0,count);if(asc)part.reverse();
 const more=()=>$("button",{className:"pick",textContent:"⬇️ Xem thêm "+(items.length-part.length)+" tin",onclick:()=>{const h=document.body.scrollHeight,y=scrollY;limit=count+PAGE_SIZE;list();scrollTo(0,asc?y+document.body.scrollHeight-h:y)}});
 if(asc&&items.length>part.length)ui.list.append(more());
 for(const m of part){const d=section(m);
  if(d!=day)ui.list.append($("div",{className:"day",textContent:day=d}));const c=card(m);c.dataset.time=m.time;ui.list.append(c)}
 if(!asc&&items.length>part.length)ui.list.append(more());
 if(!items.length)ui.list.append($("div",{className:"day",textContent:filter=="unread"?"🎉 Không còn tin chưa đọc.":"🔍 Chưa có nội dung nào."}));
 for(const [k,b] of Object.entries(ui.nav)){b.classList.toggle("on",k==filter);b.lastChild.textContent=inTab().filter(FILTERS[k][1]).length}
 fillComposer();requestAnimationFrame(arrow)
}
// cửa sổ rất hẹp: cột trái nằm trên, nên đưa nhóm vào thanh ghim để luôn thấy
const narrow=matchMedia("(max-width:700px)");
function placeTabs(){if(!ui)return;narrow.matches?ui.bar.before(ui.tabs):ui.groupHead.after(ui.tabs)}
narrow.addEventListener("change",placeTabs);
function composer(){
 const to=$("select",{ariaLabel:"Gửi vào nhóm",onchange:()=>{note.textContent="";fillComposer()}}),note=$("div",{className:"meta cnote"});
 const text=$("textarea",{rows:1,maxLength:4000,ariaLabel:"Tin nhắn",oninput:()=>{note.textContent="";text.style.height="auto";text.style.height=Math.min(text.scrollHeight+4,120)+"px"},
  onkeydown:e=>{if(e.key=="Enter"&&!e.shiftKey&&!e.isComposing){e.preventDefault();send.click()}}});
 const target=()=>to.hidden?(tab=="all"?data.chats[0]:tab):to.value;
 const send=$("button",{className:"send",textContent:"📤 Gửi",onclick:async()=>{
  const chat=target(),body=text.value.trim();
  if(!body){text.focus();return}
  if(!chat){note.textContent="Con chọn nhóm trước nhé.";to.focus();return}
  send.disabled=true;note.textContent="Đang gửi...";
  let r;try{r=await post("/api/send",{chat,caption:body})}catch(e){r={error:"Không liên lạc được với ứng dụng."}}
  send.disabled=false;note.textContent=r.error||"";
  if(!r.error){text.value="";text.style.height="auto";last="";await refresh();pinNewest()}}});
 const shot=$("button",{textContent:"📸",title:"Chụp bài làm",ariaLabel:"Chụp bài làm",onclick:()=>post("/api/capture")});
 ui.to=to;ui.text=text;ui.snap=shot;
 return ui.compose=$("div",{className:"compose"},note,$("div",{className:"crow"},to,text,shot,send))}
function fillComposer(){
 ui.compose.hidden=!data.allow_send||picking;ui.snap.hidden=!data.capture;
 const to=ui.to,sign=JSON.stringify([data.chats,data.groups]);
 if(to.dataset.sign!==sign){const old=to.value;to.dataset.sign=sign;
  to.replaceChildren($("option",{value:"",textContent:"Chọn nhóm…"}),...data.chats.map(id=>$("option",{value:id,textContent:data.groups[id]||"Nhóm"})));
  to.value=data.chats.includes(old)?old:""}
 to.hidden=tab!="all"||data.chats.length<2;
 const chat=to.hidden?(tab=="all"?data.chats[0]:tab):to.value,as=data.aliases[chat]?" với tên "+data.aliases[chat]:"";
 ui.text.placeholder=to.hidden?"Nhắn vào "+(data.groups[chat]||"nhóm")+as+"…":"Nhập tin nhắn"+as+"…"}
function shell(){
 ui={nav:{},list:$("div"),count:$("span"),tabs:$("div",{className:"tabs"}),alertText:$("strong"),title:$("h2"),status:$("button",{className:"status",type:"button",title:"Đối chiếu toàn bộ tin với Telegram",onclick:async()=>{if(!confirm("Đối chiếu toàn bộ lịch sử với Telegram? Tin đã xoá trên Telegram sẽ bị xoá khỏi PC; tin PC đã xoá nhưng còn trên Telegram sẽ được khôi phục."))return;ui.status.disabled=true;ui.status.textContent="Đang đối chiếu Telegram...";let r;try{r=await post("/api/reconcile",{})}catch(e){r={error:"Không liên lạc được với ứng dụng."}}ui.status.disabled=false;if(r.error)alert(r.error);last="";refresh()}})};
 const resizeHandle=$("div",{className:"sidebar-resize",role:"separator",tabIndex:0,ariaLabel:"Kéo để thay đổi độ rộng thanh công cụ bên trái",title:"Kéo trái/phải để thay đổi độ rộng"});
 const applySidebarWidth=value=>{const width=Math.max(180,Math.min(420,Number(value)||250));document.querySelector(".app")?.style.setProperty("--sidebar-width",width+"px");return width};
 const savedWidth=Number(store.get("sidebarWidth"));let drag=null;
 resizeHandle.addEventListener("pointerdown",e=>{if(e.pointerType==="mouse"&&e.button!==0)return;const appEl=document.querySelector(".app");if(!appEl)return;drag={x:e.clientX,width:parseFloat(getComputedStyle(appEl).gridTemplateColumns)||250};resizeHandle.setPointerCapture(e.pointerId);document.body.classList.add("resizing-sidebar");e.preventDefault()});
 resizeHandle.addEventListener("pointermove",e=>{if(!drag)return;const width=applySidebarWidth(drag.width+e.clientX-drag.x);store.set("sidebarWidth",String(width))});
 const stopResize=()=>{drag=null;document.body.classList.remove("resizing-sidebar")};resizeHandle.addEventListener("pointerup",stopResize);resizeHandle.addEventListener("pointercancel",stopResize);
 resizeHandle.addEventListener("keydown",e=>{if(!["ArrowLeft","ArrowRight","Home","End"].includes(e.key))return;e.preventDefault();const appEl=document.querySelector(".app");let width=parseFloat(getComputedStyle(appEl).gridTemplateColumns)||250;width=e.key==="Home"?180:e.key==="End"?420:width+(e.key==="ArrowRight"?10:-10);width=applySidebarWidth(width);store.set("sidebarWidth",String(width))});
 const nav=$("nav");
 for(const [k,[label]] of Object.entries(FILTERS))nav.append(ui.nav[k]=$("button",{onclick:()=>{filter=k;limit=PAGE_SIZE;picked.clear();list()}},$("span",{className:"ico i-"+k,textContent:label.slice(label.indexOf(" ")+1)}),$("span")));
 const tool=(t,f)=>$("button",{textContent:t,onclick:f});
 ui.bar=$("div",{className:"bar",hidden:true},ui.count,
  tool("Chọn tất cả",()=>{shown().forEach(m=>picked.add(m.key));list()}),
  $("button",{className:"danger",textContent:"Xoá",onclick:remove}),
  tool("Huỷ",()=>setPicking(false)));
 ui.see=tool("👀 Xem",()=>{filter="unread";tab="all";query="";search.value="";list();scrollTo(0,0)});
 ui.readAll=tool("✓ Đọc hết",()=>confirm("Đánh dấu tất cả tin là đã đọc?")&&setRead(data.items.filter(m=>m.unread),true));
 ui.alert=$("div",{className:"alert",role:"status"},ui.alertText,ui.see,ui.readAll);
 const parent=$("details",{},$("summary",{textContent:"Dành cho bố mẹ"}),
  tool("⚙️ Cài đặt nhóm",()=>{choosing=true;draft=null;ui=null;setup()}),
  tool("🗑️ Xoá tin",()=>setPicking(!picking)));
 ui.auto=tool("",async()=>{await post("/api/autostart",{on:!data.autostart});last="";refresh()});
 parent.append(ui.auto);
 ui.check=tool("🔄 Cập nhật ứng dụng",async()=>{ui.note.textContent="Đang kiểm tra cập nhật...";await post("/api/update",{install:true});setTimeout(()=>{last="";refresh()},1500)});ui.note=$("div",{className:"meta"});
 parent.append(ui.check,ui.note);
 ui.parent=parent.firstChild;
 ui.shot=tool("Chụp bài làm",()=>post("/api/capture"));ui.shot.className="ico i-shot";
 const icon=(b,k)=>(b.className="ico i-"+k,b);
 const foot=$("div",{className:"foot"},ui.shot,parent,
  data.app?"":tool("🔔 Bật thông báo",()=>window.Notification&&Notification.requestPermission()),
  themePicker(),
  icon(tool("Chữ to / nhỏ",()=>{const big=store.get("big")!="1";store.set("big",big?"1":"0");setBig(big)}),"zoom"),
  icon(tool("Thoát",async()=>{await post("/api/quit");document.getElementById("root").replaceChildren($("div",{className:"box",textContent:"Đã thoát. Bạn có thể đóng cửa sổ này."}));clearInterval(timer)}),"quit"));
 const search=$("input",{id:"search",placeholder:"🔍 Gõ để tìm bài học...",value:query,oninput:e=>{query=e.target.value;picked.clear();limit=PAGE_SIZE;clearTimeout(typing);typing=setTimeout(list,200)}});
 document.getElementById("root").replaceChildren($("div",{className:"app"},$("aside",{},resizeHandle,$("h1",{className:"brand"},$("img",{src:"data:image/png;base64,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",alt:""}),$("div",{},$("div",{textContent:"Smart Học Tập"}),ui.greet=$("div",{className:"greet"}))),ui.groupHead=$("div",{className:"head",textContent:"NHÓM"}),ui.tabs,$("div",{className:"head",textContent:"XEM"}),nav,foot),$("main",{},ui.sticky=$("div",{className:"sticky"},$("header",{},ui.title,ui.status,ui.alert),$("div",{className:"tools"},search,$("select",{ariaLabel:"Sắp xếp tin",onchange:e=>{sort=e.target.value;store.set("sort",sort);list();scrollTo(0,sort=="old"?document.body.scrollHeight:0)}},...Object.entries(SORTS).map(([k,t])=>$("option",{value:k,textContent:t,selected:k==sort})))),ui.bar),ui.list,composer()),ui.down=$("button",{className:"down",textContent:"↓",title:"Đến tin mới nhất",ariaLabel:"Đến tin mới nhất",hidden:true,onclick:()=>{pinNewest();arrow()}})));
 if(savedWidth)applySidebarWidth(savedWidth);
 placeTabs();
 new ResizeObserver(fitTab).observe(ui.tabs);
}
function newDraft(){return {api_id:"",api_hash:"",phone:"",code:"",password:"",pin:"",sent:false,needPassword:false,groups:null,order:[],on:new Set(),names:{}}}
function close(){choosing=false;draft=null;drawn="";last="";refresh()}
const field=(key,placeholder,type="text")=>$("div",{className:"row"},$("input",{type,placeholder,value:draft[key],ariaLabel:placeholder,oninput:e=>draft[key]=e.target.value}));
// nút gọi máy chủ: khoá trong lúc chờ, hiện lỗi nếu có
function action(text,url,body,done,err){return $("button",{className:"primary",textContent:text,onclick:async e=>{const b=e.target;b.disabled=true;err.textContent="Đang xử lý...";
 let r;try{r=await post(url,body())}catch(x){r={error:"Không liên lạc được với ứng dụng."}}
 b.disabled=false;err.textContent=r.error||"";if(!r.error)done(r)}})}
function redraw(){drawn="";setup()}
function loginForm(box){
 const err=$("p",{className:"meta"});
 box.append($("h2",{textContent:"Đăng nhập Telegram (dành cho bố mẹ)"}),
  $("p",{className:"meta"},"Nên dùng tài khoản phụ chỉ vào nhóm học. Lấy api_id và api_hash tại ",$("a",{href:"https://my.telegram.org",target:"_blank",textContent:"my.telegram.org"}),"."),
  field("api_id","api_id"),field("api_hash","api_hash"),field("phone","Số điện thoại, ví dụ +84912345678","tel"),
  field("pin",data.has_pin?"Mã PIN của bố mẹ":"Đặt mã PIN của bố mẹ (ít nhất 4 ký tự)","password"),
  action(draft.sent?"Gửi lại mã":"Gửi mã","/api/login/code",()=>draft,()=>{draft.sent=true;redraw()},err));
 if(draft.sent){
  box.append(field("code","Mã Telegram vừa gửi"));
  if(draft.needPassword)box.append(field("password","Mật khẩu xác minh 2 bước","password"));
  box.append(action("Đăng nhập","/api/login",()=>draft,r=>{if(r.need_password){draft.needPassword=true;redraw()}else{draft.code=draft.password="";unlock()}},err))}
 box.append(err)}
function useGroups(found){
 draft.groups=found;
 draft.order=[...data.chats.filter(id=>id in found),...Object.keys(found).filter(id=>!data.chats.includes(id))];
 draft.on=new Set(data.chats.filter(id=>id in found));
 draft.names=Object.fromEntries(draft.order.map(id=>[id,data.groups[id]||found[id]]));
 redraw()}
async function unlock(){const r=await post("/api/unlock",{pin:draft.pin});last="";await refresh();if(draft&&!r.error)useGroups(r.groups)}
function pinForm(box){
 const err=$("p",{className:"meta"});
 box.append($("h2",{textContent:"Dành cho bố mẹ"}),field("pin","Mã PIN","password"),
  action("Mở cài đặt","/api/unlock",()=>({pin:draft.pin}),r=>useGroups(r.groups),err),err)}
function groupForm(box){
 box.append($("h2",{textContent:"Cài đặt nhóm"}),$("p",{className:"meta",textContent:"Chỉ nhóm được tick mới hiện cho con. Sửa tên hoặc bấm mũi tên để sắp xếp."}));
 draft.aliases??={...data.aliases};
 const rows=$("div");
 const draw=()=>rows.replaceChildren(...draft.order.map((id,n)=>{
  const move=d=>{const o=draft.order;[o[n],o[n+d]]=[o[n+d],o[n]];draw()};
  return $("div",{className:"row group"},
   $("input",{type:"checkbox",ariaLabel:"Hiện nhóm",checked:draft.on.has(id),onchange:e=>e.target.checked?draft.on.add(id):draft.on.delete(id)}),
   $("input",{value:draft.names[id],placeholder:draft.groups[id],ariaLabel:"Tên nhóm",maxLength:60,oninput:e=>draft.names[id]=e.target.value}),
   $("input",{className:"alias",value:draft.aliases[id]||"",placeholder:"Tên khi con nhắn (vd: chị Ngọc)",ariaLabel:"Tên gửi kèm",maxLength:40,oninput:e=>draft.aliases[id]=e.target.value}),
   $("button",{textContent:"↑",ariaLabel:"Đưa lên",disabled:n==0,onclick:()=>move(-1)}),
   $("button",{textContent:"↓",ariaLabel:"Đưa xuống",disabled:n==draft.order.length-1,onclick:()=>move(1)}))}));
 draw();
 const err=$("p",{className:"meta"});
 const repo=$("input",{value:draft.repo??data.repo,placeholder:"tài_khoản/tên_kho",ariaLabel:"Kho GitHub cập nhật",oninput:e=>draft.repo=e.target.value});
 const saved=$("p",{className:"meta"});
 box.append($("h2",{textContent:"Cập nhật từ xa"}),$("div",{className:"row"},repo),
  action("Lưu nguồn cập nhật","/api/repo",()=>({pin:draft.pin,repo:repo.value}),()=>{saved.textContent="Đã lưu.";last="";refresh()},saved),saved,$("h2",{textContent:"Nhóm hiển thị"}));
 draft.allow??=data.allow_send;
 draft.greeting??=data.greeting;
 box.append($("h2",{textContent:"Lời chúc khi mở ứng dụng"}),$("div",{className:"row"},$("input",{value:draft.greeting,maxLength:80,placeholder:"Để trống nếu không muốn hiện",ariaLabel:"Lời chúc",oninput:e=>draft.greeting=e.target.value})));
 box.append(rows,draft.order.length?"":$("p",{textContent:"Tài khoản này chưa ở trong nhóm nào."}),
  $("label",{className:"pick row"},$("input",{type:"checkbox",checked:draft.allow,onchange:e=>draft.allow=e.target.checked}),$("span",{textContent:"Cho phép con gửi tin nhắn và ảnh bài làm vào nhóm (gửi bằng tài khoản đang đăng nhập)"})),
  action("Lưu","/api/groups",()=>({pin:draft.pin,allow_send:draft.allow,aliases:draft.aliases,greeting:draft.greeting,chats:draft.order.filter(id=>draft.on.has(id)),names:Object.fromEntries(Object.entries(draft.names).filter(([id,v])=>v!=draft.groups[id]))}),()=>{tab="all";picked.clear();known=null;close()},err),
  err,$("button",{textContent:"Đăng xuất Telegram",onclick:async()=>{if(!confirm("Đăng xuất khỏi Telegram trên máy này?"))return;const r=await post("/api/logout",{pin:draft.pin});if(r.error){err.textContent=r.error;return}draft=null;last="";refresh()}}))}
function setup(){
 draft=draft||newDraft();
 const sign=JSON.stringify([data.setup,!!draft.groups]);
 if(sign==drawn&&document.querySelector(".box"))return;drawn=sign;
 const box=$("div",{className:"box"});
 if(!data.setup)loginForm(box);else if(draft.groups)groupForm(box);else pinForm(box);
 if(data.setup&&data.chats.length)box.append($("button",{textContent:"Quay lại",onclick:close}));
 box.append($("p",{className:"meta",textContent:"Giao diện"}),themePicker());
 document.getElementById("root").replaceChildren(box)}

// kéo tới tin mới nhất, dù đang sắp xếp kiểu gì; giữ vị trí khi ảnh tải xong muộn
let opened=null,pinUntil=0;
history.scrollRestoration="manual";
function newestCard(){
 const cards=[...ui.list.querySelectorAll("article")];
 return cards.length?cards.reduce((a,b)=>+b.dataset.time>+a.dataset.time?b:a):null}
function toNewest(){newestCard()?.scrollIntoView({block:"center"})}
// chỉ hiện mũi tên khi tin mới nhất đang nằm ngoài màn hình
function arrow(){
 if(!ui)return;const c=newestCard(),r=c&&c.getBoundingClientRect();
 const top=ui.sticky.getBoundingClientRect().bottom,bottom=ui.compose.hidden?innerHeight:ui.compose.getBoundingClientRect().top;
 ui.down.style.bottom=ui.compose.hidden?"20px":ui.compose.offsetHeight+12+"px";
 ui.down.hidden=!r||(r.top<bottom&&r.bottom>top)}
addEventListener("scroll",arrow,{passive:true});addEventListener("resize",arrow);
document.addEventListener("load",e=>{if(e.target.tagName=="IMG")arrow()},true);
function pinNewest(){pinUntil=Date.now()+4000;toNewest()}
document.addEventListener("load",e=>{if(e.target.tagName=="IMG"&&ui&&!viewer&&Date.now()<pinUntil)toNewest()},true);
for(const t of ["wheel","touchstart","mousedown","keydown"])addEventListener(t,()=>pinUntil=0,{passive:true});
async function refresh(){
 let text;try{const res=await fetch("/api/state"+(last&&sig?"?v="+sig:""));if(res.status==204)return;text=await res.text()}catch(e){if(ui)ui.status.textContent="Ứng dụng đã tắt";return}
 if(text==last)return;last=text;data=JSON.parse(text);sig=data.sig;
 if(!data.setup||!data.chats.length||choosing){ui=null;return setup()}
 if(!ui)shell();
 ui.status.textContent=(data.status=="online"?"● Đang cập nhật":data.status)+"  ↻";
 ui.note.textContent="Phiên bản "+data.version+(data.note?" · "+data.note:"");
 ui.parent.textContent="Dành cho bố mẹ"+(data.update?" 🔴":"");
 ui.check.textContent=data.update?"⬇️ Cập nhật lên bản "+data.update:"🔄 Cập nhật ứng dụng";
 ui.greet.textContent=data.greeting;ui.greet.hidden=!data.greeting;
 ui.shot.hidden=!data.capture;shotDialog();
 ui.auto.hidden=data.autostart===null;
 ui.auto.textContent=data.autostart?"✅ Tự chạy khi bật máy (bấm để tắt)":"▶️ Bật tự chạy khi bật máy";
 const ids=new Set(data.items.map(m=>m.key));
 const fresh=known?data.items.filter(m=>!known.has(m.key)):[];known=ids;
 if(fresh.length&&window.Notification&&Notification.permission=="granted"){const m=fresh[fresh.length-1];new Notification(m.sender,{body:m.text||m.name})}
 const atEnd=innerHeight+scrollY>=document.body.scrollHeight-80,first=!ui.list.childElementCount;
 const reopened=opened!==null&&data.opened!==opened&&!viewer&&!picking;opened=data.opened;
 if(reopened){filter=tab="all";query="";document.getElementById("search").value=""}
 list();
 if(first||reopened)pinNewest();else if(sort=="old"&&!words().length&&atEnd&&fresh.length)scrollTo(0,document.body.scrollHeight)}
const timer=setInterval(refresh,1000);refresh();
</script></body></html>"""


MINI = r"""<!doctype html><html lang="vi"><head><meta charset="utf-8"><title>Tin mới</title><style>
*{box-sizing:border-box}body{margin:0;height:100vh;display:flex;gap:6px;padding:6px;background:#26304d;font:700 15px "Segoe UI",system-ui,sans-serif;overflow:hidden;user-select:none}
button{font:inherit;border:0;border-radius:14px;cursor:pointer;color:#fff;background:#5b4be0}#open{flex:1}#open.new{background:#d92d5b;animation:blink 1s infinite alternate}#shot{background:#1f8a4c}button[hidden]{display:none}
@keyframes blink{to{filter:brightness(1.35)}}
</style></head><body><button id="open">📚 Mở bài học</button><button id="shot" title="Chụp màn hình bài làm" hidden>📸 Chụp bài</button><script>
const post=u=>fetch(u,{method:"POST",headers:{"X-App":"1"},body:"{}"});
const open_=document.getElementById("open"),shot=document.getElementById("shot");
open_.onclick=()=>post("/api/show");shot.onclick=()=>post("/api/capture");
async function poll(){try{const d=await(await fetch("/api/mini")).json();open_.textContent=d.unread?"🔔 "+d.unread+" tin mới":"📚 Mở bài học";open_.classList.toggle("new",d.unread>0);shot.hidden=!d.capture}catch(e){}}
setInterval(poll,1000);poll();
</script></body></html>"""


def on_closing():
    """Bấm X: chỉ ẩn cửa sổ để tiếp tục nhận tin."""
    if app["quitting"]:
        return True

    def hide():
        app["window"].hide()
        app["hidden"] = True
        show_mini()

    threading.Timer(0.1, hide).start()  # gọi ngoài trình xử lý để tránh treo
    return False


def on_minimized():
    app["minimized"] = True
    threading.Timer(0.1, show_mini).start()


def on_restored():
    app["minimized"] = app["hidden"] = False
    if app["mini"]:
        threading.Timer(0.1, app["mini"].hide).start()


def allow_shutdown():
    """Đừng chặn Windows tắt máy hay đăng xuất."""
    if os.name != "nt":
        return
    try:
        app["window"].events.loaded.wait(30)
        from System.Windows.Forms import CloseReason

        def closing(sender, args):
            if args.CloseReason == CloseReason.WindowsShutDown:
                args.Cancel = False

        app["window"].native.FormClosing += closing
        if app["mini"]:
            app["mini"].events.loaded.wait(30)
            app["mini"].native.FormClosing += closing
            show_mini()  # trường hợp khởi động ở chế độ nền
    except Exception:
        pass


def run_window(background):
    """Mở cửa sổ riêng, chờ tới khi thoát. Trả về False nếu không dùng được pywebview."""
    try:
        import webview
        app["window"] = webview.create_window("Smart Học Tập", URL, width=1100, height=750,
                                              min_size=(420, 500), hidden=background,
                                              text_select=True)
        app["hidden"] = background
        app["window"].events.closing += on_closing
        app["window"].events.minimized += on_minimized
        app["window"].events.restored += on_restored
        app["window"].events.maximized += on_restored
        try:  # nút nổi ở góc màn hình; lỗi thì ứng dụng vẫn chạy như cũ
            app["mini"] = webview.create_window("Smart Học Tập - tin mới", URL + "mini", width=260, height=76,
                                                min_size=(200, 60), frameless=True, on_top=True,
                                                resizable=False, hidden=True)
            app["mini"].events.closing += lambda: app["quitting"]
        except Exception:
            app["mini"] = None
        # private_mode=False: nhớ giao diện, cỡ chữ, cách sắp xếp
        webview.start(allow_shutdown, private_mode=False, storage_path=str(BASE / "webview"))
        return True
    except Exception:
        app["window"] = app["mini"] = None
        return False


def release_files():
    """Dùng khi đóng gói: ghi số phiên bản cho bộ cài, rồi ghi version.json."""
    if "--version-iss" in sys.argv:
        (BASE / "version.iss").write_text(f'#define VER "{VERSION}"\n', encoding="ascii")
    else:
        setup = BASE / "installer" / SETUP
        info = {"version": VERSION, "sha256": hashlib.sha256(setup.read_bytes()).hexdigest()}
        (setup.parent / "version.json").write_text(json.dumps(info), encoding="utf-8")


def main():
    if "--version-iss" in sys.argv or "--manifest" in sys.argv:
        return release_files()
    background = "--background" in sys.argv
    try:
        server = Server(("127.0.0.1", PORT), Handler)
    except OSError:  # ứng dụng đang chạy sẵn: gọi cửa sổ của nó ra
        if not background:
            try:
                req = urllib.request.Request(URL + "api/show", data=b"{}",
                                             headers={"X-App": "1"})
                urllib.request.urlopen(req, timeout=5).close()
            except Exception:
                pass
        return
    load()
    start_telegram()
    threading.Thread(target=update_loop, daemon=True).start()
    serving = threading.Thread(target=server.serve_forever, daemon=True)
    serving.start()
    if "--no-window" not in sys.argv:
        if run_window(background):
            server.shutdown()
            return
        open_window()  # dự phòng khi chưa cài pywebview
    serving.join()


if __name__ == "__main__":
    main()
