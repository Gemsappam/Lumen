"""
Invoices straight from Gmail — nobody has to upload them.

Every few minutes the bot reads the mailbox over IMAP (app password), takes the attachments of NEW letters
(PDF, photo, Excel, Word) and pushes each one through exactly the same pipeline as a file sent in Telegram:
the file is posted to the person's chat with «📧 from whom · subject», then handled as if they had sent it.
So all the usual answers, buttons, drafts and «Отменить» work the same.

Bothost variables:
  GMAIL_USER          the address, e.g. lumen.invoices@gmail.com
  GMAIL_APP_PASSWORD  16-letter app password (Google account → Security → App passwords)
  GMAIL_IMAP_HOST     optional: if the mailbox is not Gmail (default imap.gmail.com)
  GMAIL_TO            optional: Telegram ids (comma) who get the files (default: all sys + super admins)
  GMAIL_ONLY_FROM     optional: MORE senders/domains to take, besides the built-in list (KNOWN)
  GMAIL_APPROVE       1 (default) = each file comes with «✅ В учёт / ❌ Мусор», nothing touches the books
                      until approved; 0 = files from the list go straight in
  GMAIL_FORWARDERS    optional: our own addresses that forward letters by hand — everything from them is taken
"""
import asyncio
import email
import imaplib
import os
import re
import time
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime

USER = os.getenv("GMAIL_USER", "").strip()
HOST = os.getenv("GMAIL_IMAP_HOST", "imap.gmail.com").strip()   # other providers: imap.yandex.com, outlook.office365.com…
PASS = os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
TO = [int(x) for x in re.split(r"[,\s]+", os.getenv("GMAIL_TO", "")) if x.strip().isdigit()]
ONLY = [x.strip().lower() for x in os.getenv("GMAIL_ONLY_FROM", "").split(",") if x.strip()]
APPROVE = os.getenv("GMAIL_APPROVE", "1").strip() != "0"   # 1 = every file waits for «✅ В учёт» (first month)
FORWARDERS = [x.strip().lower() for x in os.getenv("GMAIL_FORWARDERS", "").split(",") if x.strip()]
EVERY_SEC = 180

# Who we take letters from (brother's list, 22.11.2026). A company domain = everyone at it;
# a gmail-type address = only that address. GMAIL_ONLY_FROM adds more.
KNOWN = [
    # ТК Москва / Floratrack (Церера)
    "ftbalance.com", "ftconsolidation.com",
    # cargo: statements, breakdowns, pre-alerts
    "logiztik.com", "efl.global", "expolanka.com",
    # farms
    "logistics.condorandino@gmail.com", "tambuzi.co.ke", "kikwetuflowers.com", "nextwaveimpex.co.ke",
    "konejera.com", "nikitaflowers.com", "meralflowers64@gmail.com", "coordinacion.sarajosflowers@gmail.com",
    "boooris66@gmail.com", "barakaroses.com", "biflorica.com", "zeeflora.com", "americanflowersmedellin.com",
    "redlandsroses.co.ke", "stefaniabuitron22@gmail.com", "provefrut.com", "rosasdelviento91@gmail.com",
    "daleflora.co.ke", "josarflor@mg.unosof.com", "josarflor.com", "quickbooks@notification.intuit.com",
] + ONLY
KEYWORDS = re.compile(r"pre[\s-]?alert|packing\s*list|statement|\bsoa\b|invoice|proforma|flight\s*docs?|breakdown|"
                      r"shipping\s*doc|credit\s*note|sole\s*trader|factura|задержк|вылет|awb|mawb|инвойс|разбивк", re.I)
NOTE_ONLY = re.compile(r"pre[\s-]?alert|задержк|delay|вылет", re.I)   # text-only letters worth a ping


def _known(addr: str) -> bool:
    a = (addr or "").lower()
    return any(a == k or a.endswith("@" + k) or a.endswith("." + k) for k in KNOWN)
OK_EXT = (".pdf", ".xlsx", ".xls", ".docx", ".doc", ".jpg", ".jpeg", ".png")
SKIP_NAME = re.compile(r"^(image\d*|logo|signature|outlook|banner|icon)[\w-]*\.(png|jpe?g|gif)$", re.I)


