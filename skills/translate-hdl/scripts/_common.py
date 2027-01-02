# SPDX-License-Identifier: MIT
# Copyright (C) 2026-2027 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Shared helpers for the translateHDL parity ladder.

Conventions
-----------
Every layer script is both importable and runnable as ``python scripts/<x>.py
<manifest.yml>``. Each returns a :class:`LayerResult`; as a CLI it maps the
status to a process exit code:

* ``PASS``    -> 0   (verified)
* ``FAIL``    -> 1   (a real divergence was found)
* ``SKIP``    -> 77  (a required external tool is not installed, or the tool
  stopped before reaching a verdict: no evidence either way)
* ``BOUNDED`` -> 77  (no divergence up to a depth; NOT a full proof)
* ``INFO``    -> 0   (this layer measured something, and judges nothing by it)
* ``N/A``     -> 0   (this layer had nothing to check for this manifest)

The SKIP code (77, the autotools convention) lets the orchestrator and CI tell
"tool missing" apart from "designs differ" so a missing simulator never
masquerades as a passing proof.

``N/A`` exists so an OPTIONAL layer that was never asked to do anything cannot
be read as evidence. A layer returning PASS asserts "I checked, and it holds";
a layer with nothing configured must say N/A instead, or an unconfigured
optional layer would silently contribute a passing verdict. ``INFO`` is no evidence
either: L4 counts cells, which says nothing about behaviour and little about area.
"""

from __future__ import annotations

import ctypes
import locale
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import yaml

# Tool binaries can be overridden by environment variable, so installs with
# non-standard names work without code changes (e.g. YoWASP: YOSYS=yowasp-yosys,
# GHDL=yowasp-ghdl; or a pinned path: GHDL=/path/to/ghdl).
_TOOL_ENV = {
    "yosys": "YOSYS", "ghdl": "GHDL", "iverilog": "IVERILOG",
    "vvp": "VVP", "eqy": "EQY", "verilator": "VERILATOR",
}


# An `else if` chain is as deep in a parsed design as it is long.
sys.setrecursionlimit(max(sys.getrecursionlimit(), 50_000))


def tool(name: str) -> str:
    return os.environ.get(_TOOL_ENV.get(name, ""), "") or name

PASS = "PASS"
FAIL = "FAIL"
SKIP = "SKIP"
BOUNDED = "BOUNDED"   # equivalent up to a bounded depth, but not fully proven
INFO = "INFO"         # a measurement that decides nothing; NOT evidence
N_A = "N/A"           # layer not configured for this manifest; NOT evidence

# BOUNDED and SKIP both mean "not a full proof, but no divergence found" -> 77.
# N_A is 0: nothing was asked of the layer, so it is not a failure - but the
# orchestrator must not fold it into a PASS verdict either (see parity.py).
# INFO is 0 for the same reason: nothing was judged.
EXIT = {PASS: 0, FAIL: 1, SKIP: 77, BOUNDED: 77, INFO: 0, N_A: 0}


class ToolMissing(Exception):
    """Raised when a required external tool is absent from PATH."""

    def __init__(self, tools: list[str]):
        self.tools = tools
        super().__init__("missing required tool(s): " + ", ".join(tools))


COULD_NOT_RUN = "could not run: "       # how the detail of such a FAIL begins


@dataclass(frozen=True)
class Unchecked:
    """A side whose netlist was not simulated next to its source, in one proof of L2."""
    item: str
    side: str
    why: str


@dataclass
class LayerResult:
    layer: str
    status: str
    detail: str = ""
    items: list[tuple[str, str, str]] = field(default_factory=list)
    unchecked: list[Unchecked] = field(default_factory=list)    # of the PASS and BOUNDED items

    def add(self, name: str, status: str, detail: str = "") -> None:
        self.items.append((name, status, detail))

    @property
    def exit_code(self) -> int:
        return EXIT[self.status]

    def rollup(self) -> str:
        """Derive overall status from sub-items (FAIL > BOUNDED > SKIP > PASS > INFO).

        N_A items are neutral: they carry no evidence either way, so they are
        ignored unless EVERY item is N_A (then the layer as a whole did
        nothing and must say so rather than claim a pass).
        """
        if not self.items:
            return self.status
        statuses = {status for _, status, _ in self.items}
        if unknown := statuses - EXIT.keys():
            raise ValueError(f"no such status: {', '.join(sorted(map(str, unknown)))}")
        if statuses == {N_A}:
            return N_A
        statuses.discard(N_A)
        if FAIL in statuses:
            return FAIL
        if BOUNDED in statuses:
            # a bounded-only proof anywhere means the layer is not a full proof
            return BOUNDED
        if SKIP in statuses:
            # any skip -> partial; never mistaken for a full proof.
            return SKIP
        # Nothing but measurements: no pass, as nothing was judged.
        return INFO if statuses == {INFO} else PASS

    def gap(self) -> str:
        """What the proofs of this layer leave open about their netlists; "" if nothing."""
        sides = dict.fromkeys(f"{u.side} of {u.item}" for u in self.unchecked)
        return (f"not simulated next to its source: the netlist of the {', the '.join(sides)}. A proof "
                "compares netlists, so it stands only if they were built right.") if sides else ""

    def is_error(self) -> bool:
        """Whether it FAILs without having found anything wrong with a design."""
        details = [d for _, status, d in self.items if status == FAIL] or [self.detail]
        return self.rollup() == FAIL and all(d.startswith(COULD_NOT_RUN) for d in details)


def have(name: str) -> bool:
    return shutil.which(tool(name)) is not None


def require(*tools: str) -> None:
    missing = [t for t in tools if not have(t)]
    if missing:
        raise ToolMissing(missing)


def run(cmd: list[str], cwd: Path, *, capture: bool = False,
        input_text: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
    print("+ " + " ".join(str(c) for c in cmd), flush=True)
    result = subprocess.run(
        [str(c) for c in cmd],
        cwd=str(cwd),
        text=True,
        input=input_text,
        capture_output=capture,
        check=False,          # this wrapper raises below, with output attached
    )
    if check and result.returncode != 0:
        if capture:
            if result.stdout:
                print(result.stdout, end="")
            if result.stderr:
                print(result.stderr, end="", file=sys.stderr)
        raise subprocess.CalledProcessError(result.returncode, cmd, result.stdout, result.stderr)
    return result


def _encode(text: str | None) -> bytes | None:
    return None if text is None else text.encode(locale.getpreferredencoding(False))


def _decode(out: bytes | None, errors: str = "replace") -> str:
    """Tool output as text. Tools echo source text, so any byte may turn up."""
    return (out or b"").decode("utf-8", errors).replace("\r\n", "\n")


def printable(text: str) -> str:
    """Text for people, where `surrogateescape` kept bytes that are no text."""
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")


def run_capture(cmd: list[str], cwd: Path, *, input_text: str | None = None,
                timeout: float | None = None, errors: str = "replace") -> str:
    """`errors`: with `surrogateescape`, different bytes stay different text."""
    print("+ " + " ".join(str(c) for c in cmd), flush=True)
    try:
        return _decode(subprocess.check_output(
            [str(c) for c in cmd],
            cwd=str(cwd),
            input=_encode(input_text),
            stderr=subprocess.STDOUT,
            timeout=timeout,
        ), errors)
    except subprocess.CalledProcessError as err:
        err.output = _decode(err.output)
        if err.output:
            print(err.output, end="")
        raise


def run_output(cmd: list[str], cwd: Path, *, input_text: str | None = None,
               timeout: float | None = None) -> tuple[int, str]:
    """Run a command, returning (returncode, combined stdout+stderr) without raising.

    Use when correctness must be decided by parsing the tool's *output* rather
    than its exit code — some tool builds (notably yowasp-yosys) do not reliably
    propagate a non-zero exit on an internal assertion failure.

    ``timeout`` (seconds) guards solvers that can run unboundedly — temporal
    induction raises the induction length until it closes, which for a true but
    non-k-inductive property never happens. The caller gets
    ``subprocess.TimeoutExpired`` and must map it to a NON-PASS status: an
    unfinished proof is not a proof.
    """
    print("+ " + " ".join(str(c) for c in cmd), flush=True)
    p = subprocess.run(
        [str(c) for c in cmd],
        cwd=str(cwd),
        input=_encode(input_text),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,          # the whole point: the CALLER judges by output
        timeout=timeout,      # None = wait forever (the default everywhere else)
    )
    return p.returncode, _decode(p.stdout)


def run_for(cmd: list, cwd: Path, seconds: float) -> tuple[str, bool]:
    """(output, whether it ended by itself) of a command that may take this long. After
    that it is stopped, with all that it started: `iverilog` only starts the compiler."""
    own = {"start_new_session": True} if os.name == "posix" else {}
    with tempfile.TemporaryFile() as out:       # a pipe would wait for all who hold it
        proc = subprocess.Popen([str(c) for c in cmd], cwd=str(cwd), stdin=subprocess.DEVNULL,
                                stdout=out, stderr=subprocess.STDOUT, **own)
        job = _Job(proc) if os.name == "nt" else None
        ended = False
        try:
            proc.wait(seconds)
            ended = True
        except subprocess.TimeoutExpired:
            pass
        finally:
            if not ended:
                if job:
                    job.stop()
                else:
                    os.killpg(proc.pid, signal.SIGKILL)     # its session is its own
                proc.kill()
                proc.wait()
            if job:
                job.close()
        out.seek(0)
        return _decode(out.read()), ended


class _Job:
    """On Windows, a process and all that it starts from now on. `taskkill /T` would go by
    the numbers of the parents, which Windows gives again to other programs."""

    def __init__(self, proc: subprocess.Popen):
        self._api = ctypes.WinDLL("kernel32", use_last_error=True)
        for name in ("CreateJobObjectW", "OpenProcess"):
            getattr(self._api, name).restype = ctypes.c_void_p
        self._job = ctypes.c_void_p(self._api.CreateJobObjectW(None, None))
        may_set_quota_and_terminate = 0x0101
        process = ctypes.c_void_p(self._api.OpenProcess(may_set_quota_and_terminate, False, proc.pid))
        self._api.AssignProcessToJobObject(self._job, process)      # fails if it has ended
        self._api.CloseHandle(process)

    def stop(self) -> None:
        self._api.TerminateJobObject(self._job, 1)

    def close(self) -> None:
        self._api.CloseHandle(self._job)


def scratch_path(path: str | Path, root: Path) -> str:
    """How a command that runs in `root` names a file: from there.

    Yosys splits most arguments at whitespace even when they are quoted, so
    the folders above the manifest must not appear in its scripts.
    """
    try:
        return Path(os.path.relpath(path, root)).as_posix()
    except ValueError:                      # another Windows drive
        return Path(path).as_posix()


def scratch_script(script: str, root: Path) -> str:
    """A Yosys script for `root`, with its scratch files (in a folder of there
    whose name starts with a dot) named by scratch_path."""
    return script.replace(f" {root.as_posix()}/.", " .")


class _Loader(yaml.SafeLoader):
    """A key given twice is an error: YAML would drop the first without a word,
    and with it a configuration that may be the one that fails."""

    def compose_mapping_node(self, anchor):
        node = super().compose_mapping_node(anchor)
        seen = set()
        for key, _ in node.value:       # before `<<` brings in the keys of others
            if key.tag != "tag:yaml.org,2002:merge" and isinstance(key, yaml.ScalarNode):
                if key.value in seen:
                    raise yaml.constructor.ConstructorError(
                        "in a mapping", node.start_mark, f"the key '{key.value}' is given twice",
                        key.start_mark)
                seen.add(key.value)
        return node


def load_manifest(path: str | Path) -> dict:
    data = yaml.load(Path(path).read_text(encoding="utf-8"), _Loader)
    if not isinstance(data, dict):
        # A malformed manifest is bad user input, not a caller type error, so
        # ValueError (what the rest of the ladder catches) stands; TRY004 muted.
        raise ValueError(f"{path}: manifest must be a YAML mapping")  # noqa: TRY004
    return data


def manifest_root(path: str | Path) -> Path:
    """Paths inside a manifest are resolved relative to the manifest's dir."""
    return Path(path).resolve().parent


