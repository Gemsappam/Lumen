import asyncio
import hashlib
import re
import hmac
import io
import json
import shutil
import time
import uuid
from collections import defaultdict
from statistics import median
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, File, Header, HTTPException, UploadFile
from pydantic import BaseModel
from sqlmodel import select

from . import ai, excel
from .calc import compute, norm_awb, rate_of
from .config import ALLOWED_IDS, BOT_TOKEN, DATA_DIR, DEV_NO_AUTH, MASTER_XLSX
from .models import AwbWeights, Farm, Invoice, Line, Logistics, TopUp, session
from . import store as _store

router = APIRouter(prefix="/api")
BOT = None  # set by main.py so export can send the file into the chat


# ---------- auth: Telegram Mini App initData --------------------------------------------
def user_id(x_init_data: str = Header(default="")) -> int:
    from .roles import role_of, sys_ids
    if DEV_NO_AUTH:
        return (sys_ids() or [next(iter(ALLOWED_IDS), 0)])[0]
    if not x_init_data:
        print("[lumen] auth: пустой initData", flush=True)
        raise HTTPException(401, "Нет данных входа от Telegram. Открой приложение кнопкой «📒 Открыть учёт» "
                                 "под сообщением /start или кнопкой «Учёт» у поля ввода — не старой кнопкой вместо клавиатуры и не в браузере.")
    pairs = dict(parse_qsl(x_init_data, keep_blank_values=True))
    h = pairs.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.strip().encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not h or not hmac.compare_digest(calc, h):
        print(f"[lumen] auth: подпись не совпала. поля={sorted(pairs)} токен=...{BOT_TOKEN.strip()[-4:]}", flush=True)
        raise HTTPException(401, f"Подпись Telegram не совпала: BOT_TOKEN на сервере (…{BOT_TOKEN.strip()[-4:]}) "
                                 "не от этого бота. Проверь BOT_TOKEN в .env и в переменных Bothost.")
    if time.time() - int(pairs.get("auth_date", 0)) > 7 * 86400:
        raise HTTPException(401, "Вход устарел — закрой и открой приложение заново")
    uid = json.loads(pairs.get("user", "{}")).get("id")
    if not role_of(uid):
        raise HTTPException(403, f"Нет доступа (ID {uid}). Напиши боту /start — системный админ получит запрос и выдаст роль.")
    return uid


def writer(uid: int = Depends(user_id)) -> int:
    from .roles import can_write
    if not can_write(role_of_(uid)):
        raise HTTPException(403, "Роль «1С оператор» — только просмотр")
    return uid


def sysadmin(uid: int = Depends(user_id)) -> int:
    if role_of_(uid) != "sys":
        raise HTTPException(403, "Только для системного супер-админа")
    return uid


def role_of_(uid):
    from .roles import role_of
    return role_of(uid)


# ---------- schemas -------------------------------------------------------------------
class TopUpIn(BaseModel):
    date: str
    rub: float
    usd: float
    prev_balance_rub: float | None = None
    note: str = ""


class LineIn(BaseModel):
    name: str
    boxes: float | None = None
    stems: float = 0
    weight_kg: float | None = None
    price_usd: float = 0
    mrc: float | None = None


class InvoiceIn(BaseModel):
    topup_id: int = 0                  # 0 = not paid yet (груз в пути)
    est_usd: float | None = None       # unpaid: approximate $
    farm_usd: float | None = None      # $ that reached the farm (None = exactly the invoice total)
    box_mismatch: list[dict] = []      # mixed boxes: varieties ≠ box stems (from the AI)
    stems_total: float | None = None   # TOTAL row of the invoice (any farm) — checked against the lines
    hawb: str | None = None
    boxes_detail: list[dict] = []      # box by box (warehouse detail)
    country: str = ""
    client_code: str = ""              # empty -> default marking (LUMEN)
    invoice_no: str = ""
    invoice_date: str = ""
    awb: str = ""
    farm: str = ""
    weight_kg: float | None = None
    invoice_total_usd: float | None = None
    usd_paid: float = 0
    rub_paid_override: float | None = None
    alloc_mode: str = "value"
    paid: bool = True
    paid_date: str = ""
    note: str = ""
    source_file: str | None = None
    lines: list[LineIn] = []


class LogisticsIn(BaseModel):
    topup_id: int | None = None
    awb: str
    leg: str = "air"
    provider: str = ""
    invoice_no: str = ""
    usd: float | None = None
    rub: float | None = None
    basis: str = "auto"
    paid_date: str = ""
    note: str = ""
    source_file: str | None = None
    farm_kg: dict[str, float] = {}     # optional: set weight_kg on farm invoices of this AWB
    weight_kg: float | None = None     # weight on the bill
    paid: bool = True                  # False = deferred (Expolanka)


class FarmIn(BaseModel):
    name: str
    country: str
    aliases: str = ""
    is_forwarder: bool = False
    notes: str = ""
    box_kg_json: str = "{}"
    box_dims_json: str = "{}"


# ---------- helpers ------------------------------------------------------------------
def _all(s):
    from . import calc
    farms = s.exec(select(Farm)).all()
    calc.RULES = {f.name.strip().lower(): {"account": (getattr(f, "account", "") or "").strip(),
                                           "in_fee": getattr(f, "in_fee_pct", 0) or 0, "markup": getattr(f, "markup_pct", 0) or 0}
                  for f in farms if (getattr(f, "account", "") or getattr(f, "in_fee_pct", 0) or getattr(f, "markup_pct", 0))}
    calc.OPENINGS = {((getattr(f, "account", "") or f.name).strip().lower()): (f.opening_usd or 0, f.opening_rate, f.name)
                     for f in farms if f.opening_usd}
    from .models import BrokerDeposit
    calc.DEPOSITS = s.exec(select(BrokerDeposit)).all()
    bo = _settings().get("broker_opening")
    if bo and "брокер" not in calc.OPENINGS:
        calc.OPENINGS["брокер"] = (bo.get("usd") or 0, bo.get("rate"), "Брокер")
    tops, invs, lines, logs = (s.exec(select(TopUp)).all(), s.exec(select(Invoice)).all(),
                               s.exec(select(Line)).all(), s.exec(select(Logistics)).all())
    from .lastmile import per_stem
    calc.LASTMILE = per_stem(invs, lines)
    ids = {i.id for i in invs}
    calc.SPLITS = {int(c): int(p) for c, p in (_settings().get("split_groups") or {}).items()
                   if int(c) in ids and int(p) in ids}
    calc.SPREAD = set(_settings().get("spread_awbs") or [])
    calc.EXTRA = {int(i): {k: float(v) for k, v in (m or {}).items()}
                  for i, m in (_settings().get("extra_freight") or {}).items() if int(i) in ids}
    base = {}                                   # parts made before split_groups existed: «№ / часть 2»
    for i in invs:
        if i.invoice_no and " / часть" not in i.invoice_no:
            base.setdefault((i.farm, i.invoice_no.strip()), i.id)
    for i in invs:
        if i.invoice_no and " / часть" in i.invoice_no and i.id not in calc.SPLITS:
            p = base.get((i.farm, i.invoice_no.split(" / часть")[0].strip()))
            if p and p != i.id:
                calc.SPLITS[i.id] = p
    return tops, invs, lines, logs


def _norm_name(x: str) -> str:
    return re.sub(r"[^a-zа-я0-9]", "", (x or "").lower())


def _farm_keys(s, farm: str) -> set:
    """All spellings of a farm: its name + aliases from the directory."""
    keys = {_norm_name(farm)}
    for f in s.exec(select(Farm)).all():
        names = [f.name] + [a for a in f.aliases.split(",") if a.strip()]
        if _norm_name(farm) in {_norm_name(n) for n in names} or any(_close_name(farm, n) for n in names):
            keys |= {_norm_name(n) for n in names}
    return keys


def _close_name(a: str, b: str) -> bool:
    """Same farm written a bit differently in a list: one typo in a long name («Pinajota» / «Pinanjota»),
    or every word of a 2+-word alias found in the name («Pinanjota Ramon» ⊂ «Pinanjota Coyago Segundo Ramon»)."""
    na, nb = _norm_name(a), _norm_name(b)
    if not na or not nb:
        return False
    if min(len(na), len(nb)) >= 10 and abs(len(na) - len(nb)) <= 1:
        if len(na) == len(nb):
            if sum(x != y for x, y in zip(na, nb)) <= 1:
                return True
        else:
            lo, hi = (na, nb) if len(na) < len(nb) else (nb, na)
            if any(hi[:i] + hi[i + 1:] == lo for i in range(len(hi))):
                return True
    wa = {w for w in re.findall(r"[a-zа-яё0-9]+", a.lower()) if len(w) >= 4}
    wb = [w for w in re.findall(r"[a-zа-яё0-9]+", b.lower()) if len(w) >= 4]
    return len(wb) >= 2 and all(w in wa for w in wb)


def _kg_for(s, farm: str, farm_kg: dict):
    keys = _farm_keys(s, farm)
    for k, v in farm_kg.items():
        nk = _norm_name(k)
        if nk in keys or any(nk.startswith(x) or x.startswith(nk) for x in keys if len(x) >= 4 and len(nk) >= 4):
            return v
    return None


# ---------- active top-up (where documents from the chat go) -------------------------------
SETTINGS = _store.SAFE          # locked + atomic writes (see store.py); prefer _store.update({...})


def _settings() -> dict:
    return _store.read()


def set_active_topup(tid: int):
    _store.update({"active_topup": tid})
    from .backup import mark_dirty
    mark_dirty()


def active_topup():
    """The chosen top-up, else the newest one."""
    with session() as s:
        t = s.get(TopUp, _settings().get("active_topup") or 0)
        return t or s.exec(select(TopUp).order_by(TopUp.id.desc())).first()


NUM = r"\d{1,3}(?:[ \u00a0]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?"
USD_RE = re.compile(rf"\$\s*({NUM})|(?<![\d.,])({NUM})\s*(?:\$|usd\b|долл)", re.I)
RUB_RE = re.compile(rf"(?<![\d.,])({NUM})\s*(?:₽|р\b|р\.|руб|rub\b)", re.I)


def _num(x: str) -> float:
    return float(x.replace(" ", "").replace("\u00a0", "").replace(",", "."))


FILE_EXT = r"(?:pdf|xlsx|xls|xlsm|csv|jpe?g|png|heic|webp|docx?|zip)"


def strip_file_refs(text: str) -> str:
    """Drop what isn't the user's words: the archive caption «📎 file.pdf · who · 25.10.2026 14:43» (it lands in the
    caption when an archived document is forwarded back) and file names like «DILUNA_21.10.2026.pdf» — their dates
    must not pick a top-up and mark the invoice as paid."""
    text = "\n".join(l for l in (text or "").splitlines() if not l.lstrip().startswith("📎"))
    return re.sub(r"\S+\." + FILE_EXT + r"\b", " ", text, flags=re.I)


def money_from_text(text: str):
    """'1198$ 105 472₽' -> (1198.0, 105472.0). Either may be None."""
    text = strip_file_refs(text)
    u, r = USD_RE.search(text), RUB_RE.search(text)
    usd = _num(u.group(1) or u.group(2)) if u else None
    rub = _num(r.group(1)) if r else None
    return usd, rub


def topup_from_text(text: str):
    """A date like 23.09 in the caption picks that top-up."""
    text = RUB_RE.sub(" ", USD_RE.sub(" ", strip_file_refs(text)))
    with session() as s:
        tops = s.exec(select(TopUp).order_by(TopUp.id.desc())).all()
        for m in re.finditer(r"(?<![\d.])(\d{1,2})\.(\d{2})(?:\.(\d{2,4}))?(?![\d])", text):
            d, mth = int(m.group(1)), int(m.group(2))
            if 1 <= d <= 31 and 1 <= mth <= 12:
                for t in tops:
                    if t.date.startswith(f"{d:02d}.{mth:02d}"):
                        return t
    return None


def leg_of(provider: str, fallback: str | None = None) -> str:
    p = (provider or "").lower()
    if "flora" in p or "флора" in p:
        return "msk"       # Floratrack
    if "expolanka" in p or "экспо" in p:
        return "air"       # Expolanka
    return fallback or "air"


def _apply_box_rules(body):
    """Farm rule 'these items come in a 25 kg box' -> kg on those lines (shared box split by stems)."""
    with session() as s:
        keys = _farm_keys(s, body.farm)
        rules = {}
        for f in s.exec(select(Farm)).all():
            if _norm_name(f.name) in keys:
                rules = json.loads(f.box_kg_json or "{}")
    if not rules:
        return
    def with_boxmates(first):
        """Invoice convention: a mixed box shows its box count on the first line only;
        the following lines with no box count are in that same box (Fire Works + Salinero)."""
        out, on = [], False
        for l in body.lines:
            if l in first:
                out.append(l); on = True
            elif on and not l.boxes and l.stems:
                out.append(l)
            else:
                on = False
        return out

    for item, kg in rules.items():
        ni = _norm_name(item)
        hit = [l for l in body.lines if l.stems and (ni in _norm_name(l.name) or _norm_name(l.name) in ni)]
        hit = with_boxmates(hit)
        if not hit or any(l.weight_kg for l in hit):
            continue
        rules[item] = (kg, hit)
    groups = {}                     # lines of different rules with the same kg share boxes (one mixed box)
    for item, v in rules.items():
        if isinstance(v, tuple):
            kg, hit = v
            groups.setdefault(kg, []).extend(l for l in hit if l not in groups.get(kg, []))
    for kg, hit in groups.items():
        boxes = max(1.0, sum(l.boxes or 0 for l in hit))
        total = boxes * kg
        st = sum(l.stems for l in hit) or 1
        for l in hit:
            l.weight_kg = round(total * l.stems / st, 3)


def is_broker_farm(farm: str) -> bool:
    from . import calc
    with session() as s:
        _all(s)                                   # refresh calc.RULES
        f = resolve_farm(s, farm)
    return bool(f and (calc.RULES.get(f.name.strip().lower()) or {}).get("account"))


def attach_broker_packing(d: dict) -> str:
    """Tessa / Plazoleta invoice from the farm -> packing data for the statement purchase (money stays from the statement).
    No statement purchase yet -> a placeholder purchase; the next statement links to it by farm and date."""
    from .calc import _d
    with session() as s:
        f = resolve_farm(s, d.get("farm") or "")
        farm = f.name if f else (d.get("farm") or "")
        pl = [{"name": l.get("name"), "stems": l.get("stems"), "boxes": l.get("boxes")} for l in d.get("lines") or []]
        ddate = _d(d.get("invoice_date") or "")
        want = norm_awb(d.get("awb") or "")
        allb = [i for i in s.exec(select(Invoice)).all() if i.farm == farm and i.via_broker]
        # the SAME farm invoice sent again (re-send / correction): update that purchase, never a second one
        tail = re.sub(r"\D", "", (d.get("invoice_no") or "").split("#")[-1])[-6:]
        st_new = sum(float(l.get("stems") or 0) for l in d.get("lines") or [])
        def _st(i):
            try:
                return sum(float(x.get("stems") or 0) for x in json.loads(i.packing_lines_json or "[]"))
            except ValueError:
                return 0
        again = next((i for i in sorted(allb, key=lambda x: -x.id) if tail and len(tail) >= 4
                      and re.sub(r"\D", "", i.invoice_no or "").endswith(tail)), None) or \
            next((i for i in sorted(allb, key=lambda x: -x.id) if i.packing_lines_json and want
                  and norm_awb(i.awb) == want and abs(_st(i) - st_new) < 1), None)
        if again:
            old_pl = again.packing_lines_json
            cands = [again]
        else:
            old_pl = None
            cands = [i for i in allb if not i.packing_lines_json and not i.arrived_at]
        if ddate:
            cands.sort(key=lambda i: (norm_awb(i.awb) != want if want else 0,
                                      abs(((_d(i.invoice_date) or ddate) - ddate).days)))
        else:
            cands.sort(key=lambda i: (norm_awb(i.awb) != want if want else 0, -i.id))
        inv = cands[0] if cands else None
        made = inv is None
        if made:                                 # statement not loaded yet: placeholder
            inv = Invoice(topup_id=0, farm=farm, country=f.country if f else "", client_code=marking(),
                          invoice_no=d.get("invoice_no") or "", invoice_date=(ddate.strftime("%d.%m.%Y") if ddate else ""),
                          usd_paid=0, paid=True, via_broker=True, invoice_total_usd=d.get("invoice_total_usd"),
                          note="инвойс фермы; деньги — из выписки брокера")
            s.add(inv); s.flush()
            for l in d.get("lines") or []:
                s.add(Line(invoice_id=inv.id, name=l.get("name") or "", stems=l.get("stems") or 0,
                           boxes=l.get("boxes"), price_usd=l.get("price_usd") or 0))
        inv.packing_lines_json = json.dumps(pl, ensure_ascii=False)
        if d.get("boxes_detail"):
            inv.boxes_json = json.dumps(d["boxes_detail"], ensure_ascii=False)
        if d.get("hawb"):
            inv.hawb = d["hawb"]
        if d.get("awb") and not inv.awb and not inv.arrived_at:
            inv.awb = d["awb"]
        if inv.awb and not inv.weight_kg:
            w = s.get(AwbWeights, norm_awb(inv.awb))
            if w:
                inv.weight_kg = _kg_for(s, inv.farm, json.loads(w.farm_kg_json or "{}")) or None
        new_pl = inv.packing_lines_json
        if again and old_pl == new_pl:
            s.add(inv); s.commit()
            st = sum(x["stems"] or 0 for x in pl)
            return (f"🌸 {farm}: этот инвойс фермы (№ {d.get('invoice_no') or '?'}) уже привязан к закупке от "
                    f"{inv.invoice_date} — пакинг тот же ({st:g} ст). Ничего не менял, второй закупки не создаю.")
        if again and inv.packing_sent and inv.awb:
            d["_refresh_awb"] = norm_awb(inv.awb)
        else:
            inv.packing_sent = False
        s.add(inv); s.commit()
        st = sum(x["stems"] or 0 for x in pl)
        if again:
            from .backup import mark_dirty
            mark_dirty()
            return (f"🌸 {farm}: инвойс фермы № {d.get('invoice_no') or '?'} уже был — ОБНОВИЛ пакинг закупки от "
                    f"{inv.invoice_date} ({st:g} ст, {len(pl)} поз.). Деньги — по-прежнему из выписки брокера.")
        txt = (f"🌸 {farm}: инвойс фермы принят для ПАКИНГА ({st:g} ст, {len(pl)} поз.). Деньги и себестоимость — из выписки брокера."
               + (f"\nПривязал к закупке из выписки от {inv.invoice_date}." if not made else
                  "\nВыписки по этой закупке ещё нет — привяжу, когда загрузишь выписку BiFlorica.")
               + (f"\nMAWB {inv.awb}" if inv.awb else "\nMAWB встанет из консолидационного листа."))
    from .backup import mark_dirty
    mark_dirty()
    return txt


def _group(lines: list, backward: bool):
    """forward: a box count opens a box, rows below ride in it (Kikwetu, Agriflora).
    backward: rows without a count ride in the NEXT row that has one (PjDave: count on the last row of a mix)."""
    out, pend = [], []
    for l in lines:
        n = int(float(l.get("boxes") or 0))
        item = {"name": l.get("name"), "stems_total": float(l.get("stems") or 0)}
        if backward:
            pend.append(item)
            if n > 0:
                out.append({"qty": n, "pack": "", "content": pend}); pend = []
        elif n > 0:
            out.append({"qty": n, "pack": "", "content": [item]})
        elif out:
            out[-1]["content"].append(item)
        else:
            return None                              # rows before any box: this reading doesn't fit
    if backward and pend:
        return None
    return out


