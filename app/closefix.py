"""
Closing the open MAWBs of Nov–Dec 2026 in one go (data collected in the chat with Claude, 13.12.2026).
Each block runs once (flag in settings) and only adds what is missing — re-running changes nothing.
"""
import json
from sqlmodel import select
from . import store as _store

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
    # Nextwave SOA 09.12 + Arman 13.12: #045 = $537 from two top-ups (5731 of 30.11 + 3451 of 03.12), like Expolanka 5343;
    # split 50/50 (Arman): $268.50 from each. An invoice has one top-up, so the top-up money is Agriflora→30.11 and
    # Massai→03.12, but the ₽ cost of each farm is blended by its invoice share (FARM_RUB_MIX) so cost per stem stays honest.
    # #047 = $447 from the 5703 top-up (06.12). #048/#051 open.
    ("Agriflora", "NW2026#045-IP", "30.11.2026", 268.50, None),
    ("Massai", "NW2026#045-IP", "03.12.2026", 268.50, None),
    ("Agriflora", "NW2026#047-IP", "06.12.2026", 141.16, None),
    ("Massai", "NW2026#047-IP", "06.12.2026", 305.84, None),
    # Arman 13.12 (Kenya farms are paid exactly up to the last Expolanka-paid MAWB = 5122; 0353/0390 unpaid).
    # farms «комбинированное пополам» = half from 5731 (30.11) + half from 3451 (03.12) (Arman 13.12). One invoice = one top-up, so the
    # halves of all combined payments are balanced across the two top-ups ($1 330 each incl. Nextwave #045).
    ("Zeeflora", "00-20124", "06.12.2026", 884.0, None),                 # 5122: $794 -> $884
    ("Zeeflora", "00-20022", "30.11.2026", 956.0, None),                 # 5343: $866 -> $956, combined
    ("Tambuzi", "136801", "06.12.2026", 560.0, None),                    # 5122: $557.70 -> $560
    ("Tambuzi", "136549", "03.12.2026", 385.0, None),                    # 5343: $383.52 -> $385, combined
    # Kikwetu: $782 combined -> $765 reached the farm (CB 17905, 30.11). Credit note 524 (07.12) −$765 zeroed
    # 24423 (claim) -> that money covers 24533 ($540) + $225 of 24610 (statement 07.12: balance $314.45 owed).
    ("Kikwetu", "24423", "03.12.2026", 676.50, 661.79),
    ("Kikwetu", "24533", "30.11.2026", 105.50, 103.21),
    ("Mumiflora T/A Baraka Roses", "2026_56825", "16.11.2026", 287.0, None),   # 5343: $280 -> $287 (top-up 3434)
    # Nikita (brother 13.12: balance 0, last invoice had a −$53.75 credit note): 6491 net $442.25 paid 16.11 (3434)
    ("Nikita Flowers", "20260006491", "16.11.2026", 442.25, None),
    # 6270: $498 on 10.11 «from 1242» — that top-up is already taken by Zeeflora 19693 ($1 035), so the money sits on
    # 15.11 (free $1 639) but the ₽ are at the 09.11 rate (FARM_RUB_MIX). Arman: the exact top-up doesn't matter here.
    ("Nikita Flowers", "20260006270", "15.11.2026", 498.0, None),
    # Floraroma 001112175 ($225, 9016): $227 «from 2000» (07.11, only $55 free) -> money on 15.11, ₽ at the 07.11 rate
    ("Floraroma", "001112175", "15.11.2026", 227.0, None),
    ("Ecuaroscanada Farm", "", "16.11.2026", 212.0, None),           # 9214, $210 -> $212 from 3434 (no invoice number)
    ("Cananvalle", "", "06.12.2026", 134.0, None),                   # 6025, $132 -> $134 from 5702 (no invoice number)
    # Condor Andino SOA 01.12: PAYMENT 30.11 $945 = 73119 + 73515 + 73971 (FIFO); open 74414, 74780, 75155 ($1 071).
    # Condor is always paid +$2 per transfer -> $947, split by invoice. 30.11 has room for two; 73971's money sits on
    # 03.12 with ₽ at the 30.11 rate.
    ("Кондор (Гортензия)", "73119", "30.11.2026", 294.62, None),
    ("Кондор (Гортензия)", "73515", "30.11.2026", 294.62, None),
    ("Кондор (Гортензия)", "73971", "03.12.2026", 357.76, None),
    # Brother 13.12: La Conejera gives no statement — everything paid except the last (9274, not received); 9230 is the
    # second-to-last. American: same, only 9274 (031552) unpaid. Known: 08.12 Bybit 307.60 USDT (La Conejera 9230) and
    # 473.70 USDT (American, 2 invoices -> 9473 + 9230). Others: La Conejera invoice +1%, American $236.85 (as 08.12),
    # on the first top-up after the invoice date that still has room.
    ("La Conejera", "58105", "15.11.2026", 254.52, None),
    ("La Conejera", "FE062298 / FE062297", "16.11.2026", 303.0, None),
    ("La Conejera", "FE062539", "03.12.2026", 303.0, None),
    ("La Conejera", "FE062727/FE062728", "03.12.2026", 303.0, None),
    ("La Conejera", "FE062932 / FE062931", "03.12.2026", 307.60, None),
    # American by the Bancolombia receipts (15.12), applied oldest-first as the farm does:
    # 16.11 COP 1 551 030 = $467.60 -> 030534 (27.10, $233.80) + 030723 ($231, +$2.80 over);
    # 07.12 COP 1 627 626 = $462 (= Bybit 473.70 USDT of 08.12) -> 030850 + 031127. 031252, 031409, 031552 NOT paid.
    ("American Flowers", "030534", "15.11.2026", 239.71, None),
    ("American Flowers", "030723", "15.11.2026", 239.71, 233.80),
    ("American Flowers", "030850", "03.12.2026", 236.85, None),
    ("American Flowers", "031127", "03.12.2026", 236.85, None),
]


