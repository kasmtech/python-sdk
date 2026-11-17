"""Kasm Workspaces API client for Python.

    from kasm_sdk import Kasm

    kasm = Kasm("https://kasm.example.com", api_key=key, api_secret=secret)
    img = kasm.admin.catalog.images.get(image_id)

The groups and methods follow kcli's command tree (docs/sdk-design.md).
They, kasm_sdk.models (the Pydantic models of the spec's schemas),
kasm_sdk._schema and the problem types' error classes are generated from
the official OpenAPI spec and are never hand-edited.
"""

from . import _problems, models
from ._client import AsyncKasm, Kasm
from ._problems import *  # noqa: F403  (the problem types' error classes)
from ._profile import KasmProfileError
from ._transport import OMIT, FileInput, Omit, TokenSource
from .errors import (
    BadRequestError,
    ConflictError,
    FieldError,
    ForbiddenError,
    KasmConnectionError,
    KasmError,
    KasmResponseError,
    NotFoundError,
    PayloadTooLargeError,
    RateLimitedError,
    ServerError,
    UnauthenticatedError,
    ValidationError,
)

from ._version import __version__

__all__ = [
    "__version__",
    "OMIT",
    "AsyncKasm",
    "BadRequestError",
    "ConflictError",
    "FieldError",
    "FileInput",
    "ForbiddenError",
    "Kasm",
    "KasmConnectionError",
    "KasmError",
    "KasmProfileError",
    "KasmResponseError",
    "NotFoundError",
    "Omit",
    "PayloadTooLargeError",
    "RateLimitedError",
    "ServerError",
    "TokenSource",
    "UnauthenticatedError",
    "ValidationError",
    "models",
]
__all__ += _problems.__all__
