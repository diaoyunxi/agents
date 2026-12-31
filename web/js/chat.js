/* 对话页：通过 WebSocket 流式渲染思考 / 正文 / 工具调用，右侧汇总文件变更。
   所有请求通过 window.ws 发送，不再使用 fetch。 */

const threadEl = document.getElementById('thread');
const threadInner = threadEl.querySelector('.thread-inner');
const changesEl = document.getElementById('changes');
let currentConvId = null;
let convTitle = '';
let controller = null;  // 运行中任务标记
let cur = null;
let lastChangeKey = '';
const convListEl = document.getElementById('convList');
const runningConvIds = new Set();  // 正在运行任务的 conversation id

/* 运行中指示器 */
function markConvoRunning(id, running) {
  if (!id) return;
  if (running) runningConvIds.add(id); else runningConvIds.delete(id);
  syncConvoRunningBadge(id);
}

function syncConvoRunningBadge(id) {
  const item = convListEl.querySelector('.convo[data-id="' + CSS.escape(id) + '"]');
  if (!item) return;
  let spin = item.querySelector('.convo-running');
  if (runningConvIds.has(id)) {
    if (!spin) {
      spin = el('span', 'convo-running');
      spin.innerHTML = '<span class="spinner"></span> 运行中';
      spin.title = '该对话正在运行中';
      const titleEl = item.querySelector('.convo-title');
      if (titleEl) titleEl.after(spin);
      else item.appendChild(spin);
    }
  } else if (spin) {
    spin.remove();
  }
}

/* 列表重建后，为所有仍处于运行状态的对话补打徽标 */
function applyRunningBadges() {
  runningConvIds.forEach(function (id) { syncConvoRunningBadge(id); });
}

/* ---------- 滚动 ---------- */
function scrollDown() { threadEl.scrollTop = threadEl.scrollHeight; }
let pinnedBottom = true;
function isNearBottom(threshold) {
  threshold = threshold == null ? 80 : threshold;
  return threadEl.scrollHeight - threadEl.scrollTop - threadEl.clientHeight <= threshold;
}
function refreshPinnedBottom() { pinnedBottom = isNearBottom(); }
threadEl.addEventListener('scroll', refreshPinnedBottom);
function autoScroll() { if (pinnedBottom) scrollDown(); }

/* ---------- 工作区 ---------- */
let defaultWorkspace = '';
function wsValue() { return document.getElementById('wsInput').value.trim(); }
function paintWorkspaceHint() {
  const node = document.getElementById('wsReal');
  const typed = wsValue();
  const text = typed ? ('本次：' + typed) : (defaultWorkspace ? ('默认：' + defaultWorkspace) : '');
  node.textContent = text;
  node.title = text;
}
function setWorkspaceReal(path) {
  const node = document.getElementById('wsReal');
  node.textContent = path ? ('本次：' + path) : '';
  node.title = node.textContent;
}

/* ---------- 模型选择 ---------- */
async function loadModels() {
  const res = await ws.call('providers.list');
  const pSel = document.getElementById('providerSel');
  const mSel = document.getElementById('modelSel');
  pSel.innerHTML = '';
  (res.providers || []).forEach(function (p) {
    const opt = document.createElement('option');
    opt.value = p.id;
    opt.textContent = p.name;
    if (p.id === res.active) opt.selected = true;
    pSel.appendChild(opt);
  });
  await fillModels(res.active);
}

async function fillModels(pid) {
  if (!pid) return;
  const res = await ws.call('models.get', { provider_id: pid });
  const mSel = document.getElementById('modelSel');
  mSel.innerHTML = '';
  const models = res.models && res.models.length ? res.models : [{ id: res.model }];
  const LABELS = {
    text_to_image: '文生图', image_to_text: '图生文', image_classification: '图像分类',
    text_classification: '文本分类', translation: '翻译', text_generation: '文本生成',
    text_to_speech: '语音合成', automatic_speech_recognition: '语音识别',
    voice_activity_detection: '语音活动检测', text_embedding: '文本嵌入'
  };
  models.forEach(function (m) {
    const opt = document.createElement('option');
    opt.value = m.id;
    const t = m.type || 'text_generation';
    opt.textContent = (m.name || m.id) + (t !== 'text_generation' ? ' · ' + (LABELS[t] || t) : '');
    if (m.id === res.model) opt.selected = true;
    mSel.appendChild(opt);
  });
}

document.getElementById('providerSel').onchange = function () { fillModels(this.value); };
document.getElementById('reloadModels').onclick = async function () {
  const pid = document.getElementById('providerSel').value;
  try {
    await ws.call('providers.models', { pid: pid });
    await fillModels(pid);
    toast('模型列表已更新', 'ok');
  } catch (err) { toast(err.message, 'err'); }
};

document.getElementById('logout').onclick = async function () {
  // 会话 cookie 是 HttpOnly，只能由服务端删除；前端删不掉
  try {
    await fetch('/api/auth/logout', { method: 'POST', credentials: 'same-origin' });
  } catch (e) { /* 忽略 */ }
  try { await ws.call('auth.logout'); } catch (e) { /* 忽略 */ }
  location.href = '/';
};

document.getElementById('togglePanel').onclick = function () {
  document.getElementById('panel').classList.toggle('collapsed');
};

document.getElementById('clearChanges').onclick = function () {
  changesEl.innerHTML = '<div class="empty">已清空</div>';
  lastChangeKey = '';
  document.getElementById('changeCount').textContent = '0';
  document.getElementById('sideCount').textContent = '0';
};

document.getElementById('suggestions').onclick = function (e) {
  if (e.target.classList.contains('suggestion')) {
    document.getElementById('input').value = e.target.dataset.p;
    send();
  }
};

