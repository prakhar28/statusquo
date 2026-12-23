"""Connected repositories (config/connectors.json).

Each repository becomes one feature, so the one access rule covers it: a person sees an
item only if they may see every feature it is about. The feature is visible to directors
and to the owning team's EM, PM and engineers.

Off unless STATUSQUO_GITHUB=1. Off, the world is exactly data/world.json, which is what the
committed evals measure.
"""
from __future__ import annotations

import copy
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from synth import config as _config  # noqa: F401  (loads config/.env)

PATH = Path(__file__).resolve().parents[2] / "config" / "connectors.json"
REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+")
FEATURE_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
TEAM_ROLES = {"em", "pm", "dev"}


@dataclass(frozen=True)
class RepoSource:
    repo: str                       # owner/name
    feature: str                    # the feature id its items are tagged with
    name: str
    team: str                       # whose EM, PM and engineers may see it
    aliases: tuple[str, ...] = ()
    people: dict[str, str] = field(default_factory=dict)   # GitHub login -> person id


def enabled() -> bool:
    return os.environ.get("STATUSQUO_GITHUB", "0").strip().lower() in {"1", "true", "yes", "on"}


def load_sources(path: Path | None = None) -> list[RepoSource]:
    out = []
    for c in json.loads((path or PATH).read_text()).get("github", []):
        s = RepoSource(c["repo"], c["feature"], c["name"], c["team"], tuple(c.get("aliases", [])),
                       dict(c.get("people", {})))
        if not REPO_RE.fullmatch(s.repo) or s.repo.split("/")[1] in {".", ".."}:
            raise ValueError(f"connectors.json: {s.repo!r} is not owner/name")
        if not FEATURE_RE.fullmatch(s.feature):
            raise ValueError(f"connectors.json: bad feature id {s.feature!r}")
        out.append(s)
    for what in ("repo", "feature"):
        vals = [getattr(s, what).lower() for s in out]
        if len(vals) != len(set(vals)):
            raise ValueError(f"connectors.json: the same {what} is listed twice")
    return out


def overlay(world: dict, sources: list[RepoSource]) -> dict:
    """The world plus one feature per connected repository. Never changes the input."""
    w = copy.deepcopy(world)
    known, teams = {f["id"] for f in w["features"]}, {t["id"] for t in w["teams"]}
    people = {p["id"] for p in w["people"]}
    for s in sources:
        if s.feature in known:
            raise ValueError(f"connectors.json: feature {s.feature!r} already exists")
        if s.team not in teams:
            raise ValueError(f"connectors.json: unknown team {s.team!r}")
        if not set(s.people.values()) <= people:
            raise ValueError(f"connectors.json: {s.repo} maps a login to an unknown person")
        known.add(s.feature)
        w["features"].append({"id": s.feature, "name": s.name, "team": s.team, "target_date": None,
                              "repo": s.repo, "aliases": [s.repo, *s.aliases], "connected": True})
        for p in w["people"]:
            if p["role"] == "director" or (p["role"] in TEAM_ROLES and p.get("team") == s.team):
                w["access"].setdefault(p["id"], []).append(s.feature)
    return w


def connected_features(world: dict) -> set[str]:
    return {f["id"] for f in world["features"] if f.get("connected")}
