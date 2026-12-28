"""Atlassian Document Format, Jira's rich text, to plain text and back."""
from __future__ import annotations

_BLOCKS = {"paragraph", "heading", "listItem", "codeBlock", "blockquote", "panel", "tableRow", "rule", "taskItem"}


def to_text(node) -> str:
    out: list[str] = []

    def walk(n) -> None:
        if not isinstance(n, dict):
            return
        a = n.get("attrs") or {}
        t = n.get("type")
        if t == "text":
            out.append(str(n.get("text", "")))
        elif t == "hardBreak":
            out.append("\n")
        elif t in ("mention", "emoji", "status"):
            out.append(str(a.get("text") or a.get("shortName") or ""))
        elif t in ("inlineCard", "blockCard"):
            out.append(str(a.get("url") or ""))
        for c in n.get("content") or []:
            walk(c)
        if t in _BLOCKS and out and not out[-1].endswith("\n"):
            out.append("\n")
        elif t in ("tableCell", "tableHeader"):
            out[-1:] = [out[-1].rstrip("\n") + " | "] if out else []

    if isinstance(node, str):
        return node.strip()
    walk(node)
    return "".join(out).strip()


def from_text(text: str) -> dict:
    """Plain paragraphs. Nothing in the text is read as formatting, a mention or a link."""
    paras = [p for p in (text or "").split("\n\n") if p.strip()]
    content = []
    for p in paras:
        inline: list[dict] = []
        for i, line in enumerate(p.strip("\n").split("\n")):
            if i:
                inline.append({"type": "hardBreak"})
            if line:
                inline.append({"type": "text", "text": line})
        content.append({"type": "paragraph", "content": inline})
    return {"type": "doc", "version": 1, "content": content or [{"type": "paragraph", "content": []}]}
