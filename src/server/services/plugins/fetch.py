"""Remote plugin sources: forge-URL normalization + pinned archive download.

``git`` is not in the backend image, and a subprocess clone would re-resolve
DNS past any pre-connect check — so git sources are fetched as HTTPS archive
snapshots from the forge's archive endpoint instead. Every hop (initial and
each of at most 3 redirects) is re-pinned through ``pin_public_url`` and
byte-bounded by the pinned stream client; all four supported forges accept
``HEAD`` as the ref, so a bare repo URL means "default branch".

The one credential this module ever sends is the marketplace token, and only
to GitHub's API for the marketplace's own repository at its configured ref,
for a source the catalog lists (see ``_first_hop``).
"""

import asyncio
import logging  # DALTON-HOOK(deployment-credentials): safe hostname/type/status logging on fetch boundary
import re
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import parse_qsl, quote, unquote, urljoin, urlsplit, urlunsplit  # DALTON-HOOK(deployment-credentials): compare non-signature query params for signed catalog archive matching

# The pinned stream client below is an httpx2 client, and httpx2's exception
# tree is unrelated to httpx's — catching the wrong one lets every connect
# failure and read timeout escape as a 500 instead of a PluginFatal.
import httpx2

from src.config.env import PLUGIN_MARKETPLACE_TOKEN, PLUGIN_MARKETPLACE_URL
from src.dalton.deployment_credentials.http_log_filter import install_http_log_sanitizers  # DALTON-HOOK(deployment-credentials): strip query/fragment from httpx2/httpcore2 logs at fetch boundary
from src.server.services.mcp_oauth.http import (
    OAuthHopBlocked,
    pinned_stream_client,
)
from src.server.services.plugins.errors import PluginFatal
from src.server.services.plugins.paths import split_member
from src.server.utils.egress_guard import EgressBlockedError, pin_public_url

logger = logging.getLogger(__name__)  # DALTON-HOOK(deployment-credentials): safe fetch-boundary logger
install_http_log_sanitizers()  # DALTON-HOOK(deployment-credentials): ensure HTTP client logs strip query/fragment even before configure_logging()

# Wire cap on a plugin package (upload and remote fetch alike); the archive
# layer separately caps the uncompressed tree. Sized for marketplace repos,
# not just single plugins — openai/plugins alone tars to ~21 MiB.
MAX_PACKAGE_BYTES = 64 * 1024 * 1024
FETCH_DEADLINE_SECONDS = 30.0
_MAX_REDIRECTS = 3

