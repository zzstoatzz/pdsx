"""tests for experimental permissioned-data helpers."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from pdsx._internal.permissioned import (
    AppPasswordRefused,
    NotAuthenticated,
    PermissionedDataUnsupported,
    SpaceQueryError,
    access_jwt,
    get_space_record,
    list_spaces,
    space_query,
    supports_permissioned_data,
)

PDS = "https://pds.example"


def _client(token: str | None = "jwt-token") -> MagicMock:
    client = MagicMock()
    client._session = MagicMock(access_jwt=token) if token else None
    return client


def _http_error(status: int, body: str) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", f"{PDS}/xrpc/com.atproto.space.listSpaces")
    response = httpx.Response(status, text=body, request=request)
    return httpx.HTTPStatusError("boom", request=request, response=response)


class TestAccessJwt:
    def test_reads_session_not_me(self) -> None:
        """the token lives on _session; client.me is a profile view."""
        client = _client("abc")
        client.me = MagicMock(spec=[])  # no access_jwt attribute
        assert access_jwt(client) == "abc"

    def test_missing_session_raises(self) -> None:
        with pytest.raises(NotAuthenticated):
            access_jwt(_client(None))


def _jwt(scope: str) -> str:
    """an unsigned JWT carrying `scope`, shaped like a PDS session token."""
    import base64
    import json

    def part(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'ES256K'})}.{part({'scope': scope, 'sub': 'did:plc:x'})}.sig"


class TestAppPasswords:
    """the PDS refuses every space call from an app-password session ("Bad token scope")."""

    @pytest.mark.parametrize(
        "scope", ["com.atproto.appPass", "com.atproto.appPassPrivileged"]
    )
    def test_app_password_session_refused_before_any_request(self, scope) -> None:
        with pytest.raises(AppPasswordRefused, match="do not accept app passwords"):
            access_jwt(_client(_jwt(scope)))

    def test_full_session_passes(self) -> None:
        token = _jwt("com.atproto.access")
        assert access_jwt(_client(token)) == token

    async def test_app_password_list_spaces_never_hits_the_pds(self, mocker) -> None:
        sent = mocker.patch("pdsx._internal.permissioned.query", new=AsyncMock())
        with pytest.raises(AppPasswordRefused):
            await list_spaces(_client(_jwt("com.atproto.appPass")), PDS)
        sent.assert_not_called()

    async def test_server_bad_token_scope_names_the_cause(self, mocker) -> None:
        mocker.patch(
            "pdsx._internal.permissioned.query",
            new=AsyncMock(
                side_effect=_http_error(
                    400, '{"error":"InvalidToken","message":"Bad token scope"}'
                )
            ),
        )
        with pytest.raises(SpaceQueryError, match="not an app password"):
            await list_spaces(_client(), PDS)


class TestUnsupportedDetection:
    """a PDS that doesn't serve com.atproto.space.* must degrade, not explode."""

    async def test_501_is_unsupported(self, mocker) -> None:
        """the documented signal: zds returns this when the flag is off."""
        mocker.patch(
            "pdsx._internal.permissioned.query",
            AsyncMock(
                side_effect=_http_error(
                    501,
                    '{"error":"MethodNotImplemented","message":"Method Not Implemented"}',
                )
            ),
        )
        with pytest.raises(PermissionedDataUnsupported):
            await space_query(_client(), "com.atproto.space.listSpaces", PDS)

    async def test_404_xrpc_not_supported_is_unsupported(self, mocker) -> None:
        mocker.patch(
            "pdsx._internal.permissioned.query",
            AsyncMock(side_effect=_http_error(404, '{"error":"XRPCNotSupported"}')),
        )
        with pytest.raises(PermissionedDataUnsupported):
            await space_query(_client(), "com.atproto.space.listSpaces", PDS)

    async def test_404_record_not_found_propagates(self, mocker) -> None:
        """a missing record on a supporting PDS is NOT a capability failure.

        Treating every 404 as "unsupported" would report a real, working
        permissioned-data host as incapable the moment a record was missing.
        """
        mocker.patch(
            "pdsx._internal.permissioned.query",
            AsyncMock(
                side_effect=_http_error(
                    404, '{"error":"RecordNotFound","message":"Record not found"}'
                )
            ),
        )
        with pytest.raises(SpaceQueryError, match="RecordNotFound"):
            await get_space_record(
                _client(),
                PDS,
                space="at://did:plc:a/space/com.example.t/s",
                repo="did:plc:a",
                collection="com.example.c",
                rkey="r",
            )

    async def test_other_errors_propagate(self, mocker) -> None:
        """auth failures must not be laundered into 'unsupported'."""
        mocker.patch(
            "pdsx._internal.permissioned.query",
            AsyncMock(side_effect=_http_error(401, '{"error":"AuthMissing"}')),
        )
        with pytest.raises(SpaceQueryError, match="AuthMissing"):
            await space_query(_client(), "com.atproto.space.listSpaces", PDS)


