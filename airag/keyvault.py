"""API keys are stored encrypted, with a key the operating system keeps (never one inside AIRAG).

AIRAG is open source, so a key built into AIRAG would be public and protect nothing. Instead:
- Windows: DPAPI (CryptProtectData). Windows encrypts with a secret tied to your Windows account, so a copy of
  settings.json is useless for another user, on another PC, in a backup or on a stolen disk.
- Android: a key in the Android Keystore (secure hardware where the phone has it). It never leaves the Keystore,
  not even to AIRAG; the encrypted values only work on that phone, inside AIRAG.
- Elsewhere (Linux or Mac, run from source): stored as before, in your private settings file.

What it doesn't do: a program already running as you on that computer or phone can ask the system to unlock the
keys, just as AIRAG does. Nothing stored on the device can prevent that.

Stored form of an encrypted value: "enc1:<kind>:<base64>". A value that can't be unlocked (another PC, Windows
reinstalled, app data restored to another phone) is treated as empty; AIRAG asks for the key again.

Backups that include keys protect them with a password instead (pw_seal / pw_open), so they still work on a new
device: scrypt (from the password) and an HMAC-SHA256 keystream with an HMAC-SHA256 check (encrypt-then-MAC),
standard library only.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import sys
import threading
from typing import Dict, Optional

from . import paths

log = logging.getLogger("airag.keys")

PREFIX = "enc1:"
_lock = threading.Lock()
_plain_cache: Dict[str, str] = {}        # encrypted value -> plain (unlocking is cheap, but done on every load)
unreadable: set = set()                  # settings paths whose saved value couldn't be unlocked (shown in Settings)


class VaultError(Exception):
    pass


# ---------------------------------------------------------------------------------------------- the platforms
class _DPAPI:
    """Windows Data Protection API, current user scope, no UI."""
    kind = "dpapi"
    ENTROPY = b"AIRAG settings v1"         # not a secret: only keeps other programs' DPAPI blobs from matching ours

    def __init__(self):
        import ctypes
        from ctypes import wintypes

        class BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]
        self.ct, self.BLOB = ctypes, BLOB
        self.crypt32 = ctypes.windll.crypt32
        self.kernel32 = ctypes.windll.kernel32
        for f in (self.crypt32.CryptProtectData, self.crypt32.CryptUnprotectData):
            f.argtypes = [ctypes.POINTER(BLOB), wintypes.LPCWSTR, ctypes.POINTER(BLOB), ctypes.c_void_p,
                          ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(BLOB)]
            f.restype = wintypes.BOOL
        self.kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        self.kernel32.LocalFree.restype = ctypes.c_void_p

    def _blob(self, data: bytes):
        buf = self.ct.create_string_buffer(data, len(data))
        return self.BLOB(len(data), self.ct.cast(buf, self.ct.POINTER(self.ct.c_char))), buf

    def _call(self, fn, data: bytes) -> bytes:
        src, keep1 = self._blob(data)
        ent, keep2 = self._blob(self.ENTROPY)
        out = self.BLOB()
        CRYPTPROTECT_UI_FORBIDDEN = 0x1
        if not fn(self.ct.byref(src), None, self.ct.byref(ent), None, None, CRYPTPROTECT_UI_FORBIDDEN, self.ct.byref(out)):
            raise VaultError(f"Windows couldn't {'lock' if fn is self.crypt32.CryptProtectData else 'unlock'} the key "
                             f"(error {self.ct.GetLastError()})")
        try:
            return self.ct.string_at(out.pbData, out.cbData)
        finally:
            self.kernel32.LocalFree(self.ct.cast(out.pbData, self.ct.c_void_p))

    def seal(self, data: bytes) -> bytes:
        return self._call(self.crypt32.CryptProtectData, data)

    def open(self, data: bytes) -> bytes:
        return self._call(self.crypt32.CryptUnprotectData, data)


class _AndroidKeystore:
    """AES-256-GCM with a key that stays in the Android Keystore (KeyVault.kt)."""
    kind = "aks"

    def __init__(self):
        from java import jclass  # type: ignore
        self.kv = jclass("io.github.snakemax.airag.KeyVault")

    def seal(self, data: bytes) -> bytes:
        return base64.b64decode(str(self.kv.seal(base64.b64encode(data).decode())))

    def open(self, data: bytes) -> bytes:
        out = str(self.kv.open(base64.b64encode(data).decode()))
        if not out:
            raise VaultError("The phone couldn't unlock the key")
        return base64.b64decode(out)


_backend = None
_backend_tried = False


def backend():
    """The platform's key store, or None where there's none (keys are then stored as before)."""
    global _backend, _backend_tried
    with _lock:
        if not _backend_tried:
            _backend_tried = True
            try:
                if paths.ANDROID:
                    _backend = _AndroidKeystore()
                elif sys.platform == "win32":
                    _backend = _DPAPI()
            except Exception as e:           # never stop AIRAG over this: keys stay as they were
                log.warning("key encryption isn't available here: %s", e)
                _backend = None
    return _backend


def kind() -> str:
    b = backend()
    return b.kind if b else "none"


def is_sealed(v) -> bool:
    return isinstance(v, str) and v.startswith(PREFIX)


def seal(plain: str) -> str:
    """Encrypt one value for settings.json (unchanged where there's no key store, or for empty/already sealed)."""
    if not isinstance(plain, str) or not plain or is_sealed(plain):
        return plain
    b = backend()
    if b is None:
        return plain
    stored = f"{PREFIX}{b.kind}:" + base64.b64encode(b.seal(plain.encode("utf-8"))).decode()
    _plain_cache[stored] = plain
    return stored


def open_value(stored: str) -> Optional[str]:
    """The plain value; None when it can't be unlocked here."""
    if not is_sealed(stored):
        return stored
    if stored in _plain_cache:
        return _plain_cache[stored]
    try:
        _, k, data = stored.split(":", 2)
        b = backend()
        if b is None or b.kind != k:
            return None
        plain = b.open(base64.b64decode(data)).decode("utf-8")
    except Exception as e:
        log.warning("a saved key couldn't be unlocked: %s", type(e).__name__)
        return None
    if len(_plain_cache) > 200:
        _plain_cache.clear()
    _plain_cache[stored] = plain
    return plain


# -------------------------------------------------------------------------------- password-protected backups
SCRYPT = {"n": 2 ** 15, "r": 8, "p": 1}
MIN_PASSWORD = 8


def _keys(password: str, salt: bytes, n: int, r: int, p: int):
    if not hasattr(hashlib, "scrypt"):
        raise ValueError("Password protection isn't available on this device.")
    k = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=64, maxmem=128 * 1024 * 1024)
    return k[:32], k[32:]


