"""Readers for the file types AIRAG can read: they turn a file into Markdown text (tables as Markdown tables)
plus the web links found in it. Used by My library (indexing and search) and by Open with AIRAG.

Rules:
- Text and links only. Nothing in a file is ever run: no macros, formulas are read as their last saved value,
  SQL in a .db file is never executed (we only list its tables and read rows with our own SELECT),
  scripts in HTML are dropped.
- Pure Python (works on Android too) and capped everywhere: rows, cells, sheets, slides, bytes read from a zip
  (a small "zip bomb" can't fill the memory), characters of output.
- Office XML is read with simple patterns rather than an XML parser, so entity tricks (XXE, "billion laughs")
  have nothing to work on.

Add a type: write `_read_<kind>(data, name) -> Doc` and list its extensions in READERS.
"""
from __future__ import annotations

import csv
import html
import io
import json
import os
import re
import sqlite3
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

MAX_OUT = 2_000_000              # characters of text per file
MAX_ROWS = 2_000                 # rows per table (CSV, sheet, database table)
MAX_COLS = 40
MAX_CELL = 400                   # characters per cell
MAX_TABLES = 30                  # sheets / database tables
MAX_SLIDES = 300
MAX_ZIP_MEMBER = 40 * 1024 * 1024
MAX_ZIP_TOTAL = 120 * 1024 * 1024
MAX_LINKS = 60
_URL = re.compile(r"https?://[^\s<>\"'\])}|,]+", re.I)


class Unreadable(ValueError):
    """The file can't be read (message is shown to the reader)."""


@dataclass
class Doc:
    text: str                                  # Markdown
    title: str = ""
    kind: str = "text"                         # text / table / slides / database / document
    links: List[str] = field(default_factory=list)
    tables: int = 0
    truncated: bool = False


# ---------------------------------------------------------------- helpers
def decode(raw: bytes) -> str:
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _cell(v) -> str:
    s = "" if v is None else str(v)
    s = s.replace("\r", " ").replace("\n", " ").replace("|", "\\|").strip()
    return s[:MAX_CELL] + ("…" if len(s) > MAX_CELL else "")


def md_table(rows: List[List], header: Optional[List] = None) -> str:
    """Rows as a Markdown table (the first row is the header when none is given)."""
    rows = [r[:MAX_COLS] for r in rows if any(str(x).strip() for x in r if x is not None)]
    if header is None:
        if not rows:
            return ""
        header, rows = rows[0], rows[1:]
    header = list(header)[:MAX_COLS]
    width = max([len(header)] + [len(r) for r in rows]) if rows or header else 0
    if not width:
        return ""
    header = [(_cell(h) or f"Column {i + 1}") for i, h in enumerate(header + [""] * (width - len(header)))]
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * width]
    for r in rows:
        r = [_cell(x) for x in r] + [""] * (width - len(r))
        out.append("| " + " | ".join(r) + " |")
    return "\n".join(out)


def sheet_md(grid: List[List[str]]) -> str:
    """A spreadsheet grid as Markdown: title lines above the table (rows with one filled cell before the real
    header, like "Price list valid from 1 Dec"), columns that are empty everywhere left out, then the table."""
    grid = [[("" if c is None else str(c)) for c in r] for r in grid]
    grid = [r for r in grid if any(c.strip() for c in r)]
    if not grid:
        return ""
    width = max(len(r) for r in grid)
    grid = [r + [""] * (width - len(r)) for r in grid]
    keep = [k for k in range(width) if any(r[k].strip() for r in grid)]
    grid = [[r[k] for k in keep] for r in grid]
    titles = []
    while len(grid) > 1 and len(titles) < 6 and len(keep) >= 3 and sum(1 for c in grid[0] if c.strip()) == 1:
        titles.append(next(c for c in grid[0] if c.strip()).strip())
        grid = grid[1:]
    # a title row left a column (e.g. A, where the title was) empty in the table itself: drop it too
    cols = [k for k in range(len(grid[0])) if any(r[k].strip() for r in grid)]
    grid = [[r[k] for k in cols] for r in grid]
    out = "\n\n".join(f"**{_cell(t)}**" for t in titles)
    table = md_table(grid)
    return (out + "\n\n" + table if out and table else out or table)


def links_in(text: str) -> List[str]:
    seen, out = set(), []
    for m in _URL.finditer(text):
        u = m.group(0).rstrip(".;:!?")
        if u not in seen:
            seen.add(u)
            out.append(u)
            if len(out) >= MAX_LINKS:
                break
    return out


def _x(s: str) -> str:
    """Text of an XML fragment (tags dropped, entities decoded)."""
    return html.unescape(re.sub(r"<[^>]+>", "", s))


def _zip_read(z: zipfile.ZipFile, name: str, budget: List[int]) -> str:
    info = z.getinfo(name)
    if info.file_size > MAX_ZIP_MEMBER:
        raise Unreadable("A part of this file is too big to read.")
    with z.open(info) as f:
        raw = f.read(MAX_ZIP_MEMBER + 1)
    if len(raw) > MAX_ZIP_MEMBER:
        raise Unreadable("A part of this file is too big to read.")
    budget[0] -= len(raw)
    if budget[0] < 0:
        raise Unreadable("This file unpacks to too much data to read.")
    return raw.decode("utf-8", "replace")


