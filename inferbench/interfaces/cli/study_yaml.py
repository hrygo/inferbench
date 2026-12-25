"""Dependency-free YAML subset loader/dumper for canonical Study Specs."""

from __future__ import annotations

import json
import re
from typing import Any


def _strip_comment(line: str) -> str:
    quote = None
    depth = 0
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            if quote == "'" and ch == "'":
                if i + 1 < len(line) and line[i + 1] == "'":
                    i += 2
                    continue
                quote = None
            elif quote == '"' and ch == '"':
                slashes = 0
                j = i - 1
                while j >= 0 and line[j] == "\\":
                    slashes += 1
                    j -= 1
                if slashes % 2 == 0:
                    quote = None
        elif ch in ("'", '"') and (i == 0 or line[i - 1] in " \t[{,:"):
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == "#" and depth == 0 and (i == 0 or line[i - 1].isspace()):
            return line[:i].rstrip()
        i += 1
    return line.rstrip()


def _is_dash_item(text: str) -> bool:
    return text == "-" or text.startswith("- ") or text.startswith("-\t")


def _split_top(text: str, sep: str) -> list[str]:
    parts: list[str] = []
    start = 0
    quote = None
    depth = 0
    for i, ch in enumerate(text):
        if quote:
            if ch == quote and (i == 0 or text[i - 1] != "\\"):
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch in "[{(":
            depth += 1
        elif ch in "]})":
            depth -= 1
        elif ch == sep and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return parts


def _find_colon(text: str) -> int:
    quote = None
    depth = 0
    for i, ch in enumerate(text):
        if quote:
            if ch == quote and (i == 0 or text[i - 1] != "\\"):
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch in "[{(":
            depth += 1
        elif ch in "]})":
            depth -= 1
        elif ch == ":" and depth == 0:
            if i + 1 == len(text) or text[i + 1].isspace():
                return i
    return -1


def _scalar(token: str) -> Any:
    t = token.strip()
    if not t:
        return None
    if t in ("null", "Null", "NULL", "~"):
        return None
    if t.lower() in ("true", "false"):
        return t.lower() == "true"
    if (t.startswith('"') and t.endswith('"')) or (t.startswith("'") and t.endswith("'")):
        if t.startswith('"'):
            try:
                return json.loads(t)
            except Exception:
                pass
        return t[1:-1].replace("''", "'")
    try:
        if re.fullmatch(r"[-+]?\d+", t):
            return int(t)
        if re.fullmatch(r"[-+]?(?:\d+\.\d*|\d*\.\d+)(?:[eE][-+]?\d+)?", t):
            return float(t)
    except ValueError:
        pass
    return t


def _flow(text: str) -> Any:
    s = text.strip()
    if s.startswith("{") and s.endswith("}"):
        out: dict[str, Any] = {}
        inner = s[1:-1].strip()
        if not inner:
            return out
        for part in _split_top(inner, ","):
            if not part.strip():
                continue
            idx = _find_colon(part)
            if idx < 0:
                idx = part.find(":")
            if idx < 0:
                raise ValueError(f"invalid flow mapping entry: {part!r}")
            key = str(_scalar(part[:idx].strip()))
            out[key] = _flow(part[idx + 1 :])
        return out
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_flow(part) for part in _split_top(inner, ",") if part.strip()]
    return _scalar(s)


def _value(text: str) -> Any:
    s = text.strip()
    if not s:
        return None
    if s[0] in "{[" or (s[0] in ("'", '"') and s[-1:] == s[0]):
        return _flow(s)
    if s.startswith("{") or s.startswith("["):
        return _flow(s)
    return _scalar(s)