def resolve_sources(root: Path, sources: list[str]) -> list[str]:
    out: list[str] = []
    for src in sources:
        p = (root / src)
        if not p.exists():
            raise FileNotFoundError(f"source not found: {p}")
        out.append(str(p))
    return out


# Languages whose sources can `include files (manifest key `include_dirs`).
INCLUDE_LANGUAGES = ("verilog", "systemverilog")


def resolve_include_dirs(root: Path, side: dict) -> list[str]:
    """A side's optional `include_dirs`, resolved against the manifest.

    Verilog `` `include `` search directories beyond the including file's
    own. Checked here as well as in the manifest layer, because `--only`
    can run a layer without it: a VHDL side, a string instead of a list, a
    missing directory or a path Yosys cannot take raises.
    """
    dirs = side.get("include_dirs")
    if dirs is None:
        return []
    if str(side.get("language", "")).lower() not in INCLUDE_LANGUAGES:
        raise ValueError("include_dirs are Verilog `include search paths; this side is not Verilog")
    if not isinstance(dirs, list) or not all(isinstance(d, str) for d in dirs):
        raise ValueError("include_dirs must be a list of directory paths")
    out: list[str] = []
    for d in dirs:
        p = root / d
        if not p.is_dir():
            raise FileNotFoundError(f"include directory not found: {p}")
        # Yosys splits an -I value at whitespace even when quoted, and it
        # gets the path relative to the manifest directory (languages.py).
        if any(c.isspace() for c in d):
            raise ValueError(f"include directory has whitespace, which Yosys cannot take: {d}")
        out.append(str(p))
    return out


