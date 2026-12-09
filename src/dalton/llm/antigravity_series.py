"""Antigravity model series grouping and centralized default reasoning effort.

Pure stdlib at import time so standalone tools/skills can import this module
without backend or third-party dependencies.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

ANTIGRAVITY_PROVIDER = "antigravity-oauth"
MUSE_PROVIDER = "muse-oauth"
DERIVED_DISPLAY_NAME_MARKER = "_dalton_display_name_derived"

# Single source of truth for Antigravity upstream vendor quota pools
# (user decision 2026-11-21: models from the same vendor under one Antigravity
# account share one cooldown pool; other prefixes fall back to per-model keys).
ANTIGRAVITY_VENDOR_PREFIXES: tuple[tuple[str, str], ...] = (
    ("gemini-", "google"),
    ("claude-", "anthropic"),
    ("gpt-", "openai"),
)

# Single source of truth for per-series default reasoning effort across backend & UI
# (served to frontend via GET /api/v1/models).
ANTIGRAVITY_SERIES_DEFAULT_EFFORTS: dict[str, str] = {
    "gemini-4-neon": "high",
    "gemini-4-hydrogen": "high",
    "gemini-4-carbon": "medium",
}
FALLBACK_SERIES_DEFAULT_EFFORT = "medium"

# Read-only archived Antigravity series retained solely for historical usage
# aggregation (internal_usage_router & token_weekly_usage_tracker). Never
# included in build_antigravity_series_catalog() / selectable model pickers.
RETIRED_ANTIGRAVITY_USAGE_SERIES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("gemini-4-argon", ("low", "medium", "high"), "high"),
    ("gpt-oss-120b", ("medium",), "medium"),
)

# Canonical ladder matching src/llms/reasoning.py:REASONING_LEVELS.
REASONING_LEVELS: tuple[str, ...] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)

# English display labels for reasoning effort levels (aligned with web/src/locales/en-US.json).
EFFORT_DISPLAY_LABELS: dict[str, str] = {
    "none": "Off",
    "minimal": "Minimal",
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "Extra High",
    "max": "Max",
}

_OAUTH_SUFFIX = "-oauth"
_VERSION_PAIR_RE = re.compile(r"-(\d+)-(\d+)(?=-|$)")
_CAPACITY_TOKEN_RE = re.compile(r"^\d+[a-z]+$")


@dataclass(frozen=True)
class AntigravitySeriesEntry:
    """One collapsed Antigravity model series derived from the active catalog."""

    series_id: str
    series_prefix: str
    provider: str
    display_name: str
    qualified_display_name: str
    default_effort: str
    default_model: str
    efforts: list[str]
    variants: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "series_id": self.series_id,
            "series_prefix": self.series_prefix,
            "provider": self.provider,
            "display_name": self.display_name,
            "qualified_display_name": self.qualified_display_name,
            "default_effort": self.default_effort,
            "default_model": self.default_model,
            "efforts": list(self.efforts),
            "variants": dict(self.variants),
        }


def parse_antigravity_series(key: str) -> tuple[str, str | None] | None:
    """Split an Antigravity ``*-oauth`` model key into ``(series_prefix, effort)``.

    Returns ``None`` if ``key`` does not end with ``-oauth`` or has an empty stem.
    When the stem does not end with ``-<effort>`` from ``REASONING_LEVELS`` (e.g.
    ``gemini-2.5-pro-oauth``), returns ``(stem, None)``.
    """
    if not isinstance(key, str) or not key.endswith(_OAUTH_SUFFIX):
        return None
    stem = key[: -len(_OAUTH_SUFFIX)]
    if not stem:
        return None
    for effort in REASONING_LEVELS:
        suffix = f"-{effort}"
        if stem.endswith(suffix) and len(stem) > len(suffix):
            return stem[: -len(suffix)], effort
    return stem, None


def format_series_display_name(series_prefix: str) -> str:
    """Format a series prefix into its human-readable series name."""
    cleaned = _VERSION_PAIR_RE.sub(r" \1.\2", series_prefix).replace("-", " ")
    tokens = cleaned.split()
    formatted: list[str] = []
    for i, token in enumerate(tokens):
        low = token.lower()
        if low == "gpt" and i + 1 < len(tokens) and tokens[i + 1].lower() == "oss":
            formatted.append("GPT-OSS")
            continue
        if low == "oss" and i > 0 and tokens[i - 1].lower() == "gpt":
            continue
        if low == "gpt":
            formatted.append("GPT")
        elif low == "oss":
            formatted.append("OSS")
        elif _CAPACITY_TOKEN_RE.match(low):
            formatted.append(low.upper())
        else:
            formatted.append(token[0].upper() + token[1:])
    return " ".join(formatted)


def load_dalton_series_default_efforts(
    dalton_yaml_path: Path | None = None,
) -> dict[str, str]:
    """Return per-series default efforts, overlaid with ``llm.antigravity_series_default_efforts`` from ``dalton.yaml``."""
    merged = dict(ANTIGRAVITY_SERIES_DEFAULT_EFFORTS)
    path = dalton_yaml_path or (Path(__file__).resolve().parents[1] / "dalton.yaml")
    if not path.exists():
        return merged
    try:
        import yaml

        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return merged
    if not isinstance(raw, Mapping):
        return merged
    llm_block = raw.get("llm")
    if not isinstance(llm_block, Mapping):
        return merged
    overrides = llm_block.get("antigravity_series_default_efforts")
    if isinstance(overrides, Mapping):
        for prefix, effort in overrides.items():
            if isinstance(prefix, str) and isinstance(effort, str) and effort in REASONING_LEVELS:
                merged[prefix] = effort
    return merged


def resolve_series_default_effort(
    series_prefix: str,
    efforts: Sequence[str],
    *,
    default_efforts: Mapping[str, str] | None = None,
    dalton_yaml_path: Path | None = None,
) -> str:
    """Resolve the default effort for ``series_prefix`` within available ``efforts``.

    Uses the centralized series default (with optional ``dalton.yaml`` override)
    and falls back using the same step-down clamping rule as
    ``clamp_reasoning_effort`` when the configured default is absent from
    ``efforts``.
    """
    efforts_map = (
        default_efforts
        if default_efforts is not None
        else load_dalton_series_default_efforts(dalton_yaml_path=dalton_yaml_path)
    )
    target = efforts_map.get(series_prefix, FALLBACK_SERIES_DEFAULT_EFFORT)
    if target not in REASONING_LEVELS:
        target = FALLBACK_SERIES_DEFAULT_EFFORT

    ordered = [lv for lv in REASONING_LEVELS if lv in efforts]
    if not ordered:
        return target
    if target in ordered:
        return target

    ceiling = REASONING_LEVELS.index(target)
    at_or_below = [lv for lv in ordered if REASONING_LEVELS.index(lv) <= ceiling]
    return at_or_below[-1] if at_or_below else ordered[0]


def _extract_llm_config(model_config: Any) -> Mapping[str, Any] | None:
    if model_config is None:
        return None
    if isinstance(model_config, Mapping):
        return model_config
    llm_cfg = getattr(model_config, "llm_config", None)
    return llm_cfg if isinstance(llm_cfg, Mapping) else None


def build_antigravity_series_catalog(
    model_config: Any,
    *,
    default_efforts: Mapping[str, str] | None = None,
    dalton_yaml_path: Path | None = None,
    series_overrides: Mapping[str, Any] | None = None,
    dalton_meta: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Aggregate visible built-in ``antigravity-oauth`` entries by series prefix.

    Honors catalog ``series_overrides`` (per-series ``default_effort`` / ``display_name``)
    and ``dalton_meta.<key>.series`` when provided (§5.2 #2).
    """
    llm_config = _extract_llm_config(model_config)
    if not llm_config:
        return []

    efforts_map = dict(
        default_efforts
        if default_efforts is not None
        else load_dalton_series_default_efforts(dalton_yaml_path=dalton_yaml_path)
    )
    overrides = series_overrides if isinstance(series_overrides, Mapping) else {}
    for s_prefix, s_cfg in overrides.items():
        if isinstance(s_cfg, Mapping):
            ov_eff = s_cfg.get("default_effort")
            if isinstance(ov_eff, str) and ov_eff in REASONING_LEVELS:
                efforts_map[str(s_prefix)] = ov_eff
        elif isinstance(s_cfg, str) and s_cfg in REASONING_LEVELS:
            efforts_map[str(s_prefix)] = s_cfg

    meta_map = dalton_meta if isinstance(dalton_meta, Mapping) else {}

    grouped: dict[str, dict[str, str]] = {}
    for key, entry in llm_config.items():
        if not isinstance(key, str) or not isinstance(entry, Mapping):
            continue
        if entry.get("provider") != ANTIGRAVITY_PROVIDER:
            continue
        if entry.get("visible") is False or entry.get("retired"):
            continue
        parsed = parse_antigravity_series(key)
        if parsed is None:
            continue
        series_prefix, effort = parsed
        meta_entry = meta_map.get(key)
        if isinstance(meta_entry, Mapping) and isinstance(meta_entry.get("series"), str):
            explicit_series = meta_entry["series"].strip()
            if explicit_series:
                series_prefix = explicit_series
        if effort is None:
            continue
        grouped.setdefault(series_prefix, {})[effort] = key

    result: list[dict[str, Any]] = []
    for series_prefix, raw_variants in grouped.items():
        efforts = [lv for lv in REASONING_LEVELS if lv in raw_variants]
        if not efforts:
            continue
        variants = {lv: raw_variants[lv] for lv in efforts}
        default_effort = resolve_series_default_effort(
            series_prefix,
            efforts,
            default_efforts=efforts_map,
        )
        ov_cfg = overrides.get(series_prefix)
        custom_display = (
            str(ov_cfg.get("display_name") or "").strip()
            if isinstance(ov_cfg, Mapping)
            else ""
        )
        display_name = custom_display or format_series_display_name(series_prefix)
        entry = AntigravitySeriesEntry(
            series_id=f"{ANTIGRAVITY_PROVIDER}:{series_prefix}",
            series_prefix=series_prefix,
            provider=ANTIGRAVITY_PROVIDER,
            display_name=display_name,
            qualified_display_name=f"{display_name} (Antigravity)",
            default_effort=default_effort,
            default_model=variants[default_effort],
            efforts=efforts,
            variants=variants,
        )
        result.append(entry.to_dict())
    return result


