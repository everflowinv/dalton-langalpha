"""Per-source external readability policy, DB persistence/audit, discovery, and sandbox filtering.

Design (separation principle):
- Connector / plugin ``external_readable`` declarations provide only the **default**
  (undeclared sources fail closed to ``False``).
- Administrators manage overrides via Settings -> Data Source Access; saved overrides
  live in the existing ``deployment_settings`` table under
  ``DALTON_RESEARCH_SOURCE_EXTERNAL_READABLE`` (JSON object ``{source_id: bool}``),
  sharing ``dalton_deployment_settings_meta`` revisions and the append-only
  ``dalton_deployment_settings_audit`` trail.
- Both ``dalton-research-host`` and the backend enforce the effective policy using a
  short-TTL cache (default 10s), invalidated immediately on save without restart.
"""

from __future__ import annotations

import ast
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from psycopg.errors import ExternalRoutineInvocationException

from src.dalton.capabilities import (
    CapabilityId,
    effective_capabilities,
    extra_research_connector_specs,
    is_research_host_connector_enabled_by_cutover,
)
from src.dalton.deployment_credentials.store import (
    DeploymentSettingConflictError,
    DeploymentSettingEncryptionUnavailableError,
    DeploymentSettingValidationError,
    _ADVISORY_LOCK_KEY,
    _col,
)
from src.dalton.profile import DeploymentProfile, resolve_profile
from src.dalton.research_host.external_access import (
    RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
    ExternalAccessPolicyCache,
    _EXCLUDED_META_ROUTES,
    normalize_source_id,
    parse_overrides_json,
    resolve_cache_ttl_s,
    resolve_source_external_readable,
    serialize_overrides_json,
    validate_source_id,
)
from src.dalton.settings import (
    get_dalton_research_admin_token,
    get_dalton_research_host_base_url,
    has_explicit_research_host_url,
    is_dalton_enabled,
)
from src.server.database.encryption import encryption_configured, get_encryption_key
from src.server.database.pool import (
    get_db_connection,
    get_or_create_pool,
    open_session_connection,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ShippedSourceMeta:
    source_id: str
    server_name: str
    capability: CapabilityId | None
    default_external_readable: bool
    label_zh: str
    label_en: str
    description_zh: str
    description_en: str


# Canonical metadata for built-in and shipped host connectors.
# Default external_readable values mirror each connector class's declaration.
_SHIPPED_SOURCES: tuple[_ShippedSourceMeta, ...] = (
    _ShippedSourceMeta(
        source_id="company-wiki",
        server_name="dalton_company_wiki",
        capability=CapabilityId.COMPANY_WIKI,
        default_external_readable=False,
        label_zh="公司资料库",
        label_en="Company Wiki",
        description_zh="团队沉淀的公司与行业研究笔记、资料文档及关联图表。",
        description_en="Team-curated company and sector research notes, documents, and charts.",
    ),
    _ShippedSourceMeta(
        source_id="office",
        server_name="dalton_office",
        capability=CapabilityId.FUND_AUTOMATIONS,
        default_external_readable=False,
        label_zh="办公协作（会议与日历）",
        label_en="Office (Meetings & Calendar)",
        description_zh="腾讯会议录制纪要与内部财报跟踪日历；打开后同时包含日历的新增和删除。",
        description_en="Recorded meeting minutes/transcripts and internal earnings tracker calendar; when enabled, also includes creating and deleting calendar events.",
    ),
    _ShippedSourceMeta(
        source_id="alphaengine",
        server_name="dalton_alphaengine",
        capability=CapabilityId.ALPHAENGINE,
        default_external_readable=True,
        label_zh="卖方研报与业绩会（AlphaEngine）",
        label_en="Sell-Side Research (AlphaEngine)",
        description_zh="卖方研究报告、机构会议记录与财报电话会转写。",
        description_en="Sell-side research reports, institutional notes, and earnings transcripts.",
    ),
    _ShippedSourceMeta(
        source_id="guidepoint",
        server_name="dalton_guidepoint",
        capability=CapabilityId.GUIDEPOINT,
        default_external_readable=True,
        label_zh="专家访谈（Guidepoint）",
        label_en="Expert Interviews (Guidepoint)",
        description_zh="产业链、渠道与竞品专家访谈纪要。",
        description_en="Supply-chain, channel, and industry expert interview transcripts.",
    ),
    _ShippedSourceMeta(
        source_id="sales-notes",
        server_name="dalton_sales_notes",
        capability=CapabilityId.SALES_NOTES,
        default_external_readable=True,
        label_zh="销售邮件",
        label_en="Sales Notes",
        description_zh="交易台反馈、市场预期与卖方销售早报。",
        description_en="Trading desk commentary, market expectations, and sales morning digests.",
    ),
    _ShippedSourceMeta(
        source_id="tmtb",
        server_name="dalton_tmtb",
        capability=CapabilityId.TMTB,
        default_external_readable=True,
        label_zh="TMT 总结",
        label_en="TMTB Summaries",
        description_zh="TMT 行业盘前盘后与收盘总结。",
        description_en="TMT sector pre-market, post-market, and daily wrap summaries.",
    ),
    _ShippedSourceMeta(
        source_id="funda-ai",
        server_name="dalton_funda_ai",
        capability=CapabilityId.FUNDA_AI,
        default_external_readable=True,
        label_zh="FUNDA AI",
        label_en="FUNDA AI",
        description_zh="AI 算力与科技行业专题拆解与高频图表。",
        description_en="AI infrastructure and technology deep-dives with high-frequency charts.",
    ),
    _ShippedSourceMeta(
        source_id="cnhk",
        server_name="dalton_cnhk",
        capability=CapabilityId.CN_HK,
        default_external_readable=True,
        label_zh="港 A 股财务公告",
        label_en="CN / HK Filings & Financials",
        description_zh="A 股与港股法定公告、财务及估值查询。",
        description_en="Mainland China and Hong Kong statutory filings, financials, and valuation queries.",
    ),
    _ShippedSourceMeta(
        source_id="estimates",
        server_name="dalton_estimates",
        capability=CapabilityId.ESTIMATES,
        default_external_readable=True,
        label_zh="一致预期（Estimates）",
        label_en="Consensus Estimates",
        description_zh="营收、盈利等市场一致预期快照。",
        description_en="Market consensus revenue and earnings estimate snapshots.",
    ),
    _ShippedSourceMeta(
        source_id="bbg",
        server_name="dalton_bbg",
        capability=CapabilityId.BBG,
        default_external_readable=True,
        label_zh="彭博导出数据（BBG）",
        label_en="Bloomberg Exports (BBG)",
        description_zh="彭博终端导出指标只读查询。",
        description_en="Read-only queries over exported Bloomberg terminal datasets.",
    ),
    _ShippedSourceMeta(
        source_id="market-regime",
        server_name="dalton_market_regime",
        capability=CapabilityId.DATA_JOBS,
        default_external_readable=True,
        label_zh="市场状态与拥挤度",
        label_en="Market Regime & Crowding",
        description_zh="大盘过热/超卖、拥挤度与杠杆率快照。",
        description_en="Market breadth, crowding, and leverage regime indicators.",
    ),
    _ShippedSourceMeta(
        source_id="community",
        server_name="dalton_community",
        capability=CapabilityId.COMMUNITY_SOURCES,
        default_external_readable=True,
        label_zh="社区与舆情来源",
        label_en="Community & Sentiment Sources",
        description_zh="雪球、员工评价、社交平台及跨社区讨论检索。",
        description_en="Community discussion and sentiment search across social and investor forums.",
    ),
)

_SHIPPED_BY_ID: dict[str, _ShippedSourceMeta] = {m.source_id: m for m in _SHIPPED_SOURCES}
_SHIPPED_BY_SERVER: dict[str, _ShippedSourceMeta] = {m.server_name: m for m in _SHIPPED_SOURCES}


@dataclass(frozen=True)
class ResearchSourceAccessInfo:
    """Resolved view of one research data source for admin UI & policy enforcement."""

    source_id: str
    server_name: str
    label_zh: str
    label_en: str
    description_zh: str
    description_en: str
    default_external_readable: bool
    external_readable: bool
    overridden: bool
    enabled: bool = True
    is_extra_plugin: bool = False
    prefixes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "server_name": self.server_name,
            "label_zh": self.label_zh,
            "label_en": self.label_en,
            "description_zh": self.description_zh,
            "description_en": self.description_en,
            "default_external_readable": self.default_external_readable,
            "external_readable": self.external_readable,
            "overridden": self.overridden,
            "enabled": self.enabled,
            "is_extra_plugin": self.is_extra_plugin,
            "prefixes": list(self.prefixes),
        }


