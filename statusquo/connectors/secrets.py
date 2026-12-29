"""Where credentials live on this machine: outside the repository, readable by this user only. The
running app never holds one. Each worker gets its own as a Docker secret."""
from __future__ import annotations

import os
from pathlib import Path

SECRETS = Path.home() / ".config" / "statusquo"


def save_secret(path: Path, text: str) -> None:
    """Readable by this user only, from the moment it exists."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
