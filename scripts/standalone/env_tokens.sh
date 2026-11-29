#!/usr/bin/env bash
# Shared `.env` secret/token backfill helper for Standalone Core scripts
# (`init.sh`, `upgrade.sh`, `restore.sh`).
#
# Usage (sourced):
#   source "${SCRIPT_DIR}/env_tokens.sh"
#   added="$(ensure_env_tokens "$ENV_FILE" KEY_A KEY_B ...)"
#   added="$(ensure_research_host_tokens "$ENV_FILE")"
#
# Rules:
#   - Generates 32-byte lowercase hex secrets (`secrets.token_hex(32)`),
#     guaranteed distinct across all target keys.
#   - Fills ONLY missing, empty, or obvious dev-placeholder values
#     (`langalpha-local-dev-encryption-key`); never overwrites existing values.
#   - Writes atomically, creating the temp file with mode `0600`, preserving
#     original group ownership (`chgrp` / `os.chown(-1, gid)`) and restrictive
#     existing permissions (e.g. `0600` / `0640`), while tightening group-writable,
#     world-accessible, or unpreservable-group modes to `0600`.
#   - Prints space-separated list of newly generated key names on stdout.

ensure_env_tokens() {
  local env_path="$1"
  shift
  if [[ -z "$env_path" || ! -f "$env_path" ]]; then
    echo "ERROR: ensure_env_tokens requires an existing .env file: ${env_path}" >&2
    return 1
  fi
  if [[ "$#" -eq 0 ]]; then
    return 0
  fi
  python3 - "$env_path" "$@" <<'PY'
from __future__ import annotations

import os
import re
import secrets
import stat
import sys

env_path = sys.argv[1]
target_keys = [k.strip() for k in sys.argv[2:] if k.strip()]
if not target_keys:
    sys.exit(0)

PLACEHOLDER_VALUES = {"langalpha-local-dev-encryption-key"}
line_re = re.compile(r"^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_]*)(\s*[=:])(.*)$")

with open(env_path, encoding="utf-8") as fh:
    lines = fh.readlines()

existing: dict[str, tuple[int, str]] = {}
for idx, raw in enumerate(lines):
    stripped = raw.strip()
    if not stripped or stripped.startswith("#"):
        continue
    m = line_re.match(raw.rstrip("\r\n"))
    if not m:
        continue
    key = m.group(2)
    val = m.group(4).strip()
    if val and val[0] in ("'", '"'):
        end = val.find(val[0], 1)
        val = val[1:end] if end > 0 else val[1:]
    elif val:
        val = re.split(r"\s+#", val, maxsplit=1)[0].strip()
    existing[key] = (idx, val)

used_vals = {
    existing[k][1]
    for k in target_keys
    if k in existing and existing[k][1] and existing[k][1] not in PLACEHOLDER_VALUES
}
added_keys: list[str] = []

for key in target_keys:
    cur_idx, cur_val = existing.get(key, (-1, ""))
    if cur_val and cur_val not in PLACEHOLDER_VALUES:
        continue
    new_val = secrets.token_hex(32)
    while new_val in used_vals:
        new_val = secrets.token_hex(32)
    used_vals.add(new_val)
    new_line = f"{key}={new_val}\n"
    if cur_idx >= 0:
        lines[cur_idx] = new_line
    else:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] = lines[-1] + "\n"
        lines.append(new_line)
    added_keys.append(key)

if added_keys:
    st_info = os.stat(env_path)
    orig_mode = stat.S_IMODE(st_info.st_mode)
    orig_gid = st_info.st_gid
    target_mode = 0o600 if (orig_mode & 0o027) else orig_mode
    tmp_path = f"{env_path}.tmp-tokens-{os.getpid()}"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.writelines(lines)
            out.flush()
            os.fsync(out.fileno())
        group_preserved = False
        try:
            os.chown(tmp_path, -1, orig_gid)
            group_preserved = os.stat(tmp_path).st_gid == orig_gid
        except OSError:
            group_preserved = False
        if not group_preserved:
            target_mode = 0o600
        os.chmod(tmp_path, target_mode)
        os.replace(tmp_path, env_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise

print(" ".join(added_keys))
PY
}

