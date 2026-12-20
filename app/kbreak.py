"""
Kenya shipment box breakdown (the TK Kenya «Breakdown.xlsx»: AWB | Shipper | … | Packs | Weight | VW | ETD | ETA).

- You send the file to the bot -> per-farm kg go into the MAWB breakdown (logistics split by kg),
  the file itself is kept for that MAWB.
- Packing lists of KENYAN invoices on that MAWB wait for this file: in the packing chats the
  breakdown goes FIRST, then the packing lists. Ecuador / Colombia are not affected.
"""
import io
import json
import re

from .config import DATA_DIR
from . import store as _store

DIR = DATA_DIR / "breakdowns"
DIR.mkdir(exist_ok=True)


def is_breakdown(data: bytes) -> bool:
    try:
        from openpyxl import load_workbook
        ws = load_workbook(io.BytesIO(data), read_only=True, data_only=True).worksheets[0]
        head = _norm_head(next(ws.iter_rows(max_row=1, values_only=True)))
    except Exception:
        return False
    return "awb" in head and ("packs" in head or "shipper full name" in head)


def _norm_head(row) -> list:
    """Expolanka renames columns now and then: «MAWB» / «AWB No» = «AWB»."""
    alias = {"mawb": "awb", "awb no": "awb", "awb no.": "awb", "mawb no": "awb", "awb number": "awb", "mawb #": "awb",
             "shipper": "shipper full name", "shipper name": "shipper full name", "pcs": "packs", "pieces": "packs"}
    out = [str(c or "").strip().lower() for c in row]
    return [alias.get(h, h) for h in out]


def parse(data: bytes) -> dict:
    """-> {"awb", "rows": [{farm_raw, packs, weight, vw}], "packs", "weight", "vw", "use": "weight"|"vw"}"""
    from openpyxl import load_workbook
    ws = load_workbook(io.BytesIO(data), data_only=True).worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    head = _norm_head(rows[0])
    col = lambda name: head.index(name) if name in head else None
    ia, ish, ip, iw, iv = col("awb"), col("shipper full name"), col("packs"), col("weight"), col("vw")
    ie = col("eta")
    out, awb, eta = [], None, None
    for r in rows[1:]:
        if ia is None or ish is None or not r[ia] or not r[ish]:
            continue
        awb = awb or str(r[ia])
        num = lambda i: float(r[i]) if i is not None and isinstance(r[i], (int, float)) else 0.0
        out.append({"farm_raw": str(r[ish]).strip(), "packs": int(num(ip)), "weight": num(iw), "vw": num(iv)})
        if ie is not None and hasattr(r[ie], "strftime"):
            eta = max(eta, r[ie]) if eta else r[ie]
    tw, tv = sum(x["weight"] for x in out), sum(x["vw"] for x in out)
    # the AWB is charged by the larger of real and volumetric weight -> split by that column
    return {"awb": awb, "rows": out, "packs": sum(x["packs"] for x in out), "weight": tw, "vw": tv,
            "use": "weight" if tw >= tv else "vw", "eta": eta}


