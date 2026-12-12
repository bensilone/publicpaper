"""Extension points that this MVP deliberately does not implement.

The contamination web (media and policy tracing), research leads, a paid API,
and running authors' code are out of scope. These protocols are the seams a
later change should implement, instead of overloading check submissions or
the public paper page.

Nothing in the running service calls these types.
"""

from __future__ import annotations

from typing import Protocol


class ContaminationTracer(Protocol):
    def trace(self, doi: str) -> dict:
        """Record where a confirmed finding was cited. Not implemented."""


class ResearchLeadSink(Protocol):
    def write_lead(self, paper_id: str, note: str) -> None:
        """Queue a follow-up question. Not implemented."""


class PaidApiGate(Protocol):
    def allow(self, token: str, route: str) -> bool:
        """Meter a paid API. Not implemented. The public API is open."""


class AuthorCodeRunner(Protocol):
    def run(self, paper_id: str, repository_url: str) -> dict:
        """Execute code that came with a paper. Not implemented."""
