"""API keys encrypted at rest (airag/keyvault.py), with a stand-in for the Windows / Android key store."""
import json

import pytest

from tests import mock

mock.install(settings_patch=False)


class FakeStore:
    """Behaves like DPAPI: only "this machine" can open what it sealed."""
    kind = "dpapi"
    secret = 0x5A

    def seal(self, data: bytes) -> bytes:
        return b"F1" + bytes(b ^ self.secret for b in data)

    def open(self, data: bytes) -> bytes:
        if not data.startswith(b"F1"):
            raise ValueError("not ours")
        return bytes(b ^ self.secret for b in data[2:])


class OtherMachine(FakeStore):
    def open(self, data: bytes) -> bytes:
        raise ValueError("another machine's key")


@pytest.fixture
def vault():
    from airag import config, keyvault
    keyvault._test_backend(FakeStore())
    config._migrated = False
    yield keyvault
    keyvault._test_backend(None)
    config._migrated = False


def _file():
    from airag.paths import SETTINGS_PATH
    return SETTINGS_PATH.read_text(encoding="utf-8")


def test_keys_are_encrypted_on_disk_and_plain_in_memory(vault):
    from airag import config
    config.save({"llm": {"providers": {"openai": {"api_key": "sk-test-SECRETVALUE-1234567890"}}}})
    text = _file()
    assert "SECRETVALUE" not in text and "enc1:dpapi:" in text
    s = config.load()
    assert s["llm"]["providers"]["openai"]["api_key"] == "sk-test-SECRETVALUE-1234567890"
    assert config.masked(s)["llm"]["providers"]["openai"]["api_key"].startswith(config.MASK)
    # saving the masked form from the page keeps the key (still encrypted)
    config.save({"llm": {"providers": {"openai": {"api_key": config.masked(s)["llm"]["providers"]["openai"]["api_key"]}}}})
    assert config.load()["llm"]["providers"]["openai"]["api_key"] == "sk-test-SECRETVALUE-1234567890"
    assert "SECRETVALUE" not in _file()


def test_plain_keys_from_older_versions_are_encrypted_once(vault):
    from airag import config
    from airag.paths import SETTINGS_PATH
    old = {"llm": {"providers": {"anthropic": {"api_key": "sk-ant-OLDPLAINKEY-abcdefghijklmnop"}}}, "app": {"pclink_code": "ABCD-EFGH-JKLM"}}
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_PATH.write_text(json.dumps(old), encoding="utf-8")
    config._backup_path().write_text(json.dumps(old), encoding="utf-8")
    s = config.load()
    assert s["llm"]["providers"]["anthropic"]["api_key"] == "sk-ant-OLDPLAINKEY-abcdefghijklmnop"
    assert s["app"]["pclink_code"] == "ABCD-EFGH-JKLM"
    for f in (SETTINGS_PATH, config._backup_path()):
        t = f.read_text(encoding="utf-8")
        assert "OLDPLAINKEY" not in t and "ABCD-EFGH-JKLM" not in t, f


def test_keys_from_another_machine_become_empty_and_are_reported(vault):
    from fastapi.testclient import TestClient
    from airag import appctl, config, keyvault
    from airag.main import app
    config.save({"search": {"backends": {"brave": {"api_key": "BSAsecretkey1234567890"}}}})
    keyvault._test_backend(OtherMachine())
    s = config.load()
    assert s["search"]["backends"]["brave"]["api_key"] == ""
    c = TestClient(app, base_url="http://127.0.0.1")
    c.get("/?k=" + appctl.ui_key)
    r = c.get("/api/keys/status").json()
    assert r["kind"] == "dpapi" and "search.backends.brave.api_key" in r["unreadable"]
    config.save({"search": {"backends": {"brave": {"api_key": "BSAnewkeyentered987654"}}}})   # entering it again fixes it
    assert config.load()["search"]["backends"]["brave"]["api_key"] == "BSAnewkeyentered987654"
    assert "search.backends.brave.api_key" not in keyvault.unreadable


