/* 对话页「实时桌面」模式：真机屏幕/音频采集上行、动作下行、闸判定与抢占显示。
   共用主程序 WS 与认证；GUI 事件与对话事件流、会话文件相互隔离。 */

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
    log: []
  };

  function el(id) { return document.getElementById(id); }
  function convId() { try { return (typeof currentConvId !== 'undefined' && currentConvId) || ''; } catch (e) { return ''; } }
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

  function open() {
    var cid = convId();
    if (!cid) { note('请先选择或新建一个对话', 'warn'); return; }
    var cfg = window.guiModeConfig || { enabled: false, profile: 'real' };
    if (!cfg.enabled) { note('实时桌面模式未启用，请到设置页开启', 'warn'); return; }
    state.cid = cid;
    ws.call('gui.start', { conversation_id: cid, profile: cfg.profile,
                           goal: (el('guiGoal') && el('guiGoal').value) || '' })
      .then(function (r) {
        state.active = true;
        el('guiPanel').style.display = 'flex';
        el('guiModeBtn').classList.add('on');
        note('模式已启动：' + r.profile + '，槽位 ' + (r.slots || []).length + ' 个');
        (r.degraded_marks || []).forEach(function (m) { note('降级标记 ' + m, 'warn'); });
        if (cfg.profile === 'real') startCapture();
      }).catch(function (e) { note('启动失败：' + e.message, 'err'); });
  }

  function close() {
    stopCapture();
    ws.call('gui.stop', { conversation_id: state.cid }).catch(function () {});
    state.active = false; state.cid = '';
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
    // 共用主程序 provider 链路产出动作块，再逐个过运行时唯一闸
    ws.call('gui.model', { conversation_id: state.cid, goal: goal })
      .then(function (r) {
        note('主干产出动作块：' + r.blocks + (r.degraded ? '（显式降级）' : ''));
        if (!r.blocks) return;
        return ws.call('gui.action', { conversation_id: state.cid,
          action: { type: 'move', phase: 'begin', x: 500, y: 500 } })
          .then(function () {
            return ws.call('gui.action', { conversation_id: state.cid,
              action: { type: 'move', phase: 'delta', x: 510, y: 510 } });
          });
      })
      .catch(function (e) { note('动作失败：' + e.message, 'err'); });
  }

  function onGuiEvent(ev) {
    if (!ev.conversation_id || ev.conversation_id !== state.cid) return;
    var k = ev.kind;
    if (k === 'assembled') note('契约装配完成，降级标记 ' + (ev.degraded || []).length + ' 条');
    else if (k === 'started') note('执行图已生成（分支独立证据核对：' + ev.branch_checked + '）');
    else if (k === 'upstream') note('上行 ' + ev.stream + ' @' + Math.round(ev.ts) + 'ms', 'dim');
    else if (k === 'action') note('动作 ' + ev.phase + '/' + ev.type + ' → 闸 ' + ev.decision + '，报告 ' + (ev.report && ev.report.ok));
    else if (k === 'deny') note('闸拒绝：' + ev.reason, 'warn');
    else if (k === 'ask') {
      note('高危动作同步 hold：' + ev.summary, 'warn');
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
    else if (k === 'preemption') note('抢占四件事同时发生：' + ev.all_four, 'warn');
    else if (k === 'finished') note('完成状态（只认独立证据）：' + ev.state);
    else if (k === 'stopped') note('模式已停止', 'dim');
  }

  function answer(allow) {
    ws.call('gui.answer', { conversation_id: state.cid, allow: allow })
      .then(function (r) { note(allow ? '用户授权，闸放行：' + r.decision : '已拒绝动作'); })
      .catch(function (e) { note(e.message, 'err'); });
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
    ws.on('config.changed', function () { /* 配置由设置页刷新后重载生效 */ });
    ws.call('config.get').then(function (cfg) {
      window.guiModeConfig = cfg.gui_runtime || { enabled: false, profile: 'real' };
    }).catch(function () {});
  }

  window.GUIMode = { init: init, state: state };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
