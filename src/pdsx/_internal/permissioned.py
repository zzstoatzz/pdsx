"""experimental permissioned-data helpers (`com.atproto.space.*`).

The permissioned-data proposal is still moving and most PDS implementations do
not serve the namespace at all. Everything here is built to degrade cleanly on
those hosts rather than surface a raw HTTP error, so callers can offer the
commands unconditionally.

Detection is necessarily authenticated: PDS implementations run auth middleware
before method dispatch, so an anonymous probe returns 401 on a host that
supports permissioned data and 401 on one that does not. The distinguishing
signal only appears once a request carries credentials.

Proposal: https://github.com/bluesky-social/proposals/tree/main/0016-permissioned-data
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx
from atproto_crypto.consts import P256_JWT_ALG
from atproto_crypto.did import format_did_key
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from pdsx._internal.operations import query
from pdsx._internal.resolution import discover_pds, reject_private_host, require_origin

if TYPE_CHECKING:
    from atproto import AsyncClient

LIST_SPACES = "com.atproto.space.listSpaces"
LIST_RECORDS = "com.atproto.space.listRecords"
GET_RECORD = "com.atproto.space.getRecord"
CREATE_SPACE = "com.atproto.space.createSpace"
GET_SPACE = "com.atproto.space.getSpace"
DELETE_SPACE = "com.atproto.space.deleteSpace"
CREATE_RECORD = "com.atproto.space.createRecord"
PUT_RECORD = "com.atproto.space.putRecord"
DELETE_RECORD = "com.atproto.space.deleteRecord"
PUT_MEMBERS = "com.atproto.memberspace.putMembers"
REMOVE_MEMBERS = "com.atproto.memberspace.removeMembers"
LIST_MEMBERS = "com.atproto.memberspace.listMembers"

# the policies every spaces-capable PDS must support
POLICY_TYPES = {
    "personalspace": "com.atproto.personalspace.policy",
    "memberspace": "com.atproto.memberspace.policy",
    "managedspace": "com.atproto.managedspace.policy",
}

# a host that never implemented the namespace and one that implements it behind
# a disabled operator flag both answer this way; the wire gives us no way to
# tell them apart, so callers must not claim to know which it is
_UNSUPPORTED_ERRORS = ("MethodNotImplemented", "XRPCNotSupported")


class PermissionedDataUnsupported(Exception):
    """the target PDS does not serve `com.atproto.space.*`.

    Either the implementation lacks permissioned data entirely or an operator
    has disabled it. Both are reported the same way upstream.
    """


class NotAuthenticated(Exception):
    """permissioned-data reads require an authenticated session."""


class SpaceQueryError(Exception):
    """the PDS served the method and rejected the request.

    Distinct from PermissionedDataUnsupported: the namespace works, this
    particular call did not (missing space, missing record, no access).
    """


# an app-password session's access token carries one of these scopes. the reference
# PDS serves `com.atproto.space.*` only to full-access sessions (and OAuth), so it
# answers every space call from one of these with `InvalidToken: Bad token scope`,
# privileged or not.
APP_PASSWORD_SCOPES = frozenset(
    {"com.atproto.appPass", "com.atproto.appPassPrivileged"}
)

APP_PASSWORD_REFUSED = (
    "spaces do not accept app passwords: the PDS refuses every com.atproto.space.* "
    "call from an app-password session, even a privileged one. sign in with the "
    "account password to use spaces "
    "(https://atproto.com/guides/private-app-tutorial#prerequisites)"
)


class AppPasswordRefused(SpaceQueryError):
    """the session came from an app password, and spaces refuse app passwords."""

    def __init__(self, message: str = APP_PASSWORD_REFUSED) -> None:
        super().__init__(message)


def token_scope(token: str) -> str | None:
    """the `scope` claim of a session JWT, read without verifying it (None if unreadable)."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(
            base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        )
    except (IndexError, ValueError):
        return None
    scope = claims.get("scope") if isinstance(claims, dict) else None
    return scope if isinstance(scope, str) else None


def access_jwt(client: AsyncClient) -> str:
    """pull the session JWT off an authenticated client.

    The token lives on ``client._session``; ``client.me`` is a profile view and
    has no ``access_jwt``, so reading it from there fails *after* a successful
    login and looks like missing credentials.

    Raises AppPasswordRefused before any request when the session came from an
    app password, since the PDS would refuse it with a bare "Bad token scope".
    """
    session = getattr(client, "_session", None)
    token = getattr(session, "access_jwt", None) if session is not None else None
    if not token:
        raise NotAuthenticated("permissioned-data reads require authentication")
    if token_scope(token) in APP_PASSWORD_SCOPES:
        raise AppPasswordRefused()
    return token