def clean(data: bytes, names: dict | None = None) -> bytes:
    """For the chats: AWB | Ферма | Коробки (+ «Общее»). No consignee, origin, dest, house bill, weights, dates."""
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(data))
    ws = wb.worksheets[0]
    head = [str(c.value or "").strip().lower() for c in ws[1]]
    drop = ("eta", "etd", "weight", "vw", "consignee full name", "origin", "dest.", "dest", "house bill",
            "shipment id", "goods description")
    for name in drop:                                    # chats see: AWB | Ферма | Коробки
        if name in head:
            ws.delete_cols(head.index(name) + 1)
            head = [str(c.value or "").strip().lower() for c in ws[1]]
    if names:                                            # TK names -> ours: ZEEFLORA LTD -> Zeeflora
        hf = [str(c.value or "").strip().lower() for c in ws[1]]
        if "shipper full name" in hf:
            fc = hf.index("shipper full name") + 1
            for r in range(2, ws.max_row + 1):
                v = ws.cell(r, fc).value
                if isinstance(v, str) and v.strip() in names:
                    ws.cell(r, fc).value = names[v.strip()]
    rename = {"shipper full name": "Ферма", "packs": "Коробки"}
    for c in ws[1]:
        k = str(c.value or "").strip().lower()
        if k in rename:
            c.value = rename[k]
    for row in ws.iter_rows():
        for c in row:
            if isinstance(c.value, str) and c.value.strip().upper() == "TOTAL":
                c.value = "Общее"
    # «TOTAL» sat under a deleted column -> put «Общее» next to the boxes total, left of it
    hb = [str(c.value or "") for c in ws[1]]
    if "Коробки" in hb:
        bc = hb.index("Коробки") + 1
        for r in range(2, ws.max_row + 1):
            if ws.cell(r, 1).value in (None, "") and isinstance(ws.cell(r, bc).value, (int, float)):
                ws.cell(r, bc - 1, "Общее")
    ws.column_dimensions["A"].width = 16
    ws.column_dimensions["B"].width = 28
    ws.column_dimensions["C"].width = 10
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _state() -> dict:
    """Read-only view of the consolidation sheets. To change them use _put / _patch / _drop (fresh data, under lock)."""
    from .api import _settings
    st = _settings().get("kenya_bd") or {}
    bad = [k for k, v in st.items() if v.get("packs") == "?"]        # built from kg by an older version: drop
    if bad:
        for k in bad:
            st.pop(k, None)
            (DIR / f"{k}.xlsx").unlink(missing_ok=True)
        _drop(*bad)
    return st


def _put(key: str, sheet: dict):
    """Replace ONE sheet, re-read under the settings lock: other sheets saved meanwhile stay."""
    with _store.edit() as d:
        d.setdefault("kenya_bd", {})[key] = sheet


def _patch(key: str, **fields):
    """Set fields of ONE sheet on the fresh data (no-op if the sheet is gone)."""
    with _store.edit() as d:
        sh = d.setdefault("kenya_bd", {}).get(key)
        if sh is not None:
            sh.update(fields)


def _drop(*keys):
    with _store.edit() as d:
        for k in keys:
            d.setdefault("kenya_bd", {}).pop(k, None)


def store(data: bytes, info: dict, awb_key: str, farms: list[dict]):
    """farms: [{"farm", "packs", "kg"}] with OUR farm names."""
    from datetime import timedelta
    store_rows(awb_key, info["awb"] or awb_key, "Кения", farms, info.get("eta"))


def remember_lz_cols(awb_key: str, rows: list):
    """Logiztik boxes -> both weights per OUR farm name, kept on the sheet for logiztik_recheck."""
    from .api import resolve_farm
    from .models import session
    cols = {}
    with session() as s:
        for r in rows:
            f = resolve_farm(s, r.get("farm") or r["farm_raw"])
            name = f.name if f else (r.get("farm") or r["farm_raw"])
            c = cols.setdefault(name, {"act": 0.0, "vol": 0.0})
            c["act"] = round(c["act"] + float(r.get("act") or 0), 2)
            c["vol"] = round(c["vol"] + float(r.get("vol") or 0), 2)
    if cols:
        _patch(awb_key, lz_cols=cols)