/* ---------- 消息渲染 ---------- */
function newAssistant() {
  const turn = el('div', 'turn agent');
  const head = el('div', 'turn-head');
  head.appendChild(el('span', 'role', 'Agent'));
  const modelBadge = el('span', 'badge orange', '连接中');
  head.appendChild(modelBadge);
  head.appendChild(el('span', 'rule'));
  head.appendChild(el('span', null, now()));
  turn.appendChild(head);

  const reasoning = el('details', 'reasoning');
  reasoning.style.display = 'none';
  reasoning.appendChild(el('summary', null, '思考过程'));
  const reasonBody = el('div', 'reasoning-body');
  reasoning.appendChild(reasonBody);
  turn.appendChild(reasoning);

  const content = el('div', 'content');
  turn.appendChild(content);
  const tail = el('div', 'md tail');
  turn.appendChild(tail);
  threadInner.appendChild(turn);
  scrollDown();
  return { turn, head, modelBadge, reasoning, reasonBody, content, tail, roundBox: null,
    answerCur: null, reasonText: '', live: '', round: 0, blocks: [], raw: '',
    _toolCalls: [], _pendingToolResults: [] };
}

function addToolBlock(call) {
  const box = el('div', 'call');
  const head = el('div', 'call-head');
  head.appendChild(el('span', 'tag', '工具'));
  head.appendChild(el('span', 'nm', call.tool));
  head.appendChild(el('span', 'grow'));
  const state = el('span', 'badge grey', '执行中');
  head.appendChild(state);
  const args = el('pre', 'call-body args', JSON.stringify(call.arguments || {}, null, 2));
  const out = el('pre', 'call-body');
  out.style.display = 'none';
  box.appendChild(head);
  box.appendChild(args);
  box.appendChild(out);
  head.onclick = function () {
    const open = out.style.display === 'none';
    out.style.display = open ? 'block' : 'none';
    args.style.display = open ? 'none' : 'block';
  };
  (cur.roundBox || cur.content).appendChild(box);
  autoScroll();
  const rec = { box, state, out };
  cur.blocks.push(rec);
  return rec;
}

/* ---------- 交互式提问 ---------- */
function addQuestionBlock(ev) {
  if (!cur) return;
  const q = ev.question || ev.data || {};
  const qid = q.id || '';
  // resync 事件与 pending_questions 可能带来同一个问题；避免重复卡片
  if (qid && Array.prototype.some.call(document.querySelectorAll('.call.question'), function (box) {
    return box.dataset.qid === qid;
  })) return;
  const box = el('div', 'call question');
  box.dataset.qid = qid;
  const head = el('div', 'call-head');
  head.appendChild(el('span', 'tag', '提问'));
  head.appendChild(el('span', 'nm', q.id || 'question'));
  head.appendChild(el('span', 'grow'));
  const state = el('span', 'badge blue', '等待回答');
  head.appendChild(state);
  box.appendChild(head);

  const body = el('div', 'question-body');
  body.appendChild(el('div', 'question-text', q.question || ''));
  const opts = el('div', 'question-options');
  const chosen = [];

  function submit(labels) {
    if (box.dataset.done) return;
    box.dataset.done = '1';
    state.textContent = '提交中';
    state.className = 'badge grey';
    ws.call('question.answer', { qid: q.id, answer: q.multi_select ? labels : (labels.length === 1 ? labels[0] : labels) })
      .then(function () {
        state.textContent = '已回答';
        state.className = 'badge green';
        box.classList.add('answered');
        Array.prototype.forEach.call(opts.querySelectorAll('.q-opt'), function (b) { b.disabled = true; });
        const sub = body.querySelector('.q-submit');
        if (sub) sub.disabled = true;
      })
      .catch(function (err) {
        box.dataset.done = '';
        state.textContent = '回答失败';
        state.className = 'badge orange';
        toast(err.message || '回答失败', 'err');
      });
  }

  (q.options || []).forEach(function (o) {
    const label = typeof o === 'string' ? o : (o.label || '');
    const desc = typeof o === 'string' ? '' : (o.description || '');
    if (!label) return;
    const btn = el('button', 'q-opt', label);
    btn.type = 'button';
    if (desc) btn.title = desc;
    btn.onclick = function () {
      if (box.dataset.done) return;
      if (q.multi_select) {
        btn.classList.toggle('picked');
        const idx = chosen.indexOf(label);
        if (idx >= 0) chosen.splice(idx, 1); else chosen.push(label);
      } else {
        submit([label]);
      }
    };
    opts.appendChild(btn);
  });
  body.appendChild(opts);

  if (q.multi_select) {
    const submitBtn = el('button', 'q-submit', '提交选择');
    submitBtn.type = 'button';
    submitBtn.onclick = function () {
      if (box.dataset.done || !chosen.length) { toast('请先选择至少一个选项', 'err'); return; }
      submit(chosen.slice());
    };
    body.appendChild(submitBtn);
  }

  box.appendChild(body);
  (cur.roundBox || cur.content).appendChild(box);
  autoScroll();
}

function expireQuestions() {
  Array.prototype.forEach.call(document.querySelectorAll('.call.question'), function (box) {
    if (box.dataset.done) return;
    box.dataset.done = '1';
    const badge = box.querySelector('.badge');
    if (badge) { badge.textContent = '已结束'; badge.className = 'badge grey'; }
    Array.prototype.forEach.call(box.querySelectorAll('.q-opt'), function (b) { b.disabled = true; });
  });
}

/* ---------- 文件变更面板 ---------- */
const ACTION_LABEL = { create: '新建', modify: '修改', delete: '删除' };

function renderChanges(list) {
  const key = JSON.stringify(list.map(c => [c.path, c.action, c.time]));
  if (key === lastChangeKey) return;
  lastChangeKey = key;
  document.getElementById('changeCount').textContent = list.length;
  document.getElementById('sideCount').textContent = list.length;
  changesEl.innerHTML = '';
  if (!list.length) {
    changesEl.appendChild(el('div', 'empty', '本次会话中 AI 对文件的改动会显示在这里'));
    return;
  }
  list.forEach(function (c) {
    const box = el('div', 'change');
    const head = el('div', 'change-head');
    head.appendChild(el('span', 'badge grey', ACTION_LABEL[c.action] || c.action));
    head.appendChild(el('span', 'change-path', c.path));
    const stats = el('span', 'change-stats');
    stats.appendChild(el('span', 'plus', '+' + c.additions));
    stats.appendChild(document.createTextNode(' '));
    stats.appendChild(el('span', 'minus', '-' + c.deletions));
    head.appendChild(stats);
    const pre = document.createElement('pre');
    pre.innerHTML = renderDiff(c.diff);
    pre.style.display = 'none';
    head.onclick = function () { pre.style.display = pre.style.display === 'none' ? 'block' : 'none'; };
    box.appendChild(head);
    box.appendChild(pre);
    changesEl.appendChild(box);
  });
}

