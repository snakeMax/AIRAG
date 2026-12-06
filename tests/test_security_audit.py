"""Regression tests for the December 2026 security audit (one test per fixed finding)."""
import asyncio

from tests import mock

mock.install(settings_patch=False)

LOCAL = "http://127.0.0.1"


def _client():
    from fastapi.testclient import TestClient
    from airag.main import app
    return TestClient(app, base_url=LOCAL)


def _session():
    from airag import appctl
    c = _client()
    c.get("/?k=" + appctl.ui_key)
    return c


# F1: a program that only knows the port gets no session
def test_page_needs_the_page_key_to_start_a_session():
    from airag import appctl
    c = _client()
    r = c.get("/")
    assert r.status_code == 403 and "airag_session" not in r.headers.get("set-cookie", "")
    assert c.get("/?k=wrong").status_code == 403
    assert c.get("/api/settings").status_code == 401
    r = c.get("/?k=" + appctl.ui_key, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/" and "airag_session" in r.headers["set-cookie"]
    assert c.get("/").status_code == 200                        # the cookie is enough from now on
    assert c.get("/api/settings").status_code == 200
    assert appctl.entry_url("http://localhost:1/", "#/view/x") == f"http://localhost:1/?k={appctl.ui_key}#/view/x"


# F2: a web page in My library can't run as AIRAG's page
def test_library_files_are_served_without_scripts(tmp_path, monkeypatch):
    from airag import main
    page = tmp_path / "evil.html"
    page.write_text("<script>fetch('/api/settings')</script>", encoding="utf-8")
    doc = tmp_path / "notes.docx"
    doc.write_bytes(b"PK\x03\x04")
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    files = {1: page, 2: doc, 3: pdf}
    monkeypatch.setattr(main, "_library_file", lambda fid: files[fid])
    c = _session()
    r = c.get("/api/library/file/1")
    assert r.status_code == 200 and r.headers["content-security-policy"].startswith("sandbox")
    r = c.get("/api/library/file/2")
    assert r.headers["content-disposition"].startswith("attachment") and "sandbox" in r.headers["content-security-policy"]
    assert r.headers["content-type"] == "application/octet-stream"
    r = c.get("/api/library/file/3")
    assert r.headers["content-type"] == "application/pdf" and r.headers["x-content-type-options"] == "nosniff"


# F3: search keys never end up in error messages
def test_google_key_goes_in_a_header_and_errors_are_scrubbed(monkeypatch):
    import httpx
    from airag.search import google_cse
    from airag.search.base import SearchError, redact
    seen = {}

    def handler(request):
        seen["url"], seen["key"] = str(request.url), request.headers.get("x-goog-api-key")
        return httpx.Response(403, request=request)
    real = httpx.AsyncClient
    monkeypatch.setattr(google_cse.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    b = google_cse.GoogleCSE({"api_key": "AIzaSECRETKEY123", "cx": "cx1"}, {})
    try:
        asyncio.run(b.text("q", 3))
        raise AssertionError("should fail")
    except SearchError as e:
        assert "AIzaSECRETKEY123" not in str(e)
    assert "AIzaSECRETKEY123" not in seen["url"] and seen["key"] == "AIzaSECRETKEY123"
    assert redact("for url 'https://x/?q=1&api_key=abc123&z=1'") == "for url 'https://x/?q=1&api_key=***&z=1'"


# F4: links in AI-written text are dropped unless allowed (checked in the JS source)
def test_markdown_links_are_strict_by_default():
    from pathlib import Path
    js = (Path(__file__).resolve().parents[1] / "web" / "js" / "markdown.js").read_text(encoding="utf-8")
    assert "let allowed = new Set();" in js and "export function renderOwn" in js
    notes = (Path(__file__).resolve().parents[1] / "web" / "js" / "notes.js").read_text(encoding="utf-8")
    assert "allowLinks(null)" not in notes


# F5: a DNS answer that changes after the check is caught at the connection
def test_connected_address_is_checked(monkeypatch):
    from airag import netguard
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(k, raising=False)

    class Stream:
        def __init__(self, ip):
            self.ip = ip

        def get_extra_info(self, k):
            return (self.ip, 80) if k == "server_addr" else None

    class Resp:
        def __init__(self, ip):
            self.extensions = {"network_stream": Stream(ip)}
    assert netguard.connected_problem(Resp("127.0.0.1")) == netguard.MESSAGE
    assert netguard.connected_problem(Resp("192.168.1.10")) == netguard.MESSAGE
    assert netguard.connected_problem(Resp("93.184.216.34")) is None
    assert netguard.connected_problem(object()) is None


# F6: pictures kept in saved files don't come from the local network, and huge ones aren't loaded
def test_saved_pictures_use_the_guard_and_a_size_cap():
    import httpx
    from airag import export_html
    with export_html.image_client() as c:
        try:
            export_html.get_image(c, "http://192.168.1.1/cam.jpg", 1000)
            raise AssertionError("should be refused")
        except httpx.RequestError as e:
            assert str(e).startswith("Not read")
    big = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, headers={"content-type": "image/png"},
                                                                              content=b"x" * 5000)))
    assert export_html.get_image(big, "https://example.org/a.png", 1000) is None
    assert export_html.get_image(big, "https://example.org/a.png", 10000) == ("image/png", b"x" * 5000)


