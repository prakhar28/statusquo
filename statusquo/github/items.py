"""GitHub JSON -> evidence items, tagged like every other source.

Scope is the repository's feature plus any other feature the text names (ticket keys, names,
aliases: corpus.Tagger). So a pull request that talks about Mobile approvals is hidden from
someone who can see the repository but not Mobile approvals. Over-tagging hides; it never leaks.

Email addresses and commit trailers (Co-Authored-By and so on) are dropped before storing.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone

from ..corpus import Evidence, Tagger
from .config import RepoSource

BODY_CHARS = 1500
_HTML_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.S)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_TRAILER = re.compile(r"[A-Za-z][A-Za-z-]*: \S.*")


@dataclass(frozen=True)
class GitHubItem:
    """One commit, pull request or issue: its evidence row, and the facts the checks use."""
    evidence: Evidence
    kind: str                      # commit | pull_request | issue
    number: int | None             # for a commit: the open pull request it's in, None once it's on the default branch
    author: str
    draft: bool
    url: str
    activity: list[dict]           # [{at, what, by}], oldest first; "what" as in sq.tickets

    @property
    def id(self) -> str:
        return self.evidence.id


def _clean(text: str | None) -> str:
    text = _HTML_COMMENT.sub("", (text or "").replace("\r\n", "\n").replace("\x00", ""))
    return _EMAIL.sub("[email]", text).strip()


def _body(text: str | None) -> str:
    text = re.sub(r"\n{3,}", "\n\n", _clean(text))
    return text if len(text) <= BODY_CHARS else text[:BODY_CHARS].rstrip() + "…"


def _message(text: str) -> tuple[str, str]:
    """(subject, body without the trailer block)"""
    paras = re.split(r"\n\s*\n", _clean(text))
    if len(paras) > 1 and all(_TRAILER.fullmatch(ln) for ln in paras[-1].splitlines()):
        paras = paras[:-1]
    subject, _, rest = "\n\n".join(paras).partition("\n")
    return subject.strip(), _body(rest)


def _login(user: dict | None) -> str:
    return (user or {}).get("login") or "unknown"


def _commit_author(c: dict) -> str:
    """The GitHub login, or the name in the commit when its email isn't linked to an account."""
    return (c.get("author") or {}).get("login") or _clean(c["commit"]["author"].get("name")) or "unknown"


def _utc(at: str) -> str:
    return datetime.fromisoformat(at.replace("Z", "+00:00")).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Builder:
    def __init__(self, source: RepoSource, tagger: Tagger):
        self.s, self.tag = source, tagger

    def _item(self, kind: str, ref: str, at: str, title: str, text: str, logins: set[str], *, number=None,
              author: str, draft: bool = False, url: str, activity: list[dict]) -> GitHubItem:
        short = {"commit": "commit", "pull_request": "pr", "issue": "issue"}[kind]
        scope = {self.s.feature} | self.tag.features(title + "\n" + text)
        people = {self.s.people[x] for x in logins if x in self.s.people}
        ev = Evidence(f"github:{short}:{self.s.repo}{ref}", "github", kind, at, frozenset(scope), frozenset(people),
                      title, text)
        return GitHubItem(ev, kind, number, author, draft, url, sorted(activity, key=lambda a: a["at"]))

    def commit(self, c: dict, where: str, pull: int | None = None) -> GitHubItem:
        subject, body = _message(c["commit"]["message"])
        author = _commit_author(c)
        at = _utc(c["commit"]["committer"]["date"])
        text = f"{self.s.repo}@{c['sha'][:10]} on {where} by {author} at {at}: {subject}" + (f"\n{body}" if body else "")
        return self._item("commit", f"@{c['sha'][:10]}", at, subject, text, {author}, number=pull, author=author,
                          url=f"https://github.com/{self.s.repo}/commit/{c['sha']}",
                          activity=[{"at": at, "what": "commit", "by": author}])

    def pull(self, p: dict, reviews: list[dict] | None, commits: list[dict]) -> GitHubItem:
        """reviews: None when they weren't fetched, which is not the same as having none."""
        author, title, at = _login(p.get("user")), _clean(p["title"]), _utc(p["created_at"])
        act = [{"at": at, "what": "pr_opened", "by": author}]
        # A review still being written has no submitted_at.
        done = [r for r in reviews or [] if r.get("submitted_at")]
        act += [{"at": _utc(r["submitted_at"]), "what": f"review_{r['state'].lower()}", "by": _login(r.get("user"))}
                for r in done]
        act += [{"at": _utc(c["commit"]["committer"]["date"]), "what": "commit", "by": _commit_author(c)}
                for c in commits]
        if p.get("merged_at"):
            act.append({"at": _utc(p["merged_at"]), "what": "pr_merged", "by": author})
        elif p.get("closed_at"):
            act.append({"at": _utc(p["closed_at"]), "what": "closed", "by": author})
        state = "merged" if p.get("merged_at") else "draft" if p["state"] == "open" and p.get("draft") else p["state"]
        lines = [f"{self.s.repo}#{p['number']} {title} by {author} ({state})",
                 f"Opened {at} | Merged {_utc(p['merged_at']) if p.get('merged_at') else None} | "
                 f"Branch {p['head']['ref']} -> {p['base']['ref']}"]
        lines += [f"{a['at']} review by {a['by']}: {a['what'][7:]}" for a in act if a["what"].startswith("review_")]
        if reviews is None:
            lines.append("Reviews: not synced")
        elif not done:
            lines.append("Reviews: none")
        lines.append(f"Body: {_body(p.get('body'))}")
        return self._item("pull_request", f"#{p['number']}", at, title, "\n".join(lines),
                          {author, *(a["by"] for a in act)}, number=p["number"], author=author,
                          draft=bool(p.get("draft")), url=f"https://github.com/{self.s.repo}/pull/{p['number']}",
                          activity=act)

    def issue(self, i: dict) -> GitHubItem:
        author, title, at = _login(i.get("user")), _clean(i["title"]), _utc(i["created_at"])
        act = [{"at": at, "what": "issue_opened", "by": author}]
        if i.get("closed_at"):
            act.append({"at": _utc(i["closed_at"]), "what": "closed", "by": _login(i.get("closed_by"))})
        who = [_login(a) for a in i.get("assignees") or []]
        text = (f"{self.s.repo}#{i['number']} {title} by {author} ({i['state']})\n"
                f"Opened {at} | Closed {_utc(i['closed_at']) if i.get('closed_at') else None} | "
                f"Assigned to {', '.join(who) or 'nobody'} | Labels {', '.join(x['name'] for x in i.get('labels', [])) or 'none'}\n"
                f"Body: {_body(i.get('body'))}")
        return self._item("issue", f"#{i['number']}", at, title, text, {author, *who}, number=i["number"], author=author,
                          url=f"https://github.com/{self.s.repo}/issues/{i['number']}", activity=act)
