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
  const shortId = (value) =>
    String(value ?? "unknown").length > 16
      ? `${String(value).slice(0, 12)}…`
      : String(value ?? "unknown");
  const idCode = (value) => `<code title="${esc(value ?? "unknown")}">${esc(shortId(value))}</code>`;
  const pnlClass = (value) => (Number(value) > 0 ? "positive" : Number(value) < 0 ? "negative" : "");
  let state = null;
  let selectedDecision = null;
  let selectedRuns = [null, null];
  let inspectedVariant = "production";
  let inspectorSignature = null;
  let selectedSourceId = "default";
  const backtestChallengers = new Set();
  const forwardChallengers = new Set();
  let jobsPolling = false;

  const displayValue = (value) =>
    value == null ? "—" : typeof value === "string" ? value : JSON.stringify(value);
  function flatten(value, prefix = "") {
    if (value && typeof value === "object" && !Array.isArray(value)) {
      return Object.entries(value).flatMap(([key, item]) =>
        flatten(item, prefix ? `${prefix}.${key}` : key),
      );
    }
    return [[prefix, value]];
  }
  function differences(left, right) {
    const a = new Map(flatten(left || {}));
    const b = new Map(flatten(right || {}));
    return [...new Set([...a.keys(), ...b.keys()])]
      .filter((key) => displayValue(a.get(key)) !== displayValue(b.get(key)))
      .map((key) => ({ key, left: a.get(key), right: b.get(key) }));
  }
  const productionVariant = () =>
    arr(state?.variants).find((v) => v.name === "production") || arr(state?.variants)[0];

  function diffHtml(changes, leftLabel, rightLabel, prompt = false) {
    if (!changes.length) return '<p class="diff-none">No differences.</p>';
    return `<div class="version-diff-list">${changes
      .map(({ key, left, right }) => {
        const label = key.replaceAll("_", " ").replaceAll(".", " / ");
        const values = `<div class="version-values"><div><small>${esc(leftLabel)}</small><pre>${esc(displayValue(left))}</pre></div><div><small>${esc(rightLabel)}</small><pre>${esc(displayValue(right))}</pre></div></div>`;
        return prompt
          ? `<details class="version-diff"><summary>${esc(label)} prompt changed</summary>${values}</details>`
          : `<div class="version-diff"><strong>${esc(label)}</strong>${values}</div>`;
      })
      .join("")}</div>`;
  }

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
    $("breadcrumb-current").textContent =
      { desk: "LIVE DESK", backtests: "BACKTESTS", forward: "FORWARD TESTS" }[view] || "LIVE DESK";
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
    const summary = features.summary == null ? "" : displayValue(features.summary);
    const rationale = features.rationale == null ? "" : displayValue(features.rationale);
    const stageHtml = `<div class="decision-stages"><div class="feature-label">DECISION STAGES</div>${summary ? `<div class="stage-block"><small>SCREENING SUMMARY</small><p>${esc(summary)}</p></div>` : ""}${rationale ? `<div class="stage-block"><small>PROBABILITY RATIONALE</small><p>${esc(rationale)}</p></div>` : ""}${features.intrinsic_research != null ? `<details class="json-details stage-research"><summary>Inspect intrinsic research</summary><pre>${esc(JSON.stringify(features.intrinsic_research, null, 2))}</pre></details>` : ""}${!summary && !rationale && features.intrinsic_research == null ? '<p class="diff-none">No staged reasoning recorded for this decision.</p>' : ""}</div>`;
    $("decision-content").innerHTML =
      `<div class="decision-market">${esc(decision.title || decision.ticker || "Market decision")}<small>${esc(decision.ticker || "")} · ${esc(dateTime(decision.created_at))}</small></div><div class="decision-action"><div>${badge(decision.action)}</div><span>Model probability <strong>${pct(decision.probability)}</strong></span></div><p class="decision-reason">${esc(decision.reason || "No rationale recorded.")}</p>${stageHtml}<div class="features-wrap"><div class="feature-label">INPUT FEATURES</div><div class="features-list">${featureHtml}</div></div><details class="json-details"><summary>Inspect raw feature JSON</summary><pre>${esc(JSON.stringify(decision.features || {}, null, 2))}</pre></details>`;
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
    return `<option value="${esc(run.id)}">${esc(run.name || `Run ${run.id}`)} · ${esc(run.variant || "production")} · ${esc(run.kind || "backtest")}</option>`;
  }
  function variantSummary(variant) {
    const production = productionVariant();
    const prompts = differences(production?.prompts, variant.prompts);
    const parts = prompts.slice(0, 2).map((item) => `${item.key.replaceAll("_", " ")} prompt`);
    const prior = production?.config?.policy || {},
      next = variant.config?.policy || {};
    if (prior.min_edge !== next.min_edge)
      parts.push(`Min edge ${pct(prior.min_edge)} → ${pct(next.min_edge)}`);
    if (prior.estimator !== next.estimator) parts.push(`Model ${next.estimator || "inherited"}`);
    const extra = differences(production?.config, variant.config).filter(
      (item) => !["policy.min_edge", "policy.estimator"].includes(item.key),
    );
    if (!parts.length && extra.length)
      parts.push(`${number(extra.length)} configuration change${extra.length === 1 ? "" : "s"}`);
    return parts.join(" · ") || "Matches production";
  }
  function replaySource() {
    return (
      arr(state?.replay_sources).find((source) => source.id === selectedSourceId) ||
      arr(state?.replay_sources)[0]
    );
  }
  function renderSources() {
    const sources = arr(state.replay_sources);
    if (sources.length && !sources.some((source) => source.id === selectedSourceId))
      selectedSourceId = sources[0].id;
    $("source-field").hidden = sources.length < 2;
    $("replay-source").innerHTML = sources
      .map((source) => `<option value="${esc(source.id)}">${esc(source.label)}</option>`)
      .join("");
    if (sources.length) $("replay-source").value = selectedSourceId;
    const source = replaySource();
    const compatible = arr(source?.compatible);
    const missing = arr(state.variants)
      .filter((variant) => !compatible.includes(variant.name))
      .map((variant) => variant.name);
    $("source-note").textContent = missing.length
      ? `Needs a fresh recording: ${missing.join(", ")}.`
      : "All versions can use this dataset.";
    $("dataset-label").textContent = source?.label || state.dataset || "ARCHIVE";
    $("run-backtest").disabled = !!source && !compatible.includes("production");
  }
  function variantChoices(id, selected, forward = false) {
    const variants = arr(state.variants).filter((variant) => variant.name !== "production");
    const valid = new Set(variants.map((variant) => variant.name));
    const compatible = forward ? null : new Set(arr(replaySource()?.compatible));
    for (const name of selected)
      if (!valid.has(name) || (compatible && !compatible.has(name))) selected.delete(name);
    $(id).innerHTML = variants.length
      ? variants
          .map(
            (variant) =>
              `<label class="variant-choice ${compatible && !compatible.has(variant.name) ? "unavailable" : ""}"><input type="checkbox" value="${esc(variant.name)}" ${selected.has(variant.name) ? "checked" : ""} ${compatible && !compatible.has(variant.name) ? "disabled" : ""}><span><strong>${esc(variant.name)}</strong><small>${compatible && !compatible.has(variant.name) ? "Needs fresh recording" : esc(variantSummary(variant))}</small></span></label>`,
          )
          .join("")
      : '<p class="empty-state">No challenger versions are available.</p>';
    if (forward)
      $("start-forward").disabled = !state.forward_enabled || selected.size < 1 || selected.size > 5;
  }

  function renderInspector() {
    const variants = arr(state.variants);
    const production = productionVariant();
    if (!variants.some((v) => v.name === inspectedVariant))
      inspectedVariant = production?.name || "production";
    $("strategy-select").innerHTML =
      variants
        .map((variant) => `<option value="${esc(variant.name)}">${esc(variant.name)}</option>`)
        .join("") || "<option>Unavailable</option>";
    $("strategy-select").value = inspectedVariant;
    const variant = variants.find((v) => v.name === inspectedVariant);
    if (!variant) {
      $("strategy-inspector").innerHTML = '<p class="empty-state">No strategy versions loaded.</p>';
      return;
    }
    const signature = `${variant.name}|${variant.fingerprint}`;
    if (signature === inspectorSignature) return;
    const config = flatten(variant.config || {});
    const configChanges = differences(production?.config, variant.config);
    const promptChanges = differences(production?.prompts, variant.prompts);
    const configRows = config
      .map(
        ([key, value]) =>
          `<div class="config-row${configChanges.some((item) => item.key === key) ? " changed" : ""}"><span>${esc(key)}</span><strong>${esc(displayValue(value))}</strong></div>`,
      )
      .join("");
    const promptRows = Object.entries(variant.prompts || {})
      .map(
        ([stage, text]) =>
          `<details class="prompt-row"><summary>${esc(stage.replaceAll("_", " "))} <span>${promptChanges.some((item) => item.key === stage) ? "Changed" : variant.name === "production" ? "Base" : "Inherited"}</span></summary>${variant.prompt_sources?.[stage] ? `<p class="prompt-source">${esc(variant.prompt_sources[stage])}</p>` : ""}<pre>${esc(displayValue(text))}</pre></details>`,
      )
      .join("");
    $("strategy-inspector").innerHTML =
      `<div class="inspector-identity"><strong>${esc(variant.name)}</strong>${idCode(variant.fingerprint)}<p>Resolved values, including nested extensions and prompt file references.</p></div><div class="inspector-summary"><span>${number(configChanges.length)} config change${configChanges.length === 1 ? "" : "s"}</span><span>${number(promptChanges.length)} prompt change${promptChanges.length === 1 ? "" : "s"} vs production</span></div><div class="inspector-label">RESOLVED CONFIGURATION</div><div class="config-list">${configRows || '<p class="diff-none">No config fields.</p>'}</div><div class="inspector-label">PROMPT TEXT</div>${promptRows || '<p class="diff-none">No prompts.</p>'}<details class="version-inspector"><summary>Inspect exact changes vs production</summary><div class="version-inspector-body"><h4>CONFIG</h4>${diffHtml(configChanges, "Production", variant.name)}<h4>PROMPTS</h4>${diffHtml(promptChanges, "Production", variant.name, true)}</div></details>`;
    inspectorSignature = signature;
  }

  function renderJobs() {
    for (const [kind, panelId, listId] of [
      ["backtest", "backtest-jobs-panel", "backtest-jobs"],
      ["forward", "forward-jobs-panel", "forward-jobs"],
    ]) {
      const all = arr(state.jobs).filter((job) =>
        kind === "forward" ? ["forward", "settlement"].includes(job.kind) : job.kind === "backtest",
      );
      const active = all.filter((job) => ["running", "queued"].includes(job.status));
      const batchIds = new Set((active.length ? active : all.slice(0, 1)).map((j) => j.batch_id));
      const jobs = all.filter((j) => batchIds.has(j.batch_id));
      $(panelId).querySelector(".eyebrow").textContent = active.length ? "IN PROGRESS" : "LATEST BATCH";
      const panel = $(panelId);
      panel.hidden = !jobs.length;
      const complete = jobs.length && jobs.every((j) => j.status === "completed");
      panel.classList.toggle("all-done", Boolean(complete));
      panel.querySelector(".panel-header").hidden = Boolean(complete);
      const summary = panel.querySelector(".job-summary");
      summary.hidden = !complete;
      const open = complete && panel.dataset.expanded === jobs[0].batch_id;
      $(listId).hidden = complete && !open;
      summary.setAttribute("aria-expanded", String(Boolean(open)));
      if (complete) {
        const noun =
          jobs[0].kind === "settlement"
            ? "Settlement check"
            : jobs.length +
              " " +
              (kind === "forward" ? "forecast" : "replay") +
              (jobs.length === 1 ? "" : "s");
        summary.innerHTML = `<span>✓ &nbsp; ${esc(jobs[0].name)} · ${noun} completed</span><span>${open ? "Hide" : "Show"} details</span>`;
        summary.onclick = () => {
          panel.dataset.expanded = open ? "" : jobs[0].batch_id;
          renderJobs();
        };
      }
      $(listId).innerHTML = jobs
        .map((job) => {
          const progress = Math.max(0, Math.min(100, Number(job.progress || 0)));
          const elapsed =
            ["queued", "running"].includes(job.status) && job.created_at
              ? ` · ${Math.max(0, Math.floor(Date.now() / 1000 - job.created_at))}s elapsed`
              : "";
          return `<div class="job-row"><div class="job-top"><div><strong>${esc(job.name || job.variant || job.kind)}</strong><small>${esc(job.variant || job.kind)} · ${esc(job.stage || job.status)}${elapsed}</small></div>${badge(job.status)}</div><div class="job-track" role="progressbar" aria-label="${esc(job.name || job.variant || "Job")}" aria-valuenow="${progress}" aria-valuemin="0" aria-valuemax="100"><span style="width:${progress}%"></span></div><div class="job-foot"><span>${number(progress)}%</span>${job.error ? `<span class="negative">${esc(job.error)}</span>` : ""}</div></div>`;
        })
        .join("");
    }
  }

  function renderBatchResults() {
    const runs = arr(state.runs).filter((run) => !run.kind || run.kind === "backtest");
    const batches = new Map();
    runs.forEach((run) => {
      const key = run.batch_id || `prior-${run.id}`;
      if (!batches.has(key)) batches.set(key, []);
      batches.get(key).push(run);
    });
    $("batch-results").innerHTML = batches.size
      ? [...batches.entries()]
          .map(([id, group]) => {
            group.sort(
              (a, b) => Number(b.variant === "production") - Number(a.variant === "production"),
            );
            const production = group.find((run) => run.variant === "production") || group[0];
            const rows = group
              .map((run) => {
                const pending =
                  arr(run.orders).length && !arr(run.orders).some((order) => order.status !== "open");
                return `<div class="batch-run"><div><strong>${esc(run.variant || run.name || "Run")}</strong><small>${number(run.predictions || 0)} scored · ${number(arr(run.orders).length)} trades · ${esc(run.backend || "offline")}</small></div><span class="${pending ? "muted-cell" : pnlClass(run.pnl)}">${pending ? "Pending" : signedMoney(run.pnl)}</span>${run.id !== production.id ? `<button class="text-button compare-run" type="button" data-prod="${esc(production.id)}" data-run="${esc(run.id)}">Compare ↗</button>` : '<span class="baseline-chip">BASELINE</span>'}</div>`;
              })
              .join("");
            return `<article class="panel batch-card"><div class="batch-head"><div><div class="eyebrow">${esc(dateTime(Math.max(...group.map((run) => Number(run.created_at || 0)))))}</div><h3>${esc((production.batch_id ? production.name?.split(" · ").slice(0, -1).join(" · ") : production.name) || "Replay batch")}</h3></div><span class="dataset-pill">${esc((group[0].dataset || "Archive").split(" @ ")[0])}</span></div>${rows}</article>`;
          })
          .join("")
      : '<div class="panel empty-batches">No replay batches yet. Run production with one or more challengers to begin.</div>';
  }

  function renderForwardHistory() {
    $("forward-history").innerHTML = arr(state.forward_tests).length
      ? arr(state.forward_tests)
          .map((study) => {
            const runIds = arr(study.run_ids);
            const challengers = arr(study.variants).filter((name) => name !== "production");
            const reports = runIds
              .map((id) => arr(state.runs).find((run) => String(run.id) === String(id)))
              .filter(Boolean);
            const baseline = reports.find((run) => run.variant === "production") || reports[0];
            const links = reports
              .filter((run) => run.id !== baseline?.id)
              .map(
                (run) =>
                  `<button class="text-button compare-forward" type="button" data-prod="${esc(baseline.id)}" data-run="${esc(run.id)}">${esc(run.variant || run.name)} vs production ↗</button>`,
              )
              .join("");
            return `<article class="panel forward-card"><div class="forward-card-head"><div><div class="eyebrow">${esc(study.date)} · ${esc(dateTime(study.created_at))}</div><h3>${esc(study.name || "Forward study")}</h3></div>${badge(study.status)}</div><p>${number(study.settled)} / ${number(study.total)} markets settled · Production + ${number(challengers.length)} challenger${challengers.length === 1 ? "" : "s"}${challengers.length ? ` (${esc(challengers.join(", "))})` : ""}</p><div class="forward-card-actions">${study.status === "settled" ? "" : `<button class="secondary-button settle-forward" type="button" data-id="${esc(study.id)}">Check settlements</button>`}${links}</div></article>`;
          })
          .join("")
      : '<div class="panel empty-batches">No forward studies yet.</div>';
  }

  function renderRunSelectors() {
    const runs = arr(state.runs);
    const ids = runs.map((run) => String(run.id));
    if (!ids.includes(String(selectedRuns[0])))
      selectedRuns[0] =
        runs.find((run) => run.variant === "production")?.id ?? runs[1]?.id ?? runs[0]?.id ?? null;
    if (!ids.includes(String(selectedRuns[1])))
      selectedRuns[1] = runs.find((run) => run.id !== selectedRuns[0])?.id ?? runs[0]?.id ?? null;
    for (const [index, id] of ["variant-a", "variant-b"].entries()) {
      $(id).innerHTML = runs.length
        ? runs.map(runOption).join("")
        : "<option>No runs available</option>";
      $(id).disabled = !runs.length;
      if (selectedRuns[index] != null) $(id).value = String(selectedRuns[index]);
    }
    $("sample-note").textContent = replaySource()?.synthetic
      ? "Synthetic data. No model calls. Changing prompts alone cannot change offline signal estimates."
      : selectedSourceId !== "default" || state.backend === "intrinsic"
        ? "Uses only compatible recorded forecasts. No new model calls. Results remain provisional until markets settle."
        : "Offline archived replay makes no paid calls. Prompt-only edits do not change offline signal forecasts.";
  }

  function resultCard(run, label) {
    const resolved = arr(run.orders).filter((order) => order.status !== "open");
    const wins = resolved.filter((order) => order.status === "won").length;
    const winRate = resolved.length ? `${Math.round((wins / resolved.length) * 100)}%` : "—";
    const pending = arr(run.orders).length > 0 && resolved.length === 0;
    const scored = Number(run.predictions || 0);
    const atCutoff =
      run.cutoff && run.decision_portfolio
        ? `<p class="cutoff-portfolio">At cutoff: cash ${money(run.decision_portfolio.cash)} · open ${money(run.decision_portfolio.exposure)} · P&L ${signedMoney(run.decision_portfolio.pnl)} · Final equity includes later settlements.</p>`
        : "";
    return `<div class="result-header"><div><span class="result-tag">${esc(label)}</span><h3>${esc(run.name || `Run ${run.id}`)}</h3></div><span class="dataset-pill">${esc(run.backend || "offline")}</span></div><div class="result-dataset">${esc((run.dataset || "Unknown dataset").split(" @ ")[0])} ${run.cutoff ? "· Through " + esc(dateTime(run.cutoff)) : ""} · ${esc(run.variant || "production")} ${idCode(run.fingerprint)} · Revision ${idCode(run.revision)} · Model ${esc(run.estimator || "mean")} · Edge ${pct(run.min_edge)} · ${number(scored)} scored predictions${run.forecast_set ? ` · Forecast set ${idCode(run.forecast_set)}` : ""}</div>${atCutoff}<div class="result-hero"><strong class="${pending ? "muted-cell" : pnlClass(run.pnl)}">${pending ? "Pending" : signedMoney(run.pnl)}</strong><span>${pending ? "P&L awaits settlement" : `realized P&L / ${pct(Number(run.pnl) / Number(run.initial || 1))} return`}</span></div>${scored === 0 ? '<p class="score-pending">No scores yet. Brier scores are unknown until outcomes settle.</p>' : ""}<div class="result-stats"><div class="result-stat"><small>Final equity</small><strong>${money(run.equity)}</strong></div><div class="result-stat"><small>Trades / win rate</small><strong>${number(arr(run.orders).length)} / ${winRate}</strong></div><div class="result-stat"><small>Brier / market</small><strong>${run.brier == null ? "—" : Number(run.brier).toFixed(3)} / ${run.market_brier == null ? "—" : Number(run.market_brier).toFixed(3)}</strong></div></div>`;
  }

  function renderVersionComparison(a, b) {
    const panel = $("run-version-panel");
    const left = a.snapshot,
      right = b.snapshot;
    if (!left || !right) {
      panel.innerHTML =
        '<div class="panel-header"><div><div class="eyebrow">VERSION INSPECTION</div><h2>Historical configuration</h2></div></div><p class="version-fallback">A saved configuration snapshot is unavailable for one of these runs.</p>';
      return;
    }
    const configChanges = differences(left.config, right.config);
    const promptChanges = differences(left.prompts, right.prompts);
    const offlineOnly = (a.backend || "offline") === "offline" && (b.backend || "offline") === "offline";
    const promptNotice =
      offlineOnly && promptChanges.length
        ? '<p class="version-caveat">These runs use offline archived signals. Prompt changes did not alter forecasts in this comparison; only replay policy and signal inputs can change trades.</p>'
        : "";
    panel.innerHTML = `<div class="panel-header"><div><div class="eyebrow">HISTORICAL SNAPSHOTS</div><h2>Version differences</h2></div><span class="panel-header-note">${number(configChanges.length)} config · ${number(promptChanges.length)} prompt changes</span></div><div class="version-compare-body"><div class="version-run-labels"><span>${esc(a.variant || "production")} ${idCode(a.fingerprint)}</span><span>${esc(b.variant || "production")} ${idCode(b.fingerprint)}</span></div>${promptNotice}<details class="version-inspector" ${configChanges.length || promptChanges.length ? "open" : ""}><summary>Inspect saved configuration and prompt differences</summary><div class="version-inspector-body"><h4>CONFIGURATION</h4>${diffHtml(configChanges, a.name || "Baseline", b.name || "Comparison")}<h4>PROMPTS</h4>${diffHtml(promptChanges, a.name || "Baseline", b.name || "Comparison", true)}</div></details></div>`;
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

  function latestForecasts(run) {
    const byTicker = new Map();
    arr(run.decisions).forEach((decision) => {
      if (
        !decision.ticker ||
        decision.probability == null ||
        !Number.isFinite(Number(decision.probability))
      )
        return;
      const previous = byTicker.get(decision.ticker);
      if (
        !previous ||
        Number(decision.created_at || 0) > Number(previous.created_at || 0) ||
        (Number(decision.created_at || 0) === Number(previous.created_at || 0) &&
          Number(decision.id || 0) > Number(previous.id || 0))
      )
        byTicker.set(decision.ticker, decision);
    });
    return byTicker;
  }
  function tickerTrade(run, ticker) {
    const orders = arr(run.orders).filter((order) => order.ticker === ticker);
    if (!orders.length) return { label: "No trade", key: "none" };
    return {
      label: orders
        .map(
          (order) =>
            `${order.side} ${number(order.quantity)}${order.status !== "open" ? ` · ${order.status}` : ""}`,
        )
        .join(", "),
      key: orders
        .map((order) => `${order.side}:${order.quantity}:${order.price}:${order.status}`)
        .sort()
        .join("|"),
    };
  }
  function renderProbabilityComparison(a, b, sameDataset) {
    const panel = $("probability-panel");
    panel.hidden = !sameDataset;
    if (!sameDataset) return;
    const left = latestForecasts(a),
      right = latestForecasts(b);
    const tickers = [...new Set([...left.keys(), ...right.keys()])].sort();
    let changed = 0;
    const rows = tickers
      .map((ticker) => {
        const first = left.get(ticker),
          second = right.get(ticker);
        const firstTrade = tickerTrade(a, ticker),
          secondTrade = tickerTrade(b, ticker);
        const probabilityChanged =
          !first || !second || Math.abs(Number(first.probability) - Number(second.probability)) > 1e-9;
        const tradeChanged = firstTrade.key !== secondTrade.key;
        const change =
          probabilityChanged && tradeChanged
            ? "Forecast + trade"
            : probabilityChanged
              ? "Forecast"
              : tradeChanged
                ? "Trade"
                : "Same";
        if (change !== "Same") changed++;
        const delta =
          first && second ? (Number(second.probability) - Number(first.probability)) * 100 : null;
        const deltaText =
          delta == null
            ? "—"
            : `${delta > 0 ? "+" : ""}${delta.toFixed(Math.abs(delta) < 0.05 && delta !== 0 ? 3 : 1)} pp`;
        return `<tr><td class="market-cell"><strong>${esc(first?.title || second?.title || ticker)}</strong><small>${esc(ticker)}</small></td><td class="num">${pct(first?.probability)}</td><td class="num">${pct(second?.probability)}</td><td class="num ${pnlClass(delta)}">${esc(deltaText)}</td><td>${esc(firstTrade.label)}</td><td>${esc(secondTrade.label)}</td><td class="${change === "Same" ? "muted-cell" : "different"}">${esc(change)}</td></tr>`;
      })
      .join("");
    panel.innerHTML = `<div class="panel-header"><div><div class="eyebrow">FORECAST-LEVEL REVIEW</div><h2>Probabilities by ticker <span class="count-badge">${number(tickers.length)}</span></h2></div><span class="panel-header-note">Latest non-null decision · ${number(changed)} changed</span></div><p class="forecast-compare-note">Includes markets without trades. Scores require settled outcomes.</p><div class="table-scroll"><table><thead><tr><th>MARKET</th><th class="num">BASELINE YES P</th><th class="num">COMPARISON YES P</th><th class="num">Δ</th><th>BASELINE TRADE</th><th>COMPARISON TRADE</th><th>CHANGE</th></tr></thead><tbody>${rows || '<tr><td colspan="7" class="table-empty">No non-null probabilities recorded in either run.</td></tr>'}</tbody></table></div>`;
  }

  function renderComparison() {
    const runs = arr(state.runs);
    const a = runs.find((run) => String(run.id) === String(selectedRuns[0]));
    const b = runs.find((run) => String(run.id) === String(selectedRuns[1]));
    $("backtest-results").hidden = !a || !b;
    if (!a || !b) return;
    $("baseline-card").innerHTML = resultCard(a, "BASELINE");
    $("challenger-card").innerHTML = resultCard(b, "COMPARISON");
    renderVersionComparison(a, b);
    const sameDataset = a.dataset === b.dataset;
    renderProbabilityComparison(a, b, sameDataset);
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
    $("step-button").querySelector("span").textContent =
      state.backend === "intrinsic" ? "Check settlements" : "Advance cycle";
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
    renderSources();
    variantChoices("backtest-variants", backtestChallengers);
    variantChoices("forward-variants", forwardChallengers, true);
    renderInspector();
    renderRunSelectors();
    renderBatchResults();
    renderForwardHistory();
    renderJobs();
    renderComparison();
    $("settle-mode").textContent = state.settle_interval
      ? `While the server is running, it checks past dates every ${number(state.settle_interval / 60)} minutes. Scoring uses only frozen predictions.`
      : "Check outcomes manually from the study history. No new model calls are made.";
    $("forward-date").min = state.tomorrow || "";
    if (!$("forward-date").value || $("forward-date").value < state.tomorrow)
      $("forward-date").value = state.tomorrow || "";
    $("start-forward").disabled =
      !state.forward_enabled || forwardChallengers.size < 1 || forwardChallengers.size > 5;
    if (!state.forward_enabled)
      setMessage(
        "forward-message",
        "Forward capture is unavailable in this environment. Existing studies remain visible below.",
      );
  }

  async function refresh() {
    try {
      state = await request("/api/state");
      render();
    } catch (error) {
      for (const id of ["desk-message", "backtest-message", "forward-message"])
        setMessage(id, error.message, true);
    }
  }

  function attachJobs(result) {
    if (!state) return;
    const incoming = arr(result.jobs);
    const ids = new Set(incoming.map((job) => String(job.id)));
    state.jobs = [...incoming, ...arr(state.jobs).filter((job) => !ids.has(String(job.id)))];
    renderJobs();
  }
  async function pollJobs() {
    if (
      jobsPolling ||
      !state ||
      !arr(state.jobs).some((job) => ["queued", "running"].includes(job.status))
    )
      return;
    jobsPolling = true;
    try {
      const before = new Map(arr(state.jobs).map((job) => [String(job.id), job.status]));
      const result = await request("/api/jobs");
      state.jobs = arr(result.jobs);
      renderJobs();
      if (
        state.jobs.some(
          (job) =>
            ["completed", "failed", "interrupted"].includes(job.status) &&
            !["completed", "failed", "interrupted"].includes(before.get(String(job.id))),
        )
      ) {
        await refresh();
        for (const kind of ["backtest", "forward"]) {
          const jobs = state.jobs.filter((j) =>
            kind === "backtest" ? j.kind === "backtest" : j.kind !== "backtest",
          );
          if (jobs.length && !jobs.some((j) => ["queued", "running"].includes(j.status))) {
            const group = jobs.filter((j) => j.batch_id === jobs[0].batch_id);
            const failed = group.find((j) => j.error);
            const target = kind === "backtest" ? "backtest-message" : "forward-message";
            setMessage(target, failed?.error || "", !!failed);
          }
        }
      }
    } catch (error) {
      setMessage("backtest-message", `Job polling: ${error.message}`, true);
    } finally {
      jobsPolling = false;
    }
  }

  function showComparison(prod, run) {
    selectedRuns = [prod, run];
    setView("backtests");
    renderRunSelectors();
    renderComparison();
    document.querySelector(".compare-toolbar").scrollIntoView({ behavior: "smooth", block: "start" });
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
  $("strategy-select").addEventListener("change", (event) => {
    inspectedVariant = event.target.value;
    inspectorSignature = null;
    renderInspector();
  });
  $("replay-source").addEventListener("change", (event) => {
    selectedSourceId = event.target.value;
    renderSources();
    variantChoices("backtest-variants", backtestChallengers);
    renderRunSelectors();
  });
  for (const [id, selected, forward] of [
    ["backtest-variants", backtestChallengers, false],
    ["forward-variants", forwardChallengers, true],
  ]) {
    $(id).addEventListener("change", (event) => {
      if (event.target.type !== "checkbox") return;
      event.target.checked ? selected.add(event.target.value) : selected.delete(event.target.value);
      if (forward)
        $("start-forward").disabled = !state.forward_enabled || selected.size < 1 || selected.size > 5;
    });
  }
  $("variant-a").addEventListener("change", (event) => {
    selectedRuns[0] = event.target.value;
    renderComparison();
  });
  $("variant-b").addEventListener("change", (event) => {
    selectedRuns[1] = event.target.value;
    renderComparison();
  });
  $("batch-results").addEventListener("click", (event) => {
    const button = event.target.closest(".compare-run");
    if (button) showComparison(button.dataset.prod, button.dataset.run);
  });
  $("forward-history").addEventListener("click", async (event) => {
    const compare = event.target.closest(".compare-forward");
    if (compare) {
      showComparison(compare.dataset.prod, compare.dataset.run);
      return;
    }
    const button = event.target.closest(".settle-forward");
    if (!button) return;
    button.disabled = true;
    button.textContent = "Checking…";
    try {
      const result = await request(`/api/forward/${encodeURIComponent(button.dataset.id)}/settle`, {
        method: "POST",
        body: "{}",
      });
      attachJobs(result);
      setMessage("forward-message", "Settlement check queued. No forecasting calls will be made.");
    } catch (error) {
      setMessage("forward-message", error.message, true);
    } finally {
      button.disabled = false;
      button.textContent = "Check settlements";
    }
  });
  $("step-button").addEventListener("click", async () => {
    const button = $("step-button");
    button.disabled = true;
    button.querySelector("span").textContent =
      state?.backend === "intrinsic" ? "Checking…" : "Advancing…";
    try {
      const previousDataset = state.dataset;
      state = await request("/api/step", { method: "POST", body: "{}" });
      if (state.backend === "intrinsic" && state.dataset !== previousDataset)
        selectedRuns = [null, null];
      render();
      if (!state.last_error)
        setMessage(
          "desk-message",
          state.backend === "intrinsic"
            ? "Checked for settlements. No new model calls."
            : `Cycle advanced as of ${dateTime(state.now)}.`,
        );
    } catch (error) {
      setMessage("desk-message", error.message, true);
    } finally {
      button.disabled = false;
      button.querySelector("span").textContent =
        state?.backend === "intrinsic" ? "Check settlements" : "Advance cycle";
    }
  });
  $("backtest-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = $("run-backtest");
    button.disabled = true;
    button.querySelector("span").textContent = "Queueing…";
    const edgeRaw = $("min-edge").value.trim();
    const min_edge = edgeRaw ? Number(edgeRaw) : null;
    const estimator = $("estimator").value || null;
    const cutoff = $("cutoff").value ? Date.parse($("cutoff").value + "Z") / 1000 : null;
    if (replaySource() && !arr(replaySource().compatible).includes("production")) {
      setMessage("backtest-message", "Production needs a fresh recording for this dataset.", true);
      button.querySelector("span").textContent = "Run batch";
      return;
    }
    if (
      (min_edge != null && (!Number.isFinite(min_edge) || min_edge < 0 || min_edge > 1)) ||
      (cutoff != null && !Number.isFinite(cutoff))
    ) {
      setMessage("backtest-message", "Check the optional edge and cutoff values.", true);
      button.disabled = false;
      button.querySelector("span").textContent = "Run batch";
      return;
    }
    try {
      const result = await request("/api/backtests/batch", {
        method: "POST",
        body: JSON.stringify({
          ...($("run-name").value.trim() ? { name: $("run-name").value.trim() } : {}),
          variants: [...backtestChallengers],
          source_id: selectedSourceId,
          cutoff,
          min_edge,
          estimator,
        }),
      });
      attachJobs(result);
      setMessage(
        "backtest-message",
        `${number(arr(result.jobs).length)} replay job${arr(result.jobs).length === 1 ? "" : "s"} queued. Production is included. Progress appears below.`,
      );
      $("backtest-jobs-panel").scrollIntoView({ behavior: "smooth", block: "start" });
    } catch (error) {
      setMessage("backtest-message", error.message, true);
    } finally {
      button.disabled = !!replaySource() && !arr(replaySource().compatible).includes("production");
      button.querySelector("span").textContent = "Run batch";
    }
  });
  $("forward-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = $("start-forward");
    const date = $("forward-date").value;
    if (
      !state?.forward_enabled ||
      date < (state.tomorrow || "") ||
      forwardChallengers.size < 1 ||
      forwardChallengers.size > 5 ||
      !$("confirm-cost").checked
    ) {
      setMessage(
        "forward-message",
        "Choose a future date and 1–5 challengers, then confirm the paid calls.",
        true,
      );
      return;
    }
    button.disabled = true;
    button.querySelector("span").textContent = "Queueing…";
    try {
      const result = await request("/api/forward", {
        method: "POST",
        body: JSON.stringify({
          ...($("forward-name").value.trim() ? { name: $("forward-name").value.trim() } : {}),
          date,
          variants: [...forwardChallengers],
          confirm_cost: true,
        }),
      });
      attachJobs(result);
      $("confirm-cost").checked = false;
      setMessage(
        "forward-message",
        "Forward capture started. Paid forecast jobs and their stages appear below. Orders remain paper only.",
      );
      $("forward-jobs-panel").scrollIntoView({ behavior: "smooth", block: "start" });
    } catch (error) {
      setMessage("forward-message", error.message, true);
    } finally {
      button.disabled = false;
      button.querySelector("span").textContent = "Start forward test";
    }
  });
  window.addEventListener("hashchange", () =>
    setView(["#backtests", "#forward"].includes(location.hash) ? location.hash.slice(1) : "desk"),
  );
  setView(["#backtests", "#forward"].includes(location.hash) ? location.hash.slice(1) : "desk");
  refresh();
  setInterval(pollJobs, 1600);
  setInterval(() => {
    if (
      state &&
      !document.hidden &&
      !arr(state.jobs).some((job) => ["queued", "running"].includes(job.status))
    )
      refresh();
  }, 30000);
})();