LOG: list = []            # last letters and what was done with them — shown by /mail
STATUS: dict = {"last_check": None, "last_error": None, "to": None, "scanned": 0}


def _log(sender, subject, what):
    LOG.append((datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m %H:%M"), sender, (subject or "")[:50], what))
    del LOG[:-25]


def enabled() -> bool:
    return bool(USER and PASS)


def _dec(s) -> str:
    try:
        return str(make_header(decode_header(s or "")))
    except Exception:
        return s or ""


def _fetch_new(since_ts: float, seen: set) -> list:
    """-> [(msg_key, sender, subject, [(filename, bytes)], text_note)] for our letters newer than since_ts."""
    out = []
    M = imaplib.IMAP4_SSL(HOST, 993)
    try:
        M.login(USER, PASS)
        M.select("INBOX", readonly=True)            # never marks anything read / moves anything
        day = (datetime.fromtimestamp(since_ts, timezone.utc) - timedelta(days=1)).strftime("%d-%b-%Y")
        typ, data = M.uid("search", None, f"(SINCE {day})")
        uids = (data[0] or b"").split()[-300:]
        # ONE request for the headers of all of them (fast), then download only letters that may be ours
        heads = {}
        if uids:
            typ, hd = M.uid("fetch", b",".join(uids), "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID DATE FROM SUBJECT)])")
            for part in hd or []:
                if isinstance(part, tuple):
                    mu = re.search(rb"UID (\d+)", part[0])
                    if mu:
                        heads[mu.group(1)] = email.message_from_bytes(part[1])
        STATUS["scanned"] = len(uids)
        for uid in uids:
            h = heads.get(uid)
            if h is not None:
                hkey = (h.get("Message-ID") or f"uid-{uid.decode()}").strip()
                if hkey in seen:
                    continue
                hsender = parseaddr(h.get("From") or "")[1].lower()
                hsubj = _dec(h.get("Subject"))
                try:
                    hdt = parsedate_to_datetime(h.get("Date"))
                    hdt = hdt if hdt.tzinfo else hdt.replace(tzinfo=timezone.utc)
                    if hdt.timestamp() < since_ts:
                        seen.add(hkey)
                        continue
                except Exception:
                    pass
                maybe = (hsender == USER.lower() or _known(hsender) or hsender in FORWARDERS
                         or KEYWORDS.search(hsubj) or re.match(r"\s*(fwd?|пересл)", hsubj, re.I))
                if not maybe:
                    seen.add(hkey)
                    _log(hsender, hsubj, "не из списка и без ключевых слов в теме — пропущено")
                    continue
            typ, msgd = M.uid("fetch", uid, "(BODY.PEEK[])")
            if typ != "OK" or not msgd or not msgd[0] or not isinstance(msgd[0], tuple):
                continue
            msg = email.message_from_bytes(msgd[0][1])
            key = (msg.get("Message-ID") or f"uid-{uid.decode()}").strip()
            if key in seen:
                continue
            try:
                dt = parsedate_to_datetime(msg.get("Date"))
                if dt.tzinfo is None:                # «-0000» = UTC, not server local time
                    dt = dt.replace(tzinfo=timezone.utc)
                when = dt.timestamp()
            except Exception:
                when = time.time()
            if when < since_ts:
                seen.add(key)
                _log(parseaddr(msg.get("From") or "")[1], _dec(msg.get("Subject")), "старше момента подключения — пропущено")
                continue
            sender = parseaddr(msg.get("From") or "")[1].lower()
            subject = _dec(msg.get("Subject"))
            own = sender == USER.lower()        # sent/forwarded from this very mailbox: ours, if it has files
            body = ""
            for part in msg.walk():
                if part.get_content_type() == "text/plain" and not part.get_filename():
                    try:
                        body += (part.get_payload(decode=True) or b"").decode(part.get_content_charset() or "utf-8", "ignore")
                    except Exception:
                        pass
            # a letter FORWARDED by hand comes «from» the forwarder: look for the real sender inside it
            inner = [a for a in re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", body[:4000]) if _known(a)]
            files = []
            for part in msg.walk():
                fn = _dec(part.get_filename() or "")
                if not fn or not fn.lower().endswith(OK_EXT):
                    continue
                data = part.get_payload(decode=True) or b""
                if SKIP_NAME.match(fn) or (fn.lower().endswith((".png", ".jpg", ".jpeg")) and len(data) < 40_000):
                    continue                          # logos / signatures, not documents
                files.append((fn, data))
            hit = KEYWORDS.search(subject + " " + " ".join(f for f, _ in files))
            if own and not files:
                seen.add(key)
                _log(sender, subject, "своё письмо без файлов — пропущено")
                continue
            if own or _known(sender) or any(sender == f for f in FORWARDERS) or inner:
                who = sender if (own or _known(sender)) else (inner[0] if inner else sender)
                trust = ""
            elif hit and files:
                who, trust = sender, "⚠️ новый отправитель · "
            else:
                seen.add(key)                         # not ours: newsletters, spam, personal
                _log(sender, subject, "не из списка и без ключевых слов/файлов — пропущено"
                     if not files else "файл есть, но отправитель не из списка и нет ключевых слов — пропущено")
                continue
            note = ""
            if not files and NOTE_ONLY.search(subject + " " + body[:300]):
                note = re.sub(r"\s+", " ", body).strip()[:600]
            if not files and not note:
                seen.add(key)
                _log(sender, subject, "из списка, но нет вложений (PDF/Excel/фото) — пропущено. Ссылка вместо файла?")
                continue
            out.append((key, trust + who, subject, files, note))
            continue
    finally:
        try:
            M.logout()
        except Exception:
            pass
    return out


def find(query: str, days: int = 90, limit: int = 15) -> list:
    """Search the mailbox (Gmail full text: sender, subject, body, attachment names) -> [(sender, subject, date, [(fn, bytes)])]."""
    out = []
    M = imaplib.IMAP4_SSL(HOST, 993)
    try:
        M.login(USER, PASS)
        M.select("INBOX", readonly=True)
        day = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%d-%b-%Y")
        q = query.replace('"', "")
        after = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y/%m/%d")
        typ, data = (None, None)
        if "gmail" in HOST:
            try:
                typ, data = M.uid("search", None, "X-GM-RAW", f'"{q} has:attachment after:{after}"')
            except Exception:
                typ = None
        if typ != "OK":
            typ, data = M.uid("search", None, f'(SINCE {day} TEXT "{q}")')
        for uid in (data[0] or b"").split()[-limit:][::-1]:
            typ, msgd = M.uid("fetch", uid, "(BODY.PEEK[])")
            if typ != "OK" or not msgd or not isinstance(msgd[0], tuple):
                continue
            msg = email.message_from_bytes(msgd[0][1])
            files = []
            for part in msg.walk():
                fn = _dec(part.get_filename() or "")
                if fn and fn.lower().endswith(OK_EXT) and not SKIP_NAME.match(fn):
                    files.append((fn, part.get_payload(decode=True) or b""))
            if files:
                out.append((parseaddr(msg.get("From") or "")[1].lower(), _dec(msg.get("Subject")),
                            (msg.get("Date") or "")[:22], files))
    finally:
        try:
            M.logout()
        except Exception:
            pass
    return out


def check_login() -> str:
    M = imaplib.IMAP4_SSL(HOST, 993)
    try:
        M.login(USER, PASS)
        return "ok"
    finally:
        try:
            M.logout()
        except Exception:
            pass


async def _deliver(bot, dp, uid: int, sender: str, subject: str, fn: str, data: bytes):
    """Post the file into the person's chat, then handle it exactly as if they had sent it."""
    from aiogram.types import BufferedInputFile, Update, User
    cap = f"📧 {sender} · {subject}"[:900]
    sent = await bot.send_document(uid, BufferedInputFile(data, fn), caption=cap, disable_notification=True)
    fake = sent.model_copy(update={"from_user": User(id=uid, is_bot=False, first_name="Почта"),
                                   "caption": None, "forward_origin": None})
    await dp.feed_update(bot, Update(update_id=int(time.time() * 1000) % 2_000_000_000, message=fake))


def approve_kb():
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Газуем", callback_data="mail:ok"),
         InlineKeyboardButton(text="✏️ Править", callback_data="mail:edit"),
         InlineKeyboardButton(text="❌ Мусор", callback_data="mail:no")]])


