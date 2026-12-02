"""PDS and URI resolution utilities."""

from __future__ import annotations

import ipaddress
import os
import socket
from dataclasses import dataclass
from urllib.parse import urlparse

from atproto_identity.resolver import AsyncIdResolver

PLC_DIRECTORY = "https://plc.directory"


def plc_directory() -> str:
    """the PLC directory DIDs resolve through. a sandbox with its own PLC sets PDSX_PLC_DIRECTORY."""
    return (os.environ.get("PDSX_PLC_DIRECTORY") or PLC_DIRECTORY).rstrip("/")


def id_resolver() -> AsyncIdResolver:
    """an identity resolver that reads DID documents from plc_directory()."""
    return AsyncIdResolver(plc_url=plc_directory())


# handles this process created itself (pdsx.mcp.accounts). a sandbox PDS's
# handles usually don't resolve through public DNS, but the PDS told us the DID.
_pinned_handles: dict[str, str] = {}


def pin_handle(handle: str, did: str) -> None:
    _pinned_handles[handle.lower()] = did


def unpin_handle(handle: str) -> None:
    _pinned_handles.pop(handle.lower(), None)


def normalize_service_url(host: str) -> str:
    """coerce a bare host into an https base URL.

    'pds.zat.dev' -> 'https://pds.zat.dev'; an explicit scheme is left as-is.
    """
    if host.startswith(("http://", "https://")):
        return host
    return f"https://{host}"


def require_origin(base_url: str) -> None:
    """raise ValueError unless base_url is a bare scheme://host[:port].

    XRPC is always served at /xrpc/<nsid> on a service origin, and atproto
    service endpoints carry no path. Anything after the authority (a path, a
    query, or a '#' that swallows the /xrpc suffix) would turn a query into a
    fetch of an arbitrary URL.
    """
    parts = urlparse(base_url)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.path not in ("", "/")
        or any(c in base_url for c in "?#;")
    ):
        raise ValueError(
            f"not a service origin: {base_url!r} (expected e.g. 'https://pds.zat.dev')"
        )


def reject_private_host(base_url: str) -> None:
    """raise ValueError if base_url targets a non-public address.

    Best-effort SSRF guard for read queries against arbitrary hosts: resolves
    the host and refuses loopback, private, link-local, or otherwise non-global
    addresses (e.g. cloud metadata at 169.254.169.254). This does not defend
    against DNS rebinding, so callers must not follow redirects.
    """
    host = urlparse(base_url).hostname
    if not host:
        raise ValueError(f"could not parse host from url: {base_url!r}")
    if os.environ.get("PDSX_ALLOW_PRIVATE_HOSTS") == "1":
        # a local sandbox network (its PDS and PLC live on private addresses)
        return

    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise ValueError(f"could not resolve host {host!r}: {e}") from e

    for *_, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0])
        if not ip.is_global:
            raise ValueError(
                f"refusing to query non-public host {host!r} (resolves to {ip})"
            )


@dataclass
class URIParts:
    """parsed components of an AT-URI."""

    repo: str
    collection: str
    rkey: str

    @classmethod
    def from_uri(cls, uri: str, client_did: str | None = None) -> URIParts:
        """parse an AT-URI into its components.

        Args:
            uri: either full AT-URI (at://did/collection/rkey) or shorthand (collection/rkey)
            client_did: authenticated user's DID (required for shorthand format)

        Returns:
            URIParts with repo, collection, and rkey

        Raises:
            ValueError: if URI format is invalid or shorthand used without authentication
        """
        # strip at:// prefix if present
        uri_without_prefix = uri.replace("at://", "")
        parts = uri_without_prefix.split("/")

        # shorthand format: collection/rkey
        if len(parts) == 2:
            if not client_did:
                raise ValueError("shorthand URI requires authentication")
            return cls(repo=client_did, collection=parts[0], rkey=parts[1])

        # full format: did/collection/rkey
        if len(parts) == 3:
            return cls(repo=parts[0], collection=parts[1], rkey=parts[2])

        raise ValueError(f"invalid URI format: {uri}")


async def resolve_repo_did(repo: str) -> str:
    if repo.startswith("did:"):
        return repo
    if repo.lower() in _pinned_handles:
        return _pinned_handles[repo.lower()]
    did = await id_resolver().handle.resolve(repo)
    if not did:
        raise ValueError(f"could not resolve handle: {repo}")
    return did


async def discover_pds(repo: str) -> str:
    """discover PDS URL from handle or DID.

    Args:
        repo: handle (e.g., 'zzstoatzz.io') or DID (e.g., 'did:plc:...')

    Returns:
        PDS URL (e.g., 'https://pds.example.com')

    Raises:
        ValueError: if handle cannot be resolved or PDS not found
    """
    resolver = id_resolver()

    did = await resolve_repo_did(repo)

    # resolve DID to atproto data which includes PDS URL
    atproto_data = await resolver.did.resolve_atproto_data(did)
    if not atproto_data or not atproto_data.pds:
        raise ValueError(f"could not find PDS for: {repo}")

    return atproto_data.pds
