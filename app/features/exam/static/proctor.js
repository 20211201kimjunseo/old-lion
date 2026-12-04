// 부정행위 감지: 탭 이탈, 창 벗어남, 전체화면 해제, 복사·붙여넣기, 캡처·인쇄 키, 개발자 도구 키
// 감지하면 서버에 기록하고, 화면을 가리고 경고를 띄운다. 위반이 쌓이면 서버가 자동 제출한다.
window.Proctor = (function () {
  let opts, lastSent = {}, guardEl, onSubmitted = () => {}, onCount = () => {}, active = false;

  async function send(kind, detail) {
    // 같은 종류를 2초 안에 여러 번 보내지 않는다 (blur + visibilitychange 가 같이 오는 경우)
    const now = Date.now();
    if (lastSent[kind] && now - lastSent[kind] < 2000) return;
    lastSent[kind] = now;
    try {
      const res = await api("/exam/api/event", { kind, detail: detail || "" });
      onCount(res.violations, res.limit);
      if (res.submitted) onSubmitted("violation");
    } catch (e) { console.warn(e); }
  }

  function showGuard(title, message, needFullscreen) {
    guardEl.querySelector("h3").textContent = title;
    guardEl.querySelector("p").textContent = message;
    guardEl.querySelector("button").style.display = needFullscreen ? "" : "none";
    guardEl.classList.add("show");
    document.body.classList.add("guarded");
  }

  function hideGuard() {
    guardEl.classList.remove("show");
    document.body.classList.remove("guarded");
  }

  function inFullscreen() { return !!(document.fullscreenElement || document.webkitFullscreenElement); }

  function requestFullscreen() {
    const el = document.documentElement;
    const fn = el.requestFullscreen || el.webkitRequestFullscreen;
    if (!fn) return Promise.resolve();
    // 브라우저가 응답을 안 주는 경우(일부 모바일·임베드 화면)에도 시험이 멈추지 않게 1.5초 뒤 넘어간다
    const timeout = new Promise(r => setTimeout(r, 1500));
    return Promise.race([Promise.resolve(fn.call(el)).catch(() => {}), timeout]);
  }

  function bind() {
    document.addEventListener("visibilitychange", () => {
      if (!active) return;
      if (document.hidden) send("tab_hidden");
      else showGuard("시험 화면을 벗어났습니다", "다른 탭이나 앱으로 이동한 기록이 남았습니다. 계속하려면 시험에 집중해 주세요.", opts.requireFullscreen && !inFullscreen());
    });
    window.addEventListener("blur", () => {
      if (!active) return;
      document.body.classList.add("guarded");
      setTimeout(() => { if (!document.hasFocus()) send("window_blur"); }, 600);
    });
    window.addEventListener("focus", () => {
      if (!active) return;
      if (!guardEl.classList.contains("show")) document.body.classList.remove("guarded");
    });
    const fsEvent = document.onfullscreenchange !== undefined ? "fullscreenchange" : "webkitfullscreenchange";
    document.addEventListener(fsEvent, () => {
      if (!active || !opts.requireFullscreen) return;
      if (!inFullscreen()) {
        send("fullscreen_exit");
        showGuard("전체화면이 해제되었습니다", "시험은 전체화면에서만 볼 수 있습니다. 아래 버튼을 눌러 돌아가세요.", true);
      } else hideGuard();
    });

    if (opts.blockCopy) {
      ["copy", "cut", "paste"].forEach(type => document.addEventListener(type, (e) => {
        if (!active) return;
        // 자기 답안 칸 안에서의 붙여넣기도 막는다 (AI 답을 붙여넣는 것 방지)
        e.preventDefault();
        send(type);
        toast(`${{ copy: "복사", cut: "잘라내기", paste: "붙여넣기" }[type]}는 시험 중 사용할 수 없습니다`, "bad");
      }));
      document.addEventListener("contextmenu", (e) => { if (active) { e.preventDefault(); send("context_menu"); } });
      document.addEventListener("selectstart", (e) => {
        if (active && !e.target.closest("textarea, input")) e.preventDefault();
      });
      window.addEventListener("beforeprint", () => { if (active) send("print_attempt", "인쇄"); });
    }

    document.addEventListener("keydown", (e) => {
      if (!active) return;
      const k = e.key.toLowerCase(), mod = e.ctrlKey || e.metaKey;
      if (k === "printscreen") { send("print_attempt", "PrintScreen"); flashScreen(); }
      if (mod && e.shiftKey && (k === "s" || k === "3" || k === "4" || k === "5")) { send("print_attempt", "캡처 단축키"); flashScreen(); }
      if (mod && k === "p") { e.preventDefault(); send("print_attempt", "Ctrl+P"); }
      if (k === "f12" || (mod && e.shiftKey && (k === "i" || k === "j" || k === "c"))) { e.preventDefault(); send("devtools_key", e.key); }
    });

    // 화면 크기가 갑자기 크게 줄면 (화면 분할·공유 의심)
    let lastW = window.innerWidth;
    window.addEventListener("resize", () => {
      if (!active) return;
      const w = window.innerWidth;
      if (w < lastW * 0.7) send("screen_change", `${lastW}px → ${w}px`);
      lastW = w;
    });

    guardEl.querySelector("button").addEventListener("click", () => requestFullscreen().then(() => { if (inFullscreen()) hideGuard(); }));
    guardEl.querySelector(".resume").addEventListener("click", () => {
      if (opts.requireFullscreen && !inFullscreen()) return requestFullscreen().then(hideGuard);
      hideGuard();
    });
  }

  // 캡처 키를 누르면 잠깐 화면을 하얗게 덮어 캡처 결과를 망친다
  function flashScreen() {
    document.body.classList.add("capture-block");
    setTimeout(() => document.body.classList.remove("capture-block"), 1500);
  }

  return {
    init(options) {
      opts = options;
      onSubmitted = options.onSubmitted || onSubmitted;
      onCount = options.onCount || onCount;
      guardEl = document.getElementById("guard");
      bind();
    },
    activate() { active = true; },
    deactivate() { active = false; },
    requestFullscreen,
    inFullscreen,
    send,
  };
})();
