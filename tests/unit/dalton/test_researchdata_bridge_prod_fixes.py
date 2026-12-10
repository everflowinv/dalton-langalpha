"""Production-fix batch 2 contract tests for the researchdata bridge.

Covers the `route='all'` mixed-failure classification, SEC no-match texts,
ticker folding on query-only routes, and Guidepoint's keyword list shape.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS_DALTON = Path(__file__).resolve().parents[3] / "scripts" / "dalton"
if str(SCRIPTS_DALTON) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DALTON))

import researchdata_bridge as rb  # noqa: E402


def _mixed_all_failure_payload() -> dict:
    return {
        "ok": False,
        "status": "partial_error",
        "error": (
            "部分数据源调用失败 "
            "(alphaengine: E_BAD_DATE_RANGE: date_from 和 date_to 必须成对提供; "
            "guidepoint: guidepoint timed out after 90s)"
        ),
        "source_status": {
            "local_all": {"ok": True, "status": "ok", "count": 3},
            "alphaengine": {
                "ok": False,
                "status": "failed",
                "error": "E_BAD_DATE_RANGE: date_from 和 date_to 必须成对提供",
                "count": 0,
            },
            "guidepoint": {
                "ok": False,
                "status": "timeout",
                "error": "guidepoint timed out after 90s",
                "count": 0,
            },
        },
    }


def test_a_mixed_e_bad_and_timeout_failure_is_not_a_parameter_error():
    payload = _mixed_all_failure_payload()
    rb._apply_error_and_empty_contract("research", "all", "search", payload, {})
    assert payload["error_category"] == "上游不可用"
    # Per-leg categories so the agent can see which leg needs which fix.
    assert payload["leg_categories"] == {
        "alphaengine": "参数错误",
        "guidepoint": "上游不可用",
    }


def test_an_all_e_bad_failure_stays_a_parameter_error():
    payload = _mixed_all_failure_payload()
    payload["source_status"]["guidepoint"] = {
        "ok": False,
        "status": "failed",
        "error": "E_BAD_ARGS: unknown option --ticker",
        "count": 0,
    }
    payload["error"] = (
        "部分数据源调用失败 "
        "(alphaengine: E_BAD_DATE_RANGE: date_from 和 date_to 必须成对提供; "
        "guidepoint: E_BAD_ARGS: unknown option --ticker)"
    )
    rb._apply_error_and_empty_contract("research", "all", "search", payload, {})
    assert payload["error_category"] == "参数错误"
    assert "leg_categories" not in payload


def test_sec_no_matching_concepts_is_a_no_match_with_an_id_hint():
    payload = {
        "ok": False,
        "status": "error",
        "error": "No concepts matching 'RevenueFromContractWithCustomerExcludingAssessedTax'",
    }
    category, hint = rb._classify_error_category_and_hint(
        "finance", "sec", "search-concepts", payload
    )
    assert category == "没有匹配"
    # R2a fix1-2: the hint must not send the agent off to list-filings for an
    # ID — the failing call may be list-filings itself.
    assert "list-filings" not in hint
    assert "该条件下没有找到文件" in hint
    assert "放宽" in hint


def test_sec_attachment_not_found_is_a_no_match():
    payload = {"ok": False, "status": "error", "error": "Requested attachment was not found"}
    category, hint = rb._classify_error_category_and_hint(
        "finance", "sec", "read-item", payload
    )
    assert category == "没有匹配"
    assert "暂不可用" not in hint


def test_sec_concept_not_found_in_data_error_is_no_match():
    payload = {
        "ok": False,
        "status": "error",
        "data": {
            "error": "Concept 'NoSuchConceptXyz123' not found. Use search-concepts first.",
        },
    }
    rb._apply_error_and_empty_contract(
        "finance",
        "sec",
        "facts",
        payload,
        {"route": "sec", "operation": "facts", "ticker": "AAPL", "concept": "NoSuchConceptXyz123"},
    )
    # R2a fix1-2: a confirmed SEC no-match is a successful empty result, not an
    # error the agent would retry or report as an outage.
    assert payload["ok"] is True
    assert payload["status"] == "empty"
    assert payload["empty_reason"] == "no_matching_records"
    assert payload["hint"] == "该条件下没有找到文件，可放宽表单 / 日期条件"
    assert not payload.get("error")


def test_sec_object_not_found_variants_and_non_sec_isolation():
    for err_msg in (
        "Concept 'NoSuchConceptXyz123' not found. Use search-concepts first.",
        "Attachment 'ex10-1.htm' not found",
        "Filing '0000320193-25-000001' not found",
        "Item 'Item 1A' not found",
        "Accession '0000320193-25-000001' not found",
    ):
        payload = {"ok": False, "status": "error", "data": {"error": err_msg}}
        category, hint = rb._classify_error_category_and_hint(
            "finance", "sec", "facts", payload
        )
        assert category == "没有匹配", err_msg
        assert hint == "该条件下没有找到文件，可放宽表单 / 日期条件"

    # Generic upstream 404 or non-SEC route must NOT be misclassified as "没有匹配".
    upstream_outage = {
        "ok": False,
        "status": "error",
        "data": {"error": "HTTP 404 page not found from gateway"},
    }
    cat_outage, _ = rb._classify_error_category_and_hint(
        "finance", "sec", "facts", upstream_outage
    )
    assert cat_outage == "上游不可用"

    non_sec = {
        "ok": False,
        "status": "error",
        "data": {"error": "Concept 'NoSuchConceptXyz123' not found. Use search-concepts first."},
    }
    cat_non_sec, _ = rb._classify_error_category_and_hint(
        "research", "alphaengine", "search", non_sec
    )
    assert cat_non_sec == "上游不可用"

    # Top-level error fallback when data is a dict without an "error" key.
    top_level_sec_miss = {
        "ok": False,
        "error": "No concepts matching 'X'",
        "data": {"count": 0},
    }
    cat_top, _ = rb._classify_error_category_and_hint(
        "finance", "sec", "search-concepts", top_level_sec_miss
    )
    assert cat_top == "没有匹配"


def test_a_ticker_on_a_query_only_route_folds_into_the_query():
    normalized, _, err = rb._normalize_and_validate_call_args(
        "research",
        {"route": "alphaengine", "ticker": "NVDA", "query": "AI capex", "start": "2026-09-01", "end": "2026-10-23"},
    )
    assert err is None
    assert "ticker" not in normalized
    assert normalized["query"] == "NVDA AI capex"


def test_a_ticker_already_in_the_query_is_not_duplicated():
    normalized, _, err = rb._normalize_and_validate_call_args(
        "research", {"route": "tmtb", "ticker": "nvda", "query": "NVDA AI"}
    )
    assert err is None
    assert normalized["query"] == "NVDA AI"


def test_a_ticker_alone_becomes_the_query():
    normalized, _, err = rb._normalize_and_validate_call_args(
        "research", {"route": "sales-notes", "ticker": "META"}
    )
    assert err is None
    assert normalized["query"] == "META"


def test_transcript_keeps_its_native_ticker():
    # transcript's gateway takes --ticker; folding must not have widened to it.
    normalized, _, err = rb._normalize_and_validate_call_args(
        "research", {"route": "transcript", "ticker": "NVDA"}
    )
    assert err is None
    assert normalized["ticker"] == "NVDA"


def test_a_mixed_e_bad_with_param_keyword_and_timeout_is_still_upstream_unavailable():
    # One leg fails with "E_BAD_ARGS: 参数..." (matching both e_bad_signal and
    # other_param_signal) while another leg times out; route="all" classifies
    # per leg first and only marks the whole call 参数错误 if all failed legs are.
    payload = _mixed_all_failure_payload()
    payload["source_status"]["alphaengine"] = {
        "ok": False,
        "status": "failed",
        "error": "E_BAD_ARGS: 参数 format is invalid",
        "count": 0,
    }
    payload["error"] = (
        "部分数据源调用失败 "
        "(alphaengine: E_BAD_ARGS: 参数 format is invalid; "
        "guidepoint: guidepoint timed out after 90s)"
    )
    rb._apply_error_and_empty_contract("research", "all", "search", payload, {})
    assert payload["error_category"] == "上游不可用"
    assert payload["leg_categories"] == {
        "alphaengine": "参数错误",
        "guidepoint": "上游不可用",
    }


def test_short_ticker_t_is_not_dropped_by_substring_match_and_route_all_folds_ticker():
    normalized, _, err = rb._normalize_and_validate_call_args(
        "research",
        {"route": "all", "ticker": "T", "query": "dividend policy"},
    )
    assert err is None
    assert "ticker" not in normalized
    assert normalized["query"] == "T dividend policy"

    # Whole-word match (case-insensitive, non-alphanumeric boundary) is not duplicated.
    normalized_dup, _, err_dup = rb._normalize_and_validate_call_args(
        "research",
        {"route": "all", "ticker": "T", "query": "T dividend policy"},
    )
    assert err_dup is None
    assert "ticker" not in normalized_dup
    assert normalized_dup["query"] == "T dividend policy"


def test_the_catalog_still_advertises_ticker_with_the_folding_note():
    for route in rb.TICKER_FOLDS_INTO_QUERY_ROUTES:
        spec = rb.ROUTE_CONTRACT_SPECS[route]
        assert "ticker" in spec["accepted_params"], route
        assert "并入 query" in spec["param_formats"]["ticker"], route


# R2a-1 (2026-10-29 DASH 07:30 / NOW 08:55): upstream's "No matching <form>
# filing found" wording — a completed lookup with nothing to show — was missed
# by _SEC_OBJECT_NOT_FOUND_RE and classified 上游不可用 ("稍后重试"), so the agent
# retried a lookup that could never match.
def test_sec_no_matching_form_filing_wording_is_a_no_match():
    production_wordings = (
        "No matching 10-Q filing found",
        "No matching 10-K filings found",
        "No matching 8-K filing found",
        "No matching 20-F filings found",
        "No matching S-1 filing found",
        "No matching DEF 14A filings found",
        "No matching Form 4 filings found",
        "No matching 13F-HR filing found",
        "No matching filings",
        "No matching filings found",
        "no 10-Q filings found",
        "no 8-K filings found",
        "no DEF 14A filings found",
        "no Form 4 filings found",
        "no 13F-HR filings found",
    )
    for err_msg in production_wordings:
        payload = {"ok": False, "status": "error", "data": {"error": err_msg}}
        category, hint = rb._classify_error_category_and_hint(
            "finance", "sec", "list-filings", payload
        )
        assert category == "没有匹配", err_msg
        # The hint says "nothing under these conditions", never "retry later".
        assert "暂不可用" not in hint and "稍后重试" not in hint, err_msg

    # The same wording on the top-level error field classifies identically.
    top_level = {"ok": False, "status": "error", "error": "No matching 10-Q filing found"}
    category_top, _ = rb._classify_error_category_and_hint(
        "finance", "sec", "list-filings", top_level
    )
    assert category_top == "没有匹配"


def test_sec_no_matching_form_filing_contract_is_a_successful_empty_result():
    payload = {"ok": False, "status": "error", "data": {"error": "No matching 10-Q filing found"}}
    rb._apply_error_and_empty_contract(
        "finance",
        "sec",
        "list-filings",
        payload,
        {"route": "sec", "operation": "list-filings", "ticker": "DASH"},
    )
    # R2a fix1-2: same shape and field names as the generic no-match contract.
    assert payload["ok"] is True
    assert payload["status"] == "empty"
    assert payload["empty_reason"] == "no_matching_records"
    assert payload["hint"] == "该条件下没有找到文件，可放宽表单 / 日期条件"
    assert not payload.get("error")
    assert payload["data"] == {"ok": True}


def test_sec_no_match_is_a_successful_empty_result():
    """R2a fix1-2: production wordings (and both payload shapes) convert to
    `ok: true` + empty + `empty_reason`, never `ok: false`/`error`."""
    for payload in (
        {"ok": False, "status": "error", "data": {"error": "No matching 10-Q filing found"}},
        {"ok": False, "status": "error", "error": "no 8-K filings found"},
        {
            "ok": False,
            "status": "error",
            "data": {"error": "No matching DEF 14A filings found"},
        },
    ):
        p = dict(payload)
        rb._apply_error_and_empty_contract("finance", "sec", "list-filings", p, {"route": "sec"})
        assert p["ok"] is True, p
        assert p["status"] == "empty"
        assert p["empty_reason"] == "no_matching_records"
        assert p["hint"] == "该条件下没有找到文件，可放宽表单 / 日期条件"
        assert not p.get("error") and not p.get("error_category")

    # A genuine outage on the same route stays an error — only the no-match
    # wording converts.
    outage = {"ok": False, "status": "error", "data": {"error": "HTTP 502 Bad Gateway"}}
    rb._apply_error_and_empty_contract("finance", "sec", "list-filings", outage, {"route": "sec"})
    assert outage["ok"] is False
    assert outage.get("error_category") == "上游不可用"


# R2a fix1-3: every form in the thesis-delta filing monitor's DEFAULT_SEC_FORMS
# (8-K, 10-Q, 10-K, 6-K, 20-F, S-3ASR, 424B2, 424B5, FWP, 4, SC 13D, SC 13G)
# plus the /A amendments, in both upstream wordings, is a no-match.
SEC_MONITOR_FORMS = (
    "8-K",
    "10-Q",
    "10-K",
    "6-K",
    "20-F",
    "S-3ASR",
    "424B2",
    "424B5",
    "FWP",
    "4",
    "SC 13D",
    "SC 13G",
    "10-K/A",
    "10-Q/A",
    "8-K/A",
    "S-1/A",
    "SC 13D/A",
    "424B2/A",
    "6-K/A",
    "20-F/A",
    "S-3ASR/A",
)


@pytest.mark.parametrize("form", SEC_MONITOR_FORMS)
@pytest.mark.parametrize("template", ["No matching {f} filing found", "no {f} filings found"])
def test_every_monitor_form_and_amendment_is_a_no_match(form: str, template: str):
    err_msg = template.format(f=form)
    payload = {"ok": False, "status": "error", "data": {"error": err_msg}}
    category, hint = rb._classify_error_category_and_hint(
        "finance", "sec", "list-filings", payload
    )
    assert category == "没有匹配", err_msg
    contract = {"ok": False, "status": "error", "data": {"error": err_msg}}
    rb._apply_error_and_empty_contract(
        "finance", "sec", "list-filings", contract, {"route": "sec"}
    )
    assert contract["ok"] is True and contract["empty_reason"] == "no_matching_records", err_msg


def test_lowercase_prose_is_not_a_form_name():
    for err_msg in (
        "no matching quarterly filings found",
        "no matching annual filings found",
    ):
        payload = {"ok": False, "status": "error", "data": {"error": err_msg}}
        contract = dict(payload)
        rb._apply_error_and_empty_contract(
            "finance", "sec", "list-filings", contract, {"route": "sec"}
        )
        # Ordinary prose about filings is not a recognized no-match wording, so
        # it keeps the failure contract instead of converting to empty.
        assert contract["ok"] is False, err_msg


@pytest.mark.parametrize(
    "err_msg",
    (
        "HTTP 502 Bad Gateway from upstream",
        "upstream request timed out after 30s",
        "internal error while listing filings",
        "SEC upstream returned HTTP 500 (internal server error)",
        "connect error: connection refused",
    ),
)
def test_real_upstream_errors_are_not_misread_as_sec_no_match(err_msg):
    payload = {"ok": False, "status": "error", "data": {"error": err_msg}}
    category, _ = rb._classify_error_category_and_hint(
        "finance", "sec", "list-filings", payload
    )
    assert category != "没有匹配", err_msg


def test_startup_step_timing_logs_info_and_warns_over_5s(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    with caplog.at_level(logging.INFO, logger="researchdata_bridge"):
        rb._log_startup_step_timing("fast_step", 42.3, detail="ok=True")
        rb._log_startup_step_timing("slow_step", 5432.1, detail="wal_checkpoint_ms=5200")

    fast_recs = [r for r in caplog.records if "Startup step fast_step" in r.getMessage()]
    slow_recs = [r for r in caplog.records if "Startup step slow_step" in r.getMessage()]
    assert len(fast_recs) == 1
    assert fast_recs[0].levelno == logging.INFO
    assert "42ms" in fast_recs[0].getMessage()
    assert len(slow_recs) == 1
    assert slow_recs[0].levelno == logging.WARNING
    assert "5432ms" in slow_recs[0].getMessage()


@pytest.mark.asyncio
async def test_startup_defers_ensure_initialized_after_listen_and_healthz_returns_ready(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """In main(): data-consistency steps run before start_server with timing logs;
    ensure_initialized runs in background after start_server; /healthz returns ready
    immediately even while ensure_initialized is still in flight."""
    import asyncio
    import json
    import logging

    monkeypatch.setenv("DALTON_BRIDGE_TOKEN", "test-bridge-token-147")
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "test-admin-token-147")
    monkeypatch.setenv("DALTON_BRIDGE_ASR_DISABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_FORWARDING_METRICS_FILE", str(tmp_path / "fwd.json"))

    order: list[str] = []
    init_started = asyncio.Event()
    init_release = asyncio.Event()
    server_started = asyncio.Event()
    stop_server = asyncio.Event()
    captured_handler: list = []
    captured_bridge: list = []

    orig_init = rb.ResearchDataBridge.__init__

    def _capture_bridge_init(self, cfg):
        # The default data root is the repo's var/dalton/openclaw-data, shared by every
        # xdist worker; another worker holding its owner lock would skip recovery here.
        cfg.data_tasks_data_root = tmp_path / "openclaw-data"
        orig_init(self, cfg)
        captured_bridge.append(self)

    monkeypatch.setattr(rb.ResearchDataBridge, "__init__", _capture_bridge_init)

    async def _fake_ensure_initialized(self):
        order.append("ensure_initialized")
        init_started.set()
        await init_release.wait()
        self.server_version = "1.5.0"
        return {"serverInfo": {"version": "1.5.0"}}

    def _fake_init_asr(self):
        order.append("initialize_asr_on_startup")
        return []

    async def _fake_recover_host(self):
        order.append("recover_host_runner_state_on_startup")
        return {"confirmed": True}

    def _fake_init_ae(self, *, timeout_s: float = 2.0):
        order.append("initialize_alphaengine_on_startup")
        return {"ok": True, "standby": False}

    monkeypatch.setattr(rb.ResearchDataBridge, "ensure_initialized", _fake_ensure_initialized)
    monkeypatch.setattr(rb.ResearchDataBridge, "initialize_asr_on_startup", _fake_init_asr)
    monkeypatch.setattr(rb.ResearchDataBridge, "recover_host_runner_state_on_startup", _fake_recover_host)
    monkeypatch.setattr(rb.ResearchDataBridge, "initialize_alphaengine_on_startup", _fake_init_ae)

    async def _fake_probe_xreach(self):
        return {"ok": True, "available": False}

    async def _fake_probe_tmeet(self):
        return {"ok": True, "available": False}

    monkeypatch.setattr(rb.ResearchDataBridge, "probe_xreach_version", _fake_probe_xreach)
    monkeypatch.setattr(rb.ResearchDataBridge, "probe_tmeet_version", _fake_probe_tmeet)

    class _FakeServer:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def serve_forever(self):
            await stop_server.wait()

    async def _fake_start_server(client_cb, host=None, port=None, **_kw):
        order.append("start_server")
        captured_handler.append(client_cb)
        server_started.set()
        return _FakeServer()

    monkeypatch.setattr(asyncio, "start_server", _fake_start_server)

    class _FakeWriter:
        def __init__(self) -> None:
            self.chunks: list[bytes] = []
            self.closed = False

        def write(self, data: bytes) -> None:
            self.chunks.append(data)

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            self.closed = True

        async def wait_closed(self) -> None:
            return None

    with caplog.at_level(logging.INFO, logger="researchdata_bridge"):
        main_task = asyncio.create_task(rb.main())
        await asyncio.wait_for(server_started.wait(), timeout=5.0)
        await asyncio.wait_for(init_started.wait(), timeout=5.0)

        # Consistency steps completed BEFORE start_server; ensure_initialized started AFTER start_server
        assert order == [
            "initialize_asr_on_startup",
            "recover_host_runner_state_on_startup",
            "initialize_alphaengine_on_startup",
            "start_server",
            "ensure_initialized",
        ]

        # While ensure_initialized is still blocked in background, GET /healthz returns 200 ok=True immediately
        reader = asyncio.StreamReader()
        reader.feed_data(b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1:8960\r\n\r\n")
        reader.feed_eof()
        writer = _FakeWriter()
        await asyncio.wait_for(captured_handler[0](reader, writer), timeout=2.0)
        raw_resp = b"".join(writer.chunks).decode("utf-8")
        assert raw_resp.startswith("HTTP/1.1 200 OK\r\n")
        body = json.loads(raw_resp.split("\r\n\r\n", 1)[1])
        assert body["ok"] is True
        assert body["status"] == "ok"

        # Let background ensure_initialized complete -> server_version updates to 1.5.0
        init_release.set()
        await asyncio.wait_for(captured_bridge[0]._startup_init_task, timeout=5.0)
        assert captured_bridge[0].server_version == "1.5.0"

        stop_server.set()
        await asyncio.wait_for(main_task, timeout=5.0)

    msgs = [r.getMessage() for r in caplog.records]
    for step_name in (
        "initialize_asr_on_startup",
        "recover_host_runner_state_on_startup",
        "initialize_alphaengine_on_startup",
        "start_server",
        "ensure_initialized",
    ):
        assert any(f"Startup step {step_name} completed in " in m for m in msgs), (
            f"Missing timing log for {step_name}: {msgs}"
        )


def test_alphaengine_wal_recovery_and_quick_check_timing_fields(
    tmp_path: Path,
) -> None:
    """wal_recover_and_check_sync reports timing fields, supports deferring quick_check,
    and quick_check_sync runs read-only without holding cache._lock."""
    import alphaengine_search_cache as aec

    db_path = tmp_path / "ae_cache.db"
    cache = aec.AlphaEngineSearchCache(db_path=db_path)
    cache.set_lock_check(lambda: True)

    rec_full = cache.wal_recover_and_check_sync()
    assert rec_full["ok"] is True
    assert rec_full["quick_check"] == "ok"
    assert isinstance(rec_full["quick_check_ms"], int) and rec_full["quick_check_ms"] >= 0
    assert isinstance(rec_full["wal_checkpoint_ms"], int) and rec_full["wal_checkpoint_ms"] >= 0

    rec_deferred = cache.wal_recover_and_check_sync(include_quick_check=False)
    assert rec_deferred["ok"] is True
    assert rec_deferred["quick_check"] == "deferred"
    assert rec_deferred["quick_check_ms"] is None
    assert isinstance(rec_deferred["wal_checkpoint_ms"], int) and rec_deferred["wal_checkpoint_ms"] >= 0

    # Read-only quick_check_sync must not block on cache._lock (live requests keep using cache)
    with cache._lock:
        qc = cache.quick_check_sync()
    assert qc["ok"] is True
    assert qc["quick_check"] == "ok"
    assert isinstance(qc["quick_check_ms"], int) and qc["quick_check_ms"] >= 0


class _TestFakeWriter:
    def __init__(self) -> None:
        self.chunks: list[bytes] = []
        self.closed = False

    def write(self, data: bytes) -> None:
        self.chunks.append(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


def _isolate_bridge_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_db = cache_dir / "alphaengine_search_cache.sqlite3"
    for key in (
        "DALTON_BATCH4_CONNECTORS_ENABLED",
        "DALTON_BRIDGE_MCP_MODE",
        "DALTON_RESEARCH_HOST_URL",
        "DALTON_RESEARCH_HOST_BASE_URL",
        "DALTON_RESEARCH_HOST_TOKEN",
        "DALTON_RESEARCH_ADMIN_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.setenv("DALTON_BRIDGE_TOKEN", "test-bridge-token-147-r2")
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "test-admin-token-147-r2")
    monkeypatch.setenv("DALTON_BRIDGE_ASR_DISABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("DALTON_ALPHAENGINE_CACHE_DB", str(cache_db))
    monkeypatch.setenv("DALTON_BRIDGE_USAGE_FILE", str(tmp_path / "bridge-usage.json"))
    monkeypatch.setenv("DALTON_ALPHAENGINE_USAGE_FILE", str(tmp_path / "alphaengine_usage.jsonl"))
    monkeypatch.setenv("DALTON_ALPHAENGINE_QUERY_LOG_DIR", str(tmp_path / "ae_queries"))
    monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(tmp_path / "missing-journal.json"))
    monkeypatch.setenv("DALTON_BRIDGE_FORWARDING_METRICS_FILE", str(tmp_path / "fwd.json"))
    return cache_db


async def _fetch_healthz(handler) -> tuple[str, dict]:
    import asyncio
    import json

    reader = asyncio.StreamReader()
    reader.feed_data(b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1:8960\r\n\r\n")
    reader.feed_eof()
    writer = _TestFakeWriter()
    await asyncio.wait_for(handler(reader, writer), timeout=2.0)
    raw_resp = b"".join(writer.chunks).decode("utf-8")
    header, body_text = raw_resp.split("\r\n\r\n", 1)
    return header, json.loads(body_text)


@pytest.mark.asyncio
async def test_startup_defers_quick_check_after_listen_with_slow_stub(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Normal startup runs wal_checkpoint(TRUNCATE) before start_server and defers
    quick_check(1) to a background thread after start_server, so a slow quick_check
    never delays listening."""
    import asyncio
    import logging
    import threading
    from unittest.mock import create_autospec

    import alphaengine_search_cache as aec

    _isolate_bridge_env(monkeypatch, tmp_path)

    order: list[str] = []
    server_started = asyncio.Event()
    stop_server = asyncio.Event()
    qc_started = threading.Event()
    qc_release = threading.Event()
    captured_handler: list = []
    captured_bridge: list = []

    orig_init = rb.ResearchDataBridge.__init__

    def _capture_bridge_init(self, cfg):
        cfg.data_tasks_data_root = tmp_path / "openclaw-data"  # not the repo root every worker shares
        orig_init(self, cfg)
        captured_bridge.append(self)

    monkeypatch.setattr(rb.ResearchDataBridge, "__init__", _capture_bridge_init)

    orig_quick_check = aec.AlphaEngineSearchCache.quick_check_sync

    def _slow_quick_check(self_cache):
        order.append("quick_check_sync")
        qc_started.set()
        qc_release.wait(timeout=5.0)
        return orig_quick_check(self_cache)

    qc_stub = create_autospec(aec.AlphaEngineSearchCache.quick_check_sync, side_effect=_slow_quick_check)
    monkeypatch.setattr(aec.AlphaEngineSearchCache, "quick_check_sync", qc_stub)

    async def _fast_ensure_init(self):
        self.server_version = "1.5.0"
        return {"serverInfo": {"version": "1.5.0"}}

    async def _fast_recover_host(self):
        return {"confirmed": True}

    async def _fast_probe(self):
        return {"ok": True, "available": False}

    monkeypatch.setattr(
        rb.ResearchDataBridge,
        "ensure_initialized",
        create_autospec(rb.ResearchDataBridge.ensure_initialized, side_effect=_fast_ensure_init),
    )
    monkeypatch.setattr(
        rb.ResearchDataBridge,
        "recover_host_runner_state_on_startup",
        create_autospec(rb.ResearchDataBridge.recover_host_runner_state_on_startup, side_effect=_fast_recover_host),
    )
    monkeypatch.setattr(
        rb.ResearchDataBridge,
        "probe_xreach_version",
        create_autospec(rb.ResearchDataBridge.probe_xreach_version, side_effect=_fast_probe),
    )
    monkeypatch.setattr(
        rb.ResearchDataBridge,
        "probe_tmeet_version",
        create_autospec(rb.ResearchDataBridge.probe_tmeet_version, side_effect=_fast_probe),
    )

    class _FakeServer:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def serve_forever(self):
            await stop_server.wait()

    async def _fake_start_server(client_cb, host=None, port=None, **_kw):
        order.append("start_server")
        captured_handler.append(client_cb)
        server_started.set()
        return _FakeServer()

    monkeypatch.setattr(
        asyncio,
        "start_server",
        create_autospec(asyncio.start_server, side_effect=_fake_start_server),
    )

    with caplog.at_level(logging.INFO, logger="researchdata_bridge"):
        main_task = asyncio.create_task(rb.main())
        try:
            # Listening begins even though quick_check_sync is blocked on qc_release
            await asyncio.wait_for(server_started.wait(), timeout=5.0)
            assert await asyncio.to_thread(qc_started.wait, 5.0) is True
            assert order == ["start_server", "quick_check_sync"]
            assert qc_stub.call_count == 1

            # Healthz responds immediately while slow quick_check is still running
            header_running, body_running = await _fetch_healthz(captured_handler[0])
            assert header_running.startswith("HTTP/1.1 200 OK")
            assert body_running["ok"] is True
            assert body_running["alphaengine"]["quick_check_status"] == "running"
            assert body_running["alphaengine"]["cache_available"] is True
            assert body_running["alphaengine"]["cache_bypass"] is False

            # Release background quick_check and verify completion
            qc_release.set()
            bg_thread = captured_bridge[0]._alphaengine_quick_check_thread
            assert bg_thread is not None
            await asyncio.to_thread(bg_thread.join, 5.0)
            assert not bg_thread.is_alive()

            header_ok, body_ok = await _fetch_healthz(captured_handler[0])
            assert header_ok.startswith("HTTP/1.1 200 OK")
            assert body_ok["alphaengine"]["quick_check_status"] == "ok"
            assert body_ok["alphaengine"]["quick_check_error"] is None
            assert body_ok["alphaengine"]["cache_available"] is True
            assert body_ok["alphaengine"]["cache_bypass"] is False
        finally:
            qc_release.set()
            stop_server.set()
            await asyncio.wait_for(main_task, timeout=5.0)

    msgs = [r.getMessage() for r in caplog.records]
    assert any("Startup step alphaengine_wal_recover_and_check completed in " in m for m in msgs)
    assert any("Startup step alphaengine_quick_check completed in " in m for m in msgs)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["bad_result", "exception"])