def logiztik_recheck(only: str | None = None) -> list[str]:
    """Logiztik sheets: split by the weight column the AWB was really billed by. Target = Floratrack bill kg
    (else the AWB weight Logiztik reported, else ACTUAL). Changes the farm kg only when the column differs."""
    import json as _j
    from .api import store_breakdown, norm_awb
    from .models import session, Logistics, AwbWeights
    from sqlmodel import select
    done = []
    sheets = _state()
    with session() as s:
        bills = {}
        for lg in s.exec(select(Logistics)).all():
            if lg.awb and lg.leg == "msk" and (lg.weight_kg or 0) > 0:
                k = norm_awb(lg.awb)
                bills[k] = bills.get(k, 0) + float(lg.weight_kg)
        cur = {w.awb: _j.loads(w.farm_kg_json or "{}") for w in s.exec(select(AwbWeights)).all()}
    for k, sh in sheets.items():
        cols = sh.get("lz_cols")
        if not cols or (only and k != only):
            continue
        ta = sum(c["act"] for c in cols.values())
        tv = sum(c["vol"] for c in cols.values())
        target = bills.get(k) or sh.get("lz_awb_kg")
        use = "act" if not target or abs(ta - target) <= abs(tv - target) else "vol"
        want = {f: round(c[use], 2) for f, c in cols.items() if c[use]}
        have = cur.get(k) or {}
        if all(abs((have.get(f) or 0) - v) < 0.05 for f, v in want.items()) and set(have) >= set(want):
            continue
        store_breakdown(sh.get("awb") or k, [{"farm": f, "kg": v} for f, v in want.items()])
        _patch(k, lz_use=use, farms=[{**f, "kg": want.get(f.get("farm"), f.get("kg"))} for f in sh.get("farms", [])])
        done.append(f"{sh.get('awb') or k}: кг по {'фактическому' if use == 'act' else 'объёмному'} весу "
                    f"({ta if use == 'act' else tv:g} кг" + (f", счёт {target:g} кг)" if target else ")"))
    return done


def restore_missing_sheets() -> int:
    """After a server wipe the state survives (settings.json) but the sheet files didn't (older backups had no
    them): rebuild our «Детализация» sheet from the stored farms, so the packing gate isn't stuck forever."""
    from openpyxl import Workbook
    n = 0
    for k, v in _state().items():
        if (DIR / f"{k}.xlsx").exists() or not v.get("farms"):
            continue
        wb = Workbook(); ws = wb.active; ws.title = "Детализация"
        ws.append(["AWB", "Ферма", "Коробки"])
        for f in v["farms"]:
            ws.append([v.get("awb") or k, f.get("farm"), f.get("packs")])
        ws.append([None, "Общее", sum(f.get("packs") or 0 for f in v["farms"])])
        buf = io.BytesIO(); wb.save(buf)
        (DIR / f"{k}.xlsx").write_bytes(buf.getvalue())
        n += 1
    return n


def store_rows(awb_key: str, awb_display: str, country: str, farms: list[dict], eta=None):
    """Any consolidation list (Kenya / Ecuador / Colombia) -> our sheet AWB | Ферма | Коробки (+ Общее)."""
    from datetime import timedelta
    from openpyxl import Workbook
    from openpyxl.styles import Border, Font, PatternFill, Side
    thin = Side(style="thin", color="BFBFBF")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    wb = Workbook()
    ws = wb.active
    ws.title = "Детализация"
    for c, h in enumerate(["AWB", "Ферма", "Коробки"], 1):
        x = ws.cell(1, c, h); x.font = Font(name="Arial", bold=True); x.border = box
        x.fill = PatternFill("solid", fgColor="D9E1F2")
    for r, f in enumerate(farms, 2):
        for c, v in enumerate([awb_display, f["farm"], f["packs"]], 1):
            x = ws.cell(r, c, v); x.font = Font(name="Arial"); x.border = box
    t = len(farms) + 2
    ws.cell(t, 2, "Общее").font = Font(name="Arial", bold=True)
    ws.cell(t, 3, sum(f["packs"] or 0 for f in farms)).font = Font(name="Arial", bold=True)
    for col, w in zip("ABC", (16, 30, 10)):
        ws.column_dimensions[col].width = w
    buf = io.BytesIO(); wb.save(buf)
    (DIR / f"{awb_key}.xlsx").write_bytes(buf.getvalue())
    from datetime import datetime as _dt
    st = _state()
    prev = st.get(awb_key, {})
    st[awb_key] = {"sent": prev.get("sent", False), "ts": prev.get("ts") or _dt.now().strftime("%Y-%m-%d"),
                   "skip": prev.get("skip", []), "awb": awb_display, "country": country, "packs": sum(f["packs"] or 0 for f in farms),
                   "kg": round(sum(f.get("kg") or 0 for f in farms), 1), "farms": farms,
                   "arrive": (f"{(eta + timedelta(days=5)):%d.%m}–{(eta + timedelta(days=7)):%d.%m}" if eta else None)}
    _put(awb_key, st[awb_key])