def _boxes_from_raw(lines: list, boxes_total=None) -> list:
    """Box-by-box from the invoice lines as read (before merging). Tries both ways farms write mixed boxes
    and keeps the one that matches the invoice's box total and gives the most even boxes. Whole stems only."""
    import statistics
    cands = [g for g in (_group(lines, False), _group(lines, True)) if g]
    if not cands:
        return []
    def score(g):
        n = sum(b["qty"] for b in g)
        per = [sum(c["stems_total"] for c in b["content"]) / (b["qty"] or 1) for b in g]
        spread = statistics.pstdev(per) / (statistics.mean(per) or 1) if len(per) > 1 else 0
        return (0 if not boxes_total or n == int(boxes_total) else 1, spread)
    out = min(cands, key=score)
    for b in out:                                 # per box only if it divides evenly; else keep the group total
        q = b["qty"] or 1
        even = all(abs(c["stems_total"] / q - round(c["stems_total"] / q)) < 1e-6 for c in b["content"])
        for c in b["content"]:
            if even:
                c["stems_per_box"] = int(round(c["stems_total"] / q))
            c.pop("stems_total") if even else None
        b["even"] = even
    return out


def needs_box_detail(d: dict) -> bool:
    """No box-by-box layout in the invoice (and it can't be derived cleanly) -> ask for a box breakdown."""
    if d.get("doc_type") != "farm_invoice" or d.get("boxes_from_ai"):
        return False
    bx = d.get("boxes_detail") or []
    return not bx or any(b.get("even") is False for b in bx)


def find_invoice_id(d: dict):
    with session() as s:
        cands = [i for i in s.exec(select(Invoice)).all()
                 if (d.get("source_file") and i.source_file == d["source_file"] and _norm_name(i.farm) == _norm_name(d.get("farm") or i.farm))
                 or (d.get("invoice_no") and i.invoice_no == d["invoice_no"] and _norm_name(i.farm) == _norm_name(d.get("farm") or ""))]
        return max(cands, key=lambda i: i.id).id if cands else None


def set_box_detail(inv_id: int, boxes: list) -> str:
    with session() as s:
        inv = s.get(Invoice, inv_id)
        inv.boxes_json = json.dumps(boxes, ensure_ascii=False)
        # invoice says «Assorted / Mix» but the packing list names the sorts -> the packing shows the sorts
        # (money lines stay exactly as invoiced)
        from .packing import MIX_RE
        names = [c.get("name") or "" for b in boxes for c in (b.get("content") or [])]
        if names and not any(MIX_RE.search(n) for n in names) and \
                any(MIX_RE.search(l.name or "") for l in s.exec(select(Line).where(Line.invoice_id == inv_id)).all()):
            agg = {}
            for b in boxes:
                for c in b.get("content") or []:
                    agg[c.get("name")] = agg.get(c.get("name"), 0) + (c.get("stems_per_box") or 0) * int(b.get("qty") or 1)
            inv.packing_lines_json = json.dumps([{"name": k, "stems": v, "boxes": None} for k, v in agg.items()],
                                                ensure_ascii=False)
        s.add(inv); s.commit()
        n = sum(int(b.get("qty") or 1) for b in boxes)
        out = f"📦 Детализация по коробкам для {inv.farm} № {inv.invoice_no or ''} сохранена: {n} кор."
        key = norm_awb(inv.awb) if inv.awb else None
    from .backup import mark_dirty
    mark_dirty()
    return out, key


def open_invoices_of(farm: str, limit: int = 6) -> list[dict]:
    """Recent invoices of this farm still on their way (for «к какому инвойсу этот пакинг?»)."""
    with session() as s:
        f = resolve_farm(s, farm or "")
        name = f.name if f else (farm or "")
        invs = [i for i in s.exec(select(Invoice)).all()
                if (not name or _farm_keys(s, i.farm) & _farm_keys(s, name)) and not i.arrived_at]
        invs.sort(key=lambda i: -i.id)
        return [{"id": i.id, "farm": i.farm, "invoice_no": i.invoice_no or "?", "awb": i.awb or "MAWB ?",
                 "boxes": bool(i.boxes_json)} for i in invs[:limit]]


def same_shipment_twins(inv_id: int) -> list[dict]:
    """Other invoices of the SAME farm on the SAME MAWB — candidates to merge into one delivery."""
    with session() as s:
        me = s.get(Invoice, inv_id)
        if not me or not (me.awb or "").strip() or me.via_broker:
            return []
        k = norm_awb(me.awb)
        return [{"id": i.id, "invoice_no": i.invoice_no or "?", "total": i.invoice_total_usd}
                for i in s.exec(select(Invoice)).all()
                if i.id != me.id and i.farm == me.farm and norm_awb(i.awb or "") == k and not i.via_broker]


def merge_invoices(keep_id: int, drop_id: int, uid: int = 0) -> tuple[str, str | None]:
    """Two invoices of one farm for ONE delivery (La Conejera sends 2 per shipment) -> one invoice:
    lines, sums, boxes and packing of the second go into the first; the second disappears."""
    with session() as s:
        a, b = s.get(Invoice, keep_id), s.get(Invoice, drop_id)
        if not a or not b:
            return "Инвойс не найден — может, уже объединён.", None
        if a.farm != b.farm:
            return "Разные фермы — объединять нельзя.", None
        if a.topup_id and b.topup_id and a.topup_id != b.topup_id:
            return ("Оплачены из РАЗНЫХ пополнений — не объединяю, иначе собьются деньги. "
                    "Оставь двумя инвойсами (на себестоимость это не влияет)."), None
        if bool(a.paid) != bool(b.paid):
            return "Один оплачен, другой нет — сначала отметь оплату второго, потом объедини.", None
        for l in s.exec(select(Line).where(Line.invoice_id == b.id)).all():
            l.invoice_id = a.id
            s.add(l)
        add = lambda x, y: (x or 0) + (y or 0) if (x is not None or y is not None) else None
        a.invoice_total_usd = add(a.invoice_total_usd, b.invoice_total_usd)
        a.usd_paid = add(a.usd_paid, b.usd_paid)
        a.rub_paid_override = add(a.rub_paid_override, b.rub_paid_override)
        a.farm_usd = add(a.farm_usd, b.farm_usd)
        a.est_usd = add(a.est_usd, b.est_usd)
        a.weight_kg = add(a.weight_kg, b.weight_kg)
        a.topup_id = a.topup_id or b.topup_id
        bx = (json.loads(a.boxes_json) if a.boxes_json else []) + (json.loads(b.boxes_json) if b.boxes_json else [])
        a.boxes_json = json.dumps(bx, ensure_ascii=False) if bx else None
        pl = (json.loads(a.packing_lines_json) if a.packing_lines_json else []) + \
             (json.loads(b.packing_lines_json) if b.packing_lines_json else [])
        a.packing_lines_json = json.dumps(pl, ensure_ascii=False) if pl else None
        nos = [x for x in (a.invoice_no, b.invoice_no) if x]
        a.invoice_no = " + ".join(dict.fromkeys(nos))[:120]
        a.hawb = a.hawb or b.hawb
        a.note = ((a.note or "") + f" · объединён с № {b.invoice_no or b.id} (одна поставка)").strip(" ·")
        resend = bool(a.packing_sent or b.packing_sent)
        a.packing_sent = a.packing_sent or b.packing_sent
        s.add(a)
        s.delete(b)
        from .autolog import note as _note
        _note(s, a.id, a.farm, a.awb, "merge", f"объединён с № {b.invoice_no or b.id}", "одна поставка")
        s.commit()
        key = norm_awb(a.awb) if (a.awb and resend) else None
        txt = (f"🔗 Объединил: {a.farm} № {a.invoice_no} — теперь один инвойс на "
               + f"${a.invoice_total_usd or 0:,.2f}".replace(",", " "))
    with _store._LOCK:
        st = _settings()
        for k in ("extra_freight", "split_groups"):
            m = st.get(k) or {}
            if str(drop_id) in m:
                m.pop(str(drop_id))
                st[k] = m
        _store.write(st)
    from .backup import mark_dirty
    mark_dirty()
    return txt, key


def find_same_invoice(d: dict):
    """A farm invoice with this farm + number is already booked -> {id, farm, invoice_no, where}."""
    no = re.sub(r"\D", "", d.get("invoice_no") or "").lstrip("0")
    if not no:
        return None
    with session() as s:
        f = resolve_farm(s, d.get("farm") or "")
        farm = f.name if f else (d.get("farm") or "")
        tdate = {t.id: t.date for t in s.exec(select(TopUp)).all()}
        d_awb = norm_awb(d.get("awb") or "") if d.get("awb") else ""
        for i in s.exec(select(Invoice)).all():
            if i.farm == farm and re.sub(r"\D", "", i.invoice_no or "").lstrip("0") == no:
                if d_awb and (i.awb or "").strip() and norm_awb(i.awb) != d_awb:
                    continue          # farm reused an old number on a new shipment (Nextwave «#043» on 4096)
                try:
                    from datetime import datetime as _D
                    gap = abs((_D.strptime((d.get("invoice_date") or "")[:10], "%d.%m.%Y")
                               - _D.strptime((i.invoice_date or "")[:10], "%d.%m.%Y")).days)
                    if gap > 21:
                        continue      # same number, weeks apart -> not the same invoice
                except ValueError:
                    pass
                where = f"пополнение {tdate[i.topup_id]}" if i.topup_id in tdate else ("в пути, не оплачен" if not i.via_broker else "брокер")
                return {"id": i.id, "farm": i.farm, "invoice_no": i.invoice_no, "where": where}
    return None


CORR_WORDS = ("revised", "revision", "corrected", "correction", "amended", "replace", "корректир", "исправлен",
              "замен", "вместо", "переделан", "новая версия", "обновлённ", "обновлен")


def find_correction_target(d: dict, hint: str = ""):
    """Which booked invoice this farm invoice corrects -> {id, farm, invoice_no, where, why} or None.
    1) same farm + same number; 2) a REVISED invoice under a new number (the farm says so, or the operator does in the
    /ai explanation): same farm + same MAWB — the MAWB from the document, or its last digits named in the text."""
    same = find_same_invoice(d)
    if same:
        return {**same, "why": "тот же номер"}
    text = " ".join([hint or "", " ".join(d.get("warnings") or []), d.get("invoice_no") or "", d.get("note") or ""]).lower()
    if not any(w in text for w in CORR_WORDS):
        return None
    tails = {t for t in re.findall(r"(?<!\d)(\d{4,8})(?!\d)", text)}
    awb = norm_awb(d.get("awb") or "") if d.get("awb") else ""
    with session() as s:
        f = resolve_farm(s, d.get("farm") or "")
        if not f:
            return None
        keys = _farm_keys(s, f.name)
        tdate = {t.id: t.date for t in s.exec(select(TopUp)).all()}
        cands = [i for i in s.exec(select(Invoice)).all() if _norm_name(i.farm) in keys and (i.awb or "").strip()]
        hit = [i for i in cands if awb and norm_awb(i.awb) == awb] or \
              [i for i in cands if any(norm_awb(i.awb).endswith(t) for t in tails)]
        if not hit:
            return None
        i = max(hit, key=lambda x: x.id)
        where = f"пополнение {tdate[i.topup_id]}" if i.topup_id in tdate else ("в пути, не оплачен" if not i.via_broker else "брокер")
        return {"id": i.id, "farm": i.farm, "invoice_no": i.invoice_no, "where": where, "awb": i.awb,
                "why": f"исправленный инвойс по MAWB {i.awb}"}


def correct_invoice(inv_id: int, d: dict) -> dict:
    """Corrected farm invoice: replace the lines (and box detail, stems check) — payment, top-up, MAWB stay."""
    with session() as s:
        inv = s.get(Invoice, inv_id)
        old = {l.name: l.stems for l in s.exec(select(Line).where(Line.invoice_id == inv_id)).all()}
        old_total, old_no = inv.invoice_total_usd, inv.invoice_no
        d = {**d, "lines": [l for l in d.get("lines") or []          # «Box 4 and 5: 0 stems, $0» = removed, not a line
                            if (l.get("stems") or 0) > 0 or (l.get("price_usd") or 0) * (l.get("stems") or 0) != 0]}
        if inv.via_broker and inv.ext_id:            # broker farm: money lines stay from the statement
            inv.packing_lines_json = json.dumps([{"name": l.get("name"), "stems": l.get("stems"), "boxes": l.get("boxes")}
                                                 for l in d.get("lines") or []], ensure_ascii=False)
        else:
            for l in s.exec(select(Line).where(Line.invoice_id == inv_id)).all():
                s.delete(l)
            for l in d.get("lines") or []:
                s.add(Line(invoice_id=inv_id, name=l.get("name") or "", boxes=l.get("boxes"),
                           stems=l.get("stems") or 0, price_usd=l.get("price_usd") or 0))
            if d.get("invoice_total_usd"):
                inv.invoice_total_usd = d["invoice_total_usd"]
                paid = bool(inv.topup_id) or bool(inv.usd_paid)
                if not paid and inv.est_usd and old_total:          # unpaid: the expected payment follows the new total
                    inv.est_usd = round(inv.est_usd * d["invoice_total_usd"] / old_total, 2)
        new_no = (d.get("invoice_no") or "").strip()
        if new_no and re.sub(r"\D", "", new_no) != re.sub(r"\D", "", old_no or ""):
            inv.invoice_no = new_no
        if d.get("boxes_detail"):
            inv.boxes_json = json.dumps(d["boxes_detail"], ensure_ascii=False)
        dis = [{**x, "resolved": False} for x in (d.get("box_mismatch") or [])]
        lines_sum = sum((l.get("stems") or 0) for l in d.get("lines") or [])
        if d.get("stems_total") and abs(lines_sum - d["stems_total"]) >= 1 and not dis:
            dis.append({"box": "ИТОГО инвойса", "box_stems": d["stems_total"], "units": lines_sum,
                        "varieties": [l.get("name") for l in d.get("lines") or []], "resolved": False})
        inv.discrepancy_json = None                 # «спроси кладовщика» switched off (06.11)
        inv.note = ((inv.note or "") + " · корректировка фермы"
                    + (f" (был № {old_no})" if inv.invoice_no != old_no else "")).strip(" ·")
        s.add(inv); s.commit()
        new = {l.get("name"): l.get("stems") for l in d.get("lines") or []}
        changes = []
        for n in sorted(set(old) | set(new)):
            a, b = old.get(n), new.get(n)
            if a != b:
                changes.append(f"{n}: {a if a is not None else '—'} → {b if b is not None else 'убран'}")
        if old_total and inv.invoice_total_usd and abs((old_total or 0) - inv.invoice_total_usd) >= 0.01:
            changes.append(f"сумма инвойса: ${old_total:g} → ${inv.invoice_total_usd:g}")
        if inv.invoice_no != old_no:
            changes.append(f"номер: {old_no or '—'} → {inv.invoice_no}")
        out = {"farm": inv.farm, "invoice_no": inv.invoice_no, "changes": changes,
               "awb_key": norm_awb(inv.awb) if inv.awb else None}
    from .backup import mark_dirty
    mark_dirty()
    return out


def fix_swapped_date(d: str, ref=None) -> str:
    """«10.06.2026» on an invoice sent in October = US order (MM.DD) -> «06.10.2026». Only when the swapped
    date is plausible (−40…+5 days around ref) and the printed one is not."""
    from datetime import datetime, timedelta
    m = re.fullmatch(r"\s*(\d{1,2})\.(\d{1,2})\.(\d{4})\s*", d or "")
    if not m:
        return d
    a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    ref = ref or datetime.now()
    ok = lambda x: x is not None and timedelta(days=-5) <= ref - x <= timedelta(days=40)
    def mk(dd, mm):
        try:
            return datetime(y, mm, dd)
        except ValueError:
            return None
    if not ok(mk(a, b)) and ok(mk(b, a)):
        return f"{b:02d}.{a:02d}.{y}"
    return d


def merge_lines(out: dict) -> dict:
    """Same variety, same length, same price -> one line («Julietta Honey 60cm — 115 ст»), boxes added up."""
    if out.get("invoice_date"):
        out["invoice_date"] = fix_swapped_date(out["invoice_date"])
    lines = out.get("lines") or []
    for l in lines:                              # «Hydrangea Green Premium» -> «Hydrangea Green»
        l["name"] = re.sub(r"\s+\b(premium|standard|std)\b", "", l.get("name") or "", flags=re.I).strip()
    farms_in = list(dict.fromkeys((l.get("farm") or "").strip() for l in lines))
    if len(farms_in) > 1:                        # trader invoice (NextWave): boxes per farm, from that farm's rows
        out["boxes_by_farm"] = {f: _boxes_from_raw([l for l in lines if (l.get("farm") or "").strip() == f])
                                for f in farms_in}
    bt = out.get("boxes_total")
    if out.get("boxes_detail") and bt and sum(int(b.get("qty") or 1) for b in out["boxes_detail"]) != int(bt):
        out["boxes_detail"] = None                   # AI layout contradicts the invoice total -> rebuild from rows
    out["boxes_from_ai"] = bool(out.get("boxes_detail"))
    if not out.get("boxes_detail"):
        out["boxes_detail"] = _boxes_from_raw(lines, bt)  # BEFORE merging: box structure is still intact
    nb = sum(int(b.get("qty") or 1) for b in out["boxes_detail"] or [])
    if bt and nb and nb != int(bt):
        out.setdefault("warnings", []).append(f"Коробок по строкам {nb}, а в итоге инвойса {int(bt)} — проверь разбивку по коробкам")
    st_sum, st_tot = sum(float(l.get("stems") or 0) for l in lines), out.get("stems_total")
    if st_tot and abs(st_sum - float(st_tot)) >= 1:
        out.setdefault("warnings", []).append(f"Стеблей по строкам {st_sum:g}, а в итоге инвойса {float(st_tot):g} — "
                                              "похоже, пропущена строка")
    mixes = [l.get("name") for l in lines if re.search(r"\b(mix|assorted|select|surtido)\b", l.get("name") or "", re.I)]
    if mixes:
        out.setdefault("warnings", []).append(
            "Строка-микс не разложена по сортам: " + ", ".join(dict.fromkeys(mixes)) + " — проверь состав коробок")
    merged, idx = [], {}
    for l in lines:
        k = (_norm_name(l.get("name") or ""), round(float(l.get("price_usd") or 0), 4), (l.get("farm") or "").lower())
        if k in idx:
            m = merged[idx[k]]
            m["stems"] = (m.get("stems") or 0) + (l.get("stems") or 0)
            if l.get("boxes"):
                m["boxes"] = (m.get("boxes") or 0) + l["boxes"]
        else:
            idx[k] = len(merged)
            merged.append(dict(l))
    if len(merged) != len(lines):
        out["lines"] = merged
    return out


def split_by_farm(out: dict) -> list[dict]:
    """One trader invoice (NextWave) covering several farms -> one sub-invoice per farm."""
    lines = out.get("lines") or []
    farms = []
    for l in lines:
        f = (l.get("farm") or out.get("farm") or "").strip()
        if f not in farms:
            farms.append(f)
    if len(farms) <= 1:
        if farms and farms[0] and not out.get("farm"):
            out["farm"] = farms[0]
        return [out]
    subs = []
    for f in farms:
        ls = [l for l in lines if (l.get("farm") or "").strip() == f]
        d = {**out, "farm": f or out.get("farm"), "lines": ls,
             "invoice_total_usd": round(sum((l.get("stems") or 0) * (l.get("price_usd") or 0) for l in ls), 2),
             "subtotal_usd": None, "fees_usd": None, "weight_kg": None, "mawb_note": None,
             "note": f"общий инвойс {out.get('invoice_no') or ''} ({', '.join(x for x in farms if x)})".strip(),
             "warnings": [w for w in out.get("warnings", []) if "плантац" not in w.lower()],
             "boxes_detail": (out.get("boxes_by_farm") or {}).get(f) or [], "boxes_by_farm": None}
        subs.append(d)
    return subs


def payments_for(text: str, subs: list[dict]):
    """'Agriflora 301$ 26500₽\nMassai 306$ 26940₽' (or just two lines in order) -> [(usd, rub)] per sub.
    One pair for several farms -> split by invoice value."""
    segs = [s for s in re.split(r"[\n;]+", text or "") if any(money_from_text(s))]
    pairs = [money_from_text(s) for s in segs]
    if not pairs:
        return None
    if len(subs) == 1:
        return [pairs[0]]
    if len(pairs) == 1:          # one payment for all of them
        usd, rub = pairs[0]
        tot = sum(d.get("invoice_total_usd") or 0 for d in subs) or 1
        return [(round(usd * (d.get("invoice_total_usd") or 0) / tot, 2) if usd else None,
                 round(rub * (d.get("invoice_total_usd") or 0) / tot, 2) if rub else None) for d in subs]
    out = [None] * len(subs)
    rest = []
    for seg, pr in zip(segs, pairs):
        low = _norm_name(seg)
        with session() as s:
            hit = next((i for i, d in enumerate(subs) if out[i] is None and d.get("farm")
                        and any(k[:4] in low for k in _farm_keys(s, d["farm"]) if len(k) >= 4)), None)
        if hit is None:
            rest.append(pr)
        else:
            out[hit] = pr
    for i in range(len(out)):    # unnamed lines go in order
        if out[i] is None and rest:
            out[i] = rest.pop(0)
    return out