class TestSupportsProbe:
    async def test_false_when_unimplemented(self, mocker) -> None:
        mocker.patch(
            "pdsx._internal.permissioned.query",
            AsyncMock(side_effect=_http_error(501, '{"error":"MethodNotImplemented"}')),
        )
        assert await supports_permissioned_data(_client(), PDS) is False

    async def test_true_when_served(self, mocker) -> None:
        mocker.patch(
            "pdsx._internal.permissioned.query",
            AsyncMock(return_value={"spaces": []}),
        )
        assert await supports_permissioned_data(_client(), PDS) is True


class TestListSpacesParams:
    async def test_optional_params_omitted(self, mocker) -> None:
        q = mocker.patch(
            "pdsx._internal.permissioned.query", AsyncMock(return_value={"spaces": []})
        )
        await list_spaces(_client(), PDS)
        assert q.await_args.args[2] == {"limit": 50}

    async def test_filters_passed_through(self, mocker) -> None:
        q = mocker.patch(
            "pdsx._internal.permissioned.query", AsyncMock(return_value={"spaces": []})
        )
        await list_spaces(
            _client(),
            PDS,
            space_did="did:plc:a",
            space_type="com.example.t",
            cursor="c",
        )
        assert q.await_args.args[2] == {
            "limit": 50,
            "spaceDid": "did:plc:a",
            "spaceType": "com.example.t",
            "cursor": "c",
        }


class TestCommandDegradation:
    """enumeration degrades to an explicit empty result; targeted reads fail."""

    async def test_ls_exits_zero_and_reports_unsupported(self, mocker, capsys) -> None:
        from pdsx import cli
        from pdsx._internal.output import OutputFormat

        mocker.patch.object(
            cli,
            "list_spaces",
            AsyncMock(side_effect=PermissionedDataUnsupported("nope")),
        )
        code = await cli.cmd_spaces_list(
            _client(), PDS, output_format=OutputFormat.JSON
        )
        assert code == 0
        assert '"supported": false' in capsys.readouterr().out

    async def test_get_exits_nonzero_when_unsupported(self, mocker) -> None:
        from pdsx import cli

        mocker.patch.object(
            cli,
            "get_space_record",
            AsyncMock(side_effect=PermissionedDataUnsupported("nope")),
        )
        code = await cli.cmd_space_get(
            _client(),
            PDS,
            space="at://did:plc:a/space/com.example.t/s",
            repo="did:plc:a",
            collection="com.example.c",
            rkey="r",
        )
        assert code == 1


