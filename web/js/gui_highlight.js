/* GUI 动作高亮渲染器：网页端预览叠层与桌面端透明 overlay 共用同一份实现。
   坐标按 protocol.yaml 的 normalized_1000 约定映射到画布，绝不 clamp 到边缘；
   ts_ref 过期/乱序命令直接丢弃（统一时钟语义），高亮只是显示旁路。 */

(function (global) {
  'use strict';

  var COLORS = {
    begin: '#6fb3ff', delta: '#7ee0c0', ready: '#ffd166',
    deny: '#ff6b6b', ask: '#ffa94d', idle: '#6fb3ff'
  };

  function create(canvas, label) {
    var ctx = canvas.getContext('2d');
    var trail = [];
    var current = null;
    var statusText = '正在进行';
    var statusKind = '';
    var lastRef = null;
    var pulse = 0;
    var timer = null;

    function size() {
      var w = canvas.clientWidth || canvas.width || 1;
      var h = canvas.clientHeight || canvas.height || 1;
      var dpr = global.devicePixelRatio || 1;
      if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
        canvas.width = Math.round(w * dpr);
        canvas.height = Math.round(h * dpr);
      }
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      return { w: w, h: h };
    }

    // normalized_1000 -> css 像素；非数值 / 非有限 / 越界一律拒绝绘制
    function point(x, y, s) {
      var a = Number(x), b = Number(y);
      if (!isFinite(a) || !isFinite(b) || a < 0 || a > 1000 || b < 0 || b > 1000) return null;
      return { x: a / 1000 * s.w, y: b / 1000 * s.h };
    }

    function ring(p, radius, color, alpha, lineWidth) {
      ctx.save();
      ctx.globalAlpha = alpha;
      ctx.strokeStyle = color;
      ctx.lineWidth = lineWidth || 2;
      ctx.beginPath();
      ctx.arc(p.x, p.y, radius, 0, Math.PI * 2);
      ctx.stroke();
      ctx.restore();
    }

    function box(p, color, dashed) {
      var r = 26;
      ctx.save();
      ctx.strokeStyle = color;
      ctx.lineWidth = 2;
      if (dashed) ctx.setLineDash([6, 4]);
      ctx.strokeRect(p.x - r, p.y - r, r * 2, r * 2);
      ctx.restore();
    }

    function draw() {
      var s = size();
      ctx.clearRect(0, 0, s.w, s.h);
      pulse += 0.06;

      // begin -> delta -> ready 的连续轨迹
      if (trail.length > 1) {
        ctx.save();
        ctx.strokeStyle = COLORS.delta;
        ctx.globalAlpha = 0.65;
        ctx.lineWidth = 2;
        ctx.beginPath();
        trail.forEach(function (p, i) { i ? ctx.lineTo(p.x, p.y) : ctx.moveTo(p.x, p.y); });
        ctx.stroke();
        ctx.restore();
        trail.forEach(function (p, i) {
          if (i < trail.length - 1) ring(p, 3, COLORS.delta, 0.5, 1.5);
        });
      }

      if (current) {
        var color = COLORS[current.phase] || (current.decision === 'DENY' ? COLORS.deny : COLORS.idle);
        if (current.decision === 'DENY' || current.kind === 'deny') color = COLORS.deny;
        if (current.kind === 'ask' || current.decision === 'ASK') color = COLORS.ask;
        var isReady = current.phase === 'ready' || current.kind === 'ask' || current.kind === 'deny';
        box(current.p, color, !isReady);
        var r = 16 + Math.sin(pulse) * 4;
        ring(current.p, r, color, 0.95, 2.5);
        ring(current.p, r + 12, color, 0.35, 1.5);
        // overlay 教学文字：只显示阶段/类型/闸判定，不含屏幕派生内容
        ctx.save();
        ctx.font = '12px ui-monospace, Menlo, Consolas, monospace';
        ctx.fillStyle = color;
        var text = (current.phase || current.kind || 'action') + '/' +
                   (current.type || '-') + (current.decision ? ' · 闸 ' + current.decision : '');
        var tw = ctx.measureText(text).width;
        var tx = Math.max(4, Math.min(s.w - tw - 12, current.p.x + 30));
        var ty = Math.max(16, current.p.y - 30);
        ctx.globalAlpha = 0.9;
        ctx.fillRect(tx - 5, ty - 13, tw + 10, 18);
        ctx.globalAlpha = 1;
        ctx.fillStyle = '#0d1015';
        ctx.fillText(text, tx, ty);
        ctx.restore();
      }
      if (label) {
        label.textContent = statusText + (current ? ' · ' + (current.phase || current.kind || '') : '');
        label.style.borderColor = statusKind === 'deny' ? COLORS.deny :
          (statusKind === 'ask' ? COLORS.ask : COLORS.begin);
      }
    }

    function ensureTimer() {
      if (timer) return;
      timer = global.setInterval(draw, 40);
    }

    function apply(action) {
      if (!action) return;
      var ref = Number(action.ts_ref);
      if (isFinite(ref) && lastRef !== null && ref < lastRef) return; // 过期命令直接丢弃
      if (isFinite(ref)) lastRef = ref;
      var kind = action.kind || 'action';
      if (action.phase === 'begin') trail = [];
      var p = point(action.x, action.y, size());
      if (p) {
        current = { p: p, phase: action.phase, type: action.type,
                    decision: action.decision, kind: kind };
        if (action.phase === 'begin' || action.phase === 'delta' || kind === 'ask' || kind === 'deny') {
          trail.push(p);
          while (trail.length > 24) trail.shift();
        }
      }
      ensureTimer();
      draw();
    }

    function status(text, kind) {
      statusText = text || '正在进行';
      statusKind = kind || '';
      ensureTimer();
      draw();
    }

    function hide() {
      current = null; trail = []; lastRef = null;
      if (timer) { global.clearInterval(timer); timer = null; }
      statusText = '已结束'; statusKind = '';
      draw();
    }

    global.addEventListener('resize', function () { if (timer) draw(); });
    return { apply: apply, status: status, hide: hide, draw: draw };
  }

  global.GUIHighlight = { create: create, COLORS: COLORS };
})(window);