@dataclass(frozen=True)
class ResearchSourceWriteResult:
    """Outcome of an atomic admin write to research source external-readability overrides."""

    revision: int
    changed_sources: tuple[str, ...]
    overrides: dict[str, bool]


async def read_research_source_overrides(
    *,
    conn: Any = None,
    raise_on_decrypt_error: bool = False,
) -> tuple[int, dict[str, bool], datetime | None]:
    """Read ``(revision, overrides, updated_at)`` from ``deployment_settings`` in Postgres.

    Distinguishes a clean absence of saved overrides (returns ``{}``) from an
    existing row that cannot be decrypted when ``raise_on_decrypt_error=True``.
    """

    async def _run(db_conn: Any) -> tuple[int, dict[str, bool], datetime | None]:
        async with db_conn.transaction():
            async with db_conn.cursor() as cur:
                await cur.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                )
                await cur.execute(
                    "SELECT revision FROM dalton_deployment_settings_meta WHERE singleton = TRUE"
                )
                meta_row = await cur.fetchone()
                revision = int(_col(meta_row, 0, "revision")) if meta_row is not None else 0

                if not encryption_configured():
                    await cur.execute(
                        "SELECT 1 FROM deployment_settings WHERE name = %s",
                        (RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,),
                    )
                    exists_row = await cur.fetchone()
                    if exists_row is not None and raise_on_decrypt_error:
                        raise RuntimeError(
                            f"Encryption key unavailable while reading saved {RESEARCH_SOURCE_EXTERNAL_READABLE_KEY}"
                        )
                    return revision, {}, None
                enc_key = get_encryption_key()
                try:
                    async with db_conn.transaction():
                        await cur.execute(
                            "SELECT pgp_sym_decrypt(value, %s) AS plaintext, updated_at "
                            "FROM deployment_settings WHERE name = %s",
                            (enc_key, RESEARCH_SOURCE_EXTERNAL_READABLE_KEY),
                        )
                        row = await cur.fetchone()
                except ExternalRoutineInvocationException:
                    if raise_on_decrypt_error:
                        raise
                    logger.warning(
                        "Deployment setting %s failed decryption; treating overrides as empty",
                        RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
                    )
                    return revision, {}, None
                if row is None:
                    return revision, {}, None
                plaintext = _col(row, 0, "plaintext")
                updated_at = _col(row, 1, "updated_at")
                return (
                    revision,
                    parse_overrides_json(plaintext if isinstance(plaintext, str) else None),
                    updated_at if isinstance(updated_at, datetime) else None,
                )

    if conn is not None:
        return await _run(conn)
    async with get_db_connection() as owned:
        return await _run(owned)


async def _load_overrides_from_db(*, conn: Any = None) -> dict[str, bool]:
    """Load saved overrides from Postgres using an open pool or direct connection.

    Never swallows DB or decryption errors so ``ExternalAccessPolicyCache`` can
    distinguish a read failure from a clean empty override map.
    """
    if conn is not None:
        _rev, overrides, _ts = await read_research_source_overrides(
            conn=conn,
            raise_on_decrypt_error=True,
        )
        return overrides

    pool = get_or_create_pool()
    if not pool.closed:
        _rev, overrides, _ts = await read_research_source_overrides(
            raise_on_decrypt_error=True,
        )
        return overrides

    direct_conn = await open_session_connection()
    try:
        _rev, overrides, _ts = await read_research_source_overrides(
            conn=direct_conn,
            raise_on_decrypt_error=True,
        )
        return overrides
    finally:
        await direct_conn.close()


async def _bump_workspaces_mcp_config_version() -> None:
    """Best-effort bump so warm sandboxes re-resolve tool wrappers on their next turn."""
    try:
        async with get_db_connection() as conn:
            async with conn.transaction():
                async with conn.cursor() as cur:
                    await cur.execute(
                        "UPDATE workspaces SET mcp_config_version = mcp_config_version + 1"
                    )
    except Exception as exc:
        logger.debug(
            "Skipping workspace mcp_config_version bump after source access update (%s)",
            type(exc).__name__,
        )


