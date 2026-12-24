(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const money = (value) =>
    value != null && Number.isFinite(Number(value))
      ? new Intl.NumberFormat("en-US", {
          style: "currency",
          currency: "USD",
          maximumFractionDigits: 2,
        }).format(Number(value))
      : "—";
  const signedMoney = (value) => (Number(value) > 0 ? "+" : "") + money(value);
  const pct = (value) =>
    value != null && Number.isFinite(Number(value)) ? `${(Number(value) * 100).toFixed(1)}%` : "—";
  const number = (value) =>
    value != null && Number.isFinite(Number(value))
      ? new Intl.NumberFormat("en-US").format(Number(value))
      : "—";
  const dateTime = (seconds) =>
    Number.isFinite(Number(seconds)) && Number(seconds) > 0
      ? new Date(Number(seconds) * 1000).toLocaleString("en-US", {
          month: "short",
          day: "numeric",
          hour: "numeric",
          minute: "2-digit",
          timeZone: "UTC",
          timeZoneName: "short",
        })
      : "—";
  const shortDate = (seconds) =>
    Number.isFinite(Number(seconds)) && Number(seconds) > 0
      ? new Date(Number(seconds) * 1000).toLocaleDateString("en-US", {
          month: "short",
          day: "numeric",
          timeZone: "UTC",
        })
      : "—";
  const esc = (value) =>
    String(value ?? "").replace(
      /[&<>"']/g,
      (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[ch],
    );
  const cssClass = (value) =>
    String(value ?? "")
      .toLowerCase()
      .replace(/[^a-z0-9_-]/g, "");
  const arr = (value) => (Array.isArray(value) ? value : []);
  const badge = (value) => `<span class="badge ${cssClass(value)}">${esc(value || "unknown")}</span>`;
  const pnlClass = (value) => (Number(value) > 0 ? "positive" : Number(value) < 0 ? "negative" : "");
  let state = null;
  let selectedDecision = null;
  let selectedRuns = [null, null];

  async function request(path, options = {}) {
    const response = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      cache: "no-store",
      ...options,
    });
    let data;
    try {
      data = await response.json();
    } catch {
      throw new Error(`Service returned ${response.status} without JSON`);
    }
    if (!response.ok) throw new Error(data.detail || `Request failed (${response.status})`);
    return data;
  }

  function setMessage(id, message, error = false) {
    const element = $(id);
    element.hidden = !message;
    element.textContent = message || "";
    element.classList.toggle("error", error);
  }

  function setView(view) {
    document
      .querySelectorAll(".view")
      .forEach((el) => el.classList.toggle("active", el.id === `${view}-view`));
    document
      .querySelectorAll(".nav-item")
      .forEach((el) => el.classList.toggle("active", el.dataset.view === view));
    $("breadcrumb-current").textContent = view === "desk" ? "LIVE DESK" : "BACKTESTS";
    location.hash = view;
  }

  function renderMetrics() {
    const p = state.portfolio || {};
    const open = arr(state.orders).filter((order) => order.status === "open");
    $("metric-equity").textContent = money(p.equity);
    $("metric-cash").textContent = money(p.cash);
    $("metric-pnl").textContent = signedMoney(p.pnl);
    $("metric-pnl").className = `metric-value ${pnlClass(p.pnl)}`;
    $("metric-positions").textContent = number(open.length);
    $("metric-equity-sub").textContent = `Cash + open positions at cost`;
    $("metric-cash-sub").textContent = `${money(p.exposure)} currently exposed`;
    $("metric-pnl-sub").textContent = p.initial
      ? `Realized · ${pct(Number(p.pnl) / Number(p.initial))} on starting capital`
      : "Realized P&L";
    $("metric-positions-sub").textContent = `${number(arr(state.orders).length)} total paper orders`;
  }

  function renderQueue() {
    const queue = arr(state.queue);
    const term = $("queue-search").value.trim().toLowerCase();
    const status = $("queue-status").value;
    const rows = queue.filter(
      (item) =>
        (status === "all" || item.status === status) &&
        (!term ||
          [item.title, item.ticker, item.venue, item.reason, item.category].some((v) =>
            String(v || "")
              .toLowerCase()
              .includes(term),
          )),
    );
    $("queue-count").textContent = number(rows.length);
    $("queue-list").innerHTML = rows.length
      ? rows
          .map((item, index) => {
            const due =
              item.due_at && ["pending", "deferred"].includes(item.status)
                ? `<div class="queue-due">${item.status === "deferred" ? "Deferred until" : "Scheduled"} <strong>${esc(dateTime(item.due_at))}</strong>${item.attempts ? ` · ${number(item.attempts)} attempt${item.attempts === 1 ? "" : "s"}` : ""}</div>`
                : "";
            return `<div class="queue-item"><div class="queue-top"><span class="queue-num">${String(index + 1).padStart(2, "0")}</span><div class="queue-main"><div class="queue-title">${esc(item.title || item.ticker || "Untitled market")}</div><div class="queue-meta"><span>${esc(item.venue || "Market")}</span><span>${esc(item.ticker || "")}</span>${item.category ? `<span>${esc(item.category)}</span>` : ""}${item.yes_ask != null ? `<span>YES ask ${pct(item.yes_ask)}</span>` : ""}</div></div>${badge(item.status)}</div>${item.reason ? `<p class="queue-reason">${esc(item.reason)}</p>` : ""}${due}<details class="json-details queue-json"><summary>Inspect event JSON</summary><pre>${esc(JSON.stringify(item, null, 2))}</pre></details></div>`;
          })
          .join("")
      : `<div class="empty-state">${queue.length ? "No events match this filter." : "No queued events yet."}</div>`;
  }

  function renderDecision() {
    const decisions = arr(state.decisions);
    if (!decisions.some((d) => String(d.id) === String(selectedDecision)))
      selectedDecision = decisions[0]?.id ?? null;
    $("decision-select").innerHTML = decisions.length
      ? decisions
          .map(
            (d) =>
              `<option value="${esc(d.id)}" ${String(d.id) === String(selectedDecision) ? "selected" : ""}>${esc(d.ticker || d.title || `Decision ${d.id}`)} · #${esc(d.id)}</option>`,
          )
          .join("")
      : "<option>No decisions</option>";
    $("decision-select").disabled = !decisions.length;
    const decision = decisions.find((d) => String(d.id) === String(selectedDecision));
    if (!decision) {
      $("decision-content").innerHTML = '<div class="empty-state">No decisions recorded yet.</div>';
      return;
    }
    const features = decision.features || {};
    const quote = features.quote || {};
    const items = [
      ["YES ask", pct(quote.yes_ask)],
      ["NO ask", pct(quote.no_ask)],
      ["YES depth", number(quote.yes_size)],
      ["NO depth", number(quote.no_size)],
      ...Object.entries(features.stage_models || {}).map(([stage, model]) => [stage + " model", model]),
      ...arr(features.evidence)
        .slice(0, 4)
        .map((r) => [r.source, r.signal == null ? r.citation_title || r.url : pct(r.signal)]),
    ];
    const featureHtml = items
      .map(
        ([key, value]) =>
          `<div class="feature-item" title="${esc(value)}"><span class="feature-key">${esc(key)}</span><span class="feature-value">${esc(value)}</span></div>`,
      )
      .join("");
    $("decision-content").innerHTML =
      `<div class="decision-market">${esc(decision.title || decision.ticker || "Market decision")}<small>${esc(decision.ticker || "")} · ${esc(dateTime(decision.created_at))}</small></div><div class="decision-action"><div>${badge(decision.action)}</div><span>Model probability <strong>${pct(decision.probability)}</strong></span></div><p class="decision-reason">${esc(decision.reason || "No rationale recorded.")}</p><p class="reasoning">${esc(features.rationale || features.summary || "")}</p><div class="features-wrap"><div class="feature-label">INPUT FEATURES</div><div class="features-list">${featureHtml}</div></div><details class="json-details"><summary>Inspect raw feature JSON</summary><pre>${esc(JSON.stringify(decision.features || {}, null, 2))}</pre></details>`;
  }

  function renderPositions() {
    const positions = arr(state.orders).filter((order) => order.status === "open");
    $("positions-count").textContent = number(positions.length);
    $("positions-body").innerHTML = positions.length
      ? positions
          .map((order) => {
            return `<tr><td class="market-cell"><strong>${esc(order.title || order.ticker || "Untitled market")}</strong><small>${esc(order.venue || "")} · ${esc(order.ticker || "")}</small></td><td>${badge(order.side)}</td><td class="num">${number(order.quantity)}</td><td class="num">${pct(order.price)}</td><td class="num">${pct(order.probability)}</td><td class="num">${money(order.cost)}</td><td class="num muted-cell">Pending</td></tr>`;
          })
          .join("")
      : '<tr><td colspan="7" class="table-empty">No open positions.</td></tr>';
  }

  function renderOrders() {
    const orders = arr(state.orders);
    const term = $("orders-search").value.trim().toLowerCase();
    const status = $("orders-status").value;
    const rows = orders.filter(
      (order) =>
        (status === "all" || order.status === status) &&
        (!term ||
          [order.title, order.ticker, order.venue, order.side].some((v) =>
            String(v || "")
              .toLowerCase()
              .includes(term),
          )),
    );
    $("orders-count").textContent = number(rows.length);
    $("orders-body").innerHTML = rows.length
      ? rows
          .map(
            (order) =>
              `<tr><td class="muted-cell">${esc(dateTime(order.created_at))}${order.settled_at ? `<span class="value-sub">Settled ${esc(dateTime(order.settled_at))}</span>` : ""}</td><td class="market-cell"><strong>${esc(order.title || order.ticker || "Untitled market")}</strong><small>${esc(order.venue || "")} · ${esc(order.ticker || "")} · #${esc(order.id)}</small></td><td>${badge(order.side)}</td><td>${badge(order.status)}</td><td class="num">${number(order.quantity)}</td><td class="num">${pct(order.price)}</td><td class="num">${money(order.cost)}${order.fee != null ? `<span class="value-sub">Fee ${money(order.fee)}</span>` : ""}${order.pnl == null ? '<span class="value-sub">P&L pending</span>' : `<span class="value-sub ${pnlClass(order.pnl)}">${signedMoney(order.pnl)} P&L</span>`}</td></tr>`,
          )
          .join("")
      : `<tr><td colspan="7" class="table-empty">${orders.length ? "No orders match this filter." : "No paper orders yet."}</td></tr>`;
  }

  function runOption(run) {
    return `<option value="${esc(run.id)}">${esc(run.name || `Run ${run.id}`)} · ${esc(run.dataset || "dataset")}</option>`;
  }
  function renderRunSelectors() {
    const runs = arr(state.runs);
    const ids = runs.map((run) => String(run.id));
    if (!ids.includes(String(selectedRuns[0]))) selectedRuns[0] = runs[1]?.id ?? runs[0]?.id ?? null;
    if (!ids.includes(String(selectedRuns[1]))) selectedRuns[1] = runs[0]?.id ?? null;
    for (const [index, id] of ["variant-a", "variant-b"].entries()) {
      $(id).innerHTML = runs.length
        ? runs.map(runOption).join("")
        : "<option>No runs available</option>";
      $(id).disabled = !runs.length;
      if (selectedRuns[index] != null) $(id).value = String(selectedRuns[index]);
    }
    const datasets = [...new Set(runs.map((run) => run.dataset).filter(Boolean))];
    $("dataset-label").textContent = state.dataset
      ? String(state.dataset).toUpperCase()
      : datasets.length === 1
        ? datasets[0].toUpperCase()
        : datasets.length > 1
          ? `${datasets.length} DATASETS`
          : "NO DATASET";
    $("sample-note").textContent = state.synthetic
      ? "Sample replay uses a small illustrative dataset. Results describe these events only and do not predict live performance."
      : "Historical replay reflects the available imported events. Coverage and liquidity may differ from live markets.";
  }

  function resultCard(run, label) {
    const resolved = arr(run.orders).filter((order) => order.status !== "open");
    const wins = resolved.filter((order) => order.status === "won").length;
    const winRate = resolved.length ? `${Math.round((wins / resolved.length) * 100)}%` : "—";
    return `<div class="result-header"><div><span class="result-tag">${esc(label)}</span><h3>${esc(run.name || `Run ${run.id}`)}</h3></div><span class="dataset-pill">${esc(run.backend || "offline")}</span></div><div class="result-dataset">${esc(run.dataset.split(" @ ")[0])} ${run.cutoff ? "· Through " + esc(dateTime(run.cutoff)) : ""} · Revision ${esc(run.revision || "unknown")} · Model ${esc(run.estimator || "mean")} · Edge ${pct(run.min_edge)} · ${number(run.predictions)} predictions</div><div class="result-hero"><strong class="${pnlClass(run.pnl)}">${signedMoney(run.pnl)}</strong><span>realized P&L / ${pct(Number(run.pnl) / Number(run.initial || 1))} return</span></div><div class="result-stats"><div class="result-stat"><small>Final equity</small><strong>${money(run.equity)}</strong></div><div class="result-stat"><small>Trades / win rate</small><strong>${number(arr(run.orders).length)} / ${winRate}</strong></div><div class="result-stat"><small>Brier / market</small><strong>${run.brier == null ? "—" : Number(run.brier).toFixed(3)} / ${run.market_brier == null ? "—" : Number(run.market_brier).toFixed(3)}</strong></div></div>`;
  }

  function chartSvg(a, b) {
    const curves = [arr(a.curve), arr(b.curve)];
    const points = curves.flat();
    if (!points.length)
      return '<div class="empty-state">No equity points recorded for these runs.</div>';
    const values = points.map((p) => Number(p.equity)).filter(Number.isFinite);
    const times = points.map((p) => Number(p.time)).filter(Number.isFinite);
    let minV = Math.min(...values),
      maxV = Math.max(...values),
      minT = Math.min(...times),
      maxT = Math.max(...times);
    const pad = Math.max((maxV - minV) * 0.12, 1);
    minV -= pad;
    maxV += pad;
    if (minT === maxT) maxT += 1;
    const width = 800,
      height = 220,
      left = 53,
      right = 12,
      top = 10,
      bottom = 28;
    const x = (t) => left + ((Number(t) - minT) / (maxT - minT)) * (width - left - right);
    const y = (v) => top + ((maxV - Number(v)) / (maxV - minV)) * (height - top - bottom);
    const grid = [0, 0.5, 1]
      .map((f) => {
        const val = maxV - f * (maxV - minV),
          yy = top + f * (height - top - bottom);
        return `<line class="chart-grid" x1="${left}" x2="${width - right}" y1="${yy}" y2="${yy}"/><text class="chart-axis" x="0" y="${yy + 3}">${esc(money(val))}</text>`;
      })
      .join("");
    const paths = curves
      .map(
        (curve, i) =>
          `<polyline points="${curve
            .filter((p) => Number.isFinite(Number(p.time)) && Number.isFinite(Number(p.equity)))
            .map((p) => `${x(p.time).toFixed(1)},${y(p.equity).toFixed(1)}`)
            .join(
              " ",
            )}" fill="none" stroke="${i ? "#8dacb1" : "#19835e"}" stroke-width="${i ? 2 : 2.5}" stroke-linecap="round" stroke-linejoin="round"/>`,
      )
      .join("");
    return `<svg viewBox="0 0 ${width} ${height}" role="img" aria-label="Equity curves for ${esc(a.name)} and ${esc(b.name)}">${grid}${paths}<text class="chart-axis" x="${left}" y="${height - 5}">${esc(shortDate(minT))}</text><text class="chart-axis" x="${width - right}" y="${height - 5}" text-anchor="end">${esc(shortDate(maxT))}</text></svg>`;
  }

  function tradeKey(order, index) {
    return `${order.venue || ""}|${order.ticker || order.title || ""}|${order.side || ""}|${index}`;
  }
  function tradeRows(a, b) {
    const grouped = (run) => {
      const counts = new Map(),
        map = new Map();
      arr(run.orders)
        .slice()
        .reverse()
        .forEach((order) => {
          const base = `${order.venue || ""}|${order.ticker || order.title || ""}|${order.side || ""}`;
          const index = counts.get(base) || 0;
          counts.set(base, index + 1);
          map.set(tradeKey(order, index), order);
        });
      return map;
    };
    const left = grouped(a),
      right = grouped(b);
    const keys = [...new Set([...left.keys(), ...right.keys()])];
    return keys
      .map((key) => ({ a: left.get(key), b: right.get(key) }))
      .filter((pair) => {
        if (!pair.a || !pair.b) return true;
        return (
          pair.a.status !== pair.b.status ||
          pair.a.quantity !== pair.b.quantity ||
          Math.abs(Number(pair.a.price) - Number(pair.b.price)) > 0.00001 ||
          Math.abs(Number(pair.a.pnl || 0) - Number(pair.b.pnl || 0)) > 0.00001
        );
      });
  }
  function tradeCell(order) {
    return order
      ? `<strong>${esc(order.side)} ${number(order.quantity)} @ ${pct(order.price)}</strong><span class="value-sub">${esc(order.status)} · ${order.pnl == null ? "P&L pending" : signedMoney(order.pnl)}</span>`
      : '<span class="muted-cell">No trade</span>';
  }

  function renderComparison() {
    const runs = arr(state.runs);
    const a = runs.find((run) => String(run.id) === String(selectedRuns[0]));
    const b = runs.find((run) => String(run.id) === String(selectedRuns[1]));
    $("backtest-results").hidden = !a || !b;
    if (!a || !b) return;
    $("baseline-card").innerHTML = resultCard(a, "BASELINE");
    $("challenger-card").innerHTML = resultCard(b, "COMPARISON");
    const sameDataset = a.dataset === b.dataset;
    const warning = sameDataset
      ? ""
      : `<div class="warning-inline">These runs use different datasets (${esc(a.dataset || "unknown")} and ${esc(b.dataset || "unknown")}). Trade differences and performance are not directly comparable.</div>`;
    $("chart-legend").innerHTML =
      `<span><i class="legend-swatch" style="background:#19835e"></i>${esc(a.name)}</span><span><i class="legend-swatch" style="background:#8dacb1"></i>${esc(b.name)}</span>`;
    $("equity-chart").innerHTML = warning + chartSvg(a, b);
    const differences = sameDataset ? tradeRows(a, b) : [];
    $("trade-diff-count").textContent = sameDataset
      ? `${number(differences.length)} changed trades`
      : "Different datasets";
    $("trade-diff-summary").textContent = sameDataset
      ? `${number(arr(a.orders).length)} baseline trades · ${number(arr(b.orders).length)} comparison trades · ${number(differences.length)} changed or unmatched.`
      : "Select two runs from the same dataset to inspect trade-level differences.";
    $("trade-diff-body").innerHTML = !sameDataset
      ? '<tr><td colspan="5" class="table-empty">Trade-level comparison is disabled across different datasets.</td></tr>'
      : differences.length
        ? differences
            .map((pair) => {
              const order = pair.a || pair.b;
              const delta =
                pair.a?.status === "open" || pair.b?.status === "open"
                  ? null
                  : Number(pair.b?.pnl || 0) - Number(pair.a?.pnl || 0);
              const change = !pair.a
                ? "Added"
                : !pair.b
                  ? "Removed"
                  : pair.a.status !== pair.b.status
                    ? "Outcome"
                    : pair.a.quantity !== pair.b.quantity
                      ? "Sizing"
                      : "Price / P&L";
              return `<tr><td class="market-cell"><strong>${esc(order.title || order.ticker || "Market")}</strong><small>${esc(order.venue || "")} · ${esc(order.ticker || "")}</small></td><td>${tradeCell(pair.a)}</td><td>${tradeCell(pair.b)}</td><td class="num ${pnlClass(delta)}">${signedMoney(delta)}</td><td class="different">${change}</td></tr>`;
            })
            .join("")
        : '<tr><td colspan="5" class="table-empty">No trade-level differences between these runs.</td></tr>';
  }

  function render() {
    if (!state) return;
    $("data-asof").textContent = `As of ${dateTime(state.now)}`;
    $("mode-label").textContent = [(state.mode || "sample").replaceAll("_", " "), state.backend]
      .join(" · ")
      .toUpperCase();
    setMessage(
      "desk-message",
      state.last_error ? `Latest service warning: ${state.last_error}` : "",
      !!state.last_error,
    );
    renderMetrics();
    renderQueue();
    renderDecision();
    renderPositions();
    renderOrders();
    renderRunSelectors();
    renderComparison();
  }

  async function refresh() {
    try {
      state = await request("/api/state");
      setMessage("desk-message", "");
      render();
    } catch (error) {
      setMessage("desk-message", error.message, true);
      setMessage("backtest-message", error.message, true);
    }
  }

  document
    .querySelectorAll(".nav-item")
    .forEach((button) => button.addEventListener("click", () => setView(button.dataset.view)));
  $("refresh-button").addEventListener("click", refresh);
  $("queue-search").addEventListener("input", () => state && renderQueue());
  $("queue-status").addEventListener("change", () => state && renderQueue());
  $("orders-search").addEventListener("input", () => state && renderOrders());
  $("orders-status").addEventListener("change", () => state && renderOrders());
  $("decision-select").addEventListener("change", (event) => {
    selectedDecision = event.target.value;
    renderDecision();
  });
  $("variant-a").addEventListener("change", (event) => {
    selectedRuns[0] = event.target.value;
    renderComparison();
  });
  $("variant-b").addEventListener("change", (event) => {
    selectedRuns[1] = event.target.value;
    renderComparison();
  });
  $("step-button").addEventListener("click", async () => {
    const button = $("step-button");
    button.disabled = true;
    button.querySelector("span").textContent = "Advancing…";
    try {
      state = await request("/api/step", { method: "POST", body: "{}" });
      render();
      if (!state.last_error)
        setMessage("desk-message", `Cycle advanced. Portfolio updated as of ${dateTime(state.now)}.`);
    } catch (error) {
      setMessage("desk-message", error.message, true);
    } finally {
      button.disabled = false;
      button.querySelector("span").textContent = "Advance cycle";
    }
  });
  $("backtest-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = $("run-backtest");
    button.disabled = true;
    button.querySelector("span").textContent = "Running…";
    const name = $("run-name").value.trim();
    const min_edge = Number($("min-edge").value);
    const estimator = $("estimator").value;
    const cutoff = $("cutoff").value ? Date.parse($("cutoff").value + "Z") / 1000 : null;
    if (!name || !Number.isFinite(min_edge) || min_edge < 0 || min_edge > 1) {
      setMessage("backtest-message", "Enter a name and an edge threshold between 0 and 1.", true);
      button.disabled = false;
      button.querySelector("span").textContent = "Run replay";
      return;
    }
    try {
      const oldFirst = arr(state?.runs).find(
        (r) => (r.cutoff ?? null) === cutoff && r.dataset.split(" @ ")[0] === state.dataset,
      )?.id;
      state = await request("/api/backtests", {
        method: "POST",
        body: JSON.stringify({ name, min_edge, estimator, cutoff }),
      });
      selectedRuns = [oldFirst ?? state.runs?.[1]?.id, state.runs?.[0]?.id];
      render();
      setMessage("backtest-message", `Completed ${name}. Compare its trades and equity path below.`);
    } catch (error) {
      setMessage("backtest-message", error.message, true);
    } finally {
      button.disabled = false;
      button.querySelector("span").textContent = "Run replay";
    }
  });
  window.addEventListener("hashchange", () =>
    setView(location.hash === "#backtests" ? "backtests" : "desk"),
  );
  setView(location.hash === "#backtests" ? "backtests" : "desk");
  refresh();
  setInterval(() => {
    if (
      state?.mode !== "sample" &&
      !document.hidden &&
      !$("step-button").disabled &&
      !document.querySelector("details[open]") &&
      !$("run-backtest").disabled
    )
      refresh();
  }, 30000);
})();
