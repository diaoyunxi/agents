/* 设置页：通过 WebSocket 管理提供商 / 模型 / 工具限制 / MCP / 技能与提示词 / 账号。
   所有请求通过 window.ws 发送，不再使用 fetch。 */

let cfg = null;

document.getElementById('tabs').onclick = function (e) {
  const btn = e.target.closest('button');
  if (!btn) return;
  document.querySelectorAll('#tabs button').forEach(b => b.classList.toggle('on', b === btn));
  document.querySelectorAll('.settings-content > div[id^="panel-"]').forEach(function (p) {
    p.style.display = p.id === 'panel-' + btn.dataset.tab ? 'block' : 'none';
  });
};

document.getElementById('logout').onclick = async function () {
  // 会话 cookie 是 HttpOnly，只能由服务端删除；前端删不掉
  try {
    await fetch('/api/auth/logout', { method: 'POST', credentials: 'same-origin' });
  } catch (e) { /* 忽略 */ }
  try { await ws.call('auth.logout'); } catch (e) { /* 忽略 */ }
  location.href = '/';
};

function markSaved(text) {
  const node = document.getElementById('saveState');
  node.textContent = text || '已保存 ' + now();
}

async function reload() {
  cfg = await ws.call('config.get');
  paintAll();
}

function paintAll() {
  paintProviders();
  paintModel();
  paintLimits();
  paintTools();
  paintCustomCfg();
  paintMcp();
  paintCustomPrompts();
  paintVault();
  paintParams();
  paintCompression();
  paintGuiMode();
  paintGuiServices();
  paintSudo();
  paintSys();
}

/* ---------- 提供商 ---------- */
function paintProviders() {
  const box = document.getElementById('provList');
  box.innerHTML = '';
  const list = cfg.providers || [];
  document.getElementById('provCount').textContent = list.length;
  if (!list.length) { box.innerHTML = '<div class="empty">还没有配置任何提供商</div>'; }
  list.forEach(function (p) {
    const isActive = p.id === cfg.ai.active_provider_id;
    const row = el('div', 'list-row' + (isActive ? ' active' : ''));
    const g = el('div', 'grow');
    row.appendChild(g);
    g.appendChild(el('div', 'nm', p.name + (isActive ? ' · 使用中' : '')));
    g.appendChild(el('div', 'sub2', p.base_url));
    if (isActive) row.insertBefore(el('span', 'badge green', '默认'), g);
    const edit = el('button', 'ghost', '编辑');
    edit.onclick = function () {
      document.getElementById('fId').value = p.id;
      document.getElementById('fName').value = p.name;
      document.getElementById('fBase').value = p.base_url;
      document.getElementById('fKey').value = '';
      document.getElementById('fKey').placeholder = p.has_api_key ? '已保存（留空表示不修改）' : 'sk-...';
      document.getElementById('fHeaders').value = p.headers && Object.keys(p.headers).length ? JSON.stringify(p.headers) : '';
    };
    const del = el('button', 'danger', '删除');
    del.onclick = async function () {
      if (!confirm('确认删除提供商 ' + p.name + ' ?')) return;
      try {
        await ws.call('providers.delete', { pid: p.id });
        await reload();
      } catch (err) { toast(err.message, 'err'); }
    };
    row.appendChild(edit); row.appendChild(del);
    box.appendChild(row);
  });

  const sel = document.getElementById('mProv');
  sel.innerHTML = '';
  list.forEach(function (p) {
    const opt = document.createElement('option');
    opt.value = p.id; opt.textContent = p.name;
    if (p.id === cfg.ai.active_provider_id) opt.selected = true;
    sel.appendChild(opt);
  });
}

/* ---------- 模型 ---------- */
function modelsOf(pid) {
  const p = (cfg.providers || []).find(x => x.id === pid);
  return (p && p.models) || [];
}

function syncModelList() {
  paintModelList(modelsOf(document.getElementById('mProv').value));
  paintFallback();
}

document.getElementById('resetForm').onclick = function () {
  ['fId', 'fName', 'fBase', 'fKey', 'fHeaders'].forEach(id => document.getElementById(id).value = '');
};

document.getElementById('saveProvider').onclick = async function () {
  try {
    const payload = {
      name: document.getElementById('fName').value.trim(),
      base_url: document.getElementById('fBase').value.trim(),
      api_key: document.getElementById('fKey').value.trim(),
      headers: document.getElementById('fHeaders').value.trim() ? JSON.parse(document.getElementById('fHeaders').value) : {}
    };
    const id = document.getElementById('fId').value.trim();
    if (id) payload.id = id;
    await ws.call('providers.add', payload);
    document.getElementById('resetForm').click();
    await reload();
    markSaved('提供商已保存');
    toast('已保存', 'ok');
  } catch (err) { toast(err.message, 'err'); }
};

document.getElementById('testBtn').onclick = async function () {
  const id = document.getElementById('fId').value.trim();
  const active = cfg.providers.find(p => p.id === (id || cfg.ai.active_provider_id));
  const pid = id || cfg.ai.active_provider_id;
  if (!pid) return toast('请先保存一个提供商', 'err');
  this.disabled = true;
  try {
    const payload = { pid: pid, base_url: document.getElementById('fBase').value.trim() || (active || {}).base_url };
    const key = document.getElementById('fKey').value.trim();
    if (key) payload.api_key = key;
    const res = await ws.call('providers.test', payload);
    toast('连通正常，' + res.count + ' 个模型，耗时 ' + res.elapsed_ms + 'ms', 'ok');
  } catch (err) { toast(err.message, 'err'); }
  finally { this.disabled = false; }
};