async def test_background_quick_check_failure_marks_cache_unavailable_healthz_and_bypasses_to_upstream(
    failure_mode: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When background quick_check detects corruption or raises an error:
    - ERROR log is emitted;
    - bridge keeps serving (does not stop or enter standby);
    - AlphaEngine cache is marked unavailable in /healthz;
    - search and document requests bypass cache read/write and go directly to upstream."""
    import asyncio
    import json
    import logging
    import sqlite3
    from unittest.mock import create_autospec

    import alphaengine_search_cache as aec

    cache_db = _isolate_bridge_env(monkeypatch, tmp_path)

    # Pre-seed a valid cached entry for query="NVDA" so we prove cache READ is bypassed after failure
    seed_cache = aec.AlphaEngineSearchCache(db_path=cache_db)
    seed_cache.set_lock_check(lambda: True)
    assert seed_cache.initialize_sync() is True
    plan = aec.prepare_alphaengine_search_request(
        {"route": "alphaengine", "operation": "search_library", "query": "NVDA"},
        op=aec.OP_SEARCH_LIBRARY,
        caller_user="",
        fanout=False,
    )
    seed_cache.put_sync(
        cache_key=plan.cache_key,
        base_key=plan.base_key,
        op=plan.op,
        user_scope=plan.user_scope,
        req_limit=plan.req_limit,
        result_count=1,
        has_more=False,
        payload={
            "ok": True,
            "status": "ok",
            "data": {
                "isError": False,
                "structuredContent": {
                    "results": [{"doc_id": "stale-cached-doc", "title": "Cached NVDA"}],
                    "returned": 1,
                    "has_more": False,
                },
            },
        },
        date_to=plan.date_to,
    )

    if failure_mode == "bad_result":
        qc_stub = create_autospec(
            aec.AlphaEngineSearchCache.quick_check_sync,
            return_value={
                "ok": False,
                "quick_check": "*** in database main *** page 3 is malformed",
                "quick_check_ms": 12,
            },
        )
    else:
        qc_stub = create_autospec(
            aec.AlphaEngineSearchCache.quick_check_sync,
            side_effect=sqlite3.DatabaseError("database disk image is malformed"),
        )
    monkeypatch.setattr(aec.AlphaEngineSearchCache, "quick_check_sync", qc_stub)

    server_started = asyncio.Event()
    stop_server = asyncio.Event()
    captured_handler: list = []
    captured_bridge: list = []

    orig_init = rb.ResearchDataBridge.__init__

    def _capture_bridge_init(self, cfg):
        cfg.data_tasks_data_root = tmp_path / "openclaw-data"  # not the repo root every worker shares
        orig_init(self, cfg)
        captured_bridge.append(self)

    monkeypatch.setattr(rb.ResearchDataBridge, "__init__", _capture_bridge_init)

    async def _fast_ensure_init(self):
        self.server_version = "1.5.0"
        return {"serverInfo": {"version": "1.5.0"}}

    async def _fast_recover_host(self):
        return {"confirmed": True}

    async def _fast_probe(self):
        return {"ok": True, "available": False}

    monkeypatch.setattr(
        rb.ResearchDataBridge,
        "ensure_initialized",
        create_autospec(rb.ResearchDataBridge.ensure_initialized, side_effect=_fast_ensure_init),
    )
    monkeypatch.setattr(
        rb.ResearchDataBridge,
        "recover_host_runner_state_on_startup",
        create_autospec(rb.ResearchDataBridge.recover_host_runner_state_on_startup, side_effect=_fast_recover_host),
    )
    monkeypatch.setattr(
        rb.ResearchDataBridge,
        "probe_xreach_version",
        create_autospec(rb.ResearchDataBridge.probe_xreach_version, side_effect=_fast_probe),
    )
    monkeypatch.setattr(
        rb.ResearchDataBridge,
        "probe_tmeet_version",
        create_autospec(rb.ResearchDataBridge.probe_tmeet_version, side_effect=_fast_probe),
    )

    class _FakeServer:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def serve_forever(self):
            await stop_server.wait()

    async def _fake_start_server(client_cb, host=None, port=None, **_kw):
        captured_handler.append(client_cb)
        server_started.set()
        return _FakeServer()

    monkeypatch.setattr(
        asyncio,
        "start_server",
        create_autospec(asyncio.start_server, side_effect=_fake_start_server),
    )

    with caplog.at_level(logging.INFO, logger="researchdata_bridge"):
        main_task = asyncio.create_task(rb.main())
        try:
            await asyncio.wait_for(server_started.wait(), timeout=5.0)
            bridge = captured_bridge[0]
            bg_thread = bridge._alphaengine_quick_check_thread
            assert bg_thread is not None
            await asyncio.to_thread(bg_thread.join, 5.0)
            assert not bg_thread.is_alive()

            # /healthz stays 200 OK and reports AlphaEngine cache unavailable + failed quick_check
            header, body = await _fetch_healthz(captured_handler[0])
            assert header.startswith("HTTP/1.1 200 OK")
            assert body["ok"] is True
            ae_status = body["alphaengine"]
            assert ae_status["cache_available"] is False
            assert ae_status["cache_bypass"] is True
            assert ae_status["quick_check_status"] == "failed"
            assert ae_status["quick_check_error"]
            assert ae_status["standby"] is False

            # Stub upstream RPC and verify search + get_document bypass cache read/write and hit upstream
            upstream_calls: list[str] = []

            async def _fake_stdio_rpc(requests: list[dict], timeout_s: float = 30.0) -> list[dict]:
                req = requests[0]
                args = req["params"]["arguments"]
                op = str(args.get("operation") or "search_library")
                upstream_calls.append(op)
                if op == "get_document":
                    payload = {
                        "ok": True,
                        "status": "ok",
                        "data": {
                            "isError": False,
                            "structuredContent": {
                                "metadata": {"doc_id": "upstream-fresh-doc", "title": "Fresh NVDA"},
                                "text": "Upstream doc text",
                                "returned_chars": 17,
                            },
                        },
                    }
                else:
                    payload = {
                        "ok": True,
                        "status": "ok",
                        "data": {
                            "isError": False,
                            "structuredContent": {
                                "results": [{"doc_id": "upstream-fresh-doc", "title": "Fresh NVDA"}],
                                "returned": 1,
                                "has_more": False,
                            },
                        },
                    }
                return [
                    {
                        "jsonrpc": "2.0",
                        "id": req["id"],
                        "result": {
                            "isError": False,
                            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                            "structuredContent": payload,
                        },
                    }
                ]

            monkeypatch.setattr(
                bridge,
                "_run_stdio_rpc",
                create_autospec(bridge._run_stdio_rpc, side_effect=_fake_stdio_rpc),
            )
            cache = bridge._get_alphaengine_search_cache()
            get_spy = create_autospec(cache.get, side_effect=AssertionError("cache.get must be bypassed"))
            put_spy = create_autospec(cache.put, side_effect=AssertionError("cache.put must be bypassed"))
            monkeypatch.setattr(cache, "get", get_spy)
            monkeypatch.setattr(cache, "put", put_spy)

            resp_s = await bridge.handle_tools_call(
                f"r2-qc-fail-search-{failure_mode}",
                {
                    "name": "research",
                    "arguments": {
                        "route": "alphaengine",
                        "operation": "search_library",
                        "query": "NVDA",
                    },
                },
            )
            sc_s = resp_s["result"]["structuredContent"]
            assert sc_s["ok"] is True
            assert sc_s["_bridge_cache"]["status"] == "bypass"
            assert sc_s["data"]["structuredContent"]["results"][0]["doc_id"] == "upstream-fresh-doc"
            assert get_spy.call_count == 0
            assert put_spy.call_count == 0

            resp_d = await bridge.handle_tools_call(
                f"r2-qc-fail-doc-{failure_mode}",
                {
                    "name": "research",
                    "arguments": {
                        "route": "alphaengine",
                        "operation": "get_document",
                        "params": {"doc_id": "upstream-fresh-doc"},
                    },
                },
            )
            sc_d = resp_d["result"]["structuredContent"]
            assert sc_d["ok"] is True
            assert upstream_calls == ["search_library", "get_document"]
        finally:
            stop_server.set()
            await asyncio.wait_for(main_task, timeout=5.0)

    error_recs = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("quick_check" in r.getMessage() and "unavailable" in r.getMessage() for r in error_recs), (
        f"Expected ERROR log for background quick_check failure, got: {[r.getMessage() for r in error_recs]}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("qc_outcome", ["ok", "failed"])
async def test_startup_valid_handoff_receipt_runs_background_quick_check_and_marks_unavailable_on_failure(
    qc_outcome: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With a valid handoff receipt, startup skips synchronous pre-listen WAL recovery,
    consumes the receipt, and still runs quick_check in the background after listening;
    when that background quick_check fails, cache is marked unavailable in /healthz and
    requests bypass cache to upstream."""
    import asyncio
    import json
    import logging
    import threading
    from unittest.mock import create_autospec

    import alphaengine_lock as ae_lock
    import alphaengine_search_cache as aec

    cache_db = _isolate_bridge_env(monkeypatch, tmp_path)
    ownership_file = tmp_path / "handoff-journal.json"
    monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(ownership_file))

    op_id = f"op-r4-valid-receipt-{qc_outcome}"
    ae_lock.set_alphaengine_target_owner(
        ae_lock.OWNER_LEGACY_BRIDGE,
        ownership_file=ownership_file,
        extra_fields={"operation_id": op_id},
    )
    ae_lock.write_handoff_receipt_atomic(
        cache_db,
        {
            "operation_id": op_id,
            "holder": ae_lock.OWNER_RESEARCH_HOST,
            "sealed": True,
            "consumed": False,
            "wal_checkpoint_busy": 0,
        },
    )

    wal_spy = create_autospec(
        aec.AlphaEngineSearchCache.wal_recover_and_check_sync,
        side_effect=AssertionError("valid receipt must skip pre-listen WAL recovery"),
    )
    monkeypatch.setattr(aec.AlphaEngineSearchCache, "wal_recover_and_check_sync", wal_spy)

    order: list[str] = []
    qc_started = threading.Event()
    qc_release = threading.Event()
    orig_quick_check = aec.AlphaEngineSearchCache.quick_check_sync

    def _controlled_quick_check(self_cache):
        order.append("quick_check_sync")
        qc_started.set()
        qc_release.wait(timeout=5.0)
        if qc_outcome == "ok":
            return orig_quick_check(self_cache)
        return {
            "ok": False,
            "quick_check": "*** in database main *** page 3 is malformed",
            "quick_check_ms": 7,
        }

    qc_stub = create_autospec(orig_quick_check, side_effect=_controlled_quick_check)
    monkeypatch.setattr(aec.AlphaEngineSearchCache, "quick_check_sync", qc_stub)

    server_started = asyncio.Event()
    stop_server = asyncio.Event()
    captured_handler: list = []
    captured_bridge: list = []

    orig_init = rb.ResearchDataBridge.__init__

    def _capture_bridge_init(self, cfg):
        cfg.data_tasks_data_root = tmp_path / "openclaw-data"  # not the repo root every worker shares
        orig_init(self, cfg)
        captured_bridge.append(self)

    monkeypatch.setattr(rb.ResearchDataBridge, "__init__", _capture_bridge_init)

    async def _fast_ensure_init(self):
        self.server_version = "1.5.0"
        return {"serverInfo": {"version": "1.5.0"}}

    async def _fast_recover_host(self):
        return {"confirmed": True}

    async def _fast_probe(self):
        return {"ok": True, "available": False}

    monkeypatch.setattr(
        rb.ResearchDataBridge,
        "ensure_initialized",
        create_autospec(rb.ResearchDataBridge.ensure_initialized, side_effect=_fast_ensure_init),
    )
    monkeypatch.setattr(
        rb.ResearchDataBridge,
        "recover_host_runner_state_on_startup",
        create_autospec(rb.ResearchDataBridge.recover_host_runner_state_on_startup, side_effect=_fast_recover_host),
    )
    monkeypatch.setattr(
        rb.ResearchDataBridge,
        "probe_xreach_version",
        create_autospec(rb.ResearchDataBridge.probe_xreach_version, side_effect=_fast_probe),
    )
    monkeypatch.setattr(
        rb.ResearchDataBridge,
        "probe_tmeet_version",
        create_autospec(rb.ResearchDataBridge.probe_tmeet_version, side_effect=_fast_probe),
    )

    class _FakeServer:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def serve_forever(self):
            await stop_server.wait()

    async def _fake_start_server(client_cb, host=None, port=None, **_kw):
        order.append("start_server")
        captured_handler.append(client_cb)
        server_started.set()
        return _FakeServer()

    monkeypatch.setattr(
        asyncio,
        "start_server",
        create_autospec(asyncio.start_server, side_effect=_fake_start_server),
    )

    with caplog.at_level(logging.INFO, logger="researchdata_bridge"):
        main_task = asyncio.create_task(rb.main())
        try:
            await asyncio.wait_for(server_started.wait(), timeout=5.0)
            assert await asyncio.to_thread(qc_started.wait, 5.0) is True
            assert order == ["start_server", "quick_check_sync"]
            assert wal_spy.call_count == 0

            consumed_disk = ae_lock.read_handoff_receipt(cache_db)
            assert isinstance(consumed_disk, dict) and consumed_disk.get("consumed") is True

            header_running, body_running = await _fetch_healthz(captured_handler[0])
            assert header_running.startswith("HTTP/1.1 200 OK")
            assert body_running["alphaengine"]["quick_check_status"] == "running"

            qc_release.set()
            bridge = captured_bridge[0]
            bg_thread = bridge._alphaengine_quick_check_thread
            assert bg_thread is not None
            await asyncio.to_thread(bg_thread.join, 5.0)
            assert not bg_thread.is_alive()
            assert qc_stub.call_count == 1

            header_done, body_done = await _fetch_healthz(captured_handler[0])
            assert header_done.startswith("HTTP/1.1 200 OK")
            ae_status = body_done["alphaengine"]
            assert ae_status["standby"] is False

            if qc_outcome == "ok":
                assert ae_status["quick_check_status"] == "ok"
                assert ae_status["quick_check_error"] is None
                assert ae_status["cache_available"] is True
                assert ae_status["cache_bypass"] is False
            else:
                assert ae_status["quick_check_status"] == "failed"
                assert ae_status["quick_check_error"]
                assert ae_status["cache_available"] is False
                assert ae_status["cache_bypass"] is True

                async def _fake_stdio_rpc(requests: list[dict], timeout_s: float = 30.0) -> list[dict]:
                    req = requests[0]
                    payload = {
                        "ok": True,
                        "status": "ok",
                        "data": {
                            "isError": False,
                            "structuredContent": {
                                "results": [{"doc_id": "upstream-r4-doc", "title": "Upstream"}],
                                "returned": 1,
                                "has_more": False,
                            },
                        },
                    }
                    return [
                        {
                            "jsonrpc": "2.0",
                            "id": req["id"],
                            "result": {
                                "isError": False,
                                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                                "structuredContent": payload,
                            },
                        }
                    ]

                monkeypatch.setattr(
                    bridge,
                    "_run_stdio_rpc",
                    create_autospec(bridge._run_stdio_rpc, side_effect=_fake_stdio_rpc),
                )
                cache = bridge._get_alphaengine_search_cache()
                get_spy = create_autospec(cache.get, side_effect=AssertionError("cache.get must be bypassed"))
                put_spy = create_autospec(cache.put, side_effect=AssertionError("cache.put must be bypassed"))
                monkeypatch.setattr(cache, "get", get_spy)
                monkeypatch.setattr(cache, "put", put_spy)

                resp = await bridge.handle_tools_call(
                    "r4-receipt-qc-fail-search",
                    {
                        "name": "research",
                        "arguments": {
                            "route": "alphaengine",
                            "operation": "search_library",
                            "query": "NVDA",
                        },
                    },
                )
                sc = resp["result"]["structuredContent"]
                assert sc["ok"] is True
                assert sc["_bridge_cache"]["status"] == "bypass"
                assert sc["data"]["structuredContent"]["results"][0]["doc_id"] == "upstream-r4-doc"
                assert get_spy.call_count == 0
                assert put_spy.call_count == 0
        finally:
            qc_release.set()
            stop_server.set()
            await asyncio.wait_for(main_task, timeout=5.0)

    if qc_outcome == "failed":
        error_recs = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert any("quick_check" in r.getMessage() and "unavailable" in r.getMessage() for r in error_recs)


