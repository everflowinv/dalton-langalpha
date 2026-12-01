"""Static preflight checks for JavaScript workflow scripts before subagent dispatch.

Runs QuickJS syntax/meta compilation plus a lightweight stdlib-only JS lexer
and scope-aware identifier scan to catch common script bugs up front:
- Syntax errors (with script-relative line numbers)
- Undeclared variables and TDZ use-before-initialization (e.g. ``const``/``let``
  referenced synchronously before its declaration)
- Literal ``agentType`` values not in the available subagent list
- Obviously non-serializable top-level return values (``Set``, ``Map``,
  ``WeakSet``, ``WeakMap``, ``RegExp``, ``Function``, ``Symbol``, ``BigInt``,
  ``Error``), directly or nested in returned object/array literals or bound to
  a top-level variable.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Collection
from dataclasses import dataclass

from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
    WorkflowScriptError,
    compile_check,
)


class WorkflowPreflightError(WorkflowScriptError):
    """Raised when a workflow script fails preflight static checks."""


@dataclass(frozen=True, slots=True)
class PreflightIssue:
    """One static issue discovered in a workflow script."""

    line: int
    kind: str
    message: str

    def format(self) -> str:
        return f"line {self.line}: {self.message}"


@dataclass(frozen=True, slots=True)
class _Token:
    kind: str  # IDENT, NUMBER, BIGINT, STRING, REGEX, TEMPLATE_HEAD, TEMPLATE_MIDDLE, TEMPLATE_TAIL, PUNCT, EOF
    value: str
    line: int
    col: int


_JS_KEYWORDS: frozenset[str] = frozenset(
    {
        "async",
        "await",
        "break",
        "case",
        "catch",
        "class",
        "const",
        "continue",
        "debugger",
        "default",
        "delete",
        "do",
        "else",
        "enum",
        "export",
        "extends",
        "false",
        "finally",
        "for",
        "from",
        "function",
        "if",
        "import",
        "in",
        "instanceof",
        "let",
        "new",
        "null",
        "of",
        "return",
        "static",
        "super",
        "switch",
        "this",
        "throw",
        "true",
        "try",
        "typeof",
        "var",
        "void",
        "while",
        "with",
        "yield",
    }
)

# Built-in JS/QuickJS globals + workflow host globals injected by prelude.js / engine.py.
_KNOWN_GLOBALS: frozenset[str] = frozenset(
    {
        # Workflow host globals
        "args",
        "agent",
        "phase",
        "log",
        "parallel",
        "pipeline",
        "probeModelCandidate",
        "lastDispatchError",
        # Standard ECMAScript / QuickJS globals
        "globalThis",
        "Infinity",
        "NaN",
        "undefined",
        "arguments",
        "eval",
        "isFinite",
        "isNaN",
        "parseFloat",
        "parseInt",
        "decodeURI",
        "decodeURIComponent",
        "encodeURI",
        "encodeURIComponent",
        "escape",
        "unescape",
        "Object",
        "Function",
        "Boolean",
        "Symbol",
        "Error",
        "EvalError",
        "RangeError",
        "ReferenceError",
        "SyntaxError",
        "TypeError",
        "URIError",
        "AggregateError",
        "InternalError",
        "Number",
        "BigInt",
        "Math",
        "Date",
        "String",
        "RegExp",
        "Array",
        "Int8Array",
        "Uint8Array",
        "Uint8ClampedArray",
        "Int16Array",
        "Uint16Array",
        "Int32Array",
        "Uint32Array",
        "Float32Array",
        "Float64Array",
        "BigInt64Array",
        "BigUint64Array",
        "Map",
        "Set",
        "WeakMap",
        "WeakSet",
        "WeakRef",
        "FinalizationRegistry",
        "ArrayBuffer",
        "SharedArrayBuffer",
        "DataView",
        "Atomics",
        "JSON",
        "Promise",
        "Proxy",
        "Reflect",
        "Intl",
        "console",
        "structuredClone",
        "atob",
        "btoa",
        "TextEncoder",
        "TextDecoder",
        "URL",
        "URLSearchParams",
        "AbortController",
        "AbortSignal",
        "queueMicrotask",
        "setTimeout",
        "clearTimeout",
        "setInterval",
        "clearInterval",
    }
)

_NON_SERIALIZABLE_CTORS: frozenset[str] = frozenset(
    {
        "Set",
        "Map",
        "WeakSet",
        "WeakMap",
        "RegExp",
        "Error",
        "TypeError",
        "RangeError",
        "ReferenceError",
        "SyntaxError",
        "URIError",
        "EvalError",
        "AggregateError",
    }
)

# Tokens after which `/` starts a regex literal rather than division.
_REGEX_PRECEDING_KEYWORDS: frozenset[str] = frozenset(
    {
        "return",
        "throw",
        "case",
        "typeof",
        "void",
        "delete",
        "in",
        "instanceof",
        "of",
        "new",
        "await",
        "yield",
        "else",
        "do",
    }
)

_REGEX_PRECEDING_PUNCTS: frozenset[str] = frozenset(
    {
        "(",
        "[",
        "{",
        ",",
        ";",
        ":",
        "?",
        "!",
        "~",
        "+",
        "-",
        "*",
        "/",
        "%",
        "**",
        "&",
        "|",
        "^",
        "&&",
        "||",
        "??",
        "=",
        "+=",
        "-=",
        "*=",
        "/=",
        "%=",
        "**=",
        "&&=",
        "||=",
        "??=",
        "&=",
        "|=",
        "^=",
        "<<=",
        ">>=",
        ">>>=",
        "==",
        "!=",
        "===",
        "!==",
        "<",
        ">",
        "<=",
        ">=",
        "<<",
        ">>",
        ">>>",
        "=>",
        "...",
    }
)

_MULTI_CHAR_PUNCTS: tuple[str, ...] = (
    ">>>=",
    "===",
    "!==",
    ">>>",
    "**=",
    "&&=",
    "||=",
    "??=",
    "<<=",
    ">>=",
    "...",
    "=>",
    "?.",
    "??",
    "&&",
    "||",
    "==",
    "!=",
    "<=",
    ">=",
    "++",
    "--",
    "<<",
    ">>",
    "**",
    "+=",
    "-=",
    "*=",
    "/=",
    "%=",
    "&=",
    "|=",
    "^=",
)

_SINGLE_CHAR_PUNCTS: frozenset[str] = frozenset("(){}[];:,.?!+-*/%&|^~<>=")

_COMPILE_LOC_RE = re.compile(r"(?:at\s+)?(<input>|eval_script):(\d+)(:\d+)?")


def _adjust_compile_error_lines(message: str) -> str:
    """Shift QuickJS wrapper-offset line numbers back to 1-based script lines.

    ``compile_check`` wraps the script in ``(async () => {\\n...\\n})`` (+1 line)
    and compiles via ``new Function(source)`` (+2 lines under ``<input>``), so
    ``<input>:N`` corresponds to script line ``N - 3`` while ``eval_script:N``
    corresponds to ``N - 1``.
    """

    def _shift(match: re.Match[str]) -> str:
        origin = match.group(1)
        raw_line = int(match.group(2))
        col_part = match.group(3) or ""
        offset = 3 if origin == "<input>" else 1
        script_line = max(1, raw_line - offset)
        return f"line {script_line}{col_part}"

    return _COMPILE_LOC_RE.sub(_shift, message)


def _is_ident_start(ch: str) -> bool:
    return ch == "_" or ch == "$" or ch.isalpha()


def _is_ident_part(ch: str) -> bool:
    return ch == "_" or ch == "$" or ch.isalnum()


def _decode_js_string_escape(src: str, pos: int, n: int) -> tuple[str, int]:
    """Decode one backslash escape starting right after ``\\``."""
    if pos >= n:
        return "", pos
    ch = src[pos]
    pos += 1
    simple = {
        "n": "\n",
        "r": "\r",
        "t": "\t",
        "b": "\b",
        "f": "\f",
        "v": "\v",
        "0": "\0",
        "\\": "\\",
        "'": "'",
        '"': '"',
        "`": "`",
    }
    if ch in simple:
        return simple[ch], pos
    if ch == "\n":
        return "", pos
    if ch == "\r":
        if pos < n and src[pos] == "\n":
            pos += 1
        return "", pos
    if ch == "x" and pos + 2 <= n:
        hx = src[pos : pos + 2]
        try:
            return chr(int(hx, 16)), pos + 2
        except ValueError:
            return ch, pos
    if ch == "u" and pos < n:
        if src[pos] == "{":
            end = src.find("}", pos + 1)
            if end != -1:
                try:
                    return chr(int(src[pos + 1 : end], 16)), end + 1
                except ValueError:
                    return ch, pos
        elif pos + 4 <= n:
            hx = src[pos : pos + 4]
            try:
                return chr(int(hx, 16)), pos + 4
            except ValueError:
                return ch, pos
    return ch, pos


def _can_start_regex(prev: _Token | None) -> bool:
    if prev is None:
        return True
    if prev.kind == "IDENT":
        return prev.value in _REGEX_PRECEDING_KEYWORDS
    if prev.kind == "PUNCT":
        return prev.value in _REGEX_PRECEDING_PUNCTS
    if prev.kind in ("TEMPLATE_HEAD", "TEMPLATE_MIDDLE"):
        return True
    return False


def _tokenize_js(source: str) -> list[_Token]:
    """Tokenize a syntactically valid JavaScript script with 1-based line numbers."""
    tokens: list[_Token] = []
    n = len(source)
    i = 0
    line = 1
    line_start = 0
    # Stack of brace depths for active template-literal `${ ... }` interpolations.
    template_brace_stack: list[int] = []
    brace_depth = 0

    def _scan_template(start_idx: int, start_line: int, start_col: int, is_head: bool) -> int:
        nonlocal line, line_start
        j = start_idx
        buf: list[str] = []
        while j < n:
            c = source[j]
            if c == "\\":
                j += 1
                if j < n and source[j] == "\n":
                    line += 1
                    line_start = j + 1
                    j += 1
                    continue
                if j < n and source[j] == "\r":
                    j += 1
                    if j < n and source[j] == "\n":
                        j += 1
                    line += 1
                    line_start = j
                    continue
                decoded, j = _decode_js_string_escape(source, j, n)
                buf.append(decoded)
                continue
            if c == "`":
                j += 1
                kind = "STRING" if is_head else "TEMPLATE_TAIL"
                tokens.append(_Token(kind, "".join(buf), start_line, start_col))
                return j
            if c == "$" and j + 1 < n and source[j + 1] == "{":
                j += 2
                kind = "TEMPLATE_HEAD" if is_head else "TEMPLATE_MIDDLE"
                tokens.append(_Token(kind, "".join(buf), start_line, start_col))
                template_brace_stack.append(brace_depth)
                return j
            if c == "\n":
                line += 1
                line_start = j + 1
            buf.append(c)
            j += 1
        kind = "STRING" if is_head else "TEMPLATE_TAIL"
        tokens.append(_Token(kind, "".join(buf), start_line, start_col))
        return j

    while i < n:
        ch = source[i]

        # Whitespace
        if ch in " \t\r\f\v\u00a0\ufeff":
            i += 1
            continue
        if ch == "\n":
            i += 1
            line += 1
            line_start = i
            continue

        tok_line = line
        tok_col = i - line_start + 1

        # Comments
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            i += 2
            while i < n and source[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            i += 2
            while i < n:
                if source[i] == "*" and i + 1 < n and source[i + 1] == "/":
                    i += 2
                    break
                if source[i] == "\n":
                    line += 1
                    line_start = i + 1
                i += 1
            continue

        # Closing brace of a template `${ ... }` interpolation
        if ch == "}" and template_brace_stack and brace_depth == template_brace_stack[-1]:
            template_brace_stack.pop()
            i = _scan_template(i + 1, tok_line, tok_col, is_head=False)
            continue

        # String literals
        if ch in ("'", '"'):
            quote = ch
            i += 1
            buf: list[str] = []
            while i < n and source[i] != quote:
                if source[i] == "\\":
                    i += 1
                    if i < n and source[i] == "\n":
                        line += 1
                        line_start = i + 1
                        i += 1
                        continue
                    decoded, i = _decode_js_string_escape(source, i, n)
                    buf.append(decoded)
                    continue
                if source[i] == "\n":
                    line += 1
                    line_start = i + 1
                buf.append(source[i])
                i += 1
            if i < n and source[i] == quote:
                i += 1
            tokens.append(_Token("STRING", "".join(buf), tok_line, tok_col))
            continue

        # Template literals
        if ch == "`":
            i = _scan_template(i + 1, tok_line, tok_col, is_head=True)
            continue

        # Regex literal vs division operator
        if ch == "/" and _can_start_regex(tokens[-1] if tokens else None):
            j = i + 1
            in_class = False
            while j < n:
                rc = source[j]
                if rc == "\\":
                    j += 2
                    continue
                if rc == "[":
                    in_class = True
                    j += 1
                    continue
                if rc == "]":
                    in_class = False
                    j += 1
                    continue
                if rc == "/" and not in_class:
                    j += 1
                    while j < n and source[j].isalpha():
                        j += 1
                    break
                if rc == "\n":
                    break
                j += 1
            tokens.append(_Token("REGEX", source[i:j], tok_line, tok_col))
            i = j
            continue

        # Numbers & BigInts
        if ch.isdigit() or (ch == "." and i + 1 < n and source[i + 1].isdigit()):
            j = i
            if source[j] == "0" and j + 1 < n and source[j + 1] in "xXbBoO":
                j += 2
                while j < n and (source[j].isalnum() or source[j] == "_"):
                    j += 1
            else:
                while j < n and (source[j].isdigit() or source[j] == "_"):
                    j += 1
                if j < n and source[j] == "." and (j + 1 >= n or source[j + 1] != "."):
                    j += 1
                    while j < n and (source[j].isdigit() or source[j] == "_"):
                        j += 1
                if j < n and source[j] in "eE":
                    j += 1
                    if j < n and source[j] in "+-":
                        j += 1
                    while j < n and (source[j].isdigit() or source[j] == "_"):
                        j += 1
            if j < n and source[j] == "n":
                j += 1
                tokens.append(_Token("BIGINT", source[i:j], tok_line, tok_col))
            else:
                tokens.append(_Token("NUMBER", source[i:j], tok_line, tok_col))
            i = j
            continue

        # Identifiers / keywords
        if _is_ident_start(ch):
            j = i + 1
            while j < n and _is_ident_part(source[j]):
                j += 1
            tokens.append(_Token("IDENT", source[i:j], tok_line, tok_col))
            i = j
            continue

        # Punctuation / operators
        matched_op = None
        for op in _MULTI_CHAR_PUNCTS:
            if source.startswith(op, i):
                matched_op = op
                break
        if matched_op is not None:
            tokens.append(_Token("PUNCT", matched_op, tok_line, tok_col))
            i += len(matched_op)
            continue

        if ch in _SINGLE_CHAR_PUNCTS:
            if ch == "{":
                brace_depth += 1
            elif ch == "}":
                brace_depth = max(0, brace_depth - 1)
            tokens.append(_Token("PUNCT", ch, tok_line, tok_col))
            i += 1
            continue

        # Any other character (e.g. `#` private field prefix): advance safely
        i += 1

    tokens.append(_Token("EOF", "", line, max(1, n - line_start + 1)))
    return tokens


@dataclass
class _Scope:
    """One lexical block or function scope."""

    is_function: bool
    parent: _Scope | None
    # Hoisted names (`var`, `function`, params, `catch` bindings) — available throughout scope.
    hoisted: set[str]
    # Lexical names (`const`, `let`, `class`) -> (declaration_token_index, line, ready_flag).
    lexical: dict[str, tuple[int, int]]
    # Lexical names whose declaration has completed in the current synchronous pass.
    initialized: set[str]
    # Top-level const string values (for simple `agentType: MY_AGENT` resolution).
    const_strings: dict[str, str]
    # Variable name -> non-serializable kind string (e.g. "Set", "Map", "Function").
    non_serializable_vars: dict[str, str]

    @classmethod
    def root(cls) -> _Scope:
        return cls(
            is_function=True,
            parent=None,
            hoisted=set(),
            lexical={},
            initialized=set(),
            const_strings={},
            non_serializable_vars={},
        )

    def child(self, *, is_function: bool) -> _Scope:
        return _Scope(
            is_function=is_function,
            parent=self,
            hoisted=set(),
            lexical={},
            initialized=set(),
            const_strings={},
            non_serializable_vars={},
        )

    def enclosing_function(self) -> _Scope:
        cur: _Scope = self
        while not cur.is_function and cur.parent is not None:
            cur = cur.parent
        return cur


class _WorkflowAnalyzer:
    """Lightweight recursive-descent scope and static-check walker over JS tokens."""

    def __init__(
        self,
        tokens: list[_Token],
        *,
        known_subagent_types: Collection[str] | None,
    ) -> None:
        self.tokens = tokens
        self.n = len(tokens)
        self.known_subagent_types: frozenset[str] | None = (
            frozenset(known_subagent_types) if known_subagent_types is not None else None
        )
        self.issues: list[PreflightIssue] = []
        self._reported_keys: set[tuple[int, str, str]] = set()
        # Track active loop/statement labels so `break label` / `continue label` aren't flagged.
        self._labels: set[str] = set()

    def _add_issue(self, line: int, kind: str, message: str) -> None:
        key = (line, kind, message)
        if key not in self._reported_keys:
            self._reported_keys.add(key)
            self.issues.append(PreflightIssue(line=line, kind=kind, message=message))

    def _tok(self, i: int) -> _Token:
        return self.tokens[i] if i < self.n else self.tokens[-1]

    def _find_matching(self, start: int, open_ch: str, close_ch: str) -> int:
        depth = 0
        i = start
        while i < self.n:
            t = self.tokens[i]
            if t.kind == "PUNCT":
                if t.value == open_ch:
                    depth += 1
                elif t.value == close_ch:
                    depth -= 1
                    if depth == 0:
                        return i
            elif t.kind == "EOF":
                break
            i += 1
        return self.n - 1

    def _collect_binding_names(self, start: int, end: int) -> list[tuple[str, int, int]]:
        """Collect ``(name, tok_idx, line)`` bound by a JS binding pattern in ``[start, end)``."""
        names: list[tuple[str, int, int]] = []

        def _walk(idx: int, limit: int) -> int:
            while idx < limit:
                t = self.tokens[idx]
                if t.kind == "PUNCT" and t.value == "...":
                    idx += 1
                    continue
                if t.kind == "IDENT" and t.value not in _JS_KEYWORDS:
                    names.append((t.value, idx, t.line))
                    idx += 1
                    if idx < limit and self.tokens[idx].kind == "PUNCT" and self.tokens[idx].value == "=":
                        idx = self._skip_default_value(idx + 1, limit)
                    return idx
                if t.kind == "PUNCT" and t.value == "[":
                    close = min(limit - 1, self._find_matching(idx, "[", "]"))
                    sub = idx + 1
                    while sub < close:
                        if self.tokens[sub].kind == "PUNCT" and self.tokens[sub].value == ",":
                            sub += 1
                            continue
                        sub = _walk(sub, close)
                        if sub < close and self.tokens[sub].kind == "PUNCT" and self.tokens[sub].value == ",":
                            sub += 1
                    idx = close + 1
                    if idx < limit and self.tokens[idx].kind == "PUNCT" and self.tokens[idx].value == "=":
                        idx = self._skip_default_value(idx + 1, limit)
                    return idx
                if t.kind == "PUNCT" and t.value == "{":
                    close = min(limit - 1, self._find_matching(idx, "{", "}"))
                    sub = idx + 1
                    while sub < close:
                        st = self.tokens[sub]
                        if st.kind == "PUNCT" and st.value == ",":
                            sub += 1
                            continue
                        if st.kind == "PUNCT" and st.value == "...":
                            sub = _walk(sub + 1, close)
                            continue
                        if st.kind == "PUNCT" and st.value == "[":
                            # Computed key `{ [expr]: binding }`
                            kclose = min(close, self._find_matching(sub, "[", "]"))
                            sub = kclose + 1
                            if sub < close and self.tokens[sub].kind == "PUNCT" and self.tokens[sub].value == ":":
                                sub = _walk(sub + 1, close)
                            continue
                        if st.kind in ("IDENT", "STRING", "NUMBER"):
                            nxt = self.tokens[sub + 1] if sub + 1 < close else None
                            if nxt is not None and nxt.kind == "PUNCT" and nxt.value == ":":
                                sub = _walk(sub + 2, close)
                                continue
                            if st.kind == "IDENT" and st.value not in _JS_KEYWORDS:
                                names.append((st.value, sub, st.line))
                            sub += 1
                            if sub < close and self.tokens[sub].kind == "PUNCT" and self.tokens[sub].value == "=":
                                sub = self._skip_default_value(sub + 1, close)
                            continue
                        sub += 1
                    idx = close + 1
                    if idx < limit and self.tokens[idx].kind == "PUNCT" and self.tokens[idx].value == "=":
                        idx = self._skip_default_value(idx + 1, limit)
                    return idx
                idx += 1
            return idx

        _walk(start, end)
        return names

    def _skip_default_value(self, idx: int, limit: int) -> int:
        """Advance past a default-value expression up to a top-level `,` or `limit`."""
        p_depth = 0
        b_depth = 0
        c_depth = 0
        while idx < limit:
            t = self.tokens[idx]
            if t.kind == "PUNCT":
                v = t.value
                if v == "(":
                    p_depth += 1
                elif v == ")":
                    if p_depth == 0:
                        return idx
                    p_depth -= 1
                elif v == "[":
                    b_depth += 1
                elif v == "]":
                    if b_depth == 0:
                        return idx
                    b_depth -= 1
                elif v == "{":
                    c_depth += 1
                elif v == "}":
                    if c_depth == 0:
                        return idx
                    c_depth -= 1
                elif v == "," and p_depth == 0 and b_depth == 0 and c_depth == 0:
                    return idx
            idx += 1
        return idx

    def _prescan_block_declarations(self, start: int, end: int, scope: _Scope) -> None:
        """Pre-register declarations in block ``[start, end)`` (lexical in ``scope``, hoisted in function scope)."""
        fn_scope = scope.enclosing_function()
        i = start
        while i < end:
            t = self.tokens[i]
            if t.kind == "PUNCT":
                if t.value == "{":
                    # Nested block: still scan inside for hoisted `var` (not nested functions).
                    close = min(end - 1, self._find_matching(i, "{", "}"))
                    self._prescan_nested_vars(i + 1, close, fn_scope)
                    i = close + 1
                    continue
                if t.value == "(":
                    i = min(end, self._find_matching(i, "(", ")") + 1)
                    continue
                if t.value == "[":
                    i = min(end, self._find_matching(i, "[", "]") + 1)
                    continue
                i += 1
                continue

            if t.kind == "IDENT":
                if t.value == "export":
                    i += 1
                    continue
                if t.value in ("const", "let", "var"):
                    decl_kind = t.value
                    i = self._prescan_var_decl_list(i + 1, end, decl_kind, scope, fn_scope)
                    continue
                if t.value == "async" and i + 1 < end and self.tokens[i + 1].kind == "IDENT" and self.tokens[i + 1].value == "function":
                    i += 1
                    t = self.tokens[i]
                if t.value == "function":
                    j = i + 1
                    if j < end and self.tokens[j].kind == "PUNCT" and self.tokens[j].value == "*":
                        j += 1
                    if j < end and self.tokens[j].kind == "IDENT" and self.tokens[j].value not in _JS_KEYWORDS:
                        fn_scope.hoisted.add(self.tokens[j].value)
                        j += 1
                    if j < end and self.tokens[j].kind == "PUNCT" and self.tokens[j].value == "(":
                        j = self._find_matching(j, "(", ")") + 1
                    if j < end and self.tokens[j].kind == "PUNCT" and self.tokens[j].value == "{":
                        j = self._find_matching(j, "{", "}") + 1
                    i = j
                    continue
                if t.value == "class":
                    j = i + 1
                    if j < end and self.tokens[j].kind == "IDENT" and self.tokens[j].value not in _JS_KEYWORDS:
                        cname = self.tokens[j].value
                        if cname not in scope.lexical:
                            scope.lexical[cname] = (j, self.tokens[j].line)
                        j += 1
                    while j < end and not (self.tokens[j].kind == "PUNCT" and self.tokens[j].value == "{"):
                        j += 1
                    if j < end:
                        j = self._find_matching(j, "{", "}") + 1
                    i = j
                    continue
                if t.value == "for" and i + 1 < end:
                    # `for (var x ...)` hoists `x` to enclosing function scope.
                    j = i + 1
                    if j < end and self.tokens[j].kind == "IDENT" and self.tokens[j].value == "await":
                        j += 1
                    if j < end and self.tokens[j].kind == "PUNCT" and self.tokens[j].value == "(":
                        pclose = min(end - 1, self._find_matching(j, "(", ")"))
                        if j + 1 < pclose and self.tokens[j + 1].kind == "IDENT" and self.tokens[j + 1].value == "var":
                            self._prescan_var_decl_list(j + 2, pclose, "var", scope, fn_scope)
                        i = pclose + 1
                        continue
            i += 1

    def _prescan_nested_vars(self, start: int, end: int, fn_scope: _Scope) -> None:
        """Find hoisted ``var`` declarations in nested non-function blocks."""
        i = start
        while i < end:
            t = self.tokens[i]
            if t.kind == "IDENT" and t.value == "function":
                j = i + 1
                while j < end and not (self.tokens[j].kind == "PUNCT" and self.tokens[j].value == "{"):
                    if self.tokens[j].kind == "PUNCT" and self.tokens[j].value == "(":
                        j = self._find_matching(j, "(", ")") + 1
                    else:
                        j += 1
                if j < end:
                    j = self._find_matching(j, "{", "}") + 1
                i = j
                continue
            if t.kind == "IDENT" and t.value == "class":
                j = i + 1
                while j < end and not (self.tokens[j].kind == "PUNCT" and self.tokens[j].value == "{"):
                    j += 1
                if j < end:
                    j = self._find_matching(j, "{", "}") + 1
                i = j
                continue
            if t.kind == "PUNCT" and t.value == "=>":
                if i + 1 < end and self.tokens[i + 1].kind == "PUNCT" and self.tokens[i + 1].value == "{":
                    i = self._find_matching(i + 1, "{", "}") + 1
                    continue
            if t.kind == "IDENT" and t.value == "var":
                i = self._prescan_var_decl_list(i + 1, end, "var", fn_scope, fn_scope)
                continue
            i += 1

    def _find_decl_item_end(self, idx: int, limit: int) -> int:
        """Find the end of one declarator (up to top-level `,`, `;`, `in`, `of`, or ASI)."""
        p_depth = 0
        b_depth = 0
        c_depth = 0
        while idx < limit:
            t = self.tokens[idx]
            if t.kind == "EOF":
                return idx
            if t.kind == "PUNCT":
                v = t.value
                if v == "(":
                    p_depth += 1
                elif v == ")":
                    if p_depth == 0:
                        return idx
                    p_depth -= 1
                elif v == "[":
                    b_depth += 1
                elif v == "]":
                    if b_depth == 0:
                        return idx
                    b_depth -= 1
                elif v == "{":
                    c_depth += 1
                elif v == "}":
                    if c_depth == 0:
                        return idx
                    c_depth -= 1
                elif p_depth == 0 and b_depth == 0 and c_depth == 0:
                    if v in (",", ";"):
                        return idx
            elif t.kind == "IDENT" and p_depth == 0 and b_depth == 0 and c_depth == 0:
                if t.value in ("in", "of"):
                    return idx
            idx += 1
        return idx

    def _prescan_var_decl_list(
        self,
        start: int,
        limit: int,
        decl_kind: str,
        scope: _Scope,
        fn_scope: _Scope,
    ) -> int:
        i = start
        while i < limit:
            # Scan binding pattern up to `=`, `,`, `;`, `in`, `of`, or newline statement boundary
            pat_start = i
            p_depth = 0
            b_depth = 0
            c_depth = 0
            while i < limit:
                t = self.tokens[i]
                if t.kind == "PUNCT":
                    if t.value == "(":
                        p_depth += 1
                    elif t.value == ")":
                        if p_depth == 0:
                            break
                        p_depth -= 1
                    elif t.value == "[":
                        b_depth += 1
                    elif t.value == "]":
                        if b_depth == 0:
                            break
                        b_depth -= 1
                    elif t.value == "{":
                        c_depth += 1
                    elif t.value == "}":
                        if c_depth == 0:
                            break
                        c_depth -= 1
                    elif p_depth == 0 and b_depth == 0 and c_depth == 0 and t.value in ("=", ",", ";"):
                        break
                elif t.kind == "IDENT" and p_depth == 0 and b_depth == 0 and c_depth == 0:
                    if t.value in ("in", "of"):
                        break
                    # ASI: another statement on a new line after a bare `let x`
                    if i > pat_start and t.line > self.tokens[i - 1].line:
                        break
                i += 1
            for name, tidx, tline in self._collect_binding_names(pat_start, i):
                if decl_kind == "var":
                    fn_scope.hoisted.add(name)
                else:
                    if name not in scope.lexical:
                        scope.lexical[name] = (tidx, tline)
            if i < limit and self.tokens[i].kind == "PUNCT" and self.tokens[i].value == "=":
                i = self._skip_initializer(i + 1, limit)
            if i < limit and self.tokens[i].kind == "PUNCT" and self.tokens[i].value == ",":
                i += 1
                continue
            if i < limit and self.tokens[i].kind == "PUNCT" and self.tokens[i].value == ";":
                i += 1
            break
        return i

    def _skip_initializer(self, idx: int, limit: int) -> int:
        """Advance past a variable initializer expression, respecting ASI on newlines."""
        p_depth = 0
        b_depth = 0
        c_depth = 0
        # Operators that continue an expression across a newline
        cont_prev_puncts = _REGEX_PRECEDING_PUNCTS | {".", "?."}
        cont_next_puncts = {
            ".",
            "?.",
            "?",
            ":",
            "&&",
            "||",
            "??",
            "+",
            "-",
            "*",
            "/",
            "%",
            "**",
            "==",
            "!=",
            "===",
            "!==",
            "<",
            ">",
            "<=",
            ">=",
            "&",
            "|",
            "^",
            "<<",
            ">>",
            ">>>",
            "=",
            "+=",
            "-=",
            "*=",
            "/=",
            "(",
            "[",
        }
        cont_next_keywords = {"in", "instanceof"}
        start_idx = idx
        while idx < limit:
            t = self.tokens[idx]
            if t.kind == "EOF":
                return idx
            if p_depth == 0 and b_depth == 0 and c_depth == 0:
                if t.kind == "PUNCT" and t.value in (",", ";"):
                    return idx
                if idx > start_idx and t.line > self.tokens[idx - 1].line:
                    prev = self.tokens[idx - 1]
                    prev_continues = (
                        (prev.kind == "PUNCT" and prev.value in cont_prev_puncts)
                        or (prev.kind == "IDENT" and prev.value in _REGEX_PRECEDING_KEYWORDS)
                        or prev.kind in ("TEMPLATE_HEAD", "TEMPLATE_MIDDLE")
                    )
                    next_continues = (
                        (t.kind == "PUNCT" and t.value in cont_next_puncts)
                        or (t.kind == "IDENT" and t.value in cont_next_keywords)
                    )
                    if not prev_continues and not next_continues:
                        return idx
            if t.kind == "PUNCT":
                v = t.value
                if v == "(":
                    p_depth += 1
                elif v == ")":
                    if p_depth == 0:
                        return idx
                    p_depth -= 1
                elif v == "[":
                    b_depth += 1
                elif v == "]":
                    if b_depth == 0:
                        return idx
                    b_depth -= 1
                elif v == "{":
                    c_depth += 1
                elif v == "}":
                    if c_depth == 0:
                        return idx
                    c_depth -= 1
            idx += 1
        return idx

    def _resolve_identifier(
        self,
        name: str,
        line: int,
        scope: _Scope,
        *,
        fn_depth: int,
    ) -> None:
        """Check whether ``name`` is declared and initialized in ``scope``."""
        if name in _JS_KEYWORDS or name in _KNOWN_GLOBALS:
            return
        cur: _Scope | None = scope
        crossed_fn = False
        while cur is not None:
            if name in cur.lexical:
                _tidx, decl_line = cur.lexical[name]
                # Only flag TDZ when accessed synchronously in the same function frame
                # before the declaration finished initializing.
                if not crossed_fn and name not in cur.initialized:
                    self._add_issue(
                        line,
                        "uninitialized_variable",
                        f"variable '{name}' used before initialization (declared on line {decl_line})",
                    )
                return
            if name in cur.hoisted:
                return
            if cur.is_function:
                crossed_fn = True
            cur = cur.parent
        self._add_issue(line, "undeclared_variable", f"undeclared variable '{name}'")

    def _lookup_const_string(self, name: str, scope: _Scope) -> str | None:
        cur: _Scope | None = scope
        while cur is not None:
            if name in cur.const_strings:
                return cur.const_strings[name]
            if name in cur.lexical or name in cur.hoisted:
                return None
            cur = cur.parent
        return None

    def _lookup_non_serializable_var(self, name: str, scope: _Scope) -> str | None:
        cur: _Scope | None = scope
        while cur is not None:
            if name in cur.non_serializable_vars:
                return cur.non_serializable_vars[name]
            if name in cur.lexical or name in cur.hoisted:
                return None
            cur = cur.parent
        return None

    def _set_non_serializable_var(self, name: str, kind: str | None, scope: _Scope) -> None:
        cur: _Scope | None = scope
        while cur is not None:
            if name in cur.lexical or name in cur.hoisted:
                if kind is None:
                    cur.non_serializable_vars.pop(name, None)
                else:
                    cur.non_serializable_vars[name] = kind
                return
            cur = cur.parent

    def _check_agent_type_value(self, val_start: int, val_end: int, scope: _Scope) -> None:
        if self.known_subagent_types is None or val_start >= val_end:
            return
        # Single static string token or top-level const string identifier
        if val_end - val_start == 1:
            t = self.tokens[val_start]
            candidate: str | None = None
            if t.kind == "STRING":
                candidate = t.value
            elif t.kind == "IDENT":
                candidate = self._lookup_const_string(t.value, scope)
            if candidate is not None and candidate not in self.known_subagent_types:
                available = ", ".join(sorted(self.known_subagent_types))
                self._add_issue(
                    t.line,
                    "invalid_agent_type",
                    f"unknown agentType '{candidate}' (available: {available})",
                )

    def _classify_expr_non_serializable(
        self,
        start: int,
        end: int,
        scope: _Scope,
    ) -> tuple[str, int] | None:
        """Return ``(kind, line)`` if expression ``[start, end)`` is obviously non-serializable."""
        # Strip outer parentheses
        while (
            end - start >= 2
            and self.tokens[start].kind == "PUNCT"
            and self.tokens[start].value == "("
            and self._find_matching(start, "(", ")") == end - 1
        ):
            start += 1
            end -= 1
        if start >= end:
            return None
        first = self.tokens[start]

        # `new Set(...)`, `new Map(...)`, `new RegExp(...)`, `new Error(...)`, etc.
        if first.kind == "IDENT" and first.value == "new" and start + 1 < end:
            ctor = self.tokens[start + 1]
            if ctor.kind == "IDENT" and ctor.value in _NON_SERIALIZABLE_CTORS:
                # Verify there is no chaining like `.size` or `[...new Set()]` after the constructor call
                after = start + 2
                if after < end and self.tokens[after].kind == "PUNCT" and self.tokens[after].value == "(":
                    after = self._find_matching(after, "(", ")") + 1
                if after >= end:
                    return ctor.value, first.line

        # Regex literal `/abc/`
        if first.kind == "REGEX" and end - start == 1:
            return "RegExp", first.line

        # BigInt literal `123n`
        if first.kind == "BIGINT" and end - start == 1:
            return "BigInt", first.line

        # `Symbol(...)` or `BigInt(...)`
        if first.kind == "IDENT" and first.value in ("Symbol", "BigInt"):
            if start + 1 < end and self.tokens[start + 1].kind == "PUNCT" and self.tokens[start + 1].value == "(":
                close = self._find_matching(start + 1, "(", ")")
                if close == end - 1:
                    return first.value, first.line

        # Function expression or async function expression
        if first.kind == "IDENT" and first.value == "function":
            return "Function", first.line
        if (
            first.kind == "IDENT"
            and first.value == "async"
            and start + 1 < end
            and self.tokens[start + 1].kind == "IDENT"
            and self.tokens[start + 1].value == "function"
        ):
            return "Function", first.line

        # Arrow function: `x => ...`, `async x => ...`, `(...) => ...`, `async (...) => ...`
        if self._is_arrow_at(start, end) is not None:
            return "Function", first.line

        # Bare identifier known to hold a non-serializable value
        if first.kind == "IDENT" and end - start == 1:
            ns_kind = self._lookup_non_serializable_var(first.value, scope)
            if ns_kind is not None:
                return ns_kind, first.line

        return None

    def _check_return_serializable(self, start: int, end: int, scope: _Scope) -> None:
        """Recursively check a top-level ``return <expr>`` for obviously non-serializable values."""
        while (
            end - start >= 2
            and self.tokens[start].kind == "PUNCT"
            and self.tokens[start].value == "("
            and self._find_matching(start, "(", ")") == end - 1
        ):
            start += 1
            end -= 1
        if start >= end:
            return
        direct = self._classify_expr_non_serializable(start, end, scope)
        if direct is not None:
            kind, line = direct
            self._add_issue(
                line,
                "non_serializable_return",
                f"workflow return value is non-serializable ({kind}); return a JSON-serializable plain object, array, or primitive",
            )
            return

        first = self.tokens[start]
        # Returned object literal `{ a: new Set(), b: mySet }`
        if first.kind == "PUNCT" and first.value == "{" and self._find_matching(start, "{", "}") == end - 1:
            i = start + 1
            limit = end - 1
            while i < limit:
                t = self.tokens[i]
                if t.kind == "PUNCT" and t.value == ",":
                    i += 1
                    continue
                if t.kind == "PUNCT" and t.value == "...":
                    v_end = self._skip_default_value(i + 1, limit)
                    self._check_return_serializable(i + 1, v_end, scope)
                    i = v_end + 1
                    continue
                # Property: `key: value`, `[computed]: value`, `method() {}`, or shorthand `ident`
                key_idx = i
                if t.kind == "PUNCT" and t.value == "[":
                    i = self._find_matching(i, "[", "]") + 1
                elif t.kind == "IDENT" and t.value in ("async", "get", "set") and i + 1 < limit and self.tokens[i + 1].kind in ("IDENT", "STRING", "NUMBER", "PUNCT"):
                    if self.tokens[i + 1].kind != "PUNCT" or self.tokens[i + 1].value == "[":
                        i += 1
                        if self.tokens[i].kind == "PUNCT" and self.tokens[i].value == "[":
                            i = self._find_matching(i, "[", "]") + 1
                        else:
                            i += 1
                    else:
                        i += 1
                else:
                    i += 1
                if i < limit and self.tokens[i].kind == "PUNCT" and self.tokens[i].value == "(":
                    # Object method inside returned object literal -> non-serializable Function!
                    self._add_issue(
                        self.tokens[key_idx].line,
                        "non_serializable_return",
                        "workflow return value contains a method/Function; return only JSON-serializable data",
                    )
                    i = self._find_matching(i, "(", ")") + 1
                    if i < limit and self.tokens[i].kind == "PUNCT" and self.tokens[i].value == "{":
                        i = self._find_matching(i, "{", "}") + 1
                    continue
                if i < limit and self.tokens[i].kind == "PUNCT" and self.tokens[i].value == ":":
                    v_start = i + 1
                    v_end = self._skip_default_value(v_start, limit)
                    self._check_return_serializable(v_start, v_end, scope)
                    i = v_end + 1
                    continue
                # Shorthand `{ mySet }`
                if self.tokens[key_idx].kind == "IDENT":
                    ns_kind = self._lookup_non_serializable_var(self.tokens[key_idx].value, scope)
                    if ns_kind is not None:
                        self._add_issue(
                            self.tokens[key_idx].line,
                            "non_serializable_return",
                            f"workflow return value contains non-serializable {ns_kind} ('{self.tokens[key_idx].value}'); convert to Array/plain object",
                        )
                i = self._skip_default_value(i, limit) + 1
            return

        # Returned array literal `[new Set(), x]`
        if first.kind == "PUNCT" and first.value == "[" and self._find_matching(start, "[", "]") == end - 1:
            i = start + 1
            limit = end - 1
            while i < limit:
                if self.tokens[i].kind == "PUNCT" and self.tokens[i].value == ",":
                    i += 1
                    continue
                is_spread = self.tokens[i].kind == "PUNCT" and self.tokens[i].value == "..."
                elem_start = i + 1 if is_spread else i
                elem_end = self._skip_default_value(elem_start, limit)
                # Spreading an iterable like `[...mySet]` produces a plain JSON array.
                if not is_spread:
                    self._check_return_serializable(elem_start, elem_end, scope)
                i = elem_end + 1
            return

    def _is_arrow_at(self, idx: int, limit: int) -> tuple[int, int, int] | None:
        """If an arrow function starts at ``idx``, return ``(params_start, params_end, arrow_idx)``."""
        j = idx
        if j < limit and self.tokens[j].kind == "IDENT" and self.tokens[j].value == "async":
            j += 1
        if j >= limit:
            return None
        t = self.tokens[j]
        if t.kind == "IDENT" and t.value not in _JS_KEYWORDS:
            if j + 1 < limit and self.tokens[j + 1].kind == "PUNCT" and self.tokens[j + 1].value == "=>":
                return j, j + 1, j + 1
            return None
        if t.kind == "PUNCT" and t.value == "(":
            close = self._find_matching(j, "(", ")")
            if close + 1 < limit and self.tokens[close + 1].kind == "PUNCT" and self.tokens[close + 1].value == "=>":
                return j + 1, close, close + 1
        return None

    def analyze(self) -> list[PreflightIssue]:
        root_scope = _Scope.root()
        end = self.n - 1  # Exclude trailing EOF
        self._prescan_block_declarations(0, end, root_scope)
        self._walk_statements(0, end, root_scope, fn_depth=0)
        self.issues.sort(key=lambda item: (item.line, item.kind, item.message))
        return self.issues

    def _walk_block(self, start: int, end: int, parent: _Scope, *, fn_depth: int) -> None:
        block_scope = parent.child(is_function=False)
        self._prescan_block_declarations(start, end, block_scope)
        self._walk_statements(start, end, block_scope, fn_depth=fn_depth)

    def _walk_function_body(
        self,
        params_start: int,
        params_end: int,
        body_start: int,
        body_end: int,
        parent: _Scope,
        *,
        fn_depth: int,
        fn_name: str | None = None,
        is_expr_body: bool = False,
    ) -> None:
        fn_scope = parent.child(is_function=True)
        if fn_name:
            fn_scope.hoisted.add(fn_name)
        # Walk default-value expressions in parameters while binding param names in order.
        self._bind_and_walk_params(params_start, params_end, fn_scope, fn_depth=fn_depth + 1)
        if is_expr_body:
            self._walk_expr(body_start, body_end, fn_scope, fn_depth=fn_depth + 1)
        else:
            self._prescan_block_declarations(body_start, body_end, fn_scope)
            self._walk_statements(body_start, body_end, fn_scope, fn_depth=fn_depth + 1)

    def _bind_and_walk_params(
        self,
        start: int,
        end: int,
        scope: _Scope,
        *,
        fn_depth: int,
    ) -> None:
        i = start
        while i < end:
            if self.tokens[i].kind == "PUNCT" and self.tokens[i].value == ",":
                i += 1
                continue
            item_end = self._skip_default_value(i, end)
            # Find top-level `=` for default value
            eq_idx = self._find_top_level_punct(i, item_end, "=")
            if eq_idx is not None:
                self._walk_binding_defaults(i, eq_idx, scope, fn_depth=fn_depth)
                for name, _, _ in self._collect_binding_names(i, eq_idx):
                    scope.hoisted.add(name)
                self._walk_expr(eq_idx + 1, item_end, scope, fn_depth=fn_depth)
            else:
                self._walk_binding_defaults(i, item_end, scope, fn_depth=fn_depth)
                for name, _, _ in self._collect_binding_names(i, item_end):
                    scope.hoisted.add(name)
            i = item_end + 1

    def _walk_binding_defaults(
        self,
        start: int,
        end: int,
        scope: _Scope,
        *,
        fn_depth: int,
    ) -> None:
        """Walk any default-value or computed-key expressions inside a destructuring pattern."""
        i = start
        while i < end:
            t = self.tokens[i]
            if t.kind == "PUNCT" and t.value == "=":
                val_end = self._skip_default_value(i + 1, end)
                self._walk_expr(i + 1, val_end, scope, fn_depth=fn_depth)
                i = val_end
                continue
            if t.kind == "PUNCT" and t.value == "[":
                # Inside `{ [computed]: binding }`, computed key is an expression.
                prev = self.tokens[i - 1] if i > start else None
                if prev is not None and prev.kind == "PUNCT" and prev.value in ("{", ","):
                    close = min(end - 1, self._find_matching(i, "[", "]"))
                    if close + 1 < end and self.tokens[close + 1].kind == "PUNCT" and self.tokens[close + 1].value == ":":
                        self._walk_expr(i + 1, close, scope, fn_depth=fn_depth)
                        i = close + 1
                        continue
            i += 1

    def _find_top_level_punct(self, start: int, end: int, target: str) -> int | None:
        p = b = c = 0
        for idx in range(start, end):
            t = self.tokens[idx]
            if t.kind == "PUNCT":
                v = t.value
                if v == "(":
                    p += 1
                elif v == ")":
                    p -= 1
                elif v == "[":
                    b += 1
                elif v == "]":
                    b -= 1
                elif v == "{":
                    c += 1
                elif v == "}":
                    c -= 1
                elif p == 0 and b == 0 and c == 0 and v == target:
                    return idx
        return None

    def _walk_statements(self, start: int, end: int, scope: _Scope, *, fn_depth: int) -> None:
        i = start
        while i < end:
            t = self.tokens[i]
            if t.kind == "EOF":
                break
            if t.kind == "PUNCT" and t.value == ";":
                i += 1
                continue
            if t.kind == "PUNCT" and t.value == "{":
                close = min(end - 1, self._find_matching(i, "{", "}"))
                self._walk_block(i + 1, close, scope, fn_depth=fn_depth)
                i = close + 1
                continue
            if t.kind == "IDENT":
                val = t.value
                if val == "export":
                    i += 1
                    continue
                if val in ("const", "let", "var"):
                    i = self._walk_var_decl(i + 1, end, val, scope, fn_depth=fn_depth)
                    continue
                if val == "async" and i + 1 < end and self.tokens[i + 1].kind == "IDENT" and self.tokens[i + 1].value == "function":
                    i += 1
                    val = "function"
                if val == "function":
                    i = self._walk_function_decl_or_expr(i, end, scope, fn_depth=fn_depth, is_decl=True)
                    continue
                if val == "class":
                    i = self._walk_class(i, end, scope, fn_depth=fn_depth, is_decl=True)
                    continue
                if val == "return":
                    expr_start = i + 1
                    if expr_start < end and (
                        (self.tokens[expr_start].kind == "PUNCT" and self.tokens[expr_start].value in (";", "}"))
                        or self.tokens[expr_start].line > t.line
                    ):
                        i = expr_start
                        continue
                    expr_end = self._skip_statement_expr(expr_start, end)
                    self._walk_expr(expr_start, expr_end, scope, fn_depth=fn_depth)
                    if fn_depth == 0:
                        self._check_return_serializable(expr_start, expr_end, scope)
                    i = expr_end
                    if i < end and self.tokens[i].kind == "PUNCT" and self.tokens[i].value == ";":
                        i += 1
                    continue
                if val == "for":
                    i = self._walk_for(i, end, scope, fn_depth=fn_depth)
                    continue
                if val == "catch":
                    i = self._walk_catch(i, end, scope, fn_depth=fn_depth)
                    continue
                if val in ("if", "while", "switch", "with"):
                    j = i + 1
                    if j < end and self.tokens[j].kind == "PUNCT" and self.tokens[j].value == "(":
                        pclose = min(end - 1, self._find_matching(j, "(", ")"))
                        self._walk_expr(j + 1, pclose, scope, fn_depth=fn_depth)
                        j = pclose + 1
                    if val == "switch" and j < end and self.tokens[j].kind == "PUNCT" and self.tokens[j].value == "{":
                        bclose = min(end - 1, self._find_matching(j, "{", "}"))
                        self._walk_switch_body(j + 1, bclose, scope, fn_depth=fn_depth)
                        i = bclose + 1
                        continue
                    i = j
                    continue
                if val in ("try", "finally", "else", "do"):
                    i += 1
                    continue
                if val in ("break", "continue"):
                    j = i + 1
                    if j < end and self.tokens[j].kind == "IDENT" and self.tokens[j].line == t.line:
                        j += 1
                    i = j
                    continue
                if val == "throw":
                    expr_end = self._skip_statement_expr(i + 1, end)
                    self._walk_expr(i + 1, expr_end, scope, fn_depth=fn_depth)
                    i = expr_end
                    continue
                # Labeled statement `label: ...`
                if (
                    val not in _JS_KEYWORDS
                    and i + 1 < end
                    and self.tokens[i + 1].kind == "PUNCT"
                    and self.tokens[i + 1].value == ":"
                ):
                    self._labels.add(val)
                    i += 2
                    continue

            expr_end = self._skip_statement_expr(i, end)
            if expr_end == i:
                i += 1
                continue
            self._walk_expr(i, expr_end, scope, fn_depth=fn_depth)
            i = expr_end
            if i < end and self.tokens[i].kind == "PUNCT" and self.tokens[i].value == ";":
                i += 1

    def _walk_switch_body(self, start: int, end: int, scope: _Scope, *, fn_depth: int) -> None:
        sw_scope = scope.child(is_function=False)
        self._prescan_block_declarations(start, end, sw_scope)
        i = start
        while i < end:
            t = self.tokens[i]
            if t.kind == "IDENT" and t.value == "case":
                colon = self._find_top_level_punct(i + 1, end, ":")
                if colon is not None:
                    self._walk_expr(i + 1, colon, sw_scope, fn_depth=fn_depth)
                    i = colon + 1
                    continue
            if t.kind == "IDENT" and t.value == "default":
                if i + 1 < end and self.tokens[i + 1].kind == "PUNCT" and self.tokens[i + 1].value == ":":
                    i += 2
                    continue
            # Walk up to next top-level `case` / `default`
            seg_end = i + 1
            p = b = c = 0
            while seg_end < end:
                st = self.tokens[seg_end]
                if st.kind == "PUNCT":
                    if st.value == "(":
                        p += 1
                    elif st.value == ")":
                        p -= 1
                    elif st.value == "[":
                        b += 1
                    elif st.value == "]":
                        b -= 1
                    elif st.value == "{":
                        c += 1
                    elif st.value == "}":
                        c -= 1
                elif st.kind == "IDENT" and st.value in ("case", "default") and p == 0 and b == 0 and c == 0:
                    break
                seg_end += 1
            self._walk_statements(i, seg_end, sw_scope, fn_depth=fn_depth)
            i = seg_end

    def _walk_for(self, start: int, end: int, parent: _Scope, *, fn_depth: int) -> int:
        j = start + 1
        if j < end and self.tokens[j].kind == "IDENT" and self.tokens[j].value == "await":
            j += 1
        if j >= end or self.tokens[j].kind != "PUNCT" or self.tokens[j].value != "(":
            return j
        pclose = min(end - 1, self._find_matching(j, "(", ")"))
        for_scope = parent.child(is_function=False)
        inner = j + 1
        if inner < pclose and self.tokens[inner].kind == "IDENT" and self.tokens[inner].value in ("const", "let", "var"):
            decl_kind = self.tokens[inner].value
            # Check if `for (const x of/in iterable)` vs `for (let i = 0; ...)`
            semi = self._find_top_level_punct(inner + 1, pclose, ";")
            if semi is None:
                # `for-of` or `for-in`
                kw_idx = None
                p = b = c = 0
                for k in range(inner + 1, pclose):
                    kt = self.tokens[k]
                    if kt.kind == "PUNCT":
                        if kt.value == "(":
                            p += 1
                        elif kt.value == ")":
                            p -= 1
                        elif kt.value == "[":
                            b += 1
                        elif kt.value == "]":
                            b -= 1
                        elif kt.value == "{":
                            c += 1
                        elif kt.value == "}":
                            c -= 1
                    elif kt.kind == "IDENT" and kt.value in ("of", "in") and p == 0 and b == 0 and c == 0:
                        kw_idx = k
                        break
                if kw_idx is not None:
                    # Iterable expression runs BEFORE loop variable is initialized (TDZ if it references loop var).
                    bound = self._collect_binding_names(inner + 1, kw_idx)
                    if decl_kind != "var":
                        for name, tidx, tline in bound:
                            for_scope.lexical[name] = (tidx, tline)
                    else:
                        fn_scope = for_scope.enclosing_function()
                        for name, _, _ in bound:
                            fn_scope.hoisted.add(name)
                    self._walk_expr(kw_idx + 1, pclose, for_scope, fn_depth=fn_depth)
                    self._walk_binding_defaults(inner + 1, kw_idx, for_scope, fn_depth=fn_depth)
                    for name, _, _ in bound:
                        for_scope.initialized.add(name)
            else:
                # Classic `for (let i = 0; cond; step)`
                self._prescan_var_decl_list(inner + 1, semi, decl_kind, for_scope, for_scope.enclosing_function())
                self._walk_var_decl(inner + 1, semi, decl_kind, for_scope, fn_depth=fn_depth)
                semi2 = self._find_top_level_punct(semi + 1, pclose, ";")
                if semi2 is not None:
                    self._walk_expr(semi + 1, semi2, for_scope, fn_depth=fn_depth)
                    self._walk_expr(semi2 + 1, pclose, for_scope, fn_depth=fn_depth)
                else:
                    self._walk_expr(semi + 1, pclose, for_scope, fn_depth=fn_depth)
        else:
            self._walk_expr(inner, pclose, for_scope, fn_depth=fn_depth)

        body_start = pclose + 1
        if body_start < end and self.tokens[body_start].kind == "PUNCT" and self.tokens[body_start].value == "{":
            bclose = min(end - 1, self._find_matching(body_start, "{", "}"))
            self._prescan_block_declarations(body_start + 1, bclose, for_scope)
            self._walk_statements(body_start + 1, bclose, for_scope, fn_depth=fn_depth)
            return bclose + 1
        # Single-statement body
        stmt_end = self._skip_statement_expr(body_start, end)
        self._walk_statements(body_start, stmt_end, for_scope, fn_depth=fn_depth)
        return stmt_end + 1 if (stmt_end < end and self.tokens[stmt_end].kind == "PUNCT" and self.tokens[stmt_end].value == ";") else stmt_end

    def _walk_catch(self, start: int, end: int, parent: _Scope, *, fn_depth: int) -> int:
        j = start + 1
        catch_scope = parent.child(is_function=False)
        if j < end and self.tokens[j].kind == "PUNCT" and self.tokens[j].value == "(":
            pclose = min(end - 1, self._find_matching(j, "(", ")"))
            self._walk_binding_defaults(j + 1, pclose, catch_scope, fn_depth=fn_depth)
            for name, _, _ in self._collect_binding_names(j + 1, pclose):
                catch_scope.hoisted.add(name)
            j = pclose + 1
        if j < end and self.tokens[j].kind == "PUNCT" and self.tokens[j].value == "{":
            bclose = min(end - 1, self._find_matching(j, "{", "}"))
            self._prescan_block_declarations(j + 1, bclose, catch_scope)
            self._walk_statements(j + 1, bclose, catch_scope, fn_depth=fn_depth)
            return bclose + 1
        return j

    def _walk_var_decl(
        self,
        start: int,
        end: int,
        decl_kind: str,
        scope: _Scope,
        *,
        fn_depth: int,
    ) -> int:
        i = start
        while i < end:
            pat_start = i
            p = b = c = 0
            while i < end:
                t = self.tokens[i]
                if t.kind == "PUNCT":
                    if t.value == "(":
                        p += 1
                    elif t.value == ")":
                        if p == 0:
                            break
                        p -= 1
                    elif t.value == "[":
                        b += 1
                    elif t.value == "]":
                        if b == 0:
                            break
                        b -= 1
                    elif t.value == "{":
                        c += 1
                    elif t.value == "}":
                        if c == 0:
                            break
                        c -= 1
                    elif p == 0 and b == 0 and c == 0 and t.value in ("=", ",", ";"):
                        break
                elif t.kind == "IDENT" and p == 0 and b == 0 and c == 0:
                    if t.value in ("in", "of"):
                        break
                    if i > pat_start and t.line > self.tokens[i - 1].line:
                        break
                i += 1

            pat_end = i
            bound = self._collect_binding_names(pat_start, pat_end)
            init_start: int | None = None
            init_end: int | None = None
            if i < end and self.tokens[i].kind == "PUNCT" and self.tokens[i].value == "=":
                init_start = i + 1
                init_end = self._skip_initializer(init_start, end)
                # Walk initializer BEFORE marking lexical names initialized (catches `const a = a`!)
                self._walk_expr(init_start, init_end, scope, fn_depth=fn_depth)
                i = init_end

            self._walk_binding_defaults(pat_start, pat_end, scope, fn_depth=fn_depth)
            for name, _, _ in bound:
                if decl_kind != "var":
                    scope.initialized.add(name)

            # Simple single-identifier binding: track const string & non-serializable values.
            if (
                len(bound) == 1
                and pat_end - pat_start == 1
                and self.tokens[pat_start].kind == "IDENT"
                and init_start is not None
                and init_end is not None
            ):
                var_name = bound[0][0]
                if decl_kind == "const" and init_end - init_start == 1 and self.tokens[init_start].kind == "STRING":
                    scope.const_strings[var_name] = self.tokens[init_start].value
                ns = self._classify_expr_non_serializable(init_start, init_end, scope)
                if ns is not None:
                    scope.non_serializable_vars[var_name] = ns[0]

            if i < end and self.tokens[i].kind == "PUNCT" and self.tokens[i].value == ",":
                i += 1
                continue
            if i < end and self.tokens[i].kind == "PUNCT" and self.tokens[i].value == ";":
                i += 1
            break
        return i

    def _walk_function_decl_or_expr(
        self,
        start: int,
        end: int,
        scope: _Scope,
        *,
        fn_depth: int,
        is_decl: bool,
    ) -> int:
        j = start + 1  # past `function`
        if j < end and self.tokens[j].kind == "PUNCT" and self.tokens[j].value == "*":
            j += 1
        fn_name: str | None = None
        if j < end and self.tokens[j].kind == "IDENT" and self.tokens[j].value not in _JS_KEYWORDS:
            fn_name = self.tokens[j].value
            if is_decl:
                scope.enclosing_function().hoisted.add(fn_name)
                scope.non_serializable_vars[fn_name] = "Function"
            j += 1
        if j >= end or self.tokens[j].kind != "PUNCT" or self.tokens[j].value != "(":
            return j
        pclose = min(end - 1, self._find_matching(j, "(", ")"))
        body_open = pclose + 1
        if body_open >= end or self.tokens[body_open].kind != "PUNCT" or self.tokens[body_open].value != "{":
            return body_open
        bclose = min(end - 1, self._find_matching(body_open, "{", "}"))
        self._walk_function_body(
            j + 1,
            pclose,
            body_open + 1,
            bclose,
            scope,
            fn_depth=fn_depth,
            fn_name=None if is_decl else fn_name,
        )
        return bclose + 1

    def _walk_class(
        self,
        start: int,
        end: int,
        scope: _Scope,
        *,
        fn_depth: int,
        is_decl: bool,
    ) -> int:
        j = start + 1
        cname: str | None = None
        if j < end and self.tokens[j].kind == "IDENT" and self.tokens[j].value not in _JS_KEYWORDS:
            cname = self.tokens[j].value
            j += 1
        if j < end and self.tokens[j].kind == "IDENT" and self.tokens[j].value == "extends":
            ext_start = j + 1
            while j < end and not (self.tokens[j].kind == "PUNCT" and self.tokens[j].value == "{"):
                j += 1
            self._walk_expr(ext_start, j, scope, fn_depth=fn_depth)
        while j < end and not (self.tokens[j].kind == "PUNCT" and self.tokens[j].value == "{"):
            j += 1
        if is_decl and cname:
            scope.initialized.add(cname)
        if j >= end:
            return j
        bclose = min(end - 1, self._find_matching(j, "{", "}"))
        class_scope = scope.child(is_function=False)
        if not is_decl and cname:
            class_scope.hoisted.add(cname)
        # Walk class body methods and field initializers
        k = j + 1
        while k < bclose:
            kt = self.tokens[k]
            if kt.kind == "PUNCT" and kt.value == ";":
                k += 1
                continue
            if kt.kind == "PUNCT" and kt.value == "[":
                cclose = min(bclose - 1, self._find_matching(k, "[", "]"))
                self._walk_expr(k + 1, cclose, class_scope, fn_depth=fn_depth)
                k = cclose + 1
                continue
            if kt.kind == "PUNCT" and kt.value == "(":
                pclose = min(bclose - 1, self._find_matching(k, "(", ")"))
                if pclose + 1 < bclose and self.tokens[pclose + 1].kind == "PUNCT" and self.tokens[pclose + 1].value == "{":
                    mclose = min(bclose - 1, self._find_matching(pclose + 1, "{", "}"))
                    self._walk_function_body(
                        k + 1,
                        pclose,
                        pclose + 2,
                        mclose,
                        class_scope,
                        fn_depth=fn_depth,
                    )
                    k = mclose + 1
                    continue
            if kt.kind == "PUNCT" and kt.value == "=":
                val_end = self._skip_initializer(k + 1, bclose)
                self._walk_expr(k + 1, val_end, class_scope, fn_depth=fn_depth)
                k = val_end
                continue
            k += 1
        return bclose + 1

    def _skip_statement_expr(self, idx: int, limit: int) -> int:
        """Advance to the end of an expression statement (semicolon or ASI boundary)."""
        p = b = c = 0
        start_idx = idx
        cont_prev_puncts = _REGEX_PRECEDING_PUNCTS | {".", "?."}
        cont_next_puncts = {
            ".",
            "?.",
            "?",
            ":",
            "&&",
            "||",
            "??",
            "+",
            "-",
            "*",
            "/",
            "%",
            "**",
            "==",
            "!=",
            "===",
            "!==",
            "<",
            ">",
            "<=",
            ">=",
            "&",
            "|",
            "^",
            "<<",
            ">>",
            ">>>",
            "=",
            "+=",
            "-=",
            "*=",
            "/=",
            "(",
            "[",
        }
        cont_next_keywords = {"in", "instanceof"}
        while idx < limit:
            t = self.tokens[idx]
            if t.kind == "EOF":
                return idx
            if p == 0 and b == 0 and c == 0:
                if t.kind == "PUNCT" and t.value == ";":
                    return idx
                if idx > start_idx and t.line > self.tokens[idx - 1].line:
                    prev = self.tokens[idx - 1]
                    prev_continues = (
                        (prev.kind == "PUNCT" and prev.value in cont_prev_puncts)
                        or (prev.kind == "IDENT" and prev.value in _REGEX_PRECEDING_KEYWORDS)
                        or prev.kind in ("TEMPLATE_HEAD", "TEMPLATE_MIDDLE")
                    )
                    next_continues = (
                        (t.kind == "PUNCT" and t.value in cont_next_puncts)
                        or (t.kind == "IDENT" and t.value in cont_next_keywords)
                    )
                    if not prev_continues and not next_continues:
                        return idx
            if t.kind == "PUNCT":
                v = t.value
                if v == "(":
                    p += 1
                elif v == ")":
                    if p == 0:
                        return idx
                    p -= 1
                elif v == "[":
                    b += 1
                elif v == "]":
                    if b == 0:
                        return idx
                    b -= 1
                elif v == "{":
                    c += 1
                elif v == "}":
                    if c == 0:
                        return idx
                    c -= 1
            idx += 1
        return idx

    def _walk_object_literal(self, start: int, end: int, scope: _Scope, *, fn_depth: int) -> None:
        """Walk an object literal ``{ ... }`` spanning ``[start, end)`` (inside braces)."""
        i = start
        while i < end:
            t = self.tokens[i]
            if t.kind == "PUNCT" and t.value == ",":
                i += 1
                continue
            if t.kind == "PUNCT" and t.value == "...":
                v_end = self._skip_default_value(i + 1, end)
                self._walk_expr(i + 1, v_end, scope, fn_depth=fn_depth)
                i = v_end + 1
                continue

            # Optional `async` / `get` / `set` / `*` method prefix
            prop_name: str | None = None
            key_tok = t
            is_method_prefix = False
            if (
                t.kind == "IDENT"
                and t.value in ("async", "get", "set")
                and i + 1 < end
                and not (self.tokens[i + 1].kind == "PUNCT" and self.tokens[i + 1].value in (":", ",", "}", "("))
            ):
                is_method_prefix = True
                i += 1
                t = self.tokens[i]
            if t.kind == "PUNCT" and t.value == "*":
                is_method_prefix = True
                i += 1
                t = self.tokens[i]

            if t.kind == "PUNCT" and t.value == "[":
                kclose = min(end - 1, self._find_matching(i, "[", "]"))
                self._walk_expr(i + 1, kclose, scope, fn_depth=fn_depth)
                i = kclose + 1
            elif t.kind in ("IDENT", "STRING", "NUMBER"):
                prop_name = t.value
                key_tok = t
                i += 1
            else:
                i += 1
                continue

            # Method shorthand: `foo(a, b) { ... }`
            if i < end and self.tokens[i].kind == "PUNCT" and self.tokens[i].value == "(":
                pclose = min(end - 1, self._find_matching(i, "(", ")"))
                if pclose + 1 < end and self.tokens[pclose + 1].kind == "PUNCT" and self.tokens[pclose + 1].value == "{":
                    bclose = min(end - 1, self._find_matching(pclose + 1, "{", "}"))
                    self._walk_function_body(
                        i + 1,
                        pclose,
                        pclose + 2,
                        bclose,
                        scope,
                        fn_depth=fn_depth,
                    )
                    i = bclose + 1
                    continue

            # Standard `key: value`
            if i < end and self.tokens[i].kind == "PUNCT" and self.tokens[i].value == ":":
                v_start = i + 1
                v_end = self._skip_default_value(v_start, end)
                if prop_name == "agentType":
                    self._check_agent_type_value(v_start, v_end, scope)
                self._walk_expr(v_start, v_end, scope, fn_depth=fn_depth)
                i = v_end + 1
                continue

            # Shorthand property `{ foo }` -> `foo` IS a variable reference!
            if not is_method_prefix and key_tok.kind == "IDENT":
                self._resolve_identifier(key_tok.value, key_tok.line, scope, fn_depth=fn_depth)
                if prop_name == "agentType":
                    self._check_agent_type_value(i - 1, i, scope)
            if i < end and self.tokens[i].kind == "PUNCT" and self.tokens[i].value == "=":
                v_end = self._skip_default_value(i + 1, end)
                self._walk_expr(i + 1, v_end, scope, fn_depth=fn_depth)
                i = v_end
            if i < end and self.tokens[i].kind == "PUNCT" and self.tokens[i].value == ",":
                i += 1

    def _walk_expr(self, start: int, end: int, scope: _Scope, *, fn_depth: int) -> None:
        i = start
        while i < end:
            t = self.tokens[i]

            # Arrow function: `x => ...`, `async x => ...`, `(...) => ...`, `async (...) => ...`
            arrow = self._is_arrow_at(i, end)
            if arrow is not None:
                p_start, p_end, arrow_idx = arrow
                body_start = arrow_idx + 1
                if body_start < end and self.tokens[body_start].kind == "PUNCT" and self.tokens[body_start].value == "{":
                    bclose = min(end - 1, self._find_matching(body_start, "{", "}"))
                    self._walk_function_body(
                        p_start,
                        p_end,
                        body_start + 1,
                        bclose,
                        scope,
                        fn_depth=fn_depth,
                    )
                    i = bclose + 1
                else:
                    body_end = self._skip_default_value(body_start, end)
                    self._walk_function_body(
                        p_start,
                        p_end,
                        body_start,
                        body_end,
                        scope,
                        fn_depth=fn_depth,
                        is_expr_body=True,
                    )
                    i = body_end
                continue

            # Function expression / async function expression
            if t.kind == "IDENT" and t.value == "async" and i + 1 < end and self.tokens[i + 1].kind == "IDENT" and self.tokens[i + 1].value == "function":
                i = self._walk_function_decl_or_expr(i + 1, end, scope, fn_depth=fn_depth, is_decl=False)
                continue
            if t.kind == "IDENT" and t.value == "function":
                i = self._walk_function_decl_or_expr(i, end, scope, fn_depth=fn_depth, is_decl=False)
                continue

            # Class expression
            if t.kind == "IDENT" and t.value == "class":
                i = self._walk_class(i, end, scope, fn_depth=fn_depth, is_decl=False)
                continue

            # `typeof ident` never throws ReferenceError in JS for undeclared globals
            if t.kind == "IDENT" and t.value == "typeof":
                if i + 1 < end and self.tokens[i + 1].kind == "IDENT" and self.tokens[i + 1].value not in _JS_KEYWORDS:
                    after = self.tokens[i + 2] if i + 2 < end else None
                    if after is None or not (after.kind == "PUNCT" and after.value in (".", "?.", "[", "(")):
                        i += 2
                        continue
                i += 1
                continue

            # Object literal `{ ... }`
            if t.kind == "PUNCT" and t.value == "{":
                close = min(end - 1, self._find_matching(i, "{", "}"))
                self._walk_object_literal(i + 1, close, scope, fn_depth=fn_depth)
                i = close + 1
                continue

            # Property access `.prop` / `?.prop` (plus `obj.agentType = "..."` check)
            if t.kind == "PUNCT" and t.value in (".", "?."):
                if i + 1 < end and self.tokens[i + 1].kind == "IDENT":
                    prop = self.tokens[i + 1].value
                    if (
                        prop == "agentType"
                        and i + 2 < end
                        and self.tokens[i + 2].kind == "PUNCT"
                        and self.tokens[i + 2].value == "="
                    ):
                        rhs_end = self._skip_default_value(i + 3, end)
                        self._check_agent_type_value(i + 3, rhs_end, scope)
                    i += 2
                    continue
                i += 1
                continue

            # Plain identifier reference
            if t.kind == "IDENT":
                if t.value not in _JS_KEYWORDS:
                    self._resolve_identifier(t.value, t.line, scope, fn_depth=fn_depth)
                    # Track simple reassignment `x = expr` for non-serializable var tainting
                    if i + 1 < end and self.tokens[i + 1].kind == "PUNCT" and self.tokens[i + 1].value == "=":
                        rhs_end = self._skip_default_value(i + 2, end)
                        ns = self._classify_expr_non_serializable(i + 2, rhs_end, scope)
                        self._set_non_serializable_var(t.value, ns[0] if ns else None, scope)
                i += 1
                continue

            i += 1


def scan_workflow_script_issues(
    script: str,
    *,
    known_subagent_types: Collection[str] | None = None,
) -> list[PreflightIssue]:
    """Run lightweight static analysis on a syntactically valid workflow script."""
    tokens = _tokenize_js(script)
    analyzer = _WorkflowAnalyzer(tokens, known_subagent_types=known_subagent_types)
    return analyzer.analyze()


def check_workflow_script(
    script: str,
    *,
    known_subagent_types: Collection[str] | None = None,
    skip_compile: bool = False,
) -> None:
    """Validate ``script`` before dispatching any subagent; raises ``WorkflowPreflightError``."""
    if not skip_compile:
        try:
            compile_check(script)
        except WorkflowScriptError as error:
            raise WorkflowPreflightError(_adjust_compile_error_lines(str(error))) from error

    issues = scan_workflow_script_issues(
        script,
        known_subagent_types=known_subagent_types,
    )
    if issues:
        detail = "; ".join(issue.format() for issue in issues[:10])
        if len(issues) > 10:
            detail += f" (+{len(issues) - 10} more)"
        raise WorkflowPreflightError(f"preflight check failed: {detail}")


async def acheck_workflow_script(
    script: str,
    *,
    known_subagent_types: Collection[str] | None = None,
    skip_compile: bool = False,
) -> None:
    """Run :func:`check_workflow_script` off the event loop."""
    await asyncio.to_thread(
        check_workflow_script,
        script,
        known_subagent_types=known_subagent_types,
        skip_compile=skip_compile,
    )