# ---- Ecuador / Colombia: «WEIGHT & DIMENSIONS REPORT» (no AWB inside — it comes in the message text) ----
def is_weight_report(data: bytes) -> bool:
    try:
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        for ws in wb.worksheets:
            for r in ws.iter_rows(max_row=8, values_only=True):
                if any("WEIGHT & DIMENSIONS REPORT" in str(v or "").upper() for v in r):
                    return True
    except Exception:
        pass
    return False


def parse_weight_report(data: bytes) -> dict:
    """Summary sheet: Exporter | PCS | FB | Actual Weight | Volume Weight. Kg = the larger column by total."""
    from datetime import datetime, timedelta
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(data), data_only=True)
    ws = wb["Summary"] if "Summary" in wb.sheetnames else wb.worksheets[0]
    rows = [list(r) for r in ws.iter_rows(values_only=True)]
    origin, date = None, None
    for r in rows:
        k = str(r[0] or "").strip().lower()
        if k.startswith("origin"):
            origin = str(r[1] or "").strip().upper()
        if k.startswith("shipment date"):
            v = r[1]
            if hasattr(v, "strftime"):
                date = v
            else:
                for fmt in ("%m/%d/%Y", "%d/%m/%Y", "%Y-%m-%d"):
                    try:
                        date = datetime.strptime(str(v).strip(), fmt); break
                    except ValueError:
                        pass
    hi = next(i for i, r in enumerate(rows) if str(r[0] or "").strip().lower() == "exporter")
    h = [str(v or "").strip().lower() for v in rows[hi]]
    ip = h.index("pcs")
    ia = next(i for i, x in enumerate(h) if x.startswith("actual weight"))
    iv = next(i for i, x in enumerate(h) if x.startswith("volume weight"))
    out, awb_kg = [], None
    for r in rows[hi + 1:]:
        if str(r[0] or "").strip().upper().startswith("TOTAL AWB"):      # what the airline billed (chargeable)
            try:
                awb_kg = max(float(r[ia] or 0), float(r[iv] or 0)) or None
            except (TypeError, ValueError):
                pass
    for r in rows[hi + 1:]:
        name = str(r[0] or "").strip()
        if not name or name.upper().startswith(("SUBTOTAL", "TOTAL")):
            if name.upper().startswith("SUBTOTALS"):
                break
            continue
        out.append({"farm_raw": name, "packs": int(float(r[ip] or 0)),
                    "act": float(r[ia] or 0), "vol": float(r[iv] or 0)})
    # Split by the column the AWB was actually billed by: «TOTAL AWB» 254 kg ≈ actual total 254.35 -> actual
    # weights (their sum = the bill, no shares). No TOTAL AWB -> the larger column by total (usually volume).
    ta, tv = sum(x["act"] for x in out), sum(x["vol"] for x in out)
    if awb_kg:
        use = "act" if abs(ta - awb_kg) <= abs(tv - awb_kg) else "vol"
    else:
        use = "vol" if tv > ta else "act"
    for x in out:
        x["kg"] = round(x[use], 2)
    country = {"UIO": "Эквадор", "GYE": "Эквадор", "BOG": "Колумбия", "MDE": "Колумбия"}.get(origin or "", "Эквадор")
    return {"rows": out, "country": country, "eta": (date + timedelta(days=1)) if date else None, "use": use,
            "awb_kg": awb_kg}


