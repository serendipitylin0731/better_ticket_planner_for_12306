"use strict";

const $ = (selector) => document.querySelector(selector);
const MAX_VISIBLE_STATIONS = 160;
const TRAVEL_DATE_WINDOW_DAYS = 15;
const BEST_STAGNATION_NOTICE_SECONDS = 90;
const IS_ANDROID_APP = navigator.userAgent.includes("TicketPlan-HyperOS/");
const firstOriginGroup = new Set();
const firstDestinationGroup = new Set();
const state = {
  datasets: [],
  stations: [],
  datasetGroups: [],
  groups: [],
  stationMeta: new Map(),
  stationOrder: [],
  pickerKind: null,
  pickerMode: "station",
  pickerLimit: MAX_VISIBLE_STATIONS,
  officialStationIndex: new Map(),
  metadata: {},
  origin: firstOriginGroup,
  destination: firstDestinationGroup,
  originGroups: [firstOriginGroup],
  destinationGroups: [firstDestinationGroup],
  waypointGroups: [],
  via: new Set(),
  liveCatalog: [],
  journeys: [],
  hasResults: false,
  activeDataset: "",
  latestStaticDataset: "",
  travelDate: "",
  planningStartedAt: 0,
  lastBestUpdateAt: 0,
  planningTimer: null,
  backgroundSearchActive: false,
  activeLiveJob: "",
  liveJobVersion: -1,
  activeJourneyView: "direct",
  resultAllowsTransfers: false,
};

