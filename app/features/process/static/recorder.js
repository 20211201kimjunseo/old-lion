// 답안 작성 과정 기록기 (학생 화면)
//  - 글로 쓰는 칸(.txt)의 입력을 '언제, 어디에, 몇 글자를 넣고 지웠는지' 조각으로 모은다
//  - 몇 초마다 서버에 저장하고, 페이지를 떠날 때도 sendBeacon 으로 한 번 더 보낸다
//  - 글자 내용은 이미 답안으로 저장되는 것과 같다. 키 입력 하나하나(키로거)가 아니라 칸의 값 변화만 본다
// 쓰는 곳: exam/take.html (본 시험), followup/take.html (사후 확인 질문)
//   ProcessRecorder.start({ scope: "exam", keyOf: el => +el.closest("[data-qid]").dataset.qid })
window.ProcessRecorder = (function () {
  const MAX = 20000, MERGE_GAP = 2000, BULK = 15, FLUSH_MS = 8000;
  let segs = [], blurs = [], latest = {}, offset = 0, startMs = 0, dirty = false, opts = null, ready = false;

  const now = () => Math.max(0, Date.now() + offset - startMs);

  function diff(before, after) {
    let a = 0;
    const min = Math.min(before.length, after.length);
    while (a < min && before[a] === after[a]) a++;
    let b = 0;
    while (b < min - a && before[before.length - 1 - b] === after[after.length - 1 - b]) b++;
    return { p: a, d: before.length - a - b, ins: after.slice(a, after.length - b) };
  }

  function record(q, before, after, t, inputType) {
    if (before === after || segs.length >= MAX) return;
    const { p, d, ins } = diff(before, after);
    const composing = (inputType || "").includes("Composition");
    const last = segs[segs.length - 1];
    if (last && last.q === q && t - last.t1 < MERGE_GAP) {
      const end = last.p + last.i.length;
      // 방금 넣은 글자의 끝부분을 고치거나 이어서 쓰는 경우 (한글 조합, 백스페이스 포함)
      if (p >= last.p && p + d === end) {
        last.i = last.i.slice(0, p - last.p) + ins;
        last.t1 = t;
        if (!composing) last.x += d;
        if (!composing && ins.length >= BULK) last.b = 1;
        dirty = true;
        return;
      }
      // 백스페이스를 계속 누르는 경우
      if (last.i === "" && ins === "" && p + d === last.p) {
        last.p = p; last.d += d; last.t1 = t; dirty = true;
        return;
      }
    }
    const seg = { q, t0: t, t1: t, p, d, i: ins, x: 0 };
    if (composing && d > 0) seg.k = 1;
    if (!composing && ins.length >= BULK) seg.b = 1;
    segs.push(seg);
    dirty = true;
  }

  function target(e) {
    const el = e.target;
    if (!el || !el.matches || !el.matches(opts.selector)) return null;
    const key = opts.keyOf(el);
    return key === undefined || key === null || Number.isNaN(key) ? null : { el, key };
  }

  function payload() { return { scope: opts.scope, segs, blurs }; }

  async function flush() {
    if (!dirty || !ready) return;
    dirty = false;
    try {
      await api("/process/api/save", payload());
    } catch (e) {
      dirty = true; // 다음에 다시
    }
  }

  function beacon() {
    if (!ready || !dirty) return;
    try {
      const blob = new Blob([JSON.stringify(payload())], { type: "application/json" });
      if (navigator.sendBeacon("/process/api/save", blob)) dirty = false;
    } catch (e) { /* 무시 */ }
  }

  function bind() {
    // 입력 직전 값: 칸에 처음 들어올 때 기억해 둔다 (다시 그려진 칸도 같은 값이면 이어진다)
    document.addEventListener("focusin", (e) => {
      const t = target(e);
      if (t && latest[t.key] !== t.el.value) latest[t.key] = t.el.value;
    }, true);
    document.addEventListener("input", (e) => {
      const t = target(e);
      if (!t) return;
      const before = latest[t.key] ?? "";
      if (ready) record(t.key, before, t.el.value, now(), e.inputType || "");
      latest[t.key] = t.el.value;
    }, true);
    window.addEventListener("blur", () => { if (ready) { blurs.push(now()); dirty = true; } });
    document.addEventListener("visibilitychange", () => { if (document.hidden) beacon(); });
    window.addEventListener("pagehide", beacon);
    setInterval(flush, FLUSH_MS);
  }

  return {
    async start(options) {
      opts = Object.assign({ selector: ".txt" }, options);
      bind();
      try {
        const r = await api("/process/api/state?scope=" + encodeURIComponent(opts.scope));
        if (!r.enabled) return;
        segs = r.segs || [];
        blurs = r.blurs || [];
        latest = r.texts || {};
        offset = r.server_ms - Date.now();
        startMs = r.started_ms;
        ready = true;
      } catch (e) { console.warn("작성 과정 기록을 시작하지 못했습니다", e); }
    },
    flush,
    beacon,
  };
})();
