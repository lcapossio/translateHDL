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


def _name(ref: object) -> str:
    return str(ref).split(" ", 1)[-1]


class _Checker:
    def __init__(self, root: dict):
        self.subs = {n["addr"]: n for n in _nodes(root)
                     if n.get("kind") == "Subroutine" and "addr" in n}
        self.checked: set[tuple[int, bool]] = set()
        self.initial = False        # inside code that sets power-on values
        self.impure: dict[int, bool] = {}
        self.where = "the design"

    def refuse(self, what: str):
        raise Unsupported(f"{what} in {self.where}")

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
                       and (n.get("lifetime") == "Automatic" or n.get("name") == sub["name"]))}
            self.impure[addr] = any(
                (n.get("kind") == "Assignment"
                 and any(t not in own for t in self._targets(n.get("left"))))
                or (n.get("kind") == "UnaryOp" and n.get("op") in _INCREMENTS
                    and any(t not in own for t in self._targets(n.get("operand"))))
                or self._call_impure(n)
                for n in _nodes(sub.get("body")))
        return self.impure[addr]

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
                and node.get("op") not in ("Divide", "Mod"):
            self.known(list(node.values()))
            return
        self.refuse("a condition that could be x (not of a 2-state type such as `int`) "
                    "in an initial block")

    def on_Case(self, node, clocked):
        if self.initial:
            self.refuse("a `case` in an initial block or initialiser")
        self.children(node, clocked)

    def on_Conditional(self, node, clocked):
        if self.initial:
            self.known(node.get("conditions"))
        self.children(node, clocked)

    def on_WhileLoop(self, node, clocked):
        if self.initial:
            self.known(node.get("cond"))
        self.children(node, clocked)

    def on_Variable(self, node, clocked):
        if node.get("lifetime") == "Static":
            self.at_start(node.get("initializer"))
            self.children(node, clocked, ("initializer",))
        else:
            self.children(node, clocked)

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
        if "pattern" in node:
            self.refuse("pattern matching (`matches`)")
        if kind is None or kind in _PLAIN:
            if kind == "Instance":
                self.where = f"instance '{node.get('name')}'"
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
        extra = set(node) - _FIELDS[kind]
        if extra:
            self.refuse(f"`{kind}` with {', '.join(sorted(extra))}")
        for (known, field), values in _VALUES.items():
            if known == kind and node.get(field, "") not in values and field in node:
                val = str(node[field])
                self.refuse(f"`{_BLOCK_NAMES.get(val, f'{kind} {val}')}`")
        special = getattr(self, f"on_{kind}", None)
        if special:
            special(node, clocked)
        else:
            self.children(node, clocked)

    def children(self, node: dict, clocked: bool, skip: tuple[str, ...] = ()) -> None:
        for key, val in node.items():
            if key not in skip:
                where = self.where
                self.visit(val, clocked)
                self.where = where

    def on_Net(self, node, clocked):
        net = node.get("netType")
        name = net.get("name") if isinstance(net, dict) else _name(net)
        if name not in _NETS:
            self.refuse(f"net type `{name}`")
        self.children(node, clocked, ("delay", "netType"))      # delays: as read_verilog

    def on_ContinuousAssign(self, node, clocked):
        self.children(node, clocked, ("delay",))

    def on_PrimitiveInstance(self, node, clocked):
        if _name(node.get("primitiveType")) not in _GATES:
            self.refuse(f"primitive `{_name(node.get('primitiveType'))}`")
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
            self.visit(body["stmt"], self.sensitivity(body["timing"]))
        elif proc == "Initial":
            self.at_start(body)
        elif proc in ("AlwaysComb", "AlwaysLatch"):
            self.visit(body)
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
            return timing["edge"] != "None"
        self.refuse(f"`always` with event control `{kind}`"
                    + (" and iff" if "iff" in timing else ""))

    def on_Assignment(self, node, clocked):
        timing = node.get("timingControl")
        if timing is not None and not (clocked and node.get("isNonBlocking")
                                       and timing.get("kind") == "Delay"):
            # `q <= #1 d` in a clocked block only models clock-to-output.
            self.refuse("a delay or event control inside an assignment")
        self.children(node, clocked, ("timingControl",))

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
            # slang evaluates a constant call itself, correctly.
            initial = self.initial and node.get("constant") is None
            if (addr, initial) not in self.checked:
                self.checked.add((addr, initial))
                outer, self.initial = self.initial, initial
                sub, where = self.subs[addr], self.where
                self.where = f"'{sub.get('name')}'"
                extra = set(sub) - _SUBROUTINE_FIELDS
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
