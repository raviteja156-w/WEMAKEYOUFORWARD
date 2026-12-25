// Every admin API call carries the CSRF token (the server rejects admin POSTs without it).
(function () {
  const token = (document.querySelector('meta[name="csrf-token"]') || {}).content || '';
  const nativeFetch = window.fetch.bind(window);
  window.fetch = async function (url, opts) {
    opts = opts || {};
    const isAdminApi = typeof url === 'string' && url.startsWith('/api/admin/');
    if (isAdminApi) {
      opts.headers = Object.assign({}, opts.headers || {}, { 'X-CSRF-Token': token });
      opts.credentials = 'same-origin';
    }
    let resp = await nativeFetch(url, opts);
    // Critical actions (deletions, settings) need a fresh passkey check: run it, then retry the request once.
    if (isAdminApi && resp.status === 401 && window.JFAdmin) {
      let data = {};
      try { data = await resp.clone().json(); } catch (e) { data = {}; }
      if (data.reauth_required) {
        try { await window.JFAdmin.reauth(); } catch (e) { return resp; }
        resp = await nativeFetch(url, opts);
      }
    }
    return resp;
  };
})();

(function () {
  const STATUS_CHIP_CLASS = {
    Approved: 'chip chip-mint',
    Rejected: 'chip chip-rose',
    Suspended: 'chip chip-rose',
    Review: 'chip',
    Pending: 'chip',
  };

  let activeFilter = 'all';

  function applyFilter() {
    document.querySelectorAll('[data-job-row]').forEach((row) => {
      const show = activeFilter === 'all' || row.dataset.status === activeFilter;
      row.style.display = show ? '' : 'none';
    });
    document.querySelectorAll('[data-job-row-mobile]').forEach((row) => {
      const show = activeFilter === 'all' || row.dataset.status === activeFilter;
      row.style.display = show ? '' : 'none';
    });
  }

  document.querySelectorAll('.moderation-tab').forEach((tab) => {
    tab.addEventListener('click', () => {
      document.querySelectorAll('.moderation-tab').forEach((t) => t.classList.remove('active', 'bg-white', 'shadow-sm', 'text-navy'));
      tab.classList.add('active', 'bg-white', 'shadow-sm', 'text-navy');
      activeFilter = tab.dataset.filter;
      applyFilter();
    });
  });
  document.querySelector('.moderation-tab.active')?.classList.add('bg-white', 'shadow-sm', 'text-navy');

  window.moderate = async function (jobId, action) {
    if (action === 'delete') {
      if (!confirm('Are you sure you want to permanently delete this job posting? This will remove all associated applications.')) return;
      try {
        const resp = await fetch(`/api/admin/jobs/${jobId}/delete`, { method: 'POST' });
        const res = await resp.json();
        if (res.ok) {
          document.querySelector(`[data-job-row="${jobId}"]`)?.remove();
          document.querySelector(`[data-job-row-mobile="${jobId}"]`)?.remove();
          if (typeof showToast === 'function') showToast('Job permanently deleted.', { icon: 'trash-2' });
        } else {
          alert(res.error || res.message || 'Failed to delete job.');
        }
      } catch (err) {
        alert('Network error while deleting job.');
      }
      return;
    }

    const labelMap = { approve: 'Approved', reject: 'Rejected', review: 'Review', suspend: 'Suspended' };
    const newStatus = labelMap[action];
    let problem = '';
    try {
      const resp = await fetch(`/api/admin/jobs/${jobId}/moderate`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ action }),
      });
      if (!resp.ok) problem = (await resp.json().catch(() => ({}))).error || 'The job could not be changed.';
    } catch (e) { problem = 'Network error. Please try again.'; }
    if (problem) { showToast(problem, { icon: 'alert-circle' }); return; }
    const row = document.querySelector(`[data-job-row="${jobId}"]`);
    const rowMobile = document.querySelector(`[data-job-row-mobile="${jobId}"]`);
    if (row) row.dataset.status = newStatus;
    if (rowMobile) rowMobile.dataset.status = newStatus;
    const chip = document.querySelector(`[data-status-chip="${jobId}"]`);
    const chipMobile = document.querySelector(`[data-status-chip-mobile="${jobId}"]`);
    [chip, chipMobile].forEach((el) => {
      if (!el) return;
      el.className = STATUS_CHIP_CLASS[newStatus] || 'chip';
      el.textContent = newStatus;
    });
    applyFilter();
    if (typeof showToast === 'function') showToast(`Job marked as ${newStatus.toLowerCase()}.`, { icon: 'shield-check' });
  };

  window.adminDeleteUser = async function(userType, userId, email) {
    if (!confirm(`Are you sure you want to permanently delete ${userType} account (${email})? All data and associated listings will be removed.`)) return;
    try {
      const resp = await fetch(`/api/admin/users/${userType}/${userId}/delete`, { method: 'POST' });
      const res = await resp.json();
      if (res.ok) {
        document.querySelector(`[data-user-row="${userType}-${userId}"]`)?.remove();
        if (typeof showToast === 'function') showToast(`${userType.toUpperCase()} account deleted.`, { icon: 'trash-2' });
      } else {
        alert(res.error || 'Failed to delete account.');
      }
    } catch (err) {
      alert('Network error while deleting account.');
    }
  };

  window.adminDeleteApplication = async function (id) {
    if (!confirm('Permanently delete this application? The applicant and employer will no longer see it. This cannot be undone.')) return;
    try {
      const res = await (await fetch(`/api/admin/applications/${id}/delete`, { method: 'POST' })).json();
      if (res.ok) {
        document.querySelector(`[data-application-row="${id}"]`)?.remove();
        if (typeof showToast === 'function') showToast('Application deleted.', { icon: 'trash-2' });
      } else alert(res.error || 'Failed to delete application.');
    } catch (err) { alert('Network error while deleting application.'); }
  };

  window.adminDeleteResume = async function (seekerId, email) {
    if (!confirm(`Delete the stored resume content for ${email}? Their account stays active. This cannot be undone.`)) return;
    try {
      const res = await (await fetch(`/api/admin/users/seeker/${seekerId}/resume/delete`, { method: 'POST' })).json();
      if (res.ok) { if (typeof showToast === 'function') showToast('Resume content deleted.', { icon: 'file-x' }); }
      else alert(res.error || res.message || 'Failed to delete resume.');
    } catch (err) { alert('Network error while deleting resume.'); }
  };

  window.resolveReport = async function (id) {
    const row = document.querySelector(`[data-report-row="${id}"]`);
    if (!row) return;
    try {
      const res = await fetch(`/api/admin/reports/${id}/resolve`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
      if (!res.ok) { showToast('Could not update the report. Please try again.', { icon: 'alert-circle' }); return; }
    } catch (e) { showToast('Network error. Please try again.', { icon: 'alert-circle' }); return; }
    const statusEl = row.querySelector(`[data-report-status="${id}"]`);
    statusEl.textContent = 'Resolved';
    statusEl.style.color = '#0E7A64';
    statusEl.classList.remove('text-rose');
    row.querySelector('button')?.remove();
    showToast('Report marked resolved.', { icon: 'check-circle-2' });
  };

  document.addEventListener('click', function(e) {
    const modBtn = e.target.closest('[data-moderate-id]');
    if (modBtn) {
      e.preventDefault();
      const id = modBtn.getAttribute('data-moderate-id');
      const act = modBtn.getAttribute('data-moderate-action');
      if (id && act && window.moderate) window.moderate(id, act);
      return;
    }
    const resBtn = e.target.closest('[data-resolve-report]');
    if (resBtn) {
      e.preventDefault();
      const rid = resBtn.getAttribute('data-resolve-report');
      if (rid && window.resolveReport) window.resolveReport(rid);
      return;
    }
    const delBtn = e.target.closest('[data-delete-user], [data-delete-resume], [data-delete-application]');
    if (delBtn) {
      const d = delBtn.dataset;
      if (d.deleteUser) window.adminDeleteUser(d.userType, d.deleteUser, d.email);
      else if (d.deleteResume) window.adminDeleteResume(d.deleteResume, d.email);
      else window.adminDeleteApplication(d.deleteApplication);
    }
  });

  applyFilter();
})();