def _flag(name: str) -> bool:
    from .api import _settings
    return bool(_settings().get(name))


def _set_flag(name: str):
    from .api import _settings, SETTINGS
    _store.update({name: True})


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


# key "farm|number" -> [(top-up date, $ of this invoice paid from it)]: ₽ = Σ $ × that top-up's rate
FARM_RUB_MIX = {
    "Agriflora|2026045": [("30.11.2026", 116.14), ("03.12.2026", 116.14)],
    "Massai|2026045": [("30.11.2026", 152.36), ("03.12.2026", 152.36)],
    "Nikita Flowers|20260006270": [("09.11.2026", 498.0)],
    "Floraroma|1112175": [("07.11.2026", 227.0)],
    "Кондор (Гортензия)|73971": [("30.11.2026", 357.76)],
}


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
            mix = FARM_RUB_MIX.get(key)
            inv.rub_paid_override = round(sum(p * rate_of(tops[dd]) for dd, p in mix)) if mix and all(dd in tops for dd, _ in mix) else round(u * rate_of(t))
            inv.paid_date = d
            inv.note = ((inv.note or "") + f" · оплачен с пополнения {d} (по стейтменту фермы{', +' + format(FARM_FEE.get(farm, 0) * 100, 'g') + '% комиссия' if FARM_FEE.get(farm) else ''}, внесено через чат 13.12)").strip(" ·")
            s.add(inv)
            done.add(key)
        s.commit()
    _store.update({"close_farms_done": sorted(done)})


def kikwetu_credit_524():
    """Kikwetu credit note 524 (07.12.2026, −$765) zeroed invoice 24423 (MAWB 5343, claim): its stems at $0."""
    from .models import Invoice, Line, session
    from .api import _settings, SETTINGS
    if _settings().get("fix_kikwetu_cn524"):
        return
    with session() as s:
        inv = next((i for i in s.exec(select(Invoice).where(Invoice.farm == "Kikwetu")).all()
                    if (i.invoice_no or "").strip() == "24423"), None)
        if not inv:
            return
        for l in s.exec(select(Line).where(Line.invoice_id == inv.id)).all():
            l.price_usd = 0.0
            s.add(l)
        inv.invoice_total_usd = 0.0
        inv.note = ((inv.note or "") + " · credit note 524 (07.12) −$765: рекламация, поставка обнулена, деньги ушли на 24533/24610").strip(" ·")
        s.add(inv)
        s.commit()
    _store.update({"fix_kikwetu_cn524": True})


