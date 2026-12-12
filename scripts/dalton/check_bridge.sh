#!/usr/bin/env bash
# End-to-end verification of the host-side Dalton researchdata bridge + research-host connectors
# Driven uniformly by `resolve_connector_cutover_state()` (supports `b3b_steady`,
# `b4_forwarding`, and `b4_discord_only`). Never echoes tokens.
set -euo pipefail

MODE_OVERRIDE=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --mode)
            MODE_OVERRIDE="${2:-}"
            shift 2
            ;;
        --mode=*)
            MODE_OVERRIDE="${1#--mode=}"
            shift
            ;;
        -h|--help)
            echo "Usage: check_bridge.sh [--mode full|forward-migrated|discord-only]"
            exit 0
            ;;
        *)
            echo "ERROR: unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

ENV_FILE="${DALTON_BRIDGE_ENV_FILE:-${HOME}/.config/dalton/researchdata-bridge.env}"
# The legacy bridge env file is only required while com.dalton.researchdata-bridge is loaded in launchd.
if [[ ! -f "${ENV_FILE}" ]] && launchctl print "gui/$(id -u)/com.dalton.researchdata-bridge" >/dev/null 2>&1; then
    echo "ERROR: ${ENV_FILE} not found; run scripts/dalton/install_bridge.sh first." >&2
    exit 1
fi

HOST_ENV_FILE="${DALTON_RESEARCH_HOST_ENV_FILE:-${HOME}/.config/dalton/research-host.env}"

PYTHON_BIN="${DALTON_OCW_PYTHON:-/opt/homebrew/bin/python3}"
if [[ ! -x "${PYTHON_BIN}" ]]; then
    PYTHON_BIN="$(command -v python3)"
fi

"${PYTHON_BIN}" - "${ENV_FILE}" "${HOST_ENV_FILE}" "${REPO_ROOT}" "${MODE_OVERRIDE}" <<'PY'
import json
import os
import secrets
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

env_file = Path(sys.argv[1])
host_env_file = Path(sys.argv[2])
repo_root = Path(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3] else Path.cwd()
mode_override = (sys.argv[4] if len(sys.argv) > 4 else "").strip().lower().replace("-", "_")

if str(repo_root) not in sys.path:
    sys.path.insert(0, str(repo_root))


from scripts.dalton.research_runtime.legacy_shared import (  # noqa: E402
    normalize_research_host_url as _normalize_research_host_url,
)
from src.dalton.capabilities import (  # noqa: E402
    ConnectorCutoverState,
    load_deployment_capability_env,
    resolve_connector_cutover_state,
)
from src.dalton.profile import DeploymentProfile  # noqa: E402

# Reuse the runtime shared dotenv parser & canonical control-key precedence:
# process env > shared repo .env > private service env files (which NEVER override control keys).
repo_env_path = repo_root / ".env"
merged_env = load_deployment_capability_env(
    repo_env_file=repo_env_path,
    service_env_file=env_file,
    environ=dict(os.environ),
)
if host_env_file.is_file():
    host_merged = load_deployment_capability_env(
        repo_env_file=repo_env_path,
        service_env_file=host_env_file,
        environ=dict(os.environ),
    )
    for hk, hv in host_merged.items():
        merged_env.setdefault(hk, hv)
merged_env.setdefault("APP_ENV", "dalton")

if mode_override:
    if mode_override == "full":
        merged_env["DALTON_BATCH4_CONNECTORS_ENABLED"] = "false"
        merged_env["DALTON_BRIDGE_MCP_MODE"] = "full"
    elif mode_override == "forward_migrated":
        merged_env["DALTON_BATCH4_CONNECTORS_ENABLED"] = "true"
        merged_env["DALTON_BRIDGE_MCP_MODE"] = "forward_migrated"
    elif mode_override == "discord_only":
        merged_env["DALTON_BATCH4_CONNECTORS_ENABLED"] = "true"
        merged_env["DALTON_BRIDGE_MCP_MODE"] = "discord_only"
    else:
        raise SystemExit(f"ERROR: unsupported --mode {mode_override!r} (expected full|forward-migrated|discord-only)")

