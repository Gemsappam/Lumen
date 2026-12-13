"""
Telegram channel as persistent storage.

Bothost can wipe the container on every rebuild. So:
- after any change (debounced ~60 s) we zip the DB + master xlsx + drafts and post it
  to a private channel, pinned;
- on startup, if there's no local DB, we download the pinned archive and restore it.

The channel doubles as a history of backups: every post is a snapshot you can roll back to
(download the zip, send it back... or just pin an older one and restart).
"""
import asyncio
import io
import os
import sqlite3
import zipfile
from datetime import datetime

from aiogram.types import BufferedInputFile

from .config import DATA_DIR, MASTER_XLSX

BACKUP_CHAT_ID = os.getenv("BACKUP_CHAT_ID", "").strip()
DB_PATH = DATA_DIR / "lumen.db"
DEBOUNCE_SEC = 60
MIN_GAP_SEC = 60           # at most one automatic backup per minute (deploys wipe the disk — don't sit on changes)
HASH_FILE = DATA_DIR / ".last_backup_hash"
FIX_BUDGET = 6_000_000          # bytes of /fix originals per backup
TG_LIMIT = 19_500_000           # Telegram: a bot can download files up to 20 MB
BLOCKED = ""                    # set when restore failed: never overwrite the good backup with an empty DB

_dirty = asyncio.Event()
DATA_VERSION = 0                # bumped on every DB commit that wrote something (lets periodic jobs skip idle ticks)
_LOOP = None                    # the bot's event loop (set by backup_loop) — mark_dirty is called from threads too


def mark_dirty():
    """Safe from any thread: FastAPI handlers, to_thread work, the SQLAlchemy commit hook."""
    loop = _LOOP
    if loop is None:
        _dirty.set()
        return
    try:
        if asyncio.get_running_loop() is loop:
            _dirty.set()
            return
    except RuntimeError:
        pass
    try:
        loop.call_soon_threadsafe(_dirty.set)
    except RuntimeError:            # loop closed (shutdown)
        pass


# volatile bookkeeping in settings.json (scheduler slots, mail cursor) — kept in the zip, but a change there alone
# is not a reason to post a new backup
_VOLATILE = ("last_", "smart_day", "gmail_since", "gmail_seen", "arr_snooze")


def _settings_for_hash() -> bytes:
    import json
    p = DATA_DIR / "settings.json"
    try:
        d = json.loads(p.read_text())
    except Exception:
        return p.read_bytes() if p.exists() else b""
    return json.dumps({k: v for k, v in d.items() if not k.startswith(_VOLATILE)}, sort_keys=True,
                      ensure_ascii=False).encode()


def _make_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        if DB_PATH.exists():
            # consistent copy even if a write is happening right now
            snap = DATA_DIR / "_snapshot.db"
            src, dst = sqlite3.connect(DB_PATH), sqlite3.connect(snap)
            src.backup(dst)
            src.close(); dst.close()
            z.write(snap, "lumen.db")
            snap.unlink()
        if MASTER_XLSX.exists():
            z.write(MASTER_XLSX, "учет.xlsx")
        if (DATA_DIR / "settings.json").exists():
            z.write(DATA_DIR / "settings.json", "settings.json")
        for p in (DATA_DIR / "drafts").glob("*.json"):
            z.write(p, f"drafts/{p.name}")
        for p in (DATA_DIR / "breakdowns").glob("*"):  # consolidation sheets (packing needs them) — small
            if p.is_file() and p.stat().st_size < 5_000_000:
                z.write(p, f"breakdowns/{p.name}")
        # originals for /fix: only the newest, within a budget — Telegram lets a bot DOWNLOAD at most 20 MB,
        # a bigger backup can't be restored at all
        # newest first by upload id (file mtimes are reset by every restore, ids are not)
        budget = FIX_BUDGET
        def _num(p):
            return int(p.stem) if p.stem.isdigit() else 0
        fs = sorted((p for p in (DATA_DIR / "fixsrc").glob("*") if p.is_file()), key=lambda p: -_num(p))
        for p in fs:
            sz = p.stat().st_size
            if sz > budget:
                continue
            z.write(p, f"fixsrc/{p.name}")
            budget -= sz
    return buf.getvalue()


def _unzip(data: bytes):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for name in z.namelist():
            if name.startswith("/") or ".." in name:
                continue
            target = DATA_DIR / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(z.read(name))


def _content_hash() -> str:
    """What the backup would contain — the DB as SQL text (not its pages), settings, drafts, master file."""
    import hashlib
    h = hashlib.sha256()
    if DB_PATH.exists():
        con = sqlite3.connect(DB_PATH)
        try:
            for line in con.iterdump():
                h.update(line.encode())
        finally:
            con.close()
    h.update(b"settings.json"); h.update(_settings_for_hash())
    for p in [MASTER_XLSX] + sorted((DATA_DIR / "drafts").glob("*.json")) \
            + sorted((DATA_DIR / "breakdowns").glob("*.xlsx")):
        if p.exists():
            h.update(p.name.encode()); h.update(p.read_bytes())
    return h.hexdigest()


