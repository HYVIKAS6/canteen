'use strict';
const find = selector => document.querySelector(selector);
const all = selector => [...document.querySelectorAll(selector)];
const csrf = find('meta[name=csrf-token]')?.content || '';
const products = new Map(all('[data-product]').map(n => [n.dataset.product, n.dataset]));
const currency = value => new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR', minimumFractionDigits: 0 }).format(value / 100);
const checkout = find('#checkout-form');

let cart;
try { cart = JSON.parse(localStorage.getItem('mit-bite-cart') || '{}'); } catch { cart = {}; }
if (!cart || typeof cart !== 'object' || Array.isArray(cart)) cart = {};
for (const [id, qty] of Object.entries(cart)) {
  if (!/^\d+$/.test(id) || !Number.isInteger(qty) || qty < 1 || qty > 20) delete cart[id];
}

function node(tag, text, cls) {
  const el = document.createElement(tag);
  if (text !== undefined && text !== null) el.textContent = text;
  if (cls) el.className = cls;
  return el;
}

function hasInvalidCartItems() {
  return Object.entries(cart).some(([id, qty]) => {
    const product = products.get(id);
    return !product || qty > Number(product.stock || 0);
  });
}

function updateCart() {
  localStorage.setItem('mit-bite-cart', JSON.stringify(cart));
  const entries = Object.entries(cart);
  const count = entries.reduce((sum, [, qty]) => sum + qty, 0);
  const total = entries.reduce((sum, [id, qty]) => sum + Number(products.get(id)?.price || 0) * qty, 0);
  all('[data-cart-count]').forEach(el => { el.textContent = count; });
  all('[data-cart-total]').forEach(el => { el.textContent = currency(total); });
  all('[data-mobile-cart]').forEach(el => { el.hidden = !count; });

  all('[data-cart-lines]').forEach(el => {
    el.replaceChildren();
    if (!count) {
      el.append(node('p', 'Your cart is empty. Add food from the menu.', 'empty'));
      return;
    }
    for (const [id, qty] of entries) {
      const product = products.get(id);
      const unitPrice = Number(product?.price || 0);
      const stock = Number(product?.stock || 0);
      const invalid = !product || stock === 0 || qty > stock;
      const row = node('div', '', invalid ? 'cart-line cart-line-invalid' : 'cart-line');
      row.dataset.cartItem = id;

      const head = node('div', '', 'cart-line-head');
      head.append(node('strong', product?.name || 'Unavailable item'), node('span', currency(qty * unitPrice), 'cart-line-total'));
      row.append(head);

      const unitLine = node('small', `${qty} × ${currency(unitPrice)} = ${currency(qty * unitPrice)}`, 'cart-unit');
      row.append(unitLine);

      const ops = node('div', '', 'cart-ops');
      const nameLabel = product?.name || 'item';
      const actions = [
        ['−', -1, `Decrease ${nameLabel}`],
        [String(qty), null, null],
        ['+', 1, `Increase ${nameLabel}`],
        ['Remove', -qty, `Remove ${nameLabel}`]
      ];
      for (const [label, change, aria] of actions) {
        const btn = node(change === null ? 'span' : 'button', label, change === -qty ? 'remove-cart' : (change === null ? 'cart-qty' : 'cart-step'));
        if (change !== null) {
          btn.type = 'button';
          btn.disabled = change === 1 && qty >= Math.min(20, stock);
          btn.setAttribute('aria-label', aria);
          btn.addEventListener('click', () => {
            if (qty + change > 0) cart[id] = qty + change;
            else delete cart[id];
            updateCart();
          });
        }
        ops.append(btn);
      }
      row.append(ops);

      if (invalid) {
        let warnText = 'Unavailable item. Remove it to continue.';
        if (product && stock === 0) warnText = 'Sold out — remove this item to continue.';
        else if (product && qty > stock) warnText = `Only ${stock} left in stock — reduce quantity or remove.`;
        const warn = node('p', warnText, 'cart-warn');
        warn.setAttribute('role', 'status');
        row.append(warn);
      }
      el.append(row);
    }
  });

  if (checkout) refreshSlots();
}

