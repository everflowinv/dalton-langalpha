"""One user's subagents for one turn: their rows merged, and what can be served.

The merge is pure (``harness.agent.subagents.merge``). What lives here needs
the turn: the user's rows, their plan and keys, and, once the clients exist,
which pinned models got one. A pinned model the turn cannot serve becomes
Inherit for this turn only; the saved value is never touched, because a model
absent here may be back on the next deploy.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from harness.agent.subagents.merge import (
    BaseSubagent,
    ResolvedSubagents,
    merge_subagents,
    narrow_to_request,
    plan_gated,
    turn_roster,
)
from harness.agent.roles import AgentRole
from harness.config.agent import RunModel, SubagentsConfig
from src.llms.claude_code import is_claude_code_model
from src.llms.llm import LLM
from src.llms.model_identity import catalog_model, client_effort
from src.llms.preferences import resolve_tuning

from . import logger, user_models
from src.server.services.policy import Policy

from .availability import model_on_plan, policy_refuses
from .capabilities import TierPermits, gate_search
from .claude_code import role_resolves
from .clients import LLMRole

#: The user's rows, their bases and the base names offered to them.
SubagentReads = tuple[list[dict[str, Any]], dict[str, BaseSubagent], tuple[str, ...]]


async def read_user_subagents(user_id: str, subagents: SubagentsConfig | None) -> SubagentReads:
    """What the merge reads, from one snapshot.

    An uninstall or update changes a plugin's subagents and the user's
    overrides of them in one transaction. Reads on two connections could land
    either side of it and pair a base with its override gone, running a
    subagent the user switched off. Nothing here depends on the turn's model
    or plan, so a turn starts it before those are settled.
    """
    from src.server.database.plugin_subagents import subagents_snapshot
    from src.server.database.user_subagents import list_user_subagents
    from src.server.services.subagents.context import roster

    async with subagents_snapshot() as conn:
        rows = await list_user_subagents(user_id, conn=conn)
        bases, offered = await roster(user_id, subagents, conn=conn)
    return rows, bases, offered


async def builtin_subagent_reads(subagents: SubagentsConfig | None) -> SubagentReads:
    """:func:`read_user_subagents` with nothing of any one person's: the
    deployment's subagents alone, for a turn in a shared workspace."""
    from harness.agent.subagents.merge import add_plugin_bases, base_subagents
    from src.server.services.subagents.context import _agent_config

    subagents = subagents or _agent_config().subagents
    bases, offered = add_plugin_bases(base_subagents(subagents), subagents.enabled, ())
    return [], bases, offered


def pins_claude_code(reads: SubagentReads) -> bool:
    """Whether any of the user's subagents may pin a Claude Code row, read
    off the rows and bases before the merge, so that only a turn with such a
    pin asks where Claude Code runs."""
    rows, bases, _ = reads
    pins = [(row.get("fields") or {}).get("model") for row in rows]
    pins += [base.definition.model for base in bases.values()]
    return any(is_claude_code_model(pin) for pin in pins)


async def pinned_to_claude_code(user_id: str, name: str, role: AgentRole) -> bool:
    """Whether a ``role`` turn compiles the user's subagent ``name`` now with
    a Claude Code pin, read as a turn's merge reads it, for a caller that
    holds no turn: a pin the user changed, removed or moved off ``role`` since
    a run counts as gone."""
    rows, bases, offered = await read_user_subagents(user_id, None)
    resolved = merge_subagents(bases, offered, rows)
    return any(d.name == name and is_claude_code_model(d.model) for d in resolved.for_role(role))


