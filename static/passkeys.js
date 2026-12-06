/* PyBank 1.6 (launch part): passkeys (WebAuthn) - sign in with a fingerprint, the face or the screen lock.
   The private key stays on the device; the server keeps only the public key and checks every signature. */
(() => {
  if (!window.PublicKeyCredential) return;                       // old browser: the buttons stay hidden
  const T = window.T || (s => s);
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || '';
  const bin = s => Uint8Array.from(atob(s.replace(/-/g, '+').replace(/_/g, '/') + '==='.slice((s.length + 3) % 4)), c => c.charCodeAt(0));
  const b64 = buf => btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  const msg = (text, bad) => { const m = document.getElementById('pkMsg'); if (m) { m.textContent = text; m.classList.toggle('bad', !!bad); } };
  const post = (url, body) => fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
    body: JSON.stringify(body || {}) }).then(async r => ({ ok: r.ok, data: await r.json().catch(() => ({})) }));
  const cancelled = e => e && (e.name === 'NotAllowedError' || e.name === 'AbortError');

  // ---------------------------------------------------------------- sign in
  const loginBtn = document.getElementById('pkLogin');
  if (loginBtn) {
    loginBtn.hidden = false;
    loginBtn.addEventListener('click', async () => {
      msg('');
      try {
        const o = await post('/passkeys/login/options');
        if (!o.ok) return msg(o.data.error || T('Something went wrong. Please try again.'), true);
        const opt = o.data;
        const cred = await navigator.credentials.get({ publicKey: { challenge: bin(opt.challenge), rpId: opt.rpId,
          timeout: opt.timeout, userVerification: opt.userVerification, allowCredentials: [] } });
        const r = await post('/passkeys/login', { next: loginBtn.dataset.next || '', credential: { id: cred.id, type: cred.type,
          response: { clientDataJSON: b64(cred.response.clientDataJSON), authenticatorData: b64(cred.response.authenticatorData),
            signature: b64(cred.response.signature), userHandle: cred.response.userHandle ? b64(cred.response.userHandle) : null } } });
        if (!r.ok) return msg(r.data.error || T('Something went wrong. Please try again.'), true);
        location.href = r.data.next || "/netbanking";
      } catch (e) {
        if (!cancelled(e)) msg(T('This device could not use a passkey. Sign in another way.'), true);
      }
    });
  }

  // ---------------------------------------------------------------- add a passkey (My account)
  const addBtn = document.getElementById('pkAdd');
  if (addBtn) {
    addBtn.addEventListener('click', async () => {
      msg('');
      try {
        const o = await post('/netbanking/passkeys/options');
        if (!o.ok) return msg(o.data.error || T('Something went wrong. Please try again.'), true);
        const opt = o.data;
        const cred = await navigator.credentials.create({ publicKey: { challenge: bin(opt.challenge), rp: opt.rp,
          user: { id: bin(opt.user.id), name: opt.user.name, displayName: opt.user.displayName },
          pubKeyCredParams: opt.pubKeyCredParams, timeout: opt.timeout, attestation: opt.attestation,
          authenticatorSelection: opt.authenticatorSelection,
          excludeCredentials: opt.excludeCredentials.map(c => ({ type: c.type, id: bin(c.id) })) } });
        const r = await post('/netbanking/passkeys', { name: document.getElementById('pkName')?.value || '', pin: document.getElementById('pkPin')?.value || '', credential: {
          id: cred.id, type: cred.type, response: { clientDataJSON: b64(cred.response.clientDataJSON),
            attestationObject: b64(cred.response.attestationObject) } } });
        if (!r.ok) return msg(r.data.error || T('Something went wrong. Please try again.'), true);
        msg(r.data.message);
        setTimeout(() => location.reload(), 900);
      } catch (e) {
        if (e && e.name === 'InvalidStateError') msg(T('This device already has a passkey for your account.'), true);
        else if (!cancelled(e)) msg(T('This device could not make a passkey.'), true);
      }
    });
  }
})();