async def backup_now(bot, reason: str = "auto", force: bool = False):
    """Posts a backup ONLY if something really changed since the last one (manual /backup: always)."""
    if not (bot and BACKUP_CHAT_ID):
        return False
    digest = await asyncio.to_thread(_content_hash)
    last = HASH_FILE.read_text().strip() if HASH_FILE.exists() else ""
    if not force and digest == last:
        return False
    if BLOCKED:
        print(f"[lumen] backup REFUSED: {BLOCKED}", flush=True)
        return False
    data = await asyncio.to_thread(_make_zip)
    if len(data) > TG_LIMIT:
        global FIX_BUDGET
        FIX_BUDGET = 0                         # emergency: DB + sheets only
        data = await asyncio.to_thread(_make_zip)
        print(f"[lumen] backup too big, /fix originals dropped -> {len(data) // 1024} KB", flush=True)
        if len(data) > TG_LIMIT:               # still too big: a bot can't download it back — never pin it
            print(f"[lumen] backup REFUSED: {len(data) // 1024} KB > Telegram download limit", flush=True)
            for uid in _admins():
                try:
                    await bot.send_message(uid, f"🚨 Бэкап {len(data) // 1_000_000} МБ — больше лимита Telegram (20 МБ), "
                                                "его нельзя было бы восстановить. Не закрепил старый. Напиши разработчику.")
                except Exception:
                    pass
            return False
    name = f"lumen_{datetime.now():%Y-%m-%d_%H-%M}.zip"
    msg = await bot.send_document(BACKUP_CHAT_ID, BufferedInputFile(data, name),
                                  caption=f"💾 бэкап ({reason})", disable_notification=True)
    await bot.pin_chat_message(BACKUP_CHAT_ID, msg.message_id, disable_notification=True)
    print(f"[lumen] backup → channel ({len(data) // 1024} KB, {reason})", flush=True)
    HASH_FILE.write_text(digest)
    return True


async def restore_if_empty(bot) -> str:
    """Restore data from the pinned backup when the container starts empty."""
    if not (bot and BACKUP_CHAT_ID):
        return "backup off (BACKUP_CHAT_ID not set)"
    if DB_PATH.exists() and DB_PATH.stat().st_size > 0:
        return "local data present, restore skipped"
    chat = await bot.get_chat(BACKUP_CHAT_ID)
    pm = chat.pinned_message
    if not pm or not pm.document:
        return "no pinned backup in channel — starting clean"
    global BLOCKED
    try:
        f = await bot.download(pm.document)
        _unzip(f.read())
    except Exception as e:
        BLOCKED = (f"не смог восстановить {pm.document.file_name} ({(pm.document.file_size or 0) // 1024} KB): {e}. "
                   "Бэкапы выключены, чтобы пустая база не затёрла хороший бэкап.")
        raise RuntimeError(BLOCKED)
    if not DB_PATH.exists() or DB_PATH.stat().st_size == 0:
        BLOCKED = f"в {pm.document.file_name} нет базы — бэкапы выключены"
        raise RuntimeError(BLOCKED)
    return f"restored from {pm.document.file_name}"


async def flush(bot):
    """On shutdown/restart: always try — the content hash skips it when nothing changed since the last backup."""
    _dirty.clear()
    await backup_now(bot, "перед перезапуском")


def _admins() -> list[int]:
    try:
        from . import roles                  # roles live in the DB; the env list may be empty on Bothost
        return sorted(set(roles.sys_ids()))
    except Exception:
        from .config import SYSADMIN_IDS
        return sorted(SYSADMIN_IDS)


def install_commit_hook():
    """Every committed DB write marks the backup dirty — no more relying on ~55 hand-placed mark_dirty() calls
    (booking an invoice from the chat had none)."""
    from sqlalchemy import event
    from sqlalchemy.orm import Session as _S
    if getattr(install_commit_hook, "_done", False):
        return
    def _flushed(session, ctx):
        session.info["lumen_wrote"] = True

    def _committed(session):
        global DATA_VERSION
        if session.info.pop("lumen_wrote", False):     # read-only sessions that call commit() don't count
            DATA_VERSION += 1
            mark_dirty()

    event.listen(_S, "after_flush", _flushed)
    event.listen(_S, "after_commit", _committed)
    install_commit_hook._done = True


async def backup_loop(bot):
    global _LOOP
    _LOOP = asyncio.get_running_loop()
    install_commit_hook()
    while True:
        await _dirty.wait()
        await asyncio.sleep(DEBOUNCE_SEC)      # collect a burst of edits into one backup
        _dirty.clear()
        try:
            if await backup_now(bot):
                await asyncio.sleep(MIN_GAP_SEC)   # later edits wait and go out together in the next one
        except Exception as e:
            print(f"[lumen] backup failed: {e}", flush=True)
            _dirty.set()
            await asyncio.sleep(300)


async def cleanup_channel(bot, keep: int = 10) -> int:
    """Delete old backup posts from the channel, keep the newest `keep` (the pinned one is the newest)."""
    if not (bot and BACKUP_CHAT_ID):
        return 0
    probe = await bot.send_message(BACKUP_CHAT_ID, "🧹 чищу старые бэкапы…", disable_notification=True)
    top = probe.message_id
    ids = list(range(1, max(1, top - keep)))
    deleted = 0
    for i in range(0, len(ids), 100):
        try:
            if await bot.delete_messages(BACKUP_CHAT_ID, ids[i:i + 100]):
                deleted += len(ids[i:i + 100])
        except Exception as e:
            print(f"[lumen] cleanup batch: {e}", flush=True)
        await asyncio.sleep(0.05)
    try:
        await bot.delete_message(BACKUP_CHAT_ID, top)
    except Exception:
        pass
    return deleted
