// Stripe-aware publish: creates a Stripe Checkout session (server-priced) and redirects to Stripe.
// When the server has no Stripe key (demo/local) it falls back to the old instant demo publish.
window.jobflexPayAndPublish = async function (pkg, jobId) {
  const meta = document.querySelector('meta[name="csrf-token"]');
  const headers = { 'Content-Type': 'application/json', 'X-CSRF-Token': meta ? meta.content : '' };
  const res = await fetch('/api/payments/job-checkout', {
    method: 'POST', credentials: 'same-origin', headers, body: JSON.stringify({ package: pkg, job_id: jobId || null }),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok || !data.ok) throw new Error(data.error || 'Payment could not be started.');
  if (data.stripe && data.url) { window.location.assign(data.url); return 'redirect'; }
  const demo = await fetch('/api/checkout', { method: 'POST', credentials: 'same-origin', headers, body: JSON.stringify({ package: pkg, job_id: jobId || null }) });
  const d2 = await demo.json().catch(() => ({}));
  if (!demo.ok || !d2.ok) throw new Error(d2.error || 'Could not publish the job.');
  return 'published';
};

// ============================================================
// POST A JOB — multi-step wizard
// ============================================================
(function () {
  const form = document.getElementById('post-job-form');
  if (!form) return;

  let currentStep = 1;
  const totalSteps = 4;

  const backBtn = document.getElementById('wizard-back');
  const nextBtn = document.getElementById('wizard-next');
  const submitBtn = document.getElementById('wizard-submit');

  function updateStepper() {
    document.querySelectorAll('[data-step-indicator]').forEach((el) => {
      const idx = parseInt(el.dataset.stepIndicator, 10);
      const circle = el.querySelector('.step-circle');
      const label = el.querySelector('.step-label');
      if (idx < currentStep) {
        circle.classList.add('bg-mint', 'border-mint', 'text-white');
        circle.classList.remove('border-white/20', 'text-cream/40', 'bg-indigo', 'border-indigo');
        circle.style.background = ''; circle.style.borderColor = '';
        circle.innerHTML = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="3"><polyline points="20 6 9 17 4 12"/></svg>';
        label.classList.add('text-cream', 'font-medium');
        label.classList.remove('text-cream/50');
      } else if (idx === currentStep) {
        circle.classList.remove('border-white/20', 'text-cream/40', 'bg-mint', 'border-mint');
        circle.style.background = 'var(--indigo)'; circle.style.borderColor = 'var(--indigo)'; circle.style.color = 'white';
        circle.textContent = idx;
        label.classList.add('text-cream', 'font-medium');
        label.classList.remove('text-cream/50');
      } else {
        circle.classList.remove('bg-mint', 'border-mint', 'text-white');
        circle.style.background = ''; circle.style.borderColor = ''; circle.style.color = '';
        circle.classList.add('border-white/20', 'text-cream/40');
        circle.textContent = idx;
        label.classList.remove('text-cream', 'font-medium');
        label.classList.add('text-cream/50');
      }
    });
  }

  function showStep(step) {
    form.querySelectorAll('[data-step]').forEach((el) => {
      el.classList.toggle('hidden', parseInt(el.dataset.step, 10) !== step);
    });
    backBtn.classList.toggle('invisible', step === 1);
    nextBtn.classList.toggle('hidden', step === totalSteps);
    submitBtn.classList.toggle('hidden', step !== totalSteps);
    if (step === 3) fillReview();
    updateStepper();
  }

  // The price on screen is display-only: the browser sends the chosen id and the server sets the real amount.
  function chosenPlan() { return form.querySelector('input[name=package]:checked'); }
  function selectedPackage() { return chosenPlan() ? chosenPlan().value : null; }
  function submitLabel() {
    return submitBtn.dataset.stripe && chosenPlan() ? `Pay A$${chosenPlan().dataset.price} & Publish` : 'Publish Job';
  }
  function showPrice() {
    const plan = chosenPlan(), total = document.getElementById('payment-total');
    if (plan && total) total.textContent = `A$${plan.dataset.price} AUD`;
    submitBtn.textContent = submitLabel();
  }
  form.querySelectorAll('input[name=package]').forEach((el) => el.addEventListener('change', showPrice));

  // Step 3: show what the employer entered so they can confirm it before paying.
  function fillReview() {
    const box = document.getElementById('review-summary');
    if (!box) return;
    const fd = new FormData(form);
    const salary = (fd.get('salary_min') || fd.get('salary_max')) ? `${fd.get('salary_min') || '—'} – ${fd.get('salary_max') || '—'}` : '';
    const rows = [
      ['Job title', fd.get('title')], ['Location', fd.get('location')], ['Industry', fd.get('industry')],
      ['Employment type', fd.get('type')], ['Work mode', fd.get('mode')], ['Experience', fd.get('experience')],
      ['Salary', salary], ['Closing date', fd.get('closing_date') || '30 days after payment'], ['Key skills', fd.get('skills')],
      ['Description', fd.get('description')], ['Responsibilities', fd.get('responsibilities')],
      ['Requirements', fd.get('requirements')], ['Benefits', fd.get('benefits')],
      ['Questions', JSON.parse(fd.get('questions') || '[]').map((q) => q.text + (q.kind === 'yesno' && q.want ? ` (you hope for: ${q.want})` : '')).join('\n')],
    ];
    box.innerHTML = '';
    rows.forEach(([k, v]) => {
      const dt = document.createElement('dt'); dt.className = 'text-ink/50'; dt.textContent = k;
      const dd = document.createElement('dd'); dd.className = 'text-navy font-medium break-words whitespace-pre-line';
      dd.textContent = (v || '').toString().trim() || '—';
      box.append(dt, dd);
    });
  }

  function validateStep(step) {
    // Only spaces is the same as empty.
    form.querySelectorAll(`[data-step="${step}"] textarea`).forEach((el) => { if (!el.value.trim()) el.value = ''; });
    const invalid = [...form.querySelectorAll(`[data-step="${step}"] :is(input, textarea, select)`)]
      .find((el) => el.name !== 'title' && !el.checkValidity());
    if (step === 1) {
      const title = form.querySelector('input[name=title]');
      const errorEl = form.querySelector('[data-error=title]');
      if (!title.value.trim()) {
        errorEl.classList.remove('hidden');
        title.classList.add('border-rose');
        title.focus();
        return false;
      }
      errorEl.classList.add('hidden');
      title.classList.remove('border-rose');
      if (!new FormData(form).get('location')) {
        showToast('Choose the job location.', { icon: 'map-pin' });
        return false;
      }
    }
    if (invalid) { invalid.reportValidity(); return false; }
    return true;
  }

  nextBtn.addEventListener('click', () => {
    if (!validateStep(currentStep)) return;
    currentStep = Math.min(currentStep + 1, totalSteps);
    showStep(currentStep);
  });
  backBtn.addEventListener('click', () => {
    currentStep = Math.max(currentStep - 1, 1);
    showStep(currentStep);
  });

  submitBtn.addEventListener('click', async () => {
    submitBtn.disabled = true;
    submitBtn.textContent = 'Publishing…';
    const fd = new FormData(form);
    const payload = Object.fromEntries(fd.entries());
    try {
      const meta = document.querySelector('meta[name="csrf-token"]');
      const res = await fetch('/api/post-job', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': meta ? meta.content : '' }, body: JSON.stringify(payload),
      });
      const created = await res.json();
      if (!res.ok || !created.ok) throw new Error(created.error || 'Could not save the job.');
      if (await window.jobflexPayAndPublish(selectedPackage(), created.job_id) === 'redirect') return;   // off to Stripe
    } catch (e) {
      submitBtn.disabled = false;
      submitBtn.textContent = submitLabel();
      if (typeof showToast === 'function') showToast(e.message || 'Something went wrong.', { icon: 'alert-circle' }); else alert(e.message);
      return;
    }
    document.getElementById('publish-success-overlay').classList.add('open');
    document.getElementById('publish-success').classList.add('open');
    if (window.lucide) lucide.createIcons();
  });

  showPrice();
  showStep(1);
})();

// ============================================================
// CHECKOUT PAGE (standalone entry from Pricing)
// ============================================================
(function () {
  const publishBtn = document.getElementById('checkout-publish-btn');
  if (!publishBtn) return;
  publishBtn.addEventListener('click', async () => {
    publishBtn.disabled = true;
    publishBtn.textContent = 'Processing…';
    const pkg = publishBtn.dataset.package;
    try {
      if (await window.jobflexPayAndPublish(pkg, publishBtn.dataset.job || null) === 'redirect') return;   // off to Stripe
    } catch (e) {
      publishBtn.disabled = false;
      publishBtn.textContent = publishBtn.dataset.label || 'Publish Job';
      if (typeof showToast === 'function') showToast(e.message || 'Something went wrong.', { icon: 'alert-circle' }); else alert(e.message);
      return;
    }
    document.getElementById('checkout-form-state').classList.add('hidden');
    document.getElementById('checkout-success-state').classList.remove('hidden');
    if (window.lucide) lucide.createIcons();
  });
})();
