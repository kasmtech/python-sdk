"""kcli profiles: the settings and credential of a profile kcli is set up
with, from `kcli config credentials` (docs/sdk-design.md, decision 11). The
SDK never reads kcli's secret store or sees a password; kcli resolves the
profile, signs in when it needs to, and hands over one credential.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

# The `kcli config credentials` format this SDK reads; a newer one is refused.
FORMAT_VERSION = 1
# How long kcli may take, signing in included.
KCLI_TIMEOUT = 120.0
# A token this close to its expiry is replaced before it is used.
TOKEN_MARGIN = timedelta(minutes=2)


class KasmProfileError(Exception):
    """A kcli profile that cannot be used: kcli is not installed, the
    profile does not exist or cannot authenticate as configured, or kcli's
    answer is not one this SDK reads."""


def _args(kcli: str, profile: str | None, refresh: bool) -> list[str]:
    args = [kcli, "config", "credentials"]
    if profile:
        args += ["--profile", profile]
    if refresh:
        args.append("--refresh")
    return args


def _missing(kcli: str) -> KasmProfileError:
    return KasmProfileError(
        f"kcli is not installed, or {kcli!r} is not on PATH: install kcli, or give Kasm the URL and credentials directly"
    )


def _parse(returncode: int | None, stdout: bytes, stderr: bytes) -> dict[str, Any]:
    if returncode != 0:
        why = stderr.decode("utf-8", errors="replace").strip() or f"exit status {returncode}"
        raise KasmProfileError(f"kcli config credentials: {why}")
    try:
        out = json.loads(stdout)
    except ValueError:
        raise KasmProfileError("kcli config credentials did not print JSON; kcli may be too old to have it") from None
    if not isinstance(out, dict) or not isinstance(out.get("version"), int):
        raise KasmProfileError("kcli config credentials printed no format version")
    if out["version"] > FORMAT_VERSION:
        raise KasmProfileError(
            f"kcli config credentials printed format {out['version']}, newer than this kasm-sdk reads ({FORMAT_VERSION}); upgrade kasm-sdk"
        )
    required = {"api_key": ("url", "profile", "api_key", "api_key_secret"), "bearer": ("url", "profile", "token")}
    fields = required.get(str(out.get("auth")))
    if fields is None:
        raise KasmProfileError(f"kcli config credentials printed an unknown auth {out.get('auth')!r}")
    for f in fields:
        if not isinstance(out.get(f), str) or not out[f]:
            raise KasmProfileError(f"kcli config credentials printed no {f}")
    return out


def run_kcli(kcli: str, profile: str | None, refresh: bool = False) -> dict[str, Any]:
    """Run `kcli config credentials` for a profile (None: kcli's own choice,
    KCLI_PROFILE then the active profile) and return its answer."""
    try:
        p = subprocess.run(
            _args(kcli, profile, refresh), stdin=subprocess.DEVNULL, capture_output=True, timeout=KCLI_TIMEOUT, check=False
        )
    except FileNotFoundError:
        raise _missing(kcli) from None
    except subprocess.TimeoutExpired:
        raise KasmProfileError(f"kcli config credentials did not answer within {KCLI_TIMEOUT:.0f} s") from None
    return _parse(p.returncode, p.stdout, p.stderr)


async def arun_kcli(kcli: str, profile: str | None, refresh: bool = False) -> dict[str, Any]:
    """run_kcli, awaited."""
    try:
        p = await asyncio.create_subprocess_exec(
            *_args(kcli, profile, refresh),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        raise _missing(kcli) from None
    try:
        stdout, stderr = await asyncio.wait_for(p.communicate(), KCLI_TIMEOUT)
    except asyncio.TimeoutError:
        p.kill()
        raise KasmProfileError(f"kcli config credentials did not answer within {KCLI_TIMEOUT:.0f} s") from None
    return _parse(p.returncode, stdout, stderr)


def _expiry(out: dict[str, Any]) -> datetime | None:
    v = out.get("expires_at")
    if not isinstance(v, str) or not v:
        return None
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None


def _stale(expires: datetime | None) -> bool:
    return expires is not None and datetime.now(timezone.utc) >= expires - TOKEN_MARGIN


class ProfileTokens:
    """A password profile's session token, from kcli: the one kcli gave
    until it nears its expiry, then a new one; after the server refuses it,
    one from a fresh sign-in (--refresh)."""

    def __init__(self, kcli: str, profile: str, first: dict[str, Any]) -> None:
        self._kcli, self._profile = kcli, profile
        self._token: str | None = first["token"]
        self._expires = _expiry(first)
        self._refresh = False
        self._lock = threading.Lock()

    def token(self) -> str:
        with self._lock:
            if self._token is None or _stale(self._expires):
                out = run_kcli(self._kcli, self._profile, self._refresh)
                self._token, self._expires, self._refresh = out["token"], _expiry(out), False
            token: str = self._token or ""
            return token

    def invalidate(self) -> None:
        with self._lock:
            self._token, self._refresh = None, True

    def __repr__(self) -> str:
        return f"ProfileTokens({self._profile!r})"


class AsyncProfileTokens:
    """ProfileTokens, for AsyncKasm."""

    def __init__(self, kcli: str, profile: str, first: dict[str, Any]) -> None:
        self._kcli, self._profile = kcli, profile
        self._token: str | None = first["token"]
        self._expires = _expiry(first)
        self._refresh = False
        self._lock = asyncio.Lock()

    async def token(self) -> str:
        async with self._lock:
            if self._token is None or _stale(self._expires):
                out = await arun_kcli(self._kcli, self._profile, self._refresh)
                self._token, self._expires, self._refresh = out["token"], _expiry(out), False
            token: str = self._token or ""
            return token

    def invalidate(self) -> None:
        self._token, self._refresh = None, True

    def __repr__(self) -> str:
        return f"AsyncProfileTokens({self._profile!r})"


def from_env() -> dict[str, Any] | None:
    """The settings and API key the environment gives in full (KASM_URL,
    KASM_API_KEY, KASM_API_KEY_SECRET), which need no kcli; None otherwise."""
    url, key, secret = (os.environ.get(k, "") for k in ("KASM_URL", "KASM_API_KEY", "KASM_API_KEY_SECRET"))
    if url and key and secret and os.environ.get("KCLI_AUTH", "api_key") == "api_key":
        return {"url": url, "auth": "api_key", "api_key": key, "api_key_secret": secret}
    return None


def options(out: dict[str, Any], given: dict[str, Any]) -> dict[str, Any]:
    """The client options for kcli's answer: its timeout and TLS setting,
    under the ones given explicitly."""
    opts = dict(given)
    if isinstance(out.get("timeout"), int) and out["timeout"] > 0:
        opts.setdefault("timeout", float(out["timeout"]))
    if out.get("verify_tls") is False:
        opts.setdefault("verify", False)
    return opts