# What a direct download ends in, as opposed to a repository page.
ARCHIVE_SUFFIXES = (".zip", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz", ".tar")

_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _repo_parts(path: str) -> list[str]:
    return [s for s in path.split("/") if s]


def _after_marker(
    segments: list[str], marker: tuple[str, ...]
) -> tuple[str | None, str | None]:
    """(ref, subpath) following a marker subsequence (e.g. ('tree',)).

    A forge "tree" URL addresses a directory: everything past the ref is the
    path inside the repo — a deep link straight to one plugin of a
    marketplace repo.
    """
    for i in range(len(segments) - len(marker)):
        if tuple(segments[i:i + len(marker)]) == marker:
            rest = segments[i + len(marker):]
            if not rest:
                return None, None
            return rest[0], "/".join(rest[1:]) or None
    return None, None


def _check_subdir(subdir: str | None) -> str | None:
    if subdir is None:
        return None
    segments = split_member(subdir)
    if not segments:
        raise ValueError(f"invalid plugin subdirectory {subdir!r}")
    return "/".join(segments)


def _fragment_subdir(fragment: str) -> str | None:
    """``#subdir=<path>`` — the deep-link form that works on every source
    shape, including direct archive URLs; compose_subdir_url emits it."""
    if fragment.startswith("subdir="):
        return unquote(fragment[len("subdir="):]) or None
    return None


def _ref(ref: str | None) -> str:
    return quote(ref or "HEAD", safe="")


@dataclass(frozen=True)
class _Forge:
    """How one forge spells a repository's tree and its archive."""

    # The path segments between the project and the ref of a tree URL.
    marker: tuple[str, ...]
    archive: Callable[[str, str | None], str]
    # GitLab nests groups, so its project runs up to the '/-/' marker rather
    # than being owner/repo.
    nested: bool = False


def _gitlab_archive(project: str, ref: str | None) -> str:
    base = (
        "https://gitlab.com/api/v4/projects/"
        f"{quote(project, safe='')}/repository/archive.tar.gz"
    )
    return f"{base}?sha={quote(ref, safe='')}" if ref else base


_FORGES = {
    "github.com": _Forge(
        ("tree",),
        lambda project, ref: (
            f"https://codeload.github.com/{project}/tar.gz/{_ref(ref)}"
        ),
    ),
    "gitlab.com": _Forge(("-", "tree"), _gitlab_archive, nested=True),
    "codeberg.org": _Forge(
        ("src", "branch"),
        lambda project, ref: (
            f"https://codeberg.org/{project}/archive/{_ref(ref)}.tar.gz"
        ),
    ),
    "bitbucket.org": _Forge(
        ("src",),
        lambda project, ref: (
            f"https://bitbucket.org/{project}/get/{_ref(ref)}.tar.gz"
        ),
    ),
}


@dataclass(frozen=True)
class ForgeRef:
    """A repository on a supported forge, and the tree a URL points into."""

    host: str
    project: tuple[str, ...]
    ref: str | None
    # Unchecked. A ``#subdir=`` fragment wins over the path form: it is the
    # chooser's pick, a path from the repository root, written onto whatever
    # folder the pasted link named.
    subdir: str | None
    # The URL names the repository and nothing past it.
    bare: bool

    @property
    def repository(self) -> str:
        return f"https://{self.host}/{'/'.join(self.project)}"

    @property
    def name(self) -> str:
        return self.project[-1]

    def archive_url(self) -> str:
        return _FORGES[self.host].archive("/".join(self.project), self.ref)

    def tree_url(self, path: str | None, ref: str) -> str:
        marker = "/".join(_FORGES[self.host].marker)
        tail = f"/{path}" if path else ""
        return f"{self.repository}/{marker}/{ref}{tail}"


@dataclass(frozen=True)
class ArchiveRef:
    """A direct https download of an archive file."""

    url: str  # without its fragment
    # What the download is called: the file without its suffix, or the
    # project when a forge serves it.
    name: str | None
    subdir: str | None  # from a ``#subdir=`` fragment; unchecked


def _project(forge: _Forge, segments: list[str]) -> tuple[str, ...] | None:
    if forge.nested:
        raw = segments[: segments.index("-")] if "-" in segments else segments
    else:
        raw = segments[:2]
    project = tuple(s.removesuffix(".git") for s in raw)
    if len(project) < 2 or not all(_SEGMENT_RE.match(s) for s in project):
        return None
    return project


def parse_forge_url(url: str) -> ForgeRef | ArchiveRef | None:
    """What an https source URL addresses, or None for anything unsupported.

    The one reading of a source URL: the archive to download, the repository
    and ref a marketplace composes its entries onto, and the name a package
    that does not name itself is given all come from here.
    """
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme != "https":
        return None
    host = (parts.hostname or "").lower()
    forge = _FORGES.get(host)
    segments = _repo_parts(parts.path)
    project = _project(forge, segments) if forge else None
    fragment_sub = _fragment_subdir(parts.fragment)
    if parts.path.lower().endswith(ARCHIVE_SUFFIXES):
        stem = segments[-1] if segments else ""
        for suffix in ARCHIVE_SUFFIXES:
            if stem.lower().endswith(suffix):
                stem = stem[: -len(suffix)]
                break
        return ArchiveRef(
            url=urlunsplit(parts._replace(fragment="")),
            name=project[-1] if project else stem or None,
            subdir=fragment_sub,
        )
    if forge is None or project is None:
        return None
    rest = segments[len(project):]
    ref, subdir = _after_marker(rest, forge.marker)
    return ForgeRef(
        host=host,
        project=project,
        ref=ref,
        subdir=fragment_sub or subdir,
        bare=not rest,
    )


def compose_tree_url(
    url: str, path: str | None = None, ref: str | None = None
) -> str | None:
    """A forge "tree" URL addressing (repo, ref, subdirectory).

    The source form a marketplace's external plugin entries resolve to —
    normalize_forge_url parses it straight back. ``url`` names a repository
    and nothing past it. Returns None when the host isn't a supported forge
    or a part fails validation; the caller skips the entry rather than
    failing anything.
    """
    repo = parse_forge_url(url)
    if not isinstance(repo, ForgeRef) or not repo.bare:
        return None
    if path is not None:
        checked = split_member(path)
        if not checked:
            return None
        path = "/".join(checked)
    ref = ref or "HEAD"
    if not _SEGMENT_RE.match(ref):
        return None
    return repo.tree_url(path, ref)


def compose_subdir_url(url: str, subdir: str) -> str:
    """The source_ref for a picker install: the pasted URL, deep-linked.

    Update re-fetches this and lands on the same plugin without asking
    again.
    """
    subdir = _check_subdir(subdir)
    parts = urlsplit(url.strip())
    return urlunsplit(parts._replace(fragment=f"subdir={quote(subdir)}"))


def normalize_forge_url(url: str) -> tuple[str, str | None]:
    """Turn a repo/homepage URL into (archive URL, subdirectory or None).

    Supported: github.com, gitlab.com (nested groups included), codeberg.org,
    bitbucket.org, and any https URL already pointing at an archive file.
    The subdirectory comes from a forge "tree"-style path or a ``#subdir=``
    fragment (the fragment wins). Raises ValueError for anything else — unknown
    hosts are refused rather than fetched blind.
    """
    if urlsplit(url.strip()).scheme != "https":
        raise ValueError("plugin source must be an https URL")
    source = parse_forge_url(url)
    if isinstance(source, ArchiveRef):
        return source.url, _check_subdir(source.subdir)
    if isinstance(source, ForgeRef):
        return source.archive_url(), _check_subdir(source.subdir)
    raise ValueError(
        "unsupported plugin source; use a github.com / gitlab.com / "
        "codeberg.org / bitbucket.org repository URL or a direct https "
        "archive URL"
    )


@dataclass(frozen=True)
class PackageSite:
    """Where a source URL's package lives, apart from the revision it names.

    Two URLs at one ``place`` are one package, whatever commit each pins and
    however each spells its folder: a catalog that re-pins an entry moves the
    version, not the package, and an install from the chooser's ``#subdir=``
    is the same package as one from the tree path.
    """

    place: tuple[str, str | None]  # repository or archive URL, and folder
    ref: str | None  # None for the default branch and for a direct archive


def package_site(url: object) -> PackageSite | None:
    """The site a source URL fetches from, or None for one install refuses."""
    if not isinstance(url, str):
        return None
    source = parse_forge_url(url)
    try:
        if isinstance(source, ForgeRef):
            # The supported forges resolve owner and project case-blind.
            return PackageSite(
                (source.repository.lower(), _check_subdir(source.subdir)),
                None if source.ref in (None, "HEAD") else source.ref,
            )
        if isinstance(source, ArchiveRef):
            return PackageSite((source.url, _check_subdir(source.subdir)), None)
    except ValueError:
        pass
    return None


def forge_repository(url: str) -> tuple[str, str | None] | None:
    """(repository URL, ref or None) for a forge URL, or None.

    The inputs compose_tree_url takes, read back off any URL
    normalize_forge_url accepts: a marketplace that pins a branch has its
    in-repo entries composed onto that same repository and branch. None for a
    direct archive URL (there is no repository to name) and for anything
    normalize_forge_url refuses.
    """
    source = parse_forge_url(url)
    if not isinstance(source, ForgeRef):
        return None
    return source.repository, source.ref


def _active_marketplace_snapshot(
    marketplace: object | None = None,
):
    # DALTON-HOOK(deployment-credentials): resolve single-revision MarketplaceCredentialSnapshot
    from src.dalton.deployment_credentials.snapshot import (
        MarketplaceCredentialSnapshot,
        get_marketplace_credentials,
    )

    if isinstance(marketplace, MarketplaceCredentialSnapshot):
        return marketplace
    snap = get_marketplace_credentials()
    if snap.url or snap.token or snap.revision > 0:
        return snap
    return MarketplaceCredentialSnapshot(
        revision=snap.revision,
        url=PLUGIN_MARKETPLACE_URL.strip(),
        token=PLUGIN_MARKETPLACE_TOKEN.strip(),
    )


def _catalog_tree(
    url: str,
    *,
    marketplace: object | None = None,
) -> tuple[str, str | None] | None:
    """(repository, ref) when ``url`` is in the marketplace's own github.com
    repository at the ref the catalog is read from, with a token to read it.

    The one tree the token is for: its in-repo entries are composed onto that
    ref. Any signed-in user can name a source URL, so matching the repository
    alone would read every other branch and commit of a private catalog on
    the deployment's token.
    """
    # DALTON-HOOK(deployment-credentials): read marketplace URL and token from the same revision snapshot
    mp_cfg = _active_marketplace_snapshot(marketplace)
    if not mp_cfg.token:
        return None
    home = forge_repository(mp_cfg.url)
    source = forge_repository(url)
    if home is None or source is None:
        return None
    repo, ref = source
    if not repo.lower().startswith("https://github.com/"):
        return None
    if repo.lower() != home[0].lower() or (ref or "HEAD") != (home[1] or "HEAD"):
        return None
    return source


def strip_url_query_and_fragment(url: str) -> str:
    """Return ``url`` with userinfo, query string, and fragment stripped."""
    # DALTON-HOOK(deployment-credentials): strip query, fragment, and userinfo from public source URLs
    parts = urlsplit(url.strip())
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _signed_catalog_archive_url(
    url: str,
    *,
    marketplace: object | None = None,
) -> str | None:
    """Return the server-held signed archive URL when ``url`` is its sanitized form."""
    # DALTON-HOOK(deployment-credentials): keep legacy signed archive URL server-side for listed installs
    mp_cfg = _active_marketplace_snapshot(marketplace)
    mp_raw = mp_cfg.url.strip()
    if not mp_raw:
        return None
    mp_source = parse_forge_url(mp_raw)
    if not isinstance(mp_source, ArchiveRef):
        return None
    mp_parts = urlsplit(mp_raw)
    if not (mp_parts.query or mp_parts.username is not None or mp_parts.password is not None):
        return None
    req_source = parse_forge_url(url)
    if not isinstance(req_source, ArchiveRef):
        return None
    if urlsplit(url.strip()).query:
        return None
    if strip_url_query_and_fragment(url).lower() != strip_url_query_and_fragment(mp_raw).lower():
        return None
    return mp_source.url


def in_signed_catalog_archive(url: str, *, marketplace: object | None = None) -> bool:
    # DALTON-HOOK(deployment-credentials): check whether url addresses the configured legacy signed archive
    return _signed_catalog_archive_url(url, marketplace=marketplace) is not None


# DALTON-HOOK(deployment-credentials): query parameter prefixes/names used by presigned archive URLs
_SIGNATURE_QUERY_PARAM_PREFIXES = (
    "x-amz-",
    "x-goog-",
    "x-oss-",
    "x-cos-",
    "q-",
)
_SIGNATURE_QUERY_PARAM_NAMES = frozenset(
    {
        "signature",
        "sig",
        "expires",
        "expiry",
        "exp",
        "token",
        "access_token",
        "auth",
        "key",
        "key-pair-id",
        "policy",
        "awsaccesskeyid",
        "googleaccessid",
        "ossaccesskeyid",
        "sv",
        "ss",
        "srt",
        "sp",
        "se",
        "st",
        "spr",
        "sr",
        "rsct",
        "rscd",
        "response-content-disposition",
        "response-content-type",
    }
)


def _is_signature_query_param(name: str) -> bool:
    low = name.lower()
    return low in _SIGNATURE_QUERY_PARAM_NAMES or low.startswith(
        _SIGNATURE_QUERY_PARAM_PREFIXES
    )


def _non_signature_query_items(query: str) -> list[tuple[str, str]]:
    return sorted(
        (k, v)
        for k, v in parse_qsl(query, keep_blank_values=True)
        if not _is_signature_query_param(k)
    )


def canonical_catalog_archive_ref(
    url: str, *, marketplace: object | None = None
) -> str | None:
    """Return the query-free archive ref (preserving ``#subdir=``) when ``url``
    points to the configured legacy signed catalog archive."""
    # DALTON-HOOK(deployment-credentials): canonicalize legacy signed catalog archive refs for updates without conflating non-signature query selectors
    mp_cfg = _active_marketplace_snapshot(marketplace)
    mp_raw = mp_cfg.url.strip()
    if not mp_raw:
        return None
    mp_source = parse_forge_url(mp_raw)
    if not isinstance(mp_source, ArchiveRef):
        return None
    mp_parts = urlsplit(mp_raw)
    if not (mp_parts.query or mp_parts.username is not None or mp_parts.password is not None):
        return None
    req_source = parse_forge_url(url)
    if not isinstance(req_source, ArchiveRef):
        return None
    clean_base = strip_url_query_and_fragment(url)
    if clean_base.lower() != strip_url_query_and_fragment(mp_raw).lower():
        return None
    req_parts = urlsplit(url.strip())
    if req_parts.query and (
        _non_signature_query_items(req_parts.query)
        != _non_signature_query_items(mp_parts.query)
    ):
        return None
    try:
        subdir = _check_subdir(req_source.subdir)
    except ValueError:
        return None
    return compose_subdir_url(clean_base, subdir) if subdir else clean_base


def in_catalog_tree(url: str, *, marketplace: object | None = None) -> bool:
    return _catalog_tree(url, marketplace=marketplace) is not None


def _first_hop(
    url: str,
    archive: str,
    listed: bool,
    *,
    marketplace: object | None = None,
) -> tuple[str, dict[str, str] | None]:
    """Where the first request goes, and the headers only it may carry.

    A team can point Discover at its own private catalog, and codeload serves
    a private repository to nobody. A source the catalog lists (``listed``,
    the caller's to establish) in the catalog's own tree is fetched through
    the API's tarball endpoint instead, which answers with a redirect to a
    codeload URL carrying GitHub's own short-lived grant. The redirect loop
    follows that without the header, so the token reaches api.github.com
    once. The tarball is the whole repository, so a folder the catalog does
    not list (a draft, a package held back) is never fetched with it.
    """
    # DALTON-HOOK(deployment-credentials): bind first-hop token or legacy signed archive URL to the same MarketplaceCredentialSnapshot
    mp_cfg = _active_marketplace_snapshot(marketplace)
    tree = _catalog_tree(url, marketplace=mp_cfg) if listed else None
    if tree is None:
        if listed:
            signed_archive = _signed_catalog_archive_url(url, marketplace=mp_cfg)
            if signed_archive is not None:
                return signed_archive, None
        return archive, None
    repo, ref = tree
    return (
        f"https://api.github.com/repos{urlsplit(repo).path}/tarball/"
        f"{quote(ref or 'HEAD', safe='')}"
    ), {
        "Authorization": f"Bearer {mp_cfg.token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


async def fetch_plugin_source(
    url: str,
    *,
    listed: bool = False,
    marketplace: object | None = None,
) -> tuple[bytes, str | None]:
    """Download a plugin package from a normalized source URL.

    Returns (bytes, subdirectory the URL deep-links to, or None). ``listed``
    says the catalog itself, or one of its entries, is being fetched, which
    is what lets a private catalog's token go out (``_first_hop``). Raises
    PluginFatal with a user-facing message on every failure class — bad URL,
    SSRF refusal, redirect chain, oversize, timeout, HTTP error.
    """
    # DALTON-HOOK(deployment-credentials): map fetch exceptions to fixed safe error codes without raw exception text
    from src.dalton.deployment_credentials.snapshot import (
        marketplace_url_fingerprint,
        marketplace_url_host,
    )

    host_label = marketplace_url_host(url)
    url_fp = marketplace_url_fingerprint(url)
    try:
        normalized, subdir = normalize_forge_url(url)
    except ValueError as e:
        logger.warning(
            "[plugins.fetch] invalid source URL host=%s url_fp=%s exc_type=%s",
            host_label,
            url_fp,
            type(e).__name__,
        )
        raise PluginFatal(
            "invalid plugin source URL",
            code="invalid_source_url",
        ) from None

    # DALTON-HOOK(deployment-credentials): propagate same-revision marketplace snapshot into _first_hop
    current, hop_headers = _first_hop(url, normalized, listed, marketplace=marketplace)
    install_http_log_sanitizers()  # DALTON-HOOK(deployment-credentials): guard httpx2/httpcore2 logs for first hop and redirects
    try:
        async with asyncio.timeout(FETCH_DEADLINE_SECONDS):
            for _hop in range(_MAX_REDIRECTS + 1):
                target = await pin_public_url(current)
                async with pinned_stream_client(
                    target, max_bytes=MAX_PACKAGE_BYTES
                ) as client:
                    if hop_headers:
                        response = await client.get(current, headers=hop_headers)
                        # Hop 0 only: whatever the answer, no later request
                        # (a redirect included) carries the credential.
                        hop_headers = None
                    else:
                        response = await client.get(current)
                    if response.status_code in (301, 302, 303, 307, 308):
                        location = response.headers.get("location")
                        if not location:
                            logger.warning(
                                "[plugins.fetch] redirect missing location host=%s url_fp=%s status_code=%s",
                                host_label,
                                url_fp,
                                response.status_code,
                            )
                            raise PluginFatal(
                                "source answered a redirect without a location",
                                code="redirect_missing_location",
                                status_code=response.status_code,
                            )
                        try:
                            current = urljoin(current, location)
                        except ValueError as e:
                            # The upstream wrote this header, so it can be
                            # unparseable (``http://[bad`` raises here). A
                            # ValueError is not PluginFatal, and the endpoint's
                            # generic handler would answer 409, telling the user
                            # their package conflicts when the source is simply
                            # broken.
                            logger.warning(
                                "[plugins.fetch] invalid redirect location host=%s url_fp=%s exc_type=%s status_code=%s",
                                host_label,
                                url_fp,
                                type(e).__name__,
                                response.status_code,
                            )
                            raise PluginFatal(
                                "source returned an invalid redirect location",
                                code="invalid_redirect_location",
                                status_code=response.status_code,
                            ) from None
                        continue
                    if response.status_code != 200:
                        logger.warning(
                            "[plugins.fetch] upstream HTTP error host=%s url_fp=%s status_code=%s",
                            host_label,
                            url_fp,
                            response.status_code,
                        )
                        raise PluginFatal(
                            f"source answered HTTP {response.status_code}",
                            code="upstream_http_error",
                            status_code=response.status_code,
                        )
                    return response.content, subdir
            logger.warning("[plugins.fetch] too many redirects host=%s url_fp=%s", host_label, url_fp)
            raise PluginFatal(
                f"source redirected more than {_MAX_REDIRECTS} times",
                code="too_many_redirects",
            )
    except TimeoutError as e:
        logger.warning(
            "[plugins.fetch] fetch timeout host=%s url_fp=%s exc_type=%s",
            host_label,
            url_fp,
            type(e).__name__,
        )
        raise PluginFatal(
            f"fetching the plugin source took longer than "
            f"{int(FETCH_DEADLINE_SECONDS)}s",
            code="fetch_timeout",
        ) from None
    except (EgressBlockedError, OAuthHopBlocked) as e:
        logger.warning(
            "[plugins.fetch] egress blocked host=%s url_fp=%s exc_type=%s",
            host_label,
            url_fp,
            type(e).__name__,
        )
        raise PluginFatal(
            "plugin source refused",
            code="egress_blocked",
        ) from None
    except (httpx2.HTTPError, OSError) as e:
        resp = getattr(e, "response", None)
        status_code = getattr(resp, "status_code", None)
        if not isinstance(status_code, int):
            status_code = None
        logger.warning(
            "[plugins.fetch] transport error host=%s url_fp=%s exc_type=%s status_code=%s",
            host_label,
            url_fp,
            type(e).__name__,
            status_code,
        )
        raise PluginFatal(
            "could not reach the plugin source",
            code="network_error",
            status_code=status_code,
        ) from None