def _is_unsupported(exc: httpx.HTTPStatusError) -> bool:
    """does this response mean "this PDS doesn't do permissioned data"?"""
    status = exc.response.status_code
    if status == 501:
        return True
    # some hosts answer unknown XRPC methods with 404 + an atproto error body;
    # a bare 404 is not enough, since it's also how a real method reports a
    # missing space or record
    if status == 404:
        return any(name in exc.response.text for name in _UNSUPPORTED_ERRORS)
    return False


async def space_query(
    client: AsyncClient,
    nsid: str,
    pds_url: str,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """issue an authenticated permissioned-data query.

    Raises:
        NotAuthenticated: if the client has no session
        PermissionedDataUnsupported: if the PDS does not serve the namespace
    """
    token = access_jwt(client)
    try:
        return await query(nsid, pds_url, params or {}, auth_token=token)
    except httpx.HTTPStatusError as exc:
        if _is_unsupported(exc):
            raise PermissionedDataUnsupported(
                f"{pds_url} does not serve permissioned data "
                f"(it may be unimplemented, or disabled by the operator)"
            ) from exc
        raise SpaceQueryError(_describe_error(exc)) from exc


async def space_procedure(
    client: AsyncClient,
    nsid: str,
    pds_url: str,
    body: dict[str, Any],
    timeout: float = 10.0,
) -> dict[str, Any]:
    """issue an authenticated permissioned-data procedure (HTTP POST) on the caller's own PDS.

    Raises:
        NotAuthenticated: if the client has no session
        PermissionedDataUnsupported: if the PDS does not serve the namespace
        SpaceQueryError: if the PDS served the method and refused the request
    """
    token = access_jwt(client)
    require_origin(pds_url)
    reject_private_host(pds_url)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as http:
        response = await http.post(
            f"{pds_url.rstrip('/')}/xrpc/{nsid}",
            json=body,
            headers={"Authorization": f"Bearer {token}"},
        )
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        if _is_unsupported(exc):
            raise PermissionedDataUnsupported(
                f"{pds_url} does not serve permissioned data "
                f"(it may be unimplemented, or disabled by the operator)"
            ) from exc
        raise SpaceQueryError(_describe_error(exc)) from exc
    if not response.content:
        return {}
    data = response.json()
    return data if isinstance(data, dict) else {"result": data}


def build_policy(
    policy: str,
    *,
    public_read: bool = False,
    public_write: bool = False,
    publish_policy: bool = False,
    publish_members: bool = False,
    allowed_apps: list[str] | None = None,
    managing_app: str | None = None,
) -> dict[str, Any]:
    """build one of the baseline space policies.

    personalspace has no settings. memberspace takes the public read/write and
    publish flags and an optional app allowlist. managedspace names the app
    (`did#serviceId`) whose checkAccess decides each request.
    """
    if policy not in POLICY_TYPES:
        raise ValueError(
            f"policy must be one of {sorted(POLICY_TYPES)}, got {policy!r}"
        )
    built: dict[str, Any] = {"$type": POLICY_TYPES[policy]}
    if policy == "memberspace":
        built.update(
            publicRead=public_read,
            publicWrite=public_write,
            publishPolicy=publish_policy,
            publishMembers=publish_members,
        )
        if allowed_apps:
            built["allowedApps"] = allowed_apps
    elif policy == "managedspace":
        if not managing_app:
            raise ValueError("a managedspace policy needs managing_app (did#serviceId)")
        built.update(managingApp=managing_app, publishPolicy=publish_policy)
    return built


def _describe_error(exc: httpx.HTTPStatusError) -> str:
    """render an atproto error body as one readable line.

    The raw httpx message is a URL dump with the actual reason buried in it.
    """
    try:
        body = exc.response.json()
    except ValueError:
        return f"{exc.response.status_code} {exc.response.text[:200]}"
    name = body.get("error") or exc.response.status_code
    message = body.get("message")
    if name == "InvalidToken" and message == "Bad token scope":
        message += (
            " (spaces need a session from the account password, not an app password)"
        )
    return f"{name}: {message}" if message else str(name)


async def supports_permissioned_data(client: AsyncClient, pds_url: str) -> bool:
    """probe whether a PDS serves the permissioned-data namespace.

    Uses listSpaces, which is read-only and scoped to the authenticated actor.
    """
    try:
        await space_query(client, LIST_SPACES, pds_url, {"limit": 1})
    except PermissionedDataUnsupported:
        return False
    return True


async def list_spaces(
    client: AsyncClient,
    pds_url: str,
    *,
    space_did: str | None = None,
    space_type: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    """list spaces the authenticated actor owns or holds a writer repo in.

    Being named in a space's member list does not put it here — that is
    management policy state, not actor-local space state.
    """
    params: dict[str, Any] = {"limit": limit}
    if space_did:
        params["spaceDid"] = space_did
    if space_type:
        params["spaceType"] = space_type
    if cursor:
        params["cursor"] = cursor
    return await space_query(client, LIST_SPACES, pds_url, params)


async def list_space_records(
    client: AsyncClient,
    pds_url: str,
    *,
    space: str,
    repo: str,
    collection: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
    exclude_values: bool = False,
) -> dict[str, Any]:
    """list records in a permissioned space.

    Values are returned by default, per the proposal; pass exclude_values to
    get just collection/rkey/cid without materializing record JSON.
    """
    params: dict[str, Any] = {"space": space, "repo": repo, "limit": limit}
    if collection:
        params["collection"] = collection
    if cursor:
        params["cursor"] = cursor
    if exclude_values:
        params["excludeValues"] = True
    return await space_query(client, LIST_RECORDS, pds_url, params)


async def get_space_record(
    client: AsyncClient,
    pds_url: str,
    *,
    space: str,
    repo: str,
    collection: str,
    rkey: str,
) -> dict[str, Any]:
    """get a single record from a permissioned space."""
    return await space_query(
        client,
        GET_RECORD,
        pds_url,
        {"space": space, "repo": repo, "collection": collection, "rkey": rkey},
    )


async def create_space(
    client: AsyncClient,
    pds_url: str,
    *,
    space_type: str,
    policy: dict[str, Any],
    skey: str | None = None,
) -> dict[str, Any]:
    """create a space with the authenticated account as its authority."""
    body: dict[str, Any] = {"spaceType": space_type, "policy": policy}
    if skey:
        body["skey"] = skey
    return await space_procedure(client, CREATE_SPACE, pds_url, body)


async def get_space(client: AsyncClient, pds_url: str, *, space: str) -> dict[str, Any]:
    """get a space and its policy. only its authority may ask."""
    return await space_query(client, GET_SPACE, pds_url, {"space": space})


async def delete_space(
    client: AsyncClient, pds_url: str, *, space: str
) -> dict[str, Any]:
    """delete a space the authenticated account is the authority of."""
    return await space_procedure(client, DELETE_SPACE, pds_url, {"space": space})


async def write_space_record(
    client: AsyncClient,
    pds_url: str,
    *,
    space: str,
    repo: str,
    collection: str,
    record: dict[str, Any] | None = None,
    rkey: str | None = None,
    validate: bool | None = None,
    delete: bool = False,
) -> dict[str, Any]:
    """create, put (rkey given) or delete a record in the caller's own repo in a space.

    writes always land in the caller's repo on the caller's PDS, whoever the
    space's authority is.
    """
    body: dict[str, Any] = {"space": space, "repo": repo, "collection": collection}
    if delete:
        if not rkey:
            raise ValueError("deleting a space record needs its rkey")
        body["rkey"] = rkey
        return await space_procedure(client, DELETE_RECORD, pds_url, body)
    if record is None:
        raise ValueError("writing a space record needs the record")
    body["record"] = {"$type": collection, **record}
    if validate is not None:
        body["validate"] = validate
    if rkey:
        body["rkey"] = rkey
        return await space_procedure(client, PUT_RECORD, pds_url, body)
    return await space_procedure(client, CREATE_RECORD, pds_url, body)


async def put_members(
    client: AsyncClient,
    pds_url: str,
    *,
    space: str,
    members: list[dict[str, Any]],
) -> dict[str, Any]:
    """add members to a memberspace, or change their read/write access."""
    return await space_procedure(
        client, PUT_MEMBERS, pds_url, {"space": space, "members": members}
    )


async def remove_members(
    client: AsyncClient, pds_url: str, *, space: str, dids: list[str]
) -> dict[str, Any]:
    """remove members from a memberspace."""
    return await space_procedure(
        client, REMOVE_MEMBERS, pds_url, {"space": space, "dids": dids}
    )


async def list_members(
    client: AsyncClient,
    pds_url: str,
    *,
    space: str,
    limit: int = 100,
    cursor: str | None = None,
) -> dict[str, Any]:
    """list a memberspace's members. only its authority may ask."""
    params: dict[str, Any] = {"space": space, "limit": limit}
    if cursor:
        params["cursor"] = cursor
    return await space_query(client, LIST_MEMBERS, pds_url, params)


# -- reading another account's repo in a space -------------------------------------------------------
#
# a session only reads its own space repo. anything else takes a space credential: the reader's own PDS
# issues a one-use delegation token, the space host (the authority's PDS) exchanges it for a short-lived
# credential bound to a fresh P-256 key, and each read carries the credential plus an RFC 9421 signature
# over it and the repo owner's DID.

GET_DELEGATION_TOKEN = "com.atproto.space.getDelegationToken"
AUTHORIZE_SPACE_SYNC = "com.atproto.space.authorizeSpaceSync"
CREDENTIAL_SIGNATURE_INPUT = (
    '("authorization" "atproto-space-audience");tag="atproto-space-credential"'
)


def space_authority(space: str) -> str:
    """the authority DID of an `at:space/{did}/{type}/{skey}` ref."""
    parts = space.removeprefix("at:space/").split("/")
    if (
        not space.startswith("at:space/")
        or len(parts) < 3
        or not parts[0].startswith("did:")
    ):
        raise ValueError(
            f"not a space ref: {space!r} (expected at:space/<did>/<type>/<skey>)"
        )
    return parts[0]


@dataclass
class SpaceCredential:
    """a space credential and the P-256 key it is bound to."""

    credential: str
    key: ec.EllipticCurvePrivateKey
    space_rev: str | None = None

    def headers(self, audience: str) -> dict[str, str]:
        """headers for one read from the repo owned by `audience` (the authority, at the space host)."""
        authorization = f"Atproto-Space-Credential {self.credential}"
        base = "\n".join(
            (
                f'"authorization": {authorization}',
                f'"atproto-space-audience": {audience}',
                f'"@signature-params": {CREDENTIAL_SIGNATURE_INPUT}',
            )
        ).encode()
        r, s = decode_dss_signature(self.key.sign(base, ec.ECDSA(hashes.SHA256())))
        n = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
        s = min(s, n - s)
        signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        return {
            "Authorization": authorization,
            "Atproto-Space-Audience": audience,
            "Signature-Input": f"sig={CREDENTIAL_SIGNATURE_INPUT}",
            "Signature": f"sig=:{base64.b64encode(signature).decode()}:",
        }


def p256_did_key(key: ec.EllipticCurvePrivateKey) -> str:
    public = key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.CompressedPoint
    )
    return format_did_key(P256_JWT_ALG, public)


async def authorize_space(
    client: AsyncClient, pds_url: str, *, space: str, timeout: float = 10.0
) -> SpaceCredential:
    """get a credential to read every repo in a space, as the signed-in account.

    the account's PDS mints the delegation token only if its session may read
    the space; the space host then checks the account against the policy.
    """
    delegation = await space_query(
        client, GET_DELEGATION_TOKEN, pds_url, {"space": space}
    )
    host = await discover_pds(space_authority(space))
    require_origin(host)
    reject_private_host(host)
    key = ec.generate_private_key(ec.SECP256R1())
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as http:
        response = await http.post(
            f"{host.rstrip('/')}/xrpc/{AUTHORIZE_SPACE_SYNC}",
            json={
                "space": space,
                "credentialKey": p256_did_key(key),
                "delegationToken": delegation["token"],
            },
        )
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise SpaceQueryError(f"space host refused: {_describe_error(exc)}") from exc
    body = response.json()
    return SpaceCredential(body["credential"], key, body.get("spaceRev"))


async def read_space_repo(
    credential: SpaceCredential,
    *,
    space: str,
    repo: str,
    collection: str | None = None,
    rkey: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """list records (or get one, with rkey) from `repo`'s repo in a space, on that repo's own PDS."""
    host = await discover_pds(repo)
    require_origin(host)
    reject_private_host(host)
    params: dict[str, Any] = {"space": space, "repo": repo}
    if rkey:
        if not collection:
            raise ValueError("getting one space record needs its collection and rkey")
        nsid = GET_RECORD
        params.update(collection=collection, rkey=rkey)
    else:
        nsid = LIST_RECORDS
        params["limit"] = limit
        if collection:
            params["collection"] = collection
        if cursor:
            params["cursor"] = cursor
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as http:
        response = await http.get(
            f"{host.rstrip('/')}/xrpc/{nsid}",
            params=params,
            headers=credential.headers(repo),
        )
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise SpaceQueryError(_describe_error(exc)) from exc
    return response.json()
