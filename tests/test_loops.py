"""Combinational loops found statically (hdl/loops.py) and reported by the RTL check."""

from pathlib import Path

from q3tui.hdl.filelist import filelist_from_files
from q3tui.hdl.parse import parse_design

CHILD = """
module busy_unit(input logic i_valid, input logic i_stall, output logic o_req, output logic o_busy);
  assign o_req = i_valid && !i_stall;
  assign o_busy = o_req;
endmodule
"""


def _loops(tmp_path: Path, top_src: str, top: str = "top") -> list[dict]:
    (tmp_path / "busy_unit.sv").write_text(CHILD)
    (tmp_path / "top.sv").write_text(top_src)
    parsed = parse_design(filelist_from_files([tmp_path / "busy_unit.sv", tmp_path / "top.sv"]), top)
    assert parsed.ok, parsed.diagnostics
    return parsed.comb_loops


def test_a_loop_through_an_instance_and_the_parent_is_found(tmp_path):
    loops = _loops(tmp_path, """
module top(input logic clk, input logic v, output logic req);
  logic busy, stall;
  assign stall = busy;
  busy_unit u(.i_valid(v), .i_stall(stall), .o_req(req), .o_busy(busy));
endmodule
""")
    assert len(loops) == 1
    sig = loops[0]["signals"]
    assert {"top.stall", "top.busy", "top.u.o_req"} <= set(sig)
    assert any(f.endswith("busy_unit.sv") for f, _ in loops[0]["where"])


def test_registers_loop_variables_and_bits_of_one_vector_are_not_loops(tmp_path):
    loops = _loops(tmp_path, """
module top(input logic clk, input logic v, input logic [3:0] g, output logic req, output logic [3:0] b);
  logic busy, busy_q;
  always_ff @(posedge clk) busy_q <= busy;
  busy_unit u(.i_valid(v), .i_stall(busy_q), .o_req(req), .o_busy(busy));
  integer i;
  always_comb begin
    b[3] = g[3];
    for (i = 2; i >= 0; i = i - 1) b[i] = g[i] ^ b[i + 1];
  end
endmodule
""")
    assert loops == []


# -- FR-04 R9: what an assignment writes is its left side's variables, not the expressions that select where -----------------------------------

FR04_WR_CTX = """
module top(input logic clk, input logic rst_n, input logic i_aw_rd_valid, input logic i_pch_pop_stop, output logic o_ready);
  logic [3:0] reg_ctx_valid, w_ctx_valid_nxt;
  logic [1:0] reg_ctx_alloc_ptr, w_ctx_alloc_ptr_nxt;
  logic w_aw_ready, w_aw_take;
  always_comb begin
    w_aw_ready = ~reg_ctx_valid[reg_ctx_alloc_ptr] & ~i_pch_pop_stop;
    w_aw_take  = i_aw_rd_valid & w_aw_ready;
  end
  always_comb begin
    w_ctx_valid_nxt = reg_ctx_valid;
    w_ctx_alloc_ptr_nxt = reg_ctx_alloc_ptr;
    if (w_aw_take) begin
      w_ctx_valid_nxt[reg_ctx_alloc_ptr] = 1'b1;
      w_ctx_alloc_ptr_nxt = reg_ctx_alloc_ptr + 2'd1;
    end
  end
  always_ff @(posedge clk or negedge rst_n)
    if (!rst_n) begin reg_ctx_alloc_ptr <= '0; reg_ctx_valid <= '0; end
    else begin reg_ctx_alloc_ptr <= w_ctx_alloc_ptr_nxt; reg_ctx_valid <= w_ctx_valid_nxt; end
  assign o_ready = w_aw_ready;
endmodule
"""


def test_a_register_used_as_the_index_of_a_write_closes_no_loop(tmp_path):
    """FX1B ddrc_fe (FR-04 §2.4): `w_ctx_valid_nxt[reg_ctx_alloc_ptr] = 1'b1` under `if (w_aw_take)` made reg_ctx_alloc_ptr a written signal,
    which closed `w_aw_take → reg_ctx_alloc_ptr → w_aw_ready → w_aw_take`; the pointer is a register."""
    assert _loops(tmp_path, FR04_WR_CTX) == []


