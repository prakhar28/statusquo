"""The evidence index, split by scope, so a request reads only what the asker may see.

Two phases:

  Indexing (offline, once per dataset, no user, no model)
      python -m statusquo index
      Reads every artifact, tags each evidence item with the features it is about
      (corpus.py), and writes one file per distinct scope:
          data/index/manifest.json
          data/index/partitions/<feature>+<feature>.jsonl
      This is the only step that reads all the data. It's committed like the rest of
      the generated data, and a test fails if it's out of date.

  Requests (IndexStore)
      The asker's access is resolved from world.json first. Only partitions whose
      scope is inside that access are ever opened. Restricted evidence never enters
      the request's memory, let alone the prompt. `opened` records every file read,
      so tests can prove it.

The manifest holds metadata only: partition scopes, item counts, which feature each
ticket key belongs to (for the leak guard), and which features each person has worked
on (for "what is X working on?" routing). No evidence text.
"""
from __future__ import annotations

import json
from pathlib import Path

from .corpus import DATA, Evidence, load_corpus

INDEX = DATA / "index"
INDEX_VERSION = 1


def scope_key(scope) -> str:
    return "+".join(sorted(scope))


def build_index(out: Path = INDEX, data_dir: str | None = None) -> dict:
    corpus = load_corpus(data_dir)
    parts: dict[str, list[Evidence]] = {}
    for e in corpus.items:
        if not e.scope:
            continue  # never visible to anyone; don't even index it
        parts.setdefault(scope_key(e.scope), []).append(e)

    person_features: dict[str, set[str]] = {p["id"]: set() for p in corpus.world["people"]}
    teams = {t["id"]: t for t in corpus.world["teams"]}
    for f in corpus.world["features"]:
        t = teams[f["team"]]
        for pid in [t["em"], f["pm"], f["designer"], *f["devs"]]:
            person_features[pid].add(f["id"])
    for e in corpus.items:  # tickets owned or committed to also count (Liam moved to audit log)
        if e.kind in ("issue", "commit", "pull_request"):
            for pid in e.people:
                if pid in person_features:
                    person_features[pid] |= set(e.scope)

    pdir = out / "partitions"
    pdir.mkdir(parents=True, exist_ok=True)
    for old in pdir.glob("*.jsonl"):
        old.unlink()
    manifest = {
        "version": INDEX_VERSION,
        "items": sum(len(v) for v in parts.values()),
        "partitions": {},
        "ticket_feature": dict(sorted(corpus.ticket_feature.items())),
        "person_features": {k: sorted(v) for k, v in sorted(person_features.items())},
    }
    for key in sorted(parts):
        items = sorted(parts[key], key=lambda e: e.id)
        (pdir / f"{key}.jsonl").write_text("".join(json.dumps(e.to_dict(), sort_keys=True) + "\n" for e in items))
        manifest["partitions"][key] = {"scope": key.split("+"), "items": len(items), "file": f"partitions/{key}.jsonl"}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return manifest


class IndexStore:
    def __init__(self, index_dir: Path = INDEX, world_path: Path | None = None, sources: list | None = None):
        """sources: connected GitHub repositories, each added to the world as one feature.
        Default: config/connectors.json if STATUSQUO_GITHUB=1, otherwise none."""
        from .github.config import enabled, load_sources, overlay

        self.dir = Path(index_dir)
        self.world = json.loads((world_path or DATA / "world.json").read_text())
        if sources is None:
            sources = load_sources() if enabled() else []
        if sources:
            self.world = overlay(self.world, sources)
        m = json.loads((self.dir / "manifest.json").read_text())
        if m["version"] != INDEX_VERSION:
            raise RuntimeError("index is from another version; run: python -m statusquo index")
        self.manifest = m
        self.ticket_feature: dict[str, str] = m["ticket_feature"]
        self.person_features: dict[str, set[str]] = {k: set(v) for k, v in m["person_features"].items()}
        self.opened: list[str] = []          # every partition file read, for audits and tests
        self._cache: dict[str, list[Evidence]] = {}

    @property
    def features(self) -> list[str]:
        return [f["id"] for f in self.world["features"]]

    @property
    def total_items(self) -> int:
        return self.manifest["items"]

    def partitions_within(self, visible: frozenset[str] | set[str]) -> list[str]:
        """Partitions the viewer may read: non-empty scope, entirely inside their access."""
        return [k for k, p in self.manifest["partitions"].items() if p["scope"] and set(p["scope"]) <= set(visible)]

    def load(self, key: str) -> list[Evidence]:
        self.opened.append(key)
        if key not in self._cache:
            path = self.dir / self.manifest["partitions"][key]["file"]
            self._cache[key] = [_evidence(json.loads(line)) for line in path.read_text().splitlines() if line]
        return self._cache[key]


def _evidence(d: dict) -> Evidence:
    return Evidence(d["id"], d["source"], d["kind"], d["at"], frozenset(d["scope"]), frozenset(d["people"]),
                    d["title"], d["text"])
