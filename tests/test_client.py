"""The transport and the generated methods against an in-process server
(httpx.MockTransport)."""

from __future__ import annotations

import json
from typing import Any, Callable, Iterator

import httpx
import pydantic
import pytest

from kasm_sdk import (
    AsyncKasm,
    ConflictError,
    ForbiddenError,
    Kasm,
    KasmConnectionError,
    KasmError,
    KasmResponseError,
    NoResourcesError,
    NotFoundError,
    RateLimitedError,
    ServerError,
    UnauthenticatedError,
    ValidationError,
    models,
)

BASE = "https://kasm.example.com"
ZONE = "6c2f3f6e-9a4e-4d7c-8c6c-2b1f0d2a9e11"
FILE_MAP = {
    "file_map_id": "0b6e2a4c-3f1d-4e8a-9c2b-5d7f1a3e6b90",
    "created": "2026-09-30T12:00:00Z",
    "name": "motd",
    "destination": "/home/kasm-user/motd.txt",
    "file_type": "text",
    "is_readable": True,
    "is_writable": False,
    "is_executable": False,
    "enabled": True,
}

Handler = Callable[[httpx.Request], httpx.Response]


def client(handler: Handler, **kw: Any) -> Kasm:
    kw.setdefault("api_key", "key")
    kw.setdefault("api_secret", "secret")
    return Kasm(BASE, http_client=httpx.Client(transport=httpx.MockTransport(handler)), **kw)


def reply(status: int, body: Any = None, *, ct: str = "application/json", headers: dict[str, str] | None = None) -> httpx.Response:
    content = body if isinstance(body, bytes) else b"" if body is None else json.dumps(body).encode()
    return httpx.Response(status, content=content, headers={"content-type": ct, **(headers or {})})


def labels_page(page: int, size: int, total: int, n: int) -> dict[str, Any]:
    data = [{"label_id": f"00000000-0000-4000-8000-{page * size + i:012d}", "name": f"l{page * size + i}"} for i in range(n)]
    return {"data": data, "page": page, "page_size": size, "total": total}


class Broken(httpx.SyncByteStream):
    """A body that fails partway through."""

    def __init__(self, first: bytes) -> None:
        self.first = first

    def __iter__(self) -> Iterator[bytes]:
        yield self.first
        raise httpx.ReadError("connection reset")


def test_typed_call_sends_auth_path_and_body_and_decodes_the_reply() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return reply(200, FILE_MAP)

    kasm = client(handler)
    fm = kasm.admin.catalog.file_mappings.update(FILE_MAP["file_map_id"], description="hi", enabled=True)
    assert isinstance(fm, models.FileMappingSummary)
    assert fm.name == "motd"
    req = seen[0]
    assert req.method == "PATCH"
    assert req.url.path == f"/api/admin/catalog/file-mappings/{FILE_MAP['file_map_id']}"
    assert req.headers["authorization"] == "Basic a2V5OnNlY3JldA=="
    assert json.loads(req.content) == {"description": "hi", "enabled": True}


def test_none_sends_null_and_omitted_fields_are_left_out() -> None:
    bodies: list[Any] = []

    def handler(req: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(req.content))
        return reply(200, FILE_MAP)

    kasm = client(handler)
    kasm.admin.catalog.file_mappings.update(FILE_MAP["file_map_id"], description=None)
    kasm.admin.catalog.file_mappings.update(FILE_MAP["file_map_id"], models.UpdateFileMappingRequest(description=None))
    kasm.admin.catalog.file_mappings.update(FILE_MAP["file_map_id"], {"name": "a"}, name="b")
    assert bodies == [{"description": None}, {"description": None}, {"name": "b"}]


def test_none_for_a_field_that_cannot_be_null_is_refused_before_sending() -> None:
    kasm = client(lambda req: pytest.fail("sent"))
    with pytest.raises(ValueError, match="name may be left out but not sent as null"):
        kasm.admin.catalog.file_mappings.update(FILE_MAP["file_map_id"], name=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="name may be left out but not sent as null"):
        kasm.admin.catalog.file_mappings.update(FILE_MAP["file_map_id"], models.UpdateFileMappingRequest(name=None))
    # A constraint the model declares is checked too.
    with pytest.raises(pydantic.ValidationError):
        kasm.admin.infrastructure.zones.update(ZONE, proxy_port=-1)