async def test_ls_prints_space_refs_and_marks_authority(mocker, capsys) -> None:
    """spaceView carries the ref in `space`; only the authority gets spaceRev."""
    from pdsx import cli

    mocker.patch.object(
        cli,
        "list_spaces",
        AsyncMock(
            return_value={
                "spaces": [
                    {"space": "at:space/did:plc:a/com.example.t/s", "spaceRev": "3m"},
                    {"space": "at:space/did:plc:b/com.example.t/s", "repoRev": "3m"},
                ]
            }
        ),
    )
    assert await cli.cmd_spaces_list(_client(), PDS) == 0
    out = capsys.readouterr().out
    assert "at:space/did:plc:a/com.example.t/s (authority)" in out
    assert "at:space/did:plc:b/com.example.t/s\n" in out


class TestSpaceWrites:
    """procedures POST to the caller's own PDS with the session token."""

    @pytest.fixture
    def sent(self, mocker) -> list[httpx.Request]:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path.endswith("deleteRecord"):
                return httpx.Response(200)
            if (
                request.url.path.endswith("putMembers")
                and b"did:plc:nope" in request.content
            ):
                return httpx.Response(
                    400,
                    json={"error": "PolicyMismatch", "message": "not a memberspace"},
                )
            return httpx.Response(
                200, json={"uri": "at:space/x", "cid": "bafy", "space": "at:space/x"}
            )

        real = httpx.AsyncClient
        mocker.patch(
            "pdsx._internal.permissioned.httpx.AsyncClient",
            lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
        )
        mocker.patch("pdsx._internal.permissioned.reject_private_host")
        return requests

    async def test_create_space_sends_type_policy_and_key(self, sent) -> None:
        import json

        from pdsx._internal.permissioned import build_policy, create_space

        await create_space(
            _client(),
            PDS,
            space_type="com.example.forum",
            policy=build_policy("memberspace", public_read=True),
            skey="general",
        )
        (request,) = sent
        assert request.url == f"{PDS}/xrpc/com.atproto.space.createSpace"
        assert request.headers["authorization"] == "Bearer jwt-token"
        assert json.loads(request.content) == {
            "spaceType": "com.example.forum",
            "skey": "general",
            "policy": {
                "$type": "com.atproto.memberspace.policy",
                "publicRead": True,
                "publicWrite": False,
                "publishPolicy": False,
                "publishMembers": False,
            },
        }

    async def test_write_picks_create_put_or_delete(self, sent) -> None:
        import json

        from pdsx._internal.permissioned import write_space_record

        space = "at:space/did:plc:a/com.example.forum/general"
        post = "com.example.forum.post"
        await write_space_record(
            _client(),
            PDS,
            space=space,
            repo="did:plc:b",
            collection=post,
            record={"text": "hi"},
        )
        await write_space_record(
            _client(),
            PDS,
            space=space,
            repo="did:plc:b",
            collection=post,
            record={"text": "hi"},
            rkey="r1",
        )
        deleted = await write_space_record(
            _client(),
            PDS,
            space=space,
            repo="did:plc:b",
            collection=post,
            rkey="r1",
            delete=True,
        )
        assert deleted == {}
        assert [r.url.path.rsplit(".", 1)[1] for r in sent] == [
            "createRecord",
            "putRecord",
            "deleteRecord",
        ]
        assert json.loads(sent[0].content)["record"] == {
            "$type": "com.example.forum.post",
            "text": "hi",
        }
        assert "record" not in json.loads(sent[2].content)

    async def test_refusal_names_the_error(self, sent) -> None:
        from pdsx._internal.permissioned import put_members

        with pytest.raises(SpaceQueryError, match="PolicyMismatch: not a memberspace"):
            await put_members(
                _client(),
                PDS,
                space="at:space/x",
                members=[{"did": "did:plc:nope", "read": True, "write": True}],
            )

    def test_policies(self) -> None:
        from pdsx._internal.permissioned import build_policy

        assert build_policy("personalspace") == {
            "$type": "com.atproto.personalspace.policy"
        }
        assert build_policy("managedspace", managing_app="did:web:app#mod") == {
            "$type": "com.atproto.managedspace.policy",
            "managingApp": "did:web:app#mod",
            "publishPolicy": False,
        }
        with pytest.raises(ValueError):
            build_policy("managedspace")
        with pytest.raises(ValueError):
            build_policy("groupspace")


