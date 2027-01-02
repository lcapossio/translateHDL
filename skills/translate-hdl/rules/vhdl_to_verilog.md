# VHDL → Verilog-2001 translation rules

The prime directive: **translate faithfully and preserve state.** A faithful,
register-for-register translation is what lets Layer 2 (formal SEC) close
automatically. Clever rewrites that change the state encoding turn a push-button
proof into an unprovable mess. When in doubt, mirror the original structure.

## 1. The two-process pattern (the backbone)

Most SpaceWire-Light-style VHDL uses a clocked + combinational two-process FSM
with a record of registers `r`, a variable `v := r`, and `rin <= v`:

```vhdl
signal r, rin : regs_type;
process (r, rst, ...) is
    variable v : regs_type;
begin
    v := r;
    ... -- compute next state into v
    if rst = '1' then v := regs_reset; end if;
    -- drive outputs from r (registered) ...
    rin <= v;
end process;
process (clk) is begin
    if rising_edge(clk) then r <= rin; end if;
end process;
```

Translate it to a Verilog combinational block writing mirror variables `v_*`,
plus a clocked block:

```verilog
reg [W-1:0] state, v_state;          // one pair per register field
always @* begin
    v_state = state;                 // v := r
    ... // compute next state into v_*
    if (rst) begin v_state = RESET; ... end
    // drive outputs from the REGISTERED names (state, ...), mirroring VHDL's r
end
always @(posedge clk) begin
    state <= v_state;                // r <= rin
end
initial begin state = RESET; ... end // mirror the VHDL signal init values
```

Rules:
- One `v_<field>` per record field. Keep field names.
- Outputs that VHDL drives from `r.x` must be driven from the **registered** reg
  `x` in Verilog, *not* `v_x`. (See spwlink.v outputs — they read `state`,
  `tx_credit`, etc., never the `v_` mirrors.) Getting this wrong is the classic
  one-cycle-off bug; formal SEC will catch it, but get it right by construction.
- Reproduce the VHDL signal initializer as a Verilog `initial` block so power-on
  state matches (and so `equiv_induct` starts from the same reset state).
- A signal **without** an initializer starts at the leftmost value of its type
  (`T'left`): `integer range 3 to 12` at 3, `7 downto 0` at 7, `positive` at 1.
  Give the Verilog register that value too, unless it is 0 or a `'U'`.
