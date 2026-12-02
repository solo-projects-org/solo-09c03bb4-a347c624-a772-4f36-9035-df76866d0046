"""Shared domain exceptions.

``service`` and ``rolls`` both raise these so the HTTP layer can map every
business-rule failure to a stable status code without importing one module
from the other.
"""

from __future__ import annotations


class TrialNotFound(Exception):
    pass


class TrialExists(Exception):
    pass


class RollSplitNotFound(Exception):
    """The trial exists but has no registered roll split."""


class RollSplitExists(Exception):
    """The trial already has its one-and-only roll registration."""


class RollNotFound(Exception):
    """A requested roll id does not belong to the trial's split."""


class CorrectionRejected(Exception):
    """A cut correction cannot be applied against the current roll boundaries.

    ``reason`` is a stable machine-readable code used by the API and tests.
    """

    def __init__(self, reason: str, message: str, **details: object) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.details = details
