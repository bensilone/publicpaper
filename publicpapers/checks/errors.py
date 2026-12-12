"""Extraction problems that should not become a confirmed label."""


class ExtractionError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class IncompleteSearch(RuntimeError):
    """The integer search stopped before it could decide."""
