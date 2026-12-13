"""Payments from screenshots (Bybit P2P «Sell USDT/USD», bank receipts to a farm).

Each screenshot = one payment: USDT that left (what it cost us) and USD that reached the farm.
The bot guesses the invoice (farm from the recipient / AI, amount ≈ invoice total, also two invoices of one farm
paid together) and the top-up (latest one before the payment date that still has the money), shows a card,
and books it only after «✅ Записать». Order numbers are remembered — the same screenshot never books twice.
"""
import json
import re
import time
from datetime import datetime
from itertools import combinations

from sqlmodel import select

from .models import Invoice, TopUp, session


def _d(s: str):
    for f in ("%d.%m.%Y", "%Y-%m-%d", "%d.%m.%y"):
        try:
            return datetime.strptime((s or "").strip()[:10], f)
        except ValueError:
            pass
    return None


def _norm(s: str) -> str:
    return re.sub(r"[^a-zа-я0-9]", "", (s or "").lower())


def _settings():
    from .api import _settings as st
    return st()


def _save(**kw):
    from .api import SETTINGS
    SETTINGS.write_text(json.dumps({**_settings(), **kw}, ensure_ascii=False))


def seen(order_no: str) -> bool:
    return bool(order_no) and str(order_no) in (_settings().get("pay_orders") or {})


def _farm_for(recipient: str, ai_farm: str) -> str | None:
    """Recipient (account holder) learned before -> farm; else the AI's farm; else a fuzzy name match."""
    from .api import resolve_farm, _close_name
    learned = _settings().get("pay_recipients") or {}
    r = _norm(recipient)
    if r and r in learned:
        return learned[r]
    with session() as s:
        for name in (ai_farm, recipient):
            if not name:
                continue
            f = resolve_farm(s, name)
            if f:
                return f.name
        if recipient:
            from .models import Farm
            for f in s.exec(select(Farm)).all():
                words = [w for w in re.split(r"\W+", recipient) if len(w) >= 5]
                hay = " ".join([f.name, f.aliases or "", f.notes or ""]).lower()
                if any(w.lower() in hay for w in words) or _close_name(recipient, f.name):
                    return f.name
    return None


def candidates(usd: float, farm: str | None, limit: int = 6) -> list[dict]:
    """Unpaid invoices whose total matches the paid USD (one invoice, or two of one farm). Best first."""
    from .api import norm_awb
    with session() as s:
        invs = [i for i in s.exec(select(Invoice)).all()
                if not i.topup_id and not i.via_broker and (i.invoice_total_usd or i.est_usd)]
    tot = lambda i: float(i.invoice_total_usd or i.est_usd or 0)
    tol = max(3.0, usd * 0.03)
    out = []
    for i in invs:
        diff = abs(tot(i) - usd)
        if diff <= max(tol, usd * 0.12 if farm and i.farm == farm else 0):
            out.append({"ids": [i.id], "farm": i.farm, "label": f"{i.farm} № {i.invoice_no or '—'} · {(i.awb or '?')[-4:]}",
                        "total": tot(i), "score": diff - (100 if farm and i.farm == farm else 0)})
    by_farm = {}
    for i in invs:
        by_farm.setdefault(i.farm, []).append(i)
    for f, group in by_farm.items():
        if farm and f != farm:
            continue
        for a, b in combinations(sorted(group, key=lambda x: x.id), 2):
            t = tot(a) + tot(b)
            if abs(t - usd) <= tol:
                out.append({"ids": [a.id, b.id], "farm": f,
                            "label": f"{f} № {a.invoice_no or '—'} + № {b.invoice_no or '—'}",
                            "total": t, "score": abs(t - usd) - (100 if farm else 0) + 1})
    seen_pairs = {tuple(c["ids"]) for c in out}
    for a, b in combinations(sorted(invs, key=lambda x: x.id), 2):   # one invoice split over two farms (Nextwave #048)
        if a.farm != b.farm and a.invoice_no and a.invoice_no == b.invoice_no and (a.id, b.id) not in seen_pairs:
            t = tot(a) + tot(b)
            if abs(t - usd) <= tol:
                out.append({"ids": [a.id, b.id], "farm": f"{a.farm} + {b.farm}",
                            "label": f"{a.farm} + {b.farm} № {a.invoice_no}", "total": t,
                            "score": abs(t - usd) - (100 if farm in (a.farm, b.farm) else 0) + 1})
    out.sort(key=lambda c: c["score"])
    if not out and farm:                       # the farm guess may be wrong: try by amount alone first
        alt = candidates(usd, None, limit)
        if alt:
            return alt
    if not out and farm:                       # farm known, amount doesn't fit anything: offer its oldest unpaid
        for i in sorted(by_farm.get(farm, []), key=lambda x: x.id)[:limit]:
            out.append({"ids": [i.id], "farm": i.farm, "label": f"{i.farm} № {i.invoice_no or '—'} · {(i.awb or '?')[-4:]}",
                        "total": tot(i), "score": 999})
    return out[:limit]


