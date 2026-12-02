"""space tools: make, write, share and read atproto spaces as the signed-in account.

a space belongs to its authority (the account that made it) and lives on the
authority's PDS, the space host. every account writes into a space through its
own repo on its own PDS. reading your own repo in a space takes your session;
reading anyone else's takes a space credential, which these tools get for you.
"""

from typing import Any, Literal

from atproto import AsyncClient
from fastmcp import FastMCP

from pdsx._internal import permissioned
from pdsx.mcp.client import get_atproto_client


def _pds(client: AsyncClient) -> str:
    """the signed-in account's own PDS (the client is re-pointed there at login)."""
    return client._base_url.removesuffix("/xrpc")


def _me(client: AsyncClient) -> str:
    if not client.me:
        raise ValueError("authenticated but no user info available")
    return client.me.did


async def list_spaces(
    space_type: str | None = None,
    authority: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    """list the spaces you are the authority of or have written to. requires authentication.

    a space you were only added to as a member is not listed until you write in it.
    spaceRev appears only on spaces you are the authority of.

    args:
        space_type: only spaces of this type (an NSID)
        authority: only spaces whose authority is this DID
    """
    async with get_atproto_client(
        require_auth=True, operation="listing spaces"
    ) as client:
        return await permissioned.list_spaces(
            client,
            _pds(client),
            space_did=authority,
            space_type=space_type,
            limit=limit,
            cursor=cursor,
        )


async def create_space(
    space_type: str,
    policy: Literal["personalspace", "memberspace", "managedspace"],
    skey: str | None = None,
    public_read: bool = False,
    public_write: bool = False,
    publish_policy: bool = False,
    publish_members: bool = False,
    allowed_apps: list[str] | None = None,
    managing_app: str | None = None,
) -> dict[str, Any]:
    """create a space with you as its authority. requires authentication.

    policies:
    - personalspace: only you (and apps you authorize) can read it.
    - memberspace: you keep a member list with separate read and write access
      (see put_space_members). public_read lets anyone read; public_write tracks
      any account's writes. publish_policy / publish_members copy the policy or
      member list into the space as records.
    - managedspace: managing_app (a `did#serviceId`) decides each request.

    args:
        space_type: NSID of the space type, e.g. 'com.example.forum'
        policy: which baseline policy governs access
        skey: the space key; a TID is generated when omitted

    returns:
        the new space's ref, `at:space/<your did>/<space_type>/<skey>`
    """
    built = permissioned.build_policy(
        policy,
        public_read=public_read,
        public_write=public_write,
        publish_policy=publish_policy,
        publish_members=publish_members,
        allowed_apps=allowed_apps,
        managing_app=managing_app,
    )
    async with get_atproto_client(
        require_auth=True, operation="creating a space"
    ) as client:
        return await permissioned.create_space(
            client, _pds(client), space_type=space_type, policy=built, skey=skey
        )


async def get_space(space: str) -> dict[str, Any]:
    """get a space you are the authority of, with its policy. requires authentication.

    args:
        space: the space ref, `at:space/<authority>/<type>/<skey>`
    """
    async with get_atproto_client(
        require_auth=True, operation="reading a space"
    ) as client:
        return await permissioned.get_space(client, _pds(client), space=space)


async def delete_space(space: str) -> dict[str, Any]:
    """delete a space you are the authority of. requires authentication."""
    async with get_atproto_client(
        require_auth=True, operation="deleting a space"
    ) as client:
        await permissioned.delete_space(client, _pds(client), space=space)
        return {"deleted": space}


async def put_space_record(
    space: str,
    collection: str,
    record: dict[str, Any],
    rkey: str | None = None,
    validate: bool | None = None,
) -> dict[str, Any]:
    """write a record into your own repo in a space (anyone's space). requires authentication.

    without rkey this creates a record with a generated key; with rkey it creates or
    replaces the record at that key. whether the authority tracks and forwards your
    writes depends on the space's policy (write access in a memberspace).

    args:
        space: the space ref, `at:space/<authority>/<type>/<skey>`
        collection: the record's NSID; $type is set from it
        record: the record's fields
        validate: false skips Lexicon validation for record types the host doesn't know

    returns:
        the record's `at:space/...` uri and cid
    """
    async with get_atproto_client(
        require_auth=True, operation="writing to a space"
    ) as client:
        return await permissioned.write_space_record(
            client,
            _pds(client),
            space=space,
            repo=_me(client),
            collection=collection,
            record=record,
            rkey=rkey,
            validate=validate,
        )


async def delete_space_record(space: str, collection: str, rkey: str) -> dict[str, Any]:
    """delete a record from your own repo in a space. requires authentication."""
    async with get_atproto_client(
        require_auth=True, operation="deleting from a space"
    ) as client:
        await permissioned.write_space_record(
            client,
            _pds(client),
            space=space,
            repo=_me(client),
            collection=collection,
            rkey=rkey,
            delete=True,
        )
        return {"deleted": f"{space}/{_me(client)}/{collection}/{rkey}"}


async def list_space_records(
    space: str,
    repo: str | None = None,
    collection: str | None = None,
    rkey: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    """read records from one account's repo in a space. requires authentication.

    with no repo (or your own DID) this reads your repo with your session. for any
    other repo it gets a space credential (a delegation token from your PDS,
    exchanged at the space host) and reads that account's repo on its own PDS. the
    space host refuses if the policy doesn't let you read.

    args:
        space: the space ref, `at:space/<authority>/<type>/<skey>`
        repo: DID of the account whose records to read; defaults to you
        collection: only this collection (required with rkey)
        rkey: get just this record
    """
    async with get_atproto_client(
        require_auth=True, operation="reading a space"
    ) as client:
        me, pds = _me(client), _pds(client)
        if repo in (None, me):
            if rkey:
                if not collection:
                    raise ValueError(
                        "getting one space record needs its collection and rkey"
                    )
                return await permissioned.get_space_record(
                    client, pds, space=space, repo=me, collection=collection, rkey=rkey
                )
            return await permissioned.list_space_records(
                client,
                pds,
                space=space,
                repo=me,
                collection=collection,
                limit=limit,
                cursor=cursor,
            )
        assert repo is not None
        credential = await permissioned.authorize_space(client, pds, space=space)
        return await permissioned.read_space_repo(
            credential,
            space=space,
            repo=repo,
            collection=collection,
            rkey=rkey,
            limit=limit,
            cursor=cursor,
        )


async def put_space_members(
    space: str, members: list[dict[str, Any]]
) -> dict[str, Any]:
    """add members to a memberspace you are the authority of, or change their access.

    requires authentication. nobody is notified: share the space ref yourself.

    args:
        space: the space ref
        members: [{"did": "did:...", "read": true, "write": true}, ...]
    """
    async with get_atproto_client(
        require_auth=True, operation="adding space members"
    ) as client:
        await permissioned.put_members(
            client, _pds(client), space=space, members=members
        )
        return {"space": space, "put": members}


async def remove_space_members(space: str, dids: list[str]) -> dict[str, Any]:
    """remove members from a memberspace you are the authority of. requires authentication."""
    async with get_atproto_client(
        require_auth=True, operation="removing space members"
    ) as client:
        await permissioned.remove_members(client, _pds(client), space=space, dids=dids)
        return {"space": space, "removed": dids}


async def list_space_members(
    space: str, limit: int = 100, cursor: str | None = None
) -> dict[str, Any]:
    """list a memberspace's members. only its authority may ask; it is not on its own list."""
    async with get_atproto_client(
        require_auth=True, operation="listing space members"
    ) as client:
        return await permissioned.list_members(
            client, _pds(client), space=space, limit=limit, cursor=cursor
        )


TOOLS = (
    list_spaces,
    create_space,
    get_space,
    delete_space,
    put_space_record,
    delete_space_record,
    list_space_records,
    put_space_members,
    remove_space_members,
    list_space_members,
)


def register_space_tools(mcp: FastMCP) -> None:
    for tool in TOOLS:
        mcp.tool(tool)