FORMAL_MODULE_KEYS = {"name", "description", "golden_top", "candidate_top", "wrapper",
                      "param_sets", "configs"}


def top_params(man: dict, side: str, top: str | None) -> dict:
    """The side's own `params`, if this module is its top."""
    spec = man.get(side) or {}
    return (spec.get("params") or {}) if top == spec.get("top") else {}


def unproven_params(man: dict) -> str:
    """Why the `params` of a side are in no proof, though there are some; "" if they are.
    A module that is not the top, or a wrapper, says itself what it is proven with."""
    formal = man.get("formal") or {}
    modules = formal.get("modules") or []
    if not formal.get("enabled", True) or not modules:
        return ""
    for side in ("golden", "candidate"):
        own = (man.get(side) or {}).get("params") or {}
        at = ("golden", "candidate").index(side)
        if own and not any(set(own.items()) <= set(config[at].items())
                           for mod in modules for config in formal_configs(mod, man)):
            return (f"no proof has the `params` of the {side} ({own}): give them to a module in "
                    "`param_sets` or `configs`")
    return ""


def formal_configs(mod: dict, man: dict | None = None) -> list[tuple[dict, dict]]:
    """The golden and candidate parameters of each proof of a `formal` module.

    `configs: [{W: 8}]`, without the sides, would prove the defaults and pass
    for a proof of W=8. So would `params` of a side, if nothing here used them.
    """
    configs = _formal_configs(mod)
    own = tuple(top_params(man or {}, side, mod.get(f"{side}_top", mod.get("name")))
                for side in ("golden", "candidate"))
    if not any(own):
        return configs
    if not (mod.get("configs") or mod.get("param_sets")):
        return [own]
    if not any(all(set(o.items()) <= set(c.items()) for o, c in zip(own, config, strict=True))
               for config in configs):
        raise ValueError(f"module '{mod.get('name')}': no configuration has the `params` of the "
                         f"sides ({own[0] or own[1]}), so they would not be proven")
    return configs