// Quantity stepper controls on food cards
all('[data-food]').forEach(card => {
  const input = card.querySelector('[data-quantity]');
  const dec = card.querySelector('[data-qty-dec]');
  const inc = card.querySelector('[data-qty-inc]');
  if (!input) return;
  const min = Number(input.min || 1);
  const max = Number(input.max || 20);
  dec?.addEventListener('click', () => {
    const val = Math.max(min, (Number(input.value) || min) - 1);
    input.value = String(val);
  });
  inc?.addEventListener('click', () => {
    const val = Math.min(max, (Number(input.value) || min) + 1);
    input.value = String(val);
  });
});

all('[data-add]').forEach(button => button.addEventListener('click', () => {
  const id = button.dataset.add;
  const input = button.closest('[data-food]').querySelector('[data-quantity]');
  if (!input.reportValidity()) return;
  const product = products.get(id);
  const stock = Number(product?.stock || 0);
  const qty = (cart[id] || 0) + Number(input.value);
  const allowed = qty <= Math.min(20, stock);
  if (allowed) {
    cart[id] = qty;
    updateCart();
  }
  const message = allowed ? 'Added' : 'Quantity limit';
  const label = button.querySelector('[data-add-label]');
  if (label) label.textContent = message;
  else button.textContent = message;
  const feedback = find('#cart-feedback');
  if (feedback && product) feedback.textContent = `${product.name} · ${message}`;
  setTimeout(() => {
    if (label) label.textContent = 'Add';
    else button.textContent = 'Add';
  }, 1200);
}));

// Menu filtering & quick category pill sync
if (find('#filters')) {
  const cards = all('[data-food]');
  const pills = all('[data-cat-pill]');
  const categorySelect = find('#food-category');
  const searchInput = find('#food-search');
  const sortSelect = find('#food-sort');
  const vegCheck = find('#food-veg');
  const grid = find('#menu-grid');
  let wasSorted = false;

  function syncCategoryPills(activeCategory) {
    pills.forEach(pill => {
      const match = pill.dataset.catPill === activeCategory;
      pill.setAttribute('aria-pressed', match ? 'true' : 'false');
    });
  }

  function filter() {
    const query = searchInput.value.trim().toLowerCase();
    const category = categorySelect.value;
    const sort = sortSelect.value;
    syncCategoryPills(category);
    const ordered = sort ? [...cards].sort((a, b) => (Number(a.dataset.price) - Number(b.dataset.price)) * (sort === 'asc' ? 1 : -1)) : cards;
    const reorder = Boolean(sort) || wasSorted;
    let count = 0;
    for (const card of ordered) {
      const p = card.dataset;
      const matchesQuery = (p.name + ' ' + p.description).toLowerCase().includes(query);
      const matchesCategory = !category || category === p.category;
      const matchesVeg = !vegCheck.checked || p.dietary !== 'Non-vegetarian';
      card.hidden = !(matchesQuery && matchesCategory && matchesVeg);
      if (!card.hidden) count++;
      if (reorder) grid.append(card);
    }
    wasSorted = Boolean(sort);
    find('#no-food').hidden = Boolean(count);
    find('#food-count').textContent = `${count} ${count === 1 ? 'item' : 'items'}`;
  }

  pills.forEach(pill => {
    pill.addEventListener('click', () => {
      categorySelect.value = pill.dataset.catPill;
      filter();
    });
  });

  find('#filters').addEventListener('input', filter);
  filter();
}

// Checkout: Pickup Timeline + Slot Sync + Serving Window Conflict Handling
let slotVersion = 0;
let submitting = false;
let manualSlotChosen = false;

function getTomorrowIso(todayIso) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(todayIso || '')) return '';
  const dt = new Date(`${todayIso}T00:00:00Z`);
  dt.setUTCDate(dt.getUTCDate() + 1);
  return dt.toISOString().slice(0, 10);
}

function formatSlotTime(value, label) {
  const match = /T(\d{2}):(\d{2})/.exec(value || '');
  if (match) {
    const h24 = Number(match[1]);
    const min = match[2];
    const period = h24 >= 12 ? 'PM' : 'AM';
    const h12 = h24 % 12 || 12;
    return `${h12}:${min} ${period}`;
  }
  if (label && label.includes('·')) return label.split('·').pop().trim();
  return label || value;
}