def test_iter_walks_every_page_from_page_0() -> None:
    pages: list[int] = []

    def handler(req: httpx.Request) -> httpx.Response:
        page = int(req.url.params["page"])
        pages.append(page)
        return reply(200, labels_page(page, 2, 5, 2 if page < 2 else 1))

    kasm = client(handler)
    names = [label.name for label in kasm.admin.platform.labels.iter(page_size=2)]
    assert names == ["l0", "l1", "l2", "l3", "l4"]
    assert pages == [0, 1, 2]
    pages.clear()
    assert [label.name for label in kasm.admin.platform.labels.iter(page=1, page_size=2)] == ["l2", "l3", "l4"]
    assert pages == [1, 2]


def test_query_and_path_parameters_and_a_204() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.method == "DELETE":
            return httpx.Response(204)
        return reply(200, {"data": [], "page": 0, "page_size": 10, "total": 0})

    kasm = client(handler)
    assert kasm.admin.infrastructure.zones.delete("a b/c") is None
    assert seen[0].url.raw_path == b"/api/admin/infrastructure/zones/a%20b%2Fc"
    kasm.admin.identity.physical_tokens.list(page=0, page_size=10, search_term="x y")
    assert dict(seen[1].url.params) == {"page": "0", "page_size": "10", "search_term": "x y"}
    with pytest.raises(ValueError, match="query parameter cannot be null"):
        kasm.admin.identity.physical_tokens.list(search_term=None)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "status,body,ct,cls",
    [
        (404, {"title": "Not Found"}, "application/problem+json", NotFoundError),
        (409, b"not json", "application/problem+json", ConflictError),
        (403, b"<html>no</html>", "text/html", ForbiddenError),
        (502, b"", "text/plain", ServerError),
        (418, b"teapot", "text/plain", KasmError),
    ],
)
def test_non_2xx_replies_are_the_subclass_for_their_status(status: int, body: Any, ct: str, cls: type) -> None:
    kasm = client(lambda req: reply(status, body, ct=ct))
    with pytest.raises(cls) as e:
        kasm.admin.catalog.images.get(ZONE)
    assert e.value.status == status
    assert e.value.operation == "admin.catalog.images.get"


def test_a_problems_fields_validation_messages_and_headers_are_on_the_error() -> None:
    problem = {"type": "about:blank", "title": "Conflict", "detail": "name taken", "instance": "/x", "extra": 1}
    kasm = client(lambda req: reply(409, problem, ct="application/problem+json", headers={"retry-after": "3"}))
    with pytest.raises(ConflictError) as e:
        kasm.admin.catalog.images.get(ZONE)
    err = e.value
    assert (err.type, err.title, err.detail, err.instance) == ("about:blank", "Conflict", "name taken", "/x")
    assert isinstance(err.problem, dict) and err.problem["extra"] == 1
    assert err.headers["retry-after"] == "3"

    detail = {"detail": [{"loc": ["body", "name"], "msg": "required"}, {"loc": "body", "msg": 3}, "junk", None]}
    kasm = client(lambda req: reply(422, detail))
    with pytest.raises(ValidationError) as v:
        kasm.admin.catalog.images.get(ZONE)
    assert [(f.loc, f.msg) for f in v.value.errors] == [(("body", "name"), "required")]
    assert "body.name: required" in str(v.value)


def test_a_problem_type_with_fields_has_its_own_class_under_its_statuss() -> None:
    body = {"type": "no-resources", "title": "No resources", "status": 409, "detail": "try later", "reason": "no agent has 4 cores"}
    kasm = client(lambda req: reply(409, body, ct="application/problem+json"))
    with pytest.raises(NoResourcesError) as e:
        kasm.session.sessions.create(image_id=ZONE)
    assert isinstance(e.value, ConflictError)
    assert isinstance(e.value.problem, models.NoResourcesProblem)
    assert e.value.problem.reason == "no agent has 4 cores"
    # Under another status it is that status's class, the body as decoded.
    kasm = client(lambda req: reply(500, body, ct="application/problem+json"))
    with pytest.raises(ServerError) as s:
        kasm.session.sessions.create(image_id=ZONE)
    assert not isinstance(s.value, NoResourcesError)
    assert isinstance(s.value.problem, dict)