class TestSpaceCredentialReads:
    SPACE = "at:space/did:plc:authority/com.example.forum/general"

    def test_space_authority(self) -> None:
        from pdsx._internal.permissioned import space_authority

        assert space_authority(self.SPACE) == "did:plc:authority"
        with pytest.raises(ValueError):
            space_authority("at://did:plc:a/com.example.forum/general")

    def test_signature_verifies_against_the_bound_key(self) -> None:
        """what a repo host checks: an ES256 signature, by the credential's key, over the RFC 9421 base."""
        import base64

        from atproto_crypto.verify import verify_signature
        from cryptography.hazmat.primitives.asymmetric import ec

        from pdsx._internal.permissioned import SpaceCredential, p256_did_key

        key = ec.generate_private_key(ec.SECP256R1())
        headers = SpaceCredential("cred.jwt", key).headers("did:plc:reader")
        assert headers["Authorization"] == "Atproto-Space-Credential cred.jwt"
        assert headers["Signature-Input"] == (
            'sig=("authorization" "atproto-space-audience");tag="atproto-space-credential"'
        )
        base = (
            b'"authorization": Atproto-Space-Credential cred.jwt\n'
            b'"atproto-space-audience": did:plc:reader\n'
            b'"@signature-params": ("authorization" "atproto-space-audience");'
            b'tag="atproto-space-credential"'
        )
        signature = base64.b64decode(
            headers["Signature"].removeprefix("sig=:").removesuffix(":")
        )
        assert len(signature) == 64
        assert verify_signature(p256_did_key(key), base, signature)
        assert p256_did_key(key).startswith("did:key:zDn")

    async def test_authorize_then_read_another_repo(self, mocker) -> None:
        import json

        from pdsx._internal import permissioned

        hosts = {
            "did:plc:authority": "https://authority.example",
            "did:plc:writer": "https://writer.example",
        }
        mocker.patch.object(
            permissioned, "discover_pds", AsyncMock(side_effect=hosts.__getitem__)
        )
        mocker.patch.object(permissioned, "reject_private_host")
        q = mocker.patch.object(
            permissioned, "query", AsyncMock(return_value={"token": "deleg"})
        )
        sent: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            if request.url.path.endswith("authorizeSpaceSync"):
                return httpx.Response(
                    200, json={"credential": "cred.jwt", "spaceRev": "3m"}
                )
            return httpx.Response(200, json={"records": []})

        real = httpx.AsyncClient
        mocker.patch.object(
            permissioned.httpx,
            "AsyncClient",
            lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
        )
        credential = await permissioned.authorize_space(
            _client(), PDS, space=self.SPACE
        )
        assert q.await_args.args[:3] == (
            "com.atproto.space.getDelegationToken",
            PDS,
            {"space": self.SPACE},
        )
        assert q.await_args.kwargs["auth_token"] == "jwt-token"
        authorize = sent[0]
        assert (
            str(authorize.url)
            == "https://authority.example/xrpc/com.atproto.space.authorizeSpaceSync"
        )
        assert "authorization" not in authorize.headers
        body = json.loads(authorize.content)
        assert body["delegationToken"] == "deleg"
        assert body["credentialKey"] == permissioned.p256_did_key(credential.key)

        await permissioned.read_space_repo(
            credential,
            space=self.SPACE,
            repo="did:plc:writer",
            collection="com.example.forum.post",
        )
        read = sent[1]
        assert read.url.host == "writer.example"
        assert read.url.path == "/xrpc/com.atproto.space.listRecords"
        assert read.headers["atproto-space-audience"] == "did:plc:writer"
        assert read.headers["authorization"] == "Atproto-Space-Credential cred.jwt"