/* ---------- 模型列表 ---------- */
let allModels = [];
const MODEL_TYPE_LABELS = {
  text_to_image: '文生图', image_to_text: '图生文', image_classification: '图像分类',
  text_classification: '文本分类', translation: '翻译', text_generation: '文本生成',
  text_to_speech: '语音合成', automatic_speech_recognition: '语音识别',
  voice_activity_detection: '语音活动检测', text_embedding: '文本嵌入'
};

function modelTypeOf(m, pid) {
  pid = pid || document.getElementById('mProv').value;
  const p = (cfg.providers || []).find(x => x.id === pid);
  const overrides = (p && p.model_type_overrides) || {};
  if (m.id in overrides) return overrides[m.id];
  return m.type || 'text_generation';
}

function paintModelList(models) {
  allModels = models || [];
  const pid = document.getElementById('mProv').value;
  const p = (cfg.providers || []).find(x => x.id === pid);
  const overrides = (p && p.model_type_overrides) || {};
  const box = document.getElementById('mList');
  const keyword = (document.getElementById('mSearch').value || '').toLowerCase();
  box.innerHTML = '';
  const list = allModels.filter(m => !keyword || m.id.toLowerCase().indexOf(keyword) !== -1);
  if (!list.length) { box.innerHTML = '<div class="empty">没有匹配的模型</div>'; return; }
  list.forEach(function (m) {
    const label = el('label');
    const input = document.createElement('input');
    input.type = 'radio'; input.name = 'm'; input.value = m.id;
    if (m.id === cfg.ai.active_model) input.checked = true;
    label.appendChild(input);
    label.appendChild(el('span', null, m.id));
    const t = modelTypeOf(m);
    const manual = m.id in overrides;
    const badge = el('span', 'badge type-badge' + (manual ? ' manual' : ''),
      (MODEL_TYPE_LABELS[t] || t) + (manual ? '（手动）' : ''));
    badge.title = '模型类型：' + t + '（点击可手动修改）';
    badge.style.cursor = 'pointer';
    badge.onclick = function () { changeModelType(m.id, t); };
    label.appendChild(badge);
    box.appendChild(label);
  });
}

async function changeModelType(modelId, currentType) {
  const pid = document.getElementById('mProv').value;
  const p = (cfg.providers || []).find(x => x.id === pid);
  const overrides = (p && p.model_type_overrides) || {};
  const sel = prompt('选择「' + modelId + '」的模型类型（留空=自动识别）：\n' +
    Object.keys(MODEL_TYPE_LABELS).map((k, i) => (i + 1) + '. ' + MODEL_TYPE_LABELS[k] + ' (' + k + ')').join('\n') +
    '\n\n输入序号 1-' + Object.keys(MODEL_TYPE_LABELS).length + '，或留空清除手动设置');
  if (sel === null) return;
  const idx = parseInt(sel, 10);
  let next = '';
  if (!isNaN(idx) && idx >= 1 && idx <= Object.keys(MODEL_TYPE_LABELS).length) {
    next = Object.keys(MODEL_TYPE_LABELS)[idx - 1];
  }
  try {
    await ws.call('providers.model_type', { pid: pid, model: modelId, type: next });
    await reload();
    document.getElementById('mProv').value = pid;
    syncModelList();
    toast(next ? ('类型已设为 ' + (MODEL_TYPE_LABELS[next] || next)) : '已恢复自动识别', 'ok');
  } catch (err) { toast(err.message, 'err'); }
}

function paintModel() {
  document.getElementById('mHint').textContent = '当前默认模型：' + (cfg.ai.active_model || '未设置');
  syncModelList();
}

/* ---------- AI 校正分类 ---------- */
document.getElementById('classifyModels').onclick = async function () {
  const pid = document.getElementById('mProv').value;
  if (!pid) return toast('请先添加一个提供商', 'err');
  this.disabled = true;
  try {
    const res = await ws.call('providers.classify_models',
      { pid: pid, force: isChecked('classifyForce') });
    await reload();
    document.getElementById('mProv').value = pid;
    syncModelList();
    toast(res.count ? ('AI 校正了 ' + res.count + ' 个模型类型（已本地缓存）')
      : 'AI 未给出可确认的类型（不确定的不输出）', 'ok');
  } catch (err) { toast(err.message, 'err'); }
  finally { this.disabled = false; }
};

/* ---------- 故障切换模型列表（独立列表，不影响模型总列表） ---------- */
let fallbackModels = [];

function paintFallback() {
  const pid = document.getElementById('mProv').value;
  const p = (cfg.providers || []).find(x => x.id === pid);
  fallbackModels = ((p && p.fallback_models) || []).slice();
  document.getElementById('fbCount').textContent = fallbackModels.length;
  const box = document.getElementById('fbList');
  box.innerHTML = '';
  const opts = document.getElementById('fbOptions');
  opts.innerHTML = '';
  modelsOf(pid).forEach(function (m) {
    const opt = document.createElement('option');
    opt.value = m.id;
    opts.appendChild(opt);
  });
  if (!fallbackModels.length) {
    box.innerHTML = '<div class="empty">暂无模型，可添加或从左侧列表自动填充</div>';
    return;
  }
  fallbackModels.forEach(function (mid, i) {
    const row = el('div', 'fb-row');
    row.appendChild(el('span', 'fb-order', String(i + 1)));
    row.appendChild(el('span', 'grow', mid));
    if (i > 0) {
      const up = el('button', 'ghost', '↑');
      up.title = '上移';
      up.onclick = function () { moveFallback(i, -1); };
      row.appendChild(up);
    }
    if (i < fallbackModels.length - 1) {
      const down = el('button', 'ghost', '↓');
      down.title = '下移';
      down.onclick = function () { moveFallback(i, 1); };
      row.appendChild(down);
    }
    const del = el('button', 'danger', '删除');
    del.onclick = function () {
      const next = fallbackModels.filter((_, idx) => idx !== i);
      saveFallback(next, '已从故障切换列表移除');
    };
    row.appendChild(del);
    box.appendChild(row);
  });
}

