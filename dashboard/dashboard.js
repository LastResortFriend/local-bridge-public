"use strict";

(() => {
  const repositoryUrl = () => typeof snapshot?.github_repo === "string" && /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(snapshot.github_repo) ? `https://github.com/${snapshot.github_repo}` : null;
  const SOURCE_NAMES = {
    registry: "Workspace registry", local_git: "Local Git", coordination: "Coordination",
    observation: "Daemon observation", service: "User service", github_refs: "GitHub references",
    commands: "GitHub mailbox", work_items: "Work-item evidence", advisor: "DeepSeek configuration & accounting",
  };
  const ROLES = [
    { name: "Orchestrator & Planner", key: "integrator", worker: "selfdev.integrator", duty: "Plan, assign & integrate" },
    { name: "Builder A", key: "builder-a", worker: "selfdev.builder-a", duty: "Implement assigned feature work" },
    { name: "Builder B", key: "builder-b", worker: "selfdev.builder-b", duty: "Implement assigned feature work" },
    { name: "Optimizer", key: "optimizer", worker: "selfdev.optimizer", duty: "Review, reproduce & optimize" },
  ];
  let snapshot = null;
  let selectedWorkspace = "";
  let connected = false;
  let lastFetchError = "";
  let lastDashboardFingerprint = null;
  const byId = (id) => document.getElementById(id);
  const list = (value) => Array.isArray(value) ? value : [];
  const now = () => Date.now() / 1000;
  const text = (value, fallback = "Unknown") => typeof value === "string" && value ? value : fallback;
  const timestamp = (value) => typeof value === "number" && Number.isFinite(value) && value > 0 ? value : null;
  const shortSha = (value) => typeof value === "string" && /^[a-f0-9]{40}$/.test(value) ? value.slice(0, 8) : "Unknown";
  const source = (key) => snapshot?.sources?.[key] || { state: "loading", data: null, observed_at: null };
  const known = (key) => source(key).data !== null && source(key).data !== undefined;
  const cacheAdvancedRecently = () => timestamp(snapshot?.generated_at) !== null && now() - snapshot.generated_at <= 30;
  const isFresh = (key) => source(key).state === "fresh" && connected && cacheAdvancedRecently();
  const itemForWorkspace = (key) => list(source(key).data?.workspaces).find((item) => item.name === selectedWorkspace) || null;
  const issueUrl = (number) => Number.isInteger(number) && number > 0 ? `${repositoryUrl()}/issues/${number}` : null;
  const commitUrl = (sha) => shortSha(sha) !== "Unknown" ? `${repositoryUrl()}/commit/${sha}` : null;

  function element(tag, className, content) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (content !== undefined && content !== null) node.textContent = String(content);
    return node;
  }

  function safeUrl(value) {
    if (typeof value !== "string") return null;
    try {
      const url = new URL(value);
      if (!repositoryUrl()) return null;
      const prefix = new URL(repositoryUrl()).pathname;
      if (url.origin !== "https://github.com" || url.username || url.password) return null;
      if (url.pathname !== prefix && !url.pathname.startsWith(`${prefix}/`)) return null;
      return url.href;
    } catch {
      return null;
    }
  }

  function link(label, url, className = "") {
    const target = safeUrl(url);
    const node = element(target ? "a" : "span", className, label);
    if (target) {
      node.href = target;
      node.target = "_blank";
      node.rel = "noopener noreferrer";
    }
    return node;
  }

  function replace(id, nodes) {
    const target = byId(id);
    const scroll = target.scrollTop;
    target.replaceChildren(...nodes);
    target.scrollTop = scroll;
  }

  function age(value) {
    const seconds = timestamp(value) === null ? null : Math.max(0, now() - value);
    if (seconds === null) return "Time unavailable";
    if (seconds < 10) return "Just now";
    if (seconds < 60) return `${Math.floor(seconds)}s ago`;
    if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
    if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
    return `${Math.floor(seconds / 86400)}d ago`;
  }

  function absoluteTime(value) {
    if (timestamp(value) === null) return "Time unavailable";
    return new Date(value * 1000).toLocaleString(undefined, {
      month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit",
    });
  }

  function sourceNote(key) {
    const value = source(key);
    const state = text(value.state, "unavailable");
    const label = state === "fresh" && !connected ? "Cached · dashboard offline" : state === "fresh" && !cacheAdvancedRecently() ? "Cached · collection delayed" : state;
    return `${label.charAt(0).toUpperCase() + label.slice(1)} · ${age(value.observed_at)}${value.partial ? " · partial view" : ""}`;
  }

  function workspaceFresh(key) {
    const row = itemForWorkspace(key);
    return row !== null && isFresh(key) && (!row.state || row.state === "fresh");
  }

  function workspaceNote(key) {
    const row = itemForWorkspace(key);
    if (!row?.state) return sourceNote(key);
    if (!isFresh(key)) return `${sourceNote(key)} · workspace observed ${age(row.observed_at)}`;
    return `${row.state.charAt(0).toUpperCase() + row.state.slice(1)} · ${age(row.observed_at)}${row.error ? ` · ${row.error}` : ""}`;
  }

  function badge(label, tone = "neutral") {
    return element("span", `badge tone-${tone}`, label);
  }

  function setBadge(id, label, tone) {
    byId(id).textContent = label;
    byId(id).className = `badge tone-${tone}`;
  }

  function metric(id, value, detail, tone = "neutral") {
    byId(`${id}-value`).textContent = value;
    byId(`${id}-value`).className = `text-${tone}`;
    byId(`${id}-detail`).textContent = detail;
  }

  function empty(message, title) {
    const node = element("li", "empty-state");
    if (title) node.append(element("strong", "", title));
    node.append(document.createTextNode(message));
    return node;
  }

  function renderWorkspacePicker() {
    const registry = list(source("registry").data?.workspaces);
    const alternatives = list(source("local_git").data?.workspaces);
    const workspaces = registry.length ? registry : alternatives;
    const names = workspaces.map((workspace) => workspace.name).filter((name) => typeof name === "string");
    if (!names.includes(selectedWorkspace)) selectedWorkspace = names.includes("local-bridge") ? "local-bridge" : names[0] || "";
    const picker = byId("workspace");
    const currentNames = Array.from(picker.options).map((option) => option.value);
    const nextNames = names.length ? names : [""];
    if (JSON.stringify(currentNames) !== JSON.stringify(nextNames)) {
      picker.replaceChildren(...nextNames.map((name) => {
        const option = element("option", "", name || "Workspaces unavailable");
        option.value = name;
        return option;
      }));
    } else if (!names.length) {
      picker.options[0].textContent = snapshot ? "Workspaces unavailable" : "Loading workspaces…";
    }
    picker.value = selectedWorkspace;
    picker.disabled = names.length < 2;
  }

  function allCommands() {
    const observation = source("observation").data;
    return list(source("commands").data?.items).slice(0, 400)
      .map((item) => observation?.current_issue?.number === item.number && observation.phase === "executing" && item.state === "open" && !item.result && !item.malformed && ["queued", "unknown"].includes(item.status)
        ? { ...item, status: "processing" } : item)
      .sort((a, b) => (b.updated_at || b.created_at || 0) - (a.updated_at || a.created_at || 0));
  }

  function commands() {
    return allCommands().filter((item) => item.workspace === selectedWorkspace || (!item.workspace && selectedWorkspace === "local-bridge"));
  }

  function commandTone(item) {
    if (item.result?.workspace_recovery?.state === "blocked" || item.result?.recovery_pending || item.result?.coordination_error || item.result?.recovery_warning) return "warning";
    if (item.operation === "consult" && item.result) return consultationState(item).tone;
    return { succeeded: "success", failed: "danger", blocked: "warning", processing: "info" }[item.status] || "neutral";
  }

  function commandLabel(item) {
    if (item.result?.workspace_recovery?.state === "blocked") return "Workspace blocked";
    if (item.result?.recovery_pending) return "Recovery pending";
    if (item.result?.ok === true && item.result?.coordination_error) return "Committed · coordination error";
    if (item.result?.ok === true && item.result?.recovered) return "Recovered success";
    if (item.operation === "consult" && item.result) return consultationState(item).label;
    return { succeeded: "Succeeded", failed: "Failed", blocked: "Blocked", processing: "Last reported executing", queued: "Queued / unresolved" }[item.status] || "Unknown outcome";
  }

  function workspaceRecovery() {
    const diagnostic = commands().filter((item) => item.result?.workspace_recovery || (item.result?.ok === true && ["status", "coordination", "recovery-check"].includes(item.operation)))
      .sort((a, b) => (b.result_at || b.updated_at || 0) - (a.result_at || a.updated_at || 0) || b.number - a.number)[0];
    return diagnostic?.result?.workspace_recovery?.state === "blocked" ? diagnostic : null;
  }

  function renderConnection() {
    const hasSnapshot = snapshot !== null;
    const snapshotAge = timestamp(snapshot?.generated_at) === null ? null : now() - snapshot.generated_at;
    const oldSnapshot = snapshotAge !== null && snapshotAge > 30;
    byId("connection-dot").className = `connection-dot ${connected ? "connected" : "disconnected"}`;
    byId("connection-status").textContent = connected ? "Dashboard connected" : hasSnapshot ? "Dashboard offline" : lastFetchError ? "Connection unavailable" : "Connecting";
    byId("snapshot-time").textContent = hasSnapshot ? absoluteTime(snapshot.generated_at) : "Waiting for data";
    if (timestamp(snapshot?.generated_at) !== null) byId("snapshot-time").dateTime = new Date(snapshot.generated_at * 1000).toISOString();
    byId("refresh-note").textContent = hasSnapshot ? `${age(snapshot.generated_at)} · refreshes every 5s` : "Refreshes every 5 seconds";
    const banner = byId("connection-banner");
    banner.hidden = connected && hasSnapshot && !oldSnapshot;
    banner.className = `connection-banner ${lastFetchError || oldSnapshot ? "offline" : ""}`;
    banner.textContent = !connected && hasSnapshot ? "The dashboard cannot refresh. Showing the last received snapshot; current workspace state is unknown."
      : oldSnapshot ? "The observation cache has not advanced recently. Source timestamps below show the age of the retained evidence."
      : lastFetchError ? `The local observation service is unavailable. ${lastFetchError} Retrying automatically.`
      : "Connecting to the local observation service. Health has not been established.";
  }

  function renderHealth() {
    const git = itemForWorkspace("local_git");
    const service = source("service").data;
    const observation = source("observation").data;
    const current = observation?.current_issue;
    const blocker = workspaceRecovery();
    if (blocker) {
      const recovery = blocker.result.workspace_recovery;
      metric("daemon", "Workspace blocked", `${selectedWorkspace} · ${text(recovery.stage)} · last reported ${age(recovery.observed_at)}; the daemon can serve other workspaces`, "warning");
    } else if (service?.active_state === "active") {
      const label = observation?.phase === "executing" ? "Reported busy" : observation?.phase === "blocked" ? "Reported blocked" : "Service active";
      const detail = current ? `Last reported ${text(current.operation, "command")} #${current.number} · ${age(current.started_at)}` : `Last reported ${text(observation?.phase, "state unknown")} · ${age(observation?.observed_at)}`;
      metric("daemon", label, detail, observation?.phase === "blocked" ? "warning" : isFresh("service") ? "success" : "neutral");
    } else if (service?.active_state) {
      metric("daemon", service.active_state === "inactive" ? "Stopped" : text(service.active_state), `Service ${text(service.sub_state)} · ${sourceNote("service")}`, "warning");
    } else {
      metric("daemon", "Unknown", observation ? `Last reported ${text(observation.phase)} · service unavailable` : "No service observation is available");
    }
    if (git && typeof git.clean === "boolean") {
      const fresh = workspaceFresh("local_git");
      metric("checkout", fresh ? git.clean ? "Clean" : "Changes present" : git.clean ? "Previously clean" : "Cached changes", `${shortSha(git.head)} · ${workspaceNote("local_git")}${git.clean ? "" : ` · ${git.changed_paths_count ?? "Unknown"} changed paths`}`, git.clean && fresh ? "success" : git.clean ? "neutral" : "warning");
    } else metric("checkout", "Unknown", git?.changing ? "HEAD changed during collection; awaiting a stable sample" : text(git?.error, "Local inspection is unavailable"));
    const refs = source("github_refs").data;
    if (selectedWorkspace !== "local-bridge") metric("branches", "Unavailable", "Remote comparison is available for Local Bridge only");
    else if (shortSha(refs?.main) !== "Unknown" && shortSha(refs?.runtime) !== "Unknown" && shortSha(git?.head) !== "Unknown") {
      const aligned = refs.main === refs.runtime && git.head === refs.runtime;
      metric("branches", aligned ? "Aligned" : "Different heads", `Local ${shortSha(git.head)} · runtime ${shortSha(refs.runtime)} · main ${shortSha(refs.main)}${workspaceFresh("local_git") ? "" : " · checkout observation is cached"}`, aligned && isFresh("github_refs") && workspaceFresh("local_git") ? "success" : "warning");
    } else metric("branches", "Unknown", `Local ${shortSha(git?.head)} · remote reference data unavailable`);
    const observed = commands();
    if (known("commands")) metric("queue", String(observed.filter((item) => item.state === "open").length), source("commands").partial ? "Visible open requests · partial mailbox" : `Observed open requests · ${age(source("commands").observed_at)}`, "neutral");
    else metric("queue", "—", "Mailbox observation unavailable");
  }

  function currentLease() {
    const lease = itemForWorkspace("coordination")?.lease;
    if (!lease) return { lease: null, active: false };
    const active = lease.state === "active" && timestamp(lease.expires_at) !== null && lease.expires_at > now() && !lease.released_at;
    return { lease, active };
  }

  function renderWriter() {
    const coordination = itemForWorkspace("coordination");
    const { lease, active } = currentLease();
    const fresh = workspaceFresh("coordination");
    if (!coordination) {
      setBadge("writer-state", "Unknown", "neutral");
      byId("writer-objective").textContent = "Writer authority cannot be established from the available observations.";
      byId("writer-meta").textContent = workspaceNote("coordination");
    } else if (!lease) {
      setBadge("writer-state", fresh ? "No recorded lease" : "No lease in cached record", "neutral");
      byId("writer-objective").textContent = "No writer lease was recorded in the latest coordination observation.";
      byId("writer-meta").textContent = workspaceNote("coordination");
    } else {
      const state = active ? fresh ? "Active lease" : "Previously observed lease" : lease.released_at || lease.state === "released" ? "Released" : "Expired";
      setBadge("writer-state", state, active && fresh ? "success" : "neutral");
      byId("writer-objective").textContent = text(lease.objective, "No objective was recorded.");
      byId("writer-meta").textContent = `${text(lease.worker, "Unattributed worker")} · lease head ${shortSha(lease.head)} · ${workspaceNote("coordination")}`;
    }
    if (workspaceRecovery()) setBadge("writer-state", "Workspace blocked", "warning");
    else if (coordination?.active_write && coordination.active_write.state !== "fresh") setBadge("writer-state", "Recovery state unknown", "warning");
    byId("lease-clock-label").textContent = active && !fresh ? "CACHED EXPIRY" : "LEASE REMAINING";
    if (active) {
      const remaining = Math.max(0, Math.floor(lease.expires_at - now()));
      byId("lease-clock").textContent = `${Math.floor(remaining / 60).toString().padStart(2, "0")}:${(remaining % 60).toString().padStart(2, "0")}`;
    } else byId("lease-clock").textContent = !coordination || lease ? "—" : "No lease";
  }

  function roleForWorker(worker) {
    if (typeof worker !== "string") return null;
    return ROLES.find((role) => role.worker === worker)?.key || null;
  }

  function workItems() {
    return list(source("work_items").data?.items).slice().sort((a, b) =>
      Number(a.state === "closed") - Number(b.state === "closed") || (b.updated_at || 0) - (a.updated_at || 0));
  }

  function workStatus(item) {
    const revision = item.assignment_revision;
    if (item.partial || item.error || typeof revision !== "string"
      || !/^[A-Za-z0-9][A-Za-z0-9._-]{0,159}$/.test(revision)) return "unknown";
    const candidate = item.candidate;
    const review = item.review;
    const integration = item.integration;
    const currentCandidate = candidate && shortSha(candidate.sha) !== "Unknown" && candidate.revision === revision;
    const matchingReview = currentCandidate && review && review.sha === candidate.sha
      && review.revision === revision && review.worker === "selfdev.optimizer";
    if (item.status === "integrated") return integration && shortSha(integration.sha) !== "Unknown"
      && matchingReview && review.disposition === "approved"
      && integration.candidate_sha === candidate.sha && integration.revision === revision
      ? "integrated" : "unknown";
    if (["approved", "changes_requested"].includes(item.status)) return matchingReview
      && review.disposition === item.status ? item.status : "unknown";
    if (item.status === "candidate") return currentCandidate ? "candidate" : "unknown";
    return item.status === "assigned" ? "assigned" : "unknown";
  }

  function workLabel(item) {
    return { assigned: "Assigned", candidate: "Candidate recorded", approved: "Review approved",
      changes_requested: "Changes requested", integrated: "Recorded integrated", unknown: "Outcome unknown" }[workStatus(item)];
  }

  function renderRoles() {
    const observations = [];
    const rows = list(source("coordination").data?.workspaces);
    allCommands().forEach((item) => {
      observations.push({ role: roleForWorker(item.worker), workspace: item.workspace, source: "commands", partial: item.partial,
        action: text(item.objective, text(item.operation, "Command observed")), at: item.result_at || item.created_at,
        url: item.url || issueUrl(item.number), label: `#${item.number}`, detail: commandLabel(item) });
    });
    rows.forEach((row) => {
      list(row.proposals).forEach((item) => observations.push({ role: roleForWorker(item.worker), workspace: row.name,
        source: "coordination", row, action: item.objective, at: item.created_at,
        url: issueUrl(item.issue) || item.url, label: "Proposal ↗", detail: "Proposal recorded" }));
      if (row.lease) observations.push({ role: roleForWorker(row.lease.worker), workspace: row.name, source: "coordination", row,
        action: row.lease.objective, at: row.lease.released_at || row.lease.acquired_at,
        detail: row.lease.released_at || row.lease.state === "released" ? "Lease released" : "Lease recorded" });
    });
    workItems().forEach((item) => {
      observations.push({ role: roleForWorker(item.worker), workspace: item.workspace, source: "work_items", partial: item.partial,
        action: item.objective || item.title, at: item.candidate?.observed_at || item.updated_at,
        url: item.candidate?.url || item.url || issueUrl(item.number), label: `#${item.number}`, detail: workLabel(item) });
      if (item.review) observations.push({ role: roleForWorker(item.review.worker), workspace: item.workspace,
        source: "work_items", partial: item.partial, action: `Review of #${item.number}: ${text(item.title)}`,
        at: item.review.observed_at, url: item.review.url, label: "Review ↗",
        detail: ["approved", "changes_requested", "integrated"].includes(workStatus(item))
          ? `Recorded ${text(item.review.disposition, "unknown").replaceAll("_", " ")} · ${shortSha(item.review.sha)}`
          : `Review recorded · outcome unknown · ${shortSha(item.review.sha)}` });
    });
    replace("role-grid", ROLES.map((role) => {
      const latest = observations.filter((item) => item.role === role.key).sort((a, b) => (b.at || 0) - (a.at || 0))[0];
      const activeRows = rows.filter((row) => row.lease?.worker === role.worker && row.lease.state === "active"
        && timestamp(row.lease.expires_at) !== null && row.lease.expires_at > now() && !row.lease.released_at);
      const roleRows = rows.filter((row) => row.lease?.worker === role.worker
        || observations.some((item) => item.role === role.key && item.workspace === row.name));
      const blocked = roleRows.some((row) => {
        const diagnostic = allCommands().filter((item) => item.workspace === row.name && (item.result?.workspace_recovery
          || (item.result?.ok === true && ["status", "coordination", "recovery-check"].includes(item.operation))))
          .sort((a, b) => (b.result_at || b.updated_at || 0) - (a.result_at || a.updated_at || 0) || b.number - a.number)[0];
        return diagnostic?.result?.workspace_recovery?.state === "blocked";
      });
      const freshLease = activeRows.length > 0 && isFresh("coordination") && activeRows.every((row) =>
        (!row.state || row.state === "fresh") && row.active_write?.state === "fresh");
      const freshActivity = latest && isFresh(latest.source) && (!latest.row?.state || latest.row.state === "fresh");
      const card = element("article", "role-card");
      const top = element("div", "role-topline");
      const identity = element("div", "role-identity");
      const identityText = element("div");
      identityText.append(element("h3", "", role.name), element("p", "role-description", role.duty));
      identity.append(element("span", "role-monogram", role.key === "builder-a" ? "A" : role.key === "builder-b" ? "B" : role.name[0]), identityText);
      const status = blocked ? "Blocker observed" : activeRows.length ? freshLease ? "Holds lease" : "Cached lease"
        : latest ? freshActivity ? "Last observed" : "Cached activity" : "No observation";
      top.append(identity, badge(status, blocked ? "warning" : freshLease ? "info" : "neutral"));
      const footer = element("div", "role-footer");
      footer.append(element("span", "", latest ? `${age(latest.at)} · observed activity · scheduler state/cadence unconfirmed` : "No observed activity · scheduler state/cadence unconfirmed"));
      if (latest?.url) footer.append(link(latest.label, latest.url));
      card.append(top, element("p", "role-observed", latest ? `${text(latest.workspace, "Workspace unknown")} · ${text(latest.detail, "Bridge activity")}` : "NO ATTRIBUTABLE ACTIVITY"),
        element("p", "role-action", latest ? text(latest.action, "Activity recorded without an objective.") : "No attributable activity in the observed window. Actual scheduler status is unavailable."));
      const assignment = workItems().find((item) => item.worker === role.worker && item.state !== "closed" && workStatus(item) !== "integrated");
      if (assignment) {
        const assigned = element("p", "role-assignment");
        assigned.append(link(`Assigned #${assignment.number}`, assignment.url || issueUrl(assignment.number)),
          document.createTextNode(` · ${workLabel(assignment)}`));
        card.append(assigned);
      }
      if (latest) card.append(element("p", "role-source", `${SOURCE_NAMES[latest.source]} · ${sourceNote(latest.source)}${latest.row?.state && latest.row.state !== "fresh" ? ` · workspace ${latest.row.state}` : ""}${latest.partial ? " · partial evidence" : ""}`));
      card.append(footer);
      return card;
    }));
  }

  function renderWorkItems() {
    const items = workItems();
    const omitted = source("work_items").data?.omitted;
    byId("work-items-count").textContent = known("work_items") ? String(items.length) : "—";
    byId("work-items-freshness").textContent = `${sourceNote("work_items")} · All workspaces · bounded evidence window${omitted ? ` · ${omitted} omitted` : ""}. Closed Issues alone do not establish integration.`;
    if (!items.length) {
      replace("work-item-list", [empty(known("work_items") ? "No work items appear in the observed window. Older assignments may exist outside this bounded view." : "Work-item evidence is unavailable. Assignments, candidate reviews and integration outcomes are unknown.", "No observed work items")]);
      return;
    }
    replace("work-item-list", items.map((item) => {
      const node = element("li", "work-item");
      const top = element("div", "command-topline");
      const status = workStatus(item);
      const current = isFresh("work_items") && !item.partial && !item.error;
      top.append(link(`#${item.number}`, item.url || issueUrl(item.number), "issue-link"),
        element("h3", "command-title", text(item.title, "Untitled work item")),
        badge(`${item.partial || item.error ? "Partial · " : current ? "" : "Cached · "}${workLabel(item)}`, current && status === "integrated" ? "success" : status === "changes_requested" || item.partial || item.error ? "warning" : "neutral"));
      node.append(top, element("p", "work-item-assignment", `${text(item.worker, "Worker unknown")} · ${text(item.workspace, "Workspace unknown")} · revision ${item.assignment_revision ?? "unknown"} · ${text(item.assignment_state, "assignment state unknown")}${item.state === "closed" ? " · Issue closed" : ""}`));
      if (item.objective && item.objective !== item.title) node.append(element("p", "command-description", item.objective));
      const evidence = element("div", "work-evidence");
      const stage = (label, recorded, description) => {
        const cell = element("div", "work-stage");
        cell.append(element("span", "work-stage-label", label));
        if (recorded && shortSha(recorded.sha) !== "Unknown") {
          const commit = link(shortSha(recorded.sha), commitUrl(recorded.sha), "work-sha");
          commit.title = recorded.sha;
          cell.append(commit);
          if (description) cell.append(element("span", "work-stage-detail", description));
          cell.append(link(safeUrl(recorded.url) ? "Source evidence ↗" : "Source link unavailable", recorded.url, "work-evidence-link"));
          cell.append(element("span", "work-stage-detail", age(recorded.observed_at)));
        } else cell.append(element("span", "work-stage-detail", "Unknown · no usable evidence"));
        return cell;
      };
      evidence.append(stage("CANDIDATE", item.candidate, item.candidate ? `Revision ${item.candidate.revision ?? "unknown"}` : ""),
        stage("REVIEW", item.review, item.review ? `${text(item.review.disposition, "unknown").replaceAll("_", " ")} · ${text(item.review.worker, "reviewer unknown")}` : ""),
        stage("INTEGRATION", item.integration, item.integration ? `Candidate ${shortSha(item.integration.candidate_sha)}` : ""));
      node.append(evidence);
      const note = item.error || (item.partial ? "Partial evidence; the current outcome is unknown." : status === "unknown" ? "The available evidence does not establish a current workflow outcome." : "");
      if (note) node.append(element("p", "work-item-note", note));
      node.append(element("p", "work-item-time", `Issue updated ${age(item.updated_at)} · ${sourceNote("work_items")}`));
      return node;
    }));
  }

  function renderAttention() {
    const entries = [];
    const blocker = workspaceRecovery();
    if (blocker) {
      const recovery = blocker.result.workspace_recovery;
      entries.push({ message: `${selectedWorkspace}: last reported blocked at ${text(recovery.stage)}. ${text(recovery.error)} · observed ${age(recovery.observed_at)}. A successful diagnostic response does not clear this blocker.`, url: issueUrl(recovery.issue) || blocker.url || issueUrl(blocker.number) });
    }
    for (const key of ["local_git", "coordination"]) {
      const row = itemForWorkspace(key);
      if (row?.error) entries.push({ message: `${selectedWorkspace} ${SOURCE_NAMES[key]}: ${row.error}. Current state is unknown; retained evidence was observed ${age(row.observed_at)}.` });
    }
    const activeWrite = itemForWorkspace("coordination")?.active_write;
    if (activeWrite && (activeWrite.state !== "fresh" || !isFresh("coordination"))) entries.push({ message: `${selectedWorkspace}: active-write recovery state is unknown. ${text(activeWrite.error, "The marker observation is stale.")} Last observed ${age(activeWrite.observed_at)}.`, url: issueUrl(activeWrite.data?.issue) });
    else if (activeWrite?.data) entries.push({ message: `${selectedWorkspace}: Issue #${activeWrite.data.issue} has an active-write marker. Its outcome is not yet settled; the marker alone does not prove a failed or running command.`, url: issueUrl(activeWrite.data.issue) });
    Object.entries(SOURCE_NAMES).forEach(([key, name]) => {
      const value = source(key);
      if (value.error) entries.push({ message: `${name}: ${text(value.error, "observation failed")}` });
      else if (value.state === "stale") entries.push({ message: `${name} is stale; retained evidence was observed ${age(value.observed_at).toLowerCase()}.` });
      else if (value.state === "unavailable") entries.push({ message: `${name} is unavailable. Current state is unknown.` });
    });
    const advisor = source("advisor").data;
    if (advisor?.accounting_clock_ok === false) entries.push({ message: "DeepSeek accounting clock is blocked. The recorded day cannot establish a fresh daily allowance." });
    if (advisor?.pending_outcomes > 0) entries.push({ message: `DeepSeek has ${advisor.pending_outcomes} last observed receipts awaiting publication. Keep each original Issue; the accounted amount may include a reservation.` });
    const pending = list(source("coordination").data?.pending_receipts).filter((item) => item.workspace === selectedWorkspace);
    pending.forEach((item) => entries.push({ message: `Issue #${item.issue}: ${text(item.operation, "coordination")} has a saved outcome awaiting publication acknowledgment.`, url: issueUrl(item.issue) }));
    commands().forEach((item) => {
      if (item.result?.recovery_pending) entries.push({ message: `Issue #${item.number}: recovery remains pending. ${text(item.result.error, "Preserve the existing command and workspace state.")}`, url: item.url || issueUrl(item.number) });
      else if (item.result?.coordination_error) entries.push({ message: `Issue #${item.number}: ${item.result.ok === true ? "the write committed" : "coordination needs attention"}; ${text(item.result.coordination_error)}.`, url: item.url || issueUrl(item.number) });
      else if (item.operation === "consult" && ["unknown", "incomplete"].includes(item.result?.outcome)) entries.push({ message: `DeepSeek consultation #${item.number}: ${consultationState(item).label.toLowerCase()}. The accounted amount may retain its reservation; see the original result.`, url: item.url || issueUrl(item.number) });
      else if (item.status === "failed") entries.push({ message: `Earlier failed ${text(item.operation, "command")} #${item.number}: ${text(item.result?.error, "See its recorded result.")}`, url: item.url || issueUrl(item.number) });
      else if (item.status === "unknown" && (item.state === "closed" || item.malformed)) entries.push({ message: `Issue #${item.number}: ${text(item.error, "its outcome could not be established")}.`, url: item.url || issueUrl(item.number) });
      if (item.result?.cleanup_error) entries.push({ message: `Issue #${item.number} also recorded a cleanup failure: ${text(item.result.cleanup_error)}`, url: item.url || issueUrl(item.number) });
    });
    const observation = source("observation").data;
    const lastResult = observation?.last_result;
    if (lastResult?.publication === "pending" && (!lastResult.workspace || lastResult.workspace === selectedWorkspace) && !pending.some((item) => item.issue === lastResult.issue)) entries.push({ message: `Issue #${lastResult.issue}: the daemon established an outcome but last reported publication pending.`, url: issueUrl(lastResult.issue) });
    if (lastResult?.publication === "unknown" && (!lastResult.workspace || lastResult.workspace === selectedWorkspace)) entries.push({ message: `Issue #${lastResult.issue}: the daemon observed an outcome but could not confirm result publication. Keep the original Issue; do not repeat the effect.`, url: issueUrl(lastResult.issue) });
    if (observation?.last_error) entries.push({ message: `Last daemon error (${text(observation.last_error.stage)}): ${text(observation.last_error.message)} · ${age(observation.last_error.observed_at)}`, url: issueUrl(observation.last_error.issue) });
    byId("attention-panel").hidden = entries.length === 0;
    byId("attention-count").textContent = String(entries.length);
    replace("attention-list", entries.slice(0, 10).map((entry) => {
      const node = element("li");
      node.append(element("span", "", entry.message));
      if (entry.url) node.append(link("View evidence ↗", entry.url));
      return node;
    }));
    if (entries.length > 10) byId("attention-list").append(element("li", "", `${entries.length - 10} additional observations appear in the command trail and source details below.`));
  }

  function renderCommands() {
    const filter = byId("command-filter").value;
    const all = commands();
    const filtered = all.filter((item) => filter === "all" || (filter === "open" && item.state === "open") || (filter === "attention" && ["warning", "danger"].includes(commandTone(item))) || (filter === "succeeded" && item.status === "succeeded"));
    byId("commands-count").textContent = known("commands") ? String(all.length) : "—";
    byId("command-window").textContent = source("commands").partial ? "Partial history" : "Observed window";
    byId("commands-freshness").textContent = `${sourceNote("commands")} · An open Issue does not prove active execution.`;
    if (!filtered.length) {
      replace("command-list", [empty(known("commands") ? filter === "all" ? "No commands appear in the observed window." : "No observed commands match this filter." : "The mailbox source is unavailable. An empty view does not establish an empty queue.", known("commands") ? "Nothing to show in this view" : "Mailbox unknown")]);
      return;
    }
    replace("command-list", filtered.map((item) => {
      const node = element("li", `command-item tone-${commandTone(item)}`);
      const top = element("div", "command-topline");
      const title = text(item.operation, text(item.title, "Unknown command"));
      top.append(element("span", "command-title", title), link(`#${item.number}`, item.url || issueUrl(item.number), "issue-link"), badge(commandLabel(item), commandTone(item)));
      node.append(top);
      if (item.objective) node.append(element("p", "command-description", item.objective));
      const meta = element("div", "command-meta");
      meta.append(element("span", "", text(item.worker, "Worker not attributed")), element("span", "", age(item.result_at || item.updated_at || item.created_at)));
      if (item.result?.head) meta.append(element("code", "", shortSha(item.result.head)));
      if (item.result?.stage) meta.append(element("span", "", `Stage: ${item.result.stage}`));
      if (item.partial || item.result?.result_truncated || item.result?.diagnostic_truncated) meta.append(element("span", "", "Partial result"));
      node.append(meta);
      if (item.result?.recovery_warning) node.append(element("p", "command-description", `Recovered after: ${item.result.recovery_warning}`));
      if (item.result?.workspace_recovery?.state === "blocked") node.append(element("p", "command-description text-warning", `Workspace blocker recorded ${age(item.result.workspace_recovery.observed_at)} (${item.result.workspace_recovery.stage}): ${item.result.workspace_recovery.error}`));
      else if (item.result?.workspace_recovery?.state === "clear") node.append(element("p", "command-description", `Recovery check cleared this workspace ${age(item.result.workspace_recovery.checked_at)}.`));
      if (item.result?.error || item.error) node.append(element("p", "command-description", item.result?.error || item.error));
      if (item.result?.cleanup_error) node.append(element("p", "command-description text-warning", `Cleanup: ${item.result.cleanup_error}`));
      return node;
    }));
  }

  const countText = (value) => Number.isSafeInteger(value) && value >= 0 ? String(value) : "Unavailable";
  const dollarText = (value) => typeof value === "string" && /^(?:0|[1-9][0-9]{0,12})(?:\.[0-9]{1,12})?$/.test(value) ? `$${value}` : "Unavailable";
  const profileName = (value) => ({ pro: "Pro", flash: "Flash" }[value] || "Profile unavailable");

  function consultationState(item) {
    const result = item.result;
    if (item.partial || item.malformed || result?.result_truncated) return { label: "Outcome unknown · partial", tone: "warning" };
    if (result?.consultation_pending) return { label: "Reserved · outcome pending", tone: "warning" };
    if (result?.outcome === "unknown") return { label: "Outcome unknown", tone: "warning" };
    if (result?.outcome === "incomplete") return { label: "Incomplete advice", tone: "warning" };
    if (result?.outcome === "rejected") return { label: "Rejected", tone: "danger" };
    if (result?.outcome === "completed" && result.ok === true) return { label: "Completed advice", tone: "success" };
    return { label: result ? "Outcome unknown" : commandLabel(item), tone: result ? "warning" : commandTone(item) };
  }

  function renderAdvisor() {
    const data = source("advisor").data;
    const configFresh = isFresh("advisor") && data?.config_state === "fresh";
    const accountingFresh = isFresh("advisor") && data?.accounting_state === "fresh";
    const configLabel = typeof data?.enabled !== "boolean" ? "Configuration unknown" : `${configFresh ? "" : "Cached · "}${data.enabled ? "Enabled configuration" : "Disabled configuration"}`;
    setBadge("advisor-state", configLabel, configFresh && data?.enabled ? "info" : "neutral");
    const metricCard = (label, value, detail, tone = "neutral") => {
      const card = element("div", "advisor-metric");
      card.append(element("span", "advisor-metric-label", label), element("strong", `text-${tone}`, value), element("p", "", detail));
      return card;
    };
    const date = typeof data?.current_day === "string" && /^\d{4}-\d{2}-\d{2}$/.test(data.current_day) ? data.current_day : "unavailable";
    const prefix = accountingFresh ? "" : "Cached · ";
    replace("advisor-metrics", [
      metricCard(`${prefix}Calls · UTC ${date}`, countText(data?.day_calls), `${configFresh ? "Daily cap" : "Last observed daily cap"} ${countText(data?.limits?.max_calls_per_day)} · All roles share this allowance.`),
      metricCard(`${prefix}Accounted / reserved`, dollarText(data?.day_accounted_usd), `${configFresh ? "Daily cap" : "Last observed daily cap"} ${dollarText(data?.limits?.max_day_usd)} · Provider billing is separate.`),
      metricCard(`${prefix}Pending receipts`, countText(data?.pending_outcomes), "Saved receipts await publication; preserve each original Issue.", data?.pending_outcomes > 0 ? "warning" : "neutral"),
    ]);
    const details = [];
    const accounting = data?.accounting_clock_ok === false ? "Accounting clock blocked" : data?.accounting_clock_ok === true ? "Accounting clock valid" : "Accounting clock unavailable";
    details.push(element("p", "", `${accountingFresh ? "" : "Last observation · "}${accounting}. ${text(data?.accounting_note, "Current accounting health has not been established.")}`));
    if (data?.config_error) details.push(element("p", "text-warning", `Configuration: ${data.config_error}`));
    if (data?.accounting_error) details.push(element("p", "text-warning", `Accounting: ${data.accounting_error}`));
    const credential = allCommands().filter((item) => item.operation === "advisor-status" && item.result?.ok === true && typeof item.result.credential_present === "boolean" && !item.partial && !item.malformed)
      .sort((a, b) => (b.result_at || b.updated_at || 0) - (a.result_at || a.updated_at || 0) || b.number - a.number)[0];
    const credentialLine = element("p");
    if (credential) {
      credentialLine.append(document.createTextNode(`Daemon last reported credential ${credential.result.credential_present ? "present" : "absent"} · ${age(credential.result_at || credential.updated_at)} · `), link(`Issue #${credential.number}`, credential.url || issueUrl(credential.number)));
    } else credentialLine.append(document.createTextNode("Daemon credential presence is unavailable in the observed status history."));
    details.push(credentialLine);
    details.push(element("p", "", `Per run: ${countText(data?.limits?.max_calls_per_run)} calls / ${dollarText(data?.limits?.max_run_usd)}. Per call: ${dollarText(data?.limits?.max_call_usd)}. ${configFresh ? "Configured caps" : "Last observed caps"}; these do not establish remaining run allowance.`));
    const profiles = element("div", "advisor-profiles");
    list(data?.profiles).forEach((profile) => profiles.append(element("span", "advisor-profile", `${profileName(profile.name)} · ${text(profile.model, "Model unavailable")} · ${text(profile.reasoning_effort, "Reasoning unavailable")} · up to ${countText(profile.max_output_tokens)} output tokens`)));
    if (!profiles.children.length) profiles.append(element("span", "advisor-profile", "Profiles unavailable"));
    details.push(profiles, element("p", "", "Accounted amounts include retained reservations when provider outcomes or usage are unknown. Configuration and credential observations do not prove a successful call. Advice text and credentials are excluded."));
    replace("advisor-details", details);
    const items = allCommands().filter((item) => item.operation === "consult");
    byId("advisor-window").textContent = known("commands") ? `${items.length} observed · all cached consultations · bounded mailbox${source("commands").partial ? " · partial" : ""}` : "Mailbox observation unavailable.";
    replace("advisor-list", items.length ? items.map((item) => {
      const state = consultationState(item);
      const result = item.result;
      const row = element("li", `command-item tone-${state.tone}`);
      const top = element("div", "command-topline");
      top.append(element("span", "command-title", profileName(result?.profile)), link(`#${item.number}`, item.url || issueUrl(item.number), "issue-link"), badge(state.label, state.tone));
      row.append(top);
      const meta = element("div", "command-meta");
      meta.append(element("span", "", text(item.worker, "Worker not attributed")), element("span", "", text(item.workspace, "Workspace unavailable")), element("span", "", age(item.result_at || item.updated_at || item.created_at)));
      if (result?.head) meta.append(link(shortSha(result.head), commitUrl(result.head), "monospace"));
      row.append(meta);
      const usage = result?.usage;
      const usageText = usage ? `Input ${countText(usage.prompt_tokens)} · output ${countText(usage.completion_tokens)} · total ${countText(usage.total_tokens)}${Number.isSafeInteger(usage.reasoning_tokens) && usage.reasoning_tokens >= 0 ? ` · reasoning ${usage.reasoning_tokens} (included in output)` : ""}` : "Token usage unavailable";
      row.append(element("p", "advisor-consult-facts", `${usageText}. Accounted / reserved ${dollarText(result?.accounted_usd)} · estimated cost ${dollarText(result?.estimated_cost_usd)}.`));
      if (result?.usage_complete === false) row.append(element("p", "command-description", "Usage is incomplete; the retained reservation may exceed a known provider charge."));
      const errorKind = { network_timeout: "Network timeout", network_deadline: "Total deadline reached", network_error: "Network error", response_invalid: "Invalid provider response", response_protocol: "Invalid provider protocol", response_too_large: "Provider response too large", response_encoding: "Invalid response encoding", worker_error: "Consultation worker error", http_error: "Provider HTTP error" }[result?.error_kind];
      if (errorKind) row.append(element("p", "command-description", `Reported cause: ${errorKind}.`));
      if (result?.error || item.error) row.append(element("p", "command-description", result?.error || item.error));
      return row;
    }) : [empty(known("commands") ? "No consultations appear in this bounded mailbox observation. This does not establish that no calls have run." : "Consultation history is unavailable. Current and historical outcomes are unknown.")]);
    byId("advisor-freshness").textContent = `Configuration: ${text(data?.config_state, "unavailable")} · ${age(data?.config_observed_at)}. Accounting: ${text(data?.accounting_state, "unavailable")} · ${age(data?.accounting_observed_at)}. ${sourceNote("advisor")}. Consultations: ${sourceNote("commands")}.`;
  }

  function renderProposals() {
    const coordination = itemForWorkspace("coordination");
    const proposals = list(coordination?.proposals).slice().sort((a, b) => (b.created_at || 0) - (a.created_at || 0));
    byId("proposals-count").textContent = coordination ? String(proposals.length) : "—";
    byId("proposals-freshness").textContent = `${workspaceNote("coordination")} · Priority is advisory; proposals grant no write authority.`;
    if (!proposals.length) {
      const fresh = workspaceFresh("coordination");
      replace("proposal-list", [empty(fresh ? "No active proposals in the latest coordination observation. Historical proposals remain in their originating Issues." : coordination ? "The retained observation contains no proposals. The current proposal queue is unknown." : "Coordination is unavailable. The current proposal queue is unknown.", fresh ? "Queue has no recorded proposals" : "Proposal queue unknown")]);
      return;
    }
    replace("proposal-list", proposals.map((proposal) => {
      const node = element("li", "proposal-item");
      const meta = element("div", "proposal-meta");
      meta.append(badge(`${text(proposal.priority, "normal")} priority`, proposal.priority === "high" ? "warning" : "neutral"), element("span", "", age(proposal.created_at)));
      const evidence = list(proposal.evidence).filter((item) => typeof item === "string").join(" · ");
      const sha = evidence.match(/\b[a-f0-9]{40}\b/)?.[0];
      node.append(meta, element("h3", "proposal-title", text(proposal.objective, "No objective recorded")));
      if (evidence) node.append(element("p", "proposal-detail", evidence.length > 500 ? `${evidence.slice(0, 500)}…` : evidence));
      const bottom = element("div", "proposal-bottom");
      bottom.append(element("span", "", text(proposal.worker, "Worker not attributed")));
      const original = commands().find((item) => item.result?.proposal_id === proposal.proposal);
      const originalUrl = proposal.issue ? issueUrl(proposal.issue) : proposal.url || original?.url || issueUrl(original?.number);
      if (originalUrl) bottom.append(link("Original Issue ↗", originalUrl));
      else if (sha) bottom.append(link(`Evidence ${shortSha(sha)}`, commitUrl(sha), "monospace"));
      node.append(bottom);
      return node;
    }));
  }

  function renderVerification() {
    const attempt = commands().filter((item) => item.result?.verification).sort((a, b) => (b.result_at || b.updated_at || 0) - (a.result_at || a.updated_at || 0))[0];
    if (!attempt) {
      setBadge("verification-state", "Unavailable", "neutral");
      replace("verification-body", [element("p", "empty-state", "No verification result is available in the observed command window. This does not establish that tests have never run.")]);
      return;
    }
    const verification = attempt.result.verification;
    const passed = verification.ok === true;
    const failed = verification.ok === false;
    const mode = text(verification.mode, text(verification.scope, "Scope unavailable"));
    const scope = { full: "Full verification", targeted: "Targeted verification", test: "Test verification" }[mode] || mode;
    setBadge("verification-state", passed ? "Passed" : failed ? "Failed" : "Unknown", passed ? "success" : failed ? "danger" : "neutral");
    const body = [element("p", `verification-summary text-${passed ? "success" : failed ? "danger" : "neutral"}`, `${scope}${passed ? " passed" : failed ? " failed" : " outcome unavailable"}`)];
    const head = verification.tested_head || attempt.result.head;
    const git = itemForWorkspace("local_git");
    const comparison = shortSha(head) === "Unknown" ? "The tested commit is unavailable."
      : git?.head === head ? `The recorded test commit matches ${workspaceFresh("local_git") ? "the observed" : "a cached"} checkout HEAD.`
      : "This evidence belongs to a different commit from the current checkout, or current HEAD is unavailable.";
    body.push(element("p", "verification-note", comparison));
    const counts = verification.counts;
    const recordedCounts = counts && ["passed", "failed", "skipped", "errors", "collected"].filter((key) => typeof counts[key] === "number" && counts[key] >= 0);
    if (recordedCounts?.length) {
      const counters = element("div", "verification-counts");
      recordedCounts.forEach((key) => {
        const count = element("div", "verification-count");
        count.append(element("strong", "", counts[key]), element("span", "", key));
        counters.append(count);
      });
      body.push(counters);
    } else body.push(element("p", "verification-note", "Structured test counts are unavailable for this result."));
    const facts = element("dl", "fact-list");
    const addFact = (label, value) => {
      const detail = element("dd");
      detail.append(value instanceof Node ? value : document.createTextNode(String(value)));
      facts.append(element("dt", "", label), detail);
    };
    addFact("Tested commit", link(shortSha(head), commitUrl(head), "monospace"));
    addFact("Observed HEAD", shortSha(git?.head));
    addFact("Scope", scope);
    addFact("Recorded", absoluteTime(attempt.result_at || attempt.updated_at));
    addFact("Source result", link(`Issue #${attempt.number} ↗`, attempt.url || issueUrl(attempt.number)));
    addFact("Completeness", verification.output_truncated || attempt.partial || attempt.result.result_truncated || attempt.result.diagnostic_truncated ? "Partial output; see original result" : "Projected result; original linked above");
    body.push(facts);
    const diagnostic = verification.diagnostic_tail || verification.output || attempt.result.diagnostic_tail || attempt.result.error;
    if (failed && diagnostic) body.push(element("pre", "verification-diagnostic", text(diagnostic).slice(-3000)));
    replace("verification-body", body);
  }

  function renderCommits() {
    const git = itemForWorkspace("local_git");
    const commits = list(git?.commits).slice(0, 20);
    byId("changes-title").textContent = git ? `Recent changes · ${commits.length} observed` : "Recent changes";
    if (!commits.length) {
      replace("commit-list", [empty(git ? "No commit history is available in this observation." : "Local Git history is unavailable.")]);
      return;
    }
    replace("commit-list", commits.map((commit) => {
      const item = element("li", "commit-item");
      const meta = element("div", "commit-meta");
      meta.append(link(shortSha(commit.sha), commitUrl(commit.sha)), element("span", "", age(commit.committed_at)));
      item.append(element("p", "commit-subject", text(commit.subject, "Commit subject unavailable")), meta);
      return item;
    }));
  }

  function dashboardRuntimeCard() {
    const value = snapshot?.dashboard_runtime;
    const card = element("article", "source-card");
    const heading = element("div", "source-heading");
    const observed = timestamp(value?.observed_at);
    const fresh = connected && cacheAdvancedRecently() && observed !== null && now() - observed >= 0 && now() - observed <= 20;
    const states = { unchanged: "Committed sources unchanged", pending: "Update pending", restart_required: "Restart required", reloading: "Reloading", unavailable: "Update state unavailable" };
    const label = value ? `${fresh ? "" : "Cached · "}${states[value.update_state] || "Update state unknown"}` : "Unavailable";
    heading.append(element("strong", "", "Dashboard runtime"), badge(label, fresh && value?.update_state === "unchanged" ? "success" : value?.update_state === "restart_required" || value?.error ? "warning" : "neutral"));
    card.append(heading);
    const fingerprint = typeof value?.loaded_code_fingerprint === "string" && /^[a-f0-9]{64}$/.test(value.loaded_code_fingerprint) ? value.loaded_code_fingerprint.slice(0, 12) : "Unavailable";
    card.append(element("p", "source-time", `Loaded code / assets fingerprint ${fingerprint}`));
    card.append(element("p", "source-time", `Startup checkout ${shortSha(value?.startup_checkout_head)} · observed checkout ${shortSha(value?.observed_checkout_head)}`));
    card.append(element("p", "source-time", `Started ${age(value?.started_at)} · files observed ${age(value?.observed_at)}. Checkout observations do not establish an exact loaded commit.`));
    if (value?.error) card.append(element("p", "source-error", text(value.error, "Runtime observation failed")));
    return card;
  }

  function renderSources() {
    replace("sources-grid", [dashboardRuntimeCard(), ...Object.entries(SOURCE_NAMES).map(([key, name]) => {
      const value = source(key);
      const card = element("article", "source-card");
      const heading = element("div", "source-heading");
      const state = text(value.state, "unavailable");
      const label = state === "fresh" && !connected ? "cached / offline" : state === "fresh" && !cacheAdvancedRecently() ? "collection delayed" : value.partial ? `${state} · partial` : state;
      heading.append(element("strong", "", name), badge(label, isFresh(key) && !value.partial ? "success" : value.partial || state === "stale" || state === "unavailable" ? "warning" : "neutral"));
      card.append(heading, element("p", "source-time", `${age(value.observed_at)}${value.partial ? " · partial view" : ""}`));
      if (["local_git", "coordination"].includes(key)) card.append(element("p", "source-time", `${selectedWorkspace}: ${workspaceNote(key)}`));
      if (key === "coordination" && value.data?.omitted_workspaces) card.append(element("p", "source-time", `${value.data.omitted_workspaces} historical workspaces omitted; registered workspaces are retained.`));
      if (value.provenance) card.append(element("p", "source-time", text(value.provenance, "Provenance unavailable")));
      if (value.error) card.append(element("p", "source-error", text(value.error, "Observation failed")));
      const observation = key === "observation" ? value.data : null;
      if (observation?.source?.loaded_code_fingerprint) card.append(element("p", "source-time", `Loaded code fingerprint ${observation.source.loaded_code_fingerprint.slice(0, 12)} · startup checkout ${shortSha(observation.source.startup_checkout_head)}`));
      return card;
    })]);
  }

  function render() {
    const home = byId("repository-link");
    if (home && repositoryUrl()) home.href = repositoryUrl();
    renderWorkspacePicker();
    renderConnection();
    renderHealth();
    renderAttention();
    renderWriter();
    renderRoles();
    renderWorkItems();
    renderCommands();
    renderAdvisor();
    renderProposals();
    renderVerification();
    renderCommits();
    renderSources();
  }

  async function refresh() {
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 4000);
    try {
      const response = await fetch("/api/snapshot", { cache: "no-store", signal: controller.signal, credentials: "same-origin" });
      if (!response.ok) throw new Error(`HTTP ${response.status}.`);
      const next = await response.json();
      if (next?.schema_version !== 1 || !next.sources || typeof next.sources !== "object") throw new Error("Unsupported observation response.");
      const fingerprint = next.dashboard_runtime?.loaded_code_fingerprint;
      if (typeof fingerprint === "string" && /^[a-f0-9]{64}$/.test(fingerprint)) {
        const changed = lastDashboardFingerprint !== null && lastDashboardFingerprint !== fingerprint;
        lastDashboardFingerprint = fingerprint;
        if (changed) window.location.reload();
      }
      snapshot = next;
      connected = true;
      lastFetchError = "";
    } catch (error) {
      connected = false;
      lastFetchError = error.name === "AbortError" ? "The request timed out." : "The observation request failed.";
    } finally {
      window.clearTimeout(timeout);
      render();
      window.setTimeout(refresh, 5000);
    }
  }

  byId("workspace").addEventListener("change", (event) => { selectedWorkspace = event.target.value; render(); });
  byId("command-filter").addEventListener("change", renderCommands);
  window.setInterval(() => { renderConnection(); renderWriter(); renderRoles(); }, 1000);
  render();
  refresh();
})();