/* ---------- 对话（持久化到后端 chat/） ---------- */
function clearThread() { threadInner.innerHTML = ''; }

function showIntroPlaceholder() {
  clearThread();
  const turn = el('div', 'turn agent');
  const head = el('div', 'turn-head');
  head.appendChild(el('span', 'role', 'Agent'));
  head.appendChild(el('span', 'rule'));
  head.appendChild(el('span', null, '就绪'));
  turn.appendChild(head);
  const md = el('div', 'md');
  md.innerHTML = '<p>开始一段新对话，或从左栏选择已有对话继续。</p>';
  turn.appendChild(md);
  threadInner.appendChild(turn);
}

function addUserTurn(text) {
  const turn = el('div', 'turn user');
  const head = el('div', 'turn-head');
  head.appendChild(el('span', 'role', '你'));
  head.appendChild(el('span', 'rule'));
  head.appendChild(el('span', null, now()));
  turn.appendChild(head);
  turn.appendChild(el('div', 'user-text', text));
  threadInner.appendChild(turn);
  scrollDown();
}

function addAssistantTurn(message) {
  const content = message && message.content;
  const turn = el('div', 'turn agent');
  const head = el('div', 'turn-head');
  head.appendChild(el('span', 'role', 'Agent'));
  head.appendChild(el('span', 'rule'));
  head.appendChild(el('span', null, ''));
  turn.appendChild(head);
  const body = el('div', 'md answer');
  body.innerHTML = content ? renderMarkdown(content) : '<p class="hint">（无正文输出）</p>';
  turn.appendChild(body);
  if (message && Array.isArray(message.tool_calls) && message.tool_calls.length) {
    message.tool_calls.forEach(function (call) {
      const box = el('div', 'call');
      const callHead = el('div', 'call-head');
      callHead.appendChild(el('span', 'tag', '工具'));
      callHead.appendChild(el('span', 'nm', call.name || '未知工具'));
      callHead.appendChild(el('span', 'grow'));
      callHead.appendChild(el('span', 'badge grey', '历史调用'));
      const args = el('pre', 'call-body args', JSON.stringify(call.arguments || {}, null, 2));
      const out = el('pre', 'call-body');
      out.style.display = 'none';
      box.appendChild(callHead);
      box.appendChild(args);
      box.appendChild(out);
      callHead.onclick = function () {
        const open = out.style.display === 'none';
        out.style.display = open ? 'block' : 'none';
        args.style.display = open ? 'none' : 'block';
      };
      turn.appendChild(box);
    });
  }
  threadInner.appendChild(turn);
  scrollDown();
}

async function refreshConversationList() {
  let list = [];
  try {
    const res = await ws.call('conversations.list');
    list = res.conversations || [];
    // 同步运行中任务（后端返回 running: {cid: info}）
    const running = res.running || {};
    const nextRunning = new Set(Object.keys(running));
    const prev = Array.from(runningConvIds);
    prev.forEach(function (id) { if (!nextRunning.has(id)) markConvoRunning(id, false); });
    nextRunning.forEach(function (id) { markConvoRunning(id, true); });
  } catch (err) { /* 忽略 */ }
  convListEl.innerHTML = '';
  if (!list.length) {
    convListEl.appendChild(el('div', 'empty', '还没有对话，点击「+ 新对话」开始'));
    return;
  }
  list.forEach(function (c) {
    const item = el('div', 'convo');
    item.dataset.id = c.id;
    if (c.id === currentConvId) item.classList.add('active');
    item.appendChild(el('div', 'convo-title', c.title || '新对话'));
    if (runningConvIds.has(c.id)) {
      const spin = el('span', 'convo-running');
      spin.innerHTML = '<span class="spinner"></span> 运行中';
      spin.title = '该对话正在运行中';
      item.appendChild(spin);
    }
    const metaLine = (c.updated_at || '') + ' · ' + (c.message_count || 0) + ' 条';
    const meta = el('div', 'convo-meta', metaLine);
    item.appendChild(meta);
    if (c.workspace) {
      const wsTag = el('span', 'convo-ws', c.workspace);
      wsTag.title = c.workspace;
      meta.appendChild(wsTag);
    }
    const del = el('button', 'convo-del', '×');
    del.title = '删除对话';
    del.onclick = async function (e) {
      e.stopPropagation();
      if (!confirm('确定删除该对话？此操作不可恢复。')) return;
      try {
        await ws.call('conversations.delete', { cid: c.id });
        if (currentConvId === c.id) { currentConvId = null; showIntroPlaceholder(); }
        await refreshConversationList();
      } catch (err) { toast(err.message, 'err'); }
    };
    item.appendChild(del);
    item.onclick = function () { loadConversationById(c.id); };
    convListEl.appendChild(item);
  });
  applyRunningBadges();
}

async function loadConversationById(id) {
  try {
    const res = await ws.call('conversations.get', { cid: id });
    currentConvId = res.conversation.id;
    convTitle = res.conversation.title || '新对话';
    document.getElementById('wsInput').value = res.conversation.workspace || '';
    paintWorkspaceHint();
    finishTurn();           // 切换对话时清掉上一对话的渲染状态
    clearThread();
    const msgs = res.conversation.messages || [];
    if (!msgs.length) { showIntroPlaceholder(); }
    else {
      msgs.forEach(function (m) {
        if (m.role === 'user') addUserTurn(m.content);
        else addAssistantTurn(m);
      });
    }
    // 接管运行中的任务：即使徽标尚未同步也用 chat.attach 补齐缓冲事件、
    // 停止按钮与挂起问题；后端会在任务未运行时返回 running=false。
    await attachRunningConversation(id, false);
    await refreshConversationList();
  } catch (err) { toast(err.message, 'err'); }
}

async function ensureConversation() {
  if (currentConvId) return currentConvId;
  const res = await ws.call('conversations.create', { workspace: wsValue() });
  currentConvId = res.conversation.id;
  convTitle = res.conversation.title || '新对话';
  await refreshConversationList();
  return currentConvId;
}

