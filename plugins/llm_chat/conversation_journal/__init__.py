"""Administrative-only conversation archive; never a model history provider."""

from .store import initialize_journal_store

__all__ = ["initialize_journal_store"]
