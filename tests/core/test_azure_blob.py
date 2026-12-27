"""The Azure client against a fake transport: sign-in, add-only upload, listing, and what errors may say."""

from collections.abc import Callable
from urllib.parse import parse_qs

import httpx
import pytest

from jobagent.core import azure_blob
from jobagent.core.azure_blob import BlobError, BlobStore, azure_token, http_client, md5

ENV = {
    "ACTIONS_ID_TOKEN_REQUEST_URL": "https://github.example.com/token?api-version=2.0",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "PRIVATE-BEARER",
}
PRIVATE = ("PRIVATE", "acct", "box", "tenant-1", "https://")
Handler = Callable[[httpx.Request], httpx.Response]


def store(handler: Handler) -> BlobStore:
    return BlobStore(http_client(httpx.MockTransport(handler)), "acct", "box", "PRIVATE-TOKEN")


def sign_in(handler: Handler, env: dict[str, str] = ENV) -> str:
    client = http_client(httpx.MockTransport(handler))
    return azure_token(client, env, tenant_id="tenant-1", client_id="client-1")


def test_the_github_token_is_exchanged_for_an_azure_one() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "github.example.com":
            assert request.headers["Authorization"] == "Bearer PRIVATE-BEARER"
            assert dict(request.url.params) == {
                "api-version": "2.0",
                "audience": "api://AzureADTokenExchange",
            }
            return httpx.Response(200, json={"value": "gh-jwt"})
        assert str(request.url) == "https://login.microsoftonline.com/tenant-1/oauth2/v2.0/token"
        form = parse_qs(request.content.decode())
        assert form["client_assertion"] == ["gh-jwt"]
        assert form["client_id"] == ["client-1"]
        assert form["scope"] == ["https://storage.azure.com/.default"]
        return httpx.Response(200, json={"access_token": "azure"})

    assert sign_in(handle) == "azure"


def test_without_the_permission_there_is_no_token() -> None:
    with pytest.raises(BlobError, match="id-token: write"):
        sign_in(lambda _: httpx.Response(500), env={})


@pytest.mark.parametrize("answer", [httpx.Response(401, text="PRIVATE body"), httpx.Response(200, json={})])
def test_a_refused_sign_in_says_only_the_step_and_status(answer: httpx.Response) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        github = request.url.host == "github.example.com"
        return httpx.Response(200, json={"value": "PRIVATE-jwt"}) if github else answer

    with pytest.raises(BlobError, match="Azure sign-in: ") as caught:
        sign_in(handle)
    assert not any(word in str(caught.value) for word in PRIVATE)


def test_upload_creates_and_never_overwrites() -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, headers={"Content-MD5": md5(b"dump")})

    store(handle).put_new("daily/a.dump", b"dump")
    [request] = seen
    assert (request.method, str(request.url)) == (
        "PUT",
        "https://acct.blob.core.windows.net/box/daily/a.dump",
    )
    assert request.headers["If-None-Match"] == "*"
    assert request.headers["x-ms-blob-type"] == "BlockBlob"
    assert request.headers["Content-MD5"] == md5(b"dump")
    assert request.content == b"dump"


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (
            httpx.Response(409, headers={"x-ms-error-code": "BlobAlreadyExists"}),
            "upload: HTTP 409 BlobAlreadyExists",
        ),
        (httpx.Response(403, text="PRIVATE acct"), "upload: HTTP 403"),
        (httpx.Response(403, headers={"x-ms-error-code": "https://acct/ PRIVATE"}), "upload: HTTP 403"),
        (httpx.Response(201, headers={"Content-MD5": "other"}), "upload: not confirmed"),
        (httpx.Response(201), "upload: not confirmed"),
        (httpx.Response(200, headers={"Content-MD5": md5(b"dump")}), "upload: not confirmed"),
    ],
)
def test_an_upload_that_is_not_confirmed_fails(answer: httpx.Response, message: str) -> None:
    with pytest.raises(BlobError) as caught:
        store(lambda _: answer).put_new("daily/a.dump", b"dump")
    assert str(caught.value) == message


def test_a_network_error_says_only_its_type() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("https://acct.blob PRIVATE")

    with pytest.raises(BlobError) as caught:
        store(handle).get("daily/a.dump")
    assert str(caught.value) == "download: ConnectTimeout"


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(azure_blob, "RETRY_WAIT", 0)


def test_a_passing_problem_is_tried_again_and_a_refusal_is_not() -> None:
    answers: list[int] = []

    def flaky(request: httpx.Request) -> httpx.Response:
        answers.append(1)
        if len(answers) == 1:
            raise httpx.ConnectError("x")
        return httpx.Response(503 if len(answers) == 2 else 200, content=b"dump")

    assert store(flaky).get("daily/a.dump") == b"dump"
    assert len(answers) == 3

    def refuses(request: httpx.Request) -> httpx.Response:
        answers.append(1)
        return httpx.Response(403)

    answers.clear()
    with pytest.raises(BlobError, match="HTTP 403"):
        store(refuses).get("daily/a.dump")
    assert len(answers) == 1

    answers.clear()
    with pytest.raises(BlobError, match="HTTP 500"):
        store(lambda _: answers.append(1) or httpx.Response(500)).get("daily/a.dump")
    assert len(answers) == azure_blob.ATTEMPTS


def test_names_follows_every_page() -> None:
    def page(name: str, marker: str) -> bytes:
        body = f"<Blobs><Blob><Name>{name}</Name></Blob></Blobs><NextMarker>{marker}</NextMarker>"
        return (
            b"\xef\xbb\xbf" + f'<?xml version="1.0"?><EnumerationResults>{body}</EnumerationResults>'.encode()
        )

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.params["prefix"] == "daily/"
        second = request.url.params.get("marker") == "m2"
        return httpx.Response(200, content=page("daily/b", "") if second else page("daily/a", "m2"))

    assert store(handle).names("daily/") == ["daily/a", "daily/b"]
