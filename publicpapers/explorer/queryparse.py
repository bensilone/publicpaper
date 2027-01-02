"""Advanced explorer query: fields, phrases, ranges, AND/OR/NOT."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_TOKEN = re.compile(
    r"""
    \s*(
        "(?:\\.|[^"\\])*"
      | \(|\)
      | \bAND\b | \bOR\b | \bNOT\b
      | -?[A-Za-z_][A-Za-z0-9_]*:(?:"(?:\\.|[^"\\])*"|[^\s()]+)
      | -?[^\s()]+
    )
    """,
    re.I | re.X,
)

FIELDS = {
    "title",
    "abstract",
    "text",
    "topic",
    "country",
    "funder",
    "institution",
    "journal",
    "publisher",
    "year",
    "license",
    "oa",
    "grant",
    "citations",
    "items",
    "flags",
    "notes",
    "author",
}


@dataclass
class Term:
    field: str
    values: list[str]
    exclude: bool = False
    low: float | None = None
    high: float | None = None


@dataclass
class Node:
    op: str
    children: list = field(default_factory=list)
    term: Term | None = None


def parse_query(text: str) -> Node | None:
    raw = (text or "").strip()
    if not raw:
        return None
    tokens = [match.group(1) for match in _TOKEN.finditer(raw)]
    if not tokens:
        return None
    parser = _Parser(tokens)
    node = parser.parse_or()
    return node


class _Parser:
    def __init__(self, tokens: list[str]):
        self.tokens = tokens
        self.i = 0

    def peek(self) -> str:
        return self.tokens[self.i] if self.i < len(self.tokens) else ""

    def take(self) -> str:
        token = self.peek()
        self.i += 1
        return token

    def parse_or(self) -> Node:
        left = self.parse_and()
        children = [left]
        while self.peek().upper() == "OR":
            self.take()
            children.append(self.parse_and())
        if len(children) == 1:
            return left
        return Node("or", children)

    def parse_and(self) -> Node:
        left = self.parse_not()
        children = [left]
        while True:
            nxt = self.peek()
            if not nxt or nxt.upper() in {"OR", ")"}:
                break
            if nxt.upper() == "AND":
                self.take()
            children.append(self.parse_not())
        if len(children) == 1:
            return left
        return Node("and", children)

    def parse_not(self) -> Node:
        if self.peek().upper() == "NOT":
            self.take()
            return Node("not", [self.parse_not()])
        return self.parse_atom()

    def parse_atom(self) -> Node:
        token = self.take()
        if token == "(":
            node = self.parse_or()
            if self.peek() == ")":
                self.take()
            return node
        return Node("term", term=_term_from_token(token))


def _unquote(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return text[1:-1].replace('\\"', '"')
    return text


def _term_from_token(token: str) -> Term:
    exclude = token.startswith("-")
    body = token[1:] if exclude else token
    if ":" in body:
        field, _, rest = body.partition(":")
        field = field.casefold()
        rest = _unquote(rest)
        if field not in FIELDS:
            return Term("text", [_unquote(token.lstrip("-"))], exclude=exclude)
        low = high = None
        values = [part.strip() for part in rest.split(",") if part.strip()]
        if ".." in rest and field in {"year", "citations", "items", "flags", "notes"}:
            left, _, right = rest.partition("..")
            low = _number(left)
            high = _number(right)
            values = []
        elif field in {"year", "citations", "items", "flags", "notes"} and rest[:1] in {">", "<"}:
            number = _number(rest[1:])
            if rest.startswith(">="):
                low = _number(rest[2:])
            elif rest.startswith("<="):
                high = _number(rest[2:])
            elif rest.startswith(">"):
                low = (number + 1) if number is not None else None
            elif rest.startswith("<"):
                high = (number - 1) if number is not None else None
            values = []
        return Term(field, values, exclude=exclude, low=low, high=high)
    return Term("text", [_unquote(body)], exclude=exclude)


def _number(value: str) -> float | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def walk_terms(node: Node | None) -> list[Term]:
    if node is None:
        return []
    if node.term is not None:
        return [node.term]
    found: list[Term] = []
    for child in node.children:
        found.extend(walk_terms(child))
    return found
