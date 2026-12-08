"use strict";

const $ = (id) => document.getElementById(id);
const pages = {
  dashboard: "Обзор", workflow: "Сценарии агентов", memory: "Память",
  inspector: "Инспектор API", research: "Исследование",
};
const roleNames = {planner: "Planner", executor: "Executor", reviewer: "Reviewer", workflow: "Workflow"};
const stages = [
  ["planner", "P", "Сохраняет план в Working Memory"],
  ["executor", "E", "Читает план и вычисляет показатели"],
  ["reviewer", "R", "Проверяет результат и сохраняет эпизод"],
];
const stateLabels = {
  pending: "Ожидает", queued: "В очереди", running: "Выполняется",
  succeeded: "Завершён", failed: "Ошибка",
};
const serviceLabels = {online: "Доступен", offline: "Недоступен", disabled: "Отключён"};
const scopeKeys = ["user_id", "session_id", "task_id"];
const scopeNames = ["user", "session", "task"];
const charts = [
  ["01-recall", "Полнота актуального контекста"],
  ["02-precision", "Точность применения фактов"],
  ["03-contamination", "Устаревшие и нерелевантные пары"],
  ["04-completion", "Завершение эпизодов"],
  ["05-tokens", "Входные и выходные токены"],
  ["06-latency", "Медиана и p95 времени раунда"],
  ["07-history", "Полнота по категориям эпизодов"],
  ["08-ablation", "Абляция механизмов памяти"],
];
const numberFormat = new Intl.NumberFormat("ru", {maximumFractionDigits: 1});
const percentFormat = new Intl.NumberFormat("ru", {
  style: "percent", minimumFractionDigits: 1, maximumFractionDigits: 1,
});

let page = "";
let snapshot = null;
let displayedRun = null;
let followingRun = null;
let lastRunView = "";
let lastDashboardView = "";
let memoryKind = "Working";
let memoryRequest = 0;
let traceRequest = 0;
let statusRequest = 0;
let postingRun = false;
let loadedResearch = false;

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function statusPill(status, label) {
  const pill = el("span", label ?? stateLabels[status] ?? status, "pill");
  if (status) pill.dataset.state = status;
  return pill;
}

function feedback(id, text = "", error = false) {
  const node = $(id);
  node.textContent = text;
  node.hidden = !text;
  node.dataset.error = String(error);
}

async function api(url, body) {
  const options = body === undefined ? {} : {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body),
  };
  const response = await fetch(url, {...options, cache: "no-store"});
  if (response.ok) return response.json();
  const data = await response.json().catch(() => ({}));
  const message = data.error?.message ?? data.message ?? data.error;
  throw new Error(typeof message === "string" ? message : `HTTP ${response.status}`);
}

function setScope(prefix, scope) {
  scopeNames.forEach((name, index) => {
    $(`${prefix}-${name}`).value = scope[scopeKeys[index]];
  });
  if (prefix === "run") showScope();
}

function selectedScope(prefix) {
  return Object.fromEntries(scopeNames.map((name, index) => [
    scopeKeys[index], $(`${prefix}-${name}`).value.trim(),
  ]));
}

function showScope() {
  $("scope-preview").textContent = Object.values(selectedScope("run")).filter(Boolean).join(" / ");
}

function makeTable(headers, rows, label) {
  const wrapper = el("div", undefined, "table-wrap");
  const table = el("table");
  table.setAttribute("aria-label", label);
  const header = table.createTHead().insertRow();
  for (const name of headers) {
    const cell = el("th", name);
    cell.scope = "col";
    header.append(cell);
  }
  const body = table.createTBody();
  for (const row of rows) {
    const tr = body.insertRow();
    for (const value of row) {
      const td = tr.insertCell();
      td.append(value ?? "—");
    }
  }
  wrapper.append(table);
  return wrapper;
}

function note(label, text) {
  const box = el("details", undefined, "row-details");
  box.append(el("summary", label), el("div", text, "record-text"));
  return box;
}

function formatNumber(number) {
  return number == null ? "—" : numberFormat.format(number);
}

function formatPercent(number) {
  return number == null ? "—" : percentFormat.format(number);
}

