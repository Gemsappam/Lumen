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


def read() -> dict:
    global _last_good
    with _LOCK:
        try:
            d = json.loads(PATH.read_text())
        except FileNotFoundError:
            return {}
        except ValueError:
            print("[lumen] settings.json unreadable — using the last good copy", flush=True)
            return dict(_last_good)
        _last_good = d
        return dict(d)


def _write_raw(text: str):
    tmp = PATH.with_suffix(".json.tmp")
    tmp.write_text(text)
    os.replace(tmp, PATH)


def write(d: dict):
    """Replace the whole settings (only for code that removes keys)."""
    global _last_good
    with _LOCK:
        _write_raw(json.dumps(d, ensure_ascii=False))
        _last_good = dict(d)
    _dirty()


def update(changes: dict | None = None, **kw) -> dict:
    """Merge these keys into the CURRENT settings (fresh read under the lock) and save atomically."""
    with _LOCK:
        d = read()
        d.update(changes or {})
        d.update(kw)
        write(d)
        return d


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