PREVIEW_TOOL = {
    "name": "doc_preview",
    "description": "Что это за документ — коротко, для подтверждения человеком.",
    "input_schema": {"type": "object", "properties": {
        "kind": {"type": "string", "enum": ["farm_invoice", "proforma", "credit_note", "packing_list", "statement",
                                            "breakdown", "prealert", "freight_bill", "awb", "other"]},
        "farm": {"type": ["string", "null"], "description": "ферма / отправитель документа"},
        "number": {"type": ["string", "null"], "description": "номер инвойса / документа"},
        "amount_usd": {"type": ["number", "null"]},
        "mawb": {"type": ["string", "null"], "description": "MAWB/AWB, если есть: 369-11770113"},
        "boxes": {"type": ["integer", "null"]},
        "summary": {"type": "string", "description": "одна строка по-русски: что это и что важно"}},
        "required": ["kind", "summary"]},
}
KIND_RU = {"farm_invoice": "инвойс фермы", "proforma": "проформа", "credit_note": "кредит-нота",
           "packing_list": "пакинг-лист", "statement": "выписка (statement)", "breakdown": "разбивка рейса",
           "prealert": "pre-alert", "freight_bill": "счёт за логистику", "awb": "авианакладная AWB", "other": "другое"}


async def preview(fn: str, data: bytes, sender: str, subject: str) -> str:
    """One cheap look by the AI before anything is written: «I think this is …»."""
    from . import ai
    low = fn.lower()
    try:
        if low.endswith((".xlsx", ".xls")):
            from .xltext import excel_to_text
            content = [{"type": "text", "text": "Документ (таблица из Excel):\n" + excel_to_text(data, fn)[:20000]}]
        elif low.endswith(".pdf"):
            content = ai._blocks(data, "application/pdf")[:2]
        elif low.endswith((".jpg", ".jpeg", ".png")):
            content = [ai._block(data, "image/jpeg" if low.endswith(("jpg", "jpeg")) else "image/png")]
        else:
            return ""
        content = content + [{"type": "text", "text": f"Письмо от {sender}, тема «{subject}», файл «{fn}». Что это?"}]
        d = await ai._structured(ai.PARSE_MODEL, "Ты помощник импортёра цветов (Lumen): разбираешь входящую почту "
                                 "от ферм, карго (EFL, Expolanka, Logiztik) и ТК Москва (Floratrack).",
                                 content, PREVIEW_TOOL, 600)
    except Exception as e:
        print(f"[lumen] mail preview {fn}: {e}", flush=True)
        return ""
    bits = [KIND_RU.get(d.get("kind"), "документ")]
    if d.get("farm"):
        bits.append(str(d["farm"]))
    if d.get("number"):
        bits.append(f"№ {d['number']}")
    if d.get("amount_usd"):
        bits.append(f"${d['amount_usd']:,.2f}".replace(",", " "))
    if d.get("boxes"):
        bits.append(f"{d['boxes']} кор.")
    bits.append(f"MAWB {d['mawb']}" if d.get("mawb") else "MAWB не указан")
    s = " · ".join(bits)
    if d.get("summary"):
        sm = str(d["summary"]).strip()
        s += "\n" + (sm[:140].rsplit(" ", 1)[0] + "…" if len(sm) > 140 else sm)
    return s


