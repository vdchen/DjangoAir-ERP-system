"""Transport-agnostic domain exceptions and DRF exception handler adapter."""

from __future__ import annotations

from http import HTTPStatus
from typing import Any

from django.db.models import Model, QuerySet


class DomainError(Exception):
    """Base domain-layer exception decoupled from HTTP/DRF frameworks."""

    default_status_code: int = int(HTTPStatus.BAD_REQUEST)

    def __init__(
        self,
        detail: str | dict[str, Any] | list[Any],
        status_code: int | None = None,
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        self.detail = detail
        self.status_code = int(status_code) if status_code is not None else self.default_status_code
        self.extra: dict[str, Any] = extra or {}
        super().__init__(str(detail))


class DomainValidationError(DomainError):
    default_status_code = int(HTTPStatus.BAD_REQUEST)


class DomainAuthenticationError(DomainError):
    default_status_code = int(HTTPStatus.UNAUTHORIZED)


class DomainPermissionError(DomainError):
    default_status_code = int(HTTPStatus.FORBIDDEN)


class DomainNotFoundError(DomainError):
    default_status_code = int(HTTPStatus.NOT_FOUND)


class DomainConflictError(DomainError):
    default_status_code = int(HTTPStatus.CONFLICT)


class DomainServiceUnavailableError(DomainError):
    default_status_code = int(HTTPStatus.SERVICE_UNAVAILABLE)


def get_or_not_found[ModelT: Model](
    source: type[ModelT] | QuerySet[ModelT],
    *,
    detail: str = "Not found.",
    **lookup: Any,
) -> ModelT:
    """Transport-agnostic replacement for django.shortcuts.get_object_or_404 in domain services."""
    qs: QuerySet[ModelT] = source._default_manager.all() if isinstance(source, type) else source
    obj = qs.filter(**lookup).first()
    if obj is None:
        raise DomainNotFoundError(detail)
    return obj


def domain_exception_handler(exc: Exception, context: dict[str, Any]):
    """Map DomainError instances to clean DRF JSON responses while delegating standard DRF errors."""
    from rest_framework.response import Response
    from rest_framework.views import exception_handler

    if isinstance(exc, DomainError):
        if isinstance(exc.detail, dict):
            payload: Any = {**exc.detail, **exc.extra}
        elif isinstance(exc.detail, list):
            payload = exc.detail
        else:
            payload = {"detail": exc.detail, **exc.extra}
        return Response(payload, status=exc.status_code)

    return exception_handler(exc, context)