def add_rosas_10309():
    """Rosas 000010309 (24.11, $244, 3 HB / 850 st) flew on 369-11786025 under the SAME HAWB LA1611061280 as 10306
    (the 162.3 kg of the breakdown are both). Two invoices of one farm on one MAWB would each take the full kg, so it
    is merged into 10306 (like /merge): «000010306 + 000010309», $521 = the Rosas statement debt. Unpaid."""
    from .models import Invoice, Line, session
    with session() as s:
        invs = [i for i in s.exec(select(Invoice).where(Invoice.farm == "Rosas Del Viento")).all()]
        if any("10309" in (i.invoice_no or "") for i in invs):
            return
        base = next((i for i in invs if (i.invoice_no or "").endswith("10306") and (i.awb or "").replace("-", "") == "36911786025"), None)
        if not base:
            return
        for name, boxes, stems, price in (("Explorer 70cm", 1, 300, 0.30), ("Candelight 60cm", 1, 250, 0.28),
                                          ("Frutetto 60cm", 1, 50, 0.28), ("Mandala 60cm", None, 50, 0.28),
                                          ("Mondial 60cm", None, 100, 0.28), ("Pink Floyd 60cm", None, 100, 0.28)):
            s.add(Line(invoice_id=base.id, name=name, boxes=boxes, stems=stems, price_usd=price))
        base.invoice_no = "000010306 + 000010309"
        base.invoice_total_usd = round((base.invoice_total_usd or 277.0) + 244.0, 2)
        base.est_usd = base.invoice_total_usd
        base.note = ((base.note or "") + " · + инвойс 10309 (24.11, $244, 3 HB, 850 ст, тот же HAWB) — объединён, внесено через чат 13.12").strip(" ·")
        s.add(base)
        s.commit()


def nikita_6491_credit():
    """Nikita 20260006491 ($496): credit note −$53.75 (claim) -> net $442.25 = the payment of 16.11 (brother 13.12).
    Which stems were claimed is unknown, so every line price is scaled by 442.25/496."""
    from .models import Invoice, Line, session
    from .api import _settings, SETTINGS
    if _settings().get("fix_nikita_6491_cn"):
        return
    with session() as s:
        inv = next((i for i in s.exec(select(Invoice)).all() if (i.invoice_no or "").strip() == "20260006491"), None)
        if not inv:
            return
        k = 442.25 / 496.0
        for l in s.exec(select(Line).where(Line.invoice_id == inv.id)).all():
            l.price_usd = round(l.price_usd * k, 5)
            s.add(l)
        inv.invoice_total_usd = 442.25
        inv.est_usd = 442.25
        inv.note = ((inv.note or "") + " · credit note −$53.75 (рекламация): $496 → $442.25, цены строк уменьшены пропорционально").strip(" ·")
        s.add(inv)
        s.commit()
    _store.update({"fix_nikita_6491_cn": True})


# BiFlorica statement 13.12: deposits the bot hasn't seen. The importer would put each on the latest top-up before
# its date (30.11 / 06.12 have no room left), so they are added here first (same ext_id -> the import skips them)
# and the ₽ are taken at the rate of the date the money really left.
BROKER_DEPOSITS = [
    # ext_id, date, usd credited, usd sent, top-up that holds the money, top-up whose rate gives the ₽
    ("6623781", "2026-11-25", 291.0, 300.0, "16.11.2026", "22.11.2026"),
    ("6624981", "2026-11-30", 291.0, 300.0, "03.12.2026", "30.11.2026"),
    ("6647756", "2026-12-07", 242.5, 250.0, "16.11.2026", "06.12.2026"),
]


