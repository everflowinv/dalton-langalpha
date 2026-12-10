"""
Request and response models for Automations API.

Defines Pydantic models for creating, updating, listing, and viewing
automations and their execution history.
"""

import re
from datetime import UTC, datetime
from enum import Enum
# DALTON-HOOK(company-automations): discriminated agent and script response types
from typing import Annotated, Any, Dict, List, Literal, Optional, Union
from uuid import UUID

from croniter import croniter
from market_protocol import display_spelling
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

# DALTON-HOOK(execution-data-gaps): share execution data_gaps type and parser from Dalton
from src.dalton.automations.execution_data_gaps_types import OptionalExecutionDataGaps
# DALTON-HOOK(automation-effort): share canonical reasoning effort literal with automation models
from src.llms.reasoning import ReasoningLevel
from src.server.utils.error_sanitization import validation_error_text
from src.utils.timezone_utils import zone_or_none


# =============================================================================
# Price Trigger Models
# =============================================================================


class MarketType(str, Enum):
    """Market type for price-triggered automations."""
    STOCK = "stock"
    INDEX = "index"


class PriceConditionType(str, Enum):
    """Supported price condition types (extensible)."""
    PRICE_ABOVE = "price_above"
    PRICE_BELOW = "price_below"
    PCT_CHANGE_ABOVE = "pct_change_above"
    PCT_CHANGE_BELOW = "pct_change_below"


class PriceCondition(BaseModel):
    """A single price condition to evaluate."""
    type: PriceConditionType
    value: float = Field(..., gt=0, description="Threshold: dollar amount or percentage")
    reference: Literal["previous_close", "day_open"] = Field(
        default="previous_close",
        description="Reference price for percentage conditions",
    )


class RetriggerMode(str, Enum):
    """How the automation re-arms after triggering."""
    ONE_SHOT = "one_shot"
    RECURRING = "recurring"


class RetriggerConfig(BaseModel):
    """Retrigger behavior configuration."""
    mode: RetriggerMode = RetriggerMode.ONE_SHOT
    cooldown_seconds: Optional[int] = Field(
        default=None,
        description="Cooldown period in seconds for 'recurring' mode. "
        "None = default to next trading day. Minimum 4 hours (14400s) when set.",
    )

    @field_validator("mode", mode="before")
    @classmethod
    def normalize_cooldown_mode(cls, v):
        """Backward compat: 'cooldown' -> 'recurring'."""
        if v == "cooldown":
            return "recurring"
        return v

    @model_validator(mode="after")
    def validate_cooldown(self):
        if self.mode == RetriggerMode.ONE_SHOT:
            self.cooldown_seconds = None
        elif self.mode == RetriggerMode.RECURRING and self.cooldown_seconds is not None:
            if self.cooldown_seconds < 14400:
                raise ValueError("cooldown_seconds must be >= 14400 (4 hours) when set")
        return self


# Display-style aliases → canonical bare symbols
_DISPLAY_ALIASES: dict[str, str] = {"GSPC": "SPX", "IXIC": "COMP"}

# Canonical bare symbols that are indices (for auto-detection)
_INDEX_SYMBOLS: set[str] = {"SPX", "DJI", "COMP", "NDX", "RUT", "VIX"}


def bare_alert_listing(symbol: str) -> tuple[str, MarketType]:
    """``(symbol, market)`` a price alert reads a bare, display-spelled symbol as.

    The same folding ``PriceTriggerConfig`` applies, shared so a market-watch
    target names what an automation would: GSPC is SPX, and a known index
    family is the index, since as a stock it names a ticker with no prices.
    """
    bare = _DISPLAY_ALIASES.get(symbol, symbol)
    return bare, MarketType.INDEX if bare in _INDEX_SYMBOLS else MarketType.STOCK


class PriceTriggerConfig(BaseModel):
    """Configuration stored in trigger_config for price-triggered automations."""
    symbol: str = Field(..., min_length=1, max_length=10, description="Ticker symbol (bare, e.g. 'AAPL' or 'SPX')")
    market: MarketType = Field(default=MarketType.STOCK, description="Market type: 'stock' or 'index'")
    conditions: List[PriceCondition] = Field(
        ..., min_length=1,
        description="Price conditions to evaluate (AND logic for multiple)",
    )
    retrigger: RetriggerConfig = Field(default_factory=RetriggerConfig)

    @field_validator("symbol")
    @classmethod
    def validate_bare_symbol(cls, v: str) -> str:
        """Reject prefixed symbols and normalize display aliases.

        Spelled first, so a padded or full-width entry (" ^GSPC", "＾GSPC",
        "GSPC ") meets the same checks and aliases as its plain form.
        """
        spelled = display_spelling(v)
        for prefix in ("I:", "^"):
            if spelled.startswith(prefix):
                bare = spelled[len(prefix):]
                raise ValueError(f"Use bare symbol (e.g. '{bare}', not '{spelled}')")
        return _DISPLAY_ALIASES.get(spelled, spelled)

    @model_validator(mode="after")
    def infer_market_from_symbol(self):
        """Auto-set market=INDEX when symbol is a known index."""
        if self.symbol in _INDEX_SYMBOLS:
            self.market = MarketType.INDEX
        return self


