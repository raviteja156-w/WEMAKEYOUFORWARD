(function () {
  const plan = JSON.parse(document.getElementById('nx-plan-data').textContent);
  const $ = (id) => document.getElementById(id);
  // The plan is written by AI from text the user pasted: escape it before building HTML.
  const esc = (value) => String(value ?? '').replace(/[&<>"']/g, (ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
  let active = 0;

  // Run a request with its button switched off, so nothing is sent twice.
  async function withButton(button, busyText, work) {
    const label = button.innerHTML;
    button.disabled = true;
    button.textContent = busyText;
    try { await work(); } catch (e) { showToast('No connection. Please try again.', { icon: 'alert-circle' }); }
    button.disabled = false;
    button.innerHTML = label;
  }

  $('interview-setup-form').addEventListener('submit', (e) => {
    e.preventDefault();
    withButton($('btn-generate-plan'), 'Creating your plan…', async () => {
      const result = await seekerPost('/api/seeker/interview/generate', {
        job_role: $('job-role').value.trim(), job_description: $('job-description').value.trim(),
        company_requirements: $('company-requirements').value.trim(), target_days: $('target-days').value });
      if (result) window.location.reload();
    });
  });

  if (!plan.days) return;

  // ------------------------------------------------------------------ days
  $('day-tabs-container').innerHTML = plan.days.map((d, i) => `
    <button type="button" class="day-tab shrink-0 px-4 py-3 rounded-2xl bg-[#0B1438]/80 border border-white/10 hover:border-cyan-400/50 text-left transition-all min-w-[140px]" data-day="${i}">
      <p class="text-[10px] font-bold uppercase tracking-wider text-cyan-400">Day ${esc(d.day)}</p>
      <p class="text-xs font-bold text-white truncate mt-0.5">${esc(d.focus_area)}</p>
      <p class="text-[10px] text-cream/50 mt-1">${esc(d.questions_count)} questions</p>
    </button>`).join('');
  const tabs = document.querySelectorAll('[data-day]');
  tabs.forEach((tab, i) => tab.addEventListener('click', () => showDay(i)));

  function showDay(index) {
    active = index;
    const day = plan.days[index];
    tabs.forEach((tab, i) => { tab.classList.toggle('active', i === index); tab.setAttribute('aria-pressed', String(i === index)); });
    $('active-focus-pill').textContent = day.focus_area;
    $('active-day-heading').textContent = `Day ${day.day} · ${day.title}`;
    $('handwritten-paper').innerHTML = `<div class="hd">${esc(day.title)}</div><div class="ln whitespace-pre-line">${esc(day.handwritten_note)}</div>`;
    $('mock-qa-container').innerHTML = day.mock_questions.map((item, i) => `
      <div class="p-3 rounded-xl bg-white/5 border border-white/10 text-xs">
        <p class="font-bold text-cyan-200">Q${i + 1}: ${esc(item.q)}</p>
        <p class="text-cream/70 mt-1 leading-relaxed"><strong class="text-emerald-300">Coach tip:</strong> ${esc(item.a)}</p>
      </div>`).join('');
    $('quiz-container').innerHTML = (day.diagnostic_quiz || []).map((item, q) => `
      <fieldset class="p-3.5 rounded-2xl bg-white/5 border border-white/10 text-xs space-y-2.5" data-quiz="${q}">
        <legend class="font-bold text-white">Q${q + 1}: ${esc(item.question)}</legend>
        <div class="space-y-1.5">${item.options.map((option, o) => `
          <button type="button" class="w-full text-left p-2 rounded-lg bg-[#060D24] hover:bg-white/10 border border-white/10 text-cream/80 transition-colors flex items-center justify-between" data-option="${o}"><span>${esc(option)}</span><span></span></button>`).join('')}
        </div>
        <p class="hidden p-2 rounded-lg bg-emerald-500/10 border border-emerald-400/30 text-[11px] text-emerald-200" data-why></p>
      </fieldset>`).join('') || '<p class="text-xs text-cream/60">No quiz for this day.</p>';
    Object.entries(day.answers || {}).forEach(([q, chosen]) => markAnswer(Number(q), chosen));
    $('ai-answer-box').classList.add('hidden');
    $('ai-question-input').value = '';
  }

  function markAnswer(q, chosen) {
    const box = document.querySelector(`[data-quiz="${q}"]`);
    if (!box) return;
    const item = plan.days[active].diagnostic_quiz[q];
    box.querySelectorAll('[data-option]').forEach((btn, o) => {
      btn.disabled = true;
      if (o === item.correct_index) {
        btn.classList.add('bg-emerald-500/20', 'border-emerald-400', 'text-emerald-200');
        btn.lastElementChild.textContent = '✓ Correct';
      } else if (o === chosen) {
        btn.classList.add('bg-rose-500/20', 'border-rose-400', 'text-rose-200');
        btn.lastElementChild.textContent = '✗ Your answer';
      }
    });
    const why = box.querySelector('[data-why]');
    why.textContent = item.explanation;
    why.classList.toggle('hidden', !item.explanation);
  }

  $('quiz-container').addEventListener('click', async (e) => {
    const option = e.target.closest('[data-option]');
    if (!option) return;
    const box = option.closest('[data-quiz]'), day = plan.days[active];
    const question = Number(box.dataset.quiz), choice = Number(option.dataset.option);
    const buttons = box.querySelectorAll('[data-option]');
    buttons.forEach((b) => { b.disabled = true; });
    const result = await seekerPost('/api/seeker/interview/answer', { day: day.day, question, choice }).catch(() => null);
    if (!result) { buttons.forEach((b) => { b.disabled = false; }); return; }
    day.answers = { ...(day.answers || {}), [question]: choice };
    if (plan.days[active] === day) markAnswer(question, choice);
    showTopics();
  });

  // ---------------------------------------------- topics, from the real quiz answers
  function showTopics() {
    const topics = {};
    plan.days.forEach((day) => Object.entries(day.answers || {}).forEach(([q, chosen]) => {
      const item = (day.diagnostic_quiz || [])[q];
      if (!item) return;
      const t = topics[day.focus_area] || (topics[day.focus_area] = { right: 0, all: 0 });
      t.all += 1;
      if (chosen === item.correct_index) t.right += 1;
    }));
    const list = Object.entries(topics).sort((a, b) => a[1].right / a[1].all - b[1].right / b[1].all);
    $('topic-bars').innerHTML = list.map(([name, t]) => {
      const percent = Math.round(t.right / t.all * 100);
      return `<div><div class="flex justify-between text-cream/70 mb-1"><span>${esc(name)}</span><span class="font-bold text-white">${t.right} of ${t.all} right</span></div>
        <div class="w-full h-2 rounded-full bg-white/10 overflow-hidden"><div class="h-full bg-cyan-400 rounded-full" style="width:${percent}%"></div></div></div>`;
    }).join('') || '<p class="text-cream/60">Answer quiz questions to see your strong and weak topics here.</p>';
    $('btn-retrain-plan').hidden = !list.some(([, t]) => t.right < t.all);
  }

  $('btn-retrain-plan').addEventListener('click', (e) => withButton(e.currentTarget, 'Sorting your plan…', async () => {
    if (await seekerPost('/api/seeker/interview/retrain')) window.location.reload();
  }));

  // ------------------------------------------------------------- lesson tools
  function ask() {
    const question = $('ai-question-input').value.trim();
    if (!question) return;
    withButton($('btn-ask-ai'), 'Thinking…', async () => {
      const day = plan.days[active];
      const result = await seekerPost('/api/seeker/interview/ask', { topic: `${day.title} (${day.focus_area}), interview for ${plan.job_role}`, question });
      if (!result) return;
      $('ai-answer-box').textContent = result.answer;
      $('ai-answer-box').classList.remove('hidden');
    });
  }
  $('btn-ask-ai').addEventListener('click', ask);
  $('ai-question-input').addEventListener('keydown', (e) => { if (e.key === 'Enter') ask(); });

  $('btn-copy-note').addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText($('handwritten-paper').innerText);
      showToast('Lesson copied.');
    } catch (e) { showToast('Your browser did not allow copying.', { icon: 'alert-circle' }); }
  });

  showDay(0);
  showTopics();
})();