async def resolve_user_subagents(
    user_id: str,
    reads: SubagentReads,
    *,
    model_pref: dict,
    permits: TierPermits,
    is_byok: bool,
    search_api: str,
    search_depth: str,
    requested: list[str] | None = None,
    claude_code: bool = False,
    policy: Policy,
) -> ResolvedSubagents:
    """The roster this user's turn compiles, before any client is built.

    ``search_api`` and ``search_depth`` are the user's own pair, already
    gated, which a subagent's search settings inherit and fall back to.
    ``claude_code`` keeps a Claude Code pin, which runs only where Claude
    Code runs the turn's subagents.

    A failed read of the rows raises rather than resolving without them: a
    user's off-switch is a restriction, and a turn that silently drops it
    would run a subagent they turned off.
    """
    rows, bases, offered = reads
    resolved = merge_subagents(bases, offered, rows)
    if resolved.orphaned:
        logger.info(
            f"[CHAT] Ignoring subagent overrides whose base is gone or not offered for user={user_id}: "
            f"{list(resolved.orphaned)}"
        )
    if resolved.shadowed:
        logger.info(
            f"[CHAT] User {user_id}'s own subagents hide the base of the same name: "
            f"{list(resolved.shadowed)}"
        )
    resolved, dropped = narrow_to_request(resolved, requested)
    if dropped:
        logger.info(
            f"[CHAT] Dropping requested subagents not on user={user_id}'s roster: {dropped}"
        )
    resolved = await _demote_unservable(
        user_id, resolved, bases, model_pref=model_pref, permits=permits, is_byok=is_byok,
        claude_code=claude_code, policy=policy,
    )
    return await _gate_search(
        user_id, resolved, search_api=search_api, search_depth=search_depth, permits=permits,
    )


async def _gate_search(
    user_id: str,
    resolved: ResolvedSubagents,
    *,
    search_api: str,
    search_depth: str,
    permits: TierPermits,
) -> ResolvedSubagents:
    """Each searching subagent's provider and depth, as this turn can run them.

    The pair is written only where it differs from the user's own, so a
    subagent that inherits, or names the pair the user already runs, shares
    the main agent's search tool and its build is unchanged. A subagent
    without web keeps its saved values, unused.
    """
    same = await gate_search(
        None, None, effective_provider=search_api, effective_depth=search_depth, permits=None,
    )
    inherited = (same.provider, same.depth)
    definitions = dict(resolved.definitions)
    changed = False
    for name in resolved.enabled:
        defn = definitions[name]
        if "web_search" not in defn.tools or (
            defn.search_provider is None and defn.search_depth is None
        ):
            continue
        gate = await gate_search(
            defn.search_provider, defn.search_depth,
            effective_provider=search_api, effective_depth=search_depth, permits=permits,
        )
        if gate.provider_fallback or gate.depth_fallback:
            logger.info(
                f"[CHAT] Subagent {name!r} searches with {gate.provider}/{gate.depth} "
                f"for user={user_id}: provider {gate.provider_fallback or 'kept'}, "
                f"depth {gate.depth_fallback or 'kept'}"
            )
        pair = (gate.provider, gate.depth)
        provider, depth = (None, None) if pair == inherited else pair
        if (provider, depth) != (defn.search_provider, defn.search_depth):
            definitions[name] = replace(defn, search_provider=provider, search_depth=depth)
            changed = True
    if not changed:
        return resolved
    return replace(resolved, definitions=definitions)


async def _demote_unservable(
    user_id: str,
    resolved: ResolvedSubagents,
    bases: dict[str, BaseSubagent],
    *,
    model_pref: dict,
    permits: TierPermits,
    is_byok: bool,
    claude_code: bool = False,
    policy: Policy,
) -> ResolvedSubagents:
    """Pinned models this turn cannot run, as Inherit.

    By name for every pin, since a name the manifest lacks fails the build,
    and so does a Claude Code row where Claude Code does not run the turn's
    subagents (``claude_code``), and by the policy for every pin, the
    deployment's own included.
    By plan only for a model the user chose, a plugin's pin included since
    the user installed it: a deployment's own pin is the operator's call, and
    gating it would change the turn of a user who never touched their
    subagents.
    """
    definitions = dict(resolved.definitions)
    byok_cache: dict[str, dict | None] = {}
    changed = False
    for name in resolved.enabled:
        defn = definitions[name]
        if not defn.model:
            continue
        if (
            role_resolves(model_pref, defn.model, claude_code=claude_code)
            and policy_refuses(policy, model_pref, defn.model) is None
        ) and (
            not plan_gated(defn, bases.get(name))
            or await model_on_plan(
                user_id, defn.model, model_pref=model_pref, permits=permits,
                is_byok=is_byok, byok_cache=byok_cache,
            )
        ):
            continue
        logger.info(
            f"[CHAT] Subagent {name!r} runs on the turn's model: {defn.model!r} "
            f"is not available to user={user_id}"
        )
        definitions[name] = replace(defn, model=None)
        changed = True
    if not changed:
        return resolved
    return replace(resolved, definitions=definitions)