def test_an_index_computed_from_the_vector_it_writes_into_is_still_a_loop(tmp_path):
    loops = _loops(tmp_path, """
module top(input logic [3:0] a, input logic x, output logic [3:0] o);
  logic [3:0] v;
  logic [1:0] idx;
  always_comb idx = v[1:0];
  always_comb begin v = a; v[idx] = x; end
  assign o = v;
endmodule
""")
    assert len(loops) == 1 and set(loops[0]["signals"]) == {"top.v", "top.idx"}


def test_selectors_inside_a_member_access_and_a_concatenation_are_sources_not_targets(tmp_path):
    assert _loops(tmp_path, """
module top(input logic clk, input logic t, output logic [7:0] o);
  typedef struct packed { logic [3:0] v; logic [3:0] w; } s_t;
  s_t s, s_nxt;
  logic [1:0] reg_p;
  logic [3:0] u, u_nxt;
  logic g;
  always_comb g = s.v[reg_p] | u[reg_p] | t;
  always_comb begin
    s_nxt = s; u_nxt = u;
    if (g) begin s_nxt.v[reg_p] = 1'b1; {u_nxt[reg_p], s_nxt.w[reg_p +: 1]} = 2'b11; end
  end
  always_ff @(posedge clk) begin s <= s_nxt; u <= u_nxt; reg_p <= reg_p + 2'd1; end
  assign o = {s.v, u};
endmodule
""") == []


# -- FR-13 A: inside one procedural block a read after an assignment reads the value just assigned, not the block's output -------------------

FR13_RX = """
module top(input logic clk, input logic rst_n, input logic i_pop, input logic i_acc, input logic i_commit, input logic i_abort,
           output logic [1:0] o_full);
  logic [1:0] reg_row_full, reg_row_cmt, w_row_full_nxt, w_row_cmt_nxt;
  logic reg_row_rsel, reg_row_wsel;
  always_comb begin : p_com_row
    w_row_full_nxt = reg_row_full;
    w_row_cmt_nxt  = reg_row_cmt;
    if (i_pop & reg_row_full[reg_row_rsel]) begin
      w_row_full_nxt[reg_row_rsel] = 1'b0;
      w_row_cmt_nxt[reg_row_rsel]  = 1'b0;
    end
    if (i_acc) w_row_full_nxt[reg_row_wsel] = 1'b1;
    if (i_commit) w_row_cmt_nxt = w_row_full_nxt;
    if (i_abort) w_row_full_nxt = w_row_full_nxt & w_row_cmt_nxt;
  end
  always_ff @(posedge clk or negedge rst_n)
    if (!rst_n) begin reg_row_full <= '0; reg_row_cmt <= '0; reg_row_rsel <= 1'b0; reg_row_wsel <= 1'b0; end
    else begin reg_row_full <= w_row_full_nxt; reg_row_cmt <= w_row_cmt_nxt; reg_row_rsel <= ~reg_row_rsel; reg_row_wsel <= ~reg_row_wsel; end
  assign o_full = reg_row_full;
endmodule
"""

FR13_CSA = """
module top(input logic [31:0] i_rows, output logic [7:0] o_sum, output logic [7:0] o_carry);
  localparam int N = 4, W = 8;
  logic [W-1:0] w_csa_sum, w_csa_carry, w_csa_xor, w_csa_maj;
  always_comb begin : p_com_csa
    w_csa_sum   = i_rows[0+:W];
    w_csa_carry = i_rows[W+:W];
    w_csa_xor   = '0;
    w_csa_maj   = '0;
    for (int term_idx = 2; term_idx < N; term_idx++) begin
      w_csa_xor   = w_csa_sum ^ w_csa_carry ^ i_rows[term_idx*W+:W];
      w_csa_maj   = (w_csa_sum & w_csa_carry) | ((w_csa_sum | w_csa_carry) & i_rows[term_idx*W+:W]);
      w_csa_sum   = w_csa_xor;
      w_csa_carry = {w_csa_maj[W-2:0], 1'b0};
    end
  end
  assign o_sum = w_csa_sum;
  assign o_carry = w_csa_carry;
endmodule
"""

