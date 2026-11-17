"""The models' base class: Pydantic's BaseModel, with secret fields masked
when a model is printed (docs/sdk-design.md, decision 8). The fields are
the ones kcli keeps out of its tables, listed in _schema.SECRETS, and in a
dict a model holds, the keys the same rule names (_schema.SECRET_PATTERNS).
The values themselves, model_dump and the JSON sent are untouched."""

from __future__ import annotations

import re
from typing import Any, Iterable

from pydantic import BaseModel

from ._schema import SECRET_PATTERNS, SECRETS

MASKED = "***"
_SECRET, _NOT_SECRET, _CREDENTIAL = (re.compile(p) for p in SECRET_PATTERNS)


def _secret_key(key: str, value: Any) -> bool:
    if value is None:
        return False
    if _CREDENTIAL.search(key):
        return True
    return isinstance(value, str) and value != "" and bool(_SECRET.search(key)) and not _NOT_SECRET.search(key)


def masked(value: Any) -> Any:
    """A copy of a dict or list with every secret key masked, at any depth;
    any other value as it is."""
    if isinstance(value, dict):
        return {k: MASKED if isinstance(k, str) and _secret_key(k, v) else masked(v) for k, v in value.items()}
    if isinstance(value, list):
        return [masked(v) for v in value]
    return value


class KasmModel(BaseModel):
    """The base of every model in kasm_sdk.models."""

    def __repr_args__(self) -> Iterable[tuple[str | None, Any]]:
        secret = SECRETS.get(type(self).__name__, frozenset())
        for name, value in super().__repr_args__():
            if name in secret and value is not None and value != "":
                yield name, MASKED
            else:
                yield name, masked(value)
