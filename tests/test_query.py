"""tests for the read-only XRPC `query` tool and its guards."""

import json
from types import SimpleNamespace
from typing import ClassVar

import pytest

from pdsx._internal.operations import _normalize_query_params, query
from pdsx._internal.resolution import (
    normalize_service_url,
    reject_private_host,
    require_origin,
)
from pdsx.mcp import server

# -----------------------------------------------------------------------------
# SSRF guard
# -----------------------------------------------------------------------------


class TestRejectPrivateHost:
    """reject_private_host refuses non-public targets (IP literals, no DNS)."""

    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1",
            "https://10.0.0.1",
            "http://192.168.1.1",
            "https://169.254.169.254",  # cloud metadata endpoint
            "http://[::1]",
        ],
    )
    def test_blocks_non_public(self, url):
        with pytest.raises(ValueError):
            reject_private_host(url)

    def test_allows_public_literal(self):
        # 8.8.8.8 is globally routable; should not raise
        reject_private_host("https://8.8.8.8")

    def test_missing_host(self):
        with pytest.raises(ValueError):
            reject_private_host("not-a-url")


# -----------------------------------------------------------------------------
# pure helpers
# -----------------------------------------------------------------------------


def test_normalize_service_url():
    assert normalize_service_url("pds.zat.dev") == "https://pds.zat.dev"
    assert normalize_service_url("https://pds.zat.dev") == "https://pds.zat.dev"
    assert normalize_service_url("http://localhost:3000") == "http://localhost:3000"


@pytest.mark.parametrize(
    "base_url",
    [
        "https://plc.directory/did:plc:xbtmt2zjwlrfegqvch7fboei/log/audit#",
        "https://plc.directory#",
        "https://example.com/.well-known/did.json?",
        "https://user@pds.zat.dev",
        "ftp://pds.zat.dev",
    ],
)
def test_query_rejects_hosts_that_are_not_origins(base_url):
    with pytest.raises(ValueError, match="not a service origin"):
        require_origin(base_url)


@pytest.mark.parametrize(
    "base_url",
    ["https://pds.zat.dev", "https://pds.zat.dev/", "http://localhost:3000"],
)
def test_query_accepts_service_origins(base_url):
    require_origin(base_url)


def test_normalize_query_params_lowercases_bools():
    assert _normalize_query_params({"a": True, "b": False, "c": 5, "d": "x"}) == {
        "a": "true",
        "b": "false",
        "c": 5,
        "d": "x",
    }


def test_oversized_query_page_requires_retry_without_skipping_records():
    big = {
        "repos": [{"did": "did:plc:" + "x" * 100} for _ in range(2000)],
        "cursor": "c",
    }
    out = server._truncate_query_response(big, retry_cursor="previous-page")
    assert out["error"] == "response_too_large"
    assert out["retry_cursor"] == "previous-page"
    assert "cursor" not in out
    assert "repos" not in out


def test_truncate_query_response_passthrough_small():
    small = {"did": "did:plc:abc", "handle": "alice.test"}
    assert server._truncate_query_response(small) == small


# -----------------------------------------------------------------------------
# query operation: GET-only, unauthenticated
# -----------------------------------------------------------------------------


class _RecordingResponse:
    def __init__(self, data: dict):
        self._data = data

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._data


class _RecordingClient:
    """fake httpx.AsyncClient that records calls and refuses to POST."""

    instances: ClassVar[list["_RecordingClient"]] = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.calls: list = []
        self.response = _RecordingResponse(
            {
                "repos": [
                    {"did": "did:plc:b64lsctzqnzpv6vd4ry3qktw"},
                    {"did": "did:plc:siv7zbedip4vcet4v67piibr"},
                ]
            }
        )
        _RecordingClient.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, params=None, headers=None):
        self.calls.append(("GET", url, params, headers))
        return self.response

    async def post(self, *args, **kwargs):  # pragma: no cover - must never run
        self.calls.append(("POST", args, kwargs))
        raise AssertionError("query must never issue a POST")


@pytest.fixture
def recording_client(monkeypatch):
    # skip the live SSRF DNS check; we're not making real requests
    monkeypatch.setattr(
        "pdsx._internal.operations.reject_private_host", lambda url: None
    )
    _RecordingClient.instances.clear()
    monkeypatch.setattr("pdsx._internal.operations.httpx.AsyncClient", _RecordingClient)
    return _RecordingClient


