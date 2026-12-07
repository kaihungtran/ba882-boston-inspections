"use strict";

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const state = {
  status: null, restaurants: [], selectedId: null, detail: null, detailTab: "history",
  query: "", detailSequence: 0, searchSequence: 0, mlResult: null, mlSplit: "test",
  activeJob: null, jobTimer: null, searchController: null, detailController: null,
  reviewer: "", toastTimer: null, summaryRequests: new Set(),
};

const THEME_LABELS = {
  temperature_control: "Temperature control", pest_control: "Pest control",
  personal_hygiene: "Personal hygiene", cleanliness: "Cleanliness",
  facilities: "Facilities", other: "Other",
};
const THEMES = Object.keys(THEME_LABELS);

function element(tag, className = "", text) {
  const result = document.createElement(tag);
  if (className) result.className = className;
  if (text !== undefined && text !== null) result.textContent = String(text);
  return result;
}

function humanize(value) {
  if (!value) return "Not available";
  return String(value).replace(/[_-]+/g, " ").replace(/\b\w/g, (letter) => letter.toUpperCase());
}

function numeric(value) {
  if (value === null || value === undefined || value === "") return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

function count(value) {
  const number = numeric(value);
  return number === null ? "—" : new Intl.NumberFormat("en-US").format(number);
}

function displayDate(value) {
  if (!value) return "Date unavailable";
  const text = String(value).slice(0, 10);
  if (!/^\d{4}-\d{2}-\d{2}$/.test(text)) return String(value);
  const date = new Date(`${text}T12:00:00Z`);
  if (Number.isNaN(date.valueOf())) return String(value);
  return new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" }).format(date);
}

function today() {
  const date = new Date();
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
}

function readable(value) {
  if (value === null || value === undefined) return "Not available";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (typeof value === "object") return JSON.stringify(value, null, 2);
  return String(value);
}

function errorMessage(payload, fallback) {
  if (typeof payload === "string") return payload;
  if (!payload || typeof payload !== "object") return fallback;
  for (const key of ["message", "error", "detail", "blocked_reason", "reason"]) {
    const value = payload[key];
    if (typeof value === "string" && value) return value;
    if (Array.isArray(value)) return value.map((entry) => typeof entry === "object" ? entry.msg || JSON.stringify(entry) : String(entry)).join("; ");
    if (value && typeof value === "object") return errorMessage(value, JSON.stringify(value));
  }
  return fallback;
}

async function api(path, options = {}) {
  let response;
  try {
    response = await fetch(path, {
      ...options,
      headers: { Accept: "application/json", ...(options.body ? { "Content-Type": "application/json" } : {}), ...(options.headers || {}) },
    });
  } catch (error) {
    if (error.name === "AbortError") throw error;
    throw new Error("Cannot reach the local API. Start the Python server at 127.0.0.1:8765, then refresh.");
  }
  let payload;
  try { payload = await response.json(); }
  catch { throw new Error(`The local API did not return JSON (HTTP ${response.status}). Open this page through the Python server at 127.0.0.1:8765.`); }
  if (!response.ok) {
    const error = new Error(errorMessage(payload, `Request failed (HTTP ${response.status}).`));
    error.status = response.status;
    error.payload = payload;
    throw error;
  }
  return payload;
}

function post(path, body = {}) {
  return api(path, { method: "POST", body: JSON.stringify(body) });
}

function showToast(message) {
  clearTimeout(state.toastTimer);
  $("#toast").textContent = message;
  $("#toast").hidden = false;
  state.toastTimer = setTimeout(() => { $("#toast").hidden = true; }, 6000);
}

function badge(text, kind = "muted") {
  return element("span", `badge badge-${kind}`, text);
}

function statusBadge(value) {
  const normalized = String(value || "pending").toLowerCase();
  const kind = ["approved", "completed", "ready", "ok", "succeeded", "success"].includes(normalized) ? "good"
    : ["rejected", "failed", "error", "blocked"].includes(normalized) ? "error"
    : ["pending", "pending_review", "unreviewed", "needs_review", "queued", "running"].includes(normalized) ? "pending" : "muted";
  return badge(humanize(normalized), kind);
}

function showView(name) {
  for (const view of $$(".view")) view.hidden = view.id !== `view-${name}`;
  for (const item of $$(".nav-item")) {
    const active = item.dataset.view === name;
    item.classList.toggle("active", active);
    if (active) item.setAttribute("aria-current", "page"); else item.removeAttribute("aria-current");
  }
}

function loadingPanel(message) {
  const panel = element("div", "panel");
  const body = element("div", "list-loading");
  body.append(element("span", "spinner"), document.createTextNode(message));
  panel.append(body);
  return panel;
}

function emptyState(title, message, icon = "⌕") {
  const body = element("div", "empty-state");
  body.append(element("span", "empty-icon", icon), element("h2", "", title), element("p", "", message));
  return body;
}

function setConnection(connected, message) {
  $("#connection-dot").className = `connection-dot ${connected ? "ready" : "error"}`;
  $("#connection-label").textContent = message;
}

async function refreshStatus({ quiet = false } = {}) {
  try {
    const status = await api("/api/status");
    state.status = status;
    if (status.active_job && (status.active_job.id !== state.activeJob?.id || state.activeJob?.status === "error")) {
      clearTimeout(state.jobTimer);
      state.activeJob = status.active_job;
      renderJob(status.active_job);
      state.jobTimer = setTimeout(() => pollJob(status.active_job.id), 900);
    }
    $("#global-alert").hidden = true;
    setConnection(true, "Local API connected");
    renderStatus();
    return status;
  } catch (error) {
    state.status = null;
    setConnection(false, "Local API unavailable");
    $("#data-dot").className = "status-dot error";
    $("#data-caption").textContent = "Local API unavailable";
    for (const id of ["#restaurant-total", "#inspection-total", "#violation-total"]) $(id).textContent = "—";
    $("#global-alert").textContent = error.message;
    $("#global-alert").hidden = false;
    renderPipeline();
    if (!quiet) showToast("The local API is unavailable. No data has been substituted.");
    return null;
  }
}

function renderStatus() {
  const status = state.status;
  if (!status) return;
  $("#data-dot").className = `status-dot ${status.data_ready ? "ready" : ""}`;
  $("#data-caption").textContent = status.data_ready ? "Local data ready" : "Local index not built";
  $("#restaurant-total").textContent = count(status.restaurants);
  $("#inspection-total").textContent = count(status.inspections);
  $("#violation-total").textContent = count(status.violations);
  renderPipeline();
}

function workflowLabel(value, fallback = "Pending") {
  if (value === undefined || value === null) return fallback;
  if (typeof value === "object") return humanize(value.status || value.review_status || value.state || fallback);
  if (typeof value === "boolean") return value ? "Ready" : "Pending";
  return humanize(value);
}

function renderPipeline() {
  const status = state.status || {};
  const workflow = status.workflow || {};
  const total = numeric(status.total_descriptions);
  const tagged = numeric(status.tagged_descriptions);
  const stages = [
    { number: "01", label: "Local data", value: state.status ? count(status.restaurants) : "—", unit: "restaurants indexed", status: state.status ? (status.data_ready ? "ready" : "pending") : "unavailable" },
    { number: "02", label: "Theme tagging", value: tagged === null ? "—" : count(tagged), unit: total === null ? "Coverage not available" : `of ${count(total)} distinct descriptions`, status: tagged === null || tagged === 0 ? "pending" : total !== null && tagged >= total ? "ready" : "in_progress" },
    { number: "03", label: "ML comparison", value: state.mlResult?.status === "completed" ? "Completed" : workflowLabel(workflow.ml_comparison || workflow.ml, "Pending"), unit: "Baseline vs. historical themes", status: state.mlResult?.status || (workflow.ml_comparison || workflow.ml)?.status || "pending" },
    { number: "04", label: "Evidence & summaries", value: workflowLabel(workflow.summaries || workflow.summary, "Pending"), unit: "Human review required for approval", status: (workflow.summaries || workflow.summary)?.status || "pending" },
  ];
  $("#pipeline-cards").replaceChildren(...stages.map((stage) => {
    const card = element("article", "panel pipeline-stage");
    const top = element("div", "stage-top");
    top.append(element("span", "stage-number", stage.number), statusBadge(stage.status));
    card.append(top, element("div", "stage-label", stage.label), element("div", "stage-value", stage.value), element("div", "stage-detail", stage.unit));
    return card;
  }));
  const config = [
    ["Source file", status.source_path || "Not reported"],
    ["Indexed at", status.source_updated_at || "Not reported"],
    ["Latest inspection", status.source_latest_inspection || "Not reported"],
    ["LLM provider", status.provider || "Not configured"],
    ["Model", status.model || "Not configured"],
    ["Live model calls", state.status ? (status.live_enabled ? "Enabled" : "Disabled") : "Unknown"],
  ];
  $("#configuration-list").replaceChildren(...config.map(([label, value]) => {
    const row = element("div", "config-row");
    row.append(element("dt", "", label), element("dd", "", value));
    return row;
  }));
  const numericEntries = Object.entries(status.theme_counts || {})
    .filter(([theme, value]) => Object.hasOwn(THEME_LABELS, theme) && numeric(value) !== null);
  const max = Math.max(1, ...numericEntries.map(([, value]) => Number(value)));
  if (!numericEntries.length) {
    $("#theme-coverage").replaceChildren(emptyState("No real theme labels yet", state.status && !status.live_enabled ? "Configure a provider on the server and enable live calls to run tagging." : "Tag descriptions to populate the coverage reported here.", "▥"));
  } else {
    $("#theme-coverage").replaceChildren(...numericEntries.map(([theme, value]) => {
      const row = element("div", "coverage-row");
      const header = element("div", "coverage-heading");
      header.append(element("span", "", THEME_LABELS[theme] || humanize(theme)), element("strong", "", count(value)));
      const track = element("div", "coverage-track");
      const fill = element("div", "coverage-fill");
      fill.style.width = `${Math.max(0, Math.min(100, Number(value) / max * 100))}%`;
      track.append(fill);
      row.append(header, track);
      return row;
    }));
  }
  const workflowEntries = Object.entries(workflow);
  $("#workflow-details").replaceChildren(...(workflowEntries.length ? workflowEntries.map(([key, value]) => {
    const item = element("div", "workflow-item");
    item.append(element("strong", "", humanize(key)), element("span", "", readable(value)));
    return item;
  }) : [element("div", "muted", state.status ? "No additional workflow progress reported by the server." : "Connect to the local API to see workflow progress.")]));
  const jobRunning = !!state.activeJob && !["completed", "failed", "error", "succeeded", "cancelled"].includes(state.activeJob.status);
  const remaining = total === null || tagged === null ? null : Math.max(0, total - tagged);
  $("#index-button").disabled = !state.status || jobRunning;
  const taggingDisabled = !status.data_ready || !status.live_enabled || remaining === 0 || jobRunning;
  $("#tag-button").disabled = taggingDisabled;
  $("#tag-button").title = !status.live_enabled ? "Live LLM calls must be enabled on the server." : "Tag up to 10 descriptions with the configured provider.";
  $("#tag-all-button").disabled = taggingDisabled || remaining === null;
  $("#tag-all-button").textContent = remaining === null ? "Tag all remaining" : `Tag all remaining (${count(remaining)})`;
}

async function loadRestaurants() {
  const sequence = ++state.searchSequence;
  state.searchController?.abort();
  state.searchController = new AbortController();
  $("#restaurant-results").replaceChildren(element("div", "list-loading", "Searching restaurants…"));
  $("#results-caption").textContent = state.query ? "Search results" : "Available restaurants";
  try {
    const params = new URLSearchParams({ q: state.query, limit: "30" });
    const response = await api(`/api/restaurants?${params}`, { signal: state.searchController.signal });
    if (sequence !== state.searchSequence) return;
    state.restaurants = Array.isArray(response.restaurants) ? response.restaurants : [];
    renderRestaurants();
  } catch (error) {
    if (error.name === "AbortError" || sequence !== state.searchSequence) return;
    $("#results-count").textContent = "—";
    $("#restaurant-results").replaceChildren(emptyState("Restaurants unavailable", error.message));
  }
}

function renderRestaurants() {
  $("#results-count").textContent = `${count(state.restaurants.length)} shown`;
  if (!state.restaurants.length) {
    const empty = emptyState("No restaurants found", state.query ? "Try a different name or license number." : "Build the local index in Pipeline to make restaurant records available.");
    if (!state.query) {
      const button = element("button", "button button-secondary", "Open pipeline");
      button.style.marginTop = "16px";
      button.addEventListener("click", () => showView("pipeline"));
      empty.append(button);
    }
    $("#restaurant-results").replaceChildren(empty);
    return;
  }
  $("#restaurant-results").replaceChildren(...state.restaurants.map((restaurant) => {
    const selected = String(restaurant.license_number) === String(state.selectedId);
    const button = element("button", `restaurant-item${selected ? " selected" : ""}`);
    button.type = "button";
    button.setAttribute("aria-pressed", String(selected));
    button.append(element("p", "restaurant-name", restaurant.business_name || "Unnamed establishment"), element("p", "restaurant-address", [restaurant.address, restaurant.city].filter(Boolean).join(", ") || "Address not reported"));
    const foot = element("div", "restaurant-item-foot");
    foot.append(element("span", "license", `License ${restaurant.license_number ?? "unavailable"}`), element("span", "", `${count(restaurant.inspection_count)} inspections`));
    button.append(foot);
    button.addEventListener("click", () => selectRestaurant(restaurant.license_number));
    return button;
  }));
}

async function selectRestaurant(id) {
  if (id === null || id === undefined) return;
  const changed = String(state.selectedId) !== String(id);
  state.selectedId = id;
  if (changed) state.detailTab = "history";
  renderRestaurants();
  await loadDetail();
}

async function loadDetail() {
  if (state.selectedId === null) return;
  const sequence = ++state.detailSequence;
  state.detailController?.abort();
  state.detailController = new AbortController();
  $("#restaurant-detail").replaceChildren(loadingPanel("Loading inspection history and evidence…"));
  try {
    const query = new URLSearchParams({ as_of: $("#as-of-date").value || today() });
    const detail = await api(`/api/restaurants/${encodeURIComponent(String(state.selectedId))}?${query}`, { signal: state.detailController.signal });
    if (sequence !== state.detailSequence) return;
    state.detail = detail;
    renderDetail();
  } catch (error) {
    if (error.name === "AbortError" || sequence !== state.detailSequence) return;
    state.detail = null;
    const panel = element("div", "panel");
    panel.append(emptyState("History unavailable", error.message));
    const retry = element("button", "button button-secondary", "Try again");
    retry.style.margin = "0 24px 24px";
    retry.addEventListener("click", loadDetail);
    panel.append(retry);
    $("#restaurant-detail").replaceChildren(panel);
  }
}

function themeFeatureEntries(features) {
  if (!features || typeof features !== "object") return [];
  if (!THEMES.some((theme) => Object.hasOwn(features, `theme_${theme}_inspection_count_365d`))) return [];
  return THEMES.map((theme) => ({
    key: `theme_${theme}_inspection_count_365d`,
    label: THEME_LABELS[theme],
    value: features[`theme_${theme}_inspection_count_365d`],
    unit: "Inspections · past 365 days",
    secondary: features[`theme_${theme}_inspection_count_90d`],
  }));
}

function renderDetail() {
  const detail = state.detail;
  if (!detail) return;
  const restaurant = detail.restaurant || {};
  const inspections = Array.isArray(detail.inspections) ? detail.inspections : [];
  const header = element("section", "panel restaurant-header");
  const heading = element("div", "restaurant-heading-row");
  const headingText = element("div");
  headingText.append(element("div", "eyebrow", "ESTABLISHMENT RECORD"), element("h2", "", restaurant.business_name || "Unnamed establishment"));
  heading.append(headingText, badge("HISTORICAL RECORD", "muted"));
  header.append(heading, element("p", "location", [restaurant.address, restaurant.city].filter(Boolean).join(", ") || "Address not reported"));
  const meta = element("div", "restaurant-meta");
  const license = element("span");
  license.append(document.createTextNode("License "), element("strong", "", restaurant.license_number ?? state.selectedId));
  const cutoff = element("span");
  cutoff.append(document.createTextNode("Before "), element("strong", "", displayDate(detail.as_of || $("#as-of-date").value)));
  meta.append(license, cutoff, element("span", "", `${count(inspections.length)} loaded inspections`));
  header.append(meta);

  const themePanel = element("section", "panel theme-section");
  const themeHeading = element("div", "theme-section-heading");
  const themeTitle = element("div");
  themeTitle.append(element("h2", "", "Historical themes"), element("p", "", "Inspections with each theme, within the selected cutoff"));
  themeHeading.append(themeTitle, badge("AS OF CUTOFF", "muted"));
  themePanel.append(themeHeading);
  const features = detail.features || {};
  const entries = themeFeatureEntries(features);
  if (entries.length) {
    const cards = element("div", "theme-cards");
    for (const entry of entries) {
      const card = element("div", "theme-card");
      card.title = entry.key;
      card.append(element("span", "theme-label", entry.label), element("span", "theme-value", count(entry.value)), element("span", "theme-unit", entry.unit));
      card.append(element("span", "theme-unit", `Past 90 days: ${count(entry.secondary)}`));
      cards.append(card);
    }
    themePanel.append(cards);
  } else {
    themePanel.append(element("div", "inline-message", "No historical theme counts are available yet. Untagged or incomplete history is not shown as zero."));
  }
  const quality = features.window_quality?.["365"] || features.history_quality;
  if (quality && typeof quality === "object") {
    const coverage = numeric(quality.tag_coverage);
    const text = `${count(quality.inspection_count)} inspections in scope · ${count(quality.tagged_violation_count)} of ${count(quality.violation_count)} violation records tagged${coverage === null ? "" : ` (${(coverage * 100).toFixed(1)}%)`}. ${quality.complete === true ? "History is complete." : "Incomplete or untagged history; unavailable counts stay blank."}`;
    themePanel.append(element("p", `quality-note${quality.complete === false ? " warning" : ""}`, text));
  }
  const featureDetails = element("details", "raw-details");
  featureDetails.style.margin = "14px 0 0";
  featureDetails.append(element("summary", "", "Inspect feature values"), element("pre", "", JSON.stringify(features, null, 2)));
  themePanel.append(featureDetails);

  const content = element("section", "panel");
  const tabs = element("div", "detail-tabs");
  tabs.setAttribute("role", "tablist");
  tabs.setAttribute("aria-label", "Restaurant records");
  for (const [key, label] of [["history", "Inspection history"], ["summary", "Evidence & summary"]]) {
    const tab = element("button", `detail-tab${state.detailTab === key ? " active" : ""}`, label);
    tab.setAttribute("role", "tab");
    tab.setAttribute("aria-selected", String(state.detailTab === key));
    tab.id = `detail-tab-${key}`;
    tab.setAttribute("aria-controls", "detail-tab-content");
    tab.addEventListener("click", () => { state.detailTab = key; renderDetail(); });
    tabs.append(tab);
  }
  content.append(tabs);
  const tabContent = state.detailTab === "summary" ? renderSummary() : renderHistory(inspections);
  tabContent.id = "detail-tab-content";
  tabContent.setAttribute("role", "tabpanel");
  tabContent.setAttribute("aria-labelledby", `detail-tab-${state.detailTab}`);
  content.append(tabContent);
  $("#restaurant-detail").replaceChildren(header, themePanel, content);
}

function renderHistory(inspections) {
  const section = element("div");
  const intro = element("div", "history-intro");
  intro.append(element("h2", "", "Inspection timeline"), element("span", "", "Expand to read original records"));
  section.append(intro);
  if (!inspections.length) {
    section.append(emptyState("No inspections before this cutoff", "Try a later history date. No history has been filled in."));
    return section;
  }
  const list = element("div", "inspection-list");
  for (const inspection of inspections) {
    const details = element("details", "inspection");
    const summary = element("summary");
    const date = element("div", "inspection-date-block");
    const violations = Array.isArray(inspection.violations) ? inspection.violations : [];
    date.append(element("span", "inspection-date", displayDate(inspection.inspection_date)), element("span", "inspection-subtitle", `${count(violations.length)} loaded violation records${inspection.violations_complete === false ? " · incomplete" : ""}`));
    const code = inspection.result_code || "Outcome unavailable";
    const result = badge(code, inspection.result_fail === true ? "error" : inspection.result_fail === false && /pass/i.test(code) ? "good" : "muted");
    result.classList.add("inspection-result");
    summary.append(date, result, element("span", "chevron", "›"));
    details.append(summary);
    const records = element("div", "violation-list");
    if (inspection.violations_complete === false) records.append(element("p", "quality-note warning", "This inspection's violation history is incomplete. Missing records are not evidence of no violations."));
    if (!violations.length) records.append(element("p", "no-comment", "No violation rows are included in this loaded record."));
    for (const violation of violations) {
      const article = element("article", "violation");
      const heading = element("div", "violation-heading");
      heading.append(element("h3", "", violation.violation_description || "Description not reported"));
      const theme = violation.theme;
      heading.append(theme ? badge(THEME_LABELS[theme] || humanize(theme), "good") : badge("Not tagged", "muted"));
      const metadata = element("div", "violation-meta");
      metadata.append(element("span", "", `Recorded status: ${violation.violation_status || "not reported"}`), element("span", "", `Level: ${violation.violation_level || "not reported"}`));
      article.append(heading, metadata);
      if (violation.inspector_comments) article.append(element("span", "source-label", "ORIGINAL INSPECTOR COMMENT"), element("blockquote", "source-comment", violation.inspector_comments));
      else article.append(element("p", "no-comment", "No inspector comment available."));
      records.append(article);
    }
    details.append(records);
    list.append(details);
  }
  section.append(list);
  return section;
}

function renderSummary() {
  const section = element("div", "summary-section");
  const top = element("div", "summary-topline");
  const title = element("div");
  title.append(element("h2", "", "Evidence-linked summary"), element("p", "", "Review each claim against its source before approval."));
  const requestKey = `${state.selectedId}|${state.detail?.as_of || $("#as-of-date").value}`;
  const generating = state.summaryRequests.has(requestKey);
  const generate = element("button", "button button-primary", generating ? "Generating…" : state.detail?.summary ? "Regenerate summary" : "Generate summary");
  generate.type = "button";
  generate.disabled = !state.status?.live_enabled || generating;
  generate.title = generate.disabled ? "Configure the model and enable live calls on the server." : "Generate from records strictly before the selected cutoff.";
  generate.addEventListener("click", () => generateSummary(generate));
  top.append(title, generate);
  section.append(top);
  const summary = state.detail?.summary;
  if (!summary) {
    section.append(element("div", "summary-placeholder", state.status?.live_enabled
      ? "No summary has been generated for this cutoff. Generate one to inspect individual claims and their original evidence."
      : "Summary generation is pending. A real LLM provider must be configured and live calls enabled on the server. Mock mode does not generate a factual summary."));
    return section;
  }
  const status = element("div", "summary-status");
  status.append(document.createTextNode("Review status"), statusBadge(summary.review_status || "pending_review"));
  if (summary.status) status.append(document.createTextNode(`Generation: ${humanize(summary.status)}`));
  section.append(status);
  const stale = summary.is_stale === true || state.detail?.is_stale === true || (summary.source_hash && summary.current_source_hash && summary.source_hash !== summary.current_source_hash);
  if (stale) section.append(element("div", "alert alert-error", "The source history has changed since this summary was generated. Regenerate the summary before reviewing it against the current record."));
  if (summary.summary) section.append(element("p", "summary-description", typeof summary.summary === "string" ? summary.summary : readable(summary.summary)));
  const claims = Array.isArray(summary.claims) ? summary.claims : [];
  if (!claims.length) section.append(element("div", "inline-message", "This response contains no reviewable claims. It cannot be treated as a human-approved summary."));
  const list = element("div", "claim-list");
  for (const [index, claim] of claims.entries()) {
    const article = element("article", "claim");
    article.append(element("p", "claim-text", claim.text || "Claim text unavailable"));
    const footer = element("div", "claim-footer");
    const evidence = element("button", "text-button", `View source evidence (${uniqueEvidence(claim.evidence).length}) ↗`);
    evidence.type = "button";
    evidence.addEventListener("click", () => openEvidence(claim, summary));
    footer.append(evidence, statusBadge(claim.review_status || "pending_review"));
    article.append(footer);
    const form = element("form", "review-form");
    const reviewerLabel = element("label", "", "Reviewer");
    const reviewerInput = element("input");
    reviewerInput.type = "text";
    reviewerInput.required = true;
    reviewerInput.maxLength = 120;
    reviewerInput.name = `reviewer-${index}`;
    reviewerInput.placeholder = "Your name";
    reviewerInput.value = state.reviewer;
    reviewerInput.autocomplete = "name";
    reviewerInput.addEventListener("input", () => { state.reviewer = reviewerInput.value; });
    reviewerLabel.append(reviewerInput);
    const noteLabel = element("label", "review-note-label", "Review note (optional)");
    const note = element("input", "review-note");
    note.type = "text";
    note.name = `review-note-${index}`;
    note.placeholder = "What did you verify?";
    note.maxLength = 2000;
    noteLabel.append(note);
    form.append(reviewerLabel, noteLabel);
    const approve = element("button", "button button-small button-secondary", "Approve");
    const reject = element("button", "button button-small button-danger", "Reject");
    approve.type = "button";
    reject.type = "button";
    const submit = (decision) => {
      if (!reviewerInput.reportValidity()) return;
      if (!reviewerInput.value.trim()) { reviewerInput.setCustomValidity("Enter a reviewer name."); reviewerInput.reportValidity(); reviewerInput.setCustomValidity(""); return; }
      reviewClaim(claim.claim_id, decision, reviewerInput.value.trim(), note.value.trim(), [approve, reject]);
    };
    approve.addEventListener("click", () => submit("approved"));
    reject.addEventListener("click", () => submit("rejected"));
    form.addEventListener("submit", (event) => event.preventDefault());
    if (claim.claim_id === null || claim.claim_id === undefined || stale) { approve.disabled = true; reject.disabled = true; }
    form.append(approve, reject);
    article.append(form);
    list.append(article);
  }
  section.append(list, element("p", "review-caption", "A summary is approved only when every claim is approved. Any rejected claim keeps the summary rejected. Theme labels and historical observations are not a current food safety verdict."));
  return section;
}

async function generateSummary(button) {
  const selectedId = state.selectedId;
  const asOf = state.detail?.as_of || $("#as-of-date").value;
  const requestKey = `${selectedId}|${asOf}`;
  if (state.summaryRequests.has(requestKey)) return;
  state.summaryRequests.add(requestKey);
  button.disabled = true;
  button.textContent = "Generating…";
  try {
    const response = await post(`/api/restaurants/${encodeURIComponent(String(selectedId))}/generate-summary`, { as_of: asOf });
    if (String(state.selectedId) !== String(selectedId) || state.detail?.as_of !== asOf) return;
    state.detail.summary = response.summary || null;
    state.detailTab = "summary";
    renderDetail();
    showToast("Summary generated. Review every claim against the original evidence.");
    await refreshStatus({ quiet: true });
  } catch (error) {
    showToast(error.message);
  } finally {
    state.summaryRequests.delete(requestKey);
    if (String(state.selectedId) === String(selectedId) && state.detail?.as_of === asOf) renderDetail();
  }
}

async function reviewClaim(claimId, decision, reviewer, note, buttons) {
  const selectedId = state.selectedId;
  const asOf = state.detail?.as_of;
  const summaryId = state.detail?.summary?.summary_id;
  buttons.forEach((button) => { button.disabled = true; });
  try {
    const response = await post(`/api/claims/${encodeURIComponent(String(claimId))}/review`, { decision, reviewer, note });
    if (String(state.selectedId) === String(selectedId) && state.detail?.as_of === asOf && state.detail?.summary?.summary_id === summaryId) {
      state.detail.summary = response.summary;
      renderDetail();
    }
    showToast(`Claim ${decision}. The summary status is determined by all claim reviews.`);
    refreshStatus({ quiet: true });
  } catch (error) {
    showToast(error.message);
    buttons.forEach((button) => { button.disabled = false; });
  }
}

const EVIDENCE_FIELD_ALIASES = { comments: "inspector_comments", violdesc: "violation_description", result: "result_code", viol_status: "violation_status", viol_level: "violation_level" };
const INSPECTION_CITED_FIELDS = new Set(["inspection_date", "result_code"]);

function uniqueEvidence(references) {
  const seen = new Set();
  return (Array.isArray(references) ? references : []).filter((reference) => {
    if (!reference || typeof reference !== "object") return false;
    const key = JSON.stringify([
      reference.inspection_id == null ? null : String(reference.inspection_id),
      reference.violation_id == null ? null : String(reference.violation_id),
      reference.field, reference.quote,
    ]);
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

function savedEvidenceSource(evidence, snapshot) {
  const field = EVIDENCE_FIELD_ALIASES[evidence.field] || evidence.field;
  const missing = { field, inspection: null, violation: null, found: false, value: null };
  if (evidence.inspection_id == null || !Array.isArray(snapshot?.inspections)) return missing;
  const matches = snapshot.inspections.filter((row) => String(row.inspection_id) === String(evidence.inspection_id));
  if (matches.length !== 1) return missing;
  const inspection = matches[0];
  if (INSPECTION_CITED_FIELDS.has(field)) {
    if (evidence.violation_id != null) return { ...missing, inspection };
    return { ...missing, inspection, found: Object.hasOwn(inspection, field), value: inspection[field] };
  }
  if (evidence.violation_id == null) return { ...missing, inspection };
  const violations = (Array.isArray(inspection.violations) ? inspection.violations : []).filter((row) =>
    String(row.violation_id) === String(evidence.violation_id)
    && (row.inspection_id == null || String(row.inspection_id) === String(inspection.inspection_id)));
  if (violations.length !== 1) return { ...missing, inspection };
  const violation = violations[0];
  return { field, inspection, violation, found: Object.hasOwn(violation, field), value: violation[field] };
}

function snapshotField(label, value, { comment = false } = {}) {
  const field = element("div", "snapshot-field");
  field.append(element("span", "source-label", label));
  if (value === null || value === undefined || value === "") field.append(element("p", "snapshot-missing", "Not recorded in the saved snapshot."));
  else field.append(element(comment ? "blockquote" : "p", comment ? "source-comment" : "snapshot-field-value", readable(value)));
  return field;
}

function renderSavedContext(inspection, references) {
  const entry = element("section", "snapshot-inspection");
  const heading = element("div", "snapshot-heading");
  heading.append(element("h3", "", `Inspection · ${displayDate(inspection.inspection_date)}`), badge("SAVED CONTEXT", "muted"));
  entry.append(heading, element("div", "evidence-identifiers", `Inspection: ${inspection.inspection_id}`));
  const metadata = element("div", "snapshot-metadata");
  metadata.append(snapshotField("RECORDED INSPECTION RESULT", inspection.result_code));
  metadata.append(snapshotField("VIOLATION RECORD COMPLETENESS", inspection.violations_complete === true ? "Complete" : inspection.violations_complete === false ? "Incomplete" : null));
  entry.append(metadata);
  const allRecords = Array.isArray(inspection.violations) ? inspection.violations : null;
  if (!allRecords) {
    entry.append(element("p", "snapshot-missing", "The violation record list is not available in this saved snapshot."));
    return entry;
  }
  if (!allRecords.length) {
    entry.append(element("p", "inline-message", inspection.violations_complete === true
      ? "This saved inspection has a complete record with zero violation rows."
      : "No violation rows were saved for this inspection. Incomplete or unspecified coverage does not establish that no violations occurred."));
    return entry;
  }
  const inspectionLevel = references.some((reference) => reference.violation_id == null
    && INSPECTION_CITED_FIELDS.has(EVIDENCE_FIELD_ALIASES[reference.field] || reference.field));
  const citedIds = new Set(references.filter((reference) => reference.violation_id != null).map((reference) => String(reference.violation_id)));
  const seenIds = new Set();
  const records = allRecords.filter((row, index) => {
    if (row.inspection_id != null && String(row.inspection_id) !== String(inspection.inspection_id)) return false;
    if (!inspectionLevel && !citedIds.has(String(row.violation_id))) return false;
    const key = row.violation_id == null ? `missing-id-${index}` : String(row.violation_id);
    if (seenIds.has(key)) return false;
    seenIds.add(key);
    return true;
  });
  entry.append(element("p", "snapshot-context-note", inspectionLevel
    ? "These violation records belong to the cited inspection. They are context; the model did not necessarily cite these fields."
    : "Only the violation records referenced by this claim are shown below. Additional fields are context."));
  if (!records.length) entry.append(element("p", "snapshot-missing", "No matching violation record for this claim was found inside this saved inspection."));
  for (const [index, violation] of records.entries()) {
    const record = element("article", "snapshot-violation");
    record.append(element("h3", "", `Violation record ${index + 1}`), element("div", "evidence-identifiers", `Violation: ${violation.violation_id ?? "ID not recorded"}`));
    record.append(snapshotField("ORIGINAL VIOLATION DESCRIPTION", violation.violation_description), snapshotField("ORIGINAL INSPECTOR COMMENT", violation.inspector_comments, { comment: true }));
    const attributes = element("div", "snapshot-metadata");
    attributes.append(snapshotField("RECORDED VIOLATION STATUS", violation.violation_status), snapshotField("RECORDED LEVEL", violation.violation_level));
    record.append(attributes);
    entry.append(record);
  }
  return entry;
}

function openEvidence(claim, summary) {
  const content = $("#evidence-content");
  content.replaceChildren(element("div", "dialog-claim", claim.text || "Claim text unavailable"));
  const snapshot = summary?.evidence_snapshot;
  const evidenceItems = uniqueEvidence(claim.evidence);
  const datesOnly = evidenceItems.length > 0 && evidenceItems.every((evidence) => (EVIDENCE_FIELD_ALIASES[evidence.field] || evidence.field) === "inspection_date");
  const snapshotAvailable = snapshot && Array.isArray(snapshot.inspections);
  const metadata = element("div", "evidence-identifiers");
  if (summary?.summary_id) metadata.append(element("span", "", `Summary: ${summary.summary_id}`));
  if (snapshot?.as_of) metadata.append(element("span", "", `Snapshot cutoff: before ${displayDate(snapshot.as_of)}`));
  if (datesOnly) content.append(element("p", "inline-message", "The cited fields establish dates only."));
  else content.append(metadata);
  if (!snapshotAvailable) content.append(element("p", "inline-message", "The saved evidence snapshot is unavailable for this summary. Original quotes are shown below; current restaurant history is not substituted."));
  if (summary?.is_stale) content.append(element("p", "alert alert-error", "The current source has changed. This view shows the saved evidence used for the summary, not the updated restaurant history."));
  const cited = element("section", "evidence-section");
  cited.append(element("h3", "evidence-section-title", "Model-cited fields"), element("p", "snapshot-context-note", "These are the model's original quotes. A matching quote confirms the source text, not the meaning of the claim."));
  if (!evidenceItems.length) content.append(element("div", "inline-message", "No source evidence is attached to this claim. Inspect the record before approving it."));
  const contexts = new Map();
  for (const [index, evidence] of evidenceItems.entries()) {
    const entry = element("section", "evidence-entry");
    entry.append(element("h3", "", `${index + 1}. Cited field: ${humanize(evidence.field || "source field")}`));
    entry.append(element("blockquote", "evidence-quote", evidence.quote ?? "No quoted text supplied."));
    const identifiers = element("div", "evidence-identifiers");
    identifiers.append(element("span", "", `Inspection: ${evidence.inspection_id ?? "not supplied"}`));
    if (evidence.violation_id != null) identifiers.append(element("span", "", `Violation: ${evidence.violation_id}`));
    else identifiers.append(element("span", "", "Inspection-level reference"));
    entry.append(identifiers);
    const source = savedEvidenceSource(evidence, snapshot);
    if (source.found && source.value !== null && source.value !== undefined) {
      const details = element("details");
      const title = element("summary", "evidence-match", "Full cited field from saved snapshot");
      details.append(title, element("blockquote", "source-comment", readable(source.value)));
      entry.append(details);
      if (typeof source.value === "string" && typeof evidence.quote === "string" && source.value.includes(evidence.quote)) entry.append(element("p", "evidence-match", "Quote matches the saved source field."));
      else entry.append(element("p", "quality-note warning", "The quote does not exactly match the saved source field. Verify the discrepancy before approval."));
    } else entry.append(element("p", "evidence-match", "The referenced field could not be matched inside this summary's saved snapshot."));
    cited.append(entry);
    if (source.inspection) {
      const key = String(source.inspection.inspection_id);
      if (!contexts.has(key)) contexts.set(key, { inspection: source.inspection, references: [] });
      contexts.get(key).references.push(evidence);
    }
  }
  if (contexts.size) {
    const context = element("section", "evidence-section saved-record-context");
    context.append(element("h3", "evidence-section-title", "Saved source record context"));
    if (datesOnly) context.append(metadata);
    context.append(element("p", "snapshot-context-note", "The records below come only from this summary's saved evidence and only from inspections referenced by this claim. Context is not an additional model citation."));
    for (const group of contexts.values()) context.append(renderSavedContext(group.inspection, group.references));
    if (datesOnly) content.append(context, cited);
    else content.append(cited, context);
  } else {
    if (datesOnly) content.append(metadata);
    content.append(cited);
  }
  const dialog = $("#evidence-dialog");
  if (typeof dialog.showModal === "function") dialog.showModal(); else dialog.setAttribute("open", "");
}

function renderJob(job) {
  const section = $("#job-output");
  const status = element("div", "job-status");
  status.append(statusBadge(job.status), element("strong", "", job.id ? `Job ${job.id}` : "Local job"));
  const saved = job.kind === "tag" && job.result;
  const message = element("div", "job-message", saved
    ? `${count(saved.succeeded)} new tags saved, ${count(saved.failed)} failed.`
    : job.message || (job.status === "queued" ? "Waiting to start…" : "No additional message."));
  section.replaceChildren(status, message);
  if (numeric(job.total) !== null && Number(job.total) > 0) {
    const progress = element("progress", "job-progress");
    progress.max = Number(job.total);
    progress.value = Math.max(0, numeric(job.processed) || 0);
    progress.setAttribute("aria-label", "Job progress");
    section.append(progress, element("div", "job-message", `${count(job.processed)} of ${count(job.total)} processed`));
  }
  if (job.error && job.error !== job.message) section.append(element("p", "error-text", errorMessage(job.error, readable(job.error))));
}

async function startJob(kind, options = {}) {
  if (state.activeJob && !["completed", "failed", "error", "succeeded", "cancelled"].includes(state.activeJob.status)) return;
  clearTimeout(state.jobTimer);
  $("#index-button").disabled = true;
  $("#tag-button").disabled = true;
  $("#tag-all-button").disabled = true;
  $("#job-output").replaceChildren(element("div", "list-loading", "Starting local job…"));
  try {
    const response = await post(`/api/jobs/${kind}`, options);
    state.activeJob = response.job || response;
    renderJob(state.activeJob);
    renderPipeline();
    if (state.activeJob.id) await pollJob(state.activeJob.id);
    else {
      state.activeJob = { status: "error", message: "The server returned a job without an ID; progress cannot be tracked." };
      renderJob(state.activeJob);
      await refreshStatus({ quiet: true });
    }
  } catch (error) {
    state.activeJob = null;
    $("#job-output").replaceChildren(element("div", "error-text", error.message));
    renderPipeline();
  }
}

async function pollJob(id) {
  try {
    const job = await api(`/api/jobs/${encodeURIComponent(String(id))}`);
    state.activeJob = job.job || job;
    renderJob(state.activeJob);
    renderPipeline();
    if (["completed", "failed", "error", "succeeded", "cancelled"].includes(state.activeJob.status)) {
      await refreshStatus({ quiet: true });
      if (["completed", "succeeded"].includes(state.activeJob.status)) {
        await loadRestaurants();
        if (state.selectedId !== null) await loadDetail();
      }
      return;
    }
    state.jobTimer = setTimeout(() => pollJob(id), 900);
  } catch (error) {
    state.activeJob = { id, status: "error", message: "Job polling stopped.", error: error.message };
    renderJob(state.activeJob);
    renderPipeline();
  }
}

const METRICS = [
  ["n_cases", "Evaluation cases", "count"], ["positives", "Positive cases", "count"],
  ["base_rate", "Positive rate", "percent"], ["roc_auc", "ROC AUC ↑", "decimal"],
  ["average_precision", "Average precision ↑", "decimal"], ["brier", "Brier score ↓", "decimal"],
  ["top_k", "Inspection budget (top k)", "count"], ["precision_at_top_k", "Precision at top k ↑", "percent"],
  ["recall_at_top_k", "Recall at top k ↑", "percent"], ["lift_at_top_k", "Lift at top k ↑", "lift"],
];

function metricValue(value, format) {
  const number = numeric(value);
  if (number === null) return "Not available";
  if (format === "count") return count(number);
  if (format === "percent") return `${(number * 100).toFixed(1)}%`;
  if (format === "lift") return `${number.toFixed(2)}×`;
  return number.toFixed(3);
}

function renderMLResult() {
  const result = state.mlResult;
  if (!result) return;
  const output = $("#ml-output");
  if (result.status && result.status !== "completed") {
    output.replaceChildren(emptyState("Comparison not completed", errorMessage(result, `Experiment status: ${humanize(result.status)}.`), "▥"));
    return;
  }
  const models = result.models || {};
  const baseline = models.baseline?.metrics?.[state.mlSplit] || {};
  const withThemes = models.baseline_plus_themes?.metrics?.[state.mlSplit] || {};
  const header = element("div", "experiment-result-header");
  const title = element("div");
  title.append(element("h2", "", "Baseline vs. historical themes"), element("p", "", "Same time split. Values are reported by the local experiment; no improvement is assumed."));
  const switcher = element("div", "segmented-control");
  switcher.setAttribute("aria-label", "Evaluation split");
  for (const split of ["test", "validation"]) {
    const button = element("button", state.mlSplit === split ? "active" : "", humanize(split));
    button.setAttribute("aria-pressed", String(state.mlSplit === split));
    button.addEventListener("click", () => { state.mlSplit = split; renderMLResult(); });
    switcher.append(button);
  }
  header.append(title, switcher);
  const wrap = element("div", "metric-table-wrap");
  const table = element("table", "metric-table");
  const thead = element("thead");
  const tr = element("tr");
  for (const text of ["Metric", "Baseline", "+ Historical themes"]) { const th = element("th", text.startsWith("+") ? "model-highlight" : "", text); th.scope = "col"; tr.append(th); }
  thead.append(tr);
  const body = element("tbody");
  for (const [key, label, format] of METRICS) {
    const row = element("tr");
    row.append(element("td", "", label), element("td", "", metricValue(baseline[key], format)), element("td", "model-highlight", metricValue(withThemes[key], format)));
    body.append(row);
  }
  table.append(thead, body);
  wrap.append(table);
  output.replaceChildren(header, wrap);
  const warnings = [];
  for (const [label, metrics] of [["Baseline", baseline], ["+ Historical themes", withThemes]]) {
    const values = Array.isArray(metrics.warnings) ? metrics.warnings : metrics.warnings ? [metrics.warnings] : [];
    for (const warning of values) warnings.push(`${label}: ${readable(warning)}`);
  }
  if (warnings.length) output.append(element("div", "experiment-warning", warnings.join("\n")));
  const dataset = result.dataset || {};
  const metadata = element("div", "experiment-metadata");
  metadata.append(element("div", "", `${humanize(state.mlSplit)} evaluation · Dataset: ${count(dataset.rows)} rows across ${count(dataset.establishments)} establishments`));
  if (dataset.min_date || dataset.max_date) metadata.append(element("div", "", `Dataset period: ${displayDate(dataset.min_date)} – ${displayDate(dataset.max_date)}`));
  metadata.append(element("div", "", "↑ Higher is better · ↓ Lower is better · Unavailable metrics are not replaced with zero."));
  output.append(metadata);
  const raw = element("details", "raw-details");
  raw.append(element("summary", "", "Inspect splits, features and full experiment output"), element("pre", "", JSON.stringify(result, null, 2)));
  output.append(raw);
}

async function runML(event) {
  event.preventDefault();
  const trainEnd = $("#train-end").value;
  const validationEnd = $("#validation-end").value;
  if (!trainEnd || !validationEnd) return;
  if (trainEnd >= validationEnd) { showToast("The validation cutoff must be later than the training cutoff."); return; }
  $("#ml-run").disabled = true;
  $("#ml-run").textContent = "Running experiment…";
  $("#ml-output").replaceChildren(element("div", "list-loading", "Running the local comparison. Results will appear when the server finishes…"));
  try {
    const response = await post("/api/ml-comparison", { train_end: trainEnd, validation_end: validationEnd });
    state.mlResult = response.result || response;
    renderMLResult();
    await refreshStatus({ quiet: true });
  } catch (error) {
    state.mlResult = null;
    $("#ml-output").replaceChildren(emptyState(error.status === 422 ? "Comparison blocked" : "Comparison unavailable", error.message, "▥"));
  } finally {
    $("#ml-run").disabled = false;
    $("#ml-run").replaceChildren(document.createTextNode("Run comparison "), element("span", "", "↗"));
  }
}

async function initialize() {
  $("#as-of-date").value = today();
  for (const item of $$(".nav-item")) item.addEventListener("click", () => showView(item.dataset.view));
  $("#open-pipeline").addEventListener("click", () => showView("pipeline"));
  $("#search-form").addEventListener("submit", (event) => { event.preventDefault(); state.query = $("#restaurant-search").value.trim(); loadRestaurants(); });
  let searchTimer;
  $("#restaurant-search").addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(() => { state.query = $("#restaurant-search").value.trim(); loadRestaurants(); }, 250); });
  $("#as-of-date").addEventListener("change", () => { if ($("#as-of-date").value && state.selectedId !== null) loadDetail(); });
  const refresh = async () => { const status = await refreshStatus(); if (status) { await loadRestaurants(); if (state.selectedId !== null) await loadDetail(); } };
  $("#refresh-button").addEventListener("click", refresh);
  $("#pipeline-refresh").addEventListener("click", () => refreshStatus());
  $("#index-button").addEventListener("click", () => startJob("index"));
  $("#tag-button").addEventListener("click", () => startJob("tag", { limit: 10 }));
  $("#tag-all-button").addEventListener("click", () => startJob("tag", { limit: "all" }));
  $("#ml-form").addEventListener("submit", runML);
  $("#close-evidence").addEventListener("click", () => $("#evidence-dialog").close());
  $("#evidence-dialog").addEventListener("click", (event) => { if (event.target === $("#evidence-dialog")) { const rect = event.target.getBoundingClientRect(); if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) event.target.close(); } });
  renderPipeline();
  const status = await refreshStatus({ quiet: true });
  if (status) await loadRestaurants();
  else {
    $("#restaurant-results").replaceChildren(emptyState("Connect the local API", "Start the Python server at 127.0.0.1:8765, then use Refresh. No sample data is being substituted."));
    $("#results-count").textContent = "—";
  }
}

initialize().catch((error) => {
  $("#global-alert").textContent = `The explorer could not initialize: ${error.message}`;
  $("#global-alert").hidden = false;
});