document.getElementById('newChat').onclick = async function () {
  finishTurn();
  currentConvId = null;
  convTitle = '';
  document.getElementById('wsInput').value = '';
  paintWorkspaceHint();
  await ensureConversation();
  showIntroPlaceholder();
  document.getElementById('input').focus();
};

/* ---------- 技能 $ 选择器 ---------- */
let skillList = [];
let skillSet = {};

async function loadSkillList() {
  try {
    const res = await ws.call('skills.list', { slim: true });
    skillList = res.skills || [];
    skillSet = {};
    skillList.forEach(function (s) { skillSet[s.name] = true; });
  } catch (err) { skillList = []; }
}

function extractSkillNames(text) {
  const found = [];
  String(text || '').split(/\s+/).forEach(function (tok) {
    if (tok.charAt(0) !== '$') return;
    const name = tok.slice(1).replace(/[.,;:!?、。；，！？()（）\[\]【】"']+/g, '').toLowerCase();
    if (name && skillSet[name] && found.indexOf(name) < 0) found.push(name);
  });
  return found;
}

function positionPicker() {
  const picker = document.getElementById('skillPicker');
  picker.style.left = '10px';
  picker.style.top = '100%';
}

function renderPicker(filter) {
  const picker = document.getElementById('skillPicker');
  picker.innerHTML = '';
  picker.dataset.active = '0';
  const f = (filter || '').toLowerCase();
  const matches = skillList.filter(function (s) {
    if (!f) return true;
    return s.name.indexOf(f) >= 0 || (s.description || '').toLowerCase().indexOf(f) >= 0;
  }).slice(0, 20);
  if (!matches.length) {
    picker.appendChild(el('div', 'skill-picker-empty', skillList.length ? '无匹配技能' : '技能库为空'));
    return;
  }
  matches.forEach(function (s) {
    const item = el('div', 'skill-picker-item');
    item.dataset.name = s.name;
    item.appendChild(el('span', 'sk-name', '$' + s.name));
    const desc = el('span', 'sk-desc', (s.description || s.when_to_use || '').slice(0, 60));
    item.appendChild(desc);
    item.onclick = function () { insertSkill(s.name); };
    picker.appendChild(item);
  });
  picker.style.display = 'block';
}

function closePicker() {
  document.getElementById('skillPicker').style.display = 'none';
}

function insertSkill(name) {
  const input = document.getElementById('input');
  const start = input.selectionStart;
  const before = input.value.slice(0, start);
  const seg = before.match(/(?:^|(?<=\s))\$[a-z0-9-]*$/i);
  let replaceFrom = start;
  if (seg) replaceFrom = start - seg[0].length;
  const tail = input.value.slice(start);
  input.value = input.value.slice(0, replaceFrom) + '$' + name + ' ' + tail;
  const pos = replaceFrom + name.length + 2;
  input.focus();
  input.setSelectionRange(pos, pos);
  closePicker();
}

(function bindSkillPicker() {
  const input = document.getElementById('input');
  input.addEventListener('input', function () {
    const caret = input.selectionStart;
    const before = input.value.slice(0, caret);
    const seg = before.match(/(?:^|(?<=\s))\$([a-z0-9-]*)$/i);
    if (seg && skillList.length) {
      positionPicker();
      renderPicker(seg[1]);
    } else {
      closePicker();
    }
  });
  input.addEventListener('keydown', function (e) {
    const picker = document.getElementById('skillPicker');
    if (picker.style.display === 'block') {
      const items = Array.prototype.slice.call(picker.querySelectorAll('.skill-picker-item'));
      const idx = parseInt(picker.dataset.active || '0', 10);
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        const next = Math.min(idx + 1, items.length - 1);
        picker.dataset.active = next;
        highlight(items, next);
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        const prev = Math.max(idx - 1, 0);
        picker.dataset.active = prev;
        highlight(items, prev);
      } else if (e.key === 'Enter' && items.length && !e.shiftKey) {
        e.preventDefault();
        const active = items[Math.min(idx, items.length - 1)];
        insertSkill(active.dataset.name);
      } else if (e.key === 'Escape') { closePicker(); }
    } else if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      send();
    }
  });
  document.addEventListener('click', function (e) {
    if (!document.getElementById('skillPicker').contains(e.target) && e.target.id !== 'input') closePicker();
  });
  function highlight(items, active) {
    items.forEach(function (it, i) { it.classList.toggle('active', i === active); });
  }
})();

