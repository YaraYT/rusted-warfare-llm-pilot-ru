const $ = id => document.getElementById(id);
const roles = ["commander", "land", "build", "air", "navy"];
const labels = {
  commander: "Главнокомандующий", land: "Сухопутные войска",
  build: "Строительство", air: "Авиация", navy: "Флот"
};
let currentRoles = [], lastControllerError = null, saveInProgress = false, lastConfigSnapshot = null, currentMultiplayer = false, controllerRunning = false, lastMapKey = null, activeMap = null;

function event(message, kind = "") {
  const node = document.createElement("div");
  node.className = `event ${kind}`;
  node.textContent = `${new Date().toLocaleTimeString()} · ${message}`;
  $("event-list").prepend(node);
  while ($("event-list").children.length > 8) $("event-list").lastChild.remove();
}
function options(select, values, selected) {
  select.replaceChildren();
  for (const [value, label] of values) {
    const option = document.createElement("option");
    option.value = value; option.textContent = label; select.append(option);
  }
  select.value = values.some(([value]) => value === selected) ? selected : values[0][0];
}
const effortOptions = [["none", "Не передавать"], ["low", "low"], ["medium", "medium"], ["high", "high"], ["max", "max"]];
const modelOptions = [
  ["gpt-4.1-mini", "GPT-4.1 mini"], ["gpt-4.1", "GPT-4.1"],
  ["gpt-4o-mini", "GPT-4o mini"], ["Qwen/Qwen3.5-27B", "Qwen 3.5 27B"],
  ["custom", "Своя модель"]
];
function modelField(prefix, value = {}) {
  const wrap = document.createElement("div"); wrap.className = "form-grid";
  const url = document.createElement("input"); url.id = `${prefix}-url`; url.value = value.base_url || "https://api.openai.com/v1"; url.placeholder = "https://api.example.com/v1";
  const model = document.createElement("input"); model.id = `${prefix}-model`; model.value = value.model || "gpt-4.1-mini"; model.placeholder = "Техническое имя модели";
  const preset = document.createElement("select"); preset.id = `${prefix}-preset`; options(preset, modelOptions, model.value);
  preset.addEventListener("change", () => { if (preset.value !== "custom") model.value = preset.value; else { model.value = ""; model.focus(); } });
  const key = document.createElement("input"); key.id = `${prefix}-key`; key.type = "password"; key.autocomplete = "new-password"; key.placeholder = value.key_configured ? "Ключ сохранён (пусто — оставить прежний)" : "API-ключ";
  const effort = document.createElement("select"); effort.id = `${prefix}-effort`; options(effort, effortOptions, value.effort || "none");
  const fallbacks = document.createElement("textarea"); fallbacks.id = `${prefix}-fallbacks`; fallbacks.rows = 3;
  fallbacks.value = Array.isArray(value.fallback_models) ? value.fallback_models.join("\n") : "";
  fallbacks.placeholder = "provider/model-fallback-1\nprovider/model-fallback-2";
  function field(label, control, hint = "") {
    const box = document.createElement("label");
    box.append(document.createTextNode(label), control);
    if (hint) { const small = document.createElement("small"); small.textContent = hint; box.append(small); }
    return box;
  }
  wrap.append(
    field("Base URL", url), field("Модель", model), field("Выбор модели", preset),
    field("API-ключ", key), field("Reasoning effort", effort),
    field("Резервные модели (по одной на строку)", fallbacks, "Используется тот же API-ключ и Base URL. До 8 резервных моделей."),
  );
  return wrap;
}
function compatibilityControl(role, modes, prefix) {
  const label = document.createElement("label"); label.className = "compatibility-toggle";
  const input = document.createElement("input"); input.type = "checkbox";
  input.id = `${prefix}-compat-${role}`; input.checked = modes?.[role] !== false;
  const text = document.createElement("span"); text.textContent = "Режим совместимости: JSON вместо tool calls";
  const hint = document.createElement("small"); hint.textContent = "Включайте, если модель или шлюз не поддерживает вызов инструментов. Выключенный режим требует поддержки tool calling.";
  const copy = document.createElement("span"); copy.append(text, hint); label.append(input, copy); return label;
}
function renderRoleModels(config = {}, modes = {}) {
  const host = $("individual-config"); host.replaceChildren();
  for (const role of roles) {
    const card = document.createElement("div"); card.className = "role-model-card";
    const heading = document.createElement("h3"); heading.textContent = labels[role];
    const probeActions = document.createElement("div"); probeActions.className = "api-probe-actions";
    const probeButton = document.createElement("button"); probeButton.type = "button"; probeButton.className = "secondary";
    probeButton.id = `test-role-${role}`; probeButton.textContent = "Проверить API этой роли";
    const probeResult = document.createElement("div"); probeResult.className = "api-probe-result";
    probeResult.id = `role-api-result-${role}`; probeResult.hidden = true;
    probeResult.setAttribute("role", "status"); probeResult.setAttribute("aria-live", "polite");
    probeButton.addEventListener("click", () => {
      const payload = currentModelPayload();
      payload.role = role;
      runApiTest(probeButton, probeResult, "/api/test-role", payload);
    });
    probeActions.append(probeButton, probeResult);
    card.append(
      heading,
      modelField(`role-${role}`, {...(config[role] || {}), key_configured: config.role_keys_configured?.[role]}),
      compatibilityControl(role, modes, "individual"),
      probeActions,
    );
    host.append(card);
  }
}
function renderSharedCompatibility(modes = {}) {
  const host = $("shared-compatibility"); if (!host) return; host.replaceChildren();
  for (const role of roles) {
    const item = document.createElement("div"); item.className = "compatibility-item";
    const heading = document.createElement("b"); heading.textContent = labels[role];
    item.append(heading, compatibilityControl(role, modes, "shared")); host.append(item);
  }
}
function readCompatibilityModes(mode = selectedMode()) {
  const prefix = mode === "shared" ? "shared" : "individual";
  return Object.fromEntries(roles.map(role => [role, $(`${prefix}-compat-${role}`)?.checked !== false]));
}
function renderRoles(selected) {
  currentRoles = selected || []; $("roles").replaceChildren();
  for (const role of roles) {
    const row = document.createElement("label"); row.className = "role";
    const input = document.createElement("input"); input.type = "checkbox"; input.value = role; input.checked = currentRoles.includes(role);
    const span = document.createElement("span"); span.textContent = labels[role]; row.append(input, span); $("roles").append(row);
  }
}
function selectedRoles() { return [...$("roles").querySelectorAll("input:checked")].map(input => input.value); }
function selectedMode() { return document.querySelector('input[name="model-mode"]:checked')?.value || "shared"; }
function setMode(mode) {
  const radio = document.querySelector(`input[name="model-mode"][value="${mode}"]`); if (radio) radio.checked = true;
  $("shared-config").hidden = mode !== "shared"; $("individual-config").hidden = mode !== "individual";
}
function setModel(prefix, value = {}) {
  for (const [suffix, content] of [["url", value.base_url], ["model", value.model], ["effort", value.effort]]) {
    const node = $(`${prefix}-${suffix}`); if (node && content !== undefined) node.value = content;
  }
  const fallbacks = $(`${prefix}-fallbacks`);
  if (fallbacks && Array.isArray(value.fallback_models)) fallbacks.value = value.fallback_models.join("\n");
  const preset = $(`${prefix}-preset`); if (preset && value.model) preset.value = modelOptions.some(([id]) => id === value.model) ? value.model : "custom";
}
function renderConfig(config) {
  renderRoles(config.roles);
  options($("shared-preset"), modelOptions, config.shared_model || "custom");
  options($("fast-preset"), modelOptions, config.fast_model || "custom");
  $("shared-preset").onchange = () => { if ($("shared-preset").value !== "custom") $("shared-model").value = $("shared-preset").value; };
  $("fast-preset").onchange = () => { if ($("fast-preset").value !== "custom") $("fast-model").value = $("fast-preset").value; };
  setMode(config.model_mode || "individual");
  for (const id of ["shared-api-result", "fast-api-result"]) {
    const result = $(id);
    result.hidden = true;
    result.textContent = "";
    result.className = "api-probe-result";
  }
  renderRoleModels(config.models || {}, config.compatibility_modes || {});
  renderSharedCompatibility(config.compatibility_modes || {});
  setModel("shared", {base_url: config.shared_base_url, model: config.shared_model, effort: config.shared_effort, fallback_models: config.shared_fallback_models || []});
  setModel("fast", {base_url: config.fast_base_url, model: config.fast_model, fallback_models: config.fast_fallback_models || []});
  $("shared-key-state").textContent = config.model_mode === "shared" && config.role_keys_configured?.commander ? "API-ключ сохранён" : "Ключ не отображается и не передаётся обратно";
  $("fast-key-state").textContent = config.fast_key_configured ? "API-ключ быстрого слоя сохранён" : "Ключ не задан";
  const t = config.throttle || {};
  const p = config.parallelism || {};
  $("parallelism-enabled").checked = !!p.enabled; $("parallelism-max").value = p.max_requests ?? 1;
  $("delay-enabled").checked = !!t.delay_enabled; $("delay-seconds").value = t.delay_seconds ?? 0;
  $("rate-limit-enabled").checked = !!t.rate_limit_enabled; $("requests-per-minute").value = t.requests_per_minute ?? 60;
  currentMultiplayer = !!config.allow_multiplayer;
  $("multiplayer-toggle").checked = currentMultiplayer;
  $("multiplayer-tag").textContent = currentMultiplayer ? "ВКЛЮЧЕНО" : "ВЫКЛЮЧЕНО";
  $("multiplayer-tag").classList.toggle("enabled", currentMultiplayer);
  $("multiplayer-toggle").disabled = controllerRunning;
  renderModels(config);
}
function renderModels(config) {
  const host = $("models"); if (!host) return; host.replaceChildren();
  const items = Object.entries(config.models || {}).filter(([key]) => roles.includes(key));
  for (const [role, model] of items) {
    const card = document.createElement("div"); card.className = "model";
    const name = document.createElement("b"); name.textContent = labels[role];
    const code = document.createElement("code"); code.textContent = model.model || "не задано";
    const small = document.createElement("small"); small.textContent = `${model.effort || ""} · ${config.compatibility_modes?.[role] === false ? "tool calling" : "JSON-совместимость"}`;
    const rotation = document.createElement("small");
    rotation.textContent = (model.fallback_models || []).length ? `Резерв: ${(model.fallback_models || []).join(" → ")}` : "Резервные модели не заданы";
    card.append(name, code, small, rotation); host.append(card);
  }
  const fast = document.createElement("div"); fast.className = "model";
  const title = document.createElement("b"); title.textContent = "Быстрый слой";
  const code = document.createElement("code"); code.textContent = config.fast_model || "не задано";
  const fastRotation = document.createElement("small");
  fastRotation.textContent = (config.fast_fallback_models || []).length ? `Резерв: ${config.fast_fallback_models.join(" → ")}` : "Резервные модели не заданы";
  fast.append(title, code, fastRotation); host.append(fast);
}
function renderDiagnostics(controller, config, runtime) {
  const host = $("diagnostics"); if (!host) return; host.replaceChildren();
  const summary = runtime?.available ? runtime.summary : null;
  const startedSeats = summary ? Object.values(summary.seats || {}).filter(item => item.started).length : 0;
  const totalSeats = summary ? Object.keys(summary.seats || {}).length : 0;
  const rows = [
    ["Веб-панель", true, "HTTP-сервер отвечает"],
    ["Конфигурация", !!config.models, "config.toml загружен"],
    ["Контроллер", !!controller.running, controller.running ? `PID ${controller.pid}` : "Остановлен"],
    ["Рукопожатие Java-агента", !!summary?.game_connected, summary?.game_connected ? "NDJSON hello принят" : controller.running ? "Ожидание соединения и рукопожатия" : "Контроллер не запущен"],
    ["Игровой поток", !!summary?.game_agent_health?.responsive && !summary?.game_agent_health?.last_callback_error,
      summary?.game_agent_health ? `${summary.game_agent_health.responsive ? `callback активен · tick ${summary.game_agent_health.tick} · ${summary.game_agent_health.age_s} с назад` : `нет heartbeat ${summary.game_agent_health.age_s} с`}${summary.game_agent_health.last_callback_error ? ` · последняя ошибка ${summary.game_agent_health.last_callback_error_stage || "callback"}: ${summary.game_agent_health.last_callback_error}` : ""}` : "Ожидание heartbeat игрового потока"],
    ["Игровой матч", !!summary?.match_id, summary?.match_id ? `${summary.match_id} · ${summary.game_s ?? "—"} с` : "Ожидание матча и снимка"],
    ["Карта и наблюдения", !!summary?.map, summary?.map ? `${summary.map.width} × ${summary.map.height} · seq ${summary.base_seq}` : "Полный снимок пока не получен"],
    ["Роли моделей", !!summary && startedSeats === totalSeats && totalSeats > 0, summary ? `Запущено ролей: ${startedSeats}/${totalSeats}` : "Runtime недоступен"],
    ["Мультиплеер", typeof summary?.multiplayer_allowed === "boolean", summary?.multiplayer_allowed === true ? "Разрешён агентом при запуске" : summary?.multiplayer_allowed === false ? "Запрещён агентом при запуске" : "Состояние не подтверждено"]
  ];
  for (const [name, good, detail] of rows) {
    const row = document.createElement("div"); row.className = "diagnostic";
    const lamp = document.createElement("i"); lamp.className = good ? "good" : "bad";
    const title = document.createElement("b"); title.textContent = name;
    const text = document.createElement("span"); text.textContent = detail;
    row.append(lamp, title, text); host.append(row);
  }
}
function fitMapCanvas() {
  if (!activeMap) return;
  const canvas = $("match-map"), viewport = $("map-viewport");
  const style = window.getComputedStyle(viewport);
  const availableWidth = Math.max(1, viewport.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight));
  const availableHeight = Math.max(1, viewport.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom));
  const scale = Math.min(availableWidth / activeMap.width, availableHeight / activeMap.height);
  canvas.style.width = `${Math.max(1, Math.floor(activeMap.width * scale))}px`;
  canvas.style.height = `${Math.max(1, Math.floor(activeMap.height * scale))}px`;
}

