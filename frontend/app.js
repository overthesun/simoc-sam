/* SIMOC Live -- lightweight frontend logic (no frameworks) */

'use strict';

const DEFAULT_POLL_INTERVAL = 5000;  // live dashboard refresh (ms)
let pollInterval = DEFAULT_POLL_INTERVAL;
const PLOT_LIMIT = 500;      // max points per sensor in plot/table mode

const CHART_COLORS = ['#e28a2b', '#4488ff', '#3fae6a', '#ff5566',
                      '#b06cd9', '#3fc4c4', '#e2d02b', '#ff9955'];

// state
const state = {
  sensors: {},              // /api/sensors response (metadata)
  selection: {},            // {sensor: Set(metrics)}
  viewMode: 'plot',
  lastResult: null,         // last /api/query response
};

let charts = [];            // Chart.js instances (destroyed on re-render)

/* ---------- preference persistence ---------- */

const PREFS_KEY = 'simoc_prefs';
let _restoringPrefs = false;  // suppress saves while replaying saved state on load

function savePrefs() {
  if (_restoringPrefs) return;
  const activeRange = document.querySelector('.quick-range [data-range].on');
  const prefs = {
    selection: Object.fromEntries(
      Object.entries(state.selection).map(([s, m]) => [s, [...m]])
    ),
    viewMode: state.viewMode,
    quickRange: activeRange ? activeRange.dataset.range : null,
  };
  localStorage.setItem(PREFS_KEY, JSON.stringify(prefs));
}

function loadPrefs() {
  try {
    return JSON.parse(localStorage.getItem(PREFS_KEY)) || {};
  } catch {
    return {};
  }
}
let pollTimer = null;
let datePicker = null;
let timeStartPicker = null;
let timeEndPicker = null;
let selectionUIReady = null;
let exportChunksLoaded = false;
let exportChunksLoading = null;
let activeSensors = new Set();   // sensors known to have data (grow-only)
let discoveryLastRun = 0;
const DISCOVERY_TTL = 5 * 60 * 1000;  // re-check for new sensors every 5 minutes

const $ = (sel) => document.querySelector(sel);

function showModal(message) {
  $('#modal-message').textContent = message;
  $('#modal').showModal();
}

async function fetchJSON(url, options) {
  const response = await fetch(url, options);
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(data.error || response.statusText);
    error.status = response.status;
    throw error;
  }
  return data;
}

function formatLocal(tsMs) {
  const d = new Date(tsMs);
  return `${d.toLocaleDateString('en-CA')} ${d.toLocaleTimeString('en-GB')}`;
}

function formatTimeNow() {
  return new Date().toLocaleTimeString('en-GB');
}

function escapeHTML(value) {
  return String(value).replace(/[&<>"']/g, (char) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  })[char]);
}

async function fetchAdminJSON(url, options = {}) {
  try {
    return await fetchJSON(url, options);
  } catch (err) {
    if (err.status !== 401 || url.endsWith('/login')) {
      throw err;
    }
    adminState.csrfToken = null;
    adminState.loaded = false;
    await loginAdmin();
    const headers = {
      ...(options.headers || {}),
      'X-CSRF-Token': adminState.csrfToken,
    };
    return fetchJSON(url, {...options, headers});
  }
}


/* ---------- navigation ---------- */

async function showSection(name) {
  if (name !== 'admin' && adminState.dirty) {
    if (!window.confirm('You have unsaved config changes. Leave without saving?')) return;
  }
  document.querySelectorAll('.nav-btn').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.section === name);
  });
  $('#section-live').hidden = name !== 'live';
  $('#section-history').hidden = name !== 'history';
  $('#section-export').hidden = name !== 'export';
  $('#section-admin').hidden = name !== 'admin';
  if (name === 'live') {
    loadLiveConfig();
    startPolling();
  } else {
    stopPolling();
    if (name === 'history' && !state.lastResult) {
      await selectionUIReady;  // ensure UI is ready before querying
      if (Object.keys(getSelection()).length) runQuery();
    } else if (name === 'admin' && !adminState.loaded) {
      loadAdmin();
    }
    if (name === 'export' && !exportChunksLoaded) loadExportChunks();
  }
}

document.querySelectorAll('.nav-btn').forEach((btn) => {
  btn.addEventListener('click', () => showSection(btn.dataset.section));
});

async function loadAdminVisibility() {
  try {
    const data = await fetchJSON('/api/admin/visibility');
    $('#nav-admin').hidden = !data.visible;
  } catch {
    $('#nav-admin').hidden = true;
  }
}


/* ---------- live dashboard ---------- */

function startPolling() {
  if (pollTimer !== null) return;
  refreshLive();
  pollTimer = setInterval(refreshLive, pollInterval);
}

function setPollInterval(seconds) {
  if (!Number.isFinite(seconds) || seconds <= 0) return;
  const nextInterval = seconds * 1000;
  if (nextInterval === pollInterval) return;
  pollInterval = nextInterval;
  if (pollTimer !== null) {
    clearInterval(pollTimer);
    pollTimer = setInterval(refreshLive, pollInterval);
  }
}

async function loadLiveConfig() {
  try {
    const data = await fetchJSON('/api/config');
    setPollInterval(data.live_refresh);
  } catch {}
}

function stopPolling() {
  clearInterval(pollTimer);
  pollTimer = null;
}

async function refreshLive() {
  if (!Object.keys(state.sensors).length) {
    await selectionUIReady;  // ensure sensor metadata is ready before first render
  }
  // Full discovery every 5 minutes to detect newly active sensors.
  const isDiscovery = Date.now() - discoveryLastRun > DISCOVERY_TTL;
  if (isDiscovery) discoveryLastRun = Date.now();
  const url = (isDiscovery || !activeSensors.size)
    ? '/api/latest'
    : `/api/latest?sensors=${[...activeSensors].join(',')}`;
  $('#live-status').textContent = 'Loading\u2026';
  let latest;
  try {
    latest = await fetchJSON(url);
  } catch (err) {
    $('#live-status').textContent = `Error: ${err.message}`;
    return;
  }
  for (const sensor of Object.keys(latest.sensors)) activeSensors.add(sensor);
  $('#live-status').textContent = `Last update: ${formatTimeNow()}`;
  renderLiveCards(state.sensors, latest.sensors);
}