def test_an_operations_declared_error_schema_types_its_body() -> None:
    body = {"type": "about:blank", "title": "Bad Request", "status": 400, "detail": "bad archive", "code": "IMPORT_VERSION_MISMATCH", "details": {"k": "v"}}
    kasm = client(lambda req: reply(400, body, ct="application/problem+json"))
    with pytest.raises(KasmError) as e:
        kasm.admin.platform.config_imports.preview(import_data="UEsDBA==", import_format="zip")
    assert isinstance(e.value.problem, models.ImportProblemDetail)
    assert e.value.problem.code == models.ImportErrorCode.IMPORT_VERSION_MISMATCH


def test_a_truncated_error_body_keeps_its_status() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(409, headers={"content-type": "application/problem+json"}, stream=Broken(b'{"tit'))

    kasm = client(handler)
    with pytest.raises(ConflictError) as e:
        kasm.admin.catalog.images.get(ZONE)
    assert "could not be read in full" in e.value.detail


def test_a_null_non_json_or_misshapen_success_is_an_error() -> None:
    for resp in (reply(200, b"null"), reply(200, b"<html/>", ct="text/html"), reply(200, b"{", ct="application/json"), reply(200, {"x": 1})):
        kasm = client(lambda req, r=resp: r)
        with pytest.raises(KasmResponseError):
            kasm.admin.catalog.file_mappings.update(FILE_MAP["file_map_id"], name="a")


def test_multipart_files_and_fields_and_null_refused() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return reply(200, FILE_MAP)

    kasm = client(handler)
    kasm.admin.catalog.file_mappings.uploads.create(file=("motd.txt", b"hello"), name="motd", destination="/tmp/motd", enabled=True)
    req = seen[0]
    assert req.headers["content-type"].startswith("multipart/form-data")
    body = req.read().decode()
    assert 'name="file"; filename="motd.txt"' in body and "hello" in body
    assert 'name="enabled"\r\n\r\ntrue' in body
    with pytest.raises(ValueError, match="cannot send null"):
        kasm.admin.catalog.file_mappings.uploads.create(file=b"x", name="m", destination="/d", description=None)  # type: ignore[arg-type]


class Tokens:
    def __init__(self) -> None:
        self.issued = 0

    def token(self) -> str:
        self.issued += 1
        return f"t{self.issued}"

    def invalidate(self) -> None:
        pass


def test_a_refreshing_token_is_replaced_once_after_a_401() -> None:
    auths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        auths.append(req.headers["authorization"])
        if len(auths) == 1:
            return httpx.Response(401, headers={"content-type": "application/json"}, stream=Broken(b"{"))
        return reply(200, FILE_MAP)

    kasm = client(handler, api_key=None, api_secret=None, token_source=Tokens())
    kasm.admin.catalog.file_mappings.update(FILE_MAP["file_map_id"], name="a")
    assert auths == ["Bearer t1", "Bearer t2"]

    # A fixed token is not resent.
    auths.clear()
    kasm = client(lambda req: (auths.append(req.headers["authorization"]), reply(401, {}))[1], api_key=None, api_secret=None, token="fixed")
    with pytest.raises(UnauthenticatedError):
        kasm.admin.catalog.images.get(ZONE)
    assert auths == ["Bearer fixed"]


def test_a_refused_connection_is_a_kasm_connection_error() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(KasmConnectionError) as e:
        client(handler).admin.catalog.images.get(ZONE)
    assert not isinstance(e.value, KasmError)


