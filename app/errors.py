"""Transport-agnostic domain exceptions mapped once at the FastAPI edge."""


class DomainError(Exception):
    """Base error for domain modules below HTTP/MCP transports."""

    def __init__(self, detail: str):
        self.detail = detail
        super().__init__(detail)


class NotFoundError(DomainError):
    """Requested resource does not exist or is not visible to the caller."""


class ForbiddenError(DomainError):
    """Caller is authenticated and sees the resource, but lacks permission."""


class ValidationError(DomainError):
    """Caller supplied invalid or incomplete input."""


class ConflictError(DomainError):
    """Operation conflicts with existing state."""


class GoneError(DomainError):
    """Resource existed previously but is no longer available (e.g. expired)."""


class UnavailableError(DomainError):
    """Upstream or backing service is temporarily unavailable."""
