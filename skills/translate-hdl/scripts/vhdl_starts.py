# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Give VHDL signals the start value simulation gives them.

A signal or output without an initial value starts at the leftmost value of its
type: `integer range 3 to 12` at 3, `integer range 7 downto 0` at 7, `integer`
at -2**31, a subtype of an enum at its first name. `ghdl --synth` leaves such a
register without a start value, which a proof then takes for 0. (It does start
variables right, and a std_logic starts at 'U', which may be anything.)

:func:`explicit` writes that value into a copy of the source, as `T'left`, so
GHDL itself works it out for every generic and constant. The declarations come
from GHDL's analysed tree. What cannot be written this way raises
:class:`Unsupported`; it is never taken for 0.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

_DRIVEN = ("out", "inout", "buffer")
# First value of the elements of the arrays that VHDL's own packages declare.
_FIRST = {"std_ulogic": "'U'", "bit": "'0'", "boolean": "false", "character": "nul",
          "integer": "integer'left"}
# What must not be searched for punctuation. After a name, ' is an attribute.
_OPAQUE = re.compile(r"--[^\n]*|/\*.*?\*/|\"[^\"\n]*\"|\\[^\\\n]+\\|(?<![\w)\]\\])'[^\n]'", re.DOTALL)
_NAME = re.compile(r"(?:\w+|\\[^\\]+\\)(?:\s*\.\s*(?:\w+|\\[^\\]+\\))*")
_MODE = re.compile(r"\s*(?:(?:in|out|inout|buffer)\b)?\s*", re.IGNORECASE)
_ARRAY = re.compile(r"\s+is\s+array\s*\(", re.IGNORECASE)
_OF = re.compile(r"\)\s*of\s+", re.IGNORECASE)
_END_RECORD = re.compile(r"\bend\s+record\b", re.IGNORECASE)
_TO = re.compile(r"[()]|\b(?:to|downto)\b", re.IGNORECASE)


class Unsupported(Exception):
    """A start value that cannot be written into the source."""


class _Source:
    def __init__(self, path: Path):
        # latin-1 keeps every byte; GHDL counts columns in bytes too.
        self.text = path.read_bytes().decode("latin-1")
        self.code = _OPAQUE.sub(lambda m: re.sub(r"[^\n]", "_" if m[0][0] == "\\" else " ", m[0]),
                                self.text)
        self.lines = [0, *(m.end() for m in re.finditer("\n", self.text))]
        self.added: dict[int, list[str]] = {}

    def at(self, el: ET.Element) -> int:
        """Offset of a declared name. GHDL's columns count a tab up to the next 8."""
        pos, col = self.lines[int(el.get("line")) - 1], 1
        while col < int(el.get("col")):
            col += 8 - (col - 1) % 8 if self.text[pos] == "\t" else 1
            pos += 1
        name = el.get("identifier") or ""
        if not name or self.text[pos:pos + len(name)].lower() != name.lower():
            raise Unsupported(f"'{name}'")
        return pos

    def end(self, pos: int, stops: str = ";") -> int:
        """Offset of the first of `stops`, or of an unopened `)`, outside parentheses."""
        depth = 0
        for i in range(pos, len(self.code)):
            char = self.code[i]
            if depth == 0 and (char in stops or char == ")"):
                return i
            depth += (char == "(") - (char == ")")
        raise Unsupported("a declaration without an end")

    def subtype(self, pos: int) -> tuple[int, int]:
        """Where the subtype of the object declared at `pos` is written."""
        start = self.end(pos, ":") + 1
        start = _MODE.match(self.code, start).end()
        return start, self.end(start)

    def add(self, pos: int, text: str) -> None:
        if text not in self.added.setdefault(pos, []):
            self.added[pos].append(text)

    def result(self) -> bytes:
        out, last = [], 0
        for pos in sorted(self.added):
            out += [self.text[last:pos], *self.added[pos]]
            last = pos
        return "".join([*out, self.text[last:]]).encode("latin-1")


