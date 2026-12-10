"""The checks ``PUT /api/v1/users/me/preferences`` runs on the account defaults:
default and Background models, the account-wide reasoning effort and the
search engine.

The route and ``switch_thread_model(action="set_account_default")`` both call
``validate_account_defaults``, so a value the Settings page refuses is refused
before the research director puts a confirmation card to the user.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException


def validate_account_defaults(
    model_pref: dict[str, Any] | None,
    other_pref: dict[str, Any] | None,
    *,
    effective: dict[str, Any] | None = None,
    stored_model_pref: dict[str, Any] | None = None,
    check_dalton_keys: bool = True,
) -> None:
    """Raise the route's 400 for a value in either patch it would refuse.

    ``effective`` is the model column as it will look after the patch (the
    stored row merged with ``model_pref``); ``check_dalton_keys`` is False where
    the caller validates the ``dalton_*`` keys itself, as the route does inside
    its lock when notify keys are touched.
    """
    from src.llms.preferences import TuningError
    from src.server.app import users as users_app

    if model_pref:
        if effective is None:
            effective = users_app._effective_model_preference(
                dict(stored_model_pref or {}), model_pref
            )
        users_app._validate_model_tuning(model_pref, effective)
        users_app._validate_default_model_choices(model_pref)
        if check_dalton_keys:
            from src.dalton.llm.model_prefs import validate_dalton_model_preferences

            try:
                validate_dalton_model_preferences(
                    model_pref,
                    effective_model_preference=effective,
                    stored_model_preference=stored_model_pref,
                )
            except TuningError as exc:
                raise users_app._tuning_400(exc) from exc

    # Shape only (None = key deletion, allowed); tier gating happens at resolve time.
    if other_pref and (
        other_pref.get("search_provider") is not None
        or other_pref.get("search_depth") is not None
    ):
        from src.tools.web.manifest import (
            CAPABILITY_SEARCH,
            providers_with_capability,
            search_levels,
        )

        providers = providers_with_capability(CAPABILITY_SEARCH)

        sp = other_pref.get("search_provider")
        if sp is not None and (not isinstance(sp, str) or sp not in providers):
            raise HTTPException(
                status_code=400,
                detail=f"search_provider must be one of {sorted(providers)}",
            )

        sd = other_pref.get("search_depth")
        if sd is not None:
            # Depth names are provider-scoped: validate against the provider
            # in this payload, or any provider when none is being set (the
            # effective provider isn't known at write time).
            valid_depths = search_levels(sp)
            if not isinstance(sd, str) or sd not in valid_depths:
                raise HTTPException(
                    status_code=400,
                    detail=f"search_depth must be one of {sorted(valid_depths)}",
                )


__all__ = ["validate_account_defaults"]