def broker_deposits():
    from .models import BrokerDeposit, TopUp, session
    from .api import rate_of
    with session() as s:
        seen = {d.ext_id for d in s.exec(select(BrokerDeposit)).all()}
        tops = {t.date: t for t in s.exec(select(TopUp)).all()}
        for ext, d, cred, sent, hold, rate_d in BROKER_DEPOSITS:
            if ext in seen or hold not in tops or rate_d not in tops:
                continue
            s.add(BrokerDeposit(ext_id=ext, date=d, usd_credited=cred, usd_sent=sent, topup_id=tops[hold].id,
                                rub=round(sent * rate_of(tops[rate_d]))))
        s.commit()


def broker_refund_oct():
    """BiFlorica: our purchases 10.10–30.10 add up to −125.71 at 30.10, the statement 13.12 opens at −9.294 — they
    gave back one Plazoleta buy ($108.80 + 7 % = $116.416) in that window (no statement for it). Applied once to the
    broker opening so the bot's broker balance equals BiFlorica's (+22.45 after the 08.12 buys)."""
    from .api import _settings, SETTINGS
    st = _settings()
    if st.get("fix_broker_refund_oct"):
        return
    bo = dict(st.get("broker_opening") or {"usd": 0, "rate": None})
    bo["usd"] = round((bo.get("usd") or 0) + 116.416, 3)
    _store.update({"broker_opening": bo, "fix_broker_refund_oct": True})


# Floratrack report 13.12: the 7 truck lines the bot didn't have (₽ at the rate of the «Баланс» payments, as the importer
# computes them). Same ext_key as the importer -> forwarding the report later updates them instead of duplicating.
FT_ROWS = [
    # awb, sheet, usd, rub, kg, paid date
    ("369-11787182", "09,12-007", 337.04, 30121.60, 44.0, "09.12.2026"),
    ("543-18689134", "25,11-820", 1492.47, 132383.49, 207.0, "26.11.2026"),
    ("074-48015343", "29.11-109", 1875.59, 166314.60, 513.0, "29.11.2026"),
    ("074-48015122", "30,11-978", 1546.61, 138288.45, 430.0, "30.11.2026"),
    ("543-18689473", "30,11-978", 1499.68, 134092.06, 208.0, "30.11.2026"),
    ("369-11786025", "02,12-430", 1823.08, 163009.92, 238.0, "02.12.2026"),
    ("543-18689230", "08.12-274", 1463.63, 131497.88, 203.0, "08.12.2026"),
]


def floratrack_rows():
    from .models import Logistics, session
    with session() as s:
        have = {l.ext_key for l in s.exec(select(Logistics)).all() if l.ext_key}
        for awb, sheet, usd, rub, kg, d in FT_ROWS:
            key = f"ft:{sheet}:{awb[-4:]}"
            if key in have:
                continue
            s.add(Logistics(awb=awb, leg="msk", provider="Floratrack", invoice_no=sheet, usd=usd, rub=rub,
                            weight_kg=kg, paid=True, topup_id=None, paid_date=d, ext_key=key,
                            note=f"машина {sheet} — отчёт Floratrack 13.12, внесено через чат"))
        s.commit()


def broker_buys_0812():
    """BiFlorica 13.12: the two 08.12 purchases (same ext_id as the importer -> no duplicate if the file is sent too)."""
    from .models import Invoice, Line, session
    rows = [("Tessa", "Эквадор", "000192#90882727", "369-11788372", 21.8, 400, 0.32, 128.0, "2239993"),
            ("Plazoleta", "Колумбия", "000222#185465", "074-48628543", 21.0, 320, 0.34, 108.8, "2239995")]
    with session() as s:
        seen = {i.ext_id for i in s.exec(select(Invoice)).all() if i.ext_id}
        for farm, country, no, awb, kg, stems, price, total, ext in rows:
            if ext in seen:
                continue
            inv = Invoice(topup_id=0, farm=farm, country=country, client_code="LUMEN", invoice_no=no,
                          invoice_date="08.12.2026", awb=awb, weight_kg=kg, usd_paid=0, paid=True, paid_date="08.12.2026",
                          invoice_total_usd=total, via_broker=True, ext_id=ext, alloc_mode="value",
                          note="из выписки брокера BiFlorica 13.12 (внесено через чат)")
            s.add(inv); s.flush()
            s.add(Line(invoice_id=inv.id, name="Альстромерия MixAlstromeria 70см", boxes=2, stems=stems, price_usd=price))
        s.commit()