/* ---------- WS 事件处理 ---------- */
function handleEvent(ev) {
  // ev 是后端推来的事件帧：{event: "...", conversation_id, ...}
  const event = ev.event;
  switch (event) {
    case 'chat.start':
      cur.modelBadge.textContent = ev.model || '';
      document.getElementById('status').textContent = (ev.provider || '') + ' · ' + (ev.model || '');
      if (ev.workspace) setWorkspaceReal(ev.workspace);
      if (ev.skill_note) {
        const sk = el('div', 'skill-note');
        sk.title = ev.skill_note;
        const loaded = (ev.skills && ev.skills.length) ? ev.skills.join('、') : '（未加载技能）';
        sk.innerHTML = '技能：' + escapeHtml(loaded);
        cur.head.appendChild(sk);
      }
      break;
    case 'start':
      cur.modelBadge.textContent = ev.model || ev.provider || '';
      document.getElementById('status').textContent = (ev.provider || '') + ' · ' + (ev.model || '');
      if (ev.workspace) setWorkspaceReal(ev.workspace);
      if (ev.skill_note) {
        const sk = el('div', 'skill-note');
        sk.title = ev.skill_note;
        const loaded = (ev.skills && ev.skills.length) ? ev.skills.join('、') : '（未加载技能）';
        sk.innerHTML = '技能：' + escapeHtml(loaded);
        cur.head.appendChild(sk);
      }
      break;
    case 'round':
      cur.round = ev.index;
      cur.live = '';
      cur.roundBox = el('div', 'round-block');
      cur.answerCur = el('div', 'md round');
      cur.roundBox.appendChild(cur.answerCur);
      cur.content.appendChild(cur.roundBox);
      break;
    case 'thinking':
      cur.reasonText += ev.content;
      cur.reasoning.style.display = 'block';
      cur.reasoning.open = true;
      cur.reasonBody.textContent = cur.reasonText;
      break;
    case 'delta':
      cur.live += ev.content;
      if (cur.answerCur) {
        cur.answerCur.innerHTML = '<span class="badge grey">输出中</span> ' + escapeHtml(cur.live.slice(-1500));
        autoScroll();
      }
      break;
    case 'message': {
      const text = (ev.segments || []).filter(s => s.type === 'text').map(s => s.content).join('\n');
      const target = cur.answerCur || cur.roundBox || cur.content;
      let html = text ? renderMarkdown(text)
        : (ev.tool_calls ? '<p class="hint">（本轮仅发起工具调用）</p>' : '<p class="hint">（无正文输出）</p>');
      if (ev.parse_errors) {
        html += '<p class="hint" style="color:var(--color-danger)">⚠ 有 ' + ev.parse_errors +
          ' 处工具调用 JSON 解析失败，未执行，已要求模型重试</p>';
      }
      target.innerHTML = html;
      cur.raw += (ev.raw || '');
      autoScroll();
      break;
    }
    case 'tool_start':
      addToolBlock(ev);
      const newBlk = cur.blocks[cur.blocks.length - 1];
      if (newBlk && ev.tool_call_id) {
        newBlk._callId = ev.tool_call_id;
        (cur._toolCalls || (cur._toolCalls = [])).push({ id: ev.tool_call_id, name: ev.tool, arguments: ev.arguments || {} });
      }
      break;
    case 'tool_end': {
      const blk = cur.blocks[cur.blocks.length - 1];
      if (blk) {
        blk.state.textContent = ev.ok ? '成功' : '失败';
        blk.state.className = 'badge ' + (ev.ok ? 'green' : 'orange');
        blk.out.textContent = ev.output || '(无输出)';
        if (!ev.ok) blk.box.classList.add('fail');
        (cur._pendingToolResults || (cur._pendingToolResults = [])).push({
          tool_call_id: ev.tool_call_id || blk._callId,
          tool: ev.tool,
          output: ev.output || '',
          ok: ev.ok
        });
      }
      break;
    }
    case 'question':
      addQuestionBlock(ev);
      break;
    case 'changes':
      renderChanges(ev.changes || []);
      break;
    case 'fallback':
      toast(ev.message, 'err');
      break;
    case 'model_switched': {
      const text = '模型 ' + (ev.from || '') + ' 因 ' + (ev.reason || '请求失败') +
        ' 切换到 ' + (ev.to || '');
      cur.modelBadge.textContent = ev.to || '';
      document.getElementById('status').textContent =
        (ev.provider || document.getElementById('status').textContent.split(' · ')[0] || '') +
        ' · ' + (ev.to || '');
      cur.tail.innerHTML += '<p class="hint" style="color:var(--color-danger)">' + escapeHtml(text) + '</p>';
      toast(text, 'err');
      break;
    }
    case 'limit':
      cur.tail.innerHTML += '<p class="hint">' + escapeHtml(ev.message) + '</p>';
      break;
    case 'stopped':
      cur.tail.innerHTML += '<p class="hint">' + escapeHtml(ev.message || '已结束') + '</p>';
      break;
    case 'error':
      cur.tail.innerHTML += '<p style="color:var(--color-danger)">错误：' + escapeHtml(ev.message) + '</p>';
      break;
    case 'end': {
      if (ev.changes) renderChanges(ev.changes);
      expireQuestions();
      const reasonText = { stopped: '模型主动结束', idle: '未推进而结束',
        max_rounds: '达到轮数上限', parse_failed: '解析失败结束',
        error: '出错结束', completed: '完成' }[ev.reason] || ev.reason || '完成';
      cur.tail.innerHTML += '<div class="hint" style="margin-top:12px">' + escapeHtml(reasonText) +
        ' · 轮次 ' + cur.round + ' · 工具调用 ' + ev.calls + ' 次 · 用时 ' +
        (ev.elapsed_ms / 1000).toFixed(1) + 's</div>';
      finishTurn();
      break;
    }
    case 'chat.stopped':
      cur.tail.innerHTML += '<div class="hint" style="margin-top:12px;color:var(--color-danger)">任务已被中止</div>';
      finishTurn();
      break;
  }
}

document.getElementById('stop').onclick = async function () {
  if (!currentConvId) return;
  try {
    await ws.call('chat.stop', { conversation_id: currentConvId });
  } catch (err) { toast(err.message, 'err'); }
};

function finishTurn() {
  if (controller) markConvoRunning(controller, false);
  controller = null;
  cur = null;
  document.getElementById('send').style.display = 'inline-block';
  document.getElementById('stop').style.display = 'none';
  document.getElementById('status').textContent = '';
  scrollDown();
  document.getElementById('input').focus();
}

async function send() {
  const input = document.getElementById('input');
  const text = input.value.trim();
  if (!text || controller) return;
  try { await ensureConversation(); } catch (err) { /* 保存不可用时仍可对话 */ }
  input.value = '';

  const turn = el('div', 'turn user');
  const head = el('div', 'turn-head');
  head.appendChild(el('span', 'role', '你'));
  head.appendChild(el('span', 'rule'));
  head.appendChild(el('span', null, now()));
  turn.appendChild(head);
  turn.appendChild(el('div', 'user-text', text));
  threadInner.appendChild(turn);
  pinnedBottom = true;
  scrollDown();

  const mentionedSkills = extractSkillNames(text);
  cur = newAssistant();
  controller = currentConvId;
  closePicker();
  document.getElementById('send').style.display = 'none';
  document.getElementById('stop').style.display = 'inline-block';
  document.getElementById('status').innerHTML = '<span class="spinner"></span> 生成中';
  markConvoRunning(currentConvId, true);

  try {
    await ws.call('chat.send', {
      message: text,
      conversation_id: currentConvId,
      provider_id: document.getElementById('providerSel').value,
      model: document.getElementById('modelSel').value,
      workspace: wsValue(),
      skills: mentionedSkills.length ? mentionedSkills : null,
      mode: isChecked('minimalMode') ? 'minimal' : ''
    });
  } catch (err) {
    cur.tail.innerHTML += '<p style="color:var(--color-danger)">' + escapeHtml(err.message) + '</p>';
    finishTurn();
  }
}

