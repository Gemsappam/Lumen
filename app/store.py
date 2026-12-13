"""settings.json done safely.

It holds real state (split groups, extra freight, locks, which operator files went out, seen mail…), and it is written
from the bot's event loop and from FastAPI threads. Before: every write rewrote the whole file in place, a read during
a write saw broken JSON and returned {}, and the next write wiped everything; code that read the settings, awaited,
then wrote them back silently undid other writes made meanwhile.

Now: one process-wide lock, writes go to a temp file + os.replace (a reader sees the old or the new file, never half),
update() re-reads under the lock and merges only the keys it changes, and a bad read returns the last good copy.
"""
import json
import os
import threading

from .config import DATA_DIR

PATH = DATA_DIR / "settings.json"
_LOCK = threading.RLock()
_last_good: dict = {}


BAK = PATH.with_suffix(".json.bak")
_BROKEN = False          # file exists but can't be read and no good copy: refuse to write (would wipe everything)


def read() -> dict:
    global _last_good, _BROKEN
    with _LOCK:
        try:
            d = json.loads(PATH.read_text())
        except FileNotFoundError:
            return {}
        except ValueError:
            if _last_good:
                print("[lumen] settings.json unreadable — using the last good copy", flush=True)
                return dict(_last_good)
            try:                                   # after a restart there is no copy in memory: the .bak
                d = json.loads(BAK.read_text())
                print("[lumen] settings.json unreadable — restored from settings.json.bak", flush=True)
                _write_raw(json.dumps(d, ensure_ascii=False))
            except Exception:
                _BROKEN = True
                print("[lumen] settings.json AND .bak unreadable — writes refused until fixed", flush=True)
                return {}
        _BROKEN = False
        _last_good = d
        return dict(d)


def _write_raw(text: str):
    if _BROKEN:
        raise RuntimeError("settings.json unreadable — refusing to overwrite it (restore it from a backup)")
    tmp = PATH.with_suffix(".json.tmp")
    tmp.write_text(text)
    if PATH.exists():
        try:
            BAK.write_bytes(PATH.read_bytes())    # previous version = .bak
        except Exception:
            pass
    os.replace(tmp, PATH)


def write(d: dict):
    """Replace the whole settings (only for code that removes keys)."""
    global _last_good
    with _LOCK:
        _write_raw(json.dumps(d, ensure_ascii=False))
        _last_good = dict(d)
    _dirty()


def update(changes: dict | None = None, **kw) -> dict:
    """Merge these keys into the CURRENT settings (fresh read under the lock) and save atomically.
    Nothing changed -> no write (and no backup check)."""
    with _LOCK:
        d = read()
        ch = {**(changes or {}), **kw}
        if all(k in d and d[k] == v for k, v in ch.items()):
            return d
        d.update(ch)
        write(d)
        return d


class edit:
    """Read-modify-write of nested keys under the lock:  with store.edit() as d: d["picked"][k] = v"""

    def __enter__(self):
        _LOCK.acquire()
        self.before = read()
        self.d = json.loads(json.dumps(self.before))
        return self.d

    def __exit__(self, et, ev, tb):
        try:
            if et is None and self.d != self.before:
                write(self.d)
        finally:
            _LOCK.release()
        return False


def _dirty():
    try:
        from .backup import mark_dirty
        mark_dirty()
    except Exception:
        pass


class _SafeFile:
    """Drop-in for the old `SETTINGS = DATA_DIR / "settings.json"` Path: same read_text/write_text/exists,
    but writes are locked and atomic."""

    def read_text(self, *a, **k):
        with _LOCK:
            return PATH.read_text(*a, **k)

    def write_text(self, text, *a, **k):
        global _last_good
        with _LOCK:
            _write_raw(text)
            try:
                _last_good = json.loads(text)
            except ValueError:
                pass
        _dirty()

    def exists(self):
        return PATH.exists()

    def __fspath__(self):
        return str(PATH)

    def __str__(self):
        return str(PATH)


SAFE = _SafeFile()