def drop_standing_locks():
    """A BiFlorica «Блокировка средств для совершения стендинг ордера» row was once read as a purchase from a new
    farm of that name: remove those invoices and the fake farm (the parser now skips such rows)."""
    from .models import Invoice, Line, Farm, session
    with session() as s:
        bad = [i for i in s.exec(select(Invoice)).all() if (i.farm or "").lower().startswith("блокировка")]
        for i in bad:
            for l in s.exec(select(Line).where(Line.invoice_id == i.id)).all():
                s.delete(l)
            s.delete(i)
        for f in s.exec(select(Farm)).all():
            if (f.name or "").lower().startswith("блокировка"):
                s.delete(f)
        s.commit()


def arrivals_by_floratrack():
    """A Floratrack truck bill means the goods reached Moscow. These MAWBs never got an «arrived» status from the TK
    chat, so they could never leave «В пути»: mark them arrived at the truck date (no client notices, counted as
    picked up)."""
    from datetime import datetime
    from .models import Invoice, Logistics, session
    from .api import norm_awb, _settings, SETTINGS
    keys = {norm_awb(a): d for a, _sh, _u, _r, _k, d in FT_ROWS} | {norm_awb("176-64275665"): "13.11.2026"}
    picked = dict(_settings().get("picked") or {})
    with session() as s:
        for i in s.exec(select(Invoice)).all():
            k = norm_awb(i.awb) if (i.awb or "").strip() else None
            if k not in keys or i.arrived_at:
                continue
            d = datetime.strptime(keys[k], "%d.%m.%Y")
            i.arrived_at = d.strftime("%Y-%m-%d 12:00") + " (Floratrack, по счёту)"
            i.client_done = True
            s.add(i)
            picked.setdefault(k, "до учёта")
        s.commit()
    _store.update({"picked": picked})


def drop_fake_broker_farm():
    """«Брокер (Plazoleta)» is a ledger label that once became a farm with a +$231.36 opening; it has no invoices and the
    real broker balance already equals BiFlorica's, so it only shows a phantom advance."""
    from .models import Invoice, Farm, session
    with session() as s:
        used = {i.farm for i in s.exec(select(Invoice)).all()}
        for f in s.exec(select(Farm)).all():
            if (f.name or "").startswith("Брокер (") and f.name not in used and not (f.account or "").strip():
                s.delete(f)
        s.commit()


def fix_swapped_dates():
    """US-format dates read as DD.MM: «10/11/2026» became 11.10.2026 on November MAWBs (9214, 5166) — the operator
    file showed October. Kikwetu 24324 is 10/11/26 in its statement, Rosas 10247 is 10/11/2026 on the invoice."""
    from .models import Invoice, session
    from .api import norm_awb
    with session() as s:
        for i in s.exec(select(Invoice)).all():
            if i.invoice_date == "11.10.2026" and norm_awb(i.awb or "") in ("36911769214", "07448015166"):
                i.invoice_date = "10.11.2026"
                if i.paid_date == "11.10.2026":
                    i.paid_date = "10.11.2026"
                s.add(i)
        s.commit()


def meral_kg_0113():
    """MAWB 0113: Meral Flowers 00.5 is Pinanjota's next invoice (00.2 → 00.5, same seller); the consolidation list has
    it as «Pinanjota … 50.6 kg», so Meral had no kg and 15 % of the Floratrack bill was never spread."""
    from .models import Invoice, session
    with session() as s:
        for i in s.exec(select(Invoice)).all():
            if i.farm == "Meral Flowers" and (i.awb or "").replace("-", "") == "36911770113" and not i.weight_kg:
                i.weight_kg = 50.6
                s.add(i)
        s.commit()