def _stream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    i = 0
    while len(out) < length:
        out += hmac.new(key, nonce + i.to_bytes(8, "big"), hashlib.sha256).digest()
        i += 1
    return bytes(out[:length])


def pw_seal(data: dict, password: str) -> dict:
    """Encrypt a small dict (the keys in a backup) with a password."""
    if len(password or "") < MIN_PASSWORD:
        raise ValueError(f"Use a password of at least {MIN_PASSWORD} characters.")
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(16)
    enc, mac = _keys(password, salt, **SCRYPT)
    plain = json.dumps(data, ensure_ascii=False).encode("utf-8")
    ct = bytes(a ^ b for a, b in zip(plain, _stream(enc, nonce, len(plain))))
    head = {"scheme": "airag-pw1", "kdf": "scrypt", **SCRYPT, "salt": base64.b64encode(salt).decode(),
            "nonce": base64.b64encode(nonce).decode()}
    tag = hmac.new(mac, json.dumps(head, sort_keys=True).encode() + nonce + ct, hashlib.sha256).digest()
    return {**head, "data": base64.b64encode(ct).decode(), "tag": base64.b64encode(tag).decode()}


def pw_open(box: dict, password: str) -> dict:
    """The dict pw_seal made; ValueError for a wrong password or a changed file."""
    try:
        if box.get("scheme") != "airag-pw1" or box.get("kdf") != "scrypt":
            raise ValueError
        n, r, p = int(box["n"]), int(box["r"]), int(box["p"])
        if not (2 ** 10 <= n <= 2 ** 20 and 1 <= r <= 16 and 1 <= p <= 4):     # a file can't make us work for hours
            raise ValueError
        salt, nonce = base64.b64decode(box["salt"]), base64.b64decode(box["nonce"])
        ct, tag = base64.b64decode(box["data"]), base64.b64decode(box["tag"])
        if len(ct) > 1_000_000:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ValueError("The keys in this backup aren't readable.") from None
    enc, mac = _keys(password or "", salt, n, r, p)
    head = {k: box[k] for k in ("scheme", "kdf", "n", "r", "p", "salt", "nonce")}
    want = hmac.new(mac, json.dumps(head, sort_keys=True).encode() + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(want, tag):
        raise ValueError("Wrong password (or the backup file was changed).")
    plain = bytes(a ^ b for a, b in zip(ct, _stream(enc, nonce, len(ct))))
    out = json.loads(plain.decode("utf-8"))
    if not isinstance(out, dict):
        raise ValueError("The keys in this backup aren't readable.")
    return out


def _test_backend(b) -> None:
    """For tests: use a stand-in key store (b=None goes back to the platform's)."""
    global _backend, _backend_tried
    with _lock:
        _backend, _backend_tried = b, b is not None
    _plain_cache.clear()
    unreadable.clear()

