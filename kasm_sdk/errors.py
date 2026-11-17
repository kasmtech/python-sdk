"""Errors: every non-2xx reply raises a KasmError (a subclass by status, or
by problem type where the type's schema adds fields: _problems.py); a
failure before any reply raises KasmConnectionError; a 2xx reply the client
cannot use (not JSON, null, or not the shape the spec declares) raises
KasmResponseError.

Before anything is sent, a body the models refuse raises
pydantic.ValidationError, and None for a field that may be left out but not
sent as null raises ValueError.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx
import pydantic

__all__ = [
    "BadRequestError",
    "ConflictError",
    "FieldError",
    "ForbiddenError",
    "KasmConnectionError",
    "KasmError",
    "KasmResponseError",
    "NotFoundError",
    "PayloadTooLargeError",
    "RateLimitedError",
    "ServerError",
    "UnauthenticatedError",
    "ValidationError",
]


@dataclass(frozen=True)
class FieldError:
    """A field-level message from a 422 reply."""

    loc: tuple[str | int, ...]
    msg: str


class KasmError(Exception):
    """An API error: the RFC 9457 problem+json fields when the server sent
    them, the status otherwise."""

    operation: str
    """The operationId, e.g. "admin.infrastructure.zones.list"."""
    status: int
    type: str
    title: str
    detail: str
    instance: str
    errors: list[FieldError]
    """Field-level messages from a 422."""
    headers: httpx.Headers
    """The response headers, for Retry-After and the like."""
    _problem: Any

    def __init__(
        self,
        operation: str,
        status: int,
        headers: httpx.Headers,
        *,
        type: str = "",
        title: str = "",
        detail: str = "",
        instance: str = "",
        errors: list[FieldError] | None = None,
        problem: dict[str, Any] | pydantic.BaseModel | None = None,
    ) -> None:
        self.operation = operation
        self.status = status
        self.headers = headers
        self.type = type
        self.title = title or _status_text(status)
        self.detail = detail
        self.instance = instance
        self.errors = errors or []
        self._problem = problem
        message = f"{operation}: {status} {self.title}"
        if detail:
            message += f": {detail}"
        for e in self.errors:
            message += f"\n  - {'.'.join(str(p) for p in e.loc)}: {e.msg}"
        super().__init__(message)

    @property
    def problem(self) -> dict[str, Any] | pydantic.BaseModel | None:
        """The problem+json body: its model where the problem type's schema
        or the operation's declared error schema has one, the decoded object
        otherwise, None when the body is not problem+json."""
        return self._problem


class BadRequestError(KasmError):
    """400."""


class UnauthenticatedError(KasmError):
    """401."""


class ForbiddenError(KasmError):
    """403: a missing permission, or a feature the licence lacks."""


class NotFoundError(KasmError):
    """404."""


class ConflictError(KasmError):
    """409."""


class PayloadTooLargeError(KasmError):
    """413."""


class ValidationError(KasmError):
    """422: the server refused the request's fields; errors has them. Not
    pydantic.ValidationError, which the models raise before sending."""


class RateLimitedError(KasmError):
    """429."""


class ServerError(KasmError):
    """Any 5xx."""


class KasmConnectionError(Exception):
    """A failure before any HTTP reply: DNS, TLS, a refused connection or a
    timeout. The cause is the httpx exception."""

    def __init__(self, operation: str, cause: BaseException) -> None:
        self.operation = operation
        super().__init__(f"{operation}: {cause}")
        self.__cause__ = cause


class KasmResponseError(Exception):
    """A 2xx reply the client cannot use: not the JSON the spec declares,
    null, not the declared shape, or a body that could not be read."""

    def __init__(self, operation: str, status: int, message: str) -> None:
        self.operation = operation
        self.status = status
        super().__init__(f"{operation}: HTTP {status} {message}")


_BY_STATUS: dict[int, type[KasmError]] = {
    400: BadRequestError,
    401: UnauthenticatedError,
    403: ForbiddenError,
    404: NotFoundError,
    409: ConflictError,
    413: PayloadTooLargeError,
    422: ValidationError,
    429: RateLimitedError,
}


def error_from(
    operation: str,
    response: httpx.Response,
    body: bytes,
    read_error: BaseException | None = None,
    declared: dict[int, Any] | None = None,
) -> KasmError:
    """The error for a non-2xx reply. body is what was read; read_error, when
    the body could not be read in full, is noted in the detail. The status
    is known from the status line, so a malformed or truncated body never
    loses it. declared are the error schemas the operation declares of its
    own, by status."""
    from ._problems import PROBLEMS

    ct = response.headers.get("content-type", "")
    text = body.decode("utf-8", errors="replace")
    try:
        decoded: Any = json.loads(text) if text else None
    except ValueError:
        decoded = None
    obj = decoded if isinstance(decoded, dict) else None
    fields: dict[str, Any] = {}
    if ct.startswith("application/problem+json") and obj is not None:
        for k in ("type", "title", "detail", "instance"):
            if isinstance(obj.get(k), str):
                fields[k] = obj[k]
        fields["problem"] = obj
    elif response.status_code == 422 and obj is not None and isinstance(obj.get("detail"), list):
        fields["errors"] = [e for e in map(_field_error, obj["detail"]) if e is not None]
    elif text and len(text) < 512:
        fields["detail"] = text.strip()
    if read_error is not None:
        fields["detail"] = f"{fields.get('detail', '')} (the reply body could not be read in full: {read_error})".strip()
    status = response.status_code
    cls = _BY_STATUS.get(status) or (ServerError if status >= 500 else KasmError)
    if "problem" in fields:
        typed = PROBLEMS.get(fields.get("type", ""))
        if typed is not None and typed[1] in (0, status):
            model = typed[2]
        else:
            typed, model = None, (declared or {}).get(status)
        if model is not None:
            try:
                fields["problem"] = model.model_validate(fields["problem"])
                if typed is not None:
                    cls = typed[0]
            except pydantic.ValidationError:
                pass
    return cls(operation, status, response.headers, **fields)


def _field_error(v: Any) -> FieldError | None:
    """A 422 detail entry as a FieldError, or None when it does not have that
    shape."""
    if not isinstance(v, dict):
        return None
    loc, msg = v.get("loc"), v.get("msg")
    if not isinstance(msg, str) or not isinstance(loc, list):
        return None
    if not all(isinstance(p, (str, int)) and not isinstance(p, bool) for p in loc):
        return None
    return FieldError(tuple(loc), msg)


def _status_text(status: int) -> str:
    try:
        return httpx.codes.get_reason_phrase(status) or f"HTTP {status}"
    except ValueError:
        return f"HTTP {status}"
