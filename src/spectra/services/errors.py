"""Failures of the services that the web app and the command line explain to the user."""

from __future__ import annotations


class ServiceUnavailable(RuntimeError):
    """The database, or a provider, cannot be used now; retrying may work."""


class ImportRejected(ValueError):
    """An import that cannot go on, with the HTTP status that describes it."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