def _zip(data: bytes) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise Unreadable("The file is damaged or isn't the type its name says.")


def _rels(z: zipfile.ZipFile, path: str, budget) -> Dict[str, Tuple[str, bool]]:
    """Relationship id -> (target, is an outside link)."""
    if path not in z.namelist():
        return {}
    out = {}
    for m in re.finditer(r"<Relationship\b([^>]*)/?>", _zip_read(z, path, budget)):
        a = dict(re.findall(r'(\w+)="([^"]*)"', m.group(1)))
        if "Id" in a:
            out[a["Id"]] = (html.unescape(a.get("Target", "")), a.get("TargetMode") == "External")
    return out


def _outside(rels: Dict[str, Tuple[str, bool]]) -> List[str]:
    return [t for t, ext in rels.values() if ext and re.match(r"https?://", t, re.I)]


# ---------------------------------------------------------------- plain text, CSV, JSON
def _read_text(data: bytes, name: str) -> Doc:
    t = decode(data)
    return Doc(t, kind="text", links=links_in(t))


def _read_csv(data: bytes, name: str) -> Doc:
    t = decode(data)
    sample = t[:20000]
    delim = "\t" if name.lower().endswith(".tsv") else None
    if delim is None:
        try:
            delim = csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
        except csv.Error:
            delim = ","
    rows, truncated = [], False
    for i, r in enumerate(csv.reader(io.StringIO(t), delimiter=delim)):
        if i > MAX_ROWS:
            truncated = True
            break
        rows.append(r)
    table = md_table(rows)
    note = f"\n\n*Only the first {MAX_ROWS} rows are shown.*" if truncated else ""
    return Doc(table + note, kind="table", links=links_in(t), tables=1 if table else 0, truncated=truncated)


def _records(v):
    """A JSON value that is a list of objects (directly, or the biggest such list one level down)."""
    if isinstance(v, list) and v and all(isinstance(x, dict) for x in v[:50]):
        return v
    if isinstance(v, dict):
        best = None
        for x in v.values():
            if isinstance(x, list) and x and all(isinstance(y, dict) for y in x[:50]) and (best is None or len(x) > len(best)):
                best = x
        return best
    return None


def _read_json(data: bytes, name: str) -> Doc:
    t = decode(data)
    try:
        v = json.loads(t)
    except ValueError:
        return Doc("```\n" + t[:MAX_OUT] + "\n```", kind="text", links=links_in(t))
    recs = _records(v)
    if recs:
        cols: List[str] = []
        for r in recs[:200]:
            for k in r:
                if k not in cols and len(cols) < MAX_COLS:
                    cols.append(k)
        flat = lambda x: json.dumps(x, ensure_ascii=False) if isinstance(x, (dict, list)) else x
        rows = [[flat(r.get(c)) for c in cols] for r in recs[:MAX_ROWS]]
        note = f"\n\n*Only the first {MAX_ROWS} of {len(recs)} records are shown.*" if len(recs) > MAX_ROWS else ""
        return Doc(md_table(rows, cols) + note, kind="table", links=links_in(t), tables=1, truncated=bool(note))
    pretty = json.dumps(v, ensure_ascii=False, indent=2)
    return Doc("```json\n" + pretty[:MAX_OUT] + "\n```", kind="text", links=links_in(t), truncated=len(pretty) > MAX_OUT)


# ---------------------------------------------------------------- SQLite (read-only, our own SELECT only)
def _read_sqlite(data: bytes, name: str, path: Optional[Path] = None) -> Doc:
    from .sqlsafe import open_readonly, quote_ident
    if not data.startswith(b"SQLite format 3\x00"):
        raise Unreadable("This isn't an SQLite database.")
    tmp = None
    if path is None:                   # bytes only (picked or shared file): a private temporary copy
        fd, tmp = tempfile.mkstemp(suffix=".db")
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        path = Path(tmp)
    parts, links, n = [], [], 0
    try:
        c = open_readonly(path)
        try:
            names = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view') "
                                              "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY name LIMIT ?", (MAX_TABLES,))]
            for tname in names:
                try:
                    cur = c.execute(f"SELECT * FROM {quote_ident(tname)} LIMIT ?", (MAX_ROWS + 1,))  # noqa: sql (quoted name)
                    cols = [d[0] for d in cur.description or []]
                    rows = [[(f"<{len(v)} bytes>" if isinstance(v, (bytes, bytearray)) else v) for v in r] for r in cur.fetchall()]
                except sqlite3.DatabaseError:
                    continue
                more = len(rows) > MAX_ROWS
                body = md_table(rows[:MAX_ROWS], cols) or "*(empty)*"
                parts.append(f"## {tname}\n\n{body}" + (f"\n\n*Only the first {MAX_ROWS} rows are shown.*" if more else ""))
                n += 1
                links += links_in(body)
        finally:
            c.close()
    except sqlite3.DatabaseError:
        raise Unreadable("The database couldn't be read.")
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return Doc("\n\n".join(parts) or "*This database has no tables.*", kind="database", links=links[:MAX_LINKS], tables=n)


