# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""What the proof may rely on in an elaborated SystemVerilog design.

slang drops some constructs from the netlist without an error (a `fork`, a
wait inside a statement, `$sformat`, an assertion's action block), and the
proof would then cover a different design. So this is an allowlist, checked on
slang's own AST dump: a construct that is not listed here, or a listed one
with a field or value not known to be handled, refuses the design. Add an
entry only together with a test that proves a right translation and refutes a
wrong one.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

# Symbols and expressions whose netlist matches simulation. Only the kind is
# checked; every child is visited.
_PLAIN = frozenset("""
    Root CompilationUnit Package Instance InstanceArray InstanceBody
    GenerateBlockArray StatementBlock Port InterfacePort Modport ModportPort
    NetType WildcardImport ExplicitImport EmptyMember TransparentMember Iterator
    FormalArgument
    NamedValue HierarchicalValue IntegerLiteral UnbasedUnsizedIntegerLiteral
    StringLiteral UnaryOp BinaryOp Concatenation Replication Conversion
    ElementSelect RangeSelect MemberAccess Inside ValueRange Streaming
    SimpleAssignmentPattern StructuredAssignmentPattern ReplicatedAssignmentPattern
    EmptyArgument LValueReference DataType
""".split())

# Constant or declaration only: slang evaluates them itself. A subroutine is
# checked where it is called; `final` runs after the last cycle.
_IGNORED = frozenset("""
    Parameter TypeParameter Genvar TypeAlias EnumType EnumValue ForwardingTypedef
    Property Sequence Subroutine
""".split())

# Kinds that change behaviour through a field: every field must be known.
_FIELDS = {kind: frozenset(["kind", *fields.split()]) for kind, fields in {
    "Assignment": "type constant left right op isNonBlocking timingControl",
    "Block": "blockKind block body",
    "Break": "",
    "Call": "type constant subroutine arguments",
    "Case": "condition check expr items defaultCase",
    "ConcurrentAssertion": "assertionKind propertySpec ifTrue ifFalse",
    "Conditional": "check conditions ifTrue ifFalse",
    "ConditionalOp": "type constant conditions left right",
    "Continue": "",
    "ContinuousAssign": "name addr assignment delay",
    "Empty": "",
    "ExpressionStatement": "expr",
    "ForLoop": "loopVars initializers stopExpr steps body",
    "ForeachLoop": "arrayRef loopDims body",
    "ImmediateAssertion": "assertionKind cond ifTrue ifFalse isDeferred isFinal",
    "List": "list",
    "Net": "name addr type netType initializer delay isImplicit",
    "PrimitiveInstance": "name addr primitiveType ports delay",
    "ProceduralBlock": "name addr procedureKind body",
    "Return": "expr",
    "Variable": "name addr type lifetime initializer flags",
    "VariableDeclaration": "symbol",
    "WhileLoop": "cond body",
}.items()}
_SUBROUTINE_FIELDS = frozenset("name kind addr members returnType defaultLifetime subroutineKind "
                               "body visibility arguments".split())

_VALUES = {
    ("Block", "blockKind"): {"Sequential"},
    ("Case", "check"): {"None", "Unique", "Unique0", "Priority"},
    ("Case", "condition"): {"Normal", "WildcardJustZ", "WildcardXOrZ", "Inside"},
    ("Conditional", "check"): {"None", "Unique", "Unique0", "Priority"},
    ("ImmediateAssertion", "assertionKind"): {"Assert", "Assume", "CoverProperty"},
    ("ConcurrentAssertion", "assertionKind"): {"Assert", "Assume", "CoverProperty",
                                               "CoverSequence", "Restrict"},
    ("Variable", "flags"): {"", "const", "compiler_generated", "const,compiler_generated"},
}
_BLOCK_NAMES = {"JoinAll": "fork ... join", "JoinAny": "fork ... join_any",
                "JoinNone": "fork ... join_none"}
_NETS = {"wire", "tri", "uwire"}
_GATES = {"and", "nand", "or", "nor", "xor", "xnor", "buf", "not"}

# Return a value, no side effect.
_FUNCTIONS = set("""
    $signed $unsigned $clog2 $bits $size $left $right $low $high $increment
    $dimensions $unpacked_dimensions $countones $onehot $onehot0
    $past
""".split())
# No effect on the design: dropping them is right as long as their arguments
# have none either.
_TASKS = set("""
    $display $displayb $displayh $displayo $write $writeb $writeh $writeo
    $strobe $monitor $info $warning $error $fatal $finish $stop
    $dumpfile $dumpvars $timeformat
""".split())
# Hints for implementation tools, which change nothing that is simulated.
_ATTRIBUTES = set("""
    keep keep_hierarchy dont_touch mark_debug async_reg preserve noprune altera_attribute
    ram_style rom_style ram_extract rom_extract ramstyle romstyle ram_decomp cascade_height
    fsm_encoding fsm_extract fsm_safe_state enum_encoding shreg_extract srl_style use_dsp use_dsp48
    multstyle max_fanout iob io_buffer_type clock_buffer_type direct_enable direct_reset
    extract_enable extract_reset register_balancing equivalent_register_removal
    syn_keep syn_preserve syn_noprune syn_ramstyle syn_romstyle syn_encoding syn_maxfan
    syn_multstyle syn_srlstyle syn_hier full_case parallel_case
    x_interface_info x_interface_parameter x_interface_mode
""".split())
_INCREMENTS = {"Preincrement", "Predecrement", "Postincrement", "Postdecrement"}
_TWO_STATE = re.compile(r"(?:bit|byte|shortint|int|longint)\b")
_SHORT_CIRCUIT = {"LogicalAnd", "LogicalOr", "LogicalImplication"}


class Unsupported(Exception):
    """A construct the netlist is not known to represent."""


class BadDump(Exception):
    """The design has errors, or the dump is not in a form this module knows."""


def split_dump(out: str) -> tuple[dict | None, str]:
    """(AST, remaining log) of a `read_slang --dump-ast` run."""
    for m in re.finditer(r"(?m)^\{$", out):
        try:
            root, end = json.JSONDecoder().raw_decode(out, m.start())
        except ValueError:
            continue
        if isinstance(root, dict) and root.get("kind") == "Root":
            return root, out[:m.start()] + out[end:]
    return None, out


def _nodes(node):
    if isinstance(node, dict):
        yield node
        for val in node.values():
            yield from _nodes(val)
    elif isinstance(node, list):
        for val in node:
            yield from _nodes(val)


def _addr(ref: object) -> int | None:
    m = re.match(r"(\d+)(?: |$)", str(ref))
    return int(m.group(1)) if m else None


def without_indexes(name: str) -> str:
    """The tree does not say which index a generated block or a word has."""
    return re.sub(r"\[[^\]]*\]", "", name)


def _name(ref: object) -> str:
    return str(ref).split(" ", 1)[-1]


def _declared(node) -> set[int]:
    return {n.get("addr") for n in _nodes(node) if n.get("kind") in ("Variable", "FormalArgument")}


def _base(expr) -> dict | None:
    """The signal an assignment target names, without its selects."""
    while isinstance(expr, dict) and expr.get("kind") in ("ElementSelect", "RangeSelect",
                                                          "MemberAccess"):
        expr = expr.get("value")
    return expr if isinstance(expr, dict) and expr.get("kind") in (
        "NamedValue", "HierarchicalValue") else None


def _whole_signal(expr) -> int | None:
    """The signal this expression is, if it is one."""
    return _addr(expr.get("symbol")) if isinstance(expr, dict) \
        and expr.get("kind") == "NamedValue" else None


def _split_target(expr) -> tuple[list[tuple[int, bool]], list]:
    """(signals written, each with whether it is written whole; expressions read)."""
    if isinstance(expr, dict) and expr.get("kind") == "Concatenation":
        parts = [_split_target(op) for op in expr.get("operands", [])]
        return [w for ws, _ in parts for w in ws], [r for _, rs in parts for r in rs]
    if isinstance(expr, dict) and expr.get("kind") == "Conversion":
        return _split_target(expr.get("operand"))
    base = _base(expr)
    if base is None:
        # Not a form known here (a streaming target): whatever it names, in part.
        return [(_addr(n.get("symbol")), False) for n in _nodes(expr)
                if n.get("kind") in ("NamedValue", "HierarchicalValue")], []
    reads, at = [], expr
    while at is not base:
        reads += [at.get(k) for k in ("selector", "left", "right")]
        at = at["value"]
    return [(_addr(base.get("symbol")), expr is base)], reads


def _named(node):
    """Every signal read in an expression: (address, the expression reading it)."""
    if isinstance(node, list):
        for val in node:
            yield from _named(val)
    elif isinstance(node, dict) and node.get("constant") is None:
        if node.get("kind") == "Assignment":
            yield from _named([_split_target(node.get("left"))[1], node.get("right")])
        elif node.get("kind") == "Call":
            yield from _named(node.get("arguments"))
        elif _base(node) is not None:
            yield _addr(_base(node).get("symbol")), node
            yield from _named(_split_target(node)[1])
        else:
            yield from _named(list(node.values()))


def _path(expr) -> tuple[str, ...]:
    """The selects that lead from a signal to what is read of it."""
    out: list[str] = []
    while isinstance(expr, dict) and expr.get("kind") not in ("NamedValue", "HierarchicalValue"):
        at = [expr.get(k) for k in ("selector", "left", "right", "member") if k in expr]
        if expr.get("selectionKind", "Simple") != "Simple":
            at.append(expr["selectionKind"])        # [2 +: 1] is not [2:1]
        out.insert(0, " ".join(str(v if (v := _literal(a.get("constant"))) is not None
                                   else json.dumps(a, sort_keys=True)) if isinstance(a, dict)
                               else str(a) for a in at))
        expr = expr.get("value")
    return tuple(out)


def _parts(node) -> set[tuple[int | None, tuple[str, ...]]]:
    """Every signal read, with which part of it."""
    return {(addr, _path(expr)) for addr, expr in _named(node)}


def _not_in(parts: set, seen: set) -> set[int]:
    """Signals with a part that `seen` does not hold, whole or as that part."""
    return {addr for addr, path in parts
            if not any((addr, path[:k]) in seen for k in range(len(path) + 1))}


def _reads(node) -> set[int]:
    return {addr for addr, _ in _named(node)}


def _written(node) -> set[int]:
    out = set()
    for n in _nodes(node):
        if n.get("kind") == "Assignment":
            out |= {addr for addr, _ in _split_target(n.get("left"))[0]}
        elif n.get("kind") == "UnaryOp" and n.get("op") in _INCREMENTS:
            out |= {addr for addr, _ in _split_target(n.get("operand"))[0]}
    return out


def _starts_from(sub: dict, addr: int | None) -> bool:
    """Whether the initialiser of a variable in this subroutine reads `addr`."""
    return any(addr in _reads(n.get("initializer"))
               for n in _nodes([sub.get("members"), sub.get("body")]) if n.get("kind") == "Variable")


def _statements(node) -> list:
    """The statements of a block, in order."""
    while isinstance(node, dict) and node.get("kind") == "Block":
        node = node.get("body")
    if isinstance(node, dict) and node.get("kind") == "List":
        return [s for part in node.get("list", []) for s in _statements(part)]
    return [node] if node else []


def _set_first(body, addr) -> bool:
    """Whether a function always sets this variable whole before it reads it."""
    for stmt in _statements(body):
        if stmt.get("kind") == "VariableDeclaration" \
                or not any(_addr(n.get("symbol")) == addr for n in _nodes(stmt)):
            continue
        first = (stmt.get("initializers") or [None])[0] if stmt.get("kind") == "ForLoop" \
            else stmt.get("expr") if stmt.get("kind") == "ExpressionStatement" else None
        return (isinstance(first, dict) and first.get("kind") == "Assignment"
                and not first.get("op")         # `t += x` reads t
                and (addr, True) in _split_target(first.get("left"))[0]
                and addr not in _reads(first))
    return True


class _ReadUnset(Exception):
    """The variable is read, or the function left, before it is set."""


def _covers(case: dict) -> bool:
    """Whether the items of a `case` name every value of its selector."""
    expr = case.get("expr", {})
    while expr.get("kind") == "Conversion":
        expr = expr.get("operand", {})
    size = re.fullmatch(r"(?:logic|reg|bit)(?:\[(\d+):0\])?", str(expr.get("type")))
    if case.get("condition") != "Normal" or not size or int(size.group(1) or 0) > 11:
        return False
    values = {_literal(e.get("constant")) for i in case.get("items", ())
              for e in i.get("expressions", ())}
    return set(range(2 << int(size.group(1) or 0))) <= values


def _set_after(node, addr: int, done: bool | None = False) -> bool | None:
    """Whether a variable is set whole after this code: always (True), not
    always (False); None if the code always returns. `done`: before it."""
    if isinstance(node, list):
        for stmt in node:
            done = _set_after(stmt, addr, done)
            if done is None:
                break
        return done
    if not isinstance(node, dict):
        return done
    kind = node.get("kind")
    if kind in ("Block", "List"):
        return _set_after(node.get("body", node.get("list")), addr, done)
    if kind == "ForLoop":       # the rest of it may not run at all
        for first in node.get("initializers") or []:
            done = _set_after({"kind": "ExpressionStatement", "expr": first}, addr, done)
        node = {key: val for key, val in node.items() if key != "initializers"}
    branches = None
    if kind == "Conditional":
        head, branches = node.get("conditions"), [node.get("ifTrue"), node.get("ifFalse")]
    elif kind == "Case":
        items = node.get("items", [])
        head = [node.get("expr"), [i.get("expressions") for i in items]]
        branches = [i.get("stmt") for i in items]
        if node.get("defaultCase") or not _covers(node):
            branches.append(node.get("defaultCase"))
    else:
        head = node
    # `x += y` reads x, though the dump does not name it on the right.
    updated = {a for n in _nodes(head) if n.get("op") and (
        n.get("kind") == "Assignment" or n["op"] in _INCREMENTS)
        for a, _ in _split_target(n.get("left", n.get("operand")))[0]}
    if not done and (addr in _reads(head) | updated or (
            kind == "Return" and not node.get("expr"))):
        raise _ReadUnset
    if kind == "Return":
        return None
    if branches is not None:
        ends = {_set_after(b, addr, done) for b in branches} - {None}
        return all(ends) if ends else None
    expr = node.get("expr")
    return done or (kind == "ExpressionStatement" and isinstance(expr, dict)
                    and expr.get("kind") == "Assignment"
                    and (addr, True) in _split_target(expr.get("left"))[0])


def _may_be_unset(node, addr: int, at_end: bool) -> bool:
    """Whether this code may read a variable before it is set whole or, if
    `at_end`, be left without having set it."""
    try:
        return _set_after(node, addr) is False and at_end
    except _ReadUnset:
        return True


def unset_locals(root) -> set[int]:
    """Automatic variables, results and output arguments that may be used before
    they have a value."""
    out = set()
    declared = {n["addr"]: n for n in _nodes(root) if n.get("kind") == "Variable" and "addr" in n}
    for n in _nodes(root):
        if n.get("kind") in ("Block", "List", "ProceduralBlock", "Subroutine"):
            scope = n if n["kind"] in ("Block", "List") else n.get("body")
            for stmt in _statements(scope):
                addr = _addr(stmt.get("symbol")) if stmt.get("kind") == "VariableDeclaration" else None
                var = declared.get(addr, {})
                if var.get("lifetime") == "Automatic" and var.get("initializer") is None \
                        and _may_be_unset(scope, addr, False):
                    out.add(addr)
        if n.get("kind") == "Subroutine":
            results = [v["addr"] for v in _nodes(n.get("members")) if "addr" in v and (
                v.get("kind") == "Variable" and v.get("name") == n.get("name"))]
            results += [a["addr"] for a in n.get("arguments") or () if a.get("direction") == "Out"]
            out |= {a for a in results if _may_be_unset(n.get("body"), a, True)}
    return out


def type_names(nodes) -> dict[int, object]:
    """Address -> what a named type or enum stands for."""
    return {n["addr"]: n.get("target", n.get("baseType")) for n in nodes
            if n.get("kind") in ("TypeAlias", "EnumType") and "addr" in n}


def type_text(typ: object, names: dict[int, object]) -> str:
    """A type as slang writes it, without the names given to it."""
    for _ in range(20):
        target = names.get(_addr(typ)) if not isinstance(typ, dict) else \
            typ.get("target", typ.get("baseType"))
        if target is None:
            break
        typ = target
    return str(typ)


_WIDTHS = {"logic": 1, "reg": 1, "bit": 1, "byte": 8, "shortint": 16, "int": 32, "integer": 32,
           "longint": 64, "time": 64}


def type_bits(text: str) -> int | None:
    """The width of a type of plain vectors, as slang writes it; None if it is another."""
    m = re.fullmatch(r"(\w+)(?: (?:un)?signed)?((?:\$?\[-?\d+:-?\d+\])*)", text.strip())
    if not m or m[1] not in _WIDTHS:
        return None
    bits = _WIDTHS[m[1]]
    for high, low in re.findall(r"\[(-?\d+):(-?\d+)\]", m[2]):
        bits *= abs(int(high) - int(low)) + 1
    return bits


def is_two_state(text: str) -> bool:
    return bool(re.search(r"\b(?:bit|byte|shortint|int|longint)\b", text)) \
        and not re.search(r"\b(?:logic|reg|integer|time|wire)\b", text)


@dataclass(frozen=True)
class CombBlock:
    """What a combinational block sets, by name (see sv_feedback)."""

    names: frozenset[str]
    settled: frozenset[str]         # of these, never set after they are read


def set_later(body: list[tuple]) -> set[str]:
    """The names that the body sets with `<=`; a list of races.Statement."""
    return {rest[0] for what, *rest in body if what == "set" and not rest[2]}.union(
        *(set_later(arm) for what, *rest in body if what == "either" for arm in rest[0]))


@dataclass
class Writes:
    """What the blocks set (see races). Signals are known by address."""

    paths: dict[str, set[int]] = field(default_factory=dict)    # u.g.q, without indexes
    exact: dict[str, set[int]] = field(default_factory=dict)    # u.g[2].q
    names: dict[str, set[int]] = field(default_factory=dict)
    # signal -> clocked blocks that set it -> the bits, if known
    blocks: dict[int, dict[int, set[int] | None]] = field(default_factory=dict)
    at_once: set[int] = field(default_factory=set)              # set with `=` by one of these
    bodies: list[list[tuple]] = field(default_factory=list)     # of all blocks, see races.Statement
    delayed: set[str] = field(default_factory=set)      # set after a delay, or see races.Source
    instances: set[str] = field(default_factory=set)    # u.v, without indexes
    inputs: set[str] = field(default_factory=set)       # u.v.port, of instances only
    outputs: set[str] = field(default_factory=set)
    peeked: set[int] = field(default_factory=set)       # read as `u.q`
    # name -> the delays of the `<=` that set it, "" for none
    delays: dict[str, set[str]] = field(default_factory=dict)


class _Checker:
    def __init__(self, root: dict):
        self.subs = {n["addr"]: n for n in _nodes(root)
                     if n.get("kind") == "Subroutine" and "addr" in n}
        self.checked: set[tuple[int, bool]] = set()
        self.aliases = {n["addr"]: n.get("target") for n in _nodes(root)
                        if n.get("kind") == "TypeAlias" and "addr" in n}
        # A type written as a parameter refers to it by name; its address is
        # that of an alias the dump does not show.
        self.type_params: dict[str, list] = {}
        for n in _nodes(root):
            if n.get("kind") == "TypeParameter":
                self.type_params.setdefault(n.get("name"), []).append(n.get("type"))
        self.variables = {n["addr"]: n for n in _nodes(root)
                          if n.get("kind") == "Variable" and "addr" in n}
        self.args = {n["addr"]: n for n in _nodes(root)
                     if n.get("kind") == "FormalArgument" and "addr" in n}
        self.signals = self.variables | {n["addr"]: n for n in _nodes(root)
                                         if n.get("kind") == "Net" and "addr" in n}
        # A modport names a signal of its interface a second time.
        self.same = {n["addr"]: _addr(n.get("internalSymbol",
                                            (n.get("explicitConnection") or {}).get("symbol")))
                     for n in _nodes(root) if n.get("kind") == "ModportPort" and "addr" in n}
        self.writers = self._count_writers(root)
        self.types = type_names(_nodes(root))
        self.preset = {a for n in _nodes(root) if n.get("procedureKind") == "Initial"
                       for a in self.sets(n)}
        self.initial = False        # inside code that sets power-on values
        self.impure: dict[int, bool] = {}
        self.where = "the design"

    def refuse(self, what: str):
        raise Unsupported(f"{what} in {self.where}")

    def _count_writers(self, root) -> dict[int | None, int]:
        """How many blocks, assignments and ports drive each signal after start-up."""
        count: dict[int | None, int] = {}
        for n in _nodes(root):
            kind, sets = n.get("kind"), set()
            if kind in ("ContinuousAssign", "PrimitiveInstance") or (
                    kind == "ProceduralBlock"
                    and n.get("procedureKind") not in ("Initial", "Final")):
                sets = self.sets(n)
            elif kind == "Instance":
                sets = self.sets(n.get("connections"))
            elif kind == "Port" and n.get("direction") != "Out":
                sets = {_addr(n.get("internalSymbol"))}
            for addr in sets:
                count[addr] = count.get(addr, 0) + 1
        return count

    def sets(self, node) -> set[int]:
        """Signals this code sets, also through the subroutines it calls."""
        code = self._with_locals(node)
        return {self.same.get(a, a) for a in _written(code) | self.outside(code, _written)}

    def _changing(self, addrs) -> set[int]:
        """Of these, the signals that can change after start-up."""
        return {a for a in (self.same.get(b, b) for b in addrs) if a in self.signals
                and (self.signals[a].get("kind") == "Net" or self.writers.get(a))}

    def _starts_known(self, addr: int) -> bool:
        """Whether this signal may have its first value before any block runs."""
        var = self.signals[addr]
        return var.get("initializer") is not None and var.get("kind") == "Variable" \
            or addr in self.preset or is_two_state(type_text(var.get("type"), self.types))

    def _wakes_at_start(self, addrs) -> None:
        """Refuse a list on which nothing need happen at time 0: simulation then
        leaves the outputs x, though the netlist computes them."""
        if all(self._starts_known(a) for a in addrs):
            self.refuse("a combinational `always` that waits only for signals with a start value, "
                        "so it may not run before one of them changes (use `always_comb`)")

    # --- side effects -------------------------------------------------------
    def _targets(self, expr) -> list[int | None]:
        """Symbols an assignment target writes; None when not recognised."""
        kind = expr.get("kind") if isinstance(expr, dict) else None
        if kind == "NamedValue":
            return [_addr(expr.get("symbol"))]
        if kind in ("ElementSelect", "RangeSelect", "MemberAccess"):
            return self._targets(expr.get("value"))
        if kind == "Conversion":
            return self._targets(expr.get("operand"))
        if kind == "Concatenation":
            return [t for op in expr.get("operands", []) for t in self._targets(op)]
        return [None]

    def _sub_impure(self, addr: int | None) -> bool:
        """Whether calling this subroutine can change anything outside it."""
        if addr not in self.subs:
            return True
        if addr not in self.impure:
            self.impure[addr] = True        # recursion: assume the worst
            sub = self.subs[addr]
            own = {n.get("addr") for n in _nodes(sub)
                   if n.get("kind") == "FormalArgument"
                   or (n.get("kind") == "Variable"
                       and (n.get("lifetime") == "Automatic" or n.get("name") == sub["name"]
                            or self._forgets(sub, n)))}
            self.impure[addr] = any(
                (n.get("kind") == "Assignment"
                 and any(t not in own for t in self._targets(n.get("left"))))
                or (n.get("kind") == "UnaryOp" and n.get("op") in _INCREMENTS
                    and any(t not in own for t in self._targets(n.get("operand"))))
                or self._call_impure(n)
                for n in _nodes(self._with_locals(sub.get("body"))))
        return self.impure[addr]

    @staticmethod
    def _forgets(sub: dict, var: dict) -> bool:
        """Whether no call can see what an earlier one left in this static variable."""
        try:
            return var.get("initializer") is None and not _starts_from(sub, var.get("addr")) \
                and _set_after(sub.get("body"), var.get("addr")) is not False
        except _ReadUnset:
            return False

    @staticmethod
    def _maybe_unset(body, addr: int | None) -> bool:
        """Whether this code may read a signal it has not set yet."""
        try:
            return not _set_after(body, addr)
        except _ReadUnset:
            return True

    def asserted_early(self, body) -> None:
        """Refuse an assertion that sees a signal as it was before this
        combinational block sets it; the netlist checks a later value."""
        accesses = list(self._in_order(body))
        accesses += [(ref, "set") for ref, what in accesses if what == "set late"]
        asserted = set()
        for ref, what in accesses:
            addr = self.same.get(ref, ref)
            var = self.signals.get(addr, self.args.get(addr, {}))
            if what == "asserted":
                asserted.add(addr)
            elif what.startswith("set") and addr in asserted \
                    and var.get("lifetime") != "Automatic" and self._maybe_unset(body, ref):
                self.refuse(f"an assertion that reads '{var.get('name')}' before the same "
                            "block sets it")

    def _call_impure(self, node: dict) -> bool:
        if node.get("kind") != "Call":
            return False
        name = str(node.get("subroutine"))
        return name not in _FUNCTIONS and name not in _TASKS and self._sub_impure(_addr(name))

    def no_effects(self, node, what: str) -> None:
        """Refuse `node` if evaluating it changes a signal."""
        for n in _nodes(node):
            if (n.get("kind") == "Assignment"
                    or (n.get("kind") == "UnaryOp" and n.get("op") in _INCREMENTS)
                    or self._call_impure(n)):
                self.refuse(f"an assignment or side effect inside {what}")
            if n.get("kind") in ("Return", "Break", "Continue", "Timed", "Wait"):
                self.refuse(f"control flow inside {what}")

    # --- power-on values ----------------------------------------------------
    # Newer slang runs every matching arm of a `case`, not the first, and takes
    # an `if` or `while` whose condition is x. Simulation does neither.
    def at_start(self, node) -> None:
        """Visit code that runs once, before the first clock."""
        outer, self.initial = self.initial, True
        self.visit(node)
        self.initial = outer

    def known(self, node) -> None:
        """Refuse a condition that might be x."""
        if isinstance(node, list):
            for val in node:
                self.known(val)
            return
        if not isinstance(node, dict):
            return
        kind, const = node.get("kind"), node.get("constant")
        if const is not None:
            if re.search(r"[xz?]", str(const), re.IGNORECASE):
                self.refuse("a condition that is x in an initial block")
            return
        if kind in ("NamedValue", "HierarchicalValue", "ElementSelect", "RangeSelect",
                    "MemberAccess"):
            if _TWO_STATE.match(_name(node.get("type")) if re.match(r"\d+ ", str(node.get("type")))
                                else str(node.get("type"))):
                return
        elif kind in ("BinaryOp", "UnaryOp", "Conversion", None) \
                and node.get("op") not in ("Divide", "Mod", "Power"):
            self.known(list(node.values()))
            return
        self.refuse("a condition that could be x (not of a 2-state type such as `int`) "
                    "in an initial block")

    def on_Case(self, node, clocked):
        if self.initial:
            self.refuse("a `case` in an initial block or initialiser")
        # slang evaluates every item, simulation stops at the first match.
        self.no_effects([i.get("expressions") for i in node.get("items", ())], "a `case` item")
        self.children(node, clocked)

    def on_Conditional(self, node, clocked):
        if self.initial:
            self.known(node.get("conditions"))
        self.children(node, clocked)

    def on_WhileLoop(self, node, clocked):
        if self.initial:
            self.known(node.get("cond"))
        self.children(node, clocked)

    # --- modules without contents ---------------------------------------------
    def not_a_stub(self, body) -> None:
        """Refuse a module that only declares ports: its outputs are x, and x
        agrees with whatever the other side does there."""
        members = body.get("members", []) if isinstance(body, dict) else []
        outs = {_addr(m.get("internalSymbol")) for m in members
                if m.get("kind") == "Port" and m.get("direction") != "In"}
        if outs and all(m.get("kind") in ("Port", "Parameter", "TypeParameter")
                        or (m.get("kind") in ("Net", "Variable") and m.get("initializer") is None)
                        for m in members):
            self.refuse("a module without contents (black box)")

    # --- types --------------------------------------------------------------
    def _unpacked_struct(self, typ: object, seen: frozenset = frozenset()) -> bool:
        text = str(typ)
        if text in seen:
            return False
        seen |= {text}
        addr = _addr(text)
        if addr in self.aliases:
            return self._unpacked_struct(self.aliases[addr], seen)
        if addr is not None:
            name = re.match(r"[\w$]*", _name(text).rpartition(".")[2]).group(0).rstrip("$")
            return any(self._unpacked_struct(t, seen) for t in self.type_params.get(name, []))
        return bool(re.match(r"(?:struct|union)\b(?! packed)", text))

    def on_Variable(self, node, clocked):
        if self._unpacked_struct(node.get("type")) and node.get("initializer") is None:
            # Members may have default values. The netlist loses them, and the
            # dump does not even show them.
            self.refuse(f"the unpacked struct or union '{node.get('name')}' without an "
                        "initialiser (default values of its members would be lost; "
                        "`struct packed` is fine)")
        if node.get("lifetime") == "Static":
            self.at_start(node.get("initializer"))
            self.children(node, clocked, ("initializer",))
        else:
            self.children(node, clocked)

    # --- functions slang evaluates itself -------------------------------------
    def keeps_state(self, addr: int | None, seen: frozenset = frozenset()) -> bool:
        """Whether a call can see what an earlier call left in a static variable."""
        sub = self.subs.get(addr)
        if sub is None or addr in seen:
            return sub is None
        body = sub.get("body")
        return any(n.get("kind") == "Variable" and n.get("lifetime") == "Static"
                   and (n.get("initializer") is not None or _starts_from(sub, n.get("addr"))
                        or not _set_first(body, n.get("addr")))
                   for n in _nodes([sub.get("members"), body])) or any(
            self.keeps_state(_addr(n.get("subroutine")), seen | {addr})
            for n in _nodes(self._with_locals(body))
            if n.get("kind") == "Call" and str(n.get("subroutine")) not in _FUNCTIONS | _TASKS)

    def _keeps_result(self, addr: int | None) -> bool:
        """Whether a static function may return what an earlier call returned.
        slang starts every call with a new result, 0 for a 2-state type."""
        sub = self.subs.get(addr, {})
        if sub.get("defaultLifetime") != "Static":
            return False
        try:
            return any(_starts_from(sub, n["addr"])
                       or _set_after(sub.get("body"), n["addr"]) is False
                       for n in _nodes(sub.get("members"))
                       if n.get("kind") == "Variable" and "addr" in n
                       and "compiler_generated" in str(n.get("flags")))
        except _ReadUnset:
            return True

    def _calls_itself(self, addr: int) -> bool:
        """Whether a static subroutine can be entered again before it is done:
        both calls then share its arguments, slang gives each its own."""
        if self.subs[addr].get("defaultLifetime") != "Static":
            return False
        seen, todo = set(), [addr]
        while todo:
            for n in _nodes(self._with_locals(self.subs[todo.pop()].get("body"))):
                called = _addr(n.get("subroutine")) if n.get("kind") == "Call" else None
                if called == addr:
                    return True
                if called in self.subs and called not in seen:
                    seen.add(called)
                    todo.append(called)
        return False

    # --- when simulation runs a combinational block ---------------------------
    def outside(self, node, what, only: str = "", seen: frozenset = frozenset()) -> set[int]:
        """`what` (_reads or _written) of the subroutines called in `node`, as
        far as it concerns signals declared outside them. `only`: the kind of
        subroutine to follow from `node` itself."""
        out: set = set()
        for call in _nodes(node):
            addr = _addr(call.get("subroutine")) if call.get("kind") == "Call" else None
            if addr in self.subs and addr not in seen:
                sub = self.subs[addr]
                if only and sub.get("subroutineKind") != only:
                    continue
                local, body = _declared(sub), self._with_locals(sub.get("body"))
                out |= {r for r in what(body)
                        if (r[0] if isinstance(r, tuple) else r) not in local}
                out |= self.outside(body, what, "", seen | {addr})
        return out

    def _with_locals(self, stmt) -> list:
        """A statement and the initialisers it runs, which the dump keeps elsewhere."""
        return [stmt, [self._starts(n) for n in _nodes(stmt)
                       if n.get("kind") == "VariableDeclaration"]]

    def _starts(self, declaration: dict) -> dict | None:
        """The initialiser that runs here; that of a static variable runs at start-up."""
        var = self.variables.get(_addr(declaration.get("symbol")), {})
        return var.get("initializer") if var.get("lifetime") == "Automatic" else None

    def _own(self, block) -> set[int]:
        """Signals only this block sets. It never waits for them; whether it
        reads them too early shows in the netlist (see sv_feedback)."""
        return {a for a in self.sets(block) if self.writers.get(a) == 1}

    def wakes_up(self, timing: dict, stmt) -> None:
        """Refuse a list that lacks a signal the block reads: simulation keeps
        the old result when that signal changes, the netlist does not."""
        code = self._with_locals(stmt)
        own = self._own(stmt)
        if timing.get("kind") == "ImplicitEvent":
            live = self._live(code)
            missing = self._unseen(self.outside(live, _parts), _parts(live)) - own
            if not self._changing(_reads(live)) - own:
                self.refuse("an `always @*` that reads no signal, so it never runs")
            self._wakes_at_start(self._changing(_reads(live)) - own)
        else:
            listed = [ev["expr"] for ev in timing.get("events", [timing])]
            if not self._changing(_reads(listed)):
                self.refuse("an `always` whose sensitivity list never changes, so it never runs")
            self._wakes_at_start(self._changing(_reads(listed)))
            whole = {self.same.get(a, a) for a in (
                _addr(ex.get("symbol")) for ex in listed
                if ex.get("kind") in ("NamedValue", "HierarchicalValue"))}
            missing = (self._changing(self.outside(code, _reads)) - whole - own) | {
                a for a, expr in _named(code)
                if self._changing([a]) - whole - own and not self._within(expr, listed)}
        if missing:
            self.refuse("a combinational `always` whose sensitivity list lacks a signal it reads")

    def _unseen(self, hidden: set, seen: set) -> set[int]:
        """Of the parts of signals in `hidden`, the signals not covered by `seen`."""
        def real(parts):
            return {(self.same.get(a, a), path) for a, path in parts}
        return self._changing(_not_in(real(hidden), real(seen)))

    def _live(self, node):
        """This code without the branches that a constant condition rules out,
        which simulators may drop before they look for what to wait for."""
        if isinstance(node, list):
            return [self._live(val) for val in node]
        if not isinstance(node, dict):
            return node
        arms = {"Conditional": ("ifTrue", "ifFalse"), "ConditionalOp": ("left", "right")}
        if node.get("kind") in arms and len(node.get("conditions", ())) == 1:
            value = _literal(node["conditions"][0].get("expr", {}).get("constant"))
            if isinstance(value, int):
                return self._live(node.get(arms[node["kind"]][0 if value else 1]))
        if node.get("kind") == "Case" and node.get("expr", {}).get("constant") is not None:
            value = _literal(node["expr"]["constant"])
            for item in node.get("items", ()):
                items = [e.get("constant") for e in item.get("expressions", ())]
                if value in {_literal(c) for c in items}:
                    return self._live(item.get("stmt"))
                if None in items:       # only simulation knows whether it matches
                    break
            else:
                return self._live(node.get("defaultCase"))
        return {key: self._live(val) for key, val in node.items()}

    @staticmethod
    def _within(expr, listed: list) -> bool:
        """Whether a listed element or field is what is read, or holds it."""
        while isinstance(expr, dict):
            if expr in listed:
                return True
            expr = expr.get("value")
        return False

    def updates(self, node, where: str) -> None:
        """Refuse a function that reads a signal it is not given, called where
        only a change of its arguments evaluates it again."""
        node = self._live(node)
        if self._unseen(self.outside(node, _parts), _parts(node)):
            self.refuse(f"a function that reads a signal which is not an argument, called in "
                        f"{where}")

    def _in_order(self, node, seen: frozenset = frozenset()):
        """(address, "read", "asserted", "set" or "set late") for every access, in order."""
        if isinstance(node, list):
            for val in node:
                yield from self._in_order(val, seen)
        if not isinstance(node, dict):
            return
        kind = node.get("kind")
        if kind in ("ForLoop", "ForeachLoop", "WhileLoop"):
            once = [e for val in node.values() for e in self._in_order(val, seen)]
            yield from once + once
        elif kind == "ImmediateAssertion":
            for val in node.values():
                for addr, what in self._in_order(val, seen):
                    yield addr, "asserted" if what == "read" else what
        elif kind == "Assignment" or (kind == "UnaryOp" and node.get("op") in _INCREMENTS):
            target = node.get("left", node.get("operand"))
            sets, reads = _split_target(target)
            yield from self._in_order([reads, node.get("right")], seen)
            for addr, _ in sets:
                if kind == "UnaryOp" or node.get("op"):
                    yield addr, "read"
                yield addr, "set late" if node.get("isNonBlocking") else "set"
        elif _base(node) is not None:
            yield _addr(_base(node).get("symbol")), "read"
            yield from self._in_order(_split_target(node)[1], seen)
        elif kind == "VariableDeclaration":
            yield from self._in_order(self._starts(node), seen)
        elif kind == "Call":
            # What an output argument is connected to is set after the body ran.
            args = node.get("arguments") or []
            outs = [a for a in args if isinstance(a, dict) and a.get("kind") == "Assignment"]
            yield from self._in_order([a for a in args if a not in outs], seen)
            addr = _addr(node.get("subroutine"))
            if addr in self.subs and addr not in seen:
                yield from self._in_order(self.subs[addr].get("body"), seen | {addr})
            yield from self._in_order(outs, seen)
        else:
            yield from self._in_order(list(node.values()), seen)

    def _fresh(self, node, seen: frozenset = frozenset()) -> set[int]:
        """Static variables of the called functions that every call sets first."""
        out: set[int] = set()
        for call in _nodes(node):
            addr = _addr(call.get("subroutine")) if call.get("kind") == "Call" else None
            if addr in self.subs and addr not in seen:
                sub = self.subs[addr]
                out |= {n["addr"] for n in _nodes([sub.get("members"), sub.get("body")])
                        if n.get("kind") == "Variable" and "addr" in n and self._forgets(sub, n)}
                out |= self._fresh(self._with_locals(sub.get("body")), seen | {addr})
        return out

    def lost_initials(self, root) -> set[str]:
        """Names of the variables set in `always_comb` that do not start at 0.
        slang drops the start value there, and a latch then needs it."""
        sets = {a for n in _nodes(root) if n.get("procedureKind") == "AlwaysComb"
                for a in self.sets(n)}
        return {n.get("name") for a, n in self.variables.items()
                if a in sets and n.get("initializer") is not None
                and _literal(n["initializer"].get("constant")) != 0}

    def comb_blocks(self, root) -> list[CombBlock]:
        out = []
        for node in _nodes(root):
            kind, body = node.get("kind"), node.get("body")
            if kind == "ProceduralBlock" and (
                    node.get("procedureKind") in ("AlwaysComb", "AlwaysLatch")
                    or (node.get("procedureKind") == "Always" and isinstance(body, dict)
                        and body.get("kind") == "Timed" and not self.sensitivity(body["timing"]))):
                statics_only = False
            elif kind == "ContinuousAssign":
                # It may read what it sets (a carry chain), but not through a
                # variable that a function keeps between calls.
                body, statics_only = node.get("assignment"), True
            else:
                continue
            read, late, names = set(), set(), set()
            fresh = self._fresh(body)
            top = _written(body)
            accesses = list(self._in_order(body))
            # A non-blocking assignment takes effect when the block is done.
            accesses += [(ref, "set") for ref, what in accesses if what == "set late"]
            for ref, what in accesses:
                addr = self.same.get(ref, ref)
                var = self.signals.get(addr, self.args.get(addr, {}))
                if var.get("lifetime") == "Automatic" or addr in fresh or (statics_only and addr in top):
                    continue
                if what in ("read", "asserted"):
                    read.add(addr)
                    continue
                names.add(var.get("name"))
                if addr in read:
                    late.add(var.get("name"))
            if names:
                out.append(CombBlock(frozenset(names), frozenset(names - late)))
        return out

    def block_writes(self, root) -> Writes:
        out, automatic = Writes(), set()

        def name(node, path: tuple[str, ...]) -> None:
            if isinstance(node, list):
                for val in node:
                    name(val, path)
            if not isinstance(node, dict):
                return
            if node.get("kind") in ("Instance", "InstanceArray", "GenerateBlock",
                                    "GenerateBlockArray", "Subroutine") and node.get("name"):
                path = (*path, node["name"])
                if node["kind"] == "Instance":
                    out.instances.add(without_indexes(".".join(path[1:])))
            elif node.get("branchKind") == "LoopIteration" and path:
                # The one constant every iteration starts with is its genvar.
                index = next((n.get("value") for n in node.get("members") or ()
                              if n.get("kind") == "Parameter"), "")
                path = (*path[:-1], f"{path[-1]}[{index}]")
            elif node.get("kind") == "Port" and len(path) > 1:
                ways = {"In": out.inputs, "Out": out.outputs}
                ways.get(node.get("direction"), set()).add(without_indexes(".".join((*path[1:], str(node.get("name"))))))
            elif node.get("kind") in ("Variable", "FormalArgument") and "addr" in node:
                if node.get("lifetime") == "Automatic":
                    automatic.add(node["addr"])
                # The first name is that of the top module.
                exact = ".".join((*path[1:], str(node.get("name"))))
                out.exact.setdefault(exact, set()).add(node["addr"])
                full = without_indexes(exact)
                out.paths.setdefault(full, set()).add(node["addr"])
                out.names.setdefault(full.rpartition(".")[2], set()).add(node["addr"])
            for val in node.values():
                name(val, path)

        name(root, ())
        for at, node in enumerate(_nodes(root)):
            if node.get("kind") == "HierarchicalValue":
                out.peeked.add(_addr(node.get("symbol")))
            elif node.get("kind") == "Assignment" and node.get("isNonBlocking"):
                wait = json.dumps(node["timingControl"], sort_keys=True) if node.get("timingControl") else ""
                for n in _nodes(node.get("left")):
                    if n.get("kind") in ("NamedValue", "HierarchicalValue"):
                        out.delays.setdefault(str(n.get("symbol")).rpartition(" ")[2], set()).add(wait)
            if node.get("delay") and node.get("kind") in ("ContinuousAssign", "Net", "PrimitiveInstance"):
                out.delayed |= {str(node.get("name"))} | {
                    str(var) for part in ("assignment", "ports")
                    for what, var, *_ in self.statements(node.get(part)) if what == "set"}
            body = node.get("body")
            if node.get("kind") != "ProceduralBlock" or not isinstance(body, dict) \
                    or node.get("procedureKind") in ("Initial", "Final"):
                continue
            out.bodies.append(self.statements(body))
            if not any(n.get("edge") in ("PosEdge", "NegEdge", "BothEdges")
                       for n in _nodes(body.get("timing"))):
                out.delayed |= set_later(out.bodies[-1])
                continue
            bits = self._bits_set(body)
            for ref, what in self._in_order(body):
                addr = self.same.get(ref, ref)
                if what.startswith("set"):
                    out.blocks.setdefault(addr, {})[at] = bits.get(ref)
                    if what == "set":
                        out.at_once.add(addr)
        out.at_once -= automatic
        return out

    def _bits_set(self, body) -> dict[int, set[int] | None]:
        """Signal -> the bits this code sets by constant index; None if others too."""
        out: dict[int, set[int] | None] = dict.fromkeys(self.outside(body, _written))
        for n in _nodes(self._with_locals(body)):
            if n.get("kind") != "Assignment" and n.get("op") not in _INCREMENTS:
                continue
            target = n.get("left", n.get("operand"))
            bits, base = None, target.get("value") if isinstance(target, dict) else None
            if isinstance(base, dict) and base.get("kind") == "NamedValue" and re.fullmatch(
                    r"(?:logic|reg|bit)(?: signed)?\[\d+:0\]", str(base.get("type"))):
                ends = [target.get(k, {}).get("constant") for k in (
                    ("selector",) if target["kind"] == "ElementSelect" else ("left", "right"))]
                ends = [_literal(e) for e in ends]
                if all(isinstance(e, int) for e in ends) and \
                        target.get("selectionKind", "Simple") == "Simple":
                    bits = set(range(ends[-1], ends[0] + 1))
            for addr, _ in _split_target(target)[0]:
                old = out.get(addr, set())
                out[addr] = None if None in (bits, old) else bits | old
        return out

    def statements(self, node, seen: frozenset = frozenset()) -> list[tuple]:
        """What this code sets, by name, as a list of races.Statement."""
        def run(part) -> list[tuple]:
            return self.statements(part, seen)

        if isinstance(node, list):
            return [s for val in node for s in run(val)]
        if not isinstance(node, dict):
            return []
        kind = node.get("kind")
        if kind == "Conditional":
            return [*run(node.get("conditions")),
                    ("either", [run(node.get("ifTrue")), run(node.get("ifFalse"))])]
        if kind == "Case":
            arms = [run(i.get("stmt")) for i in node.get("items") or ()]
            return [*run(node.get("expr")), ("either", [*arms, run(node.get("defaultCase"))])]
        if kind == "Assignment" or (kind == "UnaryOp" and node.get("op") in _INCREMENTS):
            target, value = node.get("left", node.get("operand")), node.get("right")
            const = _literal(value.get("constant")) if isinstance(value, dict) else None
            out = run(value)
            for addr, whole in _split_target(target)[0]:
                var = self.signals.get(self.same.get(addr, addr), {})
                if var.get("lifetime") != "Automatic" and var and not (
                        whole and _whole_signal(value) == addr):
                    out.append(("set", var.get("name"), bool(const) if const in (0, 1) else None,
                                not node.get("isNonBlocking")))
            return out
        if kind == "Call":
            addr = _addr(node.get("subroutine"))
            body = self.statements(self.subs[addr].get("body"), seen | {addr}) \
                if addr in self.subs and addr not in seen else []
            return body + run(node.get("arguments"))
        out = run(list(node.values()))
        return out + out if kind in ("ForLoop", "ForeachLoop", "WhileLoop", "RepeatLoop",
                                     "DoWhileLoop") else out

    # --- walk ---------------------------------------------------------------
    def visit(self, node, clocked: bool = False) -> None:
        if isinstance(node, list):
            for val in node:
                where = self.where
                self.visit(val, clocked)
                self.where = where
            return
        if not isinstance(node, dict):
            return
        kind = node.get("kind")
        if kind in _IGNORED:
            return
        for attr in node.get("attributes") or ():
            if str(attr.get("name")).lower() not in _ATTRIBUTES:
                self.refuse(f"the attribute `{attr.get('name')}`")
        if "pattern" in node:
            self.refuse("pattern matching (`matches`)")
        if kind is None or kind in _PLAIN:
            if kind == "Instance":
                self.where = f"instance '{node.get('name')}'"
                self.not_a_stub(node.get("body"))
                for connection in node.get("connections") or ():    # each waits on its own
                    self.updates(connection, "a port connection")
            if kind == "Port" and "internalSymbol" not in node:
                # The dump does not say which signals `.i({p, q})` drives.
                self.refuse(f"the port '{node.get('name')}', which is not one whole signal")
            if kind == "ModportPort" and "internalSymbol" not in node and \
                    (node.get("explicitConnection") or {}).get("kind") != "NamedValue":
                self.refuse(f"the modport port '{node.get('name')}', which is not one whole signal")
            if kind == "UnaryOp" and node.get("op") in _INCREMENTS:
                self.no_effects(node.get("operand"), "the target of ++ or --")
            if kind == "Inside":
                self.no_effects(list(node.values()), "`inside`")
            if kind == "FormalArgument" and node.get("direction") not in ("In", "Out", "InOut"):
                # slang drops what the call reads and writes through it.
                self.refuse(f"the `ref` argument '{node.get('name')}'")
            if kind == "BinaryOp" and node.get("op") in _SHORT_CIRCUIT:
                # slang evaluates both operands, simulation may skip the second.
                self.no_effects(node.get("right"), "the right side of && or ||")
            self.children(node, clocked)
            return
        if kind == "GenerateBlock":
            if not node.get("isUninstantiated"):
                self.children(node, clocked)
            return
        if kind == "Timed":
            self.refuse("a delay or event control inside a statement")
        if kind not in _FIELDS:
            self.refuse(f"`{kind}`")
        extra = set(node) - _FIELDS[kind] - {"attributes"}
        if extra:
            self.refuse(f"`{kind}` with {', '.join(sorted(extra))}")
        for (known, key), values in _VALUES.items():
            if known == kind and node.get(key, "") not in values and key in node:
                val = str(node[key])
                self.refuse(f"`{_BLOCK_NAMES.get(val, f'{kind} {val}')}`")
        special = getattr(self, f"on_{kind}", None)
        if special:
            special(node, clocked)
        else:
            self.children(node, clocked)

    def children(self, node: dict, clocked: bool, skip: tuple[str, ...] = ()) -> None:
        for key, val in node.items():
            if key not in skip and key != "attributes":
                where = self.where
                self.visit(val, clocked)
                self.where = where

    def on_Net(self, node, clocked):
        net = node.get("netType")
        name = net.get("name") if isinstance(net, dict) else _name(net)
        if name not in _NETS:
            self.refuse(f"net type `{name}`")
        self.updates(node.get("initializer"), "a net declaration")
        self.children(node, clocked, ("delay", "netType"))      # delays: as read_verilog

    def on_ContinuousAssign(self, node, clocked):
        self.updates(node.get("assignment"), "an `assign`")
        self.children(node, clocked, ("delay",))

    def on_PrimitiveInstance(self, node, clocked):
        if _name(node.get("primitiveType")) not in _GATES:
            self.refuse(f"primitive `{_name(node.get('primitiveType'))}`")
        for port in node.get("ports") or ():
            self.updates(port, "a gate connection")
        self.children(node, clocked, ("delay",))

    def on_ProceduralBlock(self, node, _clocked):
        proc, body = node.get("procedureKind"), node.get("body")
        if proc == "Final":
            return
        inner = body
        while isinstance(inner, dict) and inner.get("kind") == "Block":
            inner = inner.get("body")
        if proc == "Always" and isinstance(inner, dict) \
                and inner.get("kind") == "ConcurrentAssertion":
            self.visit(body)        # a module-level `assert property`
        elif proc in ("Always", "AlwaysFF"):
            if not isinstance(body, dict) or body.get("kind") != "Timed" \
                    or set(body) != {"kind", "timing", "stmt"}:
                self.refuse("an `always` without an event control at its head")
            clocked = self.sensitivity(body["timing"])
            self.visit(body["stmt"], clocked)
            if not clocked:
                self.wakes_up(body["timing"], body["stmt"])
                self.asserted_early(body["stmt"])
        elif proc == "Initial":
            self.at_start(body)
        elif proc in ("AlwaysComb", "AlwaysLatch"):
            self.visit(body)
            self.asserted_early(body)
            code = self._live(self._with_locals(body))
            waits_on = _parts(code) | self.outside(code, _parts, "Function")
            if self._unseen(self.outside(code, _parts, "Task"), waits_on) - self._own(body):
                self.refuse(f"a task that reads a signal which is not an argument, called in "
                            f"`{'always_comb' if proc == 'AlwaysComb' else 'always_latch'}`")
        else:
            self.refuse(f"procedure `{proc}`")

    def sensitivity(self, timing: dict) -> bool:
        """Check an `always` head; True if it is clocked."""
        kind = timing.get("kind")
        if kind == "ImplicitEvent" and set(timing) == {"kind"}:
            return False
        if kind == "EventList" and set(timing) == {"kind", "events"}:
            return any([self.sensitivity(ev) for ev in timing["events"]])
        if kind == "SignalEvent" and set(timing) == {"kind", "expr", "edge"} \
                and timing["edge"] in ("None", "PosEdge", "NegEdge"):
            self.visit(timing["expr"])
            self.updates(timing["expr"], "an event control")
            return timing["edge"] != "None"
        self.refuse(f"`always` with event control `{kind}`"
                    + (" and iff" if "iff" in timing else ""))

    def on_Assignment(self, node, clocked):
        timing = node.get("timingControl")
        if timing is not None and not (clocked and node.get("isNonBlocking")
                                       and timing.get("kind") == "Delay"):
            # `q <= #1 d` in a clocked block only models clock-to-output.
            self.refuse("a delay or event control inside an assignment")
        if any(n.get("kind") == "Streaming" and n.get("sliceSize") not in (0, 1)
               for n in _nodes(node.get("left"))):
            self.refuse("an assignment to a streaming concatenation with slices")
        left, right = node.get("left"), node.get("right")
        if isinstance(left, dict) and left.get("kind") == "Streaming":
            # The language takes the leftmost bits of a wider value, slang the rightmost.
            widths = self.stream_bits(left), self.stream_bits(right)
            streams = left.get("streams") or []
            same = len(streams) == 1 and isinstance(right, dict) and right.get("type") not in (None, "void") \
                and streams[0].get("operand", {}).get("type") == right["type"]
            if not same and (None in widths or widths[0] != widths[1]):
                self.refuse("an assignment to a streaming concatenation from a value of "
                            + ("another width" if None not in widths else "a width not known here"))
        if node.get("op"):
            # slang evaluates the index twice: to read, and to write.
            self.no_effects(node.get("left"), "the target of a compound assignment")
        self.children(node, clocked, ("timingControl",))

    def stream_bits(self, node) -> int | None:
        """How many bits an expression has, also a streaming concatenation; None: not known."""
        if not isinstance(node, dict):
            return None
        if node.get("kind") == "Streaming":
            parts = [None if s.get("with") else self.stream_bits(s.get("operand"))
                     for s in node.get("streams") or ()]
            return None if None in parts else sum(parts)
        return type_bits(type_text(node.get("type"), self.types))

    def on_ConditionalOp(self, node, clocked):
        for side in ("left", "right"):
            self.no_effects(node.get(side), "a branch of ?:")
        if self.initial and node.get("constant") is None:
            self.known(node.get("conditions"))
        self.children(node, clocked)

    def on_ImmediateAssertion(self, node, clocked):
        self.no_effects(node, "an assertion")
        self.children(node, clocked)

    def on_ConcurrentAssertion(self, node, clocked):
        self.no_effects(node, "an assertion")
        self.children(node, clocked, ("propertySpec",))

    def on_Call(self, node, clocked):
        name = str(node.get("subroutine"))
        if name in _TASKS:
            self.no_effects(node.get("arguments"), f"a {name} argument")
        elif name not in _FUNCTIONS:
            addr = _addr(name)
            if addr not in self.subs:
                self.refuse(f"a call to `{_name(name)}`")
            # slang evaluates a constant call itself, once, with no state.
            if node.get("constant") is not None and self.keeps_state(addr):
                self.refuse(f"a constant call of '{self.subs[addr].get('name')}', which keeps a "
                            "static variable between calls (declare it `automatic`)")
            if self._calls_itself(addr):
                self.refuse(f"the recursive function '{self.subs[addr].get('name')}' "
                            "(declare it `automatic`)")
            if self._keeps_result(addr):
                self.refuse(f"the function '{self.subs[addr].get('name')}', whose result is not "
                            "always set (declare it `automatic`)")
            initial = self.initial and node.get("constant") is None
            if (addr, initial) not in self.checked:
                self.checked.add((addr, initial))
                outer, self.initial = self.initial, initial
                sub, where = self.subs[addr], self.where
                self.where = f"'{sub.get('name')}'"
                extra = set(sub) - _SUBROUTINE_FIELDS - {"attributes"}
                if extra:
                    self.refuse(f"a subroutine with {', '.join(sorted(extra))}")
                self.children(sub, False)
                self.where, self.initial = where, outer
        self.children(node, clocked)


def check(root: dict | None) -> None:
    """Raise Unsupported unless every construct is one the netlist represents."""
    if root is None:
        raise BadDump("slang printed no readable AST")
    if any(n.get("kind") == "Invalid" for n in _nodes(root)):
        raise BadDump("the design has errors")
    if not any(n.get("kind") == "InstanceBody" for n in _nodes(root)):
        raise BadDump("slang's AST holds no elaborated module")
    _Checker(root).visit(root)


def lost_initials(root: dict) -> set[str]:
    return _Checker(root).lost_initials(root)


def comb_blocks(root: dict) -> list[CombBlock]:
    """The combinational blocks of a design that `check` accepts."""
    return _Checker(root).comb_blocks(root)


def block_writes(root: dict) -> Writes:
    """What the blocks of a design that `check` accepts set, and how."""
    return _Checker(root).block_writes(root)


# --- parameters ---------------------------------------------------------------
def _literal(text: object) -> int | str | None:
    """Value of a parameter as slang prints it; None if not a plain 2-state one."""
    text = str(text)
    if len(text) > 1 and text[0] == text[-1] == '"':
        return text[1:-1]
    m = re.fullmatch(r"(-?)(?:\d+'s?([bodh]))?([0-9a-fA-F_]+)", text)
    if not m:
        return None
    try:
        val = int(m.group(3).replace("_", ""), {"b": 2, "o": 8, "h": 16}.get(m.group(2), 10))
    except ValueError:
        return None
    return -val if m.group(1) else val


def number_params(root: dict | None, instance: str, names: list[str]) -> list[str]:
    """Those of these parameters of `instance` whose value is no string, as far as it tells."""
    body = next((n["body"] for n in _nodes(root or {}) if n.get("kind") == "Instance"
                 and n.get("name") == instance and isinstance(n.get("body"), dict)), {})
    by_addr = {n["addr"]: n for n in _nodes(root or {}) if "addr" in n}

    def text(node: dict, depth: int = 0) -> bool:
        """Whether a string is in this value, or in a constant it is made of, or may be."""
        if node.get("type") == "string" or depth > 20 or not isinstance(node.get("initializer"), dict):
            return True
        parts = list(_nodes(node["initializer"]))
        named = [by_addr.get(_addr(p["symbol"])) for p in parts if "symbol" in p]
        return any(p.get("kind") == "StringLiteral" for p in parts) or any(
            n is None or text(n, depth + 1) for n in named)

    return [n["name"] for n in body.get("members", []) if isinstance(n, dict)
            and n.get("kind") == "Parameter" and n["name"] in names and not text(n)]


def check_params(root: dict | None, instance: str, params: dict) -> dict[str, str | None]:
    """Refuse values that `instance` did not get exactly.

    A value too wide for its parameter is silently cut, and the proof would
    then cover another configuration under the requested one's label.
    Returns the enum parameters: name -> member of that value, written so that
    it can be named from outside the module, or None if it cannot be.
    """
    if root is None:
        raise BadDump("slang printed no readable AST")
    body = next((n["body"] for n in _nodes(root)
                 if n.get("kind") == "Instance" and n.get("name") == instance
                 and isinstance(n.get("body"), dict)), None)
    if body is None:
        raise BadDump(f"no elaborated instance '{instance}'")
    found = {n["name"]: n for n in body.get("members", [])
             if isinstance(n, dict) and n.get("kind") == "Parameter"}
    by_addr = {n["addr"]: n for n in _nodes(root) if "addr" in n}
    enums = {}
    for key, want in params.items():
        node = found.get(key)
        if node is None or node.get("isLocal"):
            raise ValueError(f"'{instance}' has no parameter {key} that can be set")
        got = _literal(node.get("value"))
        num = int.from_bytes(want.encode("ascii"), "big") if isinstance(want, str) else want
        if got is None or got not in (want, num):
            raise ValueError(f"parameter {key}={want}: the design gets {node.get('value')} instead "
                             "(the value does not fit the parameter's type)")
        typ = node.get("type")
        ref = _name(typ)
        target = typ if isinstance(typ, dict) else by_addr.get(_addr(typ))
        while isinstance(target, dict) and target.get("kind") == "TypeAlias":
            typ = target.get("target")
            ref = _name(typ) if isinstance(typ, str) else ref
            target = typ if isinstance(typ, dict) else by_addr.get(_addr(typ))
        if isinstance(target, dict) and target.get("kind") == "EnumType":
            member = next((m["name"] for m in target.get("members", [])
                           if _literal(m.get("value")) == got), None)
            if member is None:
                raise ValueError(f"parameter {key}={want}: not a value of enum {ref}")
            scope = ref.rpartition("::")[0]
            enums[key] = (f"{scope}::{member}" if scope else
                          None if "." in ref or "$" in ref else member)
    return enums