function showPage(focus = true) {
  const pages = [...document.querySelectorAll("[data-page]")];
  const [route, kind] = location.hash.slice(1).split("/");
  const previousPicker = state.pickerKind;
  let page = pages.find((item) => item.dataset.page === route) || pages[0];
  if (route && page.dataset.page !== route) history.replaceState(null, "", "#plan");
  if (route === "stations") {
    const valid = routeGroupKeys().includes(kind) || (kind === "via" && !$("#via-fieldset").disabled);
    if (valid && !$("#query-fields").disabled) enterPicker(kind);
    else {
      history.replaceState(null, "", "#plan");
      page = pages[0];
    }
  }
  if (page.dataset.page !== "stations") state.pickerKind = null;
  pages.forEach((item) => { item.hidden = item !== page; });
  const navHash = page.dataset.page === "stations" ? "#plan" : `#${page.dataset.page}`;
  document.querySelectorAll(".menu-links a").forEach((link) => {
    if (link.hash === navHash) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
  const heading = page.querySelector("h1");
  document.title = `${heading.textContent} · 轨迹`;
  if (focus) {
    if (page.dataset.page === "plan" && previousPicker) {
      const entry = pickerEntry(previousPicker);
      if (entry && !entry.matches(":disabled")) {
        entry.focus({ preventScroll: true });
        entry.scrollIntoView({ block: "nearest" });
        return;
      }
    }
    heading.focus({ preventScroll: true });
    $(".shell").scrollTop = 0;
  }
}

async function request(url, options = {}) {
  const response = await fetch(url, options);
  let body;
  try { body = await response.json(); } catch { body = {}; }
  if (!response.ok) throw new Error(body.error || `请求失败 (${response.status})`);
  return body;
}

function showNotice(message, error = false) {
  const notice = $("#notice");
  notice.hidden = !message;
  notice.className = error ? "notice error" : "notice";
  notice.textContent = message || "";
}

function updateDatasetNote(snapshot) {
  const timestamp = datasetTimestamp({
    name: state.activeDataset,
    dates: snapshot.dates,
    metadata: state.metadata,
  });
  $("#dataset-note").textContent = formatCollectionTime(timestamp);
  const isLive = state.metadata.source === "12306 experimental web adapter";
  $("#live-title").textContent = isLive
    ? "12306 路线快照"
    : "辅助时刻表";
  $("#refresh-static-button").hidden = !IS_ANDROID_APP || isLive;
}

async function initialize() {
  configureTravelDate();
  try {
    await refreshDatasetList();
    await loadLiveCatalog();
    void watchInitialStaticRefresh();
  } catch (error) {
    setPlanStatus(error.message, "error");
    $("#dataset-note").textContent = "读取失败";
    $("#submit-button").disabled = true;
  }
}

async function watchInitialStaticRefresh() {
  const datasetName = state.latestStaticDataset;
  if (!datasetName || state.activeDataset !== datasetName) return;
  for (let attempt = 0; attempt < 12; attempt += 1) {
    await new Promise((resolve) => window.setTimeout(resolve, 5000));
    if (state.activeDataset !== datasetName || state.activeLiveJob) return;
    try {
      const payload = await request("/api/datasets");
      const latest = payload.datasets.find((item) => item.name === datasetName && !item.error);
      if (!latest) continue;
      const metadata = latest.metadata || {};
      if (metadata.source_sha256 === state.metadata.source_sha256
        && metadata.requested_date === state.metadata.requested_date) continue;
      await loadDataset(datasetName);
      return;
    } catch (error) {
      // The initial refresh is best effort; keep the current usable snapshot.
    }
  }
}

function configureAndroidLayout() {
  if (!IS_ANDROID_APP) return;
  if (window.TicketPlanAndroid) {
    const option = $("#background-search-option");
    option.hidden = false;
    const checkbox = $("#background-search");
    checkbox.checked = window.localStorage.getItem("background-search") !== "false";
    checkbox.addEventListener("change", () => {
      window.localStorage.setItem("background-search", String(checkbox.checked));
    });
  }
}

async function refreshDatasetList(preferred = "", chooseDefaults = false) {
  const payload = await request("/api/datasets");
  state.datasets = payload.datasets.filter((item) => !item.error);
  if (!state.datasets.length) throw new Error("data 目录中没有可用的 JSON 时刻表");
  const requested = state.datasets.find((item) => item.name === preferred);
  const staticDatasets = state.datasets.filter((item) => (
    item.name.startsWith("community-gtfs-")
    || item.metadata?.source === "community static GTFS"
  ));
  const latestStatic = staticDatasets.find((item) => (
    item.name === "community-gtfs-latest.json"
  )) || [...staticDatasets].sort((left, right) => (
    datasetRank(right).localeCompare(datasetRank(left))
    || right.name.localeCompare(left.name, "zh-CN")
  ))[0];
  state.latestStaticDataset = latestStatic?.name || "";
  const candidates = staticDatasets.length ? staticDatasets : state.datasets;
  const selected = requested || [...candidates].sort((left, right) => (
    datasetRank(right).localeCompare(datasetRank(left))
    || right.name.localeCompare(left.name, "zh-CN")
  ))[0];
  await loadDataset(selected.name, chooseDefaults);
}

function datasetRank(dataset) {
  const metadata = dataset.metadata || {};
  return metadata.queried_for
    || metadata.requested_date
    || metadata.imported_at
    || metadata.downloaded_at
    || metadata.fetched_at
    || dataset.dates?.at(-1)
    || dataset.name?.match(/\d{8}/)?.[0]
    || "";
}

function datasetTimestamp(dataset) {
  const metadata = dataset.metadata || {};
  return metadata.fetched_at
    || metadata.downloaded_at
    || metadata.imported_at
    || metadata.requested_date
    || metadata.queried_for
    || dataset.dates?.at(-1)
    || dataset.name?.match(/\d{8}/)?.[0]
    || "";
}

function travelDateRange() {
  return {
    minimum: localDateOffset(0),
    maximum: localDateOffset(TRAVEL_DATE_WINDOW_DAYS - 1),
  };
}

function defaultTravelDate() {
  return travelDateRange().minimum;
}

function configureTravelDate() {
  const input = $("#travel-date");
  const { minimum, maximum } = travelDateRange();
  input.min = minimum;
  input.max = maximum;
  if (!input.value || input.value < minimum || input.value > maximum) {
    input.value = defaultTravelDate();
  }
  $("#travel-date-note").textContent = `${formatDate(minimum)} 至 ${formatDate(maximum)}（含首尾）`;
}

function selectedTravelDate() {
  const value = $("#travel-date").value;
  const { minimum, maximum } = travelDateRange();
  if (!value || value < minimum || value > maximum) {
    throw new Error(`乘车日期必须在 ${formatDate(minimum)} 至 ${formatDate(maximum)} 之间。`);
  }
  return value;
}

async function loadLiveCatalog() {
  const status = $("#plan-status");
  try {
    const catalog = await request("/api/live/catalog");
    state.liveCatalog = catalog.cities;
    state.officialStationIndex.clear();
    state.liveCatalog.forEach((city) => city.stations.forEach((station) => {
      if (!state.officialStationIndex.has(station.name)) {
        state.officialStationIndex.set(station.name, { ...station, city });
      }
    }));
    rebuildDatasetGroups();
    renderSelectors();
  } catch (error) {
    status.textContent = `官方目录暂不可用：${error.message}`;
    status.className = "plan-status error";
  }
}

function normalizeSearch(value) {
  return String(value).trim().toLowerCase().replace(/\s+/g, "");
}

function matchesPlace(item, term) {
  if (!term) return true;
  return [item.name, item.pinyin, item.initials]
    .filter(Boolean)
    .some((value) => normalizeSearch(value).includes(term));
}

function selectedEndpoints() {
  return {
    originGroups: state.originGroups.map((group) => [...group]),
    waypointGroups: state.waypointGroups.map((group) => [...group]),
    destinationGroups: state.destinationGroups.map((group) => [...group]),
    origins: [...new Set(state.originGroups.flatMap((group) => [...group]))],
    destinations: [...new Set(state.destinationGroups.flatMap((group) => [...group]))],
  };
}

function validateEndpoints({ live = false } = {}) {
  const selection = selectedEndpoints();
  const routeGroups = [
    ...selection.originGroups,
    ...selection.waypointGroups,
    ...selection.destinationGroups,
  ];
  const emptyIndex = routeGroups.findIndex((group) => !group.length);
  if (emptyIndex !== -1) {
    let label = selection.originGroups.length === 1 ? "A" : `A${emptyIndex + 1}`;
    if (emptyIndex >= selection.originGroups.length) {
      const waypointIndex = emptyIndex - selection.originGroups.length;
      label = waypointIndex < selection.waypointGroups.length
        ? (selection.waypointGroups.length === 1 ? "P" : `P${waypointIndex + 1}`)
        : (() => {
          const destinationIndex = waypointIndex - selection.waypointGroups.length;
          return selection.destinationGroups.length === 1 ? "B" : `B${destinationIndex + 1}`;
        })();
    }
    throw new Error(`请至少为 ${label} 选择一个车站。`);
  }
  if (live && selection.waypointGroups.some((group) => group.length > 4)) {
    throw new Error("每个途径组最多选择 4 个车站，请减少所选车站。");
  }
  return selection;
}

function restoreEndpointGroups(originGroups, waypointGroups, destinationGroups) {
  state.originGroups = originGroups.map((group) => new Set(group));
  state.waypointGroups = waypointGroups.map((group) => new Set(group));
  state.destinationGroups = destinationGroups.map((group) => new Set(group));
  state.origin = state.originGroups[0];
  state.destination = state.destinationGroups[0];
  renderRouteGroupStructure();
  renderSelectors();
}

function setPlanningBusy(busy) {
  $("#query-fields").disabled = busy;
  $("#reset-button").disabled = busy;
  $("#submit-button").disabled = busy;
  $("#refresh-static-button").disabled = busy;
}

function selectedTrainTypes() {
  const selected = [...document.querySelectorAll("#train-types-current input:checked")]
    .map((item) => item.value);
  if (!selected.length) throw new Error("请至少选择一种车次字头。");
  return selected;
}

function setPlanStatus(message, kind = "") {
  setStatus("#plan-status", message, kind);
}

function setStatus(selector, message, kind = "") {
  const status = $(selector);
  status.textContent = message;
  status.className = `plan-status${kind ? ` ${kind}` : ""}`;
}

function liveRequestPayload(selection, date) {
  return {
    date,
    origins: selection.origins,
    destinations: selection.destinations,
    origin_groups: selection.originGroups,
    waypoint_groups: selection.waypointGroups,
    destination_groups: selection.destinationGroups,
    vias: Number($("#max-transfers").value) > 0 ? [...state.via] : [],
    max_transfers: Number($("#max-transfers").value),
    train_types: selectedTrainTypes(),
    train_type_mode: "current",
    departure_start: $("#departure-start").value,
    departure_end: $("#departure-end").value,
    arrival_start: $("#arrival-start").value,
    arrival_end: $("#arrival-end").value,
    min_transfer: Number($("#min-transfer").value),
    max_transfer: Number($("#max-transfer").value),
    limit: 50,
  };
}

async function estimateLiveSearch(payload) {
  return request("/api/live/estimate", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Ticket-Plan": "local-ui" },
    body: JSON.stringify(payload),
  });
}

async function syncFreshLiveData(selection, date, payload) {
  setPlanStatus(`正在获取 ${formatDate(date)} 的 12306 实际车次，请保持页面打开…`);
  const result = await request("/api/live/sync", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Ticket-Plan": "local-ui" },
    body: JSON.stringify(payload),
  });
  await refreshDatasetList(result.dataset, false);
  restoreEndpointGroups(selection.originGroups, selection.waypointGroups, selection.destinationGroups);
  setPlanStatus(`已获取 ${result.service_count} 个实际车次，正在规划…`);
  return result;
}

