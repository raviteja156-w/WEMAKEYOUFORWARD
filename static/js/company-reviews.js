// Company page: write, change, delete and report a review.
(function () {
  async function post(url, body) {
    try {
      const res = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
      const data = await res.json().catch(() => ({}));
      showToast(data.message || data.error || 'This could not be saved. Please try again.', { icon: data.ok ? 'check-circle-2' : 'alert-circle' });
      return Boolean(data.ok);
    } catch (e) {
      showToast('No connection. Please try again.', { icon: 'alert-circle' });
      return false;
    }
  }
  const reloadSoon = () => window.setTimeout(() => window.location.reload(), 1500);     // time to read the message

  document.addEventListener('submit', async (e) => {
    const form = e.target.closest('[data-review-form]');
    if (!form) return;
    e.preventDefault();
    const button = form.querySelector('[type="submit"]');
    button.disabled = true;
    if (await post(`/api/companies/${form.dataset.reviewForm}/review`, Object.fromEntries(new FormData(form)))) reloadSoon();
    else button.disabled = false;
  });

  document.addEventListener('click', async (e) => {
    const remove = e.target.closest('[data-review-delete]');
    if (remove && window.confirm('Delete your review?')
        && await post(`/api/companies/${remove.dataset.reviewDelete}/review/delete`)) reloadSoon();
    const report = e.target.closest('[data-review-report]');
    if (!report) return;
    const reason = window.prompt('What is wrong with this review?');
    if (reason && await post(`/api/reviews/${report.dataset.reviewReport}/report`, { reason })) report.disabled = true;
  });
})();
