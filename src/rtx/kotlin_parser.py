"""Shared pure-Python Kotlin & Java source lexer, declaration parser, and `*-sources.jar` indexer.

Zero third-party dependencies (Python >= 3.12 stdlib only). Handles Kotlin 2.x syntax
including `@JvmInline value class`, `data object`, `fun interface`, `context(...)` parameters,
multi-line visibility-annotated primary constructors, `when` guards, nested block comments,
raw/interpolated strings, and multi-line default parameter expressions.
"""

from __future__ import annotations

import os
import re
import shutil
import zipfile
from pathlib import Path
from typing import Any

PARSER_VERSION = 2

KT_MODIFIERS: frozenset[str] = frozenset({
    "public", "internal", "private", "protected",
    "expect", "actual", "inline", "noinline", "crossinline",
    "suspend", "operator", "infix", "tailrec", "external",
    "override", "open", "final", "abstract", "sealed",
    "data", "value", "enum", "annotation", "companion",
    "inner", "const", "lateinit", "vararg",
})

KT_DECL_KEYWORDS: frozenset[str] = frozenset({
    "fun", "class", "interface", "object", "val", "var", "typealias",
})

KT_CONTINUATION_END_TOKENS: frozenset[str] = frozenset({
    "=", "+", "-", "*", "/", "%", "&&", "||", "?:", ".", "?.", ",", "->", ":", "?", "(", "[", "{",
    "in", "is", "as",
})

KT_CONTINUATION_START_TOKENS: frozenset[str] = frozenset({
    ".", "?.", "?:", "&&", "||", "+", "-", "*", "/", "else", "catch", "finally", "where",
    "in", "is", "as",
})

JAVA_MODIFIERS: frozenset[str] = frozenset({
    "public", "protected", "private", "abstract", "static", "final",
    "synchronized", "native", "strictfp", "transient", "volatile",
    "default", "sealed", "non-sealed",
})


def find_javap_binary() -> str:
    """Locate OpenJDK `javap` via `JAVA_HOME`, system `PATH`, or local `mise` JDK installs."""
    exe_name = "javap.exe" if os.name == "nt" else "javap"

    java_home = os.environ.get("JAVA_HOME", "").strip()
    if java_home:
        candidate = Path(java_home) / "bin" / exe_name
        if candidate.is_file():
            return str(candidate)

    on_path = shutil.which("javap")
    if on_path:
        return on_path

    mise_dirs: list[Path] = []
    mise_env = os.environ.get("MISE_DATA_DIR", "").strip()
    if mise_env:
        mise_dirs.append(Path(mise_env) / "installs" / "java")
    if os.name == "nt":
        mise_dirs.append(Path("E:/Tools/mise/installs/java"))
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            mise_dirs.append(Path(local_app) / "mise" / "installs" / "java")
    else:
        mise_dirs.append(Path.home() / ".local" / "share" / "mise" / "installs" / "java")

    for base in mise_dirs:
        if not base.is_dir():
            continue
        candidates = sorted(
            (p / "bin" / exe_name for p in base.iterdir() if p.is_dir() and (p / "bin" / exe_name).is_file()),
            reverse=True,
        )
        if candidates:
            return str(candidates[0])

    return "javap"


def clean_kdoc(raw: str, max_chars: int = 1200) -> str:
    """Strip KDoc/Javadoc comment delimiters and leading asterisks."""
    text = raw.strip()
    if text.startswith("/**"):
        text = text[3:]
    if text.endswith("*/"):
        text = text[:-2]
    lines: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("*"):
            s = s[1:]
            if s.startswith(" "):
                s = s[1:]
        lines.append(s.rstrip())
    cleaned = "\n".join(lines).strip()
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 3].rstrip() + "..."
    return cleaned


def clean_kotlin_signature(raw: str, max_chars: int = 2400) -> str:
    """Dedent a sliced Kotlin/Java declaration header while preserving default expressions."""
    lines = raw.splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return ""
    indents = [len(ln) - len(ln.lstrip(" \t")) for ln in lines if ln.strip()]
    min_indent = min(indents) if indents else 0
    cleaned = [
        ln[min_indent:].rstrip() if len(ln) >= min_indent else ln.rstrip()
        for ln in lines
    ]
    out = "\n".join(cleaned).strip()
    if len(out) > max_chars:
        out = out[: max_chars - 3].rstrip() + "..."
    return out


def compact_signature(sig: str, max_chars: int = 420) -> str:
    """Collapse a multi-line Kotlin signature to a single line for compact manifests."""
    # Drop pure comment lines inside multi-line parameter lists so `// ...` does not swallow trailing params
    filtered_lines = [ln for ln in sig.splitlines() if not ln.lstrip().startswith("//")]
    one = re.sub(r"\s+", " ", "\n".join(filtered_lines)).strip()
    one = re.sub(r"\(\s+", "(", one)
    one = re.sub(r"\s+\)", ")", one)
    one = re.sub(r"\s+,", ",", one)
    if len(one) > max_chars:
        one = one[: max_chars - 3].rstrip() + "..."
    return one


def _line_indent(lines: list[str], line_no: int) -> int:
    if 1 <= line_no <= len(lines):
        ln = lines[line_no - 1]
        return len(ln) - len(ln.lstrip(" \t"))
    return 0


