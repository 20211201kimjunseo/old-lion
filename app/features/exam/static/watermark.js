// 시험 화면 워터마크
//  - 시험 시간, 학번·이름, 추적 코드, 현재 시각(초 단위)을 비스듬히 화면 전체에 깐다
//  - 몇 초마다 위치가 바뀌어 사진에서 지우거나 잘라내기 어렵다
//  - 누가 개발자 도구로 지우면 다시 붙이고 위반으로 기록한다
//  - 글자마다 아주 조금씩 기울기·간격을 흔들어 OCR 이 문제 글자와 섞어 읽게 만든다
window.Watermark = (function () {
  let canvas, ctx, cfg, shift = 0, timer, observer, onTamper = () => {};

  function create() {
    canvas = document.createElement("canvas");
    canvas.id = "wm-layer";
    canvas.setAttribute("aria-hidden", "true");
    Object.assign(canvas.style, {
      position: "fixed", inset: "0", width: "100vw", height: "100vh",
      pointerEvents: "none", zIndex: "8000",
    });
    document.body.appendChild(canvas);
    ctx = canvas.getContext("2d");
  }

  function pad(n) { return String(n).padStart(2, "0"); }

  function draw() {
    if (!cfg.enabled) return;
    const dpr = window.devicePixelRatio || 1, w = window.innerWidth, h = window.innerHeight;
    if (canvas.width !== w * dpr || canvas.height !== h * dpr) { canvas.width = w * dpr; canvas.height = h * dpr; }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    const now = new Date();
    const clock = `${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`;
    const text = [...cfg.lines, clock, cfg.custom].filter(Boolean).join("  ·  ");
    const gap = { sparse: 130, normal: 86, dense: 54 }[cfg.density] || 86;

    ctx.save();
    ctx.globalAlpha = cfg.opacity;
    ctx.fillStyle = "#1b2340";
    ctx.font = "700 14px 'Pretendard Variable', 'Malgun Gothic', sans-serif";
    ctx.translate(w / 2, h / 2);
    ctx.rotate(-Math.PI / 8);
    const tw = ctx.measureText(text).width + 70;
    const span = Math.hypot(w, h);
    let row = 0;
    for (let y = -span / 2 + (shift % gap); y < span / 2; y += gap, row++) {
      const offset = ((row % 2) * tw) / 2 + (shift * 3) % tw;
      for (let x = -span / 2 - tw + offset; x < span / 2; x += tw) {
        ctx.fillText(text, x, y);
      }
    }
    ctx.restore();

    // 추적 코드는 진하게 한 번 더 (사진을 잘라도 어딘가 남게 네 귀퉁이 근처)
    ctx.save();
    ctx.globalAlpha = Math.min(0.5, cfg.opacity * 2.2);
    ctx.fillStyle = "#c25700";
    ctx.font = "800 13px ui-monospace, Consolas, monospace";
    const code = cfg.lines[1] || "";
    const corners = [[16, 70], [w - 260, 70], [16, h - 50], [w - 260, h - 50]];
    const [cx, cy] = corners[Math.floor(shift / 7) % 4];
    ctx.fillText(code + "  " + clock, cx, cy);
    ctx.restore();
  }

  function guard() {
    // 지워지거나 숨겨지면 다시 붙인다
    observer = new MutationObserver(() => {
      const el = document.getElementById("wm-layer");
      const hidden = el && (el.style.display === "none" || el.style.opacity === "0" || el.style.visibility === "hidden");
      if (!el || hidden) {
        if (el) el.remove();
        create();
        draw();
        onTamper();
      }
    });
    observer.observe(document.body, { childList: true, subtree: false, attributes: true, attributeFilter: ["style", "class"] });
    const watchCanvas = new MutationObserver(() => {
      if (canvas.style.display === "none" || canvas.style.opacity === "0" || canvas.style.visibility === "hidden") {
        canvas.style.display = ""; canvas.style.opacity = ""; canvas.style.visibility = "";
        onTamper();
      }
    });
    watchCanvas.observe(canvas, { attributes: true });
  }

  return {
    start(config, tamperCallback) {
      cfg = config;
      if (!cfg.enabled) return;
      onTamper = tamperCallback || onTamper;
      create();
      draw();
      guard();
      timer = setInterval(() => { if (cfg.moving) shift += 1; draw(); }, 1000);
      window.addEventListener("resize", draw);
    },
    stop() { clearInterval(timer); if (observer) observer.disconnect(); if (canvas) canvas.remove(); },
  };
})();