# ---- Ecuador: «prealerta» xlsx (UIO -> AMS) ---------------------------------------------------------
def is_prealert(data: bytes) -> bool:
    try:
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        for ws in wb.worksheets:
            vals = {str(v).strip().upper() for r in ws.iter_rows(max_row=40, values_only=True) for v in r if v}
            if "AWB/BL" in vals and "EXPORTER" in vals:
                return True
    except Exception:
        pass
    return False


def parse_prealert(data: bytes) -> dict:
    from datetime import datetime
    from openpyxl import load_workbook
    ws = load_workbook(io.BytesIO(data), data_only=True).worksheets[0]
    rows = [list(r) for r in ws.iter_rows(values_only=True)]
    awb, eta, origin, out = None, None, None, []
    for r in rows:
        cells = [str(v).strip() if v is not None else "" for v in r]
        up = [c.upper() for c in cells]
        if "AWB/BL" in up and not awb:
            awb = next((c for c in cells[up.index("AWB/BL") + 1:] if c), None)
        if "ORIGIN" in up:
            origin = next((c for c in cells[up.index("ORIGIN") + 1:] if c), origin)
        if "AMS" in up and up.index("AMS") + 1 < len(cells):                  # tracking leg ending in AMS
            i = up.index("AMS")
            for c in cells[i + 1:]:
                try:
                    eta = datetime.strptime(c, "%d/%m/%y"); break
                except ValueError:
                    continue
    hdr = next((i for i, r in enumerate(rows) if any(str(v or "").strip().upper() == "EXPORTER" for v in r)), None)
    if hdr is not None:
        h = [str(v or "").strip().upper() for v in rows[hdr]]
        ie = h.index("EXPORTER")
        ip = h.index("PCS RECEIVED") if "PCS RECEIVED" in h else (h.index("PCS COORD.") if "PCS COORD." in h else None)
        for r in rows[hdr + 1:]:
            name = str(r[ie] or "").strip()
            if not name or name.upper() == "TOTAL":
                continue
            out.append({"farm_raw": name, "packs": int(float(r[ip] or 0)) if ip is not None else 0, "kg": 0.0})
    return {"awb": awb, "rows": out, "eta": eta, "country": "Колумбия" if origin == "BOG" else "Эквадор"}


def has(awb_key: str) -> bool:
    """Kenyan packing lists go ONLY after the TK Kenya breakdown FILE for this MAWB."""
    return awb_key in _state() and (DIR / f"{awb_key}.xlsx").exists() and bool(_state()[awb_key].get("from_file", True))


def is_sent(awb_key: str) -> bool:
    return bool(_state().get(awb_key, {}).get("sent"))


def mark_sent(awb_key: str, sent=True):
    _patch(awb_key, sent=sent)


FLAGS = {"Кения": "🇰🇪", "Эквадор": "🇪🇨", "Колумбия": "🇨🇴", "Нидерланды": "🇳🇱"}


def flag(country: str) -> str:
    return f"{FLAGS.get(country, '')} {country}".strip()


def caption(awb_key: str, packing_farms: list[str]) -> str:
    """Chat message: boxes only (no kg)."""
    st = _state().get(awb_key, {})
    awb = f"{awb_key[:3]}-{awb_key[3:]}" if len(awb_key) == 11 else awb_key
    lines = [f"📋 Поставка {flag(st.get('country') or 'Кения')} · MAWB {awb}", f"{st.get('packs', '?')} кор."]
    lines += [f"• {f['farm']} — {f['packs']} кор." for f in st.get("farms", [])]
    if st.get("arrive"):
        lines.append(f"🛬 Ориентировочное прибытие: {st['arrive']}")
    if packing_farms:
        lines.append("📦 В файле: детализация + пакинг-листы (" + ", ".join(packing_farms) + ")")
        absent = [f["farm"] for f in st.get("farms", []) if f["farm"] not in packing_farms]
        if absent:
            lines.append("⏳ Пакинг позже (ждём инвойс): " + ", ".join(absent))
    return "\n".join(lines)[:1024]