cutover_state = resolve_connector_cutover_state(
    profile=DeploymentProfile.EVERFLOW,
    environ=merged_env,
)
if cutover_state is ConnectorCutoverState.CUTOVER_MODE_CONFLICT:
    raise SystemExit(
        "ERROR: conflicting cutover configuration "
        "(DALTON_BATCH4_CONNECTORS_ENABLED vs DALTON_BRIDGE_MCP_MODE -> cutover_mode_conflict)"
    )



def _launchd_loaded(label: str) -> bool:
    try:
        return (
            subprocess.run(
                ["launchctl", "print", f"gui/{os.getuid()}/{label}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5,
            ).returncode
            == 0
        )
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return False


_B4_STATES = (ConnectorCutoverState.B4_FORWARDING, ConnectorCutoverState.B4_DISCORD_ONLY)
# Legacy bridge (:8960) checks run only while com.dalton.researchdata-bridge is loaded in launchd.
bridge_loaded = _launchd_loaded("com.dalton.researchdata-bridge")
if not bridge_loaded and cutover_state not in _B4_STATES:
    raise SystemExit(
        f"ERROR: com.dalton.researchdata-bridge is not loaded in launchd, but state={cutover_state.value} "
        "still serves research routes from it"
    )

token = merged_env.get("DALTON_BRIDGE_TOKEN", "")
if bridge_loaded and not token:
    raise SystemExit("ERROR: DALTON_BRIDGE_TOKEN missing in env file")

research_host_url = (
    _normalize_research_host_url(merged_env.get("DALTON_RESEARCH_HOST_URL") or "")
    or "http://127.0.0.1:8951"
).rstrip("/")
research_host_token = (
    merged_env.get("DALTON_RESEARCH_HOST_TOKEN")
    or token
)

base_url = mcp_url = ""
if bridge_loaded:
    host = merged_env.get("DALTON_BRIDGE_HOST", "127.0.0.1")
    port = int(merged_env.get("DALTON_BRIDGE_PORT", "8960"))
    base_url = f"http://{host}:{port}"
    mcp_url = f"{base_url}/mcp/{token}"

# 0a. Legacy bridge /healthz check
if bridge_loaded:
    with urllib.request.urlopen(f"{base_url}/healthz", timeout=10) as resp:
        health = json.loads(resp.read().decode("utf-8"))
    assert health.get("ok") is True, f"bridge healthz failed: {health}"
    print(
        f"[0a] GET {base_url}/healthz OK: state={cutover_state.value} "
        f"server_version={health.get('server_version')} mcp_mode={health.get('mcp_mode')}"
    )
else:
    print(
        f"[0a] com.dalton.researchdata-bridge is not loaded in launchd; "
        f"skipping legacy bridge checks (state={cutover_state.value})"
    )

if cutover_state in _B4_STATES:
    if bridge_loaded:
        expected_mode = (
            "discord_only"
            if cutover_state is ConnectorCutoverState.B4_DISCORD_ONLY
            else "forward_migrated"
        )
        actual_mode = str(health.get("mcp_mode") or "").strip().lower()
        if actual_mode:
            assert actual_mode == expected_mode, (
                f"Expected bridge mcp_mode={expected_mode!r}, got {actual_mode!r}"
            )
    with urllib.request.urlopen(f"{research_host_url}/healthz", timeout=10) as rh_resp:
        rh_health = json.loads(rh_resp.read().decode("utf-8"))
    assert rh_health.get("ok") is True, f"research-host healthz failed: {rh_health}"
    assert rh_health.get("draining") is not True, f"research-host is draining: {rh_health}"
    print(f"[0a-host] GET {research_host_url}/healthz OK: draining={rh_health.get('draining')}")

# 0a-daemon. Optional host-task-daemon (:8952) /healthz check when loaded in launchd
_htd_loaded = _launchd_loaded("com.dalton.host-task-daemon")

if _htd_loaded:
    _daemon_port = int(merged_env.get("DALTON_HOST_TASK_DAEMON_PORT") or "8952")
    _daemon_url = f"http://127.0.0.1:{_daemon_port}"
    with urllib.request.urlopen(f"{_daemon_url}/healthz", timeout=10) as htd_resp:
        htd_health = json.loads(htd_resp.read().decode("utf-8"))
    assert isinstance(htd_health, dict), f"host-task-daemon healthz invalid: {htd_health}"
    assert htd_health.get("ok") is True, f"host-task-daemon healthz ok!=true: {htd_health}"
    assert htd_health.get("owner_lock_held") is True, (
        f"host-task-daemon healthz owner_lock_held!=true: {htd_health}"
    )
    assert htd_health.get("draining") is False, (
        f"host-task-daemon healthz draining!=false: {htd_health}"
    )
    assert htd_health.get("fence_lost") is False, (
        f"host-task-daemon healthz fence_lost!=false: {htd_health}"
    )
    print(
        f"[0a-daemon] GET {_daemon_url}/healthz OK: "
        f"owner_lock_held={htd_health.get('owner_lock_held')} "
        f"draining={htd_health.get('draining')} "
        f"fence_lost={htd_health.get('fence_lost')} "
        f"active_runs={htd_health.get('active_runs')}"
    )
else:
    print(
        "[0a-daemon] com.dalton.host-task-daemon is not loaded in launchd; "
        "skipping host-task-daemon /healthz check"
    )

if bridge_loaded:
    # 0b. Bad token -> 401 (matches researchdata_bridge.py _is_valid_mcp_token rejection)
    bad_req = urllib.request.Request(
        f"{base_url}/mcp/invalid-token-probe",
        data=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        urllib.request.urlopen(bad_req, timeout=5)
        raise AssertionError("Expected HTTP 401 for bad token, got 200")
    except urllib.error.HTTPError as e:
        assert e.code == 401, f"Expected 401 for bad token, got {e.code}"
    print("[0b] Bad token probe returned HTTP 401 as expected")


def _build_ingest_preview_payload(kind: str) -> bytes:
    nonce = secrets.token_hex(8)
    if kind == "wiki":
        payload = {
            "target_type": "company",
            "target": "ops-probe",
            "content_type": "note",
            "date": "2026-01-01",
            "content": f"Dalton check_bridge wiki preview probe (dry_run only, nonce={nonce}).",
            "dry_run": True,
        }
    else:
        payload = {
            "institution": "DaltonOpsProbe",
            "title": "Controlled Ops Preview Probe",
            "date": "2026-01-01",
            "content": f"Dalton check_bridge sales-note preview probe (dry_run only, nonce={nonce}).",
            "dry_run": True,
        }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _attach_ops_caller_headers(hdrs: dict, admin_token: str) -> None:
    if not admin_token:
        return
    try:
        from src.dalton.sandbox_caller_identity import sign_caller_token

        caller_tok = sign_caller_token(
            {"user": "ops:check-bridge", "tier": "admin"},
            admin_token=admin_token,
        )
        if caller_tok:
            hdrs["X-Dalton-Caller-Scope"] = "per-request"
            hdrs["X-Dalton-Caller-Token"] = caller_tok
    except Exception:
        pass


def rpc(method: str, params: dict, req_id: int = 1, *, controlled_probe: bool = False) -> dict:
    body = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}).encode("utf-8")
    hdrs = {"Content-Type": "application/json"}
    if controlled_probe:
        hdrs["X-Dalton-Ops-Controlled-Probe"] = "1"
    _bridge_admin_tok = (
        merged_env.get("DALTON_BRIDGE_ADMIN_TOKEN")
        or merged_env.get("DALTON_RESEARCH_ADMIN_TOKEN")
        or ""
    ).strip()
    _attach_ops_caller_headers(hdrs, _bridge_admin_tok)
    req = urllib.request.Request(
        mcp_url,
        data=body,
        headers=hdrs,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read().decode("utf-8"))


