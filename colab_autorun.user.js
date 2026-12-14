// ==UserScript==
// @name         Colab Auto Run All Cells & Keep-Alive
// @namespace    https://github.com/colab-auto/autorun
// @version      1.3.0
// @description  Detect #colab_auto_run=1 in Google Colab URLs, clear it, wait up to 60s, run all cells once, auto-confirm untrusted prompts, and maintain CAPTCHA-safe keep-alive.
// @match        https://colab.research.google.com/*
// @match        https://colab.sandbox.google.com/*
// @run-at       document-start
// @grant        none
// ==/UserScript==

(function () {
  'use strict';

  const HASH_KEY = 'colab_auto_run';
  const MAX_WAIT_MS = 60000;
  const CONNECT_GRACE_MS = 10000;
  const POLL_INTERVAL_MS = 500;
  const MENU_RENDER_DELAY_MS = 220;
  const VERIFY_DURATION_MS = 12000;
  const ESCALATE_AFTER_MS = 3500;
  const TOAST_DURATION_MS = 4000;
  const KEEP_ALIVE_MIN_MS = 55000;
  const KEEP_ALIVE_MAX_MS = 70000;
  const RECONNECT_COOLDOWN_MS = 120000;
  const LOG_PREFIX = '[colab-auto]';

  let pollTimer = null;
  let settleTimer = null;
  let menuTimer = null;
  let verifyTimer = null;
  let toastTimer = null;
  let toastEl = null;
  let keepAliveTimer = null;
  let keepAliveStarted = false;
  let captchaWarned = false;
  let lastReconnectAt = 0;
  let cycleGeneration = 0;
  const untrustedDialogClicked = new WeakMap();

  function hasAutorunFlag(hashStr) {
    if (!hashStr) return false;
    const raw = hashStr.startsWith('#') ? hashStr.slice(1) : hashStr;
    return raw.split('&').some((part) => part === `${HASH_KEY}=1`);
  }

  function stripAutorunFlagFromUrl() {
    try {
      const rawHash = window.location.hash.startsWith('#')
        ? window.location.hash.slice(1)
        : window.location.hash;
      const kept = rawHash
        .split('&')
        .filter((part) => part && part.split('=', 1)[0] !== HASH_KEY);
      const newHash = kept.length > 0 ? `#${kept.join('&')}` : '';
      const cleanUrl = `${window.location.pathname}${window.location.search}${newHash}`;
      window.history.replaceState(null, '', cleanUrl);
    } catch (err) {
      console.warn(LOG_PREFIX, 'Failed to clear hash flag via history.replaceState:', err);
    }
  }

  function queryAllDeep(selector, root) {
    const startNode = root || document;
    const results = [];
    const matchedSet = new Set();
    const seen = new Set();
    const shadowRoots = new Set();
    const stack = [startNode];
    const rootHasQueryAll = typeof startNode.querySelectorAll === 'function';

    while (stack.length > 0) {
      const node = stack.pop();
      if (!node || seen.has(node)) continue;
      seen.add(node);

      const shouldQuery = node === startNode || shadowRoots.has(node) || !rootHasQueryAll;
      if (shouldQuery && typeof node.querySelectorAll === 'function') {
        try {
          const matches = node.querySelectorAll(selector);
          for (const el of matches) {
            if (!matchedSet.has(el)) {
              matchedSet.add(el);
              results.push(el);
            }
          }
        } catch (_err) {
          // Ignore unsupported selector syntax on transient nodes.
        }
      }

      const children = node.children || (node.childNodes ? Array.from(node.childNodes) : []);
      for (let i = children.length - 1; i >= 0; i--) {
        const child = children[i];
        if (child && child.nodeType === 1 && !seen.has(child)) {
          stack.push(child);
        }
      }

      if (node.shadowRoot && !seen.has(node.shadowRoot)) {
        shadowRoots.add(node.shadowRoot);
        stack.push(node.shadowRoot);
      }
    }
    return results;
  }

  function queryDeep(selector, root) {
    const startNode = root || document;
    const seen = new Set();
    const shadowRoots = new Set();
    const stack = [startNode];
    const rootHasQuery =
      typeof startNode.querySelector === 'function' ||
      typeof startNode.querySelectorAll === 'function';

    while (stack.length > 0) {
      const node = stack.pop();
      if (!node || seen.has(node)) continue;
      seen.add(node);

      const shouldQuery = node === startNode || shadowRoots.has(node) || !rootHasQuery;
      if (shouldQuery) {
        if (typeof node.querySelector === 'function') {
          try {
            const match = node.querySelector(selector);
            if (match) return match;
          } catch (_err) {
            // Ignore unsupported selector syntax on transient nodes.
          }
        } else if (typeof node.querySelectorAll === 'function') {
          try {
            const matches = node.querySelectorAll(selector);
            if (matches && matches.length > 0) return matches[0];
          } catch (_err) {
            // Ignore unsupported selector syntax on transient nodes.
          }
        }
      }

      const children = node.children || (node.childNodes ? Array.from(node.childNodes) : []);
      for (let i = children.length - 1; i >= 0; i--) {
        const child = children[i];
        if (child && child.nodeType === 1 && !seen.has(child)) {
          stack.push(child);
        }
      }

      if (node.shadowRoot && !seen.has(node.shadowRoot)) {
        shadowRoots.add(node.shadowRoot);
        stack.push(node.shadowRoot);
      }
    }
    return null;
  }

  function collectTextDeep(el) {
    if (!el) return '';
    const chunks = [];
    const seen = new Set();
    const stack = [el];

    while (stack.length > 0) {
      const node = stack.pop();
      if (!node || seen.has(node)) continue;
      seen.add(node);

      if (node.nodeType === 3) {
        if (node.textContent) chunks.push(node.textContent);
        continue;
      }

      if (typeof node.getAttribute === 'function') {
        const aria = node.getAttribute('aria-label');
        if (aria) chunks.push(aria);
      }

      if (node.shadowRoot && !seen.has(node.shadowRoot)) {
        stack.push(node.shadowRoot);
      }
      if (node.childNodes) {
        for (let i = node.childNodes.length - 1; i >= 0; i--) {
          stack.push(node.childNodes[i]);
        }
      }
    }
    return chunks.join(' ').replace(/\s+/g, ' ').trim();
  }

  function isElementVisible(el) {
    if (!el) return false;
    if (typeof el.hasAttribute === 'function') {
      if (el.hasAttribute('hidden') || el.getAttribute('aria-hidden') === 'true') {
        return false;
      }
      if (el.hasAttribute('open') || el.hasAttribute('opened')) {
        return true;
      }
    }
    if (typeof window.getComputedStyle === 'function') {
      try {
        const style = window.getComputedStyle(el);
        if (style && (style.display === 'none' || style.visibility === 'hidden')) {
          return false;
        }
      } catch (_err) {
        // Ignore computed style lookup failures on transient nodes.
      }
    }
    if ((el.offsetWidth || 0) > 0 || (el.offsetHeight || 0) > 0) {
      return true;
    }
    if (typeof el.getClientRects === 'function') {
      return el.getClientRects().length > 0;
    }
    return false;
  }

  function showStatusToast(msg) {
    if (!msg || typeof document === 'undefined' || !document.body) return;
    try {
      if (toastTimer !== null) {
        window.clearTimeout(toastTimer);
        toastTimer = null;
      }
      if (!toastEl || !toastEl.isConnected) {
        toastEl = document.getElementById('colab-auto-status-toast');
      }
      if (!toastEl) {
        toastEl = document.createElement('div');
        toastEl.id = 'colab-auto-status-toast';
        toastEl.setAttribute('role', 'status');
        toastEl.setAttribute('aria-live', 'polite');
        Object.assign(toastEl.style, {
          position: 'fixed',
          right: '16px',
          bottom: '16px',
          zIndex: '2147483647',
          maxWidth: '340px',
          padding: '10px 14px',
          borderRadius: '8px',
          background: 'rgba(26, 29, 36, 0.92)',
          color: '#f8fafc',
          fontSize: '12px',
          lineHeight: '1.45',
          fontFamily: 'system-ui, -apple-system, Segoe UI, Roboto, sans-serif',
          boxShadow: '0 6px 20px rgba(0, 0, 0, 0.28)',
          border: '1px solid rgba(148, 163, 184, 0.28)',
          pointerEvents: 'none',
        });
        document.body.appendChild(toastEl);
      }
      toastEl.textContent = `${LOG_PREFIX} ${msg}`;
      toastTimer = window.setTimeout(() => {
        toastTimer = null;
        if (toastEl && toastEl.parentNode) {
          toastEl.parentNode.removeChild(toastEl);
        }
        toastEl = null;
      }, TOAST_DURATION_MS);
    } catch (_err) {
      // Ignore transient DOM mutation failures for toast.
    }
  }

  function clearActiveTimers() {
    if (pollTimer !== null) {
      window.clearInterval(pollTimer);
      pollTimer = null;
    }
    if (settleTimer !== null) {
      window.clearTimeout(settleTimer);
      settleTimer = null;
    }
    if (menuTimer !== null) {
      window.clearTimeout(menuTimer);
      menuTimer = null;
    }
    if (verifyTimer !== null) {
      window.clearInterval(verifyTimer);
      verifyTimer = null;
    }
  }

  function focusEditorForShortcut() {
    const focusTarget =
      queryDeep('.cell.focused, colab-cell, .cell, #top-toolbar') ||
      document.body ||
      document.documentElement;
    if (focusTarget && typeof focusTarget.focus === 'function') {
      try {
        focusTarget.focus({ preventScroll: true });
      } catch (_err) {
        try {
          focusTarget.focus();
        } catch (_err2) {
          // Ignore focus failures on non-focusable nodes.
        }
      }
    }
  }

  function dispatchCtrlF9() {
    focusEditorForShortcut();
    const target =
      document.activeElement || document.body || document.documentElement || document;
    const isMac = /mac/i.test(navigator.platform || navigator.userAgent || '');
    const evtInit = {
      key: 'F9',
      code: 'F9',
      keyCode: 120,
      which: 120,
      ctrlKey: !isMac,
      metaKey: isMac,
      bubbles: true,
      cancelable: true,
      composed: true,
    };
    target.dispatchEvent(new KeyboardEvent('keydown', evtInit));
  }

  function isNotebookAlreadyRunning() {
    const nodes = queryAllDeep(
      '[aria-label*="Interrupt" i], [aria-label*="中断"], colab-run-button[running], .cell.running, .cell.pending'
    );
    return nodes.some((el) => {
      if (!isElementVisible(el)) return false;
      if (el.disabled === true) return false;
      if (
        typeof el.getAttribute === 'function' &&
        el.getAttribute('aria-disabled') === 'true'
      ) {
        return false;
      }
      return true;
    });
  }

  function tryConfirmUntrustedNotebookDialog() {
    const dialogs = queryAllDeep(
      'mwc-dialog[open], paper-dialog[opened], md-dialog[open], [role="dialog"]'
    );
    const nowMs = Date.now();
    for (const dlg of dialogs) {
      if (!isElementVisible(dlg)) continue;
      const prev = untrustedDialogClicked.get(dlg);
      if (
        prev &&
        prev.generation === cycleGeneration &&
        nowMs - prev.at < VERIFY_DURATION_MS + 3000
      ) {
        continue;
      }
      const dlgText = collectTextDeep(dlg);
      if (
        /recaptcha|hcaptcha|turnstile|captcha|verify you are human|人机|without\s+gpu|disconnect|无\s*gpu|无可用\s*gpu|不使用\s*gpu|断开/i.test(
          dlgText
        )
      ) {
        continue;
      }
      if (
        !/not authored by google|不是由\s*google\s*编写|run anyway|仍然运行/i.test(
          dlgText
        )
      ) {
        continue;
      }
      const buttons = queryAllDeep(
        'button, mwc-button, md-filled-button, md-text-button, paper-button, [role="button"]',
        dlg
      ).filter((candidate) => {
        if (candidate.disabled === true) return false;
        if (typeof candidate.hasAttribute === 'function' && candidate.hasAttribute('hidden')) {
          return false;
        }
        if (typeof candidate.getAttribute === 'function') {
          if (
            candidate.getAttribute('aria-hidden') === 'true' ||
            candidate.getAttribute('aria-disabled') === 'true'
          ) {
            return false;
          }
        }
        return true;
      });
      const runAnywayBtn =
        buttons.find((candidate) =>
          /^\s*(run anyway|仍然运行)\s*$/i.test(collectTextDeep(candidate))
        ) ||
        buttons.find((candidate) => {
          const label = collectTextDeep(candidate);
          return /(run anyway|仍然运行)/i.test(label) && !/(cancel|取消|close|关闭)/i.test(label);
        });
      if (runAnywayBtn && typeof runAnywayBtn.click === 'function') {
        untrustedDialogClicked.set(dlg, { generation: cycleGeneration, at: nowMs });
        runAnywayBtn.click();
        console.log(LOG_PREFIX, 'Auto-confirmed untrusted notebook dialog.');
        showStatusToast('已自动确认「仍然运行」弹窗');
        return true;
      }
    }
    return false;
  }

  function tryClickRuntimeMenuRunAllAsync(generation, onDone) {
    const runtimeMenu = queryDeep('#runtime-menu-button');
    if (!runtimeMenu || typeof runtimeMenu.click !== 'function') {
      onDone('');
      return;
    }
    runtimeMenu.click();
    menuTimer = window.setTimeout(() => {
      menuTimer = null;
      if (generation !== cycleGeneration) return;
      const items = queryAllDeep('paper-item, md-menu-item, [role="menuitem"]');
      const runAllItem = items.find((el) => {
        const txt = collectTextDeep(el);
        return (
          /run\s*all|全部运行/i.test(txt) &&
          !/before|after|selection|focused|之前|之后|选中|当前/i.test(txt)
        );
      });
      if (runAllItem && typeof runAllItem.click === 'function') {
        runAllItem.click();
        onDone('runtime-menu');
        return;
      }
      runtimeMenu.click();
      onDone('');
    }, MENU_RENDER_DELAY_MS);
  }

  function tryClickRunAllAsync(generation, onDone) {
    const directBtn = queryDeep(
      '[command="runall"], colab-run-all, #run-all-menu-item, [aria-label*="Run all" i], [aria-label*="全部运行"]'
    );
    if (directBtn && typeof directBtn.click === 'function') {
      directBtn.click();
      onDone('direct-element');
      return;
    }

    tryClickRuntimeMenuRunAllAsync(generation, onDone);
  }

  function startAutorunCycle() {
    clearActiveTimers();
    cycleGeneration += 1;
    const generation = cycleGeneration;
    let triggered = false;
    let escalated = false;
    let editorSeenAt = 0;
    let initialToastShown = false;
    const deadline = Date.now() + MAX_WAIT_MS;

    console.log(
      LOG_PREFIX,
      'Detected colab_auto_run=1; waiting for Colab editor/runtime readiness (up to 60s)...'
    );
    if (typeof document !== 'undefined' && document.body) {
      initialToastShown = true;
      showStatusToast('已检测到自动运行标记，正在等待 Colab 就绪...');
    }

    function isEditorReady(nowMs) {
      if (!document.body) return false;

      const hasEditor = Boolean(
        queryDeep(
          'colab-run-button, colab-cell, .cell, [command="runall"], #runtime-menu-button'
        )
      );
      if (!hasEditor) return false;

      if (editorSeenAt === 0) {
        editorSeenAt = nowMs;
      }

      const connectBtn = queryDeep('colab-connect-button');
      const connectText = collectTextDeep(connectBtn).toLowerCase();
      if (
        connectText &&
        (connectText.includes('connecting') ||
          connectText.includes('initializing') ||
          connectText.includes('allocating') ||
          connectText.includes('reconnecting') ||
          connectText.includes('正在连接') ||
          connectText.includes('正在初始化') ||
          connectText.includes('分配中') ||
          connectText.includes('重新连接'))
      ) {
        return false;
      }

      const usageDisplay = queryDeep('colab-usage-display');
      const usageVisible =
        Boolean(usageDisplay) &&
        !(
          typeof usageDisplay.hasAttribute === 'function' &&
          usageDisplay.hasAttribute('hidden')
        ) &&
        !(
          typeof usageDisplay.getAttribute === 'function' &&
          usageDisplay.getAttribute('aria-hidden') === 'true'
        );
      const hasConnectedIndicator =
        usageVisible ||
        /\bram\b|\bdisk\b|磁盘|已连接|\bconnected\b|\b(t4|l4|a100|h100|g4|v5e|v6e|tpu)\b/i.test(
          connectText
        );
      if (hasConnectedIndicator) {
        return true;
      }

      return nowMs - editorSeenAt >= CONNECT_GRACE_MS;
    }

    function triggerEscalateOnce(firstMethod) {
      if (generation !== cycleGeneration || escalated) return;
      escalated = true;
      if (firstMethod === 'direct-element') {
        tryClickRuntimeMenuRunAllAsync(generation, (fallbackMethod) => {
          if (generation !== cycleGeneration) return;
          if (fallbackMethod) {
            console.log(LOG_PREFIX, `Escalated Run All attempt via ${fallbackMethod}.`);
            showStatusToast('未检测到执行，已通过 Runtime 菜单重试全部运行');
            return;
          }
          dispatchCtrlF9();
          console.log(LOG_PREFIX, 'Escalated Run All attempt via focused Ctrl+F9.');
          showStatusToast('未检测到执行，已聚焦并尝试 Ctrl+F9 重试');
        });
        return;
      }
      if (firstMethod === 'ctrl-f9') {
        tryClickRunAllAsync(generation, (fallbackMethod) => {
          if (generation !== cycleGeneration) return;
          if (fallbackMethod) {
            console.log(LOG_PREFIX, `Escalated Run All attempt via ${fallbackMethod}.`);
            showStatusToast('未检测到执行，已通过界面按钮重试全部运行');
            return;
          }
          dispatchCtrlF9();
          console.log(LOG_PREFIX, 'Escalated Run All attempt via focused Ctrl+F9.');
          showStatusToast('未检测到执行，已聚焦并尝试 Ctrl+F9 重试');
        });
        return;
      }
      dispatchCtrlF9();
      console.log(LOG_PREFIX, 'Escalated Run All attempt via focused Ctrl+F9.');
      showStatusToast('未检测到执行，已聚焦并尝试 Ctrl+F9 重试');
    }

    function startVerificationLoop(firstMethod) {
      if (generation !== cycleGeneration) return;
      if (verifyTimer !== null) {
        window.clearInterval(verifyTimer);
        verifyTimer = null;
      }
      const verifyStart = Date.now();
      const verifyDeadline = verifyStart + VERIFY_DURATION_MS;
      let escalateAt = verifyStart + ESCALATE_AFTER_MS;

      if (tryConfirmUntrustedNotebookDialog()) {
        escalateAt = Math.max(escalateAt, Date.now() + 2500);
      }

      verifyTimer = window.setInterval(() => {
        if (generation !== cycleGeneration) {
          if (verifyTimer !== null) {
            window.clearInterval(verifyTimer);
            verifyTimer = null;
          }
          return;
        }
        if (hasCaptchaChallenge()) {
          return;
        }
        const nowMs = Date.now();
        if (tryConfirmUntrustedNotebookDialog()) {
          escalateAt = Math.max(escalateAt, nowMs + 2500);
        }
        if (isNotebookAlreadyRunning()) {
          window.clearInterval(verifyTimer);
          verifyTimer = null;
          console.log(LOG_PREFIX, 'Verified notebook execution started.');
          showStatusToast('已确认笔记开始全部运行');
          return;
        }
        if (!escalated && nowMs >= escalateAt && nowMs < verifyDeadline) {
          triggerEscalateOnce(firstMethod);
        }
        if (nowMs >= verifyDeadline) {
          window.clearInterval(verifyTimer);
          verifyTimer = null;
          console.log(LOG_PREFIX, 'Verification window completed.');
        }
      }, POLL_INTERVAL_MS);
    }

    function triggerOnce() {
      if (triggered || generation !== cycleGeneration) return;
      if (isNotebookAlreadyRunning()) {
        triggered = true;
        clearActiveTimers();
        console.log(LOG_PREFIX, 'Notebook is already running; skipping Run All.');
        showStatusToast('检测到笔记已在运行，已跳过自动全部运行');
        return;
      }
      triggered = true;
      tryClickRunAllAsync(generation, (method) => {
        if (generation !== cycleGeneration) return;
        if (method) {
          console.log(LOG_PREFIX, `Triggered Run All via ${method}.`);
          showStatusToast('已触发全部运行，正在核验状态...');
          startVerificationLoop(method);
          return;
        }
        dispatchCtrlF9();
        console.log(LOG_PREFIX, 'Triggered Run All via Ctrl+F9 keyboard shortcut.');
        showStatusToast('已发送 Ctrl+F9 全部运行快捷键，正在核验状态...');
        startVerificationLoop('ctrl-f9');
      });
    }

    pollTimer = window.setInterval(() => {
      if (triggered || generation !== cycleGeneration) {
        clearActiveTimers();
        return;
      }
      if (!initialToastShown && typeof document !== 'undefined' && document.body) {
        initialToastShown = true;
        showStatusToast('已检测到自动运行标记，正在等待 Colab 就绪...');
      }
      if (hasCaptchaChallenge()) {
        if (!captchaWarned) {
          captchaWarned = true;
          console.warn(
            LOG_PREFIX,
            'CAPTCHA or human verification detected; pausing autorun trigger for manual completion.'
          );
          showStatusToast('检测到人机验证，请手动完成后继续');
        }
        return;
      }
      captchaWarned = false;

      const nowMs = Date.now();
      if (isEditorReady(nowMs)) {
        window.clearInterval(pollTimer);
        pollTimer = null;
        if (isNotebookAlreadyRunning()) {
          triggered = true;
          console.log(LOG_PREFIX, 'Notebook is already running; skipping Run All.');
          showStatusToast('检测到笔记已在运行，已跳过自动全部运行');
          return;
        }
        settleTimer = window.setTimeout(() => {
          settleTimer = null;
          triggerOnce();
        }, 800);
        return;
      }
      if (nowMs >= deadline) {
        window.clearInterval(pollTimer);
        pollTimer = null;
        if (isNotebookAlreadyRunning()) {
          triggered = true;
          console.log(LOG_PREFIX, 'Notebook is already running at 60s deadline; skipping Run All.');
          showStatusToast('检测到笔记已在运行，已跳过自动全部运行');
          return;
        }
        console.warn(
          LOG_PREFIX,
          'Timed out waiting 60s for Colab UI; attempting Ctrl+F9 fallback once.'
        );
        triggerOnce();
      }
    }, POLL_INTERVAL_MS);
  }

  function hasCaptchaChallenge() {
    const captchaNodes = queryAllDeep(
      'iframe[src*="recaptcha" i], iframe[src*="hcaptcha" i], iframe[src*="turnstile" i], .g-recaptcha, [aria-label*="captcha" i], [id*="recaptcha" i]'
    );
    if (captchaNodes.some((el) => isElementVisible(el))) {
      return true;
    }
    const dialogs = queryAllDeep(
      'mwc-dialog[open], paper-dialog, md-dialog[open], [role="dialog"]'
    );
    return dialogs.some((dlg) => {
      if (!isElementVisible(dlg)) return false;
      const txt = collectTextDeep(dlg);
      return /recaptcha|hcaptcha|turnstile|verify you are human|人机身份验证|进行人机验证/i.test(txt);
    });
  }

  function runKeepAliveTick() {
    if (!document.body) return;

    if (hasCaptchaChallenge()) {
      if (!captchaWarned) {
        captchaWarned = true;
        console.warn(
          LOG_PREFIX,
          'CAPTCHA or human verification detected; pausing keep-alive actions for manual completion.'
        );
      }
      return;
    }
    captchaWarned = false;

    const activityTarget = queryDeep('#top-toolbar') || document.body;
    if (activityTarget && typeof activityTarget.dispatchEvent === 'function') {
      try {
        activityTarget.dispatchEvent(
          new MouseEvent('mousemove', {
            bubbles: true,
            cancelable: false,
            clientX: 12,
            clientY: 12,
          })
        );
        if (typeof PointerEvent === 'function') {
          activityTarget.dispatchEvent(
            new PointerEvent('pointermove', {
              bubbles: true,
              cancelable: false,
              clientX: 12,
              clientY: 12,
            })
          );
        }
      } catch (_err) {
        // Ignore transient synthetic mouse event failures.
      }
    }

    const dialogs = queryAllDeep(
      'mwc-dialog[open], paper-dialog[opened], paper-dialog:not([aria-hidden="true"]), md-dialog[open], [role="dialog"]'
    );
    for (const dlg of dialogs) {
      if (!isElementVisible(dlg)) continue;
      const dlgText = collectTextDeep(dlg);
      if (/recaptcha|hcaptcha|turnstile|captcha|verify you are human|人机/i.test(dlgText)) {
        continue;
      }
      if (!/still there|inactivity|长时间未操作|仍然在线|还在吗/i.test(dlgText)) {
        continue;
      }
      const btn = queryAllDeep(
        'button, mwc-button, md-filled-button, md-text-button, paper-button, [role="button"]',
        dlg
      ).find((candidate) => {
        const label = collectTextDeep(candidate);
        return /^(ok|yes|continue|keep|确定|继续|仍在|确认)$/i.test(label);
      });
      if (btn && typeof btn.click === 'function') {
        btn.click();
        console.log(LOG_PREFIX, 'Handled Colab inactivity keep-alive prompt.');
        break;
      }
    }

    const connectBtn = queryDeep('colab-connect-button');
    if (connectBtn) {
      const connectText = collectTextDeep(connectBtn);
      const nowMs = Date.now();
      if (
        /^\s*(reconnect|重新连接)\s*$/i.test(connectText) &&
        nowMs - lastReconnectAt >= RECONNECT_COOLDOWN_MS
      ) {
        lastReconnectAt = nowMs;
        const clickTarget = queryDeep('button, #connect, mwc-button', connectBtn) || connectBtn;
        if (clickTarget && typeof clickTarget.click === 'function') {
          clickTarget.click();
          console.log(LOG_PREFIX, 'Clicked Colab Reconnect button during keep-alive check.');
        }
      }
    }
  }

  function startBrowserKeepAlive() {
    if (keepAliveStarted) return;
    keepAliveStarted = true;

    function scheduleNext() {
      if (!keepAliveStarted) return;
      const span = KEEP_ALIVE_MAX_MS - KEEP_ALIVE_MIN_MS;
      const delay = KEEP_ALIVE_MIN_MS + Math.floor(Math.random() * (span + 1));
      keepAliveTimer = window.setTimeout(() => {
        keepAliveTimer = null;
        if (!keepAliveStarted) return;
        try {
          runKeepAliveTick();
        } catch (err) {
          console.warn(LOG_PREFIX, 'Keep-alive tick error:', err);
        }
        scheduleNext();
      }, delay);
    }

    window.__colabAutoKeepAliveStop = function () {
      keepAliveStarted = false;
      if (keepAliveTimer !== null) {
        window.clearTimeout(keepAliveTimer);
        keepAliveTimer = null;
      }
      console.log(LOG_PREFIX, 'Stopped browser keep-alive.');
    };

    scheduleNext();
  }

  function handleCurrentHash() {
    if (!hasAutorunFlag(window.location.hash)) {
      return;
    }
    stripAutorunFlagFromUrl();
    startAutorunCycle();
  }

  window.__colabAutoRunNow = startAutorunCycle;
  window.addEventListener('hashchange', handleCurrentHash);
  handleCurrentHash();
  startBrowserKeepAlive();
})();
