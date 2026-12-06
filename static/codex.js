// Codex-style session viewer — standalone page over the same backend API.
// Left: sessions grouped by project (Codex desktop "Projects" look).
// Main: timeline with right-aligned user bubbles, assistant text,
// collapsible tool cards (command execution / file changes / MCP calls).
(function () {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const el = (t, cls) => { const e = document.createElement(t); if (cls) e.className = cls; return e; };
  const esc = (s) => (s || '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

  const state = {
    sessions: [],
    currentId: '',
    showReasoning: false,
    keyword: '',
  };

  function toast(msg) {
    const t = $('toast');
    t.textContent = msg;
    t.classList.add('show');
    setTimeout(() => t.classList.remove('show'), 1800);
  }

  async function fetchJSON(url) {
    const r = await fetch(url);
    if (!r.ok) throw new Error(`${r.status} ${url}`);
    return r.json();
  }

  function fmtTime(ms) {
    if (!ms) return '';
    const d = new Date(ms);
    const now = new Date();
    const sameDay = d.toDateString() === now.toDateString();
    const hm = `${String(d.getHours()).padStart(2,'0')}:${String(d.getMinutes()).padStart(2,'0')}`;
    if (sameDay) return hm;
    return `${d.getMonth()+1}/${d.getDate()} ${hm}`;
  }
  function fmtFull(ms) {
    if (!ms) return '';
    return new Date(ms).toLocaleString();
  }

  // ---------- sidebar ----------
  function projectLabel(cwd) {
    if (!cwd) return '(unknown)';
    const parts = cwd.replace(/\\/g, '/').split('/').filter(Boolean);
    return parts[parts.length - 1] || cwd;
  }

  function renderSidebar() {
    const tree = $('session-tree');
    tree.innerHTML = '';
    const q = ($('search-input').value || '').toLowerCase();
    const sessions = state.sessions.filter(s =>
      !q || (s.title || '').toLowerCase().includes(q) || (s.project || '').toLowerCase().includes(q));
    if (!sessions.length) {
      tree.innerHTML = '<div class="empty-state">无匹配会话</div>';
      return;
    }
    // group by project, keep groups sorted by latest update
    const groups = new Map();
    sessions.forEach(s => {
      const g = groups.get(s.project) || [];
      g.push(s);
      groups.set(s.project, g);
    });
    [...groups.entries()]
      .sort((a, b) => Math.max(...b[1].map(x => x.time_updated)) - Math.max(...a[1].map(x => x.time_updated)))
      .forEach(([proj, list]) => {
        const grp = el('div', 'proj-group');
        const head = el('div', 'proj-head');
        head.innerHTML = `<span class="ph-icon">▤</span>` +
          `<span class="ph-name" title="${esc(proj)}">${esc(projectLabel(proj))}</span>` +
          `<span class="ph-count">${list.length}</span>`;
        grp.appendChild(head);
        list.forEach(s => {
          const btn = el('button', 'side-sess' + (s.id === state.currentId ? ' active' : ''));
          btn.type = 'button';
          btn.textContent = s.title || s.id;
          btn.title = `${s.title || s.id}\n${s.project || ''}\n${fmtFull(s.time_updated)}`;
          const tm = el('span', 'ss-time');
          tm.textContent = fmtTime(s.time_updated);
          btn.appendChild(tm);
          btn.onclick = () => openSession(s.id);
          grp.appendChild(btn);
        });
        tree.appendChild(grp);
      });
  }

  async function loadSessions(refresh) {
    try {
      const r = await fetchJSON(`/api/sessions?source=codex&limit=300${refresh ? '&refresh=1' : ''}&_t=${Date.now()}`);
      state.sessions = r.sessions || [];
      renderSidebar();
    } catch (e) {
      $('session-tree').innerHTML = `<div class="empty-state">加载失败: ${esc(e.message)}</div>`;
    }
  }

  // ---------- timeline ----------
  function toolCard({ icon, label, brief, status, bodyText, diffRows }) {
    const card = el('div', 'tool-card');
    const head = el('div', 'tc-head');
    head.innerHTML =
      `<span class="tc-icon">${icon}</span>` +
      `<span class="tc-label">${esc(label)}</span>` +
      (status ? `<span class="tc-status ${status.ok ? 'ok' : 'fail'}">${status.ok ? '✓' : '✗ ' + esc(status.text || '')}</span>` : '') +
      (brief ? `<span class="tc-brief">${esc(brief)}</span>` : '') +
      `<span class="tc-caret">▶</span>`;
    card.appendChild(head);
    if (diffRows && diffRows.length) {
      diffRows.forEach(r => {
        const row = el('div', 'fc-row');
        row.innerHTML = `<span class="fc-path" title="${esc(r.path)}">${esc(r.path)}</span>` +
          `<span class="fc-add">${r.added ? '+' + r.added : ''}</span><span class="fc-del">${r.deleted ? '-' + r.deleted : ''}</span>`;
        card.appendChild(row);
      });
      if (bodyText) {
        const body = el('div', 'fc-diff');
        body.textContent = bodyText;
        card.appendChild(body);
      }
    } else if (bodyText) {
      const body = el('div', 'tc-body');
      body.textContent = bodyText;
      card.appendChild(body);
    }
    head.onclick = () => card.classList.toggle('open');
    return card;
  }

  function countDiff(diff) {
    if (!diff) return { added: 0, deleted: 0 };
    let added = 0, deleted = 0;
    diff.split('\n').forEach(l => {
      if (l.startsWith('+') && !l.startsWith('+++')) added++;
      else if (l.startsWith('-') && !l.startsWith('---')) deleted++;
    });
    return { added, deleted };
  }

  const CMD_SHORT = (cmd) => {
    const s = (cmd || '').replace(/\s+/g, ' ').trim();
    return s.length > 90 ? s.slice(0, 88) + '…' : s;
  };

  function renderMessages(messages) {
    const cont = $('messages');
    cont.innerHTML = '';
    const kw = state.keyword;
    let kwRegex = null;
    if (kw) {
      try { kwRegex = new RegExp(kw.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'gi'); } catch { kwRegex = null; }
    }
    const highlightInto = (node, text) => {
      if (!kw || !kwRegex) { node.textContent = text; return; }
      let last = 0, m;
      kwRegex.lastIndex = 0;
      while ((m = kwRegex.exec(text)) !== null) {
        if (!m[0].length) { kwRegex.lastIndex++; continue; }
        if (m.index > last) node.appendChild(document.createTextNode(text.slice(last, m.index)));
        const mk = el('mark', 'kw'); mk.textContent = m[0]; node.appendChild(mk);
        last = m.index + m[0].length;
      }
      if (last < text.length) node.appendChild(document.createTextNode(text.slice(last)));
    };

    let lastTurnId = null;
    messages.forEach(m => {
      if (m.role === 'user') {
        const text = (m.parts || []).filter(p => p.type === 'text').map(p => p.text).join('\n');
        if (!text.trim()) return;
        const wrap = el('div', 'turn-user');
        const bubble = el('div', 'user-bubble');
        highlightInto(bubble, text);
        if (m.time) {
          const tm = el('span', 'ub-time');
          tm.textContent = fmtTime(m.time);
          bubble.appendChild(tm);
        }
        wrap.appendChild(bubble);
        cont.appendChild(wrap);
        return;
      }
      if (m.role === 'tool') {
        const p = (m.parts || [])[0] || {};
        const st = p.state || {};
        const tool = p.tool || 'tool';
        let input = st.input;
        if (typeof input === 'object') input = JSON.stringify(input, null, 1);
        if (tool === 'shell') {
          // Codex wraps commands in pwsh -Command "<real cmd>": show the real one
          let label = typeof input === 'string' ? input : '';
          if (/pwsh(\.exe)?/i.test(label) && /-Command/i.test(label)) {
            const mm = label.match(/-Command\s+([\s\S]+)$/i);
            if (mm) label = mm[1];
          }
          cont.appendChild(toolCard({
            icon: '❯',
            label: CMD_SHORT(label),
            status: { ok: (st.meta && st.meta.exit_code === 0) || st.status === 'completed',
                      text: st.meta && st.meta.exit_code !== undefined && st.meta.exit_code !== 0 ? 'exit ' + st.meta.exit_code : '' },
            bodyText: (typeof input === 'string' ? input + '\n\n—— output ——\n' : '') + (st.output || ''),
          }));
        } else if (tool === 'file_change') {
          const rows = (Array.isArray(input) ? input : []).map(c => ({
            path: c.file, ...countDiff(c.diff), _diff: c.diff,
          }));
          const added = rows.reduce((a, r) => a + r.added, 0);
          const deleted = rows.reduce((a, r) => a + r.deleted, 0);
          const card = toolCard({
            icon: '✎',
            label: `Edited ${rows.length} file${rows.length === 1 ? '' : 's'}`,
            brief: `+${added} -${deleted}`,
            diffRows: rows,
            bodyText: rows.map(r => r._diff).filter(Boolean).join('\n\n'),
          });
          cont.appendChild(card);
        } else {
          cont.appendChild(toolCard({
            icon: '⚙',
            label: tool,
            bodyText: (input ? input + '\n\n—— output ——\n' : '') + (st.output || ''),
          }));
        }
        return;
      }
      // assistant
      (m.parts || []).forEach(p => {
        if (p.type === 'reasoning') {
          if (state.showReasoning && p.text) {
            const r = el('div', 'reasoning');
            highlightInto(r, p.text);
            cont.appendChild(r);
          }
        } else if (p.type === 'text' && p.text && p.text.trim()) {
          const block = el('div', 'turn-assistant');
          const x = el('div', 'assistant-text');
          highlightInto(x, p.text);
          block.appendChild(x);
          cont.appendChild(block);
        } else if (p.type === 'tool' && p.tool === 'file_change') {
          // file changes ride on assistant messages — render as "Edited N files" card
          const rows = (Array.isArray(p.state && p.state.input) ? p.state.input : []).map(c => ({
            path: c.file, ...countDiff(c.diff), _diff: c.diff,
          }));
          if (!rows.length) return;
          const added = rows.reduce((a, r) => a + r.added, 0);
          const deleted = rows.reduce((a, r) => a + r.deleted, 0);
          cont.appendChild(toolCard({
            icon: '✎',
            label: `Edited ${rows.length} file${rows.length === 1 ? '' : 's'}`,
            brief: `+${added} -${deleted}`,
            diffRows: rows,
            bodyText: rows.map(r => r._diff).filter(Boolean).join('\n\n'),
          }));
        }
      });
    });
    cont.parentElement.scrollTop = cont.parentElement.scrollHeight;
  }

  async function openSession(id) {
    state.currentId = id;
    renderSidebar();
    history.replaceState(null, '', '/codex/' + id);
    const s = state.sessions.find(x => x.id === id) || {};
    $('conv-title').textContent = s.title || id;
    $('conv-meta').textContent = [s.model, s.project, fmtFull(s.time_updated)].filter(Boolean).join(' · ');
    $('welcome-block').style.display = 'none';
    const cont = $('messages');
    cont.innerHTML = '<div class="empty-state">加载中…</div>';
    try {
      const data = await fetchJSON(`/api/session?source=codex&id=${encodeURIComponent(id)}`);
      renderMessages(data.messages || []);
    } catch (e) {
      cont.innerHTML = `<div class="empty-state">加载失败: ${esc(e.message)}</div>`;
    }
  }

  // ---------- wiring ----------
  $('refresh-btn').onclick = () => { toast('正在重新扫描…'); loadSessions(true); };
  $('new-chat-btn').onclick = () => { toast('在终端运行 codex 启动新会话'); };
  $('search-input').oninput = renderSidebar;
  $('toggle-sidebar').onclick = () => $('sidebar').classList.toggle('collapsed');
  $('resume-btn').onclick = async () => {
    if (!state.currentId) { toast('先选择一个会话'); return; }
    await navigator.clipboard.writeText(`codex resume ${state.currentId}`).catch(() => {});
    toast('已复制恢复命令');
  };
  if ($('show-reasoning-chk')) {
    state.showReasoning = false;
    $('show-reasoning-chk').onchange = async () => {
      state.showReasoning = $('show-reasoning-chk').checked;
      if (state.currentId) await openSession(state.currentId);
    };
  }
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') $('sidebar').classList.toggle('collapsed');
  });

  // ---------- boot ----------
  const m = location.pathname.match(/^\/codex\/([\w-]+)/);
  loadSessions(false).then(() => { if (m) openSession(m[1]); });
  setTimeout(() => loadSessions(true), 100);
})();
