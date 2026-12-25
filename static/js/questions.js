// Questions for applicants on the post-job form and on the admin job form: rows on screen, one hidden JSON field to send.
document.querySelectorAll('[data-questions]').forEach((box) => {
  const list = box.querySelector('[data-question-list]');
  const add = box.querySelector('[data-question-add]');
  const field = box.querySelector('input[type="hidden"]');

  function sync() {
    const rows = [...list.children].map((row) => {
      const q = {};
      row.querySelectorAll('[data-q]').forEach((el) => { q[el.dataset.q] = el.value.trim(); });
      row.querySelector('[data-want]').classList.toggle('hidden', q.kind !== 'yesno');
      return q;
    });
    field.value = JSON.stringify(rows.filter((q) => q.text));
    add.classList.toggle('hidden', rows.length >= Number(box.dataset.max));
  }

  add.addEventListener('click', () => {
    list.appendChild(box.querySelector('[data-question-new]').content.cloneNode(true));
    if (window.lucide) window.lucide.createIcons();
    sync();
    list.lastElementChild.querySelector('input').focus();
  });
  list.addEventListener('input', sync);
  list.addEventListener('change', sync);
  list.addEventListener('click', (e) => {
    const remove = e.target.closest('[data-question-remove]');
    if (!remove) return;
    remove.closest('[data-question]').remove();
    sync();
    add.focus();
  });
  sync();
});