document.getElementById('send').onclick = function () {
  send();
};

/* ---------- 重连回放 ---------- */
function onReconnect(data) {
  // 运行中任务：先根据重连回放的 running_tasks 恢复徽标与按钮
  const running = data.running_tasks || {};
  const runningSet = new Set(Object.keys(running));
  const prevRunning = Array.from(runningConvIds);
  prevRunning.forEach(function (id) { if (!runningSet.has(id)) markConvoRunning(id, false); });
  Object.keys(running).forEach(function (cid) {
    markConvoRunning(cid, true);
  });
  applyRunningBadges();
  refreshConversationList().catch(function () { /* 忽略 */ });

  // 回放缓冲事件（resync 携带；连接从未断开时可能为空）
  const events = data.events || [];
  if (events.length && cur) {
    events.forEach(function (ev) {
      if (ev.conversation_id && ev.conversation_id !== currentConvId) return;
      if (ev.event === 'chat.start') {
        cur.modelBadge.textContent = ev.model || ev.provider || '';
        document.getElementById('status').textContent = (ev.provider || '') + ' · ' + (ev.model || '');
      }
      handleEvent(ev);
    });
  }
  // 恢复挂起问题（只恢复当前会话的，避免误答其它对话）
  const pending = data.pending_questions || [];
  pending.forEach(function (q) {
    if (q.conversation_id && q.conversation_id !== currentConvId) return;
    if (cur) addQuestionBlock({ question: q, id: q.id });
  });
  // 若当前对话有运行中任务，用 chat.attach 补齐恢复：
  // - 连接断开重连：resync 已回放缓冲事件（replayed=true），attach 只恢复按钮/挂起问题
  // - 连接从未断开（重新打开页面/CLI）：attach 完整回放事件并重新渲染线程
  // 总是重新附加当前选中的会话：即使它此刻空闲，之后被其它标签页启动时
  // 也能通过 chat.attach 建立订阅并收到实时事件（不再依赖 running_tasks 快照）。
  if (currentConvId) {
    attachRunningConversation(currentConvId, events.length > 0);
  }
}

/* 附加到运行中的对话：回放缓冲事件 + 恢复 UI 状态（按钮、挂起问题）。
   仅对当前正在查看的对话生效；其它运行中对话只刷新徽标。
   replayed=true 表示线程已重新渲染并回放过事件，避免重连场景重复回放。 */
async function attachRunningConversation(id, replayed) {
  if (!id || id !== currentConvId) return;
  const att = await ws.call('chat.attach', { conversation_id: id }).catch(function () { return null; });
  if (!att) return;
  if (att.events && att.events.length && !controller && !replayed) {
    // 连接从未断开：resync 未携带该会话事件，需完整重新渲染线程再回放
    clearThread();
    const conv = att.conversation;
    const msgs = (conv && conv.messages) || [];
    msgs.forEach(function (m) {
      if (m.role === 'user') addUserTurn(m.content);
      else addAssistantTurn(m);
    });
    cur = newAssistant();
    att.events.forEach(function (ev) { handleEvent(ev); });
  }
  if (att.running) {
    controller = id;
    document.getElementById('send').style.display = 'none';
    document.getElementById('stop').style.display = 'inline-block';
    document.getElementById('status').innerHTML = '<span class="spinner"></span> 运行中';
  } else {
    finishTurn();
    markConvoRunning(id, false);
  }
  const pending = att.pending_questions || [];
  pending.forEach(function (q) {
    if (q.conversation_id && q.conversation_id !== id) return;
    if (cur) addQuestionBlock({ question: q, id: q.id });
  });
  const running2 = att.running_tasks || {};
  Object.keys(running2).forEach(function (cid) { markConvoRunning(cid, true); });
  applyRunningBadges();
}

// 监听 chat_event（后端 agent_runtime 推的事件流）
function onChatEvent(ev) {
  if (ev.event === 'gui_event') return;   // 实时桌面模式事件由 gui_mode.js 独立处理
  if (!ev.conversation_id || ev.conversation_id !== currentConvId) return;
  // 重连后页面可能还没有当前回复块（会话原本空闲），此时也要接住实时事件，
  // 否则快照到 attach 之间、或其它标签页刚启动的事件会被丢弃。
  if (!cur) cur = newAssistant();
  handleEvent(ev);
}

ws.on('chat_event', onChatEvent);
ws.on('reconnect', onReconnect);

/* ---------- 启动 ---------- */
loadModels().catch(err => toast(err.message, 'err'));
refreshConversationList().then(function () { applyRunningBadges(); }).catch(err => toast(err.message, 'err'));
loadSkillList().catch(function () { /* 技能列表加载失败时 $ 选择器不可用 */ });

// 加载默认工作区
(async function () {
  try {
    const res = await ws.call('health');
    defaultWorkspace = res.workspace || '';
  } catch (e) { /* 忽略 */ }
  const input = document.getElementById('wsInput');
  input.placeholder = defaultWorkspace ? ('留空使用默认工作区（' + defaultWorkspace + '）') : '留空使用默认工作区';
  paintWorkspaceHint();
})();
document.getElementById('wsInput').addEventListener('input', function () { paintWorkspaceHint(); });
document.getElementById('wsDefault').onclick = async function () {
  const val = wsValue();
  if (!val) { toast('工作区输入框为空，无法设为默认工作区', 'err'); return; }
  try {
    const res = await ws.call('workspace.default', { path: val });
    defaultWorkspace = res.workspace || '';
    const input = document.getElementById('wsInput');
    input.placeholder = defaultWorkspace ? ('留空使用默认工作区（' + defaultWorkspace + '）') : '留空使用默认工作区';
    input.value = '';
    paintWorkspaceHint();
    toast('已设为默认工作区', 'ok');
  } catch (err) { toast(err.message, 'err'); }
};
document.getElementById('wsPick').onclick = function () {
  openWorkspacePicker(wsValue() || defaultWorkspace || '');
};
function _wsPickerUpdatePlaceholder() {
  const input = document.getElementById('wsInput');
  input.placeholder = defaultWorkspace
    ? ('留空使用默认工作区（' + defaultWorkspace + '）')
    : '留空使用默认工作区';
}