async def test_query_is_get_only_and_enumerates_repos(recording_client):
    result = await query("com.atproto.sync.listRepos", "https://pds.zat.dev")

    client = recording_client.instances[-1]
    # GET-only: exactly one GET to the xrpc path, never a POST
    assert client.calls == [
        ("GET", "https://pds.zat.dev/xrpc/com.atproto.sync.listRepos", {}, None),
    ]
    # redirects disabled so the SSRF guard can't be bypassed by a redirect
    assert client.kwargs.get("follow_redirects") is False
    # both residents enumerated (the bug was finding only one)
    assert [r["did"] for r in result["repos"]] == [
        "did:plc:b64lsctzqnzpv6vd4ry3qktw",
        "did:plc:siv7zbedip4vcet4v67piibr",
    ]


async def test_query_normalizes_bool_params(recording_client):
    await query(
        "app.bsky.feed.getAuthorFeed",
        "https://x.test",
        params={"reverse": True, "limit": 5},
    )
    _, _, sent, _ = recording_client.instances[-1].calls[0]
    assert sent == {"reverse": "true", "limit": 5}


async def test_query_default_sends_no_authorization_header(recording_client):
    await query("app.bsky.feed.getAuthorFeed", "https://x.test")
    _, _, _, headers = recording_client.instances[-1].calls[0]
    # unauth path stays unauth — no Authorization slipped through
    assert headers is None


async def test_query_with_auth_token_sets_bearer_header(recording_client):
    await query(
        "app.bsky.notification.listNotifications",
        "https://bsky.social",
        params={"limit": 30},
        auth_token="jwt-abc",
    )
    _, url, _, headers = recording_client.instances[-1].calls[0]
    assert url == "https://bsky.social/xrpc/app.bsky.notification.listNotifications"
    assert headers == {"Authorization": "Bearer jwt-abc"}


# -----------------------------------------------------------------------------
# query tool glue: target selection
# -----------------------------------------------------------------------------


async def test_query_tool_rejects_repo_and_host():
    with pytest.raises(ValueError):
        await server.query(nsid="com.atproto.sync.listRepos", repo="a", host="b")


async def test_query_tool_selects_base_url(monkeypatch):
    captured: list = []

    async def fake_query(nsid, base_url, params=None, auth_token=None):
        captured.append(base_url)
        return {"ok": True}

    async def fake_discover(repo):
        return "https://pds.example"

    monkeypatch.setattr(server, "_query", fake_query)
    monkeypatch.setattr(server, "discover_pds", fake_discover)

    await server.query(nsid="com.atproto.sync.listRepos", host="pds.zat.dev")
    await server.query(nsid="app.bsky.actor.getProfile", params={"actor": "a"})
    await server.query(nsid="com.atproto.repo.describeRepo", repo="alice.test")

    assert captured == [
        "https://pds.zat.dev",
        server.PUBLIC_APPVIEW,
        "https://pds.example",
    ]


async def test_non_allowlisted_nsid_never_gets_credentials(monkeypatch):
    """an NSID off the allowlist is queried publicly — no session, no JWT —
    even when a caller passes the deprecated authenticated=True flag. this
    closes the private-data exfiltration surface (e.g., chat.bsky.convo.*)
    that an untrusted prompt could otherwise reach: the allowlist is the
    whole auth decision, and no caller-supplied knob can widen it."""
    captured: list = []

    async def fake_query(nsid, base_url, params=None, auth_token=None):
        captured.append({"base_url": base_url, "auth_token": auth_token})
        return {"ok": True}

    def fail_get_client(*a, **k):  # pragma: no cover - must never run
        raise AssertionError("credentials must not be touched for public NSIDs")

    monkeypatch.setattr(server, "_query", fake_query)
    monkeypatch.setattr(server, "get_atproto_client", fail_get_client)

    await server.query(nsid="chat.bsky.convo.listConvos", authenticated=True)

    assert captured == [{"base_url": server.PUBLIC_APPVIEW, "auth_token": None}]


async def test_authenticated_query_allowlist_contains_notifications():
    """sanity-check the initial allowlist covers the motivating use case."""
    assert (
        "app.bsky.notification.listNotifications"
        in server.AUTHENTICATED_QUERY_ALLOWLIST
    )


async def test_query_tool_returns_http_error_as_data(monkeypatch):
    """4xx/5xx come back as structured data instead of raising — a bad host
    guess during exploration shouldn't burn the agent's retry budget."""
    import httpx

    async def fake_query(nsid, base_url, params=None, auth_token=None):
        request = httpx.Request("GET", f"{base_url}/xrpc/{nsid}")
        response = httpx.Response(404, request=request, content=b"not found here")
        raise httpx.HTTPStatusError("404", request=request, response=response)

    monkeypatch.setattr(server, "_query", fake_query)
    result = await server.query(nsid="com.atproto.sync.listRepos", host="grain.social")
    assert isinstance(result, dict)
    assert result["error"] == "http_status"
    assert result["status"] == 404
    assert "grain.social" in result["url"]
    assert "not found here" in result["message"]


