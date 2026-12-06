"""The PDF page reader: the original file is kept with its record, served only to AIRAG, and PDF.js is set up
without scripting, forms or network."""
import pytest
import re
from pathlib import Path

from tests import mock

mock.install(settings_patch=False)
WEB = Path(__file__).resolve().parents[1] / "web"


def _pdf() -> bytes:
    import io
    pytest.importorskip("reportlab")              # test-only (makes sample PDFs)
    from reportlab.pdfgen import canvas
    b = io.BytesIO()
    c = canvas.Canvas(b)
    c.drawString(72, 720, "Hello PDF https://example.org")
    c.save()
    return b.getvalue()


def test_open_pdf_keeps_original_and_serves_it():
    from fastapi.testclient import TestClient
    from airag import history, openfile
    from airag.main import app
    data = _pdf()
    rec = openfile.open_file("a.pdf", data=data)
    assert rec["pdf"] is True and history.pdf_path(rec["id"]).read_bytes() == data
    c = TestClient(app, base_url="http://127.0.0.1")
    c.get("/?k=" + __import__("airag.appctl", fromlist=["x"]).ui_key)
    r = c.get(f"/api/history/{rec['id']}/pdf")
    assert r.status_code == 200 and r.content == data and r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"] == "attachment"
    assert c.get("/api/history/../../etc/pdf").status_code in (404, 422)
    assert c.get("/api/history/nothere00000/pdf").status_code == 404
    history.delete(rec["id"])
    assert not history.pdf_path(rec["id"]).exists()                    # deleting the record deletes the copy


def test_not_a_pdf_is_not_kept_as_one():
    from airag import openfile
    rec = openfile.open_file("fake.txt", data=b"just text")
    assert not rec.get("pdf")


def test_reader_is_sandboxed_without_scripts_forms_or_network():
    js = (WEB / "js" / "pdfview.js").read_text(encoding="utf-8")
    assert 'sandbox="allow-scripts"' in js and "allow-same-origin" not in js
    csp = re.search(r'Content-Security-Policy" content="([^"]+)"', js).group(1)
    assert "default-src 'none'" in csp and "connect-src blob: data:" in csp and "'unsafe-eval'" not in csp.replace("wasm-unsafe-eval", "")
    assert "img-src blob: data:" in csp and "http" not in csp
    for opt in ("isEvalSupported: false", "enableXfa: false", "useSystemFonts: false"):
        assert opt in js
    assert "AnnotationLayer" not in js and "enableScripting" not in js        # no form/annotation layer, no PDF JS
    assert not (WEB / "vendor" / "pdfjs" / "wasm" / "quickjs-eval.wasm").exists()
    assert "e.source !== S.frame.contentWindow" in js or "e.source === S.frame.contentWindow" in js


def test_worker_rewrite_still_matches_the_bundled_build():
    w = (WEB / "vendor" / "pdfjs" / "pdf.worker.min.mjs").read_text(encoding="utf-8")
    assert re.search(r"export\s*\{\s*WorkerMessageHandler\s*\}\s*;?\s*$", w)
    assert "import.meta.url" in w and re.search(r"(^|[^.\w])import\s*[\w{*]", w[:200]) is None   # no static imports


def _pdf_pages(*texts) -> bytes:
    import io
    pytest.importorskip("reportlab")              # test-only (makes sample PDFs)
    from reportlab.pdfgen import canvas
    b = io.BytesIO()
    c = canvas.Canvas(b)
    for t in texts:
        if t:
            c.drawString(72, 720, t)
        else:
            c.rect(72, 600, 200, 100, fill=1)          # a "scanned" page: a picture, no text
        c.showPage()
    c.save()
    return b.getvalue()


def test_pdf_pages_are_marked_for_citations():
    from airag import filereaders
    d = filereaders.read("x.pdf", _pdf_pages("First page", "Second page"))
    assert "<!--page:1-->" in d.text and "<!--page:2-->" in d.text
    assert d.text.index("First page") < d.text.index("<!--page:2-->") < d.text.index("Second page")
    one = filereaders.read("y.pdf", _pdf_pages("Only page"))
    assert "<!--page:" not in one.text                    # a one-page PDF needs no marks


def test_followup_sees_page_headings():
    from airag import followup
    rec = {"article": "<!--page:1-->\n\nAlpha\n\n<!--page:2-->\n\nBeta"}
    text = followup.article_text(rec)
    assert "## p. 1" in text and "## p. 2" in text and "<!--" not in text


