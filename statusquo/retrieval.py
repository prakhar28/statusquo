"""Given an asker and a question, return the evidence the asker may see. No model calls.

Order of operations (permissions first, relevance second):
  1. Resolve the asker to a Viewer (unknown -> sees nothing).
  2. Read what the question is about: features, teams and people it names.
  3. Refuse if it names only things the asker can't see. A refusal returns no evidence
     and a reason that names nothing the question didn't already name.
  4. Filter the whole corpus by permission, then by topic and as_of date.
  5. Run the leak guard on what's left.
Only the result of step 5 may be put in a prompt.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .access import LeakGuard, Viewer, permit
from .corpus import Corpus, Evidence, Tagger, load_corpus

TEAM_WORD = re.compile(r"\b(platform|billing|mobile)\b", re.I)
REFUSAL = "You don't have access to that. Ask someone on the owning team, or your director."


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
    def __init__(self, corpus: Corpus | None = None):
        self.corpus = corpus or load_corpus()
        self.guard = LeakGuard(self.corpus)
        self.tagger = Tagger(self.corpus.world, self.corpus.ticket_feature)
        w = self.corpus.world
        self.team_features = {t["id"]: {f["id"] for f in w["features"] if f["team"] == t["id"]} for t in w["teams"]}
        self.names: dict[str, str] = {}
        for p in w["people"]:
            self.names[p["name"].lower()] = p["id"]
            self.names[p["name"].split()[0].lower()] = p["id"]
        self._name_re = re.compile(r"\b(" + "|".join(sorted(map(re.escape, self.names), key=len, reverse=True)) + r")\b")
        # a person's work = the features they're a member of
        self.person_features: dict[str, set[str]] = {p["id"]: set() for p in w["people"]}
        for f in w["features"]:
            t = next(t for t in w["teams"] if t["id"] == f["team"])
            for pid in [t["em"], f["pm"], f["designer"], *f["devs"]]:
                self.person_features[pid].add(f["id"])
        # tickets someone owned/committed to also count (e.g. Liam moved to audit log)
        for e in self.corpus.items:
            if e.source in ("jira", "github"):
                for pid in e.people:
                    if pid in self.person_features and e.kind in ("issue", "commit", "pull_request"):
                        self.person_features[pid] |= set(e.scope)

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
    def retrieve(self, asker: str, question: str, as_of: str | None = None,
                 max_items: int | None = None) -> Retrieval:
        viewer = Viewer.of(self.corpus, asker)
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
            wanted = set(visible)          # "what's going on?" -> everything they can see

        audit = {"corpus_items": len(self.corpus.items)}
        if not wanted:
            audit.update(permitted=0, released=0, guard_dropped=0)
            return Retrieval(asker, question, as_of, True, REFUSAL, [], [], audit)

        permitted = [e for e in self.corpus.items if permit(viewer, e)]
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
        audit.update(permitted=len(permitted), on_topic=len(on_topic),
                     withheld_by_permission=len(self.corpus.items) - len(permitted),
                     guard_dropped=dropped, released=len(released),
                     released_chars=sum(len(e.text) for e in released))
        return Retrieval(asker, question, as_of, False, None, sorted(wanted), released, audit)

    def _mentions(self, e: Evidence, pids: set[str]) -> bool:
        low = e.text.lower()
        return any(self._person_name(p).lower() in low for p in pids)

    def _person_name(self, pid: str) -> str:
        return next(p["name"] for p in self.corpus.world["people"] if p["id"] == pid)


def retrieve(asker: str, question: str, as_of: str | None = None, max_items: int | None = None) -> Retrieval:
    return Retriever().retrieve(asker, question, as_of, max_items)
