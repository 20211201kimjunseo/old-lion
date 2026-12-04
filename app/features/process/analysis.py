"""답안 작성 과정 분석 (재생 · 지표 · 의심 표시).

왜 필요한가: AI 안경·초소형 카메라·로컬 모델은 화면 워터마크나 함정 문구로 막을 수 없다.
하지만 AI 답을 '듣거나 보고 옮겨 쓰는' 학생은 입력 패턴이 다르다.
  - 스스로 쓸 때: 쓰다가 멈추고, 지우고, 앞으로 돌아가 고친다
  - 옮겨 쓸 때: 한참 멈춰서 듣거나 본 뒤, 고치지 않고 일정한 속도로 길게 입력한다
이 분석은 '참고' 표시일 뿐이다. 타자가 빠르거나 미리 생각을 정리한 학생도 있으므로
단독으로 부정행위를 판단하지 않고, 사후 확인 질문(features/followup)으로 확인한다.

기록 한 조각(seg) 형식 (브라우저 static/recorder.js 가 만든다)
  q   문항 키 (본 시험 = questions.id, 사후 질문 = 질문 번호 0부터)
  t0  시작 시각 ms (응시 시작부터)    t1  끝 시각 ms
  p   바뀐 위치     d  지운 글자 수 (이 조각 시작 시점 기준)
  i   넣은 글자     x  조각 안에서 넣었다가 지운 글자 수
  k   1 이면 한글 조합 중 바뀐 글자 (지움으로 세지 않음)
  b   1 이면 한 번에 15자 이상 들어온 입력 (붙여넣기·자동완성 의심)
"""
from __future__ import annotations

from typing import Any, Callable

MAX_SEGMENTS = 20000
BURST_PAUSE_MS = 15000   # 이만큼 아무 입력이 없다가
BURST_MIN_CHARS = 40     # 이만큼 이상을
BURST_MAX_DEL = 0.03     # 거의 지우지 않고 (3% 이하) 이어 치면 '멈춤 뒤 무수정 연속 입력'
RUN_GAP_MS = 4000        # 이 안에서 이어 치면 한 덩어리로 본다


def replay_text(segs: list[dict], q: Any, t: float = float("inf")) -> str:
    """한 문항의 답안을 시각 t(ms)까지 재생한 글자. t 를 생략하면 끝까지."""
    text = ""
    for s in segs:
        if s["q"] != q or s["t0"] > t:
            continue
        ins = s["i"]
        if t < s["t1"] and s["t1"] > s["t0"]:
            ins = ins[: round(len(ins) * (t - s["t0"]) / (s["t1"] - s["t0"]))]
        text = text[: s["p"]] + ins + text[s["p"] + s["d"]:]
    return text


def _dels(s: dict) -> int:
    return (0 if s.get("k") else s["d"]) + s.get("x", 0)


