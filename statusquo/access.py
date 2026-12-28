"""Who may see what. Runs before anything is handed to the model.

Rules (from world.json, the single source of truth):
  director        every feature
  em, dev         features owned by their team
  pm, designer    features they are assigned to
  people          you may see a person's work only on features you can see

An evidence item is visible only if its scope is non-empty and every feature in it is
visible to the viewer. Attendance does not grant access: being in the director review
does not let the Mobile EM read the Billing part of it later.

Two layers:
  1. permit()      the rule above, on each item's scope
  2. LeakGuard     scans the text of every permitted item for markers of features the
                   viewer can't see (ticket keys, feature names, aliases) and drops the
                   item if it finds one. This catches tagging mistakes. It should never
                   fire; the tests assert that it doesn't.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from .corpus import Evidence, Tagger


@dataclass(frozen=True)
class Viewer:
    id: str
    name: str
    role: str
    team: str | None
    features: frozenset[str]

    @classmethod
    def of(cls, source, person_id: str) -> "Viewer":
        """source: anything with a .world (Corpus or IndexStore)."""
        p = next((p for p in source.world["people"] if p["id"] == person_id), None)
        if p is None:  # unknown user: sees nothing
            return cls(person_id, person_id, "unknown", None, frozenset())
        return cls(p["id"], p["name"], p["role"], p.get("team"),
                   frozenset(source.world["access"].get(person_id, [])))


def permit(viewer: Viewer, item: Evidence) -> bool:
    return bool(item.scope) and item.scope <= viewer.features


class LeakGuard:
    """Second layer: re-read the text of a permitted item and refuse it if it names a
    feature the viewer can't see. Uses the same tagger as the corpus, run fresh on the
    final text, so a bug in scope bookkeeping (segment ids, merges) can't slip through."""

    def __init__(self, source):
        self.tagger = Tagger(source.world, source.ticket_feature)
        # The markers in a text don't depend on who is asking; the comparison below does.
        self._markers = lru_cache(maxsize=8192)(self.tagger.matches)

    def check(self, viewer: Viewer, item: Evidence) -> list[str]:
        return [marker for marker, fid in self._markers(item.title + "\n" + item.text)
                if fid not in viewer.features]