async function refreshStaticNow() {
  const button = $("#refresh-static-button");
  setPlanningBusy(true);
  button.textContent = "更新中";
  setStatus("#data-status", "正在更新静态数据…");
  try {
    const result = await request("/api/community/refresh", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Ticket-Plan": "local-ui" },
      body: "{}",
    });
    await refreshDatasetList(result.dataset, false);
    if (result.from_cache) {
      setStatus("#data-status", "未获取到新数据，继续使用当前静态数据。");
    } else if (result.reused) {
      setStatus("#data-status", "静态数据已是最新版本。", "success");
    } else {
      setStatus("#data-status", "静态数据更新完成。", "success");
    }
  } catch (error) {
    setStatus("#data-status", `静态数据更新失败：${error.message}`, "error");
  } finally {
    setPlanningBusy(false);
    button.textContent = "立即更新";
  }
}

async function loadDataset(name, chooseDefaults = false) {
  const payload = await request(`/api/stations?dataset=${encodeURIComponent(name)}`);
  state.activeDataset = name;
  state.stations = payload.stations;
  state.datasetGroups = payload.groups;
  state.metadata = payload.metadata || {};
  state.travelDate = state.metadata.queried_for
    || state.metadata.requested_date
    || payload.dates[0]
    || localDateOffset(0);
  rebuildDatasetGroups();
  if (chooseDefaults && state.groups.length > 1) {
    state.origin.clear();
    state.destination.clear();
    state.groups[0].stations.forEach((item) => state.origin.add(item));
    const destinationGroup = state.groups[1] || state.groups[0];
    destinationGroup.stations.forEach((item) => {
      if (!state.origin.has(item)) state.destination.add(item);
    });
  }
  renderSelectors();
  updateDatasetNote(payload);
  $("#data-note").textContent = state.metadata.notice || "";
}

function rebuildDatasetGroups() {
  const stationSet = new Set(state.officialStationIndex.size ? state.officialStationIndex.keys() : state.stations);
  const assigned = new Set();
  const groups = [];
  const addGroup = (name, stations, city = null) => {
    const available = [...new Set(stations)].filter((station) => stationSet.has(station) && !assigned.has(station));
    if (!available.length) return;
    available.forEach((station) => assigned.add(station));
    const existing = groups.find((group) => group.name === name);
    if (existing) {
      existing.stations.push(...available);
      if (!existing.city && city) existing.city = city;
    } else groups.push({ name, stations: available, city });
  };

  state.liveCatalog.forEach((city) => addGroup(
    city.name,
    city.stations.map((station) => station.name),
    city,
  ));
  state.datasetGroups
    .filter((group) => group.name !== "其他车站" && state.metadata.source !== "12306 experimental web adapter")
    .forEach((group) => {
      const city = state.liveCatalog.find((item) => item.name === group.name) || null;
      addGroup(group.name, group.stations, city);
    });
  const remaining = [...stationSet].filter((station) => !assigned.has(station));
  if (remaining.length) addGroup("其他车站", remaining);
  groups.sort((left, right) => {
    if (left.name === "其他车站") return 1;
    if (right.name === "其他车站") return -1;
    return String(left.city?.pinyin || left.name).localeCompare(
      String(right.city?.pinyin || right.name),
      "zh-CN",
    );
  });
  state.groups = groups;

  state.stationMeta.clear();
  const addStationMeta = (station, cityName, city, official) => {
    const metadata = {
      station,
      stationPinyin: official?.pinyin || "",
      stationInitials: official?.initials || "",
      cityName,
      cityPinyin: city?.pinyin || "",
      cityInitials: city?.initials || "",
    };
    metadata.searchText = [
      metadata.station,
      metadata.stationPinyin,
      metadata.stationInitials,
      metadata.cityName,
      metadata.cityPinyin,
      metadata.cityInitials,
    ].filter(Boolean).map(normalizeSearch).join("\n");
    state.stationMeta.set(station, metadata);
  };
  state.groups.forEach((group) => group.stations.forEach((station) => {
    const official = state.officialStationIndex.get(station);
    const city = group.city || official?.city || null;
    addStationMeta(
      station,
      group.name === "其他车站" ? "" : group.name,
      city,
      official,
    );
  }));
  if (state.metadata.source === "12306 experimental web adapter") {
    state.liveCatalog.forEach((city) => city.stations.forEach((station) => {
      if (!state.stationMeta.has(station.name)) {
        addStationMeta(station.name, city.name, city, station);
      }
    }));
  }
  state.stationOrder = [...state.stationMeta.keys()].sort(compareStations);
}

function compareStations(left, right) {
  const leftMeta = state.stationMeta.get(left) || {};
  const rightMeta = state.stationMeta.get(right) || {};
  return String(leftMeta.cityPinyin || leftMeta.cityName || "").localeCompare(
    String(rightMeta.cityPinyin || rightMeta.cityName || ""),
    "zh-CN",
  )
    || String(leftMeta.stationPinyin || left).localeCompare(
      String(rightMeta.stationPinyin || right),
      "zh-CN",
    )
    || left.localeCompare(right, "zh-CN");
}

function renderSelectors() {
  updateEntryLabels();
  if (state.pickerKind) renderPickerList();
}

function routeGroupKeys() {
  return [
    ...state.originGroups.map((_, index) => `origin-${index}`),
    ...state.waypointGroups.map((_, index) => `waypoint-${index}`),
    ...state.destinationGroups.map((_, index) => `destination-${index}`),
  ];
}

function selectedStationsFor(kind) {
  if (kind === "via") return state.via;
  const originMatch = kind.match(/^origin-(\d+)$/);
  if (originMatch) return state.originGroups[Number(originMatch[1])];
  const destinationMatch = kind.match(/^destination-(\d+)$/);
  if (destinationMatch) return state.destinationGroups[Number(destinationMatch[1])];
  const match = kind.match(/^waypoint-(\d+)$/);
  if (!match) throw new Error(`未知车站组：${kind}`);
  return state.waypointGroups[Number(match[1])];
}

function routeLinkElement(insertIndex) {
  const link = document.createElement("div");
  link.className = "route-link";
  const arrow = document.createElement("span");
  arrow.setAttribute("aria-hidden", "true");
  const add = element("button", "route-add-waypoint", "＋途径");
  add.type = "button";
  add.setAttribute("aria-label", "在此处添加途径车站");
  add.addEventListener("click", () => addWaypointGroup(insertIndex));
  link.append(arrow, add);
  return link;
}