# =============================================================================
# Delivery Config
# =============================================================================


class DeliveryConfig(BaseModel):
    """Delivery configuration — which methods to use for result delivery."""
    methods: List[str] = Field(
        default_factory=list,
        description="Delivery methods to enable: 'slack', etc."
    )

    @field_validator("methods")
    @classmethod
    def _drop_blanks(cls, methods: List[str]) -> List[str]:
        # As ``parse_delivery`` does for the agent's forms: a blank entry names
        # no app or chat, so a save would ask the messaging service to check
        # nothing and report its refusal as a failed check.
        return [m.strip() for m in methods if m.strip()]


class DeliveryDefaultUpdate(BaseModel):
    """A workspace's default chat on one app, where an entry naming only the
    app delivers. A null address clears it."""

    workspace_id: UUID
    platform: str = Field(..., min_length=1, max_length=32)
    address: Optional[str] = Field(None, max_length=500)


#: How many delivery entries an automation holds, and how long one may be:
#: the count the messaging service takes when a run hands it the entries, and
#: the length it checks a chat at when a save names one.
MAX_DELIVERY_ENTRIES = 20
MAX_DELIVERY_ENTRY_CHARS = 256


def delivery_overflow(methods: List[str]) -> List[tuple[str, str]]:
    """Each delivery entry past the limits, with why: one longer than an
    entry may be, and every one past the count an automation holds. A run
    whose entries the messaging service refuses delivers none of them there,
    so a save refuses them instead."""
    too_long = [
        (m, f"longer than {MAX_DELIVERY_ENTRY_CHARS} characters")
        for m in methods
        if len(m) > MAX_DELIVERY_ENTRY_CHARS
    ]
    too_many = [
        (m, f"past the limit of {MAX_DELIVERY_ENTRIES} entries")
        for m in methods[MAX_DELIVERY_ENTRIES:]
    ]
    return too_long + too_many


def _entry_shown(entry: str) -> str:
    return entry if len(entry) <= 40 else entry[:39] + "…"


def parse_delivery(value: Any) -> Dict[str, List[str]]:
    """Delivery as the agent writes it, a list or a comma-separated string, as
    the stored ``delivery_config``."""
    if isinstance(value, str):
        methods = [m.strip() for m in value.split(",") if m.strip()]
    # Blanks drop as in the string form: the old tool stored "slack," as ["slack", ""].
    elif isinstance(value, list) and all(isinstance(m, str) for m in value):
        methods = [m.strip() for m in value if m.strip()]
    else:
        raise ValueError('must be a list of delivery methods, e.g. ["slack"], or [] for none')
    overflow = delivery_overflow(methods)
    if overflow:
        raise ValueError(
            "; ".join(f"{_entry_shown(entry)!r}: {why}" for entry, why in overflow)
        )
    return {"methods": methods}


# =============================================================================
# Thread, clock and run time
# =============================================================================


def thread_fields(value: Any, current_thread_id: Optional[str]) -> Dict[str, Any]:
    """Where runs post, as the agent names it, as the row's two thread fields.

    "persistent" is the automation's own thread, which its first run creates,
    so it clears any pinned conversation; "current" pins the conversation the
    agent is writing from.
    """
    if value == "new":
        return {"thread_strategy": "new", "conversation_thread_id": None}
    if value == "persistent":
        return {"thread_strategy": "continue", "conversation_thread_id": None}
    if value == "current":
        if not current_thread_id:
            raise ValueError('"current" needs a conversation thread, and this run has none')
        return {"thread_strategy": "continue", "conversation_thread_id": str(current_thread_id)}
    if isinstance(value, str):
        try:
            return {"thread_strategy": "continue", "conversation_thread_id": str(UUID(value))}
        except ValueError:
            pass
    raise ValueError('must be "new", "persistent", "current" or a thread id')


def in_own_thread(row: Dict[str, Any]) -> bool:
    """Whether the row's runs continue in the automation's own thread, the
    one "persistent" names. Its first run pins the thread it creates, so a
    pin alone does not tell it from a pinned conversation; ``owns_thread``
    does."""
    if row.get("thread_strategy") != "continue":
        return False
    return not row.get("conversation_thread_id") or bool(row.get("owns_thread"))


# Zones that read as a region's clock but hold one offset all year, so a
# 9:00 "EST" automation runs at 10:00 New York time all summer.
_FIXED_OFFSET_ZONES = {
    "EST": "America/New_York",
    "MST": "America/Denver (or America/Phoenix, which keeps MST all year)",
}


def region_zone(name: str) -> str:
    """Refuse a fixed-offset zone the agent writes, which it picks for a
    region by mistake. A zone the user chose, on the page or in their
    profile, is theirs to keep."""
    if name in _FIXED_OFFSET_ZONES:
        raise ValueError(
            f"{name!r} is a fixed offset that ignores daylight saving; use a region zone "
            f"such as {_FIXED_OFFSET_ZONES[name]}"
        )
    return name


