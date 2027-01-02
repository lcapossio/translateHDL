# Proof discipline

What a parity verdict does and does not mean, what you must state alongside it,
and where the ladder stops. Read once before reporting any result.

## Assumptions & environment

Sequential equivalence compares both designs under **all input sequences**.
Never add input constraints just to make a proof close — that converts a real
divergence into a silent one. Identify and match across sides:

- **Clock/domain correspondence** (multi-clock designs). The default
  `clk2fflogic` clock model makes clocks and async resets solver inputs, so a
  register on the wrong clock, edge or reset is caught. Under
  `clock_model: global` every flop steps on one implicit clock and clock
  assignment is NOT compared - state that in the report.
- **Clocks made inside the design**: the clock model samples a register's data from
  just before its clock edge. Simulation does not, if the data changes together with
  that edge: a register clocked by another register (a divider, a strobe) that samples
  signals of the original clock, or a clock also used as data. L2 and L2b SKIP such a
  design. Use an enable instead, or prove the parts on each clock on their own.
- **Asynchronous resets with a divided clock**: a reset is a second moment at which a
  register, or the divided clock itself, changes, and simulation then depends on what comes
  first. So a register on a divided clock is compared only if it, all that it samples, and
  all that makes its clock have no asynchronous reset, or one and the same: an input
  (inverted or not) that resets this register too. Else L2 SKIPs ("can change what it
  samples"), also for correct designs: a reset that goes through a synchronizer first, or a
  register without a reset behind a divider that has one. The same goes for a register that
  samples the original clock. A synchronous reset is fine.
- **Clocks that are compared**: an input clock, also inverted; a register as the clock (a
  divider, a ripple counter); and a clock gated by an AND or OR whose enable changes while
  the clock is held (set at the other edge, or through a latch that opens on the very net
  the gate reads), and that reads each input once, over all gates. The gate may not read a
  later copy of the clock (`c1 = ~cn`, `always @* c1 = c0;`) than the block that sets the
  enable with `=`. Logic counts as written, also where Yosys takes it out: `clk | (e & ~e)` is not
  `clk`, as it may pulse. Constants and parameters are followed. Any other clock made by
  logic SKIPs, with "is made by logic": simulation may see an edge there that the netlist
  lacks, or the reverse. Some of those are correct designs, such as a clock multiplexer or
  a divider with a bypass.
- **Asynchronous resets that are compared**: an input or a register, or logic from inputs
  and at most one register bit that reads each of them once, without the clock or a memory.
  Else L2 SKIPs, as the reset may have a pulse that only simulation shows. That includes
  correct designs: a reset decoded from a counter (`cnt == 15`), or a reset synchronizer with
  a scan bypass. A register that is part of that logic may not have a reset of its own.
- **Latches that are compared**: the enable is computed in the block of the latch (or comes
  over a wire from inputs and one register bit), from registers on one clock edge, or is the
  clock, plain or safely gated. What the latch holds may not change before that enable closes
  it. So all registers of the enable, and of a reset of the latch, are set the same way: all
  with `<=` and the same `#` delay, or in one block with `=`. A delay with a name in it
  (`#D`), or any delay if the files have more than one `` `timescale ``, only counts as the
  same within one instance. Their clock may not have a `#` delay that the clock of what the
  latch holds lacks. An asynchronous reset of theirs comes from an input, or from a chain of
  registers that the clock can only release, also from its start values. Else L2 SKIPs.
  Settled values are compared: an enable without a delay and data with `<= #1` pass, though
  the output shows the old data for that `#1` when the latch opens. In SystemVerilog every
  delay only counts as the same within one instance.
- **Clocks that arrive late**: every VHDL signal assignment on the way of a clock
  (`clk2 <= clk;`, `nclk <= not clk;`, `gclk <= clk and en;`) delays it by a delta cycle, and
  in Verilog so does `<=` in a block without an edge, or a `#` delay (also `wire #1 c2;`). A register on such a
  clock that samples one on the original clock gets the new value in simulation, so L2
  SKIPs. Two groups of registers that do not read each other are fine. A clocked block that
  waits before it reads (`@(posedge clk) #1 q <= d;`), also in a task that it calls, SKIPs
  too; `q <= #1 d` is fine.
- **Inputs at a clock edge**: an input, a reset included, is taken not to change in the
  very instant of a clock edge, and an input that gates a clock to change only while the
  clock is held. Inputs that together make a reset, a clock or the enable of a latch are
  taken to change one at a time, and an input that a latch holds not to change in the
  instant the latch closes.
- **Time 0** is not modelled as simulation does it. In the proof, a reset that is active or a
  latch that is open from the start acts at once; a simulator may wait for a first edge or
  change. The other way round, `initial` blocks that give a ripple counter its start values
  may cause an edge in simulation that the proof does not have, and so may a clock made by
  logic, which goes from x to its first value. A pair that differs only there can PASS.
- **Asynchronous loads**: a register that loads a changing value in its reset branch, or
  has both a set and a reset, SKIPs. The netlist follows the value while the reset is
  active; simulation only loads at the edges in the sensitivity list.
- **Reset & initial state**: kind, polarity, power-on values. Under
  `clk2fflogic` async resets are modelled as async; under `global`,
  `async2sync` makes them comparable to synchronous ones. `equiv_induct`
  alone never looks at the initial state, so after it closes L2 checks the
  base case: every paired point agrees for `induct_depth + 1` steps from the
  declared initial values. A flop with no initial value starts at 0 on both
  sides (FPGA power-up), so a dropped `= 0` initialiser is not reported.
  GHDL optimises its netlist before L2 sees it and may fold an uninitialised
  VHDL signal (`'U'` is a synthesis don't-care), which then has no zero start.
  A VHDL signal or output of another type starts at the leftmost value of that type,
  as in simulation: `integer range 3 to 12` at 3, `integer range 7 downto 0` at 7,
  `integer` at -2**31, `positive` at 1. L2 and L2b write that value into a copy of
  the source (the log lists the names) or SKIP. The translation needs the same start
  value: without one it starts at 0, which FAILs, or if no output shows it is BOUNDED (a SKIP
  without `formal.bounded_depth`).
- **Loops between the sides**: `equiv_make` ties the two sides at the names they share. Where
  several of them are one net, such as an output and a register, that may form a loop
  without a solution, which proves anything. L2 looks for one and then lets another
  induction decide, which keeps the sides apart; if that does not close, only the
  bounded search counts.
- **Ports**: both sides must have the same port names (after unescaping, one
  to one) with the same directions, or L2 FAILs before proving anything.
  `inout` ports are not modelled (equiv_make leaves their external drive
  undriven): a design with one SKIPs L2; prove it through a wrapper that
  splits each pin into in/out/enable.
- **Hierarchy**: every submodule is flattened and compared, `keep_hierarchy` or not.
- **Black boxes / sub-IP**: a module without contents, or marked `blackbox`, SKIPs
  (one that has no outputs either, such as a monitor stub, is left out):
  nothing that depends on it would be compared. Give both sides the same model of
  it, or prove the modules around it.
- **Undriven nets** that an output depends on are x, and x agrees with anything: a
  difference still FAILs, but a proof becomes a SKIP.
- **Loops**: a combinational loop is never proven, also through latches or an async
  reset (a register that clears itself, a master/slave latch pair): the solver may
  find no value for it, and then everything holds. L2 SKIPs, even if no output depends
  on the loop. In SystemVerilog a loop in plain logic also FAILs L1.
- **Tri-states**: the solver has no `z`, so a net with one, or with several drivers
  (a constant counts as one), SKIPs. On a copy, split it into data and enable.
  All of this holds for L2b too.
- **Assertions (L2b)**: a condition that can be x counts as violated (also through a
  division by zero, or a bit or word out of range), and a register
  without a start value can start with any. An `assume` that can never hold
  (`assume (0)`) proves everything and is **not** detected: show that each assumption
  can be met.
- **Memory init**: RAM/ROM contents must match. Uninitialised state is only
  assumed equal once it is paired by name; both sides are `rename -unescape`d
  so generate-scoped names (`gen.mem` vs GHDL's `gen_mem`) line up. State that
  still does not pair starts from independent values on each side.
- **Front ends**: the proof compares the netlists that Yosys (Verilog), `ghdl --synth` (VHDL)
  and slang (SystemVerilog) build, and each of them builds some legal code wrong. Two wrong
  netlists can agree, or two right designs can seem to differ. So L2 simulates each side next
  to its own netlist, with the same random inputs, and SKIPs if they differ ("does not do what
  its source does"), whatever the proof would say. Then rewrite the named logic, on a copy
  for the golden. Limits of that check:
  - It is a sample, not a proof: some hundred steps in which everything changes, then runs of
    some hundred clocks without a reset. A difference that needs a rare input, or a longer
    run, can stay hidden. Name the front ends used in the report.
  - A side that no simulator confirms is not checked. The proof of the netlists still stands, so
    L2 says PASS, with "was not simulated next to its source" and the reason, but the RESULT is
    INCOMPLETE and `--strict` fails. A FAIL says it too, as a wrong netlist may
    differ from a right one. Quote it. Usual reasons are a missing
    simulator, Verilog that Icarus does not compile, SystemVerilog that Verilator does not
    either, an array port (`input logic [1:0] s [2]`), and a VHDL
    port of a type of its own (use a wrapper with plain ports for these two). Icarus wants a
    size on a number in `{a, 1}`, and a wire or register declared above its first use.
  - Verilator simulates the SystemVerilog that Icarus cannot compile. Not Verilog: it runs a
    block that reads a signal before it sets it as Yosys builds it, and would confirm what no
    other simulator shows (L2 refuses such SystemVerilog). It can only confirm: a side that it shows to differ
    counts as not checked ("may be its own"), as it
    writes to another bit or word when an index is out of range, and takes a wrong branch of a
    `unique if`, or none, when two apply. So it cannot vouch for code that does either. If the source does neither, look at the step it names: the netlist may be wrong.
  - Outputs that are x are not compared. One that is x all the time, or a bit of one, counts as
    not checked too, and is named ("always x in simulation"). Often a register has neither a
    reset nor a start value. Give it one on both sides, in a copy of the golden. A state machine
    that leaves an unknown state by its `default` needs none.
  - How a simulation starts is mostly left out, as the proof does not model it. A difference
    that stays can still SKIP a correct design: one reset pin used as `posedge` and as
    `negedge` is active for one of the two from the start.
  - A simulator can be the odd one out: Icarus calls a function in an `assign` only when its
    arguments change, so one that reads another signal SKIPs, right or wrong.
  - L2b has no such check.
  Known cases: a negative VHDL constant next to a signed vector of more than 32 bits, signed
  `rem` and `mod`, a rotation by more than the length, and a Verilog literal without a size
  whose bit 31 is set (`32'h80000000` is fine) in an expression of more than 32 bits, and a
  comparison with an integer that the vector beside it cannot hold (`a < -200` for 8 bits).
  A SystemVerilog `unique`/`priority` is compared as it simulates, never as a
  don't-care. A construct slang is not known to represent SKIPs.
- A Verilog latch read in the block that holds it
  (`always @* begin if (en) t = d; y = t; end`) SKIPs: Yosys gives `y` the wrong
  value there. On a copy, move the read to its own `always @*` or `assign`.
  So does a multiplexer with a constant that a latch shares with something else
  (`assign y = rst ? 0 : d;` and `always @* if (en) q = y;`), if this Yosys makes the
  constant a reset of the latch: it then drops it from `y`. Assign `y` in an `always @*`.
- Verilog `full_case` on a combinational `case` that leaves values uncovered SKIPs:
  Yosys makes them don't-cares, simulation holds the old value. Add a `default`.
  `parallel_case` is ignored: the first match wins, as in simulation.
- A comparison with a constant that holds `x` (`a == 4'b1x01`) SKIPs: it is x in
  simulation, and the solver would take the x for a 0.
- A memory written on several clocks SKIPs: Yosys cannot build it.
- A design that GHDL analyses but cannot synthesise SKIPs. That may be an error in the
  design too, such as an index out of range or two drivers: L1 only analyses VHDL. A folder
  with whitespace in its path below the manifest's SKIPs L2b for VHDL (the GHDL plugin
  splits it) and L2 for SystemVerilog.
- L3b compares from `start_ps` to `end_ps`. If a simulation stops before that, or the two
  stop at different times and no `end_ps` is set, the window SKIPs. If one side changes in
  the very instant where the other stops, the signal SKIPs too: a simulator that stops on an
  edge may not have applied it. Set `end_ps` to end before it.
- In L3b `z` is not `x`, a weak `H` or `L` is 1 or 0, and `U` agrees with `x` and `z`. Reals
  are compared to 9 digits. A signal that is x all the time SKIPs.
- L3b compares times in steps of 1 ps, or finer if both files are. A side with a coarser
  `` `timescale `` had to round its own times.
- L3a compares the trace lines byte by byte, blanks at the end included.
- **L3** stops at `$stop` as at `$finish`, and a bench that runs for more than an hour is an
  error. Without a proof beside it, the bench must set the `params` of each side itself, on an
  instance (`#(.W(8))`, `generic map (W => 8)`, `defparam`) and to the value in the manifest.
  A value given by its place, or computed, is not checked.
- A Verilog memory that Yosys turns into registers (one with an async reset, for
  example) SKIPs if an index has more bits than it needs: Yosys cuts the index, so a
  write past the end would hit another word. Write `m[a[1:0]]` on a copy.
- A Verilog memory with a signed index SKIPs if a negative one, read as unsigned, is
  the number of a real word: simulation ignores that write, the netlist does not. Use
  an unsigned index, or a signed one with a bit to spare (an `integer` is fine).
- A Verilog array with several dimensions SKIPs if an index after the first can pass the
  end of its dimension: Yosys then takes a word of the next row. Make that size a power
  of two and use just the bits it needs.
- A Verilog write to `q[i -: n]` or `q[i +: n]` that may start below bit 0 with an
  unsigned `i` (`q[b -: 3]`, `q[b - 2 +: 3]`) SKIPs: Yosys loses the bits from 0 up as well,
  simulation writes them. Use a signed index, or one that cannot get there.
- A Verilog write to a part of a memory word that does not end at bit 0 (`reg [0:7] m [0:3]`,
  `reg [8:1] m [0:3]`) SKIPs: Yosys writes other bits. Declare the word as `[n:0]` on a
  copy, or write it whole.
- A Verilog function or task that uses what an earlier call left behind SKIPs, such as a
  function that does not set its result on every path: simulation returns the old value,
  Yosys an x. Set the result, and each local variable, first.
- `x` in a Verilog `case` item SKIPs on Yosys 0.63, which takes it as a wildcard.
- Some `for` loops in an `initial` SKIP on Yosys 0.63, which crashes reading them.
- A memory that two clocked blocks write SKIPs, also with `<=`: if both write one word at
  the same instant, nothing says which write is last. L2 does not look at the enables, so
  this also holds if they are never on together; only addresses that differ in a constant
  bit are accepted. Write it in one block.
- A clock or a reset that a block gives two values in one run
  (`begin g = 0; if (en) g = clk; end`) SKIPs: simulation may see both, the netlist has
  the last one only.
- A loop counter that several clocked blocks share SKIPs: give each block its own.
- A register written with `=` in one clocked block and read in another that may run at the
  same instant SKIPs, in Verilog and SystemVerilog, also if the value gets there through an
  `assign`, a port or a memory. It is a race: the reader sees the old value or the new one,
  whichever block a simulator runs first, and a netlist has only the old one. Write it with
  `<=`. A temporary that only its own block reads, or a reader on the opposite edge of the
  same clock, is no race. Different clocks count as able to change together, and so do a
  clock and an asynchronous reset: a reader on the opposite edge is only safe if it does
  not read the register while the reset that writes it is active.
  A latch reads when it opens, and is read like the register behind it while it is open.
- A VHDL `shared variable` that one process sets and another uses SKIPs for the same reason
  (`--std=93`; later standards want a protected type). Use a signal. Only a single `if
  rising_edge(clk)` against a single `if falling_edge(clk)` of the same clock is accepted,
  and that clock must be a plain signal, not a record field or a bit.
- A Verilog name that leads into an instance (`u.count`) SKIPs: Yosys does not look inside,
  but makes a wire of that name that nothing drives. Use a port. Names into a generate
  block are fine.
- **Verilog that simulates differently from its synthesis** SKIPs if the netlist check above
  sees the difference. If it does not, or the side could not be simulated, the design is compared as
  synthesised: an incomplete sensitivity list, a signal read before the same
  combinational block assigns it, a function called in an `assign` that reads a
  signal it is not given, an `always @*` that reads nothing that changes (`always @* y = 1;`
  never runs, so `y` stays x: use `assign`) or only signals with a start value (it then
  does not run before one of them changes), or code
  under `translate_off`. L2b likewise checks
  an assertion ahead of the assignment with the value assigned later. L2 can PASS while
  simulation differs, so run L3 too. In SystemVerilog the first four SKIP.
- **`SYNTHESIS` and `YOSYS`**: Yosys defines both, simulators neither, and other synthesis
  tools only the first. If the sources ask for one of them, L2 proves the design with and
  without it, and reports the worst verdict and which version it was. If they ask for
  `__ICARUS__`, or for a name that Verilator defines (`VERILATOR`, `VERILATOR_TIMING`,
  `verilator`, `verilator3`, `SYSTEMVERILOG`; all are set together), L2 also proves the design as
  that simulator reads it. Code that only the simulator can read SKIPs ("what only VERILATOR
  reads"). Names of other simulators (`MODEL_TECH`, `VCS`) are never set. The other layers read
  the design with `SYNTHESIS` and `YOSYS` defined.
- **Libraries**: all VHDL of a side is analysed into `work`. A design that names another library of
  its own (`library mylib; use mylib.pkg.all;`) cannot be read. On a copy, replace that name
  by `work`.
- **`$error` and `$fatal`** as a statement in a Verilog module: Yosys has neither, so L1 and L2
  stop. `` `ifndef SYNTHESIS `` does not help, as L2 reads that version too. Use `$display` on a copy.
- **X / undefined**: faithful synthesizable RTL must not depend on `x` / `'U'`. Where
  the golden is x (a division by zero, an index out of range), the candidate may be
  anything. If the candidate has an x of its own, PASS also needs a proof that it is x
  only where the golden is; else the result is BOUNDED, or FAIL if an output shows it.
  An x in the condition of an `if` or `case` is no don't-care: simulation takes the
  `else` or `default`, and so must the candidate. A write at an index that is x writes
  nothing, a read at one gives x, and a latch whose enable is x keeps its value. That
  holds for Verilog and SystemVerilog; a `casex` that may see an x SKIPs. A VHDL golden needs this proof only
  if it writes a value such as `'X'` or `'-'` itself: the x GHDL gives an unused code of an
  enum is never seen in simulation. A VHDL signal or variable that nothing sets is 'U',
  which a condition takes for neither '0' nor '1': if it may reach an output, L2 SKIPs.
  Where both sides can be x, the netlists may pass it on differently from simulation:
  a candidate that differs only in being x, or only after an x decided a condition, is
  then a SKIP. Run L3 for those.
  These searches are slow and stop after a minute; a BOUNDED then says for how many
  of its steps x was checked. Quote that too.

If a module only proves under constrained inputs, the divergence lives in
unreachable or don't-care space. **Record it, don't hide it.**

## Deliverables (the evidence packet)

1. Translated RTL (committed, human-reviewed).
2. Parity manifest(s) plus the exact command that produced the proof.
3. Per-layer verdict for every layer that ran.
4. The assumptions the proof relied on (above).
5. Known-BOUNDED modules, why, and the path to full closure.
6. Wrappers and testbenches created; layers skipped and why.

## Limits

- **Formal SEC** covers synthesizable RTL with mappable state. Timer- or
  counter-gated FSMs and differing state encodings may not close under
  `equiv_induct`. Without a counterexample that is a SKIP, neither proven nor refuted; set
  `formal.bounded_depth` for a BOUNDED result.
- **A search for a counterexample** stops after `formal.search_timeout_s` (600 s, and at most
  60 s without `formal.bounded_depth`). Shorter ones then look for a difference; if they find none,
  that is a SKIP which names the time. Memories with byte enables are slow. Raise the time, or
  lower `formal.bounded_depth`.
- **A comparison of an input written in two ways** (`i > 3` here, `i <= 3` with the arms swapped
  there) may SKIP: an x in the input gives x in one and not in the other. Write it as the golden
  does.
- **Extended identifiers** (`\in\`): GHDL 6.0.0 writes them as Verilog that no tool can read, and
  L2 SKIPs. Use a newer build, such as that of the OSS CAD Suite.
- A port of another width, or a parameter in the manifest that the design does not have,
  SKIPs L2, and the RESULT is INCOMPLETE if no other layer FAILs.
- **Area**: a proof says nothing about it. A proven translation can need several times the LUTs of
  the original (see [vhdl_to_verilog.md](vhdl_to_verilog.md), section 2). Synthesise both sides,
  from their own sources, with the tool of your target.
- **L4** counts cells, not wires or memories, for information (INFO): the counts never decide a RESULT.
  It is not area either. Nothing is mapped to a technology, a cell counts as one however wide it is, and
  a VHDL side is counted as GHDL's netlist, which can itself be several times larger than what
  the target's tool makes of the VHDL. A side that cannot be synthesised is still an ERROR, and a
  missing tool a SKIP.
- **Record-flattened interfaces** need a wrapper — see
  [interface_contract.md](interface_contract.md).
- **`eqy` engine** is disabled: every proof SKIPs until it is verified.
- **Verdicts are parsed from tool output, not exit codes.** Some builds
  (notably `yowasp-yosys`) exit 0 even when a check fails, so an exit-code-only
  gate can report a false proof. Each verdict is read from a file holding only
  the deciding command's output, so a file name or `$display` that prints the
  verdict text cannot fake one.

## Working bottom-up, and when the proof is too expensive

Prove **leaf modules first, then upward**. `formal.modules:` is a list of
independent proof obligations, so a design is proven module by module:
`equiv_induct` closes easily on leaves and struggles on deep FSMs, and a
failure at the top of a proven hierarchy is a composition problem rather than a
hunt through the whole design.

**Proven modules are not a proven design.** A proof of a module says nothing about how its parent
connects it: a swapped port, a wrong parameter or a tied input there is found by no proof of the
leaves. So list the real top in `formal.modules:` too. L2 flattens it, and that proof
covers the connections. If it does not close, say that the connections are not proven, name what else
looked at them (L0 of the top, simulation of the whole design, `iverilog -Wall`), and do not
call the design proven.

Faithful translation (same FSM encoding, widths,
reset kind) is what keeps each step push-button.

When a proof is too expensive, reduce it honestly rather than hiding it:

| Want | Do | Verdict |
| --- | --- | --- |
| Prove only some modules | list just those under `formal.modules:` | PASS for what ran |
| Accept bounded evidence | set `formal.bounded_depth: N` | BOUNDED |
| Cheaper induction | lower `induct_depth`, trim `param_sets` | PASS if it still closes |
| Run a subset of layers | `parity.py m.yml --only L0,L1,L3a` | per layer |
| Check contracts only | `parity.py m.yml --only L2b --expect incomplete --strict` | **INCOMPLETE** |
| Defer the cost | sim layers locally, formal in CI with `--strict` | full proof in CI |
| Skip the proof entirely | `formal: {enabled: false}` | **N/A**; the RESULT is SIMULATED |

A disabled or unconfigured layer reports **N/A**, never PASS, and a run with no
formal proof is **SIMULATED** at best, never PASS: *"NO formal proof ran - simulation
evidence only."* That is the honest outcome of skipping it. Simulation
agreement is evidence; it is not equivalence.

## L2b: properties vs equivalence

L2b asks *"does this side satisfy its stated contract?"* — not *"do the two
sides agree"*. It is a different claim and never enters the equivalence
verdict: two sides can satisfy the same weak contract and still differ, and a
golden can violate a contract while being perfectly equivalent to its
candidate. Its value is **localization** (which side broke the contract) and
reaching an unbounded result where SEC stalls at BOUNDED on differing state
encodings.

Properties attach through a harness module wrapping the unmodified DUT, named
by `<side>_top`. Cross-language use means **two** harnesses, and nothing proves
they state the same contract — review them side by side. The `params` of a side reach its
harness, but not the design inside unless the harness passes them on.

Its real hazard is proving *nothing* and reporting success: an unread property
file, PSL outside the supported subset, a `<side>_top` with no properties under
it. A solver proves an empty conjunction happily. Hence:

- `expect_asserts` is **mandatory**; the assert-cell count of the prepared
  design is checked against it and a mismatch is FAIL.
- `single_clock: true` is **mandatory**; the engine models one global clock
  step, so multi-clock, dual-edge and async designs are out of scope rather
  than silently mis-modelled.
- Engine is the built-in `sat` only. Missing VHDL/PSL support SKIPs that side,
  and the other side still runs.

Full key reference: [../templates/parity_manifest.yml](../templates/parity_manifest.yml).