function createRouteGroupFieldset(kind, index = 0) {
  const key = `${kind}-${index}`;
  const isOrigin = kind === "origin";
  const isDestination = kind === "destination";
  const groupCount = isOrigin
    ? state.originGroups.length
    : (isDestination ? state.destinationGroups.length : state.waypointGroups.length);
  const waypointLabel = state.waypointGroups.length === 1 ? "P" : `P${index + 1}`;
  const label = isOrigin
    ? (groupCount === 1 ? "A" : `A${index + 1}`)
    : (isDestination ? (groupCount === 1 ? "B" : `B${index + 1}`) : waypointLabel);
  const fieldset = document.createElement("fieldset");
  fieldset.className = "station-fieldset";
  fieldset.dataset.groupKey = key;
  const legend = document.createElement("legend");
  const badgeKind = isDestination ? " destination" : (kind === "waypoint" ? " waypoint" : "");
  const badge = element("span", `route-index${badgeKind}`, label);
  const title = element("span", "group-title", isOrigin ? "出发车站" : (isDestination ? "到达车站" : "途径车站"));
  legend.append(badge, title);
  if (kind === "waypoint") {
    const remove = element("button", "group-remove-button", "删除");
    remove.type = "button";
    remove.addEventListener("click", () => removeWaypointGroup(index));
    legend.append(remove);
  } else {
    const groups = isOrigin ? state.originGroups : state.destinationGroups;
    if (index === groups.length - 1) {
      const add = element("button", "group-add-button", isOrigin ? "＋起点组" : "＋终点组");
      add.type = "button";
      add.addEventListener("click", () => addEndpointGroup(kind));
      legend.append(add);
    }
    if (groups.length > 1) {
      const remove = element("button", "group-remove-button", "删除");
      remove.type = "button";
      remove.addEventListener("click", () => removeEndpointGroup(kind, index));
      legend.append(remove);
    }
  }
  const entry = element("button", "station-entry", "选择车站");
  entry.type = "button";
  entry.setAttribute("aria-label", `选择${title.textContent} ${label}`);
  entry.addEventListener("click", () => openPicker(key));
  fieldset.append(legend, entry);
  return fieldset;
}

function renderRouteGroupStructure() {
  const sequence = $("#route-sequence");
  const nodes = state.originGroups.map((_, index) => createRouteGroupFieldset("origin", index));
  if (state.originGroups.length > 1) {
    nodes.push(element("p", "phase-order-note", "A 组均需经过，组间顺序不限"));
  }
  state.waypointGroups.forEach((_, index) => {
    nodes.push(routeLinkElement(index), createRouteGroupFieldset("waypoint", index));
  });
  nodes.push(routeLinkElement(state.waypointGroups.length));
  if (state.destinationGroups.length > 1) {
    nodes.push(element("p", "phase-order-note", "B 组均需经过，组间顺序不限"));
  }
  state.destinationGroups.forEach((_, index) => {
    nodes.push(createRouteGroupFieldset("destination", index));
  });
  sequence.replaceChildren(...nodes);

}

function addEndpointGroup(kind) {
  const groups = kind === "origin" ? state.originGroups : state.destinationGroups;
  if (groups.length >= 8) {
    setPlanStatus(`${kind === "origin" ? "A" : "B"} 最多设置 8 个车站组。`, "error");
    return;
  }
  groups.push(new Set());
  state.origin = state.originGroups[0];
  state.destination = state.destinationGroups[0];
  renderRouteGroupStructure();
  renderSelectors();
}

function removeEndpointGroup(kind, index) {
  const groups = kind === "origin" ? state.originGroups : state.destinationGroups;
  if (groups.length <= 1 || index < 0 || index >= groups.length) return;
  groups.splice(index, 1);
  state.origin = state.originGroups[0];
  state.destination = state.destinationGroups[0];
  renderRouteGroupStructure();
  renderSelectors();
}

function addWaypointGroup(index) {
  if (state.waypointGroups.length >= 8) {
    setPlanStatus("最多设置 8 个途径车站组。", "error");
    return;
  }
  state.waypointGroups.splice(index, 0, new Set());
  renderRouteGroupStructure();
  renderSelectors();
}

function removeWaypointGroup(index) {
  if (index < 0 || index >= state.waypointGroups.length) return;
  state.waypointGroups.splice(index, 1);
  renderRouteGroupStructure();
  renderSelectors();
}

function openPicker(kind) {
  history.pushState({ pickerFromPlan: true }, "", `#stations/${kind}`);
  showPage();
}

function leavePicker() {
  if (history.state?.pickerFromPlan) history.back();
  else location.replace("#plan");
}

function pickerEntry(kind) {
  return kind === "via" ? $("#via-entry") : $(`[data-group-key="${kind}"] .station-entry`);
}

function pickerLimit(kind) {
  if (kind === "via") return 3;
  return kind.startsWith("waypoint-") ? 4 : 128;
}

function enterPicker(kind) {
  state.pickerKind = kind;
  state.pickerMode = "station";
  state.pickerLimit = MAX_VISIBLE_STATIONS;
  $("#picker-search").value = "";
  $("#picker-title").textContent = pickerEntry(kind).getAttribute("aria-label");
  $("#picker-modes").hidden = kind === "via" || kind.startsWith("waypoint-");
  setPickerMode("station");
}

function setPickerMode(mode) {
  state.pickerMode = mode;
  document.querySelectorAll("[data-pick-mode]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.pickMode === mode));
  });
  resetPickerResults();
}

function resetPickerResults() {
  state.pickerLimit = MAX_VISIBLE_STATIONS;
  $("#picker-options").scrollTop = 0;
  renderPickerList();
}

function updatePickedStations() {
  const selected = selectedStationsFor(state.pickerKind);
  $("#picker-count").textContent = `${selected.size} 站`;
  const chips = $("#picked-stations");
  chips.replaceChildren();
  for (const name of selected) {
    const chip = element("button", "station-chip", `${name} ×`);
    chip.type = "button";
    chip.setAttribute("aria-label", `移除${name}`);
    chip.addEventListener("click", () => changePickerSelection([name], false));
    chips.append(chip);
  }
  if (!selected.size) chips.textContent = "尚未选择";
}

function updatePickerChecks() {
  const selected = selectedStationsFor(state.pickerKind);
  const atLimit = selected.size >= pickerLimit(state.pickerKind);
  for (const input of $("#picker-options").querySelectorAll("input")) {
    const names = input.stationNames;
    const count = names.reduce((n, name) => n + Number(selected.has(name)), 0);
    input.checked = count === names.length;
    input.indeterminate = count > 0 && !input.checked;
    input.disabled = atLimit && !count;
    input.closest("label").classList.toggle("selected", input.checked);
  }
}

function changePickerSelection(names, checked) {
  const kind = state.pickerKind;
  const selected = selectedStationsFor(kind);
  const limit = pickerLimit(kind);
  if (checked && new Set([...selected, ...names]).size > limit) {
    $("#picker-info").textContent = `本组最多选择 ${limit} 个车站`;
    updatePickerChecks();
    return;
  }
  const otherGroups = [...state.originGroups, ...state.waypointGroups, ...state.destinationGroups]
    .filter((group) => kind !== "via" && group !== selected);
  for (const name of names) {
    if (checked) {
      otherGroups.forEach((group) => group.delete(name));
      selected.add(name);
    } else selected.delete(name);
  }
  updatePickedStations();
  updatePickerChecks();
  updateEntryLabels();
}