function renderMap(map) {
  const canvas = $("match-map"), empty = $("map-empty");
  if (!map || !Array.isArray(map.rows) || map.rows.length !== map.height) {
    canvas.hidden = true; empty.hidden = false; activeMap = null; lastMapKey = null;
    $("match-tag").textContent = "НЕТ КАРТЫ"; $("map-info").textContent = "Карта не получена";
    $("map-coordinate").textContent = "Координаты: —";
    return;
  }
  const key = `${map.match_id}:${map.map_version}:${map.seq}`;
  activeMap = map;
  $("match-tag").textContent = `МАТЧ · ${map.game_s} С`;
  $("map-info").textContent = `${map.width} × ${map.height} · ${map.path || "карта"} · версия ${map.map_version} · снимок ${map.seq}`;
  empty.hidden = true; canvas.hidden = false;
  fitMapCanvas();
  if (key === lastMapKey) return;
  lastMapKey = key;
  canvas.width = map.width; canvas.height = map.height;
  canvas.style.aspectRatio = `${map.width} / ${map.height}`;
  fitMapCanvas();
  const ctx = canvas.getContext("2d", {alpha: false});
  if (!ctx) return;
  ctx.imageSmoothingEnabled = false;
  const palette = {
    ".": [54, 91, 69], "~": [36, 78, 104], "=": [155, 128, 84],
    "L": [113, 60, 53], "^": [89, 99, 106], "#": [52, 59, 67],
    " ": [16, 24, 32]
  };
  const terrain = ctx.createImageData(map.width, map.height);
  for (let y = 0; y < map.height; y++) {
    const row = map.rows[y];
    for (let x = 0; x < map.width; x++) {
      const rgb = palette[row[x]] || [38, 52, 61];
      const offset = (y * map.width + x) * 4;
      terrain.data[offset] = rgb[0]; terrain.data[offset + 1] = rgb[1];
      terrain.data[offset + 2] = rgb[2]; terrain.data[offset + 3] = 255;
    }
  }
  ctx.putImageData(terrain, 0, 0);
  for (const [x, y] of map.resources || []) {
    ctx.fillStyle = "#f2c65d"; ctx.beginPath(); ctx.arc(x + .5, y + .5, .34, 0, Math.PI * 2); ctx.fill();
  }
  const ownColors = {land: "#70d6a5", build: "#e2c47a", air: "#8cc8ef", navy: "#78b6d2", unknown: "#c2cbd2"};
  function drawUnits(units, enemy, ally = false) {
    for (const unit of units || []) {
      const x = unit.x + .5, y = unit.y + .5;
      ctx.fillStyle = enemy ? "#ef6868" : ally ? "#63c5df" : (ownColors[unit.domain] || "#c2cbd2");
      if (unit.building) ctx.fillRect(x - .38, y - .38, .76, .76);
      else { ctx.beginPath(); ctx.arc(x, y, .38, 0, Math.PI * 2); ctx.fill(); }
      if (enemy) { ctx.strokeStyle = "#451f25"; ctx.lineWidth = .12; ctx.stroke(); }
    }
  }
  drawUnits(map.enemies, true); drawUnits(map.allies, false, true); drawUnits(map.own, false);
}
window.addEventListener("resize", fitMapCanvas);