def add_american_030534():
    """American 030534 (27.10, MAWB 543-18689064, HAWB CEVB2319693, 10 boxes, 350 st, $233.80) — the shipment was
    marked «инвойса не будет» by mistake, so Floratrack's 55 kg on 9064 had no owner. Add it and un-skip the farm."""
    from .models import Invoice, Line, session
    from . import kbreak
    with session() as s:
        if any((i.invoice_no or "").strip() == "030534" for i in
               s.exec(select(Invoice).where(Invoice.farm == "American Flowers")).all()):
            return
        sib = next((i for i in s.exec(select(Invoice)).all() if (i.awb or "").replace("-", "") == "54318689064"), None)
        inv = Invoice(topup_id=0, farm="American Flowers", country="Колумбия", client_code="LUMEN", invoice_no="030534",
                      invoice_date="27.10.2026", awb="543-18689064", hawb="CEVB2319693", weight_kg=55.0,
                      invoice_total_usd=233.80, est_usd=233.80, usd_paid=0, paid=False, paid_date="", alloc_mode="value",
                      packing_sent=True, client_done=True, arrived_at=sib.arrived_at if sib else None,
                      eta=sib.eta if sib else None, truck=sib.truck if sib else None,
                      note="инвойс 030534 внесён через чат 15.12 (раньше по ошибке стояло «инвойса не будет»)")
        s.add(inv); s.flush()
        for name, boxes, stems, price in (
                ("Hydrangea Dark Blue", 1, 6, 0.66), ("Hydrangea Green Natural", None, 11, 0.66),
                ("Hydrangea Magenta", None, 6, 0.66), ("Hydrangea Red", None, 6, 0.66), ("Hydrangea Green Lemon", None, 6, 0.66),
                ("Hydrangea Blue", 2, 23, 0.66), ("Hydrangea Light Pink", None, 62, 0.66), ("Hydrangea Baby Blue", None, 51, 0.66),
                ("Hydrangea White", 5, 66, 0.66), ("Hydrangea Light Blue", None, 12, 0.66), ("Hydrangea Lavender", None, 10, 0.66),
                ("Hydrangea Pink", None, 21, 0.66), ("Hydrangea Blue-White-Pink", 2, 70, 0.70)):
            s.add(Line(invoice_id=inv.id, name=name, boxes=boxes, stems=stems, price_usd=price))
        s.commit()
    with _store.edit() as d:
        sh = d.get("kenya_bd", {}).get("54318689064")
        if sh is not None:
            sh["skip"] = [f for f in sh.get("skip") or [] if f != "American Flowers"]


def american_receipts_1215():
    """Bring American Oct 27 – Dec 08 to the receipts (target state, safe to re-apply; supersedes the 13.12 guess)."""
    from .models import Invoice, TopUp, session
    from .api import _settings, rate_of
    if _settings().get("fix_american_1215b"):
        return
    want = {"030534": ("15.11.2026", 239.71, None, "16.11.2026"), "030723": ("15.11.2026", 239.71, 233.80, "16.11.2026"),
            "030850": ("03.12.2026", 236.85, None, "07.12.2026"), "031127": ("03.12.2026", 236.85, None, "07.12.2026")}
    unpaid = {"031252", "031409", "031552"}
    with session() as s:
        tops = {t.date: t for t in s.exec(select(TopUp)).all()}
        for i in s.exec(select(Invoice).where(Invoice.farm == "American Flowers")).all():
            no = (i.invoice_no or "").strip()
            if no in unpaid:
                if i.topup_id:
                    i.topup_id, i.paid, i.usd_paid, i.farm_usd, i.paid_date, i.rub_paid_override = 0, False, 0.0, None, "", None
                    i.note = ((i.note or "") + " · 15.12: НЕ оплачен (по чекам Bancolombia)").strip(" ·")
                    s.add(i)
            elif no in want and want[no][0] in tops:
                d, u, fu, pd = want[no]
                t = tops[d]
                i.topup_id, i.paid, i.usd_paid, i.farm_usd, i.paid_date = t.id, True, u, fu, pd
                i.rub_paid_override = round(u * rate_of(t))
                i.note = ((i.note or "") + f" · 15.12: по чеку Bancolombia {pd}").strip(" ·")
                s.add(i)
        s.commit()
    _store.update(fix_american_1215b=True)