def pick_topup(usdt: float, when) -> dict | None:
    """Latest top-up on/before the payment date that still has the money; else the one with the most left."""
    from .api import money_of
    with session() as s:
        tops = sorted(s.exec(select(TopUp)).all(), key=lambda t: (_d(t.date) or datetime.min, t.id))
    rows = []
    for t in tops[-12:]:
        rows.append({"id": t.id, "date": t.date, "left": money_of(t.id)["usd_left"], "d": _d(t.date)})
    if not rows:
        return None
    before = [r for r in rows if not when or not r["d"] or r["d"] <= when]
    fit = [r for r in before if r["left"] >= usdt - 0.01]
    if fit:
        return fit[-1]
    fit = [r for r in rows if r["left"] >= usdt - 0.01]
    return fit[-1] if fit else max(rows, key=lambda r: r["left"])


def topup_choices() -> list[dict]:
    from .api import money_of
    with session() as s:
        tops = sorted(s.exec(select(TopUp)).all(), key=lambda t: (_d(t.date) or datetime.min, t.id))[-8:]
    return [{"id": t.id, "date": t.date, "left": money_of(t.id)["usd_left"]} for t in tops]


def book(p: dict, uid: int) -> str:
    """Write the payment: invoices paid from the top-up; USDT split by invoice totals."""
    from .api import farm_balance_text
    from .backup import mark_dirty
    from .autolog import note as _note
    when = p.get("date") or datetime.now().strftime("%d.%m.%Y")
    with session() as s:
        t = s.get(TopUp, p["topup_id"])
        invs = [s.get(Invoice, i) for i in p["ids"]]
        invs = [i for i in invs if i]
        if not t or not invs:
            return "Не нашёл инвойс или пополнение — попробуй ещё раз."
        if any(i.topup_id for i in invs):
            return "Этот инвойс уже оплачен — ничего не записал."
        totals = [float(i.invoice_total_usd or i.est_usd or 0) for i in invs]
        S = sum(totals) or 1.0
        usd = p.get("usd") or p["usdt"]
        farms = set()
        for i, tt in zip(invs, totals):
            share = tt / S
            i.topup_id = t.id
            i.usd_paid = round(p["usdt"] * share, 2)
            reached = round(usd * share, 2)
            i.farm_usd = reached if abs(reached - tt) > 0.5 else None
            i.paid, i.paid_date = True, when
            i.note = ((i.note or "") + f" · оплата по скрину {p.get('source') or 'Bybit'}"
                      + (f" ордер {p['order_no']}" if p.get("order_no") else "")
                      + f": {p['usdt']:g} USDT → ${usd:g}, пополнение {t.date}").strip(" ·")
            s.add(i)
            farms.add(i.farm)
            _note(s, i.id, i.farm, i.awb, "paid", f"оплачен по скрину: ${i.usd_paid:g} с пополнения {t.date}", f"uid {uid}")
        s.commit()
    st = _settings()
    orders = dict(st.get("pay_orders") or {})
    if p.get("order_no"):
        orders[str(p["order_no"])] = {"ids": p["ids"], "ts": time.time()}
    rec = dict(st.get("pay_recipients") or {})
    if p.get("recipient") and len(farms) == 1:
        rec[_norm(p["recipient"])] = next(iter(farms))
    _save(pay_orders=orders, pay_recipients=rec)
    mark_dirty()
    return "\n".join(farm_balance_text(f) for f in sorted(farms))