async function saveFallback(models, message) {
  const pid = document.getElementById('mProv').value;
  if (!pid) return;
  try {
    const res = await ws.call('providers.fallback_models', { pid: pid, models: models });
    const p = (cfg.providers || []).find(x => x.id === pid);
    if (p) { p.fallback_models = res.models; p.fallback_initialized = true; }
    paintFallback();
    markSaved('故障切换列表已保存');
    if (message) toast(message, 'ok');
  } catch (err) { toast(err.message, 'err'); }
}

function moveFallback(index, delta) {
  const next = fallbackModels.slice();
  const target = index + delta;
  if (target < 0 || target >= next.length) return;
  const tmp = next[index];
  next[index] = next[target];
  next[target] = tmp;
  saveFallback(next, '顺序已更新');
}

document.getElementById('fbAdd').onclick = function () {
  const input = document.getElementById('fbNew');
  const mid = input.value.trim();
  if (!mid) return toast('请输入模型 ID', 'err');
  if (fallbackModels.indexOf(mid) !== -1) return toast('该模型已在列表中', 'err');
  input.value = '';
  saveFallback(fallbackModels.concat([mid]), '已添加到故障切换列表');
};

document.getElementById('fbRefill').onclick = async function () {
  const pid = document.getElementById('mProv').value;
  if (!pid) return toast('请先添加一个提供商', 'err');
  this.disabled = true;
  try {
    const res = await ws.call('providers.fallback_models', { pid: pid, refill: true });
    const p = (cfg.providers || []).find(x => x.id === pid);
    if (p) { p.fallback_models = res.models; p.fallback_initialized = true; }
    paintFallback();
    toast('已填入 ' + res.models.length + ' 个文本模型', 'ok');
  } catch (err) { toast(err.message, 'err'); }
  finally { this.disabled = false; }
};

document.getElementById('mSearch').oninput = function () { paintModelList(allModels); };
document.getElementById('mProv').onchange = function () { syncModelList(); };

document.getElementById('fetchModels').onclick = async function () {
  const pid = document.getElementById('mProv').value;
  if (!pid) return toast('请先添加一个提供商', 'err');
  this.disabled = true;
  try {
    const res = await ws.call('providers.models', { pid: pid });
    await reload();
    document.getElementById('mProv').value = pid;
    syncModelList();
    toast('获取到 ' + res.count + ' 个模型', 'ok');
  } catch (err) { toast(err.message, 'err'); }
  finally { this.disabled = false; }
};

document.getElementById('saveModel').onclick = async function () {
  const picked = document.querySelector('input[name="m"]:checked');
  if (!picked) return toast('请先选择模型', 'err');
  try {
    await ws.call('providers.select', { pid: document.getElementById('mProv').value, model: picked.value });
    await reload();
    markSaved('默认模型已更新');
    toast('已设为默认模型', 'ok');
  } catch (err) { toast(err.message, 'err'); }
};

function paintParams() {
  document.getElementById('pMaxTokens').value = cfg.ai.max_tokens || '';
  document.getElementById('pTemp').value = cfg.ai.temperature ?? '';
  document.getElementById('pTimeout').value = cfg.ai.timeout || '';
  document.getElementById('pMaxRetries').value = cfg.ai.max_retries ?? 7;
}

document.getElementById('saveParams').onclick = async function () {
  try {
    await ws.call('config.put', { ai: {
      max_tokens: Number(document.getElementById('pMaxTokens').value) || 8192,
      temperature: Number(document.getElementById('pTemp').value),
      timeout: Number(document.getElementById('pTimeout').value) || 180,
      max_retries: Math.max(1, Number(document.getElementById('pMaxRetries').value) || 7)
    } });
    await reload();
    markSaved('生成参数已保存');
    toast('已保存', 'ok');
  } catch (err) { toast(err.message, 'err'); }
};

/* ---------- 上下文压缩 ---------- */
function paintCompression() {
  const c = cfg.compression || {};
  document.getElementById('cEnabled').value = c.enabled === false ? '0' : '1';
  document.getElementById('cWindow').value = c.context_window ?? 128000;
  document.getElementById('cRatio').value = c.trigger_ratio ?? 0.8;
  document.getElementById('cChars').value = c.trigger_chars ?? 0;
  document.getElementById('cKeepRounds').value = c.keep_recent_tool_rounds ?? 2;
  document.getElementById('cMaxOut').value = c.max_output_chars ?? 2000;
  document.getElementById('cDedupe').value = c.dedupe === false ? '0' : '1';
  document.getElementById('cMinGain').value = c.min_gain_ratio ?? 0.05;
}

document.getElementById('saveCompression').onclick = async function () {
  try {
    await ws.call('config.put', { compression: {
      enabled: document.getElementById('cEnabled').value === '1',
      context_window: Number(document.getElementById('cWindow').value) || 128000,
      trigger_ratio: Math.max(0, Math.min(1, Number(document.getElementById('cRatio').value) || 0.8)),
      trigger_chars: Number(document.getElementById('cChars').value) || 0,
      keep_recent_tool_rounds: Number(document.getElementById('cKeepRounds').value) || 2,
      max_output_chars: Number(document.getElementById('cMaxOut').value) || 2000,
      dedupe: document.getElementById('cDedupe').value === '1',
      min_gain_ratio: Math.max(0, Math.min(1, Number(document.getElementById('cMinGain').value) || 0.05))
    } });
    await reload();
    markSaved('上下文压缩设置已保存（后端已热加载）');
    toast('已保存并立即生效', 'ok');
  } catch (err) { toast(err.message, 'err'); }
};