# DALTON-HOOK(subagent-cross-family-reviewer): dynamically select a cross-family
# model for a reviewer subagent whose bundled package declares
# `cross_family_of: <subagent>`, based on that subagent's effective model, with
# non-blocking single-family fallback picking another model from the same
# family and noting "未能异族审查" for the verification ledger.


async def select_verified_model_reviewer_candidate(
    actual_modeling_model: str,
    *,
    user_id: str | None,
    model_pref: dict,
    policy: Policy | None = None,
    available_models: set[str] | None = None,
    candidates: list[str] | None = None,
    excluded_models: set[str] | None = None,
    verify_candidate: Any = None,
) -> tuple[str | None, Any, dict[str, Any]]:
    """Select the first verified-available reviewer model for ``actual_modeling_model``.

    Selection order:
    1. Verified-available candidates from a DIFFERENT model family (cross-family).
    2. Verified-available OTHER model from the SAME family (single-family fallback,
       recording ``review_mode="same_family_fallback"`` and ``"未能异族审查"``).
    3. Any other verified-available model different from ``actual_modeling_model``.
    4. Only if no other model is available, fall back to ``actual_modeling_model``.

    ``verify_candidate`` (optional async or sync callable ``(model_name) -> truthy | None``)
    verifies client/credential availability and returns a verified handle (e.g. ``TaskModel``
    or ``True``); candidates for which it returns ``None``/``False`` or raises are skipped so
    selection continues to the next verified-available candidate.
    """
    import inspect as _inspect

    from src.dalton.publish.review import (
        _is_usable_core_fallback,
        _resolve_family_with_user_config,
        pick_reviewer_model,
    )

    author_family = await _resolve_family_with_user_config(
        actual_modeling_model, user_id=user_id, model_pref=model_pref
    )
    excluded = {str(m).strip() for m in (excluded_models or set()) if str(m).strip()}

    def _policy_ok(model_name: str) -> bool:
        if policy is None:
            return True
        return policy_refuses(policy, model_pref, model_name) is None

    if candidates is not None:
        raw_cands = [str(c).strip() for c in candidates if str(c).strip()]
    else:
        from src.dalton.llm.model_prefs import dalton_model_pref

        resolved_cands = await dalton_model_pref(user_id, "dalton_reviewer_models")
        raw_cands = [
            str(c).strip()
            for c in (resolved_cands if isinstance(resolved_cands, list) else [])
            if str(c).strip()
        ]
    filtered_cands = [c for c in raw_cands if c not in excluded and _policy_ok(c)]

    # Build full ordered candidate pool: preferred reviewer list first, then available/catalog models
    ordered_pool: list[str] = list(filtered_cands)
    if available_models is not None:
        for am in sorted(available_models):
            if am not in ordered_pool and am not in excluded and _policy_ok(am):
                ordered_pool.append(am)
    else:
        try:
            mc = LLM.get_model_config()
            for mk in sorted(mc.get_available_models()):
                if mk not in ordered_pool and mk not in excluded and _policy_ok(mk):
                    ordered_pool.append(mk)
        except Exception:
            pass

    # Put pick_reviewer_model's first cross-family preference at the front when available
    picked_first = await pick_reviewer_model(
        actual_modeling_model,
        candidates=filtered_cands,
        available_models=available_models,
        user_id=user_id,
        excluded_models=excluded,
    )
    if picked_first and _policy_ok(picked_first) and picked_first not in excluded:
        if picked_first in ordered_pool:
            ordered_pool.remove(picked_first)
        ordered_pool.insert(0, picked_first)

    async def _try_verify(cand: str) -> tuple[bool, Any]:
        if verify_candidate is None:
            return True, True
        try:
            res = verify_candidate(cand)
            if _inspect.isawaitable(res):
                res = await res
            if res is None or res is False:
                return False, None
            return True, res
        except Exception:
            return False, None

    # Partition usable candidates (excluding actual_modeling_model itself) into
    # cross-family, same-family-other, and unknown-family-other buckets.
    cross_cands: list[tuple[str, str]] = []
    same_family_cands: list[tuple[str, str]] = []
    other_cands: list[tuple[str, str]] = []
    skip_self = excluded | {actual_modeling_model}
    for cand in ordered_pool:
        if cand in skip_self:
            continue
        if not _is_usable_core_fallback(
            cand, available_models=available_models, excluded=skip_self
        ):
            continue
        cf = await _resolve_family_with_user_config(
            cand, user_id=user_id, model_pref=model_pref
        )
        if author_family != "unknown" and cf != "unknown" and cf != author_family:
            cross_cands.append((cand, cf))
        elif author_family != "unknown" and cf == author_family:
            same_family_cands.append((cand, cf))
        else:
            other_cands.append((cand, cf))

    chosen: str | None = None
    chosen_family = "unknown"
    verified_handle: Any = None
    review_mode = "same_family_fallback"
    review_note: str | None = None

    # 1. Cross-family candidates (first verified available wins)
    for cand, cf in cross_cands:
        ok, handle = await _try_verify(cand)
        if ok:
            chosen = cand
            chosen_family = cf
            verified_handle = handle
            review_mode = "cross_family"
            review_note = None
            break

    # 2. Single-family fallback: another verified-available model in the same family
    if chosen is None:
        for cand, cf in same_family_cands:
            ok, handle = await _try_verify(cand)
            if ok:
                chosen = cand
                chosen_family = cf
                verified_handle = handle
                break

    # 3. Any other verified-available model different from actual_modeling_model
    if chosen is None:
        for cand, cf in other_cands:
            ok, handle = await _try_verify(cand)
            if ok:
                chosen = cand
                chosen_family = cf
                verified_handle = handle
                break

    # 4. Last resort: actual_modeling_model itself
    if chosen is None:
        chosen = actual_modeling_model
        chosen_family = author_family

    if review_mode != "cross_family":
        review_note = (
            f"未能异族审查（建模模型 {actual_modeling_model} 与审查模型 {chosen} 属于同一家族或未能判定异族，已按单家族回退继续交付）"
        )

    meta: dict[str, Any] = {
        "modeling_model": actual_modeling_model,
        "modeling_family": author_family,
        "reviewer_model": chosen,
        "reviewer_family": chosen_family,
        "review_mode": review_mode,
        "review_note": review_note,
    }
    return chosen, verified_handle, meta