/* ---------- 工作区选择器（重新设计） ----------
   设计目标：
   - 单行信息密度：每个条目 = 图标 + 名称 + 完整路径（右对齐，可截断），不再两行堆叠
   - 当前目录置顶并标 ✓，单击 = 选中并关闭；子目录单击 = 进入，双击 = 直接选中
   - 顶部路径输入框可直接编辑，回车加载
   - 可点击面包屑导航
   - 快捷键：Esc 关闭；列表内 ↑↓ 选择目录，Enter 进入
   - 底部「保存为默认」默认不勾选，避免误改默认工作区 */

function _wsShortName(pathStr) {
  const p = String(pathStr || '').replace(/[\\/]+$/, '');
  if (!p) return '';
  const parts = p.split(/[\\/]/);
  return parts[parts.length - 1] || p;
}

function _wsBreadcrumbs(pathStr) {
  // 生成可点击面包屑节点，兼容 posix 与 Windows 盘符
  const p = String(pathStr || '');
  if (!p) return [{ label: '/', path: '/' }];
  const nodes = [];
  const mWin = p.match(/^([A-Za-z]:)(.*)$/);
  let prefix, rest;
  if (mWin) { prefix = mWin[1]; rest = mWin[2]; }
  else if (p.charAt(0) === '/') { prefix = ''; rest = p; }
  else { prefix = p; rest = ''; }
  let acc = prefix;
  if (prefix) nodes.push({ label: prefix, path: prefix });
  const segs = rest.split('/').filter(Boolean);
  segs.forEach(function (s) {
    acc = (acc === '' || acc === '/') ? '/' + s : acc + '/' + s;
    nodes.push({ label: s, path: acc });
  });
  if (!nodes.length) nodes.push({ label: p, path: p });
  return nodes;
}

function _wsPickerKey(e) {
  // 全局 keydown：Esc 关闭；焦点不在输入框时 ↑↓/Enter 导航
  const ov = document.getElementById('wsPickerOverlay');
  if (!ov || !document.body.contains(ov)) return;
  const tag = e.target && e.target.tagName;
  if (e.key === 'Escape') {
    e.preventDefault();
    closeWorkspacePicker();
  } else if (tag !== 'INPUT' && tag !== 'TEXTAREA' &&
             (e.key === 'ArrowDown' || e.key === 'ArrowUp')) {
    e.preventDefault();
    _wsPickerMove(e.key === 'ArrowDown' ? 1 : -1);
  } else if (e.key === 'Enter' && tag !== 'INPUT' && tag !== 'TEXTAREA' && !e.isComposing) {
    e.preventDefault();
    _wsPickerActivate();
  }
}

function _wsPickerMove(delta) {
  const items = document.querySelectorAll('#wsPickerBody .ws-picker-item');
  if (!items.length) return;
  let idx = Array.prototype.indexOf.call(items,
    document.querySelector('#wsPickerBody .ws-picker-item.active'));
  if (idx < 0) idx = 0;
  idx = Math.max(0, Math.min(items.length - 1, idx + delta));
  items.forEach(function (it, i) { it.classList.toggle('active', i === idx); });
  items[idx].scrollIntoView({ block: 'nearest' });
}

function _wsPickerActivate() {
  const active = document.querySelector('#wsPickerBody .ws-picker-item.active') ||
                 document.querySelector('#wsPickerBody .ws-picker-item');
  if (!active) return;
  const isCur = active.classList.contains('cur');
  const pathEl = active.querySelector('.wpi-path');
  const p = pathEl ? (pathEl.title || pathEl.textContent) : '';
  if (!p) return;
  if (isCur) {
    _wsPickerConfirmGlobal(p);
  } else {
    _wsPickerNavigateGlobal(p);
  }
}

/** 全局版：从 DOM 读取当前选中路径并确认（供键盘 Enter 使用） */
function _wsPickerConfirmGlobal(pickedPath) {
  if (!pickedPath) return;
  const input = document.getElementById('wsInput');
  if (input) input.value = pickedPath;
  if (typeof paintWorkspaceHint === 'function') paintWorkspaceHint();
  const def = document.getElementById('wsPickerDefault');
  if (def && def.checked) {
    ws.call('workspace.default', { path: pickedPath }).then(function (res) {
      defaultWorkspace = res.workspace || '';
      _wsPickerUpdatePlaceholder();
      toast('已设为默认工作区', 'ok');
      closeWorkspacePicker();
    }).catch(function (err) {
      toast(err.message, 'err');
      closeWorkspacePicker();
    });
  } else {
    closeWorkspacePicker();
  }
}

/** 全局版：导航到某目录并重新渲染（供键盘 Enter 于子目录条目使用） */
async function _wsPickerNavigateGlobal(dirPath) {
  if (!dirPath) return;
  const body = document.getElementById('wsPickerBody');
  const inputEl = document.getElementById('wsPickerInput');
  if (!body || !inputEl) return;
  inputEl.value = dirPath;
  body.innerHTML = '<div class="ws-picker-empty">加载中…</div>';
  try {
    const res = await ws.call('workspaces.list', { path: dirPath });
    if (document.getElementById('wsPickerOverlay')) {
      _wsPickerRenderGlobal(res);
      _wsPickerSyncCrumbsGlobal(res.path);
    }
  } catch (err) {
    body.innerHTML = '<div class="ws-picker-empty">加载失败：' + escapeHtml(err.message) + '</div>';
  }
}