def _load_block(lines: list[tuple[int, str]], pos: int, indent: int) -> tuple[Any, int]:
    if pos >= len(lines):
        return None, pos
    is_list = _is_dash_item(lines[pos][1])
    if is_list:
        out_list: list[Any] = []
        while pos < len(lines) and lines[pos][0] == indent and _is_dash_item(lines[pos][1]):
            rest = lines[pos][1][1:].lstrip()
            pos += 1
            if not rest:
                if pos < len(lines) and lines[pos][0] > indent:
                    item, pos = _load_block(lines, pos, lines[pos][0])
                else:
                    item = None
            elif rest.startswith("{") or rest.startswith("["):
                item = _flow(rest)
            elif _find_colon(rest) >= 0:
                idx = _find_colon(rest)
                item = {}
                key = str(_scalar(rest[:idx]))
                val_text = rest[idx + 1 :].strip()
                if val_text:
                    item[key] = _value(val_text)
                elif pos < len(lines) and lines[pos][0] > indent:
                    item[key], pos = _load_block(lines, pos, lines[pos][0])
                else:
                    item[key] = None
                if pos < len(lines) and lines[pos][0] > indent:
                    extra, pos = _load_block(lines, pos, lines[pos][0])
                    if isinstance(extra, dict):
                        item.update(extra)
            else:
                item = _value(rest)
            out_list.append(item)
        return out_list, pos
    out: dict[str, Any] = {}
    while pos < len(lines) and lines[pos][0] == indent:
        text = lines[pos][1]
        if _is_dash_item(text):
            break
        idx = _find_colon(text)
        if idx < 0:
            raise ValueError(f"invalid YAML mapping line: {text!r}")
        key = str(_scalar(text[:idx]))
        val_text = text[idx + 1 :].strip()
        pos += 1
        if val_text:
            out[key] = _value(val_text)
        elif pos < len(lines) and lines[pos][0] > indent:
            out[key], pos = _load_block(lines, pos, lines[pos][0])
        else:
            out[key] = None
    return out, pos


def load_yaml(text: str) -> Any:
    if not text.strip():
        return {}
    try:
        return json.loads(text)
    except Exception:
        pass
    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines: list[tuple[int, str]] = []
    for raw in raw_lines:
        if "\t" in raw[: len(raw) - len(raw.lstrip())]:
            raise ValueError("YAML indentation must use spaces")
        cleaned = _strip_comment(raw)
        if not cleaned.strip() or cleaned.strip() in ("---", "..."):
            continue
        lines.append((len(cleaned) - len(cleaned.lstrip(" ")), cleaned.strip()))
    if not lines:
        return {}
    value, pos = _load_block(lines, 0, lines[0][0])
    if pos != len(lines):
        raise ValueError(f"unparsed YAML content at line {lines[pos]}")
    return value


def load_study_spec(text: str) -> dict[str, Any]:
    data = load_yaml(text)
    if not isinstance(data, dict):
        raise ValueError("canonical study spec must be a mapping")
    return data


def _needs_quotes(s: str) -> bool:
    return (
        not s
        or s.strip() != s
        or s.lower() in ("true", "false", "null", "~")
        or any(ch in s for ch in ":#{}[],&*!|>'\"%@`\n\r")
        or s[0] in "-?"
        or re.fullmatch(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?", s) is not None
    )


def _dump_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    s = str(value)
    return json.dumps(s, ensure_ascii=False) if _needs_quotes(s) else s


def _is_inline(value: Any) -> bool:
    if isinstance(value, dict):
        return not value
    if isinstance(value, list):
        return not value or all(not isinstance(v, (dict, list)) for v in value)
    return True


def _dump_inline(value: Any) -> str:
    if isinstance(value, list):
        return "[" + ", ".join(_dump_inline(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_dump_scalar(k)}: {_dump_inline(v)}" for k, v in value.items()) + "}"
    return _dump_scalar(value)


def _dump_lines(value: Any, indent: int, out: list[str]) -> None:
    pad = " " * indent
    if isinstance(value, dict):
        for key, val in value.items():
            if _is_inline(val):
                out.append(f"{pad}{_dump_scalar(str(key))}: {_dump_inline(val)}")
            elif isinstance(val, dict):
                out.append(f"{pad}{_dump_scalar(str(key))}:")
                _dump_lines(val, indent + 2, out)
            else:
                out.append(f"{pad}{_dump_scalar(str(key))}:")
                _dump_lines(val, indent + 2, out)
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, dict) and item:
                items = list(item.items())
                k, v = items[0]
                if _is_inline(v):
                    out.append(f"{pad}- {_dump_scalar(str(k))}: {_dump_inline(v)}")
                else:
                    out.append(f"{pad}- {_dump_scalar(str(k))}:")
                    _dump_lines(v, indent + 4, out)
                rest = dict(items[1:])
                if rest:
                    _dump_lines(rest, indent + 2, out)
            elif isinstance(item, list):
                out.append(f"{pad}-")
                _dump_lines(item, indent + 2, out)
            else:
                out.append(f"{pad}- {_dump_inline(item)}")
    else:
        out.append(pad + _dump_scalar(value))


def dump_yaml(data: Any) -> str:
    lines: list[str] = []
    _dump_lines(data, 0, lines)
    return "\n".join(lines) + "\n"