function renderLiveCards(sensors, latest) {
  const container = $('#live-cards');
  container.replaceChildren();
  for (const [sensor, info] of Object.entries(sensors)) {
    if (!activeSensors.has(sensor)) continue;  // skip sensors that never had data
    const reading = latest[sensor];
    const isActive = reading?.active ?? false;
    const card = document.createElement('div');
    card.className = isActive ? 'card active' : 'card';
    const rows = Object.entries(info.metrics).map(([metric, meta]) => {
      const value = reading?.[metric];
      const display = (value === null || value === undefined) ? '--'
        : (typeof value === 'number' ? value.toFixed(1) : value);
      const unit = meta.unit ? ` ${meta.unit}` : '';
      return `<tr><td title="${escapeHTML(meta.description || '')}">${meta.label}</td>
              <td class="value">${display}${unit}</td></tr>`;
    }).join('');
    const ts = reading ? formatLocal(Date.parse(reading.timestamp)) : 'no data';
    card.innerHTML = `
      <h2><span class="dot"></span>${info.name}</h2>
      <table>${rows}</table>
      <div class="ts">${ts}</div>`;
    container.appendChild(card);
  }
  if (!container.children.length) {
    container.innerHTML = '<p>No sensor data available.</p>';
  }
}


/* ---------- sensor + metric selection ---------- */

async function buildSelectionUI() {
  const [sensorsData, latestData] = await Promise.all([
    fetchJSON('/api/sensors'),
    fetchJSON('/api/latest'),   // discover which sensors have data
  ]);
  state.sensors = sensorsData.sensors;
  for (const sensor of Object.keys(latestData.sensors)) activeSensors.add(sensor);
  discoveryLastRun = Date.now();
  const fieldset = $('#sensor-selection');
  const sensorControls = {};  // sensor -> {sensorBtn, metricBtns: {metric -> btn}}
  for (const [sensor, info] of Object.entries(sensorsData.sensors)) {
    if (!activeSensors.has(sensor)) continue;  // skip sensors with no DB rows
    const reading = latestData.sensors[sensor];
    const isActive = reading?.active ?? false;
    const row = document.createElement('div');
    row.className = isActive ? 'sensor-row' : 'sensor-row stale';
    const sensorBtn = document.createElement('button');
    sensorBtn.type = 'button';
    sensorBtn.className = 'toggle sensor';
    sensorBtn.textContent = info.name;
    row.appendChild(sensorBtn);
    const metricBtns = [];
    const metricBtnMap = {};
    for (const [metric, meta] of Object.entries(info.metrics)) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'toggle';
      btn.textContent = meta.label;
      btn.title = meta.description || '';
      btn.disabled = true;
      btn.addEventListener('click', () => {
        btn.classList.toggle('on');
        const set = state.selection[sensor];
        if (btn.classList.contains('on')) set.add(metric); else set.delete(metric);
        savePrefs();
      });
      metricBtns.push([metric, btn]);
      metricBtnMap[metric] = btn;
      row.appendChild(btn);
    }
    sensorBtn.addEventListener('click', () => {
      const on = sensorBtn.classList.toggle('on');
      if (on) {
        state.selection[sensor] = new Set();
        metricBtns.forEach(([metric, btn]) => {
          btn.disabled = false;
          btn.classList.add('on');
          state.selection[sensor].add(metric);
        });
      } else {
        delete state.selection[sensor];
        metricBtns.forEach(([, btn]) => {
          btn.disabled = true;
          btn.classList.remove('on');
        });
      }
      savePrefs();
    });
    fieldset.appendChild(row);
    sensorControls[sensor] = {sensorBtn, metricBtns: metricBtnMap};
  }
  // restore saved selection, or auto-select all active (non-stale) sensors
  const prefs = loadPrefs();
  if (prefs.selection && Object.keys(prefs.selection).length) {
    for (const [sensor, savedMetrics] of Object.entries(prefs.selection)) {
      const ctrl = sensorControls[sensor];
      if (!ctrl) continue;  // sensor no longer available
      ctrl.sensorBtn.click();  // turn on sensor, enabling all its metrics
      const savedSet = new Set(savedMetrics);
      for (const [metric, btn] of Object.entries(ctrl.metricBtns)) {
        if (!savedSet.has(metric)) btn.click();  // turn off unsaved metrics
      }
    }
  } else {
    document.querySelectorAll('.sensor-row:not(.stale) .toggle.sensor').forEach((btn) => btn.click());
  }
}

function getSelection() {
  const selection = {};
  for (const [sensor, metrics] of Object.entries(state.selection)) {
    if (metrics.size) selection[sensor] = [...metrics];
  }
  return selection;
}


/* ---------- time range ---------- */

function clearQuickRangeHighlight() {
  document.querySelectorAll('.quick-range [data-range]').forEach((b) => b.classList.remove('on'));
  savePrefs();
}

function initTimePickers() {
  datePicker = flatpickr('#date-range', {mode: 'range', dateFormat: 'Y-m-d',
    onChange: clearQuickRangeHighlight});
  const timeOpts = {enableTime: true, noCalendar: true, time_24hr: true, dateFormat: 'H:i',
    onChange: clearQuickRangeHighlight};
  timeStartPicker = flatpickr('#time-start', timeOpts);
  timeEndPicker   = flatpickr('#time-end',   timeOpts);
}

function applyQuickRange(range) {
  const now = new Date();
  const pad = (n) => String(n).padStart(2, '0');
  timeStartPicker.clear();
  timeEndPicker.clear();
  if (range === 'all') {
    datePicker.clear();
  } else if (range === 'hour') {
    const start = new Date(now - 3600 * 1000);
    datePicker.setDate([start, now]);
    timeStartPicker.setDate(`${pad(start.getHours())}:${pad(start.getMinutes())}`);
    timeEndPicker.setDate(`${pad(now.getHours())}:${pad(now.getMinutes())}`);
  } else if (range === 'day') {
    const today = new Date(now); today.setHours(0, 0, 0, 0);
    datePicker.setDate([today, now]);
  } else if (range === 'week') {
    const weekAgo = new Date(now - 7 * 86400 * 1000);
    weekAgo.setHours(0, 0, 0, 0);
    datePicker.setDate([weekAgo, now]);
  } else if (range === 'month') {
    const monthAgo = new Date(now - 30 * 86400 * 1000);
    monthAgo.setHours(0, 0, 0, 0);
    datePicker.setDate([monthAgo, now]);
  }
  // highlight the active button
  document.querySelectorAll('.quick-range [data-range]').forEach((b) => {
    b.classList.toggle('on', b.dataset.range === range);
  });
  savePrefs();
}

