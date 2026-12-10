// Trade Journal: every paper and manual trade with its full record, forward-test evidence, breakdowns, notes, export.
import { api, bullets, card, clear, el, fmtCol, grid, inr, input, lineChart, metrics, note, num, pct, post, radio, select, signCellClass, signed, tabs, toast, txtCol } from "../lib.js";

const PERIODS = [[1, "today"], [7, "last 7 days"], [30, "last 30 days"], [90, "last 90 days"], [0, "all"]];
const RESULTS = ["ALL", "OPEN", "WIN", "LOSS"];
const when = (v) => (v ? new Date(v).toLocaleString("en-IN", { timeZone: "Asia/Kolkata", hour12: false, day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" }) : "–");
const clock = (v) => (v ? new Date(v).toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour12: false, hour: "2-digit", minute: "2-digit" }) : "–");
const kv = (pairs) => el("div", { class: "kv" }, pairs.filter(Boolean).flatMap(([k, v, tone]) => [el("div", {}, k), el("div", { class: tone || "" }, v ?? "–")]));
const tone = (v) => (v > 0 ? "pos" : v < 0 ? "neg" : "");

export async function mount(root, { live }) {
  const st = { mode: "ALL", days: 0, result: "ALL", combo: "ALL", selected: null, showManual: false };
  root.appendChild(el("h2", {}, "Trade Journal"));
  root.appendChild(el("div", { class: "subtitle" }, "Every paper and manual trade: contract, timing, prices, levels, confidence, lots, strike choice and result. Click a trade for its full record and your notes. No order is ever sent to Zerodha."));
  const rulesBox = el("div"), head = el("div", { class: "controls" }), manualBox = el("div"), body = el("div"), detail = el("div"), breakdown = el("div");
  root.append(rulesBox, head, manualBox, body, detail, breakdown);
  let charts = [], unsubs = [], data = null;

  async function load(withDetail = true) {
    try { data = await api(`/api/journal?mode=${st.mode}&days=${st.days}`); } catch (e) { clear(body).appendChild(note(e.message, "error")); return; }
    render(withDetail);
  }

  function rows() {
    return data.rows.filter((r) => (st.result === "ALL" || r.result === st.result) && (st.combo === "ALL" || (r.combos || "").split(" | ").includes(st.combo)));
  }

  function render(withDetail = true) {
    charts.forEach((c) => c.remove()); charts = [];
    renderRules();
    renderHead();
    renderManual();
    clear(body);
    const rs = rows();
    const s = data.summary;
    body.appendChild(metrics([
      ["Trades", s.trades, `${s.closed} closed · ${s.open} open`], ["Win rate", s.win_rate !== null ? pct(s.win_rate, 1, true) : "–", `${s.wins} won · ${s.losses} lost`],
      ["Net P&L", inr(s.net), "after costs", tone(s.net)], ["Per trade", s.avg !== null ? inr(s.avg) : "–", "", tone(s.avg)],
      ["Avg win / loss", s.avg_win !== null || s.avg_loss !== null ? `${num(s.avg_win, 0)} / ${num(s.avg_loss, 0)}` : "–"],
      ["Profit factor", s.profit_factor !== null ? num(s.profit_factor) : "–", "gross wins ÷ gross losses"],
      ["Best / worst", s.best !== null ? `${num(s.best, 0)} / ${num(s.worst, 0)}` : "–"], ["Costs paid", inr(s.costs)],
      ["Avg hold", s.avg_hold !== null ? `${num(s.avg_hold, 0)} min` : "–"]]));
    if (data.equity.length > 1) {
      const ec = el("div", { class: "chart" });
      body.appendChild(card("Cumulative net P&L (closed trades, after costs)", ec));
      const lc = lineChart(ec, { height: 200 });
      lc.line("net", data.equity, "#26a69a");
      charts.push(lc);
    }
    const g = el("div");
    body.appendChild(card(`Trades (${rs.length}${rs.length !== data.rows.length ? ` of ${data.rows.length}` : ""}) - click a row for the full record`, g));
    if (!rs.length) {
      g.appendChild(note(data.rows.length ? "No trade matches the filters." : "No trades yet. The paper trader records a trade when a setup meets your confluence rules on a 15-minute close during market hours; manual trades appear when you record them above."));
    } else {
      const resultClass = (p) => (p.value === "WIN" ? "pos" : p.value === "LOSS" ? "neg" : "");
      grid(g, [
        txtCol("entry_ts", "entry", { valueFormatter: (p) => when(p.value), minWidth: 120 }),
        txtCol("result", "result", { cellClass: resultClass, maxWidth: 85 }),
        txtCol("mode", "mode", { maxWidth: 85 }),
        txtCol("instrument", "contract", { minWidth: 170, flex: 2 }),
        txtCol("strategy", "strategy", { minWidth: 90 }),
        txtCol("combos", "confluence", { minWidth: 190, flex: 2, wrapText: true, autoHeight: true }),
        txtCol("confidence", "confidence", { minWidth: 105 }),
        txtCol("lots", "lots", { minWidth: 95, valueFormatter: (p) => (p.data.suggested_lots && p.data.suggested_lots !== p.value ? `${p.value} (of ${p.data.suggested_lots})` : p.value ?? "–") }),
        fmtCol("entry_price", "buy"), fmtCol("exit_price", "sell"),
        txtCol("exit_ts", "exit", { valueFormatter: (p) => (p.value ? clock(p.value) : "open"), minWidth: 75 }),
        txtCol("exit_reason", "exit reason", { minWidth: 125 }),
        fmtCol("pnl_net", "net ₹", 0, { cellClass: signCellClass, valueGetter: (p) => (p.data.result === "OPEN" ? p.data.unrealised : p.data.pnl_net) }),
        fmtCol("return_pct", "return %", 1, { cellClass: signCellClass, minWidth: 95 }),
        txtCol("note", "note", { flex: 2, minWidth: 160 }),
      ], rs, { height: Math.min(460, 60 + 30 * rs.length), gridOptions: { rowSelection: "single", onRowClicked: (e) => { st.selected = e.data.trade_id; showDetail(); } } });
    }
    renderBreakdown();
    if (st.selected && withDetail) showDetail(false);
  }

  function renderRules() {
    clear(rulesBox);
    const r = data.rules, ev = data.evidence;
    const done = Math.min(100, (100 * ev.trades) / Math.max(1, ev.needed));
    const pill = ev.status === "PASSING" ? "ok" : ev.status === "FAILING" ? "bad" : "warn";
    rulesBox.appendChild(card("Paper rules being tested",
      el("div", { class: "row" },
        el("div", { class: "col" }, kv([
          ["Timeframe", r.timeframe], ["Levels", `${r.level_profile} profile, a level counts within ${num(r.near_points, 0)} points of entry`],
          ["Confluence (any one)", r.confluence.length ? r.confluence.join("  ·  ") : "none - every setup is traded"],
          ["Sizing", r.sizing === "confidence" ? `by confidence: LOW ${r.lots_by_confidence.LOW} · MEDIUM ${r.lots_by_confidence.MEDIUM} · HIGH ${r.lots_by_confidence.HIGH} lot(s), within ₹${num(r.capital, 0)}` : `as many lots as ₹${num(r.capital, 0)} allows (max ${r.max_lots})`],
          ["Exits", `underlying stop / target 1, premium stop ${r.premium_stop_pct}%, ${r.max_hold_minutes} min max hold, all out by ${r.force_exit}`],
          ["Limits", `entries ${r.entry_window.join("-")}, ${r.max_trades_per_day} trades/day, daily loss ₹${num(r.max_daily_loss, 0)}`]])),
        el("div", { class: "col" },
          el("div", { class: "flex" }, el("b", {}, "Forward test"), el("span", { class: `pill ${pill}` }, ev.status), el("span", { class: "small" }, ev.note)),
          el("div", { class: "bar", style: { margin: "8px 0" } }, el("span", { style: { width: `${done}%` } })),
          el("div", { class: "small" }, `Rule: ${ev.rule}.`),
          note("Each of these combinations had only 1-2 trades in the research study, so they are unproven. Size stays at 1 lot until the paper results pass.", "warn")))));
  }

  function renderHead() {
    const combos = ["ALL", ...data.rules.confluence];
    clear(head).append(
      radio(["ALL", "PAPER", "MANUAL"], st.mode, (v) => { st.mode = v; st.selected = null; load(); }),
      select(PERIODS, st.days, (v) => { st.days = Number(v); load(); }, "period"),
      select(RESULTS, st.result, (v) => { st.result = v; render(); }, "result"),
      select(combos, st.combo, (v) => { st.combo = v; render(); }, "confluence"),
      el("a", { href: `/api/journal/export.csv?mode=${st.mode}&days=${st.days}`, download: "" }, el("button", {}, "Export CSV")),
      el("button", { onclick: () => { st.showManual = !st.showManual; renderManual(); } }, st.showManual ? "Hide manual entry" : "Record a manual trade"),
      el("span", { class: "small" }, data.note));
  }

  function renderManual() {
    clear(manualBox);
    if (!st.showManual) return;
    const f = { instrument: "", option_type: "CE", strike: null, expiry: "", direction: "BUY", lots: 1, lot_size: null, entry_price: null, entry_ts: "", spot_entry: null, stop: null, target1: null, strategy: "", confidence: "LOW", note: "" };
    const set = (k) => (v) => { f[k] = v === "" ? null : v; };
    manualBox.appendChild(card("Record a manual trade (one you placed yourself in Kite)",
      el("div", { class: "controls" },
        input("text", "", set("instrument"), "contract (e.g. NIFTY25D1625900CE)", { size: 26 }), select(["CE", "PE"], f.option_type, set("option_type"), "type"),
        input("number", "", set("strike"), "strike", { step: 50 }), input("date", "", set("expiry"), "expiry"),
        select(["BUY", "SELL"], f.direction, set("direction"), "side"), input("number", 1, set("lots"), "lots", { min: 1, step: 1 }),
        input("number", "", set("lot_size"), "lot size (blank = config)", { step: 1 }), input("number", "", set("entry_price"), "entry premium", { step: 0.05 }),
        input("time", "", set("entry_ts"), "entry time (blank = now)"), input("number", "", set("spot_entry"), "NIFTY at entry", { step: 0.05 }),
        input("number", "", set("stop"), "stop", { step: 0.05 }), input("number", "", set("target1"), "target", { step: 0.05 }),
        input("text", "", set("strategy"), "setup / strategy"), select(["LOW", "MEDIUM", "HIGH"], f.confidence, set("confidence"), "confidence"),
        input("text", "", set("note"), "why I took it", { size: 30 }),
        el("button", { class: "primary", onclick: async () => {
          if (!f.instrument || !f.entry_price) { toast("contract and entry premium are required", "error"); return; }
          try { const r = await post("/api/journal/manual", f); toast(`Recorded ${r.trade_id}`, "ok"); st.selected = r.trade_id; st.showManual = false; load(); } catch (e) { toast(e.message, "error"); }
        } }, "Save"))));
  }

  async function showDetail(scroll = true) {
    unsubs.forEach((u) => u()); unsubs = [];
    clear(detail);
    let d;
    try { d = await api(`/api/journal/trade/${st.selected}`); } catch (e) { detail.appendChild(note(e.message, "error")); return; }
    const r = d.row;
    const live_ = data.rows.find((x) => x.trade_id === r.trade_id) || {};
    const pnlEl = el("span", { class: tone(r.result === "OPEN" ? live_.unrealised : r.pnl_net) }, inr(r.result === "OPEN" ? live_.unrealised : r.pnl_net));
    const markEl = el("span", {}, num(live_.mark));
    const sz = d.sizing || {};
    const box = card(`${r.instrument} · ${r.result}${r.result === "OPEN" ? "" : ` · ${inr(r.pnl_net)}`}`,
      el("div", { class: "row" },
        el("div", { class: "col" }, el("h4", {}, "Instrument"), kv([
          ["Underlying", r.underlying], ["Contract", r.instrument], ["Type / strike", `${r.option_type || "–"} ${r.strike ? num(r.strike, 0) : ""}`],
          ["Expiry", r.expiry], ["Mode", r.mode], ["Trade id", r.trade_id]])),
        el("div", { class: "col" }, el("h4", {}, "Timing"), kv([
          ["Entry", when(r.entry_ts)], ["Exit", r.exit_ts ? when(r.exit_ts) : "open"], ["Held", r.hold_minutes !== null ? `${num(r.hold_minutes, 0)} min` : "–"],
          ["Exit reason", r.exit_reason], ["Timeframe", r.timeframe], ["Regime", r.regime]])),
        el("div", { class: "col" }, el("h4", {}, "Prices"), kv([
          ["Entry premium", num(r.entry_price)], ["Exit premium", r.exit_price !== null ? num(r.exit_price) : "open"],
          r.result === "OPEN" ? ["Mark (bid)", markEl] : null,
          ["NIFTY at entry / exit", `${num(r.spot_entry, 1)} / ${num(r.spot_exit, 1)}`],
          ["Underlying stop / T1 / T2", `${num(r.stop, 0)} / ${num(r.target1, 0)} / ${num(r.target2, 0)}`], ["Premium stop", num(r.premium_stop)]]))),
      el("div", { class: "row" },
        el("div", { class: "col" }, el("h4", {}, "Size and confidence"), kv([
          ["Confidence", r.confidence], ["Signal score", num(r.score, 0)],
          ["Lots", `${r.lots ?? "–"} × ${r.lot_size ?? "–"} = ${r.qty} qty${r.suggested_lots && r.suggested_lots !== r.lots ? ` (confidence suggested ${r.suggested_lots})` : ""}`],
          ["Capital used", inr(r.capital_used)], ["Sizing", sz.note || "–"]]), bullets(d.confidence_why)),
        el("div", { class: "col" }, el("h4", {}, "Levels and setup"), kv([
          ["Strategy", `${r.strategy || "–"} ${r.direction || ""}`], ["Trigger", r.trigger], ["Confluence matched", r.combos || "–"], ["Groups near entry", r.groups || "–"]]),
          d.levels_near.length ? el("div", { class: "small" }, "Levels within reach of the entry:") : null,
          bullets(d.levels_near.map((l) => `${l.members.join(" / ")} at ${num(l.price, 1)} (${signed(l.distance, 1)} pts)`))),
        el("div", { class: "col" }, el("h4", {}, "Result"), kv([
          ["Gross", inr(r.pnl_gross), tone(r.pnl_gross)], ["Costs", inr(r.costs)], ["Net", pnlEl], ["Return on capital", r.return_pct !== null ? `${num(r.return_pct, 1)}%` : "–", tone(r.return_pct)],
          ["Best move (premium)", num(r.mfe)], ["Worst move (premium)", num(r.mae)]]))));
    if (d.strikes.length) {
      const sg = el("div");
      box.append(el("h4", {}, "Strike choice at entry (best strike = nearest the money that fits the capital and the delta band)"), sg);
      grid(sg, [fmtCol("strike", "strike", 0), txtCol("moneyness", "", { maxWidth: 70 }), fmtCol("ask", "ask"), fmtCol("bid", "bid"), fmtCol("spread_pct", "spread %", 1),
        fmtCol("delta", "delta"), fmtCol("iv", "IV", 1), fmtCol("oi", "OI", 0), fmtCol("volume", "volume", 0), fmtCol("cost_per_lot", "₹ per lot", 0),
        txtCol("why", "decision", { flex: 3, minWidth: 260, wrapText: true, autoHeight: true, cellClass: (p) => (String(p.value).startsWith("CHOSEN") ? "pos" : "") })], d.strikes, { height: 60 + 30 * d.strikes.length });
    }
    if (d.evidence.length || d.contradictions.length) box.append(el("h4", {}, "Signal evidence"), bullets([...d.evidence, ...d.contradictions.map((c) => `against: ${c}`)]));
    if (d.logs.length) box.append(el("h4", {}, "Timeline"), bullets(d.logs.map((l) => `${clock(l.ts)} ${l.event}: ${l.message}`)));
    // notes
    const n = { note: (live_.note ?? r.note) || "", tags: (r.tags || "").split(",").map((x) => x.trim()).filter(Boolean), followed_plan: r.followed_plan };
    const ta = el("textarea", { rows: 3, style: { width: "100%" }, placeholder: "What happened, what I learned, would I take it again?", oninput: (e) => { n.note = e.target.value; } });
    ta.value = n.note;
    box.append(el("h4", {}, "Your notes"), ta, el("div", { class: "controls" },
      input("text", n.tags.join(", "), (v) => { n.tags = v.split(",").map((x) => x.trim()).filter(Boolean); }, "tags (comma separated)", { size: 36 }),
      select([["", "–"], ["true", "yes"], ["false", "no"]], n.followed_plan === null || n.followed_plan === undefined ? "" : String(n.followed_plan), (v) => { n.followed_plan = v === "" ? null : v === "true"; }, "followed the plan?"),
      el("button", { class: "primary", onclick: async () => { try { await post(`/api/journal/trade/${r.trade_id}/note`, n); toast("Notes saved", "ok"); load(); } catch (e) { toast(e.message, "error"); } } }, "Save notes")));
    if (r.mode === "MANUAL" && r.result === "OPEN") {
      const c = { price: null, reason: "MANUAL", exit_ts: "", spot_exit: null };
      box.append(el("h4", {}, "Close this manual trade"), el("div", { class: "controls" },
        input("number", "", (v) => { c.price = v; }, "exit premium", { step: 0.05 }), input("time", "", (v) => { c.exit_ts = v || null; }, "exit time (blank = now)"),
        input("number", "", (v) => { c.spot_exit = v; }, "NIFTY at exit", { step: 0.05 }),
        select(["TARGET1", "TARGET2", "STOP", "TIME", "MANUAL", "SESSION_END"], c.reason, (v) => { c.reason = v; }, "reason"),
        el("button", { class: "primary", onclick: async () => { if (!c.price) { toast("exit premium is required", "error"); return; } try { const x = await post(`/api/journal/trade/${r.trade_id}/close`, c); toast(`Closed: net ₹${num(x.pnl_net, 0)}`, "ok"); load(); } catch (e) { toast(e.message, "error"); } } }, "Close trade")));
    }
    box.append(el("button", { onclick: () => { st.selected = null; clear(detail); } }, "Close details"));
    detail.appendChild(box);
    if (r.result === "OPEN" && r.token && r.entry_price) {
      unsubs.push(live.subscribe(r.token, (t) => {
        const m = t.b || t.p;
        if (!m) return;
        markEl.textContent = num(m);
        const u = (m - r.entry_price) * r.qty;
        pnlEl.textContent = inr(u);
        pnlEl.className = tone(u);
      }));
    }
    if (scroll) detail.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function renderBreakdown() {
    clear(breakdown);
    const cols = (h) => [txtCol("group", h, { flex: 2 }), fmtCol("trades", "trades", 0), fmtCol("closed", "closed", 0),
      { field: "win_rate", headerName: "win rate", type: "rightAligned", valueFormatter: (p) => (p.value === null ? "–" : pct(p.value, 1, true)) },
      fmtCol("net", "net ₹", 0, { cellClass: signCellClass }), fmtCol("avg", "₹ per trade", 0, { cellClass: signCellClass }),
      fmtCol("profit_factor", "profit factor"), fmtCol("best", "best ₹", 0), fmtCol("worst", "worst ₹", 0), fmtCol("avg_hold", "avg hold min", 0)];
    const tab = (label, key, h) => ({ label, render: () => {
      const rowsB = data.by[key] || [];
      if (!rowsB.length) return note("No closed trades yet.");
      const g = el("div");
      setTimeout(() => grid(g, cols(h), rowsB, { height: Math.min(320, 60 + 30 * rowsB.length) }));
      return el("div", {}, g, key === "combo" ? el("div", { class: "small" }, "A trade that met several combinations counts in each of them.") : null);
    } });
    breakdown.appendChild(card("What is working (period above, both modes as filtered)", tabs([
      tab("By confluence", "combo", "confluence"), tab("By confidence", "confidence", "confidence"), tab("By strategy", "strategy", "strategy"),
      tab("By exit reason", "exit_reason", "exit reason"), tab("By entry hour", "entry_hour", "entry hour")])));
  }

  await load();
  const timer = setInterval(() => load(false), 30000);           // list only: never wipe notes being typed
  return { onBar: () => load(false), unmount: () => { clearInterval(timer); unsubs.forEach((u) => u()); charts.forEach((c) => c.remove()); } };
}
