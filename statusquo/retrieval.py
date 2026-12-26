"""Given an asker and a question, return the evidence the asker may see. No model calls.

Order of operations (permissions first, relevance second):
  1. Resolve the asker to a Viewer from world.json (unknown -> sees nothing). No
     evidence has been read yet.
  2. Read what the question is about: features, teams and people it names.
  3. Refuse if it names only things the asker can't see. A refusal returns no evidence
     and a reason that names nothing the question didn't already name.
  4. Open only the index partitions inside the asker's access that touch the topic
     (store.py). Restricted evidence is never read. Then filter by topic and as_of.
  5. Run the leak guard on what's left.
Only the result of step 5 may be put in a prompt.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .access import LeakGuard, Viewer, permit
from .corpus import Evidence, Tagger
from .store import IndexStore

TEAM_WORD = re.compile(r"\b(platform|billing|mobile)\b", re.I)
REFUSAL = "You don't have access to that. Ask someone on the owning team, or your director."

PARTIAL = "Part of your question is about something outside your access, so it isn't answered here."


@dataclass
class Topic:
    features: set[str] = field(default_factory=set)
    teams: set[str] = field(default_factory=set)
    people: set[str] = field(default_factory=set)

    @property
    def empty(self) -> bool:
        return not (self.features or self.teams or self.people)


@dataclass
class Retrieval:
    asker: str
    question: str
    as_of: str | None
    refused: bool
    reason: str | None
    topic_features: list[str]          # features the evidence was drawn from (all visible)
    evidence: list[Evidence]
    audit: dict                        # counts only; safe to log, never sent to the model

    def to_dict(self) -> dict:
        return {"asker": self.asker, "question": self.question, "as_of": self.as_of,
                "refused": self.refused, "reason": self.reason,
                "topic_features": self.topic_features,
                "evidence": [e.to_dict() for e in self.evidence], "audit": self.audit}

    def prompt_context(self) -> str:
        """The only text that may go to the model."""
        if self.refused:
            return ""
        return "\n\n".join(f"<evidence id=\"{e.id}\" source=\"{e.source}\" at=\"{e.at}\">\n{e.text}\n</evidence>"
                           for e in self.evidence)


class Retriever:
    def __init__(self, store: IndexStore | None = None):
        self.store = store or IndexStore()
        self.guard = LeakGuard(self.store)
        w = self.store.world
        self.tagger = Tagger(w, self.store.ticket_feature)
        # A connected repository runs on today's date, the synthetic data on October's, so it
        # is only read when the question names it: not for "the Platform team" or "everything".
        self.connected = {f["id"] for f in w["features"] if f.get("connected")}
        self.team_features = {t["id"]: {f["id"] for f in w["features"] if f["team"] == t["id"]} - self.connected
                              for t in w["teams"]}
        self.names: dict[str, str] = {}
        for p in w["people"]:
            self.names[p["name"].lower()] = p["id"]
            self.names[p["name"].split()[0].lower()] = p["id"]
        self._name_re = re.compile(r"\b(" + "|".join(sorted(map(re.escape, self.names), key=len, reverse=True)) + r")\b")
        self.person_features = self.store.person_features

    # ---------------------------------------------------------------- topic
    def topic(self, question: str, asker: str) -> Topic:
        t = Topic(features=self.tagger.features(question))
        for m in TEAM_WORD.finditer(question):
            team = m.group(1).lower()
            # "usage-based billing" already named a feature; don't also read it as the team
            if team == "billing" and t.features & self.team_features["billing"]:
                continue
            if team == "mobile" and t.features & self.team_features["mobile"]:
                continue
            t.teams.add(team)
        for m in self._name_re.finditer(question.lower()):
            pid = self.names[m.group(1)]
            if pid != asker:
                t.people.add(pid)
        return t

    # ---------------------------------------------------------------- main
    def plan(self, asker: str, question: str) -> tuple[Viewer, set[str], set[str]]:
        """Steps 1-3, before any evidence is read: (viewer, features wanted, people filter).
        An empty `wanted` means refuse."""
        viewer = Viewer.of(self.store, asker)
        topic = self.topic(question, asker)
        visible = viewer.features

        wanted: set[str] = set()
        named_any = False
        if topic.features:
            named_any = True
            wanted |= topic.features & visible
        for team in topic.teams:
            named_any = True
            wanted |= self.team_features[team] & visible
        person_filter: set[str] = set()
        for pid in topic.people:
            named_any = True
            shared = self.person_features.get(pid, set()) & visible
            if shared:
                wanted |= shared
                person_filter.add(pid)
        if not named_any:
            wanted = set(visible) - self.connected   # "what's going on?" -> everything they can see
        return viewer, wanted, person_filter

    def partly_outside(self, viewer: Viewer, question: str) -> bool:
        """The question names a feature or a whole team the asker can't see. Only what it named counts:
        a team they can partly see doesn't, because saying so would reveal that it has other work. People
        don't count either: "Elena asked me to check" isn't a question about Elena."""
        topic = self.topic(question, viewer.id)
        return bool(topic.features - viewer.features) or any(
            not self.team_features[t] & viewer.features for t in topic.teams)

    def retrieve(self, asker: str, question: str, as_of: str | None = None,
                 max_items: int | None = None) -> Retrieval:
        viewer, wanted, person_filter = self.plan(asker, question)

        audit = {"index_items": self.store.total_items}
        if not wanted:
            # Refused before a single evidence file is opened.
            audit.update(partitions_read=0, permitted=0, released=0, guard_dropped=0)
            return Retrieval(asker, question, as_of, True, REFUSAL, [], [], audit)

        keys, loaded = self._read(viewer, wanted, as_of)
        permitted = [e for e in loaded if permit(viewer, e)]   # belt and braces: should be all
        on_topic = [e for e in permitted if e.scope & wanted]
        if person_filter:
            on_topic = [e for e in on_topic if e.people & person_filter or self._mentions(e, person_filter)]
        if as_of:
            on_topic = [e for e in on_topic if (e.at or "")[:10] <= as_of]

        released, dropped = [], 0
        for e in on_topic:
            if self.guard.check(viewer, e):
                dropped += 1
            else:
                released.append(e)
        released.sort(key=lambda e: (e.at or "", e.id), reverse=True)
        if max_items is not None:
            released = released[:max_items]
        audit.update(partitions_read=len(keys), loaded=len(loaded), permitted=len(permitted),
                     on_topic=len(on_topic),
                     guard_dropped=dropped, released=len(released),
                     released_chars=sum(len(e.text) for e in released))
        return Retrieval(asker, question, as_of, False, None, sorted(wanted), released, audit)

    def _read(self, viewer: Viewer, wanted: set[str], as_of: str | None) -> tuple[list[str], list[Evidence]]:
        """Read only partitions inside the asker's access that touch the topic.
        Returns (what was opened, items). The Postgres retriever overrides this."""
        keys = [k for k in self.store.partitions_within(viewer.features)
                if set(self.store.manifest["partitions"][k]["scope"]) & wanted]
        return keys, [e for k in keys for e in self.store.load(k)]

    def _mentions(self, e: Evidence, pids: set[str]) -> bool:
        low = e.text.lower()
        return any(self._person_name(p).lower() in low for p in pids)

    def _person_name(self, pid: str) -> str:
        return next(p["name"] for p in self.store.world["people"] if p["id"] == pid)


def retrieve(asker: str, question: str, as_of: str | None = None, max_items: int | None = None) -> Retrieval:
    return Retriever().retrieve(asker, question, as_of, max_items)