ensure_research_host_tokens() {
  local env_path="$1"
  ensure_env_tokens "$env_path" "DALTON_RESEARCH_HOST_TOKEN" "DALTON_RESEARCH_ADMIN_TOKEN"
}

# Detect renamed legacy environment variable keys still present as top-level
# assignments in `.env` (read-only; skips comments and multiline quoted values).
# Prints space-separated legacy key names on stdout; always exits 0.
detect_renamed_env_keys() {
  local env_path="$1"
  if [[ -z "$env_path" || ! -f "$env_path" ]]; then
    return 0
  fi
  python3 - "$env_path" <<'PY'
from __future__ import annotations

import re
import sys

env_path = sys.argv[1]
LEGACY_KEYS = (
    "GINLIX_DATA_URL",
    "GINLIX_DATA_WS_URL",
    "GINLIX_DATA_SEC_ENABLED",
    "AUTH_SERVICE_URL",
    "GINLIXFLOW_BASE_URL",
    "PDF_RENDER_INTERNAL_BASE",
    "EGRESS_RELAY_LOOPBACK_URL",
    "EGRESS_RELAY_BASE_URL",
    "PUBLIC_API_BASE_URL",
)
LEGACY_SET = frozenset(LEGACY_KEYS)
line_re = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*[=:](.*)$")

try:
    with open(env_path, encoding="utf-8") as fh:
        lines = fh.readlines()
except OSError:
    sys.exit(0)

found: list[str] = []
in_quote: str | None = None

for raw in lines:
    line = raw.rstrip("\r\n")
    if in_quote is not None:
        if in_quote == "'":
            if "'" in line:
                in_quote = None
        else:
            i = 0
            while i < len(line):
                if line[i] == "\\" and i + 1 < len(line):
                    i += 2
                    continue
                if line[i] == '"':
                    in_quote = None
                    break
                i += 1
        continue

    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        continue
    m = line_re.match(line)
    if not m:
        continue
    key, raw_rhs = m.group(1), m.group(2)
    if key in LEGACY_SET and key not in found:
        found.append(key)

    rest = raw_rhs.lstrip(" \t")
    if rest.startswith("'"):
        if rest.find("'", 1) < 0:
            in_quote = "'"
    elif rest.startswith('"'):
        i = 1
        closed = False
        while i < len(rest):
            if rest[i] == "\\" and i + 1 < len(rest):
                i += 2
                continue
            if rest[i] == '"':
                closed = True
                break
            i += 1
        if not closed:
            in_quote = '"'

if found:
    print(" ".join(found))
PY
}

