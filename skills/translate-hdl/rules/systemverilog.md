# SystemVerilog translation rules (as source or target)

What SystemVerilog adds to the other guides. Read
[vhdl_to_verilog.md](vhdl_to_verilog.md) or
[verilog_to_vhdl.md](verilog_to_vhdl.md) first: the prime directive, reset,
width and initial-value rules there apply unchanged. Worked fixtures:
`tests/fixtures/svpkt/` (SystemVerilog to Verilog-2001 and to VHDL) and
`tests/fixtures/counter/counter.sv` (VHDL to SystemVerilog).

## 1. Construct map

| SystemVerilog | Verilog-2001 | VHDL |
| --- | --- | --- |
| `logic` | `wire` if assigned, `reg` if written in a block | `std_logic` / `std_logic_vector` |
| `bit`, `int`, `byte` (2-state) | sized `reg`; mind the sign (`int`, `byte` are signed) | `unsigned` / `signed` of the same width |
| `always_ff @(posedge clk)` | `always @(posedge clk)` | `rising_edge(clk)` process |
| `always_comb` | `always @*`, every output defaulted first | `process (all)` or concurrent |
| `typedef enum logic [n:0]` | `localparam` codes, **same values** | constants of the same width, or an enumeration (changes the encoding: L2 may only reach BOUNDED) |
| `struct packed` | one vector, **first field in the MSBs** | record inside, `std_logic_vector` at the ports |
| packed / unpacked array | vector / `reg [..] m [0:N-1]` | array type |
| `package` | `localparam`s, or an `` `include `` file | package |
| `interface` + modport | one wire per signal, `<instance>_<signal>` | signals or records |
| `'0`, `'1`, `W'(x)` | `{W{1'b0}}`, `{W{1'b1}}`, explicit resize | `(others => ...)`, `resize` |
| `x++`, `x += y` | blocking `x = x + y` | variable `:=` |
| `unique` / `priority` | drop the keyword, keep the arm order (see 3) | `case` / `if` chain |

- `.name` and `.*` connections: write every connection out by name.
- `parameter type T` has no Verilog-2001 equivalent: use a width parameter, or
  one module per type in use.
- Keep generate scope and register names. Name an interface instance's signals
  `<instance>_<signal>`: L2 pairs `bus.acc` with `bus_acc`.
- With SystemVerilog as the **target**, prefer `logic`, `always_ff`,
  `always_comb` and enums with explicit values that match the original's codes.

## 2. Ports

A packed struct port is a single port of the struct's full width everywhere in
the ladder. Give the translated module one vector of that width, commented with
the field layout. To split it into one port per field instead, wrap the golden
side as in [interface_contract.md](interface_contract.md).

An interface port on the *top* module is rejected. Write a wrapper module with
plain ports, add its file to that side's `sources` and make it that side's `top`
(and `golden_top`/`candidate_top`). The `wrapper:` key alone is not enough: only
L2 reads it, so L0, L1 and L4 would still elaborate the interface-port module.
Interfaces below the top are fine.

## 3. How the ladder reads it

- **Formal, lint, L0, L4**: `read_slang` (yosys-slang) inside Yosys. YoWASP
  builds include it; other builds load it as a plugin. Without it these layers
  SKIP. Yosys' own `read_verilog -sv` is not used: it rejects a package import
  in a module header, among others.
- The proof is about the netlist slang builds. L2 simulates the source next to it (a
  sample, see [proof_discipline.md](proof_discipline.md)). Name slang in the report.
- `unique` and `priority` are compared as they simulate: an uncovered value holds
  the register, the first matching arm wins. The harness removes the "don't care"
  marks slang derives from them. A translation that relies on such a don't-care
  therefore FAILs; cover every value or add a `default`.
- A value held by `always_comb` or `always_latch` (a `case` that misses a code
  and has no `default`) is compared as the latch it simulates as, also under a
  nested `if` or `case`.
- Hints for implementation tools (`ram_style`, `keep`, `ASYNC_REG`, `mark_debug`,
  `X_INTERFACE_INFO`, `full_case`, ...) are accepted and change nothing.
- **Simulation (L3)**: Icarus `-g2012`, which covers less of the language (no
  interfaces). Sources slang accepts and Icarus does not SKIP L3, so the run is
  INCOMPLETE; with a `cocotb_bench` they FAIL it. Then leave out the
  `simulation` section; L2 does not depend on it. L2 checks such a side against its
  netlist with Verilator; without it, the run is INCOMPLETE too, as it is with an unpacked
  array port on the top, which needs a wrapper with one vector for it. Assertions are
  switched off there; L2b is for those.
- All of a side's files are one compilation unit, in manifest order: a
  `` `define `` carries into the files after it, in slang and in Icarus.
- Give a register its power-on value in its declaration. slang rejects an
  `initial` block that writes an interface signal.
- A parameter in the manifest must be a real parameter of the top. slang would
  silently ignore a wrong name or a `localparam`, so the harness checks each
  override and fails. Integers must fit in signed 32 bits (slang cuts wider ones);
  set a wider value in a wrapper. A value its parameter cannot hold (18 for four
  bits, 5 for an enum without that code) fails too. Give an enum parameter its
  integer value; its type must be declared outside the module. String values: letters, digits and `_ . + : / = , -`.
- L0 and L1 elaborate with the side's `params`, else with the first
  configuration under `formal.modules` for its top.
- Paths with whitespace below the manifest's directory are not accepted.
- **L2b**: immediate `assert`/`assume`, as for Verilog. `expect_asserts` still
  decides whether anything was read.

## 4. What can be proven

slang drops some constructs from the netlist without an error, so the harness
accepts only those listed in `scripts/sv_ast.py`. Any other SKIPs L0, L1's
structural check, L2, L2b and L4, naming the construct. That is no verdict on the
design: rewrite the construct on a copy of the golden, or leave the module
unproven and say so.

The Yosys in use is tested first: the slang in Yosys 0.63 inverts comparisons such
as `a[1:0] < 4'd12` and drops a register that only its async reset sets. Such a
version SKIPs every SystemVerilog design. 0.72 is fine.

| Refused | Write instead |
| --- | --- |
| `$readmemh`, `$sreadmemh`, `$sformat`, `$swrite`, `$random`, ... | an array or string literal: `initial rom = '{8'h11, 8'h22, ...};` |
| `case`, or a condition that could be x, in an `initial` block or a function it calls | `if ... else` on parameters or 2-state variables (`int`, `bit`) |
| an unpacked struct or union without an initialiser, also as a function's return value (defaults of its members are lost) | `struct packed`, or `s_t s = '{...};` |
| a constant call of a function that keeps a static variable between calls | `function automatic` |
| a function without `automatic` that may return before its result is set whole (also one that sets it bit by bit in a loop), or uses it earlier | `function automatic`, or set the result first |
| `always @(...)` without an edge whose list lacks a signal the block reads, also inside a function it calls, or never changes; `always @*` that reads no signal | `always_comb` |
| `always @*` or `always @(...)` that waits only for signals with a start value (an initialiser, an `initial` block, a 2-state type): it does not run at time 0 | `always_comb` |
| a clocked write to an unpacked array at a signed index that may be negative and, read as unsigned, names a real word | an unsigned index, or one more bit |
| a write to `q[i +: n]` with an unsigned `i` that a subtraction may take below 0 | a signed `i` |
| a function that reads a signal of its module (or another bit or element of the one it is given), called in an `assign`, a net declaration, a port connection or a clock edge; such a task called in `always_comb` | pass the signal as an argument |
| a signal read before the same combinational block assigns it, also through `<=`, a static variable of a function, or a held value that is set again later | assign it first, with `=`; move the read of a held value to its own block |
| an assertion that reads a signal before the same combinational block sets it | set it first |
| a recursive function without `automatic` | `function automatic` |
| `ref` arguments, and `inout` ones on the slang in 0.72 | `input` and `output` arguments, or the return value |
| an assignment to `{<<n{...}}` with n above 1 | one assignment per slice |
| an assignment to `{>>{...}}` or `{<<{...}}` from a value of another width, or one the harness cannot tell | a value of the same width, or a plain `{p, q} = ...` |
| a module with ports but no contents | its real source, or a model of it |
| `fork` in an `initial` block | `begin ... end`, or a declaration initialiser |
| `@(...)`, `wait` or `#` inside a statement or `initial` | a counter or extra registers |
| an assignment in an assertion's action block | an `if` beside the assertion |
| a function with side effects after `&&`, `||` or in `?:` | call it first, then use the result |
| a side effect in a `case` item or in `inside` | assign first, then compare |
| a side effect in the index of a compound assignment: `m[j++] += 3` | `m[j] += 3; j++;` |
| an x that ends in a 2-state type (`int`, `bit`), where simulation makes it 0, also through an output port or argument: an `'x`, a division or modulo by a variable, an index that can be out of range, a local variable or function result that is not always set | `logic`, guard the divisor or index, or set it first |
| an array of a 2-state type read with an index that can be out of range | an array whose size is a power of two, or a guard |
| a start value other than 0 for a latch in `always_comb` | `always_latch` |
| a latch whose enable comes over a wire or from another block, while the data comes from registers | compute the enable in the block of the latch |
| a port or modport port that is not one whole signal: `input .i({p, q})`, `.q(bus[3:0])` | a signal of its own |
| an attribute that is not a known hint for implementation tools, such as `init` or `blackbox` | remove it, or write what it does |
| `repeat`, `do ... while`, `disable`, `force` | a `for` or `while` loop, `break`, an `if` |
| `iff` in an event control, `edge` | an enable inside the block |
| `wand`, `wor`, `tri0`, `tri1`, `supply0`, `supply1`, drive strengths | the logic they stand for |
| DPI imports, array and enum methods, classes, `$rose`, `$fell`, `$stable`, `$changed`, `$sampled` | RTL functions |
| `$info` and similar outside a procedural block | an `initial` block |

`#` delays on a continuous assignment, and `q <= #1 d` in a clocked block, are
accepted and ignored, as in Verilog. They SKIP where they decide what a register or a latch
samples: on a clock, or on some registers of a latch only. `$display` and similar are ignored.
Legal code that the slang in use cannot build SKIPs, such as a register clocked on
both edges or, on 0.72, one with both an asynchronous set and reset. Code it finds
wrong FAILs.
A combinational loop FAILs L1 and SKIPs L2.
A static variable inside a function called in an `assign` that keeps its value between
calls is x in the netlist, so no translation can be proven: it SKIPs, FAILs or is BOUNDED,
which then says nothing.
Code between `// synopsys translate_off` and `translate_on` is not compared.
To support another construct, add it to `sv_ast.py` with a test that proves a
right translation and refutes a wrong one.
