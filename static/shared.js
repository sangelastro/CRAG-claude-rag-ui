/* ═══════════════════════════════════════════════════════════
   CRAiG — shared Claude Code sessions (browser ⇄ terminal)
   One background session, held by CRAiG: Chat tab (live from the
   session file) + Terminale tab (the real TUI) + `craig attach`.
═══════════════════════════════════════════════════════════ */
(function () {
'use strict';
const C = window.CRAIGSessions;
if (!C) return;
const {S, api, esc, toast} = C;
const $ = (id) => document.getElementById(id);
const wsUrl = (p) => (location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + p;

const SH = {
  shared: {},        // key -> summary
  agents: {},        // session id -> {kind, status, pid, id, name, cwd}
  view: null,        // {type:'shared', key} | {type:'mirror', sid}
  tailWs: null, termWs: null, term: null, fit: null, ro: null,
  tab: localStorage.getItem('craig-sh-tab') || 'chat',
};

const STATE_LABEL = {idle: 'Pronto', running: 'Al lavoro…', prompt: 'Ti aspetta', attaching: 'Collegamento…',
                     kicked: 'Aperta altrove', detached: 'Scollegata', stopped: 'Terminata'};
const dotOf = (st) => ({idle: 'idle', running: 'running', prompt: 'pending', attaching: 'starting', kicked: 'error', detached: 'error', stopped: 'error'}[st] || '');
const sharedBySid = (sid) => Object.values(SH.shared).find(s => s.session_id === sid && s.state !== 'stopped');

// ── hooks used by sessions.js ────────────────────────────
function rowBadge(r) {
  const sh = sharedBySid(r.id);
  if (sh) return `<span class="ses-dot ${dotOf(sh.state)}" title="condivisa"></span><span class="sh-badge">${sh.state === 'prompt' ? '⚠ ti aspetta' : '⇄ condivisa'}</span>`;
  const a = SH.agents[r.id];
  if (a && a.kind === 'interactive') return `<span class="sh-badge term" title="aperta in un terminale (pid ${a.pid})">⌨ nel terminale</span>`;
  return '';
}
function onRowClick(sid) {
  const sh = sharedBySid(sid);
  if (sh) { openShared(sh.key); return true; }
  const a = SH.agents[sid];
  if (a && a.kind === 'interactive') { openMirror(sid); return true; }
  return false;
}
function liveItems() {
  const list = Object.values(SH.shared).filter(s => s.state !== 'stopped');
  const html = list.map(s => {
    const row = S.rows.find(r => r.id === s.session_id) || {};
    const name = s.name || row.name || row.first_msg || s.key;
    const active = SH.view && SH.view.type === 'shared' && SH.view.key === s.key;
    return `<div class="ses-item ${active ? 'active' : ''}" data-shkey="${esc(s.key)}">
      <div class="ses-item-top"><span class="ses-dot ${dotOf(s.state)}"></span><span class="ses-item-name">${esc(name)}</span>
      ${s.state === 'prompt' ? '<span class="ses-flag">⚠ ti aspetta</span>' : `<span class="ses-item-meta">⇄ ${esc(STATE_LABEL[s.state] || s.state)}</span>`}</div>
      <div class="ses-item-meta"><span class="cwd" title="${esc(s.cwd)}">&lrm;${esc(s.cwd)}&lrm;</span><span>craig attach ${esc(s.key)}</span></div>
    </div>`;
  }).join('');
  return {html, count: list.length};
}
function bindLive(el) { el.querySelectorAll('[data-shkey]').forEach(it => it.addEventListener('click', () => openShared(it.dataset.shkey))); }
function waitingCount() { return Object.values(SH.shared).filter(s => s.state === 'prompt').length; }

function onEvent(ev) {
  if (ev.kind === 'agents') { SH.agents = ev.agents || {}; C.renderList(); return; }
  const prev = SH.shared[ev.key];
  if (ev.state === 'stopped') delete SH.shared[ev.key]; else SH.shared[ev.key] = ev;
  C.renderLive(); if (S.rows.length) C.renderList(); C.updateNavBadge();
  if (SH.view && SH.view.type === 'shared' && SH.view.key === ev.key) {
    header(ev); promptBar(ev);
    if (ev.state === 'stopped') { C.addNote('Sessione terminata.'); }
  }
  if (prev && prev.state !== 'prompt' && ev.state === 'prompt' && !(SH.view && SH.view.key === ev.key && !document.hidden))
    toast(`Claude ti aspetta: ${ev.name || ev.key}`, 'info');
}

// ── open / leave ─────────────────────────────────────────
function leave() {
  for (const k of ['tailWs', 'termWs']) if (SH[k]) { SH[k].onclose = null; try { SH[k].close(); } catch (e) {} SH[k] = null; }
  if (SH.ro) { SH.ro.disconnect(); SH.ro = null; }
  if (SH.term) { SH.term.dispose(); SH.term = null; SH.fit = null; }
  SH.view = null;
  $('sh-tabs').style.display = 'none'; $('sh-term').style.display = 'none'; $('sh-prompt').style.display = 'none';
  $('sh-ctrls').style.display = 'none';
  $('chat-input').disabled = false; $('chat-send').disabled = false;
  $('chat-input').placeholder = 'Scrivi a Claude…  (Invio = invia · Maiusc+Invio = a capo · Esc = interrompi)';
}

async function resume(sid, cwd) {
  try {
    const s = await api('/api/shared', {method: 'POST', json: {session_id: sid, cwd: cwd || null}});
    SH.shared[s.key] = s; C.renderLive();
    openShared(s.key);
  } catch (e) { toast(e.message, 'error'); }
}

async function startNew(cwd, name, mode) {
  try {
    toast('Avvio della sessione in background…', 'info');
    const s = await api('/api/shared', {method: 'POST', json: {cwd, name: name || null, permission_mode: mode || null}});
    SH.shared[s.key] = s; C.renderLive(); openShared(s.key);
    return true;
  } catch (e) { toast(e.message, 'error'); return false; }
}

function openShared(key) {
  const s = SH.shared[key];
  if (!s) return;
  C.closeWs();
  C.showPane(true);            // calls leave()
  SH.view = {type: 'shared', key};
  S.sel = {type: 'shared', key};
  C.renderList(); C.renderLive();
  $('ch-live-ctrls').style.display = 'none';
  $('sh-ctrls').style.display = 'flex';
  $('sh-tabs').style.display = 'flex';
  $('sh-hint').textContent = `nel terminale: craig attach ${s.key}`;
  $('chat-composer').style.display = '';
  header(s); promptBar(s);
  location.hash = 'shared=' + key;
  connectTail(s.session_id, false);
  setTab(SH.tab);
}

function openMirror(sid) {
  C.closeWs();
  C.showPane(true);
  SH.view = {type: 'mirror', sid};
  S.sel = {type: 'transcript', id: sid};
  C.renderList(); C.renderLive();
  const row = S.rows.find(r => r.id === sid) || {};
  const a = SH.agents[sid] || {};
  C.setHeader({title: row.name || a.name || row.first_msg || sid, sub: `${row.cwd || a.cwd || ''}  ·  ${sid}`, live: false});
  $('chat-composer').style.display = '';
  $('chat-input').disabled = true; $('chat-send').disabled = true;
  $('chat-input').placeholder = `Aperta in un terminale (pid ${a.pid || '?'}): qui la vedi in diretta. Per scriverle da CRAiG chiudila nel terminale (/exit) e premi "Condividi".`;
  connectTail(sid, true);
}

function connectTail(sid, mirror) {
  C.resetMsgs();
  $('chat-col').innerHTML = '<div class="msg-system">Caricamento conversazione…</div>';
  const ws = new WebSocket(wsUrl(`/ws/tail/${encodeURIComponent(sid)}?limit=600`));
  SH.tailWs = ws;
  let historic = true;
  ws.onmessage = (m) => {
    if (SH.tailWs !== ws) return;
    const ev = JSON.parse(m.data);
    if (ev.kind === 'history') { C.resetMsgs(); if (ev.truncated) C.addNote(`Storico: ultimi elementi di ${ev.total}`); return; }
    if (ev.kind === 'history_end') {
      historic = false;
      if (mirror) {
        const bar = document.createElement('div');
        bar.className = 'transcript-note';
        bar.innerHTML = `<span>⌨ Aperta in un terminale · aggiornamenti in diretta</span><button class="btn btn-primary btn-xs">⇄ Condividi (dopo averla chiusa nel terminale)</button>`;
        bar.querySelector('button').onclick = () => resume(sid);
        $('chat-col').appendChild(bar);
      }
      C.scrollBottom(true);
      return;
    }
    C.render(ev, historic);
    if (!historic) C.scrollBottom();
  };
  ws.onclose = () => { if (SH.tailWs === ws) setTimeout(() => { if (SH.tailWs === ws) connectTail(sid, mirror); }, 2000); };
}

// ── header / prompt bar ─────────────────────────────────
function header(s) {
  const row = S.rows.find(r => r.id === s.session_id) || {};
  $('ch-title').textContent = s.name || row.name || row.first_msg || s.key;
  $('ch-sub').textContent = `${s.cwd}  ·  ${s.session_id}`;
  $('sh-state').innerHTML = `<span class="ses-dot ${dotOf(s.state)}"></span>${esc(STATE_LABEL[s.state] || s.state)}`;
  $('sh-esc').style.display = (s.state === 'running' || s.state === 'prompt') ? '' : 'none';
  $('sh-reattach').style.display = (s.state === 'kicked' || s.state === 'detached') ? '' : 'none';
  if (s.state === 'kicked' && s.error) $('sh-hint').textContent = s.error;
}

function promptBar(s) {
  const bar = $('sh-prompt');
  if (s.state !== 'prompt' || !s.prompt) { bar.style.display = 'none'; bar.innerHTML = ''; return; }
  const p = s.prompt;
  bar.style.display = '';
  bar.innerHTML = `<div class="chat-col"><div class="perm-card">
      <div class="perm-title">🔐 <span></span></div>
      <div class="perm-actions sh-opts"></div>
      <div class="perm-actions"><button class="btn btn-ghost btn-xs" data-k="esc">Esc · annulla</button>
        <button class="btn btn-ghost btn-xs" data-open-term>⌨ Apri nel terminale</button><span class="perm-desc"></span></div>
    </div></div>`;
  bar.querySelector('.perm-title span').textContent = p.question || 'Claude ha bisogno di una tua risposta';
  bar.querySelector('.perm-desc').textContent = p.hint || '';
  const opts = bar.querySelector('.sh-opts');
  (p.options || []).forEach(o => {
    const b = document.createElement('button');
    b.className = 'btn btn-sm ' + (o.n === 1 ? 'btn-success' : (/^no\b/i.test(o.label) ? 'btn-danger' : 'btn-ghost'));
    b.textContent = `${o.n}. ${o.label}`;
    b.style.whiteSpace = 'normal'; b.style.textAlign = 'left';
    b.onclick = () => key(String(o.n));
    opts.appendChild(b);
  });
  bar.querySelector('[data-k="esc"]').onclick = () => key('esc');
  bar.querySelector('[data-open-term]').onclick = () => setTab('term');
}

async function key(k) {
  if (!SH.view || SH.view.type !== 'shared') return;
  try { await api(`/api/shared/${SH.view.key}/input`, {method: 'POST', json: {key: k}}); } catch (e) { toast(e.message, 'error'); }
}

// ── tabs / terminal ─────────────────────────────────────
function setTab(tab) {
  SH.tab = tab; localStorage.setItem('craig-sh-tab', tab);
  document.querySelectorAll('.sh-tab').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
  const isTerm = tab === 'term' && SH.view && SH.view.type === 'shared';
  $('chat-msgs').style.display = isTerm ? 'none' : '';
  $('chat-composer').style.display = isTerm ? 'none' : '';
  $('sh-term').style.display = isTerm ? '' : 'none';
  if (isTerm) openTerm(); else C.scrollBottom(true);
}

function openTerm() {
  const key = SH.view.key;
  if (SH.term && SH.termWs && SH.termWs._key === key) { setTimeout(() => { SH.fit.fit(); SH.term.focus(); }, 30); return; }
  if (!window.Terminal) { $('sh-term').innerHTML = '<div class="ses-empty">xterm.js non caricato (serve la connessione al CDN).</div>'; return; }
  if (SH.term) { SH.term.dispose(); }
  $('sh-term').innerHTML = '';
  const dark = document.documentElement.dataset.theme === 'dark';
  const term = new Terminal({
    fontFamily: "'Cascadia Mono','JetBrains Mono',Consolas,monospace", fontSize: 13, cursorBlink: true,
    scrollback: 5000, allowProposedApi: true,
    theme: dark ? {background: '#0d1117', foreground: '#e6edf3'} : {background: '#ffffff', foreground: '#0f172a', cursor: '#2563eb', selectionBackground: '#bfdbfe'},
  });
  const fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  term.open($('sh-term'));
  SH.term = term; SH.fit = fit;
  const ws = new WebSocket(wsUrl(`/ws/term/${encodeURIComponent(key)}`));
  ws._key = key;
  SH.termWs = ws;
  const sendSize = () => { try { fit.fit(); ws.readyState === 1 && ws.send(JSON.stringify({t: 'r', cols: term.cols, rows: term.rows})); } catch (e) {} };
  ws.onopen = () => { sendSize(); ws.send(JSON.stringify({t: 'repaint'})); term.focus(); };
  ws.onmessage = (m) => {
    const msg = JSON.parse(m.data);
    if (msg.t === 'o') term.write(msg.d);
    else if (msg.t === 'state') term.write(`\r\n\x1b[33m[CRAiG] sessione ${msg.state}\x1b[0m\r\n`);
    else if (msg.t === 'err') term.write(`\r\n\x1b[31m[CRAiG] ${msg.d}\x1b[0m\r\n`);
  };
  term.onData(d => { if (ws.readyState === 1) { ws.send(JSON.stringify({t: 'i', d})); } });
  // typing here makes this view's size the session's size
  term.onKey(() => sendSize());
  SH.ro = new ResizeObserver(() => sendSize());
  SH.ro.observe($('sh-term'));
}

// ── controls in the header ───────────────────────────────
function initControls() {
  const box = document.createElement('div');
  box.id = 'sh-ctrls';
  box.style.cssText = 'display:none;align-items:center;gap:8px';
  box.innerHTML = `<span class="ch-state" id="sh-state"></span>
    <button class="btn btn-ghost btn-sm" id="sh-mode" title="Cambia modalità permessi (Shift+Tab)">⇧Tab modalità</button>
    <button class="btn btn-danger btn-sm" id="sh-esc" title="Interrompi (Esc)">⏹ Esc</button>
    <button class="btn btn-primary btn-sm" id="sh-reattach" style="display:none">↻ Ricollega</button>
    <button class="btn btn-ghost btn-sm" id="sh-stop" title="Termina la sessione in background (resta nello storico)">✕ Termina</button>`;
  $('chat-header').appendChild(box);
  $('sh-mode').onclick = () => key('shift+tab');
  $('sh-esc').onclick = () => key('esc');
  $('sh-reattach').onclick = async () => { try { await api(`/api/shared/${SH.view.key}/attach`, {method: 'POST'}); } catch (e) { toast(e.message, 'error'); } };
  $('sh-stop').onclick = async () => {
    const k = SH.view && SH.view.key; if (!k) return;
    const s = SH.shared[k];
    try { await api(`/api/shared/${k}/stop`, {method: 'POST'}); } catch (e) { toast(e.message, 'error'); }
    delete SH.shared[k]; C.renderLive();
    if (s) C.openTranscript(s.session_id);
  };
  document.querySelectorAll('.sh-tab').forEach(b => b.addEventListener('click', () => setTab(b.dataset.tab)));

  // the composer: in a shared session it types into the terminal
  const send = async (e) => {
    if (!SH.view || SH.view.type !== 'shared') return;
    if (e) { e.stopImmediatePropagation(); e.preventDefault(); }
    const ta = $('chat-input'); const text = ta.value;
    if (!text.trim()) return;
    ta.value = ''; ta.style.height = 'auto';
    try { await api(`/api/shared/${SH.view.key}/input`, {method: 'POST', json: {text}}); } catch (err) { toast(err.message, 'error'); ta.value = text; }
  };
  $('chat-input').addEventListener('keydown', (e) => {
    if (!SH.view || SH.view.type !== 'shared') return;
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) send(e);
    else if (e.key === 'Escape') { e.stopImmediatePropagation(); key('esc'); }
    else if (e.key === 'Tab' && e.shiftKey) { e.preventDefault(); e.stopImmediatePropagation(); key('shift+tab'); }
  }, true);
  $('chat-send').addEventListener('click', (e) => { if (SH.view && SH.view.type === 'shared') send(e); }, true);
}

async function init() {
  initControls();
  try { SH.agents = await api('/api/agents'); } catch (e) {}
  try { (await api('/api/shared')).forEach(s => SH.shared[s.key] = s); } catch (e) {}
  C.renderLive(); C.updateNavBadge();
  const m = location.hash.match(/^#shared=(\w+)/);
  if (m) { navigate('sessions'); C.onShow(); setTimeout(() => SH.shared[m[1]] && openShared(m[1]), 300); }
}

window.CRAIGShared = {rowBadge, onRowClick, liveItems, bindLive, waitingCount, onEvent, leave, resume, startNew, openShared, openMirror};
init();
})();