class _Design:
    def __init__(self, tree: ET.Element, files: dict[str, Path]):
        self.by_id = {e.get("id"): e for e in tree.iter() if e.get("id")}
        self.sources = {name: _Source(path) for name, path in files.items()}
        self.tree = tree
        self.known: dict[str, bool] = {}
        self.busy: set[str] = set()

    def child(self, el: ET.Element | None, *tags: str) -> ET.Element | None:
        """The first of the children `tags` that is there, followed if it is a reference."""
        for tag in tags:
            got = el.find(tag) if el is not None else None
            if got is not None:
                return self.by_id.get(got.get("ref"), got) if got.get("ref") else got
        return None

    def base(self, kind: ET.Element) -> ET.Element:
        """The type a subtype is made of."""
        for _ in range(100):
            parent = self.child(kind, "parent_type")
            if parent is None or parent is kind:
                return kind
            kind = parent
        raise Unsupported("a type")

    def starts_elsewhere(self, kind: ET.Element | None) -> bool:
        """Whether the leftmost value of a type is known and not coded as 0."""
        key = kind.get("id") if kind is not None else None
        if key is None:
            raise Unsupported("a type")
        if key not in self.known:
            if key in self.busy:
                raise Unsupported("a type")
            self.busy.add(key)
            self.known[key] = self._starts_elsewhere(kind)
        return self.known[key]

    def _starts_elsewhere(self, kind: ET.Element) -> bool:
        what = kind.get("kind") or ""
        if what.startswith(("integer_", "floating_", "physical_")):
            left = self.child(self.child(kind, "range_constraint"), "left_limit", "left_limit_expr")
            return left is None or left.get("kind") != "integer_literal" \
                or int(left.get("value")) != 0
        if what == "enumeration_type_definition":
            return False
        if what == "enumeration_subtype_definition":
            if self.type_name(kind) == "std_ulogic":
                return False
            left = self.child(self.child(kind, "range_constraint"), "left_limit", "left_limit_expr")
            names = self.base(kind).find("enumeration_literal_list")
            meant = self.child(left, "named_entity") if left is not None else None
            first = names[0] if names is not None and len(names) else None
            return left is None or first is None or (meant if meant is not None else left) is not first
        if what in ("array_type_definition", "array_subtype_definition"):
            return self.starts_elsewhere(self.child(kind, "element_subtype"))
        if what == "record_subtype_definition":
            return self.starts_elsewhere(self.base(kind))
        if what == "record_type_definition":
            return any([self.starts_elsewhere(self.child(e, "type"))
                        for e in kind.find("elements_declaration_list")])
        if what in ("access_type_definition", "file_type_definition", "protected_type_declaration"):
            return False
        raise Unsupported("a type")

    def type_name(self, kind: ET.Element) -> str:
        decl = self.child(self.base(kind), "type_declarator")
        return (decl.get("identifier") or "").lower() if decl is not None else ""

    def declared(self, kind: ET.Element) -> ET.Element | None:
        """The declaration that wrote out this array or record type."""
        for _ in range(100):
            if kind.find("subtype_type_mark") is None:
                decl = self.child(kind, "type_declarator")
                if decl is not None:
                    return decl
            parent = self.child(kind, "parent_type")
            if parent is None or parent is kind:
                return None
            kind = parent
        return None

    def first(self, kind: ET.Element, src: _Source, span: tuple[int, int],
              scope: ET.Element | None) -> str:
        """An expression for the leftmost value of `kind`, written at `span` in `scope`."""
        what = kind.get("kind") or ""
        if not what.startswith(("array_", "record_")):
            return self._scalar(src.text[slice(*span)], src.code[slice(*span)])
        decl = self.declared(kind)
        src = self.sources.get(decl.get("file")) if decl is not None else None
        if src is None:
            if not what.startswith("array_"):
                raise Unsupported("a type")
            value = _FIRST.get(self.type_name(self.child(kind, "element_subtype")))
            if value is None:
                raise Unsupported("a type")
            return f"(others => {value})"
        where = self.child(decl, "parent")
        name = f"thdl_first_{decl.get('id')}"
        pos = src.at(decl)
        if what.startswith("array_"):
            of = _ARRAY.match(src.code, pos + len(decl.get("identifier")))
            if not of:
                raise Unsupported("a type")
            close = src.end(of.end())
            dims = 1
            comma = src.end(of.end(), ",")
            while comma < close:
                dims, comma = dims + 1, src.end(comma + 1, ",")
            start = _OF.match(src.code, close)
            if not start:
                raise Unsupported("a type")
            stop = src.end(start.end())
            elem = src.text[start.end():stop]
            value = self.first(self.child(kind, "element_subtype"), src, (start.end(), stop), where)
            src.add(stop + 1, f" constant {name} : {elem} := {value};")
        else:
            dims = 0
            parts = []
            for e in self.base(kind).find("elements_declaration_list"):
                here = src.at(e)
                parts.append(src.text[here:here + len(e.get("identifier"))] + " => "
                             + self.first(self.child(e, "type"), src, src.subtype(here), where))
            last = _END_RECORD.search(src.code, pos)
            if not last:
                raise Unsupported("a type")
            src.add(src.end(last.end()) + 1,
                    f" constant {name} : {decl.get('identifier')} := ({', '.join(parts)});")
        if where is not scope and where is not None and where.get("kind") == "package_declaration":
            name = f"work.{where.get('identifier')}.{name}"
        return "(others => " * dims + name + ")" * dims

    @staticmethod
    def _scalar(text: str, code: str) -> str:
        # Searched in `code`, whose comments and literals are blank, and copied from `text`.
        ranged = re.search(r"\brange\b", code, re.IGNORECASE)
        if ranged:
            depth = 0
            for m in _TO.finditer(code, ranged.end()):
                if m[0] in "()":
                    depth += 1 if m[0] == "(" else -1
                elif depth == 0:
                    left = text[ranged.end():m.start()].strip()
                    return f"({left}\n)" if "--" in left else f"({left})"
            raise Unsupported("a range")   # `range a'range`
        # A resolution function may come first.
        names = [text[m.start():m.end()] for m in _NAME.finditer(
            re.sub(r"\b(?:bus|register)\s*$", "", code, flags=re.IGNORECASE))]
        if not names or "(" in code:
            raise Unsupported("a type")
        return f"{names[-1]}'left"

    def rewrite(self) -> list[str]:
        """Add every start value that is missing; the names that got one."""
        done = []
        for el in self.tree.iter():
            src = self.sources.get(el.get("file"))
            if src is None or el.get("is_ref") is None or el.find("default_value") is not None:
                continue
            scope = self.child(el, "parent")
            if el.get("kind") == "interface_signal_declaration":
                if el.get("mode") not in _DRIVEN or scope is None \
                        or scope.get("kind") != "entity_declaration":
                    continue
            elif el.get("kind") != "signal_declaration":
                continue
            try:
                kind = self.child(el, "type")
                if not self.starts_elsewhere(kind):
                    continue
                span = src.subtype(src.at(el))
                src.add(span[1], " := " + self.first(kind, src, span, scope))
            except (Unsupported, IndexError, TypeError, ValueError) as exc:
                raise Unsupported(f"'{el.get('identifier')}'") from exc
            done.append(el.get("identifier"))
        return done


def explicit(tree: ET.Element, files: dict[str, Path], folder: Path) -> tuple[dict[str, Path], list[str]]:
    """Copies with explicit start values, in `folder`, of the `files` that need them.

    `tree` is what `ghdl --file-to-xml` says of `files`, which are named as they
    were given to it. Returns the copies by that name, and the signals changed.
    """
    design = _Design(tree, files)
    names = design.rewrite()
    copies = {}
    for i, (name, src) in enumerate(design.sources.items()):
        if src.added:
            copies[name] = folder / f"starts_{i}_{files[name].name}"
            copies[name].write_bytes(src.result())
    return copies, names