def pay_american_1612():
    """Arman 19.12: the two November American deliveries still open (031252 on 9473, 031409 on 9230) were paid
    together — 473 USDT from the 16.12 top-up ($728.95). Their keys are in close_farms_done from the 13.12 guess
    (later undone by the receipts), so pay_farms would skip them: own one-shot."""
    from .models import Invoice, TopUp, session
    from .api import _settings, rate_of
    if _settings().get("fix_american_1612"):
        return
    with session() as s:
        t = next((x for x in s.exec(select(TopUp)).all() if x.date == "16.12.2026"), None)
        if not t:
            return
        for i in s.exec(select(Invoice).where(Invoice.farm == "American Flowers")).all():
            if (i.invoice_no or "").strip() in ("031252", "031409") and not i.topup_id:
                i.topup_id, i.paid, i.usd_paid, i.farm_usd, i.paid_date = t.id, True, 236.50, None, "16.12.2026"
                i.rub_paid_override = round(236.50 * rate_of(t))
                i.note = ((i.note or "") + " · оплачен 16.12 вместе с соседним: 473 USDT за два (со слов Армана 19.12)").strip(" ·")
                s.add(i)
        s.commit()
    _store.update(fix_american_1612=True)


# Arman 21.12: MAWB 065-50230353 (Kenya) paid via Brian, from the 14.12 top-up (~$5 039 left). KES -> USDT at
# Brian's rate: 14–15.12 129.5 (437 603 KES = 3 379.17 USDT, sent 3 380), 18.12 Tambuzi 129.9.
# Expolanka and Zeeflora cost bill + 10% (as before). (farm, invoice, USDT spent, farm-$ or None, paid date)
K0353 = [
    ("Agriflora", "NW2026#048-IP", 329.45, None, "15.12.2026"),     # Nextwave 82 538 KES = 637.36 USDT,
    ("Massai", "NW2026#048-IP", 307.91, None, "15.12.2026"),        #   split by invoice 327.42 / 306.02
    ("Zeeflora", "20226", 873.49, None, "15.12.2026"),              # $794.08 + 10% (103 458 KES)
    ("Kikwetu", "24610", 344.71, 314.45, "14.12.2026"),             # Gianjoy paybill 44 640 KES; balance $314.45
    ("Tambuzi", "137053", 374.87, None, "18.12.2026"),              # 48 696 KES / 129.9
]


def pay_kenya_0353():
    from .models import Invoice, Logistics, TopUp, session
    from .api import _settings, rate_of
    from .calc import norm_awb
    if _settings().get("fix_kenya_0353"):
        return
    key = norm_awb("065-50230353")
    with session() as s:
        t = next((x for x in s.exec(select(TopUp)).all() if x.date == "14.12.2026"), None)
        if not t:
            return
        invs = [i for i in s.exec(select(Invoice)).all() if norm_awb(i.awb or "") == key]
        for farm, no, usd, fusd, d in K0353:
            i = next((x for x in invs if x.farm == farm and (x.invoice_no or "").strip() == no), None)
            if i and not i.topup_id:
                i.topup_id, i.paid, i.usd_paid, i.farm_usd, i.paid_date = t.id, True, usd, fusd, d
                i.rub_paid_override = round(usd * rate_of(t))
                i.note = ((i.note or "") + " · оплачен через Brian (со слов Армана 21.12)").strip(" ·")
                s.add(i)
        for lg in s.exec(select(Logistics)).all():
            if norm_awb(lg.awb or "") != key:
                continue
            if lg.leg == "air" and (lg.provider or "").lower() == "expolanka" and not lg.paid:
                bill = lg.usd or 0
                lg.usd = round(bill * 1.1, 2)
                lg.rub, lg.paid, lg.topup_id, lg.paid_date = None, True, t.id, "14.12.2026"
                lg.note = f"счёт ${bill:.2f} → оплачено ${lg.usd:.2f} с пополнения 14.12 (счёт + 10%), 206 967 KES через Brian"
                s.add(lg)
            if (lg.ext_key or "") == "ft:19,05-682:0353":   # a May truck of an old …0353 AWB, matched by 4 digits
                s.delete(lg)
        for lg in s.exec(select(Logistics)).all():
            if (lg.ext_key or "") == "ft:09,12-007:7182" and lg.paid_date == "09.11.2026":
                lg.paid_date = "09.12.2026"
                s.add(lg)
        s.commit()
    _store.update(fix_kenya_0353=True)