function getTimeRange() {
  const startTime = $('#time-start').value;
  const endTime   = $('#time-end').value;
  let dates = datePicker ? datePicker.selectedDates : [];
  if (!dates.length) {
    if (!startTime && !endTime) return {start: null, end: null};
    // time entered without a date: default to today
    const today = new Date();
    today.setHours(0, 0, 0, 0);
    dates = [today];
  }
  const startDate = dates[0];
  const endDate   = dates[1] || dates[0];
  const combine = (date, timeStr) => {
    const d = new Date(date);
    const [h, m] = (timeStr || '00:00').split(':').map(Number);
    d.setHours(h, m, 0, 0);
    return d.toISOString().replace(/\.\d{3}Z$/, '+00:00');
  };
  const start = combine(startDate, startTime);
  let end;
  if (endTime) {
    end = combine(endDate, endTime);
  } else {
    // no end time: advance to next-day midnight so the whole last day is included
    const next = new Date(endDate);
    next.setDate(next.getDate() + 1);
    next.setHours(0, 0, 0, 0);
    end = next.toISOString().replace(/\.\d{3}Z$/, '+00:00');
  }
  return {start, end};
}


/* ---------- query + rendering ---------- */

async function runQuery() {
  const selection = getSelection();
  if (!Object.keys(selection).length) {
    showModal('Select at least one sensor and metric first.');
    return;
  }
  const {start, end} = getTimeRange();
  const body = {selection, limit: PLOT_LIMIT};
  if (start) body.start = start;
  if (end) body.end = end;
  $('#history-status').textContent = 'Loading\u2026';
  let data;
  try {
    data = await fetchJSON('/api/query', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body),
    });
  } catch (err) {
    $('#history-status').textContent = `Error: ${err.message}`;
    return;
  }
  state.lastResult = data;
  $('#history-status').textContent = `${data.count} datapoints`;
  renderResults();
}

function renderResults() {
  const container = $('#history-results');
  charts.forEach((c) => c.destroy());
  charts = [];
  container.replaceChildren();
  $('#view-mode-switch').hidden = true;
  if (!state.lastResult) return;
  const selection = getSelection();

  // shared x-axis bounds: use the selected time range when set, otherwise
  // span all data so every chart has the same x scale
  const {start, end} = getTimeRange();
  let xMin = start ? new Date(start).getTime() : undefined;
  let xMax = end   ? new Date(end).getTime()   : undefined;
  if (xMin === undefined || xMax === undefined) {
    const all = Object.values(state.lastResult).flatMap(d => d.timestamps || []);
    if (all.length) {
      if (xMin === undefined) xMin = Math.min(...all);
      if (xMax === undefined) xMax = Math.max(...all);
    }
  }

  for (const [sensor, metrics] of Object.entries(selection)) {
    const data = state.lastResult[sensor];
    if (!data) continue;
    // only render metrics that were actually fetched
    const available = metrics.filter(m => Array.isArray(data[m]));
    if (!available.length) continue;
    if (state.viewMode === 'plot') {
      for (const metric of available) {
        container.appendChild(makeChartBox(sensor, metric, data, xMin, xMax));
      }
    } else {
      container.appendChild(makeTableBox(sensor, available, data));
    }
  }
  $('#view-mode-switch').hidden = container.children.length === 0;
}

// Map timestamps/values to Chart.js {x,y} points, inserting a null sentinel
// between consecutive points whose interval exceeds `factor` × the median.
// Chart.js breaks the line on null values (spanGaps defaults to false).
function prepareData(timestamps, values, factor = 5) {
  const pts = timestamps.map((ts, i) => ({x: ts, y: values[i]}));
  if (pts.length < 2) return pts;
  const intervals = pts.slice(1).map((p, i) => p.x - pts[i].x);
  const median = [...intervals].sort((a, b) => a - b)[Math.floor(intervals.length / 2)];
  const threshold = median * factor;
  const result = [];
  for (let i = 0; i < pts.length; i++) {
    if (i > 0 && intervals[i - 1] > threshold)
      result.push({x: (pts[i - 1].x + pts[i].x) / 2, y: null});
    result.push(pts[i]);
  }
  return result;
}

async function loadExportChunks() {
  if (exportChunksLoading) return exportChunksLoading;
  exportChunksLoading = (async () => {
    await selectionUIReady;
    const sensors = [...activeSensors]
      .filter((sensor) => state.sensors[sensor]
        && Object.keys(state.sensors[sensor].metrics).length)
      .map((sensor) => [sensor, state.sensors[sensor]]);
    if (!sensors.length) {
      $('#export-chunks').replaceChildren();
      $('#export-status').textContent = 'No active sensors have data.';
      return;
    }
    $('#export-status').textContent = 'Loading sensor data…';
    try {
      const data = await fetchJSON('/api/chunks', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({sensors: sensors.map(([sensor]) => sensor)}),
      });
      const chunkCount = renderExportChunks(sensors, data.chunks);
      exportChunksLoaded = true;
      $('#export-status').textContent = `${sensors.length} active sensors, ${chunkCount} data chunks`;
    } catch (err) {
      $('#export-status').textContent = `Error loading chunks: ${err.message}`;
    }
  })();
  try {
    await exportChunksLoading;
  } finally {
    exportChunksLoading = null;
  }
}