def missing_invoices(max_days: int = 21) -> list[dict]:
    """Farms listed in a consolidation list whose invoice for that MAWB hasn't been uploaded yet."""
    from datetime import datetime, timedelta
    from sqlmodel import select
    from .calc import norm_awb
    from .models import Invoice, session
    from .api import _norm_name, _farm_keys
    out = []
    with session() as s:
        have = {}
        for i in s.exec(select(Invoice)).all():
            have.setdefault(norm_awb(i.awb), set()).add(_norm_name(i.farm))
        for k, st in _state().items():
            try:
                if datetime.now() - datetime.strptime(st.get("ts") or "", "%Y-%m-%d") > timedelta(days=max_days):
                    continue
            except ValueError:
                pass
            for f in st.get("farms", []):
                if f["farm"] in st.get("skip", []):
                    continue
                keys = _farm_keys(s, f["farm"]) | {_norm_name(f["farm"])}
                if not (keys & have.get(k, set())):
                    out.append({"awb_key": k, "awb": st.get("awb") or k, "farm": f["farm"], "packs": f.get("packs"),
                                "country": st.get("country", ""), "since": st.get("ts", "")})
        # Tessa / Plazoleta: statement purchase without the farm invoice (needed for the packing list)
        for i in s.exec(select(Invoice)).all():
            if getattr(i, "via_broker", False) and not getattr(i, "packing_lines_json", None) and not i.arrived_at:
                k = norm_awb(i.awb) if i.awb else "broker"
                if i.farm in (_state().get(k, {}).get("skip") or []):
                    continue
                if not any(x["farm"] == i.farm and x["awb_key"] == k for x in out):
                    out.append({"awb_key": k, "awb": i.awb or "без MAWB", "farm": i.farm,
                                "packs": None, "country": i.country or "", "since": i.invoice_date,
                                "note": f"закупка по выписке брокера от {i.invoice_date} — нужен инвойс фермы для пакинга"})
    return out


def reconcile() -> int:
    """Run all the time: list farm names -> our names, MAWB to invoices of list farms that have none, kg from the
    breakdown. So a shipment completes by itself as invoices come in — no need to re-send the list."""
    from datetime import datetime, timedelta
    from sqlmodel import select
    from .models import AwbWeights, session
    from .api import resolve_farm, assign_awb_by_farms, _apply_farm_kg
    try:
        logiztik_recheck()               # weight column by the AWB / Floratrack bill (Logiztik sheets)
    except Exception as e:
        print(f"[lumen] logiztik_recheck: {e}", flush=True)
    st, changed, fixed = _state(), False, 0
    renames = []
    with session() as s:
        for k, v in st.items():
            try:
                if datetime.now() - datetime.strptime(v.get("ts") or "", "%Y-%m-%d") > timedelta(days=21):
                    continue
            except ValueError:
                pass
            for f in v.get("farms", []):
                ff = resolve_farm(s, f["farm"])
                if ff and ff.name != f["farm"]:
                    renames.append((k, f["farm"], ff.name))
                    f["farm"], changed = ff.name, True
    if changed:                      # apply the renames to FRESH sheets under the lock — never write back our copy
        with _store.edit() as d:
            for k, old, new in renames:
                for f in (d.get("kenya_bd", {}).get(k) or {}).get("farms", []):
                    if f.get("farm") == old:
                        f["farm"] = new
    for k, v in st.items():
        fixed += len(assign_awb_by_farms(v.get("awb") or k, [f["farm"] for f in v.get("farms", [])]))
    fixed += _auto_move()
    with session() as s:
        for w in s.exec(select(AwbWeights)).all():
            _apply_farm_kg(s, w.awb, json.loads(w.farm_kg_json or "{}"))
        s.commit()
    return fixed


MOVED: list = []      # texts for the bot: «invoice moved to the MAWB of its consolidation list»