def book_document(out: dict, topup_id: int, usd, rub, uid: int, paid: bool = True, farm_usd: float | None = None):
    """Farm invoice / freight bill -> straight into the books, no Mini App.
    paid=True: into top-up `topup_id` with the $ (and ₽, else $ × rate) actually paid.
    paid=False: груз в пути — farm invoice with ≈$ (usd), freight bill with its own $.
    Returns (snapshot, what) or (None, reason)."""
    from datetime import date
    today = date.today().strftime("%d.%m.%Y")
    if not paid:
        topup_id, rub = 0, None
    if paid and usd and not rub:
        with session() as s:
            rub = round(usd * rate_of(s.get(TopUp, topup_id)))   # ₽ not given: $ × top-up rate
        out["_rub_auto"] = rub
    if out.get("doc_type") == "farm_invoice":
        lines = [LineIn(name=l["name"], boxes=l.get("boxes"), stems=l.get("stems") or 0,
                        weight_kg=None, price_usd=l.get("price_usd") or 0)       # kg on farm invoices is never right
                 for l in out.get("lines", []) if l.get("name") and l.get("stems")]
        if not lines or not out.get("farm"):
            return None, "не распознаны строки или плантация"
        with session() as s:
            f = s.exec(select(Farm)).all()
            country = out.get("country") or next((x.country for x in f if x.name.lower() == out["farm"].lower()), "")
        body = InvoiceIn(topup_id=topup_id, country=country, invoice_no=out.get("invoice_no") or "",
                         invoice_date=out.get("invoice_date") or "", awb=out.get("awb") or "", farm=out["farm"],
                         weight_kg=out.get("weight_kg") if out.get("mawb_note") else None,   # only from a breakdown
                         invoice_total_usd=out.get("invoice_total_usd"),
                         usd_paid=usd if paid else 0, rub_paid_override=rub, paid_date=today if paid else "",
                         paid=paid, est_usd=None if paid else usd, farm_usd=farm_usd if paid else None,
                         box_mismatch=out.get("box_mismatch") or [], stems_total=out.get("stems_total"),
                         hawb=out.get("hawb"), boxes_detail=out.get("boxes_detail") or [],
                         note=out.get("mawb_note") or "", source_file=out.get("source_file"), lines=lines)
        return save_invoice(body, None, uid), "invoice"
    if out.get("doc_type") == "freight_invoice":
        fr = out.get("freight") or {}
        prov = (fr.get("provider") or out.get("farm") or "")
        body = LogisticsIn(topup_id=topup_id or None, paid=paid, awb=out.get("awb") or "", leg=leg_of(prov, fr.get("leg")),
                           weight_kg=(None if (usd or 0) < 0 else out.get("total_weight_kg")),   # credit note: no kg
                           provider=fr.get("provider") or out.get("farm") or "", invoice_no=out.get("invoice_no") or "",
                           usd=usd, rub=rub, paid_date=today if paid else "", source_file=out.get("source_file"),
                           farm_kg={x["farm"]: x["kg"] for x in fr.get("per_farm_kg") or [] if x.get("kg")})
        if not body.awb:
            return None, "нет MAWB"
        return save_logistics(body, None, topup_id or None, uid), "freight"
    return None, "этот тип документа сразу не вносится"


TEXT_KG_RE = re.compile(r"([A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё .\-]{1,40}?)\s*[:\-–]?\s*(\d+(?:[.,]\d+)?)\s*(?:кг|kg)?(?=\s|$|[,;\n])", re.I)


def breakdown_from_text(text: str):
    """'706-52324005 Agriflora 45 Massai 57' (any layout) -> (mawb, [{farm, kg}])."""
    from .ai import find_mawb, MAWB_RE
    awb = find_mawb(text)
    if not awb:
        return None, []
    rest = MAWB_RE.sub(" ", text)
    pairs = [{"farm": n.strip(" -:"), "kg": float(k.replace(",", "."))} for n, k in TEXT_KG_RE.findall(rest)
             if n.strip(" -:").lower() not in ("mawb", "awb", "авб")]
    return awb, pairs


# ---------- volumetric weights (Expolanka) ------------------------------------------------
def resolve_farm(s, name: str, create_country: str | None = None):
    """'Zee flora' / 'Maasai' / 'Redlands' -> the Farm row (alias / prefix match); optionally create."""
    n = _norm_name(name)
    if not n:
        return None
    farms = s.exec(select(Farm)).all()
    for f in farms:
        keys = {_norm_name(x) for x in [f.name] + (f.aliases or "").split(",") if x.strip()}
        if n in keys or any(len(k) >= 4 and len(n) >= 4 and (k.startswith(n) or n.startswith(k)) for k in keys):
            return f
    if n.startswith("zee"):
        return next((f for f in farms if f.name == "Zeeflora"), None)
    if create_country:
        f = Farm(name=name.strip().title(), country=create_country, aliases=name.strip().upper())
        s.add(f); s.flush()
        return f
    return None


def learn_dims(entries: list, create_country: str | None = "Кения"):
    """Remember which box sizes each farm ships (registry of usual boxes)."""
    from .volumetric import REGISTRY_ENABLED
    if not REGISTRY_ENABLED:
        return
    with session() as s:
        for e in entries:
            f = resolve_farm(s, e["farm"], create_country)
            if not f:
                continue
            d = json.loads(f.box_dims_json or "{}")
            for n, key, *_ in e["dims"]:
                if len(_) and _[-1] == "обычная коробка":
                    continue
                d[key] = d.get(key, 0) + n
            f.box_dims_json = json.dumps(d)
            s.add(f)
        s.commit()


def usual_dims(name: str):
    from .volumetric import usual
    with session() as s:
        f = resolve_farm(s, name)
        return usual(json.loads(f.box_dims_json or "{}")) if f else None


def volumetric_breakdown(text: str) -> list:
    """WhatsApp weights message -> [{farm (canonical), boxes, kg, dims}] by L×W×H/6000."""
    from .volumetric import parse_message
    from .volumetric import REGISTRY_ENABLED
    out = parse_message(text, usual_dims=usual_dims if REGISTRY_ENABLED else None)
    with session() as s:
        for e in out:
            f = resolve_farm(s, e["farm"])
            e["raw"] = e["farm"]
            if f:
                e["farm"] = f.name
    return out


def import_floratrack(data: bytes) -> dict:
    """Floratrack xlsx -> one Floratrack logistics record per AWB, ₽ at the rate we actually paid.
    Re-uploading the next report updates the same records (rates firm up once payments arrive)."""
    from . import floratrack as ft
    from .ai import find_mawb
    from .cbr import floratrack_rate
    from datetime import datetime, timedelta
    rep = ft.parse(data, floratrack_rate())
    added = updated = 0
    matched, unmatched, ambiguous = [], [], []
    with session() as s:
        invs = s.exec(select(Invoice)).all()
        weights = {w.awb: json.loads(w.farm_kg_json or "{}") for w in s.exec(select(AwbWeights)).all()}
        expo = {}
        for lg in s.exec(select(Logistics)).all():
            if lg.leg == "air" and lg.weight_kg:
                expo[norm_awb(lg.awb)] = expo.get(norm_awb(lg.awb), 0) + lg.weight_kg
        known = {}
        for i in invs:
            k = norm_awb(i.awb)
            if k:
                known.setdefault(k, {"countries": set(), "kg": 0})["countries"].add(i.country)
        for k, bd in weights.items():
            known.setdefault(k, {"countries": {"Кения"}, "kg": 0})["kg"] = sum(float(v) for v in bd.values() if v)
        for k, kg in expo.items():
            known.setdefault(k, {"countries": {"Кения"}, "kg": 0})
            known[k]["kg"] = known[k]["kg"] or kg
        want = {"import": "Кения", "ecuador": "Эквадор", "colombia": "Колумбия"}
        first = {}                    # MAWB -> earliest invoice date: a truck can't be months before the flowers
        for i in invs:
            try:
                d = datetime.strptime((i.invoice_date or "")[:10], "%d.%m.%Y")
            except ValueError:
                continue
            k = norm_awb(i.awb)
            if k and (k not in first or d < first[k]):
                first[k] = d
        for ch in rep.charges:
            cands = [k for k in known if k.isdigit() and k.endswith(ch.last4)]
            if ch.date:      # report keeps old trucks: 19.05 «…0353» is not December's 065-50230353
                cd = datetime(ch.date.year, ch.date.month, ch.date.day)
                cands = [k for k in cands if k not in first or cd >= first[k] - timedelta(days=60)]
            same = [k for k in cands if want[ch.kind] in known[k]["countries"] or not any(known[k]["countries"])]
            cands = same or cands
            if len(cands) > 1:   # prefer the one whose kg agrees
                cands.sort(key=lambda k: abs((known[k]["kg"] or 1e9) - ch.kg))
                ambiguous.append(f"…{ch.last4} ({ch.sheet})")
            if not cands:
                unmatched.append(ch)
                continue
            awb = find_mawb(cands[0]) or cands[0]
            if ch.kind == "import" and known[cands[0]]["kg"] and abs(known[cands[0]]["kg"] - ch.kg) > max(2, 0.05 * ch.kg):
                rep.warnings.append(f"MAWB {awb}: у Floratrack {ch.kg:g} кг, у нас {known[cands[0]]['kg']:g} кг — проверь")
            key = f"ft:{ch.sheet}:{ch.last4}"
            lg = s.exec(select(Logistics).where(Logistics.ext_key == key)).first()
            if lg:
                updated += 1
            else:
                lg = Logistics(ext_key=key, awb=awb)
                added += 1
            lg.awb, lg.leg, lg.provider = awb, "msk", "Floratrack"
            lg.topup_id, lg.usd, lg.rub, lg.weight_kg = None, round(ch.usd, 2), ch.rub, ch.kg
            lg.invoice_no = ch.sheet
            lg.paid_date = ch.date.strftime("%d.%m.%Y") if ch.date else ""
            lg.note = ch.rate_note
            s.add(lg)
            matched.append((awb, ch))
        s.commit()
    from .backup import mark_dirty
    mark_dirty()
    return {"added": added, "updated": updated, "matched": matched, "unmatched": unmatched,
            "ambiguous": ambiguous, "warnings": rep.warnings, "balance_usd": rep.balance_usd,
            "offsets": rep.offsets}


def infer_mawb(farm: str, topup_id: int | None = None):
    """Farm invoices from Kenya carry no MAWB. The Expolanka breakdown does: find the MAWB whose
    breakdown lists this farm and that doesn't have this farm's invoice yet. Newest first.
    Returns (mawb, kg, n_candidates) or (None, None, 0)."""
    from sqlalchemy import text
    if not farm:
        return None, None, 0
    with session() as s:
        rows = s.exec(text("SELECT awb, farm_kg_json FROM awbweights ORDER BY rowid DESC")).all()
        taken = {(norm_awb(i.awb), _norm_name(i.farm)) for i in s.exec(select(Invoice)).all()}
        keys = _farm_keys(s, farm)
        cands = []
        for awb, js in rows:
            kg = _kg_for(s, farm, json.loads(js or "{}"))
            if kg and not any((awb, k) in taken for k in keys):
                cands.append((awb, kg))
        if topup_id and len(cands) > 1:
            # MAWBs whose freight is paid from this top-up go first
            paid_here = {norm_awb(l.awb) for l in s.exec(select(Logistics)).all() if l.topup_id == topup_id}
            cands.sort(key=lambda c: c[0] not in paid_here)
        if not cands:                  # consolidation lists (boxes only, e.g. Ecuador prealert) also know the farms
            from . import kbreak
            for k, st in sorted(kbreak._state().items(), key=lambda x: x[1].get("ts", ""), reverse=True):
                names = {_norm_name(f["farm"]) for f in st.get("farms", [])}
                if names & set(keys) and not any((k, kk) in taken for kk in keys):
                    cands.append((k, None))
    if not cands:
        return None, None, 0
    a, kg = cands[0]
    return f"{a[:3]}-{a[3:]}", kg, len(cands)


def _apply_farm_kg(s, awb, farm_kg):
    """Forwarder breakdown -> weight_kg of every farm invoice already on this AWB."""
    if not farm_kg:
        return
    key = norm_awb(awb)
    for inv in s.exec(select(Invoice)).all():
        if norm_awb(inv.awb) == key:
            v = _kg_for(s, inv.farm, farm_kg)
            if v:
                from .autolog import log as _alog
                _alog(s, inv, "weight_kg", float(v), f"разбивка кг по MAWB {awb}")


def _awb_breakdown(s) -> dict:
    """{MAWB digits: {farm: kg}} — for the Excel: ТК weight broken down by plantation."""
    return {w.awb: {k: float(v) for k, v in json.loads(w.farm_kg_json or "{}").items() if v}
            for w in s.exec(select(AwbWeights)).all()}


def marking() -> str:
    """Default marking (код клиента) for new invoices. LUMEN until client markings are sorted out."""
    return (_settings().get("marking") or "LUMEN").strip()


def _awb_kg(s) -> dict:
    """{MAWB: total kg of its breakdown} for the calc engine."""
    out = {}
    for w in s.exec(select(AwbWeights)).all():
        out[w.awb] = sum(float(v) for v in json.loads(w.farm_kg_json or "{}").values() if v)
    return out


def _store_weights(s, awb, farm_kg, source_file=None, replace=False):
    """Save a per-farm kg breakdown for a MAWB and push it onto the farm invoices.
    replace=True: a full breakdown document replaces the old one; False: merge (manual edits)."""
    farm_kg = {k: float(v) for k, v in (farm_kg or {}).items() if v not in (None, "", 0)}
    if not awb or not farm_kg:
        return
    key = norm_awb(awb)
    row = s.get(AwbWeights, key) or AwbWeights(awb=key)
    base = {} if replace else json.loads(row.farm_kg_json or "{}")
    row.farm_kg_json = json.dumps({**base, **farm_kg}, ensure_ascii=False)
    if source_file:
        row.source_file = source_file
    s.add(row)
    from .ai import find_mawb
    for inv in s.exec(select(Invoice).order_by(Invoice.id.desc())).all():
        if not inv.awb and not inv.arrived_at and _kg_for(s, inv.farm, farm_kg):
            taken = any(norm_awb(i.awb) == key and _norm_name(i.farm) == _norm_name(inv.farm)
                        for i in s.exec(select(Invoice)).all())
            if not taken:
                from .autolog import log as _alog
                _alog(s, inv, "awb", find_mawb(awb) or awb, "весовая разбивка ТК, в ней есть эта ферма")
    s.flush()
    _apply_farm_kg(s, awb, farm_kg)


def _fill_weight_from_logistics(s, inv):
    """Invoice added AFTER the Expolanka bill: take its kg from the stored breakdown."""
    if inv.weight_kg or not inv.awb:
        return
    row = s.get(AwbWeights, norm_awb(inv.awb))
    sources = [json.loads(row.farm_kg_json or "{}")] if row else []
    sources += [json.loads(lg.farm_kg_json or "{}") for lg in s.exec(select(Logistics)).all()
                if norm_awb(lg.awb) == norm_awb(inv.awb)]          # older data kept on the freight record
    for bd in sources:
        v = _kg_for(s, inv.farm, bd)
        if v:
            inv.weight_kg = v
            s.add(inv)
            return


def snapshot(s, topup_id):
    if not topup_id:
        return transit_view(s)
    tops, invs, lines, logs = _all(s)
    t = next((x for x in tops if x.id == topup_id), None)
    if not t:
        raise HTTPException(404)
    res = compute(topup_id, tops, invs, lines, logs, _awb_kg(s))
    lines_by = defaultdict(list)
    for l in lines:
        lines_by[l.invoice_id].append(l)
    out_inv = []
    for inv in (i for i in invs if i.topup_id == topup_id):
        ls = []
        for l in lines_by[inv.id]:
            c = res.lines[l.id]
            ls.append({**l.model_dump(), "price_rub": round(c.price_rub, 2), "air_rub": round(c.air_rub_stem, 2),
                       "msk_rub": round(c.msk_rub_stem, 2), "lm_rub": round(c.lm_rub_stem, 2), "total_rub": round(c.total_rub_stem, 2)})
        out_inv.append({**inv.model_dump(), "rub_paid": res.invoice_rub[inv.id], "lines": ls,
                        "true_rate": round(res.true_rate.get(inv.id, 0), 4), "cost_pct": round(res.cost_pct.get(inv.id, 0), 1),
                        "rub_cost": round(res.invoice_cost.get(inv.id, 0)), "ledger": res.inv_ledger.get(inv.id)})
    related = {norm_awb(i.awb) for i in invs if i.topup_id == topup_id}
    kg = _awb_kg(s)
    rpk = {k: g.get("rub_per_kg") for k, g in res.legs.items()}
    tdate = {x.id: x.date for x in tops}
    goods = {}
    for i in invs:
        goods.setdefault(norm_awb(i.awb), set()).add(tdate.get(i.topup_id, "?"))
    out_log = [{**lg.model_dump(), "kg_total": kg.get(norm_awb(lg.awb), 0), "rub_per_kg": rpk.get((norm_awb(lg.awb), lg.leg)),
                "goods_topups": sorted(goods.get(norm_awb(lg.awb), set())),
                "provisional": "предварительн" in (lg.note or "")}
               for lg in logs if lg.topup_id == topup_id or norm_awb(lg.awb) in related]
    act = _settings().get("active_topup")
    return {"topup": {**t.model_dump(), "rate": rate_of(t), "active": t.id == act}, "invoices": out_inv, "logistics": out_log,
            "warnings": res.warnings}


def history(s):
    tops, invs, lines, logs = _all(s)
    rates = [{"date": t.date, "rate": round(rate_of(t), 4)} for t in tops]
    per = defaultdict(list)
    for t in tops:
        res = compute(t.id, tops, invs, lines, logs, _awb_kg(s))
        inv_by = {i.id: i for i in invs if i.topup_id == t.id}
        for l in lines:
            if l.invoice_id in inv_by:
                per[f"{inv_by[l.invoice_id].farm} | {l.name}"].append(res.lines[l.id].total_rub_stem)
    typical = {k: round(median(v), 2) for k, v in per.items() if v}
    return {"rates": rates[-15:], "typical_cost_per_stem_rub": dict(list(typical.items())[-300:])}


# ---------- routes -------------------------------------------------------------------
@router.get("/topups")
def list_topups(uid: int = Depends(user_id)):
    from .roles import can_write
    if not can_write(role_of_(uid)):                 # 1С operator: only dates, no money
        with session() as s:
            return [{"id": t.id, "date": t.date} for t in s.exec(select(TopUp).order_by(TopUp.id.desc())).all()]
    active = active_topup()
    with session() as s:
        tops, invs, lines, logs = _all(s)
        out = []
        for t in sorted(tops, key=lambda x: x.id, reverse=True):
            spent = sum(i.usd_paid for i in invs if i.topup_id == t.id) + sum(l.usd or 0 for l in logs if l.topup_id == t.id)
            out.append({**t.model_dump(), "rate": rate_of(t),
                        "active": bool(active) and t.id == active.id,
                        "n_invoices": sum(1 for i in invs if i.topup_id == t.id)})
        return out


def money_of(tid: int) -> dict:
    with session() as s:
        tops, invs, lines, logs = _all(s)
        t = s.get(TopUp, tid)
        res = compute(tid, tops, invs, lines, logs, _awb_kg(s))
        return {"usd_spent": round(res.usd_spent, 2), "usd_left": round(t.usd - res.usd_spent, 2)}


@router.get("/money")
def money(uid: int = Depends(sysadmin)):
    """Остатки — только системному супер-админу."""
    with session() as s:
        ids = [t.id for t in s.exec(select(TopUp)).all()]
    return {tid: money_of(tid) for tid in ids}