function renderExportChunks(sensors, data) {
  const container = $('#export-chunks');
  container.replaceChildren();
  let chunkCount = 0;
  for (const [sensor, info] of sensors) {
    const metrics = Object.keys(info.metrics);
    const chunks = data[sensor] || [];
    chunkCount += chunks.length;

    const heading = document.createElement('h2');
    heading.textContent = info.name;
    container.appendChild(heading);
    const tableWrap = document.createElement('div');
    tableWrap.className = 'chunk-table-wrap';
    const table = document.createElement('table');
    table.className = 'chunk-table';
    const thead = document.createElement('thead');
    const header = document.createElement('tr');
    for (const title of ['Start', 'End', ...metrics.map((metric) => info.metrics[metric].label), 'CSV', 'JSON', 'Delete']) {
      const th = document.createElement('th');
      th.textContent = title;
      header.appendChild(th);
    }
    thead.appendChild(header);
    table.appendChild(thead);
    const tbody = document.createElement('tbody');
    chunks.forEach((chunk) => {
      const row = document.createElement('tr');
      for (const timestamp of [chunk.start_ms, chunk.end_ms]) {
        const cell = document.createElement('td');
        cell.textContent = formatLocal(timestamp);
        row.appendChild(cell);
      }
      for (const metric of metrics) {
        const cell = document.createElement('td');
        const checkbox = document.createElement('input');
        checkbox.type = 'checkbox';
        checkbox.checked = true;
        checkbox.dataset.metric = metric;
        checkbox.setAttribute('aria-label', `Include ${info.metrics[metric].label}`);
        cell.appendChild(checkbox);
        row.appendChild(cell);
      }
      for (const format of ['csv', 'json']) {
        const cell = document.createElement('td');
        const button = createChunkActionButton('download', `Download ${format.toUpperCase()}`);
        button.addEventListener('click', () => exportChunk(sensor, chunk, row, format));
        cell.appendChild(button);
        row.appendChild(cell);
      }
      const deleteCell = document.createElement('td');
      const deleteButton = createChunkActionButton('trash', 'Delete chunk', true);
      deleteButton.addEventListener('click', () => deleteChunk(sensor, chunk));
      deleteCell.appendChild(deleteButton);
      row.appendChild(deleteCell);
      tbody.appendChild(row);
    });
    table.appendChild(tbody);
    tableWrap.appendChild(table);
    container.appendChild(tableWrap);
    if (!chunks.length) {
      const empty = document.createElement('p');
      empty.textContent = 'No data chunks available.';
      container.appendChild(empty);
    }
  }
  return chunkCount;
}

function createChunkActionButton(icon, label, danger = false) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = `admin-cmd-btn chunk-action-btn${danger ? ' danger' : ''}`;
  button.title = label;
  button.setAttribute('aria-label', label);
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '2');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  svg.setAttribute('aria-hidden', 'true');
  const paths = icon === 'download'
    ? ['M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4', 'm7 10 5 5 5-5', 'M12 15V3']
    : ['M3 6h18', 'M8 6V4h8v2', 'm19 6-1 14H6L5 6', 'M10 11v6', 'M14 11v6'];
  for (const pathData of paths) {
    const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    path.setAttribute('d', pathData);
    svg.appendChild(path);
  }
  button.appendChild(svg);
  return button;
}

function selectedChunkMetrics(row) {
  return [...row.querySelectorAll('input[type="checkbox"]:checked')]
    .map((checkbox) => checkbox.dataset.metric);
}

async function exportChunk(sensor, chunk, row, format) {
  const metrics = selectedChunkMetrics(row);
  if (!metrics.length) {
    showModal('Select at least one reading to export.');
    return;
  }
  try {
    const response = await fetch('/api/export', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        selection: {[sensor]: metrics},
        start: chunk.start,
        end: chunk.end_exclusive,
        format,
      }),
    });
    if (!response.ok) {
      const result = await response.json();
      throw new Error(result.error || response.statusText);
    }
    downloadBlob(await response.blob(), `${sensor}_${formatLocal(chunk.start).replace(/[^0-9]/g, '')}_${format}.${format}`,
                 response.headers.get('Content-Type'));
  } catch (err) {
    showModal(`Export failed: ${err.message}`);
  }
}

async function deleteChunk(sensor, chunk) {
  const sensorName = state.sensors[sensor].name;
  if (!window.confirm(`Delete ${sensorName} data from ${formatLocal(chunk.start)} to ${formatLocal(chunk.end)}? This cannot be undone.`)) return;
  try {
    const visibility = await fetchJSON('/api/admin/visibility');
    if (!visibility.enabled) throw new Error('Data deletion is disabled by the administrator.');
    if (!visibility.secure) adminState.csrfToken = visibility.csrf_token;
    const result = await fetchAdminJSON('/api/admin/data/delete', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(adminState.csrfToken ? {'X-CSRF-Token': adminState.csrfToken} : {}),
      },
      body: JSON.stringify({
        sensors: [sensor],
        start: chunk.start,
        end: chunk.end_exclusive,
      }),
    });
    showModal(`Deleted ${result.total} readings.`);
    exportChunksLoaded = false;
    await loadExportChunks();
  } catch (err) {
    showModal(`Delete failed: ${err.message}`);
  }
}

function makeChartBox(sensor, metric, data, xMin, xMax) {
  const info = state.sensors[sensor];
  const meta = info.metrics[metric];
  const label = meta.unit ? `${meta.label} (${meta.unit})` : meta.label;
  const box = document.createElement('div');
  box.className = 'chart-box';
  box.innerHTML = `<h3>${info.name} — ${label}</h3><div class="chart-wrap"><canvas></canvas></div>`;
  box.querySelector('h3').title = meta.description || '';
  const dataset = {
    label,
    data: prepareData(data.timestamps, data[metric]),
    borderColor: CHART_COLORS[0],
    backgroundColor: CHART_COLORS[0],
    pointRadius: 0,
    borderWidth: 1.5,
  };
  const chart = new Chart(box.querySelector('canvas'), {
    type: 'line',
    data: {datasets: [dataset]},
    options: {
      animation: false,
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        x: {
          type: 'time',
          ...(xMin !== undefined && {min: xMin}),
          ...(xMax !== undefined && {max: xMax}),
          time: {
            tooltipFormat: 'yyyy-MM-dd HH:mm:ss',
            displayFormats: {
              millisecond: 'HH:mm:ss.SSS',
              second:      'HH:mm:ss',
              minute:      'HH:mm',
              hour:        'HH:mm',
              day:         'yyyy-MM-dd',
              week:        'yyyy-MM-dd',
              month:       'yyyy-MM',
              year:        'yyyy',
            },
          },
          ticks: {
            color: '#8899aa',
            maxTicksLimit: 10,
            major: {enabled: true},
            font: (ctx) => ctx.tick?.major ? {weight: 'bold'} : {},
          },
          grid: {color: '#2e3946'},
        },
        y: {ticks: {color: '#8899aa'}, grid: {color: '#2e3946'}},
      },
      interaction: {mode: 'nearest', intersect: false},
      plugins: {
        legend: {display: false},
        tooltip: {mode: 'nearest', intersect: false},
      },
    },
  });
  charts.push(chart);
  return box;
}