function renderOutput(body, role, content) {
  if (role === "executor") {
    try {
      const result = JSON.parse(content);
      const counts = [["total", "Задач"], ["done", "Готово"], ["in_progress", "В работе"], ["todo", "Ожидает"]];
      if (counts.every(([key]) => Number.isSafeInteger(result[key]))) {
        const summary = el("dl", undefined, "execution-summary");
        for (const [key, label] of counts) {
          const metric = el("div");
          metric.append(el("dt", label), el("dd", String(result[key])));
          summary.append(metric);
        }
        body.append(summary, note("Показать полный результат", content));
        return;
      }
    } catch { /* The raw output is available for any result shape. */ }
  }
  body.append(el("p", content.length > 205 ? content.slice(0, 202) + "…" : content, "record-text"));
  if (content.length > 205) body.append(note("Показать полный ответ", content));
}

function renderStages(target, run, expanded) {
  const steps = run?.steps ?? [];
  const cards = stages.map(([name, letter, description]) => {
    const step = steps.find((entry) => entry.agent_id === name);
    const status = step?.status ?? "pending";
    const card = el("div", undefined, "stage");
    card.dataset.state = status;
    const mark = el("span", status === "succeeded" ? "✓" : status === "failed" ? "!" : letter, "stage-mark");
    mark.setAttribute("aria-hidden", "true");
    const body = el("div", undefined, "stage-body");
    const header = el("div", undefined, "stage-header");
    header.append(el("h3", roleNames[name]), statusPill(status));
    body.append(header);
    const record = step?.record;
    const revision = record?.revision;
    const readCount = (step?.recalled?.length ?? 0) + (step?.predecessors?.length ?? 0);
    const subtitle = revision == null ? description :
      `${record.memory_kind} · ревизия ${revision} · прочитано: ${readCount}`;
    body.append(el("p", subtitle, "muted"));
    if (expanded && record) renderOutput(body, name, String(record.content ?? ""));
    card.append(mark, body);
    return card;
  });
  target.replaceChildren(...cards);
}

function modeTitle(run) {
  return run?.mode === "ollama" ? run.model : "Детерминированный";
}

function useRunSettings(run) {
  $("task").value = run.task;
  setScope("run", run.scope);
  $("mode").value = run.mode;
  updateMode();
  if ([...$("model").options].some((option) => option.value === run.model)) $("model").value = run.model;
}

function renderRun(run) {
  displayedRun = run;
  const fingerprint = JSON.stringify(run);
  if (fingerprint === lastRunView) return;
  lastRunView = fingerprint;
  renderStages($("workflow-stages"), run, true);
  const pill = $("run-status");
  pill.textContent = stateLabels[run?.status] ?? "Ожидание запуска";
  if (run?.status) pill.dataset.state = run.status;
  else delete pill.dataset.state;
  const reference = $("run-reference");
  reference.hidden = !run;
  reference.replaceChildren();
  if (run) {
    const id = run.workflow_run_id ?? run.id;
    reference.append(el("span", modeTitle(run)), el("code", id));
  }
  const context = $("run-context");
  const seen = new Map();
  for (const step of run?.steps ?? []) {
    for (const [label, records] of [["из памяти", step.recalled], ["от предшественника", step.predecessors]]) {
      for (const record of records ?? []) {
        const key = `${step.agent_id}:${record.id}:${record.revision}`;
        seen.set(key, [
          roleNames[step.agent_id] ?? step.agent_id,
          statusPill(null, record.memory_kind),
          record.source ?? record.scope?.agent_id ?? "—",
          String(record.revision),
          note(label, record.content),
        ]);
      }
    }
  }
  context.replaceChildren(seen.size > 0
    ? makeTable(["Получатель", "Память", "Источник", "Ревизия", "Содержимое"], seen.values(), "Прочитанные записи")
    : run && ["succeeded", "failed"].includes(run.status)
      ? "Подтверждённых чтений в этом запуске нет."
      : "Прочитанные записи появятся после выполнения этапов.");
  if (run?.error) {
    const role = roleNames[run.error.role] ?? run.error.role;
    const step = [role, run.error.stage].filter(Boolean).join(" · ");
    const prefix = step ? `${step}. ` : "";
    feedback("run-feedback", `${prefix}${run.error.message}`, true);
  } else if (run) {
    feedback("run-feedback");
  }
}