/* ---------- 实时桌面模式（一个功能的配置） ---------- */
function paintGuiMode() {
  const g = cfg.gui_runtime || { enabled: false, profile: 'real' };
  document.getElementById('gEnabled').value = g.enabled ? '1' : '0';
  document.getElementById('gProfile').value = g.profile || 'real';
}

document.getElementById('saveGuiMode').onclick = async function () {
  try {
    await ws.call('config.put', { gui_runtime: {
      enabled: document.getElementById('gEnabled').value === '1',
      profile: document.getElementById('gProfile').value
    } });
    await reload();
    markSaved('实时桌面模式设置已保存');
    toast('已保存并立即生效', 'ok');
  } catch (err) { toast(err.message, 'err'); }
};

/* ---------- 槽位服务地址（槽名来自契约，地址来自运行时配置） ---------- */
window.guiClearedKeys = {};

function collectGuiServices() {
  const services = {};
  (window.guiServiceSlots || []).forEach(function (slot) {
    const u = document.getElementById('gsUrl_' + slot);
    const m = document.getElementById('gsModel_' + slot);
    const t = document.getElementById('gsTimeout_' + slot);
    const k = document.getElementById('gsKey_' + slot);
    const item = {
      base_url: u ? u.value.trim() : '',
      model: m ? m.value.trim() : '',
      timeout: t ? t.value : '',
      api_key: k ? k.value : ''
    };
    if (window.guiClearedKeys[slot]) item.clear_api_key = true;
    services[slot] = item;
  });
  return services;
}

async function saveGuiServices(silent) {
  await ws.call('config.put', { gui_runtime: { services: collectGuiServices() } });
  window.guiClearedKeys = {};
  await paintGuiServices();
  if (!silent) { markSaved('槽位服务地址已保存'); toast('已保存并立即生效', 'ok'); }
}

function paintGuiServices() {
  const box = document.getElementById('guiServices');
  if (!box) return Promise.resolve();
  return ws.call('gui.services').then(function (r) {
    box.innerHTML = '';
    const slots = r.slots || [];
    slots.forEach(function (s) {
      const slot = s.slot;
      const row = document.createElement('div');
      row.className = 'row';
      const l1 = document.createElement('label');
      const t1 = document.createElement('span'); t1.className = 'label';
      t1.textContent = slot + '（' + (s.loop || '') + '）';
      const url = document.createElement('input');
      url.id = 'gsUrl_' + slot; url.value = s.base_url || '';
      url.placeholder = 'http://127.0.0.1:8080';
      l1.appendChild(t1); l1.appendChild(url);
      const l2 = document.createElement('label');
      const t2 = document.createElement('span'); t2.className = 'label';
      t2.textContent = '模型别名 / 超时（秒）';
      const model = document.createElement('input');
      model.id = 'gsModel_' + slot; model.value = s.model || '';
      model.placeholder = 'local-model';
      const timeout = document.createElement('input');
      timeout.id = 'gsTimeout_' + slot; timeout.type = 'number';
      timeout.min = '1'; timeout.max = '120'; timeout.value = s.timeout || 20;
      l2.appendChild(t2); l2.appendChild(model); l2.appendChild(timeout);
      row.appendChild(l1); row.appendChild(l2);
      box.appendChild(row);

      const row2 = document.createElement('div');
      row2.className = 'row';
      const l3 = document.createElement('label');
      const t3 = document.createElement('span'); t3.className = 'label';
      t3.textContent = 'API Key' + (s.has_api_key ? '（已设置，留空不修改）' : '（未设置）');
      const key = document.createElement('input');
      key.id = 'gsKey_' + slot; key.type = 'password';
      key.placeholder = '留空表示不修改';
      key.autocomplete = 'new-password';
      l3.appendChild(t3); l3.appendChild(key);
      const l4 = document.createElement('label');
      const t4 = document.createElement('span'); t4.className = 'label';
      t4.textContent = '连通性';
      const btns = document.createElement('div'); btns.className = 'row';
      const test = document.createElement('button');
      test.className = 'ghost'; test.type = 'button'; test.textContent = '测试连接';
      test.onclick = async function () {
        const out = document.getElementById('gsResult_' + slot);
        out.textContent = '测试中…';
        try {
          await saveGuiServices(true);
          const r = await ws.call('gui.test', { slot: slot });
          out.textContent = (r.ok ? '✓ ' : '✗ ') + (r.detail || '') +
            (r.latency_ms ? ' · ' + r.latency_ms + 'ms' : '');
          toast(r.ok ? '连接正常' : (r.detail || '连接失败'), r.ok ? 'ok' : 'err');
        } catch (e) { out.textContent = '✗ ' + e.message; toast(e.message, 'err'); }
      };
      const clear = document.createElement('button');
      clear.className = 'ghost'; clear.type = 'button'; clear.textContent = '清除密钥';
      clear.onclick = async function () {
        window.guiClearedKeys[slot] = true;
        key.value = '';
        try { await saveGuiServices(true); toast('已清除该槽密钥', 'ok'); }
        catch (e) { toast(e.message, 'err'); }
      };
      btns.appendChild(test); btns.appendChild(clear);
      const result = document.createElement('span');
      result.className = 'hint'; result.id = 'gsResult_' + slot;
      t4.appendChild(result);
      l4.appendChild(t4); l4.appendChild(btns);
      row2.appendChild(l3); row2.appendChild(l4);
      box.appendChild(row2);
    });
    window.guiServiceSlots = slots.map(function (s) { return s.slot; });
  }).catch(function (e) {
    box.textContent = '服务清单读取失败：' + (e.message || e);
  });
}

document.getElementById('saveGuiServices').onclick = async function () {
  try { await saveGuiServices(false); } catch (err) { toast(err.message, 'err'); }
};

