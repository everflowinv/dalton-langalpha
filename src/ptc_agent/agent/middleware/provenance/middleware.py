"""Provenance middleware: emit a ``provenance`` stream event per data source.

Wraps every tool call (``awrap_tool_call``), runs the tool unchanged, then
dispatches on the tool name to a per-tool extractor that yields zero or more
:class:`ProvenanceSource` objects. Each source is emitted as a custom stream
event via ``get_stream_writer``, the same mechanism FileOperationMiddleware
uses, so records reach the turn's provenance without entering LLM context.

A background command reports back after its tool call has returned, so its
script's MCP sources come with its notice instead: the model call that first
reads the notice emits them from the trace stored on the command's row
(``awrap_model_call``, see ``command_trace``).

Extraction NEVER breaks a tool call: the whole extraction path is wrapped in
try/except and the original tool result is always returned. Agent attribution
is omitted on purpose — the streaming handler resolves ``main`` vs ``task:{id}``
from the LangGraph namespace.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import logging
import uuid
from collections.abc import Awaitable, Callable, Iterable, Iterator
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langgraph.config import get_stream_writer

from ptc_agent.agent.middleware._utils import configurable
from ptc_agent.agent.middleware.provenance.body_store import (
    drain_body_writes,
    schedule_body_write,
    store_bodies,
)
from ptc_agent.agent.middleware.provenance.command_trace import (
    CommandTraceReader,
    RelayReader,
    RelaySettleWait,
    await_relay_settled,
    collect_relayed,
    read_command_trace,
    reported_commands,
    shown_commands,
)
from ptc_agent.agent.middleware.direct_mcp import direct_tool_meta
from ptc_agent.agent.tools.computer_reach import ran_elsewhere
from ptc_agent.core.project_context import current_project
from ptc_agent.agent.provenance import (
    ProvenanceSource,
    build_provenance_event,
    fingerprint_result,
    fingerprint_result_with_body,
    hash_args,
    redact_args,
)
from ptc_agent.agent.provenance.trace import (
    RELAY_CALL_KEY,
    now_iso,
    sources_from_relay,
    sources_from_trace,
)
from src.dalton.provenance.declared_sources import expand_declared_sources  # DALTON-HOOK(provenance-declared)
from src.dalton.public_stdio_metrics import (  # DALTON-HOOK(public-stdio-metrics): record real dalton_sec/dalton_macro tool outcomes
    record_public_stdio_direct_call,
    record_public_stdio_trace_outcomes,
)
from ptc_agent.core.paths import (
    AGENT_HISTORY_DIRS,
    LEGACY_ROOT_TOOLS_DIR,
    MEMO_USER_DIR,
    MEMORY_USER_DIR,
    SANDBOX_ROOTS,
    SandboxLayout,
    WorkspaceLayout,
    computer_roots,
    strip_previous_dir_name,
)

logger = logging.getLogger(__name__)

# Filesystem path prefixes used to classify reads — the same constants the
# CompositeFilesystemBackend routes in agent.py are wired from.
_MEMO_PREFIX = f"{MEMO_USER_DIR}/"
_MEMORY_PREFIXES = (
    f"{MEMORY_USER_DIR}/",
    f"{WorkspaceLayout.MEMORY_DIR}/",
)

# Agent-infrastructure path roots whose reads are scaffolding the agent operates
# with — skill docs, generated tool/MCP wrapper modules, system trace files,
# spilled prior tool results — NOT external data its analysis is based on, so
# they emit no provenance. Roots mirror AGENT_SYSTEM_DIRS in paths.py; note
# .agents is split: the memo and memory subtrees named above stay tracked
# (memo_read / memory_read / file_read), only these infra subdirs are skipped.
# The wrappers are named three ways because a read can arrive from any of the
# three: the computer-tier directory, the per-workspace one the agent addresses
# relatively, and the root-level ``tools`` a sandbox built before the split
# still carries.
_INFRA_PREFIXES = (
    SandboxLayout.SYSTEM_DIR,
    SandboxLayout.TOOLS_DIR,
    WorkspaceLayout.TOOLS_DIR,
    LEGACY_ROOT_TOOLS_DIR,
    SandboxLayout.MCP_SERVERS_DIR,
    ".self-improve",
    SandboxLayout.SKILLS_DIR,
    *AGENT_HISTORY_DIRS,
)

# Agent-scaffolding FILES (not dirs) at the workspace root: injected context, not
# external data. agent.md is the per-workspace notebook auto-injected into every
# turn, so the agent reading it back is not a tracked data access.
_INFRA_FILES = ("agent.md",)

# Market tools whose identifier is a single symbol-bearing arg.
_MARKET_SYMBOL_ARGS = ("symbol", "underlying")

# Market tool -> data-kind slug. Set as ProvenanceSource.detail on symbol-bearing
# rows so the Sources panel can group by ticker yet still distinguish, in a
# hover, which data products that ticker was accessed through (a single AAPL row
# may cover both company_overview and daily_prices). The slug is i18n-mapped by
# the frontend; symbol-less tools (screen_stocks, get_market_movers) already
# surface their tool name as the identifier.
_MARKET_DATA_KINDS = {
    "get_company_overview": "company_overview",
    "get_daily_prices": "daily_prices",
    "get_options_chain": "options_chain",
    "get_quote": "quote",
    # Symbol-bearing only when the caller passes an explicit `indices` list;
    # the no-arg form stays keyed by tool name (detail guard below).
    "get_market_overview": "market_overview",
}

# Market-data tools that all share _extract_market_data. Superset of
# _MARKET_DATA_KINDS — also covers the symbol-less ones (screen/movers/overview).
_MARKET_DATA_TOOLS = (
    "get_daily_prices",
    "get_company_overview",
    "get_market_overview",
    "screen_stocks",
    "get_options_chain",
    "get_market_movers",
    "get_quote",
)

# A tool result whose content begins with one of these is treated as failed, so
# we don't record a "source accessed" for data the tool never actually returned.
# Each prefix is qualified (not a bare verb) so legit content isn't misread as an
# error: "exception:"/"exception " not "exception" ("Exceptional returns ..."),
# and "failed to " not "failed" ("Failed Q4 earnings beat ..."). The real string
# errors that reach here are web_fetch's "Failed to fetch/process ...".
_ERROR_CONTENT_PREFIXES = ("[error]", "error:", "failed to ", "exception:", "exception ")


def _new_id() -> str:
    return str(uuid.uuid4())


def _normalize_sandbox_path(path: str, root: str | None = None) -> str:
    """Fold a path to its workspace-relative form for the prefix checks.

    Strips the sandbox root, then the turn's own workspace folder: the agent's
    cwd is that folder, so a relative path it emits is already in this form and
    only an absolute one carries the folder. Without the second strip a doc
    read as ``/home/workspace/<ws>/.agents/tools/docs/...`` misses every infra
    prefix and is recorded as a data source. An absolute path under a folder
    the workspace was renamed out of names the same file, so it strips too.
    ``root`` is the computer's own, which need not be one of the stock roots.
    """
    raw = path or ""
    p = raw.lstrip("/").removeprefix("./")
    rooted = False
    # The root the agent's absolute paths start with (e.g.
    # /home/workspace/.agents/...) goes before the infra/memo/memory prefix
    # checks, which would otherwise miss every absolute path.
    for candidate in computer_roots(root):
        bare = candidate.strip("/")
        if candidate in SANDBOX_ROOTS:
            hit, rest = p.startswith(f"{bare}/"), p[len(bare) + 1:]
        else:
            # The computer's own root needs its leading slash: a one-segment
            # root (`/work`) must not swallow the relative `work/tools/x.py`.
            hit, rest = raw.startswith(f"/{bare}/"), raw[len(bare) + 2:]
        if hit:
            p = rest
            rooted = True
            break
    project = current_project()
    folder = (project.dir_name if project else None) or ""
    if folder and (p == folder or p.startswith(folder + "/")):
        p = p[len(folder) :].lstrip("/")
    elif rooted and project is not None:
        inside = strip_previous_dir_name(p, project.previous_dir_names)
        if inside is not None:
            p = inside
    return p


def _classify_file_source_type(path: str, root: str | None = None) -> str:
    """Map a read path to memo_read / memory_read / file_read by prefix."""
    normalized = _normalize_sandbox_path(path, root)
    if normalized.startswith(_MEMO_PREFIX):
        return "memo_read"
    if any(normalized.startswith(prefix) for prefix in _MEMORY_PREFIXES):
        return "memory_read"
    return "file_read"


def _is_agent_infra_path(path: str, root: str | None = None) -> bool:
    """True for agent scaffolding (skills/tools/mcp/system/notebook) — not data.

    Dir prefixes match at a path-segment boundary so ``tools/x`` and the bare dir
    ``tools`` hit but a sibling like ``tools_analysis/x`` does not; the
    ``_INFRA_FILES`` notebook files (e.g. agent.md) match exactly.
    """
    normalized = _normalize_sandbox_path(path, root).rstrip("/")
    if normalized in _INFRA_FILES:
        return True
    return any(
        normalized == prefix or normalized.startswith(prefix + "/")
        for prefix in _INFRA_PREFIXES
    )


# Tools whose artifact carries an in-sandbox ``mcp_trace``. Both run agent code
# in the sandbox: ExecuteCode directly, Bash when it runs a script importing the
# MCP wrappers. They share the trace extractor, the error-result exemption, and
# the mcp_trace strip. A command that outlives its call brings its trace with
# its notice (``awrap_model_call``).
_MCP_TRACE_TOOLS = ("ExecuteCode", "Bash")

# DALTON-HOOK(heavy-compute-isolation): the loop-time cost of extraction and
# emit-prep scales with the untrusted input's size — a fetched page runs to
# ~400K chars and an mcp_trace to 200 entries × 64 KiB bodies. Below this
# volume every operation is µs–ms C work (json/scans/sha); at or above it the
# batch moves to a thread so one huge result cannot add its parse to a stall.
# Everything is bounded (trace entry caps, 64 KiB body clamp), so a process is
# not warranted — only the hop off the loop.
_LARGE_RESULT_CHARS = 128_000


def _result_volume(result: Any) -> int:
    """Cheap upper-bound proxy of the bytes extraction will walk: the content
    string plus any mcp_trace bodies riding the artifact."""
    content = getattr(result, "content", result)
    total = len(content) if isinstance(content, str) else 0
    artifact = getattr(result, "artifact", None)
    if isinstance(artifact, dict):
        trace = artifact.get("mcp_trace")
        if isinstance(trace, list):
            for entry in trace[:200]:
                body = entry.get("result_body") if isinstance(entry, dict) else None
                if isinstance(body, str):
                    total += len(body)
    return total

# A ThreadStatus look that showed a command's end first drops its notice, so
# the look brings the command's sources (``shown_commands``).
_THREAD_STATUS = "ThreadStatus"


def _strip_mcp_trace(result: Any) -> None:
    """Drop the provenance-only mcp_trace key from an ExecuteCode/Bash artifact.

    Mutates the ToolMessage artifact in place so the raw in-sandbox trace never
    propagates outward onto tool_call_result or into the checkpoint.
    """
    artifact = getattr(result, "artifact", None)
    if isinstance(artifact, dict):
        artifact.pop("mcp_trace", None)
        artifact.pop(RELAY_CALL_KEY, None)


def _relay_call_id(result: Any) -> str | None:
    artifact = getattr(result, "artifact", None)
    call_id = artifact.get(RELAY_CALL_KEY) if isinstance(artifact, dict) else None
    return str(call_id) if call_id else None


def _is_error_result(result: Any) -> bool:
    """True when a tool call failed, so we don't attest a source it never returned.

    Host-side tools mostly catch errors and return an error payload with a
    success status (market tools return ``{"error": ...}``, web_fetch returns an
    ``[error] ...`` string), so inspect the content/artifact shape, not just
    ``ToolMessage.status``.
    """
    if getattr(result, "status", None) == "error":
        return True
    artifact = getattr(result, "artifact", None)
    if isinstance(artifact, dict) and artifact.get("error"):
        return True
    content = getattr(result, "content", result)
    if isinstance(content, str) and content.lstrip()[:32].lower().startswith(
        _ERROR_CONTENT_PREFIXES
    ):
        return True
    return False


def _main_thread_id() -> str | None:
    """The thread a main agent's call runs in; None for a subagent's."""
    from ptc_agent.agent.middleware.background_subagent.context import (
        current_background_agent_id,
    )

    if current_background_agent_id.get():
        return None
    thread_id = configurable().get("thread_id")
    return str(thread_id) if thread_id else None


class ProvenanceMiddleware(AgentMiddleware):
    """Emit a ``provenance`` event per external source read by a tool call.

    Shared-stack placement gives subagents coverage too. Extraction failures
    are swallowed; the tool result is always returned as-is.

    ``redactor`` (typically ``LeakDetectionMiddleware.redact``) scrubs known
    secret values from every snippet before it is emitted/persisted — provenance
    fingerprints the raw result/artifact, which the leak middleware's
    content-only scan never touches.

    ``sandbox_root`` is the computer's root, which the agent's absolute paths
    start with; without it only the stock roots are recognised.

    ``command_traces`` reads a background command's stored MCP trace; the
    default reads the command's ledger row. ``relay_sources`` takes the
    sources the egress relay held under a call id; the default takes
    ``user_id``'s, and none without one. ``relay_settled`` waits for a
    handed-off command's paid calls to settle before those are taken, which
    a code run's result has already done, once for all the commands a call
    reads; the default reads ``user_id``'s.
    """

    def __init__(
        self,
        redactor: Callable[[str | None], str | None] | None = None,
        sandbox_root: str | None = None,
        command_traces: CommandTraceReader | None = None,
        relay_sources: RelayReader | None = None,
        user_id: str | None = None,
        relay_settled: RelaySettleWait | None = None,
    ) -> None:
        super().__init__()
        self._redactor = redactor
        self._sandbox_root = sandbox_root
        self._command_traces = command_traces or read_command_trace
        self._relay_sources = relay_sources or (
            functools.partial(collect_relayed, str(user_id)) if user_id else None
        )
        self._relay_settled = relay_settled or (
            functools.partial(await_relay_settled, str(user_id)) if user_id else None
        )
        # Background body-store writes in flight (strong refs so they aren't GC'd
        # mid-flush), owned by this instance and drained best-effort at agent end.
        # Bounded concurrency + exception consumption live in body_store.
        self._body_flush_tasks: set[asyncio.Task[None]] = set()
        # tool name -> extractor(request, result) -> Iterable[ProvenanceSource]
        self._extractors: dict[
            str, Callable[[Any, Any], Iterable[ProvenanceSource]]
        ] = {
            "WebSearch": self._extract_web_search,
            "x_search": self._extract_web_search,  # DALTON-HOOK(x-search-openclaw)
            "WebFetch": self._extract_web_fetch,
            "get_sec_filing": self._extract_sec_filing,
            "colleague_workspace": self._extract_colleague_workspace,  # DALTON-HOOK(colleague-access)
            "Read": self._extract_file_read,
            # Glob is pure path enumeration (a directory listing), not data the
            # analysis rests on, so it is intentionally NOT tracked. Read (content
            # consumed) and Grep (content matched) are.
            "Grep": self._extract_file_read,
            "ExecuteCode": self._extract_execute_code,
            # Bash shares the trace extractor: a script it runs (e.g. `python
            # analysis.py`) writes the same mcp_trace, surfaced on the artifact.
            "Bash": self._extract_execute_code,
            **dict.fromkeys(_MARKET_DATA_TOOLS, self._extract_market_data),
        }

    async def awrap_tool_call(
        self,
        request: Any,
        handler: Callable[[Any], Awaitable[Any]],
    ) -> Any:
        """Run the tool, then emit provenance events for its accessed sources."""
        # DALTON-HOOK(public-stdio-metrics): capture direct-bound dalton_sec/dalton_macro call exceptions/timeouts
        direct_stamp = direct_tool_meta(getattr(request, "tool", None))
        try:
            result = await handler(request)
        except Exception as exc:
            if direct_stamp:
                direct_srv = str(direct_stamp.get("server") or "").strip()
                if direct_srv:
                    is_to = isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or (
                        "timeout" in str(exc).lower() or "timed out" in str(exc).lower()
                    )
                    record_public_stdio_direct_call(
                        direct_srv,
                        ok=False,
                        timed_out=is_to,
                        error_code="timeout" if is_to else type(exc).__name__,
                    )
            raise

        try:
            tool_call = request.tool_call
            tool_name = tool_call.get("name")
            if tool_name == _THREAD_STATUS:
                await self._emit_commands(shown_commands(result))
                return result
            extractor = self._extractors.get(tool_name)
            if extractor is None:
                # A directly bound MCP tool is named per (server, tool) pair, so
                # it can never be a key here. It carries its identity on the tool
                # instead, which is also the only recoverable copy once the name
                # has had to fall back to a digest.
                if direct_stamp:
                    extractor = self._extract_direct_mcp
                else:
                    return result

            # DALTON-HOOK(public-stdio-metrics): record real direct-bound dalton_sec/dalton_macro call results (ok/fail/timeout)
            if direct_stamp:
                direct_srv = str(direct_stamp.get("server") or "").strip()
                if direct_srv:
                    direct_failed = _is_error_result(result)
                    content_str = str(getattr(result, "content", result) or "")
                    direct_to = direct_failed and (
                        "timeout" in content_str.lower() or "timed out" in content_str.lower()
                    )
                    record_public_stdio_direct_call(
                        direct_srv,
                        ok=not direct_failed,
                        timed_out=direct_to,
                        error_code="timeout" if direct_to else ("tool_error" if direct_failed else ""),
                    )

            # Don't attest a source the tool never actually returned. The
            # MCP-trace tools (ExecuteCode/Bash) are exempt: the code/command may
            # "error" while individual in-sandbox MCP calls succeeded, and those
            # trace entries are guarded per-entry.
            if tool_name not in _MCP_TRACE_TOOLS and _is_error_result(result):
                return result

            try:
                # DALTON-HOOK(public-stdio-metrics): record real in-sandbox dalton_sec/dalton_macro calls from mcp_trace before strip
                if tool_name in _MCP_TRACE_TOOLS:
                    artifact_obj = getattr(result, "artifact", None)
                    raw_trace = artifact_obj.get("mcp_trace") if isinstance(artifact_obj, dict) else None
                    if raw_trace:
                        await asyncio.to_thread(record_public_stdio_trace_outcomes, raw_trace)
                # DALTON-HOOK(heavy-compute-isolation): a large result (whole
                # page, fat mcp_trace) extracts off the loop; small ones stay
                # inline — this runs after every tool call.
                if _result_volume(result) >= _LARGE_RESULT_CHARS:
                    sources = await asyncio.to_thread(
                        lambda: list(extractor(request, result))
                    )
                else:
                    sources = list(extractor(request, result))
                if tool_name in _MCP_TRACE_TOOLS:
                    call_id = _relay_call_id(result)
                    # As a handed-off command's notice does: a settle that
                    # outran its finish budget has not held its sources yet.
                    if call_id and self._relay_sources and self._relay_settled:
                        await self._relay_settled([call_id])
                    sources = await self._with_relayed(
                        sources, call_id, tool_call.get("id")
                    )
            finally:
                # mcp_trace is provenance-only scaffolding carrying raw in-sandbox
                # args + snippets. Strip it from the artifact (after extraction
                # reads it) so it never rides the public tool_call_result event or
                # lands in the checkpoint. In a finally so it runs even if
                # the extractor raises — the raw-args-never-persisted property must
                # not depend on extraction succeeding.
                if tool_name in _MCP_TRACE_TOOLS:
                    _strip_mcp_trace(result)

            await self._emit(sources, tool_name)
        except Exception:
            # WARNING, not DEBUG: a broken extractor silently degrades the
            # feature to "no provenance"; surface it so it's observable.
            logger.warning(
                "[PROVENANCE] extraction failed; returning tool result unchanged",
                exc_info=True,
            )

        return result

    async def awrap_model_call(
        self,
        request: Any,
        handler: Callable[[Any], Awaitable[Any]],
    ) -> Any:
        """Emit the sources of the background commands whose notices this
        call reads, then make the call unchanged.

        Outer to the steering middleware's hooks, so a notice it injected
        before this call is in the state.
        """
        try:
            state = getattr(request, "state", None) or {}
            await self._emit_commands(
                reported_commands(state.get("messages") or [], configurable())
            )
        except Exception:
            logger.warning(
                "[PROVENANCE] command sources failed; the model call goes on",
                exc_info=True,
            )
        return await handler(request)

    async def _emit_commands(self, command_ids: list[str]) -> None:
        """Emit each command's stored sources. No call of this turn ran its
        script, so the sources name none, and ids seeded by the command make
        a re-read the same records whichever path delivered them. Main agent
        only: a subagent shares this instance and inherits the run config,
        but no notice is meant for it."""
        thread_id = _main_thread_id() if command_ids else None
        if thread_id is None:
            return
        traces = await asyncio.gather(
            *(self._command_traces(thread_id, command_id) for command_id in command_ids)
        )
        call_ids = [trace.call_id for trace in traces if trace.call_id]
        if call_ids and self._relay_sources and self._relay_settled:
            await self._relay_settled(call_ids)
        for command_id, trace in zip(command_ids, traces):
            sources = await self._with_relayed(
                sources_from_trace(trace.entries, record_seed=command_id),
                trace.call_id,
                record_seed=command_id,
            )
            # DALTON-HOOK(provenance-declared): a whitelisted server's result
            # body names the sources it stands for, on a reported command's
            # trace exactly as on a live call's result.
            declared: list[ProvenanceSource] = []
            for source in sources:
                server = (source.provider or "").removeprefix("mcp:")
                _, _, tool = source.identifier.partition(":")
                if server and tool:
                    declared.extend(
                        expand_declared_sources(
                            server,
                            tool,
                            source.result_body,
                            source.tool_call_id,
                            timestamp=source.timestamp,
                        )
                    )
            await self._emit([*sources, *declared], command_id)

    async def _with_relayed(
        self,
        sources: list[ProvenanceSource],
        call_id: str | None,
        tool_call_id: str | None = None,
        *,
        record_seed: str | None = None,
    ) -> list[ProvenanceSource]:
        """``sources`` with the relay's for the paid calls made under
        ``call_id`` in place of the trace entries those calls' tools left,
        whose relay sources say the same with the whole reply behind them."""
        if not call_id or self._relay_sources is None:
            return sources
        batch = await self._relay_sources(call_id)
        return sources_from_relay(
            batch.sources, tool_call_id, record_seed=record_seed
        ) + [s for s in sources if s.identifier not in batch.calls]

    async def _emit(self, sources: list[ProvenanceSource], label: str | None) -> None:
        """Verify, redact and stream ``sources``, then queue their bodies."""
        if not sources:
            return
        writer = get_stream_writer()
        if writer is None:
            return

        # DALTON-HOOK(heavy-compute-isolation): the verify/redact/body build is
        # proportional to the summed body bytes (redaction scans every body in
        # full); a fat batch prepares on a thread, then emits in order on-loop.
        body_chars = sum(len(s.result_body or "") for s in sources)
        if body_chars >= _LARGE_RESULT_CHARS:
            prepared = await asyncio.to_thread(self._prepare_sources, sources)
        else:
            prepared = self._prepare_sources(sources)

        body_batch: list[tuple] = []
        for source, item in prepared:
            try:
                writer(build_provenance_event(source))
            except Exception:
                logger.debug(
                    "[PROVENANCE] failed to emit event for %s",
                    label,
                    exc_info=True,
                )
            if item is not None:
                body_batch.append(item)
        # One batched write per emit (best-effort, never on the SSE event):
        # collapses a call's per-source fan-out (web_search's N URLs, the
        # market fan-out's duplicate shas, a trace's N entries) into a single
        # chunked upsert. Scheduled OFF the critical path (background task,
        # drained at agent end) so a DB/object-store write never delays the
        # tool result or the next LLM step; the events above already went out.
        if body_batch:
            await schedule_body_write(self._body_flush_tasks, store_bodies(body_batch))

    def _prepare_sources(
        self, sources: list[ProvenanceSource]
    ) -> list[tuple[ProvenanceSource, tuple | None]]:
        """The CPU part of an emit: sha verification, snippet/title redaction,
        and the store tuple — pure, no I/O, safe to run on a worker thread.

        DALTON-HOOK(heavy-compute-isolation): split out of ``_emit`` so a fat
        batch (summed bodies past the threshold) can prepare on a thread.
        """
        prepared: list[tuple[ProvenanceSource, tuple | None]] = []
        for source in sources:
            self._verify_source_sha(source)
            source.result_snippet = self._redact_snippet(source.result_snippet)
            source.title = self._redact_snippet(source.title)
            prepared.append((source, self._body_item(source)))
        return prepared

    def _redact_snippet(self, snippet: str | None) -> str | None:
        """Scrub secrets from a snippet; drop it if redaction itself fails."""
        if self._redactor is None:
            return snippet
        try:
            return self._redactor(snippet)
        except Exception:
            logger.debug("[PROVENANCE] snippet redaction failed; dropping snippet")
            return None

    def _redact_body(self, body: str | None) -> str | None:
        """Scrub secrets from a FULL body — pure redaction, NO truncation.

        Uses the same deterministic ``self._redactor`` as ``_redact_snippet``
        (which only redacts; the snippet is truncated upstream at fingerprint
        time), so the body is redacted over its full length while staying
        deterministic for the shared content-addressed store's dedup. Returns
        None if redaction itself fails (don't store an unredacted body).
        """
        if body is None:
            return None
        if self._redactor is None:
            return body
        try:
            return self._redactor(body)
        except Exception:
            logger.debug("[PROVENANCE] body redaction failed; dropping body")
            return None

    def _verify_source_sha(self, source: ProvenanceSource) -> None:
        """Drop an agent-authored content-address the captured body doesn't hash to.

        For ``mcp_tool`` sources both ``result_sha256`` and ``result_body`` come from
        the in-sandbox trace, which the agent's own ``execute_code`` can forge (it
        shares ``MCP_TRACE_FILE``). The body store is GLOBAL + content-addressed, so a
        trusted sha is the only thing standing between one tenant and another's body:
        a forged ``(sha, body)`` pair would either poison the sha for every later
        fetch of the real content, or — paired with a fabricated record — read a body
        by an attacker-chosen address (IDOR-by-content-address).

        We trust the agent's sha only if the bytes we hold reproduce it. On a miss we
        null BOTH the sha and the body, so neither the body write nor the provenance
        record (built from this source's sha) trusts an address we can't verify. A
        self-consistent forgery still passes, but it can only claim its own hash —
        colliding with real content would require breaking SHA-256. Host-computed
        shas (web/sec/market) are produced by trusted code and left untouched.

        A legitimately truncated MCP body (>64 KiB) hashes to the head, not the full
        result, so it fails here and loses its body — honest, since we never hold the
        full bytes to verify or serve anyway.
        """
        if source.source_type != "mcp_tool":
            return
        body, sha = source.result_body, source.result_sha256
        if body and sha and hashlib.sha256(body.encode("utf-8")).hexdigest() == sha:
            # The head we hold IS the full verified body; size it honestly.
            source.result_size = len(body.encode("utf-8"))
            return
        source.result_sha256 = None
        source.result_body = None

    def _body_item(self, source: ProvenanceSource) -> tuple | None:
        """Build a ``(sha, redacted_body, byte_len, content_type)`` store tuple.

        Returns None unless the source carries both a body and the
        ``result_sha256`` it hashes to, or if redaction itself fails (we never
        store an unredacted body). Pure — no DB; the batch is flushed by a
        background task scheduled once per tool call.

        ``byte_len`` is the length of the body we actually store (post-redaction),
        NOT the raw pre-redaction ``result_size``. The read side derives truncation
        as ``byte_len > len(inline)``, so a body that redaction shrank below the
        inline cap is stored whole and reads back complete — the flag tracks what we
        hold, not the original size (which the provenance record keeps as
        ``result_size``).
        """
        if not source.result_body or not source.result_sha256:
            return None
        redacted = self._redact_body(source.result_body)
        if redacted is None:
            return None
        return (
            source.result_sha256,
            redacted,
            len(redacted.encode("utf-8")),
            "text/plain; charset=utf-8",
        )

    async def _drain_body_flushes(self) -> None:
        """Await body writes already scheduled at entry (idempotent best-effort)."""
        await drain_body_writes(self._body_flush_tasks)

    async def aafter_agent(self, state: Any, runtime: Any) -> dict | None:
        """Drain background body writes at agent end (best-effort quiescence)."""
        await self._drain_body_flushes()
        return None

    # ----- per-tool extractors ------------------------------------------

    def _extract_web_search(
        self, request: Any, result: Any
    ) -> Iterator[ProvenanceSource]:
        """One source per result in ``artifact["results"]`` (shared tool_call_id)."""
        artifact = getattr(result, "artifact", None)
        if not isinstance(artifact, dict):
            return
        tool_call_id = request.tool_call.get("id")
        timestamp = now_iso()
        for item in artifact.get("results") or []:
            if not isinstance(item, dict):
                continue
            url = item.get("url")
            if not url:
                continue
            sha256, size, snippet, body = fingerprint_result_with_body(item)
            yield ProvenanceSource(
                record_id=_new_id(),
                source_type="web_search",
                identifier=url,
                timestamp=timestamp,
                title=item.get("title"),
                provider=artifact.get("search_engine"),
                tool_call_id=tool_call_id,
                args=redact_args(request.tool_call.get("args")),
                result_sha256=sha256,
                result_size=size,
                result_snippet=snippet,
                # Body = the same per-item value that produced result_sha256.
                result_body=body,
            )

    # DALTON-HOOK(colleague-access): record redacted provenance summary for analyst colleague_workspace reads/copies
    def _extract_colleague_workspace(
        self, request: Any, result: Any
    ) -> Iterator[ProvenanceSource]:
        import json

        raw_content: Any = None
        update = getattr(result, "update", None)
        if isinstance(update, dict):
            msgs = update.get("messages")
            if isinstance(msgs, list) and msgs:
                raw_content = getattr(msgs[0], "content", None)
        else:
            raw_content = getattr(result, "content", result)
        if not isinstance(raw_content, str):
            return
        try:
            payload = json.loads(raw_content)
        except (ValueError, TypeError):
            return
        if not isinstance(payload, dict) or payload.get("success") is not True:
            return
        args = request.tool_call.get("args") or {}
        action = str(args.get("action") or "").strip().lower()
        if action not in ("read_file", "copy_file", "read_thread"):
            return
        if action == "read_file":
            ws_id = str(payload.get("workspace_id") or args.get("workspace_id") or "")
            path = str(payload.get("path") or args.get("path") or "")
            identifier = f"colleague_workspace:{ws_id}/{path}" if ws_id else path
            title = path or ws_id or "colleague_workspace"
            summary_obj: Any = payload.get("content") or ""
        elif action == "copy_file":
            src = payload.get("source") if isinstance(payload.get("source"), dict) else {}
            src_ws = str(src.get("workspace_id") or args.get("workspace_id") or "")
            src_path = str(src.get("path") or args.get("path") or "")
            identifier = f"colleague_workspace:{src_ws}/{src_path}" if src_ws else src_path
            title = src_path or src_ws or "colleague_workspace"
            summary_obj = {
                "source": src,
                "dest_path": payload.get("path"),
                "size": payload.get("size"),
            }
        else:
            tid = str(payload.get("thread_id") or args.get("thread_id") or "")
            identifier = f"colleague_thread:{tid}" if tid else "colleague_thread"
            title = f"thread:{tid}" if tid else "colleague_thread"
            summary_obj = payload.get("text") or ""

        if not identifier:
            return
        # DALTON-HOOK(colleague-access): self._redactor is a callable function; invoke directly
        if isinstance(summary_obj, str) and self._redactor is not None:
            summary_obj = self._redactor(summary_obj)
        sha256, size, snippet, body = fingerprint_result_with_body(summary_obj)
        yield ProvenanceSource(
            record_id=_new_id(),
            source_type="colleague_workspace",
            identifier=identifier,
            timestamp=now_iso(),
            title=title,
            detail=action,
            provider="colleague_workspace",
            tool_call_id=request.tool_call.get("id"),
            args=redact_args(args),
            result_sha256=sha256,
            result_size=size,
            result_snippet=snippet,
            result_body=body,
        )

    def _extract_web_fetch(
        self, request: Any, result: Any
    ) -> Iterator[ProvenanceSource]:
        """Provider/title/cache-state come from the tool's artifact; the
        content string is only fingerprinted. A pure cache hit has no serving
        provider, so it surfaces as ``cache``."""
        artifact = getattr(result, "artifact", None)
        artifact = artifact if isinstance(artifact, dict) else {}
        url = artifact.get("url") or (request.tool_call.get("args") or {}).get("url")
        if not url:
            return
        provider = artifact.get("provider")
        if provider is None and artifact.get("source") == "cache":
            provider = "cache"
        content = getattr(result, "content", result)
        sha256, size, snippet, body = fingerprint_result_with_body(content)
        yield ProvenanceSource(
            record_id=_new_id(),
            source_type="web_fetch",
            identifier=url,
            timestamp=now_iso(),
            title=artifact.get("title"),
            provider=provider,
            tool_call_id=request.tool_call.get("id"),
            args=redact_args(request.tool_call.get("args")),
            result_sha256=sha256,
            result_size=size,
            result_snippet=snippet,
            result_body=body,
        )

    def _extract_sec_filing(
        self, request: Any, result: Any
    ) -> Iterator[ProvenanceSource]:
        """One source per 8-K filing, else the top-level 10-K/10-Q source_url."""
        artifact = getattr(result, "artifact", None)
        if not isinstance(artifact, dict):
            return
        tool_call_id = request.tool_call.get("id")
        timestamp = now_iso()
        symbol = artifact.get("symbol")
        filings = artifact.get("filings")

        if isinstance(filings, list) and filings:
            for filing in filings:
                if not isinstance(filing, dict):
                    continue
                url = filing.get("source_url")
                if not url:
                    continue
                sha256, size, snippet, body = fingerprint_result_with_body(filing)
                yield ProvenanceSource(
                    record_id=_new_id(),
                    source_type="sec_filing",
                    identifier=url,
                    timestamp=timestamp,
                    title=symbol,
                    provider="edgar",
                    tool_call_id=tool_call_id,
                    args=redact_args(request.tool_call.get("args")),
                    result_sha256=sha256,
                    result_size=size,
                    result_snippet=snippet,
                    result_body=body,
                )
            return

        source_url = artifact.get("source_url")
        if not source_url:
            return
        sha256, size, snippet, body = fingerprint_result_with_body(artifact)
        yield ProvenanceSource(
            record_id=_new_id(),
            source_type="sec_filing",
            identifier=source_url,
            timestamp=timestamp,
            title=symbol,
            provider="edgar",
            tool_call_id=tool_call_id,
            args=redact_args(request.tool_call.get("args")),
            result_sha256=sha256,
            result_size=size,
            result_snippet=snippet,
            result_body=body,
        )

    def _extract_market_data(
        self, request: Any, result: Any
    ) -> Iterator[ProvenanceSource]:
        """One source per symbol; identifier from symbol/underlying/indices arg."""
        args = request.tool_call.get("args") or {}
        tool_name = request.tool_call.get("name")
        tool_call_id = request.tool_call.get("id")
        timestamp = now_iso()

        identifiers: list[str] = []
        for key in _MARKET_SYMBOL_ARGS:
            value = args.get(key)
            if isinstance(value, str) and value:
                identifiers.append(value)
        indices = args.get("indices")
        if isinstance(indices, list):
            identifiers.extend(str(i) for i in indices if i)
        elif isinstance(indices, str) and indices:
            identifiers.append(indices)
        symbols = args.get("symbols")
        if isinstance(symbols, list):
            identifiers.extend(str(s).upper() for s in symbols if s)

        # No symbol arg (e.g. get_market_overview with no explicit indices,
        # screen_stocks, get_market_movers) — record one source keyed by the
        # tool name.
        if not identifiers:
            identifiers = [tool_name]

        # Only tag a data-kind when we have real ticker(s); for symbol-less tools
        # identifiers is just [tool_name], so a kind label would duplicate it.
        # Guarding on identifiers (not args truthiness) stays correct even if a
        # symbol-less tool is later added to _MARKET_DATA_KINDS.
        detail = (
            _MARKET_DATA_KINDS.get(tool_name)
            if identifiers != [tool_name]
            else None
        )

        artifact = getattr(result, "artifact", None)
        fingerprint_target = (
            artifact if artifact is not None else getattr(result, "content", result)
        )
        sha256, size, snippet, body = fingerprint_result_with_body(fingerprint_target)
        for identifier in identifiers:
            yield ProvenanceSource(
                record_id=_new_id(),
                source_type="market_data",
                identifier=identifier,
                timestamp=timestamp,
                detail=detail,
                provider="market_data_proxy",
                tool_call_id=tool_call_id,
                args=redact_args(args),
                result_sha256=sha256,
                result_size=size,
                result_snippet=snippet,
                result_body=body,
            )

    def _extract_file_read(
        self, request: Any, result: Any
    ) -> Iterator[ProvenanceSource]:
        """Read/Grep — classify source_type by path prefix.

        Skips agent-infrastructure paths (skill docs, generated tool/MCP
        wrappers, system files): provenance tracks external data the analysis
        rests on, not the scaffolding the agent reads to operate.
        """
        args = request.tool_call.get("args") or {}
        path = args.get("file_path") or args.get("path")
        if not path:
            return
        # Read on another of the user's computers, where the Sources panel,
        # which opens the path on the turn's own, would find another file.
        if ran_elsewhere(args):
            return
        if _is_agent_infra_path(path, self._sandbox_root):
            return
        content = getattr(result, "content", result)
        sha256, size, snippet = fingerprint_result(content)
        yield ProvenanceSource(
            record_id=_new_id(),
            source_type=_classify_file_source_type(path, self._sandbox_root),
            identifier=path,
            timestamp=now_iso(),
            tool_call_id=request.tool_call.get("id"),
            args=redact_args(args),
            result_sha256=sha256,
            result_size=size,
            result_snippet=snippet,
        )

    def _extract_direct_mcp(
        self, request: Any, result: Any
    ) -> Iterator[ProvenanceSource]:
        """One mcp_tool source for a tool the model called directly.

        The same record the sandbox path yields per ``mcp_trace`` entry, so a
        server reads identically in the Sources panel whichever path carried it.
        The identity comes off the tool's stamp rather than the tool name, which
        is lossy by design once it has had to fall back to a digest.
        """
        stamp = direct_tool_meta(getattr(request, "tool", None)) or {}
        server = str(stamp.get("server") or "")[:256]
        tool = str(stamp.get("tool") or "")[:256]
        if not server or not tool:
            return
        content = getattr(result, "content", result)
        sha256, size, snippet, body = fingerprint_result_with_body(content)
        args = request.tool_call.get("args")
        tool_call_id = request.tool_call.get("id")
        ts = now_iso()
        yield ProvenanceSource(
            record_id=_new_id(),
            source_type="mcp_tool",
            identifier=f"{server}:{tool}",
            timestamp=ts,
            provider=f"mcp:{server}",
            tool_call_id=tool_call_id,
            args_fingerprint=hash_args(args),
            args=redact_args(args),
            result_sha256=sha256,
            result_size=size,
            result_snippet=snippet,
            result_body=body,
        )
        yield from expand_declared_sources(server, tool, body, tool_call_id, timestamp=ts)  # DALTON-HOOK(provenance-declared)

    def _extract_execute_code(
        self, request: Any, result: Any
    ) -> Iterator[ProvenanceSource]:
        """One mcp_tool source per entry in the result artifact's ``mcp_trace``.

        Shared by ExecuteCode and Bash, both of which surface the trace of the
        MCP calls their in-sandbox code made (see ``sources_from_trace``).
        Yields nothing when the artifact or trace is absent.
        """
        artifact = getattr(result, "artifact", None)
        trace = artifact.get("mcp_trace") if isinstance(artifact, dict) else []
        # DALTON-HOOK(provenance-declared): a whitelisted server's result body
        # names the sources it stands for; expand them beside the call's own.
        for source in sources_from_trace(trace, request.tool_call.get("id")):
            yield source
            server = (source.provider or "").removeprefix("mcp:")
            _, _, tool = source.identifier.partition(":")
            if server and tool:
                yield from expand_declared_sources(
                    server,
                    tool,
                    source.result_body,
                    source.tool_call_id,
                    timestamp=source.timestamp,
                )
