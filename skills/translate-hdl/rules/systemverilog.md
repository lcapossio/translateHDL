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
- slang is part of what the proof trusts. Say so in the report.
- `unique` and `priority` are compared as they simulate: an uncovered value holds
  the register, the first matching arm wins. The harness removes the "don't care"
  marks slang derives from them. A translation that relies on such a don't-care
  therefore FAILs; cover every value or add a `default`.
- `$readmemh` / `$readmemb`: older slang versions silently ignore the call, so a
  design that uses one SKIPs instead of comparing uninitialised memories. Give the contents as an
  array initialiser (`initial rom = '{8'h11, 8'h22, ...};`) to prove it.
- **Simulation (L3)**: Icarus `-g2012`, which covers less of the language (no
  interfaces). Sources slang accepts and Icarus does not SKIP L3, so the run is
  INCOMPLETE; with a `cocotb_bench` they FAIL it. Then leave out the
  `simulation` section; L2 does not depend on it.
- All of a side's files are one compilation unit, in manifest order: a
  `` `define `` carries into the files after it, in slang and in Icarus.
- Give a register its power-on value in its declaration. slang rejects an
  `initial` block that writes an interface signal.
- A parameter in the manifest must be a real parameter of the top. slang would
  silently ignore a wrong name or a `localparam`, so the harness checks each
  override and fails. Integers must fit in signed 32 bits (slang cuts wider ones);
  set a wider value in a wrapper. String values: letters, digits and `_ . + : / = , -`.
- L0 and L1 elaborate with the side's `params`, else with the first
  configuration under `formal.modules` for its top.
- Paths with whitespace below the manifest's directory are not accepted.
- **L2b**: immediate `assert`/`assume`, as for Verilog. `expect_asserts` still
  decides whether anything was read.
