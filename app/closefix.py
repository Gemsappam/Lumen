"""
Closing the open MAWBs of Nov–Dec 2026 in one go (data collected in the chat with Claude, 13.12.2026).
Each block runs once (flag in settings) and only adds what is missing — re-running changes nothing.
"""
import json
from sqlmodel import select

# Expolanka air-freight invoices (Kenya), from the PDFs sent 13.12
EXPOLANKA = [
    # awb,            invoice,        usd,      kg,  date
    ("176-64275665", "S22326322270", 2146.90, 570, "04.11.2026"),
    ("074-48015166", "S22326327975", 1853.30, 490, "11.11.2026"),
    ("074-48015343", "S22326334688", 1942.71, 513, "18.11.2026"),
    ("065-50230353", "S22326349125", 1590.10, 430, "03.12.2026"),
    ("065-50230390", "S22326356077", 1363.75, 375, "10.12.2026"),
]


# Expolanka payments: invoice + 10% (agent fee), by top-up date (13.12: «оплачен до 5122»; 5343 from two top-ups)
EXPO_PAID = [
    # awb,            [(top-up date, usd paid)]
    ("176-64275665", [("22.11.2026", 2361.59)]),
    ("074-48015166", [("30.11.2026", 2038.63)]),
    ("074-48015343", [("30.11.2026", 1068.49), ("06.12.2026", 1068.49)]),
    ("074-48015122", [("06.12.2026", 1768.03)]),
]


# Farm invoices paid, from statements (farm got exactly the invoice unless farm_usd says otherwise).
# usd = what left the top-up; None -> invoice amount × (1 + fee of that farm)
FARM_FEE = {"Nintanga": 0.01}
FARM_PAID = [
    # farm,       invoice no,  top-up date,  usd left top-up (None = auto), farm got (None = exactly the invoice)
    # Nintanga statement 13.12: payments 10.11 $268.8, 16.11 $268.8, 30.11 $134.4, 07.12 $134.4; 000300964 still open
    ("Nintanga", "000298083", "07.11.2026", None, None),
    ("Nintanga", "000298564", "07.11.2026", None, None),
    ("Nintanga", "000299066", "16.11.2026", None, None),
    ("Nintanga", "000299629", "16.11.2026", None, None),
    ("Nintanga", "000300065", "30.11.2026", None, None),
    ("Nintanga", "000300510", "06.12.2026", None, None),
    # Bybit P2P orders (screenshots 13.12): USDT that actually left
    ("Meral Flowers", "00.5", "30.11.2026", 176.94, None),        # 30.11 00:49 — 176.9383 USDT -> $178
    ("Rosas Del Viento", "000010247", "30.11.2026", 289.26, None),  # 29/30.11 — 289.2644 USDT -> $291
    ("Rosas Del Viento", "000010284", "06.12.2026", 510.93, None),  # 07.12 — receipt $514; USDT ≈ same ratio as above
    # Rosas statement 13.12: open only 10306 ($277) + 10309 ($244) = $521 -> 10207 and 10221 are paid (top-up assumed)
    ("Rosas Del Viento", "000010207", "07.11.2026", None, None),
    ("Rosas Del Viento", "000010221", "15.11.2026", None, None),
]


def _flag(name: str) -> bool:
    from .api import _settings
    return bool(_settings().get(name))


def _set_flag(name: str):
    from .api import _settings, SETTINGS
    SETTINGS.write_text(json.dumps({**_settings(), name: True}, ensure_ascii=False))


def add_expolanka():
    from .models import Logistics, session
    from .calc import norm_awb
    with session() as s:
        have = {(norm_awb(l.awb or ""), l.leg) for l in s.exec(select(Logistics)).all()}
        nos = {l.invoice_no for l in s.exec(select(Logistics)).all() if l.invoice_no}
        for awb, no, usd, kg, d in EXPOLANKA:
            if no in nos or (norm_awb(awb), "air") in have:
                continue
            s.add(Logistics(awb=awb, leg="air", provider="Expolanka", invoice_no=no, usd=usd, rub=None,
                            basis="auto", paid_date="", note=f"счёт от {d} · внесено через чат 13.12",
                            source_file=None, farm_kg_json="{}", weight_kg=float(kg), paid=False, topup_id=None))
        s.commit()


