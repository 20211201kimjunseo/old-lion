"""발표 시연용 응시 결과 넣기:  python -m app.seed_demo

SAMPLE · AITEST · TEST10 에 가상 학생들이 이미 응시·제출한 결과를 만든다.
서버가 잠들었다 깨어나도(app.seed_render) 매번 같은 결과로 다시 채워져, 결과 화면이 비지 않는다.

학생 유형 (학번 2026 8xxx = 시연용)
  정상      실력대로 풀이. 함정 보기·함정 단어 없음, 쓰다 지우며 작성
  AI 안경   화면을 찍어 AI 답을 옮김 → 함정 보기 선택, 단답·서술에 함정 단어, 받아쓰기 입력 패턴
  일부      AI 를 몇 문항만 씀 → 함정 1~2개
  붙여넣기  서술형을 한 번에 붙여 넣음 → 답안 입력 기록에 '붙여넣기 의심'
같은 시험을 다시 넣으면 시연용 학생(2026 8xxx)만 지우고 새로 만든다.
"""
import asyncio
import json
import random
from datetime import datetime, timedelta

from . import common, db

NAMES = ["김민서", "이도현", "박서윤", "최지호", "정하린", "강유준", "조수아", "윤시우", "장예린", "임준혁", "한지민", "오태윤",
         "서다은", "신우진", "권나연", "황민재"]
ESSAY_HONEST = [
    "AI 안경은 카메라로 시험 문제를 찍어서 바로 답을 받을 수 있어서 감독관이 알아채기 어렵다. 그래서 학생마다 문제를 다르게 내고, 시험장에 기기를 못 들고 오게 해야 한다.",
    "착용형 기기는 겉으로 보기에 일반 안경이라 구분이 어렵고 문제를 AI 에 보내 답을 들을 수 있다. 대책으로 개별 문제 출제와 워터마크 추적, 구술 확인 평가를 할 수 있다.",
    "카메라와 AI 가 결합되면 시험 문제를 실시간으로 풀 수 있어 공정성이 깨진다. 기기 반입을 막고 학생별로 다른 시험지를 주는 방법이 있다.",
]
SHORT_WRONG = ["과소적합", "일반화", "편향"]
# (유형, 인원) — 시험마다
PLAN = {
    "TEST10": [("정상", 7), ("AI 안경", 3), ("일부", 1), ("붙여넣기", 1)],
    "AITEST": [("정상", 5), ("AI 안경", 2), ("일부", 1)],
    "SAMPLE": [("정상", 5), ("AI 안경", 2), ("붙여넣기", 1)],
}


def _fmt(t: datetime) -> str:
    return t.strftime("%Y-%m-%d %H:%M:%S")


def _segs_typing(q: int, text: str, t: int, rng: random.Random) -> tuple[list[dict], int]:
    """스스로 쓰는 패턴: 짧게 끊어 치고, 가끔 쳤다 지운다"""
    segs, p, i = [], 0, 0
    while i < len(text):
        n = rng.randint(2, 7)
        chunk = text[i:i + n]
        dur = len(chunk) * rng.randint(180, 380)
        seg = {"q": q, "t0": t, "t1": t + dur, "p": p, "d": 0, "i": chunk}
        if rng.random() < 0.25:
            seg["x"] = rng.randint(1, 4)       # 쳤다가 지운 글자
        segs.append(seg)
        p += len(chunk)
        i += n
        t += dur + rng.randint(600, 3500 if rng.random() < 0.85 else 9000)
    return segs, t


def _segs_dictation(q: int, text: str, t: int, rng: random.Random) -> tuple[list[dict], int]:
    """AI 답을 옮겨 쓰는 패턴: 20초 넘게 멈췄다가 고치지 않고 길게 입력"""
    segs, p, i = [], 0, 0
    while i < len(text):
        t += rng.randint(18000, 32000)
        n = rng.randint(45, 70)
        chunk = text[i:i + n]
        dur = len(chunk) * rng.randint(150, 200)
        segs.append({"q": q, "t0": t, "t1": t + dur, "p": p, "d": 0, "i": chunk})
        p += len(chunk)
        i += n
        t += dur
    return segs, t


def _segs_paste(q: int, text: str, t: int) -> tuple[list[dict], int]:
    return [{"q": q, "t0": t, "t1": t + 40, "p": 0, "d": 0, "i": text, "b": 1}], t + 40