/* ---------- 工具与限制 ---------- */
const splitList = v => String(v || '').split(',').map(s => s.trim()).filter(Boolean);

function paintLimits() {
  const l = cfg.tool_limits || {};
  document.getElementById('tEnabled').value = l.enabled === false ? '0' : '1';
  document.getElementById('tRound').value = l.max_calls_per_round || 10;
  document.getElementById('tTotal').value = l.max_total_calls || 60;
  document.getElementById('tRounds').value = l.max_rounds || 25;
  document.getElementById('tAllowed').value = (l.allowed_tools || []).join(',');
  document.getElementById('tDenied').value = (l.denied_tools || []).join(',');
  document.getElementById('tConfirm').value = (l.require_confirmation || []).join(',');
}

document.getElementById('saveLimits').onclick = async function () {
  try {
    await ws.call('config.put', { tool_limits: {
      enabled: document.getElementById('tEnabled').value === '1',
      max_calls_per_round: Number(document.getElementById('tRound').value) || 10,
      max_total_calls: Number(document.getElementById('tTotal').value) || 60,
      max_rounds: Number(document.getElementById('tRounds').value) || 25,
      allowed_tools: splitList(document.getElementById('tAllowed').value),
      denied_tools: splitList(document.getElementById('tDenied').value),
      require_confirmation: splitList(document.getElementById('tConfirm').value)
    } });
    await reload();
    markSaved('工具限制已保存（后端已热加载）');
    toast('已保存并立即生效', 'ok');
  } catch (err) { toast(err.message, 'err'); }
};

/* ---------- 工具开关 ---------- */
let _toolNames = [];

function paintTools() {
  const box = document.getElementById('toolList');
  box.innerHTML = '';
  ws.call('tools.list').then(function (res) {
    const tools = res.tools || [];
    _toolNames = tools.map(t => t.name);
    document.getElementById('toolCount').textContent = tools.length;
    if (!tools.length) { box.innerHTML = '<div class="empty">tools/ 目录下没有可用工具</div>'; return; }
    tools.forEach(function (t) {
      const row = el('div', 'list-row');
      const g = el('div', 'grow');
      g.appendChild(el('div', 'nm', t.name));
      if (t.enabled === false) g.appendChild(el('span', 'badge', '已停用'));
      if (t.dangerous) g.appendChild(el('span', 'badge orange', '高风险'));
      g.appendChild(el('div', 'sub2', t.description || ''));
      row.appendChild(g);
      const doc = el('button', 'ghost', '查看文档');
      doc.onclick = async function () {
        try {
          const res = await ws.call('tools.doc', { name: t.name });
          alert(res.doc);
        } catch (err) { toast(err.message, 'err'); }
      };
      row.appendChild(doc);
      const enabled = t.enabled !== false;
      const tog = el('button', enabled ? 'danger' : 'ghost', enabled ? '停用' : '允许');
      tog.onclick = async function () {
        try {
          await ws.call('tools.toggle', { name: t.name, enabled: !enabled });
          await reload();
          paintPrompt().catch(() => {});
          toast(t.name + (enabled ? ' 已停用' : ' 已允许') + '，提示词已更新', 'ok');
        } catch (err) { toast(err.message, 'err'); }
      };
      row.appendChild(tog);
      box.appendChild(row);
    });
  }).catch(err => toast(err.message, 'err'));
}

async function bulkToggleTools(enabled) {
  if (!_toolNames.length) return;
  const toggles = {};
  _toolNames.forEach(n => { toggles[n] = enabled; });
  await ws.call('config.put', { tool_toggles: toggles });
  await reload();
  paintPrompt().catch(() => {});
  toast(enabled ? '全部工具已启用' : '全部工具已停用', 'ok');
}

document.getElementById('toggleAllOn').onclick = function () {
  bulkToggleTools(true).catch(err => toast(err.message, 'err'));
};
document.getElementById('toggleAllOff').onclick = function () {
  bulkToggleTools(false).catch(err => toast(err.message, 'err'));
};

document.getElementById('reloadTools').onclick = async function () {
  try {
    await ws.call('tools.refresh');
    paintTools();
    toast('已重新扫描 tools 目录', 'ok');
  } catch (err) { toast(err.message, 'err'); }
};

/* ---------- 自定义配置 ---------- */
let _customCfg = {};

function paintCustomCfg() {
  _customCfg = cfg.custom || {};
  const box = document.getElementById('customCfgList');
  box.innerHTML = '';
  const entries = Object.entries(_customCfg);
  if (!entries.length) {
    box.innerHTML = '<div class="empty">还没有自定义配置</div>';
    return;
  }
  entries.forEach(function ([key, val]) {
    const row = el('div', 'list-row');
    const g = el('div', 'grow');
    g.appendChild(el('div', 'nm', key));
    g.appendChild(el('div', 'sub2', JSON.stringify(val)));
    row.appendChild(g);
    const del = el('button', 'danger', '删除');
    del.onclick = async function () {
      delete _customCfg[key];
      try {
        await ws.call('tools.custom_config', { custom: _customCfg });
        await reload();
        toast('已删除 ' + key, 'ok');
      } catch (err) { toast(err.message, 'err'); }
    };
    row.appendChild(del);
    box.appendChild(row);
  });
}

document.getElementById('ccAdd').onclick = function () {
  const key = document.getElementById('ccKey').value.trim();
  const valRaw = document.getElementById('ccVal').value.trim();
  if (!key) return toast('键不能为空', 'err');
  let val;
  try { val = JSON.parse(valRaw); } catch (_) { val = valRaw; }
  _customCfg[key] = val;
  document.getElementById('ccKey').value = '';
  document.getElementById('ccVal').value = '';
  paintCustomCfg();
};