def pay_expolanka():
    """Mark the Nov Expolanka bills paid from their top-ups; a bill paid from two top-ups becomes two rows
    (same MAWB/leg — the calc adds them up), each with its own top-up and its share of the invoice."""
    from .models import Logistics, TopUp, session
    from .calc import norm_awb
    with session() as s:
        tops = {t.date: t.id for t in s.exec(select(TopUp)).all()}
        logs = s.exec(select(Logistics)).all()
        for awb, parts in EXPO_PAID:
            row = next((l for l in logs if norm_awb(l.awb or "") == norm_awb(awb) and l.leg == "air"
                        and (l.provider or "").lower() == "expolanka"), None)
            if not row or row.paid:
                continue
            bill, paid_total = row.usd, sum(u for _, u in parts)
            for n, (d, u) in enumerate(parts):
                tid = tops.get(d)
                if not tid:
                    continue
                share = u          # what actually left the top-up (bill + 10% agent fee) — that's the real cost
                if n == 0:
                    tgt = row
                else:
                    tgt = Logistics(awb=row.awb, leg="air", provider="Expolanka", invoice_no=row.invoice_no,
                                    basis=row.basis, source_file=row.source_file, farm_kg_json="{}", weight_kg=None)
                tgt.usd = share
                tgt.rub = None
                tgt.paid, tgt.topup_id, tgt.paid_date = True, tid, d
                tgt.note = (f"счёт ${bill:,.2f} → оплачено ${u:,.2f} с пополнения {d} (счёт + 10%)"
                            + (f" · часть {n + 1} из {len(parts)}" if len(parts) > 1 else "")).replace(",", " ")
                s.add(tgt)
        s.commit()


def pay_farms():
    """Mark farm invoices paid from the given top-ups (same as «Оплачен» in the bot). Already paid ones are left alone."""
    import re
    from .models import Invoice, TopUp, session
    from .api import rate_of
    from datetime import date
    from .api import _settings, SETTINGS
    done = set(_settings().get("close_farms_done") or [])     # each payment applied once — the list can grow later
    num = lambda x: re.sub(r"\D", "", x or "").lstrip("0")
    with session() as s:
        tops = {t.date: t for t in s.exec(select(TopUp)).all()}
        invs = s.exec(select(Invoice)).all()
        for farm, no, d, usd, farm_usd in FARM_PAID:
            key = f"{farm}|{num(no)}"
            if key in done:
                continue
            inv = next((i for i in invs if i.farm == farm and num(i.invoice_no) == num(no)), None)
            t = tops.get(d)
            if not inv or not t or inv.paid:
                continue
            u = usd if usd is not None else round((inv.invoice_total_usd or 0) * (1 + FARM_FEE.get(farm, 0.0)), 2)
            inv.topup_id, inv.usd_paid, inv.paid = t.id, u, True
            inv.farm_usd = farm_usd
            inv.rub_paid_override = round(u * rate_of(t))
            inv.paid_date = d
            inv.note = ((inv.note or "") + f" · оплачен с пополнения {d} (по стейтменту фермы{', +' + format(FARM_FEE.get(farm, 0) * 100, 'g') + '% комиссия' if FARM_FEE.get(farm) else ''}, внесено через чат 13.12)").strip(" ·")
            s.add(inv)
            done.add(key)
        s.commit()
    SETTINGS.write_text(json.dumps({**_settings(), "close_farms_done": sorted(done)}, ensure_ascii=False))


def run():
    for f in (add_expolanka, pay_expolanka, pay_farms):
        try:
            f()
        except Exception as e:
            print(f"[lumen] closefix {f.__name__}: {e}", flush=True)
