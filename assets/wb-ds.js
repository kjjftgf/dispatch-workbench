/* ═══ 工作台统一交互层 wb-ds.js（2026-12-25）═══
   ① toast（含「撤销」动作）② 加载中占位 → 骨架屏 ③ a11y：th scope / input aria-label / 无字按钮 aria-label
   由 workbench.html 与每个 iframe 共用（同一份脚本，幂等） */
(function () {
  if (window.__wbds) return;
  window.__wbds = 1;

  /* ── ① toast ── */
  var wrap = null;
  function ensureWrap() {
    if (wrap && document.body && document.body.contains(wrap)) return wrap;
    wrap = document.createElement('div');
    wrap.className = 'wb-toast-wrap';
    wrap.setAttribute('role', 'status');
    wrap.setAttribute('aria-live', 'polite');
    document.body.appendChild(wrap);
    return wrap;
  }
  function wbToast(msg, opts) {
    opts = opts || {};
    if (!document.body) return null;
    var w = ensureWrap();
    var t = document.createElement('div');
    t.className = 'wb-toast' + (opts.kind ? ' ' + opts.kind : '');
    var s = document.createElement('span');
    s.textContent = String(msg == null ? '' : msg);
    t.appendChild(s);
    var timer = null;
    function close() {
      clearTimeout(timer);
      t.classList.remove('in');
      setTimeout(function () { if (t.parentNode) t.parentNode.removeChild(t); }, 220);
    }
    if (opts.action && opts.action.label) {
      var b = document.createElement('button');
      b.type = 'button';
      b.textContent = opts.action.label;
      b.onclick = function () { try { opts.action.run && opts.action.run(); } catch (e) {} close(); };
      t.appendChild(b);
    }
    w.appendChild(t);
    requestAnimationFrame(function () { t.classList.add('in'); });
    timer = setTimeout(close, opts.ms || 2600);
    return { close: close };
  }
  window.wbToast = wbToast;

  /* ── ② 骨架屏：文字是「读取中 / 加载中」的占位 → 出闪动条 ── */
  var SKEL_SEL = '.dempty,.empty,.empty-row td,.faildet td[colspan],.sumline .empty,.tblwrap td,td[colspan],div[style*="读取"],div[style*="加载"]';
  function markSkel() {
    var nodes = document.querySelectorAll(SKEL_SEL);
    for (var i = 0; i < nodes.length; i++) {
      var el = nodes[i];
      if (el.classList.contains('wb-skel')) continue;
      var txt = (el.textContent || '').trim();
      if (txt.length > 0 && txt.length <= 40 && /读取中|加载中|数据加载中|正在加载/.test(txt)) {
        el.classList.add('wb-skel');
        el.dataset.wbSkelTxt = txt;
      }
    }
  }

  /* ── ③ 无障碍 ── */
  function a11yPass() {
    var ths = document.querySelectorAll('thead th:not([scope])');
    for (var i = 0; i < ths.length; i++) ths[i].setAttribute('scope', 'col');
    var ins = document.querySelectorAll('input:not([type=hidden]):not([aria-label]),select:not([aria-label])');
    for (var j = 0; j < ins.length; j++) {
      var el = ins[j];
      var lb = el.getAttribute('placeholder') || el.getAttribute('title') || el.getAttribute('aria-describedby') || el.getAttribute('name') || '';
      if (lb) el.setAttribute('aria-label', String(lb).replace(/\s+/g, ' ').trim().slice(0, 48));
    }
    var btns = document.querySelectorAll('button:not([aria-label])');
    for (var k = 0; k < btns.length; k++) {
      var b = btns[k];
      if (!(b.textContent || '').trim()) {
        var ti = b.getAttribute('title') || '';
        if (ti) b.setAttribute('aria-label', ti);
      }
    }
  }


  var pending = 0;
  function schedule() {
    if (pending) return;
    pending = setTimeout(function () {
      pending = 0;
      try { markSkel(); a11yPass(); } catch (e) {}
    }, 250);
  }
  function boot() {
    try { markSkel(); a11yPass(); } catch (e) {}
    try {
      new MutationObserver(schedule).observe(document.body, { childList: true, subtree: true });
    } catch (e) {}
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
