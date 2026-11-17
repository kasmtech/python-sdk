"""Kasm and AsyncKasm: the clients, whose attributes are the API's groups."""

from __future__ import annotations

from typing import Any

import httpx

from ._profile import AsyncProfileTokens, ProfileTokens, arun_kcli, from_env, options, run_kcli
from ._services import AsyncServices, Services
from ._transport import OMIT, AsyncTransport, Auth, Omit, Transport, TokenSource, finish, prepare
from .errors import UnauthenticatedError

_LOGIN = "auth.login.password"
_SECOND_FACTOR = ("totp_required", "webauthn_required")


class Kasm(Services):
    """A Kasm Workspaces API client. Its attributes are the API's groups, as
    in kcli::

        kasm = Kasm("https://kasm.example.com", api_key=key, api_secret=secret)
        img = kasm.admin.catalog.images.get(image_id)
        for zone in kasm.admin.infrastructure.zones.iter():
            ...

    Give one of api_key and api_secret, token, or token_source. With no URL
    and no credentials, the client is the environment's (KASM_URL,
    KASM_API_KEY, KASM_API_KEY_SECRET) when it gives all three, otherwise
    kcli's active profile (from_profile). timeout is per request, in seconds
    (None for none; 30 by default, or the profile's); verify is httpx's
    (False only for test boxes). An http_client given is used as is and not
    closed.
    retries (0, off, by default) is how many times a GET, PUT or DELETE
    refused with 429 or 503 is sent again, after the server's Retry-After
    (up to 60 s; a longer one is not waited for) or an exponential backoff.
    """

    def __init__(
        self,
        base_url: str | None = None,
        *,
        api_key: str | None = None,
        api_secret: str | None = None,
        token: str | None = None,
        token_source: TokenSource | None = None,
        timeout: float | None | Omit = OMIT,
        verify: bool | str | Omit = OMIT,
        user_agent: str | None = None,
        http_client: httpx.Client | None = None,
        retries: int = 0,
        kcli: str = "kcli",
    ) -> None:
        if base_url is None and api_key is None and api_secret is None and token is None and token_source is None:
            out = from_env() or run_kcli(kcli, None)
            base_url, api_key, api_secret, token_source = _profile_auth(out, ProfileTokens, kcli)
            timeout, verify = _profile_settings(out, timeout, verify)
        elif base_url is None:
            raise ValueError("base_url is required with credentials")
        auth = Auth(api_key=api_key, api_secret=api_secret, token=token, token_source=token_source)
        self._transport = Transport(
            base_url,
            auth,
            timeout=30.0 if isinstance(timeout, Omit) else timeout,
            verify=True if isinstance(verify, Omit) else verify,
            user_agent=user_agent,
            http_client=http_client,
            retries=retries,
        )
        super().__init__(self._transport)

    @classmethod
    def from_profile(cls, name: str | None = None, *, kcli: str = "kcli", **opts: Any) -> Kasm:
        """A client for a kcli profile: name, or kcli's choice (KCLI_PROFILE,
        then the active profile), resolved as kcli does, environment
        included. kcli supplies the URL, its timeout and TLS setting (opts
        given here win), and the credential: an API key, or a password
        profile's session token, which kcli renews when it expires or the
        server refuses it. With no name, an environment that gives the URL
        and API key in full (KASM_URL, KASM_API_KEY, KASM_API_KEY_SECRET) is
        used without kcli. kcli is the executable to run; the SDK never
        reads its secret store itself."""
        out = (from_env() if name is None else None) or run_kcli(kcli, name)
        base_url, api_key, api_secret, token_source = _profile_auth(out, ProfileTokens, kcli)
        return cls(base_url, api_key=api_key, api_secret=api_secret, token_source=token_source, **options(out, opts))

    @property
    def base_url(self) -> str:
        """The deployment this client talks to."""
        return self._transport.base_url

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        json: Any = OMIT,
        headers: dict[str, str] | None = None,
    ) -> Any:
        """Send any operation by method and path, for what the typed methods
        do not cover, with the client's auth and error handling. It returns
        the decoded JSON body, or None when there is none. headers are extra
        request headers (Idempotency-Key, say); the client's own, auth
        included, are set over them."""
        op = f"{method.upper()} {path}"
        req = prepare(self._transport.base_url, op, method.upper(), path, params=params, query=query, raw=json)
        req.headers = headers or {}
        response = self._transport.send(req)
        body, err = self._transport._read(response)
        empty = response.status_code == 204 or (response.is_success and not body and err is None)
        return finish(op, response, body, err, "none" if empty else "json", None)

    @classmethod
    def login(cls, base_url: str, username: str, password: str, **options: Any) -> Kasm:
        """Sign in with a username and password and return a client acting as
        that user, which the self-service operations need. options are the
        constructor's, without the credentials. A user who must also give a
        second factor gets an UnauthenticatedError: password sign-in cannot
        answer the challenge."""
        t = Transport(
            base_url,
            Auth.none(),
            **{k: options[k] for k in ("timeout", "verify", "user_agent", "http_client", "retries") if k in options},
        )
        try:
            req = prepare(t.base_url, _LOGIN, "POST", "/api/auth/login", raw={"username": username, "password": password})
            response = t.send(req)
            out = finish(_LOGIN, response, *t._read(response), "json", None)
        finally:
            t.close()
        return cls(base_url, token=_session_token(out, response), **options)

    def close(self) -> None:
        """Close the client's connections (not an http_client it was given)."""
        self._transport.close()

    def __enter__(self) -> Kasm:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"Kasm({self.base_url!r})"