function normalizeSlot(slot, data, todayIso, tomorrowIso) {
  const value = slot.value || '';
  const datePart = slot.date || value.slice(0, 10);
  const dayLabel = slot.day_label || slot.day || (datePart === todayIso ? 'Today' : (datePart === tomorrowIso ? 'Tomorrow' : datePart));
  const timeLabel = slot.time_label || slot.time || formatSlotTime(value, slot.label);
  const capacity = slot.capacity ?? data.capacity ?? null;
  const remaining = slot.remaining ?? slot.left ?? (capacity !== null && slot.used !== undefined ? Math.max(0, Number(capacity) - Number(slot.used)) : null);
  const rawStatus = String(slot.status || '').toLowerCase();
  const isClosed = Boolean(slot.closed) || rawStatus === 'closed';
  const isOutside = rawStatus === 'window_incompatible';
  const isFull = Boolean(slot.full) || rawStatus === 'full' || (remaining !== null && Number(remaining) <= 0);
  const isDisabled = isClosed || isFull || isOutside || slot.selectable === false || slot.available === false;
  const isFilling = !isDisabled && (rawStatus === 'filling' || rawStatus === 'filling up' || (remaining !== null && capacity ? Number(remaining) <= Math.max(2, Math.ceil(Number(capacity) * 0.35)) : false));
  const statusKey = isClosed ? 'closed' : (isOutside ? 'outside' : (isFull ? 'full' : (isFilling ? 'filling' : 'available')));
  const statusLabel = slot.status_label || (isClosed ? 'Closed' : (isOutside ? 'Outside window' : (isFull ? 'Full' : (isFilling ? 'Filling up' : 'Available'))));
  const statusIcon = isClosed ? '—' : (isOutside ? '◌' : (isFull ? '×' : (isFilling ? '◐' : '●')));
  const isRecommended = Boolean(slot.recommended || (data.recommended_slot && data.recommended_slot === value));
  let placesText = '';
  if (remaining !== null && capacity !== null) placesText = `${remaining}/${capacity} left`;
  else if (remaining !== null) placesText = `${remaining} left`;
  return {
    value,
    label: slot.label || `${dayLabel} · ${timeLabel}`,
    dayLabel,
    timeLabel,
    statusKey,
    statusLabel,
    statusIcon,
    placesText,
    isRecommended,
    isDisabled
  };
}

function syncTimelineSelection(selectedValue) {
  const timeline = find('#pickup-timeline');
  if (!timeline) return;
  timeline.querySelectorAll('[role="radio"]').forEach(btn => {
    const selected = Boolean(selectedValue && btn.dataset.slotValue === selectedValue);
    btn.setAttribute('aria-checked', selected ? 'true' : 'false');
    btn.classList.toggle('is-selected', selected);
  });
}

function renderConflictBanner(data, ids) {
  const conflictBox = find('#window-conflict');
  if (!conflictBox) return;
  conflictBox.replaceChildren();
  conflictBox.append(node('strong', 'No shared pickup window available for these items'));
  conflictBox.append(node('p', data.message || 'Your cart mixes items with non-overlapping serving windows. Remove or adjust conflicting items in Order summary to proceed.'));

  const list = document.createElement('ul');
  const conflicts = Array.isArray(data.conflicts) && data.conflicts.length
    ? data.conflicts
    : ids.map(id => {
        const p = products.get(id);
        return p ? { name: p.name, serving_start: p.windowStart, serving_end: p.windowEnd } : null;
      }).filter(Boolean);

  for (const item of conflicts) {
    const itemName = item.name || item.item || 'Menu item';
    const start = item.serving_start || item.start || '';
    const end = item.serving_end || item.end || '';
    const windowText = start && end ? ` (${start}–${end} IST)` : '';
    list.append(node('li', `${itemName}${windowText}`));
  }
  if (list.children.length) conflictBox.append(list);
  conflictBox.hidden = false;
}

