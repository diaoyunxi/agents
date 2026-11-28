/* 登录 + 新手引导：通过 WebSocket 发送请求。 */

let state = { step: 0, providerId: '', models: [], auth: null };
let _authResult = false;


async function boot() {
  let status = { authenticated: false, has_providers: false, active_model: '' };

  // 等 WS 认证结果（有 token 时后端会返回 auth_result.ok）
  await new Promise(function (resolve) {
    let settled = false;
    const finish = function () { if (!settled) { settled = true; resolve(); } };
    if (_authResult || document.cookie.match(/agents_token=/)) finish();
    else ws.on('auth_result', function (data) { _authResult = data.ok; finish(); });
    setTimeout(finish, 1500); // 兜底超时
  });

  if (_authResult) {
    try {
      const cfg = await ws.call('config.get');
      status.authenticated = true;
      status.has_providers = (cfg.providers || []).length > 0;
      status.active_model = cfg.ai && cfg.ai.active_model || '';
    } catch (e) {
      // config.get 失败则按未认证处理
    }
  }

  if (status.authenticated && (!status.has_providers || !status.active_model)) {
    showWizard();
  } else if (status.authenticated && status.has_providers && status.active_model) {
    location.href = '/chat';
  } else {
    document.getElementById('loginCard').style.display = 'block';
  }
}

function showWizard() {
  document.getElementById('loginCard').style.display = 'none';
  document.getElementById('wizardCard').style.display = 'block';
  paint();
}

document.getElementById('loginBtn').onclick = async function () {
  this.disabled = true;
  try {
    const username = document.getElementById('loginUser').value.trim();
    const password = document.getElementById('loginPass').value;
    const resp = await fetch('/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username, password }),
      credentials: 'same-origin'
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || '登录失败');
    document.cookie = 'agents_token=' + data.token + '; path=/; max-age=' + (7 * 24 * 3600);
    location.reload();
  } catch (err) {
    toast(err.message, 'err');
  } finally {
    this.disabled = false;
  }
};

document.getElementById('loginPass').addEventListener('keydown', e => {
  if (e.key === 'Enter') document.getElementById('loginBtn').click();
});

function paint() {
  document.querySelectorAll('.step').forEach(function (node) {
    node.style.display = Number(node.dataset.step) === state.step ? 'block' : 'none';
  });
  document.querySelectorAll('#steps div').forEach(function (node, i) {
    node.className = i <= state.step ? 'on' : '';
  });
  document.getElementById('prevBtn').style.visibility = state.step === 0 ? 'hidden' : 'visible';
  document.getElementById('nextBtn').textContent =
    state.step === 4 ? '完成并进入对话' : (state.step === 2 ? '获取可用模型' : '下一步');
}

document.getElementById('prevBtn').onclick = function () {
  state.step = Math.max(0, state.step - 1); paint();
};

document.getElementById('skipBtn').onclick = function () { location.href = '/settings'; };

async function saveProvider() {
  let headers = {};
  const raw = document.getElementById('pHeaders').value.trim();
  if (raw) { try { headers = JSON.parse(raw); } catch (e) { throw new Error('自定义请求头不是合法 JSON'); } }
  const payload = {
    name: document.getElementById('pName').value.trim() || '默认服务商',
    base_url: document.getElementById('pBase').value.trim(),
    api_key: document.getElementById('pKey').value.trim(),
    headers: headers
  };
  if (!payload.base_url) throw new Error('请填写 Base URL');
  const res = await ws.call('providers.add', payload);
  state.providerId = res.provider.id;
  return res.provider;
}

async function fetchModels() {
  const info = document.getElementById('modelInfo');
  info.innerHTML = '<span class="spinner"></span> 正在获取模型列表';
  const btn = document.getElementById('nextBtn');
  btn.disabled = true;
  try {
    const res = await ws.call('providers.models', { pid: state.providerId });
    state.models = res.models;
    info.innerHTML = '获取成功，共 <b>' + res.count + '</b> 个模型';
    paintModelList();
  } catch (err) {
    info.innerHTML = '<span style="color:var(--red)">获取失败：' + escapeHtml(err.message) + '</span>';
  } finally { btn.disabled = false; }
}

function paintModelList() {
  const box = document.getElementById('modelList');
  box.innerHTML = '';
  if (!state.models.length) { box.innerHTML = '<div class="empty">该服务商没有返回模型</div>'; return; }
  state.models.forEach(function (m) {
    const label = el('label');
    const input = document.createElement('input');
    input.type = 'radio'; input.name = 'model'; input.value = m.id;
    label.appendChild(input);
    label.appendChild(el('span', null, m.id));
    box.appendChild(label);
  });
}

async function finish() {
  const picked = document.querySelector('input[name="model"]:checked');
  const limits = {
    enabled: document.getElementById('limEnabled').value === '1',
    max_calls_per_round: Number(document.getElementById('limRound').value) || 10,
    max_total_calls: Number(document.getElementById('limTotal').value) || 60,
    max_rounds: Number(document.getElementById('limRounds').value) || 25,
    denied_tools: document.getElementById('limDenied').value.split(',').map(s => s.trim()).filter(Boolean),
    allowed_tools: [], require_confirmation: []
  };
  await ws.call('config.put', { tool_limits: limits });
  if (!picked) { toast('未选择模型，已保留默认，可在设置页修改', 'err'); return location.href = '/settings'; }
  await ws.call('providers.select', { pid: state.providerId, model: picked.value });
  location.href = '/chat';
}

document.getElementById('nextBtn').onclick = async function () {
  const btn = this;
  btn.disabled = true;
  try {
    if (state.step === 0) {
      await saveProvider();
      state.step = 1;
    } else if (state.step === 1) {
      if (!document.getElementById('pKey').value.trim()) throw new Error('请填写 API Key');
      await ws.call('providers.add', {
        id: state.providerId,
        name: document.getElementById('pName').value.trim() || '默认服务商',
        base_url: document.getElementById('pBase').value.trim(),
        api_key: document.getElementById('pKey').value.trim()
      });
      state.step = 2;
    } else if (state.step === 2) {
      await fetchModels();
      state.step = 3;
    } else if (state.step === 3) {
      if (!document.querySelector('input[name="model"]:checked')) throw new Error('请先选择一个默认模型');
      state.step = 4;
    } else {
      await finish();
    }
    paint();
  } catch (err) { toast(err.message, 'err'); }
  finally { btn.disabled = false; }
};

boot().catch(err => toast(err.message, 'err'));