function mapPointer(event) {
  if (!activeMap) return;
  const rect = $("match-map").getBoundingClientRect();
  const x = Math.floor((event.clientX - rect.left) / rect.width * activeMap.width);
  const y = Math.floor((event.clientY - rect.top) / rect.height * activeMap.height);
  if (x >= 0 && y >= 0 && x < activeMap.width && y < activeMap.height)
    $("map-coordinate").textContent = `Координаты: ${x}, ${y} · ${activeMap.rows[y][x]}`;
}

function renderRuntime(runtime) {
  const host = $("agent-state");
  const toggle = $("map-image-toggle");
  if (!controllerRunning) {
    renderControlCenter(null);
    renderMap(null);
    host.className = "agent-state";
    host.textContent = "Игровой агент: не запущен. Нажмите «Запустить игру и ИИ-агента».";
    toggle.disabled = true;
    $("map-image-state").textContent = "Доступно после запуска контроллера и подключения игрового runtime.";
    $("control-target").textContent = "Цель управления: пока не определена — игровой снимок отсутствует.";
    return;
  }
  if (!runtime?.available || !runtime.summary) {
    renderControlCenter(null);
    renderMap(null);
    host.className = "agent-state warn";
    host.textContent = "Игровой агент: запуск или подключение. Ожидаем рукопожатия и первого игрового снимка…";
    toggle.disabled = true;
    $("map-image-state").textContent = "Runtime ещё не доступен; настройка не применена.";
    $("control-target").textContent = "Цель управления: ожидается игровой снимок.";
    return;
  }
  const summary = runtime.summary;
  renderControlCenter(summary);
  renderMap(summary.map);
  toggle.disabled = false;
  toggle.checked = summary.map_image_enabled === true;
  $("map-image-state").textContent = toggle.checked
    ? "Включено: следующие запросы совместимых стратегических ролей будут содержать PNG текущей карты. Уже выполняющиеся запросы не меняются."
    : "Выключено: модели получают текстовые и структурированные наблюдения без изображения.";
  const target = summary.control_target || {};
  $("control-target").replaceChildren();
  const targetTitle = document.createElement("b");
  const targetNote = document.createElement("small");
  const roleNames = {host: "хост матча", client: "подключённый игрок", local_player: "локальный игрок этого экземпляра", server: "выделенный сервер", singleplayer: "локальная игра"};
  if (target.status === "blocked") {
    targetTitle.textContent = "Управление приостановлено: локальный игрок не подтверждён";
    targetNote.textContent = target.reason || "Снимки и приказы заблокированы для защиты от управления чужой армией.";
  } else if (target.status === "waiting") {
    targetTitle.textContent = "Ожидается подтверждение локального игрока";
    targetNote.textContent = target.reason || "До подтверждения локальной стороны игровой снимок и приказы не используются.";
  } else if (target.current_team_id !== null && target.current_team_id !== undefined) {
    const role = roleNames[target.role] || "игровой процесс";
    targetTitle.textContent = `ИИ привязан к локальному игроку (${role}), сторона #${target.current_team_id}`;
    targetNote.textContent = target.reason || "В команды ИИ попадают только собственные юниты; союзники и обнаруженные противники остаются отдельными наблюдениями.";
  } else {
    targetTitle.textContent = "ИИ привязан к локальному игроку этого экземпляра игры";
    targetNote.textContent = target.reason || "Ожидается первый игровой снимок.";
  }
  const identityIds = [
    target.game_local_player_id !== null && target.game_local_player_id !== undefined ? `engine.bs #${target.game_local_player_id}` : null,
    target.network_local_player_id !== null && target.network_local_player_id !== undefined ? `network local #${target.network_local_player_id}` : null,
    target.bound_player_id !== null && target.bound_player_id !== undefined ? `закреплён #${target.bound_player_id}` : null,
  ].filter(Boolean);
  if (identityIds.length) targetNote.textContent += ` Идентификаторы: ${identityIds.join(" · ")}.`;
  if (target.identity_matches === false) targetNote.textContent += " Ссылки на локального игрока не совпадают.";
  const health = summary.game_agent_health;
  if (health && !health.responsive) targetNote.textContent += ` Игровой callback не отвечал ${health.age_s} с.`;
  $("control-target").append(targetTitle, targetNote);
  const seats = Object.entries(summary.seats || {}).map(([role, status]) => {
    const output = summary.model_outputs?.[role] || {};
    const mode = output.output_mode === "tool_calls" ? "tool calls" : "JSON-совместимость";
    const detail = output.output_error ? "неверный формат ответа" : output.written_files?.length ? `создано файлов: ${output.written_files.length} (${mode})` : status.last_error ? "ошибка API" : status.in_flight ? "запрос к модели" : status.started ? `готова (${mode})` : "ожидание";
    return `${labels[role] || role}: ${detail}`;
  }).join(" · ");
  let state = "агент подключён";
  let tone = "good";
  if (!summary.game_connected) { state = "нет связи с игрой"; tone = "warn"; }
  else if (!summary.match_id) { state = "игра подключена, ожидается начало матча"; tone = "warn"; }
  else if (summary.menu_background) { state = "открыто меню игры, ожидается матч"; tone = "warn"; }
  else if (!summary.map) { state = "матч обнаружен, ожидается карта/снимок"; tone = "warn"; }
  const inactive = Object.entries(summary.inactive_roles || {}).map(([role, reason]) => `${labels[role] || role}: пропуск (${reason})`).join(" · ");
  const parallel = summary.parallelism?.enabled ? `Параллельность ${summary.parallelism.occupied}/${summary.parallelism.limit}` : "Параллельность без ограничения";
  const details = [summary.match_id ? `Матч ${summary.match_id}` : "Матч ещё не начат", summary.game_s != null ? `Игровое время ${summary.game_s} с` : "Нет игрового снимка", parallel, seats, inactive].filter(Boolean).join(" · ");
  host.className = `agent-state ${tone}`;
  host.textContent = `Игровой агент: ${state}. ${details}`;
}
function renderControlCenter(summary) {
  const enabled = summary && typeof summary.ai_enabled === "boolean" ? summary.ai_enabled : null;
  lastAiEnabled = enabled;
  const running = !!(controllerRunning && summary);
  const state = $("ai-state");
  const toggle = $("ai-toggle");
  const restart = $("ai-restart");
  const message = $("ai-control-message");
  toggle.disabled = !running;
  restart.disabled = !running;
  if (enabled === null) {
    state.textContent = controllerRunning ? "Ожидание runtime" : "Runtime не подключён";
    state.className = "state-pill";
    toggle.textContent = "Приостановить ИИ";
    message.textContent = controllerRunning
      ? "Контроллер запущен, но игровой runtime ещё не подключился."
      : "Запустите контроллер и дождитесь подключения игрового runtime.";
  } else {
    state.textContent = enabled ? "ИИ АКТИВЕН" : "ИИ ПРИОСТАНОВЛЕН";
    state.className = `state-pill ${enabled ? "is-active" : "is-paused"}`;
    toggle.textContent = enabled ? "Приостановить ИИ" : "Включить ИИ";
    message.textContent = enabled
      ? "ИИ принимает решения. Отключение остановит новые запросы и новые приказы, не закрывая игру."
      : "ИИ приостановлен. Игра и агент продолжают работать; уже отправленные запросы будут отброшены по завершении.";
  }

  const rotationHost = $("rotation-health");
  const tag = $("rotation-status-tag");
  rotationHost.replaceChildren();
  const rotation = summary?.model_rotation || {};
  const entries = Object.entries(rotation);
  tag.textContent = entries.length ? "RUNTIME ПОДКЛЮЧЁН" : "НЕТ ДАННЫХ";
  if (!entries.length) {
    const empty = document.createElement("div"); empty.className = "rotation-empty";
    empty.textContent = "Нет данных о ротации. У моделей без резервных кандидатов отображается только основная модель.";
    rotationHost.append(empty);
    return;
  }
  const roleTitle = {...labels, fast: "Быстрый слой"};
  for (const [role, state] of entries) {
    const card = document.createElement("article"); card.className = "rotation-card";
    const heading = document.createElement("b"); heading.textContent = roleTitle[role] || role;
    const preferred = document.createElement("small"); preferred.textContent = `Следующая предпочтительная: ${state.preferred || state.primary || "—"}`;
    card.append(heading, preferred);
    const list = document.createElement("div"); list.className = "rotation-models";
    for (const model of state.models || []) {
      const row = document.createElement("div"); row.className = "rotation-model";
      const dot = document.createElement("i"); dot.className = model.available ? "good" : "bad";
      const name = document.createElement("code"); name.textContent = model.model;
      const status = document.createElement("small");
      status.textContent = model.available ? "доступна" : `повтор через ${model.retry_in_s ?? "—"} с`;
      row.append(dot, name, status);
      if (model.last_error) row.title = model.last_error;
      list.append(row);
    }
    card.append(list); rotationHost.append(card);
  }
}