function updateMode() {
  const model = $("model");
  const ollama = $("mode").value === "ollama";
  const names = ollama ? snapshot?.ollama?.models ?? [] : [];
  const selected = model.value;
  const options = names.length > 0
    ? names.map((name) => new Option(name, name))
    : [new Option(ollama ? "Нет доступных моделей" : "Не используется", "")];
  model.replaceChildren(...options);
  model.disabled = names.length === 0;
  if (names.includes(selected)) model.value = selected;
  else if (names.includes(snapshot?.default_model)) model.value = snapshot.default_model;
  $("mode-note").textContent = !ollama
    ? "Фиксированные ответы для проверки сценария. Вызовов LLM нет."
    : names.length === 0
      ? "Локальный Ollama не предоставил список моделей. Доступен детерминированный режим."
      : "Planner и Reviewer вызывают выбранную модель. Executor считает показатели по синтетическим данным.";
  updateRunButton();
}

function updateRunButton() {
  const busy = postingRun || followingRun || ["queued", "running"].includes(snapshot?.active_run?.status);
  $("run-button").disabled = !!busy || !snapshot || snapshot.mock?.status !== "online"
    || ($("mode").value === "ollama" && !$("model").value);
}

function setService(cardId, headerId, label, status) {
  const text = serviceLabels[status] ?? "Проверяется";
  const card = $(cardId);
  card.dataset.state = status ?? "";
  card.textContent = text;
  const header = $(headerId);
  header.dataset.state = status ?? "";
  header.setAttribute("aria-label", `${label}: ${text}`);
  header.title = `${label}: ${text}`;
}

function renderDashboard(run, recent) {
  const fingerprint = JSON.stringify([run, recent]);
  if (fingerprint === lastDashboardView) return;
  lastDashboardView = fingerprint;
  $("dashboard-model").textContent = run ? modeTitle(run) : "Запусков пока нет";
  $("dashboard-run-id").textContent = run?.workflow_run_id ?? run?.id ?? "";
  renderStages($("dashboard-stages"), run, false);
  const target = $("recent-runs");
  target.replaceChildren();
  if (!recent?.length) {
    target.textContent = "Запусков пока нет.";
    return;
  }
  const rows = recent.map((entry) => {
    const button = el("button", entry.task, "text-link");
    button.type = "button";
    button.addEventListener("click", async () => {
      try {
        const chosen = await api(`/api/runs/${encodeURIComponent(entry.id)}`);
        renderRun(chosen);
        useRunSettings(chosen);
        location.hash = "workflow";
      } catch {
        button.replaceWith(el("span", `${entry.task} · запуск уже недоступен`));
      }
    });
    return [button, modeTitle(entry), statusPill(entry.status), el("code", entry.workflow_run_id ?? entry.id, "code")];
  });
  target.append(makeTable(["Задача", "Режим", "Статус", "Запуск"], rows, "Недавние запуски"));
}

async function refreshState() {
  const request = ++statusRequest;
  try {
    const next = await api("/api/state");
    if (request !== statusRequest) return;
    const firstSnapshot = !snapshot;
    const modelListChanged = JSON.stringify(snapshot?.ollama?.models) !== JSON.stringify(next.ollama?.models);
    snapshot = next;
    if (firstSnapshot) {
      const recent = next.active_run ?? next.recent_runs?.[0];
      if (recent) useRunSettings(recent);
      else {
        $("task").value = next.default_task;
        setScope("run", next.scope);
      }
      setScope("memory", recent?.scope ?? next.scope);
    }
    setService("dashboard-mock", "header-mock", "Mock API", next.mock?.status);
    setService("dashboard-ollama", "header-ollama", "Ollama", next.ollama?.status);
    $("dashboard-revision").textContent = next.mock?.revision == null ? "Ревизия недоступна" : `Ревизия ${next.mock.revision}`;
    const modelCount = next.ollama?.models?.length ?? 0;
    $("dashboard-models").textContent = `Доступно моделей: ${modelCount}`;
    if (modelListChanged) updateMode();
    const latest = next.active_run ?? await latestRun(next.recent_runs?.[0], request);
    if (request !== statusRequest) return;
    const sameRunInProgress = displayedRun?.id === latest?.id
      && ["queued", "running"].includes(displayedRun?.status);
    if (latest && !followingRun && !postingRun && (!displayedRun || sameRunInProgress)) {
      renderRun(latest);
      if (["queued", "running"].includes(latest.status)) {
        followingRun = latest.id;
        void followRun(latest.id);
      }
    }
    renderDashboard(latest, next.recent_runs);
    updateRunButton();
  } catch {
    if (request !== statusRequest) return;
    setService("dashboard-mock", "header-mock", "Mock API", "offline");
    setService("dashboard-ollama", "header-ollama", "Ollama", "offline");
    $("dashboard-revision").textContent = "Ревизия недоступна";
    $("dashboard-models").textContent = "Состояние не получено";
    $("run-button").disabled = true;
  }
}