# ---------------------------------------------------------------- Word (.docx)
def _docx_par(p: str, rels) -> str:
    style = re.search(r'<w:pStyle w:val="([^"]+)"', p)
    out = []
    for m in re.finditer(r'<w:hyperlink\b([^>]*)>(.*?)</w:hyperlink>|<w:t(?:\s[^>]*)?>(.*?)</w:t>|<w:tab/>|<w:br/>', p, re.S):
        if m.group(2) is not None:
            txt = "".join(html.unescape(x) for x in re.findall(r"<w:t(?:\s[^>]*)?>(.*?)</w:t>", m.group(2), re.S))
            rid = re.search(r'r:id="([^"]+)"', m.group(1) or "")
            target = rels.get(rid.group(1), ("", False))[0] if rid else ""
            out.append(f"[{txt}]({target})" if target.startswith(("http://", "https://")) and txt else txt)
        elif m.group(3) is not None:
            out.append(html.unescape(m.group(3)))
        else:
            out.append(" ")
    text = "".join(out).strip()
    if not text:
        return ""
    h = re.match(r"(?i)heading\s*(\d)|title", style.group(1)) if style else None
    if h:
        return "#" * min(6, int(h.group(1) or 1) + (1 if h.group(1) else 0)) + " " + text
    if style and re.match(r"(?i)list", style.group(1)) or "<w:numPr>" in p:
        return "- " + text
    return text


def _read_docx(data: bytes, name: str) -> Doc:
    budget = [MAX_ZIP_TOTAL]
    with _zip(data) as z:
        if "word/document.xml" not in z.namelist():
            raise Unreadable("This Word file has no text.")
        xml = _zip_read(z, "word/document.xml", budget)
        rels = _rels(z, "word/_rels/document.xml.rels", budget)
    body = xml.split("<w:body>", 1)[-1]
    parts, tables = [], 0
    for m in re.finditer(r"<w:tbl>(.*?)</w:tbl>|<w:p\b[^>]*?(?:/>|>(.*?)</w:p>)", body, re.S):
        if m.group(1) is not None:
            rows = [[_x(c) for c in re.findall(r"<w:tc>(.*?)</w:tc>", row, re.S)]
                    for row in re.findall(r"<w:tr\b[^>]*>(.*?)</w:tr>", m.group(1), re.S)]
            t = md_table(rows)
            if t:
                parts.append(t)
                tables += 1
        elif m.group(2):
            line = _docx_par(m.group(2), rels)
            if line:
                parts.append(line)
    text = "\n\n".join(parts)
    return Doc(text, kind="document", links=(_outside(rels) + links_in(text))[:MAX_LINKS], tables=tables)


# ---------------------------------------------------------------- Excel (.xlsx)
# Cells are shown the way Excel shows them, as far as a plain reader can: dates and times from their date
# formats (Excel stores them as day numbers), percentages, fixed decimals, thousands separators and
# currency/unit text from the cell's number format; other numbers without float noise (0.1+0.2 = 0.3).
def _col(ref: str) -> int:
    n = 0
    for ch in re.match(r"[A-Z]*", ref).group(0):
        n = n * 26 + ord(ch) - 64
    return max(0, n - 1)


_BUILTIN_FMT = {1: "0", 2: "0.00", 3: "#,##0", 4: "#,##0.00", 9: "0%", 10: "0.00%", 11: "0.00E+00",
                14: "yyyy-mm-dd", 15: "d-mmm-yy", 16: "d-mmm", 17: "mmm-yy", 18: "h:mm AM/PM", 19: "h:mm:ss AM/PM",
                20: "h:mm", 21: "h:mm:ss", 22: "yyyy-mm-dd h:mm", 37: "#,##0", 38: "#,##0", 39: "#,##0.00",
                40: "#,##0.00", 45: "mm:ss", 46: "[h]:mm:ss", 47: "mm:ss.0", 48: "##0.0E+0", 49: "@"}


def _number(x: float) -> str:
    if x == int(x) and abs(x) < 1e15:
        return str(int(x))
    out = f"{x:.15g}"
    if "e" in out and 1e-6 <= abs(x) < 1e15:
        out = f"{x:.12f}".rstrip("0").rstrip(".")
    return out


def _excel_styles(styles_xml: str) -> List[str]:
    """Number format code for each cell style index (the s="" of a cell)."""
    custom = {int(i): html.unescape(c) for i, c in re.findall(r'<numFmt\b[^>]*numFmtId="(\d+)"[^>]*formatCode="([^"]*)"', styles_xml)}
    custom.update({int(i): html.unescape(c) for c, i in re.findall(r'<numFmt\b[^>]*formatCode="([^"]*)"[^>]*numFmtId="(\d+)"', styles_xml)})
    m = re.search(r"<cellXfs\b[^>]*>(.*?)</cellXfs>", styles_xml, re.S)
    out = []
    for xf in re.findall(r"<xf\b([^>]*)", m.group(1) if m else ""):
        fid = re.search(r'numFmtId="(\d+)"', xf)
        n = int(fid.group(1)) if fid else 0
        out.append(custom.get(n) or _BUILTIN_FMT.get(n, "General"))
    return out