- GHDL makes one register of a record. If the proof then does not close ("unproven
  $equiv", no counterexample), give the translation a wire of the record's name with all
  fields, **the last one first**. It changes nothing and shows the proof what belongs
  together: `wire [4:0] r = {dat, cnt};` for a record of `cnt`, then `dat`.
- Give a `default` to a `case` on an enum state with unused codes, and let it set **every**
  register the block sets, not only `state`. Else the proof has to compare what
  the two sides do from a state that none of them reaches, and may not close.

## 2. Records → flattened ports

Verilog-2001 has no record type. Flatten each record port into individual ports
named `<record>_<field>` and keep direction. Document the mapping (see
[interface_contract.md](interface_contract.md)); it also feeds the manifest
`interface.port_map` and any formal wrapper.

```
linki : in spw_link_in_type;   -->   input wire linki_linkstart,
                                      input wire linki_autostart, ...
```

### Arrays of records: bit order and area

A Verilog-2001 port cannot be an array: an array port becomes one vector. L2 compares it with
the vector GHDL makes, so pack it in the same order (seen with GHDL 6.0.0):

- The **leftmost element is in the top bits**, whatever its index. Of elements of `W` bits,
  element `i` starts at bit `(R-i)*W` for `L to R`, and at `(i-R)*W` for `L downto R`. This holds
  for each level of nesting. With two dimensions, the last index moves fastest.
- The **first field of a record is in the bottom bits**. A SystemVerilog `struct packed` has it
  in the top bits, so declare the fields there in reverse.

With a wrapper with `std_logic_vector` ports on the VHDL side you choose the order; write it in
the interface contract. L2 then also simulates the golden next to its netlist, which it cannot do
with an array port (the RESULT is INCOMPLETE).

**Read with one select per VHDL index, not at one computed bit offset.** All of these are
equivalent to `bus_i(n).cfg(w)`, but not equally large:

```vhdl
type words_t is array (0 to 7) of std_logic_vector(31 downto 0);
type rec_t is record cfg : words_t; pad : std_logic_vector(210 downto 0); end record;
type recs_t is array (0 to 15) of rec_t;      -- 467 bits each
```
```verilog
wire [3:0] nr = 4'd15 - n;                    // both arrays are `0 to N`
wire [2:0] wr = 3'd7 - w;

assign q = bus_i[nr*13'd467 + {wr, 5'd0} +: 32];   // large: a shifter over the whole vector

wire [466:0] r = bus_i[nr*13'd467 +: 467];    // small: the record,
assign q = r[{wr, 5'd0} +: 32];               // then the word
```

| Read | LUTs |
| --- | --- |
| the VHDL | 1,088 |
| one computed offset | 6,496 |
| record, then word | 1,088 |
| a table: `wire [31:0] word [0:127]`, with `assign word[8*i+j] = bus_i[(15-i)*467 + (7-j)*32 +: 32];` in two `generate` loops, read as `word[{n, w}]` | 1,088 |
| SystemVerilog: `struct packed {logic [210:0] pad; logic [0:7][31:0] cfg;} rec_t`, `input rec_t [0:15] bus_i`, read as `bus_i[n].cfg[w]` | 1,088 |

Vivado 2025.2, `synth_design -mode out_of_context`, xc7a100tcsg324-1. That is one design and one
tool: measure yours. L2 proves the three Verilog reads; the SystemVerilog one was only simulated.

An index outside the array is an error in VHDL. In the flat vector it can read a part of another
element without a sign of it. Keep the guards of the VHDL.

**Arrays sized for the maximum** (reported in issue #3; no small example shows it yet). The VHDL
loops over `0 to nslaves-1`; a translation that declares and indexes all 16 slots gave an APB
bridge with 2 slaves 415 LUTs against 159 (Vivado 2024.2), and 173 with the loop over `nslaves`
and the unused slots tied to 0. So keep the bounds of the VHDL loops. Tie off a slot only where the
VHDL cannot read it: with overlapping address ranges it may. Prove every configuration again
after that, and measure it.

## 3. Types and arithmetic

| VHDL | Verilog-2001 |
| --- | --- |
| `std_logic` / `std_ulogic` | 1-bit `wire`/`reg` |
| `std_logic_vector(N-1 downto 0)` | `[N-1:0]` |
| `unsigned`/`signed` (numeric_std) | plain vectors; use `$signed` only where VHDL was `signed` |
| `to_unsigned(K, n)` | sized literal `n'dK` |
| `x + to_unsigned(8, x'length)` | `x + 6'd8` (match the width!) |
| `bool_to_logic(cond)` | `(cond)` used directly as a 1-bit value |
| enumerated `state_type` | `localparam` one-hot/binary codes; keep the **same** encoding the synthesizer would pick, or set it explicitly on both sides |

Width discipline: VHDL `unsigned` arithmetic wraps at the declared width.
Replicate widths exactly (`reg [5:0] tx_credit;` for a `unsigned(5 downto 0)`),
so wrap/truncation behavior is identical — formal SEC checks this bit-for-bit.

## 4. Generics → parameters

VHDL `generic` integers become Verilog `parameter`s with the same name and
default. **Real-valued generics have no Verilog-2001 equivalent** — precompute
them into integer parameters (spacewire turns `sysfreq`/`txclkfreq` reals into
`RESET_TIME`/`DISCONNECT_TIME`/`DEFAULT_DIVCNT`). Document the precomputation and
choose the parameter sets in the manifest so every used configuration is proven.

## 5. Reset

Match reset *kind* exactly: VHDL synchronous reset (`if rst=… inside rising_edge`
or applied to `v` before `rin<=v`) → Verilog synchronous reset inside
`always @(posedge clk)` (or in the `always @*` writing `v_*`). Async reset
(`if rst then … elsif rising_edge`) → `always @(posedge clk or posedge rst)`.
A sync-vs-async mismatch is a real functional difference and SEC will fail.

## 6. After translating — prove it

1. Add/extend a parity manifest (see [../templates/parity_manifest.yml](../templates/parity_manifest.yml)).
2. `python scripts/parity.py <manifest>.yml --strict` in an env with the full
   toolchain. Layer 2 PASS = formally equivalent. Don't declare done on
   simulation alone.
3. Measure the area of both sides with the tool of your target. A proof says nothing about
   it, and nor do L4's cell counts.

See also [pitfalls.md](pitfalls.md) for the sharp edges.