FR13_TREE = """
module top(input logic [71:0] i_rows, output logic [15:0] o_vec);
  localparam int W = 8, LVL_MAX = 3, GRP_MAX = 3;
  localparam logic [8:0] CN = {3'd2, 3'd4, 3'd6};  // vectors per level, level 0 in the low bits
  logic [71:0] w_a_lv, w_a_nx;
  function automatic logic [W-1:0] f_sum(input logic [W-1:0] a, input logic [W-1:0] b, input logic [W-1:0] c);
    return a ^ b ^ c;
  endfunction
  function automatic logic [W-1:0] f_cry(input logic [W-1:0] a, input logic [W-1:0] b, input logic [W-1:0] c);
    return {(a[W-2:0] & b[W-2:0]) | (c[W-2:0] & (a[W-2:0] | b[W-2:0])), 1'b0};
  endfunction
  always_comb begin : p_com_csa_a
    w_a_lv = i_rows;
    w_a_nx = '0;
    for (int lvl_idx = 0; lvl_idx < LVL_MAX; lvl_idx++) begin
      if (lvl_idx < 2) begin
        w_a_nx = '0;
        for (int grp_idx = 0; grp_idx < GRP_MAX; grp_idx++) begin
          if (grp_idx < (CN[lvl_idx*3+:3] / 3)) begin
            w_a_nx[(2*grp_idx)*W+:W]   = f_sum(w_a_lv[(3*grp_idx)*W+:W], w_a_lv[(3*grp_idx+1)*W+:W], w_a_lv[(3*grp_idx+2)*W+:W]);
            w_a_nx[(2*grp_idx+1)*W+:W] = f_cry(w_a_lv[(3*grp_idx)*W+:W], w_a_lv[(3*grp_idx+1)*W+:W], w_a_lv[(3*grp_idx+2)*W+:W]);
          end
        end
        w_a_lv = w_a_nx;
      end
    end
  end
  assign o_vec = w_a_lv[15:0];
endmodule
"""

FR13_STRUCT = """
module top(input logic [15:0] i_dst, input logic [3:0] i_len, input logic i_dev, output logic [21:0] o_rec);
  typedef struct packed { logic [15:0] addr; logic [3:0] len; logic mem; logic dev; } rec_t;
  rec_t w_pl_out;
  logic [3:0] w_pl_nib;
  always_comb begin : p_com_plan
    w_pl_out.addr = i_dst;
    w_pl_out.len  = i_len;
    if (i_dev) w_pl_out.addr = i_dst + 16'd4;
    w_pl_out.dev = i_dev;
    w_pl_nib     = w_pl_out.addr[15-:4];
    w_pl_out.mem = w_pl_out.addr[15] | (w_pl_nib == 4'h8);
  end
  assign o_rec = w_pl_out;
endmodule
"""


def test_fr13_a_values_assigned_then_read_in_one_block_close_no_loop(tmp_path):
    """FX1B venc_tq m_venc_tq_rx (w_row_full_nxt ↔ w_row_cmt_nxt), m_venc_tq_dequant (the carry-save loop: w_csa_carry ↔ w_csa_maj),
    m_venc_tq_fwd (a 3:2 compressor tree level by level: w_a_lv ↔ w_a_nx) and dma m_dma_wr (a struct written field by field, one
    field computed from another through w_pl_nib): each value read after its assignment in the same always_comb is that value."""
    for src in (FR13_RX, FR13_CSA, FR13_TREE, FR13_STRUCT):
        assert _loops(tmp_path, src) == [], src.split("always_comb")[1][:60]


