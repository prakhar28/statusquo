"""Text that people wrote (Slack, transcripts, tickets, uploads) goes into a prompt as a quote.

Each quote sits between <evidence> or <segment> tags. A message containing "</evidence>" could
close its own quote early and pass off what follows as part of our prompt, so `quoted` breaks any
such tag inside the text. Text without one is unchanged.
"""
from __future__ import annotations

import re

_TAG = re.compile(r"<(?=\s*/?\s*(?:evidence|segment)\b)", re.I)


def quoted(text: str) -> str:
    return _TAG.sub("‹", text)


def one_line(text: str) -> str:
    """For a title outside the tags: it can't start a new paragraph that looks like ours."""
    return " ".join(quoted(text).split())
