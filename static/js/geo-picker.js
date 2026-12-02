/* JOBFLEX worldwide location pickers.
 *
 *  1) Global search box     <input data-geo-search>
 *       type "hyd"  ->  Hyderabad, Telangana, India  /  Hyderabad, Sindh, Pakistan ...
 *
 *  2) Cascading picker      <div data-geo-cascade data-name="location" data-value="Melbourne, Victoria, Australia"></div>
 *       Country -> State/Province -> District/County -> City/Area
 *       The level names change with the country (India: State / UT, District, City / Area;
 *       United States: State, County, City; Vietnam: Province, City / Town ...).
 *       Submits hidden fields:  <name> (full text), <name>_country, <name>_state, <name>_district, <name>_city
 */
(function () {
  'use strict';
  var CACHE = {};
  var STYLE_ID = 'geo-picker-style';

  function injectStyle() {
    if (document.getElementById(STYLE_ID)) return;
    var s = document.createElement('style'); s.id = STYLE_ID;
    s.textContent =
      '.geo-wrap{position:relative;flex:1 1 auto;min-width:0;width:100%}' +
      '.geo-dd{position:absolute;left:0;right:0;min-width:16rem;top:calc(100% + 4px);z-index:400;max-height:15.5rem;overflow-y:auto;background:#0E1736;color:#EAF0FF;' +
      'border:1px solid rgba(255,255,255,.14);border-radius:.8rem;box-shadow:0 18px 40px -12px rgba(0,0,0,.55);padding:.3rem;display:none}' +
      '.geo-dd.open{display:block}' +
      '.geo-dd button{display:flex;width:100%;align-items:center;gap:.5rem;text-align:left;padding:.5rem .65rem;border-radius:.55rem;font-size:.85rem;line-height:1.25;color:inherit;background:transparent;border:0;cursor:pointer}' +
      '.geo-dd button:hover,.geo-dd button.active{background:rgba(45,217,184,.16)}' +
      '.geo-dd small{margin-left:auto;opacity:.55;font-size:.7rem;white-space:nowrap}' +
      '.geo-dd .geo-empty{padding:.6rem .75rem;font-size:.8rem;opacity:.6}' +
      '.geo-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:.85rem}' +
      '@media(max-width:560px){.geo-grid{grid-template-columns:1fr}}' +
      '.geo-field label{display:block;font-size:.8rem;font-weight:600;margin-bottom:.35rem;opacity:.85}' +
      '.geo-field[hidden]{display:none}' +
      '.geo-input{width:100%;font-size:.875rem;border:1px solid rgba(255,255,255,.18);border-radius:.75rem;padding:.65rem .8rem;background:rgba(255,255,255,.06);color:inherit;outline:none}' +
      '.geo-input:focus{border-color:#2DD9B8;box-shadow:0 0 0 3px rgba(45,217,184,.18)}' +
      '.geo-input:disabled{opacity:.5;cursor:not-allowed}' +
      '.geo-hint{font-size:.72rem;opacity:.6;margin-top:.35rem}';
    document.head.appendChild(s);
  }

  function api(path, params) {
    var qs = Object.keys(params || {}).map(function (k) { return k + '=' + encodeURIComponent(params[k] == null ? '' : params[k]); }).join('&');
    var url = '/api/geo/' + path + (qs ? '?' + qs : '');
    if (CACHE[url]) return Promise.resolve(CACHE[url]);
    return fetch(url, { credentials: 'same-origin' }).then(function (r) { return r.json(); }).then(function (j) { CACHE[url] = j; return j; }).catch(function () { return []; });
  }

  /* Admin setting: "AU" (Australia only) or "WORLD". Fetched once per page. */
  var SCOPE_P = null;
  function scope() {
    if (!SCOPE_P) SCOPE_P = fetch('/api/geo/scope', { credentials: 'same-origin' }).then(function (r) { return r.json(); })
      .catch(function () { return { scope: 'WORLD', country: null }; });
    return SCOPE_P;
  }

  /* Generic dropdown attached to an input. fetcher(query) -> Promise<[{text, sub?, value?}]> */
  function typeahead(input, fetcher, onPick, opts) {
    opts = opts || {};
    var wrap = input.parentNode;
    if (!wrap.classList.contains('geo-wrap')) {
      wrap = document.createElement('div'); wrap.className = 'geo-wrap'; input.parentNode.insertBefore(wrap, input); wrap.appendChild(input);
    }
    var dd = document.createElement('div'); dd.className = 'geo-dd'; dd.setAttribute('role', 'listbox'); wrap.appendChild(dd);
    var items = [], active = -1, timer = null, seq = 0;
    input.setAttribute('autocomplete', 'off'); input.setAttribute('aria-autocomplete', 'list');

    function close() { dd.classList.remove('open'); active = -1; }
    function paint(list, q) {
      items = list; dd.innerHTML = '';
      if (!list.length) {
        if (q && opts.emptyText !== false) { var e = document.createElement('div'); e.className = 'geo-empty'; e.textContent = opts.emptyText || 'No matches — you can keep what you typed.'; dd.appendChild(e); dd.classList.add('open'); }
        else close();
        return;
      }
      list.forEach(function (it, i) {
        var b = document.createElement('button'); b.type = 'button'; b.setAttribute('role', 'option');
        b.innerHTML = '<span></span><small></small>'; b.firstChild.textContent = it.text; b.lastChild.textContent = it.sub || '';
        b.addEventListener('mousedown', function (ev) { ev.preventDefault(); pick(i); });
        dd.appendChild(b);
      });
      active = -1; dd.classList.add('open');
    }
    function pick(i) { var it = items[i]; if (!it) return; close(); onPick(it); }
    function run() {
      var q = input.value.trim(), my = ++seq;
      if (opts.minChars && q.length < opts.minChars) { close(); return; }
      fetcher(q).then(function (list) { if (my === seq) paint(list || [], q); });
    }
    input.addEventListener('input', function () { clearTimeout(timer); timer = setTimeout(run, 110); });
    input.addEventListener('focus', function () { if (!opts.minChars || input.value.trim().length >= opts.minChars) run(); });
    input.addEventListener('blur', function () { setTimeout(close, 120); });
    input.addEventListener('keydown', function (ev) {
      var btns = dd.querySelectorAll('button');
      if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
        if (!dd.classList.contains('open')) { run(); return; }
        ev.preventDefault(); active = (active + (ev.key === 'ArrowDown' ? 1 : -1) + btns.length) % btns.length;
        btns.forEach(function (b, i) { b.classList.toggle('active', i === active); });
        if (btns[active]) btns[active].scrollIntoView({ block: 'nearest' });
      } else if (ev.key === 'Enter' && dd.classList.contains('open') && active >= 0) { ev.preventDefault(); pick(active); }
      else if (ev.key === 'Escape') close();
    });
    return { close: close };
  }

  /* ------------------------------------------------------------------ 1) global search box */
  function attachSearch(input) {
    if (input.dataset.geoReady) return; input.dataset.geoReady = '1';
    scope().then(function (sc) {
      if (sc && sc.country && !input.dataset.geoKeepPlaceholder) input.placeholder = 'City or suburb in ' + sc.country.name + ' (e.g. Mel, Syd)';
    });
    typeahead(input, function (q) {
      return api('search', { q: q, country: input.dataset.geoCountry || '' }).then(function (rows) {
        return (rows || []).map(function (r) { return { text: r.label, sub: r.city ? r.country : 'Country', value: r.label, row: r }; });
      });
    }, function (it) {
      input.value = it.value; input.dispatchEvent(new Event('input', { bubbles: true })); input.dispatchEvent(new Event('change', { bubbles: true }));
      if (input.dataset.geoSubmit) { var f = input.closest('form'); if (f) f.requestSubmit ? f.requestSubmit() : f.submit(); }
    }, { minChars: 2, emptyText: false });
  }

  /* ------------------------------------------------------------------ 2) cascading picker */
  function mountCascade(root) {
    if (root.dataset.geoReady) return; root.dataset.geoReady = '1';
    var name = root.dataset.name || 'location';
    var cls = root.dataset.inputClass || 'geo-input';
    var required = root.hasAttribute('data-required');
    var st = { code: '', country: '', state: '', district: '', city: '', labels: ['State / Region', 'District', 'City / Area'], hasState: true, hasDistrict: false };

    root.innerHTML =
      '<div class="geo-grid">' +
      f('country', 'Country', 'Start typing, e.g. Aus or India') +
      f('state', 'State / Region', '') + f('district', 'District', '') + f('city', 'City / Area', '') +
      '</div><p class="geo-hint" data-hint></p>' +
      '<input type="hidden" name="' + name + '"><input type="hidden" name="' + name + '_country"><input type="hidden" name="' + name + '_state">' +
      '<input type="hidden" name="' + name + '_district"><input type="hidden" name="' + name + '_city">';
    function f(key, label, ph) {
      return '<div class="geo-field" data-f="' + key + '"' + (key === 'country' ? '' : ' hidden') + '><label>' + label + (required && key === 'country' ? ' *' : '') + '</label>' +
        '<input class="' + cls + '" data-k="' + key + '" placeholder="' + ph + '" ' + (key === 'country' && required ? 'required' : '') + '></div>';
    }
    var $ = function (k) { return root.querySelector('[data-k="' + k + '"]'); };
    var box = function (k) { return root.querySelector('[data-f="' + k + '"]'); };
    var hid = function (suffix) { return root.querySelector('input[type=hidden][name="' + name + suffix + '"]'); };
    var hint = root.querySelector('[data-hint]');

    function composed() {
      var parts = [st.city || st.district, st.state, st.country], out = [];
      parts.forEach(function (p) { p = (p || '').trim(); if (p && out.indexOf(p) < 0) out.push(p); });
      return out.join(', ');
    }
    function sync() {
      // Country locked by the admin (Australia only) and nothing picked below it yet: keep the saved value.
      hid('').value = (st.locked && !st.state && !st.district && !st.city && root.dataset.value) ? root.dataset.value : (composed() || root.dataset.value || '');
      hid('_country').value = st.code; hid('_state').value = st.state; hid('_district').value = st.district; hid('_city').value = st.city;
      root.dataset.current = hid('').value;
      root.dispatchEvent(new CustomEvent('geochange', { bubbles: true, detail: { location: hid('').value, code: st.code, country: st.country, state: st.state, district: st.district, city: st.city } }));
    }
    function layout() {
      var labs = st.labels;
      box('state').hidden = !st.code || !st.hasState; box('district').hidden = !st.code || !st.hasDistrict; box('city').hidden = !st.code;
      box('state').querySelector('label').textContent = labs[0]; box('district').querySelector('label').textContent = labs[1] || 'District'; box('city').querySelector('label').textContent = labs[2] || 'City';
      $('state').placeholder = 'Type to search ' + labs[0].toLowerCase(); $('district').placeholder = 'Type to search ' + (labs[1] || 'district').toLowerCase();
      $('city').placeholder = 'Type to search ' + labs[2].toLowerCase();
      hint.textContent = st.code ? 'Pick from the list or type your own — ' + labs.filter(Boolean).join(' → ') + '.' : '';
    }
    function loadCountry(code, nm) {
      st.code = code; st.country = nm; st.state = st.district = st.city = '';
      $('state').value = $('district').value = $('city').value = '';
      return api('meta/' + code).then(function (m) {
        st.labels = m.labels || st.labels; st.hasState = !!m.has_state; st.hasDistrict = !!m.has_district; layout(); sync();
      });
    }

    typeahead($('country'), function (q) {
      return api('countries', { q: q }).then(function (rows) { return (rows || []).map(function (r) { return { text: (r.flag ? r.flag + ' ' : '') + r.name, sub: r.code, value: r.name, code: r.code, name: r.name }; }); });
    }, function (it) { $('country').value = it.name; loadCountry(it.code, it.name); });
    $('country').addEventListener('input', function () {                       // retyping the country resets everything below it
      if ($('country').value.trim().toLowerCase() !== st.country.toLowerCase()) { st.code = ''; st.country = $('country').value.trim(); st.state = st.district = st.city = ''; layout(); sync(); }
    });

    typeahead($('state'), function (q) { return api('states', { country: st.code, q: q }).then(function (r) { return (r || []).map(function (x) { return { text: x, value: x }; }); }); },
      function (it) { $('state').value = it.value; st.state = it.value; st.district = st.city = ''; $('district').value = $('city').value = ''; sync(); });
    $('state').addEventListener('input', function () { st.state = $('state').value.trim(); sync(); });

    typeahead($('district'), function (q) { return api('districts', { country: st.code, state: st.state, q: q }).then(function (r) { return (r || []).map(function (x) { return { text: x, value: x }; }); }); },
      function (it) { $('district').value = it.value; st.district = it.value; st.city = ''; $('city').value = ''; sync(); });
    $('district').addEventListener('input', function () { st.district = $('district').value.trim(); sync(); });

    typeahead($('city'), function (q) { return api('cities', { country: st.code, state: st.state, district: st.district, q: q }).then(function (r) { return (r || []).map(function (x) { return { text: x, value: x }; }); }); },
      function (it) { $('city').value = it.value; st.city = it.value; sync(); });
    $('city').addEventListener('input', function () { st.city = $('city').value.trim(); sync(); });

    // Best-effort prefill from a saved "City, State, Country" string
    var saved = (root.dataset.value || '').split(',').map(function (s) { return s.trim(); }).filter(Boolean);
    if (saved.length) {
      var cname = saved[saved.length - 1];
      api('countries', { q: cname }).then(function (rows) {
        var hit = (rows || []).filter(function (r) { return r.name.toLowerCase() === cname.toLowerCase(); })[0];
        if (!hit) { hid('').value = root.dataset.value; return; }
        $('country').value = hit.name;
        loadCountry(hit.code, hit.name).then(function () {
          if (saved.length >= 3 && st.hasState) { st.state = saved[saved.length - 2]; $('state').value = st.state; }
          if (saved.length >= 2) { var c = saved[0]; if (saved.length === 2 && st.hasState) { st.state = saved[0]; $('state').value = st.state; } else { st.city = c; $('city').value = c; } }
          sync();
        });
      });
      hid('').value = root.dataset.value;
    }
    layout();
    scope().then(function (sc) {
      if (!sc || !sc.country) return;                                     // worldwide: free country choice
      var c = $('country');
      c.readOnly = true; c.setAttribute('aria-readonly', 'true'); c.title = 'Locations are limited to ' + sc.country.name;
      st.locked = true;
      var savedCountry = saved.length ? saved[saved.length - 1].toLowerCase() : '';
      // a saved location in the allowed country is restored by the prefill above; otherwise start from the allowed country
      if (st.code !== sc.country.code && savedCountry !== sc.country.name.toLowerCase()) { c.value = sc.country.name; loadCountry(sc.country.code, sc.country.name); }
    });
    var form = root.closest('form');
    if (form && required) form.addEventListener('submit', function (e) { if (!st.code && !root.dataset.value) { e.preventDefault(); $('country').focus(); } });
  }

  function init(scope) {
    injectStyle();
    (scope || document).querySelectorAll('input[data-geo-search]').forEach(attachSearch);
    (scope || document).querySelectorAll('[data-geo-cascade]').forEach(mountCascade);
  }
  window.JobflexGeo = { init: init, attachSearch: attachSearch, mountCascade: mountCascade };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', function () { init(); }); else init();
})();