async def test_query_tool_returns_transport_error_as_data(monkeypatch):
    """DNS / connect / timeout come back as structured data, not exceptions."""
    import httpx

    async def fake_query(nsid, base_url, params=None, auth_token=None):
        request = httpx.Request("GET", f"{base_url}/xrpc/{nsid}")
        raise httpx.ConnectError("nodename nor servname provided", request=request)

    monkeypatch.setattr(server, "_query", fake_query)
    result = await server.query(
        nsid="com.atproto.sync.listRepos", host="pds.grain.social"
    )
    assert isinstance(result, dict)
    assert result["error"] == "transport"
    assert "ConnectError" in result["message"]


async def test_query_tool_returns_non_json_error_as_data(monkeypatch):
    """a method that returns binary (e.g. sync.getBlob) shouldn't crash — tell
    the caller they reached for the wrong tool."""
    import json as _json

    async def fake_query(nsid, base_url, params=None, auth_token=None):
        raise _json.JSONDecodeError("Expecting value", "\x89PNG", 0)

    monkeypatch.setattr(server, "_query", fake_query)
    result = await server.query(
        nsid="com.atproto.sync.getBlob", host="pds.zzstoatzz.io"
    )
    assert isinstance(result, dict)
    assert result["error"] == "non_json_response"
    assert "com.atproto.sync.getBlob" in result["message"]
    assert "binary" in result["message"]


async def test_unauthenticated_query_accepts_any_nsid_monkeypatched(monkeypatch):
    """the allowlist gate must not affect the unauth path — public reads
    of any NSID are still fine."""
    captured: list = []

    async def fake_query(nsid, base_url, params=None, auth_token=None):
        captured.append((nsid, auth_token))
        return {"ok": True}

    monkeypatch.setattr(server, "_query", fake_query)
    # an NSID nowhere near the allowlist — fine because authenticated=False
    await server.query(
        nsid="chat.bsky.convo.listConvos", host="x.test", authenticated=False
    )
    assert captured == [("chat.bsky.convo.listConvos", None)]


async def test_query_tool_authenticated_uses_caller_pds_and_jwt(monkeypatch):
    """an allowlisted NSID with no host/repo routes to the caller's PDS and
    attaches the session JWT as Bearer automatically — no flag needed. the
    PDS proxies app.bsky.* auth calls to the AppView."""
    from contextlib import asynccontextmanager

    captured: list = []

    async def fake_query(nsid, base_url, params=None, auth_token=None):
        captured.append({"nsid": nsid, "base_url": base_url, "auth_token": auth_token})
        return {"notifications": []}

    class _FakeSession:
        access_jwt = "jwt-from-session"

    class _FakeProfile:
        """client.me is a profile view — it has NO access_jwt attribute.

        the original version of this test put the jwt on `me`, which encoded
        the exact bug it should have caught: the server read the jwt from
        client.me and every real authenticated query failed after login.
        the fake must match the real SDK shape: jwt on client._session only.
        """

        handle = "someone.example"
        did = "did:plc:someone"

    class _FakeClient:
        me = _FakeProfile()
        _session = _FakeSession()

    @asynccontextmanager
    async def fake_get_client(require_auth=False, operation="", target_repo=None):
        assert require_auth is True
        yield _FakeClient()

    async def fake_resolve_pds_url():
        return "https://my-pds.example"

    monkeypatch.setattr(server, "_query", fake_query)
    monkeypatch.setattr(server, "get_atproto_client", fake_get_client)
    monkeypatch.setattr(server, "resolve_pds_url", fake_resolve_pds_url)

    await server.query(
        nsid="app.bsky.notification.listNotifications",
        params={"limit": 30},
    )

    assert captured == [
        {
            "nsid": "app.bsky.notification.listNotifications",
            "base_url": "https://my-pds.example",
            "auth_token": "jwt-from-session",
        }
    ]


async def test_query_select_projects_with_jq(monkeypatch):
    posts = {
        "posts": [
            {
                "uri": "at://a/1",
                "author": {"handle": "a.test"},
                "record": {"text": "one"},
                "embed": {"big": "x" * 500},
            },
            {
                "uri": "at://b/2",
                "author": {"handle": "b.test"},
                "record": {"text": "two"},
            },
        ]
    }

    async def fake_query(nsid, base_url, params, auth_token=None):
        return posts

    monkeypatch.setattr(server, "_query", fake_query)
    fn = getattr(server.query, "fn", server.query)
    out = await fn(
        "app.bsky.feed.getPosts",
        params={"uris": ["at://a/1", "at://b/2"]},
        select=".posts[] | {uri, handle: .author.handle, text: .record.text}",
    )
    assert out == [
        {"uri": "at://a/1", "handle": "a.test", "text": "one"},
        {"uri": "at://b/2", "handle": "b.test", "text": "two"},
    ]
    single = await fn("app.bsky.feed.getPosts", params={}, select=".posts | length")
    assert single == [2]
    bad = await fn("app.bsky.feed.getPosts", params={}, select=".posts[")
    assert isinstance(bad, dict)
    assert bad["error"] == "bad_select"