@pytest.mark.asyncio
async def test_prepare_handoff_joins_running_quick_check_before_wal_checkpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """prepare-handoff waits for an in-flight background quick_check thread to close
    its WAL read snapshot before running wal_checkpoint(TRUNCATE), avoiding spurious
    busy=1 409s, respects the handoff timeout, and still issues a receipt after
    quick_check exits (the receiver runs its own post-listen background quick_check)."""
    import asyncio
    import sqlite3
    import threading
    from unittest.mock import create_autospec

    import alphaengine_lock as ae_lock
    import alphaengine_search_cache as aec

    cache_db = _isolate_bridge_env(monkeypatch, tmp_path)

    # Case 1: quick_check pins a real WAL read snapshot while a write occurs;
    # prepare-handoff joins it first so wal_checkpoint(TRUNCATE) succeeds with busy == 0.
    qc_started = threading.Event()
    qc_release = threading.Event()
    orig_quick_check = aec.AlphaEngineSearchCache.quick_check_sync

    def _pinned_reader_quick_check(self_cache):
        conn = sqlite3.connect(str(self_cache.db_path), timeout=2.0, isolation_level=None)
        try:
            conn.execute("PRAGMA query_only=ON;")
            conn.execute("BEGIN")
            conn.execute("SELECT COUNT(*) FROM ae_daily_usage").fetchone()
            qc_started.set()
            qc_release.wait(timeout=5.0)
            conn.execute("ROLLBACK")
        finally:
            conn.close()
        return orig_quick_check(self_cache)

    monkeypatch.setattr(
        aec.AlphaEngineSearchCache,
        "quick_check_sync",
        create_autospec(
            aec.AlphaEngineSearchCache.quick_check_sync,
            side_effect=_pinned_reader_quick_check,
        ),
    )

    bridge = rb.ResearchDataBridge(rb.BridgeConfig())
    bg_thread = None
    try:
        assert bridge.initialize_alphaengine_on_startup()["ok"] is True
        cache = bridge._get_alphaengine_search_cache()
        cache.record_doc_read_and_publish_sync("doc-r3-1", 100, bridge.cfg.usage_file)

        bg_thread = bridge.start_alphaengine_background_quick_check()
        assert bg_thread is not None
        assert await asyncio.to_thread(qc_started.wait, 5.0) is True

        # Write a new WAL frame while quick_check holds an older WAL snapshot
        cache.record_doc_read_and_publish_sync("doc-r3-2", 200, bridge.cfg.usage_file)

        handoff_task = asyncio.create_task(
            bridge.handle_alphaengine_prepare_handoff(
                "POST", {"operation_id": "op-r3-join-ok", "timeout_s": 5.0}
            )
        )
        await asyncio.sleep(0.08)
        assert not handoff_task.done(), "prepare-handoff must wait for running quick_check"

        qc_release.set()
        code, body = await asyncio.wait_for(handoff_task, timeout=5.0)
        assert code == 200
        assert body["ok"] is True
        assert body["handoff_ready"] is True
        assert body["wal_checkpoint_busy"] == 0
        assert ae_lock.is_handoff_receipt_valid(
            ae_lock.read_handoff_receipt(cache_db),
            expected_operation_id="op-r3-join-ok",
        )
    finally:
        qc_release.set()
        if bg_thread is not None:
            await asyncio.to_thread(bg_thread.join, 5.0)
        bridge.release_alphaengine_owner_lock()

    # Case 2: quick_check outlasts handoff timeout -> 503 drain_timeout, no receipt
    # Case 3: once quick_check finishes (even with failure), retry joins and issues receipt normally
    qc2_started = threading.Event()
    qc2_release = threading.Event()

    def _slow_failing_quick_check(_self_cache):
        qc2_started.set()
        qc2_release.wait(timeout=5.0)
        return {"ok": False, "quick_check": "malformed page", "quick_check_ms": 5}

    monkeypatch.setattr(
        aec.AlphaEngineSearchCache,
        "quick_check_sync",
        create_autospec(
            orig_quick_check,
            side_effect=_slow_failing_quick_check,
        ),
    )

    bridge2 = rb.ResearchDataBridge(rb.BridgeConfig())
    bg2 = None
    try:
        assert bridge2.initialize_alphaengine_on_startup()["ok"] is True
        bg2 = bridge2.start_alphaengine_background_quick_check()
        assert bg2 is not None
        assert await asyncio.to_thread(qc2_started.wait, 5.0) is True

        code_to, body_to = await bridge2.handle_alphaengine_prepare_handoff(
            "POST", {"operation_id": "op-r3-join-timeout", "timeout_s": 0.1}
        )
        assert code_to == 503
        assert body_to["error_code"] == "prepare_handoff_drain_timeout"
        assert body_to["quick_check_running"] is True
        assert body_to["handoff_ready"] is False
        assert not ae_lock.is_handoff_receipt_valid(
            ae_lock.read_handoff_receipt(cache_db),
            expected_operation_id="op-r3-join-timeout",
        )

        # Retry while quick_check is finishing with failure -> joins and issues receipt normally
        retry_task = asyncio.create_task(
            bridge2.handle_alphaengine_prepare_handoff(
                "POST", {"operation_id": "op-r4-join-after-fail", "timeout_s": 5.0}
            )
        )
        await asyncio.sleep(0.05)
        qc2_release.set()
        code_retry, body_retry = await asyncio.wait_for(retry_task, timeout=5.0)
        assert code_retry == 200
        assert body_retry["ok"] is True
        assert body_retry["handoff_ready"] is True
        assert body_retry["wal_checkpoint_busy"] == 0
        assert ae_lock.is_handoff_receipt_valid(
            ae_lock.read_handoff_receipt(cache_db),
            expected_operation_id="op-r4-join-after-fail",
        )
    finally:
        qc2_release.set()
        if bg2 is not None:
            await asyncio.to_thread(bg2.join, 5.0)
        bridge2.release_alphaengine_owner_lock()