document.getElementById('saveCustomCfg').onclick = async function () {
  try {
    await ws.call('tools.custom_config', { custom: _customCfg });
    await reload();
    markSaved('自定义配置已保存');
    toast('已保存并立即生效', 'ok');
  } catch (err) { toast(err.message, 'err'); }
};

/* ---------- MCP ---------- */
function paintMcp() {
  const box = document.getElementById('mcpList');
  box.innerHTML = '';
  const list = cfg.mcp_servers || [];
  if (!list.length) { box.innerHTML = '<div class="empty">还没有配置 MCP 服务器</div>'; return; }
  list.forEach(function (s, idx) {
    const row = el('div', 'list-row');
    const g = el('div', 'grow');
    g.appendChild(el('div', 'nm', s.name || '(未命名)'));
    g.appendChild(el('div', 'sub2', [s.command].concat(s.args || []).join(' ')));
    row.appendChild(g);
    const tog = el('button', 'ghost', s.enabled === false ? '启用' : '停用');
    tog.onclick = async function () {
      s.enabled = s.enabled === false;
      try {
        await ws.call('config.put', { mcp_servers: list });
        await reload();
      } catch (err) { toast(err.message, 'err'); }
    };
    const del = el('button', 'danger', '删除');
    del.onclick = async function () {
      list.splice(idx, 1);
      try {
        await ws.call('config.put', { mcp_servers: list });
        await reload();
      } catch (err) { toast(err.message, 'err'); }
    };
    row.appendChild(tog); row.appendChild(del);
    box.appendChild(row);
  });
}

document.getElementById('clearServer').onclick = function () {
  ['sName', 'sCmd', 'sArgs', 'sEnv', 'sCwd'].forEach(id => document.getElementById(id).value = '');
};

document.getElementById('saveServer').onclick = async function () {
  try {
    const list = (cfg.mcp_servers || []).slice();
    const item = {
      id: 'mcp_' + Math.random().toString(36).slice(2, 8),
      name: document.getElementById('sName').value.trim(),
      command: document.getElementById('sCmd').value.trim(),
      args: document.getElementById('sArgs').value.trim() ? JSON.parse(document.getElementById('sArgs').value) : [],
      env: document.getElementById('sEnv').value.trim() ? JSON.parse(document.getElementById('sEnv').value) : {},
      cwd: document.getElementById('sCwd').value.trim(),
      enabled: true
    };
    if (!item.name || !item.command) throw new Error('名称与命令必填');
    list.push(item);
    await ws.call('config.put', { mcp_servers: list });
    document.getElementById('clearServer').click();
    await reload();
    toast('已保存，刷新连接后生效', 'ok');
  } catch (err) { toast(err.message, 'err'); }
};

document.getElementById('refreshMcp').onclick = async function () {
  try {
    const res = await ws.call('mcp.refresh');
    (res.status || []).forEach(function (s) {
      toast(s.name + '：' + (s.connected ? ('已连接，' + s.tools + ' 个工具') : ('失败 - ' + (s.error || '未知'))),
        s.connected ? 'ok' : 'err');
    });
    if (!(res.status || []).length) toast('没有启用的 MCP 服务器', 'err');
  } catch (err) { toast(err.message, 'err'); }
};

/* ---------- 用户自定义 Prompt ---------- */
let _customPrompts = [];

function paintCustomPrompts() {
  _customPrompts = Array.isArray(cfg.custom_prompts) ? cfg.custom_prompts : [];
  renderCustomPrompts();
}

async function refreshCustomPrompts() {
  const res = await ws.call('prompts.list');
  _customPrompts = Array.isArray(res.prompts) ? res.prompts : [];
  cfg.custom_prompts = _customPrompts;
  renderCustomPrompts();
}

function renderCustomPrompts() {
  const box = document.getElementById('customPromptList');
  box.innerHTML = '';
  document.getElementById('customPromptCount').textContent = _customPrompts.length;
  if (!_customPrompts.length) {
    box.innerHTML = '<div class="empty">还没有自定义 Prompt，点击「添加 Prompt」创建</div>';
    return;
  }
  _customPrompts.forEach(function (p) {
    const enabled = p.enabled !== false;
    const row = el('div', 'list-row' + (enabled ? '' : ' prompt-disabled'));
    const g = el('div', 'grow');
    const title = el('div', 'prompt-title-line');
    title.appendChild(el('span', 'nm', p.name || '未命名 Prompt'));
    title.appendChild(el('span', 'badge' + (enabled ? ' green' : ''), enabled ? '已启用' : '已停用'));
    g.appendChild(title);
    g.appendChild(el('div', 'sub2 prompt-content-preview', p.content || ''));
    row.appendChild(g);

    const actions = el('div', 'prompt-actions');
    const edit = el('button', 'ghost', '编辑');
    edit.onclick = function () { openCustomPromptEditor(p); };
    actions.appendChild(edit);

    const toggle = el('button', 'ghost', enabled ? '停用' : '启用');
    toggle.onclick = async function () {
      this.disabled = true;
      try {
        await ws.call('prompts.update', { id: p.id, enabled: !enabled });
        await refreshCustomPrompts();
        await paintPrompt();
        markSaved(p.name + (enabled ? ' 已停用' : ' 已启用'));
        toast(enabled ? 'Prompt 已停用' : 'Prompt 已启用', 'ok');
      } catch (err) { toast(err.message, 'err'); }
      finally { this.disabled = false; }
    };
    actions.appendChild(toggle);

    const del = el('button', 'danger', '删除');
    del.onclick = async function () {
      if (!confirm('确认删除 Prompt「' + (p.name || '未命名') + '」？此操作不可撤销。')) return;
      this.disabled = true;
      try {
        await ws.call('prompts.delete', { id: p.id });
        if (document.getElementById('cpId').value === p.id) closeCustomPromptEditor();
        await refreshCustomPrompts();
        await paintPrompt();
        markSaved('Prompt 已删除');
        toast('Prompt 已删除', 'ok');
      } catch (err) { toast(err.message, 'err'); }
      finally { this.disabled = false; }
    };
    actions.appendChild(del);
    row.appendChild(actions);
    box.appendChild(row);
  });
}