def tokenize_kotlin(source: str) -> list[tuple[str, str, int, int, int]]:
    """Lex Kotlin source into `(kind, value, line, start_off, end_off)` tuples.

    Handles nested `/* /* */ */` block comments, KDoc `/** ... */`, line comments,
    normal & triple-quoted strings with `${...}` interpolation, char literals,
    and backticked identifiers so braces/parens inside strings/comments never leak.
    """
    tokens: list[tuple[str, str, int, int, int]] = []
    n = len(source)
    i = 0
    line = 1
    # Stack of active string / interpolation modes:
    # ['NORM_STR', 0] | ['RAW_STR', 0] | ['INTERP', brace_depth]
    str_stack: list[list[Any]] = []

    while i < n:
        ch = source[i]

        # Inside a string literal (not inside ${...})
        if str_stack and str_stack[-1][0] in {"NORM_STR", "RAW_STR"}:
            mode = str_stack[-1][0]
            if mode == "NORM_STR":
                if ch == "\\" and i + 1 < n:
                    if source[i + 1] == "\n":
                        line += 1
                    i += 2
                    continue
                if ch == '"':
                    str_stack.pop()
                    i += 1
                    if not str_stack:
                        tokens.append(("OTHER", '""', line, i - 1, i))
                    continue
                if ch == "$" and i + 1 < n and source[i + 1] == "{":
                    str_stack.append(["INTERP", 0])
                    i += 2
                    continue
                if ch == "\n":
                    line += 1
                    # Unterminated normal string safety
                    str_stack.pop()
                i += 1
                continue
            else:  # RAW_STR
                if source[i : i + 3] == '"""':
                    i += 3
                    while i < n and source[i] == '"':
                        i += 1
                    str_stack.pop()
                    if not str_stack:
                        tokens.append(("OTHER", '"""', line, i - 3, i))
                    continue
                if ch == "$" and i + 1 < n and source[i + 1] == "{":
                    str_stack.append(["INTERP", 0])
                    i += 2
                    continue
                if ch == "\n":
                    line += 1
                i += 1
                continue

        # Whitespace
        if ch in " \t\r":
            i += 1
            continue
        if ch == "\n":
            if not str_stack:
                tokens.append(("NEWLINE", "\n", line, i, i + 1))
            line += 1
            i += 1
            continue

        # Line comment //
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            nl = source.find("\n", i + 2)
            i = n if nl == -1 else nl
            continue

        # Block comment /* ... */ or KDoc /** ... */ (supports Kotlin nesting)
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            start = i
            start_line = line
            is_kdoc = (
                i + 2 < n
                and source[i + 2] == "*"
                and not (i + 3 < n and source[i + 3] == "/")
                and not (i + 3 < n and source[i + 3] == "*")
            )
            i += 2
            depth = 1
            while i < n and depth > 0:
                if source[i] == "\n":
                    line += 1
                    i += 1
                elif source[i] == "/" and i + 1 < n and source[i + 1] == "*":
                    depth += 1
                    i += 2
                elif source[i] == "*" and i + 1 < n and source[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if is_kdoc and not str_stack:
                tokens.append(("KDOC", source[start:i], start_line, start, i))
            continue

        # Raw string """..."""
        if source[i : i + 3] == '"""':
            str_stack.append(["RAW_STR", 0])
            i += 3
            continue

        # Normal string "..."
        if ch == '"':
            str_stack.append(["NORM_STR", 0])
            i += 1
            continue

        # Char literal '...'
        if ch == "'":
            start = i
            i += 1
            if i < n and source[i] == "\\":
                i += 2
            while i < n and source[i] != "'" and source[i] != "\n":
                i += 1
            if i < n and source[i] == "'":
                i += 1
            if not str_stack:
                tokens.append(("OTHER", source[start:i], line, start, i))
            continue

        # Inside ${...} string interpolation: track nested braces only, emit nothing
        if str_stack and str_stack[-1][0] == "INTERP":
            if ch == "{":
                str_stack[-1][1] += 1
            elif ch == "}":
                if str_stack[-1][1] == 0:
                    str_stack.pop()
                else:
                    str_stack[-1][1] -= 1
            i += 1
            continue

        # Backticked identifier
        if ch == "`":
            start = i
            end = source.find("`", i + 1)
            nl = source.find("\n", i + 1)
            if end != -1 and (nl == -1 or end < nl):
                i = end + 1
                tokens.append(("IDENT", source[start:i], line, start, i))
            else:
                i += 1
            continue

        # Identifier / keyword
        if ch.isalpha() or ch == "_":
            start = i
            i += 1
            while i < n and (source[i].isalnum() or source[i] == "_"):
                i += 1
            tokens.append(("IDENT", source[start:i], line, start, i))
            continue

        # Numbers
        if ch.isdigit():
            start = i
            i += 1
            while i < n and (source[i].isalnum() or source[i] == "_"):
                i += 1
            tokens.append(("OTHER", source[start:i], line, start, i))
            continue

        # Two-char operators useful for expression continuation & lambdas
        two = source[i : i + 2]
        if two in {"==", "!=", "<=", ">=", "->", "::", "?.", "?:", "&&", "||", "+=", "-=", "*=", "/="}:
            tokens.append(("OP", two, line, i, i + 2))
            i += 2
            continue

        # Single-char structural symbols
        if ch in "{}()[]<>:=@;,.?":
            tokens.append(("SYM", ch, line, i, i + 1))
            i += 1
            continue

        tokens.append(("OP", ch, line, i, i + 1))
        i += 1

    return tokens


def _skip_balanced(
    tokens: list[tuple[str, str, int, int, int]],
    idx: int,
    open_ch: str,
    close_ch: str,
) -> int:
    """Given `tokens[idx] == ('SYM', open_ch, ...)`, return index AFTER matching `close_ch`."""
    n = len(tokens)
    depth = 0
    while idx < n:
        k, v = tokens[idx][0], tokens[idx][1]
        if k == "SYM":
            if v == open_ch:
                depth += 1
            elif v == close_ch:
                depth -= 1
                if depth == 0:
                    return idx + 1
        idx += 1
    return idx


def _skip_newlines_only(tokens: list[tuple[str, str, int, int, int]], idx: int) -> int:
    n = len(tokens)
    while idx < n and tokens[idx][0] == "NEWLINE":
        idx += 1
    return idx


def _skip_ws_newlines(tokens: list[tuple[str, str, int, int, int]], idx: int) -> int:
    n = len(tokens)
    while idx < n and tokens[idx][0] in {"NEWLINE", "KDOC"}:
        idx += 1
    return idx


def _looks_like_primary_ctor_continuation(
    tokens: list[tuple[str, str, int, int, int]],
    idx: int,
) -> bool:
    """Check if tokens starting at `idx` form an annotated/modified `constructor(...)` on a new line."""
    n = len(tokens)
    scan = idx
    steps = 0
    while scan < n and steps < 12:
        tk, tv = tokens[scan][0], tokens[scan][1]
        if tk == "NEWLINE":
            scan += 1
            continue
        if tk == "IDENT" and tv == "constructor":
            return True
        if tk == "IDENT" and tv in KT_MODIFIERS:
            scan += 1
            steps += 1
            continue
        if tk == "SYM" and tv == "@":
            scan += 1
            if scan + 1 < n and tokens[scan][0] == "IDENT" and tokens[scan + 1][1] == ":":
                scan += 2
            if scan < n and tokens[scan][1] == "[":
                scan = _skip_balanced(tokens, scan, "[", "]")
                steps += 1
                continue
            while scan < n and tokens[scan][0] == "IDENT":
                scan += 1
                if scan < n and tokens[scan][1] == ".":
                    scan += 1
                else:
                    break
            if scan < n and tokens[scan][1] == "<":
                scan = _skip_balanced(tokens, scan, "<", ">")
            if scan < n and tokens[scan][1] == "(":
                scan = _skip_balanced(tokens, scan, "(", ")")
            steps += 1
            continue
        break
    return False


def _skip_expr_body(
    tokens: list[tuple[str, str, int, int, int]],
    idx: int,
    decl_indent: int,
    lines: list[str],
) -> tuple[int, int]:
    """Advance past a Kotlin `= expr` body starting right after `=`.
    Returns `(next_idx, end_line)`.
    """
    n = len(tokens)
    p_depth = 0
    b_depth = 0
    c_depth = 0
    last_line = tokens[idx - 1][2] if idx > 0 else 1
    prev_val = "="

    while idx < n:
        kind, val, ln, _, _ = tokens[idx]
        if kind == "NEWLINE":
            if p_depth == 0 and b_depth == 0 and c_depth == 0:
                nxt = _skip_newlines_only(tokens, idx + 1)
                if nxt >= n:
                    return nxt, last_line
                nk, nv, nln, _, _ = tokens[nxt]
                if nk == "KDOC":
                    return nxt, last_line
                if nk == "SYM" and nv in {"}", ";", "@"}:
                    return nxt, last_line
                next_indent = _line_indent(lines, nln)
                continues = (
                    prev_val in KT_CONTINUATION_END_TOKENS
                    or nv in KT_CONTINUATION_START_TOKENS
                    or (next_indent > decl_indent and nv not in KT_DECL_KEYWORDS and nv not in KT_MODIFIERS)
                )
                if not continues:
                    return nxt, last_line
            idx += 1
            continue

        if kind == "SYM":
            if val == "(":
                p_depth += 1
            elif val == ")":
                if p_depth == 0:
                    return idx, last_line
                p_depth -= 1
            elif val == "[":
                b_depth += 1
            elif val == "]":
                if b_depth == 0:
                    return idx, last_line
                b_depth -= 1
            elif val == "{":
                c_depth += 1
            elif val == "}":
                if c_depth == 0:
                    return idx, last_line
                c_depth -= 1
            elif val == ";" and p_depth == 0 and b_depth == 0 and c_depth == 0:
                return idx + 1, ln

        last_line = ln
        prev_val = val
        idx += 1

    return idx, last_line


def parse_kotlin_source(source: str) -> list[dict[str, Any]]:
    """Parse public & internal Kotlin declarations with exact line ranges,
    full Kotlin signatures (including default parameter expressions), and KDoc.
    """
    tokens = tokenize_kotlin(source)
    lines = source.splitlines()
    n = len(tokens)
    fq_package = ""
    results: list[dict[str, Any]] = []

    # Stack of active type scopes:
    # (owner_name, record_or_none) — pushed on `{` of class/interface/object/companion
    scope_stack: list[tuple[str, dict[str, Any] | None]] = []

    pending_kdoc: tuple[str, int, int] | None = None
    # Each ann: (simple_name, start_off, start_line, end_off)
    pending_anns: list[tuple[str, int, int, int]] = []
    # Each mod: (word, start_off, start_line)
    pending_mods: list[tuple[str, int, int]] = []

    def reset_pending() -> None:
        nonlocal pending_kdoc, pending_anns, pending_mods
        pending_kdoc = None
        pending_anns = []
        pending_mods = []

    def current_owner() -> str:
        return scope_stack[-1][0] if scope_stack else ""

    def sig_start_offset_and_line(kw_off: int, kw_line: int) -> tuple[int, int]:
        first_line = kw_line
        if pending_anns:
            first_line = min(first_line, pending_anns[0][2])
        if pending_mods:
            first_line = min(first_line, pending_mods[0][2])

        sig_off = kw_off
        if pending_mods:
            sig_off = min(sig_off, pending_mods[0][1])
        for aname, aoff, _, _ in pending_anns:
            if aname != "Suppress":
                sig_off = min(sig_off, aoff)
                break
        return sig_off, first_line

    idx = 0
    while idx < n:
        kind, val, ln, soff, eoff = tokens[idx]

        if kind == "NEWLINE":
            idx += 1
            continue

        if kind == "KDOC":
            if not pending_mods and not pending_anns:
                pending_kdoc = (clean_kdoc(val), ln, ln + val.count("\n"))
            idx += 1
            continue

        # Closing brace of enclosing type scope
        if kind == "SYM" and val == "}":
            reset_pending()
            if scope_stack:
                _, rec = scope_stack.pop()
                if rec is not None:
                    rec["end_line"] = ln
            idx += 1
            continue

        # Package statement
        if kind == "IDENT" and val == "package" and not scope_stack:
            reset_pending()
            idx += 1
            parts: list[str] = []
            while idx < n and tokens[idx][0] != "NEWLINE" and tokens[idx][1] != ";":
                if tokens[idx][0] == "IDENT":
                    parts.append(tokens[idx][1].strip("`"))
                idx += 1
            fq_package = ".".join(parts)
            continue

        # Import statement
        if kind == "IDENT" and val == "import" and not scope_stack:
            reset_pending()
            idx += 1
            while idx < n and tokens[idx][0] != "NEWLINE" and tokens[idx][1] != ";":
                idx += 1
            continue

        # Annotation @...
        if kind == "SYM" and val == "@":
            ann_start_off = soff
            ann_start_line = ln
            idx += 1
            is_file_ann = False
            if idx + 1 < n and tokens[idx][0] == "IDENT" and tokens[idx + 1][1] == ":":
                target_word = tokens[idx][1]
                if target_word == "file":
                    is_file_ann = True
                idx += 2
            if idx < n and tokens[idx][1] == "[":
                idx = _skip_balanced(tokens, idx, "[", "]")
                if is_file_ann:
                    reset_pending()
                continue
            ann_parts: list[str] = []
            ann_value_arg_names: list[str] = []
            while idx < n and tokens[idx][0] == "IDENT":
                ann_parts.append(tokens[idx][1].strip("`"))
                idx += 1
                if idx < n and tokens[idx][1] == ".":
                    idx += 1
                else:
                    break
            if idx < n and tokens[idx][1] == "<":
                idx = _skip_balanced(tokens, idx, "<", ">")
            if idx < n and tokens[idx][1] == "(":
                arg_open = idx
                idx = _skip_balanced(tokens, idx, "(", ")")
                # Extract `@OptIn(ExperimentalFoo::class, ...)` target marker classes
                if ann_parts and ann_parts[-1] in {"OptIn", "UseExperimental"}:
                    for ai in range(arg_open + 1, max(arg_open + 1, idx - 1)):
                        if (
                            ai + 2 < idx
                            and tokens[ai][0] == "IDENT"
                            and tokens[ai + 1][1] == "::"
                            and tokens[ai + 2][1] == "class"
                        ):
                            ann_value_arg_names.append(tokens[ai][1].strip("`"))
            ann_end_off = tokens[idx - 1][4] if idx > 0 else eoff
            if is_file_ann:
                reset_pending()
            elif ann_parts:
                pending_anns.append((ann_parts[-1], ann_start_off, ann_start_line, ann_end_off))
                for extra_ann in ann_value_arg_names:
                    pending_anns.append((extra_ann, ann_start_off, ann_start_line, ann_end_off))
            continue

        # Kotlin 2.x `context(...)` parameters on declarations
        if kind == "IDENT" and val == "context":
            nxt_open = _skip_newlines_only(tokens, idx + 1)
            if nxt_open < n and tokens[nxt_open][0] == "SYM" and tokens[nxt_open][1] == "(":
                pending_mods.append(("context", soff, ln))
                idx = _skip_balanced(tokens, nxt_open, "(", ")")
                continue

        # Modifiers
        if kind == "IDENT" and val in KT_MODIFIERS:
            pending_mods.append((val, soff, ln))
            idx += 1
            continue

        # `fun interface` -> treat `fun` as modifier before `interface`
        if kind == "IDENT" and val == "fun":
            nxt = _skip_newlines_only(tokens, idx + 1)
            if nxt < n and tokens[nxt][0] == "IDENT" and tokens[nxt][1] == "interface":
                pending_mods.append(("fun", soff, ln))
                idx = nxt
                continue

        # ------------------------------------------------------------------
        # Function declaration: fun ...
        # ------------------------------------------------------------------
        if kind == "IDENT" and val == "fun":
            mod_words = {m[0] for m in pending_mods}
            is_hidden = "private" in mod_words or "protected" in mod_words
            sig_start_off, start_line = sig_start_offset_and_line(soff, ln)
            decl_indent = _line_indent(lines, start_line)
            kdoc_text = pending_kdoc[0] if pending_kdoc else ""
            kdoc_start_line = pending_kdoc[1] if pending_kdoc else start_line
            ann_names = list(dict.fromkeys(a[0] for a in pending_anns))
            reset_pending()

            idx += 1
            idx = _skip_ws_newlines(tokens, idx)

            # Optional generic type parameters <...>
            if idx < n and tokens[idx][1] == "<":
                idx = _skip_balanced(tokens, idx, "<", ">")
                idx = _skip_ws_newlines(tokens, idx)

            # Optional function-type receiver (e.g. `(() -> Unit).foo(...)`)
            if idx < n and tokens[idx][1] == "(":
                idx = _skip_balanced(tokens, idx, "(", ")")
                idx = _skip_ws_newlines(tokens, idx)
                if idx < n and tokens[idx][1] == "?":
                    idx += 1
                    idx = _skip_ws_newlines(tokens, idx)
                if idx < n and tokens[idx][1] == ".":
                    idx += 1
                    idx = _skip_ws_newlines(tokens, idx)

            # Scan receiver + function name until `(` at angle_depth == 0
            func_name = ""
            angle_depth = 0
            while idx < n:
                tk, tv = tokens[idx][0], tokens[idx][1]
                if tk == "SYM" and tv == "<":
                    angle_depth += 1
                elif tk == "SYM" and tv == ">":
                    angle_depth = max(0, angle_depth - 1)
                elif tk == "SYM" and tv == "(" and angle_depth == 0:
                    break
                elif tk == "SYM" and tv in {"{", "}", "="} and angle_depth == 0:
                    break
                elif tk == "IDENT" and angle_depth == 0:
                    func_name = tv.strip("`")
                idx += 1

            if not func_name or idx >= n or tokens[idx][1] != "(":
                continue

            # Parameter list (...)
            params_open_idx = idx
            params_close_idx = _skip_balanced(tokens, idx, "(", ")")
            has_defaults = False
            p_d = 0
            b_d = 0
            c_d = 0
            a_d = 0
            for pi in range(params_open_idx + 1, min(params_close_idx - 1, n)):
                pk, pv = tokens[pi][0], tokens[pi][1]
                if pk == "SYM":
                    if pv == "(":
                        p_d += 1
                    elif pv == ")":
                        p_d = max(0, p_d - 1)
                    elif pv == "[":
                        b_d += 1
                    elif pv == "]":
                        b_d = max(0, b_d - 1)
                    elif pv == "{":
                        c_d += 1
                    elif pv == "}":
                        c_d = max(0, c_d - 1)
                    elif pv == "<":
                        a_d += 1
                    elif pv == ">":
                        a_d = max(0, a_d - 1)
                    elif pv == "=" and p_d == 0 and b_d == 0 and c_d == 0 and a_d == 0:
                        has_defaults = True
                        break

            idx = params_close_idx
            sig_end_off = tokens[idx - 1][4]
            sig_end_line = tokens[idx - 1][2]

            # Optional return type `: ...` and `where ...` until `{`, `=`, or end of abstract/expect decl
            body_kind = "none"
            a_d = 0
            p_d = 0
            b_d = 0
            while idx < n:
                tk, tv, tln, _, teoff = tokens[idx]
                if tk == "NEWLINE":
                    if a_d == 0 and p_d == 0 and b_d == 0:
                        nxt = _skip_newlines_only(tokens, idx + 1)
                        if nxt >= n or tokens[nxt][0] == "KDOC":
                            idx = nxt
                            break
                        nv = tokens[nxt][1]
                        if nv in {"{", "=", ":", "where"}:
                            idx = nxt
                            continue
                        prev_t = tokens[idx - 1][1] if idx > 0 else ""
                        if prev_t in {":", "->", ",", "<", "&", "?"}:
                            idx = nxt
                            continue
                        idx = nxt
                        break
                    idx += 1
                    continue
                if tk == "KDOC":
                    if a_d == 0 and p_d == 0 and b_d == 0:
                        break
                    idx += 1
                    continue
                if tk == "SYM" and a_d == 0 and p_d == 0 and b_d == 0:
                    if tv == "{":
                        body_kind = "block"
                        break
                    if tv == "=":
                        body_kind = "expr"
                        break
                    if tv in {"}", ";"}:
                        break
                if tk == "SYM":
                    if tv == "<":
                        a_d += 1
                    elif tv == ">":
                        a_d = max(0, a_d - 1)
                    elif tv == "(":
                        p_d += 1
                    elif tv == ")":
                        p_d = max(0, p_d - 1)
                    elif tv == "[":
                        b_d += 1
                    elif tv == "]":
                        b_d = max(0, b_d - 1)
                sig_end_off = teoff
                sig_end_line = tln
                idx += 1

            end_line = sig_end_line
            if body_kind == "block" and idx < n and tokens[idx][1] == "{":
                idx = _skip_balanced(tokens, idx, "{", "}")
                end_line = tokens[idx - 1][2] if idx > 0 else sig_end_line
            elif body_kind == "expr" and idx < n and tokens[idx][1] == "=":
                idx, end_line = _skip_expr_body(tokens, idx + 1, decl_indent, lines)

            if not is_hidden:
                owner = current_owner()
                is_comp = "Composable" in ann_names
                visibility = "internal" if "internal" in mod_words else "public"
                results.append({
                    "name": func_name,
                    "owner": owner,
                    "qualified_name": f"{owner}.{func_name}" if owner else func_name,
                    "fq_package": fq_package,
                    "kind": "composable" if is_comp else "fun",
                    "visibility": visibility,
                    "is_composable": is_comp,
                    "annotations": ann_names,
                    "kdoc_start_line": kdoc_start_line,
                    "start_line": start_line,
                    "end_line": max(end_line, start_line),
                    "has_defaults": has_defaults,
                    "kotlin_signature": clean_kotlin_signature(source[sig_start_off:sig_end_off]),
                    "kdoc": kdoc_text,
                })
            continue

        # ------------------------------------------------------------------
        # Type declaration: class / interface / object (incl. value class, data object, companion object)
        # ------------------------------------------------------------------
        if kind == "IDENT" and val in {"class", "interface", "object"}:
            mod_words = {m[0] for m in pending_mods}
            is_hidden = "private" in mod_words or "protected" in mod_words
            is_companion = val == "object" and "companion" in mod_words
            sig_start_off, start_line = sig_start_offset_and_line(soff, ln)
            kdoc_text = pending_kdoc[0] if pending_kdoc else ""
            kdoc_start_line = pending_kdoc[1] if pending_kdoc else start_line
            ann_names = list(dict.fromkeys(a[0] for a in pending_anns))
            reset_pending()

            idx += 1
            idx = _skip_ws_newlines(tokens, idx)

            type_name = ""
            if idx < n and tokens[idx][0] == "IDENT":
                if not is_companion or (tokens[idx][1] not in {"where", "constructor"}):
                    type_name = tokens[idx][1].strip("`")
                    idx += 1
            elif is_companion:
                type_name = ""

            sig_end_off = tokens[idx - 1][4] if idx > 0 else eoff
            sig_end_line = tokens[idx - 1][2] if idx > 0 else ln
            has_defaults = False
            has_body = False
            p_d = 0
            a_d = 0
            b_d = 0
            c_d = 0
            seen_primary_ctor = False

            while idx < n:
                tk, tv, tln, _, teoff = tokens[idx]
                if tk == "NEWLINE":
                    if p_d == 0 and a_d == 0 and b_d == 0 and c_d == 0:
                        nxt = _skip_newlines_only(tokens, idx + 1)
                        if nxt >= n or tokens[nxt][0] == "KDOC":
                            idx = nxt
                            break
                        nv = tokens[nxt][1]
                        if nv in {"{", ":", "where", "(", "constructor"}:
                            idx = nxt
                            continue
                        if not seen_primary_ctor and _looks_like_primary_ctor_continuation(tokens, nxt):
                            idx = nxt
                            continue
                        prev_t = tokens[idx - 1][1] if idx > 0 else ""
                        if prev_t in {":", ",", "<", "by"}:
                            idx = nxt
                            continue
                        idx = nxt
                        break
                    idx += 1
                    continue
                if tk == "KDOC":
                    if p_d == 0 and a_d == 0 and b_d == 0 and c_d == 0:
                        break
                    idx += 1
                    continue
                if tk == "SYM" and p_d == 0 and a_d == 0 and b_d == 0 and c_d == 0:
                    if tv == "{":
                        has_body = True
                        break
                    if tv in {"}", ";"}:
                        break
                if tk == "SYM":
                    if tv == "(":
                        p_d += 1
                    elif tv == ")":
                        p_d = max(0, p_d - 1)
                        if p_d == 0:
                            seen_primary_ctor = True
                    elif tv == "<":
                        a_d += 1
                    elif tv == ">":
                        a_d = max(0, a_d - 1)
                    elif tv == "[":
                        b_d += 1
                    elif tv == "]":
                        b_d = max(0, b_d - 1)
                    elif tv == "{":
                        c_d += 1
                    elif tv == "}":
                        c_d = max(0, c_d - 1)
                    elif tv == "=" and p_d == 1 and b_d == 0 and a_d == 0 and c_d == 0 and not seen_primary_ctor:
                        has_defaults = True
                sig_end_off = teoff
                sig_end_line = tln
                idx += 1

            if is_hidden:
                if has_body and idx < n and tokens[idx][1] == "{":
                    idx = _skip_balanced(tokens, idx, "{", "}")
                continue

            owner = current_owner()
            if is_companion:
                comp_owner = owner if not type_name else (f"{owner}.{type_name}" if owner else type_name)
                if has_body and idx < n and tokens[idx][1] == "{":
                    scope_stack.append((comp_owner, None))
                    idx += 1
                continue

            if not type_name:
                if has_body and idx < n and tokens[idx][1] == "{":
                    idx = _skip_balanced(tokens, idx, "{", "}")
                continue

            decl_kind = "enum" if "enum" in mod_words else val
            visibility = "internal" if "internal" in mod_words else "public"
            qname = f"{owner}.{type_name}" if owner else type_name
            rec: dict[str, Any] = {
                "name": type_name,
                "owner": owner,
                "qualified_name": qname,
                "fq_package": fq_package,
                "kind": decl_kind,
                "visibility": visibility,
                "is_composable": False,
                "annotations": ann_names,
                "kdoc_start_line": kdoc_start_line,
                "start_line": start_line,
                "end_line": max(sig_end_line, start_line),
                "has_defaults": has_defaults,
                "kotlin_signature": clean_kotlin_signature(source[sig_start_off:sig_end_off]),
                "kdoc": kdoc_text,
            }
            results.append(rec)
            if has_body and idx < n and tokens[idx][1] == "{":
                scope_stack.append((qname, rec))
                idx += 1
            continue

        # ------------------------------------------------------------------
        # Property declaration: val / var
        # ------------------------------------------------------------------
        if kind == "IDENT" and val in {"val", "var"}:
            mod_words = {m[0] for m in pending_mods}
            is_hidden = "private" in mod_words or "protected" in mod_words
            sig_start_off, start_line = sig_start_offset_and_line(soff, ln)
            decl_indent = _line_indent(lines, start_line)
            kdoc_text = pending_kdoc[0] if pending_kdoc else ""
            kdoc_start_line = pending_kdoc[1] if pending_kdoc else start_line
            ann_names = list(dict.fromkeys(a[0] for a in pending_anns))
            reset_pending()

            idx += 1
            idx = _skip_ws_newlines(tokens, idx)

            if idx < n and tokens[idx][1] == "<":
                idx = _skip_balanced(tokens, idx, "<", ">")
                idx = _skip_ws_newlines(tokens, idx)

            if idx < n and tokens[idx][1] == "(":
                idx = _skip_balanced(tokens, idx, "(", ")")
                continue

            prop_name = ""
            a_d = 0
            while idx < n:
                tk, tv = tokens[idx][0], tokens[idx][1]
                if tk == "NEWLINE":
                    break
                if tk == "SYM" and tv == "<":
                    a_d += 1
                elif tk == "SYM" and tv == ">":
                    a_d = max(0, a_d - 1)
                elif a_d == 0 and (
                    (tk == "SYM" and tv in {":", "=", ";", "}", "{"})
                    or (tk == "IDENT" and tv == "by")
                ):
                    break
                elif tk == "IDENT" and a_d == 0:
                    prop_name = tv.strip("`")
                idx += 1

            sig_end_off = tokens[idx - 1][4] if idx > 0 else eoff
            end_line = tokens[idx - 1][2] if idx > 0 else start_line

            if idx < n and tokens[idx][1] == ":":
                idx += 1
                a_d = 0
                p_d = 0
                while idx < n:
                    tk, tv, tln, _, teoff = tokens[idx]
                    if tk == "NEWLINE" and a_d == 0 and p_d == 0:
                        break
                    if a_d == 0 and p_d == 0 and (
                        (tk == "SYM" and tv in {"=", ";", "}", "{"})
                        or (tk == "IDENT" and tv in {"by", "get", "set"})
                    ):
                        break
                    if tk == "SYM":
                        if tv == "<":
                            a_d += 1
                        elif tv == ">":
                            a_d = max(0, a_d - 1)
                        elif tv == "(":
                            p_d += 1
                        elif tv == ")":
                            p_d = max(0, p_d - 1)
                    sig_end_off = teoff
                    end_line = tln
                    idx += 1

            eq_idx = _skip_newlines_only(tokens, idx)
            if eq_idx < n and (tokens[eq_idx][1] == "=" or (tokens[eq_idx][0] == "IDENT" and tokens[eq_idx][1] == "by")):
                is_eq = tokens[eq_idx][1] == "="
                expr_start_idx = eq_idx + 1
                idx, expr_end_line = _skip_expr_body(tokens, expr_start_idx, decl_indent, lines)
                end_line = max(end_line, expr_end_line)
                if is_eq and idx > expr_start_idx:
                    expr_end_off = tokens[idx - 1][4]
                    if expr_end_off - sig_start_off <= 220 and "\n" not in source[tokens[eq_idx][3] : expr_end_off]:
                        sig_end_off = expr_end_off

            while True:
                acc = _skip_newlines_only(tokens, idx)
                scan = acc
                while scan < n and (
                    tokens[scan][1] == "@"
                    or (tokens[scan][0] == "IDENT" and tokens[scan][1] in KT_MODIFIERS)
                ):
                    if tokens[scan][1] == "@":
                        scan += 1
                        while scan < n and tokens[scan][0] == "IDENT":
                            scan += 1
                            if scan < n and tokens[scan][1] == ".":
                                scan += 1
                            else:
                                break
                        if scan < n and tokens[scan][1] == "(":
                            scan = _skip_balanced(tokens, scan, "(", ")")
                    else:
                        scan += 1
                    scan = _skip_newlines_only(tokens, scan)
                if (
                    scan + 1 < n
                    and tokens[scan][0] == "IDENT"
                    and tokens[scan][1] in {"get", "set"}
                    and tokens[scan + 1][1] == "("
                ):
                    scan = _skip_balanced(tokens, scan + 1, "(", ")")
                    scan = _skip_newlines_only(tokens, scan)
                    if scan < n and tokens[scan][1] == "{":
                        scan = _skip_balanced(tokens, scan, "{", "}")
                        end_line = max(end_line, tokens[scan - 1][2])
                        idx = scan
                        continue
                    elif scan < n and tokens[scan][1] == "=":
                        scan, aend = _skip_expr_body(tokens, scan + 1, decl_indent, lines)
                        end_line = max(end_line, aend)
                        idx = scan
                        continue
                    else:
                        end_line = max(end_line, tokens[scan - 1][2])
                        idx = scan
                        continue
                break

            if not is_hidden and prop_name:
                owner = current_owner()
                visibility = "internal" if "internal" in mod_words else "public"
                results.append({
                    "name": prop_name,
                    "owner": owner,
                    "qualified_name": f"{owner}.{prop_name}" if owner else prop_name,
                    "fq_package": fq_package,
                    "kind": "val",
                    "visibility": visibility,
                    "is_composable": "Composable" in ann_names,
                    "annotations": ann_names,
                    "kdoc_start_line": kdoc_start_line,
                    "start_line": start_line,
                    "end_line": max(end_line, start_line),
                    "has_defaults": False,
                    "kotlin_signature": clean_kotlin_signature(source[sig_start_off:sig_end_off]),
                    "kdoc": kdoc_text,
                })
            continue

        # ------------------------------------------------------------------
        # typealias declaration
        # ------------------------------------------------------------------
        if kind == "IDENT" and val == "typealias":
            mod_words = {m[0] for m in pending_mods}
            is_hidden = "private" in mod_words or "protected" in mod_words
            sig_start_off, start_line = sig_start_offset_and_line(soff, ln)
            decl_indent = _line_indent(lines, start_line)
            kdoc_text = pending_kdoc[0] if pending_kdoc else ""
            kdoc_start_line = pending_kdoc[1] if pending_kdoc else start_line
            ann_names = list(dict.fromkeys(a[0] for a in pending_anns))
            reset_pending()

            idx += 1
            idx = _skip_ws_newlines(tokens, idx)
            alias_name = ""
            if idx < n and tokens[idx][0] == "IDENT":
                alias_name = tokens[idx][1].strip("`")
                idx += 1
            while idx < n and tokens[idx][1] != "=" and tokens[idx][0] != "NEWLINE":
                idx += 1
            end_line = start_line
            sig_end_off = tokens[idx - 1][4] if idx > 0 else eoff
            if idx < n and tokens[idx][1] == "=":
                idx, end_line = _skip_expr_body(tokens, idx + 1, decl_indent, lines)
                sig_end_off = tokens[idx - 1][4] if idx > 0 else sig_end_off
            if not is_hidden and alias_name:
                owner = current_owner()
                visibility = "internal" if "internal" in mod_words else "public"
                results.append({
                    "name": alias_name,
                    "owner": owner,
                    "qualified_name": f"{owner}.{alias_name}" if owner else alias_name,
                    "fq_package": fq_package,
                    "kind": "typealias",
                    "visibility": visibility,
                    "is_composable": False,
                    "annotations": ann_names,
                    "kdoc_start_line": kdoc_start_line,
                    "start_line": start_line,
                    "end_line": max(end_line, start_line),
                    "has_defaults": False,
                    "kotlin_signature": clean_kotlin_signature(source[sig_start_off:sig_end_off]),
                    "kdoc": kdoc_text,
                })
            continue

        # ------------------------------------------------------------------
        # Non-declaration blocks inside class bodies: init { ... }, constructor(...) { ... }
        # ------------------------------------------------------------------
        if kind == "IDENT" and val in {"init", "constructor"}:
            reset_pending()
            idx += 1
            while idx < n and tokens[idx][1] not in {"{", ";", "}"} and tokens[idx][0] != "NEWLINE":
                if tokens[idx][1] == "(":
                    idx = _skip_balanced(tokens, idx, "(", ")")
                    continue
                idx += 1
            nxt = _skip_newlines_only(tokens, idx)
            if nxt < n and tokens[nxt][1] == ":":
                idx = nxt + 1
                while idx < n and tokens[idx][1] not in {"{", ";", "}"} and tokens[idx][0] != "NEWLINE":
                    if tokens[idx][1] == "(":
                        idx = _skip_balanced(tokens, idx, "(", ")")
                        continue
                    idx += 1
                nxt = _skip_newlines_only(tokens, idx)
            if nxt < n and tokens[nxt][1] == "{":
                idx = _skip_balanced(tokens, nxt, "{", "}")
            continue

        if kind == "SYM" and val == "{":
            reset_pending()
            idx = _skip_balanced(tokens, idx, "{", "}")
            continue

        if kind == "SYM" and val == "(":
            idx = _skip_balanced(tokens, idx, "(", ")")
            continue

        if kind not in {"SYM"} or val == ";":
            reset_pending()
        idx += 1

    return results


def parse_java_source(source: str) -> list[dict[str, Any]]:
    """Parse public Java class/interface/enum/record and method declarations with exact line ranges."""
    tokens = tokenize_kotlin(source)
    n = len(tokens)
    fq_package = ""
    results: list[dict[str, Any]] = []
    scope_stack: list[tuple[str, dict[str, Any] | None]] = []

    pending_kdoc: tuple[str, int, int] | None = None
    pending_anns: list[tuple[str, int, int]] = []
    pending_mods: list[tuple[str, int, int]] = []

    def reset_pending() -> None:
        nonlocal pending_kdoc, pending_anns, pending_mods
        pending_kdoc = None
        pending_anns = []
        pending_mods = []

    idx = 0
    while idx < n:
        kind, val, ln, soff, eoff = tokens[idx]
        if kind == "NEWLINE":
            idx += 1
            continue
        if kind == "KDOC":
            if not pending_mods:
                pending_kdoc = (clean_kdoc(val), ln, ln + val.count("\n"))
            idx += 1
            continue
        if kind == "SYM" and val == "}":
            reset_pending()
            if scope_stack:
                _, rec = scope_stack.pop()
                if rec is not None:
                    rec["end_line"] = ln
            idx += 1
            continue
        if kind == "IDENT" and val == "package" and not scope_stack:
            reset_pending()
            idx += 1
            parts: list[str] = []
            while idx < n and tokens[idx][1] != ";":
                if tokens[idx][0] == "IDENT":
                    parts.append(tokens[idx][1])
                idx += 1
            fq_package = ".".join(parts)
            idx += 1
            continue
        if kind == "IDENT" and val == "import" and not scope_stack:
            reset_pending()
            while idx < n and tokens[idx][1] != ";":
                idx += 1
            idx += 1
            continue
        if kind == "SYM" and val == "@":
            a_off, a_line = soff, ln
            idx += 1
            if idx < n and tokens[idx][1] == "interface":
                pending_mods.append(("annotation", a_off, a_line))
                continue
            parts = []
            while idx < n and tokens[idx][0] == "IDENT":
                parts.append(tokens[idx][1])
                idx += 1
                if idx < n and tokens[idx][1] == ".":
                    idx += 1
                else:
                    break
            if idx < n and tokens[idx][1] == "(":
                idx = _skip_balanced(tokens, idx, "(", ")")
            if parts:
                pending_anns.append((parts[-1], a_off, a_line))
            continue
        if kind == "IDENT" and val in JAVA_MODIFIERS:
            pending_mods.append((val, soff, ln))
            idx += 1
            continue
        if kind == "IDENT" and val in {"class", "interface", "enum", "record"}:
            mod_words = {m[0] for m in pending_mods}
            is_hidden = "private" in mod_words or "protected" in mod_words
            start_off = pending_mods[0][1] if pending_mods else soff
            start_line = pending_anns[0][2] if pending_anns else (pending_mods[0][2] if pending_mods else ln)
            kdoc_text = pending_kdoc[0] if pending_kdoc else ""
            kdoc_start_line = pending_kdoc[1] if pending_kdoc else start_line
            ann_names = list(dict.fromkeys(a[0] for a in pending_anns))
            reset_pending()

            idx += 1
            idx = _skip_ws_newlines(tokens, idx)
            tname = tokens[idx][1] if idx < n and tokens[idx][0] == "IDENT" else ""
            while idx < n and tokens[idx][1] not in {"{", ";"}:
                idx += 1
            sig_end_off = tokens[idx - 1][4] if idx > 0 else eoff
            has_body = idx < n and tokens[idx][1] == "{"
            if is_hidden or not tname:
                if has_body:
                    idx = _skip_balanced(tokens, idx, "{", "}")
                continue
            owner = scope_stack[-1][0] if scope_stack else ""
            qname = f"{owner}.{tname}" if owner else tname
            rec = {
                "name": tname,
                "owner": owner,
                "qualified_name": qname,
                "fq_package": fq_package,
                "kind": "class" if val == "record" else val,
                "visibility": "public" if "public" in mod_words else "internal",
                "is_composable": False,
                "annotations": ann_names,
                "kdoc_start_line": kdoc_start_line,
                "start_line": start_line,
                "end_line": start_line,
                "has_defaults": False,
                "kotlin_signature": clean_kotlin_signature(source[start_off:sig_end_off]),
                "kdoc": kdoc_text,
            }
            results.append(rec)
            if has_body:
                scope_stack.append((qname, rec))
                idx += 1
            continue

        # Java method inside a class/interface
        if scope_stack and pending_mods and kind in {"IDENT", "SYM"}:
            mod_words = {m[0] for m in pending_mods}
            is_hidden = "private" in mod_words or "protected" in mod_words
            start_off = pending_mods[0][1]
            start_line = pending_anns[0][2] if pending_anns else pending_mods[0][2]
            kdoc_text = pending_kdoc[0] if pending_kdoc else ""
            kdoc_start_line = pending_kdoc[1] if pending_kdoc else start_line
            ann_names = list(dict.fromkeys(a[0] for a in pending_anns))
            reset_pending()

            mname = ""
            a_d = 0
            while idx < n:
                tk, tv = tokens[idx][0], tokens[idx][1]
                if tk == "SYM" and tv == "<":
                    a_d += 1
                elif tk == "SYM" and tv == ">":
                    a_d = max(0, a_d - 1)
                elif a_d == 0 and tk == "SYM" and tv in {"(", ";", "=", "{", "}"}:
                    break
                elif a_d == 0 and tk == "IDENT":
                    mname = tv
                idx += 1

            if idx < n and tokens[idx][1] == "(":
                idx = _skip_balanced(tokens, idx, "(", ")")
                while idx < n and tokens[idx][1] not in {"{", ";", "}"}:
                    idx += 1
                sig_end_off = tokens[idx - 1][4] if idx > 0 else eoff
                end_line = tokens[idx - 1][2] if idx > 0 else start_line
                if idx < n and tokens[idx][1] == "{":
                    idx = _skip_balanced(tokens, idx, "{", "}")
                    end_line = tokens[idx - 1][2]
                elif idx < n and tokens[idx][1] == ";":
                    idx += 1
                owner = scope_stack[-1][0]
                if not is_hidden and mname and mname != owner.rsplit(".", 1)[-1]:
                    results.append({
                        "name": mname,
                        "owner": owner,
                        "qualified_name": f"{owner}.{mname}",
                        "fq_package": fq_package,
                        "kind": "fun",
                        "visibility": "public" if "public" in mod_words else "internal",
                        "is_composable": False,
                        "annotations": ann_names,
                        "kdoc_start_line": kdoc_start_line,
                        "start_line": start_line,
                        "end_line": max(end_line, start_line),
                        "has_defaults": False,
                        "kotlin_signature": clean_kotlin_signature(source[start_off:sig_end_off]),
                        "kdoc": kdoc_text,
                    })
                continue
            elif idx < n and tokens[idx][1] == "{":
                idx = _skip_balanced(tokens, idx, "{", "}")
                continue
            elif idx < n and tokens[idx][1] == ";":
                idx += 1
                continue

        if kind == "SYM" and val == "{":
            reset_pending()
            idx = _skip_balanced(tokens, idx, "{", "}")
            continue
        if kind == "SYM" and val == ";":
            reset_pending()
        idx += 1

    return results


def index_source_jar(
    jar_path: Path,
    *,
    artifact_key: str,
    coordinate: str,
    version: str,
    platform: str,
    ecosystem: str,
    url: str,
    sha256: str,
    num_bytes: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Parse all `.kt` and `.java` entries inside a cached `*-sources.jar`."""
    jar_name = jar_path.name
    symbols: list[dict[str, Any]] = []
    file_count = 0

    with zipfile.ZipFile(jar_path) as zf:
        for entry_path in sorted(zf.namelist()):
            if entry_path.endswith("/") or entry_path.startswith("META-INF/"):
                continue
            is_kt = entry_path.endswith(".kt")
            is_java = entry_path.endswith(".java")
            if not (is_kt or is_java):
                continue
            file_count += 1
            try:
                raw = zf.read(entry_path).decode("utf-8", errors="replace")
            except Exception:
                continue
            decls = parse_kotlin_source(raw) if is_kt else parse_java_source(raw)
            for d in decls:
                d["jar_name"] = jar_name
                d["artifact_key"] = artifact_key
                d["coordinate"] = coordinate
                d["version"] = version
                d["platform"] = platform
                d["entry_path"] = entry_path
                symbols.append(d)

    jar_meta = {
        "jar_name": jar_name,
        "artifact_key": artifact_key,
        "coordinate": coordinate,
        "version": version,
        "platform": platform,
        "ecosystem": ecosystem,
        "url": url,
        "sha256": sha256,
        "bytes": num_bytes,
        "file_count": file_count,
        "symbol_count": len(symbols),
    }
    return jar_meta, symbols