function renderPickerList() {
  const kind = state.pickerKind;
  if (!kind) return;
  const cities = state.pickerMode === "city";
  const query = normalizeSearch($("#picker-search").value);
  const rows = cities
    ? state.groups.filter((group) => group.name !== "其他车站" && matchesPlace(group.city || group, query))
    : state.stationOrder.filter((name) => !query || state.stationMeta.get(name).searchText.includes(query));
  const container = $("#picker-options");
  const fragment = document.createDocumentFragment();
  for (const row of rows.slice(0, state.pickerLimit)) {
    const name = cities ? row.name : row;
    const names = cities ? row.stations : [name];
    const label = element("label", "station-option");
    const input = document.createElement("input");
    input.type = "checkbox";
    input.stationNames = names;
    input.addEventListener("change", () => changePickerSelection(names, input.checked));
    label.append(input, element("span", "", name), element("small", "station-city",
      cities ? `${names.length} 站` : state.stationMeta.get(name).cityName));
    fragment.append(label);
  }
  if (rows.length > state.pickerLimit) {
    const more = element("button", "text-button", "显示更多");
    more.type = "button";
    more.addEventListener("click", () => {
      const top = container.scrollTop;
      state.pickerLimit += MAX_VISIBLE_STATIONS;
      renderPickerList();
      container.scrollTop = top;
    });
    fragment.append(more);
  }
  if (!rows.length) fragment.append(element("p", "station-empty", "没有匹配项"));
  container.replaceChildren(fragment);
  $("#picker-info").textContent = cities
    ? `${rows.length} 个城市 · 勾选城市可选中其全部车站`
    : `${rows.length} 个车站 · 本组最多可选 ${pickerLimit(kind)} 站`;
  updatePickedStations();
  updatePickerChecks();
}

function selectionSummary(selected) {
  const names = [...selected];
  if (!names.length) return "选择车站";
  if (names.length <= 3) return names.join("、");
  const city = state.groups.find((group) => group.name !== "其他车站"
    && group.stations.length === names.length && group.stations.every((name) => selected.has(name)));
  return city ? `${city.name} · 全部 ${names.length} 站` : `${names.slice(0, 2).join("、")} 等 ${names.length} 站`;
}

function updateEntryLabels() {
  for (const root of $("#route-sequence").querySelectorAll("[data-group-key]")) {
    const kind = root.dataset.groupKey;
    const selected = selectedStationsFor(kind);
    root.querySelector(".station-entry").textContent = !selected.size && !kind.startsWith("waypoint-")
      ? "选择城市或车站" : selectionSummary(selected);
  }
  $("#via-entry").textContent = selectionSummary(state.via);
  $("#via-count").textContent = `已选 ${state.via.size}/3`;
}

function updateTransferControls() {
  const enabled = Number($("#max-transfers").value) > 0;
  $("#via-fieldset").hidden = !enabled;
  $("#via-fieldset").disabled = !enabled;
}

function updateJourneyView() {
  const enabled = state.resultAllowsTransfers;
  $("#journey-view-switch").hidden = !enabled;
  $("#direct-journey-count").textContent = String(state.journeys.filter((journey) => journey.transfers === 0).length);
  $("#transfer-journey-count").textContent = String(state.journeys.filter((journey) => journey.transfers > 0).length);
  document.querySelectorAll("[data-journey-view]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.journeyView === state.activeJourneyView));
  });
}

function selectJourneyView(view) {
  if (view !== "direct" && view !== "transfer") return;
  if (view === "transfer" && !state.resultAllowsTransfers) return;
  state.activeJourneyView = view;
  renderSortedJourneys();
}

function resetForm() {
  state.originGroups = [new Set()];
  state.destinationGroups = [new Set()];
  state.waypointGroups = [];
  state.origin = state.originGroups[0];
  state.destination = state.destinationGroups[0];
  state.via.clear();
  $("#max-transfers").value = "0";
  updateTransferControls();
  $("#departure-start").value = "";
  $("#departure-end").value = "";
  $("#arrival-start").value = "";
  $("#arrival-end").value = "";
  $("#min-transfer").value = "15";
  $("#max-transfer").value = "60";
  $("#travel-date").value = defaultTravelDate();
  document.querySelectorAll("#train-types input").forEach((item) => { item.checked = true; });
  renderRouteGroupStructure();
  renderSelectors();
  clearResults();
  setPlanStatus("");
}

function clearResults() {
  stopPlanningTimer();
  state.journeys = [];
  state.hasResults = false;
  state.resultAllowsTransfers = false;
  state.activeJourneyView = "direct";
  updateJourneyView();
  setStatus("#search-status", "");
  showNotice("");
  $("#query-summary").textContent = "";
  $("#result-sort").hidden = true;
  $("#results").replaceChildren();
  $("#empty-state").hidden = false;
  $("#empty-state h2").textContent = "尚未规划";
  $("#empty-state p").textContent = "选择出发和到达车站后即可查看行程。";
  $("#loading-state").hidden = true;
  $("#loading-state").classList.remove("progressive");
  $("#loading-stagnant").hidden = true;
  state.lastBestUpdateAt = 0;
  $("#stop-search-button").hidden = true;
  $("#result-count").textContent = "";
}

function startPlanningDisplay(label, estimateText = "首次查询预计搜索时间正在估算…", stoppable = false) {
  stopPlanningTimer();
  state.planningStartedAt = Date.now();
  state.lastBestUpdateAt = stoppable ? state.planningStartedAt : 0;
  const updateElapsed = () => {
    const now = Date.now();
    const seconds = Math.floor((now - state.planningStartedAt) / 1000);
    const minutes = Math.floor(seconds / 60);
    $("#loading-elapsed").textContent = `已搜索 ${minutes}分${seconds % 60}秒`;
    const stagnant = $("#loading-stagnant");
    if (!stoppable || !state.lastBestUpdateAt) {
      stagnant.hidden = true;
      return;
    }
    const stagnantSeconds = Math.floor((now - state.lastBestUpdateAt) / 1000);
    stagnant.hidden = stagnantSeconds < BEST_STAGNATION_NOTICE_SECONDS;
    if (!stagnant.hidden) {
      stagnant.textContent = `已${Math.floor(stagnantSeconds / 60)}分${stagnantSeconds % 60}秒没有更新最优方案`;
    }
  };
  updateElapsed();
  state.planningTimer = window.setInterval(updateElapsed, 250);
  $("#empty-state").hidden = true;
  $("#results").replaceChildren();
  $("#loading-state").hidden = false;
  $("#loading-state").classList.toggle("progressive", stoppable);
  const stopButton = $("#stop-search-button");
  stopButton.hidden = !stoppable;
  stopButton.disabled = !stoppable;
  stopButton.textContent = "停止搜索并保留当前结果";
  $("#loading-estimate").textContent = estimateText;
  $("#result-count").textContent = label;
  showNotice("");
}

function markBestJourneysUpdated() {
  state.lastBestUpdateAt = Date.now();
  $("#loading-stagnant").hidden = true;
}