def test_request_sends_any_operation_by_path() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return reply(200, {"ok": True}) if req.method == "POST" else httpx.Response(204)

    kasm = client(handler)
    assert kasm.request("post", "/api/x/{id}", params={"id": "a/b"}, json={"n": 1}) == {"ok": True}
    assert seen[0].url.raw_path == b"/api/x/a%2Fb"
    assert json.loads(seen[0].content) == {"n": 1}
    assert kasm.request("DELETE", "/api/x") is None


def test_login_returns_a_bearer_client_and_refuses_a_second_factor() -> None:
    auths: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        auths.append(req.headers.get("authorization"))
        if req.url.path == "/api/auth/login":
            body = json.loads(req.content)
            if body["username"] == "mfa":
                return reply(200, {"outcome": "totp_required"})
            return reply(200, {"outcome": "authenticated", "token": "sess"})
        return reply(200, FILE_MAP)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    kasm = Kasm.login(BASE, "user", "pw", http_client=http)
    kasm.admin.catalog.file_mappings.update(FILE_MAP["file_map_id"], name="a")
    assert auths == [None, "Bearer sess"]
    with pytest.raises(UnauthenticatedError, match="second factor"):
        Kasm.login(BASE, "mfa", "pw", http_client=http)


def test_credentials_are_checked_and_never_shown() -> None:
    with pytest.raises(ValueError):
        Kasm(BASE)
    with pytest.raises(ValueError):
        Kasm(BASE, api_key="k")
    with pytest.raises(ValueError):
        Kasm(BASE, api_key="k", api_secret="s", token="t")
    kasm = client(lambda req: reply(204), api_key="k", api_secret="topsecret")
    assert "topsecret" not in repr(kasm) and "topsecret" not in repr(kasm._transport._auth)


async def test_async_client_pages_and_errors() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path.endswith("/labels"):
            page = int(req.url.params["page"])
            return reply(200, labels_page(page, 2, 3, 2 if page == 0 else 1))
        return reply(404, {"title": "Not Found"}, ct="application/problem+json")

    async with AsyncKasm(BASE, api_key="k", api_secret="s", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))) as kasm:
        names = [label.name async for label in kasm.admin.platform.labels.iter(page_size=2)]
        assert names == ["l0", "l1", "l2"]
        with pytest.raises(NotFoundError):
            await kasm.admin.catalog.images.get(ZONE)


def test_retries_are_off_by_default_and_then_only_for_idempotent_methods() -> None:
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.method)
        if len(calls) < 3:
            return reply(503, {"title": "busy"}, ct="application/problem+json", headers={"retry-after": "0"})
        return reply(200, FILE_MAP if req.method == "PATCH" else {"title": "x"})

    with pytest.raises(ServerError):
        client(handler).admin.catalog.images.get(ZONE)
    assert calls == ["GET"]

    calls.clear()
    with pytest.raises(ServerError):
        client(handler, retries=3).admin.catalog.file_mappings.update(FILE_MAP["file_map_id"], name="a")
    assert calls == ["PATCH"]

    calls.clear()
    kasm = client(lambda req: (calls.append(req.method), reply(503, {}, headers={"retry-after": "0"}) if len(calls) < 3 else httpx.Response(204))[1], retries=3)
    assert kasm.admin.infrastructure.zones.delete(ZONE) is None
    assert calls == ["DELETE"] * 3


def test_a_retry_after_too_long_is_not_waited_for() -> None:
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.method)
        return reply(429, {"title": "slow down"}, ct="application/problem+json", headers={"retry-after": "3600"})

    with pytest.raises(RateLimitedError) as e:
        client(handler, retries=5).admin.catalog.images.get(ZONE)
    assert calls == ["GET"]
    assert e.value.headers["retry-after"] == "3600"


