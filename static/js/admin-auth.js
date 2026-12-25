// JOBFLEX admin authentication - browser side of WebAuthn (passkeys) + TOTP flows.
// The biometric / PIN check happens inside the device's authenticator. This script only passes the
// server's challenge to navigator.credentials and returns the signed public-key response. No biometric
// data ever reaches JavaScript or the server.
(function () {
  'use strict';
  const csrf = (document.querySelector('meta[name="csrf-token"]') || {}).content || '';
  const base = (document.querySelector('meta[name="admin-base"]') || {}).content || '';

  // ------------------------------------------------------------------ base64url <-> ArrayBuffer --
  function b64urlToBuf(s) {
    s = s.replace(/-/g, '+').replace(/_/g, '/');
    while (s.length % 4) s += '=';
    const bin = atob(s);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out.buffer;
  }
  function bufToB64url(buf) {
    const bytes = new Uint8Array(buf);
    let bin = '';
    for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  }

  function supported() {
    return !!(window.PublicKeyCredential && navigator.credentials && window.isSecureContext);
  }

  // --------------------------------------------------------------------------------- ceremonies --
  async function createPasskey(optionsJSON) {
    const o = typeof optionsJSON === 'string' ? JSON.parse(optionsJSON) : optionsJSON;
    o.challenge = b64urlToBuf(o.challenge);
    o.user.id = b64urlToBuf(o.user.id);
    (o.excludeCredentials || []).forEach((c) => { c.id = b64urlToBuf(c.id); });
    const cred = await navigator.credentials.create({ publicKey: o });
    const r = cred.response;
    return {
      id: cred.id,
      rawId: bufToB64url(cred.rawId),
      type: cred.type,
      authenticatorAttachment: cred.authenticatorAttachment || null,
      clientExtensionResults: cred.getClientExtensionResults ? cred.getClientExtensionResults() : {},
      response: {
        clientDataJSON: bufToB64url(r.clientDataJSON),
        attestationObject: bufToB64url(r.attestationObject),
        transports: r.getTransports ? r.getTransports() : [],
      },
    };
  }

  async function getPasskey(optionsJSON) {
    const o = typeof optionsJSON === 'string' ? JSON.parse(optionsJSON) : optionsJSON;
    o.challenge = b64urlToBuf(o.challenge);
    (o.allowCredentials || []).forEach((c) => { c.id = b64urlToBuf(c.id); });
    const cred = await navigator.credentials.get({ publicKey: o });
    const r = cred.response;
    return {
      id: cred.id,
      rawId: bufToB64url(cred.rawId),
      type: cred.type,
      authenticatorAttachment: cred.authenticatorAttachment || null,
      clientExtensionResults: cred.getClientExtensionResults ? cred.getClientExtensionResults() : {},
      response: {
        clientDataJSON: bufToB64url(r.clientDataJSON),
        authenticatorData: bufToB64url(r.authenticatorData),
        signature: bufToB64url(r.signature),
        userHandle: r.userHandle ? bufToB64url(r.userHandle) : null,
      },
    };
  }

  function friendlyError(err) {
    if (!err) return 'Something went wrong.';
    if (err.name === 'NotAllowedError') return 'The passkey request was cancelled or timed out. Try again.';
    if (err.name === 'InvalidStateError') return 'This device already has a passkey for this account.';
    if (err.name === 'SecurityError') return 'Passkeys need HTTPS and the correct JOBFLEX domain.';
    if (err.name === 'NotSupportedError') return 'This device or browser does not support passkeys.';
    return err.message || String(err);
  }

  // ------------------------------------------------------------------------------------ JSON API --
  async function post(path, body) {
    // Every admin auth API lives under the secret admin prefix: callers pass "/api/...".
    const res = await fetch(base + path, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
      body: JSON.stringify(body || {}),
    });
    let data = {};
    try { data = await res.json(); } catch (e) { data = { ok: false, error: 'Unexpected server response.' }; }
    data.status = res.status;
    return data;
  }

  async function reauth() {
    const opts = await post('/api/reauth/options');
    if (!opts.ok) throw new Error(opts.error || 'Could not start the passkey check.');
    const credential = await getPasskey(opts.options);
    const done = await post('/api/reauth/verify', { credential });
    if (!done.ok) throw new Error(done.error || 'Passkey check failed.');
  }

  // POST that transparently runs the passkey re-check when the server asks for it, then retries once.
  async function sensitive(path, body) {
    let data = await post(path, body);
    if (data.status === 401 && data.reauth_required) {
      await reauth();
      data = await post(path, body);
    }
    return data;
  }

  // ----------------------------------------------------------------------------------- UI helpers --
  function msg(el, text, kind) {
    if (!el) { if (text) alert(text); return; }
    el.textContent = text || '';
    el.className = 'text-xs rounded-xl p-3 ' + (kind === 'ok'
      ? 'bg-mint-soft text-emerald-800 border border-emerald-200'
      : 'bg-rose-50 text-rose-700 border border-rose-200');
    el.hidden = !text;
  }
  function busy(btn, on) {
    if (!btn) return;
    btn.disabled = on;
    btn.classList.toggle('opacity-60', on);
  }
  function showCodes(codes, container) {
    if (!container || !codes) return;
    const list = container.querySelector('[data-codes]');
    list.innerHTML = '';
    codes.forEach((c) => {
      const li = document.createElement('li');
      li.textContent = c;
      li.className = 'font-mono text-sm bg-cream-dim rounded-lg px-3 py-2 text-navy text-center';
      list.appendChild(li);
    });
    container.hidden = false;
    const copy = container.querySelector('[data-copy-codes]');
    if (copy) copy.onclick = () => navigator.clipboard && navigator.clipboard.writeText(codes.join('\n'));
    const dl = container.querySelector('[data-download-codes]');
    if (dl) dl.onclick = () => {
      const blob = new Blob(['JOBFLEX admin recovery codes (each works once)\n\n' + codes.join('\n') + '\n'], { type: 'text/plain' });
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = 'jobflex-admin-recovery-codes.txt';
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    };
  }

  window.JFAdmin = { supported, createPasskey, getPasskey, post, sensitive, reauth, friendlyError, msg, busy, showCodes };

  // ------------------------------------------------------------------------------------ page: login --
  const login = document.getElementById('jf-admin-login');
  if (login) {
    const err = document.getElementById('jf-login-msg');
    const stepPasskey = document.getElementById('jf-step-passkey');
    const stepTotp = document.getElementById('jf-step-totp');
    const btn = document.getElementById('jf-passkey-btn');
    if (!supported()) msg(err, 'This browser cannot use passkeys here. Use an up-to-date browser over HTTPS.');
    btn.addEventListener('click', async () => {
      msg(err, ''); busy(btn, true);
      try {
        const opts = await post('/api/login/options');
        if (!opts.ok) throw new Error(opts.error);
        const credential = await getPasskey(opts.options);
        const res = await post('/api/login/passkey', { credential });
        if (!res.ok) throw new Error(res.error);
        document.getElementById('jf-totp-name').textContent = res.name || '';
        stepPasskey.hidden = true; stepTotp.hidden = false;
        document.getElementById('jf-totp-code').focus();
      } catch (e) { msg(err, friendlyError(e)); } finally { busy(btn, false); }
    });
    const restart = () => { stepTotp.hidden = true; stepPasskey.hidden = false; };
    document.getElementById('jf-totp-form').addEventListener('submit', async (ev) => {
      ev.preventDefault(); msg(err, '');
      const submit = ev.target.querySelector('button[type=submit]'); busy(submit, true);
      const useRecovery = !document.getElementById('jf-recovery-wrap').hidden;
      const code = useRecovery ? document.getElementById('jf-recovery-code').value : document.getElementById('jf-totp-code').value;
      try {
        const res = await post(useRecovery ? '/api/login/recovery' : '/api/login/totp', { code });
        if (res.ok) { window.location.assign(res.redirect); return; }
        msg(err, res.error); if (res.restart) restart();
      } catch (e) { msg(err, friendlyError(e)); } finally { busy(submit, false); }
    });
    document.getElementById('jf-use-recovery').addEventListener('click', () => {
      document.getElementById('jf-recovery-wrap').hidden = false;
      document.getElementById('jf-totp-wrap').hidden = true;
      document.getElementById('jf-totp-code').required = false;
      document.getElementById('jf-recovery-code').required = true;
    });
  }

  // ------------------------------------------------------------------------------- page: enroll --
  const enroll = document.getElementById('jf-admin-enroll');
  if (enroll) {
    const err = document.getElementById('jf-enroll-msg');
    const pk = document.getElementById('jf-enroll-passkey');
    if (pk) {
      if (!supported()) msg(err, 'This browser cannot create passkeys here. Use an up-to-date browser over HTTPS.');
      pk.addEventListener('click', async () => {
        msg(err, ''); busy(pk, true);
        try {
          const opts = await post('/api/enroll/passkey/options');
          if (!opts.ok) throw new Error(opts.error);
          const credential = await createPasskey(opts.options);
          const name = (document.getElementById('jf-device-name') || {}).value || '';
          const revoke = document.getElementById('jf-revoke-others');
          const res = await post('/api/enroll/passkey/verify', { credential, name, revoke_others: revoke ? revoke.checked : true });
          if (!res.ok) throw new Error(res.error);
          window.location.assign(res.redirect || window.location.href);
        } catch (e) { msg(err, friendlyError(e)); } finally { busy(pk, false); }
      });
    }
    const totpForm = document.getElementById('jf-enroll-totp');
    if (totpForm) {
      totpForm.addEventListener('submit', async (ev) => {
        ev.preventDefault(); msg(err, '');
        const submit = totpForm.querySelector('button[type=submit]'); busy(submit, true);
        try {
          const res = await post('/api/enroll/totp/verify', { code: document.getElementById('jf-enroll-code').value });
          if (!res.ok) throw new Error(res.error);
          if (res.recovery_codes) {
            totpForm.hidden = true;
            const qr = document.getElementById('jf-qr-block'); if (qr) qr.hidden = true;
            const box = document.getElementById('jf-codes');
            showCodes(res.recovery_codes, box);
            const cont = document.getElementById('jf-codes-continue');
            const ack = document.getElementById('jf-codes-ack');
            ack.addEventListener('change', () => { cont.disabled = !ack.checked; });
            cont.addEventListener('click', () => window.location.assign(res.redirect));
          } else {
            window.location.assign(res.redirect);
          }
        } catch (e) { msg(err, friendlyError(e)); } finally { busy(submit, false); }
      });
    }
  }

  // ------------------------------------------------------------------------------ page: recover --
  const recover = document.getElementById('jf-recover-form');
  if (recover) {
    const err = document.getElementById('jf-recover-msg');
    recover.addEventListener('submit', async (ev) => {
      ev.preventDefault(); msg(err, '');
      const submit = recover.querySelector('button[type=submit]'); busy(submit, true);
      const f = new FormData(recover);
      try {
        const res = await post('/api/recover/lost-passkey', { email: f.get('email'), totp: f.get('totp'), recovery_code: f.get('recovery_code') });
        if (!res.ok) throw new Error(res.error);
        window.location.assign(res.redirect);
      } catch (e) { msg(err, friendlyError(e)); } finally { busy(submit, false); }
    });
  }

  // ------------------------------------------------------------------------- page: access link --
  if (document.getElementById('jf-admin-invite')) {
    const err = document.getElementById('jf-invite-msg');
    const btn = document.getElementById('jf-invite-open');
    const token = window.location.hash.slice(1);
    history.replaceState(null, '', window.location.pathname);       // keep the token out of the browser history
    if (!token) { msg(err, 'Open the full link that you received. If you reloaded this page, open the link again.'); btn.disabled = true; }
    btn.addEventListener('click', async () => {
      msg(err, ''); busy(btn, true);
      try {
        const res = await post('/api/invite/open', { token });
        if (!res.ok) throw new Error(res.error);
        window.location.assign(res.redirect);
      } catch (e) { msg(err, friendlyError(e)); busy(btn, false); }
    });
  }

  // ----------------------------------------------------------------------- page: admins (form) --
  const roleSelect = document.getElementById('inv-role');
  function syncRole() {
    if (!roleSelect) return;
    const main = roleSelect.value === 'super_admin';
    document.querySelectorAll('[data-guest-only]').forEach((n) => { n.hidden = main; });
    const link = document.getElementById('inv-link');
    link.querySelector('option[value=permanent]').disabled = main;
    if (main && link.value === 'permanent') link.value = '5m';
  }
  if (roleSelect) { roleSelect.addEventListener('change', syncRole); syncRole(); }

  // ---------------------------------------------------- page: security + admins (data-jf-action) --
  document.addEventListener('click', async (ev) => {
    const el = ev.target.closest('[data-jf-action]');
    if (!el) return;
    ev.preventDefault();
    const action = el.dataset.jfAction;
    const out = document.getElementById('jf-page-msg');
    if (el.dataset.confirm && !confirm(el.dataset.confirm)) return;
    msg(out, ''); busy(el, true);
    try {
      let res;
      if (action === 'add-passkey') {
        let opts = await sensitive('/api/security/passkeys/options');
        if (!opts.ok) throw new Error(opts.error);
        const credential = await createPasskey(opts.options);
        const name = prompt('Name this passkey (e.g. "Work laptop")', '') || '';
        res = await sensitive('/api/security/passkeys/verify', { credential, name });
      } else if (action === 'recovery-codes') {
        res = await sensitive('/api/security/recovery-codes');
        if (res.ok) { showCodes(res.recovery_codes, document.getElementById('jf-codes')); msg(out, 'New recovery codes created. Save them now - they will not be shown again.', 'ok'); return; }
      } else if (action === 'invite') {
        const form = document.getElementById('jf-invite-form');
        const fd = new FormData(form);
        res = await sensitive('/api/admins/invite', { name: fd.get('name'), email: fd.get('email'), role: fd.get('role'), permissions: fd.getAll('permissions'),
          link_time: fd.get('link_time'), access_time: fd.get('access_time') });
        if (res.ok) { showInvite(res); form.reset(); syncRole(); return; }
      } else if (action === 'access') {
        const row = el.closest('[data-admin-row]');
        const perms = Array.from(row.querySelectorAll('input[name=perm]:checked')).map((i) => i.value);
        res = await sensitive(el.dataset.url, { permissions: perms });
      } else if (action === 'link' || action === 'access-time') {
        const row = el.closest('[data-admin-row]');
        const pick = (n) => (row.querySelector('select[name=' + n + ']') || {}).value;
        const body = { access_time: pick('access_time') };
        if (action === 'link') body.link_time = pick('link_time');
        res = await sensitive(el.dataset.url, body);
        if (res.ok && res.invite_url) { showInvite(res); return; }
      } else {
        res = await sensitive(el.dataset.url, el.dataset.body ? JSON.parse(el.dataset.body) : {});
      }
      if (!res.ok) throw new Error(res.error);
      msg(out, res.emailed ? 'Done. The new link was emailed to the administrator.' : 'Saved.', 'ok');
      setTimeout(() => window.location.reload(), 600);
    } catch (e) { msg(out, friendlyError(e)); } finally { busy(el, false); }
  });

  function showInvite(res) {
    const box = document.getElementById('jf-invite-result');
    if (!box) return;
    box.hidden = false;
    box.querySelector('[data-invite-url]').value = res.invite_url;
    box.querySelector('[data-invite-note]').textContent = (res.emailed ? 'The link was also sent by email. ' : 'Email is not set up yet, so send this link yourself, privately. ')
      + 'It works once. Link time: ' + res.link_label + '. ' + (res.main_admin ? 'This person becomes a main admin. ' : 'Login time: ' + res.access_label + '. ')
      + 'Copy it now: it is not shown again. Reload this page to see it in the list.';
    const copy = box.querySelector('[data-copy-invite]');
    copy.onclick = async () => { await navigator.clipboard.writeText(res.invite_url); copy.textContent = 'Copied'; };
    copy.textContent = 'Copy';
    box.scrollIntoView({ block: 'center' });
  }
})();
