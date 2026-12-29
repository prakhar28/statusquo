"""What a connector writes (Source) and what it returns (Item, Batch)."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime

from ..corpus import Evidence


@dataclass(frozen=True)
class Item:
    """One thing from the tool. `evidence.scope` is its access tag: the features it is about. A person
    sees it only if they may see all of them, so when in doubt, tag more."""
    evidence: Evidence
    updated: str                        # ISO time: an older copy never replaces a newer one
    url: str | None = None              # where a citation leads
    facts: dict = field(default_factory=dict)       # what checks and the connector itself need, never shown

    @property
    def id(self) -> str:
        return self.evidence.id


@dataclass(frozen=True)
class Known:
    """What the database already holds about an item."""
    updated: datetime
    read_at: datetime
    facts: dict


@dataclass
class Batch:
    items: list[Item]
    gone: set[str] = field(default_factory=set)     # ids that no longer exist, or may no longer be read
    counts: dict = field(default_factory=dict)      # for the log and the Connections list
    notes: list[str] = field(default_factory=list)  # what a person should know: a list that was cut short


class Source(ABC):
    """One connected account: a repository, a site, a workspace."""

    connector: str                      # the Spec's name
    account: str
    only_one = True                     # refuse to mix two accounts of this connector in one database
    searchable = False                  # its text goes into the search by meaning
    scope: tuple[str, ...] = ()         # features someone must see to know this account is connected; (): everyone

    @abstractmethod
    def read(self, since: datetime | None, known: dict[str, Known]) -> Batch:
        """Fetch and tag, without touching the database. since None: everything. An error raises
        ConnectorError, and then nothing is stored. Leaving something out must never look like it
        was deleted: only what is in `gone` is removed."""

    def prepare(self, cur) -> None:
        """Before every read: what must be up to date even if the read fails, like who has access."""

    def rules(self) -> str:
        """Whatever decides the tags. When it changes, everything is read and tagged again."""
        return ""

    def save(self, cur, batch: Batch) -> None:
        """In one transaction. Override to keep facts in tables of your own as well."""
        from .sync import remove_items, store_items
        store_items(cur, self, batch.items)
        remove_items(cur, self, batch.gone)

    @property
    def requests(self) -> int:
        return 0
