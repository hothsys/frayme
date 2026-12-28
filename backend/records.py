"""Which source each recovered file came from, so a different one never replaces it.

One small JSON file per recovered file, in the app's own data folder (not the
output folder, which is usually Downloads). A recovery may replace an earlier
result only when its record names the same source bytes and the file is still
the one that was recorded. Anything unknown is kept.
"""

import contextlib
import hashlib
import json
import os
import platform
import re
import tempfile
import threading

from .log import APP_NAME

# Held while an output name is chosen and the file is saved under it
save_lock = threading.Lock()


def records_dir():
    base = os.environ.get("FRAYME_STATE_DIR")
    if not base:
        if platform.system() == "Darwin":
            base = os.path.expanduser(f"~/Library/Application Support/{APP_NAME}")
        else:
            state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
            base = os.path.join(state, APP_NAME)
    return os.path.join(base, "recovered")


def source_id(path):
    """SHA-256 of the whole file: two cards can hold different videos under
    one name and path, and the same video can be retried from a copy."""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _record_path(output):
    key = hashlib.sha256(os.fsencode(os.path.realpath(output))).hexdigest()
    return os.path.join(records_dir(), key + ".json")


def recorded_source(output):
    """The source id of a recovered file, or None when there is no record or
    the file has changed since it was recorded."""
    try:
        with open(_record_path(output), encoding="utf-8") as f:
            record = json.load(f)
        st = os.stat(output)
        if record["size"] != st.st_size or record["mtime_ns"] != st.st_mtime_ns:
            return None
        return record["source"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def remember(output, source):
    """Record a saved file. A failure here only means the next retry saves
    under a new name, so it never fails the recovery."""
    with contextlib.suppress(OSError):
        st = os.stat(output)
        os.makedirs(records_dir(), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=records_dir(), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"source": source, "size": st.st_size, "mtime_ns": st.st_mtime_ns}, f)
        os.replace(tmp, _record_path(output))


def output_path(directory, name, source):
    """Where to save a result called `name`: over this source's own earlier
    result if there is one, else the first of name, name_2, ... not taken."""
    stem, ext = os.path.splitext(name)
    numbered = re.compile(re.escape(stem) + r"(_\d+)?" + re.escape(ext), re.IGNORECASE)
    for existing in sorted(os.listdir(directory)):
        path = os.path.join(directory, existing)
        if numbered.fullmatch(existing) and recorded_source(path) == source:
            return path
    path = os.path.join(directory, name)
    number = 2
    while os.path.lexists(path):
        path = os.path.join(directory, f"{stem}_{number}{ext}")
        number += 1
    return path
