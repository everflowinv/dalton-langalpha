"""Lightweight preflight check for non-builtin JavaScript workflow scripts.

Hard-blocks ONLY QuickJS syntax / ``meta`` compilation failures (with line
numbers adjusted back from QuickJS's wrapper offset to 1-based script lines).
Static scanning checks only for undeclared identifiers and surfaces them as
non-blocking hints on the launch reply; initialization order (TDZ), subagent
type validation, and return-value serialization are left to the runtime.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass

from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
    WorkflowScriptError,
    compile_check,
)


class WorkflowPreflightError(WorkflowScriptError):
    """Raised when a workflow script fails QuickJS syntax or ``meta`` compilation."""


@dataclass(frozen=True, slots=True)
class PreflightIssue:
    """One non-blocking static hint discovered in a workflow script."""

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
        "async", "await", "break", "case", "catch", "class", "const", "continue",
        "debugger", "default", "delete", "do", "else", "enum", "export", "extends",
        "false", "finally", "for", "from", "function", "if", "import", "in",
        "instanceof", "let", "new", "null", "of", "return", "static", "super",
        "switch", "this", "throw", "true", "try", "typeof", "var", "void",
        "while", "with", "yield",
    }
)

# Built-in JS/QuickJS globals + workflow host globals injected by prelude.js / engine.py.
_KNOWN_GLOBALS: frozenset[str] = frozenset(
    {
        # Workflow host globals
        "args", "agent", "phase", "log", "parallel", "pipeline",
        "probeModelCandidate", "lastDispatchError",
        # Standard ECMAScript / QuickJS globals
        "globalThis", "Infinity", "NaN", "undefined", "arguments", "eval",
        "isFinite", "isNaN", "parseFloat", "parseInt",
        "decodeURI", "decodeURIComponent", "encodeURI", "encodeURIComponent",
        "escape", "unescape",
        "Object", "Function", "Boolean", "Symbol",
        "Error", "EvalError", "RangeError", "ReferenceError", "SyntaxError",
        "TypeError", "URIError", "AggregateError", "InternalError",
        "Number", "BigInt", "Math", "Date", "String", "RegExp", "Array",
        "Int8Array", "Uint8Array", "Uint8ClampedArray",
        "Int16Array", "Uint16Array", "Int32Array", "Uint32Array",
        "Float32Array", "Float64Array", "BigInt64Array", "BigUint64Array",
        "Map", "Set", "WeakMap", "WeakSet", "WeakRef", "FinalizationRegistry",
        "ArrayBuffer", "SharedArrayBuffer", "DataView", "Atomics",
        "JSON", "Promise", "Proxy", "Reflect", "Intl", "console",
        "structuredClone", "atob", "btoa", "TextEncoder", "TextDecoder",
        "URL", "URLSearchParams", "AbortController", "AbortSignal",
        "queueMicrotask", "setTimeout", "clearTimeout", "setInterval", "clearInterval",
    }
)

_REGEX_PRECEDING_KEYWORDS: frozenset[str] = frozenset(
    {
        "return", "throw", "case", "typeof", "void", "delete",
        "in", "instanceof", "of", "new", "await", "yield", "else", "do",
    }
)

_REGEX_PRECEDING_PUNCTS: frozenset[str] = frozenset(
    {
        "(", "[", "{", ",", ";", ":", "?", "!", "~", "+", "-", "*", "/", "%", "**",
        "&", "|", "^", "&&", "||", "??", "=", "+=", "-=", "*=", "/=", "%=", "**=",
        "&&=", "||=", "??=", "&=", "|=", "^=", "<<=", ">>=", ">>>=",
        "==", "!=", "===", "!==", "<", ">", "<=", ">=", "<<", ">>", ">>>", "=>", "...",
    }
)

_CONT_NEXT_PUNCTS: frozenset[str] = frozenset(
    {
        ".", "?.", "?", ":", "&&", "||", "??", "+", "-", "*", "/", "%", "**",
        "==", "!=", "===", "!==", "<", ">", "<=", ">=", "&", "|", "^",
        "<<", ">>", ">>>", "=", "+=", "-=", "*=", "/=", "(", "[",
    }
)

_CONT_PREV_PUNCTS: frozenset[str] = _REGEX_PRECEDING_PUNCTS | {".", "?."}

_MULTI_CHAR_PUNCTS: tuple[str, ...] = (
    ">>>=", "===", "!==", ">>>", "**=", "&&=", "||=", "??=", "<<=", ">>=", "...",
    "=>", "?.", "??", "&&", "||", "==", "!=", "<=", ">=", "++", "--", "<<", ">>",
    "**", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=",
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
        return f"line {max(1, raw_line - offset)}{col_part}"

    return _COMPILE_LOC_RE.sub(_shift, message)


def _is_ident_start(ch: str) -> bool:
    return ch == "_" or ch == "$" or ch.isalpha()


def _is_ident_part(ch: str) -> bool:
    return ch == "_" or ch == "$" or ch.isalnum()


def _can_start_regex(prev: _Token | None) -> bool:
    if prev is None:
        return True
    if prev.kind == "IDENT":
        return prev.value in _REGEX_PRECEDING_KEYWORDS
    if prev.kind == "PUNCT":
        return prev.value in _REGEX_PRECEDING_PUNCTS
    return prev.kind in ("TEMPLATE_HEAD", "TEMPLATE_MIDDLE")


def _tokenize_js(source: str) -> list[_Token]:
    """Tokenize a syntactically valid JavaScript script with 1-based line numbers."""
    tokens: list[_Token] = []
    n = len(source)
    i = 0
    line = 1
    line_start = 0
    template_brace_stack: list[int] = []
    brace_depth = 0

    def _scan_template(start_idx: int, start_line: int, start_col: int, is_head: bool) -> int:
        nonlocal line, line_start
        j = start_idx
        while j < n:
            c = source[j]
            if c == "\\":
                j += 1
                if j < n:
                    if source[j] == "\n":
                        line += 1
                        line_start = j + 1
                    elif source[j] == "\r":
                        if j + 1 < n and source[j + 1] == "\n":
                            j += 1
                        line += 1
                        line_start = j + 1
                    j += 1
                continue
            if c == "`":
                j += 1
                tokens.append(_Token("STRING" if is_head else "TEMPLATE_TAIL", "", start_line, start_col))
                return j
            if c == "$" and j + 1 < n and source[j + 1] == "{":
                j += 2
                tokens.append(_Token("TEMPLATE_HEAD" if is_head else "TEMPLATE_MIDDLE", "", start_line, start_col))
                template_brace_stack.append(brace_depth)
                return j
            if c == "\n":
                line += 1
                line_start = j + 1
            j += 1
        tokens.append(_Token("STRING" if is_head else "TEMPLATE_TAIL", "", start_line, start_col))
        return j

    while i < n:
        ch = source[i]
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

        # End of template `${ ... }` interpolation
        if ch == "}" and template_brace_stack and brace_depth == template_brace_stack[-1]:
            template_brace_stack.pop()
            i = _scan_template(i + 1, tok_line, tok_col, is_head=False)
            continue

        # String literals
        if ch in ("'", '"'):
            quote = ch
            i += 1
            while i < n and source[i] != quote:
                if source[i] == "\\":
                    i += 1
                    if i < n and source[i] == "\n":
                        line += 1
                        line_start = i + 1
                    i += 1
                    continue
                if source[i] == "\n":
                    line += 1
                    line_start = i + 1
                i += 1
            if i < n and source[i] == quote:
                i += 1
            tokens.append(_Token("STRING", "", tok_line, tok_col))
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
                elif rc == "]":
                    in_class = False
                elif rc == "/" and not in_class:
                    j += 1
                    while j < n and source[j].isalpha():
                        j += 1
                    break
                elif rc == "\n":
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
        matched_op = next((op for op in _MULTI_CHAR_PUNCTS if source.startswith(op, i)), None)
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

    tokens.append(_Token("EOF", "", line, max(1, n - line_start + 1)))
    return tokens


@dataclass
class _Scope:
    """One lexical block or function scope holding all declared names."""

    is_function: bool
    parent: _Scope | None
    names: set[str]

    @classmethod
    def root(cls) -> _Scope:
        return cls(is_function=True, parent=None, names=set())

    def child(self, *, is_function: bool) -> _Scope:
        return _Scope(is_function=is_function, parent=self, names=set())

    def enclosing_function(self) -> _Scope:
        cur: _Scope = self
        while not cur.is_function and cur.parent is not None:
            cur = cur.parent
        return cur

    def is_declared(self, name: str) -> bool:
        cur: _Scope | None = self
        while cur is not None:
            if name in cur.names:
                return True
            cur = cur.parent
        return False


class _UndeclaredScanner:
    """Lightweight scope-aware walker reporting only undeclared identifiers."""

    def __init__(self, tokens: list[_Token]) -> None:
        self.tokens = tokens
        self.n = len(tokens)
        self.issues: list[PreflightIssue] = []
        self._seen: set[tuple[int, str]] = set()

    def _is_punct(self, idx: int, limit: int, value: str) -> bool:
        return idx < limit and self.tokens[idx].kind == "PUNCT" and self.tokens[idx].value == value

    def _is_ident(self, idx: int, limit: int, value: str | None = None) -> bool:
        if idx >= limit or self.tokens[idx].kind != "IDENT":
            return False
        return True if value is None else self.tokens[idx].value == value

    def _step_depth(self, t: _Token, p: int, b: int, c: int) -> tuple[int, int, int, bool]:
        if t.kind != "PUNCT":
            return p, b, c, False
        v = t.value
        if v == "(":
            return p + 1, b, c, False
        if v == ")":
            return (p, b, c, True) if p == 0 else (p - 1, b, c, False)
        if v == "[":
            return p, b + 1, c, False
        if v == "]":
            return (p, b, c, True) if b == 0 else (p, b - 1, c, False)
        if v == "{":
            return p, b, c + 1, False
        if v == "}":
            return (p, b, c, True) if c == 0 else (p, b, c - 1, False)
        return p, b, c, False

    def _find_matching(self, start: int, open_ch: str, close_ch: str) -> int:
        depth = 0
        for i in range(start, self.n):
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
        return self.n - 1

    def _find_top_level(self, start: int, end: int, *, puncts: tuple[str, ...] = (), idents: tuple[str, ...] = ()) -> int | None:
        p = b = c = 0
        for idx in range(start, end):
            t = self.tokens[idx]
            if p == 0 and b == 0 and c == 0:
                if t.kind == "PUNCT" and t.value in puncts:
                    return idx
                if t.kind == "IDENT" and t.value in idents:
                    return idx
            p, b, c, underflow = self._step_depth(t, p, b, c)
            if underflow:
                return None
        return None

    def _skip_comma_item(self, idx: int, limit: int) -> int:
        p = b = c = 0
        while idx < limit:
            t = self.tokens[idx]
            if p == 0 and b == 0 and c == 0 and t.kind == "PUNCT" and t.value == ",":
                return idx
            p, b, c, underflow = self._step_depth(t, p, b, c)
            if underflow:
                return idx
            idx += 1
        return idx

    def _skip_expr_boundary(self, idx: int, limit: int, *, stop_on_comma: bool) -> int:
        p = b = c = 0
        start_idx = idx
        stop_puncts = (",", ";") if stop_on_comma else (";",)
        while idx < limit:
            t = self.tokens[idx]
            if t.kind == "EOF":
                return idx
            if p == 0 and b == 0 and c == 0:
                if t.kind == "PUNCT" and t.value in stop_puncts:
                    return idx
                if idx > start_idx and t.line > self.tokens[idx - 1].line:
                    prev = self.tokens[idx - 1]
                    prev_cont = (
                        (prev.kind == "PUNCT" and prev.value in _CONT_PREV_PUNCTS)
                        or (prev.kind == "IDENT" and prev.value in _REGEX_PRECEDING_KEYWORDS)
                        or prev.kind in ("TEMPLATE_HEAD", "TEMPLATE_MIDDLE")
                    )
                    next_cont = (
                        (t.kind == "PUNCT" and t.value in _CONT_NEXT_PUNCTS)
                        or (t.kind == "IDENT" and t.value in ("in", "instanceof"))
                    )
                    if not prev_cont and not next_cont:
                        return idx
            p, b, c, underflow = self._step_depth(t, p, b, c)
            if underflow:
                return idx
            idx += 1
        return idx

    def _scan_binding_pattern_end(self, start: int, limit: int) -> int:
        i = start
        p = b = c = 0
        while i < limit:
            t = self.tokens[i]
            if p == 0 and b == 0 and c == 0:
                if t.kind == "PUNCT" and t.value in ("=", ",", ";"):
                    break
                if t.kind == "IDENT":
                    if t.value in ("in", "of"):
                        break
                    if i > start and t.line > self.tokens[i - 1].line:
                        break
            p, b, c, underflow = self._step_depth(t, p, b, c)
            if underflow:
                break
            i += 1
        return i

    def _collect_binding_names(self, start: int, end: int) -> list[str]:
        names: list[str] = []

        def _walk(idx: int, limit: int) -> int:
            while idx < limit:
                t = self.tokens[idx]
                if t.kind == "PUNCT" and t.value == "...":
                    idx += 1
                    continue
                if t.kind == "IDENT" and t.value not in _JS_KEYWORDS:
                    names.append(t.value)
                    idx += 1
                    if self._is_punct(idx, limit, "="):
                        idx = self._skip_comma_item(idx + 1, limit)
                    return idx
                if t.kind == "PUNCT" and t.value == "[":
                    close = min(limit - 1, self._find_matching(idx, "[", "]"))
                    sub = idx + 1
                    while sub < close:
                        if self._is_punct(sub, close, ","):
                            sub += 1
                            continue
                        sub = _walk(sub, close)
                        if self._is_punct(sub, close, ","):
                            sub += 1
                    idx = close + 1
                    if self._is_punct(idx, limit, "="):
                        idx = self._skip_comma_item(idx + 1, limit)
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
                            sub = min(close, self._find_matching(sub, "[", "]")) + 1
                            if self._is_punct(sub, close, ":"):
                                sub = _walk(sub + 1, close)
                            continue
                        if st.kind in ("IDENT", "STRING", "NUMBER"):
                            if self._is_punct(sub + 1, close, ":"):
                                sub = _walk(sub + 2, close)
                                continue
                            if st.kind == "IDENT" and st.value not in _JS_KEYWORDS:
                                names.append(st.value)
                            sub += 1
                            if self._is_punct(sub, close, "="):
                                sub = self._skip_comma_item(sub + 1, close)
                            continue
                        sub += 1
                    idx = close + 1
                    if self._is_punct(idx, limit, "="):
                        idx = self._skip_comma_item(idx + 1, limit)
                    return idx
                idx += 1
            return idx

        _walk(start, end)
        return names

    def _prescan_block_declarations(self, start: int, end: int, scope: _Scope) -> None:
        fn_scope = scope.enclosing_function()
        i = start
        while i < end:
            t = self.tokens[i]
            if t.kind == "PUNCT":
                if t.value == "{":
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
                    target = fn_scope if t.value == "var" else scope
                    i = self._prescan_var_decl_list(i + 1, end, target)
                    continue
                if t.value == "async" and self._is_ident(i + 1, end, "function"):
                    i += 1
                    t = self.tokens[i]
                if t.value == "function":
                    j = i + 1
                    if self._is_punct(j, end, "*"):
                        j += 1
                    if self._is_ident(j, end) and self.tokens[j].value not in _JS_KEYWORDS:
                        fn_scope.names.add(self.tokens[j].value)
                        j += 1
                    if self._is_punct(j, end, "("):
                        j = self._find_matching(j, "(", ")") + 1
                    if self._is_punct(j, end, "{"):
                        j = self._find_matching(j, "{", "}") + 1
                    i = j
                    continue
                if t.value == "class":
                    j = i + 1
                    if self._is_ident(j, end) and self.tokens[j].value not in _JS_KEYWORDS:
                        scope.names.add(self.tokens[j].value)
                        j += 1
                    while j < end and not self._is_punct(j, end, "{"):
                        j += 1
                    i = self._find_matching(j, "{", "}") + 1 if j < end else j
                    continue
                if t.value == "for":
                    j = i + 1
                    if self._is_ident(j, end, "await"):
                        j += 1
                    if self._is_punct(j, end, "("):
                        pclose = min(end - 1, self._find_matching(j, "(", ")"))
                        if self._is_ident(j + 1, pclose, "var"):
                            self._prescan_var_decl_list(j + 2, pclose, fn_scope)
                        i = pclose + 1
                        continue
            i += 1

    def _prescan_nested_vars(self, start: int, end: int, fn_scope: _Scope) -> None:
        i = start
        while i < end:
            t = self.tokens[i]
            if t.kind == "IDENT" and t.value == "function":
                j = i + 1
                while j < end and not self._is_punct(j, end, "{"):
                    j = self._find_matching(j, "(", ")") + 1 if self._is_punct(j, end, "(") else j + 1
                i = self._find_matching(j, "{", "}") + 1 if j < end else j
                continue
            if t.kind == "IDENT" and t.value == "class":
                j = i + 1
                while j < end and not self._is_punct(j, end, "{"):
                    j += 1
                i = self._find_matching(j, "{", "}") + 1 if j < end else j
                continue
            if t.kind == "PUNCT" and t.value == "=>" and self._is_punct(i + 1, end, "{"):
                i = self._find_matching(i + 1, "{", "}") + 1
                continue
            if t.kind == "IDENT" and t.value == "var":
                i = self._prescan_var_decl_list(i + 1, end, fn_scope)
                continue
            i += 1

    def _prescan_var_decl_list(self, start: int, limit: int, target_scope: _Scope) -> int:
        i = start
        while i < limit:
            pat_end = self._scan_binding_pattern_end(i, limit)
            target_scope.names.update(self._collect_binding_names(i, pat_end))
            i = pat_end
            if self._is_punct(i, limit, "="):
                i = self._skip_expr_boundary(i + 1, limit, stop_on_comma=True)
            if self._is_punct(i, limit, ","):
                i += 1
                continue
            if self._is_punct(i, limit, ";"):
                i += 1
            break
        return i

    def _check_identifier(self, name: str, line: int, scope: _Scope) -> None:
        if name in _JS_KEYWORDS or name in _KNOWN_GLOBALS or scope.is_declared(name):
            return
        key = (line, name)
        if key not in self._seen:
            self._seen.add(key)
            self.issues.append(
                PreflightIssue(
                    line=line,
                    kind="undeclared_variable",
                    message=f"undeclared variable '{name}'",
                )
            )

    def _is_arrow_at(self, idx: int, limit: int) -> tuple[int, int, int] | None:
        j = idx + 1 if self._is_ident(idx, limit, "async") else idx
        if j >= limit:
            return None
        t = self.tokens[j]
        if t.kind == "IDENT" and t.value not in _JS_KEYWORDS:
            return (j, j + 1, j + 1) if self._is_punct(j + 1, limit, "=>") else None
        if t.kind == "PUNCT" and t.value == "(":
            close = self._find_matching(j, "(", ")")
            return (j + 1, close, close + 1) if self._is_punct(close + 1, limit, "=>") else None
        return None

    def analyze(self) -> list[PreflightIssue]:
        root_scope = _Scope.root()
        end = self.n - 1
        self._prescan_block_declarations(0, end, root_scope)
        self._walk_statements(0, end, root_scope)
        self.issues.sort(key=lambda item: (item.line, item.message))
        return self.issues

    def _walk_block(self, start: int, end: int, parent: _Scope) -> None:
        block_scope = parent.child(is_function=False)
        self._prescan_block_declarations(start, end, block_scope)
        self._walk_statements(start, end, block_scope)

    def _walk_function_body(
        self,
        params_start: int,
        params_end: int,
        body_start: int,
        body_end: int,
        parent: _Scope,
        *,
        fn_name: str | None = None,
        is_expr_body: bool = False,
    ) -> None:
        fn_scope = parent.child(is_function=True)
        if fn_name:
            fn_scope.names.add(fn_name)
        self._bind_and_walk_params(params_start, params_end, fn_scope)
        if is_expr_body:
            self._walk_expr(body_start, body_end, fn_scope)
        else:
            self._prescan_block_declarations(body_start, body_end, fn_scope)
            self._walk_statements(body_start, body_end, fn_scope)

    def _bind_and_walk_params(self, start: int, end: int, scope: _Scope) -> None:
        # Register parameter binding names before walking default expressions so
        # destructured defaults like `({ value, label = String(value) })` resolve `value`.
        i = start
        while i < end:
            if self._is_punct(i, end, ","):
                i += 1
                continue
            item_end = self._skip_comma_item(i, end)
            eq_idx = self._find_top_level(i, item_end, puncts=("=",))
            pat_end = eq_idx if eq_idx is not None else item_end
            scope.names.update(self._collect_binding_names(i, pat_end))
            self._walk_binding_defaults(i, pat_end, scope)
            if eq_idx is not None:
                self._walk_expr(eq_idx + 1, item_end, scope)
            i = item_end + 1

    def _walk_binding_defaults(self, start: int, end: int, scope: _Scope) -> None:
        i = start
        while i < end:
            t = self.tokens[i]
            if t.kind == "PUNCT" and t.value == "=":
                val_end = self._skip_comma_item(i + 1, end)
                self._walk_expr(i + 1, val_end, scope)
                i = val_end
                continue
            if t.kind == "PUNCT" and t.value == "[":
                prev = self.tokens[i - 1] if i > start else None
                if prev is not None and prev.kind == "PUNCT" and prev.value in ("{", ","):
                    close = min(end - 1, self._find_matching(i, "[", "]"))
                    if self._is_punct(close + 1, end, ":"):
                        self._walk_expr(i + 1, close, scope)
                        i = close + 1
                        continue
            i += 1

    def _walk_statements(self, start: int, end: int, scope: _Scope) -> None:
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
                self._walk_block(i + 1, close, scope)
                i = close + 1
                continue
            if t.kind == "IDENT":
                val = t.value
                if val in ("export", "try", "finally", "else", "do"):
                    i += 1
                    continue
                if val in ("const", "let", "var"):
                    i = self._walk_var_decl(i + 1, end, scope)
                    continue
                if val == "async" and self._is_ident(i + 1, end, "function"):
                    i += 1
                    val = "function"
                if val == "function":
                    i = self._walk_function(i, end, scope, is_decl=True)
                    continue
                if val == "class":
                    i = self._walk_class(i, end, scope, is_decl=True)
                    continue
                if val == "return":
                    expr_start = i + 1
                    if expr_start < end and (
                        (self.tokens[expr_start].kind == "PUNCT" and self.tokens[expr_start].value in (";", "}"))
                        or self.tokens[expr_start].line > t.line
                    ):
                        i = expr_start
                        continue
                    expr_end = self._skip_expr_boundary(expr_start, end, stop_on_comma=False)
                    self._walk_expr(expr_start, expr_end, scope)
                    i = expr_end + 1 if self._is_punct(expr_end, end, ";") else expr_end
                    continue
                if val == "for":
                    i = self._walk_for(i, end, scope)
                    continue
                if val == "catch":
                    i = self._walk_catch(i, end, scope)
                    continue
                if val in ("if", "while", "switch", "with"):
                    j = i + 1
                    if self._is_punct(j, end, "("):
                        pclose = min(end - 1, self._find_matching(j, "(", ")"))
                        self._walk_expr(j + 1, pclose, scope)
                        j = pclose + 1
                    if val == "switch" and self._is_punct(j, end, "{"):
                        bclose = min(end - 1, self._find_matching(j, "{", "}"))
                        self._walk_switch_body(j + 1, bclose, scope)
                        i = bclose + 1
                        continue
                    i = j
                    continue
                if val in ("break", "continue"):
                    j = i + 1
                    if self._is_ident(j, end) and self.tokens[j].line == t.line:
                        j += 1
                    i = j
                    continue
                if val == "throw":
                    expr_end = self._skip_expr_boundary(i + 1, end, stop_on_comma=False)
                    self._walk_expr(i + 1, expr_end, scope)
                    i = expr_end
                    continue
                if val not in _JS_KEYWORDS and self._is_punct(i + 1, end, ":"):
                    i += 2
                    continue

            expr_end = self._skip_expr_boundary(i, end, stop_on_comma=False)
            if expr_end == i:
                i += 1
                continue
            self._walk_expr(i, expr_end, scope)
            i = expr_end + 1 if self._is_punct(expr_end, end, ";") else expr_end

    def _walk_switch_body(self, start: int, end: int, scope: _Scope) -> None:
        sw_scope = scope.child(is_function=False)
        self._prescan_block_declarations(start, end, sw_scope)
        i = start
        while i < end:
            if self._is_ident(i, end, "case"):
                colon = self._find_top_level(i + 1, end, puncts=(":",))
                if colon is not None:
                    self._walk_expr(i + 1, colon, sw_scope)
                    i = colon + 1
                    continue
            if self._is_ident(i, end, "default") and self._is_punct(i + 1, end, ":"):
                i += 2
                continue
            seg_end = self._find_top_level(i + 1, end, idents=("case", "default"))
            seg_end = end if seg_end is None else seg_end
            self._walk_statements(i, seg_end, sw_scope)
            i = seg_end

    def _walk_for(self, start: int, end: int, parent: _Scope) -> int:
        j = start + 1
        if self._is_ident(j, end, "await"):
            j += 1
        if not self._is_punct(j, end, "("):
            return j
        pclose = min(end - 1, self._find_matching(j, "(", ")"))
        for_scope = parent.child(is_function=False)
        inner = j + 1
        if inner < pclose and self._is_ident(inner, pclose) and self.tokens[inner].value in ("const", "let", "var"):
            decl_kind = self.tokens[inner].value
            semi = self._find_top_level(inner + 1, pclose, puncts=(";",))
            if semi is None:
                kw_idx = self._find_top_level(inner + 1, pclose, idents=("of", "in"))
                if kw_idx is not None:
                    bound = self._collect_binding_names(inner + 1, kw_idx)
                    target = for_scope.enclosing_function() if decl_kind == "var" else for_scope
                    target.names.update(bound)
                    self._walk_expr(kw_idx + 1, pclose, for_scope)
                    self._walk_binding_defaults(inner + 1, kw_idx, for_scope)
            else:
                target = for_scope.enclosing_function() if decl_kind == "var" else for_scope
                self._prescan_var_decl_list(inner + 1, semi, target)
                self._walk_var_decl(inner + 1, semi, for_scope)
                semi2 = self._find_top_level(semi + 1, pclose, puncts=(";",))
                if semi2 is not None:
                    self._walk_expr(semi + 1, semi2, for_scope)
                    self._walk_expr(semi2 + 1, pclose, for_scope)
                else:
                    self._walk_expr(semi + 1, pclose, for_scope)
        else:
            self._walk_expr(inner, pclose, for_scope)

        body_start = pclose + 1
        if self._is_punct(body_start, end, "{"):
            bclose = min(end - 1, self._find_matching(body_start, "{", "}"))
            self._prescan_block_declarations(body_start + 1, bclose, for_scope)
            self._walk_statements(body_start + 1, bclose, for_scope)
            return bclose + 1
        stmt_end = self._skip_expr_boundary(body_start, end, stop_on_comma=False)
        self._walk_statements(body_start, stmt_end, for_scope)
        return stmt_end + 1 if self._is_punct(stmt_end, end, ";") else stmt_end

    def _walk_catch(self, start: int, end: int, parent: _Scope) -> int:
        j = start + 1
        catch_scope = parent.child(is_function=False)
        if self._is_punct(j, end, "("):
            pclose = min(end - 1, self._find_matching(j, "(", ")"))
            catch_scope.names.update(self._collect_binding_names(j + 1, pclose))
            self._walk_binding_defaults(j + 1, pclose, catch_scope)
            j = pclose + 1
        if self._is_punct(j, end, "{"):
            bclose = min(end - 1, self._find_matching(j, "{", "}"))
            self._prescan_block_declarations(j + 1, bclose, catch_scope)
            self._walk_statements(j + 1, bclose, catch_scope)
            return bclose + 1
        return j

    def _walk_var_decl(self, start: int, end: int, scope: _Scope) -> int:
        i = start
        while i < end:
            pat_end = self._scan_binding_pattern_end(i, end)
            self._walk_binding_defaults(i, pat_end, scope)
            i = pat_end
            if self._is_punct(i, end, "="):
                init_end = self._skip_expr_boundary(i + 1, end, stop_on_comma=True)
                self._walk_expr(i + 1, init_end, scope)
                i = init_end
            if self._is_punct(i, end, ","):
                i += 1
                continue
            if self._is_punct(i, end, ";"):
                i += 1
            break
        return i

    def _walk_function(self, start: int, end: int, scope: _Scope, *, is_decl: bool) -> int:
        j = start + 1
        if self._is_punct(j, end, "*"):
            j += 1
        fn_name: str | None = None
        if self._is_ident(j, end) and self.tokens[j].value not in _JS_KEYWORDS:
            fn_name = self.tokens[j].value
            if is_decl:
                scope.enclosing_function().names.add(fn_name)
            j += 1
        if not self._is_punct(j, end, "("):
            return j
        pclose = min(end - 1, self._find_matching(j, "(", ")"))
        if not self._is_punct(pclose + 1, end, "{"):
            return pclose + 1
        bclose = min(end - 1, self._find_matching(pclose + 1, "{", "}"))
        self._walk_function_body(
            j + 1, pclose, pclose + 2, bclose, scope, fn_name=None if is_decl else fn_name
        )
        return bclose + 1

    def _walk_class(self, start: int, end: int, scope: _Scope, *, is_decl: bool) -> int:
        j = start + 1
        cname: str | None = None
        if self._is_ident(j, end) and self.tokens[j].value not in _JS_KEYWORDS:
            cname = self.tokens[j].value
            j += 1
        if self._is_ident(j, end, "extends"):
            ext_start = j + 1
            while j < end and not self._is_punct(j, end, "{"):
                j += 1
            self._walk_expr(ext_start, j, scope)
        while j < end and not self._is_punct(j, end, "{"):
            j += 1
        if j >= end:
            return j
        bclose = min(end - 1, self._find_matching(j, "{", "}"))
        class_scope = scope.child(is_function=False)
        if not is_decl and cname:
            class_scope.names.add(cname)
        k = j + 1
        while k < bclose:
            kt = self.tokens[k]
            if kt.kind == "PUNCT" and kt.value == "[":
                cclose = min(bclose - 1, self._find_matching(k, "[", "]"))
                self._walk_expr(k + 1, cclose, class_scope)
                k = cclose + 1
                continue
            if kt.kind == "PUNCT" and kt.value == "(":
                pclose = min(bclose - 1, self._find_matching(k, "(", ")"))
                if self._is_punct(pclose + 1, bclose, "{"):
                    mclose = min(bclose - 1, self._find_matching(pclose + 1, "{", "}"))
                    self._walk_function_body(k + 1, pclose, pclose + 2, mclose, class_scope)
                    k = mclose + 1
                    continue
            if kt.kind == "PUNCT" and kt.value == "=":
                val_end = self._skip_expr_boundary(k + 1, bclose, stop_on_comma=True)
                self._walk_expr(k + 1, val_end, class_scope)
                k = val_end
                continue
            k += 1
        return bclose + 1

    def _walk_object_literal(self, start: int, end: int, scope: _Scope) -> None:
        i = start
        while i < end:
            t = self.tokens[i]
            if t.kind == "PUNCT" and t.value == ",":
                i += 1
                continue
            if t.kind == "PUNCT" and t.value == "...":
                v_end = self._skip_comma_item(i + 1, end)
                self._walk_expr(i + 1, v_end, scope)
                i = v_end + 1
                continue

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
                self._walk_expr(i + 1, kclose, scope)
                i = kclose + 1
            elif t.kind in ("IDENT", "STRING", "NUMBER"):
                key_tok = t
                i += 1
            else:
                i += 1
                continue

            if self._is_punct(i, end, "("):
                pclose = min(end - 1, self._find_matching(i, "(", ")"))
                if self._is_punct(pclose + 1, end, "{"):
                    bclose = min(end - 1, self._find_matching(pclose + 1, "{", "}"))
                    self._walk_function_body(i + 1, pclose, pclose + 2, bclose, scope)
                    i = bclose + 1
                    continue

            if self._is_punct(i, end, ":"):
                v_end = self._skip_comma_item(i + 1, end)
                self._walk_expr(i + 1, v_end, scope)
                i = v_end + 1
                continue

            if not is_method_prefix and key_tok.kind == "IDENT":
                self._check_identifier(key_tok.value, key_tok.line, scope)
            if self._is_punct(i, end, "="):
                v_end = self._skip_comma_item(i + 1, end)
                self._walk_expr(i + 1, v_end, scope)
                i = v_end
            if self._is_punct(i, end, ","):
                i += 1

    def _walk_expr(self, start: int, end: int, scope: _Scope) -> None:
        i = start
        while i < end:
            t = self.tokens[i]
            arrow = self._is_arrow_at(i, end)
            if arrow is not None:
                p_start, p_end, arrow_idx = arrow
                body_start = arrow_idx + 1
                if self._is_punct(body_start, end, "{"):
                    bclose = min(end - 1, self._find_matching(body_start, "{", "}"))
                    self._walk_function_body(p_start, p_end, body_start + 1, bclose, scope)
                    i = bclose + 1
                else:
                    body_end = self._skip_comma_item(body_start, end)
                    self._walk_function_body(
                        p_start, p_end, body_start, body_end, scope, is_expr_body=True
                    )
                    i = body_end
                continue

            if t.kind == "IDENT" and t.value == "async" and self._is_ident(i + 1, end, "function"):
                i = self._walk_function(i + 1, end, scope, is_decl=False)
                continue
            if t.kind == "IDENT" and t.value == "function":
                i = self._walk_function(i, end, scope, is_decl=False)
                continue
            if t.kind == "IDENT" and t.value == "class":
                i = self._walk_class(i, end, scope, is_decl=False)
                continue

            # `typeof ident` never throws ReferenceError for undeclared globals.
            if t.kind == "IDENT" and t.value == "typeof":
                if self._is_ident(i + 1, end) and self.tokens[i + 1].value not in _JS_KEYWORDS:
                    after = self.tokens[i + 2] if i + 2 < end else None
                    if after is None or not (after.kind == "PUNCT" and after.value in (".", "?.", "[", "(")):
                        i += 2
                        continue
                i += 1
                continue

            if t.kind == "PUNCT" and t.value == "{":
                close = min(end - 1, self._find_matching(i, "{", "}"))
                self._walk_object_literal(i + 1, close, scope)
                i = close + 1
                continue

            if t.kind == "PUNCT" and t.value in (".", "?."):
                i += 2 if self._is_ident(i + 1, end) else 1
                continue

            if t.kind == "IDENT":
                self._check_identifier(t.value, t.line, scope)
            i += 1


def scan_workflow_script_issues(script: str) -> list[PreflightIssue]:
    """Scan a syntactically valid workflow script for undeclared identifier hints."""
    return _UndeclaredScanner(_tokenize_js(script)).analyze()


def format_preflight_warnings(issues: list[PreflightIssue]) -> str | None:
    """Format non-blocking undeclared-variable hints for the RunWorkflow launch reply."""
    if not issues:
        return None
    detail = "; ".join(issue.format() for issue in issues[:10])
    if len(issues) > 10:
        detail += f" (+{len(issues) - 10} more)"
    return f"Preflight hint (non-blocking): {detail}"


def check_workflow_script(
    script: str,
    *,
    skip_compile: bool = False,
) -> list[PreflightIssue]:
    """Compile-check ``script`` (raising ``WorkflowPreflightError`` on syntax/meta errors)
    and return non-blocking undeclared-variable hints."""
    if not skip_compile:
        try:
            compile_check(script)
        except WorkflowScriptError as error:
            raise WorkflowPreflightError(_adjust_compile_error_lines(str(error))) from error
    return scan_workflow_script_issues(script)


async def acheck_workflow_script(
    script: str,
    *,
    skip_compile: bool = False,
) -> list[PreflightIssue]:
    """Run :func:`check_workflow_script` off the event loop."""
    return await asyncio.to_thread(
        check_workflow_script,
        script,
        skip_compile=skip_compile,
    )
