'use strict';
(() => {
  const root = document.querySelector('#analytics-root');
  if (!root) return;

  const SVG_NS = 'http://www.w3.org/2000/svg';
  const FOREST = '#263c2b';
  const ACTION = '#bc4319';
  const GRID = '#e5e0d5';
  const MUTED = '#5d635b';

  const form = document.querySelector('#analytics-filter-form');
  const rangeInput = document.querySelector('#analytics-range-input');
  const startInput = document.querySelector('#analytics-start');
  const endInput = document.querySelector('#analytics-end');
  const apiUrl = root.dataset.analyticsApi || '/api/admin/analytics';

  function svgEl(tag, attrs, text) {
    const el = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        el.setAttribute(k, String(v));
      }
    }
    if (text !== undefined && text !== null) el.textContent = String(text);
    return el;
  }

  function td(text, cls) {
    const cell = document.createElement('td');
    if (cls) cell.className = cls;
    cell.textContent = String(text);
    return cell;
  }

  function renderEmptyChart(box, message) {
    box.replaceChildren();
    const p = document.createElement('p');
    p.className = 'chart-empty';
    p.textContent = message;
    box.append(p);
  }

  function drawWindowChart(box, rows) {
    if (!rows || !rows.length) {
      renderEmptyChart(box, 'No orders in this range.');
      return;
    }
    const W = 560, H = 220, padL = 34, padR = 14, padT = 22, padB = 46;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const maxVal = Math.max(1, ...rows.map((r) => Number(r.orders) || 0));
    const svg = svgEl('svg', { viewBox: `0 0 ${W} ${H}`, class: 'chart-svg', 'aria-hidden': 'true' });

    const steps = Math.min(4, maxVal);
    for (let i = 0; i <= steps; i++) {
      const y = padT + (plotH * i) / steps;
      svg.append(svgEl('line', { x1: padL, y1: y, x2: W - padR, y2: y, stroke: GRID, 'stroke-width': 1 }));
      const tick = Math.round(maxVal * (1 - i / steps));
      svg.append(svgEl('text', { x: padL - 6, y: y + 4, 'text-anchor': 'end', fill: MUTED, 'font-size': 10 }, tick));
    }

    const step = plotW / rows.length;
    const barW = Math.max(8, Math.min(34, step * 0.62));
    rows.forEach((row, idx) => {
      const val = Number(row.orders) || 0;
      const barH = (val / maxVal) * plotH;
      const x = padL + idx * step + (step - barW) / 2;
      const y = padT + plotH - barH;
      const rect = svgEl('rect', {
        x: x.toFixed(1),
        y: y.toFixed(1),
        width: barW.toFixed(1),
        height: Math.max(1, barH).toFixed(1),
        rx: 4,
        fill: val === maxVal ? ACTION : FOREST,
      });
      rect.append(svgEl('title', {}, `${row.label}: ${val} orders (${row.value_label})`));
      svg.append(rect);

      if (rows.length <= 16 || val === maxVal) {
        svg.append(svgEl('text', {
          x: (x + barW / 2).toFixed(1),
          y: Math.max(12, y - 5).toFixed(1),
          'text-anchor': 'middle',
          fill: FOREST,
          'font-size': 10,
          'font-weight': 700,
        }, val));
      }

      if (rows.length <= 10 || idx % Math.ceil(rows.length / 8) === 0) {
        const shortLabel = String(row.label || '').replace(/^\d{1,2}\s+\w+\s*·\s*/, '');
        svg.append(svgEl('text', {
          x: (x + barW / 2).toFixed(1),
          y: H - 14,
          'text-anchor': 'middle',
          fill: MUTED,
          'font-size': 9.5,
        }, shortLabel.slice(0, 10)));
      }
    });

    box.replaceChildren(svg);
  }

  function drawItemsChart(box, rows) {
    const items = (rows || []).slice(0, 8);
    if (!items.length) {
      renderEmptyChart(box, 'No ordered items in this range.');
      return;
    }
    const rowH = 28, padL = 148, padR = 54, padT = 8, padB = 8;
    const W = 560;
    const H = padT + padB + items.length * rowH;
    const plotW = W - padL - padR;
    const maxVal = Math.max(1, ...items.map((r) => Number(r.portions) || 0));
    const svg = svgEl('svg', { viewBox: `0 0 ${W} ${H}`, class: 'chart-svg', 'aria-hidden': 'true' });

    items.forEach((row, idx) => {
      const y = padT + idx * rowH;
      const val = Number(row.portions) || 0;
      const barW = Math.max(2, (val / maxVal) * plotW);
      const name = String(row.name || '');
      const label = name.length > 20 ? name.slice(0, 19) + '…' : name;

      svg.append(svgEl('text', { x: padL - 8, y: y + 17, 'text-anchor': 'end', fill: '#171917', 'font-size': 11, 'font-weight': 600 }, label));
      svg.append(svgEl('rect', { x: padL, y: y + 5, width: plotW, height: 16, rx: 4, fill: '#f1efe8' }));
      const bar = svgEl('rect', { x: padL, y: y + 5, width: barW.toFixed(1), height: 16, rx: 4, fill: idx === 0 ? ACTION : FOREST });
      bar.append(svgEl('title', {}, `${name}: ${val} portions (${row.value_label})`));
      svg.append(bar);
      svg.append(svgEl('text', { x: padL + barW + 6, y: y + 17, fill: FOREST, 'font-size': 10.5, 'font-weight': 700 }, val));
    });

    box.replaceChildren(svg);
  }

  function updateTable(selector, rows, cols, emptyText) {
    const tbody = document.querySelector(selector + ' tbody');
    if (!tbody) return;
    tbody.replaceChildren();
    if (!rows || !rows.length) {
      const tr = document.createElement('tr');
      const cell = td(emptyText, 'muted');
      cell.colSpan = cols.length;
      tr.append(cell);
      tbody.append(tr);
      return;
    }
    for (const row of rows) {
      const tr = document.createElement('tr');
      for (const key of cols) tr.append(td(row[key] ?? ''));
      tbody.append(tr);
    }
  }

  function updateKpis(data) {
    const s = data.summary || {};
    const setText = (sel, value) => {
      for (const node of document.querySelectorAll(sel)) node.textContent = String(value);
    };
    setText('[data-analytics-range-label]', data.range_label || '');
    setText('[data-kpi="total_orders"]', s.total_orders ?? 0);
    setText('[data-kpi="collected_value_label"]', s.collected_value_label || '₹0');

    const hasSamples = Number(s.prep_samples) > 0;
    setText('[data-kpi="avg_prep"]', hasSamples && s.avg_prep_minutes !== null ? `${Number(s.avg_prep_minutes).toFixed(1)} min` : 'No samples yet');
    setText('[data-kpi="median_prep"]', hasSamples && s.median_prep_minutes !== null ? `${Number(s.median_prep_minutes).toFixed(1)} min` : 'No samples yet');
    setText('[data-kpi="prep_samples"]', `${s.prep_samples ?? 0} ${s.prep_samples === 1 ? 'sample' : 'samples'}`);

    if (rangeInput && data.range) rangeInput.value = data.range;
    if (startInput && data.start_date) startInput.value = data.start_date;
    if (endInput && data.end_date) endInput.value = data.end_date;

    for (const link of document.querySelectorAll('[data-range-preset]')) {
      const active = link.dataset.rangePreset === data.range;
      link.classList.toggle('primary', active);
      link.classList.toggle('secondary', !active);
    }
  }

  function renderAll(data) {
    updateKpis(data);
    const winBox = document.querySelector('[data-chart="windows"]');
    const itemsBox = document.querySelector('[data-chart="items"]');
    if (winBox) drawWindowChart(winBox, data.by_window || []);
    if (itemsBox) drawItemsChart(itemsBox, data.top_items || []);
    updateTable('[data-chart-table="windows"]', data.by_window, ['label', 'orders', 'value_label'], 'No orders in this range.');
    updateTable('[data-chart-table="items"]', data.top_items, ['name', 'category', 'portions', 'value_label'], 'No ordered items in this range.');
    updateTable('[data-chart-table="statuses"]', data.by_status, ['label', 'count'], 'No orders in this range.');
  }

  async function loadAnalytics(params) {
    try {
      const qs = params.toString();
      const response = await fetch(qs ? `${apiUrl}?${qs}` : apiUrl, {
        cache: 'no-store',
        headers: { Accept: 'application/json' },
      });
      if (!response.ok) return;
      const data = await response.json();
      renderAll(data);
      history.replaceState(null, '', qs ? `${location.pathname}?${qs}` : location.pathname);
    } catch {
      // Keep current rendered tables intact on transient error
    }
  }

  for (const link of document.querySelectorAll('[data-range-preset]')) {
    link.addEventListener('click', (event) => {
      event.preventDefault();
      const params = new URLSearchParams({ range: link.dataset.rangePreset });
      loadAnalytics(params);
    });
  }

  if (form) {
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      const params = new URLSearchParams({ range: 'custom' });
      if (startInput && startInput.value) params.set('start', startInput.value);
      if (endInput && endInput.value) params.set('end', endInput.value);
      loadAnalytics(params);
    });
  }

  if (root.dataset.analytics) {
    try {
      renderAll(JSON.parse(root.dataset.analytics));
      return;
    } catch { /* fall through to fetch */ }
  }
  loadAnalytics(new URLSearchParams(location.search));
})();