def on_clock(value: datetime, tz_name: Optional[str]) -> str:
    """A time on an automation's clock, to the second, with its offset."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(zone_or_none(tz_name or "UTC") or UTC).isoformat(timespec="seconds")


_DATE_ONLY = re.compile(r"\d{4}-?\d{2}-?\d{2}")


def run_time(text: str) -> datetime:
    """A one-time run's ISO time as the agent writes it, naive when it names
    no offset: the caller reads that on the clock it means. A bare date is
    refused, since it would run at midnight."""
    if _DATE_ONLY.fullmatch(text.strip()):
        raise ValueError(
            f"{text!r} has no time of day, which would run at midnight; write one, "
            f"e.g. {text.strip()}T09:00:00"
        )
    try:
        return datetime.fromisoformat(text.strip())
    except ValueError:
        raise ValueError(f"not an ISO datetime: {text!r}") from None


def future_run(when: datetime, tz_name: Optional[str]) -> datetime:
    """Refuse a one-time run the agent sets in the past, which the scheduler
    would fire the moment it is saved. ``tz_name`` is the clock the refusal
    shows both times on."""
    now = datetime.now(UTC)
    if (when if when.tzinfo else when.replace(tzinfo=UTC)) >= now:
        return when
    where = "on this automation's clock" if tz_name else "in UTC"
    raise ValueError(
        f"{on_clock(when, tz_name)} has already passed (it is {on_clock(now, tz_name)} {where}); "
        "set a future time"
    )


# =============================================================================
# Request Models
# =============================================================================


TriggerType = Literal["cron", "once", "price"]

# The schedule field each kind of trigger reads, and reads alone.
SCHEDULE_FIELD: Dict[str, str] = {
    "cron": "cron_expression",
    "once": "next_run_at",
    "price": "trigger_config",
}

# A crypto, currency or futures symbol is refused: the monitor has no feed
# for any of them, so it would be saved as a stock that never quotes. Bare
# bases stay allowed: BTC and ETH are also US-listed fund tickers.
_PAIR_QUOTES = ("USD", "USDT", "USDC", "EUR", "GBP", "JPY")
_CRYPTO_BASES = ("BTC", "ETH", "SOL", "XRP", "DOGE", "ADA", "LTC", "BNB", "AVAX", "DOT", "LINK", "SHIB")


def is_pair_symbol(symbol: str) -> bool:
    s = symbol.upper()
    if s.startswith(("X:", "C:")) or s.endswith(("=X", "=F")):
        return True
    if s.partition("-")[2] in _PAIR_QUOTES:
        return True
    return any(s == base + quote for base in _CRYPTO_BASES for quote in _PAIR_QUOTES)


def is_unsuffixed_code(symbol: str) -> bool:
    """A bare number: an Asian exchange's code without its suffix (.SH, .HK, .T ...).

    No US ticker is all digits, yet a bare spelling reads as a US listing, so
    600519 would be saved watching a New York stock that never quotes.
    """
    return symbol.isascii() and symbol.isdigit()


# Each field's name and cycle: a step up to the cycle is a steady interval
# (*/60 minutes is hourly); a longer one matches once per cycle.
_CRON_FIELDS = (("minute", 60), ("hour", 24), ("day-of-month", 31), ("month", 12), ("day-of-week", 7))


def _refuse_misread_cron(expression: str) -> None:
    """Refuse cron croniter accepts but reads differently than it looks.

    A sixth field is seconds to croniter and the first field to Quartz, so
    ``0 0 9 * * 5`` meant as Fridays at 9:00 runs on the 9th at 00:00:05. A
    step longer than its field's cycle (``*/90`` minutes) matches once per
    cycle, not every 90 minutes.
    """
    if expression.startswith("@"):
        return
    fields = expression.split()
    if len(fields) != 5:
        raise ValueError(
            f"'{expression}' has {len(fields)} fields; use five: minute hour day-of-month month "
            "day-of-week (seconds aren't supported)"
        )
    for value, (label, cycle) in zip(fields, _CRON_FIELDS):
        for part in value.split(","):
            step = part.partition("/")[2]
            if step.isdigit() and int(step) > cycle:
                raise ValueError(
                    f"'{expression}': a /{step} step is longer than the {label} field's cycle of "
                    f"{cycle}, so it matches once per cycle. Cron steps only within one field; "
                    "list the times instead"
                )


class _ScheduleFields(BaseModel):
    """The schedule fields, which a create and an update check the same way."""

    timezone: Optional[str] = Field(
        default=None, max_length=100, description="IANA timezone (e.g., 'America/New_York')"
    )
    # Widths match the VARCHAR columns, so an overlong value is a schema error
    # naming the field rather than a database error on save.
    cron_expression: Optional[str] = Field(
        None, max_length=100, description="Cron expression (required for trigger_type='cron')"
    )
    trigger_config: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Trigger parameters. Required for 'price' type (PriceTriggerConfig schema).",
    )
    next_run_at: Optional[datetime] = Field(
        None,
        description="Scheduled time for one-time triggers; one without an offset is UTC",
    )

    @field_validator("cron_expression")
    @classmethod
    def _cron_parses(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not croniter.is_valid(v):
            raise ValueError(f"Invalid cron expression: '{v}'")
        if v is not None:
            _refuse_misread_cron(v)
        return v

    @field_validator("trigger_config")
    @classmethod
    def _price_monitor_can_read(
        cls, v: Optional[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        # The monitor skips a config it cannot parse without a word, so one
        # stored unchecked leaves an alert that reads as watching and never
        # fires. The config is stored as sent, the monitor parses it again;
        # only the symbol is stored as the monitor reads it (600519.SH, SPX).
        if v is not None:
            try:
                config = PriceTriggerConfig(**v)
            except ValidationError as e:
                raise ValueError(f"Invalid price trigger config: {validation_error_text(e)}")
            if is_pair_symbol(config.symbol):
                raise ValueError(
                    f"Invalid price trigger config: '{config.symbol}' is a crypto, currency or futures "
                    "symbol; price alerts cannot watch those"
                )
            if is_unsuffixed_code(config.symbol):
                raise ValueError(
                    f"Invalid price trigger config: '{config.symbol}' is a bare number, which names no "
                    "market; add its exchange suffix, as in 600519.SH, 830799.BJ, 0700.HK, 7203.T, "
                    "005930.KS or 2330.TW"
                )
            v = {**v, "symbol": config.symbol}
        return v

    @field_validator("timezone")
    @classmethod
    def _known_zone(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and zone_or_none(v) is None:
            raise ValueError(f"unknown IANA timezone {v!r}")
        return v

    @field_validator("next_run_at")
    @classmethod
    def _utc_when_naive(cls, v: Optional[datetime]) -> Optional[datetime]:
        return v.replace(tzinfo=UTC) if v is not None and v.tzinfo is None else v

    def _refuse_other_kinds(self, kind: str) -> None:
        # Refused rather than stored: a next_run_at on a price row would have
        # the scheduler claim and fire it.
        foreign = [
            field for other, field in SCHEDULE_FIELD.items()
            if other != kind and getattr(self, field) is not None
        ]
        if foreign:
            raise ValueError(
                f"{', '.join(foreign)} doesn't apply to a '{kind}' automation"
            )


def _refuse_retired_agent_mode(value: Any) -> Any:
    # 'flash' ran the automation in Home whatever workspace_id said; dropped
    # unread, it would stay where workspace_id says. 'ptc' changed nothing.
    # Any other value was refused while the field existed, so it still is.
    if not isinstance(value, dict):
        return value
    # DALTON-HOOK(company-automations): refuse client attempts to forge scope, system user_id, or audit metadata
    from src.dalton.company_identity import is_company_system_user

    if str(value.get("scope") or "").strip().lower() == "company":
        raise ValueError("company scope cannot be set or transferred by client")
    if is_company_system_user(value.get("user_id")):
        raise ValueError("company system user_id cannot be set by client")
    for forbidden_key in (
        "created_by",
        "updated_by",
        "audit_history",
        "config_version",
        "active_version",
        "notify_storage_mode",
    ):
        if forbidden_key in value:
            raise ValueError(f"{forbidden_key} cannot be set by client")
    mode = value.get("agent_mode")
    if mode == "flash":
        raise ValueError(
            "agent_mode was retired: to run in Home, set workspace_id to the "
            "id POST /api/v1/workspaces/home returns"
        )
    if mode not in (None, "ptc"):
        raise ValueError("agent_mode was retired; remove it")
    if "scope" in value or "user_id" in value:
        return {k: v for k, v in value.items() if k not in ("scope", "user_id")}
    return value


class AutomationCreate(_ScheduleFields):
    """Request model for creating an automation."""

    name: str = Field(..., min_length=1, max_length=255, description="Display name for the automation")
    description: Optional[str] = Field(None, description="Optional description")

    # Trigger
    trigger_type: TriggerType = Field(
        ..., description="'cron' for recurring, 'once' for one-time, 'price' for price-triggered"
    )
    timezone: str = Field(
        default="UTC", max_length=100, description="IANA timezone (e.g., 'America/New_York')"
    )

    # Agent config
    instruction: str = Field(
        ..., min_length=1, description="The prompt/instruction for the agent"
    )
    workspace_id: Optional[UUID] = Field(
        None,
        description="Workspace each run happens in; Home's id (POST "
        "/workspaces/home) for the user's Home. Required.",
    )
    llm_model: Optional[str] = Field(
        None, max_length=100, description="LLM model name override"
    )
    # DALTON-HOOK(automation-effort): optional per-automation reasoning effort override
    reasoning_effort: Optional[ReasoningLevel] = Field(
        None, description="Reasoning effort override; null follows user/model default"
    )
    additional_context: Optional[List[Dict[str, Any]]] = Field(
        None, description="Additional context items (skills, images, etc.)"
    )

    # Thread strategy
    thread_strategy: Literal["new", "continue"] = Field(
        default="new",
        description="'new' creates a fresh thread each run, 'continue' reuses a pinned thread",
    )
    conversation_thread_id: Optional[UUID] = Field(
        None, description="Pinned thread ID for 'continue' strategy"
    )

    # Lifecycle
    max_failures: int = Field(
        default=3, ge=1, le=100,
        description="Auto-disable after this many consecutive failures",
    )

    # Future extensibility
    delivery_config: Optional[DeliveryConfig] = Field(
        default=None,
        description="Delivery configuration: { methods: ['slack', ...] }",
    )
    metadata: Optional[Dict[str, Any]] = Field(
        default=None, description="Arbitrary metadata"
    )
    # DALTON-HOOK(report-delivery): one-time confirmation credential issued by web confirmation card
    report_delivery_confirmation_token: Optional[str] = Field(
        default=None, exclude=True
    )

    @model_validator(mode="before")
    @classmethod
    def _retired_agent_mode(cls, value: Any) -> Any:
        return _refuse_retired_agent_mode(value)

    @model_validator(mode="after")
    def _schedule_fits_the_kind(self) -> "AutomationCreate":
        field = SCHEDULE_FIELD[self.trigger_type]
        if getattr(self, field) is None:
            raise ValueError(f"{field} is required for trigger_type='{self.trigger_type}'")
        self._refuse_other_kinds(self.trigger_type)
        # DALTON-HOOK(report-delivery): reject malformed report_profile shape on REST/model validation
        _validate_metadata_report_profile(self.metadata)
        return self


class AutomationUpdate(_ScheduleFields):
    """Request model for partial update of an automation.

    The kind of trigger is fixed at create, so the schedule fields are checked
    against the stored kind, which the handler passes as the validation
    context's ``trigger_type`` once it has read the row. ``trigger_type`` here
    is accepted only to be refused when it differs from the stored one.
    """

    name: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = None

    trigger_type: Optional[TriggerType] = None

    # Agent config
    instruction: Optional[str] = Field(None, min_length=1)
    workspace_id: Optional[UUID] = None
    llm_model: Optional[str] = Field(None, max_length=100)
    # DALTON-HOOK(automation-effort): optional per-automation reasoning effort override (null clears override)
    reasoning_effort: Optional[ReasoningLevel] = None
    additional_context: Optional[List[Dict[str, Any]]] = None

    # Thread strategy
    thread_strategy: Optional[Literal["new", "continue"]] = None
    conversation_thread_id: Optional[UUID] = None

    # Lifecycle
    max_failures: Optional[int] = Field(None, ge=1, le=100)

    # Future
    delivery_config: Optional[DeliveryConfig] = Field(
        default=None,
        description="Delivery configuration: { methods: ['slack', ...] }",
    )
    metadata: Optional[Dict[str, Any]] = None
    # DALTON-HOOK(report-delivery): one-time confirmation credential issued by web confirmation card
    report_delivery_confirmation_token: Optional[str] = Field(
        default=None, exclude=True
    )
    # DALTON-HOOK(company-automations): optional expected_config_version for optimistic concurrency check
    expected_config_version: Any = Field(default=None, exclude=True)
    # DALTON-HOOK(company-automations): keep the raw delivery object, including keys DeliveryConfig drops
    delivery_config_raw: Any = Field(default=None, exclude=True)

    @model_validator(mode="before")
    @classmethod
    def _retired_agent_mode(cls, value: Any) -> Any:
        value = _refuse_retired_agent_mode(value)
        # DALTON-HOOK(company-automations): derive the raw delivery body from
        # delivery_config before typed normalization removes unknown keys.
        if not isinstance(value, dict):
            return value
        has_delivery = "delivery_config" in value
        has_raw = "delivery_config_raw" in value
        if not has_delivery and not has_raw:
            return value
        value = dict(value)
        if has_delivery:
            value["delivery_config_raw"] = value.get("delivery_config")
        else:
            value.pop("delivery_config_raw", None)
        return value

    @model_validator(mode="after")
    def _keeps_the_stored_kind(self, info: ValidationInfo) -> "AutomationUpdate":
        # DALTON-HOOK(report-delivery): reject malformed report_profile shape on REST/model validation; null clears it
        _validate_metadata_report_profile(self.metadata, allow_null=True)
        kind = (info.context or {}).get("trigger_type")
        if kind is None:
            return self
        if self.trigger_type not in (None, kind):
            raise ValueError(
                f"trigger_type can't change from '{kind}' to "
                f"'{self.trigger_type}'; create a new automation instead"
            )
        self._refuse_other_kinds(kind)
        return self


# DALTON-HOOK(report-delivery): validate metadata.report_profile structure
def _validate_metadata_report_profile(metadata: Any, *, allow_null: bool = False) -> None:
    if not isinstance(metadata, dict) or "report_profile" not in metadata:
        return
    if allow_null and metadata.get("report_profile") is None:
        return
    from src.dalton.database.automation_reports import (
        validate_report_profile_metadata_for_rest,
    )

    validate_report_profile_metadata_for_rest(metadata)


# DALTON-HOOK(company-automations): optional version body for pause/resume endpoints
class AutomationVersionRequest(BaseModel):
    """Optional request body for pause and resume endpoints carrying ``expected_config_version``."""

    expected_config_version: Any = None


def _strict_positive_config_version(value: Any) -> int:
    """Script writes require a real positive integer. Bool, float, and text are refused."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("expected_config_version must be a positive integer")
    return value


