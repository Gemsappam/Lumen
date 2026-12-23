"""Excel invoices (.xlsx / .xls) -> plain text table for the AI (models don't read spreadsheets directly)."""
import io
import re


def _fmt(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def excel_to_text(data: bytes, filename: str = "") -> str:
    rows_by_sheet = []
    name = (filename or "").lower()
    try:
        if name.endswith(".xls") and not data[:4] == b"PK\x03\x04":
            import xlrd
            book = xlrd.open_workbook(file_contents=data)
            for sh in book.sheets():
                rows = [[_fmt(sh.cell_value(r, c)) for c in range(sh.ncols)] for r in range(sh.nrows)]
                rows_by_sheet.append((sh.name, rows))
        else:
            from openpyxl import load_workbook
            wb = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
            for ws in wb.worksheets:
                rows = [[_fmt(v) for v in r] for r in ws.iter_rows(values_only=True)]
                rows_by_sheet.append((ws.title, rows))
    except Exception:
        # some «.xls» are really HTML tables
        txt = data.decode("utf-8", errors="ignore")
        txt = re.sub(r"<\s*(br|/tr|/p)\s*/?>", "\n", txt, flags=re.I)
        txt = re.sub(r"<\s*/t[dh]\s*>", " | ", txt, flags=re.I)
        return re.sub(r"<[^>]+>", "", txt)
    rows_by_sheet = _pick_invoice_sheet(rows_by_sheet, filename)
    out = []
    for title, rows in rows_by_sheet:
        rows = [r for r in rows if any(x for x in r)]
        if not rows:
            continue
        out.append(f"=== Лист: {title} ===")
        for r in rows[:400]:
            while r and not r[-1]:
                r = r[:-1]
            out.append(" | ".join(r))
    return "\n".join(out)


def _pick_invoice_sheet(rows_by_sheet: list, filename: str = "") -> list:
    """Farms keep ONE workbook and add a sheet per invoice (Nextwave: #043 … #052 in «invoice 1612.xls»). The AI then
    reads the first sheet — an old invoice — and the bot calls the new one a duplicate. Several invoice sheets ->
    keep one: the number named in the file name («…_052_AWB4096.xls»), else the highest invoice number."""
    def nums(rows):
        txt = " ".join(" ".join(r) for r in rows[:60])
        return [int(x) for x in re.findall(r"#\s*0*(\d{1,5})", txt)]
    inv = [(t, rows) for t, rows in rows_by_sheet if any(x for r in rows for x in r)
           and re.search(r"invoice|factura|инвойс", " ".join(" ".join(r) for r in rows[:40]), re.I)]
    inv = [(t, rows) for t, rows in inv if nums(rows)]
    if len({max(nums(rows)) for _t, rows in inv}) < 2:      # one invoice (+ its packing sheet): keep everything
        return rows_by_sheet
    want = [int(x) for x in re.findall(r"(?<![\d])0*(\d{2,4})(?![\d])", re.sub(r"awb\s*\d+", "", filename.lower()))]
    for t, rows in inv:
        if want and any(n in want for n in nums(rows)):
            return [(t, rows)]
    scored = [(max(nums(rows) or [-1]), n, t, rows) for n, (t, rows) in enumerate(inv)]
    best = max(scored, key=lambda x: (x[0], x[1]))
    return [(best[2], best[3])]


def looks_like_master(data: bytes) -> bool:
    """Our учёт file: has «Пополнения» or «Пополнение dd.mm» sheets."""
    try:
        from openpyxl import load_workbook
        names = load_workbook(io.BytesIO(data), read_only=True).sheetnames
    except Exception:
        return False
    return "Пополнения" in names or any(n.startswith("Пополнение ") or n.startswith("Поставка ") for n in names)


def docx_to_text(data: bytes) -> str:
    """Word .docx -> paragraphs + tables as «a | b | c» rows (in document order)."""
    from docx import Document
    doc = Document(io.BytesIO(data))
    out = []
    body = doc.element.body
    for el in body.iterchildren():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "p":
            t = "".join(n.text or "" for n in el.iter() if n.tag.endswith("}t")).strip()
            if t:
                out.append(t)
        elif tag == "tbl":
            for tr in el.iter():
                if tr.tag.endswith("}tr"):
                    cells = []
                    for tc in tr.iterchildren():
                        if tc.tag.endswith("}tc"):
                            cells.append(" ".join("".join(n.text or "" for n in p.iter() if n.tag.endswith("}t"))
                                                  for p in tc.iter() if p.tag.endswith("}p")).strip())
                    if any(cells):
                        out.append(" | ".join(cells))
    return "\n".join(out)


def doc_to_text(data: bytes) -> str:
    """Old binary Word .doc: best effort — pull readable text runs (UTF-16 and 8-bit)."""
    if data[:4] == b"PK\x03\x04":                      # actually a .docx renamed to .doc
        return docx_to_text(data)
    runs = []
    try:
        u = data.decode("utf-16le", errors="ignore")
        runs += re.findall(r"[\w\s.,:;$%()/#&+\-\u0400-\u04FF]{4,}", u)
    except Exception:
        pass
    a = data.decode("cp1252", errors="ignore")
    runs += re.findall(r"[A-Za-z0-9 .,:;$%()/#&+\-]{6,}", a)
    seen, out = set(), []
    for r in runs:
        r = re.sub(r"\s+", " ", r).strip()
        if len(r) >= 4 and r not in seen and sum(ch.isalnum() for ch in r) >= 3:
            seen.add(r); out.append(r)
    return "\n".join(out[:2000])