def _fmt_clean(code: str) -> str:
    """The first section of a format, without colours, conditions, quoted text, escapes and padding."""
    code = code.split(";")[0]
    code = re.sub(r'"[^"]*"|\\.|_.|\*.', "", code)
    return re.sub(r"\[[^\]]*\]", lambda m: m.group(0) if re.match(r"\[[hms]+\]$", m.group(0), re.I) else "", code)


def _is_date_fmt(code: str) -> bool:
    return bool(re.search(r"[dmyhs]", _fmt_clean(code).lower().replace("general", "")))


def _excel_date(x: float, code: str, base1904: bool) -> str:
    import datetime as _dt
    c0 = _fmt_clean(code).lower()
    if re.search(r"\[h+\]", c0):                           # durations: [h]:mm(:ss), no calendar involved
        total = round(x * 86400)
        return f"{total // 3600}:{total % 3600 // 60:02d}" + (f":{total % 60:02d}" if "s" in c0 else "")
    try:
        base = _dt.datetime(1904, 1, 1) if base1904 else _dt.datetime(1899, 12, 30)
        if not base1904 and x < 61:
            x += 1                          # Excel's made-up 29 Feb 1900
        d = base + _dt.timedelta(days=x)
    except (OverflowError, ValueError):
        return _number(x)
    c = _fmt_clean(code).lower()
    has_date = bool(re.search(r"[dy]", c)) or bool(re.search(r"m{3,}", c)) or (("m" in c) and not re.search(r"[hs]", c))
    has_time = bool(re.search(r"[hs]", c))
    secs = "s" in c
    t = d.strftime("%H:%M:%S" if secs else "%H:%M")
    if has_date and has_time:
        return d.strftime("%Y-%m-%d ") + t
    if has_time:
        return t
    if "y" not in c and "d" in c:                              # day and month only
        return d.strftime("%d %b")
    if "d" not in c:                                           # month and year
        return d.strftime("%b %Y")
    return d.strftime("%Y-%m-%d")


def _excel_value(raw: str, code: str, base1904: bool) -> str:
    try:
        x = float(raw)
    except ValueError:
        return raw
    if not code or code in ("General", "@"):
        return _number(x)
    if _is_date_fmt(code):
        return _excel_date(x, code, base1904)
    first = code.split(";")
    sect = first[1] if x < 0 and len(first) > 1 and first[1].strip() else first[0]
    neg = x < 0 and sect is not first[0]
    lit = re.findall(r'"([^"]*)"|\[\$([^\]-]*)[^\]]*\]|\\(.)', sect)
    prefix_suffix = sect
    clean = _fmt_clean(sect)
    if re.search(r"E[+-]", clean, re.I):
        dec = len((re.search(r"\.(0+)", clean) or [None, ""])[1])
        return f"{x:.{dec}E}"
    pct = "%" in clean
    v = abs(x) if neg else x
    if pct:
        v *= 100
    dec_m = re.search(r"\.([0#?]+)", clean)
    most = len(dec_m.group(1)) if dec_m else 0                       # 0.0# = at least 1, at most 2 decimals
    least = len(dec_m.group(1).rstrip("#?")) if dec_m else 0
    out = f"{v:,.{most}f}" if "," in clean.split(".")[0] else f"{v:.{most}f}"
    if most > least:
        whole, _, frac = out.partition(".")
        frac = frac[:least] + frac[least:].rstrip("0")
        out = whole + ("." + frac if frac else "")
    sym = "".join(a or b or c for a, b, c in lit).strip()
    if sym:
        before = prefix_suffix.find("0") > 0 and (prefix_suffix.find('"') < prefix_suffix.find("0") or prefix_suffix.find("[$") != -1 and prefix_suffix.find("[$") < prefix_suffix.find("0"))
        out = f"{sym} {out}" if before else f"{out} {sym}"
    if pct:
        out += "%"
    if neg:
        out = f"({out})" if "(" in sect else "-" + out
    return out