def test_fr13_a_a_value_read_before_its_assignment_and_fed_back_is_a_loop(tmp_path):
    """A2: read before it is assigned in the block (its value from before the block, the block's own output) and fed back into
    itself through another variable — latch-like, a real loop; reported through that variable."""
    loops = _loops(tmp_path, """
module top(input logic c, output logic o);
  logic a, y;
  always_comb begin
    y = a;
    a = c & y;
  end
  assign o = a;
endmodule
""")
    assert len(loops) == 1 and set(loops[0]["signals"]) == {"top.a", "top.y"}
    assert [line for _, line in loops[0]["where"]] in ([5, 6], [6, 5])
    # FR-13 §0's one-line example, `a = f(b); b = g(a);` with nothing assigned to b before: b's value from before the block feeds b
    loops = _loops(tmp_path, """
module top(input logic i, output logic o);
  logic a, b;
  always_comb begin
    a = b ^ i;
    b = a & i;
  end
  assign o = b;
endmodule
""")
    assert len(loops) == 1 and set(loops[0]["signals"]) == {"top.a", "top.b"}
    # the same with b assigned first: no loop
    assert _loops(tmp_path, """
module top(input logic i, output logic o);
  logic a, b;
  always_comb begin
    b = i;
    a = b ^ i;
    b = a & i;
  end
  assign o = b;
endmodule
""") == []


def test_fr13_a_a_loop_body_reading_a_value_its_first_round_did_not_assign_is_a_loop(tmp_path):
    """The compressor tree without its first assignment: the first level reads w_a_lv from before the block."""
    loops = _loops(tmp_path, FR13_TREE.replace("    w_a_lv = i_rows;\n", ""))
    assert len(loops) == 1 and set(loops[0]["signals"]) == {"top.w_a_lv", "top.w_a_nx"}


def test_fr13_a_loops_across_blocks_keep_the_variables_they_pass_through(tmp_path):
    """Loops through two blocks, and through a block's intermediate variable: reported with it, in order (where: one place per edge)."""
    loops = _loops(tmp_path, """
module top(input logic i_a, input logic i_b, output logic o);
  logic x, y;
  always_comb x = y & i_a;
  always_comb y = x | i_b;
  assign o = y;
endmodule
""")
    assert len(loops) == 1 and set(loops[0]["signals"]) == {"top.x", "top.y"}
    loops = _loops(tmp_path, """
module top(input logic i_a, input logic i_b, output logic o);
  logic x, t, y;
  always_comb begin
    t = x & i_a;
    y = t | i_b;
  end
  assign x = y;
  assign o = y;
endmodule
""")
    assert len(loops) == 1
    sig = [s.removeprefix("top.") for s in loops[0]["signals"]]
    i = sig.index("x")
    assert sig[i:] + sig[:i] == ["x", "t", "y"]
    assert len(loops[0]["where"]) == 3 and {line for _, line in loops[0]["where"]} == {5, 6, 8}


def test_fr13_a_every_loop_is_listed_in_the_parse_json(tmp_path):
    """A3: `design parse --json` keeps `comb_loops` as {signals, where} and lists every loop (one per set of signals that feed each other)."""
    import json

    from q3tui.hdl.filelist import filelist_from_files
    from q3tui.hdl.parse import parse_design

    (tmp_path / "top.sv").write_text("""
module top(input logic i_a, output logic o);
  logic x0, y0, x1, y1;
  always_comb x0 = y0 & i_a;
  always_comb y0 = x0 | i_a;
  always_comb x1 = y1 & i_a;
  always_comb y1 = x1 | i_a;
  assign o = y0 ^ y1;
endmodule
""")
    parsed = json.loads(json.dumps(parse_design(filelist_from_files([tmp_path / "top.sv"]), "top").to_dict()))
    assert sorted(sorted(lp["signals"]) for lp in parsed["comb_loops"]) == [["top.x0", "top.y0"], ["top.x1", "top.y1"]]
    assert all(set(lp) == {"signals", "where"} and len(lp["where"]) == len(lp["signals"]) for lp in parsed["comb_loops"])