def retired_antigravity_usage_series() -> list[dict[str, Any]]:
    """Return read-only series entries for retired Antigravity models (usage analytics only)."""
    result: list[dict[str, Any]] = []
    for series_prefix, efforts_tuple, default_effort in RETIRED_ANTIGRAVITY_USAGE_SERIES:
        efforts = [lv for lv in REASONING_LEVELS if lv in efforts_tuple]
        variants = {lv: f"{series_prefix}-{lv}{_OAUTH_SUFFIX}" for lv in efforts}
        display_name = format_series_display_name(series_prefix)
        entry = AntigravitySeriesEntry(
            series_id=f"{ANTIGRAVITY_PROVIDER}:{series_prefix}",
            series_prefix=series_prefix,
            provider=ANTIGRAVITY_PROVIDER,
            display_name=display_name,
            qualified_display_name=f"{display_name} (Antigravity)",
            default_effort=default_effort,
            default_model=variants[default_effort],
            efforts=efforts,
            variants=variants,
        )
        result.append(entry.to_dict())
    return result


def build_antigravity_usage_series_catalog(
    model_config: Any,
    *,
    dalton_meta: Mapping[str, Any] | None = None,
    series_overrides: Mapping[str, Any] | None = None,
    default_efforts: Mapping[str, str] | None = None,
    dalton_yaml_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Build active Antigravity series plus read-only retired series for historical usage aggregation."""
    active = build_antigravity_series_catalog(
        model_config,
        dalton_meta=dalton_meta,
        series_overrides=series_overrides,
        default_efforts=default_efforts,
        dalton_yaml_path=dalton_yaml_path,
    )
    seen_ids = {row["series_id"] for row in active}
    for retired in retired_antigravity_usage_series():
        if retired["series_id"] not in seen_ids:
            active.append(retired)
            seen_ids.add(retired["series_id"])
    return active


def resolve_antigravity_effort_model(
    model_name: str,
    effort: str,
    *,
    model_config: Any = None,
    allowed_filter: Callable[[str], bool] | None = None,
) -> tuple[str, str] | None:
    """Map a built-in Antigravity suffixed model + requested ``effort`` to the matching variant.

    Antigravity encodes reasoning effort in the model key (e.g.
    ``gemini-4-neon-high-oauth`` -> ``gemini-4-neon-low-oauth``). When
    ``allowed_filter`` is provided, only variants satisfying it are eligible;
    unavailable or disallowed levels fall back to the closest allowed level in
    the same series (stepping down first, then up). Returns
    ``(target_model_name, chosen_effort)`` or ``None`` if ``model_name`` is not
    a built-in suffixed Antigravity series model, ``effort`` is not a known
    reasoning level, or no variant in the series is allowed.
    """
    if not isinstance(model_name, str) or not isinstance(effort, str):
        return None
    if effort not in REASONING_LEVELS:
        return None
    parsed = parse_antigravity_series(model_name)
    if parsed is None:
        return None
    series_prefix, current_effort = parsed
    if current_effort is None:
        return None

    llm_cfg = _extract_llm_config(model_config)
    if llm_cfg is None:
        try:
            from src.llms.llm import LLM

            llm_cfg = _extract_llm_config(LLM.get_model_config())
        except Exception:
            llm_cfg = None
    if llm_cfg is None:
        return None

    source_entry = llm_cfg.get(model_name)
    if not isinstance(source_entry, Mapping) or source_entry.get("provider") != ANTIGRAVITY_PROVIDER:
        return None

    raw_variants: dict[str, str] = {}
    for key, entry in llm_cfg.items():
        if not isinstance(key, str) or not isinstance(entry, Mapping):
            continue
        if entry.get("provider") != ANTIGRAVITY_PROVIDER:
            continue
        if entry.get("visible") is False or entry.get("retired"):
            continue
        key_parsed = parse_antigravity_series(key)
        if key_parsed is None:
            continue
        key_prefix, key_effort = key_parsed
        if key_prefix == series_prefix and key_effort is not None:
            if allowed_filter is not None and not allowed_filter(key):
                continue
            raw_variants[key_effort] = key

    ordered = [lv for lv in REASONING_LEVELS if lv in raw_variants]
    if not ordered:
        return None
    if effort in raw_variants:
        chosen = effort
    else:
        ceiling = REASONING_LEVELS.index(effort)
        at_or_below = [lv for lv in ordered if REASONING_LEVELS.index(lv) <= ceiling]
        chosen = at_or_below[-1] if at_or_below else ordered[0]
    return raw_variants[chosen], chosen


def is_builtin_antigravity_variant(
    model_name: str | None,
    *,
    model_config: Any = None,
    model_pref: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when ``model_name`` is a built-in suffixed Antigravity variant.

    A built-in Antigravity variant encodes reasoning effort in its model key
    (e.g. ``gemini-4-neon-low-oauth``) and is not shadowed by a user custom
    model of the same name.
    """
    if not isinstance(model_name, str) or not model_name:
        return False
    parsed = parse_antigravity_series(model_name)
    if parsed is None or parsed[1] is None:
        return False
    if isinstance(model_pref, Mapping):
        customs = model_pref.get("custom_models")
        if isinstance(customs, list):
            for entry in customs:
                if isinstance(entry, Mapping) and entry.get("name") == model_name:
                    return False

    llm_cfg = _extract_llm_config(model_config)
    if llm_cfg is None:
        try:
            from src.llms.llm import LLM

            llm_cfg = _extract_llm_config(LLM.get_model_config())
        except Exception:
            llm_cfg = None
    if llm_cfg is None:
        return False

    entry = llm_cfg.get(model_name)
    return isinstance(entry, Mapping) and entry.get("provider") == ANTIGRAVITY_PROVIDER


def quota_cooldown_target(
    provider: str,
    model_name: str,
    *,
    is_custom: bool = False,
    model_config: Any = None,
) -> tuple[Literal["vendor", "model"], str]:
    """Return ``("vendor", vendor)`` for built-in Antigravity models, else ``("model", model_name)``.

    Under one Antigravity OAuth account, built-in models from the same upstream
    vendor share one quota pool (Google Gemini, Anthropic Claude, OpenAI GPT).
    Unknown prefixes, user-defined custom models (including custom entries that
    shadow a built-in name), and all other providers remain scoped per model.
    """
    if provider != ANTIGRAVITY_PROVIDER or is_custom or not model_name:
        return ("model", model_name)

    llm_cfg = _extract_llm_config(model_config)
    if llm_cfg is None:
        try:
            from src.llms.llm import LLM

            llm_cfg = _extract_llm_config(LLM.get_model_config())
        except Exception:
            llm_cfg = None
    if llm_cfg is None:
        return ("model", model_name)

    entry = llm_cfg.get(model_name)
    if not isinstance(entry, Mapping) or entry.get("provider") != ANTIGRAVITY_PROVIDER:
        return ("model", model_name)

    raw_model_id = entry.get("model_id")
    probe_id = (
        raw_model_id.lower()
        if isinstance(raw_model_id, str) and raw_model_id
        else model_name.lower()
    )
    for prefix, vendor in ANTIGRAVITY_VENDOR_PREFIXES:
        if probe_id.startswith(prefix):
            return ("vendor", vendor)

    return ("model", model_name)


def _lookup_catalog_entry(model_config: Any, key: str) -> Mapping[str, Any] | None:
    """Safely look up a model entry from a ``ModelConfig`` instance or dict."""
    if not key or model_config is None:
        return None
    if isinstance(model_config, Mapping):
        entry = model_config.get(key)
        return entry if isinstance(entry, Mapping) else None
    getter = getattr(model_config, "get_model_config", None)
    if callable(getter):
        try:
            entry = getter(key)
            return entry if isinstance(entry, Mapping) else None
        except Exception:
            return None
    llm_cfg = getattr(model_config, "llm_config", None)
    if isinstance(llm_cfg, Mapping):
        entry = llm_cfg.get(key)
        return entry if isinstance(entry, Mapping) else None
    return None


def _clean_str(value: Any) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return None


def format_effort_display_label(effort: str) -> str:
    """Format a reasoning effort level into its canonical display word (e.g. ``xhigh`` -> ``Extra High``)."""
    cleaned = _clean_str(effort)
    if not cleaned:
        return ""
    return EFFORT_DISPLAY_LABELS.get(cleaned.lower(), cleaned[0].upper() + cleaned[1:])


def _strip_effort_suffix(display_name: str, effort: str | None) -> str:
    """Strip a trailing `` · <Effort>`` suffix when it matches ``effort``."""
    if not effort:
        return display_name
    label = format_effort_display_label(effort)
    suffix = f" · {label}" if label else ""
    if suffix and display_name.endswith(suffix) and len(display_name) > len(suffix):
        return display_name[: -len(suffix)].strip()
    return display_name


def derive_catalog_model_display_name(
    key: str,
    entry: Mapping[str, Any] | None,
    llm_config: Any = None,
    *,
    provider: str | None = None,
    series_overrides: Mapping[str, Any] | None = None,
    dalton_meta: Mapping[str, Any] | None = None,
    include_effort: bool = True,
) -> str:
    """Pure display-name derivation rule shared by catalog compilation and display helpers.

    Precedence:
    1. Explicit non-empty ``entry["display_name"]`` wins (stripping the trailing
       `` · <Effort>`` suffix when ``include_effort`` is False on an Antigravity variant).
    2. For ``antigravity-oauth`` keys, derive ``(series_prefix, parsed_effort)`` via
       ``parse_antigravity_series`` (honoring ``dalton_meta.<key>.series`` and
       ``series_overrides.<prefix>.display_name``), inherit any base entry's
       ``display_name``, else format the series prefix. When ``include_effort`` is
       True and ``parsed_effort`` is present, format as ``"<Series> · <Effort>"``.
    3. For ``muse-oauth`` keys, inherit a cross-provider base entry's ``display_name``
       by ``model_id`` (or ``-oauth``-stripped key), else format the stem.
    4. For all other models, inherit a cross-provider base entry's ``display_name``
       by ``model_id`` when present, else format ``model_id`` (or ``key`` with
       trailing ``-oauth`` stripped).
    """
    entry_map = entry if isinstance(entry, Mapping) else {}
    resolved_provider = _clean_str(provider) or _clean_str(entry_map.get("provider"))
    raw_entry_display = _clean_str(entry_map.get("display_name"))
    entry_display = (
        None
        if raw_entry_display is None or raw_entry_display == key
        else raw_entry_display
    )

    if entry_display is not None:
        if not include_effort and resolved_provider == ANTIGRAVITY_PROVIDER:
            parsed = parse_antigravity_series(key)
            if parsed is not None and parsed[1] is not None:
                return _strip_effort_suffix(entry_display, parsed[1])
        return entry_display

    if resolved_provider == ANTIGRAVITY_PROVIDER:
        parsed = parse_antigravity_series(key)
        if parsed is not None:
            series_prefix, parsed_effort = parsed
            meta_entry = dalton_meta.get(key) if isinstance(dalton_meta, Mapping) else None
            if isinstance(meta_entry, Mapping) and isinstance(meta_entry.get("series"), str):
                explicit_series = meta_entry["series"].strip()
                if explicit_series:
                    series_prefix = explicit_series
            ov_cfg = (
                series_overrides.get(series_prefix)
                if isinstance(series_overrides, Mapping)
                else None
            )
            custom_series_name = (
                _clean_str(ov_cfg.get("display_name")) if isinstance(ov_cfg, Mapping) else None
            )
            if custom_series_name:
                series_name = custom_series_name
            else:
                base_entry = _lookup_catalog_entry(llm_config, series_prefix)
                base_display = (
                    _clean_str(base_entry.get("display_name"))
                    if base_entry is not None
                    else None
                )
                series_name = base_display or format_series_display_name(series_prefix)
            if include_effort and parsed_effort is not None:
                effort_label = format_effort_display_label(parsed_effort)
                return f"{series_name} · {effort_label}" if effort_label else series_name
            return series_name

    if resolved_provider == MUSE_PROVIDER:
        stem = _clean_str(entry_map.get("model_id"))
        if stem is None and key.endswith(_OAUTH_SUFFIX):
            stem = _clean_str(key[: -len(_OAUTH_SUFFIX)])
        if stem:
            if stem != key:
                base_entry = _lookup_catalog_entry(llm_config, stem)
                base_prov = (
                    _clean_str(base_entry.get("provider")) if base_entry is not None else None
                )
                base_display = (
                    _clean_str(base_entry.get("display_name"))
                    if base_entry is not None and base_prov != resolved_provider
                    else None
                )
                if base_display and base_display != stem:
                    return base_display
            return format_series_display_name(stem)

    model_id = _clean_str(entry_map.get("model_id"))
    same_provider_collision = False
    if model_id and model_id != key:
        base_entry = _lookup_catalog_entry(llm_config, model_id)
        base_prov = _clean_str(base_entry.get("provider")) if base_entry is not None else None
        if base_entry is not None and base_prov == resolved_provider:
            same_provider_collision = True
        elif base_entry is not None:
            base_display = _clean_str(base_entry.get("display_name"))
            # A stored name equal to the base entry's own key is a placeholder, not a name.
            if base_display and base_display != model_id:
                return base_display

    stem = (_clean_str(key) if same_provider_collision else (model_id or _clean_str(key))) or ""
    if stem.endswith(_OAUTH_SUFFIX) and len(stem) > len(_OAUTH_SUFFIX):
        stem = stem[: -len(_OAUTH_SUFFIX)]
    return format_series_display_name(stem) if stem else key


def resolve_catalog_model_display(
    key: str,
    *,
    provider: str | None = None,
    effort: str | None = None,
    display_name: str | None = None,
    model_config: Any = None,
    only_when_catalog_lacks_visible_name: bool = False,
) -> tuple[str | None, str | None, str | None]:
    """Resolve ``(provider, effort, display_name)`` for a catalog model key.

    Delegates display-name derivation to ``derive_catalog_model_display_name``
    with ``include_effort=False`` (since ``effort`` is returned separately).
    When ``only_when_catalog_lacks_visible_name`` is True, omits ``display_name``
    if the catalog already ships a visible entry with a ``display_name``.
    """
    resolved_provider = _clean_str(provider)
    resolved_effort = _clean_str(effort)
    resolved_display = _clean_str(display_name)

    mc = model_config
    if mc is None:
        try:
            from src.llms.llm import LLM

            mc = LLM.get_model_config()
        except Exception:
            mc = None

    entry = _lookup_catalog_entry(mc, key)
    if resolved_provider is None and entry is not None:
        resolved_provider = _clean_str(entry.get("provider"))

    entry_display = _clean_str(entry.get("display_name")) if entry is not None else None
    entry_has_authored_display = (
        entry_display is not None
        and entry_display != key
        and not bool(entry.get(DERIVED_DISPLAY_NAME_MARKER))
    )
    entry_visible = entry.get("visible") is not False if entry is not None else False

    if resolved_provider == ANTIGRAVITY_PROVIDER:
        parsed = parse_antigravity_series(key)
        if parsed is not None and resolved_effort is None and parsed[1] is not None:
            resolved_effort = parsed[1]

    if resolved_display is None:
        if entry is not None or resolved_provider in (ANTIGRAVITY_PROVIDER, MUSE_PROVIDER):
            resolved_display = derive_catalog_model_display_name(
                key,
                entry,
                mc,
                provider=resolved_provider,
                include_effort=False,
            )

    if (
        only_when_catalog_lacks_visible_name
        and _clean_str(display_name) is None
        and entry_has_authored_display
        and entry_visible
    ):
        resolved_display = None

    return resolved_provider, resolved_effort, resolved_display