def _read_xlsx(data: bytes, name: str) -> Doc:
    budget = [MAX_ZIP_TOTAL]
    with _zip(data) as z:
        names = set(z.namelist())
        shared = []
        if "xl/sharedStrings.xml" in names:
            sx = _zip_read(z, "xl/sharedStrings.xml", budget)
            # <si/> (empty) counts too; phonetic guides (<rPh>) aren't part of the text
            for si in re.finditer(r"<si\s*/>|<si\b[^>]*>(.*?)</si>", sx, re.S):
                body = re.sub(r"<rPh\b.*?</rPh>", "", si.group(1) or "", flags=re.S)
                shared.append("".join(html.unescape(t) for t in re.findall(r"<t(?:\s[^>]*)?>(.*?)</t>", body, re.S)))
        wb = _zip_read(z, "xl/workbook.xml", budget) if "xl/workbook.xml" in names else ""
        base1904 = bool(re.search(r'date1904="(1|true)"', wb))
        fmts = _excel_styles(_zip_read(z, "xl/styles.xml", budget)) if "xl/styles.xml" in names else []
        wrels = _rels(z, "xl/_rels/workbook.xml.rels", budget)
        sheets = []
        for m in re.finditer(r"<sheet\b([^>]*)/?>", wb):
            a = dict(re.findall(r'([\w:]+)="([^"]*)"', m.group(1)))
            if a.get("state") in ("hidden", "veryHidden"):
                continue
            target = wrels.get(a.get("r:id", ""), ("", False))[0]
            path = target.lstrip("/") if target.startswith("/") else "xl/" + target
            if path in names:
                sheets.append((html.unescape(a.get("name", "Sheet")), path))
        if not sheets:
            sheets = [(Path(n).stem, n) for n in sorted(names) if re.match(r"xl/worksheets/sheet\d+\.xml$", n)]
        parts, links, n = [], [], 0
        for sname, path in sheets[:MAX_TABLES]:
            xml = _zip_read(z, path, budget)
            rows: Dict[int, Dict[int, str]] = {}
            truncated = False
            for row in re.finditer(r"<row\b([^>]*?)(?:/>|>(.*?)</row>)", xml, re.S):
                rn = re.search(r'\br="(\d+)"', row.group(1))
                r_i = int(rn.group(1)) - 1 if rn else (max(rows) + 1 if rows else 0)
                if len(rows) >= MAX_ROWS:
                    truncated = True
                    break
                cells: Dict[int, str] = {}
                for c in re.finditer(r"<c\b([^>]*?)(?:/>|>(.*?)</c>)", row.group(2) or "", re.S):
                    a = dict(re.findall(r'(\w+)="([^"]*)"', c.group(1)))
                    inner = c.group(2) or ""
                    v = re.search(r"<v>(.*?)</v>", inner, re.S)
                    typ = a.get("t", "")
                    if typ == "s" and v:
                        try:
                            val = shared[int(v.group(1))]
                        except (ValueError, IndexError):
                            val = ""
                    elif typ == "inlineStr":
                        val = _x(inner)
                    elif typ == "b" and v:
                        val = "TRUE" if v.group(1) == "1" else "FALSE"
                    elif typ in ("str", "e") and v:
                        val = html.unescape(v.group(1))
                    elif v and v.group(1):
                        try:
                            code = fmts[int(a.get("s", "0"))] if fmts else "General"
                        except (ValueError, IndexError):
                            code = "General"
                        val = _excel_value(html.unescape(v.group(1)), code, base1904)
                    else:
                        f = re.search(r"<f\b[^>]*>(.*?)</f>", inner, re.S)
                        val = "=" + html.unescape(f.group(1)) if f else ""
                    col = _col(a.get("r", "")) if a.get("r") else len(cells)
                    if col < MAX_COLS and val != "":
                        cells[col] = val
                if cells:
                    rows[r_i] = cells
            # merged cells: the value shows in the first cell only (as in Excel); nothing to copy
            srels = _rels(z, path.rsplit("/", 1)[0] + "/_rels/" + path.rsplit("/", 1)[1] + ".rels", budget)
            links += _outside(srels)
            if rows:
                width = max(max(c) for c in rows.values()) + 1
                first_col = min(min(c) for c in rows.values())        # drop leading empty columns
                grid = [[rows[r].get(k, "") for k in range(first_col, width)] for r in sorted(rows)]
            else:
                grid = []
            table = sheet_md(grid)
            if table:
                parts.append(f"## {sname}\n\n{table}" + (f"\n\n*Only the first {MAX_ROWS} rows are shown.*" if truncated else ""))
                n += 1
    text = "\n\n".join(parts) or "*This workbook is empty.*"
    return Doc(text, kind="table", links=(links + links_in(text))[:MAX_LINKS], tables=n)


# ---------------------------------------------------------------- PowerPoint (.pptx)
def _paras(xml: str) -> List[str]:
    return [t for t in (_x(re.sub(r"<a:br/>", " ", p)).strip() for p in re.findall(r"<a:p>(.*?)</a:p>", xml, re.S)) if t]


def _read_pptx(data: bytes, name: str) -> Doc:
    budget = [MAX_ZIP_TOTAL]
    with _zip(data) as z:
        names = set(z.namelist())
        slides = sorted((n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)), key=lambda s: int(re.search(r"(\d+)", s.rsplit("/", 1)[1]).group(1)))
        parts, links = [], []
        for i, s in enumerate(slides[:MAX_SLIDES], 1):
            sx = _zip_read(z, s, budget)
            # tables on a slide become real tables (their cells used to come out as a list of bullets)
            tables = []
            for tb in re.findall(r"<a:tbl>(.*?)</a:tbl>", sx, re.S):
                grid = [[" ".join(_paras(tc)) for tc in re.findall(r"<a:tc\b[^>]*>(.*?)</a:tc>", tr, re.S)]
                        for tr in re.findall(r"<a:tr\b[^>]*>(.*?)</a:tr>", tb, re.S)]
                t = md_table(grid)
                if t:
                    tables.append(t)
            paras = _paras(re.sub(r"<a:tbl>.*?</a:tbl>", "", sx, flags=re.S))
            num = re.search(r"(\d+)", s.rsplit("/", 1)[1]).group(1)
            note_path = f"ppt/notesSlides/notesSlide{num}.xml"
            notes = [p for p in _paras(_zip_read(z, note_path, budget)) if not p.isdigit()] if note_path in names else []
            links += _outside(_rels(z, f"ppt/slides/_rels/slide{num}.xml.rels", budget))
            if not paras and not notes and not tables:
                continue
            head = paras[0] if paras else f"Slide {i}"
            block = [f"## {i}. {head}"] + [f"- {p}" for p in paras[1:]] + ["\n" + t + "\n" for t in tables]
            if notes:
                block.append("*Notes:* " + " ".join(notes))
            parts.append("\n".join(block))
    text = "\n\n".join(parts) or "*This presentation has no text.*"
    return Doc(text, kind="slides", links=(links + links_in(text))[:MAX_LINKS])


