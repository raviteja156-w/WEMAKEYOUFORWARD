// Admin management pages (payments, plans, jobs, applications, prices, website texts).
// admin.js adds the CSRF token to every /api/admin/ call and runs the passkey check when the server asks for it.
(function () {
  const DONE = 'jf-admin-done';

  async function send(path, body) {
    try {
      const resp = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
      const data = await resp.json().catch(() => ({}));
      return data.ok ? data : { ok: false, field: data.field, error: data.error || data.message || 'Not saved. Please try again.' };
    } catch (e) {
      return { ok: false, error: 'No connection. Nothing was saved.' };
    }
  }

  // Show the result after the page has loaded again with the new data.
  function finish(data) {
    try { sessionStorage.setItem(DONE, data.message || 'Saved.'); } catch (e) { /* private window: no message */ }
    if (data.next) window.location.assign(data.next); else window.location.reload();
  }

  function read(form) {
    const out = {};
    form.querySelectorAll('[name]').forEach((el) => {
      if (el.dataset.list !== undefined) (out[el.name] = out[el.name] || []).push(el.value);
      else out[el.name] = el.type === 'checkbox' ? el.checked : el.value;
    });
    return out;
  }

  document.addEventListener('submit', async (e) => {
    const form = e.target.closest('[data-admin-form]');
    if (!form) return;
    e.preventDefault();
    const button = form.querySelector('[type="submit"]');
    const error = form.querySelector('[data-form-error]');
    if (button.disabled) return;
    button.disabled = true;
    error.classList.add('hidden');
    const data = await send(form.dataset.adminForm, read(form));
    if (data.ok) { finish(data); return; }
    button.disabled = false;
    error.textContent = data.error;
    error.classList.remove('hidden');
    const field = data.field && form.elements[data.field];
    if (field && field.focus) field.focus(); else error.scrollIntoView({ block: 'center' });
  });

  document.addEventListener('click', async (e) => {
    const button = e.target.closest('[data-admin-post]');
    if (button) {
      if (button.dataset.confirm && !window.confirm(button.dataset.confirm)) return;
      button.disabled = true;
      const data = await send(button.dataset.adminPost, JSON.parse(button.dataset.body || '{}'));
      if (data.ok) { finish(data); return; }
      button.disabled = false;
      window.alert(data.error);
      return;
    }
    if (e.target.closest('[data-section-add]')) {
      const list = document.querySelector('[data-sections]');
      list.appendChild(document.querySelector('[data-section-new]').content.cloneNode(true));
      list.lastElementChild.querySelector('input').focus();
    }
    const remove = e.target.closest('[data-section-remove]');
    if (remove) remove.closest('[data-section]').remove();
  });

  document.querySelectorAll('[data-admin-change]').forEach((select) => {
    let before = select.value;
    select.addEventListener('change', async () => {
      select.disabled = true;
      const data = await send(select.dataset.adminChange, { [select.dataset.name]: select.value });
      select.disabled = false;
      if (data.ok) { before = select.value; if (window.showToast) window.showToast(data.message, { icon: 'check-circle-2' }); }
      else { select.value = before; window.alert(data.error); }
    });
  });

  // Choosing an employer account fills in its company name.
  document.querySelectorAll('[data-fills]').forEach((select) => select.addEventListener('change', () => {
    const name = select.selectedOptions[0].dataset.fill;
    if (name) select.form.elements[select.dataset.fills].value = name;
  }));

  try {
    const message = sessionStorage.getItem(DONE);
    sessionStorage.removeItem(DONE);
    if (message && window.showToast) window.showToast(message, { icon: 'check-circle-2' });
  } catch (e) { /* storage not available */ }
})();
