"""Flight cards: one short status message per open MAWB — what is in, what is missing, cost right now.

Read-only. One snapshot per call: transit_view() (invoices in transit with legs / ≈ / paid state), one compute for
the freight legs, one read of the consolidation sheets, the packing blockers and autosend.stages() for «closed».
Nothing here writes to the DB or settings.
"""
from collections import defaultdict
from datetime import datetime

FLAG = {"Кения": "🇰🇪", "Эквадор": "🇪🇨", "Колумбия": "🇨🇴"}


def _d(s: str):
    for f in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime((s or "")[:10], f)
        except ValueError:
            pass
    return None


def _money(x: float) -> str:
    return f"${x:,.0f}".replace(",", " ")


def mawb_cards(recent_days: int = 60) -> tuple[list[dict], int]:
    """Open MAWBs = in «В пути» + recent ones whose cost isn't final yet (e.g. a farm of the list has no invoice)."""
    from .api import transit_view, _all, _awb_kg, missing_expolanka, norm_awb, _farm_keys, _norm_name
    from .calc import compute
    from .models import session, AwbWeights
    from . import kbreak, packing, autosend
    from sqlmodel import select

    tv = transit_view()
    with session() as s:
        tops, invs, lines, logs = _all(s)
        res = compute(0, tops, invs, lines, logs, _awb_kg(s))
        weights = {w.awb: w for w in s.exec(select(AwbWeights)).all()}
        fkeys = {}
        for i in invs:
            fkeys.setdefault(i.farm, _farm_keys(s, i.farm) | {_norm_name(i.farm)})
        def _keys(name):
            if name not in fkeys:
                fkeys[name] = _farm_keys(s, name) | {_norm_name(name)}
            return fkeys[name]
        for sh in kbreak._state().values():
            for f in sh.get("farms") or []:
                if f.get("farm"):
                    _keys(f["farm"])
        air_bill = {}
        for lg in logs:
            if lg.awb and (lg.leg == "air" or "expolanka" in (lg.provider or "").lower()) and (lg.usd or 0) > 0:
                k0 = norm_awb(lg.awb)
                air_bill[k0] = air_bill.get(k0, True) and bool(lg.paid)
        recent = set()
        for i in invs:
            d = _d(i.invoice_date or "")
            if (i.awb or "").strip() and d and (datetime.now() - d).days <= recent_days:
                recent.add(norm_awb(i.awb))
    sheets = kbreak._state()
    missing = defaultdict(list)
    for x in kbreak.missing_invoices():
        missing[x["awb_key"]].append(x["farm"])
    blockers = {b["key"]: b for b in packing.blockers()}
    no_expo = {norm_awb(x["awb"]): x for x in missing_expolanka(min_days=0)}
    closed = set(autosend.stages())
    unpaid_logi = defaultdict(float)
    for lg in tv.get("unpaid_logistics") or []:
        unpaid_logi[norm_awb(lg.get("awb") or "")] += float(lg.get("usd") or 0)

    by = defaultdict(list)
    no_awb = 0
    for i in tv["invoices"]:
        k = norm_awb(i.get("awb") or "") if (i.get("awb") or "").strip() else None
        if not k:
            no_awb += 1
            continue
        by[k].append(i)
    for k in sorted(recent - set(by) - closed):        # left «В пути» but the cost is not final: still a card
        found = [i for i in transit_view(q=k)["invoices"] if norm_awb(i.get("awb") or "") == k]
        if found:
            by[k] = found

    cards = []
    for k, g in by.items():
        sh = sheets.get(k) or {}
        country = next((i.get("country") for i in g if i.get("country")), sh.get("country") or "")
        kenya = country == "Кения"
        todo = []

        # invoices vs the consolidation list
        if sh.get("farms"):
            skip = set(sh.get("skip") or [])
            listed = [f["farm"] for f in sh["farms"] if f.get("farm") and f["farm"] not in skip]
            have = set().union(*[fkeys.get(i["farm"]) or {_norm_name(i["farm"])} for i in g]) if g else set()
            miss = sorted(f for f in listed if not (fkeys.get(f, {_norm_name(f)}) & have))
            n_have = max(0, len(listed) - len(miss))
            inv_line = f"{n_have}/{len(listed)}" + (f" · нет: {', '.join(miss)}" if miss else "")
            if miss:
                todo.append(f"инвойсы: {', '.join(miss)}")
        else:
            inv_line = f"листа нет, инвойсов {len(g)}"
            todo.append("консолидационный лист")

        # kg
        no_kg = [i["farm"] for i in g if not i.get("weight_kg")]
        if k in weights and not no_kg:
            kg_line = "✅ по листу"
        elif no_kg:
            kg_line = f"нет у: {', '.join(sorted(set(no_kg)))}"
            todo.append("кг по фермам")
        else:
            kg_line = "разбивки нет"
            todo.append("разбивка кг")

        # freight
        air_line = None
        if kenya:
            if k in air_bill:
                air_line = "✅ счёт Expolanka" + ("" if air_bill[k] else " · не оплачен")
                if not air_bill[k]:
                    todo.append("оплата Expolanka")
            elif k in no_expo:
                d = _d(no_expo[k].get("date", "") + f".{datetime.now().year}") if no_expo[k].get("date") else None
                days = (datetime.now() - d).days if d else None
                air_line = "⏳ счёта Expolanka нет" + (f" {days} дн." if days is not None and days >= 0 else "")
                todo.append("счёт Expolanka")
            else:
                air_line = "≈ предварительно"
                todo.append("счёт Expolanka")
        msk = res.legs.get((k, "msk")) or {}
        if msk.get("rub") and (k, "msk") not in res.estimated_legs:
            srcs = " ".join(str(((i.get("legs") or {}).get("msk") or {}).get("src") or "") for i in g)
            msk_line = "≈ курс предварительный" if "≈" in srcs else "✅ счёт Floratrack"
            if "≈" in srcs:
                todo.append("финальный курс Floratrack")
        else:
            msk_line = "⏳ счёта нет (≈ по тарифу)"
            todo.append("счёт Floratrack")

        # payments
        paid = [i for i in g if i.get("paid_state") != "unpaid"]
        unpaid_usd = sum(float(i.get("est_usd") or i.get("invoice_total_usd") or 0) for i in g if i.get("paid_state") == "unpaid")
        unpaid_usd += unpaid_logi.get(k, 0.0)
        pay_line = f"{len(paid)}/{len(g)}" + (f" · осталось {_money(unpaid_usd)}" if unpaid_usd > 0.5 else "")
        if len(paid) < len(g):
            todo.append(f"оплаты: {', '.join(sorted({i['farm'] for i in g if i.get('paid_state') == 'unpaid'}))}")
        elif unpaid_logi.get(k):
            todo.append("оплата фрахта")

        # packing
        b = blockers.get(k)
        if kbreak.is_sent(k) or all(i.get("packing_sent") for i in g):
            pack_line = "✅ ушёл в чаты"
        elif b and b.get("blockers"):
            pack_line = "⏳ " + "; ".join(f"{x['farm']}: {x['what']}" for x in b["blockers"][:2])
        else:
            pack_line = "⏳ ещё не ушёл"

        # cost now
        stems = sum(float(i.get("stems") or 0) for i in g)
        cost = (sum(float(i.get("avg_rub") or 0) * float(i.get("stems") or 0) for i in g) / stems) if stems else 0
        approx = any(i.get("approx") for i in g)

        # arrival
        arr = next((i.get("arrived_at") for i in g if i.get("arrived_at")), None)
        eta = next((i.get("eta") for i in g if i.get("eta")), None)
        when = ("прибыл " + str(arr).split(" (")[0][:16]) if arr else \
            (f"ETA {str(eta).replace('T', ' ')[:16]}" if eta else (f"прилёт ~{sh['arrive']}" if sh.get("arrive") else ""))

        is_closed = k in closed
        if not is_closed and not todo:
            # everything looks in, yet the cost isn't final: usually kg in the forwarder bill nobody carries
            skipped = [f for f in (sh.get("farms") or []) if f.get("farm") in set(sh.get("skip") or [])]
            if skipped:
                todo.append("в счёте ТК есть кг фермы с «инвойса не будет»: "
                            + ", ".join(f"{f['farm']} {f.get('kg') or '?'} кг" for f in skipped))
            elif k in weights:
                import json as _j
                bd = _j.loads(weights[k].farm_kg_json or "{}")
                have = set().union(*[fkeys.get(i["farm"]) or {_norm_name(i["farm"])} for i in g]) if g else set()
                orphan = [f"{f} {v:g} кг" for f, v in bd.items() if v and not (fkeys.get(f, {_norm_name(f)}) & have)]
                if orphan:
                    todo.append("кг в разбивке без инвойса: " + ", ".join(orphan))
        cards.append({
            "key": k, "awb": g[0].get("awb") or k, "country": country, "flag": FLAG.get(country, "✈️"),
            "when": when, "invoices": inv_line, "kg": kg_line, "air": air_line, "msk": msk_line,
            "payments": pay_line, "packing": pack_line, "cost": round(cost, 2), "approx": approx,
            "closed": is_closed, "todo": [] if is_closed else (todo or ["ждёт 7 дней после прибытия/оплаты"]),
            "unpaid_usd": round(unpaid_usd, 2), "stems": stems,
        })
    cards.sort(key=lambda c: (c["closed"], c["key"]))
    return cards, no_awb


def card_text(c: dict) -> str:
    rows = [f"✈️ {c['flag']} MAWB {c['awb']}" + (f" · {c['when']}" if c["when"] else ""),
            f"Инвойсы   {c['invoices']}",
            f"Кг        {c['kg']}"]
    if c["air"]:
        rows.append(f"Фрахт     {c['air']}")
    rows += [f"ТК МСК    {c['msk']}",
             f"Оплаты    {c['payments']}",
             f"Пакинг    {c['packing']}",
             f"Себестоимость {'≈ ' if c['approx'] else ''}{c['cost']:g} ₽/ст"]
    if c["closed"]:
        rows.append("✅ Закрыт — себестоимость финальная, файл оператора ушёл")
    else:
        rows.append(f"До закрытия: {len(c['todo'])} — " + "; ".join(c["todo"]))
    return "\n".join(rows)