function makeTableBox(sensor, metrics, data) {
  const info = state.sensors[sensor];
  const box = document.createElement('div');
  box.className = 'table-box';
  const headers = metrics.map((m) => {
    const {label, unit, description} = info.metrics[m];
    const text = unit ? `${label} (${unit})` : label;
    return `<th title="${escapeHTML(description || '')}">${text}</th>`;
  }).join('');
  const rows = data.timestamps.map((ts, i) => {
    const cells = metrics.map((m) => `<td>${data[m][i] ?? ''}</td>`).join('');
    return `<tr><td>${formatLocal(ts)}</td>${cells}</tr>`;
  }).join('');
  box.innerHTML = `<h3>${info.name}</h3>
    <div class="table-scroll"><table><thead><tr><th>Timestamp</th>${headers}</tr></thead>
    <tbody>${rows}</tbody></table></div>`;
  return box;
}


/* ---------- export ---------- */

function downloadBlob(content, filename, mimetype) {
  const blob = new Blob([content], {type: mimetype});
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 0);
}

function formatCsvCell(value) {
  // escape CSV delimiters and round numeric values to six decimal places
  const text = value == null ? '' :
    typeof value === 'number' && Number.isFinite(value) ?
      value.toFixed(6) : String(value);
  return /[",\r\n]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
}

function exportVisible() {
  // export the currently displayed (decimated) data, client-side
  if (!state.lastResult) {
    showModal('Run a query first.');
    return;
  }
  const format = $('#export-format').value;
  const selection = getSelection();
  if (format === 'json') {
    const {count, ...data} = state.lastResult;
    downloadBlob(JSON.stringify(data, null, 1),
                 'sensor_data.json', 'application/json');
    return;
  }
  const allMetrics = [...new Set(Object.values(selection).flat())].sort();
  const lines = [['sensor', 'timestamp_utc', ...allMetrics].join(',')];
  const rows = [];
  for (const [sensor, metrics] of Object.entries(selection)) {
    const data = state.lastResult[sensor];
    if (!data) continue;
    data.timestamps.forEach((ts, i) => {
      const values = allMetrics.map(
        (m) => metrics.includes(m) ? (data[m][i] ?? '') : '');
      rows.push({timestampMs: ts, sensor, values});
    });
  }
  rows.sort((a, b) => a.timestampMs - b.timestampMs ||
    (a.sensor < b.sensor ? -1 : a.sensor > b.sensor ? 1 : 0));
  for (const {timestampMs, sensor, values} of rows) {
    const timestamp = new Date(timestampMs).toISOString()
      .replace('T', ' ').replace(/\.\d{3}Z$/, '');
    lines.push([sensor, timestamp, ...values].map(formatCsvCell).join(','));
  }
  downloadBlob(lines.join('\n'), 'sensor_data.csv', 'text/csv');
}

async function exportFull() {
  // export all rows in the time range, from the server (no decimation)
  const selection = getSelection();
  if (!Object.keys(selection).length) {
    showModal('Select at least one sensor and metric first.');
    return;
  }
  const format = $('#export-format').value;
  const {start, end} = getTimeRange();
  const body = {selection, format};
  if (start) body.start = start;
  if (end) body.end = end;
  const response = await fetch('/api/export', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body),
  });
  if (!response.ok) {
    const data = await response.json();
    showModal(`Export failed: ${data.error || response.statusText}`);
    return;
  }
  downloadBlob(await response.blob(), `sensor_data.${format}`,
               response.headers.get('Content-Type'));
}


/* ---------- admin ---------- */

const adminState = {
  loaded: false,
  schema: [],
  values: {},
  i2cDevices: null,          // list of I2C-detected device names, or null if unavailable
  adminEnabled: false,
  adminSecure: true,
  csrfToken: null,
  dirty: false,              // true when config form has unsaved edits
};

async function loadAdmin() {
  try {
    const visibility = await fetchJSON('/api/admin/visibility');
    adminState.adminEnabled = visibility.enabled;
    adminState.adminSecure = visibility.secure;
    if (!visibility.enabled) return;
    if (visibility.secure && !adminState.csrfToken) await loginAdmin();
    if (!visibility.secure) adminState.csrfToken = visibility.csrf_token;
    const showCommands = visibility.allow_commands || visibility.allow_power;
    $('#admin-commands-panel').hidden = !showCommands;
    const tasks = [loadAdminConfig()];
    if (showCommands) tasks.push(loadAdminCommands());
    if ((await Promise.all(tasks)).some((loaded) => !loaded)) return;
    adminState.loaded = true;
    $('#btn-admin-logout').hidden = !visibility.secure;
  } catch (err) {
    $('#admin-config-status').textContent = `Admin unavailable: ${err.message}`;
  }
}

async function loginAdmin() {
  const modal = $('#admin-login-modal');
  const form = $('#admin-login-form');
  const passwordInput = $('#admin-password');
  const errorEl = $('#admin-login-error');
  errorEl.hidden = true;
  passwordInput.value = '';
  modal.showModal();
  passwordInput.focus();
  return new Promise((resolve, reject) => {
    const finish = (callback) => {
      form.removeEventListener('submit', submit);
      $('#btn-admin-login-cancel').removeEventListener('click', cancel);
      modal.removeEventListener('cancel', cancel);
      modal.close();
      callback();
    };
    const cancel = () => finish(() => reject(new Error('Admin login cancelled.')));
    modal.addEventListener('cancel', cancel);
    async function submit(event) {
      event.preventDefault();
      try {
        const data = await fetchJSON('/api/admin/login', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({password: passwordInput.value}),
        });
        adminState.csrfToken = data.csrf_token;
        finish(resolve);
      } catch (err) {
        errorEl.textContent = err.message;
        errorEl.hidden = false;
        passwordInput.select();
      }
    }
    form.addEventListener('submit', submit);
    $('#btn-admin-login-cancel').addEventListener('click', cancel);
  });
}