def test_printing_a_model_masks_its_secrets_but_the_secret_is_sent() -> None:
    created = models.ApiConfigCreated.model_validate(
        {"api_id": ZONE, "api_key": "KEY", "api_key_secret": "hunter2", "name": "ci", "enabled": True, "read_only": False, "created": "2026-10-01T12:00:00Z", "expires": None, "last_used": None}
    )
    for s in (repr(created), str(created), f"{created}", repr([created])):
        assert "hunter2" not in s and "***" in s
    assert "KEY" in repr(created)
    assert created.api_key_secret == "hunter2" and created.model_dump()["api_key_secret"] == "hunter2"

    seen: list[Any] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return reply(200, {"outcome": "session", "token": "t"})

    login = models.LoginRequest(username="u", password="pw-123")
    assert "pw-123" not in repr(login)
    # The fake reply is not a whole session; what matters is the body sent.
    with pytest.raises(KasmResponseError):
        client(handler).auth.login.password(login)
    assert seen == [{"username": "u", "password": "pw-123"}]


def test_a_union_body_model_is_sent_as_it_is() -> None:
    seen: list[Any] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return reply(409, {"title": "x"}, ct="application/problem+json")

    body = models.UpdateVmProviderConfigRequest.model_validate({"vm_provider_name": "AWS", "aws_secret_access_key": "x"})
    kasm = client(handler)
    with pytest.raises(ConflictError):
        kasm.admin.providers.vm_configs.update(ZONE, body)
    with pytest.raises(ConflictError):
        kasm.admin.providers.vm_configs.create(models.CreateVmProviderConfigRequest.model_validate({**AWS_CREATE}))
    assert seen[0] == {"vm_provider_name": "AWS", "aws_secret_access_key": "x"}
    assert seen[1]["vm_provider_name"] == "AWS"


AWS_CREATE = {"vm_provider_config_name": "aws", "vm_provider_name": "AWS", "aws_ec2_instance_type": "t3.micro", "aws_ec2_private_key": "k"}


class BrokenClose(Broken):
    """A body that fails partway through, and fails to close too."""

    def close(self) -> None:
        raise httpx.CloseError("close failed")


class ABrokenClose(httpx.AsyncByteStream):
    async def __aiter__(self):  # type: ignore[override]
        yield b'{"tit'
        raise httpx.ReadError("connection reset")

    async def aclose(self) -> None:
        raise httpx.CloseError("close failed")


def test_a_failure_to_close_keeps_the_status() -> None:
    kasm = client(lambda req: httpx.Response(403, headers={"content-type": "application/problem+json"}, stream=BrokenClose(b'{"tit')))
    with pytest.raises(ForbiddenError) as e:
        kasm.admin.catalog.images.get(ZONE)
    assert "could not be read in full" in e.value.detail


async def test_a_failure_to_close_keeps_the_status_async() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(403, headers={"content-type": "application/problem+json"}, stream=ABrokenClose())

    async with AsyncKasm(BASE, api_key="k", api_secret="s", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))) as kasm:
        with pytest.raises(ForbiddenError):
            await kasm.admin.catalog.images.get(ZONE)


def test_request_sends_extra_headers_under_its_own() -> None:
    seen: list[httpx.Request] = []
    kasm = client(lambda req: (seen.append(req), httpx.Response(204))[1])
    kasm.request("POST", "/api/x", json={}, headers={"Idempotency-Key": "abc", "Authorization": "Bearer stolen"})
    assert seen[0].headers["idempotency-key"] == "abc"
    assert seen[0].headers["authorization"] == "Basic a2V5OnNlY3JldA=="


def test_printing_gcp_credentials_masks_the_whole_object() -> None:
    raw = {"vm_provider_name": "GCP", "gcp_credentials": {"private_key": "REVIEW_FAKE_PRIVATE_KEY", "client_email": "svc@example.com"}}
    cfg = models.GcpVmConfig.model_construct(**raw)
    union = models.VmProviderConfigResponse.model_construct(root=cfg)
    for s in (repr(cfg), str(cfg), repr(union)):
        assert "REVIEW_FAKE_PRIVATE_KEY" not in s and "svc@example.com" not in s, s
    assert raw["gcp_credentials"] == cfg.gcp_credentials  # the value is untouched

    # A dict a model holds keeps its secret keys out too, at any depth.
    from kasm_sdk._base import masked

    assert masked({"connection_info": {"nested": [{"password": "pw", "force_password_reset": True}]}}) == {
        "connection_info": {"nested": [{"password": "***", "force_password_reset": True}]}
    }