function beginBackgroundSearch(estimatedSeconds = 0) {
  const enabled = IS_ANDROID_APP
    && $("#background-search")?.checked
    && window.TicketPlanAndroid;
  if (!enabled) return;
  try {
    window.TicketPlanAndroid.beginBackgroundSearch(Number(estimatedSeconds) || 0);
    state.backgroundSearchActive = true;
  } catch (error) {
    console.warn("无法启动 Android 后台规划服务", error);
  }
}

function completeBackgroundSearch(count) {
  if (!state.backgroundSearchActive || !window.TicketPlanAndroid) return;
  try {
    window.TicketPlanAndroid.completeBackgroundSearch(Number(count) || 0);
  } catch (error) {
    console.warn("无法发送 Android 规划完成通知", error);
  }
  state.backgroundSearchActive = false;
}

function failBackgroundSearch(error) {
  if (!state.backgroundSearchActive || !window.TicketPlanAndroid) return;
  try {
    window.TicketPlanAndroid.failBackgroundSearch(String(error?.message || error || "未知错误"));
  } catch (notificationError) {
    console.warn("无法发送 Android 规划失败通知", notificationError);
  }
  state.backgroundSearchActive = false;
}

function cancelBackgroundSearch() {
  if (!state.backgroundSearchActive || !window.TicketPlanAndroid) return;
  try {
    window.TicketPlanAndroid.cancelBackgroundSearch();
  } catch (error) {
    console.warn("无法取消 Android 后台规划通知", error);
  }
  state.backgroundSearchActive = false;
}

function stopPlanningTimer() {
  if (state.planningTimer !== null) {
    window.clearInterval(state.planningTimer);
    state.planningTimer = null;
  }
}

function planningFailed(error) {
  showNotice(error.message, true);
  $("#result-count").textContent = "规划失败";
  $("#empty-state").hidden = true;
  $("#result-live").textContent = `规划失败：${error.message}`;
  setPlanStatus(`规划失败：${error.message}`, "error");
}

async function submitPlan(event) {
  event.preventDefault();
  if ($("#submit-button").disabled) return;
  let livePayload;
  try {
    livePayload = liveRequestPayload(validateEndpoints({ live: true }), selectedTravelDate());
  } catch (error) {
    setPlanStatus(error.message, "error");
    return;
  }
  setPlanStatus("");
  setStatus("#search-status", "");
  $("#query-summary").textContent = `${selectionSummary(new Set(livePayload.origins))} → ${selectionSummary(new Set(livePayload.destinations))} · ${formatDate(livePayload.date)}`;
  $("#result-sort").hidden = true;
  state.resultAllowsTransfers = livePayload.max_transfers > 0;
  location.hash = "journeys";
  state.journeys = [];
  state.hasResults = false;
  state.activeJourneyView = "direct";
  updateJourneyView();
  setPlanningBusy(true);
  startPlanningDisplay("获取实时数据");
  try {
    beginBackgroundSearch();
    const estimate = await estimateLiveSearch(livePayload);
    $("#loading-estimate").textContent = `首次查询预计搜索时间约 ${estimate.estimated_minutes} 分钟`;
    if (state.backgroundSearchActive) {
      beginBackgroundSearch(estimate.estimated_seconds);
    }
    const started = await request("/api/live/jobs", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Ticket-Plan": "local-ui" },
      body: JSON.stringify(livePayload),
    });
    state.activeLiveJob = started.job_id;
    state.liveJobVersion = -1;
    startPlanningDisplay("正在规划", `首次查询预计搜索时间约 ${estimate.estimated_minutes} 分钟`, true);
    $("#stop-search-button").disabled = false;
    let job = started;
    while (job.state === "running") {
      job = await request(`/api/live/jobs/${encodeURIComponent(state.activeLiveJob)}`);
      setStatus("#search-status", `正在规划，已获取 ${job.service_count} 个实际车次…`);
      if (job.version !== state.liveJobVersion) {
        state.liveJobVersion = job.version;
        if (job.version > 0) markBestJourneysUpdated();
        renderResults(job.result || { count: 0, journeys: [] });
        $("#empty-state").hidden = true;
        $("#result-count").textContent = `${job.result?.count || 0} 条当前最优方案`;
      }
      if (job.state === "running") await new Promise((resolve) => window.setTimeout(resolve, 800));
    }
    const result = job.result || { count: 0, journeys: [] };
    renderResults(result);
    if (job.state === "failed") throw new Error(job.error || "实时规划失败");
    if (job.state === "stopped") {
      setStatus("#search-status", `已停止搜索，保留当前最优 ${result.count || 0} 条方案。`, "success");
      cancelBackgroundSearch();
    } else {
      if (job.dataset) {
        await refreshDatasetList(job.dataset, false);
        renderResults(result);
      }
      setStatus("#search-status", `规划完成，共找到 ${result.count || 0} 条方案。`, "success");
      completeBackgroundSearch(result.count || 0);
    }
  } catch (error) {
    failBackgroundSearch(error);
    planningFailed(error);
  } finally {
    state.activeLiveJob = "";
    stopPlanningTimer();
    $("#loading-state").hidden = true;
    $("#loading-state").classList.remove("progressive");
    $("#loading-stagnant").hidden = true;
    state.lastBestUpdateAt = 0;
    $("#stop-search-button").hidden = true;
    setPlanningBusy(false);
  }
}

async function stopLiveSearch() {
  if (!state.activeLiveJob) return;
  const button = $("#stop-search-button");
  button.disabled = true;
  button.textContent = "正在停止…";
  try {
    await request(`/api/live/jobs/${encodeURIComponent(state.activeLiveJob)}/stop`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Ticket-Plan": "local-ui" },
      body: "{}",
    });
    setStatus("#search-status", "正在停止后续请求，并保留当前最优方案…");
  } catch (error) {
    button.disabled = false;
    button.textContent = "停止搜索并保留当前结果";
    showNotice(error.message, true);
  }
}

function renderResults(result) {
  const hadJourneys = state.journeys.length > 0;
  state.journeys = result.journeys || [];
  state.hasResults = true;
  if (!hadJourneys && state.resultAllowsTransfers
      && !state.journeys.some((journey) => journey.transfers === 0)
      && state.journeys.some((journey) => journey.transfers > 0)) {
    state.activeJourneyView = "transfer";
  }
  renderSortedJourneys();
}

