"""Stdlib-only parser and evaluator for ``DALTON_CAP:<expr>`` boolean expressions.

Shared by:
- ``src/dalton/content_assembly.py`` (runtime assembly against active capabilities),
- ``scripts/standalone/release_exclusions.py`` (Core release packaging under bare ``python3``).

Keep this module strictly stdlib-only and Python 3.9+ compatible (no ``StrEnum`` or
``src.dalton.capabilities`` imports) so ``package_release.sh`` can import it with bare
``python3`` in any environment.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from pathlib import Path
import re

VALID_EXPR_CHARS_RE = re.compile(r"^[a-z0-9_,|!]+$")


class CapabilityExprError(ValueError):
    """Raised when a ``DALTON_CAP`` expression is empty or syntactically invalid."""


def _format_expr_loc(path: Path | str | None, line_no: int | None) -> str:
    loc = Path(path).as_posix() if path is not None else "<string>"
    if line_no is not None:
        loc = f"{loc}:{line_no}"
    return loc


def parse_capability_expr(
    expr: str,
    *,
    path: Path | str | None = None,
    line_no: int | None = None,
    error_cls: type[ValueError] = CapabilityExprError,
) -> tuple[tuple[tuple[bool, str], ...], ...]:
    """Parse a DNF capability expression (``|`` OR, ``,`` AND, ``!`` NOT).

    Returns a tuple of OR-clauses, each a tuple of ``(negate, cap_name)`` pairs.
    """
    loc = _format_expr_loc(path, line_no)
    raw = expr.strip()
    if not raw:
        raise error_cls(f"{loc}: empty DALTON_CAP expression")
    if not VALID_EXPR_CHARS_RE.fullmatch(raw):
        raise error_cls(
            f"{loc}: invalid DALTON_CAP expression {expr!r} "
            "(only lowercase [a-z0-9_], ',', '|', '!' are allowed)"
        )

    clauses: list[tuple[tuple[bool, str], ...]] = []
    for or_part in raw.split("|"):
        if not or_part:
            raise error_cls(
                f"{loc}: invalid DALTON_CAP expression {expr!r} (empty OR operand)"
            )
        terms: list[tuple[bool, str]] = []
        for term in or_part.split(","):
            if not term or term == "!":
                raise error_cls(
                    f"{loc}: invalid DALTON_CAP expression {expr!r} (empty AND operand)"
                )
            negate = term.startswith("!")
            cap_name = term[1:] if negate else term
            if "!" in cap_name or not cap_name:
                raise error_cls(
                    f"{loc}: invalid DALTON_CAP expression {expr!r} (misplaced '!')"
                )
            terms.append((negate, cap_name))
        clauses.append(tuple(terms))
    return tuple(clauses)


def eval_parsed_capability_expr(
    clauses: tuple[tuple[tuple[bool, str], ...], ...],
    resolve_cap: Callable[[str], bool],
) -> bool:
    """Evaluate parsed DNF clauses without short-circuiting so every term is validated."""
    matched = False
    for clause in clauses:
        all_ok = True
        for negate, cap_name in clause:
            present = bool(resolve_cap(cap_name))
            if negate:
                present = not present
            if not present:
                all_ok = False
        if all_ok:
            matched = True
    return matched


def partial_eval_capability_expr(
    expr: str,
    *,
    fixed_false: Collection[str],
    path: Path | str | None = None,
    line_no: int | None = None,
) -> bool | str:
    """Partially evaluate ``expr`` with ``fixed_false`` capabilities permanently False.

    Capabilities outside ``fixed_false`` remain symbolic so Standalone Core runtime
    assembly can still toggle them per deployment:
    - Returns ``False`` when every OR-clause is falsified by ``fixed_false``.
    - Returns ``True`` when at least one OR-clause is unconditionally satisfied
      (all of its terms are negated capabilities in ``fixed_false``).
    - Otherwise returns the simplified expression string with ``fixed_false`` terms
      eliminated.
    """
    clauses = parse_capability_expr(expr, path=path, line_no=line_no)
    false_set = frozenset(fixed_false)
    remaining_clauses: list[str] = []
    for clause in clauses:
        kept_terms: list[str] = []
        clause_dead = False
        for negate, cap_name in clause:
            if cap_name in false_set:
                if negate:
                    # !False is True -> omit from AND-clause.
                    continue
                clause_dead = True
                break
            kept_terms.append(f"!{cap_name}" if negate else cap_name)
        if clause_dead:
            continue
        if not kept_terms:
            # All terms in this OR-clause were !False -> unconditionally True.
            return True
        clause_str = ",".join(kept_terms)
        if clause_str not in remaining_clauses:
            remaining_clauses.append(clause_str)
    if not remaining_clauses:
        return False
    return "|".join(remaining_clauses)
