"""tests for the MCP space tools' routing: your own repo by session, anyone else's by credential."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from pdsx.mcp import spaces

SPACE = "at:space/did:plc:authority/com.example.forum/general"


@pytest.fixture
def signed_in(mocker):
    client = MagicMock()
    client._base_url = "https://my.pds.example/xrpc"
    client.me = SimpleNamespace(did="did:plc:me")

    @asynccontextmanager
    async def fake(**_):
        yield client

    mocker.patch.object(spaces, "get_atproto_client", fake)
    return client


async def test_own_repo_reads_with_the_session(signed_in, mocker):
    listed = mocker.patch.object(
        spaces.permissioned,
        "list_space_records",
        AsyncMock(return_value={"records": []}),
    )
    authorize = mocker.patch.object(spaces.permissioned, "authorize_space", AsyncMock())
    await spaces.list_space_records(SPACE, repo="did:plc:me")
    await spaces.list_space_records(SPACE)
    assert listed.await_count == 2
    assert listed.await_args.args[1] == "https://my.pds.example"
    assert listed.await_args.kwargs["repo"] == "did:plc:me"
    authorize.assert_not_awaited()


async def test_other_repo_reads_with_a_credential(signed_in, mocker):
    credential = object()
    authorize = mocker.patch.object(
        spaces.permissioned, "authorize_space", AsyncMock(return_value=credential)
    )
    read = mocker.patch.object(
        spaces.permissioned, "read_space_repo", AsyncMock(return_value={"records": []})
    )
    await spaces.list_space_records(
        SPACE, repo="did:plc:writer", collection="com.example.forum.post"
    )
    authorize.assert_awaited_once_with(signed_in, "https://my.pds.example", space=SPACE)
    assert read.await_args.args == (credential,)
    assert read.await_args.kwargs["repo"] == "did:plc:writer"


async def test_writes_go_to_your_own_repo(signed_in, mocker):
    write = mocker.patch.object(
        spaces.permissioned,
        "write_space_record",
        AsyncMock(return_value={"uri": "u", "cid": "c"}),
    )
    await spaces.put_space_record(SPACE, "com.example.forum.post", {"text": "hi"})
    assert write.await_args.kwargs["repo"] == "did:plc:me"
    assert write.await_args.kwargs["space"] == SPACE
