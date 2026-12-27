"""The database backups' Azure Blob container, over plain httpx (no Azure SDK).

Sign-in is GitHub's OpenID Connect: the job's own short-lived token is exchanged for an Azure one, so no
password is stored anywhere. Two identities use this: one may only ADD blobs, the other only read them.
Errors carry the step, the HTTP status and Azure's fixed error code; never a URL, the account, a token or a
response body (Actions logs are public).
"""

import base64
import hashlib
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Mapping

import httpx

from jobagent.core.http import USER_AGENT

AUDIENCE = "api://AzureADTokenExchange"
LOGIN = "https://login.microsoftonline.com"
SCOPE = "https://storage.azure.com/.default"
API_VERSION = "2021-12-02"
TOKEN_TIMEOUT = 30.0
BLOB_TIMEOUT = 40.0  # ample for a few MB; three attempts must fit in the job
ATTEMPTS = 3  # on a network error or a 5xx only
RETRY_WAIT = 3.0  # seconds
_CODE = re.compile(r"[A-Za-z0-9_]{1,60}")


class BlobError(Exception):
    """A step that failed. The message is safe for public logs."""


def http_client(transport: httpx.BaseTransport | None = None) -> httpx.Client:
    return httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=BLOB_TIMEOUT, transport=transport)


def _send(client: httpx.Client, step: str, method: str, url: str, **kwargs: object) -> httpx.Response:
    """One request, tried again after a network error or a 5xx. An upload that did arrive although its answer
    was lost gets a 409 on the next try: reported as failed, since the add-only identity cannot look."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            response = client.request(method, url, **kwargs)  # type: ignore[arg-type]
        except httpx.HTTPError as exc:
            if attempt == ATTEMPTS:
                raise BlobError(f"{step}: {type(exc).__name__}") from None
        else:
            if response.status_code < 500 or attempt == ATTEMPTS:
                return _checked(response, step)
        time.sleep(RETRY_WAIT)
    raise AssertionError("unreachable")


def _checked(response: httpx.Response, step: str) -> httpx.Response:
    if response.status_code >= 300:
        code = response.headers.get("x-ms-error-code", "")
        detail = f" {code}" if _CODE.fullmatch(code) else ""
        raise BlobError(f"{step}: HTTP {response.status_code}{detail}")
    return response


def _field(response: httpx.Response, step: str, name: str) -> str:
    try:
        value = response.json()[name]
    except (ValueError, KeyError, TypeError):
        value = None
    if not isinstance(value, str) or not value:
        raise BlobError(f"{step}: unexpected answer")
    return value


def azure_token(client: httpx.Client, env: Mapping[str, str], *, tenant_id: str, client_id: str) -> str:
    """GitHub's token for this job, exchanged for an Azure Storage token. env: the job's environment."""
    url, bearer = env.get("ACTIONS_ID_TOKEN_REQUEST_URL"), env.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if not url or not bearer:
        raise BlobError("GitHub sign-in token: not available (the job needs id-token: write)")
    step = "GitHub sign-in token"
    target = httpx.URL(url).copy_merge_params({"audience": AUDIENCE})
    headers = {"Authorization": f"Bearer {bearer}"}
    answer = _send(client, step, "GET", str(target), headers=headers, timeout=TOKEN_TIMEOUT)
    assertion = _field(answer, step, "value")
    step = "Azure sign-in"
    form = {
        "grant_type": "client_credentials",
        "client_id": client_id,
        "scope": SCOPE,
        "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
        "client_assertion": assertion,
    }
    answer = _send(
        client, step, "POST", f"{LOGIN}/{tenant_id}/oauth2/v2.0/token", data=form, timeout=TOKEN_TIMEOUT
    )
    return _field(answer, step, "access_token")


def md5(data: bytes) -> str:
    """Content-MD5 as Azure writes it (an integrity check, not security)."""
    return base64.b64encode(hashlib.md5(data, usedforsecurity=False).digest()).decode()


class BlobStore:
    """One private container."""

    def __init__(self, client: httpx.Client, account: str, container: str, token: str) -> None:
        self._client = client
        self._base = f"https://{account}.blob.core.windows.net/{container}"
        self._headers = {"Authorization": f"Bearer {token}", "x-ms-version": API_VERSION}

    def put_new(self, name: str, data: bytes) -> None:
        """Create a blob, never overwrite one. Returns only when Azure confirms it holds these bytes."""
        digest = md5(data)
        headers = {
            **self._headers,
            "x-ms-blob-type": "BlockBlob",
            "If-None-Match": "*",
            "Content-MD5": digest,
            "Content-Type": "application/octet-stream",
        }
        answer = _send(self._client, "upload", "PUT", f"{self._base}/{name}", content=data, headers=headers)
        if answer.status_code != 201 or answer.headers.get("Content-MD5") != digest:
            raise BlobError("upload: not confirmed")

    def names(self, prefix: str) -> list[str]:
        found: list[str] = []
        marker = ""
        while True:
            params = {"restype": "container", "comp": "list", "prefix": prefix}
            params |= {"marker": marker} if marker else {}
            answer = _send(self._client, "list", "GET", self._base, params=params, headers=self._headers)
            try:
                root = ET.fromstring(answer.content)
            except ET.ParseError:
                raise BlobError("list: unexpected answer") from None
            found += [node.text for node in root.iterfind("./Blobs/Blob/Name") if node.text]
            marker = root.findtext("NextMarker") or ""
            if not marker:
                return found

    def get(self, name: str) -> bytes:
        return _send(self._client, "download", "GET", f"{self._base}/{name}", headers=self._headers).content
