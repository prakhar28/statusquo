"""Turn the raw artifacts into evidence items, each tagged with the features it touches.

An evidence item is the unit the permission filter works on. Every item carries a
`scope`: the set of features its content is about. A viewer may see an item only if
they may see *every* feature in its scope (see access.py). So tagging decides safety:
under-tagging leaks, over-tagging only hides. When in doubt we tag more.

Granularity:
  Jira issue (with changelog + comments) .... 1 item
  GitHub commit / pull request .............. 1 item each
  Slack thread .............................. 1 item
  Figma comment thread ...................... 1 item
  Single-team meeting ....................... 1 item
  Cross-team meeting (EM/PM sync, director).. 1 item per contiguous segment of lines with
                                              the same scope, so a Mobile EM sees the Mobile
                                              part of the director review and nothing else
  Calendar event ............................ 1 item (cross-team events are skipped: their
                                              segments already carry the title and time)
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Iterable

DATA = Path(__file__).resolve().parent.parent / "data"

# Hand-curated aliases. Bare words that are also idioms are left out on purpose:
# "take that offline" and "SSO audit logs" both mis-tagged in the data.
# Hand-curated aliases. Feature names, ids and ticket keys are added automatically from
# world.json and jira.json. Keep these specific: a generic word here ("approval",
# "export") would over-tag and hide evidence from people who should see it.
ALIASES: dict[str, list[str]] = {
    "sso-scim": ["sso", "scim", "single sign-on", "single sign on", "saml", "okta",
                 "azure ad", "oidc", "identity provider", "idp", "just-in-time provisioning",
                 "jit provisioning", "user provisioning", "group sync"],
    "audit-log-export": ["audit log", "audit-log", "audit export", "export modal"],
    "usage-billing": ["usage-based billing", "usage based billing", "usage billing",
                      "metering", "metered", "kafka", "expense events", "usage aggregation",
                      "rebalance", "rebalances"],
    "self-serve-checkout": ["self-serve checkout", "self serve checkout", "self-serve",
                            "self serve", "checkout", "stripe tax", "plan picker",
                            "annual billing"],
    "mobile-approvals": ["mobile approvals", "mobile approval", "approvals", "approval inbox",
                         "apns", "push notification", "push notifications", "ios push"],
    "offline-mode": ["offline mode", "offline queue", "offline sync", "offline support"],
}

# Phrases that contain an alias but mean something else. They are matched first and
# consumed, so "budget approvals" doesn't tag Mobile approvals.
NOT_FEATURES = ["budget approvals", "expense approvals", "approval flow"]

# Team cues, used only to segment cross-team meetings ("Billing team, you're up").
TEAM_CUES = [
    r"\b(platform|billing|mobile)\s+(?:team|side|track|folks|pm|engineering|updates?|items?)\b",
    r"\b(?:for|on|from|to)\s+(?:the\s+)?(platform|billing|mobile)\b",
    r"#team-(platform|billing|mobile)\b",
    r"\b(platform|billing|mobile)\s+(?:is|are|has|have)\b",
]
TICKET_RE = re.compile(r"\b([A-Z]{2,6})-(\d{1,5})\b")


@dataclass(frozen=True)
class Evidence:
    id: str                 # citation id, e.g. "jira:PLAT-105", "meeting:M-empm_sync-d08#L5-L8"
    source: str             # jira | github | slack | figma | meeting | calendar
    kind: str               # issue, commit, pull_request, thread, segment, event, ...
    at: str                 # ISO date or datetime, used for as_of filtering and ordering
    scope: frozenset[str]   # features this item is about
    people: frozenset[str]  # person ids involved (authors, assignees, speakers, attendees)
    title: str
    text: str

    def to_dict(self) -> dict:
        return {"id": self.id, "source": self.source, "kind": self.kind, "at": self.at,
                "scope": sorted(self.scope), "people": sorted(self.people),
                "title": self.title, "text": self.text}


# --------------------------------------------------------------------------- loading

@dataclass
class Corpus:
    world: dict
    items: list[Evidence]
    ticket_feature: dict[str, str]
    markers: dict[str, list[str]] = field(default_factory=dict)  # feature -> phrases

    @property
    def features(self) -> list[str]:
        return [f["id"] for f in self.world["features"]]


def _load(p: Path):
    return json.loads(p.read_text())


@lru_cache(maxsize=4)
def load_corpus(data_dir: str | None = None) -> Corpus:
    d = Path(data_dir) if data_dir else DATA
    world = _load(d / "world.json")
    jira = _load(d / "artifacts" / "jira.json")
    github = _load(d / "artifacts" / "github.json")
    calendar = _load(d / "artifacts" / "calendar.json")
    transcripts = [_load(p) for p in sorted((d / "artifacts" / "transcripts").glob("*.json"))]
    slack = [_load(p) for p in sorted((d / "artifacts" / "slack").glob("*.json"))]
    figma = [_load(p) for p in sorted((d / "artifacts" / "figma").glob("*.json"))]

    ticket_feature = {}
    for issue in jira["issues"]:
        feats = [l for l in issue["labels"] if l in {f["id"] for f in world["features"]}]
        if len(feats) == 1:
            ticket_feature[issue["key"]] = feats[0]
    tagger = Tagger(world, ticket_feature)
    b = _Builder(world, tagger)
    items: list[Evidence] = []
    items += b.jira(jira)
    items += b.github(github)
    items += b.slack(slack)
    items += b.figma(figma)
    items += b.meetings(transcripts)
    items += b.calendar(calendar)
    ids = [i.id for i in items]
    assert len(ids) == len(set(ids)), "duplicate evidence ids"
    return Corpus(world, items, ticket_feature, tagger.phrases)


# --------------------------------------------------------------------------- tagging

class Tagger:
    """Find which features a piece of text talks about. Longest phrase wins, and a matched
    span is consumed, so "usage-based billing" is not also read as the Billing team."""

    def __init__(self, world: dict, ticket_feature: dict[str, str]):
        self.world = world
        self.ticket_feature = ticket_feature
        self.team_features = {t["id"]: frozenset(f["id"] for f in world["features"]
                                                 if f["team"] == t["id"] and not f.get("connected"))
                              for t in world["teams"]}
        phrases: dict[str, list[str]] = {}
        for f in world["features"]:
            ps = {f["name"].lower(), f["id"].replace("-", " "), f["id"]}
            ps.update(a.lower() for a in ALIASES.get(f["id"], []))
            ps.update(a.lower() for a in f.get("aliases", []))   # connected repositories
            phrases[f["id"]] = sorted(ps, key=len, reverse=True)
        self.phrases = phrases
        pairs = [(p, fid) for fid, ps in phrases.items() for p in ps] + [(p, None) for p in NOT_FEATURES]
        pairs.sort(key=lambda x: -len(x[0]))
        self._re = re.compile(r"(?<![\w-])(?:" + "|".join(re.escape(p) for p, _ in pairs) + r")(?![\w-])")
        self._phrase_to_feature = {p: fid for p, fid in pairs}
        self._team_res = [re.compile(r, re.I) for r in TEAM_CUES]

    def matches(self, text: str) -> list[tuple[str, str]]:
        """(marker, feature) for every ticket key and alias found in text."""
        found: list[tuple[str, str]] = []
        for m in TICKET_RE.finditer(text):
            fid = self.ticket_feature.get(m.group(0))
            if fid:
                found.append((m.group(0), fid))
        for m in self._re.finditer(text.lower()):
            fid = self._phrase_to_feature[m.group(0)]
            if fid:
                found.append((m.group(0), fid))
        return found

    def features(self, text: str) -> set[str]:
        return {fid for _, fid in self.matches(text)}

    def team_cues(self, text: str) -> set[str]:
        """Teams named in text, ignoring words inside feature names ("usage-based billing
        is" is about the feature, not the Billing team)."""
        masked = self._re.sub(lambda m: "_" * len(m.group(0)), text.lower())
        out: set[str] = set()
        for r in self._team_res:
            for m in r.finditer(masked):
                out |= self.team_features[m.group(1).lower()]
        return out


# --------------------------------------------------------------------------- building

_SENT = re.compile(r"(?<=[.!?])\s+(?=[A-Z\[\"'])")


def _sentences(text: str) -> list[str]:
    return [x for x in _SENT.split(text.strip()) if x] or [text]


def _fmt_lines(lines: Iterable[dict]) -> str:
    return "\n".join(f"[{l.get('t', '')}] {l['speaker']}: {l['text']}" for l in lines)


class _Builder:
    def __init__(self, world: dict, tagger: Tagger):
        self.world = world
        self.tag = tagger
        self.people = {p["id"]: p for p in world["people"]}
        self.by_name = {p["name"]: p["id"] for p in world["people"]}
        self.features = {f["id"]: f for f in world["features"]}
        self.team_features = tagger.team_features
        self.channel_scope: dict[str, frozenset[str]] = {}
        for t in world["teams"]:
            self.channel_scope[t["slack"]] = self.team_features[t["id"]]
        for f in world["features"]:
            if f.get("slack_channel"):      # a connected repository has none
                self.channel_scope[f["slack_channel"]] = frozenset([f["id"]])

    def _pid(self, name_or_id: str | None) -> str | None:
        if name_or_id in self.people:
            return name_or_id
        return self.by_name.get(name_or_id or "")

    def _person_features(self, pid: str | None) -> frozenset[str]:
        p = self.people.get(pid or "")
        if p and p["role"] in ("em", "pm", "dev") and p["team"] in self.team_features:
            return self.team_features[p["team"]]
        return frozenset()

    # Jira --------------------------------------------------------------
    def jira(self, jira: dict) -> list[Evidence]:
        out = []
        for i in jira["issues"]:
            body = [f"{i['key']} [{i['issuetype']}] {i['summary']}",
                    f"Status: {i['status']} | Assignee: {i['assignee']} | Due: {i.get('duedate')} | "
                    f"Epic: {i.get('epic')} | Created: {i['created']} | Updated: {i['updated']}",
                    f"Description: {i.get('description') or ''}"]
            body += [f"{c['at']} {c['author']} changed {c['field']}: {c['from']} -> {c['to']}" for c in i["changelog"]]
            body += [f"{c['at']} comment by {c['author']}: {c['body']}" for c in i["comments"]]
            text = "\n".join(body)
            scope = set(l for l in i["labels"] if l in self.features) | self.tag.features(text)
            people = {i["assignee"], i["reporter"], *(c["author"] for c in i["changelog"]),
                      *(c["author"] for c in i["comments"])}
            out.append(Evidence(f"jira:{i['key']}", "jira", "issue", i["updated"], frozenset(scope),
                                frozenset(p for p in people if p in self.people), i["summary"], text))
        return out

    # GitHub ------------------------------------------------------------
    def github(self, gh: dict) -> list[Evidence]:
        out = []
        for c in gh["commits"]:
            text = f"{c['repo']}@{c['sha'][:10]} on {c['branch']} by {c['author']} at {c['at']}: {c['message']}"
            scope = self.tag.features(text) | ({self.tag.ticket_feature[c["ticket"]]} if c.get("ticket") in self.tag.ticket_feature else set())
            out.append(Evidence(f"github:commit:{c['repo']}@{c['sha'][:10]}", "github", "commit", c["at"],
                                frozenset(scope), frozenset({c["author"]}), c["message"], text))
        for pr in gh["pull_requests"]:
            lines = [f"{pr['repo']}#{pr['number']} {pr['title']} by {pr['author']} ({pr['state']})",
                     f"Opened {pr['created_at']} | Merged {pr.get('merged_at')} | Branch {pr['branch']} -> {pr['base']}",
                     f"Body: {pr.get('body') or ''}"]
            lines += [f"{r['at']} review by {r['reviewer']}: {r['state']}" for r in pr.get("reviews", [])]
            text = "\n".join(lines)
            scope = self.tag.features(text) | ({self.tag.ticket_feature[pr["ticket"]]} if pr.get("ticket") in self.tag.ticket_feature else set())
            people = {pr["author"], *pr.get("requested_reviewers", []), *(r["reviewer"] for r in pr.get("reviews", []))}
            out.append(Evidence(f"github:pr:{pr['repo']}#{pr['number']}", "github", "pull_request",
                                pr.get("merged_at") or pr["created_at"], frozenset(scope),
                                frozenset(p for p in people if p in self.people), pr["title"], text))
        return out

    # Slack -------------------------------------------------------------
    def slack(self, threads: list[dict]) -> list[Evidence]:
        out = []
        for s in threads:
            msgs = s["content"]["messages"]
            text = f"{s['channel']} thread started {s['start']}\n" + "\n".join(
                f"{m.get('ts', '')} {m['user']}: {m['text']}" for m in msgs)
            # Team and feature channels start from their own scope; company-wide channels
            # (#incidents, #announcements) start empty and rely on content.
            scope = set(self.channel_scope.get(s["channel"], frozenset())) | self.tag.features(text)
            people = {self._pid(m["user"]) for m in msgs} | set(s.get("participants", []))
            out.append(Evidence(f"slack:{s['id']}", "slack", "thread", s["start"], frozenset(scope),
                                frozenset(p for p in people if p), f"{s['channel']} ({s['date']})", text))
        return out

    # Figma -------------------------------------------------------------
    def figma(self, files: list[dict]) -> list[Evidence]:
        out = []
        for f in files:
            for th in f["content"]["threads"]:
                comments = th["comments"]
                text = f"Figma file '{f['file']}', thread {th['index']} ({th.get('date')})\n" + "\n".join(
                    f"{c['user']}: {c['text']}" for c in comments)
                scope = {f["feature"]} | self.tag.features(text)
                people = {self._pid(c["user"]) for c in comments}
                out.append(Evidence(f"figma:{f['id']}#{th['index']}", "figma", "comment_thread",
                                    th.get("date") or "", frozenset(scope),
                                    frozenset(p for p in people if p), f["file"], text))
        return out

    # Meetings ----------------------------------------------------------
    def meetings(self, transcripts: list[dict]) -> list[Evidence]:
        out = []
        for m in transcripts:
            lines = m["content"]["lines"]
            attendees = set(m.get("attendees", []))
            header = f"{m['title']} ({m['kind']}), {m['start']}, attendees: {', '.join(sorted(attendees))}"
            if m.get("feature"):
                base = {m["feature"]}
            elif m.get("team"):
                base = set(self.team_features[m["team"]])
            else:
                base = set()  # cross-team meeting: no default topic
            text = _fmt_lines(lines)
            whole = base | self.tag.features(text)
            if base and len(whole) == 1:
                speakers = {self._pid(l["speaker"]) for l in lines}
                out.append(Evidence(f"meeting:{m['id']}", "meeting", m["kind"], m["start"], frozenset(whole),
                                    frozenset(p for p in attendees | speakers if p), m["title"],
                                    header + "\n" + text))
            else:
                out += self._segments(m, lines, header, frozenset(base) or None)
        return out

    def _segments(self, m: dict, lines: list[dict], header: str,
                  base: frozenset[str] | None) -> list[Evidence]:
        """Split a meeting that spans several features into same-scope runs of sentences.

        Team standups (a team's two features) and cross-team meetings (EM/PM sync,
        director review) both land here. Units are sentences, so "On the mobile side
        we're on plan. Mobile approvals is on track for Nov 6." gives the second
        sentence to the approvals designer without the first.

        A sentence that names features or a team gets that scope and becomes the
        running topic. In a team standup the topic resets to the team's scope at every
        change of speaker (each person gives their own update). A sentence that names nothing inherits the running topic, unless
        its speaker is on a team outside that topic; then it gets both, so only someone
        who may see both sees it. Before any topic is named, the meeting's base scope
        applies (a team standup: the team's features); with no base, the first topic
        named. Fail closed: when unsure, the scope grows and fewer people see the text.
        """
        units: list[tuple[int, dict, str]] = []
        for i, l in enumerate(lines):
            for sent in _sentences(l["text"]):
                units.append((i, l, sent))
        scopes: list[frozenset[str] | None] = []
        running: frozenset[str] | None = None
        prev_speaker = None
        for _, l, sent in units:
            if base is not None and l["speaker"] != prev_speaker:
                running = None  # standup: a new speaker starts from the team scope
            prev_speaker = l["speaker"]
            named = self.tag.features(sent) | self.tag.team_cues(sent)
            if named:
                running = frozenset(named)
                scopes.append(running)
                continue
            spk = self._person_features(self._pid(l["speaker"]))
            topic = running or base
            if topic is not None and spk and not (spk & topic):
                scopes.append(topic | spk)
            else:
                scopes.append(topic)
        first = base or next((s for s in scopes if s is not None), None) or frozenset(self.features)
        scopes = [s if s is not None else first for s in scopes]

        out, start = [], 0
        for idx in range(1, len(units) + 1):
            if idx == len(units) or scopes[idx] != scopes[start]:
                chunk = units[start:idx]
                lo, hi = chunk[0][0] + 1, chunk[-1][0] + 1
                merged: list[dict] = []
                for li, l, sent in chunk:
                    if merged and merged[-1]["_i"] == li:
                        merged[-1]["text"] += " " + sent
                    else:
                        merged.append({"_i": li, "t": l.get("t", ""), "speaker": l["speaker"], "text": sent})
                speakers = {self._pid(x["speaker"]) for x in merged}
                n = sum(1 for e in out if e.id.startswith(f"meeting:{m['id']}#L{lo}-L{hi}"))
                sid = f"meeting:{m['id']}#L{lo}-L{hi}" + (f".{n + 1}" if n else "")
                out.append(Evidence(sid, "meeting", "segment", m["start"], scopes[start],
                                    frozenset(p for p in speakers if p),
                                    f"{m['title']} (lines {lo}-{hi})", header + "\n" + _fmt_lines(merged)))
                start = idx
        return out

    # Calendar ----------------------------------------------------------
    def calendar(self, cal: dict) -> list[Evidence]:
        out = []
        for e in cal["events"]:
            if e.get("feature"):
                scope = frozenset([e["feature"]])
            elif e.get("team"):
                scope = self.team_features[e["team"]]
            else:
                continue  # cross-team: covered by the meeting segments
            att = [a["person"] for a in e["attendees"]]
            text = (f"{e['title']} ({e['kind']}) {e['start']} - {e['end']}, organizer {e['organizer']}\n"
                    + "Attendees: " + ", ".join(f"{a['person']} ({a['response']})" for a in e["attendees"]))
            out.append(Evidence(f"calendar:{e['id']}", "calendar", "event", e["start"], scope,
                                frozenset(att), e["title"], text))
        return out