SIBLINGS: dict = {}      # (chat, msg) -> all copies of the same mail card (one per admin)


async def _offer(bot, uids, sender: str, subject: str, fn: str, data: bytes):
    """Approval mode: «пришло то-то, я думаю это то-то — газуем?» to every admin. Nothing is written yet.
    Whoever presses first decides; the other copies lose their buttons."""
    from aiogram.types import BufferedInputFile
    guess = await preview(fn, data, sender, subject)
    cap = f"📧 Пришло от {sender}\n«{subject}»"
    cap += (f"\n\nДумаю, это: {guess}" if guess else "") + "\n\nГазуем? Если что-то не так — «✏️ Править»."
    sent, file_id = [], None
    for u in uids:
        try:
            doc = file_id or BufferedInputFile(data, fn)
            m = await bot.send_document(u, doc, caption=cap[:1020], reply_markup=approve_kb())
            file_id = file_id or (m.document.file_id if m.document else None)
            sent.append((m.chat.id, m.message_id, m.caption or cap))
        except Exception as e:
            print(f"[lumen] mail offer to {u}: {e}", flush=True)
    if not sent:
        raise RuntimeError("не удалось отправить ни одному админу")
    for c, mid, _ in sent:
        SIBLINGS[(c, mid)] = sent
    del_keys = list(SIBLINGS)[:-300]
    for k in del_keys:
        SIBLINGS.pop(k, None)