function renderPickupTimeline(normalizedSlots, selectedValue, select) {
  const timeline = find('#pickup-timeline');
  if (!timeline) return;
  timeline.replaceChildren();
  if (!normalizedSlots.length) {
    timeline.append(node('p', 'No pickup slots are open right now.', 'empty'));
    return;
  }

  const groups = new Map();
  for (const slot of normalizedSlots) {
    if (!groups.has(slot.dayLabel)) groups.set(slot.dayLabel, []);
    groups.get(slot.dayLabel).push(slot);
  }

  for (const [dayLabel, daySlots] of groups.entries()) {
    const groupEl = node('div', '', 'timeline-day-group');
    groupEl.append(node('div', dayLabel, 'timeline-day-heading'));
    const grid = node('div', '', 'timeline-grid');

    for (const slot of daySlots) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = `slot-card slot-${slot.statusKey}${slot.isRecommended ? ' is-recommended' : ''}`;
      btn.setAttribute('role', 'radio');
      btn.setAttribute('aria-checked', slot.value === selectedValue ? 'true' : 'false');
      if (slot.value === selectedValue) btn.classList.add('is-selected');
      btn.dataset.slotValue = slot.value;
      if (slot.isDisabled) {
        btn.disabled = true;
        btn.setAttribute('aria-disabled', 'true');
      }

      const top = node('div', '', 'slot-card-top');
      top.append(node('strong', slot.timeLabel, 'slot-time'));
      if (slot.isRecommended) top.append(node('span', 'Recommended', 'slot-rec-pill'));
      btn.append(top);

      const meta = node('div', '', 'slot-card-meta');
      meta.append(node('span', slot.dayLabel, 'slot-day'));
      if (slot.placesText) meta.append(node('span', slot.placesText, 'slot-places'));
      btn.append(meta);

      const status = node('span', `${slot.statusIcon} ${slot.statusLabel}`, `slot-status slot-status-${slot.statusKey}`);
      btn.append(status);

      btn.addEventListener('click', () => {
        if (slot.isDisabled) return;
        manualSlotChosen = true;
        select.value = slot.value;
        syncTimelineSelection(slot.value);
      });

      grid.append(btn);
    }
    groupEl.append(grid);
    timeline.append(groupEl);
  }
}

if (checkout) {
  const select = find('#pickup-slot');
  const timeline = find('#pickup-timeline');

  select?.addEventListener('change', () => {
    manualSlotChosen = Boolean(select.value);
    syncTimelineSelection(select.value);
  });

  timeline?.addEventListener('keydown', event => {
    const enabled = [...timeline.querySelectorAll('[role="radio"]:not(:disabled)')];
    if (!enabled.length) return;
    const idx = enabled.indexOf(document.activeElement);
    if (idx === -1) return;

    let nextIdx = null;
    if (event.key === 'ArrowRight' || event.key === 'ArrowDown') nextIdx = (idx + 1) % enabled.length;
    else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') nextIdx = (idx - 1 + enabled.length) % enabled.length;
    else if (event.key === 'Home') nextIdx = 0;
    else if (event.key === 'End') nextIdx = enabled.length - 1;

    if (nextIdx !== null) {
      event.preventDefault();
      const target = enabled[nextIdx];
      target.focus();
      manualSlotChosen = true;
      select.value = target.dataset.slotValue;
      syncTimelineSelection(select.value);
    }
  });
}

async function refreshSlots() {
  const version = ++slotVersion;
  const select = find('#pickup-slot');
  const submit = checkout.querySelector('[type=submit]');
  const timeline = find('#pickup-timeline');
  const conflictBox = find('#window-conflict');
  const pickupNote = find('#pickup-note');
  const previous = select.value;

  select.disabled = true;
  submit.disabled = true;
  if (conflictBox) conflictBox.hidden = true;

  const ids = Object.keys(cart);
  if (!ids.length || hasInvalidCartItems()) {
    select.replaceChildren(new Option('Update your cart to select a time', ''));
    if (timeline) {
      timeline.replaceChildren(node('p', ids.length ? 'Adjust unavailable items in Order summary to load pickup slots.' : 'Add items from the menu to see available pickup slots.', 'empty'));
    }
    if (pickupNote) pickupNote.textContent = '';
    return;
  }

  try {
    const prep = Math.max(...ids.map(id => Number(products.get(id)?.prep || 0)));
    const url = `/api/slots?prep=${encodeURIComponent(prep)}&items=${encodeURIComponent(ids.join(','))}`;
    const response = await fetch(url, { cache: 'no-store' });
    if (!response.ok) throw new Error();
    const data = await response.json();
    if (version !== slotVersion) return;

    if (data.window_compatible === false) {
      select.replaceChildren(new Option('No compatible pickup window', ''));
      if (timeline) timeline.replaceChildren();
      renderConflictBanner(data, ids);
      if (pickupNote) pickupNote.textContent = '';
      return;
    }

    const todayIso = checkout.dataset.today || new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Kolkata' });
    const tomorrowIso = getTomorrowIso(todayIso);
    const rawTimeline = Array.isArray(data.timeline) && data.timeline.length ? data.timeline : (data.slots || []);
    const normalized = rawTimeline.map(slot => normalizeSlot(slot, data, todayIso, tomorrowIso));
    const selectable = normalized.filter(slot => !slot.isDisabled);
    const selectableValues = new Set(selectable.map(slot => slot.value));

    select.replaceChildren(new Option(selectable.length ? 'Select pickup date and time' : 'No pickup slots available', ''));
    selectable.forEach(slot => select.add(new Option(`${slot.dayLabel} · ${slot.timeLabel}${slot.placesText ? ` (${slot.placesText})` : ''}`, slot.value)));

    if (previous && selectableValues.has(previous)) {
      select.value = previous;
    } else if (!manualSlotChosen) {
      const rec = selectable.find(slot => slot.isRecommended);
      if (rec) select.value = rec.value;
    }

    renderPickupTimeline(normalized, select.value, select);
    if (pickupNote) pickupNote.textContent = `Estimated preparation time: ${data.prep} minutes.`;
    select.disabled = !selectable.length || submitting;
    submit.disabled = select.disabled;
  } catch {
    if (version !== slotVersion) return;
    if (pickupNote) pickupNote.textContent = 'Unable to load pickup times. Reload to retry.';
  }
}

