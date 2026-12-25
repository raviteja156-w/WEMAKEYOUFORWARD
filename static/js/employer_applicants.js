(function () {
  const candidates = JSON.parse(document.getElementById('candidates-data').textContent);
  const find = (id) => candidates.find((c) => c.id === Number(id));
  const byId = (id) => document.getElementById(id);
  let moving = null;      // the applicant whose interview or feedback form is open

  // Names, skills and headlines are typed by job seekers: always escape them before building HTML.
  const esc = (value) => String(value ?? '').replace(/[&<>"']/g, (ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));

  async function post(url, body) {
    try {
      const res = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
      const result = await res.json().catch(() => ({}));
      if (res.ok && result.ok) return true;
      showToast(result.error || 'This could not be saved. Please try again.', { icon: 'alert-circle' });
    } catch (e) {
      showToast('No connection. Please try again.', { icon: 'alert-circle' });
    }
    return false;
  }

  async function save(id, stage, details) {
    if (await post(`/api/applicants/${id}/stage`, { stage, ...details })) window.location.reload();
    else resetSelects();
  }

  function resetSelects() {
    document.querySelectorAll('[data-move-select]').forEach((el) => { el.value = find(el.dataset.id).stage; });
  }

  // datetime-local wants the local time without a zone
  function localValue(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
  }

  function move(id, stage) {
    const c = find(id);
    const modal = { Interview: 'interview-modal', Rejected: 'reject-modal' }[stage];
    if (!modal) { save(id, stage); return; }
    moving = c;
    byId(modal).querySelector('[data-person]').textContent = c.name;
    byId('interview-at').value = localValue(c.interview_at);
    byId('interview-details').value = c.interview_details;
    byId('reject-feedback').value = c.feedback;
    openModal(modal);
  }

  window.cancelMove = (modal) => { closeModal(modal); resetSelects(); };

  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  byId('interview-zone').textContent = zone;
  byId('interview-form').addEventListener('submit', (e) => {
    e.preventDefault();
    const at = byId('interview-at').value;
    save(moving.id, 'Interview', { interview_at: at ? new Date(at).toISOString() : '', timezone: zone, interview_details: byId('interview-details').value });
  });
  byId('reject-form').addEventListener('submit', (e) => {
    e.preventDefault();
    save(moving.id, 'Rejected', { feedback: byId('reject-feedback').value });
  });

  function viewProfile(id) {
    const c = find(id);
    const line = (label, value) => `<div class="flex justify-between gap-3"><span class="text-ink/50">${label}</span><span class="font-medium text-navy text-right break-words">${esc(value)}</span></div>`;
    const text = (label, value) => (value ? `<div><span class="text-ink/50 block mb-1">${label}</span><p class="whitespace-pre-line break-words text-navy">${esc(value)}</p></div>` : '');
    byId('profile-modal-body').innerHTML = `
      <div class="flex items-center gap-3 mb-4">
        <span class="w-14 h-14 rounded-full bg-cream-dim text-navy flex items-center justify-center font-display font-bold">${esc(c.avatar_initials)}</span>
        <div><p class="font-display font-semibold text-navy">${esc(c.name)}</p><p class="text-xs text-ink/50">${esc(c.title)}</p></div>
      </div>
      <div class="space-y-3">
        ${line('Applied for', c.job_title)}${line('Applied on', c.applied_date)}${line('Email', c.email)}
        ${c.location ? line('Location', c.location) : ''}${line('Experience', c.experience)}
        <div><span class="text-ink/50 block mb-1.5">Skills</span><div class="flex flex-wrap gap-1.5">${c.skills.map((s) => `<span class="chip">${esc(s)}</span>`).join('')}</div></div>
        ${c.answers.map((x) => text(esc(x.q), x.a + (x.want && x.want !== x.a ? ` (you hoped for: ${x.want})` : ''))).join('')}
        ${text('Cover note', c.cover_note)}${text('Your feedback', c.feedback)}
        ${c.has_cv ? `<a class="btn btn-outline btn-sm" href="/employer/applicants/${c.id}/cv"><i data-lucide="download" class="w-4 h-4"></i>Download CV</a>` : '<p class="text-xs text-ink/50">This candidate has not uploaded a CV file.</p>'}
      </div>`;
    openModal('profile-modal');
    if (window.lucide) lucide.createIcons();
  }

  document.addEventListener('click', async (e) => {
    const el = e.target.closest('[data-move], [data-view-profile], [data-delete-application]');
    if (!el) return;
    if (el.dataset.move) move(el.dataset.id, el.dataset.move);
    else if (el.dataset.viewProfile) viewProfile(el.dataset.viewProfile);
    else if (window.confirm('Permanently delete this application? This cannot be undone.')
             && await post(`/api/employer/applications/${el.dataset.deleteApplication}/delete`)) window.location.reload();
  });
  document.querySelectorAll('[data-move-select]').forEach((el) => el.addEventListener('change', () => move(el.dataset.id, el.value)));
})();