async function latestRun(entry, request) {
  if (!entry || request !== statusRequest) return null;
  if (entry.steps) return entry;
  if (displayedRun?.id === entry.id && displayedRun.status === entry.status) return displayedRun;
  return api(`/api/runs/${encodeURIComponent(entry.id)}`).catch(() => entry);
}

async function followRun(id) {
  try {
    const run = await api(`/api/runs/${encodeURIComponent(id)}`);
    if (followingRun !== id) return;
    renderRun(run);
    renderDashboard(run, snapshot?.recent_runs);
    if (["queued", "running"].includes(run.status)) {
      setTimeout(() => followRun(id), 475);
      return;
    }
  } catch (error) {
    feedback("run-feedback", `Состояние запуска недоступно. ${error.message}`, true);
  }
  followingRun = null;
  await refreshState();
  updateRunButton();
}

$("run-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if ($("run-button").disabled) return;
  postingRun = true;
  updateRunButton();
  feedback("run-feedback", "Создаём запуск…");
  const mode = $("mode").value;
  const body = {task: $("task").value, mode, ...selectedScope("run")};
  if (mode === "ollama") body.model = $("model").value;
  try {
    const run = await api("/api/runs", body);
    followingRun = run.id;
    renderRun(run);
    void followRun(run.id);
  } catch (error) {
    feedback("run-feedback", error.message, true);
  } finally {
    postingRun = false;
    updateRunButton();
  }
});
$("mode").addEventListener("change", updateMode);
$("model").addEventListener("change", updateRunButton);
for (const name of scopeNames) $(`run-${name}`).addEventListener("input", showScope);