async def resolve_cross_family_model_reviewer(
    roster: ResolvedSubagents,
    *,
    user_id: str | None,
    model_pref: dict,
    turn_model: str,
    policy: Policy | None = None,
    role: AgentRole = "analyst",
    available_models: set[str] | None = None,
    candidates: list[str] | None = None,
    excluded_models: set[str] | None = None,
    verify_candidate: Any = None,
    actual_modeling_model_override: str | None = None,
) -> tuple[ResolvedSubagents, dict[str, Any] | None]:
    """Select a cross-family model for the reviewer declaring ``cross_family_of``
    based on the effective model of the subagent it names.

    Returns ``(updated_roster, meta)`` where ``meta`` is ``None`` if no such
    reviewer is active for ``role``.
    """
    from src.dalton.subagent_policy import cross_family_reviewer  # DALTON-HOOK(subagent-cross-family-reviewer)

    pair = cross_family_reviewer(roster)
    if pair is None:
        return roster, None
    reviewer_name, compared_name = pair  # DALTON-HOOK(subagent-cross-family-reviewer)
    rev_defn = roster.definitions.get(reviewer_name)
    if rev_defn is None or role not in rev_defn.roles:
        return roster, None

    gp_defn = roster.definitions.get(compared_name)  # DALTON-HOOK(subagent-cross-family-reviewer)
    actual_modeling_model = (
        (actual_modeling_model_override or "").strip()
        or (gp_defn.model if gp_defn is not None and gp_defn.model else None)
        or turn_model
    )
    if not actual_modeling_model:
        return roster, None

    chosen, _handle, meta = await select_verified_model_reviewer_candidate(
        actual_modeling_model,
        user_id=user_id,
        model_pref=model_pref,
        policy=policy,
        available_models=available_models,
        candidates=candidates,
        excluded_models=excluded_models,
        verify_candidate=verify_candidate,
    )

    def _policy_ok(model_name: str) -> bool:
        if policy is None:
            return True
        return policy_refuses(policy, model_pref, model_name) is None

    definitions = dict(roster.definitions)
    if chosen and _policy_ok(chosen):
        definitions[reviewer_name] = replace(rev_defn, model=chosen)  # DALTON-HOOK(subagent-cross-family-reviewer)
        updated_roster = replace(roster, definitions=definitions)
    else:
        updated_roster = roster

    return updated_roster, meta