async function logoutAdmin() {
  try {
    await fetchJSON('/api/admin/logout', {
      method: 'POST',
      headers: {'X-CSRF-Token': adminState.csrfToken || ''},
    });
  } finally {
    adminState.loaded = false;
    adminState.csrfToken = null;
    setDirty(false);
    $('#btn-admin-logout').hidden = true;
    showSection('live');
  }
}

async function loadAdminConfig() {
  const statusEl = $('#admin-config-status');
  statusEl.textContent = 'Loading\u2026';
  try {
    const data = await fetchAdminJSON('/api/admin/config');
    adminState.schema = data.schema;
    adminState.values = data.values;
    adminState.i2cDevices = data.i2c_devices ?? null;
    renderConfigForm();
    statusEl.textContent = data.user_config_exists ? `Config: ${data.user_config_path}` : '';
    $('#admin-no-config-hint').hidden = data.user_config_exists;
    setDirty(false);
    markActiveSensors();
    return true;
  } catch (err) {
    statusEl.textContent = `Error: ${err.message}`;
    return false;
  }
}

function setDirty(dirty) {
  adminState.dirty = dirty;
  $('#admin-dirty-warning').hidden = !dirty;
}

// Mark which sensors are detected on the I2C bus: undetected = dimmed.
// Uses the i2c_devices list returned by GET /api/admin/config (null if not on RPi).
function markActiveSensors() {
  const sensorDiv = document.getElementById('cfg-sensors');
  if (!sensorDiv || !adminState.i2cDevices) return;
  const connected = new Set(adminState.i2cDevices);
  for (const lbl of sensorDiv.querySelectorAll('.admin-config-check-label')) {
    const cb = lbl.querySelector('input[type="checkbox"]');
    if (!cb) continue;
    if (connected.has(cb.value)) {
      lbl.title = 'Detected on I2C bus';
    } else {
      lbl.classList.add('sensor-undetected');
      lbl.title = 'Not detected on I2C bus';
    }
  }
}

function renderConfigForm() {
  const form = $('#admin-config-form');
  form.replaceChildren();
  const groups = {};
  for (const field of adminState.schema) {
    (groups[field.group] ??= []).push(field);
  }
  for (const [group, fields] of Object.entries(groups)) {
    const fs = document.createElement('fieldset');
    fs.className = 'admin-config-group';
    const legend = document.createElement('legend');
    legend.textContent = group;
    fs.appendChild(legend);
    for (const field of fields) {
      const row = document.createElement('div');
      row.className = 'admin-config-row';
      const label = document.createElement('label');
      label.className = 'admin-config-label';
      label.append(field.name);
      const checkboxGroup = field.type === 'list' && field.options?.length;
      if (checkboxGroup) {
        label.id = `cfg-${field.name}-label`;
      } else {
        label.htmlFor = `cfg-${field.name}`;
      }
      if (field.description) {
        const help = document.createElement('span');
        help.className = 'admin-config-help';
        help.textContent = '?';
        help.title = field.description;
        label.appendChild(help);
      }
      row.appendChild(label);
      row.appendChild(makeConfigInput(field));
      fs.appendChild(row);
    }
    form.appendChild(fs);
  }
}

function makeConfigInput(field) {
  const val = adminState.values[field.name];
  const id = `cfg-${field.name}`;
  if (field.type === 'bool') {
    // Text-labelled toggle matching the Plot/Table convention:
    // left label = unchecked state → True on left, False on right.
    // inp.checked is INVERTED so that unchecked (dot-left) = True.
    const wrapper = document.createElement('div');
    wrapper.className = 'admin-bool-toggle';
    const inp = document.createElement('input');
    inp.type = 'checkbox'; inp.id = id; inp.name = field.name;
    inp.checked = !val;   // invert: unchecked = True (dot left)
    const sw = document.createElement('label');
    sw.className = 'switch'; sw.htmlFor = id;
    sw.append(inp, Object.assign(document.createElement('span'), {className: 'slider'}));
    wrapper.append(
      Object.assign(document.createElement('span'), {textContent: 'True'}),
      sw,
      Object.assign(document.createElement('span'), {textContent: 'False'}),
    );
    return wrapper;
  }
  if (field.type === 'literal') {
    const sel = document.createElement('select');
    sel.id = id; sel.name = field.name;
    sel.className = 'admin-config-input';
    for (const opt of field.options || []) {
      const o = document.createElement('option');
      o.value = opt; o.textContent = opt;
      if (opt === val) o.selected = true;
      sel.appendChild(o);
    }
    return sel;
  }
  if (field.type === 'list' && field.options && field.options.length) {
    const div = document.createElement('div');
    div.className = 'admin-config-checkboxes'; div.id = id;
    div.setAttribute('role', 'group');
    div.setAttribute('aria-labelledby', `${id}-label`);
    const checked = new Set(Array.isArray(val) ? val : []);
    for (const opt of field.options) {
      const lbl = document.createElement('label');
      lbl.className = 'admin-config-check-label';
      const cb = document.createElement('input');
      cb.type = 'checkbox'; cb.value = opt; cb.checked = checked.has(opt);
      lbl.append(cb, document.createTextNode(opt));
      div.appendChild(lbl);
    }
    return div;
  }
  if (field.type === 'multiline_str') {
    const ta = document.createElement('textarea');
    ta.id = id; ta.name = field.name;
    ta.className = 'admin-config-textarea';
    ta.value = val ?? '';
    ta.spellcheck = false;
    return ta;
  }
  const inp = document.createElement('input');
  inp.id = id; inp.name = field.name;
  inp.className = 'admin-config-input';
  if (field.type === 'list') {
    inp.type = 'text';
    inp.value = Array.isArray(val) ? val.join(', ') : (val ?? '');
    inp.placeholder = 'comma-separated values';
  } else if (field.type === 'int') {
    inp.type = 'number'; inp.step = '1'; inp.value = val ?? '';
  } else if (field.type === 'float') {
    inp.type = 'number'; inp.step = 'any'; inp.value = val ?? '';
  } else {
    inp.type = 'text'; inp.value = val ?? '';
    if (field.type === 'nullable_str') inp.placeholder = 'leave empty for None';
  }
  return inp;
}