def analyze(proc: dict | None, answers: dict[Any, str], label: Callable[[Any], str] = lambda q: f"{q}번") -> dict:
    """proc = {"segs": [...], "blurs": [...]}, answers = {문항 키: 제출 답안} (글로 쓰는 문항만)"""
    segs = sorted((proc or {}).get("segs") or [], key=lambda s: s["t0"])
    questions = []
    for q, answer in answers.items():
        mine = [s for s in segs if s["q"] == q]
        length = typed = deleted = back = bulk = bulk_max = 0
        speed_chars = speed_ms = 0
        for s in mine:
            if s["p"] < length - 1 and (s["i"] or s["d"]):
                back += 1  # 끝이 아닌 곳을 고침
            typed += len(s["i"])
            deleted += _dels(s)
            if s.get("b"):
                bulk += 1
                bulk_max = max(bulk_max, len(s["i"]))
            if len(s["i"]) >= 10 and s["t1"] - s["t0"] >= 1000:
                speed_chars += len(s["i"])
                speed_ms += s["t1"] - s["t0"]
            length = length - s["d"] + len(s["i"])
        questions.append({
            "q": q, "label": label(q), "typed": typed, "deleted": deleted,
            "revision_rate": deleted / typed if typed else 0, "back_edits": back,
            "cpm": round(speed_chars / speed_ms * 60000) if speed_ms else None,
            "first_ms": mine[0]["t0"] if mine else None, "last_ms": mine[-1]["t1"] if mine else None,
            "bulk": bulk, "bulk_max": bulk_max,
            "matches_answer": (replay_text(mine, q) == (answer or "")) if mine else None,
        })

    # 긴 멈춤 → 수정 없이 길게 입력: 시험 전체 시간축에서 아무 입력이 없던 시간을 멈춤으로 본다
    bursts = []
    prev_end, i = 0, 0
    while i < len(segs):
        pause = segs[i]["t0"] - prev_end
        j, chars, dels = i, len(segs[i]["i"]), _dels(segs[i])
        while j + 1 < len(segs) and segs[j + 1]["q"] == segs[i]["q"] and segs[j + 1]["t0"] - segs[j]["t1"] < RUN_GAP_MS:
            j += 1
            chars += len(segs[j]["i"])
            dels += _dels(segs[j])
        if pause >= BURST_PAUSE_MS and chars >= BURST_MIN_CHARS and dels <= chars * BURST_MAX_DEL:
            bursts.append({"q": segs[i]["q"], "pause_ms": pause, "t0": segs[i]["t0"], "t1": segs[j]["t1"], "chars": chars})
        prev_end = max(prev_end, segs[j]["t1"])
        i = j + 1

    total_typed = sum(x["typed"] for x in questions)
    total_deleted = sum(x["deleted"] for x in questions)
    burst_share = sum(b["chars"] for b in bursts) / total_typed if total_typed else 0

    flags = []
    if any((a or "").strip() for a in answers.values()) and not segs:
        flags.append("작성 과정: 답안은 있는데 입력 기록이 없음 (다른 방법으로 입력했거나 기록 실패)")
    for x in questions:
        if x["bulk"]:
            flags.append(f"작성 과정: {x['label']}에서 한 번에 {x['bulk_max']}자가 들어온 입력 {x['bulk']}회 (붙여넣기·자동완성 의심)")
    # 받아쓰기 패턴: 한두 번은 누구나 생길 수 있으므로, 반복되고 전체의 대부분을 차지할 때만 표시
    if total_typed >= 150 and len(bursts) >= 3 and burst_share >= 0.6 and total_deleted / total_typed < 0.03:
        avg = round(sum(b["pause_ms"] for b in bursts) / len(bursts) / 1000)
        flags.append(f"작성 과정: 받아쓰기 패턴 — 평균 {avg}초 멈춘 뒤 고치지 않고 길게 입력한 구간 {len(bursts)}회, "
                     f"전체 입력의 {round(burst_share * 100)}% (지운 글자 {round(total_deleted / total_typed * 100)}%)")
    if (proc or {}).get("truncated"):
        flags.append("작성 과정: 기록이 너무 길어 일부만 저장됨")
    return {"questions": questions, "bursts": bursts, "burst_share": burst_share,
            "total_typed": total_typed, "total_deleted": total_deleted, "flags": flags}


def sanitize(raw: Any, allowed: set) -> dict:
    """브라우저에서 온 기록 검사. 허용된 문항 키만, 숫자는 0 이상 정수로."""
    def num(v: Any) -> int:
        try:
            return max(0, int(round(float(v))))
        except (TypeError, ValueError, OverflowError):
            return 0

    raw = raw if isinstance(raw, dict) else {}
    segs_in = raw.get("segs") if isinstance(raw.get("segs"), list) else []
    segs = []
    for s in segs_in[:MAX_SEGMENTS]:
        if not isinstance(s, dict) or s.get("q") not in allowed:
            continue
        seg = {"q": s["q"], "t0": num(s.get("t0")), "p": num(s.get("p")), "d": num(s.get("d")),
               "i": str(s.get("i") or "")[:5000], "x": num(s.get("x"))}
        seg["t1"] = max(seg["t0"], num(s.get("t1")))
        if s.get("k"):
            seg["k"] = 1
        if s.get("b"):
            seg["b"] = 1
        segs.append(seg)
    blurs_in = raw.get("blurs") if isinstance(raw.get("blurs"), list) else []
    out = {"segs": segs, "blurs": [num(b) for b in blurs_in[:1000]]}
    if len(segs_in) > MAX_SEGMENTS:
        out["truncated"] = True
    return out
