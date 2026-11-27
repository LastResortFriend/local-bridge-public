/* Explicit operator inputs. Model output is text, never executable markup. */
"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const routes = {ask: "/api/prompts", inspect: "/api/inspections"};
  const states = {ask: null, inspect: null};
  const fresh = {ask: false, inspect: false};
  let pending = null, submitting = false, refreshing = false;
  try {
    const saved = JSON.parse(sessionStorage.getItem("lb-console-pending") || "null");
    if (saved?.id) pending = {mode: "ask", payload: saved};
    else if (saved?.payload?.id && routes[saved.mode]) pending = saved;
  } catch (_) { /* The backend remains the durable source. */ }
  if (pending) $("prompt-mode").value = pending.mode;
  const mode = () => $("prompt-mode").value === "inspect" ? "inspect" : "ask";
  const limit = () => mode() === "inspect" ? 2000 : 8000;
  const note = text => { $("submission-status").textContent = text; };
  const records = () => Object.entries(states).flatMap(([kind, state]) =>
    (state?.requests || []).map(item => ({...item, mode: kind})))
    .sort((a, b) => b.created - a.created).slice(0, 20);
  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
  }
  function savePending(value) {
    pending = value;
    try {
      if (value) sessionStorage.setItem("lb-console-pending", JSON.stringify(value));
      else sessionStorage.removeItem("lb-console-pending");
    } catch (_) { /* An admitted request remains in the backend outbox. */ }
    $("reconcile").hidden = !pending;
  }
  function updateMode() {
    const inspect = mode() === "inspect";
    $("prompt").maxLength = limit();
    $("prompt-size").textContent = `${new TextEncoder().encode($("prompt").value).length.toLocaleString()} / ${limit().toLocaleString()} bytes`;
    $("mode-detail").textContent = inspect
      ? "Up to three DeepSeek turns under one run budget. It may read additional ranges only from the files selected below. No code changes or tests."
      : "One ordinary consultation. Relevant context must be supplied explicitly; no automatic follow-up.";
    $("send").textContent = inspect ? "Start native inspection" : "Send to DeepSeek";
  }
  function excerpts() {
    return $("excerpts").value.trim().split(/\n+/).map(line => {
      const match = /^([^:]+):(\d+)-(\d+)$/.exec(line.trim());
      if (!match) throw new Error("Use path:start-end for each excerpt");
      return {path: match[1], start_line: Number(match[2]), end_line: Number(match[3])};
    });
  }
  function identity() {
    return [...crypto.getRandomValues(new Uint8Array(16))]
      .map(value => value.toString(16).padStart(2, "0")).join("");
  }
  const mailbox = () => states[mode()]?.options?.github_repo || "";
  function handoff() {
    const lines = [
      "Local Bridge — manual GPT handoff",
      "Repository: " + mailbox(),
      "Branch: " + (states[mode()]?.options?.branch || ""),
      "Read README.md, then request fresh status before proposing changes.",
      "", "My request: " + $("gpt-note").value, ""
    ];
    for (const item of records().slice(0, 3)) {
      lines.push(`Request ${item.id}: ${item.state}; ${item.workspace}; ${item.profile}; mode ${item.mode}`,
        `Commit: ${item.head || "not pinned yet"}`, "Prompt: " + item.prompt,
        "Initial context: " + JSON.stringify(item.excerpts));
      const issues = item.turns?.length ? item.turns : [{issue: item.issue}];
      for (const turn of issues) {
        if (Number.isSafeInteger(turn.issue) && turn.issue > 0)
          lines.push(`Evidence: https://github.com/${mailbox()}/issues/${turn.issue}`);
      }
      lines.push("Response (advisory only): " + (item.result?.text || item.result?.error || "Pending / unavailable"), "");
    }
    $("handoff").value = lines.join("\n");
  }
  function render() {
    updateMode();
    const selected = mode(), state = states[selected];
    const options = state?.options || {};
    const items = records();
    if (pending) {
      const found = items.find(item => item.id === pending.payload.id && item.mode === pending.mode);
      if (found) { savePending(null); note(`Original request ${found.id} is ${found.state}. No replacement was submitted.`); }
    }
    for (const [id, values] of [["prompt-workspace", options.workspaces], ["prompt-profile", options.profiles]]) {
      if (!Array.isArray(values)) continue;
      const input = $(id), chosen = input.value;
      if ([...input.options].map(option => option.value).join() !== values.join()) {
        input.replaceChildren(...values.map(value => {
          const option = element("option", value); option.value = value; return option;
        }));
        if (values.includes(chosen)) input.value = chosen;
      }
    }
    $("connection").textContent = !fresh[selected] ? "Selected console unavailable"
      : state?.worker_error ? "Original requests need attention" : "Local console connected";
    $("send").disabled = submitting || !!pending || !fresh[selected] || !options.available;
    $("prompt-mode").disabled = submitting || !!pending;
    $("reconcile").hidden = !pending;
    const limits = options.limits;
    $("limits").textContent = limits
      ? `Shared limits: $${limits.max_call_usd} / call · $${limits.max_run_usd} / run · $${limits.max_day_usd} / day. All inspection turns share one run. Existing usage also applies.`
      : options.error || "Limits unavailable";
    const cards = items.map(item => {
      const card = element("article", undefined, "response");
      const header = element("div", undefined, "response-head");
      const warning = ["blocked", "unknown", "submission_unknown", "refused", "incomplete"].includes(item.state);
      header.append(element("h3", `${item.mode === "inspect" ? "Native inspection" : "Consultation"} · ${item.profile} · ${item.workspace}`),
        element("span", item.state.replaceAll("_", " "), warning ? "state warning" : "state"));
      card.append(header, element("p", `${new Date(item.created * 1000).toLocaleString()} · request ${item.id}${item.head ? " · " + item.head.slice(0, 12) : ""}`, "response-meta"));
      const detail = element("details");
      detail.append(element("summary", "Your prompt & selected context"),
        element("pre", item.prompt + "\n\n" + item.excerpts.map(value => `${value.path}:${value.start_line}-${value.end_line}`).join("\n")));
      card.append(detail);
      if (item.result?.text) card.append(element("pre", item.result.text, "answer"));
      if (item.result?.error) card.append(element("p", item.result.error, "error"));
      if (!item.result?.text && !item.result?.error)
        card.append(element("p", "Waiting for the original Bridge result. Closing this tab does not create another request.", "hint"));
      if (item.result?.accounted_usd)
        card.append(element("p", `Accounted / reserved: $${item.result.accounted_usd}. Not a provider invoice.`, "hint"));
      const turns = Array.isArray(item.turns) ? item.turns : [{issue: item.issue}];
      if (item.mode === "inspect") card.append(element("p", `${turns.length} / 3 turns · read-only · one shared run budget`, "hint"));
      for (const turn of turns) {
        if (Number.isSafeInteger(turn.issue) && turn.issue > 0) {
          const link = element("a", `${turn.turn ? "Turn " + turn.turn + " · " : ""}Issue #${turn.issue} ↗`);
          link.href = `https://github.com/${mailbox()}/issues/${turn.issue}`;
          link.target = "_blank"; link.rel = "noopener noreferrer";
          const row = element("p"); row.append(link); card.append(row);
        }
      }
      return card;
    });
    $("responses").replaceChildren(...(cards.length ? cards : [element("div", "Your first prompt will appear here with its request identity and outcome.", "empty")]));
    $("history-note").textContent = `${items.length} recent operator requests · consultations and native inspections`;
    handoff();
  }
  async function refresh() {
    if (refreshing) return;
    refreshing = true;
    await Promise.all(Object.entries(routes).map(async ([kind, route]) => {
      try {
        const response = await fetch(route, {cache: "no-store"});
        const value = await response.json();
        if (!response.ok) throw new Error("Console unavailable");
        states[kind] = value; fresh[kind] = true;
      } catch (_) { fresh[kind] = false; }
    }));
    refreshing = false; render();
    if (!pending && $("submission-status").textContent === "Waiting for the local console.")
      note("Ready. Select the mode and source you intend to share.");
  }
  async function send(payload, selected) {
    if (submitting || !fresh[selected] || !states[selected]) return;
    submitting = true;
    savePending({mode: selected, payload}); render();
    note("Saving the original request. Provider execution is not established yet.");
    try {
      const response = await fetch(routes[selected], {method: "POST",
        headers: {"Content-Type": "application/json", "X-Local-Bridge-CSRF": states[selected].csrf},
        body: JSON.stringify(payload)});
      const receipt = await response.json();
      if (!response.ok) {
        if ([400, 413].includes(response.status)) savePending(null);
        throw new Error(receipt.error || "No confirmed receipt");
      }
      savePending(null); $("ack").checked = false;
      note(`Request ${receipt.id} is ${receipt.state}. Original identity retained; no automatic paid retry.`);
    } catch (error) {
      note(`${error.message}. ${pending ? "Use Check original submission; do not send a replacement." : "Correct the input before sending."}`);
    } finally { submitting = false; await refresh(); render(); }
  }
  $("prompt-form").addEventListener("submit", event => {
    event.preventDefault();
    if (pending) { note("Reconcile the original submission first."); return; }
    if (!$("ack").checked) { note("Acknowledge the selected mode and destinations first."); return; }
    try {
      if (new TextEncoder().encode($("prompt").value).length > limit()) throw new Error(`Prompt exceeds ${limit()} bytes`);
      send({id: identity(), workspace: $("prompt-workspace").value, profile: $("prompt-profile").value,
        prompt: $("prompt").value, excerpts: excerpts()}, mode());
    } catch (error) { note(error.message); }
  });
  $("reconcile").addEventListener("click", async () => {
    await refresh();
    if (pending && fresh[pending.mode]) await send(pending.payload, pending.mode);
  });
  $("prompt-mode").addEventListener("change", () => { $("ack").checked = false; render(); });
  $("prompt").addEventListener("input", updateMode);
  $("gpt-note").addEventListener("input", handoff);
  $("copy-handoff").addEventListener("click", async () => {
    handoff();
    try {
      await navigator.clipboard.writeText($("handoff").value);
      $("copy-status").textContent = "Handoff copied. Paste it into your manual GPT chat.";
    } catch (_) {
      $("handoff").closest("details").open = true;
      $("handoff").focus(); $("handoff").select();
      $("copy-status").textContent = "Select and copy the handoff below.";
    }
  });
  updateMode(); handoff(); refresh(); setInterval(refresh, 5000);
})();