# F7: an update without a checksum, or from elsewhere than GitHub, is never started
def test_update_needs_a_github_checksum(monkeypatch):
    from airag import updater

    class Job:
        message = ""
        progress = 0.0
        cancelled = False

    async def check(force=False):
        return {"newer": True, "latest": "9.9.9", "sha256_url": None,
                "asset": {"name": "AIRAG-Setup-9.9.9.exe", "url": "https://github.com/x/y/releases/download/v9/AIRAG-Setup-9.9.9.exe"}}
    monkeypatch.setattr(updater, "check", check)
    monkeypatch.setattr(updater, "can_self_update", lambda: True)
    try:
        asyncio.run(updater.download_and_install(Job(), lambda delay=0: None))
        raise AssertionError("should refuse")
    except RuntimeError as e:
        assert "checksum" in str(e)
    assert updater._github_file("https://objects.githubusercontent.com/a") and not updater._github_file("http://github.com/a")
    assert not updater._github_file("https://github.com.evil.example/a")


# F8: the calculator (which the AI can call) can't reach Python attributes or run for hours
def test_calculator_refuses_attributes_and_huge_work():
    from airag.tools import calc
    for bad in ["(x).func", "(1).real", "9^9^9", "(9^9)^(9^9)", "2**10000", "factorial(100000)", "10000!"]:
        try:
            calc.check(bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    for ok in ["2.5*3", ".5+1", "e^(-x^2)", "x^2 + 2x = 8", "2^(1/2)"]:
        calc.check(ok)


# F9: site icons come through AIRAG, not a third party, and not at all offline
def test_favicons_are_local_and_respect_offline(monkeypatch):
    from airag import favicons, offline
    assert favicons.clean_host("www.Example.org") == "example.org"
    for bad in ["127.0.0.1", "localhost", "a/b", "", "x" * 300, "evil.com/../x"]:
        assert favicons.clean_host(bad) is None
    monkeypatch.setattr(offline, "blocked", lambda: True)
    ctype, body = asyncio.run(favicons.icon("never-fetched-example.org", {}))
    assert ctype == "image/png" and body == favicons.BLANK
    r = _session().get("/api/favicon?d=127.0.0.1")
    assert r.status_code == 200 and r.content == favicons.BLANK
    from pathlib import Path
    util = (Path(__file__).resolve().parents[1] / "web" / "js" / "util.js").read_text(encoding="utf-8")
    assert "google.com" not in util


# F14: AIRAG's page allows no plugins or <base> changes
def test_page_policy():
    from airag import appctl
    r = _client().get("/?k=" + appctl.ui_key)
    csp = r.headers["content-security-policy"]
    assert "object-src 'none'" in csp and "base-uri 'none'" in csp and "frame-ancestors 'none'" in csp


# F15: PC link refuses oversized requests before reading them
def test_pclink_limits_request_size(monkeypatch):
    from starlette.testclient import TestClient
    from airag import pclink
    monkeypatch.setattr(pclink, "_client_ok", lambda host, allow: True)
    app = pclink._make_app("ABCD-EFGH-JKLM", True, "http://127.0.0.1:1")
    c = TestClient(app)
    r = c.post("/v1/chat/completions", content=b"x" * (pclink.MAX_BODY + 10),
               headers={"Authorization": "Bearer ABCD-EFGH-JKLM"})
    assert r.status_code == 413