function _wsPickerRenderGlobal(res) {
  const body = document.getElementById('wsPickerBody');
  if (!body) return;
  body.innerHTML = '';
  const list = el('div', 'ws-picker-list');
  const cur = el('div', 'ws-picker-item cur active');
  cur.innerHTML =
    '<span class="wpi-ico ok">✓</span>' +
    '<span class="wpi-name">' + escapeHtml(_wsShortName(res.path)) + '</span>' +
    '<span class="grow"></span>' +
    '<span class="wpi-path" title="' + escapeHtml(res.path) + '">' + escapeHtml(res.path) + '</span>' +
    '<span class="wpi-act">选中并关闭</span>';
  cur.onclick = function () { _wsPickerConfirmGlobal(res.path); };
  list.appendChild(cur);
  const items = (res.items || []).slice().sort(function (a, b) {
    const score = function (n) {
      const t = n.toLowerCase();
      if (t === '.git' || t === 'src' || t === 'packages' || t === 'apps' || t === 'docs') return 0;
      if (t.indexOf('node_modules') === 0 || t.indexOf('__pycache__') === 0) return 3;
      return 2;
    };
    const sa = score(a.name), sb = score(b.name);
    return sa - sb || a.name.localeCompare(b.name);
  });
  items.forEach(function (item) {
    const row = el('div', 'ws-picker-item');
    row.innerHTML =
      '<span class="wpi-ico">⌄</span>' +
      '<span class="wpi-name">' + escapeHtml(item.name) + '</span>' +
      '<span class="grow"></span>' +
      '<span class="wpi-path" title="' + escapeHtml(item.path) + '">' + escapeHtml(item.path) + '</span>' +
      '<span class="wpi-act">进入 →</span>';
    row.onclick = function () {
      document.querySelectorAll('#wsPickerBody .ws-picker-item').forEach(function (it) {
        it.classList.remove('active');
      });
      row.classList.add('active');
      _wsPickerNavigateGlobal(item.path);
    };
    list.appendChild(row);
  });
  if (!items.length) {
    body.appendChild(el('div', 'ws-picker-empty', '（无子文件夹，可直接选当前目录）'));
  }
  body.appendChild(list);
}

function _wsPickerSyncCrumbsGlobal(resPath) {
  const crumbsEl = document.getElementById('wsPickerCrumbs');
  if (!crumbsEl) return;
  crumbsEl.innerHTML = '';
  const nodes = _wsBreadcrumbs(resPath);
  nodes.forEach(function (n, i) {
    const b = el('span', 'ws-crumb' + (i === nodes.length - 1 ? ' cur' : ''), n.label);
    b.title = n.path;
    if (i < nodes.length - 1) b.onclick = function () { _wsPickerNavigateGlobal(n.path); };
    crumbsEl.appendChild(b);
    if (i < nodes.length - 1) crumbsEl.appendChild(document.createTextNode('/'));
  });
}

function openWorkspacePicker(initialPath) {
  const startPath = initialPath || defaultWorkspace || '';
  const prev = document.getElementById('wsPickerOverlay');
  if (prev && prev.parentNode) prev.parentNode.removeChild(prev);

  const overlay = document.createElement('div');
  overlay.id = 'wsPickerOverlay';
  overlay.className = 'ws-picker-overlay';
  overlay.innerHTML =
    '<div class="ws-picker-window" role="dialog" aria-label="选择工作区">' +
      '<div class="ws-picker-head">' +
        '<span class="ws-picker-title">选择工作区</span>' +
        '<span class="grow"></span>' +
        '<button class="ghost" id="wsPickerClose" title="Esc 关闭">关闭</button>' +
      '</div>' +
      '<div class="ws-picker-tools">' +
        '<input id="wsPickerInput" placeholder="输入或粘贴路径，回车进入（支持 ~/ 开头）" spellcheck="false" autocomplete="off">' +
      '</div>' +
      '<div class="ws-picker-crumbs" id="wsPickerCrumbs"></div>' +
      '<div class="ws-picker-body" id="wsPickerBody">' +
        '<div class="ws-picker-empty">加载中…</div>' +
      '</div>' +
      '<div class="ws-picker-foot">' +
        '<label class="check-row" title="勾选后选择的同时把该目录保存为默认工作区">' +
          '<input type="checkbox" id="wsPickerDefault"><span>保存为默认</span>' +
        '</label>' +
        '<span class="grow"></span>' +
        '<button class="primary" id="wsPickerConfirm">选中此目录</button>' +
      '</div>' +
    '</div>';
  document.body.appendChild(overlay);

  let busy = false;
  const inputEl = document.getElementById('wsPickerInput');
  const crumbsEl = document.getElementById('wsPickerCrumbs');
  const body = document.getElementById('wsPickerBody');

  async function _wsPickerNavigate(dirPath) {
    if (busy || !dirPath) return;
    busy = true;
    if (inputEl) inputEl.value = dirPath;
    if (body) body.innerHTML = '<div class="ws-picker-empty">加载中…</div>';
    try {
      const res = await ws.call('workspaces.list', { path: dirPath });
      if (document.getElementById('wsPickerOverlay')) {
        _wsPickerRenderGlobal(res);
        _wsPickerSyncCrumbsGlobal(res.path);
      }
    } catch (err) {
      if (body) body.innerHTML = '<div class="ws-picker-empty">加载失败：' + escapeHtml(err.message) + '</div>';
    } finally {
      busy = false;
    }
  }

  function _wsPickerCurrentPath() {
    const crumb = crumbsEl ? crumbsEl.querySelector('.ws-crumb.cur') : null;
    return crumb ? crumb.title : startPath;
  }

  overlay.addEventListener('click', function (e) {
    if (e.target === overlay) closeWorkspacePicker();
  });
  document.getElementById('wsPickerClose').onclick = closeWorkspacePicker;
  document.getElementById('wsPickerConfirm').onclick = function () {
    _wsPickerConfirmGlobal(_wsPickerCurrentPath());
  };
  inputEl.addEventListener('keydown', function (e) {
    if (e.key === 'Enter') {
      e.preventDefault();
      const v = inputEl.value.trim();
      _wsPickerNavigate(v || startPath);
    } else if (e.key === 'ArrowDown') {
      e.preventDefault();
      _wsPickerMove(1);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      _wsPickerMove(-1);
    } else if (e.key === 'Escape') {
      e.preventDefault();
      closeWorkspacePicker();
    }
  });
  document.addEventListener('keydown', _wsPickerKey, true);

  _wsPickerUpdatePlaceholder();
  inputEl.focus();
  _wsPickerNavigate(startPath);
}

function closeWorkspacePicker() {
  document.removeEventListener('keydown', _wsPickerKey, true);
  const ov = document.getElementById('wsPickerOverlay');
  if (ov && ov.parentNode) ov.parentNode.removeChild(ov);
}

