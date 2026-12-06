"""Files AIRAG opens on its own: tables and formatting come out the way the file shows them."""
import datetime as dt
import io
import shutil
import subprocess

import pytest


def _xlsx(build) -> bytes:
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    build(wb.active)
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


def test_xlsx_dates_numbers_and_formats():
    from airag import filereaders

    def build(ws):
        ws.append(["Name", "Date", "Amount", "Share", "Note"])
        ws.append(["A", dt.date(2026, 3, 14), 1234.5, 0.25, "a | b"])
        ws.append(["B", dt.datetime(2026, 1, 2, 13, 30), 0.1 + 0.2, -0.075, None])
        ws["B2"].number_format = "dd.mm.yyyy"
        ws["C2"].number_format = '#,##0.00 "kr"'
        ws["D2"].number_format = "0%"
        ws["D3"].number_format = "0.0%"
        ws["B3"].number_format = "yyyy-mm-dd hh:mm"
        ws["E5"] = 5
        ws["E5"].number_format = "[h]:mm"
    t = filereaders.read("x.xlsx", _xlsx(build)).text
    assert "| A | 2026-03-14 | 1,234.50 kr | 25% | a \\| b |" in t
    assert "| B | 2026-01-02 13:30 | 0.3 | -7.5% |" in t
    assert "120:00" in t                                       # 5 days as a duration


def test_xlsx_empty_shared_strings_keep_their_place():
    from airag import filereaders
    import zipfile
    raw = _xlsx(lambda ws: (ws.append(["", "x"]), ws.append(["y", "z"])))
    z = zipfile.ZipFile(io.BytesIO(raw))
    files = {n: z.read(n) for n in z.namelist()}
    files["xl/sharedStrings.xml"] = (b'<?xml version="1.0"?><sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                                     b'<si/><si><t>x</t></si><si><t>y</t><rPh><t>PHONETIC</t></rPh></si><si><t>z</t></si></sst>')
    sheet = files["xl/worksheets/sheet1.xml"].decode()
    import re
    sheet = re.sub(r'<c r="B1"[^>]*>.*?</c>', '<c r="B1" t="s"><v>1</v></c>', sheet, flags=re.S)
    sheet = re.sub(r'<c r="A2"[^>]*>.*?</c>', '<c r="A2" t="s"><v>2</v></c>', sheet, flags=re.S)
    sheet = re.sub(r'<c r="B2"[^>]*>.*?</c>', '<c r="B2" t="s"><v>3</v></c>', sheet, flags=re.S)
    files["xl/worksheets/sheet1.xml"] = sheet.encode()
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as w:
        for n, d in files.items():
            w.writestr(n, d)
    t = filereaders.read("x.xlsx", out.getvalue()).text
    assert "| y | z |" in t and "PHONETIC" not in t


def test_html_keeps_structure():
    from airag import filereaders
    h = b"""<html><head><title>T</title><script>alert(1)</script></head><body><h2>Title</h2><p>One <b>bold</b>.</p>
      <ul><li>Top<ul><li>Child</li></ul></li></ul><table><tr><th>a</th><th>b</th></tr><tr><td>1</td><td>2|3</td></tr></table></body></html>"""
    t = filereaders.read("a.html", h).text
    assert "## Title" in t and "One bold." in t and "- Top\n  - Child" in t and "| 1 | 2\\|3 |" in t and "alert" not in t


def test_pptx_table_is_a_table():
    pptx = pytest.importorskip("pptx")
    from pptx.util import Inches
    from airag import filereaders
    p = pptx.Presentation()
    s = p.slides.add_slide(p.slide_layouts[5])
    s.shapes.title.text = "Numbers"
    tb = s.shapes.add_table(2, 2, Inches(1), Inches(2), Inches(4), Inches(1)).table
    for (r, c), v in {(0, 0): "k", (0, 1): "v", (1, 0): "speed", (1, 1): "9"}.items():
        tb.cell(r, c).text = v
    b = io.BytesIO()
    p.save(b)
    t = filereaders.read("x.pptx", b.getvalue()).text
    assert "| k | v |" in t and "| speed | 9 |" in t and "- speed" not in t


def test_pdf_table_and_two_column_prose():
    pytest.importorskip("reportlab")
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import BaseDocTemplate, Frame, PageTemplate, Paragraph, SimpleDocTemplate, Table
    from airag import filereaders
    st = getSampleStyleSheet()
    b = io.BytesIO()
    SimpleDocTemplate(b, pagesize=A4).build([Paragraph("Intro text.", st["Normal"]), Table([["Col A", "Col B"], ["1", "2"], ["3", "4"]])])
    t = filereaders.read("x.pdf", b.getvalue()).text
    assert "| Col A | Col B |" in t and "| 3 | 4 |" in t
    b2 = io.BytesIO()
    W, H = A4
    doc = BaseDocTemplate(b2, pagesize=A4)
    doc.addPageTemplates([PageTemplate(frames=[Frame(40, 40, (W - 100) / 2, H - 80), Frame(60 + (W - 100) / 2, 40, (W - 100) / 2, H - 80)])])
    txt = " ".join(["Moose are the largest members of the deer family and live in boreal forests."] * 40)
    doc.build([Paragraph(txt, st["Normal"]), Paragraph(txt.replace("Moose", "Elk"), st["Normal"])])
    d = filereaders.read("y.pdf", b2.getvalue())
    assert d.tables == 0 and "|" not in d.text


def test_txt_keeps_lines_and_is_not_markdown():
    from airag.openfile import plain_text_md
    md = plain_text_md("Shopping\n1. eggs\n- milk\n*not bold*")
    assert md.splitlines()[0].endswith("  ") and "1\\." in md and "\\-" in md and "\\*not bold\\*" in md


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_markdown_renderer_escapes_and_breaks(tmp_path):
    from pathlib import Path
    js = Path(__file__).resolve().parents[1] / "web" / "js" / "markdown.js"
    script = tmp_path / "t.mjs"
    script.write_text(f'import {{ render }} from "{js.as_uri()}";\n'
                      'console.log(render("| a | b |\\n|---|---|\\n| x \\\\| y | z |"));\n'
                      'console.log(render("one  \\ntwo \\\\*three\\\\* C:\\\\Users"));\n', encoding="utf-8")
    out = subprocess.run(["node", str(script)], capture_output=True, text=True, encoding="utf-8", timeout=30).stdout
    assert "<td>x | y</td><td>z</td>" in out
    assert "one<br>two *three* C:\\Users" in out


def test_sheet_title_rows_and_empty_columns():
    from airag.filereaders import sheet_md
    grid = [["Price list 2026", "", "", ""], ["", "", "", ""], ["Item", "", "Price", "Qty"], ["Tea", "", "3", "1"], ["Cake", None, "5", "2"]]
    md = sheet_md(grid)
    assert md.startswith("**Price list 2026**")
    lines = [l for l in md.splitlines() if l.startswith("|")]
    assert lines[0].count("|") == 4 and "Item" in lines[0] and "Price" in lines[0]   # the empty column is gone
    assert sheet_md([]) == "" and sheet_md([["", ""]]) == ""