@pytest.mark.asyncio
async def test_healthz_cache_available_reflects_standby_recovery_sealed_and_check_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/healthz alphaengine.cache_available is False on standby, recovery failure,
    quick_check failure, and sealed cache, and True only when locally usable."""
    import alphaengine_lock as ae_lock

    _isolate_bridge_env(monkeypatch, tmp_path)
    ownership_file = tmp_path / "handoff-journal.json"
    monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(ownership_file))

    # 1. Standby after cutover to research_host -> cache_available is False
    ae_lock.set_alphaengine_target_owner(
        ae_lock.OWNER_RESEARCH_HOST,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-r3-standby"},
    )
    standby_bridge = rb.ResearchDataBridge(rb.BridgeConfig())
    standby_res = standby_bridge.initialize_alphaengine_on_startup()
    assert standby_res["standby"] is True
    standby_snap = standby_bridge.alphaengine_status_snapshot()
    assert standby_snap["standby"] is True
    assert standby_snap["owner_lock_held"] is False
    assert standby_snap["cache_available"] is False

    # 2. Active owner -> True; sealed -> False; recovery_failed -> False;
    # quick_check failed -> False; released/standby -> False
    ae_lock.set_alphaengine_target_owner(
        ae_lock.OWNER_LEGACY_BRIDGE,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-r3-active"},
    )
    active_bridge = rb.ResearchDataBridge(rb.BridgeConfig())
    try:
        assert active_bridge.initialize_alphaengine_on_startup()["ok"] is True
        assert active_bridge.alphaengine_status_snapshot()["cache_available"] is True

        # Sealed cache after prepare-handoff
        code, _ = await active_bridge.handle_alphaengine_prepare_handoff(
            "POST", {"operation_id": "op-r3-seal", "timeout_s": 5.0}
        )
        assert code == 200
        sealed_snap = active_bridge.alphaengine_status_snapshot()
        assert sealed_snap["sealed"] is True
        assert sealed_snap["cache_available"] is False

        # Unseal and test recovery_failed
        active_bridge._get_alphaengine_search_cache()._sealed = False
        active_bridge._alphaengine_recovery_failed = True
        assert active_bridge.alphaengine_status_snapshot()["cache_available"] is False
        active_bridge._alphaengine_recovery_failed = False

        # Quick check failure
        active_bridge._mark_alphaengine_cache_unavailable("corrupt page")
        assert active_bridge.alphaengine_status_snapshot()["cache_available"] is False
    finally:
        active_bridge.release_alphaengine_owner_lock()
    assert active_bridge.alphaengine_status_snapshot()["cache_available"] is False


def test_host_runner_startup_timeout_removed_from_bridge_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 3 removed the r1 60s startup timeout wrapper around host runner recovery."""
    _isolate_bridge_env(monkeypatch, tmp_path)
    cfg = rb.BridgeConfig()
    assert not hasattr(cfg, "startup_host_runner_timeout_s")
    assert not hasattr(rb, "_DEFAULT_STARTUP_HOST_RUNNER_TIMEOUT_S")
