"""The transport every Kasm method sends through: auth, the base URL, path
and query encoding, JSON and multipart bodies, reply decoding and the error
contract. Transport is the sync one and AsyncTransport the async one; what
they share is the module's functions.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import os
import random
import time as _time
from datetime import date, datetime, time, timezone
from email.utils import parsedate_to_datetime
from enum import Enum
from functools import lru_cache
from typing import IO, Any, AsyncIterator, Awaitable, Callable, Iterator, Protocol, Tuple, Union
from urllib.parse import quote
from uuid import UUID

import httpx
import pydantic

from ._schema import NOT_NULL
from .errors import KasmConnectionError, KasmResponseError, error_from
from ._version import __version__


class Omit:
    """The type of OMIT, every optional argument's default: the field is left
    out. None sends null."""

    _instance: Omit | None = None

    def __new__(cls) -> Omit:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "OMIT"

    def __bool__(self) -> bool:
        return False


OMIT = Omit()

FileInput = Union[bytes, "os.PathLike[str]", IO[bytes], Tuple[str, Union[bytes, IO[bytes]]], Tuple[str, Union[bytes, IO[bytes]], str]]
"""A file part: bytes, a path, a binary file object, or (filename, content)
or (filename, content, content type)."""

MAX_RESPONSE = 64 << 20

# Retries (off unless asked for): idempotent methods only, on these
# statuses, honouring Retry-After up to MAX_RETRY_AFTER seconds, else
# backing off exponentially from RETRY_BASE seconds.
RETRY_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})
RETRY_STATUSES = frozenset({429, 503})
RETRY_BASE = 0.5
MAX_RETRY_AFTER = 60.0


class TokenSource(Protocol):
    """A source of bearer tokens that can replace a token the server refused.
    For AsyncKasm, token may also return an awaitable."""

    def token(self) -> str | Awaitable[str]: ...

    def invalidate(self) -> None: ...


class Auth:
    """Credentials for each request: an API key and secret, a bearer token,
    or a TokenSource, which is asked for a new token once after a 401."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_secret: str | None = None,
        token: str | None = None,
        token_source: TokenSource | None = None,
    ) -> None:
        given = [api_key is not None or api_secret is not None, token is not None, token_source is not None]
        if sum(given) != 1:
            raise ValueError("give one of: api_key and api_secret, token, or token_source")
        if given[0] and not (api_key and api_secret):
            raise ValueError("api_key and api_secret go together")
        self._basic = "Basic " + base64.b64encode(f"{api_key}:{api_secret}".encode()).decode() if given[0] else None
        self._token = token
        self._source = token_source

    @classmethod
    def none(cls) -> Auth:
        a = cls.__new__(cls)
        a._basic, a._token, a._source = None, None, None
        return a

    @property
    def refreshable(self) -> bool:
        return self._source is not None

    def refresh(self) -> None:
        if self._source is not None:
            self._source.invalidate()

    def header(self) -> str | None:
        if self._basic is not None:
            return self._basic
        if self._token is not None:
            return f"Bearer {self._token}"
        if self._source is not None:
            t = self._source.token()
            if inspect.isawaitable(t):
                raise TypeError("token_source.token() returned an awaitable; use AsyncKasm")
            return f"Bearer {t}"
        return None

    async def aheader(self) -> str | None:
        if self._source is not None:
            t = self._source.token()
            if inspect.isawaitable(t):
                t = await t
            return f"Bearer {t}"
        return self.header()

    def __repr__(self) -> str:
        kind = "api key" if self._basic else "token" if self._token else "token source" if self._source else "none"
        return f"Auth({kind})"


