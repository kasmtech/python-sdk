"""Kasm.from_profile and Kasm() over `kcli config credentials`, with a fake
kcli that records its arguments and prints the answers it is given."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from kasm_sdk import AsyncKasm, Kasm, KasmProfileError

BASE = "https://kasm.example.com"


class FakeKcli:
    def __init__(self, tmp: Path, *answers: dict[str, Any] | str, code: int = 0) -> None:
        self.dir = tmp
        self.path = tmp / "kcli"
        (tmp / "answers.json").write_text(json.dumps(list(answers)))
        self.path.write_text(
            f"""#!{sys.executable}
import json, sys
d = {str(tmp)!r}
with open(d + "/calls.log", "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
answers = json.load(open(d + "/answers.json"))
n = sum(1 for _ in open(d + "/calls.log")) - 1
a = answers[min(n, len(answers) - 1)]
if {code}:
    sys.stderr.write(a)
    sys.exit({code})
sys.stdout.write(a if isinstance(a, str) else json.dumps(a))
"""
        )
        self.path.chmod(self.path.stat().st_mode | stat.S_IXUSR)

    @property
    def calls(self) -> list[list[str]]:
        log = self.dir / "calls.log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def answer(**kw: Any) -> dict[str, Any]:
    return {"version": 1, "profile": "lab", "url": BASE, "verify_tls": True, "timeout": 30, **kw}


def mock(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_an_api_key_profile(tmp_path: Path) -> None:
    kcli = FakeKcli(tmp_path, answer(auth="api_key", api_key="k", api_key_secret="s"))
    auths: list[str] = []
    kasm = Kasm.from_profile("lab", kcli=str(kcli.path), http_client=mock(lambda r: (auths.append(r.headers["authorization"]), httpx.Response(204))[1]))
    assert kasm.base_url == BASE
    kasm.admin.infrastructure.zones.delete("z")
    assert auths == ["Basic azpz"]
    assert kcli.calls == [["config", "credentials", "--profile", "lab"]]


def test_a_password_profiles_token_is_renewed_through_kcli_after_a_401(tmp_path: Path) -> None:
    kcli = FakeKcli(tmp_path, answer(auth="bearer", token="t1", expires_at="2099-01-01T00:00:00Z"), answer(auth="bearer", token="t2"))
    auths: list[str] = []

    def handler(r: httpx.Request) -> httpx.Response:
        auths.append(r.headers["authorization"])
        return httpx.Response(401) if r.headers["authorization"] == "Bearer t1" else httpx.Response(204)

    kasm = Kasm.from_profile(kcli=str(kcli.path), http_client=mock(handler))
    kasm.admin.infrastructure.zones.delete("z")
    assert auths == ["Bearer t1", "Bearer t2"]
    assert kcli.calls == [["config", "credentials"], ["config", "credentials", "--profile", "lab", "--refresh"]]


def test_an_expired_token_is_replaced_before_use(tmp_path: Path) -> None:
    kcli = FakeKcli(tmp_path, answer(auth="bearer", token="old", expires_at="2000-01-01T00:00:00Z"), answer(auth="bearer", token="new"))
    auths: list[str] = []
    kasm = Kasm.from_profile(kcli=str(kcli.path), http_client=mock(lambda r: (auths.append(r.headers["authorization"]), httpx.Response(204))[1]))
    kasm.admin.infrastructure.zones.delete("z")
    assert auths == ["Bearer new"]
    assert kcli.calls[1] == ["config", "credentials", "--profile", "lab"]


def test_no_arguments_takes_a_complete_environment_without_kcli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("KASM_URL", BASE)
    monkeypatch.setenv("KASM_API_KEY", "k")
    monkeypatch.setenv("KASM_API_KEY_SECRET", "s")
    kasm = Kasm(kcli=str(tmp_path / "absent"), http_client=mock(lambda r: httpx.Response(204)))
    assert kasm.base_url == BASE

    monkeypatch.delenv("KASM_API_KEY_SECRET")
    kcli = FakeKcli(tmp_path, answer(auth="api_key", api_key="k", api_key_secret="s"))
    Kasm(kcli=str(kcli.path), http_client=mock(lambda r: httpx.Response(204)))
    assert kcli.calls == [["config", "credentials"]]


def test_kcli_missing_failing_or_too_new(tmp_path: Path) -> None:
    with pytest.raises(KasmProfileError, match="kcli is not installed"):
        Kasm.from_profile(kcli=str(tmp_path / "absent"))
    failing = FakeKcli(tmp_path, 'profile "x" not found; available: default\n', code=2)
    with pytest.raises(KasmProfileError, match='profile "x" not found'):
        Kasm.from_profile("x", kcli=str(failing.path))
    (tmp_path / "calls.log").unlink()
    for bad, why in ((answer(version=2, auth="api_key"), "newer than this kasm-sdk"), ("Usage: kcli ...", "did not print JSON"), (answer(auth="bearer"), "no token")):
        kcli = FakeKcli(tmp_path, bad)
        with pytest.raises(KasmProfileError, match=why):
            Kasm.from_profile(kcli=str(kcli.path))


async def test_async_from_profile(tmp_path: Path) -> None:
    kcli = FakeKcli(tmp_path, answer(auth="bearer", token="t1"), answer(auth="bearer", token="t2"))
    auths: list[str] = []

    def handler(r: httpx.Request) -> httpx.Response:
        auths.append(r.headers["authorization"])
        return httpx.Response(401) if r.headers["authorization"] == "Bearer t1" else httpx.Response(204)

    async with await AsyncKasm.from_profile(kcli=str(kcli.path), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))) as kasm:
        await kasm.admin.infrastructure.zones.delete("z")
    assert auths == ["Bearer t1", "Bearer t2"]
    assert os.path.basename(kcli.calls[1][-1]) == "--refresh"