async def settle(bot, m, by: str, verdict: str):
    """Strip the buttons from the other admins' copies of this card and say who decided."""
    for c, mid, cap in SIBLINGS.pop((m.chat.id, m.message_id), []):
        SIBLINGS.pop((c, mid), None)
        if (c, mid) == (m.chat.id, m.message_id):
            continue
        try:
            await bot.edit_message_caption(chat_id=c, message_id=mid,
                                           caption=(cap.split("\n\nГазуем?")[0] + f"\n{verdict} — {by}")[:1020],
                                           reply_markup=None)
        except Exception:
            pass


WAKE = asyncio.Event()   # /mail_check: look right now


def rescan(hours: float = 48, again: bool = False) -> None:
    """Look again at letters of the last N hours (e.g. those that came before the mail was connected);
    again=True also shows files that were already shown once."""
    from .api import SETTINGS, _settings
    import json
    st = _settings()
    st["gmail_since"] = time.time() - hours * 3600
    st["gmail_seen"] = []
    if again:
        st["gmail_hashes"] = []
    SETTINGS.write_text(json.dumps(st, ensure_ascii=False))
    WAKE.set()


def trash_add(chat: int, mid: int, caption: str):
    from .api import SETTINGS, _settings
    import json
    tr = [x for x in (_settings().get("mail_trash") or []) if not (x["chat"] == chat and x["mid"] == mid)]
    tr.append({"chat": chat, "mid": mid, "caption": caption[:300],
               "ts": datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m %H:%M")})
    SETTINGS.write_text(json.dumps({**_settings(), "mail_trash": tr[-50:]}, ensure_ascii=False))


def trash_pop(chat: int, mid: int) -> str:
    from .api import SETTINGS, _settings
    import json
    tr = _settings().get("mail_trash") or []
    hit = next((x for x in tr if x["chat"] == chat and x["mid"] == mid), None)
    SETTINGS.write_text(json.dumps({**_settings(), "mail_trash": [x for x in tr if x is not hit]}, ensure_ascii=False))
    return (hit or {}).get("caption", "")


def trash_list() -> list:
    from .api import _settings
    return _settings().get("mail_trash") or []


EDITWAIT: dict = {}      # approver -> the mail message whose file waits for his correction text


async def approved(bot, dp, cb, note: str | None = None, m=None, user=None):
    """«✅ Газуем» (or the text after «✏️ Править»): hand the very file in that message to the normal pipeline,
    as if the approver sent it — with his correction as the caption, if any."""
    from aiogram.types import Update
    m = m or cb.message
    user = user or cb.from_user
    try:
        await m.edit_caption(caption=(m.caption or "").split("\n\nГазуем?")[0]
                             + ("\n✅ в учёт" + (f" с правкой: {note}" if note else "")), reply_markup=None)
    except Exception:
        pass
    fake = m.model_copy(update={"from_user": user, "caption": note, "forward_origin": None, "reply_markup": None})
    await dp.feed_update(bot, Update(update_id=int(time.time() * 1000) % 2_000_000_000, message=fake))


async def mail_loop(bot, dp, recipients):
    """recipients(): -> list of Telegram ids (first one gets the files when GMAIL_TO is not set)."""
    from .api import SETTINGS, _settings
    import json
    if not enabled():
        print("[lumen] mail: off (GMAIL_USER / GMAIL_APP_PASSWORD not set)", flush=True)
        return
    STATUS["to"] = TO or recipients()
    st = _settings()
    if not st.get("gmail_since"):                     # first start: only letters from now on, not the whole inbox
        st["gmail_since"] = time.time() - 3600
        SETTINGS.write_text(json.dumps(st, ensure_ascii=False))
    told_fail = False
    await asyncio.sleep(30)
    while True:
        try:
            st = _settings()
            seen = set(st.get("gmail_seen") or [])
            letters = await asyncio.to_thread(_fetch_new, float(st.get("gmail_since") or time.time()), seen)
            targets = TO or recipients()
            uid = targets[0] if targets else None
            STATUS["last_check"] = datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m %H:%M")
            STATUS["to"] = targets
            STATUS["last_error"] = None
            import hashlib
            hashes = list(st.get("gmail_hashes") or [])
            for key, sender, subject, files, note in letters:
                if note:
                    for u in targets:
                        try:
                            await bot.send_message(u, f"📧 {sender} · {subject}\n{note}")
                        except Exception:
                            pass
                for fn, data in files:
                    h = hashlib.sha1(data).hexdigest()[:16]
                    if h in hashes:
                        _log(sender, subject, f"«{fn}» — такой же файл уже приходил, повтор пропущен")
                        continue                      # the very same file came again (another letter / re-send)
                    hashes.append(h)
                    if uid and APPROVE:
                        try:
                            await _offer(bot, targets, sender, subject, fn, data)
                            _log(sender, subject, f"«{fn}» — отправлено на одобрение")
                        except Exception as e:
                            print(f"[lumen] mail offer {fn}: {e}", flush=True)
                            _log(sender, subject, f"«{fn}» — ОШИБКА отправки: {e}")
                            try:
                                from aiogram.types import BufferedInputFile
                                await bot.send_document(uid, BufferedInputFile(data, fn),
                                                        caption=f"📧 {sender} · {subject}"[:1000], reply_markup=approve_kb())
                            except Exception:
                                pass
                    elif uid and sender.startswith("⚠️"):
                        # unknown sender: show the file, but DON'T let it touch the books
                        try:
                            from aiogram.types import BufferedInputFile
                            await bot.send_document(uid, BufferedInputFile(data, fn), caption=(
                                f"📧 {sender} · {subject}\nНе обрабатывал: отправителя нет в списке. "
                                "Если это наш документ — перешли его боту, и он разберёт.")[:1000])
                        except Exception as e:
                            print(f"[lumen] mail unknown {fn}: {e}", flush=True)
                    elif uid:
                        try:
                            await _deliver(bot, dp, uid, sender, subject, fn, data)
                        except Exception as e:
                            print(f"[lumen] mail deliver {fn}: {e}", flush=True)
                            try:
                                await bot.send_message(uid, f"📧 Не смог обработать «{fn}» из письма {sender}: {e}")
                            except Exception:
                                pass
                seen.add(key)
            st = _settings()
            st["gmail_seen"] = list(seen)[-800:]
            st["gmail_hashes"] = hashes[-800:]
            SETTINGS.write_text(json.dumps(st, ensure_ascii=False))
            told_fail = False
        except imaplib.IMAP4.error as e:
            print(f"[lumen] mail login: {e}", flush=True)
            STATUS["last_error"] = f"вход: {e}"
            if not told_fail:
                told_fail = True
                for u in recipients()[:1]:
                    try:
                        await bot.send_message(u, f"📧 Не могу войти в почту {USER}: {e}. Проверь пароль приложения в Bothost.")
                    except Exception:
                        pass
        except Exception as e:
            print(f"[lumen] mail: {e}", flush=True)
            STATUS["last_error"] = str(e)[:300]
        try:
            await asyncio.wait_for(WAKE.wait(), timeout=EVERY_SEC)
        except asyncio.TimeoutError:
            pass
        WAKE.clear()
