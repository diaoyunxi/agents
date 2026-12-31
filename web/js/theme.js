/* 主题切换：跟随系统 + 手动浅/深 + localStorage 记忆。
   在 <head> 同步执行，避免首屏闪色；只写 data-theme，样式全由 CSS token 接管。
   三态循环：跟随系统 → 浅色 → 深色 → 跟随系统。 */
(function () {
  'use strict';

  var KEY = 'agents_theme';
  var MODES = ['system', 'light', 'dark'];
  var ICONS = { system: '◐', light: '☀', dark: '☾' };
  var LABELS = { system: '跟随系统', light: '浅色', dark: '深色' };

  function stored() {
    try {
      var v = localStorage.getItem(KEY);
      return MODES.indexOf(v) >= 0 ? v : 'system';
    } catch (e) { return 'system'; }
  }
  function save(mode) {
    try { localStorage.setItem(KEY, mode); } catch (e) { /* 隐私模式下不记忆 */ }
  }
  function systemDark() {
    return !!(window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches);
  }
  function resolved(mode) { return mode === 'system' ? (systemDark() ? 'dark' : 'light') : mode; }

  function updateButton(mode, actual) {
    var btn = document.getElementById('themeToggle');
    if (!btn) return;
    btn.textContent = ICONS[mode];
    btn.title = '主题：' + LABELS[mode] + '（当前' + LABELS[actual] + '，点击切换）';
    btn.setAttribute('aria-label', btn.title);
    btn.setAttribute('aria-pressed', mode === 'dark' ? 'true' : 'false');
  }

  function apply(mode) {
    var actual = resolved(mode);
    var el = document.documentElement;
    el.setAttribute('data-theme', actual);
    el.setAttribute('data-theme-mode', mode);
    el.style.colorScheme = actual;
    updateButton(mode, actual);
  }

  // 1. 尽早应用，避免闪烁
  apply(stored());

  // 2. 系统主题变化时，仅在「跟随系统」模式下自动重算
  if (window.matchMedia) {
    var mq = window.matchMedia('(prefers-color-scheme: dark)');
    var onChange = function () { if (stored() === 'system') apply('system'); };
    if (mq.addEventListener) mq.addEventListener('change', onChange);
    else if (mq.addListener) mq.addListener(onChange);
  }

  // 3. 注入切换按钮：有顶栏就插到顶栏，登录页给右上角浮钮，透明 overlay 不注入
  function injectButton() {
    if (document.getElementById('themeToggle')) return;
    var btn = document.createElement('button');
    btn.id = 'themeToggle';
    btn.type = 'button';
    btn.className = 'ghost icon';
    var bar = document.querySelector('.topbar');
    if (bar) {
      var grow = bar.querySelector('.grow');
      if (grow && grow.nextSibling) bar.insertBefore(btn, grow.nextSibling);
      else bar.appendChild(btn);
    } else if (document.querySelector('.center-page')) {
      btn.classList.add('floating');
      document.body.appendChild(btn);
    } else {
      return; // 透明 overlay 窗口不需要按钮
    }
    btn.addEventListener('click', function () {
      var next = MODES[(MODES.indexOf(stored()) + 1) % MODES.length];
      save(next);
      apply(next);
    });
    apply(stored());
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', injectButton);
  } else {
    injectButton();
  }

  // 供其它脚本只读查询，不暴露写接口
  window.AgentsTheme = {
    mode: stored,
    resolved: function () { return resolved(stored()); }
  };
})();
