/* 시간 분할 표시 (Temporal) + 가짜 문제 프레임 (Ghost)
 *
 * 시간 분할: 글자를 점 마스크로 만들고 무작위 점 프레임 A·B 를 번갈아 그린다.
 *   배경 점은 두 프레임이 같고, 글자 자리 점만 B 에서 뒤집는다.
 *   눈은 두 프레임을 합쳐 "점 무늬 위의 회색 글자"로 읽고, 사진 한 장(한 프레임)에는 점 무늬만 남는다.
 *   주사율이 낮으면(50Hz 미만) 깜박임이 보여 그냥 글자로 바꾼다.
 *
 * 가짜 문제: 문항 위에 다른 문제를 덮은 층을 두고 0.4~1초마다 한 프레임만 보였다 감춘다.
 *   그 순간 찍힌 사진에는 가짜 문제가 담긴다.
 */
window.Temporal = (() => {
  const DARK = [58, 66, 82], LIGHT = [224, 228, 235];
  const REFRESH_FRAMES = 45;          // 이만큼마다 점 무늬를 새로 뽑는다 (60Hz 에서 약 0.75초)
  const items = [];
  let phase = 0, frame = 0, mode = "live", hz = 60, plainMode = false, started = false;
  const ghosts = new Set();
  let ghostTimer = null, ghostPerSec = 4;   // 1초에 번쩍이는 횟수 (시험 설정 ghost_per_sec)
  let ghostCycle = 0;                       // 0 = 무작위로 가끔 번쩍 / N = N프레임마다 가짜 1프레임 (3 이면 진짜 2 : 가짜 1)

  // ---------------------------------------------------------------- 점 프레임 만들기
  function makeMask(it) {
    const { w, h, cell } = it;
    const oc = document.createElement("canvas"); oc.width = w; oc.height = h;
    const c = oc.getContext("2d");
    c.font = it.font; c.textBaseline = "middle"; c.fillStyle = "#000";
    c.fillText(it.text, it.pad, h / 2 + it.dpr);
    const d = c.getImageData(0, 0, w, h).data;
    it.cols = Math.ceil(w / cell); it.rows = Math.ceil(h / cell);
    it.mask = new Uint8Array(it.cols * it.rows);
    for (let cy = 0; cy < it.rows; cy++) for (let cx = 0; cx < it.cols; cx++) {
      let s = 0, k = 0;
      for (let y = cy * cell; y < Math.min(h, cy * cell + cell); y++)
        for (let x = cx * cell; x < Math.min(w, cx * cell + cell); x++) { s += d[(y * w + x) * 4 + 3]; k++; }
      it.mask[cy * it.cols + cx] = s / k > 80 ? 1 : 0;
    }
  }
  function makeFrames(it) {
    const { w, h, cell, cols, rows, mask } = it;
    const A = it.ctx.createImageData(w, h), B = it.ctx.createImageData(w, h);
    for (let cy = 0; cy < rows; cy++) for (let cx = 0; cx < cols; cx++) {
      const r = Math.random() < 0.5, m = mask[cy * cols + cx];
      const ca = r ? DARK : LIGHT, cb = (m ? !r : r) ? DARK : LIGHT;
      for (let y = cy * cell; y < Math.min(h, cy * cell + cell); y++)
        for (let x = cx * cell; x < Math.min(w, cx * cell + cell); x++) {
          const i = (y * w + x) * 4;
          A.data[i] = ca[0]; A.data[i + 1] = ca[1]; A.data[i + 2] = ca[2]; A.data[i + 3] = 255;
          B.data[i] = cb[0]; B.data[i + 1] = cb[1]; B.data[i + 2] = cb[2]; B.data[i + 3] = 255;
        }
    }
    it.frames = [A, B];
  }

  // ---------------------------------------------------------------- 붙이기
  function mount(root) {
    root.querySelectorAll("span.tt").forEach(sp => {
      const text = sp.dataset.t;
      if (plainMode) { sp.replaceWith(document.createTextNode(text)); return; }
      const cs = getComputedStyle(sp.parentElement);
      const dpr = window.devicePixelRatio || 1;
      // 글자 획이 점 3칸 이상이어야 눈으로 읽힌다 (본문 17px → 약 34px, 점 2px 에서 시험해 고른 값)
      const size = Math.max(30, parseFloat(cs.fontSize) * 1.9);
      const font = `800 ${size * dpr}px ${cs.fontFamily}`;
      const c = document.createElement("canvas"), ctx = c.getContext("2d");
      ctx.font = font;
      const pad = Math.round(3 * dpr);
      const w = Math.ceil(ctx.measureText(text).width + pad * 2), h = Math.ceil(size * 1.3 * dpr);
      c.width = w; c.height = h;
      c.style.cssText = `width:${w / dpr}px;height:${h / dpr}px;vertical-align:middle;margin:0 1px;border-radius:3px`;
      c.className = "tt-canvas"; c.setAttribute("aria-hidden", "true");
      const it = { c, ctx, text, font, w, h, pad, dpr, cell: Math.max(2, Math.round(2 * dpr)) };
      makeMask(it); makeFrames(it);
      ctx.putImageData(it.frames[0], 0, 0);
      sp.replaceWith(c);
      items.push(it);
    });
    root.querySelectorAll(".ghost").forEach(g => ghosts.add(g));
    start();
  }

  function loop() {
    frame++;
    for (let i = items.length - 1; i >= 0; i--) if (!items[i].c.isConnected) items.splice(i, 1);
    if (mode === "live") {
      phase ^= 1;
      for (const it of items) it.ctx.putImageData(it.frames[phase], 0, 0);
      if (phase === 1 && frame % REFRESH_FRAMES < 2) for (const it of items) makeFrames(it);
      // 고정 비율: N프레임마다 한 프레임만 가짜 문제
      if (ghostCycle && ghosts.size) {
        const on = frame % ghostCycle === 0;
        ghosts.forEach(g => { if (!g.isConnected) ghosts.delete(g); else g.classList.toggle("on", on); });
      }
    }
    requestAnimationFrame(loop);
  }

  // 주사율 재기. 예전엔 50Hz 미만이면 그냥 글자로 바꿨지만, 절전 모드·노트북에서 자꾸 풀려 버려
  // 이제는 항상 점 무늬(시간 분할)를 유지한다. 글자로 바꾸고 싶으면 localStorage temporal_plain=1
  function measure() {
    let n = 0, t0 = 0;
    const f = (t) => {
      if (!t0) t0 = t;
      if (++n < 40) return requestAnimationFrame(f);
      hz = 1000 * (n - 1) / (t - t0);
      if (hz < 50 && localStorage.getItem("temporal_plain")) toPlain();
    };
    requestAnimationFrame(f);
  }
  function toPlain() {
    plainMode = true;
    for (const it of items) it.c.replaceWith(document.createTextNode(it.text));
    items.length = 0;
  }

  // 가짜 문제: 평균 1/ghostPerSec 초마다(±50% 무작위) 한 프레임만 보인다 (보이게 한 다음 프레임에 감춤)
  function scheduleGhost() {
    const mean = 1000 / ghostPerSec;
    clearTimeout(ghostTimer);
    ghostTimer = setTimeout(() => {
      for (const g of [...ghosts]) if (!g.isConnected) ghosts.delete(g);
      if (mode === "live" && ghosts.size && !ghostCycle) {
        requestAnimationFrame(() => {
          ghosts.forEach(g => g.classList.add("on"));
          requestAnimationFrame(() => { if (mode === "live") ghosts.forEach(g => g.classList.remove("on")); });
        });
      }
      scheduleGhost();
    }, mean * (0.5 + Math.random()));
  }
  function setGhostRate(n, cycle) {
    ghostPerSec = Math.max(1, Math.min(10, +n || 4));
    ghostCycle = +cycle >= 2 ? Math.min(60, Math.round(+cycle)) : 0;
  }

  function start() {
    if (started) return;
    started = true;
    measure();
    requestAnimationFrame(loop);
    scheduleGhost();
  }

  // ---------------------------------------------------------------- 시연용
  // camera: 사진 한 장(프레임 A 하나)에 남는 것 / ghost: 가짜 문제가 번쩍인 순간 / eye: 두 프레임 평균(사람 눈) / live
  function show(m) {
    mode = m;
    ghosts.forEach(g => g.classList.toggle("on", m === "ghost"));
    for (const it of items) {
      if (m === "camera" || m === "ghost") it.ctx.putImageData(it.frames[0], 0, 0);
      if (m === "eye") {
        const [A, B] = it.frames, E = it.ctx.createImageData(it.w, it.h);
        for (let i = 0; i < A.data.length; i++) E.data[i] = (A.data[i] + B.data[i]) >> 1;
        it.ctx.putImageData(E, 0, 0);
      }
    }
  }

  return { mount, show, setGhostRate, get hz() { return hz; }, get plain() { return plainMode; } };
})();