# DALTON-HOOK(company-automations): script schedule body; agent models stay unchanged
class CompanyScriptUpdate(BaseModel):
    """Schedule change for one ``data:<job_key>``. Unknown fields are refused."""

    model_config = ConfigDict(extra="forbid")

    cron_expression: Optional[str] = None
    timezone: Optional[str] = None
    expected_config_version: Any

    @field_validator("expected_config_version", mode="before")
    @classmethod
    def _version(cls, value: Any) -> int:
        return _strict_positive_config_version(value)

    @field_validator("cron_expression", mode="before")
    @classmethod
    def _cron(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("cron_expression must be a 5-field cron expression")
        # Lazy import: system_jobs loads the automation models through lifecycle.
        from src.dalton.autonomy.system_jobs import _validate_data_task_cron_expr

        return _validate_data_task_cron_expr(value)

    @field_validator("timezone", mode="before")
    @classmethod
    def _zone(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("timezone must be an IANA timezone name")
        from src.dalton.autonomy.system_jobs import _validate_data_task_timezone

        return _validate_data_task_timezone(value)

    @model_validator(mode="after")
    def _one_schedule_field(self) -> "CompanyScriptUpdate":
        if self.cron_expression is None and self.timezone is None:
            raise ValueError("at least one of cron_expression or timezone is required")
        return self


# DALTON-HOOK(company-automations): required script pause/resume version; agent body stays optional
class CompanyScriptVersionRequest(BaseModel):
    """Required ``expected_config_version`` for pausing or resuming a script."""

    model_config = ConfigDict(extra="forbid")

    expected_config_version: Any

    @field_validator("expected_config_version", mode="before")
    @classmethod
    def _version(cls, value: Any) -> int:
        return _strict_positive_config_version(value)


# DALTON-HOOK(company-automations): recycle writes require a version; a bad type is 400 in the route
class RecycleVersionRequest(BaseModel):
    """Body for soft delete and restore. An empty object is validated in the route."""

    model_config = ConfigDict(extra="forbid")

    expected_config_version: Any = None


class AutomationRollbackRequest(BaseModel):
    """Body for a one-step rollback. Both versions are validated in the route."""

    model_config = ConfigDict(extra="forbid")

    expected_config_version: Any = None
    target_version: Any = None


# =============================================================================
# Response Models
# =============================================================================


ExecutionStatus = Literal[
    "pending", "waiting", "running", "completed", "failed", "timeout", "skipped"
]
# Why a ``skipped`` firing did not run to its end: someone skipped it or
# stopped its run, its thread stayed busy (or an earlier firing was already
# waiting), the server stopped while it waited, or the computer its turn runs
# on (a machine of the user's own) could not be reached: not back before the
# automation's next firing, or not answering when its turn started.
SkipReason = Literal["user", "thread_busy", "interrupted", "precheck", "computer_unreachable"]  # DALTON-HOOK(precheck-skip-reason)
# What a ``waiting`` firing waits for: the turn running in its thread, the
# computer its turn runs on to be reachable again, or server capacity to open.
# Kept once the wait ends, each a wait that can end in the skip/failure of the same name.
WaitReason = Literal["thread_busy", "computer_unreachable", "capacity_limit"]  # DALTON-HOOK(automation-capacity-retry)
# Why a ``failed`` firing failed, when it was not the automation's own doing:
# a usage limit refused it or paused its run, the Claude plan of its Claude
# Code model refused or stopped it (``claude_plan``), another subscription's
# usage limit refused its model call (``plan_limit``), the provider rejected the
# user's own key, the service failed it (``server_error``), or the server cut
# its run off (``interrupted``).
FailureReason = Literal["usage_limit", "claude_plan", "plan_limit", "provider_auth", "server_error", "interrupted"]


# DALTON-HOOK(execution-delivery-status): structured per-execution delivery summary models
ExecutionDeliveryStatus = Literal["delivered", "failed", "partial_failed", "retrying", "skipped"]


class ExecutionDeliveryTarget(BaseModel):
    """Normalized delivery outcome for one configured target."""

    target: Optional[str] = None
    channel: Optional[str] = None
    name: Optional[str] = None
    status: Literal["sent", "failed", "retrying"]
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    attempt_count: int = 0
    max_attempts: int = 3
    # DALTON-HOOK(execution-delivery-status): a failed target the sender may still confirm by receipt
    awaiting_receipt: bool = False


class ExecutionDeliverySummary(BaseModel):
    """Aggregate delivery state for one execution without altering execution status."""

    status: ExecutionDeliveryStatus
    total_targets: int = 0
    sent_count: int = 0
    failed_count: int = 0
    retrying_count: int = 0
    awaiting_receipt: bool = False
    failure_code: Optional[str] = None
    failure_reason: Optional[str] = None
    failure_reasons: List[str] = Field(default_factory=list)
    targets: List[ExecutionDeliveryTarget] = Field(default_factory=list)


# DALTON-HOOK(execution-delivery-status): durable failure-notice receipt summary attached on read
class FailureNoticeSummary(BaseModel):
    """Compact durable failure-notice receipt state from ``dalton_failure_notices``."""

    notice_id: str
    subject_kind: str
    status: str
    failure_reason: Optional[str] = None
    total_targets: int = 0
    sent_count: int = 0
    failed_count: int = 0
    retrying_count: int = 0
    last_error_code: Optional[str] = None
    updated_at: Optional[datetime] = None


# DALTON-HOOK(execution-delivery-status): preserve original execution payload shape when failure_notice switch is OFF
def _exclude_disabled_failure_notice(value: Any) -> bool:
    if value is not None:
        return False
    from src.dalton.settings import is_failure_notice_enabled

    return not is_failure_notice_enabled()


class AutomationExecutionResponse(BaseModel):
    """One execution: a history row, and an automation's newest run."""

    automation_execution_id: UUID
    automation_id: UUID
    # Open strings on the way out, whose known values are the Literals above:
    # a build rolled back under rows a newer one wrote must still answer, and
    # this row rides on every automation in the list.
    status: str
    conversation_thread_id: Optional[UUID] = None
    scheduled_at: datetime
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    error_message: Optional[str] = None
    skip_reason: Optional[str] = None
    failure_reason: Optional[str] = None
    wait_reason: Optional[str] = None
    server_id: Optional[str] = None
    delivery_result: Optional[List[Dict[str, Any]]] = None
    # DALTON-HOOK(execution-delivery-status): aggregated delivery status across notify ledger and delivery_result
    delivery_summary: Optional[ExecutionDeliverySummary] = None
    # DALTON-HOOK(execution-delivery-status): durable failure-notice receipt summary (omitted when switch is OFF)
    failure_notice: Optional[FailureNoticeSummary] = Field(
        default=None,
        exclude_if=_exclude_disabled_failure_notice,
    )
    # DALTON-HOOK(execution-data-gaps): reported data gaps on this execution (None when complete)
    data_gaps: OptionalExecutionDataGaps = None
    created_at: datetime
    # When the user took this failed run out of Needs attention.
    dismissed_at: Optional[datetime] = None
    excerpt: Optional[str] = None

    model_config = {"from_attributes": True}


class AutomationResponse(BaseModel):
    """Response model for a single automation."""

    automation_id: UUID
    user_id: str
    name: str
    description: Optional[str] = None

    trigger_type: str
    cron_expression: Optional[str] = None
    timezone: str
    trigger_config: Optional[Dict[str, Any]] = None

    next_run_at: Optional[datetime] = None
    last_run_at: Optional[datetime] = None

    instruction: str
    workspace_id: Optional[UUID] = None
    llm_model: Optional[str] = None
    # DALTON-HOOK(automation-effort): expose per-automation reasoning effort override
    reasoning_effort: Optional[str] = None
    additional_context: Optional[List[Dict[str, Any]]] = None

    thread_strategy: str
    conversation_thread_id: Optional[UUID] = None

    status: str
    max_failures: int
    failure_count: int
    # Why the server switched a disabled automation off: 'provider_auth' (the
    # provider rejected the user's own key) or 'max_failures'.
    disable_reason: Optional[str] = None

    delivery_config: Optional[DeliveryConfig] = None
    metadata: Optional[Dict[str, Any]] = None

    created_at: datetime
    updated_at: datetime

    last_execution: Optional[AutomationExecutionResponse] = None
    # DALTON-HOOK(company-automations): expose AU1 scope, engine_kind, version, actor, notify storage mode, and rollback_warning
    scope: str = "personal"
    engine_kind: Literal["agent"] = "agent"
    notify_storage_mode: str = "legacy"
    notify_enabled: Optional[bool] = Field(default=None, exclude=True)
    notify_routes: Optional[List[str]] = Field(default=None, exclude=True)
    config_version: int = 1
    active_version: int = 1
    created_by: Optional[str] = None
    updated_by: Optional[str] = None
    deleted_at: Optional[datetime] = None
    deleted_by: Optional[str] = None
    rollback_warning: Optional[str] = Field(default=None, exclude_if=lambda v: v is None)
    # DALTON-HOOK(dalton-notify): expose pushable category, effective toggle state, source, and custom route targets
    dalton_notify_category: Optional[str] = None
    dalton_notify_effective: Optional[bool] = None
    dalton_notify_source: Optional[str] = None
    dalton_notify_route_targets: Optional[List[str]] = None
    # DALTON-HOOK(report-delivery): expose missing report_profile warning and route sync warning on create/update
    report_delivery_warning: Optional[str] = None
    route_warning: Optional[str] = None

    @model_validator(mode="after")
    def _populate_dalton_notify_category(self) -> "AutomationResponse":
        from src.dalton.company_identity import is_company_system_user

        if self.scope == "company" or is_company_system_user(self.user_id):
            from src.dalton.services.company_automations import (
                apply_company_notify_representation,
            )

            apply_company_notify_representation(self)
            return self
        if self.dalton_notify_category is None:
            from src.dalton.notify.dispatch import resolve_automation_notify_state

            cat, eff, src = resolve_automation_notify_state(
                {"name": self.name, "metadata": self.metadata}
            )
            if cat is not None:
                self.dalton_notify_category = cat
                if self.dalton_notify_effective is None:
                    self.dalton_notify_effective = eff
                if self.dalton_notify_source is None:
                    self.dalton_notify_source = src
        return self

    model_config = {"from_attributes": True}


# DALTON-HOOK(company-automations): script read model for manifest data tasks
class ScriptExecutionResponse(BaseModel):
    """One real data-task run. There is no conversation thread to link."""

    automation_execution_id: UUID
    automation_id: str
    status: str
    scheduled_at: datetime
    created_at: datetime
    engine_kind: Literal["script"] = "script"
    conversation_thread_id: None = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    exit_code: Optional[int] = None
    failure_reason: Optional[str] = None
    notify_status: Optional[str] = None
    # DALTON-HOOK(execution-delivery-status): aggregated delivery summary for script runs
    delivery_summary: Optional[ExecutionDeliverySummary] = None
    # DALTON-HOOK(execution-delivery-status): durable failure-notice receipt summary for script runs (omitted when switch is OFF)
    failure_notice: Optional[FailureNoticeSummary] = Field(
        default=None,
        exclude_if=_exclude_disabled_failure_notice,
    )
    # DALTON-HOOK(execution-data-gaps): reported data gaps on this script run (None when complete)
    data_gaps: OptionalExecutionDataGaps = None
    triggered_by_user_id: Optional[str] = None
    log_tail: Optional[str] = None
    trigger_source: Optional[str] = None
    # DALTON-HOOK(automations-ux): viewer-scoped dismissal timestamp for company script runs
    dismissed_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class ScriptAutomationResponse(BaseModel):
    """Company catalog row for one manifest script. Agent-only fields are absent."""

    automation_id: str
    name: str
    status: str
    enabled: bool
    paused_by_user: bool
    cron_expression: str
    timezone: str
    config_version: int
    active_version: int
    updated_at: datetime
    notify_storage_mode: str
    engine_kind: Literal["script"] = "script"
    scope: Literal["company"] = "company"
    description: None = None
    next_run_at: Optional[datetime] = None
    last_run_at: Optional[datetime] = None
    updated_by: Optional[str] = None
    deleted_at: Optional[datetime] = None
    deleted_by: Optional[str] = None
    dalton_notify_category: Optional[str] = None
    dalton_notify_effective: Optional[bool] = None
    dalton_notify_source: Optional[str] = None
    dalton_notify_route_targets: Optional[List[str]] = None
    last_execution: Optional[ScriptExecutionResponse] = None

    model_config = {"from_attributes": True}


AutomationReadResponse = Annotated[
    Union[AutomationResponse, ScriptAutomationResponse],
    Field(discriminator="engine_kind"),
]


class AutomationsListResponse(BaseModel):
    """Response model for listing automations."""

    automations: List[AutomationReadResponse]
    total: int
    # DALTON-HOOK(automations-ux): true when an unpaginated status=attention read hits the hard cap
    truncated: bool = False


class AutomationRunResponse(AutomationExecutionResponse):
    """An execution with its automation's identity."""

    automation_name: str
    trigger_type: str
    workspace_id: Optional[UUID] = None
    # DALTON-HOOK(company-automations): discriminate agent runs from script runs
    engine_kind: Literal["agent"] = "agent"


class ScriptRunResponse(BaseModel):
    """A script run in the shared execution feed. ``trigger_type`` is not invented."""

    automation_execution_id: UUID
    automation_id: str
    automation_name: str
    status: str
    scheduled_at: datetime
    created_at: datetime
    engine_kind: Literal["script"] = "script"
    conversation_thread_id: None = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    exit_code: Optional[int] = None
    failure_reason: Optional[str] = None
    notify_status: Optional[str] = None
    # DALTON-HOOK(execution-delivery-status): aggregated delivery summary for script runs
    delivery_summary: Optional[ExecutionDeliverySummary] = None
    # DALTON-HOOK(execution-delivery-status): durable failure-notice receipt summary for script runs (omitted when switch is OFF)
    failure_notice: Optional[FailureNoticeSummary] = Field(
        default=None,
        exclude_if=_exclude_disabled_failure_notice,
    )
    # DALTON-HOOK(execution-data-gaps): reported data gaps on this script run (None when complete)
    data_gaps: OptionalExecutionDataGaps = None
    triggered_by_user_id: Optional[str] = None
    log_tail: Optional[str] = None
    trigger_source: Optional[str] = None
    workspace_id: None = None
    excerpt: None = None

    model_config = {"from_attributes": True}


AutomationRunReadResponse = Annotated[
    Union[AutomationRunResponse, ScriptRunResponse],
    Field(discriminator="engine_kind"),
]


class AutomationRunsListResponse(BaseModel):
    """A page of runs: the user-wide feed, or one automation's history."""

    # DALTON-HOOK(company-automations): expose both engine types in execution pages
    executions: List[AutomationRunReadResponse]
    has_more: bool