def test_ocr_text_goes_into_empty_pages_and_is_kept():
    from fastapi.testclient import TestClient
    from airag import history, openfile, versions
    from airag.main import app
    rec = openfile.open_file("scan.pdf", data=_pdf_pages("Typed page with plenty of its own text", None))
    rid = rec["id"]
    c = TestClient(app, base_url="http://127.0.0.1")
    c.get("/?k=" + __import__("airag.appctl", fromlist=["x"]).ui_key)
    words = [["Hello", 10, 20, 30, 12], ["world", 45, 20, 32, 12], ["bad", "x", 1, 1, 1], ["far", 1, 1, 1, 99999]]
    r = c.post(f"/api/history/{rid}/ocr", json={"pages": {"2": {"text": "Hello world <b>*x*</b>", "words": words},
                                                         "1": {"text": "Should not replace typed text", "words": []}}})
    assert r.status_code == 200
    md = r.json()["article"]
    assert "Typed page with plenty" in md and "Should not replace" not in md      # pages with their own text stay as they are
    assert "Hello world" in md and "<b>" not in md and r"\<b\>" in md  # recognized text is escaped plain text
    assert md.index("<!--page:2-->") < md.index("Hello world")
    assert history.get(rid)["article"] == md
    assert len(versions.listing(rid)["items"]) >= 1                     # the change can be undone
    got = c.get(f"/api/history/{rid}/ocr").json()["pages"]
    assert got["2"] == [["Hello", 10.0, 20.0, 30.0, 12.0], ["world", 45.0, 20.0, 32.0, 12.0]]   # bad boxes dropped
    assert c.post(f"/api/history/{rid}/ocr", json={"pages": "nope"}).status_code == 422
    assert c.post(f"/api/history/{rid}/ocr", json={"pages": {}}).status_code == 400
    assert c.get("/api/history/nothere00000/ocr").status_code == 404


def test_ocr_only_for_opened_files():
    from fastapi.testclient import TestClient
    from airag import history
    from airag.main import app
    rid = "abcdef123456"
    history.save({"id": rid, "query": "q", "article": "text", "outcome": "article", "status": "done"})
    c = TestClient(app, base_url="http://127.0.0.1")
    c.get("/?k=" + __import__("airag.appctl", fromlist=["x"]).ui_key)
    r = c.post(f"/api/history/{rid}/ocr", json={"pages": {"1": {"text": "x", "words": []}}})
    assert r.status_code == 400


def test_ocr_engine_is_bundled_and_offline():
    js = (WEB / "js" / "pdfview.js").read_text(encoding="utf-8")
    d = WEB / "vendor" / "tesseract"
    for f in ("tesseract.min.js", "worker.min.js", "tesseract-core-simd-lstm.wasm.js", "eng.traineddata.gz", "nor.traineddata.gz"):
        assert (d / f).is_file(), f
    assert "throw new TypeError('no network')" in js                   # the worker can't fetch anything else
    assert 'langPath: "https://airag.invalid/lang"' in js              # (and that host can't resolve anyway)
    assert "connect-src blob: data:" in js                             # the frame's CSP still blocks the network


def test_read_pdf_route_checks_offline_and_type(monkeypatch):
    from fastapi.testclient import TestClient
    from airag import offline
    from airag.main import app
    c = TestClient(app, base_url="http://127.0.0.1")
    c.get("/?k=" + __import__("airag.appctl", fromlist=["x"]).ui_key)
    assert c.post("/api/pdf/read", json={}).status_code == 400
    assert c.post("/api/pdf/read", json={"url": "file:///etc/passwd"}).status_code == 400
    monkeypatch.setattr(offline, "blocked", lambda: True)
    r = c.post("/api/pdf/read", json={"url": "https://example.org/a.pdf"})
    assert r.status_code == 400


def test_frame_script_is_valid_js():
    """The sandboxed frame's script lives in a template string; a stray backtick or escape breaks it silently."""
    import json, shutil, subprocess, pytest
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    src = (WEB / "js" / "pdfview.js").read_text(encoding="utf-8")
    code = ("const src=require('fs').readFileSync(0,'utf8');const m=src.match(/const FRAME = (`[\\s\\S]*?<\\/html>`);/);"
            "const BASE='';const html=eval(m[1]);const js=html.split(/<script[^>]*>/).slice(1).map(p=>p.split('</script>')[0]).join(';\\n');"
            "new Function('return async () => {' + js.replace(/^\\s*import .*$/gm, '') + '}');")
    r = subprocess.run([node, "-e", code], input=src, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr[-500:]