# ---------------------------------------------------------------- OpenDocument (.odt, .ods, .odp)
def _odf_grid(table_xml: str) -> List[List[str]]:
    grid = []
    for row in re.findall(r"<table:table-row\b[^>]*>(.*?)</table:table-row>", table_xml, re.S)[:MAX_ROWS]:
        cells: List[str] = []
        for c in re.finditer(r"<table:(?:covered-)?table-cell\b([^>]*?)(?:/>|>(.*?)</table:(?:covered-)?table-cell>)", row, re.S):
            rep = re.search(r'number-columns-repeated="(\d+)"', c.group(1))
            val = " ".join(_x(p) for p in re.findall(r"<text:p\b[^>]*>(.*?)</text:p>", c.group(2) or "", re.S))
            cells += [val] * min(int(rep.group(1)) if rep else 1, MAX_COLS)
            if len(cells) >= MAX_COLS:
                break
        while cells and not cells[-1]:
            cells.pop()
        if cells:
            grid.append(cells)
    return grid


def _read_odf(data: bytes, name: str) -> Doc:
    budget = [MAX_ZIP_TOTAL]
    with _zip(data) as z:
        if "content.xml" not in z.namelist():
            raise Unreadable("This file has no text.")
        xml = _zip_read(z, "content.xml", budget)
    ext = Path(name).suffix.lower()
    links = [html.unescape(u) for u in re.findall(r'xlink:href="(https?://[^"]+)"', xml)]
    if ext == ".ods":
        parts, n = [], 0
        for m in re.finditer(r'<table:table\b([^>]*)>(.*?)</table:table>', xml, re.S):
            tname = html.unescape((re.search(r'table:name="([^"]*)"', m.group(1)) or [None, "Sheet"])[1])
            t = sheet_md(_odf_grid(m.group(2)))
            if t:
                parts.append(f"## {tname}\n\n{t}")
                n += 1
            if n >= MAX_TABLES:
                break
        text = "\n\n".join(parts) or "*This spreadsheet is empty.*"
        return Doc(text, kind="table", links=(links + links_in(text))[:MAX_LINKS], tables=n)
    if ext == ".odp":
        parts = []
        txt = lambda s: [t for t in (_x(p).strip() for p in re.findall(r"<text:(?:p|h)\b[^>]*>(.*?)</text:(?:p|h)>", s, re.S))
                         if t and t not in ("<number>", "<date/time>", "<footer>", "<header>")]
        for i, page in enumerate(re.findall(r"<draw:page\b[^>]*>(.*?)</draw:page>", xml, re.S)[:MAX_SLIDES], 1):
            notes = " ".join(txt(" ".join(re.findall(r"<presentation:notes\b[^>]*>(.*?)</presentation:notes>", page, re.S))))
            paras = txt(re.sub(r"<presentation:notes\b.*?</presentation:notes>", "", page, flags=re.S))
            if paras or notes:
                block = [f"## {i}. {paras[0] if paras else f'Slide {i}'}"] + [f"- {p}" for p in paras[1:]]
                if notes:
                    block.append("*Notes:* " + notes)
                parts.append("\n".join(block))
        text = "\n\n".join(parts) or "*This presentation has no text.*"
        return Doc(text, kind="slides", links=(links + links_in(text))[:MAX_LINKS])
    parts, tables = [], 0
    for m in re.finditer(r'<table:table\b[^>]*>(.*?)</table:table>|<text:h\b([^>]*)>(.*?)</text:h>|<text:p\b[^>]*>(.*?)</text:p>', xml, re.S):
        if m.group(1) is not None:
            t = md_table(_odf_grid(m.group(1)))
            if t:
                parts.append(t)
                tables += 1
        elif m.group(3) is not None:
            lvl = re.search(r'outline-level="(\d)"', m.group(2))
            t = _x(m.group(3)).strip()
            if t:
                parts.append("#" * min(6, int(lvl.group(1)) + 1 if lvl else 2) + " " + t)
        else:
            t = _x(m.group(4)).strip()
            if t:
                parts.append(t)
    text = "\n\n".join(parts)
    return Doc(text, kind="document", links=(links + links_in(text))[:MAX_LINKS], tables=tables)


