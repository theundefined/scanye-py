class ScanyeError(Exception):
    """Base exception for Scanye API."""


class ScanyeAuthError(ScanyeError):
    """Exception raised for authentication errors."""


class ScanyeRequestError(ScanyeError):
    """Exception raised for network or request errors."""


class ScanyeUncertainResultError(ScanyeRequestError):
    """A request that must not be blindly repeated (KSeF/e-mail) was sent, but its outcome is unknown."""
