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
  const demo = await fetch('/api/checkout', { method: 'POST', credentials: 'same-origin', headers, body: JSON.stringify({ package: pkg }) });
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

  const PACKAGE_PRICES = { basic: 19, featured: 39, urgent: 69, premium: 129 };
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
    if (step === totalSteps) updatePaymentTotal();
    updateStepper();
  }

  function selectedPackage() {
    const checked = form.querySelector('input[name=package]:checked');
    return checked ? checked.value : 'featured';
  }

  function updatePaymentTotal() {
    const pkg = selectedPackage();
    document.getElementById('payment-total').textContent = `$${PACKAGE_PRICES[pkg]}`;
  }

  function highlightPackages() {
    document.querySelectorAll('.package-option').forEach((el) => {
      const radio = el.querySelector('input[type=radio]');
      el.classList.toggle('border-indigo', radio.checked);
      el.classList.toggle('bg-indigo/5', radio.checked);
    });
  }
  document.querySelectorAll('input[name=package]').forEach((r) => r.addEventListener('change', () => { highlightPackages(); updatePaymentTotal(); }));
  highlightPackages();

  function validateStep(step) {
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
    }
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
      const res = await fetch('/api/post-job', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
      });
      const created = await res.json();
      if (!res.ok || !created.ok) throw new Error(created.error || 'Could not save the job.');
      if (await window.jobflexPayAndPublish(selectedPackage(), created.job_id) === 'redirect') return;   // off to Stripe
    } catch (e) {
      submitBtn.disabled = false;
      submitBtn.textContent = 'Publish Job';
      if (typeof showToast === 'function') showToast(e.message || 'Something went wrong.', { icon: 'alert-circle' }); else alert(e.message);
      return;
    }
    document.getElementById('publish-success-overlay').classList.add('open');
    document.getElementById('publish-success').classList.add('open');
    if (window.lucide) lucide.createIcons();
  });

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