@router.get("/me")
def me(uid: int = Depends(user_id)):
    from .roles import ROLE_NAMES, can_write, sees_money
    r = role_of_(uid)
    return {"id": uid, "role": r, "role_name": ROLE_NAMES.get(r, r), "can_write": can_write(r), "sees_money": sees_money(r)}


class UserIn(BaseModel):
    tg_id: int
    name: str = ""
    role: str


@router.get("/users")
def list_users(uid: int = Depends(sysadmin)):
    from .roles import users
    return users()


@router.post("/users")
def save_user(body: UserIn, uid: int = Depends(sysadmin)):
    from .roles import set_role, users
    try:
        set_role(body.tg_id, body.role, body.name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    from .backup import mark_dirty
    mark_dirty()
    return users()


@router.delete("/users/{tg}")
def drop_user(tg: int, uid: int = Depends(sysadmin)):
    from .roles import remove, users
    try:
        remove(tg)
    except ValueError as e:
        raise HTTPException(400, str(e))
    from .backup import mark_dirty
    mark_dirty()
    return users()


@router.post("/topups")
def create_topup(body: TopUpIn, uid: int = Depends(writer)):
    with session() as s:
        t = TopUp(**body.model_dump())
        s.add(t); s.commit(); s.refresh(t)
    set_active_topup(t.id)            # a new top-up becomes the one chat documents go to
    return t


@router.post("/topups/{tid}/activate")
def activate_topup(tid: int, uid: int = Depends(writer)):
    set_active_topup(tid)
    return {"ok": True}


@router.delete("/topups/{tid}")
def delete_topup(tid: int, uid: int = Depends(writer)):
    """Delete a top-up with everything booked into it (its invoices + lines, freight paid from it)."""
    with session() as s:
        for inv in s.exec(select(Invoice).where(Invoice.topup_id == tid)).all():
            for l in s.exec(select(Line).where(Line.invoice_id == inv.id)).all():
                s.delete(l)
            s.delete(inv)
        for lg in s.exec(select(Logistics).where(Logistics.topup_id == tid)).all():
            s.delete(lg)
        t = s.get(TopUp, tid)
        if t:
            s.delete(t)
        s.commit()
    if _settings().get("active_topup") == tid:
        _store.update({"active_topup": None})   # falls back to the newest
    return {"ok": True}


@router.put("/topups/{tid}")
def update_topup(tid: int, body: TopUpIn, uid: int = Depends(writer)):
    with session() as s:
        t = s.get(TopUp, tid)
        for k, v in body.model_dump().items():
            setattr(t, k, v)
        s.add(t); s.commit()
        return snapshot(s, tid)


@router.get("/topups/{tid}")
def get_topup(tid: int, uid: int = Depends(user_id)):
    from .roles import can_write
    with session() as s:
        if not can_write(role_of_(uid)):             # 1С operator: date only, export is allowed
            t = s.get(TopUp, tid)
            if not t:
                raise HTTPException(404)
            return {"topup": {"id": t.id, "date": t.date}, "viewer": True}
        return snapshot(s, tid)


@router.post("/invoices")
def save_invoice(body: InvoiceIn, inv_id: int | None = None, uid: int = Depends(writer)):
    from .ai import find_mawb
    body.client_code = (body.client_code or "").strip() or marking()
    with session() as s0:                                # one name per farm: «Positano» -> «Tessa», «ZEEFLORA LTD» -> «Zeeflora»
        fm = resolve_farm(s0, body.farm)
        if fm:
            body.farm = fm.name
    body.awb = find_mawb(body.awb) or body.awb.strip()   # one spelling everywhere: 065-40538245
    hand_kg = {l.name for l in body.lines if l.weight_kg} if inv_id else set()
    _apply_box_rules(body)
    prices = {round(l.price_usd, 4) for l in body.lines if l.stems}
    if not inv_id and len(prices) == 1 and len(body.lines) > 1:
        body.alloc_mode = "stems"    # one price for everything (hydrangeas): ₽ paid / stems
    if not body.awb:
        body.awb = infer_mawb(body.farm)[0] or ""      # typed by hand without MAWB -> take it from the breakdown
    with session() as s:
        data = body.model_dump(exclude={"lines", "box_mismatch", "stems_total", "boxes_detail"})
        inv = s.get(Invoice, inv_id) if inv_id else Invoice(**data)
        if inv_id:
            from .autolog import lock as _lock
            for f in ("awb", "weight_kg", "arrived_at"):
                a, b = data.get(f), getattr(inv, f)
                same = norm_awb(a or "") == norm_awb(b or "") if f == "awb" else str(a or "") == str(b or "")
                if f in data and not same:
                    _lock(inv_id, f)               # a person changed it in the editor -> automatics keep off
            for k, v in data.items():
                setattr(inv, k, v)
            for l in s.exec(select(Line).where(Line.invoice_id == inv_id)).all():
                s.delete(l)
        s.add(inv); s.commit(); s.refresh(inv)
        for l in body.lines:
            s.add(Line(invoice_id=inv.id, **l.model_dump()))
        if hand_kg:
            from .autolog import lock as _lock
            for n in hand_kg:
                _lock(inv.id, f"linekg:{n}")
        _fill_weight_from_logistics(s, inv)
        s.commit()
        if not inv.topup_id and not getattr(inv, "via_broker", False):
            inv.paid = False
            s.add(inv); s.commit()
        if body.boxes_detail and not inv.boxes_json:
            inv.boxes_json = json.dumps(body.boxes_detail, ensure_ascii=False)
            s.add(inv); s.commit()
        dis = [{**x, "resolved": False} for x in (body.box_mismatch or [])]
        lines_sum = sum(l.stems for l in body.lines)
        if body.stems_total and abs(lines_sum - body.stems_total) >= 1 and not dis:   # any farm: lines ≠ TOTAL
            dis.append({"box": "ИТОГО инвойса", "box_stems": body.stems_total, "units": lines_sum,
                        "varieties": [l.name for l in body.lines], "resolved": False})
        if False and dis and not inv.discrepancy_json:       # «спроси кладовщика» switched off (06.11)
            inv.discrepancy_json = json.dumps(dis, ensure_ascii=False)
            s.add(inv); s.commit()
        return snapshot(s, inv.topup_id)


class AwbIn(BaseModel):
    awb: str = ""


@router.post("/invoices/{inv_id}/awb")
def set_invoice_awb(inv_id: int, body: AwbIn, uid: int = Depends(writer)):
    """Quick fix from «В пути»: put this invoice on a MAWB (or clear it). Nothing else changes."""
    from .ai import find_mawb
    raw = (body.awb or "").strip()
    awb = find_mawb(raw) or (f"{re.sub(r'[^0-9]', '', raw)[:3]}-{re.sub(r'[^0-9]', '', raw)[3:]}"
                             if len(re.sub(r"[^0-9]", "", raw)) == 11 else raw)
    if raw and len(re.sub(r"[^0-9]", "", awb)) != 11:
        raise HTTPException(400, "MAWB — 11 цифр, например 369-99583094")
    with session() as s:
        inv = s.get(Invoice, inv_id)
        if not inv:
            raise HTTPException(404, "Инвойс не найден")
        inv.awb = awb
        from .autolog import lock as _lock
        _lock(inv.id, "awb")
        if awb:
            old_kg, inv.weight_kg = inv.weight_kg, None
            _fill_weight_from_logistics(s, inv)
            inv.weight_kg = inv.weight_kg or old_kg
        inv.note = ((inv.note or "") + " · MAWB указан вручную").strip(" ·") if "MAWB указан вручную" not in (inv.note or "") else inv.note
        s.add(inv); s.commit()
    from .backup import mark_dirty
    mark_dirty()
    return {"ok": True, "awb": awb}


class SplitIn(BaseModel):
    awb: str
    lines: dict[int, float] = {}     # line id -> stems that went on the OTHER MAWB
    boxes: list[int] = []            # OR: numbers (1-based) of the boxes that went there — from the box detail


def _single_boxes(iid: int) -> list:
    """Box detail with qty>1 expanded into single boxes: [{pack, content:[{name, stems}]}]."""
    b = get_boxes(iid, 0)["boxes"]
    out = []
    for x in b:
        for _ in range(int(x.get("qty") or 1)):
            out.append({"qty": 1, "pack": x.get("pack"),
                        "content": [{"name": c.get("name"),
                                     "stems_per_box": c.get("stems_per_box") if c.get("stems_per_box") is not None
                                     else round((c.get("stems_total") or c.get("stems") or 0) / max(1, int(x.get("qty") or 1)), 2)}
                                    for c in x.get("content") or []]})
    return out


@router.post("/invoices/{inv_id}/split")
async def split_invoice(inv_id: int, body: SplitIn, uid: int = Depends(writer)):
    """The forwarder put part of the boxes on another MAWB (Expolanka sent box 2 with the next flight).
    The invoice stays in ONE place (its own MAWB, one cost); it ALSO carries its farm's share of the other MAWB's
    freight — the farm's kg in that MAWB's breakdown. The other MAWB's packing no longer waits for this farm."""
    from .ai import find_mawb
    from .kbreak import skip_farm
    raw = (body.awb or "").strip()
    dig = re.sub(r"[^0-9]", "", raw)
    awb = find_mawb(raw) or (f"{dig[:3]}-{dig[3:]}" if len(dig) == 11 else "")
    if not awb:
        raise HTTPException(400, "MAWB — 11 цифр, например 074-48015004")
    k = norm_awb(awb)
    with session() as s:
        inv = s.get(Invoice, inv_id)
        if not inv:
            raise HTTPException(404, "Инвойс не найден")
        if norm_awb(inv.awb or "") == k:
            raise HTTPException(400, "Это тот же MAWB, что у инвойса")
        aw = s.get(AwbWeights, k)
        d = json.loads(aw.farm_kg_json or "{}") if aw else {}
        keys = _farm_keys(s, inv.farm)
        kg = next((v for f, v in d.items() if _norm_name(f) in keys), None)
        farm, own_awb = inv.farm, inv.awb
    if not kg:
        raise HTTPException(400, f"В разбивке MAWB {awb} нет кг фермы {farm} — сначала загрузи разбивку этого MAWB")
    with _store.edit() as d:
        ex = d.setdefault("extra_freight", {})
        ex[str(inv_id)] = {**(ex.get(str(inv_id)) or {}), k: float(kg)}
    with session() as s:
        inv = s.get(Invoice, inv_id)
        inv.note = ((inv.note or "") + f" · часть коробок прилетела MAWB {awb} ({kg:g} кг) — логистика с обоих рейсов").strip(" ·")
        s.add(inv)
        from .autolog import note as _note
        _note(s, inv_id, farm, own_awb, "split", f"часть коробок прилетела MAWB {awb}: +{kg:g} кг логистики того рейса",
              "вручную в приложении")
        s.commit()
    skip_farm(k, farm)                            # the other MAWB's packing doesn't wait for this farm
    from .backup import mark_dirty
    mark_dirty()
    return {"ok": True, "id": inv_id,
            "text": f"Готово: {farm} остаётся одним инвойсом на MAWB {own_awb}. Логистика — с обоих рейсов "
                    f"(+{kg:g} кг с {awb}), себестоимость единая."}


@router.delete("/invoices/{inv_id}")
def delete_invoice(inv_id: int, uid: int = Depends(writer)):
    with session() as s:
        inv = s.get(Invoice, inv_id)
        for l in s.exec(select(Line).where(Line.invoice_id == inv_id)).all():
            s.delete(l)
        tid = inv.topup_id
        s.delete(inv); s.commit()
        return snapshot(s, tid)


@router.post("/logistics")
def save_logistics(body: LogisticsIn, log_id: int | None = None, view_topup: int | None = None,
                   uid: int = Depends(writer)):
    with session() as s:
        from .ai import find_mawb
        body.awb = find_mawb(body.awb) or body.awb.strip()
        body.leg = leg_of(body.provider, body.leg)      # Expolanka -> air, Floratrack -> msk
        data = body.model_dump(exclude={"farm_kg"})
        lg = s.get(Logistics, log_id) if log_id else Logistics(**data)
        if log_id:
            for k, v in data.items():
                setattr(lg, k, v)
        s.add(lg)
        _store_weights(s, body.awb, body.farm_kg, replace=True)
        s.commit()
        return snapshot(s, view_topup or body.topup_id or 0)


@router.delete("/logistics/{log_id}")
def delete_logistics(log_id: int, view_topup: int, uid: int = Depends(writer)):
    with session() as s:
        s.delete(s.get(Logistics, log_id)); s.commit()
        return snapshot(s, view_topup)


@router.get("/awb/{awb}")
def awb_invoices(awb: str, uid: int = Depends(user_id)):
    with session() as s:
        k = norm_awb(awb)
        return [{"id": i.id, "farm": i.farm, "weight_kg": i.weight_kg, "topup_id": i.topup_id}
                for i in s.exec(select(Invoice)).all() if norm_awb(i.awb) == k]


class WeightsIn(BaseModel):
    awb: str
    farm_kg: dict[str, float] = {}
    source_file: str | None = None


def weights_now(awb: str) -> dict:
    with session() as s:
        row = s.get(AwbWeights, norm_awb(awb))
        k = norm_awb(awb)
        invs = [{"id": i.id, "farm": i.farm, "weight_kg": i.weight_kg, "topup_id": i.topup_id}
                for i in s.exec(select(Invoice)).all() if norm_awb(i.awb) == k]
        return {"awb": awb, "farm_kg": json.loads(row.farm_kg_json) if row else {}, "invoices": invs}


def store_breakdown(awb: str, per_farm_kg: list, source_file=None) -> dict:
    """Used by the bot: a breakdown with a MAWB is applied straight away, no draft needed."""
    farm_kg = {x["farm"]: x["kg"] for x in per_farm_kg or [] if x.get("farm") and x.get("kg")}
    with session() as s:
        _store_weights(s, awb, farm_kg, source_file, replace=True)
        s.commit()
    from .backup import mark_dirty
    mark_dirty()
    return weights_now(awb)


@router.get("/weights/{awb}")
def _get_weights_alias(awb: str, uid: int = Depends(user_id)):
    return weights_now(awb)


def get_weights(awb: str, uid: int = Depends(user_id)):
    """Breakdown for a MAWB + the farm invoices already on it."""
    with session() as s:
        row = s.get(AwbWeights, norm_awb(awb))
        k = norm_awb(awb)
        invs = [{"id": i.id, "farm": i.farm, "weight_kg": i.weight_kg, "topup_id": i.topup_id}
                for i in s.exec(select(Invoice)).all() if norm_awb(i.awb) == k]
        return {"awb": awb, "farm_kg": json.loads(row.farm_kg_json) if row else {}, "invoices": invs}


@router.post("/weights")
def save_weights(body: WeightsIn, uid: int = Depends(writer)):
    with session() as s:
        _store_weights(s, body.awb, body.farm_kg, body.source_file)
        s.commit()
    return get_weights(body.awb, uid)


class MarkingIn(BaseModel):
    marking: str


@router.get("/settings/marking")
def get_marking(uid: int = Depends(user_id)):
    return {"marking": marking()}


@router.post("/settings/marking")
def set_marking(body: MarkingIn, uid: int = Depends(writer)):
    m = body.marking.strip().upper()
    if not m:
        raise HTTPException(400, "пустая маркировка")
    _store.update({"marking": m})
    from .backup import mark_dirty
    mark_dirty()
    return {"marking": m}


# ---------- Expolanka: every Kenya flight must have its air-freight invoice ----------
def missing_expolanka(min_days: int = 3) -> list[dict]:
    """Kenya MAWBs (from 01.10.2026) that have farm invoices but no Expolanka air-freight bill yet."""
    from collections import defaultdict
    from datetime import datetime
    have = set()
    by = defaultdict(list)
    with session() as s:
        for lg in s.exec(select(Logistics)).all():
            if lg.awb and (lg.leg == "air" or "expolanka" in (lg.provider or "").lower()):
                have.add(norm_awb(lg.awb))
        for i in s.exec(select(Invoice)).all():
            if i.country == "Кения" and (i.awb or "").strip():
                by[norm_awb(i.awb)].append(i)
    out, today = [], datetime.now()
    for k, invs in by.items():
        if k in have:
            continue
        ds = []
        for i in invs:
            for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
                try:
                    ds.append(datetime.strptime((i.invoice_date or "")[:10], fmt))
                    break
                except ValueError:
                    pass
        d = max(ds) if ds else None
        if d and d < datetime(2026, 10, 1):
            continue
        if d and (today - d).days < min_days:
            continue
        out.append({"awb": invs[0].awb, "date": d.strftime("%d.%m") if d else "?",
                    "farms": sorted({i.farm for i in invs}), "days": (today - d).days if d else None})
    return sorted(out, key=lambda x: -(x["days"] or 0))


# ---------- settlements with farms (advances / debts) ----------
def ledger_view() -> dict:
    with session() as s:
        tops, invs, lines, logs = _all(s)
        res = compute(0, tops, invs, lines, logs, _awb_kg(s))
    from . import calc
    op = {v[2]: v[0] for v in calc.OPENINGS.values() if len(v) > 2}
    farms = sorted(res.ledger.values(), key=lambda f: (-abs(f["balance_usd"]), f["farm"]))
    for f in farms:
        f["opening_usd"] = op.get(f["farm"]) or 0
    return {"farms": [f for f in farms if abs(f["balance_usd"]) > 0.01 or f["advances"] or f["debts"]]}


def calc_rule_account(farm: str) -> str:
    from . import calc
    return (calc.RULES.get((farm or "").strip().lower()) or {}).get("account") or ""


def farm_balance_text(farm: str) -> str:
    """«Kikwetu: аванс $100 (по 95.34 ₽/$, оплата 23.09)» / «долг $150» / «расчёты закрыты»."""
    with session() as s:
        tops, invs, lines, logs = _all(s)
        res = compute(0, tops, invs, lines, logs, _awb_kg(s))
    acc = calc_rule_account(farm)
    f = next((v for k, v in res.ledger.items() if k.lower() == (farm or "").lower()
              or (acc and k.lower().startswith(acc.lower()))), None)
    if acc and f:
        farm = f["farm"]
    if not f or (abs(f["balance_usd"]) < 0.01 and not f["debts"]):
        return f"⚖️ {farm}: расчёты закрыты, аванса и долга нет"
    parts = []
    if f["advance_usd"] > 0.01:
        parts.append(f"аванс ${f['advance_usd']:,.2f}".replace(",", " ") + " (" + ", ".join(
            f"${a['usd']:g} по {a['rate']:.2f} ₽/$ от {a['from']}" for a in f["advances"]) + ")")
    if f["debt_usd"] > 0.01:
        parts.append(f"долг ${f['debt_usd']:,.2f}".replace(",", " ") + " — ≈ по последнему курсу, уточнится после оплаты")
    return f"⚖️ {farm}: " + "; ".join(parts)


def _farm_now(farm: str):
    v = ledger_view()
    acc = calc_rule_account(farm)
    return next((f for f in v["farms"] if f["farm"].lower() == (farm or "").lower()
                 or (acc and f["farm"].lower().startswith(acc.lower()))), None)


def farm_balance_projection(farm: str, total: float) -> str:
    """Before booking an unpaid invoice: «Kikwetu: сейчас аванс $48 → после поставки долг $512.20»."""
    f = _farm_now(farm)
    bal = f["balance_usd"] if f else 0.0
    now = "расчёты закрыты" if abs(bal) < 0.01 else (f"аванс ${bal:,.2f}" if bal > 0 else f"долг ${-bal:,.2f}")
    after = bal - (total or 0)
    aft = "ровно" if abs(after) < 0.01 else (f"аванс ${after:,.2f}" if after > 0 else f"долг ${-after:,.2f}")
    return f"⚖️ {farm}: сейчас {now} → после этой поставки {aft} (инвойс ${total:,.2f})".replace(",", " ")


def adjust_farm_balance(farm: str, target_usd: float):
    """«У фермы другой баланс»: make the balance BEFORE the new invoice equal target (via the opening balance)."""
    f = _farm_now(farm)
    cur = f["balance_usd"] if f else 0.0
    delta = target_usd - cur
    if abs(delta) < 0.005:
        return
    with session() as s:
        fr = resolve_farm(s, farm)
        if not fr:
            return                                   # never invent a farm from a ledger label
        was = fr.opening_usd or 0
        fr.opening_usd = was + delta
        s.add(fr)
        from .autolog import note
        note(s, None, fr.name, "", "opening", f"баланс до бота: {was:+g} → {fr.opening_usd:+g} $",
             f"ответ «✏️ У фермы был другой баланс»: было {cur:+.2f}, сказали {target_usd:+.2f}")
        s.commit()
    from .backup import mark_dirty
    mark_dirty()


@router.get("/invoices/{inv_id}/balance_before")
def balance_before(inv_id: int, uid: int = Depends(writer)):
    """Farm balance right BEFORE this invoice (earlier invoices + payments + opening), and where the advance came from."""
    from .calc import farm_ledger, rate_of
    from collections import defaultdict
    with session() as s:
        tops, invs, lines, logs = _all(s)
        me = s.get(Invoice, inv_id)
        if not me:
            raise HTTPException(404)
        earlier = [i for i in invs if i.id < inv_id]
        lbi = defaultdict(list)
        for l in lines:
            lbi[l.invoice_id].append(l)
        est = rate_of(max(tops, key=lambda t: t.id)) if tops else 0
        led = farm_ledger(tops, earlier, lbi, est)
        acc = calc_rule_account(me.farm)
        f = next((v for k, v in led["farms"].items() if k.lower() == me.farm.lower()
                  or (acc and k.lower().startswith(acc.lower()))), None)
        src = []
        for i in earlier:
            if i.farm == me.farm and i.id in led["inv"]:
                r = led["inv"][i.id]
                if r["farm_usd"] > r["total"] + 0.005:
                    src.append(f"{i.invoice_date or ''} № {i.invoice_no or '—'}: дошло ${r['farm_usd']:g} при инвойсе ${r['total']:g}")
    return {"advance": (f or {}).get("advance_usd", 0), "debt": (f or {}).get("debt_usd", 0),
            "advances": (f or {}).get("advances", []), "from": src}


class FarmPayIn(BaseModel):
    farm: str
    topup_id: int
    usd_sent: float                    # left the top-up (with costs)
    usd_credited: float | None = None  # reached the farm (None = same as sent)
    rub: float | None = None


@router.post("/farm_payment")
def farm_payment(body: FarmPayIn, uid: int = Depends(writer)):
    """Pay a farm's debt (or put an advance) from a top-up, without a new invoice.
    The ledger settles the oldest debt first at THIS payment's rate -> those stems' cost is recalculated."""
    import uuid
    from datetime import date
    from .models import BrokerDeposit
    with session() as s:
        f = resolve_farm(s, body.farm)
        name = f.name if f else body.farm
        acc = calc_rule_account(name) or name
        s.add(BrokerDeposit(ext_id=f"pay-{uuid.uuid4().hex[:10]}", account=acc, date=date.today().isoformat(),
                            usd_sent=body.usd_sent, usd_credited=body.usd_credited or body.usd_sent,
                            topup_id=body.topup_id, rub=body.rub))
        s.commit()
    from .backup import mark_dirty
    mark_dirty()
    return {"text": farm_balance_text(name)}


def awb_payments_xlsx(awb: str) -> tuple[bytes, str]:
    """Everything paid for one MAWB, whatever top-ups it came from: farm invoices, debt payments, logistics."""
    from openpyxl import Workbook
    from openpyxl.styles import Border, Font, PatternFill, Side
    from .models import BrokerDeposit
    k = norm_awb(awb)
    with session() as s:
        tops, invs, lines, logs = _all(s)
        res = compute(0, tops, invs, lines, logs, _awb_kg(s))
        tmap = {t.id: t for t in tops}
        mine = [i for i in invs if norm_awb(i.awb) == k]
        deps = s.exec(select(BrokerDeposit)).all()
    if not mine:
        raise HTTPException(404, "По этому MAWB инвойсов нет")
    disp = mine[0].awb
    thin = Side(style="thin", color="BFBFBF"); box = Border(left=thin, right=thin, top=thin, bottom=thin)
    hdr = lambda ws, r, cols: [setattr(ws.cell(r, c, h), "font", Font(bold=True)) or
                               setattr(ws.cell(r, c), "fill", PatternFill("solid", fgColor="D9E1F2")) or
                               setattr(ws.cell(r, c), "border", box) for c, h in enumerate(cols, 1)]
    wb = Workbook(); ws = wb.active; ws.title = "Оплаты по MAWB"
    ws["A1"] = f"Оплаты по MAWB {disp}"; ws["A1"].font = Font(bold=True, size=14)
    r = 3
    ws.cell(r, 1, "ЦВЕТЫ (инвойсы ферм)").font = Font(bold=True); r += 1
    cols = ["Ферма", "Инвойс №", "Дата", "Пополнение", "Курс пополн.", "Оплачено $", "Оплачено ₽", "Дошло до фермы $",
            "Итог инвойса $", "Себестоимость товара ₽", "Из чего (части оплаты)", "Статус"]
    hdr(ws, r, cols); r += 1
    t_usd = t_rub = t_cost = 0
    for i in sorted(mine, key=lambda x: x.farm):
        led = res.inv_ledger.get(i.id) or {}
        t = tmap.get(i.topup_id)
        rub = res.invoice_rub.get(i.id, 0) if i.topup_id else 0
        parts = "; ".join(f"${p['usd']:.2f} × {p['rate']:.2f} ({p['src']})" for p in led.get("parts", []))
        if led.get("debt_usd", 0) > 0.005:
            parts += f"; долг ${led['debt_usd']:.2f} ≈"
        status = ("брокер (выписка)" if getattr(i, "via_broker", False) else "оплачен" if i.topup_id else "НЕ оплачен")
        row = [i.farm, i.invoice_no or "", i.invoice_date or "", t.date if t else ("брокер" if i.via_broker else "—"),
               round(rate_of(t), 4) if t else None, i.usd_paid if i.topup_id else None, rub or None,
               led.get("farm_usd") or None, round(led.get("total", 0), 2), round(res.invoice_cost.get(i.id, 0)), parts, status]
        for c, v in enumerate(row, 1):
            ws.cell(r, c, v).border = box
        t_usd += i.usd_paid if i.topup_id else 0; t_rub += rub; t_cost += res.invoice_cost.get(i.id, 0)
        r += 1
    for c, v in ((1, "ИТОГО"), (6, round(t_usd, 2)), (7, round(t_rub)), (10, round(t_cost))):
        ws.cell(r, c, v).font = Font(bold=True)
    r += 2
    farms = {i.farm.lower() for i in mine}
    dp = [d for d in deps if (d.ext_id or "").startswith("pay-") and (d.account or "").lower() in farms]
    if dp:
        ws.cell(r, 1, "ОПЛАТЫ ДОЛГОВ ФЕРМАМ (без инвойса)").font = Font(bold=True); r += 1
        hdr(ws, r, ["Ферма", "Дата", "Пополнение", "Оплачено $", "Дошло $", "₽"]); r += 1
        for d in dp:
            t = tmap.get(d.topup_id)
            for c, v in enumerate([d.account, d.date, t.date if t else "—", d.usd_sent, d.usd_credited,
                                   round(d.rub or (d.usd_sent * rate_of(t) if t else 0))], 1):
                ws.cell(r, c, v).border = box
            r += 1
        r += 1
    ws.cell(r, 1, "ЛОГИСТИКА").font = Font(bold=True); r += 1
    hdr(ws, r, ["ТК", "Счёт №", "Пополнение", "$", "₽", "Оплачен"]); r += 1
    l_rub = 0
    for lg in [x for x in logs if norm_awb(x.awb) == k]:
        t = tmap.get(lg.topup_id)
        rub = lg.rub if lg.rub is not None else ((lg.usd or 0) * rate_of(t) if t else None)
        name = "ТК Кения" if lg.leg == "air" else "ТК МСК"
        for c, v in enumerate([name, lg.invoice_no, t.date if t else "—", lg.usd, round(rub) if rub else None,
                               "да" if lg.paid else "нет (≈)"], 1):
            ws.cell(r, c, v).border = box
        l_rub += rub or 0
        r += 1
    ws.cell(r, 1, "ИТОГО логистика").font = Font(bold=True); ws.cell(r, 5, round(l_rub)).font = Font(bold=True)
    r += 2
    ws.cell(r, 1, "ВСЕГО ПО MAWB, ₽ (товар + логистика)").font = Font(bold=True, size=12)
    ws.cell(r, 5, round(t_cost + l_rub)).font = Font(bold=True, size=12)
    for col, w in zip("ABCDEFGHIJKL", (22, 12, 12, 13, 11, 12, 13, 14, 13, 18, 60, 14)):
        ws.column_dimensions[col].width = w
    buf = io.BytesIO(); wb.save(buf)
    return buf.getvalue(), f"Оплаты_MAWB_{re.sub(r'[^0-9-]', '', disp)}.xlsx"


def awb_operator_xlsx(awb: str, with_unpaid: bool = False) -> tuple[bytes, str, list]:
    """The operator's usual sheet (nomenclature, ₽ per stem, logistics), only for this MAWB —
    one sheet per top-up that paid for it. Unpaid invoices are listed separately."""
    import tempfile
    from pathlib import Path
    k = norm_awb(awb)
    with session() as s:
        tops, invs, lines, logs = _all(s)
        kg, bd = _awb_kg(s), _awb_breakdown(s)
        mine = [i for i in invs if norm_awb(i.awb) == k]
        if not mine:
            raise HTTPException(404, "По этому MAWB инвойсов нет")
        tmap = {t.id: t for t in tops}
        path = Path(tempfile.mkdtemp()) / "op.xlsx"
        from .calc import compute, broker_topup
        res0 = compute(0, tops, invs, lines, logs, kg)
        btid = {i.id: broker_topup(res0, i) for i in mine if getattr(i, "via_broker", False) and not i.topup_id}
        for tid in sorted({i.topup_id for i in mine if i.topup_id in tmap} | {t for t in btid.values() if t in tmap}):
            excel.build(path, tmap[tid], tops, invs, lines, logs, awb_kg=kg, awb_breakdown=bd, operator=True, only_awb=k)
        if any(t not in tmap for t in btid.values()):          # broker purchase not covered by a deposit yet
            from types import SimpleNamespace
            pseudo = SimpleNamespace(id=-1, date="Брокер", usd=0, rub=0, sheet_name=None)
            excel.build(path, pseudo, tops, invs, lines, logs, awb_kg=kg, awb_breakdown=bd, operator=True,
                        only_awb=k, broker=True)
        unpaid = sorted({i.farm for i in mine if not i.topup_id and not getattr(i, "via_broker", False)})
        awb_disp = mine[0].awb
        if unpaid and with_unpaid:                     # operator needs a price before we pay: ≈ sheet, clearly marked
            from types import SimpleNamespace
            pseudo = SimpleNamespace(id=-2, date="≈", usd=0, rub=0, sheet_name=None)
            excel.build(path, pseudo, tops, invs, lines, logs, awb_kg=kg, awb_breakdown=bd, operator=True,
                        only_awb=k, unpaid=True)
        s.rollback()                                   # build() renames top-up sheets in memory — never save that
    if not path.exists():
        raise HTTPException(400, "По этому MAWB ещё ничего не оплачено — листу оператора нечего показать")
    return path.read_bytes(), f"Учет_MAWB_{re.sub(r'[^0-9-]', '', awb_disp)}.xlsx", unpaid


@router.post("/awb/{awb}/operator_export")
async def awb_operator_export(awb: str, uid: int = Depends(writer)):
    from aiogram.types import BufferedInputFile
    data, fname, unpaid = awb_operator_xlsx(awb)
    if BOT:
        await BOT.send_document(uid, BufferedInputFile(data, fname),
                                caption=f"📊 Учёт по MAWB {awb} (формат оператора)"
                                        + (f"\nНе оплачены, в файл не вошли: {', '.join(unpaid)}" if unpaid else ""))
    return {"ok": True}


@router.post("/awb/{awb}/payments_export")
async def awb_payments_export(awb: str, uid: int = Depends(writer)):
    from aiogram.types import BufferedInputFile
    data, fname = awb_payments_xlsx(awb)
    if BOT:
        await BOT.send_document(uid, BufferedInputFile(data, fname), caption=f"💳 Оплаты по MAWB {awb}")
    return {"ok": True}


@router.get("/ledger")
def get_ledger(uid: int = Depends(writer)):
    return ledger_view()


class OpeningIn(BaseModel):
    farm: str
    usd: float                 # + advance at the farm / − our debt
    rate: float | None = None


class BalanceIn(BaseModel):
    farm: str                  # ledger row name («Кондор (Гортензия)», «Брокер (Plazoleta)»)
    usd: float | None = None   # wanted CURRENT balance: + advance at the farm / − our debt
    reset_opening: bool = False


@router.post("/ledger/balance")
def set_farm_balance(body: BalanceIn, uid: int = Depends(writer)):
    """Manual fix from «Расчёты с фермами»: make the farm's CURRENT balance what the person says
    (done through the «balance before the bot»), or just zero that opening balance. Logged in the journal."""
    from .autolog import note
    rows = {f["farm"]: f for f in ledger_view()["farms"]}
    cur = (rows.get(body.farm) or {}).get("balance_usd", 0.0)
    with session() as s:
        fr = s.exec(select(Farm).where(Farm.name == body.farm)).first()        # exact row name first
        if not fr and body.farm.lower().startswith("брокер"):
            cands = [f for f in s.exec(select(Farm)).all() if (f.account or "").strip().lower() == "брокер"]
            fr = next((f for f in cands if f.opening_usd), None) or (cands[0] if cands else None)
        if not fr:
            fr = resolve_farm(s, body.farm)
        if not fr:
            raise HTTPException(404, "Ферма не найдена")
        was = fr.opening_usd or 0
        if body.reset_opening:
            fr.opening_usd, why = 0, "обнулили «баланс до бота» вручную"
        else:
            if body.usd is None:
                raise HTTPException(400, "Впиши баланс: + аванс у фермы, − наш долг")
            fr.opening_usd, why = round(was + (body.usd - cur), 2), f"вручную: баланс сейчас {cur:+.2f} → {body.usd:+.2f}"
        s.add(fr)
        note(s, None, fr.name, "", "opening", f"баланс до бота: {was:+g} → {fr.opening_usd:+g} $", why)
        s.commit()
    from .backup import mark_dirty
    mark_dirty()
    return ledger_view()


@router.post("/ledger/opening")
def set_opening(body: OpeningIn, uid: int = Depends(writer)):
    """Balance with a farm that existed BEFORE the bot (e.g. a $48 advance)."""
    with session() as s:
        f = resolve_farm(s, body.farm, create_country="Кения")
        f.opening_usd, f.opening_rate = body.usd, body.rate
        s.add(f); s.commit()
    from .backup import mark_dirty
    mark_dirty()
    return ledger_view()


# ---------- archive of every uploaded document ----------
def record_upload(uid: int, user: str, filename: str, mime: str, tg_file_id=None, local_path=None, kind="") -> int:
    from datetime import datetime, timedelta, timezone
    from .models import Upload
    ts = (datetime.now(timezone.utc) + timedelta(hours=3)).strftime("%d.%m.%Y %H:%M")
    with session() as s:
        u = Upload(ts=ts, uid=uid, user=user, filename=filename, mime=mime, tg_file_id=tg_file_id,
                   local_path=local_path, kind=kind)
        s.add(u); s.commit(); s.refresh(u)
        return u.id


def update_upload(up_id: int, kind: str = None, summary: str = None):
    from .models import Upload
    if not up_id:
        return
    with session() as s:
        u = s.get(Upload, up_id)
        if u:
            if kind is not None:
                u.kind = kind
            if summary is not None:
                u.summary = summary[:300]
            s.add(u); s.commit()
    from .backup import mark_dirty
    mark_dirty()


KIND_RU = {"farm_invoice": "инвойс фермы", "freight_invoice": "счёт ТК", "kg_breakdown": "разбивка кг",
           "topup_receipt": "пополнение", "kenya_breakdown": "детализация Кении", "floratrack": "отчёт ТК МСК",
           "master": "мастер-файл учёта", "other": "другое"}


@router.get("/uploads")
def list_uploads(uid: int = Depends(sysadmin)):
    """Archive for the system admin: who sent what, and what is left of it in the books."""
    from .models import Upload
    with session() as s:
        ups = s.exec(select(Upload).order_by(Upload.id.desc()).limit(300)).all()
        invs = s.exec(select(Invoice)).all()
        tdate = {t.id: t.date for t in s.exec(select(TopUp)).all()}
    drafts = {}
    for p in DRAFTS.glob("*.json"):
        try:
            d = json.loads(p.read_text())
            if d.get("upload_id"):
                drafts.setdefault(d["upload_id"], []).append(d.get("farm") or "")
        except ValueError:
            pass
    out = []
    for u in ups:
        booked = [i for i in invs if i.source_file == f"up:{u.id}"]
        if booked:
            status = "в учёте: " + ", ".join(f"{i.farm} ({tdate.get(i.topup_id, 'в пути')})" for i in booked)
        elif u.id in drafts:
            status = "черновик"
        elif u.kind in ("farm_invoice", "freight_invoice"):
            status = "нет в учёте — удалён или не внесён"
        else:
            status = ""
        out.append({**u.model_dump(), "kind_ru": KIND_RU.get(u.kind, u.kind or "—"), "status": status,
                    "gone": status.startswith("нет в учёте")})
    return out


@router.post("/uploads/{up_id}/send")
async def resend_upload(up_id: int, uid: int = Depends(sysadmin)):
    """Send the ORIGINAL file back into the admin's chat with the finance bot."""
    from aiogram.types import FSInputFile
    from .models import Upload
    with session() as s:
        u = s.get(Upload, up_id)
    if not u or not BOT:
        raise HTTPException(404)
    cap = f"📎 {u.filename or 'документ'} · {u.user} · {u.ts}"
    if u.tg_file_id:
        if u.mime.startswith("image/") and not u.filename:
            await BOT.send_photo(uid, u.tg_file_id, caption=cap)
        else:
            await BOT.send_document(uid, u.tg_file_id, caption=cap)
    elif u.local_path and (DATA_DIR / "files" / u.local_path).exists():
        await BOT.send_document(uid, FSInputFile(DATA_DIR / "files" / u.local_path, filename=u.filename), caption=cap)
    else:
        raise HTTPException(410, "Файл не сохранился")
    return {"ok": True}


# ---------- client markings & chats ----------
@router.get("/markings")
def list_markings(uid: int = Depends(writer)):
    from .clients import registry
    return {"markings": registry(), "default": marking()}


class MarkIn(BaseModel):
    name: str


@router.post("/markings")
def add_marking(body: MarkIn, uid: int = Depends(writer)):
    from .clients import registry, save_registry
    reg = registry()
    reg.setdefault(body.name.strip().upper(), [])
    save_registry(reg)
    return {"markings": reg}


@router.delete("/markings/{name}")
def drop_marking(name: str, chat_id: int | None = None, thread_id: int | None = None, uid: int = Depends(writer)):
    from .clients import registry, save_registry
    reg = registry()
    n = name.strip().upper()
    if chat_id is None:
        reg.pop(n, None)
    else:
        reg[n] = [c for c in reg.get(n, []) if not (c["chat_id"] == chat_id and c.get("thread_id") == thread_id)]
    save_registry(reg)
    return {"markings": reg}


class AwbMarksIn(BaseModel):
    markings: list[str]


@router.post("/awb/{awb}/markings")
def set_awb_markings(awb: str, body: AwbMarksIn, uid: int = Depends(writer)):
    """Markings present in a shipment: set on every invoice of this MAWB."""
    k = norm_awb(awb)
    val = ", ".join(dict.fromkeys(m.strip().upper() for m in body.markings if m.strip())) or marking()
    with session() as s:
        for i in s.exec(select(Invoice)).all():
            if norm_awb(i.awb) == k:
                i.client_code = val
                s.add(i)
        s.commit()
    from .backup import mark_dirty
    mark_dirty()
    return transit_view()


@router.delete("/drafts")
def drop_all_drafts(uid: int = Depends(writer)):
    for p in DRAFTS.glob("*.json"):
        p.unlink(missing_ok=True)
    from .backup import mark_dirty
    mark_dirty()
    return {"ok": True}


@router.get("/farms")
def farms(uid: int = Depends(user_id)):
    with session() as s:
        return s.exec(select(Farm).order_by(Farm.country, Farm.name)).all()


# ---------- вес коробки по строкам ----------------------------------------------------------
def reapply_box_rules(farm: str) -> int:
    """Farm rule changed -> recompute fixed box kg on this farm's invoices still in transit.
    Lines a person set by hand (🔒) are left alone. Returns how many lines changed."""
    from types import SimpleNamespace
    from .autolog import locked, note
    n = 0
    with session() as s:
        fkeys = _farm_keys(s, farm)
        invs = [i for i in s.exec(select(Invoice)).all() if _norm_name(i.farm) in fkeys and not i.arrived_at]
        for inv in invs:
            ls = s.exec(select(Line).where(Line.invoice_id == inv.id)).all()
            free = [l for l in ls if not locked(inv.id, f"linekg:{l.name}")]
            fake = SimpleNamespace(farm=inv.farm, lines=[SimpleNamespace(name=l.name, boxes=l.boxes, stems=l.stems,
                                                                         weight_kg=None) for l in free])
            _apply_box_rules(fake)
            for l, fl in zip(free, fake.lines):
                if (l.weight_kg or None) != (fl.weight_kg or None):
                    note(s, inv.id, inv.farm, inv.awb, "line_kg",
                         f"{l.name}: кг {l.weight_kg or 'по стеблям'} → {fl.weight_kg or 'по стеблям'}",
                         "изменили правило веса коробки у фермы")
                    l.weight_kg = fl.weight_kg
                    s.add(l); n += 1
        s.commit()
    if n:
        from .backup import mark_dirty
        mark_dirty()
    return n


class BoxKgIn(BaseModel):
    kg_per_box: float | None = None    # None / 0 = back to «по стеблям»
    remember: bool = False


@router.post("/lines/{line_id}/boxkg")
def set_line_box_kg(line_id: int, body: BoxKgIn, uid: int = Depends(writer)):
    from .autolog import lock
    with session() as s:
        l = s.get(Line, line_id)
        if not l:
            raise HTTPException(404, "Строка не найдена")
        inv = s.get(Invoice, l.invoice_id)
        kg = body.kg_per_box if body.kg_per_box and body.kg_per_box > 0 else None
        l.weight_kg = round(kg * max(1.0, float(l.boxes or 0)), 3) if kg else None
        s.add(l); s.commit()
        name, farm, inv_id = l.name, inv.farm, inv.id
        if body.remember:
            ff = resolve_farm(s, farm)
            if ff:
                rules = json.loads(ff.box_kg_json or "{}")
                if kg:
                    rules[name] = kg
                else:
                    rules.pop(name, None)
                ff.box_kg_json = json.dumps(rules, ensure_ascii=False)
                s.add(ff); s.commit()
    lock(inv_id, f"linekg:{name}")
    if body.remember:
        reapply_box_rules(farm)
    from .backup import mark_dirty
    mark_dirty()
    return transit_view()


@router.post("/farms")
def save_farm(body: FarmIn, farm_id: int | None = None, uid: int = Depends(writer)):
    with session() as s:
        f = s.get(Farm, farm_id) if farm_id else Farm(**body.model_dump())
        old_rules = f.box_kg_json if farm_id else "{}"
        if farm_id:
            for k, v in body.model_dump().items():
                setattr(f, k, v)
        s.add(f); s.commit(); s.refresh(f)
        name, changed = f.name, (old_rules or "{}") != (f.box_kg_json or "{}")
        out = f.model_dump()
    if changed:
        reapply_box_rules(name)
    return out


@router.post("/parse")
async def parse(file: UploadFile = File(...), uid: int = Depends(writer)):
    data = await file.read()
    mime = file.content_type or "application/pdf"
    if mime not in ("application/pdf", "image/jpeg", "image/png", "image/webp"):
        raise HTTPException(400, "Нужен PDF или фото (jpg/png)")
    name = f"{uuid.uuid4().hex[:10]}_{file.filename}"
    (DATA_DIR / "files" / name).write_bytes(data)
    with session() as s:
        fs = [f.model_dump() for f in s.exec(select(Farm)).all()]
        catalog = sorted({l.name for l in s.exec(select(Line)).all()})
    out = merge_lines(await ai.parse_document(data, mime, fs, catalog))
    up = record_upload(uid, "приложение", file.filename or name, mime, local_path=name, kind=out.get("doc_type", ""))
    update_upload(up, summary=f"{out.get('farm') or ''} {out.get('invoice_no') or ''} ${out.get('invoice_total_usd') or ''}".strip())
    out["source_file"] = f"up:{up}"
    out["upload_id"] = up
    fill_mawb(out)
    return out


@router.get("/invoices/{iid}/boxes")
def get_boxes(iid: int, uid: int = Depends(user_id)):
    """Box-by-box packing of one invoice: from a packing list (own=True) or derived from the lines."""
    from .packing import _boxes_from_lines
    with session() as s:
        inv = s.get(Invoice, iid)
        if not inv:
            raise HTTPException(404, "Инвойс не найден")
        lines = s.exec(select(Line).where(Line.invoice_id == iid)).all()
        own = bool(inv.boxes_json)
        boxes = json.loads(inv.boxes_json) if own else _boxes_from_lines(lines)
    return {"own": own, "boxes": boxes, "total": sum(int(b.get("qty") or 1) for b in boxes)}


def _boxlog(iid: int, text: str):
    from .autolog import note
    with session() as s:
        inv = s.get(Invoice, iid)
        note(s, iid, inv.farm, inv.awb, "boxes", text, "вручную в приложении")
        s.commit()


async def _refresh_packing(iid: int, why: str) -> bool:
    with session() as s:
        inv = s.get(Invoice, iid)
        key = norm_awb(inv.awb) if inv and inv.awb else None
    if not key:
        return False
    try:
        from .bot import refresh_shipment
        return bool(await refresh_shipment(key, why))
    except Exception as e:
        print("[lumen] refresh packing:", e, flush=True)
        return False


@router.post("/invoices/{iid}/boxes")
async def upload_boxes(iid: int, file: UploadFile = File(...), uid: int = Depends(writer)):
    """Packing list (PDF / photo / Excel) for an invoice that is already booked -> box-by-box layout."""
    data = await file.read()
    mime = file.content_type or "application/pdf"
    fn = (file.filename or "").lower()
    name = f"{uuid.uuid4().hex[:10]}_{file.filename}"
    (DATA_DIR / "files" / name).write_bytes(data)
    if fn.endswith((".xlsx", ".xlsm", ".xls")) or "spreadsheet" in mime or "excel" in mime:
        from .xltext import excel_to_text
        data, mime = excel_to_text(data, file.filename or "").encode(), "text/plain"
    elif mime not in ("application/pdf", "image/jpeg", "image/png", "image/webp"):
        raise HTTPException(400, "Нужен PDF, фото или Excel")
    with session() as s:
        inv = s.get(Invoice, iid)
        if not inv:
            raise HTTPException(404, "Инвойс не найден")
        farm, no = inv.farm, inv.invoice_no
        lines = [l.name for l in s.exec(select(Line).where(Line.invoice_id == iid)).all()]
    out = await ai.parse_document(data, mime, [], lines, note=(
        f"Это packing list (детализация по коробкам) к уже внесённому инвойсу {farm} № {no or '?'}: заполни "
        "boxes_detail — что лежит в каждой коробке (сорт, стебли). Названия сортов бери как в каталоге."))
    boxes = out.get("boxes_detail") or _boxes_from_raw(out.get("lines") or [])
    if not boxes:
        raise HTTPException(400, "Не нашёл в файле раскладку по коробкам — пришли другой файл (PDF, фото или Excel).")
    up = record_upload(uid, "приложение", file.filename or name, file.content_type or mime, local_path=name, kind="packing_list")
    update_upload(up, summary=f"пакинг-лист {farm} № {no or ''}")
    txt, _key = set_box_detail(iid, boxes)
    _boxlog(iid, f"пакинг-лист загружен вручную ({file.filename or 'файл'})")
    edited = await _refresh_packing(iid, f"{farm} — добавлен пакинг-лист")
    return {**get_boxes(iid, uid), "text": txt + (" Пакинг в чатах обновлён." if edited else "")}


@router.delete("/invoices/{iid}/boxes")
async def clear_boxes(iid: int, uid: int = Depends(writer)):
    with session() as s:
        inv = s.get(Invoice, iid)
        if not inv:
            raise HTTPException(404, "Инвойс не найден")
        inv.boxes_json = None
        s.add(inv); s.commit()
        farm = inv.farm
    from .backup import mark_dirty
    mark_dirty()
    _boxlog(iid, "пакинг-лист убран — коробки снова по строкам инвойса")
    await _refresh_packing(iid, f"{farm} — коробки по строкам инвойса")
    return get_boxes(iid, uid)


@router.post("/topups/{tid}/audit")
async def audit(tid: int, uid: int = Depends(writer)):
    with session() as s:
        snap, hist = snapshot(s, tid), history(s)
    return await ai.audit_topup(snap, hist)


def _audience(uid: int, wanted: str | None) -> str:
    """viewer (1С) always gets the operator version; others choose."""
    from .roles import can_write
    if not can_write(role_of_(uid)):
        return "operator"
    return "operator" if wanted == "operator" else "owner"


@router.post("/topups/{tid}/export")
async def export(tid: int, audience: str | None = None, uid: int = Depends(user_id)):
    """Only this top-up: the file contains just its sheet."""
    with session() as s:
        t = s.get(TopUp, tid)
        if not t:
            raise HTTPException(404)
    names = await export_topups([tid], uid, "", audience=_audience(uid, audience), only=True, nag=True)
    return {"ok": True, "sheet": names[0] if names else None}


def invoice_costs(inv_id: int) -> dict:
    """{line_id: {name, stems, flower, logi, total}} — current cost of every line of one invoice."""
    with session() as s:
        tops, invs, lines, logs = _all(s)
        res = compute(0, tops, invs, lines, logs, _awb_kg(s))
    out = {}
    for l in lines:
        if l.invoice_id == inv_id:
            c = res.lines[l.id]
            out[l.id] = {"name": l.name, "stems": l.stems, "flower": c.price_rub,
                         "logi": c.air_rub_stem + c.msk_rub_stem + c.lm_rub_stem, "total": c.total_rub_stem}
    return out


def awb_spread(awb: str) -> list[dict]:
    """Farms on this MAWB (any top-up) and their logistics per stem after the latest freight."""
    k = norm_awb(awb)
    with session() as s:
        tops, invs, lines, logs = _all(s)
        kg = _awb_kg(s)
        tmap = {t.id: t for t in tops}
        out = []
        for tid in sorted({i.topup_id for i in invs if norm_awb(i.awb) == k}):
            res = compute(tid, tops, invs, lines, logs, kg)
            for i in invs:
                if i.topup_id == tid and norm_awb(i.awb) == k:
                    ls = [l for l in lines if l.invoice_id == i.id]
                    st = sum(l.stems for l in ls) or 1
                    out.append({"farm": i.farm, "topup_id": tid, "topup": (tmap[tid].date if tid in tmap else ("брокер" if getattr(i, "via_broker", False) else "в пути, не оплачен")), "stems": st,
                                "air": sum(res.lines[l.id].air_rub_stem * l.stems for l in ls) / st,
                                "msk": sum(res.lines[l.id].msk_rub_stem * l.stems for l in ls) / st})
        return out


def _ledger_sheet(path):
    """Owner file: a sheet with advances / debts per farm (never in the operator version)."""
    from openpyxl import load_workbook
    from openpyxl.styles import Font, PatternFill
    try:
        wb = load_workbook(path)
    except Exception:
        return
    name = "Расчёты с фермами"
    if name in wb.sheetnames:
        del wb[name]
    ws = wb.create_sheet(name)
    hdr = ["Ферма", "Аванс у фермы, $", "Долг ферме, $", "Баланс, $", "Аванс: курс ₽/$ и откуда"]
    for c, h in enumerate(hdr, 1):
        x = ws.cell(1, c, h); x.font = Font(name="Arial", bold=True); x.fill = PatternFill("solid", fgColor="D9E1F2")
    for r, f in enumerate(ledger_view()["farms"], 2):
        ws.cell(r, 1, f["farm"]); ws.cell(r, 2, f["advance_usd"] or None); ws.cell(r, 3, f["debt_usd"] or None)
        ws.cell(r, 4, f["balance_usd"]).font = Font(name="Arial", bold=True, color="C00000" if f["balance_usd"] < 0 else "008000")
        ws.cell(r, 5, "; ".join(f"${a['usd']:g} по {a['rate']:.2f} от {a['from']}" for a in f["advances"]))
    for col, w in zip("ABCDE", (24, 16, 16, 14, 50)):
        ws.column_dimensions[col].width = w
    wb.save(path)


_EXPORT_LOCK = __import__("threading").Lock()


async def export_topups(ids: list[int], uid: int, caption: str, audience: str = "owner", only: bool = False,
                        nag: bool = False):
    """Rebuild sheets and send ONE file.
    owner: sheets are rebuilt inside the master учет.xlsx (formulas live); if only=True the file sent
           contains just these sheets (+ «Пополнения», which their formulas use).
    operator: a separate file with plain numbers — no «Пополнения», no ТК share columns."""
    from aiogram.types import FSInputFile
    from openpyxl import load_workbook
    tmp = DATA_DIR / f"export_multi_{uuid.uuid4().hex[:6]}.xlsx"     # own file: a parallel export can't overwrite it

    def _build():                              # heavy openpyxl work: in a thread, one export at a time
        names = []
        with _EXPORT_LOCK:
            with session() as s:
                tops, invs, lines, logs = _all(s)
                kg, bd = _awb_kg(s), _awb_breakdown(s)
                tmap = {t.id: t for t in tops}
                # master always gets the fresh formulas version
                if MASTER_XLSX.exists():
                    shutil.copy(MASTER_XLSX, tmp)
                else:
                    tmp.unlink(missing_ok=True)
                for tid in ids:
                    t = s.get(TopUp, tid)
                    if not t:
                        continue
                    name, _ = excel.build(tmp, t, tops, invs, lines, logs, awb_kg=kg, awb_breakdown=bd)
                    names.append(name)
                    s.add(t)
                s.commit()
                _ledger_sheet(tmp)
                shutil.copy(tmp, MASTER_XLSX)
                out = tmp
                if audience == "operator":
                    out = DATA_DIR / f"export_operator_{uuid.uuid4().hex[:6]}.xlsx"
                    out.unlink(missing_ok=True)
                    for tid in ids:
                        if tid in tmap:
                            t = s.get(TopUp, tid)
                            sheet = t.sheet_name
                            excel.build(out, t, tops, invs, lines, logs, awb_kg=kg, awb_breakdown=bd, operator=True)
                            t.sheet_name = sheet               # don't let the operator copy rename the master sheet
                            s.add(t)
                    s.commit()
                elif only:
                    out = DATA_DIR / f"export_only_{uuid.uuid4().hex[:6]}.xlsx"
                    wb = load_workbook(tmp)
                    keep = set(names) | {"Пополнения", "Расчёты с фермами"}
                    for n in list(wb.sheetnames):
                        if n not in keep:
                            del wb[n]
                    wb.save(out)
        return names, out

    names, out = await asyncio.to_thread(_build)
    if BOT and names:
        fname = f"учет_{names[0].replace('Пополнение ', '')}.xlsx" if len(names) == 1 else "учет.xlsx"
        if audience == "operator":
            fname = fname.replace("учет", "учет_оператор")
        cap = caption or (f"Лист «{names[0]}»" if len(names) == 1 else f"Пополнений: {len(names)}")
        if audience == "operator":
            cap += "\n👤 Версия для оператора: без пополнений и долей ТК"
        await BOT.send_document(uid, FSInputFile(out, filename=fname),
                                caption=cap + ("" if len(names) == 1 else "\nЛисты: " + ", ".join(f"«{n}»" for n in names)))
        try:
            if nag:                               # only when a person asked for the file, not on automatic rebuilds
                await _lastmile_nag(uid, ids)
        except Exception as e:
            print("[lumen] lastmile nag:", e, flush=True)
    for f in {out, tmp}:
        try:
            f.unlink()
        except Exception:
            pass
    return names


@router.post("/export_all")
async def export_all(audience: str | None = None, uid: int = Depends(user_id)):
    """Every top-up rebuilt into one file and sent to the chat."""
    with session() as s:
        ids = [t.id for t in s.exec(select(TopUp).order_by(TopUp.id)).all()]
    names = await export_topups(ids, uid, "📊 Учёт: все пополнения", audience=_audience(uid, audience), nag=True)
    if BOT and names:
        from .backup import backup_now
        try:
            await backup_now(BOT, "выгрузка всех пополнений")
        except Exception as e:
            print(f"[lumen] backup after export failed: {e}", flush=True)
    return {"ok": True, "sheets": names}


# ---------- груз в пути ------------------------------------------------------------------
FT_TARIFF = {"Эквадор": 7.51, "Колумбия": 7.11}   # $/kg, consolidation door-to-Moscow


def _country_of(s, inv) -> str:
    if inv.country:
        return inv.country
    keys = _farm_keys(s, inv.farm)
    for f in s.exec(select(Farm)).all():
        if _norm_name(f.name) in keys:
            return f.country
    return ""


def _prev_leg(invs, lines, res, inv, line, leg):
    """Kenya without a bill yet: logistics per stem of the previous shipment of the SAME farm and SAME item."""
    key = "air_rub_stem" if leg == "air" else "msk_rub_stem"
    name = _norm_name(line.name)
    for p in sorted((i for i in invs if i.farm.lower() == inv.farm.lower() and i.id < inv.id), key=lambda x: -x.id):
        for l in lines:
            if l.invoice_id == p.id and _norm_name(l.name) == name and getattr(res.lines[l.id], key):
                return getattr(res.lines[l.id], key), p
    return None, None


def _last_kenya_rpk(res, leg: str, skip_awb: str, kenya_awbs: set):
    """₽ per kg of the most recent Kenyan MAWB that already has a real bill for this leg."""
    best = None
    for (awb, lg), g in res.legs.items():
        if lg != leg or awb == skip_awb or awb not in kenya_awbs or not g.get("rub_per_kg"):
            continue
        rec = max(g.get("ids") or [0])
        if best is None or rec > best[2]:
            best = (g["rub_per_kg"], awb, rec)
    if not best:
        return None, None
    a = best[1]
    return best[0], (f"{a[:3]}-{a[3:]}" if len(a) == 11 else a)


def _dt(s: str):
    from datetime import datetime
    for fmt in ("%d.%m.%Y %H:%M", "%d.%m.%Y", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime((s or "").strip()[:16].strip(), fmt)
        except ValueError:
            continue
    return None


def stays_in_transit(i) -> bool:
    """«В пути» shows a shipment until it has ARRIVED and is PAID, and 7 more days have passed after both.
    An unpaid shipment never leaves the list just because it arrived."""
    from datetime import datetime, timedelta
    if not i.arrived_at:
        return True
    paid = bool(i.topup_id or getattr(i, "via_broker", False))
    if not paid:
        return True
    arr = _dt(re.sub(r"\s*\(.*\)$", "", i.arrived_at or ""))
    pay = _dt(i.paid_date or "")
    last = max(x for x in (arr, pay) if x) if (arr or pay) else None
    if last is None:                   # «до учёта в пути» and no payment date — closed long ago
        return False
    # paid date has no time: count from the END of that day, so «paid today» always keeps the full week
    if pay and last == pay:
        last = pay + timedelta(days=1)
    return datetime.now() - last < timedelta(days=7)


def transit_ids(invs) -> set:
    """A MAWB stays in «В пути» as a WHOLE: while any of its invoices is unpaid, or until 7 days after the last
    one was paid/arrived. So paid farms don't disappear before the MAWB is closed and its cost handed out."""
    by = defaultdict(list)
    keep = set()
    for i in invs:
        k = norm_awb(i.awb) if (i.awb or "").strip() else None
        if k:
            by[k].append(i)
        elif stays_in_transit(i):
            keep.add(i.id)
    for k, group in by.items():
        if any(stays_in_transit(i) for i in group):
            keep |= {i.id for i in group}
    return keep


def _lm_label_of(i: dict) -> str:
    from .lastmile import label
    return label(norm_awb(i["awb"])) if i.get("awb") else "неполная — нет MAWB"


def _lm_status(k: str) -> str:
    from .lastmile import status
    return status(k) if k else "not_picked"


def _lm_src(k: str) -> str:
    from .lastmile import trip_of, WAREHOUSE
    t = trip_of(k) if k else None
    if not t:
        return f"доставка до {WAREHOUSE} не внесена"
    n = len(t["keys"])
    return (f"{t['rub']:,.0f} ₽ за машину".replace(",", " ") + (f" на {n} MAWB" if n > 1 else "")
            + f" ÷ все стебли · {t['ts'][:10]}") if t.get("rub") else "забрали сами — 0 ₽"


def transit_view(s=None, q: str | None = None) -> dict:
    """Everything not arrived yet: paid (in a top-up) and unpaid, with ≈ cost per stem.
    Missing freight is estimated per leg:
      Kenya  — copy of the previous shipment of this farm & this item (Expolanka and/or Floratrack)
      Ecuador/Colombia — Floratrack tariff 7.51 / 7.11 $/kg × farm kg × (ЦБ today + 3) / 0.96"""
    from .cbr import floratrack_rate
    own = s is None
    s = s or session()
    try:
        tops, invs, lines, logs = _all(s)
        kg = _awb_kg(s)
        res = compute(0, tops, invs, lines, logs, kg)
        tdate = {t.id: t.date for t in tops}
        by_inv = defaultdict(list)
        for l in lines:
            by_inv[l.invoice_id].append(l)
        keep = transit_ids(invs)
        if q and q.strip():                  # search: ANY invoice by MAWB digits or farm name, closed ones too
            qd, ql = re.sub(r"\D", "", q), q.strip().lower()
            moving = [i for i in invs if (len(qd) >= 3 and qd in norm_awb(i.awb or ""))
                      or (not qd and ql in (i.farm or "").lower())]
            moving = sorted(moving, key=lambda i: -i.id)[:80]
        else:
            moving = [i for i in invs if i.id in keep]
        ft_rate = None
        out = []
        for i in sorted(moving, key=lambda x: (norm_awb(x.awb), x.id)):
            ls = by_inv[i.id]
            st = sum(l.stems for l in ls) or 1
            country = _country_of(s, i)
            has_air = any(res.lines[l.id].air_rub_stem for l in ls)
            has_msk = any(res.lines[l.id].msk_rub_stem for l in ls)
            notes, approx_legs = [], False
            est = {l.id: [res.lines[l.id].air_rub_stem, res.lines[l.id].msk_rub_stem, res.lines[l.id].lm_rub_stem] for l in ls}
            k = norm_awb(i.awb)
            src = {"air": ("счёт ТК" + (" (≈ по последнему курсу)" if (k, "air") in res.estimated_legs else "")) if has_air else "нет данных",
                   "msk": ("счёт ТК" + (" (предварительный курс)" if (k, "msk") in res.estimated_legs else "")) if has_msk else "нет данных"}
            if country == "Кения":
                for leg, has, label in (("air", has_air, "Expolanka"), ("msk", has_msk, "Floratrack")):
                    if has:
                        continue
                    # 1) this farm's kg on the MAWB is known (breakdown) -> ₽/kg of the latest Kenyan bill × kg,
                    #    spread over ALL lines — every stem carries logistics, not only items seen before
                    kenya_awbs = {norm_awb(x.awb) for x in invs if x.awb and (x.country == "Кения")}
                    rpk, from_awb = _last_kenya_rpk(res, leg, norm_awb(i.awb), kenya_awbs)
                    if i.weight_kg and rpk:
                        # same split as the final calc: boxes with a known weight (Zeeflora spray = 25 kg box)
                        # take their kg, the rest of the farm's kg is shared by the other lines per stem
                        fixed = sum(l.weight_kg or 0 for l in ls)
                        rest_st = sum(l.stems for l in ls if not l.weight_kg) or 1
                        rest_kg = max(i.weight_kg - fixed, 0) if fixed < i.weight_kg else None
                        for l in ls:
                            if rest_kg is None:
                                kg_l = i.weight_kg * l.stems / st
                            else:
                                kg_l = l.weight_kg if l.weight_kg else rest_kg * l.stems / rest_st
                            est[l.id][0 if leg == "air" else 1] = rpk * kg_l / (l.stems or 1)
                        src[leg] = f"≈ {rpk:.0f} ₽/кг (последний счёт, MAWB {from_awb}) × {i.weight_kg:g} кг фермы"
                        notes.append(f"{label}: {src[leg]}")
                        approx_legs = True
                        continue
                    got = 0
                    for l in ls:
                        v, p = _prev_leg(invs, lines, res, i, l, leg)
                        if v:
                            est[l.id][0 if leg == "air" else 1] = v
                            got += 1
                    notes.append(f"{label}: копия прошлой поставки ({got}/{len(ls)} поз.)" if got
                                 else f"{label}: нет прошлой поставки этих позиций")
                    src[leg] = (f"копия прошлой поставки ({got}/{len(ls)} поз.)" if got
                                else "нет прошлой поставки этих позиций")
                    approx_legs = True
            elif country in FT_TARIFF and not has_msk:
                if ft_rate is None:
                    ft_rate = floratrack_rate()
                w = i.weight_kg
                if w and ft_rate[0]:
                    per = FT_TARIFF[country] * w * ft_rate[0] / st
                    for l in ls:
                        est[l.id][1] = per
                    notes.append(f"Floratrack: тариф {FT_TARIFF[country]} $/кг × {w:g} кг × {ft_rate[0]:.2f}")
                    src["msk"] = f"тариф {FT_TARIFF[country]} $/кг × {w:g} кг × {ft_rate[0]:.2f}"
                else:
                    src["msk"] = "нет кг фермы — пришли разбивку" if not w else "нет курса ЦБ"
                    notes.append("Floratrack: нет кг фермы — пришли разбивку или впиши кг" if not w else "Floratrack: нет курса ЦБ")
                approx_legs = True
            legs_est = any((norm_awb(i.awb), leg) in res.estimated_legs for leg in ("air", "msk"))
            if (has_air or has_msk) and not notes:
                notes.append("по счетам" + (" (часть приблизительно)" if legs_est else ""))
            fixed_kg = sum(l.weight_kg or 0 for l in ls)
            rest_st = sum(l.stems for l in ls if not l.weight_kg) or 1
            rest_kg = (i.weight_kg - fixed_kg) if i.weight_kg and i.weight_kg > fixed_kg else None
            kg_eff = {l.id: (round(l.weight_kg, 2) if l.weight_kg else
                             (round(rest_kg * l.stems / rest_st, 2) if rest_kg is not None else None)) for l in ls}
            rows = []
            flower_rub = logi_rub = air_rub = msk_rub = lm_rub = 0.0
            for l in ls:
                c = res.lines[l.id]
                lg = sum(est[l.id])
                air_rub += est[l.id][0] * l.stems
                msk_rub += est[l.id][1] * l.stems
                lm_rub += est[l.id][2] * l.stems
                rows.append({**l.model_dump(), "kg_eff": kg_eff.get(l.id), "kg_fixed": bool(l.weight_kg),
                             "kg_box": (round(l.weight_kg / max(1.0, float(l.boxes or 0)), 2) if l.weight_kg else None),
                             "price_rub": round(c.price_rub, 2), "logi_rub": round(lg, 2),
                             "air_rub": round(est[l.id][0], 2), "msk_rub": round(est[l.id][1], 2), "lm_rub": round(est[l.id][2], 2),
                             "total_rub": round(c.price_rub + lg, 2)})
                flower_rub += c.price_rub * l.stems
                logi_rub += lg * l.stems
            paid_now = bool(i.topup_id or getattr(i, "via_broker", False))
            approx = (not paid_now) or legs_est or approx_legs
            why = []
            if not paid_now:
                why.append("цветы не оплачены")
            if (k, "msk") in res.estimated_legs:
                why.append("курс ТК МСК предварительный")
            if (k, "air") in res.estimated_legs:
                why.append("ТК Кения ≈ по последнему курсу")
            if approx_legs:
                why.append("счёта ТК ещё нет — оценка")
            approx_why = ", ".join(why)
            out.append({**i.model_dump(), "lines": rows, "stems": st, "country": country,
                        "paid_state": "paid" if (i.topup_id or getattr(i, "via_broker", False)) else "unpaid",
                        "topup": tdate.get(i.topup_id) or ("брокер" if getattr(i, "via_broker", False) else None),
                        "rub_goods": round(res.invoice_rub.get(i.id) or flower_rub), "rub_logi": round(logi_rub),
                        "avg_rub": round((flower_rub + logi_rub) / st, 2), "approx": approx, "approx_why": approx_why,
                        "kg_fixed": round(fixed_kg, 2), "kg_rest": (round(rest_kg, 2) if rest_kg is not None else None),
                        "approx_big": (not paid_now) or approx_legs,
                        "logi_source": ("; ".join(notes) or "нет данных").replace("Expolanka", "ТК Кения").replace("Floratrack", "ТК МСК"),
                        "legs": {"air": {"name": "ТК Кения", "rub": round(air_rub), "per": round(air_rub / st, 4), "src": src["air"]},
                                 "msk": {"name": "ТК МСК", "rub": round(msk_rub), "per": round(msk_rub / st, 4), "src": src["msk"]},
                                 "lm": {"name": "До склада", "rub": round(lm_rub), "per": round(lm_rub / st, 4),
                                        "src": _lm_src(k)}},
                        "lm_status": _lm_status(k),
                        "rub_paid": res.invoice_rub.get(i.id)})
        unpaid_logs = [{**lg.model_dump(), "rub_est": round((lg.usd or 0) * res.est_rate)}
                       for lg in logs if not lg.paid]
        return {"invoices": out, "unpaid_logistics": unpaid_logs, "est_rate": res.est_rate,
                "est_topup": max(tops, key=lambda t: t.id).date if tops else None}
    finally:
        if own:
            s.close()


@router.get("/packing/awbs")
def api_packing_awbs(uid: int = Depends(writer)):
    from .packing import awbs_in_transit
    return awbs_in_transit()


@router.get("/packing/targets")
def api_packing_targets(uid: int = Depends(writer)):
    from .packing import targets
    return [{"key": f"{t['chat_id']}:{t.get('thread_id') or ''}", "title": t.get("title") or str(t["chat_id"]),
             "topic": bool(t.get("thread_id"))} for t in targets()]


class PushIn(BaseModel):
    targets: list[str] = []


@router.post("/packing/push")
async def api_push_packing(awb: str | None = None, body: PushIn | None = None, uid: int = Depends(writer)):
    from .bot import push_packing_all, push_text
    r = await push_packing_all(awb or None, (body.targets if body and body.targets else None))
    return {"ok": not r.get("error"), "text": push_text(r)}


@router.post("/transit/export")
async def export_transit(uid: int = Depends(user_id)):
    """Excel of all goods in transit: sheets «Не оплачены» / «Оплачены», a row per item, status & cost."""
    from aiogram.types import BufferedInputFile
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Border, Side
    from .roles import can_write
    full = can_write(role_of_(uid))                  # 1С operator: no paid sums
    v = transit_view()
    F_, thin = "Arial", Side(style="thin", color="BFBFBF")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    head = ["MAWB", "Ферма", "Маркировка", "Номенклатура", "Стебли", "Цена $", "Цветок ₽/ст", "ТК Кения ₽/ст",
            "ТК МСК ₽/ст", "Итого до ТК МСК ₽/ст", "До Бауманской ₽/ст", "Итого до Бауманской ₽/ст", "Сумма ₽", "Статус оплаты", "Пополнение", "Оплачено $", "Машина",
            "Прибытие", "Точность", "Себестоимость"]
    if not full:
        head = [h for h in head if h not in ("Пополнение", "Оплачено $")]
    wb = Workbook()
    wb.remove(wb.active)
    for title, want in (("Не оплачены", "unpaid"), ("Оплачены", "paid")):
        ws = wb.create_sheet(title)
        for c, h in enumerate(head, 1):
            x = ws.cell(1, c, h); x.font = Font(name=F_, bold=True); x.border = box
            x.fill = PatternFill("solid", fgColor="FCE4D6" if want == "unpaid" else "E2EFDA")
        r = 2
        tot_st = tot_rub = 0
        for i in [x for x in v["invoices"] if x["paid_state"] == want]:
            eta = (i.get("eta") or "").replace("T", " ")
            for l in i["lines"]:
                row = {"MAWB": i.get("awb") or "—", "Ферма": i["farm"], "Маркировка": i.get("client_code") or "",
                       "Номенклатура": l["name"], "Стебли": l["stems"], "Цена $": l["price_usd"],
                       "Цветок ₽/ст": round(l["price_rub"], 4), "ТК Кения ₽/ст": round(l.get("air_rub") or 0, 4),
                       "ТК МСК ₽/ст": round(l.get("msk_rub") or 0, 4),
                       "Итого до ТК МСК ₽/ст": round(l["total_rub"] - (l.get("lm_rub") or 0), 4),
                       "До Бауманской ₽/ст": round(l.get("lm_rub") or 0, 4),
                       "Итого до Бауманской ₽/ст": round(l["total_rub"], 4),
                       "Себестоимость": _lm_label_of(i),
                       "Сумма ₽": round(l["total_rub"] * l["stems"]),
                       "Статус оплаты": "оплачен" if want == "paid" else "НЕ оплачен",
                       "Пополнение": i.get("topup") or "", "Оплачено $": i.get("usd_paid") if want == "paid" else i.get("est_usd"),
                       "Машина": i.get("truck") or "", "Прибытие": eta,
                       "Точность": (("≈ ±10%" if i.get("approx_big") else "≈ ±1–3%")
                                    + (f" ({i['approx_why']})" if i.get("approx_why") else "")) if i.get("approx") else "точно"}
                for c, h in enumerate(head, 1):
                    x = ws.cell(r, c, row[h]); x.font = Font(name=F_); x.border = box
                    if h.endswith("₽/ст"):
                        x.number_format = "#,##0.0000"
                    elif h == "Сумма ₽":
                        x.number_format = "#,##0"
                tot_st += l["stems"]; tot_rub += row["Сумма ₽"]
                r += 1
        ws.cell(r, 1, "ИТОГО").font = Font(name=F_, bold=True)
        ws.cell(r, head.index("Стебли") + 1, tot_st).font = Font(name=F_, bold=True)
        ws.cell(r, head.index("Сумма ₽") + 1, tot_rub).font = Font(name=F_, bold=True)
        ws.cell(r, head.index("Сумма ₽") + 1).number_format = "#,##0"
        for c, w in enumerate([15, 18, 14, 34, 9, 8, 12, 13, 12, 12, 12, 14, 12, 11, 16, 16, 10][:len(head)], 1):
            ws.column_dimensions[chr(64 + c)].width = w
        ws.freeze_panes = "A2"
    buf = io.BytesIO(); wb.save(buf)
    n_un = sum(1 for x in v["invoices"] if x["paid_state"] != "paid")
    if BOT:
        await BOT.send_document(uid, BufferedInputFile(buf.getvalue(), "Грузы_в_пути.xlsx"),
                                caption=f"🚚 Грузы в пути: не оплачено {n_un}, оплачено {len(v['invoices']) - n_un} инв.")
    return {"ok": True}


# ---------- Товарные остатки: груз в пути / на складе ТК / не оплачено — только товар, без ТК ----------
def _picked() -> dict:
    return _settings().get("picked") or {}


def mark_picked(awb: str, picked: bool = True) -> list[str]:
    """«Забрал со склада ТК» for a whole MAWB -> its goods leave the stock. Returns farms."""
    k = norm_awb(awb)
    with _store.edit() as d:
        pk = d.setdefault("picked", {})
        if picked:
            pk[k] = datetime_now_str()
        else:
            pk.pop(k, None)
    from .backup import mark_dirty
    mark_dirty()
    with session() as s:
        return sorted({i.farm for i in s.exec(select(Invoice)).all() if norm_awb(i.awb) == k})


def datetime_now_str() -> str:
    from datetime import datetime
    return datetime.now().strftime("%d.%m.%Y %H:%M")


def awaiting_pickup() -> list[dict]:
    """MAWBs that ARRIVED (within 30 days) and nobody confirmed «забрал со склада ТК» yet."""
    from datetime import datetime, timedelta
    pk = _picked()
    by = defaultdict(list)
    with session() as s:
        for i in s.exec(select(Invoice)).all():
            if (i.awb or "").strip():
                by[norm_awb(i.awb)].append(i)
    out = []
    for k, invs in by.items():
        if k in pk or not all(i.arrived_at for i in invs):
            continue
        arr = [_dt(re.sub(r"\s*\(.*\)$", "", i.arrived_at or "")) for i in invs]
        if not all(arr) or datetime.now() - max(arr) > timedelta(days=30):
            continue
        out.append({"key": k, "awb": invs[0].awb, "arrived": max(arr).strftime("%d.%m %H:%M"),
                    "farms": sorted({i.farm for i in invs}), "since_h": (datetime.now() - max(arr)).total_seconds() / 3600})
    return out


def stock_view() -> dict:
    """Goods only (₽ of the flowers, NO freight):
       in_transit — not arrived yet; warehouse — arrived, «забрал» not confirmed; unpaid — invoices not paid (money we owe).
       A MAWB marked «забрал» leaves in_transit/warehouse; unpaid invoices stay in «не оплачено» until paid."""
    with session() as s:
        tops, invs, lines, logs = _all(s)
        res = compute(0, tops, invs, lines, logs, _awb_kg(s))
        by_inv = defaultdict(list)
        for l in lines:
            by_inv[l.invoice_id].append(l)
        wait = {x["key"] for x in awaiting_pickup()}
        rows = {"in_transit": [], "warehouse": [], "unpaid": []}
        for i in invs:
            ls = by_inv[i.id]
            if not ls:
                continue
            paid = bool(i.topup_id or getattr(i, "via_broker", False))
            goods = sum(res.lines[l.id].price_rub * l.stems for l in ls if l.id in res.lines)
            r = {"id": i.id, "farm": i.farm, "awb": i.awb or "", "stems": sum(l.stems for l in ls),
                 "rub_goods": round(goods), "paid": paid, "approx": not paid,
                 "usd": i.usd_paid if paid else (i.est_usd or i.invoice_total_usd or 0)}
            k = norm_awb(i.awb) if (i.awb or "").strip() else None
            if not i.arrived_at:
                rows["in_transit"].append(r)
            elif k and k in wait:
                rows["warehouse"].append(r)
            if not paid:
                rows["unpaid"].append(r)
        return {**rows, "est_rate": res.est_rate,
                "est_topup": max(tops, key=lambda t: t.id).date if tops else None}


@router.get("/stock")
def get_stock(uid: int = Depends(user_id)):
    return stock_view()


@router.post("/stock/picked/{awb}")
def post_picked(awb: str, back: bool = False, uid: int = Depends(writer)):
    mark_picked(awb, not back)
    return stock_view()


def seed_picked():
    """Once: everything that arrived more than 2 days ago counts as picked up (no flood of old MAWBs)."""
    from datetime import datetime, timedelta
    st = _settings()
    if st.get("picked_seeded"):
        return
    pk = dict(st.get("picked") or {})
    by = defaultdict(list)
    with session() as s:
        for i in s.exec(select(Invoice)).all():
            if (i.awb or "").strip():
                by[norm_awb(i.awb)].append(i)
    for k, invs in by.items():
        if not all(i.arrived_at for i in invs):
            continue
        arr = [_dt(re.sub(r"\s*\(.*\)$", "", i.arrived_at or "")) for i in invs]
        if not all(arr) or datetime.now() - max(arr) > timedelta(days=2):
            pk[k] = "до учёта"
    _store.update({"picked": pk, "picked_seeded": True})


@router.get("/lastmile")
def get_lastmile(uid: int = Depends(user_id)):
    from .lastmile import pending, trips, WAREHOUSE
    return {**pending(), "trips": trips()[-30:][::-1], "warehouse": WAREHOUSE}


class LastMileIn(BaseModel):
    keys: list[str]
    rub: float


@router.post("/lastmile")
def post_lastmile(body: LastMileIn, uid: int = Depends(writer)):
    """One truck from the ТК warehouse: ₽ for one or several MAWBs -> equal per stem; those MAWBs count as picked up."""
    from .lastmile import save_trip
    if not body.keys:
        raise HTTPException(400, "Выбери хотя бы один MAWB")
    if body.rub is None or body.rub < 0:
        raise HTTPException(400, "Сумма в ₽ — 0 или больше")
    if body.rub > 100_000:
        raise HTTPException(400, "Больше 100 000 ₽ за одну машину — похоже на опечатку (номер MAWB?). Проверь сумму.")
    for k in body.keys:
        if norm_awb(k) not in _picked():
            mark_picked(k)
    t = save_trip(body.keys, body.rub, uid)
    return {**t, "text": lastmile_text(t)}


@router.delete("/lastmile/{tid}")
def del_lastmile(tid: int, uid: int = Depends(writer)):
    from .lastmile import delete_trip
    if not delete_trip(tid):
        raise HTTPException(404, "Нет такой записи")
    return {"ok": True}


async def _lastmile_nag(uid: int, topup_ids: list):
    from .lastmile import OFF
    if OFF:
        return
    """After an export: MAWBs in those top-ups that were picked up but have no last-mile ₽ -> ask right away."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    from .lastmile import status, WAREHOUSE
    with session() as s:
        keys = {norm_awb(i.awb): i.awb for i in s.exec(select(Invoice)).all()
                if i.topup_id in set(topup_ids) and (i.awb or "").strip()}
    miss = [(k, a) for k, a in keys.items() if status(k) == "missing"]
    if not miss:
        return
    pk = _picked()
    txt = (f"🚚 Не хватает одной суммы — сколько стоила машина со склада ТК до «{WAREHOUSE}».\n"
           "Эти MAWB отмечены «Забрал со склада ТК», а расход на доставку не внесён:\n"
           + "\n".join(f"• {a} — забрали {str(pk.get(k) or '')[:10]}" for k, a in miss)
           + "\n\nПока его нет, в Excel у этих грузов «Себестоимость: неполная». "
             "Нажми MAWB и впиши сумму за машину (если одной машиной везли несколько MAWB — отметишь их там же; "
             "забрали сами — 0 ₽). Потом выгрузи файл ещё раз.")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"Внести доставку: {a}", callback_data=f"lm:{k}")]
                                               for k, a in miss[:10]]) if miss else None
    await BOT.send_message(uid, txt, reply_markup=kb)


def lastmile_text(t: dict) -> str:
    """«3 500 ₽ на 2 MAWB · 1 840 ст → 1,90 ₽/ст» + farms."""
    from .lastmile import WAREHOUSE
    with session() as s:
        invs = [i for i in s.exec(select(Invoice)).all() if (i.awb or "").strip() and norm_awb(i.awb) in t["keys"]]
        ids = {i.id for i in invs}
        st = sum(l.stems or 0 for l in s.exec(select(Line)).all() if l.invoice_id in ids)
    per = (t["rub"] / st) if st else 0
    awbs = ", ".join(f"{k[:3]}-{k[3:]}" for k in t["keys"])
    n0 = lambda x: f"{x:,.0f}".replace(",", " ")
    return (f"Доставка до {WAREHOUSE}: {n0(t['rub'])} ₽ · MAWB {awbs} · {n0(st)} ст → {per:.2f} ₽ на стебель".replace(".", ",", 0)
            + f"\nЛегло в себестоимость: {', '.join(sorted({i.farm for i in invs}))}."
            + ("\nПрежняя запись по этим MAWB заменена." if t.get("replaced") else ""))


@router.get("/packing/blockers")
def get_packing_blockers(uid: int = Depends(user_id)):
    from .packing import blockers
    return blockers()


@router.get("/packing/skipped")
def get_packing_skipped(uid: int = Depends(user_id)):
    from .kbreak import skipped
    return skipped()


class SkipIn(BaseModel):
    key: str
    farm: str


def _skiplog(key: str, farm: str, text: str):
    from .autolog import note
    with session() as s:
        note(s, None, farm, key, "skip", text, "вручную")
        s.commit()


@router.post("/packing/skip")
def post_packing_skip(body: SkipIn, uid: int = Depends(writer)):
    from .kbreak import skip_farm, skipped
    skip_farm(body.key, body.farm)
    _skiplog(body.key, body.farm, "«инвойса не будет» — поставка его больше не ждёт")
    return skipped()


@router.post("/packing/unskip")
async def post_packing_unskip(body: SkipIn, uid: int = Depends(writer)):
    from .kbreak import unskip_farm, skipped
    farm = unskip_farm(body.key, body.farm)
    if not farm:
        raise HTTPException(404, "Такой отметки уже нет")
    _skiplog(body.key, farm, "вернули: поставка снова ждёт инвойс этой фермы")
    return skipped()


@router.get("/autolog")
def get_autolog(uid: int = Depends(user_id)):
    from .autolog import entries
    return entries()


@router.post("/autolog/{log_id}/undo")
def post_autolog_undo(log_id: int, uid: int = Depends(writer)):
    from .autolog import undo, entries
    try:
        undo(log_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return entries()


@router.get("/transit")
def get_transit(q: str | None = None, uid: int = Depends(user_id)):
    return transit_view(q=q)


class PayIn(BaseModel):
    topup_id: int
    usd: float | None = None
    rub: float | None = None
    farm_usd: float | None = None      # reached the farm (None = exactly the invoice)


def pay_invoice(inv_id: int, topup_id: int, usd: float, rub: float | None = None, farm_usd: float | None = None) -> dict:
    from datetime import date
    with session() as s:
        inv, t = s.get(Invoice, inv_id), s.get(TopUp, topup_id)
        if not inv or not t:
            raise ValueError("нет такого инвойса или пополнения")
        inv.topup_id, inv.usd_paid, inv.paid = topup_id, usd, True
        inv.farm_usd = farm_usd
        inv.rub_paid_override = rub if rub else round(usd * rate_of(t))
        inv.paid_date = date.today().strftime("%d.%m.%Y")
        s.add(inv); s.commit()
        out = {"farm": inv.farm, "usd": usd, "rub": inv.rub_paid_override, "topup": t.date, "auto": not rub}
    from .backup import mark_dirty
    mark_dirty()
    return out


def pay_logistics(log_id: int, topup_id: int, usd: float | None = None, rub: float | None = None) -> dict:
    from datetime import date
    with session() as s:
        lg, t = s.get(Logistics, log_id), s.get(TopUp, topup_id)
        if not lg or not t:
            raise ValueError("нет такой логистики или пополнения")
        lg.topup_id, lg.paid = topup_id, True
        lg.usd = usd or lg.usd
        lg.rub = rub if rub else None          # None -> $ × rate of the top-up in the calc
        lg.paid_date = date.today().strftime("%d.%m.%Y")
        s.add(lg); s.commit()
        out = {"provider": lg.provider, "usd": lg.usd, "rub": rub or round((lg.usd or 0) * rate_of(t)), "topup": t.date}
    from .backup import mark_dirty
    mark_dirty()
    return out


@router.post("/invoices/{inv_id}/pay")
def api_pay_invoice(inv_id: int, body: PayIn, uid: int = Depends(writer)):
    try:
        pay_invoice(inv_id, body.topup_id, body.usd, body.rub, body.farm_usd)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return transit_view()


@router.post("/logistics/{log_id}/pay")
def api_pay_logistics(log_id: int, body: PayIn, uid: int = Depends(writer)):
    try:
        pay_logistics(log_id, body.topup_id, body.usd, body.rub)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return transit_view()


@router.post("/invoices/{inv_id}/arrived")
def api_arrived(inv_id: int, back: bool = False, uid: int = Depends(writer)):
    """Manual: mark arrived (or back to 'в пути')."""
    from datetime import datetime
    with session() as s:
        inv = s.get(Invoice, inv_id)
        inv.arrived_at = None if back else datetime.now().strftime("%d.%m.%Y %H:%M") + " (вручную)"
        s.add(inv); s.commit()
    from .autolog import lock as _lock
    _lock(inv_id, "arrived_at")
    from .backup import mark_dirty
    mark_dirty()
    return transit_view()


def set_eta(awbs: list[str], eta_iso: str) -> tuple[list, list]:
    """Floratrack chat: these MAWBs arrive at eta -> set eta on their invoices still in transit."""
    matched, unknown = [], []
    with session() as s:
        invs = s.exec(select(Invoice)).all()
        for a in awbs:
            k = norm_awb(a)
            hit = [i for i in invs if norm_awb(i.awb) == k and not i.arrived_at]
            if not hit:
                unknown.append(a)
                continue
            for i in hit:
                i.eta = eta_iso
                s.add(i)
            matched.append((a, [i.farm for i in hit]))
        s.commit()
    from .backup import mark_dirty
    mark_dirty()
    return matched, unknown


def set_client_eta(awbs: list[str], iso: str, done: bool = False):
    """When clients are told «прибыл» (TK time + 6 h). done=True for old history: never notify clients."""
    keys = {norm_awb(a) for a in awbs}
    with session() as s:
        for i in s.exec(select(Invoice)).all():
            if norm_awb(i.awb) in keys and not i.client_done:
                i.client_eta = iso
                i.client_done = done
                s.add(i)
        s.commit()


def client_arrivals_due(now_iso: str) -> list:
    """Invoices whose client ETA has passed and clients weren't told yet -> mark and return them."""
    out = []
    with session() as s:
        for i in s.exec(select(Invoice)).all():
            if i.client_eta and not i.client_done and i.client_eta <= now_iso:
                i.client_done = True
                s.add(i)
                out.append({"awb": i.awb})
        s.commit()
    return out


def assign_awb_by_farms(awb: str, farms: list[str]) -> list[str]:
    """Consolidation list without weights: in-transit invoices of these farms that have no MAWB get this one."""
    from .ai import find_mawb
    awb = find_mawb(awb) or awb
    done = []
    with session() as s:
        allinv = s.exec(select(Invoice)).all()
        on_awb = {i.farm for i in allinv if norm_awb(i.awb) == norm_awb(awb)}      # already has one -> skip
        canon = set()
        for f in farms:
            ff = resolve_farm(s, f)
            canon.add(ff.name if ff else f)
        farms = canon
        for i in sorted(allinv, key=lambda x: x.id):          # OLDEST open purchase flies first (weekly standing orders)
            if (not (i.awb or "").strip() and not i.arrived_at and i.farm in farms
                    and i.farm not in done and i.farm not in on_awb):
                from .autolog import log as _alog
                if _alog(s, i, "awb", awb, "консолидационный лист, в нём есть эта ферма"):
                    done.append(i.farm)
        s.commit()
    if done:
        from .backup import mark_dirty
        mark_dirty()
    return done


def dedupe_guessed_awb() -> list[str]:
    """Two purchases of the same farm on one MAWB, but the consolidation list had ONE line for that farm:
    the one whose MAWB was only GUESSED from the list (no farm invoice / packing) is not on this flight —
    take the MAWB back off it. Typical: broker standing order (Plazoleta, Tessa), a newer weekly purchase
    got the MAWB before the farm invoice of the real one arrived."""
    from .models import AutoLog
    out = []
    with session() as s:
        guessed = {a.inv_id for a in s.exec(select(AutoLog)).all()
                   if a.field == "awb" and ("лист" in (a.reason or "") or "разбивк" in (a.reason or "")) and not a.undone}
        grp = {}
        for i in s.exec(select(Invoice)).all():
            if (i.awb or "").strip() and not i.arrived_at and not i.packing_sent:
                grp.setdefault((i.farm, norm_awb(i.awb)), []).append(i)
        for (farm, k), invs in grp.items():
            if len(invs) < 2:
                continue
            real = [i for i in invs if i.packing_lines_json or i.boxes_json or not i.via_broker]
            if not real:
                continue
            for i in invs:
                if i in real or i.id not in guessed:
                    continue
                from .autolog import log as _alog
                if _alog(s, i, "awb", "", f"на MAWB {i.awb} уже есть {farm} с инвойсом фермы — эта закупка летит другим рейсом"):
                    i.weight_kg = None
                    s.add(i)
                    out.append(f"{farm} (закупка {i.ext_id or i.id})")
        s.commit()
    if out:
        from .backup import mark_dirty
        mark_dirty()
    return out


def fix_planned_awb() -> list[str]:
    """Farms print the PLANNED flight on the invoice (e.g. 176-66011433), the boxes actually fly another MAWB
    (369-11770113). If the invoice's MAWB is unknown to us (no consolidation list, no freight bill, no weights)
    and exactly one unsent consolidation list has this farm with no invoice — that's its real flight."""
    from . import kbreak
    from .models import AwbWeights
    out = []
    st = kbreak._state()
    with session() as s:
        invs = s.exec(select(Invoice)).all()
        known = set(st) | {norm_awb(l.awb) for l in s.exec(select(Logistics)).all() if l.awb} | \
                {norm_awb(w.awb) for w in s.exec(select(AwbWeights)).all()}
        have = {}
        for i in invs:
            have.setdefault(norm_awb(i.awb or ""), set()).add(_norm_name(i.farm))
        for i in invs:
            k = norm_awb(i.awb or "")
            if not k or k in known or i.arrived_at or i.packing_sent or i.via_broker:
                continue
            keys = _farm_keys(s, i.farm)
            cands = [kk for kk, v in st.items() if not v.get("sent")
                     and any(_farm_keys(s, f["farm"]) & keys for f in v.get("farms", []))
                     and not (keys & have.get(kk, set()))]
            if len(cands) != 1:
                continue
            new = st[cands[0]].get("awb") or cands[0]
            from .autolog import log as _alog
            if _alog(s, i, "awb", new, f"в инвойсе плановый рейс {i.awb}, а коробки фермы — в листе {new}"):
                s.add(i)
                have.setdefault(cands[0], set()).add(_norm_name(i.farm))
                out.append(f"{i.farm} № {i.invoice_no}: MAWB {k[:3]}-{k[3:]} → {new} (по консолидационному листу)")
        s.commit()
    if out:
        from .backup import mark_dirty
        mark_dirty()
    return out


def set_truck(awb: str, truck: str) -> list[str]:
    """MAWB loaded into a truck -> remember it on the invoices still in transit. Returns farms."""
    k, farms = norm_awb(awb), []
    with session() as s:
        for i in s.exec(select(Invoice)).all():
            if norm_awb(i.awb) == k and not i.arrived_at:
                i.truck = truck
                s.add(i)
                farms.append(i.farm)
        s.commit()
    return farms


def arrive_due(now_iso: str) -> list[dict]:
    """Scheduler: invoices whose eta has passed become arrived."""
    done = []
    with session() as s:
        for i in s.exec(select(Invoice)).all():
            if not i.arrived_at and i.eta and i.eta <= now_iso:
                from .autolog import log as _alog
                if not _alog(s, i, "arrived_at", i.eta.replace("T", " ")[:16] + " (Floratrack)",
                             "время прибытия из чата Floratrack"):
                    continue
                done.append({"farm": i.farm, "awb": i.awb, "paid": bool(i.topup_id)})
        s.commit()
    if done:
        from .backup import mark_dirty
        mark_dirty()
    return done


def unpaid_items() -> dict:
    """For the Tuesday/Wednesday payment reminder."""
    v = transit_view()
    invs = [x for x in v["invoices"] if x["paid_state"] == "unpaid"]
    return {"invoices": invs, "logistics": v["unpaid_logistics"], "rate": v["est_rate"], "topup": v["est_topup"]}


# ---------- drafts: invoices sent straight into the bot chat, waiting for the operator ----
DRAFTS = DATA_DIR / "drafts"
DRAFTS.mkdir(exist_ok=True)


def fill_mawb(out: dict, topup_id: int | None = None):
    """Parsed farm invoice without MAWB -> take it from the forwarder breakdown that lists this farm.
    HAWB in the invoice that is in a consolidation list -> that list's MAWB wins (farms print other MAWBs)."""
    if out.get("doc_type") != "farm_invoice":
        return
    hb = (out.get("hawb") or "").strip().upper()
    if hb:
        from . import kbreak
        for k, st in kbreak._state().items():
            row = next((f for f in st.get("farms", []) if (f.get("hawb") or "").upper() == hb), None)
            if row:
                if out.get("farm") and _norm_name(row["farm"]) != _norm_name(out["farm"]):
                    try:                   # list said «C.I. CONDOR ANDINO», invoice is our Кондор -> remember
                        with session() as s:
                            ff = resolve_farm(s, out["farm"])
                            if ff and row["farm"].upper() not in (ff.aliases or "").upper():
                                ff.aliases = ",".join(x for x in [ff.aliases, row["farm"].upper()] if x)
                                s.add(ff); s.commit()
                        row["farm"] = out["farm"]
                        kbreak._put(k, st)
                    except Exception as e:
                        print(f"[lumen] hawb alias: {e}", flush=True)
                if norm_awb(out.get("awb") or "") != k:
                    out["mawb_note"] = f"MAWB по HAWB {hb} из консолидационного листа (в инвойсе фермы был {out.get('awb') or '—'})"
                out["awb"] = st.get("awb") or k
                return
    if out.get("awb"):
        return
    awb, kg, n = infer_mawb(out.get("farm") or "", topup_id)
    if not awb:
        out.setdefault("warnings", []).append(
            "MAWB в инвойсе нет, и разбивки с этой плантацией пока нет — кинь разбивку Expolanka, MAWB подставится сам")
        return
    out["awb"], out["weight_kg"] = awb, kg
    out["warnings"] = [w for w in out.get("warnings", []) if "MAWB" not in w and "awb" not in w.lower()]
    out["mawb_note"] = (f"MAWB взят из разбивки: {out.get('farm')} {kg:g} кг" if kg else
                        f"MAWB взят из консолидационного листа: {out.get('farm')}") + (
        f" (подходящих MAWB {n}, взят последний — проверь)" if n > 1 else "")


def _draft_key(d: dict):
    return (d.get("doc_type"), norm_awb(d.get("awb") or ""), (d.get("farm") or "").lower(), d.get("invoice_no") or "")


def save_draft(parsed: dict) -> str:
    """Same document sent twice -> replaces the old draft instead of piling up."""
    key = _draft_key(parsed)
    if key[1] or key[3]:
        for p in DRAFTS.glob("*.json"):
            try:
                if _draft_key(json.loads(p.read_text())) == key:
                    p.unlink()
            except ValueError:
                pass
    did = uuid.uuid4().hex[:8]
    (DRAFTS / f"{did}.json").write_text(json.dumps(parsed, ensure_ascii=False))
    from .backup import mark_dirty
    mark_dirty()                      # drafts from the chat don't go through the API middleware
    return did


@router.get("/drafts")
def list_drafts(uid: int = Depends(user_id)):
    from .ai import find_mawb
    out, seen, changed = [], set(), False
    for p in sorted(DRAFTS.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        d = json.loads(p.read_text())
        clean = find_mawb(d.get("awb") or "")               # old drafts: strip "/ HAWB ..."
        if clean and clean != d.get("awb"):
            d["awb"] = clean
            p.write_text(json.dumps(d, ensure_ascii=False))
        k = _draft_key(d)
        if (k[1] or k[3]) and k in seen:                    # duplicate of a newer draft
            p.unlink(); changed = True
            continue
        seen.add(k)
        if d.get("doc_type") == "kg_breakdown" and d.get("awb"):
            store_breakdown(d["awb"], d.get("per_farm_kg"), d.get("source_file"))   # belongs to the MAWB, not a draft
            p.unlink(); changed = True
            continue
        out.append({"id": p.stem, **d})
    kg = {}
    with session() as s:
        kg = _awb_kg(s)
    for d in out:
        d["kg_total"] = kg.get(norm_awb(d.get("awb") or ""), 0)
    if changed:
        from .backup import mark_dirty
        mark_dirty()
    return out


@router.delete("/drafts/{did}")
def drop_draft(did: str, uid: int = Depends(writer)):
    (DRAFTS / f"{did}.json").unlink(missing_ok=True)
    return {"ok": True}
