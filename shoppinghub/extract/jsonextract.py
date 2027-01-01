"""JSON objects embedded in a page's JavaScript (Next.js RSC flight payloads).

Best Buy's search page is a React Server Components app: the product data arrives
as a stream of `self.__next_f.push([1,"..."])` chunks whose strings are JSON
fragments, not a single object. A recipe's `json_blob` tier can read any one
object out of that stream by its key, e.g.

    - kind: json_blob
      blob_names: ["primaryDocument"]
      records_path: ""

This module finds every `"key": {` in the flight text and bracket-matches the
object, so a blob name is just the JSON key that opens the object.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterator

_PUSH = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')
_APOLLO = re.compile(r'window\[Symbol\.for\("ApolloSSRDataTransport"\)\].*?\.push\((\{.*?\})\)\s*;?\s*</script>', re.S)


def flight_text(html: str) -> str:
    """The page's own embedded state: Next.js flight chunks plus Apollo SSR state.

    Both are JSON written into <script> tags by the server: the flight chunks as a
    stream of escaped strings, the Apollo state as one big object literal. They
    are concatenated (each kept as its own text) so a key can be looked up in
    either without caring which framework put it there.
    """
    out: list[str] = []
    for chunk in _PUSH.findall(html or ""):
        try:
            out.append(json.loads(chunk))
        except ValueError:
            continue
    text = "".join(out)
    for blob in _APOLLO.findall(html or ""):
        text += "\n" + blob
    return text


def objects_by_key(html: str, key: str) -> Iterator[dict]:
    """Every JSON value that follows ``"<key>":`` in the flight stream.

    The value may be an object (the common case) or an array (Best Buy's
    ``buyingOptions`` is a list inside each product). An array is yielded as a
    one-element list so the caller can flatten it the same way it flattens a
    ``json_blob`` list.
    """
    text = flight_text(html)
    needle = f'"{key}":'
    start = 0
    while True:
        i = text.find(needle, start)
        if i == -1:
            return
        j = i + len(needle)
        while j < len(text) and text[j] in " \t\r\n":
            j += 1
        if j >= len(text):
            return
        if text[j] == "[":
            value, end = _match_value(text, j, "[", "]")
        elif text[j] == "{":
            value, end = _match_value(text, j, "{", "}")
        else:
            start = j
            continue
        if value is not None:
            if isinstance(value, list):
                yield value  # type: ignore[misc]
            else:
                yield value
        start = end if end else j


def objects_containing(html: str, key: str, fields: list[str]) -> Iterator[dict]:
    """Every enclosing JSON object that carries ``key`` plus all of ``fields``.

    For a key like ``buyingOptions`` whose value is a list inside a much larger
    product object, the interesting record is the enclosing object (it has the
    skuId, name, price and image) rather than the list itself. Each candidate
    opener is parsed and accepted only when it has the key and every field named.
    A field like ``url.pdp`` is checked on its first segment (``url``), since a
    nested value is what the tier rule then reads.
    """
    top = [f.split(".")[0] for f in fields]
    text = flight_text(html)
    needle = f'"{key}":'
    for match in re.finditer(re.escape(needle), text):
        for obj in _enclosing_objects(text, match.start()):
            if key in obj and all(f in obj for f in top):
                yield obj
                break


def _enclosing_objects(text: str, pos: int, lookback: int = 60000) -> Iterator[dict]:
    """JSON objects that open before ``pos`` and close after it, innermost first."""
    for s in range(pos, max(-1, pos - lookback) - 1, -1):
        if text[s] != "{":
            continue
        depth = 0
        in_str = False
        esc = False
        for j in range(s, len(text)):
            c = text[j]
            if in_str:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    in_str = False
                continue
            if c == '"':
                in_str = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    if j > pos:
                        try:
                            obj = json.loads(text[s:j + 1])
                        except ValueError:
                            break
                        if isinstance(obj, dict):
                            yield obj
                    break


def _match_value(text: str, start: int, opener: str, closer: str) -> tuple[Any, int]:
    depth = 0
    in_str = False
    esc = False
    for j in range(start, len(text)):
        c = text[j]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == opener:
            depth += 1
        elif c == closer:
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:j + 1]), j + 1
                except ValueError:
                    return None, j + 1
    return None, len(text)


def _match_object(text: str, start: int) -> tuple[Any, int]:
    depth = 0
    in_str = False
    esc = False
    for j in range(start, len(text)):
        c = text[j]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:j + 1]), j + 1
                except ValueError:
                    return None, j + 1
    return None, len(text)