class _Request:
    """A request ready to send, kept so it can be sent again after a 401."""

    def __init__(
        self,
        op: str,
        method: str,
        url: str,
        query: list[tuple[str, str]],
        content: bytes | None = None,
        content_type: str | None = None,
        files: list[tuple[str, _Part]] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.op, self.method, self.url, self.query = op, method, url, query
        self.content, self.content_type, self.files = content, content_type, files
        self.headers = headers or {}

    def build(self, client: httpx.Client | httpx.AsyncClient, user_agent: str, auth: str | None) -> httpx.Request:
        # Extra headers first: the client's own, auth included, go over them.
        headers = {k: v for k, v in self.headers.items() if k.lower() not in ("user-agent", "accept", "authorization", "content-type")}
        headers.update({"User-Agent": user_agent, "Accept": "application/json, application/problem+json"})
        if self.content_type:
            headers["Content-Type"] = self.content_type
        if auth:
            headers["Authorization"] = auth
        return client.build_request(
            self.method,
            self.url,
            params=tuple(self.query),
            content=self.content,
            files=self.files,
            headers=headers,
        )


def prepare(
    base_url: str,
    op: str,
    method: str,
    path: str,
    params: dict[str, Any] | None = None,
    query: dict[str, Any] | None = None,
    model: type[pydantic.BaseModel] | None = None,
    given: Any = None,
    fields: dict[str, Any] | None = None,
    required: bool = False,
    form: dict[str, Any] | None = None,
    raw: Any = OMIT,
) -> _Request:
    """Encode one operation's request; anything the client refuses raises
    here, before sending."""
    url = base_url + expand_path(op, path, params or {})
    q = encode_query(op, query or {})
    if form is not None:
        return _Request(op, method, url, q, files=encode_form(op, form))
    if model is not None:
        body = encode_body(op, model, given, fields or {}, required)
        if body is not None:
            return _Request(op, method, url, q, content=json.dumps(body).encode(), content_type="application/json")
    if raw is not OMIT:
        return _Request(op, method, url, q, content=json.dumps(raw).encode(), content_type="application/json")
    return _Request(op, method, url, q)


def expand_path(op: str, template: str, values: dict[str, Any]) -> str:
    """Substitute {name} placeholders, each value escaped as one path segment."""
    out, rest = [], template
    while "{" in rest:
        head, _, tail = rest.partition("{")
        name, _, rest = tail.partition("}")
        v = values.get(name)
        if v is None or v is OMIT or v == "":
            raise ValueError(f"{op}: path {template}: no value for {{{name}}}")
        out += [head, quote(_scalar(v), safe="")]
    out.append(rest)
    return "".join(out)


def encode_query(op: str, query: dict[str, Any]) -> list[tuple[str, str]]:
    """Encode query parameters: OMIT is left out, and a list repeats its key.
    A query parameter has no null, so None is an error."""
    out = []
    for k, v in query.items():
        if v is OMIT:
            continue
        if v is None:
            raise ValueError(f"{op}: {k}: a query parameter cannot be null; leave it out")
        for item in v if isinstance(v, (list, tuple)) else [v]:
            out.append((k, json.dumps(item) if isinstance(item, dict) else _scalar(item)))
    return out


def _scalar(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, Enum):
        return str(v.value)
    if isinstance(v, (datetime, date, time)):
        return v.isoformat()
    if isinstance(v, UUID):
        return str(v)
    return str(v)


def encode_body(
    op: str, model: type[pydantic.BaseModel], given: Any, fields: dict[str, Any], required: bool
) -> Any:
    """The JSON body: the given model or dict, with the keyword arguments
    over it, validated by the model. Fields left unset are left out, and
    None is sent as null where the API takes null; elsewhere it is refused.
    None when nothing was given for an optional body."""
    data = {k: v for k, v in fields.items() if v is not OMIT}
    if given is None and not data and not required:
        return None
    if isinstance(given, pydantic.RootModel) and isinstance(given, model):
        # A union body (RootModel) is sent as it is; its fields belong to
        # whichever member it holds, so keyword arguments cannot go over it.
        if data:
            raise TypeError(f"{op}: give the {model.__name__} body or keyword arguments, not both")
        check_nulls(op, given, "")
        return given.model_dump(mode="json", by_alias=True, exclude_unset=True)
    if given is not None:
        if isinstance(given, dict):
            base = dict(given)
        elif isinstance(given, model):
            base = {name: getattr(given, name) for name in given.model_fields_set}
            base.update(given.model_extra or {})
        else:
            raise TypeError(f"{op}: body must be a {model.__name__} or a dict, not {type(given).__name__}")
        base.update(data)
        data = base
    m = model.model_validate(data)
    check_nulls(op, m, "")
    return m.model_dump(mode="json", by_alias=True, exclude_unset=True)


def check_nulls(op: str, v: Any, where: str) -> None:
    """Refuse None in a field that may be left out but not sent as null,
    anywhere in a model: the models accept None for every optional field."""
    if isinstance(v, pydantic.RootModel):
        check_nulls(op, v.root, where)
    elif isinstance(v, pydantic.BaseModel):
        banned = NOT_NULL.get(type(v).__name__, frozenset())
        for name in v.model_fields_set:
            val = getattr(v, name)
            at = f"{where}.{name}" if where else name
            if val is None and name in banned:
                raise ValueError(f"{op}: {at} may be left out but not sent as null")
            check_nulls(op, val, at)
    elif isinstance(v, (list, tuple)):
        for i, x in enumerate(v):
            check_nulls(op, x, f"{where}[{i}]")
    elif isinstance(v, dict):
        for k, x in v.items():
            check_nulls(op, x, f"{where}.{k}" if where else str(k))


_Part = Tuple[Union[str, None], Union[bytes, str], Union[str, None]]


def encode_form(op: str, form: dict[str, Any]) -> list[tuple[str, _Part]]:
    """A multipart body: file parts from FileInput values, form fields from
    the rest (objects as JSON). OMIT is left out; a form has no null, so
    None is an error rather than silently dropped. Files are read up front,
    so the request can be sent again after a 401. Every part, field or
    file, goes in the one list, so the body is multipart even without a
    file."""
    parts: list[tuple[str, _Part]] = []
    for k, v in form.items():
        if v is OMIT:
            continue
        if v is None:
            raise ValueError(f"{op}: {k}: a multipart form cannot send null; leave the field out")
        file = _file_part(k, v)
        if file is not None:
            parts.append((k, file))
        elif isinstance(v, (dict, list)):
            parts.append((k, (None, json.dumps(v), None)))
        else:
            parts.append((k, (None, _scalar(v), None)))
    return parts


def _file_part(name: str, v: Any) -> tuple[str, bytes, str | None] | None:
    if isinstance(v, (bytes, bytearray)):
        return name, bytes(v), None
    if isinstance(v, os.PathLike):
        with open(v, "rb") as f:
            return os.path.basename(os.fspath(v)), f.read(), None
    if hasattr(v, "read"):
        filename = getattr(v, "name", None)
        return (os.path.basename(filename) if isinstance(filename, str) else name), v.read(), None
    if isinstance(v, tuple) and len(v) in (2, 3) and isinstance(v[0], str):
        content = v[1].read() if hasattr(v[1], "read") else bytes(v[1])
        return v[0], content, v[2] if len(v) == 3 else None
    return None


@lru_cache(maxsize=None)
def _adapter(result: Any) -> pydantic.TypeAdapter[Any]:
    return pydantic.TypeAdapter(result)


def finish(
    op: str,
    response: httpx.Response,
    body: bytes,
    read_error: BaseException | None,
    kind: str,
    result: Any,
    errors: dict[int, Any] | None = None,
) -> Any:
    """Decode a reply: the error for a non-2xx status, before any decoding;
    the success value otherwise. errors are the operation's own error
    schemas, by status."""
    status = response.status_code
    if not response.is_success:
        raise error_from(op, response, body, read_error, errors)
    if read_error is not None:
        raise KasmResponseError(op, status, f"reply could not be read: {read_error}") from read_error
    if kind == "none":
        return None
    if kind == "binary":
        return body
    ct = response.headers.get("content-type", "")
    if "json" not in ct:
        raise KasmResponseError(op, status, f'reply is not the JSON the spec declares (Content-Type "{ct}")')
    try:
        value = json.loads(body)
    except ValueError as e:
        raise KasmResponseError(op, status, f"reply does not decode as JSON: {e}") from e
    if value is None:
        raise KasmResponseError(op, status, "reply is null, where the spec declares a value")
    if result is None:
        return value
    try:
        return _adapter(result).validate_python(value)
    except pydantic.ValidationError as e:
        raise KasmResponseError(op, status, f"reply does not match the spec: {e}") from e


def retry_delay(response: httpx.Response, method: str, tries: int, retries: int) -> float | None:
    """How long to wait before sending a refused request again, or None not
    to: when retries are used up, the method is not idempotent, the status
    is not one to retry, or the server asks for a longer wait than
    MAX_RETRY_AFTER."""
    if tries >= retries or method.upper() not in RETRY_METHODS or response.status_code not in RETRY_STATUSES:
        return None
    after = response.headers.get("retry-after")
    if after is None:
        return RETRY_BASE * 2**tries * (0.5 + random.random() / 2)
    try:
        delay = float(after)
    except ValueError:
        try:
            when = parsedate_to_datetime(after)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        delay = (when - datetime.now(timezone.utc)).total_seconds()
    delay = max(delay, 0.0)
    return delay if delay <= MAX_RETRY_AFTER else None


def _too_large() -> Exception:
    return ValueError(f"reply larger than {MAX_RESPONSE} bytes")


def _start(page: Any, given: Any) -> int:
    """The first page of a walk: the page asked for, else the given body's,
    else 0."""
    if page is not OMIT and page is not None:
        return int(page)
    g = given.get("page") if isinstance(given, dict) else getattr(given, "page", None)
    return int(g) if g is not None else 0


def _last(r: Any) -> bool:
    return not r.data or r.page_size <= 0 or (r.page + 1) * r.page_size >= r.total


def _discard(response: httpx.Response) -> None:
    """Close a reply; a failure to close is ignored: it changes neither what
    was read nor whether the request is sent again."""
    try:
        response.close()
    except Exception:
        pass


async def _adiscard(response: httpx.Response) -> None:
    try:
        await response.aclose()
    except Exception:
        pass


class Transport:
    """The sync transport, over an httpx.Client."""

    def __init__(
        self,
        base_url: str,
        auth: Auth,
        *,
        timeout: float | None = 30.0,
        verify: bool | str = True,
        user_agent: str | None = None,
        http_client: httpx.Client | None = None,
        retries: int = 0,
    ) -> None:
        if not base_url or not base_url.strip():
            raise ValueError("base_url is required")
        self.base_url = base_url.strip().rstrip("/")
        self._auth = auth
        self._retries = retries
        self._own = http_client is None
        self._client = http_client or httpx.Client(timeout=timeout, verify=verify)
        self._user_agent = user_agent or f"kasm-sdk-python/{__version__}"

    def close(self) -> None:
        if self._own:
            self._client.close()

    def call(
        self, op: str, method: str, path: str, *, kind: str = "json", result: Any = None, errors: Any = None, **request: Any
    ) -> Any:
        """Send one operation and return its decoded success value."""
        req = prepare(self.base_url, op, method, path, **request)
        response = self.send(req)
        return finish(op, response, *self._read(response), kind, result, errors)

    def send(self, req: _Request) -> httpx.Response:
        """Send a request, sending it again once with a fresh token after a
        401, and, when retries are on, after a 429 or 503 (retry_delay). The
        response is unread."""
        refreshed, tries = False, 0
        while True:
            try:
                response = self._client.send(req.build(self._client, self._user_agent, self._auth.header()), stream=True)
            except httpx.HTTPError as e:
                raise KasmConnectionError(req.op, e) from e
            if response.status_code == 401 and not refreshed and self._auth.refreshable:
                _discard(response)
                self._auth.refresh()
                refreshed = True
                continue
            delay = retry_delay(response, req.method, tries, self._retries)
            if delay is None:
                return response
            _discard(response)
            _time.sleep(delay)
            tries += 1

    @staticmethod
    def _read(response: httpx.Response) -> tuple[bytes, BaseException | None]:
        chunks, size = [], 0
        try:
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > MAX_RESPONSE:
                    return b"".join(chunks), _too_large()
                chunks.append(chunk)
        except httpx.HTTPError as e:
            return b"".join(chunks), e
        finally:
            # A failure to close does not replace what was read, or the
            # status the reply is classified by.
            _discard(response)
        return b"".join(chunks), None

    def pages(self, fetch: Callable[[int], Any], page: Any, given: Any = None) -> Iterator[Any]:
        """Every item of a paged list, fetching page after page from the
        start page."""
        start = _start(page, given)

        def walk() -> Iterator[Any]:
            p = start
            while True:
                r = fetch(p)
                yield from r.data
                if _last(r):
                    return
                p += 1

        return walk()


class AsyncTransport:
    """The async transport, over an httpx.AsyncClient."""

    def __init__(
        self,
        base_url: str,
        auth: Auth,
        *,
        timeout: float | None = 30.0,
        verify: bool | str = True,
        user_agent: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        retries: int = 0,
    ) -> None:
        if not base_url or not base_url.strip():
            raise ValueError("base_url is required")
        self.base_url = base_url.strip().rstrip("/")
        self._auth = auth
        self._retries = retries
        self._own = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=timeout, verify=verify)
        self._user_agent = user_agent or f"kasm-sdk-python/{__version__}"

    async def aclose(self) -> None:
        if self._own:
            await self._client.aclose()

    async def call(
        self, op: str, method: str, path: str, *, kind: str = "json", result: Any = None, errors: Any = None, **request: Any
    ) -> Any:
        """Send one operation and return its decoded success value."""
        req = prepare(self.base_url, op, method, path, **request)
        response = await self.send(req)
        return finish(op, response, *(await self._read(response)), kind, result, errors)

    async def send(self, req: _Request) -> httpx.Response:
        """Transport.send, awaited."""
        refreshed, tries = False, 0
        while True:
            try:
                request = req.build(self._client, self._user_agent, await self._auth.aheader())
                response = await self._client.send(request, stream=True)
            except httpx.HTTPError as e:
                raise KasmConnectionError(req.op, e) from e
            if response.status_code == 401 and not refreshed and self._auth.refreshable:
                await _adiscard(response)
                self._auth.refresh()
                refreshed = True
                continue
            delay = retry_delay(response, req.method, tries, self._retries)
            if delay is None:
                return response
            await _adiscard(response)
            await asyncio.sleep(delay)
            tries += 1

    @staticmethod
    async def _read(response: httpx.Response) -> tuple[bytes, BaseException | None]:
        chunks, size = [], 0
        try:
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > MAX_RESPONSE:
                    return b"".join(chunks), _too_large()
                chunks.append(chunk)
        except httpx.HTTPError as e:
            return b"".join(chunks), e
        finally:
            await _adiscard(response)
        return b"".join(chunks), None

    def pages(self, fetch: Callable[[int], Awaitable[Any]], page: Any, given: Any = None) -> AsyncIterator[Any]:
        """Every item of a paged list, fetching page after page from the
        start page."""
        start = _start(page, given)

        async def walk() -> AsyncIterator[Any]:
            p = start
            while True:
                r = await fetch(p)
                for item in r.data:
                    yield item
                if _last(r):
                    return
                p += 1

        return walk()