function recordNote(record) {
  const details = note("Открыть запись", record.content);
  details.classList.add("memory-summary");
  const meta = el("div", `ID ${record.id}`, "code");
  details.append(meta);
  if (record.tags?.length) details.append(el("div", record.tags.join(" · "), "muted"));
  const button = el("button", "Предыдущая версия", "text-link");
  button.type = "button";
  const previous = el("div", undefined, "previous-panel");
  previous.setAttribute("aria-live", "polite");
  button.addEventListener("click", async () => {
    const parameters = new URLSearchParams({
      ...record.scope, kind: record.memory_kind, item_id: record.id,
      before_revision: String(record.revision),
    });
    button.disabled = true;
    previous.textContent = "Читаем предыдущий снимок…";
    try {
      const {items} = await api(`/api/memory?${parameters}`);
      const old = items.find((value) => value.id === record.id);
      if (!old) previous.textContent = "У этой записи ещё нет предыдущей версии.";
      else previous.replaceChildren(
        el("strong", `Предыдущая ревизия ${old.revision}`),
        el("div", old.content, "record-text"),
        el("span", [old.source, old.author].filter(Boolean).join(" · "), "muted"),
      );
    } catch (error) {
      previous.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
  details.append(button, previous);
  return details;
}

async function searchMemory() {
  if (!$("memory-form").checkValidity()) return;
  const request = ++memoryRequest;
  const values = {
    ...selectedScope("memory"), agent_id: $("memory-agent").value,
    kind: memoryKind, q: $("memory-query").value.trim(), revision: $("memory-revision").value.trim(),
  };
  const parameters = new URLSearchParams(Object.entries(values).filter(([, value]) => value));
  const target = $("memory-results");
  target.textContent = "Читаем память…";
  feedback("memory-feedback");
  try {
    const {items} = await api(`/api/memory?${parameters}`);
    if (request !== memoryRequest) return;
    if (!items.length) {
      target.textContent = "В этой координате записей не найдено.";
      return;
    }
    const rows = items.map((record) => [
      recordNote(record), roleNames[record.scope?.agent_id] ?? record.scope?.agent_id, String(record.revision),
      record.source || "—", record.author || "—",
    ]);
    target.replaceChildren(makeTable(["Запись", "Агент", "Ревизия", "Источник", "Автор"], rows, "Найденные записи памяти"));
  } catch (error) {
    if (request !== memoryRequest) return;
    feedback("memory-feedback", error.message, true);
    target.textContent = "Результаты поиска недоступны.";
  }
}

function selectMemoryKind(kind) {
  memoryKind = kind;
  for (const button of document.querySelectorAll("[data-kind]")) {
    button.setAttribute("aria-pressed", String(button.dataset.kind === kind));
  }
}

for (const button of document.querySelectorAll("[data-kind]")) {
  button.addEventListener("click", () => {
    selectMemoryKind(button.dataset.kind);
    void searchMemory();
  });
}

$("memory-form").addEventListener("submit", (event) => {
  event.preventDefault();
  void searchMemory();
});

$("open-run-memory").addEventListener("click", () => {
  if (displayedRun?.scope) setScope("memory", displayedRun.scope);
  $("memory-revision").value = "";
  $("memory-query").value = "";
  $("memory-agent").value = "";
  selectMemoryKind("Working");
  if (page === "memory") void searchMemory();
  else location.hash = "memory";
});

$("semantic-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!Object.values(selectedScope("memory")).every(Boolean)) {
    feedback("semantic-feedback", "Заполните пользователя, сессию и задачу в поиске записей.", true);
    return;
  }
  const button = event.currentTarget.querySelector("button");
  button.disabled = true;
  feedback("semantic-feedback", "Сохраняем факт…");
  try {
    const record = await api("/api/semantic", {
      ...selectedScope("memory"), content: $("semantic-content").value,
    });
    feedback("semantic-feedback", `Сохранено в ревизии ${record.revision}.`);
    selectMemoryKind("Semantic");
    $("memory-agent").value = "planner";
    $("memory-query").value = "";
    $("memory-revision").value = "";
    await searchMemory();
    await refreshState();
  } catch (error) {
    feedback("semantic-feedback", error.message, true);
  } finally {
    button.disabled = false;
  }
});

function traceDetails(item) {
  const details = el("details", undefined, "row-details");
  details.append(el("summary", "Запрос и ответ"));
  if (item.request != null) {
    details.append(el("div", "Запрос"), el("pre", JSON.stringify(item.request, null, 2)));
  }
  if (item.response != null) {
    details.append(el("div", "Ответ"), el("pre", JSON.stringify(item.response, null, 2)));
  }
  if (item.error) details.append(el("div", String(item.error)));
  return details;
}

async function refreshTrace() {
  const request = ++traceRequest;
  $("refresh-trace").disabled = true;
  feedback("trace-feedback");
  const target = $("trace-results");
  try {
    const {items} = await api("/api/trace");
    if (request !== traceRequest) return;
    const rows = items.slice().reverse().map((item) => [
      item.method, el("code", item.route, "code"), item.operation ?? "—",
      statusPill(item.error || item.status >= 400 ? "failed" : item.status ? "succeeded" : "pending",
        item.status == null ? "Нет ответа" : String(item.status)),
      item.duration_ms == null ? "—" : `${formatNumber(item.duration_ms)} мс`,
      traceDetails(item),
    ]);
    target.replaceChildren(rows.length
      ? makeTable(["Метод", "Маршрут", "Операция SDK", "HTTP", "Длительность", "Данные"], rows, "HTTP-операции SDK")
      : "В журнале ещё нет операций SDK.");
  } catch (error) {
    if (request !== traceRequest) return;
    feedback("trace-feedback", error.message, true);
    target.textContent = "Журнал недоступен.";
  } finally {
    if (request === traceRequest) $("refresh-trace").disabled = false;
  }
}
$("refresh-trace").addEventListener("click", refreshTrace);

function researchSeries(series, name) {
  const card = el("article", undefined, "card research-table");
  const heading = el("div", undefined, "card-heading");
  heading.append(el("h2", series.model), el("span", `${series.episodes} эп. × ${series.repeats} повт. · ${series.runs} запусков`, "pill"));
  const rows = Object.entries(series.strategies).map(([strategy, values]) => [
    el("strong", strategy), formatPercent(values.recall), formatPercent(values.precision),
    `${values.successful_runs} / ${values.runs}`, String(values.errors),
    formatNumber(values.input_tokens), formatNumber(values.output_tokens),
    `${formatNumber(values.median_round_ms)} мс`,
  ]);
  card.append(heading, makeTable(
    ["Режим", "Полнота", "Точность", "Завершились", "Ошибки", "Входные токены", "Выходные токены", "Медиана раунда"],
    rows, name,
  ));
  return card;
}

async function showResearch() {
  if (loadedResearch) return;
  const target = $("research-results");
  try {
    const result = await api("/research/results.json");
    if (result.status !== "published") throw new Error();
    const overview = el("article", undefined, "card research-overview");
    overview.append(
      el("h2", "Разница полноты C − B"),
      el("p", `${formatNumber(result.main.difference * 100)} п.п. · 95%-й интервал [${result.main.interval95.map((n) => formatNumber(n * 100)).join(" … ")}] п.п.`, "service-value"),
      el("p", "Порог практической значимости по протоколу — +10 п.п.", "muted"),
      el("p", "A — контекст текущего запуска. B добавляет текстовую историю. C использует типизированную память SDK.", "muted"),
      el("p", `Основная модель и проверка второй модели показаны отдельно. Абляция включала ${result.ablation_runs} запусков.`, "muted"),
      el("p", "Ограничения: синтетические задачи, локальный Mock-сервер и потолок полноты в B и C. Задержки относятся к локальному стенду.", "muted"),
    );
    const link = el("a", "Методика, данные и выводы", "text-link");
    link.href = "https://github.com/gregkorneev-BMSTU/python_sdk_AI-agent/blob/main/docs/research/RESULTS.md";
    overview.append(link);
    const chartCard = el("article", undefined, "card");
    const heading = el("div", undefined, "card-heading");
    heading.append(el("h2", "Графики SDK-03B"));
    const grid = el("div", undefined, "chart-grid");
    for (const [name, title] of charts) {
      const figure = el("figure", undefined, "chart");
      const image = el("img");
      image.src = `/research/${name}.png`;
      image.alt = title;
      figure.append(image, el("figcaption", title));
      grid.append(figure);
    }
    chartCard.append(heading, grid);
    target.replaceChildren(overview, researchSeries(result.main, "Основная серия"), researchSeries(result.secondary, "Вторая модель"), chartCard);
    loadedResearch = true;
  } catch {
    target.replaceChildren(el("div", "Опубликованные результаты исследования недоступны в этой установке.", "card empty-content"));
  }
}

function choosePage() {
  const hash = location.hash.slice(1);
  if (hash === "main") return;
  page = Object.hasOwn(pages, hash) ? hash : "workflow";
  for (const [id, title] of Object.entries(pages)) {
    $(id).hidden = id !== page;
    const link = document.querySelector(`[data-page="${id}"]`);
    if (id === page) {
      link.setAttribute("aria-current", "page");
      $("current-page").textContent = title;
    } else link.removeAttribute("aria-current");
  }
  if (page === "research") void showResearch();
  if (page === "inspector") void refreshTrace();
  if (page === "memory" && snapshot) void searchMemory();
  window.scrollTo(0, 0);
}

function applyTheme(theme) {
  const dark = theme === "dark";
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  const button = $("theme-toggle");
  button.textContent = dark ? "☀" : "☾";
  button.setAttribute("aria-label", dark ? "Включить светлую тему" : "Включить тёмную тему");
}

$("theme-toggle").addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  applyTheme(next);
  try { localStorage.setItem("metagraph-demo-theme", next); } catch { /* Optional preference. */ }
});

try { applyTheme(localStorage.getItem("metagraph-demo-theme")); } catch { applyTheme("light"); }
window.addEventListener("hashchange", choosePage);
renderRun(null);
renderDashboard(null, []);
updateRunButton();
choosePage();
void refreshState().then(() => { if (page === "memory" && snapshot) void searchMemory(); });
setInterval(refreshState, 5000);