def test_oversized_projection_requires_retry():
    items = [{"text": "x" * 1000} for _ in range(60)]
    out = server._truncate_query_response(items)
    assert out["error"] == "response_too_large"
    assert out["retry_cursor"] is None
    assert len(json.dumps(out)) <= server.MAX_RESPONSE_CHARS + 200


async def test_list_records_select_projects_and_returns_cursor(monkeypatch):
    class Rec:
        def __init__(self, i):
            self.uri = f"at://did:plc:me/app.bsky.feed.like/{i}"
            self.cid = "cid"
            self.value = {
                "subject": {"uri": f"at://x/post/{i}", "cid": "c"},
                "createdAt": "2026-09-03T00:00:00Z",
            }

    class Resp:
        records: ClassVar[list[Rec]] = [Rec(1), Rec(2)]
        cursor = "2"

    async def fake_list(client, collection, limit, repo=None, cursor=None):
        return Resp()

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(server, "_list_records", fake_list)
    monkeypatch.setattr(server, "get_atproto_client", lambda **kw: FakeClient())
    fn = getattr(server.list_records, "fn", server.list_records)
    out = await fn(
        "app.bsky.feed.like",
        limit=100,
        repo="zzstoatzz.io",
        select=".[] | .value.subject.uri",
    )
    assert out == {"results": ["at://x/post/1", "at://x/post/2"], "cursor": "2"}


@pytest.mark.parametrize("select", [None, ".[]"])
async def test_list_records_oversized_page_can_retry_without_losing_records(
    monkeypatch, select
):
    records = [
        SimpleNamespace(
            uri=f"at://did:plc:me/app.bsky.feed.post/{i}",
            cid=f"cid{i}",
            value={
                "text": "x" * 12000,
                "reply": {"parent": {"uri": "at://x/post/parent", "cid": "p"}},
            },
        )
        for i in range(3)
    ]
    calls = []

    async def fake_list(client, collection, limit, repo=None, cursor=None):
        calls.append((limit, cursor))
        start = {None: 0, "opaque-next": 2}[cursor]
        page = records[start : start + limit]
        return SimpleNamespace(
            records=page, cursor="opaque-next" if start + len(page) < 3 else None
        )

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(server, "_list_records", fake_list)
    monkeypatch.setattr(server, "get_atproto_client", lambda **kw: FakeClient())
    fn = getattr(server.list_records, "fn", server.list_records)
    failed = await fn("app.bsky.feed.post", limit=3, repo="me.test", select=select)
    assert failed["error"] == "response_too_large"
    first = await fn(
        "app.bsky.feed.post",
        limit=2,
        repo="me.test",
        select=select,
        cursor=failed["retry_cursor"],
    )
    second = await fn(
        "app.bsky.feed.post",
        limit=2,
        repo="me.test",
        select=select,
        cursor=first["cursor"],
    )
    assert [r["uri"] for r in first["results"] + second["results"]] == [
        r.uri for r in records
    ]
    assert first["results"][0]["value"]["reply"]["parent"] == "at://x/post/parent"
    assert second["cursor"] is None
    assert calls == [(3, None), (2, None), (2, "opaque-next")]


class TestSandboxOverrides:
    """a local sandbox runs its PDS and PLC on private addresses."""

    def test_allow_private_hosts(self, monkeypatch):
        monkeypatch.setenv("PDSX_ALLOW_PRIVATE_HOSTS", "1")
        reject_private_host("http://127.0.0.1")

    def test_only_exact_opt_in(self, monkeypatch):
        monkeypatch.setenv("PDSX_ALLOW_PRIVATE_HOSTS", "true")
        with pytest.raises(ValueError):
            reject_private_host("http://127.0.0.1")

    def test_resolver_reads_sandbox_plc(self, monkeypatch):
        from pdsx._internal.resolution import id_resolver

        monkeypatch.setenv("PDSX_PLC_DIRECTORY", "https://plc.sandbox.test/")
        assert (
            vars(id_resolver().did._methods["plc"])["_plc_url"]
            == "https://plc.sandbox.test"
        )
