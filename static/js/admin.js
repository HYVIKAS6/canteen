'use strict';
(() => {
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || '';

  // Accessible password visibility toggles across all admin/staff screens
  document.addEventListener('click', (event) => {
    const toggle = event.target.closest('[data-pw-toggle]');
    if (!toggle) return;
    const targetId = toggle.getAttribute('aria-controls');
    const input = (targetId && document.getElementById(targetId))
      || toggle.closest('.pw-field')?.querySelector('input');
    if (!input) return;

    const show = input.type === 'password';
    input.type = show ? 'text' : 'password';
    toggle.setAttribute('aria-pressed', show ? 'true' : 'false');
    toggle.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
    const showIcon = toggle.querySelector('.pw-icon-show');
    const hideIcon = toggle.querySelector('.pw-icon-hide');
    if (showIcon) showIcon.hidden = show;
    if (hideIcon) hideIcon.hidden = !show;
  });

  // Quick reason fill chips on delete order confirmation
  document.addEventListener('click', (event) => {
    const chip = event.target.closest('[data-fill-target]');
    if (!chip) return;
    const input = document.getElementById(chip.dataset.fillTarget);
    if (!input) return;
    input.value = chip.dataset.fillValue || '';
    input.focus();
  });

  function make(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function paymentMeta(order) {
    const raw = String(order.payment_status || '').toLowerCase();
    if (raw === 'paid') {
      return {
        status: 'paid',
        cls: 'pay-paid',
        label: order.payment_status_label || 'Paid',
      };
    }
    if (raw === 'reported_paid' || raw === 'reported' || raw === 'pending_verification' || raw === 'submitted') {
      return {
        status: 'reported',
        cls: 'pay-reported',
        label: order.payment_status_label || 'Payment reported — awaiting verification',
      };
    }
    if (raw === 'failed') {
      return {
        status: 'failed',
        cls: 'pay-unpaid',
        label: order.payment_status_label || 'Payment failed',
      };
    }
    return {
      status: raw || 'awaiting_payment',
      cls: 'pay-unpaid',
      label: order.payment_status_label || 'Awaiting payment',
    };
  }

  // Kitchen Queue live board
  const board = document.querySelector('#kitchen-board');
  if (board) {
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

      const hasPayInfo = Boolean(order.payment_status);
      const pay = paymentMeta(order);
      const isPaid = !hasPayInfo || pay.status === 'paid';

      const badges = make('div', 'kitchen-badges');
      const stateClass = 'status-pill state-' + String(order.status || '').toLowerCase();
      badges.append(make('span', stateClass, STATUS_LABELS[order.status] || order.status));
      if (hasPayInfo) {
        badges.append(make('span', 'status-pill ' + pay.cls, pay.label));
      }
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

      const hasCollectTransition =
        order.next_status === 'Collected'
        || (Array.isArray(order.transitions) && order.transitions.includes('Collected'));

      if (!isPaid && hasCollectTransition) {
        const warn = make('p', 'kitchen-pay-warn', 'Payment not verified yet. ');
        const link = make('a', 'text-link', 'Verify in Payment & Handoff →');
        link.href = '/admin/handoff?token=' + encodeURIComponent(String(order.token || ''));
        warn.append(link);
        card.append(warn);
      }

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
          if (order.next_status === 'Collected' && !isPaid) {
            primaryBtn.disabled = true;
            primaryBtn.setAttribute('aria-disabled', 'true');
            primaryBtn.title = 'Verify payment in Payment & Handoff before marking collected';
          }
          form.append(primaryBtn);
        }

        for (const target of order.transitions) {
          if (target === order.next_status) continue;
          const btn = make('button', 'button secondary button-subtle', ACTION_LABELS[target] || target);
          btn.type = 'submit';
          btn.name = 'status';
          btn.value = target;
          if (target === 'Collected' && !isPaid) {
            btn.disabled = true;
            btn.setAttribute('aria-disabled', 'true');
            btn.title = 'Verify payment in Payment & Handoff before marking collected';
          }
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
  }

  // Payment & Handoff queue refresh & live actions
  const handoffBoard = document.querySelector('#handoff-board');
  if (handoffBoard) {
    const apiUrl = handoffBoard.dataset.api || '/api/admin/handoff';
    const role = handoffBoard.dataset.role || 'kitchen';
    const dateInput = document.querySelector('#handoff-date');
    const paySelect = document.querySelector('#handoff-payment-status');
    const tokenInput = document.querySelector('#handoff-token');
    const refreshedEl = document.querySelector('#handoff-refreshed');
    const countEl = document.querySelector('#handoff-total-count');
    const refreshBtn = document.querySelector('#handoff-refresh-btn');
    const pollError = document.querySelector('#handoff-poll-error');
    let handoffApiSupported = true;
    let handoffInFlight = false;

    function buildHandoffParams() {
      const params = new URLSearchParams();
      if (dateInput && dateInput.value) params.set('date', dateInput.value);
      if (paySelect && paySelect.value) params.set('payment_status', paySelect.value);
      if (tokenInput && tokenInput.value.trim()) params.set('token', tokenInput.value.trim());
      return params;
    }

    function renderHandoffCard(order, staffList) {
      const card = make('article', 'handoff-card');
      card.dataset.orderId = String(order.id);

      const top = make('div', 'handoff-card-top');
      const left = make('div');
      left.append(make('div', 'handoff-token', order.token));
      const guest = make('p', 'kitchen-guest');
      guest.append(document.createTextNode((order.guest || '') + ' · '));
      guest.append(make('span', 'muted', order.usn || ''));
      left.append(guest);
      top.append(left, make('div', 'handoff-amount', order.total_label || ''));
      card.append(top);

      const pay = paymentMeta(order);
      const rawMethod = String(order.payment_method || 'cash').toLowerCase();
      const methodLabel = order.payment_method_label
        || (rawMethod.includes('online') || rawMethod.includes('upi') ? 'Pay Online' : 'Cash at Pickup');

      const badges = make('div', 'kitchen-badges');
      badges.append(make('span', 'status-pill ' + pay.cls, pay.label));
      badges.append(make('span', 'status-pill state-' + String(order.status || '').toLowerCase(), order.status));
      badges.append(make('span', 'status-pill', methodLabel));
      card.append(badges);

      if (order.payment_note) {
        card.append(make('p', 'handoff-note', 'Payment note: ' + order.payment_note));
      }

      const details = make('dl', 'board-details');
      const detailRows = [
        ['Pickup (IST)', order.slot_label || ''],
        ['Assigned staff', order.assigned_staff_name || 'Unassigned'],
      ];
      for (const [k, v] of detailRows) {
        const row = make('div');
        row.append(make('dt', '', k), make('dd', '', v));
        details.append(row);
      }
      card.append(details);

      const actions = make('div', 'handoff-actions');
      const rowActions = make('div', 'row-actions');

      function makeActionForm(actionPath, btnClass, label) {
        const form = make('form', 'inline-form');
        form.method = 'post';
        form.action = actionPath;
        const csrfInput = make('input');
        csrfInput.type = 'hidden';
        csrfInput.name = 'csrf';
        csrfInput.value = csrf;
        form.append(csrfInput);
        const btn = make('button', btnClass, label);
        btn.type = 'submit';
        form.append(btn);
        return form;
      }

      const oid = encodeURIComponent(String(order.id));
      rowActions.append(makeActionForm('/admin/orders/' + oid + '/claim', 'button secondary button-sm', 'Claim order'));

      if (pay.status !== 'paid') {
        const verifyLabel = rawMethod.includes('cash') ? 'Record cash received' : 'Confirm payment';
        rowActions.append(makeActionForm('/admin/orders/' + oid + '/verify-payment', 'button primary button-sm', verifyLabel));
      }
      if (order.status === 'Ready' && pay.status === 'paid') {
        rowActions.append(makeActionForm('/admin/orders/' + oid + '/handoff', 'button primary button-sm', 'Confirm collection'));
      }
      actions.append(rowActions);

      if (role === 'admin' && Array.isArray(staffList) && staffList.length) {
        const assignForm = make('form', 'handoff-assign-form');
        assignForm.method = 'post';
        assignForm.action = '/admin/orders/' + oid + '/assign';
        const csrfInput = make('input');
        csrfInput.type = 'hidden';
        csrfInput.name = 'csrf';
        csrfInput.value = csrf;
        assignForm.append(csrfInput);

        const sel = make('select');
        sel.name = 'staff_id';
        sel.setAttribute('aria-label', 'Reassign order ' + (order.token || ''));
        const emptyOpt = make('option', '', 'Unassigned');
        emptyOpt.value = '';
        sel.append(emptyOpt);
        for (const s of staffList) {
          const opt = make('option', '', s.full_name || s.username);
          opt.value = String(s.id);
          if (order.assigned_staff_id === s.id) opt.selected = true;
          sel.append(opt);
        }
        const assignBtn = make('button', 'button secondary button-sm', 'Reassign');
        assignBtn.type = 'submit';
        assignForm.append(sel, assignBtn);
        actions.append(assignForm);
      }

      card.append(actions);
      return card;
    }

    async function refreshHandoff(manual = false) {
      if (!handoffApiSupported) {
        if (manual) window.location.reload();
        return;
      }
      if (handoffInFlight) return;
      handoffInFlight = true;
      if (refreshBtn) refreshBtn.disabled = true;
      try {
        const params = buildHandoffParams();
        const response = await fetch(apiUrl + '?' + params.toString(), {
          cache: 'no-store',
          headers: { Accept: 'application/json' },
        });
        if (response.status === 404 || response.status === 405) {
          handoffApiSupported = false;
          if (manual) window.location.reload();
          return;
        }
        const contentType = response.headers.get('content-type') || '';
        if (!response.ok || !contentType.includes('application/json')) {
          throw new Error('Refresh failed');
        }
        const data = await response.json();
        if (refreshedEl && data.refreshed_at) refreshedEl.textContent = data.refreshed_at;
        const orders = Array.isArray(data.orders) ? data.orders : [];
        const staffList = Array.isArray(data.staff_list)
          ? data.staff_list
          : (Array.isArray(data.staff_members) ? data.staff_members : []);
        if (countEl) countEl.textContent = String(orders.length);
        handoffBoard.replaceChildren();
        if (!orders.length) {
          handoffBoard.append(make('p', 'empty', 'No orders match the current payment & handoff filter.'));
        } else {
          for (const order of orders) {
            handoffBoard.append(renderHandoffCard(order, staffList));
          }
        }
        if (pollError) pollError.hidden = true;
      } catch {
        if (manual) {
          window.location.reload();
          return;
        }
        if (pollError) {
          pollError.textContent = 'Couldn’t refresh payment & handoff queue.';
          pollError.hidden = false;
        }
      } finally {
        handoffInFlight = false;
        if (refreshBtn) refreshBtn.disabled = false;
      }
    }

    if (refreshBtn) {
      refreshBtn.addEventListener('click', () => refreshHandoff(true));
    }
    if (dateInput) {
      dateInput.addEventListener('change', () => document.querySelector('#handoff-filters')?.submit());
    }
    if (paySelect) {
      paySelect.addEventListener('change', () => document.querySelector('#handoff-filters')?.submit());
    }
  }
})();
