(() => {
  const $ = (s) => document.querySelector(s);
  const esc = (t) => String(t ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const TOKEN_KEY = 'rag_token';          // sessionStorage: cleared when the tab closes
  let CONV_KEY = 'rag_conversation_id';   // made per-user once we know who is signed in
  let conversationId = null;
  let me = null;

  const getToken = () => sessionStorage.getItem(TOKEN_KEY) || '';

  async function api(path, opts = {}) {
    const headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) };
    if (getToken()) headers.Authorization = 'Bearer ' + getToken();
    const res = await fetch(path, { ...opts, headers });
    let data = null;
    try { data = await res.json(); } catch (_) { /* non-JSON body */ }
    if (!res.ok) {
      if (res.status === 401 && !path.startsWith('/health')) { sessionStorage.removeItem(TOKEN_KEY); showLogin('Please sign in again.'); }
      const d = data && data.detail;
      const err = new Error(typeof d === 'string' ? d : d ? 'Invalid request' : `Request failed (${res.status})`);
      err.status = res.status;
      throw err;
    }
    return data;
  }

  // ---- sign in / who am I ----
  function showLogin(msg) {
    me = null; applyRole();
    $('#login').hidden = false;
    const e = $('#login-error'); e.hidden = !msg; e.textContent = msg || '';
    $('#login-token').value = ''; $('#login-token').focus();
  }

  function applyRole() {
    const admin = !!me && me.role === 'admin';
    document.querySelectorAll('.admin-only').forEach((el) => (el.hidden = !admin));  // cosmetic: the API enforces access
    $('#whoami').hidden = !me; $('#logout').hidden = !me;
    $('#whoami').textContent = me ? `${me.display_name || me.subject} (${me.role})` : '';
    if (!admin) {  // leave an admin-only view if we just lost admin rights
      const active = document.querySelector('.view.active');
      if (active && ['view-metrics', 'view-users'].includes(active.id)) document.querySelector('.tab[data-view="chat"]').click();
    }
  }

  async function startSession() {
    me = await api('/api/me');
    CONV_KEY = 'rag_conversation_id:' + me.subject;
    conversationId = localStorage.getItem(CONV_KEY) || null;
    $('#login').hidden = true; applyRole();
    log.innerHTML = '<div class="empty muted">Ask a question about your ingested Confluence pages.</div>';
    await restore();
  }

  $('#login-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    sessionStorage.setItem(TOKEN_KEY, $('#login-token').value.trim());
    try { await startSession(); }
    catch (err) { sessionStorage.removeItem(TOKEN_KEY); showLogin(err.status === 401 ? 'Invalid or expired token.' : err.message); }
  });
  $('#logout').addEventListener('click', () => {
    sessionStorage.removeItem(TOKEN_KEY); conversationId = null; log.innerHTML = ''; showLogin();
  });

  let toastTimer;
  function toast(msg, isErr) {
    const t = $('#toast');
    t.textContent = msg; t.className = 'toast' + (isErr ? ' err' : ''); t.hidden = false;
    clearTimeout(toastTimer); toastTimer = setTimeout(() => (t.hidden = true), 3500);
  }

  // ---- tabs ----
  document.querySelectorAll('.tab').forEach((b) => b.addEventListener('click', () => {
    document.querySelectorAll('.tab').forEach((x) => x.classList.toggle('active', x === b));
    document.querySelectorAll('.view').forEach((v) => v.classList.toggle('active', v.id === 'view-' + b.dataset.view));
    if (b.dataset.view === 'documents') loadDocs();
    if (b.dataset.view === 'metrics') loadMetrics();
    if (b.dataset.view === 'users') loadUsers();
  }));

  // ---- health ----
  async function health() {
    const el = $('#health');
    try { await api('/health/ready'); el.className = 'health ok'; el.title = 'Database ready'; }
    catch (_) { el.className = 'health bad'; el.title = 'Database unavailable'; }
  }

  // ---- chat ----
  const log = $('#chat-log');
  const scrollDown = () => { log.scrollTop = log.scrollHeight; };
  const clearEmpty = () => { const e = log.querySelector('.empty'); if (e) e.remove(); };

  function sourcesHtml(sources) {
    if (!sources || !sources.length) return '';
    const items = sources.map((s, i) => `<div class="source"><b>[${s.index ?? i + 1}] ${esc(s.title || 'Document')}</b>` +
      `${s.section ? ' &rsaquo; ' + esc(s.section) : ''}<div class="ex">${esc(s.excerpt || '')}</div></div>`).join('');
    return `<details class="sources"><summary>${sources.length} source${sources.length > 1 ? 's' : ''}</summary>${items}</details>`;
  }

  function addMessage(role, text, extra = {}) {
    clearEmpty();
    const div = document.createElement('div');
    div.className = 'msg ' + role + (extra.error ? ' error' : '');
    let html = `<div class="bubble">${esc(text)}</div>`;
    if (role === 'assistant') {
      if (extra.status === 'no_evidence') html += '<span class="badge">no evidence found</span>';
      if (extra.status === 'needs_clarification') html += '<span class="badge">needs clarification</span>';
      if (extra.status === 'guardrail_blocked') html += '<span class="badge">blocked by guardrail</span>';
      html += sourcesHtml(extra.sources);
      if (extra.messageId) {
        html += `<div class="fb" data-mid="${extra.messageId}" data-tid="${extra.traceId || ''}">
          <button data-r="1" title="Helpful">&#128077;</button><button data-r="-1" title="Not helpful">&#128078;</button>
          <select hidden><option value="">reason…</option><option value="wrong_answer">Wrong answer</option>
          <option value="not_found">Not found</option><option value="outdated">Outdated</option><option value="other">Other</option></select></div>`;
      }
    }
    div.innerHTML = html;
    log.appendChild(div); scrollDown();
    return div;
  }

  function setConversation(id) {
    conversationId = id;
    if (id) localStorage.setItem(CONV_KEY, id); else localStorage.removeItem(CONV_KEY);
    $('#conv-label').textContent = id ? 'Conversation ' + id.slice(0, 8) : 'New conversation';
  }

  async function restore() {
    if (!conversationId) return setConversation(null);
    try {
      const data = await api(`/api/conversations/${conversationId}/messages`);
      setConversation(conversationId);
      (data.messages || []).forEach((m) => addMessage(m.role, m.content, { sources: m.citations, messageId: m.role === 'assistant' ? m.message_id : null }));
    } catch (_) { setConversation(null); }
  }

  async function send() {
    const q = $('#question').value.trim();
    if (q.length < 3) return toast('Question must be at least 3 characters', true);
    $('#question').value = ''; $('#send').disabled = true;
    addMessage('user', q);
    const wait = addMessage('assistant', '');
    wait.querySelector('.bubble').innerHTML = '<span class="typing"><i></i><i></i><i></i></span>';
    try {
      const r = await api('/api/chat', { method: 'POST', body: JSON.stringify({ question: q, conversation_id: conversationId }) });
      wait.remove();
      setConversation(r.conversation_id);
      addMessage('assistant', r.answer, { sources: r.sources, status: r.status, messageId: r.message_id, traceId: r.trace_id });
    } catch (e) {
      wait.remove(); addMessage('assistant', e.message, { error: true });
    } finally { $('#send').disabled = false; $('#question').focus(); }
  }

  $('#chat-form').addEventListener('submit', (e) => { e.preventDefault(); send(); });
  $('#question').addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); } });
  $('#new-chat').addEventListener('click', () => {
    setConversation(null); log.innerHTML = '<div class="empty muted">Ask a question about your ingested Confluence pages.</div>';
  });

  // feedback (event delegation)
  async function sendFeedback(box, rating, reason) {
    try {
      await api('/api/feedback', { method: 'POST', body: JSON.stringify({
        message_id: Number(box.dataset.mid), trace_id: box.dataset.tid || null, rating, reason: reason || null }) });
      toast('Thanks for the feedback');
    } catch (e) { toast(e.message, true); }
  }
  log.addEventListener('click', (e) => {
    const btn = e.target.closest('.fb button'); if (!btn) return;
    const box = btn.closest('.fb'); const rating = Number(btn.dataset.r);
    box.querySelectorAll('button').forEach((b) => b.classList.toggle('on', b === btn));
    box.querySelector('select').hidden = rating !== -1;
    sendFeedback(box, rating, null);
  });
  log.addEventListener('change', (e) => {
    if (e.target.tagName !== 'SELECT' || !e.target.value) return;
    sendFeedback(e.target.closest('.fb'), -1, e.target.value);
  });

  // ---- documents ----
  async function loadDocs() {
    const tb = $('#docs-table tbody');
    try {
      const { documents } = await api('/api/documents');
      tb.innerHTML = documents.length ? documents.map((d) => `<tr>
        <td>${d.url ? `<a href="${esc(d.url)}" target="_blank" rel="noopener">${esc(d.title)}</a>` : esc(d.title)}</td>
        <td>${esc(d.confluence_page_id)}</td><td>${esc(d.space_key)}</td>
        <td><span class="pill ${esc(d.status)}">${esc(d.status)}</span></td>
        <td>${esc(d.chunk_count)}</td><td>${esc(d.confluence_version)}</td>
        <td>${d.ingested_at ? esc(new Date(d.ingested_at).toLocaleString()) : '—'}</td></tr>`).join('')
        : '<tr><td colspan="7" class="muted">No documents yet. Ingest a page above.</td></tr>';
    } catch (e) { toast(e.message, true); }
  }
  $('#refresh-docs').addEventListener('click', loadDocs);
  $('#ingest-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const btn = $('#ingest-btn'), st = $('#ingest-status');
    btn.disabled = true; st.textContent = 'Ingesting… this can take a minute';
    try {
      const r = await api('/api/documents/ingest', { method: 'POST', body: JSON.stringify({ page_id: $('#page-id').value.trim(), force: $('#force').checked }) });
      st.textContent = 'Done: ' + (r.status || r.message || 'ok'); toast('Ingestion finished'); loadDocs();
    } catch (err) { st.textContent = ''; toast(err.message, true); }
    finally { btn.disabled = false; }
  });

  // ---- metrics ----
  async function loadMetrics() {
    try {
      const m = await api('/api/admin/metrics');
      const rows = (arr, key, fmt) => arr.length ? arr.map((r) => `<div class="stat"><span>${esc(fmt(r[key]))}</span><b>${esc(r.total)}</b></div>`).join('') : '<span class="muted">No data</span>';
      $('#m-docs').innerHTML = rows(m.documents, 'status', (x) => x);
      $('#m-fb').innerHTML = rows(m.feedback, 'rating', (x) => (x > 0 ? 'Helpful' : x < 0 ? 'Not helpful' : 'Neutral'));
    } catch (e) { toast(e.message, true); }
  }
  $('#refresh-metrics').addEventListener('click', loadMetrics);

  // ---- users (admin) ----
  const fmtDate = (v) => (v ? esc(new Date(v).toLocaleString()) : '—');
  async function loadUsers() {
    const tb = $('#users-table tbody');
    try {
      const { users } = await api('/api/admin/users');
      tb.innerHTML = users.map((u) => `<tr><td>${esc(u.external_id)}</td><td>${esc(u.display_name)}</td><td>${esc(u.role)}</td>
        <td><span class="pill ${u.is_active ? 'ingested' : 'disabled'}">${u.is_active ? 'active' : 'disabled'}</span></td>
        <td>${fmtDate(u.last_seen_at)}</td><td>${fmtDate(u.token_expires_at)}</td>
        <td>${u.role === 'admin' ? '' : `<button class="btn small" data-act="rotate" data-id="${esc(u.user_id)}" data-name="${esc(u.external_id)}">New token</button>
          ${u.is_active ? `<button class="btn small" data-act="disable" data-id="${esc(u.user_id)}" data-name="${esc(u.external_id)}">Disable</button>` : ''}`}</td></tr>`).join('');
    } catch (e) { toast(e.message, true); }
  }
  function showToken(name, token) {
    $('#token-user').textContent = name; $('#token-value').textContent = token; $('#token-box').hidden = false;
  }
  $('#token-close').addEventListener('click', () => { $('#token-box').hidden = true; $('#token-value').textContent = ''; });
  $('#token-copy').addEventListener('click', async () => {
    try { await navigator.clipboard.writeText($('#token-value').textContent); toast('Copied'); } catch (_) { toast('Select and copy it manually', true); }
  });
  $('#refresh-users').addEventListener('click', loadUsers);
  $('#user-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const days = $('#u-days').value.trim();
    try {
      const r = await api('/api/admin/users', { method: 'POST', body: JSON.stringify({
        external_id: $('#u-id').value.trim(), display_name: $('#u-name').value.trim(),
        email: $('#u-email').value.trim() || null, expires_in_days: days ? Number(days) : null }) });
      showToken(r.user.external_id, r.token); e.target.reset(); loadUsers();
    } catch (err) { toast(err.message, true); }
  });
  $('#users-table').addEventListener('click', async (e) => {
    const btn = e.target.closest('button[data-act]'); if (!btn) return;
    const { act, id, name } = btn.dataset;
    if (act === 'disable' && !confirm(`Disable ${name}? Their history is kept.`)) return;
    if (act === 'rotate' && !confirm(`Issue a new token for ${name}? The old one stops working immediately.`)) return;
    try {
      if (act === 'rotate') { const r = await api(`/api/admin/users/${id}/rotate-token`, { method: 'POST', body: '{}' }); showToken(name, r.token); }
      else { await api(`/api/admin/users/${id}`, { method: 'DELETE' }); toast(name + ' disabled'); }
      loadUsers();
    } catch (err) { toast(err.message, true); }
  });

  // ---- start ----
  health(); setInterval(health, 30000);
  if (getToken()) startSession().catch((err) => { if (err.status !== 401) showLogin(err.message); });
  else showLogin();
})();
