/* 对话页「实时桌面」模式：真机屏幕/音频采集上行、动作下行、闸判定与抢占显示。
   共用主程序 WS 与认证；GUI 事件与对话事件流、会话文件相互隔离。
   进行中窗口：网页端为可拖动 HTML 浮层，桌面端为 pywebview 透明置顶 overlay；
   两者共用 gui_highlight.js 把 begin/delta/ready 的动作目标与轨迹高亮出来。 */

(function () {
  'use strict';

  var state = {
    active: false,
    cid: '',
    displayStream: null,
    micStream: null,
    audioCtx: null,
    frameTimer: null,
    frameNo: 0,
    log: [],
    desktop: false,
    renderer: null,
    overlayNote: false
  };

  function el(id) { return document.getElementById(id); }
  function convId() { try { return (typeof currentConvId !== 'undefined' && currentConvId) || ''; } catch (e) { return ''; } }
  function api() { return (window.pywebview && window.pywebview.api) || null; }
  function note(text, kind) {
    var box = el('guiLog');
    if (!box) return;
    var d = document.createElement('div');
    d.className = 'gui-log-row' + (kind ? ' ' + kind : '');
    d.textContent = text;
    box.appendChild(d);
    while (box.childNodes.length > 120) box.removeChild(box.firstChild);
    box.scrollTop = box.scrollHeight;
  }

  function sendUp(op, data) {
    // 高频流不进 ws.call 的 ack 队列，保证全双工重叠
    if (window.ws && window.ws._sendRaw) {
      window.ws._sendRaw({ op: op, conversation_id: state.cid, data: data || {} });
    }
  }

  // ---- 进行中窗口与高亮 ----
  function initOverlay() {
    var canvas = el('guiHighlight');
    if (window.GUIHighlight && canvas) {
      state.renderer = window.GUIHighlight.create(canvas, null);
    }
    var a = api();
    if (a && typeof a.capability === 'function') {
      a.capability().then(function (cap) {
        state.desktop = !!(cap && cap.enabled);
        if (!state.desktop) {
          note('桌面 overlay 不可用，显示槽显式降级：' + ((cap && cap.reason) || 'unknown'), 'warn');
          state.overlayNote = true;
        }
      }).catch(function () {
        note('桌面 overlay 桥不可用，改用网页浮层（显式降级）', 'warn');
        state.overlayNote = true;
      });
    }
  }

  function busy(text, kind) {
    var box = el('guiBusy'), title = el('guiBusyTitle'), body = el('guiBusyText');
    if (!state.desktop && box) {
      box.style.display = 'block';
      box.classList.toggle('done', kind === 'done');
      box.classList.toggle('warn', kind === 'warn');
      if (title) title.textContent = text;
      if (body) body.textContent = text === '正在进行' ? '等待动作…' : text;
    }
    var a = api();
    if (state.desktop && a && a.status) a.status(text, kind || '');
  }

  function hideBusy() {
    var box = el('guiBusy');
    if (box) { box.style.display = 'none'; box.classList.remove('done', 'warn'); }
    var a = api();
    if (state.desktop && a && a.hide) a.hide();
    if (state.renderer) state.renderer.hide();
  }

  function pushHighlight(ev) {
    var a = api();
    if (state.desktop && a && a.highlight) { a.highlight(ev); return; }
    if (state.renderer) state.renderer.apply(ev);
  }

  function endHighlight(text, kind) {
    busy(text, kind);
    if (state.renderer) state.renderer.hide();
    var a = api();
    if (state.desktop && a && a.status) a.status(text, kind || 'done');
  }

  function startCapture() {
    if (!navigator.mediaDevices) { note('浏览器不支持媒体采集，真机适配器显式降级', 'warn'); return; }
    // 屏幕流：用户显式授权；抽帧后回传，裁剪/padding 信息一并上报
    if (navigator.mediaDevices.getDisplayMedia) {
      navigator.mediaDevices.getDisplayMedia({ video: true, audio: false })
        .then(function (stream) {
          state.displayStream = stream;
          var video = el('guiVideo');
          if (video) { video.srcObject = stream; video.play().catch(function () {}); }
          var canvas = document.createElement('canvas');
          var ctx = canvas.getContext('2d');
          state.frameTimer = setInterval(function () {
            if (!video || !video.videoWidth) return;
            var scale = Math.min(1, 1280 / video.videoWidth);
            canvas.width = Math.round(video.videoWidth * scale);
            canvas.height = Math.round(video.videoHeight * scale);
            ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
            state.frameNo += 1;
            sendUp('gui.frame', {
              image: canvas.toDataURL('image/jpeg', 0.6),
              width: video.videoWidth, height: video.videoHeight,
              frame_ref: 'f' + state.frameNo,
              transform: scale === 1 ? null : { type: 'scale', scale_x: scale, scale_y: scale }
            });
          }, 100);
          note('屏幕流已接入（真机）');
          stream.getVideoTracks()[0].addEventListener('ended', function () { stopCapture(); });
        }).catch(function (e) { note('屏幕共享未授权：' + e.message, 'warn'); });
    } else {
      note('浏览器不支持桌面采集，槽位显式降级', 'warn');
    }
    // 麦克风：声学 VAD 只给「有语音」事件，话轮结束由事件与状态机共同推进
    if (navigator.mediaDevices.getUserMedia) {
      navigator.mediaDevices.getUserMedia({ audio: true })
        .then(function (stream) {
          state.micStream = stream;
          var AC = window.AudioContext || window.webkitAudioContext;
          if (!AC) { note('无音频上下文，音频槽显式降级', 'warn'); return; }
          state.audioCtx = new AC();
          var src = state.audioCtx.createMediaStreamSource(stream);
          var proc = state.audioCtx.createScriptProcessor(2048, 1, 1);
          proc.onaudioprocess = function (e) {
            var buf = e.inputBuffer.getChannelData(0);
            var peak = 0;
            for (var i = 0; i < buf.length; i++) { var v = Math.abs(buf[i]); if (v > peak) peak = v; }
            sendUp('gui.audio', { voice_present: peak > 0.01, turn_end_event: false, state_machine_ready: false });
          };
          src.connect(proc); proc.connect(state.audioCtx.destination);
          note('麦克风流已接入（真机）');
        }).catch(function (e) { note('麦克风未授权：' + e.message, 'warn'); });
    }
  }

  function stopCapture() {
    if (state.frameTimer) { clearInterval(state.frameTimer); state.frameTimer = null; }
    if (state.displayStream) { state.displayStream.getTracks().forEach(function (t) { t.stop(); }); state.displayStream = null; }
    if (state.micStream) { state.micStream.getTracks().forEach(function (t) { t.stop(); }); state.micStream = null; }
    if (state.audioCtx) { state.audioCtx.close().catch(function () {}); state.audioCtx = null; }
    var v = el('guiVideo'); if (v) v.srcObject = null;
  }

  function refreshConfig() {
    return ws.call('config.get').then(function (cfg) {
      window.guiModeConfig = cfg.gui_runtime || { enabled: false, profile: 'real' };
      return window.guiModeConfig;
    }).catch(function () { return window.guiModeConfig || { enabled: false, profile: 'real' }; });
  }

  function open() {
    var cid = convId();
    if (!cid) { note('请先选择或新建一个对话', 'warn'); return; }
    refreshConfig().then(function (cfg) {
    if (!cfg.enabled) { note('实时桌面模式未启用，请到设置页「工具与限制 → 实时桌面模式」开启', 'warn'); return; }
    state.cid = cid;
    ws.call('gui.start', { conversation_id: cid, profile: cfg.profile,
                           goal: (el('guiGoal') && el('guiGoal').value) || '' })
      .then(function (r) {
        state.active = true;
        el('guiPanel').style.display = 'flex';
        el('guiModeBtn').classList.add('on');
        busy('正在进行');
        note('模式已启动：' + r.profile + '，槽位 ' + (r.slots || []).length + ' 个');
        (r.degraded_marks || []).forEach(function (m) { note('降级标记 ' + m, 'warn'); });
        if (cfg.profile === 'real') startCapture();
        ws.call('gui.status', { conversation_id: cid }).then(function (st) {
          var svc = (st.slots || []).filter(function (x) { return x.service && x.configured; });
          note('服务槽已装配 ' + svc.length + '/' + (st.slots || []).length +
               '（未配置者显式降级）', svc.length ? '' : 'warn');
        }).catch(function () {});
      }).catch(function (e) { note('启动失败：' + e.message, 'err'); });
    });
  }

  function close() {
    stopCapture();
    ws.call('gui.stop', { conversation_id: state.cid }).catch(function () {});
    state.active = false; state.cid = '';
    hideBusy();
    el('guiPanel').style.display = 'none';
    el('guiModeBtn').classList.remove('on');
  }

  function barge(channel) {
    if (!state.active) return;
    ws.call('gui.barge', { conversation_id: state.cid, channel: channel || 'acoustic' })
      .then(function (r) { note('抢占 ' + r.channel + '，四件事同时完成：' + r.all_four); })
      .catch(function (e) { note(e.message, 'err'); });
  }

  function runAction() {
    if (!state.active) { note('模式未启动', 'warn'); return; }
    var goal = (el('guiGoal') && el('guiGoal').value || '').trim();
    ws.call('gui.plan', { conversation_id: state.cid, goal: goal })
      .then(function (r) {
        var actions = r.actions || [];
        note('主干产出动作块 ' + (r.blocks || 0) + ' 个（来源 ' + (r.source || '?') + '）' +
             (r.degraded ? '（显式降级）' : ''));
        if (!actions.length) {
          note('没有可执行动作：' + (r.reason || '主干未产出动作块') +
               '。可在设置页填主干服务地址或配置 AI 提供商', 'warn');
          return;
        }
        // 逐个过运行时唯一闸；ts_ref 由服务端统一时钟分配，客户端不伪造时间
        var chain = Promise.resolve();
        actions.forEach(function (a) {
          chain = chain.then(function () {
            return ws.call('gui.action', { conversation_id: state.cid, action: a })
              .then(function (out) {
                note('动作 ' + a.phase + '/' + a.type + ' → ' +
                     (out.decision || out.reason || '已提交'));
              });
          });
        });
        return chain;
      })
      .catch(function (e) { note('动作失败：' + e.message, 'err'); });
  }

  function onGuiEvent(ev) {
    if (!ev.conversation_id || ev.conversation_id !== state.cid) return;
    var k = ev.kind;
    if (k === 'assembled') note('契约装配完成，降级标记 ' + (ev.degraded || []).length + ' 条');
    else if (k === 'started') {
      note('执行图已生成（分支独立证据核对：' + ev.branch_checked + '）');
      busy('正在进行');
    }
    else if (k === 'upstream') note('上行 ' + ev.stream + ' @' + Math.round(ev.ts) + 'ms', 'dim');
    else if (k === 'action') {
      note('动作 ' + ev.phase + '/' + ev.type + ' → 闸 ' + ev.decision + '，报告 ' + (ev.report && ev.report.ok));
      pushHighlight(ev);
      busy('正在进行 · ' + (ev.phase || '') + '/' + (ev.type || ''));
    }
    else if (k === 'deny') {
      note('闸拒绝：' + ev.reason, 'warn');
      pushHighlight(ev);
      busy('闸拒绝 · ' + (ev.reason || ''), 'warn');
    }
    else if (k === 'ask') {
      note('高危动作同步 hold：' + ev.summary, 'warn');
      pushHighlight(ev);
      busy('等待授权 · ' + (ev.summary || ''), 'warn');
      var box = el('guiAsk');
      if (box) {
        box.style.display = 'block';
        box.innerHTML = '<span class="hint"></span>';
        box.firstChild.textContent = ev.summary || '是否允许该动作？';
        var yes = document.createElement('button'); yes.className = 'primary'; yes.textContent = '允许';
        var no = document.createElement('button'); no.className = 'ghost'; no.textContent = '拒绝';
        yes.onclick = function () { box.style.display = 'none'; answer(true); };
        no.onclick = function () { box.style.display = 'none'; answer(false); };
        box.appendChild(yes); box.appendChild(no);
      }
    }
    else if (k === 'degraded') note('槽位降级 ' + ev.slot + '=' + ev.status, 'warn');
    else if (k === 'service_error') note('服务调用失败 ' + (ev.slot || '') + '：' + (ev.detail || ''), 'err');
    else if (k === 'services_changed') note('配置已生效，重新装配槽位：' + (ev.changed || []).join(', '));
    else if (k === 'preemption') {
      note('抢占四件事同时发生：' + ev.all_four, 'warn');
      endHighlight('已中断 · 用户抢占', 'done');
    }
    else if (k === 'finished') {
      note('完成状态（只认独立证据）：' + ev.state);
      endHighlight('已结束 · ' + ev.state, 'done');
    }
    else if (k === 'stopped') { note('模式已停止', 'dim'); hideBusy(); }
  }

  function answer(allow) {
    ws.call('gui.answer', { conversation_id: state.cid, allow: allow })
      .then(function (r) { note(allow ? '用户授权，闸放行：' + r.decision : '已拒绝动作'); })
      .catch(function (e) { note(e.message, 'err'); });
  }

  function initDraggable() {
    var box = el('guiBusy'), head = el('guiBusyHead');
    if (!box || !head) return;
    var dragging = false, ox = 0, oy = 0;
    head.addEventListener('mousedown', function (e) {
      if (e.target.tagName === 'BUTTON') return;
      var r = box.getBoundingClientRect();
      box.style.transform = 'none'; box.style.left = r.left + 'px'; box.style.top = r.top + 'px';
      ox = e.clientX - r.left; oy = e.clientY - r.top; dragging = true;
    });
    document.addEventListener('mousemove', function (e) {
      if (!dragging) return;
      box.style.left = (e.clientX - ox) + 'px';
      box.style.top = (e.clientY - oy) + 'px';
    });
    document.addEventListener('mouseup', function () { dragging = false; });
    var x = el('guiBusyClose');
    if (x) x.onclick = function () { box.style.display = 'none'; };
  }

  function init() {
    var btn = el('guiModeBtn');
    if (!btn) return;
    btn.onclick = function () { state.active ? close() : open(); };
    var closeBtn = el('guiClose'); if (closeBtn) closeBtn.onclick = close;
    var stopBtn = el('guiStop'); if (stopBtn) stopBtn.onclick = function () { barge('semantic'); };
    var insBtn = el('guiBarge'); if (insBtn) insBtn.onclick = function () { barge('acoustic'); };
    var runBtn = el('guiRun'); if (runBtn) runBtn.onclick = runAction;
    // Esc 与面板内鼠标移动都触发抢占（用户永远优先）
    document.addEventListener('keydown', function (e) { if (e.key === 'Escape' && state.active) barge('acoustic'); });
    var panel = el('guiPanel');
    if (panel) panel.addEventListener('mousemove', function () { if (state.active) barge('acoustic'); });
    ws.on('gui_event', onGuiEvent);
    ws.on('config.changed', function () { refreshConfig(); });
    refreshConfig();
    initOverlay();
    initDraggable();
  }

  window.GUIMode = { init: init, state: state };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
