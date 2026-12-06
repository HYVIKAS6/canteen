'use strict';
(() => {
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || '';
  const board = document.querySelector('#kitchen-board');
  if (!board) return;

  const apiUrl = board.dataset.api || '/api/admin/kitchen';
  const dateInput = document.querySelector('#kitchen-date');
  const statusSelect = document.querySelector('#kitchen-status');
  const tokenInput = document.querySelector('#kitchen-token');
  const refreshedEl = document.querySelector('#kitchen-refreshed');
  const refreshBtn = document.querySelector('#kitchen-refresh-btn');
  const pollError = document.querySelector('#poll-error');
  const countsRoot = document.querySelector('#kitchen-counts');

  const STATUS_LABELS = { Placed: 'Order Placed', Ready: 'Ready for Pickup' };
  const ACTION_LABELS = {
    Accepted: 'Accept',
    Preparing: 'Start preparing',
    Ready: 'Mark ready',
    Collected: 'Mark collected',
    Cancelled: 'Cancel',
    Rejected: 'Reject',
  };

  let inFlight = false;
  let queuedRefresh = false;

  function make(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function buildParams() {
    const params = new URLSearchParams();
    if (dateInput && dateInput.value) params.set('date', dateInput.value);
    if (statusSelect && statusSelect.value) params.set('status', statusSelect.value);
    if (tokenInput && tokenInput.value.trim()) params.set('token', tokenInput.value.trim());
    return params;
  }

  function renderOrderCard(order) {
    const cls = ['kitchen-card'];
    if (order.overdue) cls.push('card-overdue');
    else if (order.due_soon) cls.push('card-due-soon');

    const card = make('article', cls.join(' '));
    card.dataset.orderId = String(order.id);

    const title = make('div', 'kitchen-title');
    title.append(make('h3', '', order.token));

    const badges = make('div', 'kitchen-badges');
    const stateClass = 'status-pill state-' + String(order.status || '').toLowerCase();
    badges.append(make('span', stateClass, STATUS_LABELS[order.status] || order.status));
    if (order.overdue) {
      badges.append(make('span', 'status-pill state-rejected', 'Overdue'));
    } else if (order.due_soon) {
      badges.append(make('span', 'status-pill due-soon', 'Due soon'));
    }
    title.append(badges);
    card.append(title);

    const guest = make('p', 'kitchen-guest');
    guest.append(document.createTextNode(order.guest + ' · '));
    guest.append(make('span', 'muted', order.usn));
    if (order.demo) {
      guest.append(document.createTextNode(' '));
      guest.append(make('small', 'demo-tag', 'Seeded demo'));
    }
    card.append(guest);

    card.append(make('p', 'kitchen-items', order.summary));
    if (order.notes) {
      card.append(make('p', 'kitchen-note', 'Note: ' + order.notes));
    }

    const details = make('dl', 'board-details');
    const rows = [
      ['Pickup (IST)', order.slot_label],
      ['Elapsed', String(order.waiting) + ' min'],
      ['Total', order.total_label],
    ];
    for (const [label, value] of rows) {
      const row = make('div');
      row.append(make('dt', '', label), make('dd', '', value));
      details.append(row);
    }
    card.append(details);

    if (Array.isArray(order.transitions) && order.transitions.length) {
      const form = make('form', 'kitchen-actions');
      form.method = 'post';
      form.action = '/admin/orders/' + encodeURIComponent(String(order.id)) + '/status';

      const csrfField = make('input');
      csrfField.type = 'hidden';
      csrfField.name = 'csrf';
      csrfField.value = csrf;
      form.append(csrfField);

      if (order.next_status) {
        const primaryBtn = make('button', 'button primary', order.next_label || ACTION_LABELS[order.next_status] || order.next_status);
        primaryBtn.type = 'submit';
        primaryBtn.name = 'status';
        primaryBtn.value = order.next_status;
        form.append(primaryBtn);
      }

      for (const target of order.transitions) {
        if (target === order.next_status) continue;
        const btn = make('button', 'button secondary button-subtle', ACTION_LABELS[target] || target);
        btn.type = 'submit';
        btn.name = 'status';
        btn.value = target;
        form.append(btn);
      }
      card.append(form);
    }

    return card;
  }

  function renderBoard(data) {
    if (refreshedEl && data.refreshed_at) {
      refreshedEl.textContent = data.refreshed_at;
    }
    if (countsRoot && data.counts) {
      for (const node of countsRoot.querySelectorAll('[data-count]')) {
        const key = node.dataset.count;
        if (Object.prototype.hasOwnProperty.call(data.counts, key)) {
          node.textContent = String(data.counts[key]);
        }
      }
    }

    board.replaceChildren();
    const windows = Array.isArray(data.windows) ? data.windows : [];
    if (!windows.length) {
      board.append(make('p', 'empty', 'No orders match the current filter.'));
      return;
    }

    for (const win of windows) {
      const groupCls = ['window-group'];
      if (win.is_overdue) groupCls.push('is-overdue');
      else if (win.is_due_soon) groupCls.push('is-due-soon');

      const section = make('section', groupCls.join(' '));
      section.dataset.slot = win.slot || '';

      const header = make('header', 'window-header');
      const heading = make('div', 'window-heading');
      heading.append(make('h2', '', win.slot_label));
      const orders = Array.isArray(win.orders) ? win.orders : [];
      heading.append(make('span', 'window-count', orders.length + (orders.length === 1 ? ' order' : ' orders')));
      header.append(heading);

      const badges = make('div', 'window-badges');
      if (win.is_overdue) badges.append(make('span', 'status-pill state-rejected', 'Overdue'));
      if (win.is_due_soon) badges.append(make('span', 'status-pill due-soon', 'Due soon'));
      header.append(badges);
      section.append(header);

      const grid = make('div', 'window-grid');
      for (const order of orders) {
        grid.append(renderOrderCard(order));
      }
      section.append(grid);
      board.append(section);
    }
  }

  async function refreshKitchen() {
    if (inFlight) {
      queuedRefresh = true;
      return;
    }
    inFlight = true;
    if (refreshBtn) refreshBtn.disabled = true;
    try {
      const params = buildParams();
      const response = await fetch(apiUrl + '?' + params.toString(), {
        cache: 'no-store',
        headers: { Accept: 'application/json' },
      });
      if (!response.ok) throw new Error('Refresh failed');
      const data = await response.json();
      renderBoard(data);
      if (pollError) pollError.hidden = true;
    } catch {
      if (pollError) {
        pollError.textContent = 'Couldn’t refresh live queue. Retrying shortly.';
        pollError.hidden = false;
      }
    } finally {
      inFlight = false;
      if (refreshBtn) refreshBtn.disabled = false;
      if (queuedRefresh) {
        queuedRefresh = false;
        refreshKitchen();
      }
    }
  }

  board.addEventListener('submit', async (event) => {
    const form = event.target.closest('.kitchen-actions');
    if (!form) return;
    event.preventDefault();

    const submitter = event.submitter || form.querySelector('button[type="submit"]');
    const targetStatus = submitter ? submitter.value : '';
    const buttons = [...form.querySelectorAll('button')];
    for (const btn of buttons) btn.disabled = true;

    const payload = new FormData(form);
    if (targetStatus) payload.set('status', targetStatus);
    if (csrf) payload.set('csrf', csrf);

    try {
      const response = await fetch(form.action, {
        method: 'POST',
        headers: {
          'X-Requested-With': 'fetch',
          'X-CSRF-Token': csrf,
        },
        body: payload,
      });
      if (!response.ok) {
        let message = 'Unable to update order status.';
        try {
          const errData = await response.json();
          if (errData && errData.error) message = errData.error;
        } catch { /* fallback message */ }
        throw new Error(message);
      }
      if (pollError) pollError.hidden = true;
      await refreshKitchen();
    } catch (err) {
      for (const btn of buttons) btn.disabled = false;
      if (pollError) {
        pollError.textContent = err.message || 'Unable to update order status.';
        pollError.hidden = false;
      }
    }
  });

  function syncUrlAndRefresh() {
    const params = buildParams();
    const base = board.dataset.kitchen || location.pathname;
    const qs = params.toString();
    history.replaceState(null, '', qs ? base + '?' + qs : base);
    refreshKitchen();
  }

  if (dateInput) dateInput.addEventListener('change', syncUrlAndRefresh);
  if (statusSelect) statusSelect.addEventListener('change', syncUrlAndRefresh);
  if (refreshBtn) refreshBtn.addEventListener('click', refreshKitchen);

  setInterval(() => {
    if (!document.hidden) refreshKitchen();
  }, 8000);

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) refreshKitchen();
  });
})();