function renderModelEvents(events, stats = {}) {
  const host = $("model-events");
  if (!host) return;
  const safeEvents = Array.isArray(events) ? events : [];
  const sent = Number(stats.sent_attempts || 0), failed = Number(stats.failed_requests || 0);
  const answered = Number(stats.received_responses || 0);
  $("model-event-count").textContent = `СБОИ ЗАПРОСОВ: ${failed}`;
  $("model-event-count").classList.toggle("error", failed > 0);
  const summary = $("model-event-summary");
  const failedByModel = Object.entries(stats.failures_by_model || {}).filter(([, count]) => Number(count) > 0).slice(0, 5);
  const breakdown = failedByModel.length ? ` · По моделям: ${failedByModel.map(([model, count]) => `${model} — ${count}`).join(", ")}` : "";
  if (summary) summary.textContent = `Отправлено запросов: ${sent} · Получено ответов: ${answered} · Неуспешных запросов: ${failed} (по последним ${Number(stats.window_events || safeEvents.length)} событиям)${breakdown}`;
  host.replaceChildren();
  if (!safeEvents.length) {
    const empty = document.createElement("div"); empty.className = "event";
    empty.textContent = "События появятся после первого запроса к модели."; host.append(empty); return;
  }
  for (const item of [...safeEvents].reverse()) {
    const card = document.createElement("article"); card.className = "model-event";
    const head = document.createElement("div"); head.className = "model-event-head";
    const name = document.createElement("b");
    const phaseLabels = {
      request_started: "ПОДГОТОВКА ЗАПРОСА",
      request_sent: "ОТПРАВЛЕНО МОДЕЛИ",
      request_failed: "ОШИБКА ЗАПРОСА",
      response_received: "ОТВЕТ МОДЕЛИ",
      response_invalid: "НЕКОРРЕКТНЫЙ ОТВЕТ",
      tool_result: "РЕЗУЛЬТАТ ИНСТРУМЕНТА",
      call_completed: "ВЫЗОВ ЗАВЕРШЁН",
    };
    const eventTitle = item.phase === "game_action"
      ? `Игровое исполнение · ${labels[item.role] || item.role || "Система"} · ${item.event_kind || "событие"}`
      : `${labels[item.role] || item.role || "Система"} · ${item.model || "—"} · ${phaseLabels[item.phase] || item.phase || "событие"}`;
    name.textContent = eventTitle;
    const time = document.createElement("small");
    time.textContent = item.timestamp ? new Date(item.timestamp).toLocaleString() : "—";
    head.append(name, time); card.append(head);
    const meta = document.createElement("div"); meta.className = "event-meta";
    const metaParts = [];
    if (item.call_id) metaParts.push(`вызов ${String(item.call_id).slice(0, 10)}`);
    if (item.request_round) metaParts.push(`этап ${item.request_round}`);
    if (item.attempt) metaParts.push(`попытка ${item.attempt}`);
    if (item.latency_ms !== undefined) metaParts.push(`${item.latency_ms} мс`);
    if (item.usage?.total_tokens !== undefined) metaParts.push(`${item.usage.total_tokens} токенов`);
    if (item.image?.image_width) metaParts.push(`карта ${item.image.image_width}×${item.image.image_height}, seq ${item.image.seq}`);
    if (item.match_id) metaParts.push(`матч ${item.match_id}`);
    if (item.seq !== undefined) metaParts.push(`снимок ${item.seq}`);
    if (item.game_s !== undefined) metaParts.push(`игровое время ${item.game_s} с`);
    if (item.task_id) metaParts.push(`задача ${item.task_id}`);
    if (item.state && item.phase === "game_action") metaParts.push(`статус ${item.state}`);
    if (item.error || item.reason) metaParts.push(item.error || item.reason);
    meta.textContent = metaParts.join(" · "); card.append(meta);
    let body = null;
    if (item.phase === "request_sent" && Array.isArray(item.messages)) {
      body = `Фактически отправленные сообщения:\n${JSON.stringify(item.messages, null, 2)}`;
      if (item.messages.some(message => message?.truncated)) body += "\n\nВНИМАНИЕ: текст одного или нескольких сообщений ограничен первыми 8 000 символами.";
      if (item.image) body += "\n\nК запросу также приложено изображение карты (сам Base64 не сохраняется).";
      if (Array.isArray(item.tools) && item.tools.length) body += `\n\nСхема инструментов, переданная провайдеру:\n${JSON.stringify(item.tools, null, 2)}`;
      if (item.tool_choice) body += `\n\nВыбор инструмента: ${JSON.stringify(item.tool_choice)}`;
    } else if (item.phase === "response_received") {
      body = `Ответ модели:\n${item.text || "[без текстовой части ответа]"}`;
      if (item.text_truncated) body += `\n\nВНИМАНИЕ: текст ответа ограничен первыми 8 000 символами (полная длина: ${Number(item.text_chars || 0)} символов).`;
      if (Array.isArray(item.tool_calls) && item.tool_calls.length) body += `\n\nВызовы инструментов, возвращённые моделью:\n${JSON.stringify(item.tool_calls, null, 2)}`;
    } else if (item.text) body = item.text;
    else if (item.messages) body = JSON.stringify(item.messages, null, 2);
    else if (item.tool_calls) body = JSON.stringify(item.tool_calls, null, 2);
    else if (item.result) body = JSON.stringify(item.result, null, 2);
    else if (item.reasoning_summary) body = `Объяснение провайдера:
${item.reasoning_summary}`;
    else if (item.phase === "response_received" && !item.reasoning_summary_available) body = "Провайдер не предоставил отдельное поле с объяснением рассуждений.";
    if (item.phase === "game_action" && item.detail && Object.keys(item.detail).length) {
      body = `${body || ""}${body ? "\n\n" : ""}Детали квитанции/исполнения:\n${JSON.stringify(item.detail, null, 2)}`;
    }
    if (body) {
      const pre = document.createElement("pre"); pre.textContent = String(body); card.append(pre);
    }
    if (item.reasoning_summary_available && item.reasoning_summary) {
      const details = document.createElement("details");
      const summary = document.createElement("summary"); summary.textContent = "Публичное объяснение провайдера";
      const pre = document.createElement("pre"); pre.textContent = item.reasoning_summary;
      details.append(summary, pre); card.append(details);
    }
    host.append(card);
  }
}
function activateTab(tab) {
  document.querySelectorAll("[data-tab-panel]").forEach(panel => { panel.hidden = panel.dataset.tabPanel !== tab; });
  document.querySelectorAll(".view-tab").forEach(button => {
    const active = button.dataset.tab === tab;
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", active ? "true" : "false");
  });
  // The map can arrive while its tab is display:none. Recalculate only after
  // the overview panel has been laid out, otherwise the canvas may stay 1×1.
  if (tab === "overview") requestAnimationFrame(fitMapCanvas);
}
async function refresh() {
  try {
    const response = await fetch("/api/status", {cache: "no-store"});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json(), c = data.controller;
    $("lamp").classList.toggle("on", c.running);
    $("state").textContent = c.running ? "Контроллер работает" : "Контроллер остановлен";
    $("controller-metric").textContent = c.running ? "Работает" : "Остановлен";
    $("pid-metric").textContent = c.pid ?? "—";
    $("started-metric").textContent = c.started_at ? new Date(c.started_at).toLocaleTimeString() : "—";
    controllerRunning = !!c.running;
    $("start").disabled = c.running; $("stop").disabled = !c.running;
    $("multiplayer-toggle").disabled = c.running;
    if (c.running) $("multiplayer-toggle").title = "Остановите контроллер, чтобы изменить режим мультиплеера";
    if (!saveInProgress && JSON.stringify(currentRoles) !== JSON.stringify(data.config.roles)) renderRoles(data.config.roles);
    const configSnapshot = JSON.stringify(data.config);
    if (!saveInProgress && configSnapshot !== lastConfigSnapshot) { renderConfig(data.config); lastConfigSnapshot = configSnapshot; }
    let runtimeData = null;
    try {
      const runtimeResponse = await fetch("/api/runtime", {cache: "no-store"});
      if (runtimeResponse.ok) { runtimeData = await runtimeResponse.json(); renderRuntime(runtimeData); }
      else renderRuntime(null);
    } catch (_) { renderRuntime(null); }
    renderDiagnostics(c, data.config, runtimeData);
    try {
      const eventsResponse = await fetch("/api/model-events", {cache: "no-store"});
      if (eventsResponse.ok) { const eventData = await eventsResponse.json(); renderModelEvents(eventData.events || [], eventData.stats || {}); }
      else renderModelEvents([]);
    } catch (_) { renderModelEvents([]); }
    try {
      const logResponse = await fetch("/api/logs", {cache: "no-store"});
      if (logResponse.ok) { const logData = await logResponse.json(); $("controller-log").textContent = logData.lines || "Журнал пока пуст."; }
    } catch (_) { /* Log tail is optional; the main status remains usable. */ }
    if (c.last_error && c.last_error !== lastControllerError) { event(c.last_error, "error"); lastControllerError = c.last_error; }
    else if (!c.last_error) lastControllerError = null;
  } catch (error) { $("state").textContent = "Нет связи с панелью"; $("lamp").classList.remove("on"); }
}
async function post(path, body = {}) {
  const response = await fetch(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(data.error || `HTTP ${response.status}`);
    error.status = response.status;
    throw error;
  }
  return data;
}
let lastAiEnabled = null;
$("ai-toggle").onclick = async () => {
  if (lastAiEnabled === null) return;
  const button = $("ai-toggle"); button.disabled = true;
  try {
    const result = await post("/api/runtime/ai", {enabled: !lastAiEnabled});
    lastAiEnabled = result.ai_enabled;
    event(result.message || (lastAiEnabled ? "ИИ включён" : "ИИ приостановлен"), "success");
    await refresh();
  } catch (error) { event(`Не удалось изменить состояние ИИ: ${error.message}`, "error"); }
  finally { button.disabled = false; }
};
$("ai-restart").onclick = async () => {
  const button = $("ai-restart"); button.disabled = true;
  try {
    const result = await post("/api/runtime/ai/restart", {});
    event(result.message || "Перезапуск ИИ начат; игра не перезапускается", "success");
    await refresh();
  } catch (error) { event(`Не удалось перезапустить ИИ: ${error.message}`, "error"); }
  finally { button.disabled = false; }
};
$("agent-rebuild").onclick = async () => {
  const button = $("agent-rebuild"), status = $("agent-rebuild-state");
  button.disabled = true; button.textContent = "Сборка выполняется…";
  status.className = "operation-result is-pending";
  status.textContent = "Компиляция Java-агента. Игра и запущенный матч не затрагиваются.";
  try {
    const result = await post("/api/agent/rebuild", {});
    status.className = "operation-result is-success";
    status.textContent = `${result.message || "Сборка завершена."} JAR: ${result.jar || "—"}. SHA-256: ${result.sha256 || "—"}`;
    event("Сборка игрового агента обновлена. Новая версия применится при следующем запуске игры.", "success");
  } catch (error) {
    status.className = "operation-result is-failure";
    status.textContent = `Сборка не выполнена: ${error.message}`;
    event(`Не удалось обновить сборку агента: ${error.message}`, "error");
  } finally { button.disabled = false; button.textContent = "Обновить сборку агента"; }
};