function updateCustomPromptCount() {
  document.getElementById('cpContentCount').textContent =
    document.getElementById('cpContent').value.length + ' / 20000';
}

function openCustomPromptEditor(item) {
  const editing = Boolean(item && item.id);
  document.getElementById('customPromptFormTitle').textContent = editing ? '编辑 Prompt' : '添加 Prompt';
  document.getElementById('cpId').value = editing ? item.id : '';
  document.getElementById('cpName').value = editing ? (item.name || '') : '';
  document.getElementById('cpContent').value = editing ? (item.content || '') : '';
  setChecked('cpEnabled', editing ? item.enabled !== false : true);
  document.getElementById('customPromptEditor').style.display = 'block';
  updateCustomPromptCount();
  document.getElementById('cpName').focus();
}

function closeCustomPromptEditor() {
  document.getElementById('customPromptEditor').style.display = 'none';
  document.getElementById('cpId').value = '';
}

document.getElementById('showCustomPromptEditor').onclick = function () {
  openCustomPromptEditor(null);
};
document.getElementById('cancelCustomPrompt').onclick = closeCustomPromptEditor;
document.getElementById('cpContent').oninput = updateCustomPromptCount;

document.getElementById('saveCustomPrompt').onclick = async function () {
  const id = document.getElementById('cpId').value;
  const name = document.getElementById('cpName').value.trim();
  const content = document.getElementById('cpContent').value.trim();
  if (!name) { toast('请输入 Prompt 名称', 'err'); document.getElementById('cpName').focus(); return; }
  if (!content) { toast('请输入 Prompt 内容', 'err'); document.getElementById('cpContent').focus(); return; }
  this.disabled = true;
  try {
    if (id) {
      await ws.call('prompts.update', { id: id, name: name, content: content, enabled: isChecked('cpEnabled') });
    } else {
      await ws.call('prompts.add', { name: name, content: content, enabled: isChecked('cpEnabled') });
    }
    closeCustomPromptEditor();
    await refreshCustomPrompts();
    await paintPrompt();
    markSaved(id ? 'Prompt 已更新' : 'Prompt 已添加');
    toast(id ? 'Prompt 已更新并生效' : 'Prompt 已添加并生效', 'ok');
  } catch (err) { toast(err.message, 'err'); }
  finally { this.disabled = false; }
};

/* ---------- 密钥栏 ---------- */
let _vault = [];

function paintVault() {
  _vault = Array.isArray(cfg.vault) ? cfg.vault : [];
  renderVault();
}

async function refreshVault() {
  const res = await ws.call('vault.list');
  _vault = Array.isArray(res.vault) ? res.vault : [];
  cfg.vault = _vault;
  renderVault();
}

function renderVault() {
  const box = document.getElementById('vaultList');
  box.innerHTML = '';
  document.getElementById('vaultCount').textContent = _vault.length;
  if (!_vault.length) {
    box.innerHTML = '<div class="empty">还没有密钥，点击「添加密钥」创建</div>';
    return;
  }
  _vault.forEach(function (v) {
    const enabled = v.enabled !== false;
    const row = el('div', 'list-row' + (enabled ? '' : ' prompt-disabled'));
    const g = el('div', 'grow');
    const title = el('div', 'prompt-title-line');
    title.appendChild(el('span', 'nm', '|' + (v.key || '') + '|'));
    title.appendChild(el('span', 'badge' + (enabled ? ' green' : ''), enabled ? '已启用' : '已停用'));
    g.appendChild(title);
    g.appendChild(el('div', 'sub2', v.has_value ? '值已设置（加密存放，不回显）' : '尚未设置值'));
    row.appendChild(g);

    const actions = el('div', 'prompt-actions');
    const edit = el('button', 'ghost', '编辑');
    edit.onclick = function () { openVaultEditor(v); };
    actions.appendChild(edit);

    const toggle = el('button', 'ghost', enabled ? '停用' : '启用');
    toggle.onclick = async function () {
      this.disabled = true;
      try {
        await ws.call('vault.update', { id: v.id, enabled: !enabled });
        await refreshVault();
        await paintPrompt();
        markSaved(v.key + (enabled ? ' 已停用' : ' 已启用'));
        toast(enabled ? '密钥已停用' : '密钥已启用', 'ok');
      } catch (err) { toast(err.message, 'err'); }
      finally { this.disabled = false; }
    };
    actions.appendChild(toggle);

    const del = el('button', 'danger', '删除');
    del.onclick = async function () {
      if (!confirm('确认删除密钥「' + (v.key || '') + '」？此操作不可撤销。')) return;
      this.disabled = true;
      try {
        await ws.call('vault.delete', { id: v.id });
        if (document.getElementById('vaultId').value === v.id) closeVaultEditor();
        await refreshVault();
        await paintPrompt();
        markSaved('密钥已删除');
        toast('密钥已删除', 'ok');
      } catch (err) { toast(err.message, 'err'); }
      finally { this.disabled = false; }
    };
    actions.appendChild(del);
    row.appendChild(actions);
    box.appendChild(row);
  });
}