def _formal_configs(mod: dict) -> list[tuple[dict, dict]]:
    if "configs" in mod and "param_sets" in mod:
        raise ValueError(f"module '{mod.get('name')}': `configs` and `param_sets` exclude each "
                         "other (`param_sets` sets both sides)")
    if wrong := sorted(map(str, set(mod) - FORMAL_MODULE_KEYS)):
        raise ValueError(f"module '{mod.get('name')}': unknown key '{wrong[0]}' "
                         f"(known: {', '.join(sorted(FORMAL_MODULE_KEYS))})")
    if not mod.get("configs"):
        return [(p, p) for p in (mod.get("param_sets") or [{}])]
    for config in mod["configs"]:
        if not isinstance(config, dict) or not set(config) <= {"golden", "candidate"}:
            raise ValueError(f"module '{mod.get('name')}': each of `configs` takes `golden:` and "
                             f"`candidate:`, not {config!r} (`param_sets` sets both sides)")
    return [(c.get("golden") or {}, c.get("candidate") or {}) for c in mod["configs"]]


def elaboration_params(man: dict, side: str) -> dict:
    """Parameters L0 and L1 elaborate a SystemVerilog side with.

    The side's own `params`, else the first configuration L2 proves for its
    top: a parameter may have no default, and then no other layer could
    elaborate a design L2 can.
    """
    spec = man[side]
    if "params" in spec:
        return spec["params"] or {}
    if str(spec.get("language", "")).lower() != "systemverilog":
        return {}
    for mod in (man.get("formal") or {}).get("modules") or []:
        if mod.get(f"{side}_top", mod.get("name")) != spec["top"]:
            continue
        if mod.get("configs"):
            return mod["configs"][0].get(side) or {}
        return (mod.get("param_sets") or [{}])[0] or {}
    return {}


def simulation_side(man: dict, spec: dict, side: str) -> dict:
    """A simulation section's `golden`/`candidate`, with the top-level side's
    `include_dirs` when the simulation side is (System)Verilog and sets none itself.

    The simulation sides carry their own sources (a bench, a wrapper), but
    the RTL they include is the top-level side's, so its include paths
    apply unless restated.
    """
    sim = dict(spec[side])
    top = man.get(side) or {}
    if ("include_dirs" not in sim and "include_dirs" in top
            and str(sim.get("language", "")).lower() in INCLUDE_LANGUAGES):
        sim["include_dirs"] = top["include_dirs"]
    return sim


def cli_main(layer_fn) -> None:
    """Run a layer function as a CLI: ``layer_fn(manifest_path) -> LayerResult``."""
    if len(sys.argv) != 2:
        prog = Path(sys.argv[0]).name
        print(f"usage: python scripts/{prog} <manifest.yml>", file=sys.stderr)
        raise SystemExit(2)
    try:
        result = layer_fn(sys.argv[1])
    except ToolMissing as exc:
        print(f"\nSKIP: {exc}", file=sys.stderr)
        raise SystemExit(EXIT[SKIP])
    status = result.rollup()
    print(f"\n{status}: {result.layer} - {result.detail}".rstrip(" -"))
    if status == PASS and result.unchecked:
        print(f"INCOMPLETE: {result.gap()}")
        raise SystemExit(EXIT[SKIP])
    raise SystemExit(EXIT[status])
