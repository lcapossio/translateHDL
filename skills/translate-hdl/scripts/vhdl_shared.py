# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Find shared variables whose reader may see the old or the new value.

A variable changes at once. If one process sets a shared variable and another
uses it at the same instant, the result depends on which of the two a
simulator runs first, and a netlist has only one of the two orders. This is
what `=` does between clocked blocks in Verilog (see races).

The uses come from the tree GHDL makes of the sources, also those through an
alias or a subprogram.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET

_CALLS = ("procedure_call", "parameter_association_chain")
_EDGES = {"rising_edge": True, "falling_edge": False}


class _Tree:
    def __init__(self, tree: ET.Element):
        self.above = {child: el for el in tree.iter() for child in el}
        self.by_id = {el.get("id"): el for el in tree.iter() if el.get("id")}
        self.named: dict[str, list[ET.Element]] = {}
        for tag in ("named_entity", "implementation"):      # the latter: of an operator
            for el in tree.iter(tag):
                if el.get("ref"):
                    self.named.setdefault(el.get("ref"), []).append(el)

    def path(self, el: ET.Element) -> list[ET.Element]:
        """What `el` is in, from the inside out."""
        out = []
        while el in self.above:
            el = self.above[el]
            out.append(el)
        return out

    def users(self, name: str, seen: frozenset = frozenset()) -> list[tuple[ET.Element, bool]]:
        """The concurrent statements that use this object or subprogram, and
        whether they may set the object."""
        out: list[tuple[ET.Element, bool]] = []
        for use in self.named.get(name, ()):
            path, sets = self.path(use), False
            for at, el in enumerate(path):
                over = path[at + 1].tag if at + 1 < len(path) else ""
                sets = sets or el.tag == "target" or el.tag in _CALLS
                if over == "concurrent_statement_chain":
                    out.append((el, sets))
                    break
            else:
                # In a declaration: whoever uses that.
                held = next((el for el in path if el.tag == "el" and el.get("id")), None)
                body = next((el for el in path if (el.get("kind") or "").endswith("_body")
                             and el.find("subprogram_specification") is not None), None)
                what = body.find("subprogram_specification").get("ref") if body is not None \
                    else held.get("id") if held is not None else None
                if what and what not in seen:
                    out += [(user, sets or also)
                            for user, also in self.users(what, seen | {name, what})]
        return out

    def edge(self, user: ET.Element) -> tuple[str, bool] | None:
        """The clock signal and edge, if that is all this process acts on."""
        steps = [el for el in user.findall("sequential_statement_chain/el")
                 if el.get("kind") != "suspend_state_statement"]
        if user.get("kind") != "sensitized_process_statement" or len(steps) != 1 \
                or steps[0].get("kind") != "if_statement" or steps[0].find("else_clause") is not None:
            return None
        test = steps[0].find("condition")
        called = self.by_id.get(ref.get("ref")) if test is not None \
            and (ref := test.find("implementation")) is not None else None
        # Of `k.clk` it names the field alone, and other records have it too.
        clock = test.find("parameter_association_chain/el/actual[@kind='simple_name']/named_entity") \
            if called is not None else None
        name = (called.get("identifier") or "").lower() if called is not None else ""
        # GHDL marks the files of the standard packages, or gives their path.
        unit = self.above.get(self.above.get(called)) if called is not None else None
        if clock is None or name not in _EDGES or unit is None \
                or (unit.get("identifier") or "").lower() not in ("std_logic_1164", "numeric_bit"):
            return None
        return clock.get("ref"), _EDGES[name]


def race(tree: ET.Element) -> str:
    """Name of a shared variable with a race, or "". `tree`: `ghdl --file-to-xml`."""
    found = _Tree(tree)
    for var in tree.iter():
        if var.get("shared_flag") != "true" or not var.get("id"):
            continue
        scope = found.path(var)
        kind = found.by_id.get((var.find("type").get("ref") or "") if var.find("type") is not None
                               else "")
        # A method may set the object wherever it is used.
        opaque = kind is not None and (kind.get("kind") or "").startswith("protected")
        users: dict[ET.Element, bool] = {}
        for user, sets in found.users(var.get("id")):
            users[user] = users.get(user, False) or sets or opaque
        # One in a package belongs to every instance of who uses it.
        package = any((el.get("kind") or "").startswith("package") for el in scope)
        for user, sets in users.items():
            repeated = package or any(el.get("kind") == "for_generate_statement" and el not in scope
                                      for el in found.path(user))
            if sets and repeated:
                return var.get("identifier")
            mine = found.edge(user)
            for other in users:
                theirs = found.edge(other)
                if sets and other is not user and not (
                        mine and theirs and mine[0] == theirs[0] and mine[1] != theirs[1]):
                    return var.get("identifier")
    return ""
