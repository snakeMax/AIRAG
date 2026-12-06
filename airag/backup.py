"""Export and import settings and search history (Settings -> System -> Backup).

The backup is one JSON file in My library/Backups. API keys and the phone pairing code
are left out unless the user ticks "include API keys"; then they are encrypted with a password the
user chooses (keyvault.pw_seal), so the file can be restored on a new device but isn't readable
without the password. Importing merges: settings from the file replace the current ones (keys you
didn't export stay as they are), and saved searches are added unless a search with the same id is
already there. Keys in a backup are restored after the password is given (open_keys).
"""
from __future__ import annotations

import datetime as dt
import json
from copy import deepcopy
from pathlib import Path
from typing import Any, List, Tuple

from . import __version__, config, history

FORMAT = "airag-backup"


def _secret_paths(settings: dict) -> List[Tuple[str, ...]]:
    found: List[Tuple[str, ...]] = []

    def walk(d: Any, path: Tuple[str, ...]):
        if isinstance(d, dict):
            for k, v in d.items():
                walk(v, path + (k,))
        elif isinstance(d, str) and d.startswith(config.MASK):
            found.append(path)
    walk(config.masked(settings), ())
    found.append(("app", "pclink_code"))
    return found


def _drop(d: dict, path: Tuple[str, ...]) -> None:
    for k in path[:-1]:
        d = d.get(k) if isinstance(d, dict) else None
        if d is None:
            return
    if isinstance(d, dict):
        d.pop(path[-1], None)


def _get(d: Any, path) -> Any:
    for k in path:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def export(dest_dir: Path, include_keys: bool = False, password: str = "") -> Path:
    from . import keyvault
    s = config.load(with_env=False)
    data = deepcopy(s)
    keys = {".".join(p): _get(s, p) for p in config.vault_paths() if _get(s, p)}
    for path in _secret_paths(s) + [tuple(p) for p in config.vault_paths()]:
        _drop(data, path)                     # never in the file as plain text
    sealed = keyvault.pw_seal(keys, password) if include_keys and keys else None
    records = []
    for item in history.listing(100000):
        rec = history.get(item["id"])
        if rec:
            records.append(rec)
    out = {"format": FORMAT, "version": __version__, "exported": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
           "includes_keys": bool(sealed), "settings": data, "history": records}
    if sealed:
        out["keys"] = sealed
    dest_dir.mkdir(parents=True, exist_ok=True)
    f = dest_dir / f"AIRAG backup {dt.datetime.now().strftime('%Y-%m-%d %H%M')}.json"
    from .paths import atomic_write_text
    atomic_write_text(f, json.dumps(out, ensure_ascii=False))
    return f


# keys of the last imported backup, kept (encrypted) until the password is given or another backup is imported
_pending: dict = {}


def open_keys(password: str) -> int:
    """Restore the keys from the backup just imported. Returns how many were restored."""
    from . import keyvault
    box = _pending.get("keys")
    if not box:
        raise ValueError("There are no keys waiting to be restored. Import the backup again.")
    keys = keyvault.pw_open(box, password)
    allowed = {".".join(p): p for p in config.vault_paths()}
    incoming: dict = {}
    n = 0
    for name, value in keys.items():
        path = allowed.get(name)
        if path and isinstance(value, str) and value and len(value) < 2000:
            d = incoming
            for k in path[:-1]:
                d = d.setdefault(k, {})
            d[path[-1]] = value
            n += 1
    if incoming:
        config.save(incoming)
    _pending.clear()
    return n


def import_file(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"That file isn't an AIRAG backup ({e}).")
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise ValueError("That file isn't an AIRAG backup.")
    settings_done = False
    _pending.clear()
    if isinstance(data.get("settings"), dict):
        incoming = {k: v for k, v in data["settings"].items() if k in config.SECTIONS}
        from . import keyvault
        for path in config.vault_paths():
            v = _get(incoming, path)
            if keyvault.is_sealed(v):          # locked to another device's key store: useless here
                _drop(incoming, tuple(path))
        config.save(incoming)
        settings_done = True
    if isinstance(data.get("keys"), dict):
        _pending["keys"] = data["keys"]
    added = 0
    limit = int(config.load()["app"].get("history_limit", 300))
    for rec in data.get("history") or []:
        if isinstance(rec, dict) and rec.get("id") and history.get(rec["id"]) is None and history._ID.match(rec["id"]):
            history.save(rec, max(limit, len(data["history"])))
            added += 1
    return {"imported": True, "settings": settings_done, "history": added, "keys_need_password": "keys" in _pending}
