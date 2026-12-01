"""The PDF page reader: the original file is kept with its record, served only to AIRAG, and PDF.js is set up
without scripting, forms or network."""
import re
from pathlib import Path

from tests import mock

mock.install(settings_patch=False)
WEB = Path(__file__).resolve().parents[1] / "web"


def _pdf() -> bytes:
    import io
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
    c.get("/")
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