function renderSortedJourneys() {
  const container = $("#results");
  container.replaceChildren();
  updateJourneyView();
  if (!state.hasResults) return;
  $("#result-sort").hidden = !state.journeys.length;
  const showTransfers = state.resultAllowsTransfers
    && state.activeJourneyView === "transfer";
  const matching = state.journeys.filter((journey) => showTransfers
    ? journey.transfers > 0 : journey.transfers === 0);
  const label = showTransfers ? "中转" : "直达";
  $("#result-count").textContent = matching.length
    ? `${matching.length} 条${label}方案` : `没有${label}方案`;
  $("#result-live").textContent = matching.length
    ? `找到 ${matching.length} 条${label}方案` : `没有找到${label}方案`;
  const empty = $("#empty-state");
  empty.hidden = matching.length > 0;
  if (!matching.length) {
    $("#empty-state h2").textContent = state.journeys.length
      ? `没有${label}行程` : "没有匹配的行程";
    const otherAvailable = state.resultAllowsTransfers
      && state.journeys.some((journey) => showTransfers
        ? journey.transfers === 0 : journey.transfers > 0);
    $("#empty-state p").textContent = otherAvailable
      ? "可切换另一类行程查看结果。"
      : "可以放宽出发时间、车型或换乘限制后再试一次。";
  }
  const field = $("#result-sort-field").value;
  const direction = $("#result-sort-direction").value === "desc" ? -1 : 1;
  const journeys = [...matching].sort((left, right) => {
    if (field === "transfers") {
      return direction * (left.transfers - right.transfers)
        || left.departure.localeCompare(right.departure)
        || left.arrival.localeCompare(right.arrival);
    }
    const primary = field === "duration"
      ? left.duration_minutes - right.duration_minutes
      : left.departure.localeCompare(right.departure);
    const secondary = field === "duration"
      ? left.departure.localeCompare(right.departure)
      : left.duration_minutes - right.duration_minutes;
    return direction * (primary || secondary || left.arrival.localeCompare(right.arrival));
  });
  journeys.forEach((journey, index) => container.append(createJourneyCard(journey, index)));
}

function createJourneyCard(journey, index) {
  const card = document.createElement("article");
  card.className = "journey-card";
  card.style.animationDelay = `${Math.min(index * 35, 280)}ms`;

  const head = document.createElement("div");
  head.className = "journey-head";
  const timeRow = document.createElement("div");
  timeRow.className = "time-row";
  timeRow.append(timeBlock(journey.departure), element("span", "time-arrow"), timeBlock(journey.arrival));
  const stats = document.createElement("div");
  stats.className = "journey-stats";
  stats.append(stat("总耗时", duration(journey.duration_minutes)), stat("换乘", `${journey.transfers} 次`));
  head.append(timeRow, stats);

  const body = document.createElement("div");
  body.className = "journey-body";
  const firstLeg = journey.legs.at(0);
  const finalLeg = journey.legs.at(-1);
  const originOptions = normalizedEndpointOptions(
    journey.origin_options,
    firstLeg && { station: firstLeg.origin, time: firstLeg.departure },
  );
  const destinationOptions = normalizedEndpointOptions(
    journey.destination_options,
    finalLeg && { station: finalLeg.destination, time: finalLeg.arrival },
  );
  const originGroupLabel = journey.origin_group_label || "A";
  const destinationGroupLabel = journey.destination_group_label || "B";
  const waypointNodesByLeg = new Map();
  (journey.waypoint_groups || []).forEach((group) => {
    const options = Array.isArray(group.options) ? group.options : [];
    options.forEach((option) => {
      const legIndex = Number(option.leg_index);
      if (!Number.isInteger(legIndex) || !option.station || !option.time) return;
      const nodes = waypointNodesByLeg.get(legIndex) || [];
      nodes.push({
        ...option,
        groupLabel: group.label || "途径",
        groupKind: ["origin", "destination"].includes(group.kind) ? group.kind : "waypoint",
        optionCount: options.length,
      });
      waypointNodesByLeg.set(legIndex, nodes);
    });
  });
  waypointNodesByLeg.forEach((nodes) => nodes.sort((left, right) => (
    left.time.localeCompare(right.time) || left.station.localeCompare(right.station, "zh-CN")
  )));
  let representativeOrigin = originOptions.findIndex((option) => (
    firstLeg && option.station === firstLeg.origin && option.time === firstLeg.departure
  ));
  if (representativeOrigin < 0) representativeOrigin = originOptions.length - 1;
  const transferLegs = journey.legs.slice(1);
  originOptions.forEach((option, optionIndex) => appendEndpointNode(body, option, {
    kind: "origin",
    label: `${originGroupLabel} · ${originOptions.length > 1 ? "可选出发车站" : "出发车站"}`,
    showLine: true,
    lineLabel: optionIndex === representativeOrigin ? firstLeg?.train_no : "",
  }));

  transferLegs.forEach((leg, transferIndex) => {
    const previousLeg = journey.legs[transferIndex];
    const previousWaypoints = waypointNodesByLeg.get(transferIndex) || [];
    const mergedWaypoints = previousWaypoints.filter((option) => (
      option.at_leg_destination && option.station === leg.origin
    ));
    appendWaypointNodes(body, previousWaypoints.filter((option) => (
      !mergedWaypoints.includes(option)
    )));
    appendTransferNode(
      body,
      previousLeg,
      leg,
      transferIndex,
      transferLegs.length,
      mergedWaypoints,
    );
  });
  appendWaypointNodes(body, waypointNodesByLeg.get(journey.legs.length - 1) || []);

  destinationOptions.forEach((option, optionIndex) => appendEndpointNode(body, option, {
    kind: "destination",
    label: `${destinationGroupLabel} · ${destinationOptions.length > 1 ? "可选到达车站" : "到达车站"}`,
    showLine: optionIndex < destinationOptions.length - 1,
  }));
  card.append(head, body);
  return card;
}

function appendWaypointNodes(container, nodes) {
  nodes.forEach((option) => {
    const groupKind = option.groupKind || "waypoint";
    const role = groupKind === "origin"
      ? "起点组车站"
      : (groupKind === "destination" ? "终点组车站" : "途径车站");
    appendEndpointNode(container, option, {
      kind: groupKind,
      label: `${option.groupLabel} · ${option.optionCount > 1 ? `可选${role}` : role}`,
      showLine: true,
      lineLabel: option.at_leg_destination ? "" : option.train_no,
    });
  });
}

function appendTransferNode(container, previousLeg, nextLeg, transferIndex, transferCount, waypoints) {
  const waypointLabels = [...new Map(waypoints.map((option) => {
    const kind = option.groupKind || "waypoint";
    const role = kind === "origin"
      ? "起点组车站"
      : (kind === "destination" ? "终点组车站" : "途径车站");
    const text = `${option.groupLabel} · ${option.optionCount > 1 ? `可选${role}` : role}`;
    return [`${kind}:${text}`, { text, kind }];
  })).values()];
  appendEndpointNode(container, {
    station: nextLeg.origin,
    time: previousLeg.arrival,
  }, {
    kind: "transfer",
    label: `${transferCount === 1 ? "T" : `T${transferIndex + 1}`} · 换乘车站`,
    extraLabels: waypointLabels,
    showLine: true,
    lineLabel: nextLeg.train_no,
    departureTime: nextLeg.departure,
    waitLeg: nextLeg,
    secondaryKinds: waypointLabels.map((item) => item.kind),
  });
}

