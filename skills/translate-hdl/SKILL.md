---
name: translate-hdl
description: Translate RTL between VHDL, Verilog-2001 and SystemVerilog and prove sequential equivalence with Yosys. Use to port, convert, or rewrite RTL in another HDL, check parity, or verify an existing translation against the original.
license: MIT
compatibility: >-
  The parity harness uses Python (3.12 tested in CI) and PyYAML 6.0 or newer.
  The full ladder uses GHDL with synthesis support, Icarus Verilog (iverilog and vvp),
  and Yosys with rename -unescape. SystemVerilog needs Yosys with read_slang, and Verilator with
  a C++ compiler and make for what Icarus cannot read. Optional VHDL/PSL properties use the Yosys GHDL
  plugin. Optional single-bench simulation uses cocotb.
---

# translateHDL

Translate RTL between HDLs **and prove equivalence** — the proof is the
deliverable. Two jobs: (1) author a faithful, human-readable translation
following [rules/](rules/); (2) run `scripts/parity.py` against a YAML
manifest. Auto-translators (`sv2v`, `ghdl --synth`) are *checkers/scaffolding*
only — never the shipped output.

Triggers: *"translate/port/convert this VHDL to Verilog"* (or the reverse),
*"rewrite this entity/module in [language]"*, *"is my translation correct"*,
*"prove these two implementations are equivalent"*, *"check HDL parity"*.

## Workflow

1. **Scope**: modules/files, direction, target language. Note what is out of
   scope (vendor IP, etc.).
2. **Read** [rules/vhdl_to_verilog.md](rules/vhdl_to_verilog.md) or
   [rules/verilog_to_vhdl.md](rules/verilog_to_vhdl.md), with
   [rules/systemverilog.md](rules/systemverilog.md) if either side is
   SystemVerilog, plus
   [rules/pitfalls.md](rules/pitfalls.md); for record ports,
   [rules/interface_contract.md](rules/interface_contract.md).
3. **Translate faithfully**: preserve the two-process pattern, widths, reset
   kind, FSM encoding, port names. Faithfulness keeps L2 push-button.
4. **Write a manifest** from [templates/parity_manifest.yml](templates/parity_manifest.yml).
   *Optional:* `simulation.{trace,waveform}.cocotb_bench:` lets one Python
   testbench drive both sides (same stimulus, also from `random`).
5. **Run**: `python scripts/parity.py path/to/parity.yml --strict`
6. **Report** per [rules/proof_discipline.md](rules/proof_discipline.md): state
   the assumptions, deliver the evidence packet, and never present simulation
   alone or BOUNDED as a full proof. Proofs of single modules do not cover the connections
   between them: prove the real top too, or say that it is not proven.
7. **Check area separately.** A proof says nothing about area: a proven translation can need
   several times the LUTs of the original. L4's cell counts do not show it. Synthesise both sides
   with the target's tool, block by block from the smallest up, and report the numbers with the
   tool, its version and the part, or say that area was not checked.

## The parity ladder

| Layer | Script | Establishes |
| --- | --- | --- |
| L0 interface | `iface_check.py` | ports/params agree |
| L1 lint | `lint.py` | both sides clean; multi-driver nets caught (VHDL: analysis only) |
| **L2 formal SEC** | `formal_equiv.py` | **proof**: golden ≡ candidate (`equiv_induct`) per module/config |
| L2b properties *(optional)* | `properties.py` | **proof**: stated properties hold on *each side* — a **contract** claim, outside the equivalence verdict |
| L3a trace | `compare_traces.py` | matched benches emit identical `TRACE` lines |
| L3b waveform | `compare_waveforms.py` | normalized VCDs of observables agree |
| L4 synth | `synth_compare.py` | nothing: unmapped cell counts for information (neither proof nor area) |