// Location search scope (Australia only / Worldwide)
(function () {
  const card = document.getElementById('location-scope-card');
  if (!card) return;
  const buttons = card.querySelectorAll('[data-scope]');
  const paint = (scope) => buttons.forEach((b) => {
    const on = b.dataset.scope === scope;
    b.setAttribute('aria-checked', on ? 'true' : 'false');
    b.classList.toggle('bg-indigo', on); b.classList.toggle('text-white', on);
    b.classList.toggle('text-ink/60', !on);
  });
  buttons.forEach((b) => b.addEventListener('click', async () => {
    if (b.getAttribute('aria-checked') === 'true') return;
    const meta = document.querySelector('meta[name="csrf-token"]');
    buttons.forEach((x) => { x.disabled = true; });
    try {
      const res = await fetch('/api/admin/settings/location-scope', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': meta ? meta.content : '' },
        body: JSON.stringify({ scope: b.dataset.scope }),
      });
      const data = await res.json();
      if (!res.ok || !data.ok) throw new Error(data.error || 'Could not save the setting.');
      paint(data.scope);
      if (typeof showToast === 'function') showToast(data.scope === 'WORLD' ? 'Locations are now worldwide.' : 'Locations are now limited to Australia.', { icon: 'globe-2' });
    } catch (e) { alert(e.message); }
    buttons.forEach((x) => { x.disabled = false; });
  }));
})();