async def write_research_source_overrides(
    updates: Mapping[str, Any],
    *,
    expected_revision: int | None,
    actor_user_id: str,
    client_ip: str | None = None,
    conn: Any = None,
    notify_host: bool = True,
) -> ResearchSourceWriteResult:
    """Atomically save per-source external-readability overrides and append audit entries.

    Reuses ``deployment_settings``, ``dalton_deployment_settings_meta`` optimistic
    concurrency, and ``dalton_deployment_settings_audit`` (one audit row per changed source).
    """
    if not isinstance(updates, Mapping):
        raise DeploymentSettingValidationError(
            [{"setting_name": "overrides", "reason": "non_printable"}]
        )

    errors: list[dict[str, str]] = []
    normalized_updates: dict[str, bool | None] = {}
    for raw_sid, raw_val in updates.items():
        sid = validate_source_id(raw_sid)
        if sid is None:
            errors.append({"setting_name": "_unknown", "reason": "unknown_setting"})
            continue
        if raw_val is None:
            normalized_updates[sid] = None
        elif isinstance(raw_val, bool):
            normalized_updates[sid] = raw_val
        else:
            errors.append({"setting_name": sid, "reason": "invalid_boolean"})
    if errors:
        raise DeploymentSettingValidationError(errors)

    if not encryption_configured():
        raise DeploymentSettingEncryptionUnavailableError()
    enc_key = get_encryption_key()

    async def _run(db_conn: Any) -> ResearchSourceWriteResult:
        async with db_conn.transaction():
            async with db_conn.cursor() as cur:
                await cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (_ADVISORY_LOCK_KEY,),
                )
                await cur.execute(
                    "SELECT revision FROM dalton_deployment_settings_meta "
                    "WHERE singleton = TRUE FOR UPDATE"
                )
                meta_row = await cur.fetchone()
                if meta_row is None:
                    await cur.execute(
                        "INSERT INTO dalton_deployment_settings_meta (singleton, revision) "
                        "VALUES (TRUE, 0) ON CONFLICT DO NOTHING"
                    )
                    await cur.execute(
                        "SELECT revision FROM dalton_deployment_settings_meta "
                        "WHERE singleton = TRUE FOR UPDATE"
                    )
                    meta_row = await cur.fetchone()
                current_revision = int(_col(meta_row, 0, "revision")) if meta_row is not None else 0

                if expected_revision is not None and expected_revision != current_revision:
                    raise DeploymentSettingConflictError(
                        "revision_conflict",
                        setting_name=RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
                        current_revision=current_revision,
                    )

                existing_overrides: dict[str, bool] = {}
                had_row = False
                try:
                    async with db_conn.transaction():
                        await cur.execute(
                            "SELECT pgp_sym_decrypt(value, %s) AS plaintext "
                            "FROM deployment_settings WHERE name = %s",
                            (enc_key, RESEARCH_SOURCE_EXTERNAL_READABLE_KEY),
                        )
                        existing_row = await cur.fetchone()
                except ExternalRoutineInvocationException as exc:
                    logger.error(
                        "Failed to decrypt existing %s row during save (%s); aborting write to preserve existing overrides",
                        RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
                        type(exc).__name__,
                    )
                    raise DeploymentSettingConflictError(
                        "decrypt_failed",
                        setting_name=RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,
                        current_revision=current_revision,
                    ) from exc
                if existing_row is not None:
                    had_row = True
                    raw_plain = _col(existing_row, 0, "plaintext")
                    existing_overrides = parse_overrides_json(
                        raw_plain if isinstance(raw_plain, str) else None
                    )

                merged = dict(existing_overrides)
                audit_entries: list[tuple[str, str, str, str | None]] = []
                changed_sources: list[str] = []

                for sid, new_val in sorted(normalized_updates.items()):
                    had_sid = sid in existing_overrides
                    old_val = existing_overrides.get(sid)
                    audit_key = f"{RESEARCH_SOURCE_EXTERNAL_READABLE_KEY}:{sid}"
                    if new_val is None:
                        if not had_sid:
                            continue
                        merged.pop(sid, None)
                        changed_sources.append(sid)
                        audit_entries.append((audit_key, "clear", "saved", None))
                    else:
                        if had_sid and old_val is new_val:
                            continue
                        merged[sid] = new_val
                        changed_sources.append(sid)
                        action = "rotate" if had_sid else "set"
                        prev_source = "saved" if had_sid else "unset"
                        fingerprint = f"{sid}={'true' if new_val else 'false'}"
                        audit_entries.append((audit_key, action, prev_source, fingerprint))

                if not audit_entries:
                    return ResearchSourceWriteResult(
                        revision=current_revision,
                        changed_sources=(),
                        overrides=merged,
                    )

                if merged:
                    payload_json = serialize_overrides_json(merged)
                    await cur.execute(
                        """
                        INSERT INTO deployment_settings (name, value, updated_at)
                        VALUES (%s, pgp_sym_encrypt(%s, %s), NOW())
                        ON CONFLICT (name) DO UPDATE
                        SET value = EXCLUDED.value, updated_at = NOW()
                        """,
                        (RESEARCH_SOURCE_EXTERNAL_READABLE_KEY, payload_json, enc_key),
                    )
                elif had_row:
                    await cur.execute(
                        "DELETE FROM deployment_settings WHERE name = %s",
                        (RESEARCH_SOURCE_EXTERNAL_READABLE_KEY,),
                    )

                new_revision = current_revision + 1
                await cur.execute(
                    """
                    UPDATE dalton_deployment_settings_meta
                    SET revision = %s,
                        updated_at = NOW(),
                        updated_by = %s
                    WHERE singleton = TRUE
                    """,
                    (new_revision, actor_user_id),
                )
                for setting_name, action, prev_source, fingerprint in audit_entries:
                    await cur.execute(
                        """
                        INSERT INTO dalton_deployment_settings_audit (
                            revision,
                            actor_user_id,
                            setting_name,
                            action,
                            previous_source,
                            value_fingerprint,
                            client_ip
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            new_revision,
                            actor_user_id,
                            setting_name,
                            action,
                            prev_source,
                            fingerprint,
                            client_ip,
                        ),
                    )
                return ResearchSourceWriteResult(
                    revision=new_revision,
                    changed_sources=tuple(changed_sources),
                    overrides=merged,
                )

    if conn is not None:
        result = await _run(conn)
    else:
        async with get_db_connection() as owned:
            result = await _run(owned)

    if result.changed_sources:
        get_backend_external_access_cache().update_overrides(result.overrides)
        if conn is None:
            await _bump_workspaces_mcp_config_version()
        if notify_host:
            await notify_research_host_external_access_refresh(result.overrides)

    return result


_BACKEND_CACHE: ExternalAccessPolicyCache | None = None


def get_backend_external_access_cache() -> ExternalAccessPolicyCache:
    global _BACKEND_CACHE
    if _BACKEND_CACHE is None:
        _BACKEND_CACHE = ExternalAccessPolicyCache(
            ttl_s=resolve_cache_ttl_s(),
            loader=_load_overrides_from_db,
        )
    return _BACKEND_CACHE


def invalidate_backend_external_access_cache() -> None:
    if _BACKEND_CACHE is not None:
        _BACKEND_CACHE.invalidate()


async def notify_research_host_external_access_refresh(
    overrides: Mapping[str, bool] | None = None,
    *,
    timeout_s: float = 3.0,
) -> bool:
    """Best-effort push to ``dalton-research-host`` so admin updates apply immediately."""
    if not has_explicit_research_host_url():
        return False
    base_url = get_dalton_research_host_base_url().strip().rstrip("/")
    admin_token = get_dalton_research_admin_token().strip()
    if not base_url or not admin_token:
        return False
    body: dict[str, Any] = {}
    if overrides is not None:
        body["overrides"] = {
            sid: bool(v)
            for k, v in overrides.items()
            if (sid := validate_source_id(k)) is not None and isinstance(v, bool)
        }
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.post(
                f"{base_url}/admin/external-access/refresh",
                headers={
                    "Authorization": f"Bearer {admin_token}",
                    "Content-Type": "application/json",
                },
                json=body,
            )
            return resp.status_code == 200
    except Exception as exc:
        logger.debug(
            "Research host external-access refresh push failed (%s); host TTL cache will sync",
            type(exc).__name__,
        )
        return False


def _inspect_connector_file_external_readable(entry_path: Path | None) -> bool:
    """Safely inspect a plugin's ``connector.py`` AST for ``external_readable = True``.

    Avoids executing arbitrary third-party plugin code in the backend process.
    Undeclared or unparseable files fail closed to ``False``.
    """
    if entry_path is None or not entry_path.is_file():
        return False
    try:
        tree = ast.parse(entry_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            for stmt in node.body:
                if isinstance(stmt, ast.Assign):
                    for tgt in stmt.targets:
                        if isinstance(tgt, ast.Name) and tgt.id == "external_readable":
                            if isinstance(stmt.value, ast.Constant) and stmt.value.value is True:
                                return True
                            if isinstance(stmt.value, ast.Constant) and stmt.value.value is False:
                                return False
                elif isinstance(stmt, ast.AnnAssign):
                    if isinstance(stmt.target, ast.Name) and stmt.target.id == "external_readable":
                        if isinstance(stmt.value, ast.Constant) and stmt.value.value is True:
                            return True
                        if isinstance(stmt.value, ast.Constant) and stmt.value.value is False:
                            return False
    return False


def _read_plugin_manifest_meta(plugin_dir: Path) -> tuple[str, str, bool | None]:
    """Read optional (description, server_desc, declared_external_readable) from plugin.json."""
    manifest_path = plugin_dir / "plugin.json"
    if not manifest_path.is_file():
        return "", "", None
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return "", "", None
    if not isinstance(raw, dict):
        return "", "", None
    top_desc = str(raw.get("description") or "").strip()
    ext = raw.get("extensions") if isinstance(raw.get("extensions"), dict) else {}
    dalton_ext = ext.get("ai.dalton") if isinstance(ext.get("ai.dalton"), dict) else {}
    rc_ext = dalton_ext.get("research_connector") if isinstance(dalton_ext.get("research_connector"), dict) else {}
    declared_ext = rc_ext.get("external_readable") if isinstance(rc_ext.get("external_readable"), bool) else None
    la_ext = ext.get("ai.langalpha") if isinstance(ext.get("ai.langalpha"), dict) else {}
    servers = la_ext.get("servers") if isinstance(la_ext.get("servers"), dict) else {}
    server_desc = ""
    for srv_val in servers.values():
        if isinstance(srv_val, dict) and isinstance(srv_val.get("description"), str) and srv_val["description"].strip():
            server_desc = srv_val["description"].strip()
            break
    return top_desc, server_desc, declared_ext


async def fetch_live_research_host_sources(
    *,
    timeout_s: float = 3.0,
) -> list[dict[str, Any]] | None:
    """Query ``GET /admin/sources`` on the live ``dalton-research-host``, or ``None``."""
    if not has_explicit_research_host_url():
        return None
    base_url = get_dalton_research_host_base_url().strip().rstrip("/")
    admin_token = get_dalton_research_admin_token().strip()
    if not base_url or not admin_token:
        return None
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.get(
                f"{base_url}/admin/sources",
                headers={"Authorization": f"Bearer {admin_token}"},
            )
        if resp.status_code != 200:
            return None
        data = resp.json()
        sources = data.get("sources") if isinstance(data, dict) else None
        if isinstance(sources, list):
            return [dict(item) for item in sources if isinstance(item, dict)]
    except Exception as exc:
        logger.debug("Live research-host /admin/sources query failed (%s)", type(exc).__name__)
    return None


def _extra_plugin_meta_by_route(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    by_route: dict[str, Any] = {}
    for spec in extra_research_connector_specs(profile=profile, environ=environ):
        rc = getattr(spec, "research_connector", None)
        if rc is None or not rc.route_id:
            continue
        by_route[normalize_source_id(rc.route_id)] = spec
    return by_route


def _build_source_info(
    *,
    source_id: str,
    server_name: str,
    default_external_readable: bool,
    enabled: bool,
    is_extra_plugin: bool,
    prefixes: Sequence[str],
    overrides: Mapping[str, bool],
    extra_spec: Any | None = None,
) -> ResearchSourceAccessInfo:
    norm_id = normalize_source_id(source_id)
    shipped = _SHIPPED_BY_ID.get(norm_id)
    label_zh = norm_id
    label_en = norm_id
    desc_zh = ""
    desc_en = ""
    if shipped is not None:
        label_zh = shipped.label_zh
        label_en = shipped.label_en
        desc_zh = shipped.description_zh
        desc_en = shipped.description_en
        if not server_name:
            server_name = shipped.server_name
    elif extra_spec is not None:
        dm = getattr(extra_spec, "data_map", None)
        plugin_dir = getattr(extra_spec, "plugin_dir", None)
        top_desc, server_desc, _decl = (
            _read_plugin_manifest_meta(plugin_dir) if isinstance(plugin_dir, Path) else ("", "", None)
        )
        title = str(getattr(dm, "title", "") or "").strip()
        plugin_name = str(getattr(extra_spec, "plugin_name", "") or norm_id).strip()
        label_zh = title or plugin_name
        label_en = plugin_name
        desc_zh = str(getattr(dm, "description", "") or "").strip() or server_desc or top_desc
        desc_en = top_desc or desc_zh

    overridden = norm_id in overrides
    effective = resolve_source_external_readable(
        norm_id,
        default=default_external_readable,
        overrides=overrides,
    )
    return ResearchSourceAccessInfo(
        source_id=norm_id,
        server_name=str(server_name or ""),
        label_zh=label_zh,
        label_en=label_en,
        description_zh=desc_zh,
        description_en=desc_en,
        default_external_readable=bool(default_external_readable),
        external_readable=effective,
        overridden=overridden,
        enabled=bool(enabled),
        is_extra_plugin=bool(is_extra_plugin),
        prefixes=tuple(str(p).strip() for p in prefixes if str(p).strip()),
    )


def discover_local_research_sources(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    overrides: Mapping[str, bool] | None = None,
) -> list[ResearchSourceAccessInfo]:
    """Build the deployed research source list from capabilities + extra plugin registry."""
    active_profile = resolve_profile() if profile is None else profile
    active_caps = effective_capabilities(profile=active_profile, environ=environ)
    eff_overrides = overrides or {}
    results: list[ResearchSourceAccessInfo] = []
    seen: set[str] = set()

    for meta in _SHIPPED_SOURCES:
        if meta.capability is not None and meta.capability not in active_caps:
            continue
        if not is_research_host_connector_enabled_by_cutover(
            meta.source_id,
            profile=active_profile,
            environ=environ,
        ):
            # In Core or pre-cutover deployments, company-wiki is still mounted when its cap is active.
            if meta.source_id != "company-wiki":
                continue
        seen.add(meta.source_id)
        results.append(
            _build_source_info(
                source_id=meta.source_id,
                server_name=meta.server_name,
                default_external_readable=meta.default_external_readable,
                enabled=True,
                is_extra_plugin=False,
                prefixes=(),
                overrides=eff_overrides,
            )
        )

    for spec in extra_research_connector_specs(profile=active_profile, environ=environ):
        rc = getattr(spec, "research_connector", None)
        if rc is None or not rc.route_id:
            continue
        sid = normalize_source_id(rc.route_id)
        if not sid or sid in _EXCLUDED_META_ROUTES or sid in seen:
            continue
        seen.add(sid)
        plugin_dir = getattr(spec, "plugin_dir", None)
        _top_desc, _srv_desc, manifest_decl = (
            _read_plugin_manifest_meta(plugin_dir) if isinstance(plugin_dir, Path) else ("", "", None)
        )
        default_ext = (
            manifest_decl
            if manifest_decl is not None
            else _inspect_connector_file_external_readable(getattr(rc, "entrypoint", None))
        )
        results.append(
            _build_source_info(
                source_id=sid,
                server_name=str(getattr(rc, "server_name", "") or ""),
                default_external_readable=default_ext,
                enabled=True,
                is_extra_plugin=True,
                prefixes=tuple(getattr(rc, "prefixes", ()) or ()),
                overrides=eff_overrides,
                extra_spec=spec,
            )
        )

    return results


async def list_research_sources_with_overrides(
    *,
    conn: Any = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    fetch_live: bool = True,
) -> tuple[int, list[ResearchSourceAccessInfo]]:
    """Return ``(revision, sources)`` combining live registry (or local discovery) + DB overrides."""
    revision, overrides, _ts = await read_research_source_overrides(conn=conn)
    active_profile = resolve_profile() if profile is None else profile
    live = await fetch_live_research_host_sources() if fetch_live else None
    if live is not None:
        extra_by_route = _extra_plugin_meta_by_route(profile=active_profile, environ=environ)
        items: list[ResearchSourceAccessInfo] = []
        seen: set[str] = set()
        for raw in live:
            sid = validate_source_id(raw.get("source_id"))
            if sid is None or sid in seen:
                continue
            seen.add(sid)
            items.append(
                _build_source_info(
                    source_id=sid,
                    server_name=str(raw.get("server_name") or ""),
                    default_external_readable=bool(raw.get("default_external_readable") is True),
                    enabled=bool(raw.get("enabled", True)),
                    is_extra_plugin=bool(raw.get("is_extra_plugin", sid in extra_by_route)),
                    prefixes=tuple(raw.get("prefixes") or ()),
                    overrides=overrides,
                    extra_spec=extra_by_route.get(sid),
                )
            )
        return revision, items

    return revision, discover_local_research_sources(
        profile=active_profile,
        environ=environ,
        overrides=overrides,
    )


def get_external_unreadable_mcp_server_names(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    overrides: Mapping[str, bool] | None = None,
    fail_closed_all: bool = False,
) -> frozenset[str]:
    """Return MCP server names (e.g. ``dalton_company_wiki``, ``dalton_office``) hidden from external users."""
    eff_overrides = overrides or {}
    hidden: set[str] = set()

    for meta in _SHIPPED_SOURCES:
        if fail_closed_all or not resolve_source_external_readable(
            meta.source_id,
            default=meta.default_external_readable,
            overrides=eff_overrides,
        ):
            hidden.add(meta.server_name)

    for spec in extra_research_connector_specs(profile=profile, environ=environ):
        rc = getattr(spec, "research_connector", None)
        if rc is None or not rc.route_id:
            continue
        sid = normalize_source_id(rc.route_id)
        plugin_dir = getattr(spec, "plugin_dir", None)
        _top_desc, _srv_desc, manifest_decl = (
            _read_plugin_manifest_meta(plugin_dir) if isinstance(plugin_dir, Path) else ("", "", None)
        )
        default_ext = (
            manifest_decl
            if manifest_decl is not None
            else _inspect_connector_file_external_readable(getattr(rc, "entrypoint", None))
        )
        if fail_closed_all or not resolve_source_external_readable(
            sid,
            default=default_ext,
            overrides=eff_overrides,
        ):
            srv_name = str(getattr(rc, "server_name", "") or "").strip()
            if srv_name:
                hidden.add(srv_name)
            for m_srv in getattr(spec, "mcp_servers", ()) or ():
                if isinstance(m_srv, str) and m_srv.strip():
                    hidden.add(m_srv.strip())

    return frozenset(hidden)


def get_external_unreadable_source_ids(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    overrides: Mapping[str, bool] | None = None,
    fail_closed_all: bool = False,
) -> frozenset[str]:
    """Return research source IDs (e.g. ``company-wiki``, ``office``) hidden from external users."""
    eff_overrides = overrides or {}
    hidden: set[str] = set()
    for meta in _SHIPPED_SOURCES:
        if fail_closed_all or not resolve_source_external_readable(
            meta.source_id,
            default=meta.default_external_readable,
            overrides=eff_overrides,
        ):
            hidden.add(meta.source_id)
    for spec in extra_research_connector_specs(profile=profile, environ=environ):
        rc = getattr(spec, "research_connector", None)
        if rc is None or not rc.route_id:
            continue
        sid = normalize_source_id(rc.route_id)
        plugin_dir = getattr(spec, "plugin_dir", None)
        _top_desc, _srv_desc, manifest_decl = (
            _read_plugin_manifest_meta(plugin_dir) if isinstance(plugin_dir, Path) else ("", "", None)
        )
        default_ext = (
            manifest_decl
            if manifest_decl is not None
            else _inspect_connector_file_external_readable(getattr(rc, "entrypoint", None))
        )
        if fail_closed_all or not resolve_source_external_readable(sid, default=default_ext, overrides=eff_overrides):
            hidden.add(sid)
    return frozenset(hidden)


def _known_all_source_ids(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    out = [m.source_id for m in _SHIPPED_SOURCES]
    seen = set(out)
    for spec in extra_research_connector_specs(profile=profile, environ=environ):
        rc = getattr(spec, "research_connector", None)
        if rc is None or not rc.route_id:
            continue
        sid = normalize_source_id(rc.route_id)
        if sid and sid not in seen:
            seen.add(sid)
            out.append(sid)
    return out


_SHIPPED_FEDERATED_PREFIXES: dict[str, tuple[str, ...]] = {
    "company-wiki": ("wiki",),
    "sales-notes": ("mail", "digest"),
    "tmtb": ("tmtb",),
    "funda-ai": ("funda",),
}

_SHIPPED_FEDERATED_ALIAS_MEMBERS: dict[str, tuple[str, ...]] = {
    "sales_mail": ("sales-notes", "tmtb"),
}

LEGACY_BRIDGE_ROUTE_TO_SOURCE_ID: dict[str, str] = {
    "tmeet": "office",
    "gcal": "office",
    "company-wiki": "company-wiki",
    "discord-history": "discord-history",
    "alphaengine": "alphaengine",
    "transcript": "alphaengine",
    "guidepoint": "guidepoint",
    "sales-notes": "sales-notes",
    "tmtb": "tmtb",
    "funda-ai": "funda-ai",
    "estimates": "estimates",
    "cn-hk": "cnhk",
    "market-regime": "market-regime",
    "bbg": "bbg",
    "sec": "sec",
    "fred": "fred",
    "treasury": "treasury",
    "xueqiu": "community",
    "employee": "community",
    "last30days": "community",
    "x-timeline": "community",
}

LEGACY_BRIDGE_SOURCE_DEFAULT_EXTERNAL_READABLE: dict[str, bool] = {
    "company-wiki": False,
    "office": False,
    "discord-history": False,
    "alphaengine": True,
    "guidepoint": True,
    "sales-notes": True,
    "tmtb": True,
    "funda-ai": True,
    "cnhk": True,
    "estimates": True,
    "bbg": True,
    "market-regime": True,
    "community": True,
    "sec": True,
    "fred": True,
    "treasury": True,
}

LEGACY_BRIDGE_COMPOSITE_ROUTE_SOURCES: dict[str, tuple[str, ...]] = {
    "all": ("company-wiki", "sales-notes", "tmtb", "funda-ai", "alphaengine", "guidepoint"),
    "sales-mail": ("sales-notes", "tmtb"),
}

_LEGACY_SOURCE_LEAK_TOKENS: dict[str, tuple[str, ...]] = {
    "company-wiki": ("company-wiki", "dalton_company_wiki", "公司资料库", "wiki:", "no_decay", "indexed_since"),
    "office": ("tmeet", "gcal", "dalton_office", "腾讯会议", "财报跟踪日历"),
    "discord-history": ("discord-history", "dalton_discord_history", "discord"),
    "sales-notes": ("sales-notes", "dalton_sales_notes", "销售邮件", "sales-mail", "mail:", "digest:"),
    "tmtb": ("tmtb", "dalton_tmtb", "tmtb:"),
    "funda-ai": ("funda-ai", "dalton_funda_ai", "funda ai", "funda:"),
    "guidepoint": ("guidepoint", "dalton_guidepoint", "专家纪要", "专家访谈"),
    "alphaengine": ("alphaengine", "dalton_alphaengine", "transcript"),
    "cnhk": ("cn-hk", "cnhk", "dalton_cnhk"),
    "estimates": ("estimates", "dalton_estimates"),
    "bbg": ("bbg", "dalton_bbg", "bloomberg"),
    "market-regime": ("market-regime", "dalton_market_regime"),
    "community": ("xueqiu", "employee", "last30days", "x-timeline", "dalton_community"),
    "sec": ("sec",),
    "fred": ("fred",),
    "treasury": ("treasury",),
}

_LEGACY_ROUTE_ONLY_PROPS: dict[str, frozenset[str]] = {
    "office": frozenset(
        {"record_file_id", "lang", "pid", "time_min", "time_max", "event_id", "summary", "description"}
    ),
    "discord-history": frozenset({"channel_id", "after"}),
    "market-regime": frozenset({"top", "order", "category", "query"}),
}


def get_legacy_bridge_unreadable_source_ids(
    *,
    overrides: Mapping[str, bool] | None = None,
    fail_closed_all: bool = False,
    extra_unreadable_sources: frozenset[str] | set[str] | None = None,
) -> frozenset[str]:
    """Return all legacy-bridge source IDs unreadable by external callers."""
    eff_overrides = overrides or {}
    hidden: set[str] = set()
    for sid, default_ext in LEGACY_BRIDGE_SOURCE_DEFAULT_EXTERNAL_READABLE.items():
        if fail_closed_all or not resolve_source_external_readable(
            sid,
            default=default_ext,
            overrides=eff_overrides,
        ):
            hidden.add(sid)
    if extra_unreadable_sources:
        hidden.update(
            normalize_source_id(s) for s in extra_unreadable_sources if normalize_source_id(s)
        )
    return frozenset(hidden)


def is_legacy_bridge_route_readable(
    route_id: str,
    *,
    unreadable_sources: frozenset[str] | set[str],
) -> bool:
    """Return True iff legacy bridge ``route_id`` is readable given ``unreadable_sources``."""
    norm = normalize_source_id(route_id)
    if not norm:
        return False
    unreadable = {normalize_source_id(s) for s in unreadable_sources if normalize_source_id(s)}
    if norm in LEGACY_BRIDGE_COMPOSITE_ROUTE_SOURCES:
        return any(src not in unreadable for src in LEGACY_BRIDGE_COMPOSITE_ROUTE_SOURCES[norm])
    mapped = LEGACY_BRIDGE_ROUTE_TO_SOURCE_ID.get(norm)
    if mapped is not None:
        return mapped not in unreadable
    return False


def filter_legacy_bridge_routes(
    routes: Sequence[str],
    *,
    unreadable_sources: frozenset[str] | set[str],
) -> list[str]:
    """Filter a sequence of legacy bridge route IDs to those readable by the caller."""
    return [
        str(r)
        for r in routes
        if is_legacy_bridge_route_readable(str(r), unreadable_sources=unreadable_sources)
    ]


def _text_mentions_unreadable_legacy_source(
    text: str,
    unreadable: set[str],
) -> bool:
    low = str(text or "").lower()
    if not low:
        return False
    for sid in unreadable:
        if sid and sid in low:
            return True
        for tok in _LEGACY_SOURCE_LEAK_TOKENS.get(sid, ()):
            if tok and tok.lower() in low:
                return True
    return False


def sanitize_legacy_bridge_tools_for_external(
    tools: Sequence[Any],
    *,
    unreadable_sources: frozenset[str] | set[str],
) -> list[Any]:
    """Filter/rewrite legacy ``researchdata`` bridge tools so external callers never see unreadable sources.

    Applies the same source-ID rules across direct bridge ``tools/list``, the web UI
    builtin MCP tool list, and every agent turn's filtered MCP registry.
    """
    unreadable = {normalize_source_id(s) for s in unreadable_sources if normalize_source_id(s)}
    if not tools or not unreadable:
        return list(tools)

    def _clone_tool(tool: Any, *, description: str, input_schema: dict[str, Any]) -> Any:
        if isinstance(tool, Mapping):
            copied = dict(tool)
            copied["description"] = description
            if "input_schema" in copied:
                copied["input_schema"] = input_schema
            else:
                copied["inputSchema"] = input_schema
            return copied
        if hasattr(tool, "to_dict") and hasattr(tool, "server_name"):
            from ptc_agent.core.mcp_schema import MCPToolInfo

            return MCPToolInfo(
                name=tool.name,
                description=description,
                input_schema=input_schema,
                server_name=tool.server_name,
            )
        return tool

    sanitized_non_catalog: list[Any] = []
    catalog_tools: list[Any] = []
    all_kept_routes: list[str] = []

    for tool in tools:
        t_name = str(
            tool.get("name") if isinstance(tool, Mapping) else getattr(tool, "name", "") or ""
        ).strip()
        raw_desc = str(
            tool.get("description") if isinstance(tool, Mapping) else getattr(tool, "description", "") or ""
        )
        raw_schema = (
            tool.get("input_schema", tool.get("inputSchema", {}))
            if isinstance(tool, Mapping)
            else getattr(tool, "input_schema", {})
        )
        schema = json.loads(json.dumps(dict(raw_schema))) if isinstance(raw_schema, Mapping) else {}
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}

        if t_name == "catalog":
            catalog_tools.append((tool, raw_desc, schema))
            continue

        route_prop = props.get("route")
        kept_enum: list[str] | None = None
        if isinstance(route_prop, dict) and isinstance(route_prop.get("enum"), list):
            orig_enum = list(route_prop["enum"])
            kept_enum = filter_legacy_bridge_routes(orig_enum, unreadable_sources=unreadable)
            if orig_enum and not kept_enum:
                continue
            route_prop["enum"] = kept_enum
            for r_id in kept_enum:
                if r_id not in all_kept_routes:
                    all_kept_routes.append(r_id)
            if kept_enum:
                route_prop["description"] = f"Route ({', '.join(kept_enum)})."

        if t_name == "research":
            if "office" in unreadable:
                for k in _LEGACY_ROUTE_ONLY_PROPS["office"]:
                    props.pop(k, None)
                for bound_name in ("start", "end"):
                    bound = props.get(bound_name)
                    if isinstance(bound, dict):
                        b_desc = str(bound.get("description") or "")
                        if "gcal" in b_desc.lower():
                            cleaned_b = b_desc.replace(
                                " gcal insert_event passes an object; other routes keep a date string.",
                                "",
                            ).replace(
                                "gcal insert_event passes an object; other routes keep a date string.",
                                "",
                            ).strip()
                            bound["description"] = cleaned_b or "Window date string (YYYY-MM-DD)."
                        if (
                            isinstance(bound.get("anyOf"), list)
                            and len(bound["anyOf"]) == 2
                            and {"type": "string"} in bound["anyOf"]
                            and {"type": "object"} in bound["anyOf"]
                        ):
                            bound.pop("anyOf", None)
                            bound["type"] = "string"
            if "discord-history" in unreadable:
                for k in _LEGACY_ROUTE_ONLY_PROPS["discord-history"]:
                    props.pop(k, None)
        elif t_name == "macro":
            if "market-regime" in unreadable:
                for k in _LEGACY_ROUTE_ONLY_PROPS["market-regime"]:
                    props.pop(k, None)

        # Scrub any remaining property descriptions that mention unreadable sources/routes.
        for p_name, p_schema in list(props.items()):
            if not isinstance(p_schema, dict):
                continue
            p_desc = str(p_schema.get("description") or "")
            if not p_desc:
                continue
            if p_name == "route" and kept_enum:
                p_schema["description"] = f"Route ({', '.join(kept_enum)})."
                continue
            if _text_mentions_unreadable_legacy_source(p_desc, unreadable):
                if p_name == "params":
                    p_schema["description"] = (
                        "Optional route-specific parameters object (pagination: offset >= 0, max_chars 1–30000). "
                        "Use catalog(route=...) for route parameter contracts."
                    )
                elif p_name == "operation":
                    p_schema["description"] = (
                        "Operation name for the selected route; call catalog(route=...) for supported operations."
                    )
                elif p_name == "document":
                    p_schema["description"] = (
                        "Document identifier returned by search/list for the selected route."
                    )
                else:
                    p_schema["description"] = f"Optional parameter '{p_name}' for enabled routes."

        new_desc = raw_desc
        if _text_mentions_unreadable_legacy_source(new_desc, unreadable):
            routes_note = ", ".join(kept_enum) if kept_enum else "enabled routes"
            if t_name == "research":
                split_connectors: list[str] = []
                for sid, srv_name in (
                    ("guidepoint", "dalton_guidepoint"),
                    ("company-wiki", "dalton_company_wiki"),
                    ("sales-notes", "dalton_sales_notes"),
                    ("tmtb", "dalton_tmtb"),
                    ("funda-ai", "dalton_funda_ai"),
                ):
                    if sid not in unreadable:
                        split_connectors.append(srv_name)
                if any(
                    s not in unreadable
                    for s in ("company-wiki", "sales-notes", "tmtb", "funda-ai", "guidepoint", "alphaengine")
                ):
                    split_connectors.append("dalton_research_all")
                conn_note = (
                    f" Dedicated connectors: {', '.join(split_connectors)}."
                    if split_connectors
                    else ""
                )
                new_desc = (
                    f"Research data routes ({routes_note}). "
                    f"Use catalog(route=...) for parameter contracts (offset >= 0, max_chars 1–30000).{conn_note} "
                    "`ok: false` 不等于“没有数据”，必须按 `hint` 处理；真无匹配返回 `ok: true` + `empty_reason`。"
                )
            elif t_name == "macro":
                new_desc = f"Macro data routes ({routes_note}). Use catalog(route=...) for parameter contracts."
            elif t_name == "finance":
                new_desc = f"Finance data routes ({routes_note}). Use catalog(route=...) for parameter contracts."
            elif t_name == "community":
                new_desc = f"Community data routes ({routes_note}). Use catalog(route=...) for parameter contracts."
            elif t_name == "news":
                new_desc = "News gateway. Use WebSearch/WebFetch for web news; check catalog(route=...) for enabled routes."
            else:
                new_desc = f"Data routes ({routes_note}). Use catalog(route=...) for parameter contracts."

        sanitized_non_catalog.append(_clone_tool(tool, description=new_desc, input_schema=schema))

    if not sanitized_non_catalog:
        return []

    out: list[Any] = list(sanitized_non_catalog)
    readable_examples = filter_legacy_bridge_routes(
        ("sec", "cn-hk", "alphaengine", "transcript", "xueqiu", "x-timeline"),
        unreadable_sources=unreadable,
    )
    if not readable_examples:
        readable_examples = all_kept_routes[:6]
    examples_str = "、".join(f"'{r}'" for r in readable_examples) if readable_examples else "已启用路由"

    for tool, raw_desc, schema in catalog_tools:
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        if isinstance(props.get("route"), dict):
            props["route"]["description"] = (
                f"按单个 route 查询详细参数契约（必填/可选参数、日期与股票代码格式、返回结构、调用示例），如 {examples_str}。"
            )
        cat_desc = raw_desc
        if _text_mentions_unreadable_legacy_source(cat_desc, unreadable):
            cat_desc = (
                f"List available data routes and parameter contracts (e.g. {examples_str})."
            )
        out.append(_clone_tool(tool, description=cat_desc, input_schema=schema))

    return out


def sanitize_federated_tools_for_external(
    tools: Sequence[Any],
    *,
    unreadable_sources: frozenset[str] | set[str],
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[Any]:
    """Filter/rewrite ``dalton_research_all`` tool descriptions so external users never see unreadable sources."""
    unreadable = {normalize_source_id(s) for s in unreadable_sources if normalize_source_id(s)}
    if not tools or not unreadable:
        return list(tools)

    federated_candidates = [
        sid
        for sid in ("company-wiki", "sales-notes", "tmtb", "funda-ai", "guidepoint", "alphaengine")
        if sid not in unreadable
    ]
    prefixes_by_source: dict[str, tuple[str, ...]] = dict(_SHIPPED_FEDERATED_PREFIXES)
    for spec in extra_research_connector_specs(profile=profile, environ=environ):
        rc = getattr(spec, "research_connector", None)
        if rc is None or not rc.route_id:
            continue
        sid = normalize_source_id(rc.route_id)
        if sid and sid not in unreadable:
            dm = getattr(spec, "data_map", None)
            if dm is not None and getattr(dm, "include_in_all", False) and sid not in federated_candidates:
                federated_candidates.append(sid)
            rc_prefs = tuple(str(p).strip() for p in (getattr(rc, "prefixes", ()) or ()) if str(p).strip())
            if rc_prefs:
                prefixes_by_source[sid] = rc_prefs

    if not federated_candidates:
        return []

    readable_prefixes: list[str] = []
    seen_prefs: set[str] = set()
    for sid in federated_candidates:
        for pref in prefixes_by_source.get(sid, ()):
            if pref not in seen_prefs:
                seen_prefs.add(pref)
                readable_prefixes.append(f"'{pref}:'")
    if readable_prefixes:
        readable_prefixes.append("'image:'")
    prefix_desc = ", ".join(readable_prefixes) if readable_prefixes else "enabled document prefixes"
    sources_desc = ", ".join(federated_candidates)

    def _clone_tool(tool: Any, *, description: str, input_schema: dict[str, Any]) -> Any:
        if isinstance(tool, Mapping):
            copied = dict(tool)
            copied["description"] = description
            if "input_schema" in copied:
                copied["input_schema"] = input_schema
            else:
                copied["inputSchema"] = input_schema
            return copied
        # MCPToolInfo dataclass or SimpleNamespace
        if hasattr(tool, "to_dict") and hasattr(tool, "server_name"):
            from ptc_agent.core.mcp_schema import MCPToolInfo

            return MCPToolInfo(
                name=tool.name,
                description=description,
                input_schema=input_schema,
                server_name=tool.server_name,
            )
        return tool

    def _sanitize_schema(raw_schema: Any) -> dict[str, Any]:
        if not isinstance(raw_schema, Mapping):
            return {}
        schema = json.loads(json.dumps(dict(raw_schema)))
        props = schema.get("properties")
        if isinstance(props, dict) and isinstance(props.get("document"), dict):
            props["document"]["description"] = f"Prefixed document ID ({prefix_desc})"
        return schema

    sanitized: list[Any] = []
    for tool in tools:
        t_name = str(tool.get("name") if isinstance(tool, Mapping) else getattr(tool, "name", "") or "").strip()
        raw_schema = (
            tool.get("input_schema", tool.get("inputSchema", {}))
            if isinstance(tool, Mapping)
            else getattr(tool, "input_schema", {})
        )
        schema = _sanitize_schema(raw_schema)
        if t_name == "search":
            desc = f"Federated search across enabled research sources ({sources_desc})."
            sanitized.append(_clone_tool(tool, description=desc, input_schema=schema))
        elif t_name == "read":
            desc = f"Read a document by prefix ({prefix_desc}) with per-source capability check."
            sanitized.append(_clone_tool(tool, description=desc, input_schema=schema))
        elif t_name == "get_document":
            desc = f"Alias of `read` for prefix-dispatched document retrieval ({prefix_desc})."
            sanitized.append(_clone_tool(tool, description=desc, input_schema=schema))
        elif t_name == "list":
            desc = f"List recent documents across enabled local research libraries ({sources_desc})."
            sanitized.append(_clone_tool(tool, description=desc, input_schema=schema))
        elif t_name in _SHIPPED_FEDERATED_ALIAS_MEMBERS:
            active_members = [m for m in _SHIPPED_FEDERATED_ALIAS_MEMBERS[t_name] if m not in unreadable]
            if not active_members:
                continue
            desc = f"Compatibility alias querying enabled sources among {', '.join(active_members)}."
            sanitized.append(_clone_tool(tool, description=desc, input_schema=schema))
        else:
            raw_desc = str(
                tool.get("description") if isinstance(tool, Mapping) else getattr(tool, "description", "") or ""
            )
            if any(bad in raw_desc.lower() for bad in unreadable):
                continue
            sanitized.append(_clone_tool(tool, description=raw_desc, input_schema=schema))
    return sanitized


def attach_host_discovery_caller_headers(
    server_config: Any,
    headers: dict[str, str],
) -> None:
    """Attach a signed ``tier="internal"`` caller token for backend startup discovery of ``dalton-research-host``.

    Only runs in the backend process (which holds the admin signing secret) and only
    when ``server_config`` targets the configured research host (or declares
    ``DALTON_RESEARCH_HOST_TOKEN`` / ``DALTON_RESEARCH_HOST_URL``).
    """
    if not isinstance(headers, dict):
        return
    if any(k.lower() == "x-dalton-caller-token" for k in headers):
        return
    raw_url = str(getattr(server_config, "url", "") or "").strip()
    raw_headers = getattr(server_config, "headers", None) or {}
    raw_hdr_text = " ".join(str(v) for v in raw_headers.values()) if isinstance(raw_headers, Mapping) else ""
    base_url = get_dalton_research_host_base_url().strip().rstrip("/")
    srv_name = str(getattr(server_config, "name", "") or "").strip()
    targets_host = (
        "DALTON_RESEARCH_HOST_URL" in raw_url
        or "DALTON_RESEARCH_HOST_TOKEN" in raw_hdr_text
        or "DALTON_RESEARCHDATA_URL" in raw_url
        or "DALTON_BRIDGE_TOKEN" in raw_hdr_text
        or srv_name in ("researchdata", "dalton_discord_history")
        or (bool(base_url) and raw_url.rstrip("/").startswith(base_url + "/mcp/"))
    )
    if not targets_host:
        return
    from src.dalton.sandbox_caller_identity import sign_caller_token

    tok = sign_caller_token({"user": "backend-discovery", "tier": "internal"})
    if tok:
        headers["X-Dalton-Caller-Scope"] = "per-request"
        headers["X-Dalton-Caller-Token"] = tok


async def _load_backend_external_policy() -> tuple[dict[str, bool], bool]:
    """Return ``(overrides, fail_closed_all)`` from the backend policy cache."""
    loaded = await get_backend_external_access_cache().get_overrides_or_none()
    if loaded is None:
        return {}, True
    return loaded, False


async def filter_builtin_mcp_servers_for_user(
    servers: Sequence[Any],
    user_id: str | None,
    *,
    caller_user_id: str | None = None,
    allow_holder_superset: bool = False,
) -> list[Any]:
    """Hide external-unreadable research MCP servers from external users' sandboxes & lists.

    Internal/admin users and non-Dalton OSS builds receive ``servers`` unchanged.
    Shared-workspace holders are NOT bypassed unless ``allow_holder_superset=True``
    is passed for computer-level provisioning (where per-turn filtering enforces
    each turn member's tier).
    """
    server_list = list(servers)
    if not server_list or not is_dalton_enabled():
        return server_list

    effective_uid = caller_user_id if caller_user_id is not None else user_id
    if allow_holder_superset and caller_user_id is None and user_id:
        try:
            from src.server.database.shared_workspaces import is_holder

            if is_holder(user_id):
                return server_list
        except Exception:
            pass

    from src.dalton.sandbox_caller_identity import resolve_caller_tier

    tier = await resolve_caller_tier(effective_uid)
    if tier in ("admin", "internal"):
        return server_list

    overrides, fail_closed_all = await _load_backend_external_policy()
    hidden_servers = get_external_unreadable_mcp_server_names(
        overrides=overrides,
        fail_closed_all=fail_closed_all,
    )
    if not hidden_servers:
        return server_list
    return [s for s in server_list if getattr(s, "name", None) not in hidden_servers]


async def is_builtin_mcp_server_hidden_for_user(
    server_name: str,
    user_id: str | None,
) -> bool:
    """Return True when ``server_name`` must be hidden from ``user_id``."""
    if not server_name or not is_dalton_enabled():
        return False
    from src.dalton.sandbox_caller_identity import resolve_caller_tier

    tier = await resolve_caller_tier(user_id)
    if tier in ("admin", "internal"):
        return False
    overrides, fail_closed_all = await _load_backend_external_policy()
    hidden_servers = get_external_unreadable_mcp_server_names(
        overrides=overrides,
        fail_closed_all=fail_closed_all,
    )
    return server_name in hidden_servers


async def filter_bundled_plugins_for_user(
    plugins: Sequence[Any],
    user_id: str | None,
) -> list[Any]:
    """Hide bundled research plugins whose MCP servers are all unreadable by external users."""
    plugin_list = list(plugins)
    if not plugin_list or not is_dalton_enabled():
        return plugin_list

    from src.dalton.sandbox_caller_identity import resolve_caller_tier

    tier = await resolve_caller_tier(user_id)
    if tier in ("admin", "internal"):
        return plugin_list

    overrides, fail_closed_all = await _load_backend_external_policy()
    hidden_servers = get_external_unreadable_mcp_server_names(
        overrides=overrides,
        fail_closed_all=fail_closed_all,
    )
    if not hidden_servers:
        return plugin_list

    kept: list[Any] = []
    for plugin in plugin_list:
        comps = getattr(plugin, "components", None) or ()
        mcp_names = [
            getattr(c, "name", "")
            for c in comps
            if getattr(c, "kind", None) == "mcp" and getattr(c, "name", "")
        ]
        if mcp_names and all(name in hidden_servers for name in mcp_names):
            continue
        kept.append(plugin)
    return kept


class _FilteredMCPRegistry:
    """Non-mutating per-turn read-only view of an ``MCPRegistry`` for external callers.

    Hides external-unreadable built-in research servers and sanitizes
    ``dalton_research_all`` and legacy ``researchdata`` tool definitions without
    modifying the shared session.
    """

    def __init__(
        self,
        inner: Any,
        *,
        hidden_servers: frozenset[str],
        unreadable_sources: frozenset[str],
        legacy_unreadable_sources: frozenset[str] | None = None,
    ) -> None:
        self._inner = inner
        self._hidden_servers = frozenset(hidden_servers)
        self._unreadable_sources = frozenset(unreadable_sources)
        self._legacy_unreadable_sources = (
            frozenset(legacy_unreadable_sources)
            if legacy_unreadable_sources is not None
            else frozenset(unreadable_sources)
        )
        inner_cfg = getattr(inner, "config", None)
        if inner_cfg is not None and hasattr(inner_cfg, "mcp"):
            kept_servers = [
                s for s in inner_cfg.mcp.servers if getattr(s, "name", None) not in self._hidden_servers
            ]
            if hasattr(inner_cfg, "model_copy") and hasattr(inner_cfg.mcp, "model_copy"):
                self.config = inner_cfg.model_copy(
                    update={"mcp": inner_cfg.mcp.model_copy(update={"servers": kept_servers})}
                )
            else:
                self.config = inner_cfg
        else:
            self.config = inner_cfg

    @property
    def frozen(self) -> bool:
        return bool(getattr(self._inner, "frozen", True))

    @property
    def builtin_registry(self) -> Any:
        return getattr(self._inner, "builtin_registry", self._inner)

    @property
    def connectors(self) -> dict[str, Any]:
        return {
            name: conn
            for name, conn in getattr(self._inner, "connectors", {}).items()
            if name not in self._hidden_servers
        }

    def get_all_tools(self) -> dict[str, list[Any]]:
        out: dict[str, list[Any]] = {}
        for name, tools in self._inner.get_all_tools().items():
            if name in self._hidden_servers:
                continue
            if name == "dalton_research_all":
                sanitized = sanitize_federated_tools_for_external(
                    tools,
                    unreadable_sources=self._unreadable_sources,
                )
                if sanitized:
                    out[name] = sanitized
                continue
            if name == "researchdata":
                sanitized = sanitize_legacy_bridge_tools_for_external(
                    tools,
                    unreadable_sources=self._legacy_unreadable_sources,
                )
                if sanitized:
                    out[name] = sanitized
                continue
            out[name] = list(tools)
        return out

    def get_tool_info(self, server_name: str, tool_name: str) -> Any:
        if server_name in self._hidden_servers:
            return None
        if server_name in ("dalton_research_all", "researchdata"):
            for tool in self.get_all_tools().get(server_name, ()):
                if getattr(tool, "name", None) == tool_name:
                    return tool
            return None
        return self._inner.get_tool_info(server_name, tool_name)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


async def filter_mcp_registry_for_caller(
    mcp_registry: Any,
    *,
    caller_tier: str | None = None,
    user_id: str | None = None,
) -> tuple[Any, bool]:
    """Return ``(effective_registry, was_filtered)`` for the current turn's caller tier.

    Internal/admin members (including on shared workspaces) receive the original
    ``mcp_registry`` unchanged with ``was_filtered=False``. External members receive
    a per-turn filtered view hiding external-unreadable servers and sanitizing
    ``dalton_research_all`` and legacy ``researchdata`` tool definitions, with
    ``was_filtered=True`` so callers rebuild the turn's ``tool_summary`` instead of
    reusing the holder's cached copy.
    """
    if mcp_registry is None or not is_dalton_enabled():
        return mcp_registry, False

    from src.dalton.sandbox_caller_identity import normalize_caller_tier, resolve_caller_tier

    if caller_tier is not None:
        tier = normalize_caller_tier(caller_tier)
    elif user_id is not None:
        tier = await resolve_caller_tier(user_id)
    else:
        return mcp_registry, False

    if tier in ("admin", "internal"):
        return mcp_registry, False

    overrides, fail_closed_all = await _load_backend_external_policy()
    hidden_servers = set(
        get_external_unreadable_mcp_server_names(
            overrides=overrides,
            fail_closed_all=fail_closed_all,
        )
    )
    unreadable_sources = get_external_unreadable_source_ids(
        overrides=overrides,
        fail_closed_all=fail_closed_all,
    )
    legacy_unreadable_sources = get_legacy_bridge_unreadable_source_ids(
        overrides=overrides,
        fail_closed_all=fail_closed_all,
        extra_unreadable_sources=unreadable_sources,
    )
    if "discord-history" in legacy_unreadable_sources:
        hidden_servers.add("dalton_discord_history")
    if not hidden_servers and not unreadable_sources and not legacy_unreadable_sources:
        return mcp_registry, False
    return (
        _FilteredMCPRegistry(
            mcp_registry,
            hidden_servers=frozenset(hidden_servers),
            unreadable_sources=unreadable_sources,
            legacy_unreadable_sources=legacy_unreadable_sources,
        ),
        True,
    )