def subagent_roles(
    roster: ResolvedSubagents, model_pref: dict, turn_model: str | None,
    *, role: AgentRole = "analyst",
    # DALTON-HOOK(antigravity-series): enforce deployment/org model policy on mapped Antigravity variants
    policy: Policy | None = None,
) -> list[LLMRole]:
    """A client role for each subagent ``role`` compiles that pins a model or an effort.

    A pinned model runs at the effort the subagent sets, else at its own
    saved level. A set effort with no model is the turn's model at that
    effort: a copy of the main client cannot carry it, because a level is
    turned into request parameters when a client is built.
    """
    # DALTON-HOOK(antigravity-series): map subagent definition reasoning_effort on
    # built-in Antigravity models to the closest allowed series variant instead of
    # forwarding raw reasoning_effort, and preserve follow_effort for fallback to main_model.
    from src.dalton.llm.antigravity_series import (
        ANTIGRAVITY_PROVIDER,
        resolve_antigravity_effort_model,
    )
    from src.llms.llm import LLM as LLMFactory

    mc = LLMFactory.get_model_config()
    allowed_fn = (
        (lambda m: policy_refuses(policy, model_pref, m) is None)
        if policy is not None
        else None
    )
    roles: list[LLMRole] = []
    for defn in roster.for_role(role):
        effort = defn.reasoning_effort
        runs = defn.model or (turn_model if effort else None)
        if runs:
            entry = mc.get_model_config(runs) if not user_models.custom_model(model_pref, runs) else None
            is_builtin_antigravity = (
                isinstance(entry, dict) and entry.get("provider") == ANTIGRAVITY_PROVIDER
            )
            if is_builtin_antigravity and effort:
                mapped = resolve_antigravity_effort_model(
                    runs, effort, model_config=mc, allowed_filter=allowed_fn
                )
                if mapped is not None:
                    runs = mapped[0]
            if policy is not None and policy_refuses(policy, model_pref, runs) is not None:
                logger.warning(
                    "[CHAT] Subagent %r resolved to %r which policy refuses; skipping role client",
                    defn.name, runs,
                )
                continue
            role_effort = (
                None
                if is_builtin_antigravity
                else (effort or resolve_tuning(model_pref, runs).reasoning_effort)
            )
            roles.append(LLMRole(
                f"subagent:{defn.name}", runs,
                reasoning_effort=role_effort,
                effort_follows=bool(effort),
                follow_effort=effort if effort else None,
                own_client=True,
                # DALTON-HOOK(subagent-model-pin): a pinned model with no client
                # must not run on a silent copy of the main client;
                # demote_clientless turns it into Inherit and says so.
                fallback_to_main=not defn.model,
            ))
    return roles


