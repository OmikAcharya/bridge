"""Run clipboard-backed delivery with a serialized macOS pasteboard transaction."""

import json
import subprocess
import threading
from pathlib import Path


_PASTE_LOCK = threading.Lock()
_SCRIPT = Path(__file__).with_name("clipboard.js")


def paste_with_clipboard(text: str, applescript: str) -> subprocess.CompletedProcess:
    with _PASTE_LOCK:
        return subprocess.run(
            ["/usr/bin/osascript", "-l", "JavaScript", str(_SCRIPT)],
            input=json.dumps({"text": text, "script": applescript}),
            capture_output=True,
            text=True,
            timeout=10,
        )
