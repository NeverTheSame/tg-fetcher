"""In-memory draft store for the confirm-before-save flow.

A draft holds everything we've already computed for a shared link
(fetched page + LLM extraction) so the user can preview before we
write to Postgres. Drafts live only in process memory; restarting
the bot clears them and the user just resends the link.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field

from .link_processor import FetchedPage
from .llm import Extraction


DRAFT_TTL_SECONDS = 60 * 60  # 1 hour


@dataclass
class Draft:
    id: str
    url: str
    page: FetchedPage
    source: str
    extraction: Extraction
    created_at: float = field(default_factory=time.time)


class DraftStore:
    def __init__(self) -> None:
        self._drafts: dict[str, Draft] = {}

    def add(
        self,
        *,
        url: str,
        page: FetchedPage,
        source: str,
        extraction: Extraction,
    ) -> Draft:
        self._gc()
        draft_id = uuid.uuid4().hex[:10]
        draft = Draft(
            id=draft_id,
            url=url,
            page=page,
            source=source,
            extraction=extraction,
        )
        self._drafts[draft_id] = draft
        return draft

    def get(self, draft_id: str) -> Draft | None:
        self._gc()
        return self._drafts.get(draft_id)

    def update(self, draft_id: str, **changes) -> Draft | None:
        draft = self._drafts.get(draft_id)
        if not draft:
            return None
        for key, value in changes.items():
            setattr(draft, key, value)
        return draft

    def discard(self, draft_id: str) -> None:
        self._drafts.pop(draft_id, None)

    def _gc(self) -> None:
        now = time.time()
        stale = [k for k, v in self._drafts.items() if now - v.created_at > DRAFT_TTL_SECONDS]
        for k in stale:
            del self._drafts[k]
