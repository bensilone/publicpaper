"""Extraction problems that should not become a confirmed label."""


class ExtractionError(ValueError):
    def __init__(self, code: str, message: str | None = None):
        self.code = code
        self.message = message or code
        super().__init__(self.message)


class IncompleteSearch(RuntimeError):
    """The integer search stopped before it could decide."""