# Migrate renamed environment variable keys in `.env` (e.g. upstream #896
# EGRESS_RELAY_BASE_URL -> SERVER_SANDBOX_URL) so upgrades from older releases
# clean up legacy keys without losing values.
# Follows Docker Compose `.env` effective assignment (`KEY=val` and `KEY: val`),
# top-to-bottom interpolation, and upstream blank semantics (BLANK_IS_A_VALUE):
# rewrites references to renamed legacy keys, treats equivalent interpolated
# values as non-conflicting, emits each target key at most once, verifies
# post-rewrite effective values match pre-rewrite values, skips rewriting with
# a notice when multiline quoted values or other non-line-oriented syntax are
# present (backend compatibility keeps boot working), and aborts without
# modifying `.env` when distinct legacy keys resolve to conflicting values.
migrate_renamed_env_keys() {
  local env_path="$1"
  if [[ -z "$env_path" || ! -f "$env_path" ]]; then
    return 0
  fi
  python3 - "$env_path" <<'PY'
from __future__ import annotations

import os
import re
import stat
import sys

env_path = sys.argv[1]
RENAMED = (
    ("GINLIX_DATA_URL", "LANGALPHA_DATA_URL"),
    ("GINLIX_DATA_WS_URL", "LANGALPHA_DATA_WS_URL"),
    ("GINLIX_DATA_SEC_ENABLED", "LANGALPHA_DATA_SEC_ENABLED"),
    ("AUTH_SERVICE_URL", "PLATFORM_SERVICE_URL"),
    ("GINLIXFLOW_BASE_URL", "SERVER_LOOPBACK_URL"),
    ("PDF_RENDER_INTERNAL_BASE", "SERVER_LOOPBACK_URL"),
    ("EGRESS_RELAY_LOOPBACK_URL", "SERVER_LOOPBACK_URL"),
    ("EGRESS_RELAY_BASE_URL", "SERVER_SANDBOX_URL"),
    ("PUBLIC_API_BASE_URL", "LANGALPHA_DATA_SANDBOX_URL"),
)
RENAMED_MAP = dict(RENAMED)
BLANK_IS_A_VALUE_OLD = frozenset({"GINLIX_DATA_SEC_ENABLED"})
BLANK_IS_A_VALUE_NEW = frozenset({RENAMED_MAP[k] for k in BLANK_IS_A_VALUE_OLD})
TARGET_TO_OLD: dict[str, list[str]] = {}
for _old, _new in RENAMED:
    TARGET_TO_OLD.setdefault(_new, []).append(_old)
ALL_KEYS = frozenset(RENAMED_MAP.keys()) | frozenset(TARGET_TO_OLD.keys())
line_re = re.compile(r"^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_]*)(\s*[=:])(.*)$")
ident_re = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

with open(env_path, encoding="utf-8") as fh:
    lines = fh.readlines()


def _line_ending(raw: str) -> str:
    if raw.endswith("\r\n"):
        return "\r\n"
    if raw.endswith("\n"):
        return "\n"
    return ""


def _parse_rhs(raw_rhs: str) -> tuple[str, str, str, str]:
    """Split raw RHS into (lead_ws, body, quote_kind, tail)."""
    n = len(raw_rhs)
    pos = 0
    while pos < n and raw_rhs[pos] in (" ", "\t"):
        pos += 1
    lead_ws = raw_rhs[:pos]
    rest = raw_rhs[pos:]
    if not rest:
        return lead_ws, "", "", ""
    if rest[0] == "'":
        end = rest.find("'", 1)
        if end > 0:
            return lead_ws, rest[1:end], "'", rest[end + 1 :]
        return lead_ws, rest[1:], "'", ""
    if rest[0] == '"':
        i = 1
        while i < len(rest):
            ch = rest[i]
            if ch == "\\" and i + 1 < len(rest):
                i += 2
                continue
            if ch == '"':
                return lead_ws, rest[1:i], '"', rest[i + 1 :]
            i += 1
        return lead_ws, rest[1:], '"', ""
    # Unquoted: inline comment starts at whitespace followed by '#'
    m_comment = re.search(r"[ \t]+#", rest)
    if m_comment:
        val_part = rest[: m_comment.start()]
        tail = rest[m_comment.start() :]
    else:
        val_part = rest
        tail = ""
    trimmed = val_part.rstrip(" \t")
    tail = val_part[len(trimmed) :] + tail
    return lead_ws, trimmed, "", tail


def _find_matching_brace(text: str, open_idx: int, *, double_quoted: bool) -> int:
    depth = 1
    i = open_idx + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if double_quoted and ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "$":
            i += 2
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "{":
            depth += 1
            i += 2
            continue
        if ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _split_brace_expr(inner: str) -> tuple[str, str, str] | None:
    m = ident_re.match(inner)
    if not m:
        return None
    name = m.group(0)
    rest = inner[m.end() :]
    if not rest:
        return name, "", ""
    for op in (":-", "-", ":+", "+", ":?", "?"):
        if rest.startswith(op):
            return name, op, rest[len(op) :]
    return None


def _eval_template(text: str, env: dict[str, str], *, double_quoted: bool) -> str:
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if double_quoted and ch == "\\" and i + 1 < n:
            nxt = text[i + 1]
            esc_map = {'"': '"', "\\": "\\", "n": "\n", "r": "\r", "t": "\t", "$": "$"}
            out.append(esc_map.get(nxt, "\\" + nxt))
            i += 2
            continue
        if ch == "$":
            if i + 1 < n and text[i + 1] == "$":
                out.append("$")
                i += 2
                continue
            if i + 1 < n and text[i + 1] == "{":
                close_idx = _find_matching_brace(text, i + 1, double_quoted=double_quoted)
                if close_idx != -1:
                    inner = text[i + 2 : close_idx]
                    parsed = _split_brace_expr(inner)
                    if parsed is not None:
                        name, op, arg = parsed
                        is_set = name in env
                        val = env.get(name, "")
                        if op == "":
                            out.append(val)
                        elif op == ":-":
                            out.append(
                                val
                                if (is_set and val != "")
                                else _eval_template(arg, env, double_quoted=double_quoted)
                            )
                        elif op == "-":
                            out.append(
                                val
                                if is_set
                                else _eval_template(arg, env, double_quoted=double_quoted)
                            )
                        elif op == ":+":
                            out.append(
                                _eval_template(arg, env, double_quoted=double_quoted)
                                if (is_set and val != "")
                                else ""
                            )
                        elif op == "+":
                            out.append(
                                _eval_template(arg, env, double_quoted=double_quoted)
                                if is_set
                                else ""
                            )
                        elif op in (":?", "?"):
                            out.append(val)
                        i = close_idx + 1
                        continue
            elif i + 1 < n:
                m = ident_re.match(text, i + 1)
                if m:
                    out.append(env.get(m.group(0), ""))
                    i = m.end()
                    continue
        out.append(ch)
        i += 1
    return "".join(out)


def _rewrite_template_refs(
    text: str, rename_map: dict[str, str], *, double_quoted: bool
) -> tuple[str, bool]:
    out: list[str] = []
    changed = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if double_quoted and ch == "\\" and i + 1 < n:
            out.append(text[i : i + 2])
            i += 2
            continue
        if ch == "$":
            if i + 1 < n and text[i + 1] == "$":
                out.append("$$")
                i += 2
                continue
            if i + 1 < n and text[i + 1] == "{":
                close_idx = _find_matching_brace(text, i + 1, double_quoted=double_quoted)
                if close_idx != -1:
                    inner = text[i + 2 : close_idx]
                    parsed = _split_brace_expr(inner)
                    if parsed is not None:
                        name, op, arg = parsed
                        new_name = rename_map.get(name, name)
                        if new_name != name:
                            changed = True
                        if op:
                            new_arg, arg_changed = _rewrite_template_refs(
                                arg, rename_map, double_quoted=double_quoted
                            )
                            if arg_changed:
                                changed = True
                            out.append("${" + new_name + op + new_arg + "}")
                        else:
                            out.append("${" + new_name + "}")
                        i = close_idx + 1
                        continue
            elif i + 1 < n:
                m = ident_re.match(text, i + 1)
                if m:
                    name = m.group(0)
                    new_name = rename_map.get(name, name)
                    if new_name != name:
                        changed = True
                    out.append("$" + new_name)
                    i = m.end()
                    continue
        out.append(ch)
        i += 1
    return "".join(out), changed


def _collect_template_refs(text: str, *, double_quoted: bool) -> set[str]:
    refs: set[str] = set()
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if double_quoted and ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "$":
            if i + 1 < n and text[i + 1] == "$":
                i += 2
                continue
            if i + 1 < n and text[i + 1] == "{":
                close_idx = _find_matching_brace(text, i + 1, double_quoted=double_quoted)
                if close_idx != -1:
                    inner = text[i + 2 : close_idx]
                    parsed = _split_brace_expr(inner)
                    if parsed is not None:
                        name, op, arg = parsed
                        refs.add(name)
                        if op:
                            refs |= _collect_template_refs(arg, double_quoted=double_quoted)
                        i = close_idx + 1
                        continue
            elif i + 1 < n:
                m = ident_re.match(text, i + 1)
                if m:
                    refs.add(m.group(0))
                    i = m.end()
                    continue
        i += 1
    return refs


def _eval_lines(src_lines: list[str]) -> tuple[dict[str, str], dict[int, tuple[str, str]]]:
    env: dict[str, str] = {}
    per_line: dict[int, tuple[str, str]] = {}
    for idx, raw in enumerate(src_lines):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = line_re.match(raw.rstrip("\r\n"))
        if not m:
            continue
        key = m.group(2)
        _lead_ws, body, quote_kind, _tail = _parse_rhs(m.group(4))
        if quote_kind == "'":
            val = body
        elif quote_kind == '"':
            val = _eval_template(body, env, double_quoted=True)
        else:
            val = _eval_template(body, env, double_quoted=False)
        env[key] = val
        per_line[idx] = (key, val)
    return env, per_line


def _format_literal_rhs(val: str, tail: str) -> str:
    if val == "":
        return tail
    if not re.search(r"[\s#$'\"\\\r\n]", val):
        return f"{val}{tail}"
    if "'" not in val and "\n" not in val and "\r" not in val:
        return f"'{val}'{tail}"
    escaped = (
        val.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"{tail}'


def _render_assignment(
    prefix: str, key: str, sep: str, lead_ws: str, body: str, quote_kind: str, tail: str, nl: str
) -> str:
    if ":" in sep:
        out_sep = "="
        out_lead = ""
    else:
        out_sep = sep
        out_lead = lead_ws
    if quote_kind:
        rhs = f"{out_lead}{quote_kind}{body}{quote_kind}{tail}"
    else:
        rhs = f"{out_lead}{body}{tail}"
    return f"{prefix}{key}{out_sep}{rhs}{nl}"


def _is_meaningful(val: str, *, blank_is_value: bool) -> bool:
    if blank_is_value:
        return True
    return bool(val.strip())


def _detect_unsupported_syntax(src_lines: list[str]) -> str | None:
    """Return a reason when .env uses multiline or complex syntax unsafe for line-by-line rewrite."""
    for idx, raw in enumerate(src_lines, start=1):
        line = raw.rstrip("\r\n")
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = line_re.match(line)
        if not m:
            return f"line {idx}: non-assignment or continuation line"
        raw_rhs = m.group(4)
        rest = raw_rhs.lstrip(" \t")
        if not rest:
            continue
        if rest[0] == "'":
            end = rest.find("'", 1)
            if end < 0:
                return f"line {idx}: multiline or unclosed single-quoted value"
            tail = rest[end + 1 :].lstrip(" \t")
            if tail and not tail.startswith("#"):
                return f"line {idx}: trailing content after closing single quote"
        elif rest[0] == '"':
            i = 1
            closed_at = -1
            while i < len(rest):
                ch = rest[i]
                if ch == "\\" and i + 1 < len(rest):
                    i += 2
                    continue
                if ch == '"':
                    closed_at = i
                    break
                i += 1
            if closed_at < 0:
                return f"line {idx}: multiline or unclosed double-quoted value"
            tail = rest[closed_at + 1 :].lstrip(" \t")
            if tail and not tail.startswith("#"):
                return f"line {idx}: trailing content after closing double quote"
        elif rest[0] == "`":
            return f"line {idx}: backtick-quoted value"
        else:
            m_comment = re.search(r"[ \t]+#", rest)
            val_part = rest[: m_comment.start()] if m_comment else rest
            trimmed = val_part.rstrip(" \t")
            bs_count = len(trimmed) - len(trimmed.rstrip("\\"))
            if bs_count % 2 == 1:
                return f"line {idx}: trailing backslash line continuation"
    return None


unsupported_reason = _detect_unsupported_syntax(lines)
if unsupported_reason is not None:
    print(
        f"NOTICE: migrate_renamed_env_keys skipped {env_path} ({unsupported_reason}); "
        "file left unchanged. The backend supports legacy setting names; "
        "rename legacy keys manually when convenient.",
        file=sys.stderr,
    )
    sys.exit(0)


# Parse every assignment line and evaluate effective values top-to-bottom under Compose semantics.
parsed_lines: dict[int, tuple[str, str, str, str, str, str, str, str]] = {}
key_lines: dict[str, list[int]] = {}
for idx, raw in enumerate(lines):
    stripped = raw.strip()
    if not stripped or stripped.startswith("#"):
        continue
    m = line_re.match(raw.rstrip("\r\n"))
    if not m:
        continue
    prefix, key, sep, raw_rhs = m.group(1), m.group(2), m.group(3), m.group(4)
    lead_ws, body, quote_kind, tail = _parse_rhs(raw_rhs)
    nl = _line_ending(raw)
    parsed_lines[idx] = (prefix, key, sep, lead_ws, body, quote_kind, tail, nl)
    key_lines.setdefault(key, []).append(idx)

effective_before, per_line_before = _eval_lines(lines)

drop_indices: set[int] = set()
replace_lines: dict[int, str] = {}
migrated: list[str] = []
conflicts: list[str] = []
active_renames: dict[str, str] = {}
expected_effective: dict[str, str] = {
    k: v for k, v in effective_before.items() if k not in RENAMED_MAP
}

for new_key, old_keys in TARGET_TO_OLD.items():
    present_old = [k for k in old_keys if k in key_lines]
    if not present_old:
        continue

    for ok in present_old:
        active_renames[ok] = new_key

    blank_is_val = new_key in BLANK_IS_A_VALUE_NEW
    new_present = new_key in key_lines
    new_val = effective_before.get(new_key, "")
    new_meaningful = new_present and _is_meaningful(new_val, blank_is_value=blank_is_val)

    meaningful_old: list[tuple[str, int, str]] = []
    for old_key in present_old:
        last_idx = key_lines[old_key][-1]
        oval = effective_before[old_key]
        if _is_meaningful(oval, blank_is_value=blank_is_val):
            meaningful_old.append((old_key, last_idx, oval))

    if not new_meaningful:
        distinct_vals = {
            (oval if blank_is_val else oval.strip())
            for _, _, oval in meaningful_old
        }
        if len(distinct_vals) > 1:
            detail = ", ".join(f"{ok}={oval!r}" for ok, _, oval in meaningful_old)
            conflicts.append(f"{new_key} has conflicting legacy keys: {detail}")
            continue

    all_old_indices = [i for ok in present_old for i in key_lines[ok]]
    all_new_indices = list(key_lines.get(new_key, []))

    if new_meaningful:
        keep_idx = all_new_indices[-1]
        expected_effective[new_key] = new_val
        for i in all_old_indices:
            drop_indices.add(i)
        for i in all_new_indices:
            if i != keep_idx:
                drop_indices.add(i)
        for ok in present_old:
            migrated.append(f"{ok}(removed)")
    elif meaningful_old:
        # Prefer a winner whose RHS does not reference another alias mapping to the same target.
        same_target_keys = set(old_keys) | {new_key}
        non_self_ref = []
        for ok, lidx, oval in meaningful_old:
            _p, _k, _s, _lw, body, qk, _t, _nl = parsed_lines[lidx]
            refs = set() if qk == "'" else _collect_template_refs(body, double_quoted=(qk == '"'))
            if not (refs & same_target_keys):
                non_self_ref.append((ok, lidx, oval))
        pool = non_self_ref if non_self_ref else meaningful_old
        winner_key, w_idx, w_val = min(pool, key=lambda item: item[1])
        expected_effective[new_key] = w_val
        w_prefix, _wk, w_sep, w_lead, w_body, w_qk, w_tail, w_nl = parsed_lines[w_idx]
        replace_lines[w_idx] = _render_assignment(
            w_prefix, new_key, w_sep, w_lead, w_body, w_qk, w_tail, w_nl
        )
        for i in all_old_indices:
            if i != w_idx:
                drop_indices.add(i)
        for i in all_new_indices:
            drop_indices.add(i)
        for ok in present_old:
            if ok == winner_key:
                migrated.append(f"{ok}->{new_key}")
            else:
                migrated.append(f"{ok}(removed)")
    else:
        for i in all_old_indices:
            drop_indices.add(i)
        if len(all_new_indices) > 1:
            keep_idx = all_new_indices[-1]
            for i in all_new_indices:
                if i != keep_idx:
                    drop_indices.add(i)
        if all_new_indices:
            expected_effective[new_key] = effective_before[new_key]
        else:
            expected_effective.pop(new_key, None)
        for ok in present_old:
            migrated.append(f"{ok}(removed)")

if conflicts:
    for msg in conflicts:
        print(f"ERROR: migrate_renamed_env_keys conflict: {msg}", file=sys.stderr)
    print(
        f"ERROR: Resolve the conflicting legacy keys in {env_path} and re-run.",
        file=sys.stderr,
    )
    sys.exit(1)

# Rewrite variable references to migrated legacy keys in all kept lines (outside single quotes).
if active_renames:
    for idx, raw in enumerate(lines):
        if idx in drop_indices:
            continue
        cur_line = replace_lines.get(idx, raw)
        m = line_re.match(cur_line.rstrip("\r\n"))
        if not m:
            continue
        prefix, key, sep, raw_rhs = m.group(1), m.group(2), m.group(3), m.group(4)
        lead_ws, body, quote_kind, tail = _parse_rhs(raw_rhs)
        if quote_kind == "'":
            continue
        new_body, body_changed = _rewrite_template_refs(
            body, active_renames, double_quoted=(quote_kind == '"')
        )
        if body_changed:
            replace_lines[idx] = _render_assignment(
                prefix, key, sep, lead_ws, new_body, quote_kind, tail, _line_ending(cur_line)
            )

changed = bool(drop_indices or replace_lines)
out_lines: list[str] = []
kept_orig_indices: list[int] = []
if changed:
    for idx, raw in enumerate(lines):
        if idx in drop_indices:
            continue
        out_lines.append(replace_lines.get(idx, raw))
        kept_orig_indices.append(idx)

    # Verify effective values under Compose semantics after rewrite; materialize any line whose
    # interpolation would change due to ordering, reassignment, or self-reference.
    for _pass in range(len(out_lines) + 2):
        effective_after, per_line_after = _eval_lines(out_lines)
        fixed_any = False
        for out_idx, orig_idx in enumerate(kept_orig_indices):
            if out_idx not in per_line_after:
                continue
            cur_key, cur_val = per_line_after[out_idx]
            orig_key, orig_val = per_line_before[orig_idx]
            target_val = (
                expected_effective[cur_key]
                if cur_key in expected_effective and orig_key != cur_key
                else orig_val
            )
            if cur_val != target_val:
                m = line_re.match(out_lines[out_idx].rstrip("\r\n"))
                if m:
                    prefix, key, sep, raw_rhs = m.group(1), m.group(2), m.group(3), m.group(4)
                    _lw, _b, _qk, tail = _parse_rhs(raw_rhs)
                    lit_rhs = _format_literal_rhs(target_val, tail)
                    out_sep = "=" if ":" in sep else sep
                    out_lines[out_idx] = f"{prefix}{key}{out_sep}{lit_rhs}{_line_ending(out_lines[out_idx])}"
                    fixed_any = True
        if not fixed_any:
            break

    effective_after, _ = _eval_lines(out_lines)
    mismatches = [
        f"{k}: before={expected_effective[k]!r} after={effective_after.get(k)!r}"
        for k in sorted(expected_effective)
        if effective_after.get(k) != expected_effective[k]
    ]
    if mismatches:
        print(
            "ERROR: migrate_renamed_env_keys verification failed: " + "; ".join(mismatches),
            file=sys.stderr,
        )
        sys.exit(1)

if changed:
    st_info = os.stat(env_path)
    orig_mode = stat.S_IMODE(st_info.st_mode)
    orig_gid = st_info.st_gid
    target_mode = 0o600 if (orig_mode & 0o027) else orig_mode
    tmp_path = f"{env_path}.tmp-migrate-{os.getpid()}"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.writelines(out_lines)
            out.flush()
            os.fsync(out.fileno())
        group_preserved = False
        try:
            os.chown(tmp_path, -1, orig_gid)
            group_preserved = os.stat(tmp_path).st_gid == orig_gid
        except OSError:
            group_preserved = False
        if not group_preserved:
            target_mode = 0o600
        os.chmod(tmp_path, target_mode)
        os.replace(tmp_path, env_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise

print(" ".join(migrated))
PY
}