# ---------------------------------------------------------------- PDF, HTML, RTF
def _pdf_layout_md(page_text: str) -> Tuple[str, List[str], int]:
    """A page read with its layout kept: runs of lines that line up in short columns become tables, the rest
    plain text. Two-column prose (long cells) stays text."""
    lines = page_text.splitlines()
    out: List[str] = []
    tables: List[str] = []
    columns = 0                        # lines that look like two columns of prose
    i = 0
    split = lambda l: [c for c in re.split(r"\s{3,}", l.strip()) if c]
    while i < len(lines):
        cells = split(lines[i])
        if len(cells) >= 2:
            run = [cells]
            j = i + 1
            while j < len(lines) and len(split(lines[j])) >= 2:
                run.append(split(lines[j]))
                j += 1
            flat = [c for r in run for c in r]
            if len(run) >= 2 and max(len(c) for c in flat) <= 40 and sum(map(len, flat)) / len(flat) <= 25:
                width = max(len(r) for r in run)
                if sum(1 for r in run if len(r) == width) >= len(run) / 2:
                    tables.append(md_table([r + [""] * (width - len(r)) for r in run]))
                    out += ["", tables[-1], ""]
                    i = j
                    continue
            columns += sum(1 for r in run if max(map(len, r)) > 40)
        out.append(re.sub(r"\s{2,}", " ", lines[i].strip()))
        i += 1
    text = "\n".join(out)
    return re.sub(r"\n{3,}", "\n\n", text).strip(), tables, columns


def _read_pdf(data: bytes, name: str) -> Doc:
    from pypdf import PdfReader
    try:
        reader = PdfReader(io.BytesIO(data))
        pages, tables = [], 0
        for pg in reader.pages[:400]:
            plain = pg.extract_text() or ""
            try:                                  # layout mode keeps table columns lined up
                t, found, columns = _pdf_layout_md(pg.extract_text(extraction_mode="layout") or "")
            except Exception:
                t, found, columns = plain, [], 0
            if not found:
                t = plain                         # no tables: the plain reading order is better for prose
            elif columns > 3:                     # two-column prose: plain text, then the tables
                t = plain + "\n\n" + "\n\n".join(found)
            tables += len(found)
            if len(reader.pages) > 1:            # page boundaries, so answers can cite pages (hidden in Markdown)
                t = f"<!--page:{len(pages) + 1}-->\n\n" + t
            pages.append(t)
        text = "\n\n".join(pages)
    except Exception:
        raise Unreadable("The PDF couldn't be read.")
    return Doc(text, kind="document", links=links_in(text), tables=tables)


_INLINE = {"a", "abbr", "b", "bdi", "bdo", "cite", "code", "data", "dfn", "em", "font", "i", "kbd", "label", "mark",
           "q", "s", "samp", "small", "span", "strong", "sub", "sup", "time", "u", "var", "wbr", "del", "ins", "tt", "big", "nobr"}
_SKIP_TAGS = {"img", "svg", "canvas", "video", "audio", "map", "button", "input", "select", "textarea", "form", "nav",
              "script", "style", "noscript", "template", "iframe", "object"}


def _html_md(node) -> str:
    """HTML to Markdown, keeping what a reader needs: headings, paragraphs, lists (nested), tables, quotes, code."""
    from bs4 import NavigableString, Tag, Comment
    blocks: List[str] = []
    norm = lambda t: re.sub(r"\s+", " ", t).strip()

    def text_of(el) -> str:
        return norm(el.get_text(" ", strip=True))

    def list_lines(el, depth: int) -> List[str]:
        lines = []
        for n, li in enumerate(el.find_all("li", recursive=False), 1):
            subs = [x for x in li.find_all(["ul", "ol"]) if x.find_parent("li") is li]
            own = "".join(str(x) if isinstance(x, NavigableString) else (x.get_text(" ") if x not in subs and not any(x in s.parents for s in subs) and x.name not in ("ul", "ol") else "")
                          for x in li.children)
            t = norm(own)
            if t:
                lines.append("  " * depth + (f"{n}. " if el.name == "ol" else "- ") + t)
            for x in subs:
                lines += list_lines(x, depth + 1)
        return lines

    def table_md(el) -> str:
        rows = []
        for tr in el.find_all("tr"):
            if tr.find_parent("table") is not el:
                continue
            row = []
            for c in tr.find_all(["th", "td"], recursive=False):
                row.append(text_of(c))
                span = str(c.get("colspan") or "1")
                row += [""] * (min(int(span), MAX_COLS) - 1 if span.isdigit() else 0)
            rows.append(row)
        return md_table(rows[:MAX_ROWS])

    def walk(el):
        buf: List[str] = []

        def flush():
            t = norm("".join(buf))
            buf.clear()
            if t:
                blocks.append(t)
        for ch in el.children:
            if isinstance(ch, Comment):
                continue
            if isinstance(ch, NavigableString):
                buf.append(str(ch))
                continue
            if not isinstance(ch, Tag):
                continue
            tag = ch.name.lower()
            if tag in _SKIP_TAGS:
                continue
            if tag in _INLINE:
                buf.append(ch.get_text())
                continue
            if tag == "br":
                flush()
                continue
            flush()
            if re.fullmatch(r"h[1-6]", tag):
                t = text_of(ch)
                if t:
                    blocks.append("#" * int(tag[1]) + " " + t)
            elif tag in ("ul", "ol"):
                lines = list_lines(ch, 0)
                if lines:
                    blocks.append("\n".join(lines))
            elif tag == "table":
                t = table_md(ch)
                if t:
                    blocks.append(t)
            elif tag == "pre":
                t = ch.get_text()
                if t.strip():
                    blocks.append("```\n" + t.strip("\n").replace("```", "ˋˋˋ") + "\n```")
            elif tag == "blockquote":
                t = text_of(ch)
                if t:
                    blocks.append("> " + t)
            elif tag == "hr":
                blocks.append("---")
            else:                                  # p, div, section, article, li outside lists, figure, ...
                walk(ch)
        flush()
    walk(node)
    return "\n\n".join(blocks)