class AsyncKasm(AsyncServices):
    """The async Kasm client: Kasm's methods, awaited, and async iterators::

        async with AsyncKasm("https://kasm.example.com", api_key=key, api_secret=secret) as kasm:
            img = await kasm.admin.catalog.images.get(image_id)
            async for zone in kasm.admin.infrastructure.zones.iter():
                ...
    """

    def __init__(
        self,
        base_url: str | None = None,
        *,
        api_key: str | None = None,
        api_secret: str | None = None,
        token: str | None = None,
        token_source: TokenSource | None = None,
        timeout: float | None | Omit = OMIT,
        verify: bool | str | Omit = OMIT,
        user_agent: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        retries: int = 0,
        kcli: str = "kcli",
    ) -> None:
        if base_url is None and api_key is None and api_secret is None and token is None and token_source is None:
            # Constructing cannot await: kcli runs here, blocking, once.
            out = from_env() or run_kcli(kcli, None)
            base_url, api_key, api_secret, token_source = _profile_auth(out, AsyncProfileTokens, kcli)
            timeout, verify = _profile_settings(out, timeout, verify)
        elif base_url is None:
            raise ValueError("base_url is required with credentials")
        auth = Auth(api_key=api_key, api_secret=api_secret, token=token, token_source=token_source)
        self._transport = AsyncTransport(
            base_url,
            auth,
            timeout=30.0 if isinstance(timeout, Omit) else timeout,
            verify=True if isinstance(verify, Omit) else verify,
            user_agent=user_agent,
            http_client=http_client,
            retries=retries,
        )
        super().__init__(self._transport)

    @classmethod
    async def from_profile(cls, name: str | None = None, *, kcli: str = "kcli", **opts: Any) -> AsyncKasm:
        """Kasm.from_profile, awaited."""
        out = (from_env() if name is None else None) or await arun_kcli(kcli, name)
        base_url, api_key, api_secret, token_source = _profile_auth(out, AsyncProfileTokens, kcli)
        return cls(base_url, api_key=api_key, api_secret=api_secret, token_source=token_source, **options(out, opts))

    @property
    def base_url(self) -> str:
        """The deployment this client talks to."""
        return self._transport.base_url

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        json: Any = OMIT,
        headers: dict[str, str] | None = None,
    ) -> Any:
        """Kasm.request, awaited."""
        op = f"{method.upper()} {path}"
        req = prepare(self._transport.base_url, op, method.upper(), path, params=params, query=query, raw=json)
        req.headers = headers or {}
        response = await self._transport.send(req)
        body, err = await self._transport._read(response)
        empty = response.status_code == 204 or (response.is_success and not body and err is None)
        return finish(op, response, body, err, "none" if empty else "json", None)

    @classmethod
    async def login(cls, base_url: str, username: str, password: str, **options: Any) -> AsyncKasm:
        """Kasm.login, awaited."""
        t = AsyncTransport(
            base_url,
            Auth.none(),
            **{k: options[k] for k in ("timeout", "verify", "user_agent", "http_client", "retries") if k in options},
        )
        try:
            req = prepare(t.base_url, _LOGIN, "POST", "/api/auth/login", raw={"username": username, "password": password})
            response = await t.send(req)
            out = finish(_LOGIN, response, *(await t._read(response)), "json", None)
        finally:
            await t.aclose()
        return cls(base_url, token=_session_token(out, response), **options)

    async def aclose(self) -> None:
        """Close the client's connections (not an http_client it was given)."""
        await self._transport.aclose()

    async def __aenter__(self) -> AsyncKasm:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def __repr__(self) -> str:
        return f"AsyncKasm({self.base_url!r})"


def _session_token(out: Any, response: httpx.Response) -> str:
    """The session token from a sign-in reply, or the error it amounts to."""
    outcome = out.get("outcome") if isinstance(out, dict) else None
    if outcome in _SECOND_FACTOR:
        raise UnauthenticatedError(
            _LOGIN,
            401,
            response.headers,
            title="Second factor required",
            detail=f"this user must also give a second factor ({outcome.removesuffix('_required')}), "
            "which password sign-in does not do; use an API key",
        )
    token = out.get("token") if isinstance(out, dict) else None
    if not isinstance(token, str) or not token:
        raise UnauthenticatedError(
            _LOGIN, 401, response.headers, detail=f'the deployment answered without a session token (outcome "{outcome}")'
        )
    return token


def _profile_auth(out: dict[str, Any], tokens: Any, kcli: str) -> tuple[str, str | None, str | None, Any]:
    """The URL and credential of kcli's answer (or the environment's): an
    API key pair, or a token source that asks kcli again."""
    if out["auth"] == "api_key":
        return out["url"], out["api_key"], out["api_key_secret"], None
    return out["url"], None, None, tokens(kcli, out["profile"], out)


def _profile_settings(out: dict[str, Any], timeout: Any, verify: Any) -> tuple[Any, Any]:
    """timeout and verify, from kcli's answer where they were not given."""
    opts = options(out, {k: v for k, v in (("timeout", timeout), ("verify", verify)) if not isinstance(v, Omit)})
    return opts.get("timeout", OMIT), opts.get("verify", OMIT)
