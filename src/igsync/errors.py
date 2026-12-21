"""Exceptions shared by the sync engine and its backends."""


class SyncError(Exception):
    """Base class for expected sync errors."""


class AuthRequiredError(SyncError):
    """The stored iCloud session is missing, expired, or needs 2FA."""


class BackendError(SyncError):
    """The iCloud backend returned an unusable response."""


class LockError(SyncError):
    """Another sync process is already running."""


class StateError(SyncError):
    """The state database is unreadable or has an incompatible schema version."""