function collectConfigFields() {
  const fields = {};
  for (const field of adminState.schema) {
    const el = document.getElementById(`cfg-${field.name}`);
    if (!el) continue;
    if (field.type === 'bool') {
      fields[field.name] = !el.checked;   // invert back: unchecked = True
    } else if (field.type === 'list' && field.options && field.options.length) {
      fields[field.name] = [...el.querySelectorAll('input[type="checkbox"]:checked')]
        .map((cb) => cb.value);
    } else if (field.type === 'literal') {
      fields[field.name] = el.value;
    } else if (field.type === 'list') {
      fields[field.name] = el.value.split(',').map((s) => s.trim()).filter(Boolean);
    } else if (field.type === 'int') {
      if (!el.value.trim()) continue;
      const v = Number(el.value);
      if (!Number.isInteger(v)) {
        throw new Error(`${field.name} must be a whole number.`);
      }
      fields[field.name] = v;
    } else if (field.type === 'float') {
      if (!el.value.trim()) continue;
      const v = parseFloat(el.value);
      if (!isNaN(v)) fields[field.name] = v;
    } else if (field.type === 'nullable_str') {
      fields[field.name] = el.value.trim() ? el.value : null;
    } else {
      fields[field.name] = el.value;
    }
  }
  return fields;
}

async function saveAdminConfig() {
  const saveStatus = $('#admin-save-status');
  saveStatus.textContent = 'Saving\u2026';
  try {
    const body = {fields: collectConfigFields()};
    const data = await fetchAdminJSON('/api/admin/config', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(adminState.csrfToken ? {'X-CSRF-Token': adminState.csrfToken} : {}),
      },
      body: JSON.stringify(body),
    });
    saveStatus.textContent = data.message || 'Saved.';
    const applyHint = $('#admin-apply-hint');
    if (data.related_commands?.length) {
      applyHint.textContent = `Run after saving: ${data.related_commands.join(', ')}`;
      applyHint.hidden = false;
    } else {
      applyHint.textContent = '';
      applyHint.hidden = true;
    }
    await loadAdminConfig();  // refresh to show canonical values
  } catch (err) {
    saveStatus.textContent = `Error: ${err.message}`;
  }
}

async function loadAdminCommands() {
  try {
    const data = await fetchAdminJSON('/api/admin/commands');
    renderCommandGroups(data.commands, data.group_order);
    return true;
  } catch (err) {
    $('#admin-commands-status').textContent = `Error loading commands: ${err.message}`;
    return false;
  }
}

function renderCommandGroups(commands, groupOrder) {
  const container = $('#admin-command-groups');
  container.replaceChildren();
  const appendCommandButton = (parent, cmd, meta, isPowerCommand) => {
    const btn = document.createElement('button');
    btn.className = 'admin-cmd-btn' +
      (meta.needs_root ? ' needs-root' : '') +
      (isPowerCommand ? ' danger' : '');
    btn.textContent = isPowerCommand
      ? (cmd === 'reboot' ? 'Restart' : 'Shut down')
      : cmd;
    btn.title = meta.doc + (meta.args_hint ? `\nArgs: ${meta.args_hint}` : '');
    btn.disabled = Boolean(meta.disabled);
    btn.addEventListener('click', () => isPowerCommand
      ? runAdminPower(cmd, btn)
      : runAdminCommand(cmd, meta, btn));
    parent.appendChild(btn);
  };
  const orderedGroups = [
    ...groupOrder.filter((group) => Object.hasOwn(commands, group)),
    ...Object.keys(commands).filter((group) => !groupOrder.includes(group)),
  ];
  for (const group of orderedGroups) {
    const cmds = commands[group];
    const section = document.createElement('div');
    section.className = 'admin-cmd-group' + (group === 'Power' ? ' admin-cmd-group-power' : '');
    const h3 = document.createElement('h3');
    h3.textContent = group;
    section.appendChild(h3);
    const btns = document.createElement('div');
    btns.className = 'admin-cmd-btns';
    const commandNames = new Set(Object.keys(cmds));
    const renderedCommands = new Set();
    for (const [cmd, meta] of Object.entries(cmds)) {
      if (renderedCommands.has(cmd)) continue;
      const setupCmd = cmd.startsWith('setup-') ? cmd :
        (cmd.startsWith('teardown-') ? `setup-${cmd.slice('teardown-'.length)}` : null);
      const teardownCmd = setupCmd ? `teardown-${setupCmd.slice('setup-'.length)}` : null;
      if (setupCmd && teardownCmd && commandNames.has(setupCmd) && commandNames.has(teardownCmd)) {
        const pair = document.createElement('div');
        pair.className = 'admin-cmd-pair';
        appendCommandButton(pair, setupCmd, cmds[setupCmd], false);
        appendCommandButton(pair, teardownCmd, cmds[teardownCmd], false);
        btns.appendChild(pair);
        renderedCommands.add(setupCmd);
        renderedCommands.add(teardownCmd);
      } else {
        appendCommandButton(btns, cmd, meta, group === 'Power');
        renderedCommands.add(cmd);
      }
    }
    section.appendChild(btns);
    container.appendChild(section);
  }
}

const CONFIRM_CMDS = new Set([
  'teardown-sensors', 'teardown-display', 'teardown-siobridge',
  'teardown-csvwriter', 'teardown-sqlwriter', 'teardown-mosquitto',
  'teardown-frontend', 'teardown-flask', 'teardown-nginx', 'teardown-hotspot',
  'teardown-wifi',
]);