def test_without_a_key_store_keys_stay_readable():
    from airag import config, keyvault
    keyvault._test_backend(None)
    keyvault._backend_tried = True        # "this system has none"
    try:
        config.save({"llm": {"providers": {"openai": {"api_key": "sk-plain-store-0000000000000000"}}}})
        assert config.load()["llm"]["providers"]["openai"]["api_key"] == "sk-plain-store-0000000000000000"
        assert keyvault.kind() == "none"
    finally:
        keyvault._test_backend(None)


def test_backup_keys_need_the_password(vault, tmp_path):
    from airag import backup, config
    config.save({"llm": {"providers": {"openai": {"api_key": "sk-backup-KEEPSECRET-0123456789"}}}})
    with pytest.raises(ValueError):
        backup.export(tmp_path, include_keys=True, password="short")
    f = backup.export(tmp_path, include_keys=True, password="correct horse")
    text = f.read_text(encoding="utf-8")
    assert "KEEPSECRET" not in text and '"keys"' in text and "enc1:" not in text
    plain = backup.export(tmp_path / "b", include_keys=False)
    assert "KEEPSECRET" not in plain.read_text(encoding="utf-8") and '"keys"' not in plain.read_text(encoding="utf-8")
    # restore on "a new device"
    config.save({"llm": {"providers": {"openai": {"api_key": ""}}}})
    r = backup.import_file(f)
    assert r["keys_need_password"] is True
    with pytest.raises(ValueError):
        backup.open_keys("wrong password")
    assert backup.open_keys("correct horse") >= 1
    assert config.load()["llm"]["providers"]["openai"]["api_key"] == "sk-backup-KEEPSECRET-0123456789"
    assert "KEEPSECRET" not in _file()
    with pytest.raises(ValueError):            # used once
        backup.open_keys("correct horse")


def test_password_box_detects_changes_and_limits_work():
    from airag import keyvault
    box = keyvault.pw_seal({"a.b": "secret"}, "pass phrase 1")
    assert keyvault.pw_open(box, "pass phrase 1") == {"a.b": "secret"}
    bad = dict(box, data=box["data"][:-4] + ("AAAA" if not box["data"].endswith("AAAA") else "BBBB"))
    with pytest.raises(ValueError):
        keyvault.pw_open(bad, "pass phrase 1")
    with pytest.raises(ValueError):
        keyvault.pw_open(dict(box, n=2 ** 30), "pass phrase 1")      # a file can't make us work for hours
    assert keyvault.pw_seal({"x": "1"}, "pass phrase 1")["salt"] != box["salt"]


def test_sealed_values_from_a_backup_of_another_device_are_dropped(vault, tmp_path):
    from airag import backup, config
    config.save({"llm": {"providers": {"openai": {"api_key": "sk-mine-0000000000000000000000"}}}})
    f = tmp_path / "b.json"
    f.write_text(json.dumps({"format": backup.FORMAT, "settings": {"llm": {"providers": {"openai": {"api_key": "enc1:aks:QUJD"}}}}}),
                 encoding="utf-8")
    backup.import_file(f)
    assert config.load()["llm"]["providers"]["openai"]["api_key"] == "sk-mine-0000000000000000000000"


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="Windows DPAPI only exists on Windows (runs in CI on windows-latest)")
def test_real_windows_dpapi_round_trip():
    from airag import config, keyvault
    keyvault._test_backend(None)          # the real platform store
    config._migrated = False
    try:
        assert keyvault.kind() == "dpapi"
        stored = keyvault.seal("sk-real-dpapi-test-ÆØÅ-0123456789")
        assert stored.startswith("enc1:dpapi:") and "real-dpapi" not in stored
        keyvault._plain_cache.clear()     # make it really ask Windows
        assert keyvault.open_value(stored) == "sk-real-dpapi-test-ÆØÅ-0123456789"
        assert keyvault.open_value("enc1:dpapi:" + "QUJDREVG") is None      # garbage isn't accepted
        config.save({"llm": {"providers": {"openai": {"api_key": "sk-real-dpapi-settings-000000000"}}}})
        assert "real-dpapi-settings" not in _file()
        keyvault._plain_cache.clear()
        assert config.load()["llm"]["providers"]["openai"]["api_key"] == "sk-real-dpapi-settings-000000000"
    finally:
        keyvault._test_backend(None)