function normalizedEndpointOptions(options, fallback) {
  const valid = Array.isArray(options)
    ? options.filter((option) => option && option.station && typeof option.time === "string")
    : [];
  if (!valid.length && fallback) valid.push(fallback);
  return valid.sort((left, right) => left.time.localeCompare(right.time));
}

function appendEndpointNode(
  container,
  option,
  {
    kind,
    label,
    showLine,
    lineLabel = "",
    extraLabels = [],
    departureTime = "",
    waitLeg = null,
    secondaryKinds = [],
  },
) {
  const nodeKinds = [...new Set([kind, ...secondaryKinds])];
  const row = element(
    "div",
    `leg endpoint-node ${nodeKinds.map((item) => `${item}-node`).join(" ")}`,
  );
  const nodeTime = element("time", "leg-time endpoint-node-time");
  nodeTime.dateTime = option.time;
  if (departureTime) {
    nodeTime.append(
      nodeClock("到", option.time),
      nodeClock("发", departureTime),
    );
  } else {
    nodeTime.append(element("strong", "", clock(option.time)));
  }
  const track = element("div", "leg-track");
  if (kind === "transfer") track.append(element("span", "track-incoming"));
  track.append(element("span", "track-dot"));
  if (showLine) {
    const trackLine = element("span", "track-line");
    if (lineLabel) trackLine.append(element("span", "track-line-label", lineLabel));
    track.append(trackLine);
  }
  const copy = element("div", "leg-copy endpoint-node-copy");
  copy.append(element("strong", "endpoint-node-station", option.station));
  const labels = element("div", "arrival-label node-labels");
  [{ text: label, kind }, ...extraLabels].forEach((item) => {
    labels.append(element("span", `node-label ${item.kind}-label`, item.text));
  });
  copy.append(labels);
  appendTransferWait(copy, waitLeg);
  row.append(nodeTime, track, copy);
  container.append(row);
}

function nodeClock(prefix, value) {
  const line = element("span", "node-time-line");
  line.append(element("strong", "", clock(value)), element("small", "", prefix));
  return line;
}

function appendTransferWait(container, nextLeg) {
  if (!nextLeg || nextLeg.wait_minutes === null) return;
  container.append(element(
    "div",
    "transfer-wait",
    `在 ${nextLeg.origin} 等候 ${nextLeg.wait_minutes} 分钟`,
  ));
}

function element(tag, className = "", text = "") {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text) node.textContent = text;
  return node;
}

function timeBlock(value) {
  const block = element("div", "time-block");
  block.append(element("strong", "", clock(value)));
  return block;
}

function stat(label, value) {
  const node = element("span", "", label);
  node.append(element("strong", "", value));
  return node;
}

function duration(minutes) {
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  if (!hours) return `${rest} 分`;
  return rest ? `${hours} 小时 ${rest} 分` : `${hours} 小时`;
}

function clock(value) { return value.slice(11, 16); }
function formatDate(value) {
  const [year, month, day] = value.split("-");
  return `${year}.${month}.${day}`;
}
function formatDateTime(value) {
  if (typeof value !== "string" || value.length < 16) return String(value || "");
  return `${formatDate(value.slice(0, 10))} ${value.slice(11, 16)}`;
}

function localDateOffset(days) {
  const value = new Date();
  value.setDate(value.getDate() + days);
  const year = value.getFullYear();
  const month = String(value.getMonth() + 1).padStart(2, "0");
  const day = String(value.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

function formatCollectionTime(value) {
  if (!value) return "未记录";
  if (/^\d{8}$/.test(value)) {
    return formatDate(`${value.slice(0, 4)}-${value.slice(4, 6)}-${value.slice(6, 8)}`);
  }
  if (!value.includes("T")) return formatDate(value.slice(0, 10));
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return formatDateTime(value);
  return new Intl.DateTimeFormat("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(parsed);
}

$("#via-entry").setAttribute("aria-label", "选择候选换乘车站");
$("#via-entry").addEventListener("click", () => openPicker("via"));
$("#picker-back").addEventListener("click", leavePicker);
$("#picker-done").addEventListener("click", leavePicker);
$("#picker-search").addEventListener("input", resetPickerResults);
document.querySelectorAll("[data-pick-mode]").forEach((button) => {
  button.addEventListener("click", () => setPickerMode(button.dataset.pickMode));
});
$("#max-transfers").addEventListener("change", updateTransferControls);
$("#reset-button").addEventListener("click", resetForm);
$("#refresh-static-button").addEventListener("click", refreshStaticNow);
$("#stop-search-button").addEventListener("click", stopLiveSearch);
$("#result-sort-field").addEventListener("change", renderSortedJourneys);
$("#result-sort-direction").addEventListener("change", renderSortedJourneys);
document.querySelectorAll("[data-journey-view]").forEach((button) => {
  button.addEventListener("click", () => selectJourneyView(button.dataset.journeyView));
});
$("#plan-form").addEventListener("submit", submitPlan);
$("#contact-email").addEventListener("click", () => $("#contact-dialog").showModal());

function startNetworkFlow() {
  const network = $(".network-flow");
  const routes = Array.from(network.querySelectorAll("defs path"), (path) => ({
    id: path.id, runs: 0, active: false,
  }));

  function lightRoute(initial = false) {
    const idle = routes.filter((route) => !route.active);
    const fewestRuns = Math.min(...idle.map((route) => route.runs));
    const next = idle.filter((route) => route.runs === fewestRuns);
    const route = next[Math.floor(Math.random() * next.length)];
    route.active = true;
    route.runs++;

    const pulse = document.createElementNS(network.namespaceURI, "g");
    pulse.classList.add("route-pulse");
    pulse.classList.toggle("amber", route.id === "branch-rail");
    pulse.classList.toggle("reverse", Math.random() < 0.5);
    const duration = 3.6 + Math.random() * 2;
    pulse.style.setProperty("--duration", `${duration}s`);
    const delay = initial ? -duration * (0.1 + Math.random() * 0.6) : Math.random() * 0.45;
    pulse.style.setProperty("--delay", `${delay}s`);
    for (const layer of ["pulse-rail", "pulse-glow", "pulse-tail", "pulse-tip"]) {
      const use = document.createElementNS(network.namespaceURI, "use");
      use.setAttribute("href", `#${route.id}`);
      use.classList.add(layer);
      pulse.append(use);
    }
    pulse.addEventListener("animationend", (event) => {
      if (event.target !== pulse) return;
      pulse.remove();
      route.active = false;
      lightRoute();
    });
    network.append(pulse);
  }

  for (let i = 0; i < 3; i++) lightRoute(true);
}

startNetworkFlow();
window.addEventListener("hashchange", () => showPage());
configureAndroidLayout();
renderRouteGroupStructure();
updateTransferControls();
showPage(false);
initialize();