function commandArgs(cmd, meta) {
  const params = meta.params || [];
  if (!params.length) return Promise.resolve([]);
  const modal = $('#admin-command-modal');
  const form = $('#admin-command-form');
  const fields = $('#admin-command-fields');
  const errorEl = $('#admin-command-form-error');
  $('#admin-command-form-title').textContent = cmd;
  $('#admin-command-form-description').textContent = meta.doc || '';
  fields.replaceChildren();
  errorEl.hidden = true;
  for (const param of params) {
    const wrapper = document.createElement('div');
    wrapper.className = 'admin-command-field';
    const label = document.createElement('label');
    label.htmlFor = `admin-arg-${param.name}`;
    label.textContent = param.name + (param.required ? ' (required)' : '');
    const input = document.createElement('input');
    input.id = label.htmlFor;
    input.name = param.name;
    input.type = param.secret ? 'password' :
      (param.type === 'int' || param.type === 'float' ? 'number' : 'text');
    if (param.type === 'float') input.step = 'any';
    if (param.type === 'int') input.step = '1';
    if (param.required) input.required = true;
    if (param.default !== null && param.default !== undefined) {
      input.value = param.default;
    }
    wrapper.append(label, input);
    fields.appendChild(wrapper);
  }
  modal.showModal();
  fields.querySelector('input')?.focus();
  return new Promise((resolve) => {
    const cancelButton = $('#btn-admin-command-cancel');
    const finish = (value) => {
      form.removeEventListener('submit', submit);
      cancelButton.removeEventListener('click', cancel);
      modal.removeEventListener('cancel', cancel);
      modal.close();
      resolve(value);
    };
    const cancel = () => finish(null);
    async function submit(event) {
      event.preventDefault();
      const values = [...fields.querySelectorAll('input')].map((input) => input.value.trim());
      if (params.some((param, index) => param.required && !values[index])) {
        errorEl.textContent = 'Complete all required fields.';
        errorEl.hidden = false;
        return;
      }
      while (values.length && !values.at(-1)) values.pop();
      finish(values);
    }
    form.addEventListener('submit', submit);
    cancelButton.addEventListener('click', cancel);
    modal.addEventListener('cancel', cancel);
  });
}

async function runAdminCommand(cmd, meta, btn) {
  const extra_args = await commandArgs(cmd, meta);
  if (extra_args === null) return;
  if (CONFIRM_CMDS.has(cmd)) {
    if (!window.confirm(`Run "${cmd}"?\nThis may interrupt running services.`)) return;
  }

  const statusEl = $('#admin-commands-status');
  statusEl.textContent = `Running: ${cmd}\u2026`;
  btn.disabled = true;
  const outputWrap = $('#admin-output-wrap');
  const outputEl = $('#admin-output');
  outputWrap.hidden = false;
  $('#admin-output-title').textContent = cmd;
  outputEl.textContent = '\u2026running\u2026';

  try {
    const data = await fetchAdminJSON('/api/admin/run', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(adminState.csrfToken ? {'X-CSRF-Token': adminState.csrfToken} : {}),
      },
      body: JSON.stringify({cmd, args: extra_args}),
    });
    const out = [data.stdout,
                 data.stderr ? `--- stderr ---\n${data.stderr}` : '']
      .filter(Boolean).join('\n');
    outputEl.textContent = out || '(no output)';
    statusEl.textContent = data.success
      ? `\u2713 ${cmd} completed.`
      : `\u2717 ${cmd} failed \u2014 see output below.`;
  } catch (err) {
    outputEl.textContent = err.message;
    statusEl.textContent = `Error running ${cmd}.`;
  } finally {
    btn.disabled = false;
  }
}

// Dirty tracking: any edit to the config form marks unsaved changes.
$('#admin-config-form').addEventListener('input',  () => setDirty(true));
$('#admin-config-form').addEventListener('change', () => setDirty(true));

async function runAdminPower(action, button) {
  const label = action === 'reboot' ? 'restart' : 'shut down';
  if (!window.confirm(`Are you sure you want to ${label} the system?`)) return;
  const statusEl = $('#admin-commands-status');
  statusEl.textContent = `${label === 'restart' ? 'Restarting' : 'Shutting down'}\u2026`;
  const buttons = [...button.closest('.admin-cmd-group').querySelectorAll('button')];
  buttons.forEach((powerButton) => { powerButton.disabled = true; });
  try {
    const data = await fetchAdminJSON('/api/admin/power', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(adminState.csrfToken ? {'X-CSRF-Token': adminState.csrfToken} : {}),
      },
      body: JSON.stringify({action}),
    });
    statusEl.textContent = data.success
      ? `Command sent -- the system should ${label} shortly.`
      : `\u2717 Failed to ${label}: ${data.stderr || '(no output)'}`;
  } catch (err) {
    statusEl.textContent = `Error: ${err.message}`;
  } finally {
    buttons.forEach((powerButton) => { powerButton.disabled = false; });
  }
}

$('#btn-save-config').addEventListener('click', saveAdminConfig);
$('#btn-admin-logout').addEventListener('click', logoutAdmin);
$('#btn-clear-output').addEventListener('click', () => {
  $('#admin-output').textContent = '';
  $('#admin-output-wrap').hidden = true;
});


/* ---------- init ---------- */

$('#view-mode-toggle').addEventListener('change', (e) => {
  state.viewMode = e.target.checked ? 'table' : 'plot';
  renderResults();
  savePrefs();
});

$('#btn-query').addEventListener('click', runQuery);
$('#btn-export-visible').addEventListener('click', exportVisible);
$('#btn-export-full').addEventListener('click', exportFull);
$('#btn-refresh-chunks').addEventListener('click', () => {
  exportChunksLoaded = false;
  loadExportChunks();
});

document.querySelectorAll('.quick-range [data-range]').forEach((btn) => {
  btn.addEventListener('click', () => applyQuickRange(btn.dataset.range));
});

initTimePickers();
loadAdminVisibility();
// restore view mode and quick range; suppress saves until selection is also restored
_restoringPrefs = true;
const {viewMode: _savedViewMode, quickRange: _savedQuickRange} = loadPrefs();
if (_savedViewMode) {
  state.viewMode = _savedViewMode;
  $('#view-mode-toggle').checked = _savedViewMode === 'table';
}
if (_savedQuickRange) applyQuickRange(_savedQuickRange);
_restoringPrefs = false;
selectionUIReady = buildSelectionUI()
  .catch((err) => {
    $('#history-status').textContent = `Error loading sensors: ${err.message}`;
  });
loadLiveConfig();
startPolling();
window.addEventListener('beforeunload', (e) => {
  if (adminState.dirty) { e.preventDefault(); e.returnValue = ''; }
});