def demote_clientless(
    config: Any,
    *,
    role: AgentRole = "analyst",
    slot: str = "primary",
) -> None:
    """After the clients are built, a pinned model that got no client is Inherit.

    That is a custom model whose last key was removed, or a provider with no
    key on this deployment: the first pass checks names and plans, not keys,
    so it cannot see either. The role also loses the prompt guidance
    ``resolve_clients`` stamped from its pinned model, since the subagent now
    runs the turn's.
    """
    # DALTON-HOOK(subagent-model-pin): non-primary slots do not build subagent
    # clients (roles=[]), and a role like chief_of_staff withholds analyst-only
    # subagents, so only inspect resolved.for_role(role) on the primary slot.
    if slot != "primary":
        return
    resolved = config.subagents.resolved
    if resolved is None:
        return
    definitions = dict(resolved.definitions)
    changed = False
    for defn in resolved.for_role(role):
        name = defn.name
        key = f"subagent:{name}"
        if not defn.model or key in config.subsidiary_llm_clients:
            continue
        # DALTON-HOOK(subagent-model-pin): the demotion is visible in the logs.
        logger.warning(
            f"[CHAT] Subagent {name!r} pins {defn.model!r}, which got no client; "
            "it runs on this turn's model instead"
        )
        config.role_prompt_guidance.pop(key, None)
        definitions[name] = replace(defn, model=None)
        changed = True
    if changed:
        config.subagents.resolved = replace(resolved, definitions=definitions)


def subagent_models(
    config: Any, model_pref: dict, turn_model: str, *, role: AgentRole = "analyst",
) -> dict[str, RunModel]:
    """The model each subagent runs and the level it sends, by name.

    Read off the client the compiler will hand the subagent, not off its pin:
    a pinned role with no key of its own runs a copy of the main client, and
    an effort with no pin runs the turn's model at that effort. A role with no
    client of its own runs the turn's (``demote_clientless`` has already
    unpinned one whose client could not be built), as ``config.runs_on``
    names it.
    """
    models: dict[str, RunModel] = {}
    for defn in turn_roster(config.subagents).for_role(role):
        client = config.subsidiary_llm_clients.get(f"subagent:{defn.name}")
        model = (
            card_model(model_pref, client, defn.model or turn_model)
            if client is not None
            else config.runs_on
        )
        if model:
            models[defn.name] = model
    return models


def run_effort(client: Any, name: str) -> str | None:
    """The level a run on ``client`` sends, None for a model with no levels.

    No client yet is the turn's own, built later from the manifest by name
    with no level asked (``AgentConfig.get_llm_client``), so it sends that
    model's default.
    """
    if client is not None:
        return client_effort(client)
    return LLM.get_model_config().get_reasoning_effort_default(name)


def card_model(model_pref: dict, client: Any, name: str) -> RunModel | None:
    """What a card names for a run on ``client``: the catalog model it runs
    (``name`` for a client the factory never built, or none built yet), the
    provider serving it, and the level it sends. None where no catalog
    provider serves it, since there is no mark to show."""
    runs = catalog_model(client) or name
    provider = _serving_provider(model_pref, runs)
    if not provider:
        return None
    effort = run_effort(client, runs)
    display_name: str | None = None
    # DALTON-HOOK(subagent-actual-model): attach derived display_name (and Antigravity
    # effort) on admission model when the catalog entry lacks a visible display_name.
    try:
        from src.dalton.llm.antigravity_series import resolve_catalog_model_display

        _, effort, display_name = resolve_catalog_model_display(
            runs,
            provider=provider,
            effort=effort,
            only_when_catalog_lacks_visible_name=True,
        )
    except Exception:
        pass
    return {
        "id": runs,
        "provider": provider,
        **({"effort": effort} if effort else {}),
        **({"display_name": display_name} if display_name else {}),
    }


def _serving_provider(model_pref: dict, name: str) -> str | None:
    """The catalog provider serving ``name``. A user's own provider is a
    variant of a catalog one, which is the one with a mark to show."""
    provider = (user_models.model_entry(model_pref, name) or {}).get("provider")
    custom = user_models.custom_provider(model_pref, provider)
    return (custom or {}).get("parent_provider") or provider