**Clock model.** L2 defaults to `formal.clock_model: clk2fflogic`: clocks and
async resets become solver inputs, so a register on the wrong clock, edge or
reset domain is a divergence. `global` (one implicit clock, `async2sync`) is
cheaper but does not check clock assignment, and its verdicts say so. A clock made
by logic is compared only if it is divided or safely gated, and a divided one only with
no asynchronous reset or a single one from an input. Resets made by logic, latches and
delayed clocks are compared only in simple forms known to be safe. Else L2 SKIPs. Needs a
Yosys with `rename -unescape` (0.63 tested); without it L2 SKIPs. SystemVerilog
needs a newer one (0.72 tested): 0.63 misreads some of it, so it SKIPs.

**Netlist check.** L2 also simulates each side next to the netlist that the proof reads, with
random inputs, and SKIPs if they differ. That is a sample, not a proof. Where Icarus cannot
read a SystemVerilog side, Verilator simulates it. If no simulator confirms a side, or an
output is x all the time, L2 still says PASS, "was not simulated next to its source" with the
reason, and the RESULT is INCOMPLETE: the netlists are proven equal, but one may not be what its
source says. Quote that.

## Verdicts

| Verdict | Exit | Meaning |
| --- | --- | --- |
| **PASS** | 0 | L2 proved the listed modules, each side was simulated next to its netlist, and every other executed layer that judges agrees. A *closed* `equiv_induct` (or the induction that replaces it, see [`proof_discipline.md`](rules/proof_discipline.md)) plus its base case (checked from the initial values) is **unbounded** — holds for all time. |
| **BOUNDED** | 77 | induction did not close, but no counterexample within `formal.bounded_depth` solver steps (2 steps per clock edge under the default `clk2fflogic` clock model). Strong evidence, **not a full proof**. |
| **SIMULATED** | 77 | the simulations (L3a, L3b) agree, and L2 did not run or proves nothing. Evidence for the stimulus that ran, **not a proof**. |
| **FAIL** | 1 | a real divergence: L2 has a counterexample (cycle + input vectors), or the ports, a trace or a waveform differ. |
| **ERROR** | 1 | a layer could not run (a crash, a wrong manifest, a bench that stops with an error). Says nothing about equivalence. |
| **INCOMPLETE** | 77 | a layer SKIPped (a missing tool, a design it cannot judge, a proof that did not close without `formal.bounded_depth`), or no layer that compares behaviour (L2, L3a, L3b) ran, or L2 proved a netlist that no simulator confirmed. Never a false PASS. |
| **INFO** | — | of a layer (L4): a measurement that decides nothing. No evidence, and never the RESULT. |
| **N/A** | — | an *optional* layer had nothing configured. Carries no evidence, so it can never produce a PASS on its own. |

`--strict` turns BOUNDED, INCOMPLETE and SIMULATED into FAIL (use in CI). It also fails on a
netlist that was not confirmed and on a layer that SKIPped, unless the verdict is
FAIL or ERROR, whatever `--expect` says. `--expect
pass|fail|bounded|incomplete|simulated` asserts a specific verdict: `--strict --expect simulated` is
for a design that is only simulated; `--only L0,L2` runs a
subset. An unknown or repeated option, an unknown layer or a manifest that cannot
be read is an error (exit 2). A manifest key that no layer reads or that is given twice,
and `params` of a side that no proven configuration has, are errors too. So are two sides
that are the same files and top, a simulation with the other side's files, a simulation
without a proof whose bench does not set the `params`, an entity in two files, a proof of a
module of the golden against itself (a forgotten `candidate_top`; sides that share
a file with that module must name it there or in `candidate.top`), and a header in the
manifest's folder that differs from the one of that name that the source would get. A
property-only run (`--only L2b`) is INCOMPLETE by construction - assert it with
`--expect incomplete --strict`, which still fails if L2b itself proved nothing.

## Before reporting

Read [rules/proof_discipline.md](rules/proof_discipline.md) — what a verdict
does and does not mean, the assumptions to state, the evidence packet, where
the ladder stops, and why L2b is never an equivalence result.

## Extending

Add a `Language` to [scripts/languages.py](scripts/languages.py) and a
`rules/<from>_to_<to>.md` guide; the ladder is language-neutral.
[The examples guide](examples/README.md) covers the cocotb option and the worked
SpaceWire cases (syncdff proven, spwlink bounded). Running the SpaceWire cases
requires the full repository checkout with `external/spacewire_light` initialized.
