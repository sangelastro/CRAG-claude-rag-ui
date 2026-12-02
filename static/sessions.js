/* ═══════════════════════════════════════════════════════════
   CRAiG — Claude Code sessions (search, transcript, live chat)
   and team-bus notifications (bell)
═══════════════════════════════════════════════════════════ */
(function () {
'use strict';

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const wsUrl = (p) => (location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + p;
const md = (t) => {
  const html = marked.parse(String(t ?? ''));
  return window.DOMPurify ? DOMPurify.sanitize(html) : esc(t);  // model output is untrusted
};
async function api(path, opts = {}) {
  const { method = 'GET', json } = opts;
  const res = await fetch(path, { method, headers: json ? {'Content-Type': 'application/json'} : {}, body: json ? JSON.stringify(json) : undefined });
  if (!res.ok) {
    let msg = await res.text();
    try { msg = JSON.parse(msg).detail || msg; } catch (e) {}
    throw new Error(msg);
  }
  return res.json();
}
const toast = (m, t) => (window.toast ? window.toast(m, t) : console.log(m));
function fmtTs(ts) {
  if (!ts) return '';
  const d = new Date(ts);
  if (isNaN(d)) return ts;
  const now = new Date();
  const sameDay = d.toDateString() === now.toDateString();
  return sameDay ? d.toLocaleTimeString('it', {hour: '2-digit', minute: '2-digit'})
                 : d.toLocaleDateString('it', {day: '2-digit', month: '2-digit', year: '2-digit'}) + ' ' + d.toLocaleTimeString('it', {hour: '2-digit', minute: '2-digit'});
}
const shortPath = (p) => { const parts = String(p || '').split(/[\\/]/).filter(Boolean); return parts.length > 3 ? '…/' + parts.slice(-3).join('/') : (p || ''); };

const S = {
  cfg: null,
  rows: [],
  chats: {},            // key -> summary (live)
  sel: null,            // {type:'transcript'|'live', id/key}
  ws: null,
  toolEls: {},          // tool_use_id -> details element
  permEls: {},          // permission id -> card
  stream: null,
  lastCwd: localStorage.getItem('craig-ses-cwd') || '',
  mode: localStorage.getItem('craig-ses-mode') || '',
  loaded: false,
};

// ═════════════ session list ═════════════
async function loadSessions(refresh = false) {
  const q = $('ses-q').value.trim();
  const all = $('ses-all').checked;
  const sort = $('ses-sort').value;
  $('ses-list').innerHTML = '<div class="ses-empty">Caricamento sessioni…</div>';
  try {
    const d = await api(`/api/sessions?q=${encodeURIComponent(q)}&all=${all ? 1 : 0}&sort=${sort}&limit=300${refresh ? '&refresh=1' : ''}`);
    S.rows = d.rows;
    $('ses-count').textContent = q ? `${d.rows.length} risultati · ${d.method}` : `${d.total}`;
    renderList();
  } catch (e) {
    $('ses-list').innerHTML = `<div class="ses-empty">⚠ ${esc(e.message)}</div>`;
  }
}

function renderList() {
  const el = $('ses-list');
  if (!S.rows.length) { el.innerHTML = '<div class="ses-empty">Nessuna sessione trovata.<br>Prova con altre parole chiave o attiva “anche risposte di Claude”.</div>'; return; }
  el.innerHTML = S.rows.map(r => {
    const live = liveBySid(r.id);
    const active = S.sel && ((S.sel.type === 'transcript' && S.sel.id === r.id) || (S.sel.type === 'live' && live && S.sel.key === live.key));
    return `<div class="ses-item ${active ? 'active' : ''}" data-id="${esc(r.id)}">
      <div class="ses-item-top">
        ${live ? `<span class="ses-dot ${dotClass(live)}" title="aperta"></span>` : ''}
        <span class="ses-item-name ${r.name ? '' : 'unnamed'}">${esc(r.name || r.first_msg || r.id)}</span>
        ${(window.CRAIGShared && CRAIGShared.rowBadge(r)) || ''}
        ${r.score != null ? `<span class="ses-score">${r.score}%</span>` : ''}
      </div>
      ${r.name && r.first_msg ? `<div class="ses-item-first">${esc(r.first_msg)}</div>` : ''}
      <div class="ses-item-meta"><span>${esc(fmtTs(r.updated))}</span><span class="cwd" title="${esc(r.cwd)}">&lrm;${esc(r.cwd)}&lrm;</span></div>
    </div>`;
  }).join('');
  el.querySelectorAll('.ses-item').forEach(it => it.addEventListener('click', () => {
    if (window.CRAIGShared && CRAIGShared.onRowClick(it.dataset.id)) return;
    const live = liveBySid(it.dataset.id);
    if (live) openLive(live.key); else openTranscript(it.dataset.id);
  }));
}

function dotClass(c) { return c.pending ? 'pending' : (c.state || ''); }
function liveBySid(sid) { return Object.values(S.chats).find(c => c.session_id === sid && c.state !== 'closed'); }

function renderLive() {
  const list = Object.values(S.chats).filter(c => c.state !== 'closed').sort((a, b) => b.opened_at - a.opened_at);
  const sharedHtml = window.CRAIGShared ? CRAIGShared.liveItems() : {html: '', count: 0};
  $('ses-live-count').textContent = list.length + sharedHtml.count;
  $('ses-live-wrap').style.display = (list.length + sharedHtml.count) ? '' : 'none';
  $('ses-live').innerHTML = sharedHtml.html + list.map(c => {
    const row = S.rows.find(r => r.id === c.session_id);
    const name = (row && (row.name || row.first_msg)) || c.title || (c.session_id ? c.session_id.slice(0, 8) : 'Nuova sessione');
    const active = S.sel && S.sel.type === 'live' && S.sel.key === c.key;
    const stateTxt = c.pending ? '' : ({idle: 'in attesa', running: 'al lavoro', starting: 'avvio…', error: 'errore'}[c.state] || c.state);
    return `<div class="ses-item ${active ? 'active' : ''}" data-key="${esc(c.key)}">
      <div class="ses-item-top"><span class="ses-dot ${dotClass(c)}"></span><span class="ses-item-name">${esc(name)}</span>
      ${c.pending ? `<span class="ses-flag">⚠ ${c.pending} da approvare</span>` : `<span class="ses-item-meta">${esc(stateTxt)}</span>`}</div>
      <div class="ses-item-meta"><span class="cwd" title="${esc(c.cwd)}">&lrm;${esc(c.cwd)}&lrm;</span></div>
    </div>`;
  }).join('');
  $('ses-live').querySelectorAll('.ses-item[data-key]').forEach(it => it.addEventListener('click', () => openLive(it.dataset.key)));
  if (window.CRAIGShared) CRAIGShared.bindLive($('ses-live'));
  updateNavBadge();
}

function updateNavBadge() {
  const pending = Object.values(S.chats).reduce((n, c) => n + (c.state !== 'closed' ? (c.pending || 0) : 0), 0)
                + (window.CRAIGShared ? CRAIGShared.waitingCount() : 0);
  const nav = document.querySelector('[data-view="sessions"] .nav-icon');
  if (nav) nav.dataset.badge = pending ? String(pending) : '';
  document.title = (pending ? `(${pending}) ` : '') + 'CRAiG';
}

// ═════════════ chat pane ═════════════
function showPane(on) {
  if (window.CRAIGShared) CRAIGShared.leave();
  $('chat-placeholder').style.display = on ? 'none' : 'flex';
  ['chat-header', 'chat-msgs', 'chat-composer'].forEach(id => $(id).style.display = on ? '' : 'none');
}

function resetMsgs() {
  $('chat-col').innerHTML = '';
  S.toolEls = {}; S.permEls = {}; S.stream = null;
}

function closeWs() { if (S.ws) { S.ws.onclose = null; S.ws.close(); S.ws = null; } }

async function openTranscript(sid, limit) {
  closeWs();
  S.sel = {type: 'transcript', id: sid};
  renderList(); renderLive();
  showPane(true);
  const row = S.rows.find(r => r.id === sid) || {};
  setHeader({title: row.name || row.first_msg || sid, sub: `${row.cwd || ''}  ·  ${sid}`, live: false});
  $('chat-composer').style.display = 'none';
  resetMsgs();
  $('chat-col').innerHTML = '<div class="msg-system">Caricamento conversazione…</div>';
  try {
    const t = await api(`/api/sessions/${sid}/transcript${limit ? `?limit=${limit}` : ''}`);
    resetMsgs();
    if (t.truncated) addNote(`Mostrati gli ultimi ${t.events.length} di ${t.total} elementi`, 'Mostra tutto', () => openTranscript(sid, 20000));
    t.events.forEach(ev => render(ev, true));
    const bar = document.createElement('div');
    bar.className = 'perm-actions';
    bar.style.cssText = 'align-self:center;margin:10px 0 4px';
    bar.innerHTML = `<button class="btn btn-primary btn-sm" title="Sessione condivisa: la vedi e la usi qui e nel terminale (craig attach)">▶ Riprendi (condivisa con il terminale)</button>
      <button class="btn btn-ghost btn-sm" title="Chat via Agent SDK, solo nel browser">Chat semplice</button>`;
    const [b1, b2] = bar.querySelectorAll('button');
    b1.onclick = () => window.CRAIGShared ? CRAIGShared.resume(sid, row.cwd) : resumeSession(sid);
    b2.onclick = () => resumeSession(sid);
    $('chat-col').appendChild(bar);
    scrollBottom(true);
  } catch (e) {
    $('chat-col').innerHTML = `<div class="msg-system err">⚠ ${esc(e.message)}</div>`;
  }
}

async function resumeSession(sid) {
  try {
    const c = await api('/api/chats', {method: 'POST', json: {session_id: sid, permission_mode: S.mode || null}});
    S.chats[c.key] = c; renderLive();
    openLive(c.key);
  } catch (e) { toast('Impossibile riprendere: ' + e.message, 'error'); }
}

async function openLive(key) {
  closeWs();
  const c = S.chats[key];
  if (!c) return;
  S.sel = {type: 'live', key};
  renderList(); renderLive();
  showPane(true);
  setHeaderFromChat(c);
  $('chat-composer').style.display = '';
  resetMsgs();
  // history before this live chat was opened, then everything since (replayed by the server)
  if (c.session_id && !c.key.startsWith('new-')) {
    try {
      const t = await api(`/api/sessions/${c.session_id}/transcript?before=${c.opened_at}`);
      if (S.sel?.key !== key) return;
      if (t.truncated) addNote(`Storico: ultimi ${t.events.length} di ${t.total} elementi`);
      t.events.forEach(ev => render(ev, true));
      if (t.events.length) { const sep = document.createElement('div'); sep.className = 'transcript-sep'; sep.textContent = 'ripresa da CRAiG'; $('chat-col').appendChild(sep); }
    } catch (e) { /* new or unreadable: live events only */ }
  }
  connectChat(key);
  scrollBottom(true);
  setTimeout(() => $('chat-input').focus(), 50);
}

function connectChat(key) {
  const ws = new WebSocket(wsUrl(`/ws/chat/${encodeURIComponent(key)}`));
  S.ws = ws;
  ws.onmessage = (m) => {
    if (S.ws !== ws) return;
    const ev = JSON.parse(m.data);
    if (ev.kind === 'hello') { S.chats[key] = {...S.chats[key], ...ev}; setHeaderFromChat(S.chats[key]); return; }
    if (ev.kind === 'state') {
      const c = S.chats[key]; if (c) { c.state = ev.state; c.error = ev.error; c.pending = ev.pending ?? c.pending; setHeaderFromChat(c); renderLive(); }
      if (ev.state === 'error' && ev.error) render({kind: 'system', subtype: 'error', text: ev.error});
      return;
    }
    render(ev, false);
  };
  ws.onclose = () => { if (S.ws === ws) setTimeout(() => { if (S.ws === ws && S.chats[key]) connectChat(key); }, 1500); };
}

function setHeader({title, sub, live, state, mode}) {
  $('ch-title').textContent = title || '';
  $('ch-sub').textContent = sub || '';
  $('ch-sub').title = sub || '';
  $('ch-live-ctrls').style.display = live ? 'flex' : 'none';
  if (live) {
    const labels = {idle: 'Pronto', running: 'Al lavoro…', starting: 'Avvio di Claude Code…', error: 'Errore', closed: 'Chiusa'};
    $('ch-state').innerHTML = `<span class="ses-dot ${state}"></span>${labels[state] || state}`;
    $('ch-stop').style.display = state === 'running' ? '' : 'none';
    if (mode) $('ch-mode').value = mode;
  }
}
function setHeaderFromChat(c) {
  const row = S.rows.find(r => r.id === c.session_id) || {};
  setHeader({title: row.name || row.first_msg || c.title || 'Nuova sessione', sub: `${c.cwd}${c.session_id ? '  ·  ' + c.session_id : ''}`,
             live: true, state: c.pending ? 'pending' : c.state, mode: c.permission_mode});
  if (c.pending) $('ch-state').innerHTML = `<span class="ses-dot pending"></span>In attesa di approvazione`;
}

function addNote(text, btnLabel, onClick) {
  const n = document.createElement('div');
  n.className = 'transcript-note';
  n.innerHTML = `<span>${esc(text)}</span>${btnLabel ? `<button class="btn btn-ghost btn-xs">${esc(btnLabel)}</button>` : ''}`;
  if (btnLabel) n.querySelector('button').onclick = onClick;
  $('chat-col').appendChild(n);
}

function nearBottom() { const m = $('chat-msgs'); return m.scrollHeight - m.scrollTop - m.clientHeight < 140; }
function scrollBottom(force) { const m = $('chat-msgs'); if (force || nearBottom()) m.scrollTop = m.scrollHeight; }

// ── rendering ──
function toolSummary(name, input) {
  input = input || {};
  const pick = input.command || input.file_path || input.notebook_path || input.pattern || input.url || input.query || input.description || input.prompt || input.skill || '';
  if (pick) return String(pick).split('\n')[0].slice(0, 240);
  try { return JSON.stringify(input).slice(0, 200); } catch (e) { return ''; }
}
function toolInputText(name, input) {
  if (!input) return '';
  if (name === 'Bash' && input.command) return '$ ' + input.command + (input.description ? `\n# ${input.description}` : '');
  if (name === 'Edit' && input.old_string != null) return `${input.file_path}\n\n--- old\n${input.old_string}\n\n+++ new\n${input.new_string}`;
  if (name === 'Write' && input.content != null) return `${input.file_path}\n\n${String(input.content).slice(0, 8000)}`;
  try { return JSON.stringify(input, null, 2); } catch (e) { return String(input); }
}

function append(el, parent) {
  const stick = nearBottom();
  if (parent) el.classList.add('msg-sub');
  $('chat-col').appendChild(el);
  if (stick) scrollBottom(true);
  return el;
}

function render(ev, historic) {
  const k = ev.kind;
  if (k === 'delta') {
    if (ev.parent) return;
    if (!S.stream) { S.stream = document.createElement('div'); S.stream.className = 'msg msg-assistant streaming'; append(S.stream); }
    S.stream.textContent += ev.text;
    scrollBottom();
    return;
  }
  if (k === 'delta_reset') { if (S.stream) { S.stream.remove(); S.stream = null; } return; }
  if (k === 'assistant_text' && S.stream && !ev.parent) { S.stream.remove(); S.stream = null; }

  if (k === 'user') {
    const d = document.createElement('div'); d.className = 'msg msg-user'; d.textContent = ev.text; append(d); scrollBottom(true);
  } else if (k === 'assistant_text') {
    const d = document.createElement('div'); d.className = 'msg msg-assistant'; d.innerHTML = md(ev.text); append(d, ev.parent);
  } else if (k === 'thinking') {
    const d = document.createElement('details'); d.className = 'thinking';
    d.innerHTML = `<summary>💭 Ragionamento</summary><div class="th-body"></div>`;
    d.querySelector('.th-body').textContent = ev.text; append(d, ev.parent);
  } else if (k === 'tool_use') {
    const d = document.createElement('details'); d.className = 'tool';
    d.innerHTML = `<summary><span class="tool-name"></span><span class="tool-sum"></span><span class="tool-status">${historic ? '' : '⏳'}</span></summary>
      <div class="tool-label">Input</div><pre class="tool-input"></pre>`;
    d.querySelector('.tool-name').textContent = ev.name;
    d.querySelector('.tool-sum').textContent = toolSummary(ev.name, ev.input);
    d.querySelector('.tool-input').textContent = toolInputText(ev.name, ev.input);
    if (ev.id) S.toolEls[ev.id] = d;
    append(d, ev.parent);
  } else if (k === 'tool_result') {
    const d = S.toolEls[ev.tool_use_id];
    if (!d) return;
    const st = d.querySelector('.tool-status');
    st.textContent = ev.is_error ? '✗' : '✓'; st.className = 'tool-status ' + (ev.is_error ? 'err' : 'ok');
    d.insertAdjacentHTML('beforeend', `<div class="tool-label">Risultato</div><pre class="tool-result ${ev.is_error ? 'err' : ''}"></pre>`);
    d.querySelector('.tool-result').textContent = ev.content || '(vuoto)';
    if (ev.is_error && !historic) d.open = true;
  } else if (k === 'permission') {
    renderPermission(ev);
  } else if (k === 'permission_done') {
    const c = S.permEls[ev.id];
    if (c) { c.classList.add('done'); c.querySelectorAll('button,input,textarea').forEach(b => b.disabled = true);
      const t = c.querySelector('.perm-title'); if (t) t.insertAdjacentHTML('beforeend', ev.allow ? ' <span class="badge badge-ok">consentito</span>' : ' <span class="badge badge-warn">negato</span>'); }
  } else if (k === 'system') {
    if (ev.subtype === 'init') { if (S.sel?.type === 'live') { const c = S.chats[S.sel.key]; if (c) { c.session_id = ev.session_id; c.permission_mode = ev.permission_mode; setHeaderFromChat(c); } } return; }
    const d = document.createElement('div'); d.className = 'msg-system' + (ev.subtype === 'error' ? ' err' : '');
    d.textContent = ev.text || ev.subtype; append(d);
  } else if (k === 'result') {
    const d = document.createElement('div'); d.className = 'msg-result' + (ev.is_error ? ' err' : '');
    const secs = ev.duration_ms ? (ev.duration_ms / 1000).toFixed(1) + ' s' : '';
    const aborted = /aborted/.test(ev.terminal_reason || '');
    d.textContent = [aborted ? '⏹ interrotto' : (ev.is_error ? '✗ errore' : '✓ completato'), secs, ev.cost_usd != null ? '$' + Number(ev.cost_usd).toFixed(3) : '',
                     (ev.errors || []).join(' ')].filter(Boolean).join(' · ');
    append(d);
  }
}

function renderPermission(ev) {
  const card = document.createElement('div');
  card.className = 'perm-card';
  S.permEls[ev.id] = card;
  const send = (payload) => { if (S.ws) S.ws.send(JSON.stringify({type: 'permission', id: ev.id, ...payload})); };

  if (ev.tool === 'AskUserQuestion' && ev.input && Array.isArray(ev.input.questions)) {
    card.innerHTML = `<div class="perm-title">❓ Claude ti chiede</div>`;
    ev.input.questions.forEach((q, qi) => {
      const b = document.createElement('div'); b.className = 'q-block'; b.dataset.q = q.question;
      const type = q.multiSelect ? 'checkbox' : 'radio';
      b.innerHTML = `<div class="q-head">${esc(q.header || '')}</div><div class="q-text">${esc(q.question)}</div>` +
        (q.options || []).map((o, oi) => `<label class="q-opt"><input type="${type}" name="q${ev.id}_${qi}" value="${esc(o.label)}"><span>${esc(o.label)}<small>${esc(o.description || '')}</small></span></label>`).join('') +
        `<input class="inp" placeholder="Altro (risposta libera)…" data-other>`;
      card.appendChild(b);
    });
    const act = document.createElement('div'); act.className = 'perm-actions';
    act.innerHTML = `<button class="btn btn-primary btn-sm">Invia risposte</button><button class="btn btn-ghost btn-sm">Salta</button>`;
    act.children[0].onclick = () => {
      const answers = {};
      card.querySelectorAll('.q-block').forEach(b => {
        const vals = [...b.querySelectorAll('input:checked')].map(i => i.value);
        const other = b.querySelector('[data-other]').value.trim();
        if (other) vals.push(other);
        answers[b.dataset.q] = vals.join(', ');
      });
      send({allow: true, answers});
    };
    act.children[1].onclick = () => send({allow: false, message: 'The user preferred not to answer.'});
    card.appendChild(act);
  } else if (ev.tool === 'ExitPlanMode') {
    card.innerHTML = `<div class="perm-title">📋 Piano pronto: procedere?</div><div class="plan-body msg-assistant"></div>
      <div class="perm-actions"><button class="btn btn-primary btn-sm">Approva il piano</button><input class="inp" placeholder="Oppure indica cosa cambiare…"><button class="btn btn-ghost btn-sm">Continua a pianificare</button></div>`;
    card.querySelector('.plan-body').innerHTML = md(ev.input?.plan || '');
    const [ok, inp, no] = card.querySelectorAll('.perm-actions > *');
    ok.onclick = () => send({allow: true});
    no.onclick = () => send({allow: false, message: inp.value.trim() || 'Keep planning.'});
  } else {
    const title = ev.title || `Claude vuole usare ${ev.display_name || ev.tool}`;
    card.innerHTML = `<div class="perm-title">🔐 <span></span></div>${ev.description || ev.decision_reason ? '<div class="perm-desc"></div>' : ''}<pre></pre>
      <div class="perm-actions"><button class="btn btn-success btn-sm">Consenti</button>${ev.can_always ? '<button class="btn btn-ghost btn-sm">Consenti sempre</button>' : ''}
      <input class="inp" placeholder="Motivo (facoltativo) se neghi…"><button class="btn btn-danger btn-sm">Nega</button></div>`;
    card.querySelector('.perm-title span').textContent = title;
    const desc = card.querySelector('.perm-desc'); if (desc) desc.textContent = [ev.description, ev.decision_reason].filter(Boolean).join(' — ');
    card.querySelector('pre').textContent = toolInputText(ev.tool, ev.input);
    const btns = card.querySelectorAll('.perm-actions button');
    btns[0].onclick = () => send({allow: true});
    if (ev.can_always) btns[1].onclick = () => send({allow: true, always: true});
    const inp = card.querySelector('.perm-actions input');
    btns[btns.length - 1].onclick = () => send({allow: false, message: inp.value.trim() || undefined});
  }
  append(card);
  scrollBottom(true);
}

// ── composer ──
function sendPrompt() {
  const ta = $('chat-input');
  const text = ta.value;
  if (!text.trim() || !S.ws || S.ws.readyState !== 1) return;
  S.ws.send(JSON.stringify({type: 'prompt', text}));
  ta.value = ''; autoGrow();
}
function autoGrow() { const ta = $('chat-input'); ta.style.height = 'auto'; ta.style.height = Math.min(ta.scrollHeight, 240) + 'px'; }

// ── new session ──
function openNewModal() {
  $('ses-new-cwd').value = S.lastCwd || (S.cfg && S.cfg.home) || '';
  $('ses-new-mode').value = S.mode || '';
  $('ses-new-modal').classList.add('open');
  setTimeout(() => $('ses-new-cwd').focus(), 30);
}
async function startNew() {
  const cwd = $('ses-new-cwd').value.trim();
  const mode = $('ses-new-mode').value;
  if (window.CRAIGShared && !$('ses-new-sdk').checked) {
    S.lastCwd = cwd; localStorage.setItem('craig-ses-cwd', cwd);
    if (await CRAIGShared.startNew(cwd, $('ses-new-name').value.trim(), mode)) $('ses-new-modal').classList.remove('open');
    return;
  }
  try {
    const c = await api('/api/chats', {method: 'POST', json: {cwd, permission_mode: mode || null}});
    S.lastCwd = cwd; localStorage.setItem('craig-ses-cwd', cwd);
    $('ses-new-modal').classList.remove('open');
    S.chats[c.key] = c; renderLive(); openLive(c.key);
  } catch (e) { toast(e.message, 'error'); }
}

// ═════════════ global events (chat states + team-bus) ═════════════
function connectEvents() {
  const ws = new WebSocket(wsUrl('/ws/events'));
  ws.onmessage = (m) => {
    const ev = JSON.parse(m.data);
    if (ev.kind === 'chat_state') onChatState(ev);
    else if (ev.kind === 'teambus') TB.onNotification(ev);
    else if (ev.kind === 'teambus_status') TB.onStatus(ev);
    else if ((ev.kind === 'shared_state' || ev.kind === 'agents') && window.CRAIGShared) CRAIGShared.onEvent(ev);
  };
  const presence = () => { try { ws.readyState === 1 && ws.send(JSON.stringify({type: 'presence', visible: !document.hidden, focused: document.hasFocus()})); } catch (e) {} };
  ws.onopen = presence;
  S.presence = presence;
  ws.onclose = () => setTimeout(connectEvents, 2000);
  const ka = setInterval(() => { if (ws.readyState > 1) return clearInterval(ka); try { ws.send('ping'); presence(); } catch (e) {} }, 25000);
}
['visibilitychange', 'focus', 'blur'].forEach(ev => (ev === 'visibilitychange' ? document : window).addEventListener(ev, () => S.presence && S.presence()));

function onChatState(ev) {
  const prev = S.chats[ev.key];
  if (ev.state === 'closed') { delete S.chats[ev.key]; }
  else S.chats[ev.key] = {...(prev || {}), ...ev};
  const viewing = S.sel && S.sel.type === 'live' && S.sel.key === ev.key && state.currentView === 'sessions' && !document.hidden;
  if (prev && !viewing) {
    if ((ev.pending || 0) > (prev.pending || 0)) notifyDesktop('Claude chiede un’approvazione', `${shortPath(ev.cwd)} — ${ev.title || ev.session_id || ''}`, () => { navigate('sessions'); openLive(ev.key); });
    else if (prev.state === 'running' && ev.state === 'idle') notifyDesktop('Claude ha finito', `${shortPath(ev.cwd)} — ${ev.title || ''}`, () => { navigate('sessions'); openLive(ev.key); }, true);
  }
  renderLive();
  if (S.rows.length) renderList();
  if (S.sel && S.sel.type === 'live' && S.sel.key === ev.key && S.chats[ev.key]) setHeaderFromChat(S.chats[ev.key]);
}

function notifyDesktop(title, body, onClick, quiet) {
  if (!document.hidden && quiet) { toast(`${title}: ${body}`, 'info'); return; }
  toast(`${title}: ${body}`, 'info');
  if ('Notification' in window && Notification.permission === 'granted' && document.hidden) {
    const n = new Notification(title, {body, tag: 'craig-' + title});
    n.onclick = () => { window.focus(); onClick && onClick(); n.close(); };
  }
}

// ═════════════ team-bus bell ═════════════
const TB = {
  status: null, items: [], lastChime: 0,

  async init() {
    try {
      const d = await api('/api/teambus');
      this.items = d.notifications || [];
      this.onStatus(d);
      this.renderList();
    } catch (e) {}
  },
  onStatus(st) {
    this.status = st;
    const bell = $('tb-bell');
    bell.style.display = (st.status === 'off' || st.status === 'unavailable') ? 'none' : '';
    $('tb-bell-dot').className = 'bell-dot ' + st.status;
    const unread = st.unread || 0;
    bell.classList.toggle('has-unread', unread > 0);
    $('tb-bell-badge').textContent = unread > 99 ? '99+' : String(unread);
    const labels = {listening: '🟢 In ascolto', starting: '🟡 Avvio…', moved: '🟠 L’ascolto è passato a un’altra tua sessione', error: '🔴 Errore', unavailable: 'Non disponibile', off: 'Disattivato'};
    $('tbp-status-txt').textContent = (labels[st.status] || st.status) + (st.status !== 'listening' && st.detail ? ' — ' + st.detail : '');
    $('tbp-relisten').style.display = (st.status === 'moved' || st.status === 'error') ? '' : 'none';
    bell.title = 'team-bus: ' + (labels[st.status] || st.status);
  },
  onNotification(ev) {
    this.items.unshift(ev);
    if (this.items.length > 300) this.items.pop();
    this.renderList();
    if (ev.type !== 'message') return;
    const bell = $('tb-bell');
    bell.classList.remove('ring'); void bell.offsetWidth; bell.classList.add('ring');
    if (ev.direct) this.chime();
    const title = `team-bus · ${ev.user}${ev.msg_kind && ev.msg_kind !== 'message' ? ' [' + ev.msg_kind + ']' : ''}`;
    // the server sends a native OS notification when no CRAiG tab is in the foreground
    if (!(this.status && this.status.native_notify) && 'Notification' in window && Notification.permission === 'granted' && (document.hidden || !document.hasFocus())) {
      const n = new Notification(title, {body: ev.text, tag: 'teambus-' + (ev.id || ev.seq)});
      n.onclick = () => { window.focus(); this.open(); n.close(); };
    }
    if ($('tb-panel').classList.contains('open') && !document.hidden) this.markRead();
  },
  chime() {
    // two soft bell strokes, at most once every 5 s
    const now = Date.now(); if (now - this.lastChime < 5000) return; this.lastChime = now;
    if (localStorage.getItem('craig-tb-sound') === 'off') return;
    try {
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      const stroke = (t0) => [[1318.5, .16], [1975.5, .07]].forEach(([f, g]) => {
        const o = ctx.createOscillator(), gn = ctx.createGain();
        o.type = 'sine'; o.frequency.value = f;
        gn.gain.setValueAtTime(0, ctx.currentTime + t0);
        gn.gain.linearRampToValueAtTime(g, ctx.currentTime + t0 + .01);
        gn.gain.exponentialRampToValueAtTime(.0001, ctx.currentTime + t0 + 1.4);
        o.connect(gn).connect(ctx.destination); o.start(ctx.currentTime + t0); o.stop(ctx.currentTime + t0 + 1.5);
      });
      stroke(0); stroke(.55);
      setTimeout(() => ctx.close(), 2500);
    } catch (e) {}
  },
  renderList() {
    const el = $('tbp-list');
    if (!this.items.length) { el.innerHTML = '<div class="ses-empty">Nessun messaggio dai colleghi.</div>'; return; }
    el.innerHTML = this.items.map((n, i) => n.type !== 'message'
      ? `<div class="tbp-item status">${esc(fmtTs(n.at))} · ${esc(n.text)}</div>`
      : `<div class="tbp-item ${n.read ? '' : 'unread'}" data-i="${i}">
          <div class="tbp-meta"><b>${esc(n.user)}</b>${n.host ? `<span>@${esc(n.host)}</span>` : ''}${n.id ? `<span>#${n.id}</span>` : ''}
            ${n.msg_kind && n.msg_kind !== 'message' ? `<span class="tbp-kind ${esc(n.msg_kind)}">${esc(n.msg_kind)}</span>` : ''}${n.reply_to ? `<span>↩ #${n.reply_to}</span>` : ''}
            ${n.offline ? '<span title="arrivato mentre non eri in ascolto">⏸</span>' : ''}<span class="spacer"></span><span>${esc(fmtTs(n.at))}</span></div>
          <div class="tbp-text">${esc(n.text)}</div>
          <div><button class="btn btn-ghost btn-xs" data-reply>↩ Rispondi</button></div>
        </div>`).join('');
    el.querySelectorAll('[data-reply]').forEach(b => b.onclick = (e) => {
      const item = e.target.closest('.tbp-item'); const n = this.items[+item.dataset.i];
      if (item.querySelector('.tbp-reply')) return;
      const r = document.createElement('div'); r.className = 'tbp-reply';
      r.innerHTML = `<input class="inp" placeholder="Risposta a ${esc(n.user)}…"><button class="btn btn-primary btn-xs">Invia</button>`;
      item.appendChild(r);
      const inp = r.querySelector('input'); inp.focus();
      const go = () => this.send(n.user, inp.value, n.id).then(ok => ok && r.remove());
      r.querySelector('button').onclick = go;
      inp.onkeydown = (ev) => { if (ev.key === 'Enter') go(); };
    });
  },
  async send(to, message, replyTo) {
    if (!to.trim() || !message.trim()) return false;
    try {
      const r = await api('/api/teambus/send', {method: 'POST', json: {to, message, reply_to: replyTo ?? null}});
      toast(r.text, 'ok'); return true;
    } catch (e) { toast('team-bus: ' + e.message, 'error'); return false; }
  },
  async markRead() { try { this.onStatus(await api('/api/teambus/read', {method: 'POST'})); this.items.forEach(n => n.read = true); } catch (e) {} },
  open() {
    $('tb-panel').classList.add('open');
    if ('Notification' in window && Notification.permission === 'default') Notification.requestPermission();
    this.markRead();
    setTimeout(() => this.renderList(), 400);
  },
  toggle() { $('tb-panel').classList.contains('open') ? $('tb-panel').classList.remove('open') : this.open(); },
  async who() {
    const box = $('tbp-who');
    if (box.style.display === 'block') { box.style.display = 'none'; return; }
    box.style.display = 'block'; box.textContent = 'Caricamento…';
    try { box.textContent = (await api('/api/teambus/who')).text; } catch (e) { box.textContent = '⚠ ' + e.message; }
  },
  async relisten() {
    try { const r = await api('/api/teambus/listen', {method: 'POST'}); this.onStatus(r); toast('team-bus: di nuovo in ascolto qui', 'ok'); }
    catch (e) { toast('team-bus: ' + e.message, 'error'); }
  },
};

// ═════════════ wiring ═════════════
function wire() {
  const dq = (fn, ms) => { let t; return () => { clearTimeout(t); t = setTimeout(fn, ms); }; };
  $('ses-q').addEventListener('input', dq(() => loadSessions(), 350));
  $('ses-q').addEventListener('keydown', e => { if (e.key === 'Enter') loadSessions(); });
  $('ses-all').addEventListener('change', () => loadSessions());
  $('ses-sort').addEventListener('change', () => loadSessions());
  $('ses-refresh').addEventListener('click', () => loadSessions(true));
  $('ses-new').addEventListener('click', openNewModal);
  $('ses-new-go').addEventListener('click', startNew);
  $('ses-new-cancel').addEventListener('click', () => $('ses-new-modal').classList.remove('open'));
  $('ses-new-cwd').addEventListener('keydown', e => { if (e.key === 'Enter') startNew(); if (e.key === 'Escape') $('ses-new-modal').classList.remove('open'); });

  const ta = $('chat-input');
  ta.addEventListener('input', autoGrow);
  ta.addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); sendPrompt(); }
    if (e.key === 'Escape' && S.ws) S.ws.send(JSON.stringify({type: 'interrupt'}));
  });
  $('chat-send').addEventListener('click', sendPrompt);
  $('ch-stop').addEventListener('click', () => S.ws && S.ws.send(JSON.stringify({type: 'interrupt'})));
  $('ch-mode').addEventListener('change', e => {
    S.mode = e.target.value; localStorage.setItem('craig-ses-mode', S.mode);
    if (S.ws && S.mode) S.ws.send(JSON.stringify({type: 'mode', mode: S.mode}));
  });
  $('ch-close').addEventListener('click', async () => {
    if (!S.sel || S.sel.type !== 'live') return;
    const c = S.chats[S.sel.key];
    try { await api(`/api/chats/${encodeURIComponent(S.sel.key)}/close`, {method: 'POST'}); } catch (e) {}
    closeWs(); delete S.chats[S.sel.key]; renderLive();
    if (c && c.session_id) openTranscript(c.session_id); else { S.sel = null; showPane(false); }
  });

  $('tb-bell').addEventListener('click', (e) => { e.stopPropagation(); TB.toggle(); });
  document.addEventListener('click', (e) => { if (!e.target.closest('#tb-panel') && !e.target.closest('#tb-bell')) $('tb-panel').classList.remove('open'); });
  $('tbp-who-btn').addEventListener('click', () => TB.who());
  $('tbp-relisten').addEventListener('click', () => TB.relisten());
  const snd = $('tbp-sound');
  const syncSnd = () => snd.textContent = localStorage.getItem('craig-tb-sound') === 'off' ? '🔕' : '🔔';
  syncSnd();
  snd.addEventListener('click', () => { localStorage.setItem('craig-tb-sound', localStorage.getItem('craig-tb-sound') === 'off' ? 'on' : 'off'); syncSnd(); if (localStorage.getItem('craig-tb-sound') !== 'off') { TB.lastChime = 0; TB.chime(); } });
  $('tbp-send').addEventListener('click', async () => { if (await TB.send($('tbp-to').value, $('tbp-msg').value)) $('tbp-msg').value = ''; });

  document.querySelector('[data-view="sessions"]').addEventListener('click', onShow);
}

async function onShow() {
  if (!S.loaded) {
    S.loaded = true;
    loadSessions();
    try { S.cfg = await api('/api/chats/config'); } catch (e) {}
    if (S.cfg) {
      const sel = $('ch-mode'), sel2 = $('ses-new-mode');
      const opts = '<option value="">modalità dai settings</option>' + S.cfg.permission_modes.map(m => `<option value="${m}">${m}</option>`).join('');
      sel.innerHTML = opts; sel2.innerHTML = opts;
      const missing = [!S.cfg.claude_search && 'claude-search', !S.cfg.agent_sdk && 'claude-agent-sdk'].filter(Boolean);
      if (missing.length) $('chat-placeholder').insertAdjacentHTML('beforeend', `<div class="msg-system err">Mancano: ${missing.join(', ')} — pip install -r requirements.txt</div>`);
    }
  }
}

document.addEventListener('DOMContentLoaded', () => {});
wire();
showPane(false);
connectEvents();
TB.init();
api('/api/chats').then(list => { list.forEach(c => S.chats[c.key] = c); renderLive(); }).catch(() => {});
if (location.hash === '#sessions') { navigate('sessions'); onShow(); }
if (location.hash === '#teambus') setTimeout(() => TB.open(), 300);
window.addEventListener('hashchange', () => { if (location.hash === '#teambus') TB.open(); });

window.CRAIGSessions = {openTranscript, openLive, loadSessions, teambus: TB,
  S, render, resetMsgs, showPane, setHeader, addNote, scrollBottom, closeWs, renderList, renderLive, updateNavBadge,
  api, esc, md, fmtTs, toast, shortPath, onShow};
})();