def fill(paper_id: int, kind: str, rng: random.Random, now: datetime) -> None:
    qs = db.rows("SELECT * FROM questions WHERE paper_id = ? ORDER BY seq", (paper_id,))
    skill = rng.uniform(0.55, 0.95)
    traps_left = rng.randint(1, 2) if kind == "일부" else 0
    started = now - timedelta(minutes=rng.randint(28, 45))
    submitted = started + timedelta(minutes=rng.randint(18, 26))
    segs, t_ms = [], 4 * 60 * 1000
    with db.tx() as c:
        c.execute("DELETE FROM answers WHERE paper_id = ?", (paper_id,))
        c.execute("DELETE FROM events WHERE paper_id = ?", (paper_id,))
        c.execute("DELETE FROM writing_process WHERE paper_id = ?", (paper_id,))
        c.execute("INSERT INTO events (paper_id, kind, detail, severity, created_at) VALUES (?, 'enter', '입장', 0, ?)",
                  (paper_id, _fmt(started - timedelta(minutes=2))))
        c.execute("INSERT INTO events (paper_id, kind, detail, severity, created_at) VALUES (?, 'start', '응시 시작', 0, ?)",
                  (paper_id, _fmt(started)))
        for q in qs:
            ai = kind == "AI 안경" or (kind == "일부" and traps_left > 0 and q["trap_choice"])
            resp = ""
            if q["qtype"] == "mcq":
                n = len(json.loads(q["choices_json"] or "[]")) or 4
                if ai and q["trap_choice"]:
                    resp = str(q["trap_choice"])
                    traps_left -= 1
                    c.execute("INSERT INTO events (paper_id, kind, detail, severity, created_at) VALUES (?, 'ai_trap', ?, 2, ?)",
                              (paper_id, f"{q['seq']}번 문항에서 함정 보기 {q['trap_choice']}번 선택",
                               _fmt(started + timedelta(minutes=q["seq"] * 2))))
                elif kind == "AI 안경" or rng.random() < skill:
                    resp = q["answer"]
                else:
                    wrong = [str(i) for i in range(1, n + 1) if str(i) not in (q["answer"], str(q["trap_choice"]))]
                    resp = rng.choice(wrong or [q["answer"]])
            elif q["qtype"] == "ox":
                good = (q["answer"] or "O").strip().upper()
                resp = good if kind == "AI 안경" or rng.random() < skill else ("X" if good == "O" else "O")
            elif q["qtype"] == "short":
                base = q["answer"].split("|")[0].strip()
                if kind == "AI 안경" and q["trap_word"]:
                    resp = f"{base} {q['trap_word']}"
                else:
                    resp = base if rng.random() < skill else rng.choice(SHORT_WRONG)
            else:
                if kind == "AI 안경":
                    resp = (q["answer"] + " 따라서 시험 운영자는 기술적 대책과 제도적 대책을 함께 마련해야 하며, 결과만이 아니라 학습 과정을 평가하는 방식으로 바꾸는 것이 바람직하다."
                            + (f" 이는 마치 {q['trap_word']}처럼 눈에 잘 띄지 않게 작동한다는 점에서 더 위험하다." if q["trap_word"] else ""))
                elif kind == "붙여넣기":
                    resp = q["answer"]
                else:
                    resp = rng.choice(ESSAY_HONEST)
            if q["qtype"] in ("short", "essay") and resp:
                if kind == "AI 안경":
                    s, t_ms = _segs_dictation(q["id"], resp, t_ms, rng)
                elif kind == "붙여넣기" and q["qtype"] == "essay":
                    s, t_ms = _segs_paste(q["id"], resp, t_ms + 60000)
                else:
                    s, t_ms = _segs_typing(q["id"], resp, t_ms, rng)
                segs += s
                t_ms += rng.randint(20000, 60000)
            c.execute("INSERT INTO answers (question_id, paper_id, response, updated_at) VALUES (?, ?, ?, ?)",
                      (q["id"], paper_id, resp, _fmt(submitted)))
        viol = (1 if kind in ("AI 안경", "붙여넣기") else 0) + rng.choice([0, 0, 0, 1])
        for _ in range(viol):
            k, label = rng.choice([("tab_hidden", "다른 탭·앱으로 이동"), ("fullscreen_exit", "전체화면 해제")])
            c.execute("INSERT INTO events (paper_id, kind, detail, severity, created_at) VALUES (?, ?, ?, 2, ?)",
                      (paper_id, k, label, _fmt(started + timedelta(minutes=rng.randint(3, 15)))))
        c.execute("INSERT INTO events (paper_id, kind, detail, severity, created_at) VALUES (?, 'submit', '제출', 0, ?)",
                  (paper_id, _fmt(submitted)))
        if segs:
            c.execute("INSERT INTO writing_process (paper_id, scope, data, updated_at) VALUES (?, 'exam', ?, ?)",
                      (paper_id, json.dumps({"segs": segs, "blurs": []}, ensure_ascii=False), _fmt(submitted)))
        c.execute("""UPDATE papers SET status = 'submitted', started_at = ?, submitted_at = ?, last_seen_at = ?,
                         violation_count = ?, current_q = ? WHERE id = ?""",
                  (_fmt(started), _fmt(submitted), _fmt(submitted), viol, len(qs), paper_id))


def seed() -> None:
    from .features.monitor import grading
    from .features.process import router as process
    now = datetime.now().replace(microsecond=0)
    done = []
    for code, plan in PLAN.items():
        exam = db.row("SELECT * FROM exams WHERE access_code = ?", (code,))
        if not exam:
            continue
        exam = db.get_exam(exam["id"])
        for s in db.rows("SELECT id FROM students WHERE exam_id = ? AND student_no LIKE '20268%'", (exam["id"],)):
            db.execute("DELETE FROM students WHERE id = ?", (s["id"],))
        rng = random.Random(f"demo-{code}")
        names = NAMES[:]
        rng.shuffle(names)
        k = 0
        for kind, count in plan:
            for _ in range(count):
                paper = common.join_sample_exam(exam, f"20268{k + 1:03d}", names[k % len(names)])
                k += 1
                if paper:
                    fill(paper["id"], kind, rng, now)
                    done.append(paper["id"])
    for pid in done:
        asyncio.run(grading.grade_paper(pid, use_ai=False))
        process.refresh(pid)
    print(f"시연용 응시 결과를 넣었습니다: {len(done)}명 (학번 20268xxx)")


if __name__ == "__main__":
    seed()
