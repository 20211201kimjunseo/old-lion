// old-lion 공용 스크립트: 토스트, fetch 도우미, 탭, 확인창
(function () {
  function box() {
    let el = document.getElementById("toast-box");
    if (!el) {
      el = document.createElement("div");
      el.id = "toast-box";
      document.body.appendChild(el);
    }
    return el;
  }

  window.toast = function (message, kind, ms) {
    const t = document.createElement("div");
    t.className = "toast " + (kind || "");
    t.textContent = message;
    box().appendChild(t);
    setTimeout(() => t.remove(), ms || 3200);
  };

  // JSON 요청. 실패하면 Error 를 던진다.
  window.api = async function (url, data, method) {
    const opts = { method: method || (data === undefined ? "GET" : "POST"), headers: {} };
    if (data !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(data);
    }
    const res = await fetch(url, opts);
    let body = null;
    try { body = await res.json(); } catch (_) { /* 본문 없음 */ }
    if (!res.ok) {
      const msg = (body && (body.detail || body.error)) || res.statusText;
      throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
    }
    return body;
  };

  // <div class="tabs" data-tabs> <button data-tab="a"> ... <div class="tab-panel" data-panel="a">
  function initTabs() {
    document.querySelectorAll("[data-tabs]").forEach((tabs) => {
      const buttons = tabs.querySelectorAll("[data-tab]");
      const scope = tabs.parentElement;
      const activate = (name) => {
        buttons.forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
        scope.querySelectorAll("[data-panel]").forEach((p) => p.classList.toggle("active", p.dataset.panel === name));
        if (history.replaceState) history.replaceState(null, "", "#" + name);
      };
      buttons.forEach((b) => b.addEventListener("click", (e) => { e.preventDefault(); activate(b.dataset.tab); }));
      const fromHash = location.hash.slice(1);
      const first = [...buttons].find((b) => b.dataset.tab === fromHash) || buttons[0];
      if (first) activate(first.dataset.tab);
    });
  }

  // <form data-confirm="정말 삭제할까요?">
  function initConfirm() {
    document.addEventListener("submit", (e) => {
      const msg = e.target.dataset && e.target.dataset.confirm;
      if (msg && !confirm(msg)) e.preventDefault();
    });
    document.addEventListener("click", (e) => {
      const el = e.target.closest("[data-confirm]");
      if (el && el.tagName === "A" && !confirm(el.dataset.confirm)) e.preventDefault();
    });
  }

  // <button data-copy="텍스트">
  function initCopy() {
    document.addEventListener("click", async (e) => {
      const el = e.target.closest("[data-copy]");
      if (!el) return;
      try {
        await navigator.clipboard.writeText(el.dataset.copy);
        toast("복사했습니다", "ok");
      } catch (_) {
        toast("복사 실패", "bad");
      }
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    initTabs();
    initConfirm();
    initCopy();
  });
})();