function openVaultEditor(item) {
  const editing = Boolean(item && item.id);
  document.getElementById('vaultFormTitle').textContent = editing ? '编辑密钥' : '添加密钥';
  document.getElementById('vaultId').value = editing ? item.id : '';
  document.getElementById('vaultKey').value = editing ? (item.key || '') : '';
  document.getElementById('vaultValue').value = '';
  document.getElementById('vaultValue').placeholder = editing
    ? '留空 = 不修改已保存的值' : '输入要保存的密钥值';
  setChecked('vaultEnabled', editing ? item.enabled !== false : true);
  document.getElementById('vaultEditor').style.display = 'block';
  document.getElementById('vaultKey').focus();
}

function closeVaultEditor() {
  document.getElementById('vaultEditor').style.display = 'none';
  document.getElementById('vaultId').value = '';
  document.getElementById('vaultValue').value = '';
}

document.getElementById('showVaultEditor').onclick = function () { openVaultEditor(null); };
document.getElementById('cancelVault').onclick = closeVaultEditor;

document.getElementById('saveVault').onclick = async function () {
  const id = document.getElementById('vaultId').value;
  const key = document.getElementById('vaultKey').value.trim();
  const value = document.getElementById('vaultValue').value;
  if (!key) { toast('请输入键名', 'err'); document.getElementById('vaultKey').focus(); return; }
  if (!id && !value) { toast('请输入密钥值', 'err'); document.getElementById('vaultValue').focus(); return; }
  this.disabled = true;
  try {
    const payload = { key: key, enabled: isChecked('vaultEnabled') };
    if (value) payload.value = value;
    if (id) {
      payload.id = id;
      await ws.call('vault.update', payload);
    } else {
      await ws.call('vault.add', payload);
    }
    closeVaultEditor();
    await refreshVault();
    await paintPrompt();
    markSaved(id ? '密钥已更新' : '密钥已添加');
    toast(id ? '密钥已更新并生效' : '密钥已添加并生效', 'ok');
  } catch (err) { toast(err.message, 'err'); }
  finally { this.disabled = false; }
};

/* ---------- 技能与提示词 ---------- */
function paintSkills() {
  const box = document.getElementById('skillList');
  box.innerHTML = '';
  ws.call('skills.list').then(function (res) {
    const skills = res.skills || [];
    if (!skills.length) { box.innerHTML = '<div class="empty">skills/ 目录下还没有技能，放一个 .md 即可</div>'; return; }
    skills.forEach(function (s) {
      const row = el('div', 'list-row');
      const g = el('div', 'grow');
      g.appendChild(el('div', 'nm', s.name));
      g.appendChild(el('div', 'sub2', s.description || ''));
      row.appendChild(g);
      const view = el('button', 'ghost', '查看');
      view.onclick = function () { alert(s.content); };
      row.appendChild(view);
      box.appendChild(row);
    });
  }).catch(err => toast(err.message, 'err'));
}

async function paintPrompt() {
  const res = await ws.call('prompt.get');
  document.getElementById('promptBox').value = res.prompt;
  const customCount = _customPrompts.filter(p => p.enabled !== false).length;
  document.getElementById('promptInfo').textContent =
    '共 ' + res.chars + ' 字符 · 内置工具 ' + res.tools + ' 个 · 已启用自定义 Prompt ' + customCount + ' 个';
}

document.getElementById('refreshPrompt').onclick = async function () {
  await paintPrompt();
  toast('提示词已重新生成', 'ok');
};

/* ---------- 账号 ---------- */
document.getElementById('savePass').onclick = async function () {
  try {
    await ws.call('auth.password', {
      old_password: document.getElementById('oldPass').value,
      new_password: document.getElementById('newPass').value
    });
    document.getElementById('oldPass').value = '';
    document.getElementById('newPass').value = '';
    toast('密码已更新', 'ok');
  } catch (err) { toast(err.message, 'err'); }
};

function paintSudo() {
  const sudo = cfg.sudo || {};
  const has = Boolean(sudo.has_password);
  document.getElementById('sudoEnabled').value = sudo.enabled === false ? '0' : '1';
  document.getElementById('sudoStatus').textContent = has
    ? (sudo.enabled === false ? '已设置（已关闭）' : '已设置')
    : '尚未设置';
}

document.getElementById('saveSudoPass').onclick = async function () {
  const password = document.getElementById('sudoPass').value;
  const confirmPass = document.getElementById('sudoPass2').value;
  const enabled = document.getElementById('sudoEnabled').value === '1';
  if (enabled && (!password || password.length < 4)) {
    toast('启用 sudo 密码至少 4 位', 'err');
    return;
  }
  if (password && password !== confirmPass) {
    toast('两次输入的 sudo 密码不一致', 'err');
    return;
  }
  this.disabled = true;
  try {
    await ws.call('auth.sudo', { password: password, enabled: enabled });
    document.getElementById('sudoPass').value = '';
    document.getElementById('sudoPass2').value = '';
    await reload();
    toast('sudo 密码已保存并立即生效', 'ok');
  } catch (err) { toast(err.message, 'err'); }
  finally { this.disabled = false; }
};

document.getElementById('sudoPass').addEventListener('input', function () {
  document.getElementById('sudoPass2').value = '';
});

async function paintSys() {
  try {
    const res = await ws.call('health');
    document.getElementById('sysInfo').innerHTML =
      '工作区：' + escapeHtml(res.workspace) + '<br>已加载工具：' + res.tools +
      ' 个<br>配置文件：config.json（启动与修改时自动读取）';
  } catch (e) { /* 忽略 */ }
}

document.querySelector('#tabs').addEventListener('click', function () {
  if (document.querySelector('#tabs .on').dataset.tab === 'prompt') {
    paintSkills();
    refreshVault().catch(err => toast(err.message, 'err'));
    refreshCustomPrompts()
      .then(() => paintPrompt())
      .catch(err => toast(err.message, 'err'));
  }
});

reload().catch(err => toast(err.message, 'err'));