def host_rpc(endpoint_path: str, method: str, params: dict, req_id: int = 1) -> dict:
    body = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}).encode("utf-8")
    hdrs = {
        "Authorization": f"Bearer {research_host_token}",
        "Content-Type": "application/json",
        "X-Dalton-Ops-Controlled-Probe": "1",
    }
    _rh_admin_tok = (
        merged_env.get("DALTON_RESEARCH_ADMIN_TOKEN")
        or merged_env.get("DALTON_BRIDGE_ADMIN_TOKEN")
        or ""
    ).strip()
    _attach_ops_caller_headers(hdrs, _rh_admin_tok)
    req = urllib.request.Request(
        f"{research_host_url}{endpoint_path}",
        data=body,
        headers=hdrs,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read().decode("utf-8"))


if bridge_loaded:
    # 1. tools/list verification according to unified cutover state
    tl = rpc("tools/list", {}, 1)
    tools = {t["name"]: t for t in tl["result"]["tools"]}
    if cutover_state is ConnectorCutoverState.B4_DISCORD_ONLY:
        assert set(tools.keys()) == {"research"}, (
            f"Expected discord_only bridge tools/list to expose only ['research'], got {sorted(tools.keys())}"
        )
        research_routes = (
            tools["research"].get("inputSchema", {}).get("properties", {}).get("route", {}).get("enum")
        )
        if research_routes is not None:
            assert research_routes == ["discord-history"], (
                f"Expected discord_only research route enum=['discord-history'], got {research_routes}"
            )

        # 1a. Verify controlled Discord read-message succeeds on legacy bridge
        probe_channel = (merged_env.get("DALTON_DISCORD_PROBE_CHANNEL_ID") or "").strip()
        if not probe_channel:
            whitelist_raw = merged_env.get("DALTON_DISCORD_HISTORY_CHANNELS") or ""
            whitelist = [part.strip() for part in whitelist_raw.split(",") if part.strip()]
            probe_channel = whitelist[0] if whitelist else ""
        assert probe_channel, (
            "DALTON_DISCORD_PROBE_CHANNEL_ID or DALTON_DISCORD_HISTORY_CHANNELS is required "
            "to verify Discord message reading in b4_discord_only mode"
        )
        r_disc = rpc(
            "tools/call",
            {
                "name": "research",
                "arguments": {
                    "route": "discord-history",
                    "operation": "list_messages",
                    "channel_id": probe_channel,
                    "limit": 1,
                },
            },
            11,
        )
        assert "error" not in r_disc and r_disc.get("result", {}).get("isError") is not True, (
            f"discord-history MCP error in b4_discord_only: {r_disc}"
        )
        p_disc = json.loads(r_disc["result"]["content"][0]["text"])
        assert p_disc.get("ok") is True, (
            f"Expected discord-history list_messages ok=true in b4_discord_only, got {p_disc}"
        )

        # 1b. Confirm migrated MCP routes are rejected with `bridge_mcp_discord_only`
        for probe_id, tool_name, args_obj in (  # b3b_steady-compat (negative cutover-exit probes)
            (10, "research", {"route": "alphaengine", "operation": "search_library", "query": "probe"}),
            (12, "finance", {"route": "estimates", "operation": "consensus", "ticker": "META"}),
        ):
            rej = rpc(
                "tools/call",
                {"name": tool_name, "arguments": args_obj},
                probe_id,
            )
            rej_payload = json.loads(rej["result"]["content"][0]["text"])
            assert rej_payload.get("ok") is False and rej_payload.get("error_code") == "bridge_mcp_discord_only", (
                f"Expected bridge_mcp_discord_only rejection for {tool_name}({args_obj.get('route')}), got {rej_payload}"
            )

        # 1c. Confirm BOTH legacy ingest endpoints return HTTP 410 + `route_migrated`
        admin_token = (merged_env.get("DALTON_BRIDGE_ADMIN_TOKEN") or "").strip()
        assert admin_token, (
            "DALTON_BRIDGE_ADMIN_TOKEN is required in env to verify legacy ingest endpoints return route_migrated"
        )
        for ingest_kind, ingest_path in (("wiki", "/wiki/ingest"), ("sales-notes", "/sales-notes/ingest")):  # b3b_steady-compat (negative cutover-exit probes)
            ing_req = urllib.request.Request(
                f"{base_url}{ingest_path}",
                data=_build_ingest_preview_payload(ingest_kind),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {admin_token}",
                    "X-Dalton-Bridge-Token": admin_token,
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(ing_req, timeout=15) as ing_resp:
                    raise AssertionError(
                        f"Expected HTTP 410 route_migrated for legacy {ingest_path} in b4_discord_only, "
                        f"got HTTP {ing_resp.status}"
                    )
            except urllib.error.HTTPError as e:
                raw_err = e.read().decode("utf-8", errors="replace")
                try:
                    err_payload = json.loads(raw_err)
                except ValueError as exc:
                    raise AssertionError(
                        f"Non-JSON response from legacy {ingest_path} (HTTP {e.code}): {raw_err[:200]}"
                    ) from exc
                assert e.code == 410 and err_payload.get("ok") is False and err_payload.get("error_code") == "route_migrated", (
                    f"Expected HTTP 410 + error_code='route_migrated' for legacy {ingest_path}, "
                    f"got HTTP {e.code}: {err_payload}"
                )

        print(
            "[1/6] b4_discord_only bridge checks OK: tools/list=[research(discord-history)], "
            "discord read OK, migrated MCP routes rejected (bridge_mcp_discord_only), "
            "and legacy wiki/sales-notes ingest endpoints returned 410 route_migrated"
        )
    else:
        assert len(tools) == 6, f"Expected 6 tools in {cutover_state.value}, got {list(tools.keys())}"
        news_routes = tools["news"]["inputSchema"]["properties"]["route"]["enum"]
        comm_routes = tools["community"]["inputSchema"]["properties"]["route"]["enum"]
        allowed_comm_routes = {"xueqiu", "employee", "last30days", "x-timeline"}
        migrated_routes = {"guidepoint", "company-wiki", "sales-notes", "tmtb", "funda-ai", "all"}
        assert news_routes == [], f"Expected empty news route enum, got {news_routes}"
        unexpected_comm = [
            r for r in comm_routes if r not in allowed_comm_routes or r in migrated_routes
        ]
        assert not unexpected_comm, (
            f"Unexpected or migrated routes in community route enum: {unexpected_comm} (full={comm_routes})"
        )
        print(
            f"[1/6] tools/list OK ({cutover_state.value}): 6 tools ({', '.join(tools.keys())}); "
            f"news stripped, community routes={comm_routes}"
        )
        if cutover_state is ConnectorCutoverState.B4_FORWARDING:
            # 1a-fwd. Controlled-probe forward check on legacy bridge MCP (Batch 4 forwarded route succeeds)
            r_fwd = rpc(  # b3b_steady-compat (forward_migrated controlled probe)
                "tools/call",
                {
                    "name": "research",
                    "arguments": {"route": "alphaengine", "operation": "search_library", "query": "Meta", "limit": 1},  # b3b_steady-compat
                },
                13,
                controlled_probe=True,
            )
            assert "error" not in r_fwd and r_fwd.get("result", {}).get("isError") is not True, (
                f"forward_migrated controlled probe failed on alphaengine: {r_fwd}"
            )
            # 1b-fwd. Structured reject check on legacy bridge MCP (catalog returns route_migrated)
            r_cat = rpc(
                "tools/call",
                {"name": "catalog", "arguments": {}},
                14,
                controlled_probe=True,
            )
            cat_payload = json.loads(r_cat["result"]["content"][0]["text"])
            assert cat_payload.get("ok") is False and cat_payload.get("error_code") == "route_migrated", (
                f"Expected route_migrated for catalog in b4_forwarding, got {cat_payload}"
            )
            # 1c-fwd. Verify direct :8951/ingest/* and controlled-probe :8960/{wiki,sales-notes}/ingest forwarding (mandatory)
            rh_admin_tok = (merged_env.get("DALTON_RESEARCH_ADMIN_TOKEN") or "").strip()
            assert rh_admin_tok, (
                "DALTON_RESEARCH_ADMIN_TOKEN is required in env/research-host.env to verify direct :8951 ingest preview in b4_forwarding mode"
            )
            for ing_kind, rh_ing in (("wiki", "/ingest/wiki"), ("sales-notes", "/ingest/sales-notes")):
                req_ing = urllib.request.Request(
                    f"{research_host_url}{rh_ing}",
                    data=_build_ingest_preview_payload(ing_kind),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {rh_admin_tok}",
                        "X-Dalton-Ops-Controlled-Probe": "1",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req_ing, timeout=15) as ing_r:
                    assert ing_r.status == 200, f"Expected 200 from {rh_ing}, got {ing_r.status}"
                    ing_body = json.loads(ing_r.read().decode("utf-8"))
                    assert isinstance(ing_body, dict) and ing_body.get("ok") is True, (
                        f"Expected ok=true preview response from {rh_ing}, got {ing_body}"
                    )
                    assert ing_body.get("status") == "preview" or ing_body.get("dry_run") is True, (
                        f"Expected preview/dry_run confirmation from {rh_ing}, got {ing_body}"
                    )
            bridge_admin_tok = (merged_env.get("DALTON_BRIDGE_ADMIN_TOKEN") or "").strip()
            assert bridge_admin_tok, (
                "DALTON_BRIDGE_ADMIN_TOKEN is required in env/researchdata-bridge.env to verify forwarded :8960 ingest preview in b4_forwarding mode"
            )
            for ing_kind, legacy_ing in (("wiki", "/wiki/ingest"), ("sales-notes", "/sales-notes/ingest")):  # b3b_steady-compat (forward_migrated controlled probe)
                req_fwd_ing = urllib.request.Request(
                    f"{base_url}{legacy_ing}",
                    data=_build_ingest_preview_payload(ing_kind),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {bridge_admin_tok}",
                        "X-Dalton-Bridge-Token": bridge_admin_tok,
                        "X-Dalton-Ops-Controlled-Probe": "1",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req_fwd_ing, timeout=15) as fwd_r:
                    assert fwd_r.status == 200, f"Expected 200 from forwarded {legacy_ing}, got {fwd_r.status}"
                    fwd_body = json.loads(fwd_r.read().decode("utf-8"))
                    assert isinstance(fwd_body, dict) and fwd_body.get("ok") is True, (
                        f"Expected ok=true preview response from forwarded {legacy_ing}, got {fwd_body}"
                    )
                    assert fwd_body.get("status") == "preview" or fwd_body.get("dry_run") is True, (
                        f"Expected preview/dry_run confirmation from forwarded {legacy_ing}, got {fwd_body}"
                    )
            print(
                "[1b/6] b4_forwarding three-state & ingest checks OK: "
                "forwarded alphaengine search_library OK, catalog route_migrated, ingest direct/forward verified"
            )

# 2. dalton_company_wiki search (via dalton-research-host)
r2 = host_rpc(
    "/mcp/company-wiki",
    "tools/call",
    {
        "name": "search",
        "arguments": {
            "query": "Meta CAPEX",
            "params": {"company": "META"},
            "limit": 2,
        },
    },
    2,
)
assert "error" not in r2 and r2.get("result", {}).get("isError") is not True, f"company-wiki MCP error: {r2}"
p2 = json.loads(r2["result"]["content"][0]["text"])
s2 = p2.get("_sources") or []
assert p2.get("ok") is True and len(s2) > 0, f"dalton_company_wiki search failed: {p2.get('error')}"
print(f"[2/6] dalton_company_wiki.search OK: status={p2.get('status')} sources={len(s2)} first={s2[0]['document_id']} ({s2[0]['identity']})")

# 3. AlphaEngine search_library: research-host in Batch 4, legacy bridge in b3b_steady
if cutover_state in (ConnectorCutoverState.B4_FORWARDING, ConnectorCutoverState.B4_DISCORD_ONLY):
    r3 = host_rpc(
        "/mcp/alphaengine",
        "tools/call",
        {
            "name": "search_library",
            "arguments": {
                "query": "Meta AI",
                "params": {"companies": ["META"]},
            },
        },
        3,
    )
    assert "error" not in r3 and r3.get("result", {}).get("isError") is not True, f"alphaengine host MCP error: {r3}"
    p3 = json.loads(r3["result"]["content"][0]["text"])
    s3 = p3.get("_declared_sources") or p3.get("_sources") or []
    assert p3.get("ok") is True and len(s3) > 0, f"dalton_alphaengine.search_library failed: {p3.get('error')}"
    print(f"[3/6] dalton_alphaengine.search_library OK: status={p3.get('status')} sources={len(s3)}")
else:
    r3 = rpc(  # b3b_steady-compat
        "tools/call",
        {
            "name": "research",
            "arguments": {
                "route": "alphaengine",
                "operation": "search_library",
                "params": {"query": "Meta AI", "companies": ["META"]},
            },
        },
        3,
    )
    p3 = json.loads(r3["result"]["content"][0]["text"])
    s3 = p3.get("_declared_sources") or []
    assert p3.get("ok") is True and len(s3) > 0, f"alphaengine search_library failed: {p3.get('error')}"
    assert s3[0]["identity"] in ("broker_report", "company")
    print(f"[3/6] research(alphaengine, search_library) OK: status={p3.get('status')} declared_sources={len(s3)} first={s3[0]['document_id']} ({s3[0]['publisher']})")

# 4. dalton_guidepoint search_library (via dalton-research-host)
r4 = host_rpc(
    "/mcp/guidepoint",
    "tools/call",
    {
        "name": "search_library",
        "arguments": {
            "query": "Meta",
        },
    },
    4,
)
assert "error" not in r4 and r4.get("result", {}).get("isError") is not True, f"guidepoint MCP error: {r4}"
p4 = json.loads(r4["result"]["content"][0]["text"])
s4 = p4.get("_sources") or []
assert p4.get("ok") is True and len(s4) > 0, f"dalton_guidepoint search_library failed: {p4.get('error')}"
assert s4[0]["identity"] == "expert"
print(f"[4/6] dalton_guidepoint.search_library OK: status={p4.get('status')} sources={len(s4)} first={s4[0]['document_id']} ({s4[0]['publisher']})")

# 5. SEC / Market-Regime verification according to cutover state
if cutover_state in (ConnectorCutoverState.B4_FORWARDING, ConnectorCutoverState.B4_DISCORD_ONLY):
    r5 = host_rpc(
        "/mcp/market-regime",
        "tools/call",
        {"name": "snapshot", "arguments": {}},
        5,
    )
    assert "error" not in r5 and r5.get("result", {}).get("isError") is not True, f"market-regime MCP error: {r5}"
    p5 = json.loads(r5["result"]["content"][0]["text"])
    assert p5.get("ok") is True, f"dalton_market_regime.snapshot failed: {p5.get('error')}"
    print(f"[5/6] dalton_market_regime.snapshot OK: status={p5.get('status')}")
else:
    r5 = rpc(  # b3b_steady-compat
        "tools/call",
        {
            "name": "finance",
            "arguments": {
                "route": "sec",
                "operation": "list-filings",
                "ticker": "META",
                "form": "10-Q",
                "limit": 3,
            },
        },
        5,
    )
    p5 = json.loads(r5["result"]["content"][0]["text"])
    s5 = p5.get("_declared_sources") or []
    assert p5.get("ok") is True and len(s5) > 0, f"sec list-filings failed: {p5.get('error')}"
    assert s5[0]["identity"] == "filing"
    print(f"[5/6] finance(sec, list-filings) OK: status={p5.get('status')} declared_sources={len(s5)} first={s5[0]['document_id']}")

# 6. Estimates consensus: research-host in Batch 4, legacy bridge in b3b_steady
if cutover_state in (ConnectorCutoverState.B4_FORWARDING, ConnectorCutoverState.B4_DISCORD_ONLY):
    r6 = host_rpc(
        "/mcp/estimates",
        "tools/call",
        {
            "name": "consensus",
            "arguments": {"ticker": "META"},
        },
        6,
    )
    assert "error" not in r6 and r6.get("result", {}).get("isError") is not True, f"estimates host MCP error: {r6}"
    p6 = json.loads(r6["result"]["content"][0]["text"])
    s6 = p6.get("_declared_sources") or p6.get("_sources") or []
    assert p6.get("ok") is True and len(s6) > 0, f"dalton_estimates.consensus failed: {p6.get('error')}"
    print(f"[6/6] dalton_estimates.consensus OK: status={p6.get('status')} sources={len(s6)}")
else:
    r6 = rpc(  # b3b_steady-compat
        "tools/call",
        {
            "name": "finance",
            "arguments": {
                "route": "estimates",
                "operation": "consensus",
                "ticker": "META",
            },
        },
        6,
    )
    p6 = json.loads(r6["result"]["content"][0]["text"])
    s6 = p6.get("_declared_sources") or []
    assert p6.get("ok") is True and len(s6) > 0, f"estimates consensus failed: {p6.get('error')}"
    assert s6[0]["identity"] == "street_estimate"
    print(f"[6/6] finance(estimates, consensus) OK: status={p6.get('status')} declared_sources={len(s6)} first={s6[0]['document_id']}")

if bridge_loaded:
    print(f"ALL 6 BRIDGE CHECKS PASSED. state={cutover_state.value}")
else:
    print(f"ALL RESEARCH-HOST CHECKS PASSED (legacy bridge not loaded, skipped). state={cutover_state.value}")
PY