function readModel(prefix) {
  const fallbackText = $(`${prefix}-fallbacks`)?.value || "";
  const fallback_models = [...new Set(fallbackText.split(/\r?\n/).map(value => value.trim()).filter(Boolean))].filter(value => value !== $(`${prefix}-model`).value.trim());
  return {
    base_url: $(`${prefix}-url`).value.trim(),
    model: $(`${prefix}-model`).value.trim(),
    effort: $(`${prefix}-effort`)?.value || "none",
    fallback_models,
    api_key: $(`${prefix}-key`).value,
  };
}
function rotationPayload(config) {
  return {
    models: Object.fromEntries(Object.entries(config.models || {}).filter(([role]) => roles.includes(role)).map(([role, item]) => [role, {
      model: item.model || "", fallback_models: item.fallback_models || [],
    }])),
    fast: {model: config.fast_model || "", fallback_models: config.fast_fallback_models || []},
  };
}
async function applyLiveRotation(config) {
  if (!controllerRunning) return false;
  const result = await post("/api/runtime/model-rotation", rotationPayload(config));
  if (!result.applied) throw new Error(Object.values(result.errors || {}).join("; ") || "Runtime не применил списки моделей.");
  return true;
}
$("save").onclick = async () => {
  if (saveInProgress) return; saveInProgress = true; $("save").disabled = true;
  try { const result = await post("/api/config/roles", {roles: selectedRoles()}); renderRoles(result.config.roles); event("Список ролей сохранён", "success"); }
  catch (error) { event(`Не удалось сохранить роли: ${error.message}`, "error"); }
  finally { saveInProgress = false; $("save").disabled = false; }
};
$("save-models").onclick = async () => {
  const mode = selectedMode(); const payload = {model_mode: mode, fast: readModel("fast"), compatibility_modes: readCompatibilityModes(mode), throttle: {
    delay_enabled: $("delay-enabled").checked, delay_seconds: Number($("delay-seconds").value),
    rate_limit_enabled: $("rate-limit-enabled").checked, requests_per_minute: Number($("requests-per-minute").value)
  }, parallelism: {enabled: $("parallelism-enabled").checked, max_requests: Number($("parallelism-max").value)}};
  if (mode === "shared") payload.shared = readModel("shared");
  else payload.models = Object.fromEntries(roles.map(role => [role, readModel(`role-${role}`)]));
  const button = $("save-models"); button.disabled = true;
  try {
    const result = await post("/api/config", payload);
    renderConfig(result.config); lastConfigSnapshot = JSON.stringify(result.config);
    try {
      const applied = await applyLiveRotation(result.config);
      event(applied ? "Конфигурация сохранена; новые списки моделей применены к работающему runtime" : "Конфигурация сохранена; она будет использована при следующем запуске runtime", "success");
    } catch (applyError) {
      event(`Конфигурация сохранена, но runtime не подтвердил обновление ротации: ${applyError.message}`, "error");
    }
  }
  catch (error) { event(`Не удалось сохранить конфигурацию: ${error.message}`, "error"); }
  finally { button.disabled = false; }
};
function currentModelPayload() {
  const mode = selectedMode();
  const payload = {model_mode: mode, fast: readModel("fast"), compatibility_modes: readCompatibilityModes(mode)};
  if (mode === "shared") payload.shared = readModel("shared");
  else payload.models = Object.fromEntries(roles.map(role => [role, readModel(`role-${role}`)]));
  return payload;
}
function showApiProbeResult(node, result) {
  node.hidden = false;
  node.className = `api-probe-result ${result.ok ? "is-success" : "is-failure"}`;
  const status = Number.isInteger(result.status) ? `HTTP ${result.status}` : "без HTTP-ответа";
  const model = result.model ? ` · ${result.model}` : "";
  const heading = result.ok
    ? "ПОДКЛЮЧЕНИЕ УСПЕШНО"
    : result.source === "dashboard" ? "ПРОВЕРКА НЕ ВЫПОЛНЕНА" : "ПОДКЛЮЧЕНИЕ НЕ УДАЛОСЬ";
  const source = result.source === "dashboard" ? "панель" : "провайдер";
  node.textContent = `${result.ok ? "✓" : "✕"} ${heading} · ${status} · ${source}${model}. ${result.message || ""}`;
}
function showApiProbePending(node) {
  node.hidden = false;
  node.className = "api-probe-result is-pending";
  node.textContent = "Проверяем соединение и ждём ответ модели…";
}
async function runApiTest(button, resultNode, path, payload) {
  button.disabled = true;
  showApiProbePending(resultNode);
  try {
    const response = await post(path, payload);
    const result = response.results?.[0] || {
      ok: response.ok === true,
      status: null,
      message: response.message || "Проверка не вернула подробный результат.",
    };
    showApiProbeResult(resultNode, result);
    event(response.message || result.message, response.ok ? "success" : "error");
  } catch (error) {
    showApiProbeResult(resultNode, {ok: false, status: Number.isInteger(error.status) ? error.status : null, source: "dashboard", message: error.message});
    event(`Проверка API не выполнена: ${error.message}`, "error");
  } finally {
    button.disabled = false;
  }
}
$("test-shared-api").onclick = () => runApiTest($("test-shared-api"), $("shared-api-result"), "/api/test-provider", currentModelPayload());
$("test-fast").onclick = () => runApiTest($("test-fast"), $("fast-api-result"), "/api/test-fast", {fast: readModel("fast")});
function invalidateProbe(node) {
  if (!node || node.hidden) return;
  node.className = "api-probe-result is-stale";
  node.textContent = "Настройки изменились после проверки. Проверьте API повторно.";
}
for (const prefix of ["shared", "fast"]) {
  for (const suffix of ["url", "model", "key", "effort", "preset", "fallbacks"]) {
    const control = $(`${prefix}-${suffix}`);
    control?.addEventListener("input", () => invalidateProbe($(`${prefix}-api-result`)));
    control?.addEventListener("change", () => invalidateProbe($(`${prefix}-api-result`)));
  }
}
$("individual-config").addEventListener("input", event => {
  const card = event.target.closest(".role-model-card");
  if (card) invalidateProbe(card.querySelector(".api-probe-result"));
});
$("individual-config").addEventListener("change", event => {
  const card = event.target.closest(".role-model-card");
  if (card) invalidateProbe(card.querySelector(".api-probe-result"));
});
$("save-throttle").onclick = async () => {
  const button = $("save-throttle"); button.disabled = true;
  try {
    const config = await (await fetch("/api/status", {cache: "no-store"})).json();
    const mode = selectedMode(); const payload = {model_mode: mode, fast: readModel("fast"), compatibility_modes: readCompatibilityModes(mode), throttle: {
      delay_enabled: $("delay-enabled").checked, delay_seconds: Number($("delay-seconds").value),
      rate_limit_enabled: $("rate-limit-enabled").checked, requests_per_minute: Number($("requests-per-minute").value)
    }, parallelism: {enabled: $("parallelism-enabled").checked, max_requests: Number($("parallelism-max").value)}};
    if (mode === "shared") payload.shared = readModel("shared"); else payload.models = Object.fromEntries(roles.map(role => [role, readModel(`role-${role}`)]));
    const result = await post("/api/config", payload); renderConfig(result.config); lastConfigSnapshot = JSON.stringify(result.config);
    try { await applyLiveRotation(result.config); } catch (applyError) { event(`Настройки сохранены, но активная ротация не обновлена: ${applyError.message}`, "error"); }
    event("Ограничения запросов сохранены", "success");
  } catch (error) { event(`Не удалось сохранить ограничения: ${error.message}`, "error"); }
  finally { button.disabled = false; }
};
$("start").onclick = async () => {
  try { const selected = selectedRoles(); if (!selected.length) throw new Error("Выберите хотя бы одну роль."); await post("/api/start", {roles: selected, objective: $("objective").value}); event("Запуск игры, Java-агента и ИИ-контроллера инициирован", "success"); await refresh(); }
  catch (error) { event(error.message, "error"); }
};
$("stop").onclick = async () => { try { await post("/api/stop"); event("Остановка контроллера запрошена"); await refresh(); } catch (error) { event(error.message, "error"); } };
document.querySelectorAll('input[name="model-mode"]').forEach(radio => radio.addEventListener("change", () => setMode(radio.value)));
$("multiplayer-toggle").addEventListener("change", () => {
  const desired = $("multiplayer-toggle").checked;
  if (desired && !currentMultiplayer) {
    $("consent-confirm").checked = false;
    $("consent-enable").disabled = true;
    $("multiplayer-consent").hidden = false;
    $("multiplayer-toggle").checked = false;
  } else if (!desired && currentMultiplayer) {
    saveMultiplayer(false, false);
  }
});
$("consent-confirm").addEventListener("change", () => { $("consent-enable").disabled = !$("consent-confirm").checked; });
$("consent-cancel").onclick = () => { $("multiplayer-consent").hidden = true; $("consent-confirm").checked = false; };
$("consent-enable").onclick = async () => {
  if (!$("consent-confirm").checked) return;
  $("consent-enable").disabled = true;
  try { if (await saveMultiplayer(true, true)) $("multiplayer-consent").hidden = true; }
  finally { $("consent-enable").disabled = !$("consent-confirm").checked; }
};
async function saveMultiplayer(enabled, confirmed) {
  try {
    const result = await post("/api/config/multiplayer", {allow_multiplayer: enabled, consent_confirmed: confirmed});
    currentMultiplayer = result.allow_multiplayer;
    $("multiplayer-toggle").checked = currentMultiplayer;
    $("multiplayer-tag").textContent = currentMultiplayer ? "ВКЛЮЧЕНО" : "ВЫКЛЮЧЕНО";
    $("multiplayer-tag").classList.toggle("enabled", currentMultiplayer);
    event(currentMultiplayer ? "Мультиплеер разрешён в конфигурации. Полностью закройте Rusted Warfare перед следующим запуском контроллера, чтобы агент получил новый режим." : "Разрешение мультиплеера отключено в конфигурации. Полностью закройте Rusted Warfare перед следующим запуском контроллера.", currentMultiplayer ? "success" : "");
    const status = await (await fetch("/api/status", {cache: "no-store"})).json();
    renderConfig(status.config);
    return true;
  } catch (error) {
    $("multiplayer-toggle").checked = currentMultiplayer;
    event(`Не удалось изменить режим мультиплеера: ${error.message}`, "error");
    return false;
  }
}
document.querySelectorAll(".view-tab").forEach(button => button.addEventListener("click", () => activateTab(button.dataset.tab)));
$("map-image-toggle").addEventListener("change", async () => {
  const toggle = $("map-image-toggle"), desired = toggle.checked;
  toggle.disabled = true;
  try {
    const result = await post("/api/runtime/map-image", {enabled: desired});
    toggle.checked = result.map_image_enabled === true;
    $("map-image-state").textContent = toggle.checked
      ? "Включено: следующие запросы совместимых стратегических ролей будут включать PNG карты."
      : "Выключено: используется текстовое представление карты.";
    event(toggle.checked ? "Передача изображения карты включена для следующих запросов." : "Передача изображения карты отключена.", "success");
  } catch (error) {
    toggle.checked = !desired;
    event(`Не удалось изменить передачу изображения: ${error.message}`, "error");
  } finally { toggle.disabled = false; }
});
$("match-map").addEventListener("mousemove", mapPointer);
$("match-map").addEventListener("mouseleave", () => { if (activeMap) $("map-coordinate").textContent = "Координаты: —"; });
activateTab("overview");
refresh(); setInterval(refresh, 2500);