def _auto_move() -> int:
    """Farm printed a wrong MAWB on its invoice (no HAWB to tell): the invoice sits on a MAWB that no list, no
    weight report and no freight bill knows, while the farm is missing in exactly one recent list -> move it."""
    from sqlmodel import select
    from .calc import norm_awb
    from .models import AwbWeights, Invoice, Logistics, session
    miss = [x for x in missing_invoices() if x["awb_key"] != "broker"]
    n = 0
    for x in miss:
        if sum(1 for y in miss if y["farm"] == x["farm"]) != 1:
            continue
        e = elsewhere(x["farm"], x["awb_key"])
        if not e:
            continue
        bad = norm_awb(e["awb"])
        with session() as s:
            if s.get(AwbWeights, bad) or any(norm_awb(l.awb) == bad for l in s.exec(select(Logistics)).all()):
                continue
            others = [i for i in s.exec(select(Invoice)).all() if norm_awb(i.awb) == bad and i.id != e["id"]]
            if others:                       # other farms on that MAWB too -> it is a real shipment, ask instead
                continue
            inv = s.get(Invoice, e["id"])
            from .autolog import log as _alog
            if not _alog(s, inv, "awb", x["awb"], f"ферма в консолидационном листе {x['awb']}, а MAWB "
                                                   f"{e['awb']} из инвойса нигде не встречается"):
                continue
            inv.note = ((inv.note or "") + f" · MAWB по консолидационному листу (в инвойсе был {e['awb']})").strip(" ·")
            s.add(inv); s.commit()
        MOVED.append(f"🔗 {x['farm']}: в инвойсе был MAWB {e['awb']}, но ферма стоит в консолидационном листе "
                     f"{x['awb']} — перенёс инвойс туда.")
        n += 1
    return n


def elsewhere(farm: str, awb_key: str):
    """The farm's in-transit invoice that sits on a MAWB without its own consolidation list (farm printed another one)."""
    from sqlmodel import select
    from .calc import norm_awb
    from .models import Invoice, session
    lists = set(_state())
    with session() as s:
        for i in sorted(s.exec(select(Invoice)).all(), key=lambda x: -x.id):
            if i.farm == farm and not i.arrived_at and (i.awb or "").strip() and norm_awb(i.awb) != awb_key \
                    and norm_awb(i.awb) not in lists:
                return {"id": i.id, "awb": i.awb}
    return None


def skip_farm(awb_key: str, farm: str):
    st = _state()
    if awb_key in st:
        names = [f.get("farm") for f in st[awb_key].get("farms") or [] if f.get("farm")]
        farm = farm if farm in names else next((n for n in names if farm and n.startswith(farm)), farm)   # cut button data
        with _store.edit() as d:
            sk = d.setdefault("kenya_bd", {}).get(awb_key, {}).setdefault("skip", [])
            if farm not in sk:
                sk.append(farm)
    return farm


def unskip_farm(awb_key: str, farm: str):
    """Undo «инвойса не будет»: the shipment waits for this farm's invoice again."""
    st = _state()
    sk = (st.get(awb_key) or {}).get("skip") or []
    hit = farm if farm in sk else next((f for f in sk if farm and f.startswith(farm)), None)   # button data may be cut
    if not hit:
        return False
    with _store.edit() as d:
        sh = d.setdefault("kenya_bd", {}).get(awb_key)
        if sh is not None:
            sh["skip"] = [f for f in sh.get("skip") or [] if f != hit]
    return hit                       # the full farm name


def skipped() -> list[dict]:
    """Every «инвойса не будет» mark: [{key, awb, farm, sent}] (sent = the packing already went to the chats)."""
    out = []
    for k, st in _state().items():
        for f in st.get("skip") or []:
            out.append({"key": k, "awb": st.get("awb") or k, "farm": f, "sent": bool(st.get("msgs")),
                        "country": st.get("country") or ""})
    return out


def breakdown_bytes(awb_key: str) -> bytes:
    return (DIR / f"{awb_key}.xlsx").read_bytes()