def add_nextwave_052():
    """Nextwave 16.12 (MAWB 065-50234096): the farm left «NW2026#043-IP» on the new invoice — same standing-order
    lines as every week, so the bot took it for the old #043 (04.11) and booked nothing. The real number is #052
    (file name, sequence after #051). Book it once; the original is upload 470."""
    import json as _j
    from .models import Invoice, Line, session
    from .api import _settings
    from .calc import norm_awb
    if _settings().get("fix_nextwave_052"):
        return
    key = norm_awb("065-50234096")
    with session() as s:
        invs = s.exec(select(Invoice)).all()
        if any(norm_awb(i.awb or "") == key and i.farm in ("Agriflora", "Massai") for i in invs):
            _store.update(fix_nextwave_052=True)
            return
        tpl = {i.farm: i for i in invs if (i.invoice_no or "") == "NW2026#051-IP"}
        rows = {
            "Agriflora": [("Spray Rose Birdnest 60cm", 1, 220, 0.428), ("Spray Rose Birdnest 70cm", 1, 200, 0.4601),
                          ("Spray Rose Giselle 60cm", 1, 120, 0.5885), ("Spray Rose Silva Pink 60cm", None, 120, 0.5885)],
            "Massai": [("Spray Rose Madam Bombastic 60cm", 2, 500, 0.428), ("Spray Rose Madam Bombastic 70cm", 1, 200, 0.4601)],
        }
        for farm, ls in rows.items():
            t = tpl.get(farm)
            total = round(sum(st * pr for _n, _b, st, pr in ls), 2)
            inv = Invoice(topup_id=0, country="Кения", client_code=(t.client_code if t else "LUMEN"),
                          invoice_no="NW2026#052-IP", invoice_date="16.12.2026", awb="065-50234096", farm=farm,
                          invoice_total_usd=total, usd_paid=0.0, alloc_mode=(t.alloc_mode if t else "value"),
                          paid=False, paid_date="", est_usd=total, source_file="up:470",
                          boxes_json=(t.boxes_json if t else None),
                          note="в документе фермы по ошибке стоит № NW2026#043-IP — это #052 от 16.12 (внесено вручную 23.12)")
            s.add(inv)
            s.flush()
            for n, b, st, pr in ls:
                s.add(Line(invoice_id=inv.id, name=n, boxes=b, stems=st, price_usd=pr))
        s.commit()
    from .backup import mark_dirty
    mark_dirty()
    _store.update(fix_nextwave_052=True)


def run():
    for f in (add_expolanka, pay_expolanka, kikwetu_credit_524, add_rosas_10309, nikita_6491_credit, add_american_030534, pay_farms, broker_deposits, broker_refund_oct, drop_standing_locks, floratrack_rows, broker_buys_0812, arrivals_by_floratrack, drop_fake_broker_farm, fix_swapped_dates, meral_kg_0113, american_receipts_1215, pay_american_1612, pay_kenya_0353, add_nextwave_052):
        try:
            f()
        except Exception as e:
            print(f"[lumen] closefix {f.__name__}: {e}", flush=True)