def _read_html(data: bytes, name: str) -> Doc:
    from bs4 import BeautifulSoup
    t = decode(data)
    try:
        soup = BeautifulSoup(t, "lxml")
    except Exception:
        soup = BeautifulSoup(t, "html.parser")
    for x in soup(["script", "style", "noscript", "template", "iframe", "object", "head"]):
        if x.name != "head":
            x.decompose()
    links = [a["href"] for a in soup.find_all("a", href=True) if re.match(r"https?://", a["href"], re.I)][:MAX_LINKS]
    title = soup.title.get_text(strip=True) if soup.title else ""
    if soup.head:
        soup.head.decompose()
    body = soup.body or soup
    text = _html_md(body)
    tables = text.count("\n|---")
    return Doc(text, title=title, kind="document", links=links, tables=tables)


def _read_rtf(data: bytes, name: str) -> Doc:
    t = decode(data)
    t = re.sub(r"\{\\\*[^{}]*\}", "", t)                          # ignorable destinations
    t = re.sub(r"\{\\(?:fonttbl|colortbl|stylesheet|info|pict)[^{}]*(?:\{[^{}]*\}[^{}]*)*\}", "", t)
    t = re.sub(r"\\'([0-9a-f]{2})", lambda m: bytes([int(m.group(1), 16)]).decode("cp1252", "replace"), t)
    t = re.sub(r"\\u(-?\d+)\??", lambda m: chr(int(m.group(1)) % 65536), t)
    t = re.sub(r"\\(?:par|line)\b ?", "\n", t)
    t = re.sub(r"\\[a-z]+-?\d* ?|[{}]", "", t)
    t = re.sub(r"\n{3,}", "\n\n", t).strip()
    return Doc(t, kind="document", links=links_in(t))


# ---------------------------------------------------------------- registry
READERS: Dict[str, Callable[[bytes, str], Doc]] = {
    **{e: _read_text for e in (".md", ".markdown", ".txt", ".text", ".rst", ".org", ".tex", ".log")},
    ".csv": _read_csv, ".tsv": _read_csv,
    ".json": _read_json,
    ".db": _read_sqlite, ".sqlite": _read_sqlite, ".sqlite3": _read_sqlite,
    ".docx": _read_docx, ".xlsx": _read_xlsx, ".xlsm": _read_xlsx, ".pptx": _read_pptx,
    ".odt": _read_odf, ".ods": _read_odf, ".odp": _read_odf,
    ".pdf": _read_pdf, ".html": _read_html, ".htm": _read_html, ".rtf": _read_rtf,
}
# older binary Office formats: no pure-Python reader; say so plainly instead of showing garbage
LEGACY = {".doc": ".docx", ".xls": ".xlsx", ".ppt": ".pptx"}
DATA_TYPES = {".csv", ".tsv", ".json", ".db", ".sqlite", ".sqlite3", ".xlsx", ".xlsm", ".ods"}
DOCUMENT_TYPES = {".docx", ".pptx", ".odt", ".odp", ".pdf", ".rtf"}


def supported(name: str) -> bool:
    return Path(name).suffix.lower() in READERS


def read(name: str, data: bytes, path: Optional[Path] = None) -> Doc:
    """Reads a file's bytes (path given for SQLite files on disk, so they aren't copied)."""
    ext = Path(name).suffix.lower()
    if ext in LEGACY:
        raise Unreadable(f"Older {ext} files can't be read. Save it as {LEGACY[ext]} and try again.")
    fn = READERS.get(ext)
    if not fn:
        raise Unreadable(f"AIRAG can't read {ext or 'these'} files.")
    try:
        doc = _read_sqlite(data, name, path) if fn is _read_sqlite else fn(data, name)
    except (Unreadable, MemoryError):
        raise
    except (zipfile.BadZipFile, KeyError, ValueError, UnicodeError) as e:
        raise Unreadable("The file is damaged or isn't the type its name says.") from e
    doc.links = list(dict.fromkeys(doc.links))[:MAX_LINKS]
    if len(doc.text) > MAX_OUT:
        doc.text, doc.truncated = doc.text[:MAX_OUT], True
    doc.title = doc.title or Path(name).stem
    return doc


def read_path(p: Path, max_bytes: int) -> Doc:
    if p.stat().st_size > max_bytes:
        raise Unreadable("The file is too big.")
    ext = p.suffix.lower()
    if ext in (".db", ".sqlite", ".sqlite3"):
        with open(p, "rb") as f:
            head = f.read(16)
        return read(p.name, head, p)
    return read(p.name, p.read_bytes())