if (checkout) {
  checkout.addEventListener('submit', async event => {
    event.preventDefault();
    if (submitting) return;
    submitting = true;
    const submit = checkout.querySelector('[type=submit]');
    const error = find('#order-error');
    submit.disabled = true;
    error.hidden = true;
    const payload = { ...Object.fromEntries(new FormData(checkout)), items: cart, key: checkout.dataset.key };
    try {
      const response = await fetch('/api/orders', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
        body: JSON.stringify(payload)
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || 'Could not place order.');
      localStorage.removeItem('mit-bite-cart');
      location.assign(result.url);
    } catch (failure) {
      error.textContent = `${failure.message} Your cart has been kept.`;
      error.hidden = false;
      submitting = false;
      refreshSlots();
    }
  });
}

// Confirmation prompt for CSRF-protected cancel forms (CSP-safe, no inline handlers)
all('form[data-confirm]').forEach(form => {
  form.addEventListener('submit', event => {
    if (!window.confirm(form.dataset.confirm)) event.preventDefault();
  });
});

find('[data-print]')?.addEventListener('click', () => window.print());

// Live status polling on track page (pauses when tab is hidden, polls on visibility return + manual refresh)
const tracking = find('[data-track]');
if (tracking) {
  const refreshedEl = find('#track-refreshed');
  const refreshBtn = find('#track-refresh-btn');
  const pollError = find('#poll-error');
  const statusEl = find('#track-status');
  let polling = false;

  function setRefreshedTime() {
    if (!refreshedEl) return;
    const t = new Date().toLocaleTimeString('en-IN', { hour: 'numeric', minute: '2-digit', second: '2-digit', hour12: true });
    refreshedEl.textContent = `Last refreshed: ${t}`;
  }

  async function pollOrderStatus() {
    if (polling) return;
    polling = true;
    if (refreshBtn) refreshBtn.disabled = true;
    try {
      const response = await fetch(tracking.dataset.track, { cache: 'no-store' });
      if (!response.ok) throw new Error();
      const data = await response.json();
      const statusText = data.label || { Placed: 'Order Placed', Ready: 'Ready for Pickup' }[data.status] || data.status;
      if (pollError) pollError.hidden = true;
      if (refreshedEl && data.refreshed_at) refreshedEl.textContent = `Last refreshed: ${data.refreshed_at}`;
      else setRefreshedTime();
      if (statusEl && statusEl.textContent.trim() !== statusText) {
        statusEl.textContent = statusText;
        location.reload();
      }
    } catch {
      if (pollError) pollError.hidden = false;
    } finally {
      polling = false;
      if (refreshBtn) refreshBtn.disabled = false;
    }
  }

  setRefreshedTime();
  setInterval(() => {
    if (!document.hidden) pollOrderStatus();
  }, 4000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) pollOrderStatus();
  });
  refreshBtn?.addEventListener('click', pollOrderStatus);
}

updateCart();
window.addEventListener('pageshow', event => { if (event.persisted) location.reload(); });
