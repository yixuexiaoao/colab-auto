// ==UserScript==
// @name         Colab Auto Run All Cells & Keep-Alive
// @namespace    https://github.com/colab-auto/autorun
// @version      1.2.0
// @description  Detect #colab_auto_run=1 in Google Colab URLs, clear it, wait up to 60s, run all cells once, and maintain CAPTCHA-safe keep-alive.
// @match        https://colab.research.google.com/*
// @match        https://colab.sandbox.google.com/*
// @run-at       document-start
// @grant        none
// ==/UserScript==

(function () {
  'use strict';

  const HASH_KEY = 'colab_auto_run';
  const MAX_WAIT_MS = 60000;
  const CONNECT_GRACE_MS = 6000;
  const POLL_INTERVAL_MS = 500;
  const MENU_RENDER_DELAY_MS = 220;
  const KEEP_ALIVE_MIN_MS = 55000;
  const KEEP_ALIVE_MAX_MS = 70000;
  const RECONNECT_COOLDOWN_MS = 120000;
  const LOG_PREFIX = '[colab-auto]';

  let pollTimer = null;
  let settleTimer = null;
  let menuTimer = null;
  let keepAliveTimer = null;
  let keepAliveStarted = false;
  let captchaWarned = false;
  let lastReconnectAt = 0;
  let cycleGeneration = 0;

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
    const seen = new Set();
    const stack = [startNode];

    while (stack.length > 0) {
      const node = stack.pop();
      if (!node || seen.has(node)) continue;
      seen.add(node);

      if (typeof node.querySelectorAll === 'function') {
        try {
          const matches = node.querySelectorAll(selector);
          for (const el of matches) {
            if (!results.includes(el)) {
              results.push(el);
            }
          }
        } catch (_err) {
          // Ignore unsupported selector syntax on transient nodes.
        }
      }

      if (node.shadowRoot && !seen.has(node.shadowRoot)) {
        stack.push(node.shadowRoot);
      }

      const children = node.children || (node.childNodes ? Array.from(node.childNodes) : []);
      for (let i = children.length - 1; i >= 0; i--) {
        const child = children[i];
        if (child && child.nodeType === 1 && !seen.has(child)) {
          stack.push(child);
        }
      }
    }
    return results;
  }

  function queryDeep(selector, root) {
    const all = queryAllDeep(selector, root);
    return all.length > 0 ? all[0] : null;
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
    if (typeof el.hasAttribute === 'function' && (el.hasAttribute('open') || el.hasAttribute('opened'))) {
      return true;
    }
    if ((el.offsetWidth || 0) > 0 || (el.offsetHeight || 0) > 0) {
      return true;
    }
    if (typeof el.getClientRects === 'function') {
      return el.getClientRects().length > 0;
    }
    return false;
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
  }

  function dispatchCtrlF9() {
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

  function tryClickRunAllAsync(generation, onDone) {
    const directBtn = queryDeep(
      '[command="runall"], colab-run-all, #run-all-menu-item, [aria-label*="Run all" i], [aria-label*="全部运行"]'
    );
    if (directBtn && typeof directBtn.click === 'function') {
      directBtn.click();
      onDone('direct-element');
      return;
    }

    const runtimeMenu = queryDeep('#runtime-menu-button');
    if (runtimeMenu && typeof runtimeMenu.click === 'function') {
      runtimeMenu.click();
      menuTimer = window.setTimeout(() => {
        menuTimer = null;
        if (generation !== cycleGeneration) return;
        const items = queryAllDeep('paper-item, md-menu-item, [role="menuitem"]');
        const runAllItem = items.find((el) => {
          const txt = collectTextDeep(el);
          return /run\s*all|全部运行/i.test(txt);
        });
        if (runAllItem && typeof runAllItem.click === 'function') {
          runAllItem.click();
          onDone('runtime-menu');
          return;
        }
        runtimeMenu.click();
        onDone('');
      }, MENU_RENDER_DELAY_MS);
      return;
    }

    onDone('');
  }

  function startAutorunCycle() {
    clearActiveTimers();
    cycleGeneration += 1;
    const generation = cycleGeneration;
    let triggered = false;
    let editorSeenAt = 0;
    const deadline = Date.now() + MAX_WAIT_MS;

    console.log(
      LOG_PREFIX,
      'Detected colab_auto_run=1; waiting for Colab editor/runtime readiness (up to 60s)...'
    );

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
      const hasConnectedIndicator =
        Boolean(usageDisplay) ||
        /\bram\b|\bdisk\b|磁盘|已连接|\bconnected\b/i.test(connectText);
      if (hasConnectedIndicator) {
        return true;
      }

      return nowMs - editorSeenAt >= CONNECT_GRACE_MS;
    }

    function triggerOnce() {
      if (triggered || generation !== cycleGeneration) return;
      triggered = true;
      tryClickRunAllAsync(generation, (method) => {
        if (generation !== cycleGeneration) return;
        if (method) {
          console.log(LOG_PREFIX, `Triggered Run All via ${method}.`);
          return;
        }
        dispatchCtrlF9();
        console.log(LOG_PREFIX, 'Triggered Run All via Ctrl+F9 keyboard shortcut.');
      });
    }

    pollTimer = window.setInterval(() => {
      if (triggered || generation !== cycleGeneration) {
        clearActiveTimers();
        return;
      }
      const nowMs = Date.now();
      if (isEditorReady(nowMs)) {
        window.clearInterval(pollTimer);
        pollTimer = null;
        settleTimer = window.setTimeout(() => {
          settleTimer = null;
          triggerOnce();
        }, 800);
        return;
      }
      if (nowMs >= deadline) {
        window.clearInterval(pollTimer);
        pollTimer = null;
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

  window.addEventListener('hashchange', handleCurrentHash);
  handleCurrentHash();
  startBrowserKeepAlive();
})();
