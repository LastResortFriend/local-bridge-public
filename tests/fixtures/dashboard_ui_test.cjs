"use strict";
// Dependency-free DOM fixture: execute the shipped page script, including refresh
// and picker events. It deliberately exposes no application-only testing hooks.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const scenario = process.argv[2];
const NOW = Math.floor(Date.now() / 1000);
const A = "a".repeat(40), B = "b".repeat(40), C = "c".repeat(40);
const REPO = "https://github.com/example-owner/local-bridge";
const REVISION = "dashboard-workflow-a-r1";
class Node {
  constructor(tag = "#text", content = "") { this.tagName = tag; this.children = []; this.content = content; this.className = ""; this.scrollTop = 0; this.value = ""; this.listeners = {}; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; this.content = ""; }
  addEventListener(name, callback) { this.listeners[name] = callback; }
  get options() { return this.children; }
  set textContent(value) { this.content = String(value); this.children = []; }
  get textContent() { return this.content + this.children.map((node) => node.textContent).join(" "); }
}
function source(data) { return { data, state: "fresh", observed_at: NOW, partial: false }; }
function row(name, worker = null) {
  return { name, state: "fresh", observed_at: NOW, proposals: [], active_write: source(null),
    lease: worker ? { worker, objective: `Work in ${name}`, state: "active", acquired_at: NOW - 60, expires_at: NOW + 1200, head: A } : null };
}
function workItem(number = 42) {
  return { number, title: "Show complete team workflow", url: `${REPO}/issues/${number}`, workspace: "local-bridge-builder-a", worker: "selfdev.builder-a", state: "open", assignment_state: "ready", status: "approved", assignment_revision: REVISION, updated_at: NOW - 10, partial: false,
    candidate: { sha: A, revision: REVISION, url: `${REPO}/issues/${number}#issuecomment-11`, observed_at: NOW - 40 },
    review: { sha: A, revision: REVISION, worker: "selfdev.optimizer", disposition: "approved", url: `${REPO}/issues/${number}#issuecomment-12`, observed_at: NOW - 20 }, integration: null };
}
function advisor() {
  return source({ provider: "deepseek", enabled: true, credential_present: null,
    config_state: "fresh", config_observed_at: NOW, accounting_state: "fresh", accounting_observed_at: NOW,
    profiles: [{ name: "pro", model: "deepseek-v4-pro", reasoning_effort: "high", max_output_tokens: 8192 }, { name: "flash", model: "deepseek-v4-flash", reasoning_effort: "high", max_output_tokens: 4096 }],
    limits: { max_calls_per_run: 3, max_calls_per_day: 40, max_call_usd: "0.20", max_run_usd: "0.50", max_day_usd: "5" },
    current_day: "2026-09-09", accounting_day: "2026-09-09", day_calls: 2, day_accounted_usd: "0.133985", pending_outcomes: 0, accounting_clock_ok: true,
    accounting_note: "Accounting estimates are not provider billing; unknown outcomes retain reservations.",
  });
}
function consultation(number, outcome = "completed", profile = "flash") {
  return { number, operation: "consult", workspace: "local-bridge", worker: "selfdev.integrator", state: "closed", updated_at: NOW, result_at: NOW, status: outcome === "completed" ? "succeeded" : "unknown",
    result: { ok: outcome === "completed", operation: "consult", profile, outcome, head: A, advisory: true, accounted_usd: "0.001144", estimated_cost_usd: "0.001144", usage_complete: true,
      usage: { prompt_tokens: 615, completion_tokens: 661, total_tokens: 1276, reasoning_tokens: 544 } } };
}
function fixture() {
  const names = ["local-bridge", "local-bridge-builder-a", "local-bridge-builder-b"];
  return { schema_version: 1, github_repo: "example-owner/local-bridge", generated_at: NOW, sources: {
    advisor: advisor(),
    registry: source({ workspaces: names.map((name) => ({ name })) }),
    local_git: source({ workspaces: names.map((name) => ({ name, head: A, clean: true, state: "fresh", observed_at: NOW, commits: [] })) }),
    coordination: source({ workspaces: [row(names[0]), row(names[1], "selfdev.builder-a"), row(names[2], "selfdev.builder-b")], pending_receipts: [] }),
    service: source({ active_state: "active" }), observation: source({ phase: "idle" }), github_refs: source({ main: A, runtime: A }),
    commands: source({ items: [{ number: 11, workspace: names[0], worker: "selfdev.integrator", operation: "claim", objective: "Plan next milestone", created_at: NOW - 30, result_at: NOW - 25, state: "closed", status: "succeeded", result: { ok: true } }] }),
    work_items: source({ items: [workItem()], omitted: 0 }),
  } };
}
async function page(snapshot) {
  const ids = new Map([...fs.readFileSync("dashboard/index.html", "utf8").matchAll(/id="([^"]+)"/g)].map((match) => [match[1], new Node("div")]));
  ids.get("command-filter").value = "all";
  const timers = [];
  let next = snapshot, failed = false, reloads = 0;
  const context = vm.createContext({ Node, URL, AbortController, Date,
    document: { getElementById: (id) => { assert(ids.has(id), `Missing HTML id ${id}`); return ids.get(id); }, createElement: (tag) => new Node(tag), createTextNode: (content) => new Node("#text", content) },
    window: { location: { reload() { reloads += 1; } }, setTimeout: (callback, delay) => { timers.push({ callback, delay }); return timers.length; }, clearTimeout() {}, setInterval() {} },
    fetch: async () => { if (failed) throw new Error("offline"); return { ok: true, json: async () => next }; },
  });
  vm.runInContext(fs.readFileSync("dashboard/dashboard.js", "utf8"), context);
  await new Promise(setImmediate);
  return { ids, reloads: () => reloads, cards: () => ids.get("role-grid").children, items: () => ids.get("work-item-list").children,
    select(value) { ids.get("workspace").listeners.change({ target: { value } }); },
    async refresh(value, offline = false) { next = value; failed = offline; await timers.filter((timer) => timer.delay === 5000).at(-1).callback(); },
  };
}
function descendants(node) { return [node, ...node.children.flatMap(descendants)]; }
async function run() {
  const snapshot = fixture();
  if (scenario === "snapshot") { process.stdout.write(JSON.stringify(snapshot)); return; }
  if (scenario === "advisor-current") {
    snapshot.sources.commands.data.items.push(consultation(746), { number: 756, operation: "advisor-status", workspace: "local-bridge", result_at: NOW - 20, state: "closed", status: "succeeded", result: { ok: true, credential_present: true } });
    const p = await page(snapshot);
    assert.equal(p.ids.get("advisor-state").textContent, "Enabled configuration");
    assert.match(p.ids.get("advisor-metrics").textContent, /Accounted \/ reserved.*\$0.133985/);
    assert.match(p.ids.get("advisor-details").textContent, /Daemon last reported credential present/);
    assert.match(p.ids.get("advisor-details").textContent, /Pro · deepseek-v4-pro.*Flash · deepseek-v4-flash/);
    const consults = p.ids.get("advisor-list").textContent;
    assert.match(consults, /Completed advice/);
    assert.match(consults, /Input 615 · output 661 · total 1276 · reasoning 544 \(included in output\)/);
    p.select("local-bridge-builder-b");
    assert.equal(p.ids.get("advisor-list").textContent, consults, "Advisor history must remain global");
    assert.match(p.ids.get("advisor-details").textContent, /do not prove a successful call/);
  } else if (scenario === "expanded-history") {
    snapshot.sources.commands.data.items = Array.from({ length: 400 }, (_, index) => consultation(400 - index));
    snapshot.sources.commands.partial = true;
    snapshot.sources.local_git.data.workspaces[0].commits = Array.from({ length: 20 }, (_, index) => ({ sha: A, subject: `Commit ${index + 1}`, committed_at: NOW - index }));
    const p = await page(snapshot);
    assert.equal(p.ids.get("advisor-list").children.length, 400);
    assert.match(p.ids.get("advisor-window").textContent, /400 observed · all cached consultations.*partial/);
    assert.equal(p.ids.get("command-list").children.length, 400);
    assert.equal(p.ids.get("commit-list").children.length, 20);
    assert.match(p.ids.get("changes-title").textContent, /20 observed/);
    assert.match(p.ids.get("commit-list").children[19].textContent, /Commit 20/);
    snapshot.sources.commands.data.items.push(consultation(401));
    snapshot.sources.local_git.data.workspaces[0].commits.push({ sha: A, subject: "Outside retained window", committed_at: NOW });
    await p.refresh(snapshot);
    assert.equal(p.ids.get("advisor-list").children.length, 400);
    assert.equal(p.ids.get("command-list").children.length, 400);
    assert.equal(p.ids.get("commit-list").children.length, 20);
    p.select("local-bridge-builder-b");
    assert.equal(p.ids.get("advisor-list").children.length, 400, "Cached consultation history remains team-wide");
    assert.match(p.ids.get("changes-title").textContent, /0 observed/);
  } else if (scenario === "advisor-unknown") {
    const unknown = consultation(758, "unknown", "pro");
    Object.assign(unknown.result, { usage: null, usage_complete: false, estimated_cost_usd: null, accounted_usd: "0.132841", error: "Provider request unavailable or invalid.", error_kind: "network_deadline", text: "PROVIDER_ANSWER_MUST_NOT_RENDER" });
    const pending = consultation(759, "reserved", "pro");
    Object.assign(pending.result, { consultation_pending: true, usage: null });
    const incomplete = consultation(760, "incomplete");
    const partial = consultation(761); partial.partial = true;
    snapshot.sources.commands.data.items = [unknown, pending, incomplete, partial];
    const p = await page(snapshot);
    const rows = p.ids.get("advisor-list").children;
    assert.match(rows[0].textContent, /Outcome unknown/);
    assert.match(p.ids.get("command-list").children[0].textContent, /Outcome unknown/);
    assert.doesNotMatch(p.ids.get("command-list").children[0].textContent, /Failed/);
    assert.match(rows[0].textContent, /Token usage unavailable.*Accounted \/ reserved \$0.132841 · estimated cost Unavailable/);
    assert.match(rows[0].textContent, /Reported cause: Total deadline reached/);
    assert.doesNotMatch(rows[0].textContent, /Completed advice|PROVIDER_ANSWER|Input 0/);
    assert.match(rows[1].textContent, /Reserved · outcome pending/);
    assert.match(rows[2].textContent, /Incomplete advice/);
    assert.match(rows[3].textContent, /Outcome unknown · partial/);
    assert(rows.every((row) => !row.className.includes("tone-success")));
    assert.match(p.ids.get("advisor-metrics").textContent, /Pending receipts 0/);
    delete unknown.result.error_kind; await p.refresh(snapshot);
    assert.doesNotMatch(p.ids.get("advisor-list").children[0].textContent, /Reported cause/);
  } else if (scenario === "advisor-stale") {
    const data = snapshot.sources.advisor.data;
    data.config_state = "stale"; data.config_observed_at = NOW - 300; data.config_error = "Configuration changed during collection";
    data.accounting_state = "stale"; data.accounting_observed_at = NOW - 600; data.accounting_error = "Ledger unavailable";
    snapshot.sources.advisor.partial = true;
    const p = await page(snapshot);
    assert.match(p.ids.get("advisor-state").textContent, /Cached · Enabled/);
    assert.match(p.ids.get("advisor-metrics").textContent, /Cached · Calls.*Last observed daily cap/);
    assert.match(p.ids.get("advisor-details").textContent, /Ledger unavailable/);
    assert.match(p.ids.get("advisor-freshness").textContent, /Configuration: stale.*Accounting: stale.*partial view/);
    await p.refresh(snapshot, true);
    assert.match(p.ids.get("advisor-freshness").textContent, /dashboard offline/);
    assert.doesNotMatch(p.ids.get("advisor-state").className, /success/);
  } else if (scenario === "advisor-unavailable") {
    delete snapshot.sources.advisor;
    const p = await page(snapshot);
    assert.equal(p.ids.get("advisor-state").textContent, "Configuration unknown");
    assert.match(p.ids.get("advisor-list").textContent, /does not establish that no calls have run/);
    assert.match(p.ids.get("advisor-details").textContent, /credential presence is unavailable/);
    assert.doesNotMatch(p.ids.get("advisor-metrics").textContent, /\$0|Calls.* 0 /);
    snapshot.sources.advisor = advisor();
    Object.assign(snapshot.sources.advisor.data, { accounting_clock_ok: false, day_calls: null, day_accounted_usd: null, pending_outcomes: 1 });
    await p.refresh(snapshot);
    assert.match(p.ids.get("advisor-details").textContent, /Accounting clock blocked/);
    assert.match(p.ids.get("attention-list").textContent, /clock is blocked/);
    assert.match(p.ids.get("attention-list").textContent, /receipts awaiting publication/);
    assert.match(p.ids.get("advisor-metrics").textContent, /Accounted \/ reserved Unavailable/);
  } else if (scenario === "dashboard-reload") {
    snapshot.dashboard_runtime = { loaded_code_fingerprint: "a".repeat(64), started_at: NOW - 50, observed_at: NOW, startup_checkout_head: A, observed_checkout_head: A, loaded_head: null, update_state: "unchanged", instance: "one" };
    const p = await page(snapshot);
    assert.equal(p.reloads(), 0, "Initial fingerprint must not reload the page");
    assert.match(p.ids.get("sources-grid").textContent, /Committed sources unchanged.*Loaded code \/ assets fingerprint aaaaaaaaaaaa/);
    assert.match(p.ids.get("sources-grid").textContent, /do not establish an exact loaded commit/);
    snapshot.dashboard_runtime.observed_at = NOW - 300; await p.refresh(snapshot);
    const runtimeCard = p.ids.get("sources-grid").children[0];
    assert.match(runtimeCard.textContent, /Cached · Committed sources unchanged/);
    assert(!descendants(runtimeCard).some((node) => node.className.includes("tone-success")), "Fresh snapshot generation must not refresh stale runtime evidence");
    snapshot.dashboard_runtime.observed_at = NOW;
    snapshot.dashboard_runtime.update_state = "restart_required"; await p.refresh(snapshot);
    assert.match(p.ids.get("sources-grid").textContent, /Restart required/);
    assert.equal(p.reloads(), 0, "Pending source publication must not reload an old sidecar page");
    snapshot.dashboard_runtime.instance = "two"; await p.refresh(snapshot);
    assert.equal(p.reloads(), 0, "Same code after service restart needs no new page load");
    snapshot.dashboard_runtime.loaded_code_fingerprint = "b".repeat(64); await p.refresh(snapshot);
    assert.equal(p.reloads(), 1, "New loaded assets must refresh an already-open page");
    await p.refresh(snapshot); assert.equal(p.reloads(), 1, "One fingerprint transition must reload only once");
  } else if (scenario === "global") {
    const p = await page(snapshot);
    assert.equal(p.cards().length, 4);
    assert.match(p.cards()[0].textContent, /Plan next milestone/);
    assert.match(p.cards()[1].textContent, /Holds lease/);
    assert.match(p.cards()[2].textContent, /Holds lease/);
    assert.match(p.cards()[3].textContent, /Review of #42/);
    assert.match(p.cards()[3].textContent, /approved/);
    assert.match(p.cards()[1].textContent, /Assigned #42/);
    const team = p.ids.get("role-grid").textContent;
    p.select("local-bridge-builder-b");
    assert.equal(p.ids.get("role-grid").textContent, team, "Workspace picker must not hide the other workers");
    assert.match(p.ids.get("writer-objective").textContent, /builder-b/);
    assert.match(p.ids.get("command-list").textContent, /No commands/);
    assert.match(p.ids.get("work-item-list").textContent, /Show complete team workflow/);
  } else if (scenario === "exact-workers") {
    snapshot.sources.coordination.data.workspaces = [row("local-bridge")];
    snapshot.sources.work_items.data.items = [];
    snapshot.sources.commands.data.items = ["selfdev.builder", "selfdev.reviewer", "selfdev.scout", "selfdev.builder-b-extra", "builder", "SELFDEV.OPTIMIZER", ""].map((worker, i) => ({ number: i + 1, worker, objective: "Unattributable event", workspace: "local-bridge", created_at: NOW, status: "queued" }));
    const p = await page(snapshot);
    for (const card of p.cards()) { assert.match(card.textContent, /No observation/); assert.doesNotMatch(card.textContent, /Unattributable event/); }
  } else if (scenario === "evidence") {
    const integrated = workItem();
    integrated.status = "integrated"; integrated.state = "closed";
    integrated.integration = { sha: C, candidate_sha: A, revision: REVISION, url: `${REPO}/issues/99#issuecomment-13`, observed_at: NOW - 5 };
    const mismatch = workItem(43); mismatch.review.sha = B;
    const partial = structuredClone(integrated); partial.number = 44; partial.partial = true; partial.error = "Comments unavailable";
    const malicious = workItem(45); malicious.url = "javascript:alert(1)"; malicious.candidate.url = "https://github.com/other/repo/issues/1"; malicious.title = "<img src=x onerror=alert(1)>";
    snapshot.sources.work_items.data.items = [integrated, mismatch, partial, malicious];
    const p = await page(snapshot);
    const find = (number) => p.items().find((item) => item.textContent.includes(`#${number} `));
    assert.match(find(42).textContent, /Recorded integrated/);
    assert.match(find(43).textContent, /Outcome unknown/);
    assert.match(find(44).textContent, /Outcome unknown/);
    assert.match(find(44).textContent, /Comments unavailable/);
    const links = descendants(find(42)).filter((node) => node.tagName === "a");
    assert(links.some((node) => node.href === `${REPO}/commit/${C}`));
    assert(links.some((node) => node.href === `${REPO}/issues/42#issuecomment-12`));
    assert(links.some((node) => node.title === A));
    assert(descendants(find(45)).every((node) => node.tagName !== "img" && (!node.href || node.href.startsWith(REPO))));
  } else if (scenario === "revision-identity") {
    const invalid = [
      (item) => { delete item.candidate.revision; delete item.review.revision; },
      (item) => { item.candidate.revision = "old-r0"; item.review.revision = "old-r0"; },
      (item) => { delete item.assignment_revision; },
      (item) => { item.assignment_revision = item.candidate.revision = item.review.revision = ""; },
      (item) => { item.assignment_revision = item.candidate.revision = item.review.revision = "invalid revision"; },
      (item) => { item.assignment_revision = item.candidate.revision = item.review.revision = 1; },
      (item) => { item.review.worker = "selfdev.builder-b"; },
      (item) => { item.review.worker = "selfdev.optimizer-extra"; },
      (item) => { delete item.review.worker; },
    ];
    const p = await page(snapshot);
    for (const status of ["approved", "integrated"]) {
      for (const mutate of invalid) {
        const item = workItem(); item.status = status;
        item.integration = { sha: C, candidate_sha: A, revision: REVISION, url: `${REPO}/issues/99`, observed_at: NOW - 5 };
        mutate(item);
        snapshot.sources.work_items.data.items = [item];
        await p.refresh(snapshot);
        assert.match(p.items()[0].textContent, /Outcome unknown/, `${status} accepted invalid identity: ${JSON.stringify(item)}`);
        assert(!descendants(p.items()[0]).some((node) => node.className.includes("tone-success")));
        if (item.review.worker === "selfdev.optimizer") {
          assert.match(p.cards()[3].textContent, /Review recorded · outcome unknown/);
          assert.doesNotMatch(p.cards()[3].textContent, /Recorded approved/);
        }
      }
    }
    const candidate = workItem(); candidate.status = "candidate"; delete candidate.candidate.revision;
    snapshot.sources.work_items.data.items = [candidate]; await p.refresh(snapshot);
    assert.match(p.items()[0].textContent, /Outcome unknown/);
    const integrated = workItem(); integrated.status = "integrated";
    integrated.integration = { sha: C, candidate_sha: A, revision: "old-r0", url: `${REPO}/issues/99`, observed_at: NOW - 5 };
    snapshot.sources.work_items.data.items = [integrated]; await p.refresh(snapshot);
    assert.match(p.items()[0].textContent, /Outcome unknown/);
    integrated.integration.revision = REVISION;
    await p.refresh(snapshot);
    assert.match(p.items()[0].textContent, /Recorded integrated/);
  } else if (scenario === "freshness") {
    snapshot.sources.coordination.data.workspaces[1].state = "stale";
    snapshot.sources.coordination.data.workspaces[1].error = "Checkout unavailable";
    snapshot.sources.work_items.state = "stale";
    snapshot.sources.work_items.partial = true;
    const p = await page(snapshot);
    assert.match(p.cards()[1].textContent, /Cached lease/);
    assert.match(p.cards()[2].textContent, /Holds lease/);
    assert.match(p.cards()[3].textContent, /Cached activity/);
    assert.match(p.ids.get("work-items-freshness").textContent, /Stale.*partial view/);
    assert.equal(p.ids.get("checkout-value").textContent, "Clean");
    snapshot.generated_at = NOW - 300;
    await p.refresh(snapshot);
    assert(p.cards().every((card) => !card.textContent.includes("Holds lease")));
    assert.match(p.ids.get("connection-banner").textContent, /not advanced/);
  } else if (scenario === "blocked") {
    snapshot.sources.commands.data.items.push({ number: 22, workspace: "local-bridge-builder-b", worker: "selfdev.builder-b", operation: "status", created_at: NOW, result_at: NOW, state: "closed", status: "succeeded", result: { ok: true, workspace_recovery: { state: "blocked", error: "Recovery pending", stage: "marker", observed_at: NOW } } });
    const p = await page(snapshot);
    assert.match(p.cards()[2].textContent, /Workspace blocked/);
    assert.doesNotMatch(p.cards()[1].textContent, /Workspace blocked/);
    assert.equal(p.ids.get("checkout-value").textContent, "Clean");
    p.select("local-bridge-builder-b");
    assert.equal(p.ids.get("daemon-value").textContent, "Workspace blocked");
    assert.match(p.ids.get("attention-list").textContent, /Recovery pending/);
  } else if (scenario === "proposal-link") {
    snapshot.sources.coordination.data.workspaces[0].proposals = [{ proposal: "durable", worker: "selfdev.optimizer", workspace: "local-bridge", issue: 475, objective: "Durable original Issue", priority: "normal", created_at: NOW, evidence: [] }];
    const p = await page(snapshot);
    const links = descendants(p.ids.get("proposal-list")).filter((node) => node.tagName === "a");
    assert(links.some((node) => node.href === `${REPO}/issues/475`));
    assert(!snapshot.sources.commands.data.items.some((item) => item.number === 475));
    assert(descendants(p.cards()[3]).some((node) => node.href === `${REPO}/issues/475`));
  } else if (scenario === "offline") {
    const p = await page(snapshot);
    await p.refresh(snapshot, true);
    assert.equal(p.ids.get("connection-status").textContent, "Dashboard offline");
    assert.match(p.cards()[1].textContent, /Cached lease/);
    assert.match(p.cards()[3].textContent, /Cached activity/);
    assert.match(p.ids.get("work-items-freshness").textContent, /Cached · dashboard offline/);
    assert.match(p.ids.get("work-item-list").textContent, /Cached · Review approved/);
    const unavailable = fixture(); delete unavailable.sources.work_items;
    await p.refresh(unavailable);
    assert.match(p.ids.get("work-item-list").textContent, /evidence is unavailable/);
  } else throw new Error(`Unknown scenario: ${scenario}`);
}
run().catch((error) => { process.stderr.write(`${error.stack}\n`); process.exitCode = 1; });
