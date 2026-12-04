"""실시간 감독 · 채점 · 통계 · 유출 추적

/monitor/{exam_id}                     실시간 감독판 (학생별 진행·위반·연결 상태, 이벤트 피드)
/monitor/{exam_id}/paper/{paper_id}    학생 상세 (이벤트 타임라인, 답안, 점수 고치기)
/monitor/{exam_id}/results             채점 결과·통계·약한 개념·CSV
/monitor/trace                         유출 사진 속 추적 코드로 학생 찾기
"""
import csv
import io
import json
import re
import statistics
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, StreamingResponse
from markupsafe import Markup, escape
from pydantic import BaseModel

from app import common, db, llm
from app.common import flash, render, require_exam_owner, require_professor

from . import grading

router = APIRouter(prefix="/monitor", tags=["monitor"])
common.register_nav("유출 추적", "/monitor/trace", order=40)
common.register_exam_action("실시간 감독", "/monitor/{exam_id}", "응시 현황, 탭 이탈·전체화면 해제 같은 위반을 실시간으로 봅니다", order=20, icon="eye")
common.register_exam_action("채점 · 결과", "/monitor/{exam_id}/results", "객관식 자동 채점, 안별 평균, CSV 내보내기", order=30, icon="bar-chart")
common.register_exam_action("안별 채점", "/monitor/{exam_id}/review", "서술형을 \"A안 3번\"처럼 묶어 채점 기준 체크리스트로 채점", order=35, icon="check-square")

STALE_SECONDS = 35
EVENT_LABELS = {
    "enter": "입장", "start": "응시 시작", "resume": "재접속", "tab_hidden": "탭·앱 이동", "window_blur": "창 벗어남",
    "fullscreen_exit": "전체화면 해제", "copy": "복사 시도", "paste": "붙여넣기 시도", "cut": "잘라내기 시도",
    "context_menu": "우클릭", "print_attempt": "캡처·인쇄 키", "devtools_key": "개발자 도구 키",
    "watermark_tamper": "워터마크 제거 시도", "multi_session": "동시 접속", "screen_change": "화면 크기 급변",
    "submit": "제출", "auto_submit_time": "시간 종료 자동 제출", "auto_submit_violation": "위반 누적 자동 제출",
    "ai_trap": "AI 함정", "grade_error": "채점 오류", "force_submit": "교수가 강제 제출", "reopen": "교수가 재응시 허용",
    "process_flag": "답안 입력 의심",  # features/process
}


def go(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def owned_paper(paper_id: int, prof: dict) -> tuple[dict, dict]:
    paper = db.get_paper(paper_id)
    if not paper:
        raise HTTPException(404)
    return paper, require_exam_owner(paper["exam_id"], prof)


# ------------------------------------------------------------------ 실시간 감독
def live_state(exam: dict) -> dict:
    now = datetime.now()
    papers = db.rows(
        """SELECT p.id, p.status, p.started_at, p.submitted_at, p.last_seen_at, p.violation_count, p.current_q,
                  p.score, p.max_score, p.trace_code, s.student_no, s.name,
                  (SELECT COUNT(*) FROM questions q WHERE q.paper_id = p.id) AS total,
                  (SELECT COUNT(*) FROM answers a WHERE a.paper_id = p.id AND TRIM(a.response) != '') AS answered,
                  (SELECT COUNT(*) FROM events e WHERE e.paper_id = p.id AND e.kind = 'ai_trap') AS ai_trap,
                  (SELECT kind FROM events e WHERE e.paper_id = p.id AND e.severity >= 2 ORDER BY e.created_at DESC, e.id DESC LIMIT 1) AS last_violation
           FROM papers p JOIN students s ON s.id = p.student_id
           WHERE p.exam_id = ? ORDER BY s.student_no""",
        (exam["id"],),
    )
    counts = {"waiting": 0, "in_progress": 0, "submitted": 0, "offline": 0, "flagged": 0, "ai_trap": 0}
    for p in papers:
        stale = False
        if p["status"] == "in_progress" and p["last_seen_at"]:
            stale = (now - common.parse_dt(p["last_seen_at"])).total_seconds() > STALE_SECONDS
        p["offline"] = stale
        p["last_violation_label"] = EVENT_LABELS.get(p["last_violation"] or "", "")
        if p["status"] in ("submitted", "graded"):
            counts["submitted"] += 1
        elif p["status"] == "in_progress":
            counts["in_progress"] += 1
            if stale:
                counts["offline"] += 1
        else:
            counts["waiting"] += 1
        if p["violation_count"]:
            counts["flagged"] += 1
        if p["ai_trap"]:
            counts["ai_trap"] += 1
    feed = db.rows(
        """SELECT e.id, e.kind, e.detail, e.severity, e.created_at, s.name, s.student_no, p.id AS paper_id
           FROM events e JOIN papers p ON p.id = e.paper_id JOIN students s ON s.id = p.student_id
           WHERE p.exam_id = ? AND e.severity >= 1 ORDER BY e.created_at DESC, e.id DESC LIMIT 40""",
        (exam["id"],),
    )
    for f in feed:
        f["label"] = EVENT_LABELS.get(f["kind"], f["kind"])
    end = common.parse_dt(exam["end_at"])
    return {
        "papers": papers, "counts": counts, "feed": feed, "phase": common.exam_phase(exam),
        "seconds_left": max(0, int((end - now).total_seconds())), "end_at": exam["end_at"], "now": db.now_str(),
    }


def trace_by_text(prof: dict, text: str) -> list[dict]:
    """유출된 문제 글(다시 타이핑한 것·사진에서 옮긴 것)로 학생 찾기: 디지털 지문이 가장 많이 일치하는 시험지 순"""
    from app import fingerprint
    out = []
    for p in db.rows("""SELECT p.id, p.exam_id, p.trace_code, p.status, s.student_no, s.name, e.title, e.settings_json
                        FROM papers p JOIN students s ON s.id = p.student_id JOIN exams e ON e.id = p.exam_id
                        WHERE (e.professor_id = ? OR e.is_sample = 1) AND p.started_at IS NOT NULL""", (prof["id"],)):
        if not json.loads(p["settings_json"] or "{}").get("fingerprint_enabled", True):
            continue
        m = fingerprint.match(db.get_questions(p["id"]), p["exam_id"], p["id"], text)
        if m["total"] and m["agree"]:
            p.pop("settings_json")
            out.append(p | m | {"pct": round(m["agree"] / m["total"] * 100)})
    out.sort(key=lambda r: (r["agree"] - (r["total"] - r["agree"]), r["pct"]), reverse=True)
    return out[:5]


@router.post("/trace")
async def trace_text(request: Request, text: str = Form(""), prof: dict = Depends(require_professor)):
    return render(request, "monitor/trace.html", code="", results=[], text=text, fp=trace_by_text(prof, text) if text.strip() else [])


@router.get("/trace")
async def trace(request: Request, code: str = "", prof: dict = Depends(require_professor)):
    code = code.strip().upper().lstrip("#")
    results = []
    if code:
        results = db.rows(
            """SELECT p.id, p.trace_code, p.status, p.started_at, p.submitted_at, p.violation_count, s.student_no, s.name,
                      e.id AS exam_id, e.title, e.course, e.start_at, e.end_at
               FROM papers p JOIN students s ON s.id = p.student_id JOIN exams e ON e.id = p.exam_id
               WHERE e.professor_id = ? AND (p.trace_code LIKE ? OR s.student_no = ?) ORDER BY e.start_at DESC LIMIT 20""",
            (prof["id"], f"%{code}%", code),
        )
        for r in results:
            r["events"] = db.rows("SELECT kind, detail, created_at FROM events WHERE paper_id = ? AND severity >= 1 ORDER BY created_at, id", (r["id"],))
            for e in r["events"]:
                e["label"] = EVENT_LABELS.get(e["kind"], e["kind"])
    return render(request, "monitor/trace.html", code=code, results=results)


@router.get("/{exam_id}")
async def live_page(request: Request, exam_id: int, prof: dict = Depends(require_professor)):
    exam = require_exam_owner(exam_id, prof)
    return render(request, "monitor/live.html", exam=exam, state=live_state(exam))


@router.get("/api/{exam_id}/live")
async def live_api(exam_id: int, prof: dict = Depends(require_professor)):
    exam = require_exam_owner(exam_id, prof)
    return live_state(exam)


class ExtendBody(BaseModel):
    minutes: int


@router.post("/{exam_id}/extend")
async def extend(exam_id: int, body: ExtendBody, prof: dict = Depends(require_professor)):
    exam = require_exam_owner(exam_id, prof)
    if not -30 <= body.minutes <= 120:
        raise HTTPException(400)
    new_end = common.parse_dt(exam["end_at"]) + timedelta(minutes=body.minutes)
    db.execute("UPDATE exams SET end_at = ?, duration_min = MAX(1, duration_min + ?), status = CASE WHEN status = 'closed' THEN 'open' ELSE status END WHERE id = ?",
               (new_end.strftime("%Y-%m-%dT%H:%M"), body.minutes, exam_id))
    return {"end_at": new_end.strftime("%Y-%m-%dT%H:%M")}


@router.post("/{exam_id}/close")
async def close_exam(exam_id: int, prof: dict = Depends(require_professor)):
    require_exam_owner(exam_id, prof)
    db.execute("UPDATE exams SET status = 'closed' WHERE id = ?", (exam_id,))
    # 응시 중인 학생은 다음 하트비트(10초 안)에 자동 제출된다
    return {"ok": True}


@router.post("/paper/{paper_id}/force-submit")
async def force_submit(paper_id: int, prof: dict = Depends(require_professor)):
    paper, _ = owned_paper(paper_id, prof)
    if paper["status"] in ("submitted", "graded"):
        return {"ok": True}
    db.execute("UPDATE papers SET status = 'submitted', submitted_at = ? WHERE id = ?", (db.now_str(), paper_id))
    db.log_event(paper_id, "force_submit", "교수 강제 제출", 2)
    await common.emit("paper_submitted", paper_id=paper_id)
    return {"ok": True}


@router.post("/paper/{paper_id}/reopen")
async def reopen(paper_id: int, prof: dict = Depends(require_professor)):
    """실수로 자동 제출된 학생을 다시 응시하게 한다 (위반 횟수도 0 으로)"""
    paper, _ = owned_paper(paper_id, prof)
    db.execute("UPDATE papers SET status = 'in_progress', submitted_at = NULL, violation_count = 0, score = NULL WHERE id = ?", (paper_id,))
    db.log_event(paper_id, "reopen", "교수가 재응시 허용", 1)
    return {"ok": True}


# ------------------------------------------------------------------ 학생 상세
@router.get("/{exam_id}/paper/{paper_id}")
async def paper_detail(request: Request, exam_id: int, paper_id: int, prof: dict = Depends(require_professor)):
    paper, exam = owned_paper(paper_id, prof)
    if exam["id"] != exam_id:
        raise HTTPException(404)
    questions = db.get_questions(paper_id)
    answers = db.get_answers(paper_id)
    events = db.rows("SELECT * FROM events WHERE paper_id = ? ORDER BY created_at, id", (paper_id,))
    for e in events:
        e["label"] = EVENT_LABELS.get(e["kind"], e["kind"])
    ids = [r["id"] for r in db.rows("SELECT p.id FROM papers p JOIN students s ON s.id = p.student_id WHERE p.exam_id = ? AND p.status IN ('submitted','graded') ORDER BY s.student_no", (exam_id,))]
    i = ids.index(paper_id) if paper_id in ids else -1
    return render(request, "monitor/paper.html", exam=exam, paper=paper, questions=questions, answers=answers, events=events,
                  prev_id=ids[i - 1] if i > 0 else None, next_id=ids[i + 1] if 0 <= i < len(ids) - 1 else None)


@router.post("/{exam_id}/paper/{paper_id}/score")
async def set_score(request: Request, exam_id: int, paper_id: int, prof: dict = Depends(require_professor)):
    paper, exam = owned_paper(paper_id, prof)
    form = await request.form()
    questions = {q["id"]: q for q in db.get_questions(paper_id)}
    changed = 0
    for key, value in form.items():
        if not key.startswith("score_"):
            continue
        qid = int(key.split("_", 1)[1])
        q = questions.get(qid)
        if not q or value == "":
            continue
        score = max(0.0, min(float(q["points"]), float(value)))
        feedback = str(form.get(f"feedback_{qid}", "")).strip()
        existing = db.row("SELECT * FROM answers WHERE question_id = ?", (qid,))
        if existing and existing["score"] == score and existing["feedback"] == feedback:
            continue
        if existing:
            db.execute("UPDATE answers SET score = ?, feedback = ?, graded_by = 'professor', reviewed = 1 WHERE id = ?", (score, feedback, existing["id"]))
        else:
            db.execute("INSERT INTO answers (question_id, paper_id, response, score, feedback, graded_by, updated_at) VALUES (?, ?, '', ?, ?, 'professor', ?)",
                       (qid, paper_id, score, feedback, db.now_str()))
        changed += 1
    grading.recompute(paper_id)
    flash(request, f"점수를 저장했습니다 ({changed}문항 변경)")
    return go(f"/monitor/{exam_id}/paper/{paper_id}")


@router.post("/{exam_id}/paper/{paper_id}/regrade")
async def regrade_one(request: Request, exam_id: int, paper_id: int, prof: dict = Depends(require_professor)):
    owned_paper(paper_id, prof)
    try:
        await grading.grade_paper(paper_id)
        flash(request, "다시 채점했습니다 (교수님이 고친 점수는 유지)")
    except llm.LLMError as exc:
        flash(request, f"채점 실패: {exc}", "bad")
    return go(f"/monitor/{exam_id}/paper/{paper_id}")


# ------------------------------------------------------------------ 결과·통계
def results_data(exam_id: int) -> dict:
    papers = db.rows(
        """SELECT p.id, p.status, p.score, p.max_score, p.violation_count, p.submitted_at, p.started_at, p.trace_code,
                  p.version, s.student_no, s.name,
                  (SELECT COUNT(*) FROM events e WHERE e.paper_id = p.id AND e.kind = 'ai_trap') AS ai_trap
           FROM papers p JOIN students s ON s.id = p.student_id WHERE p.exam_id = ? ORDER BY s.student_no""",
        (exam_id,),
    )
    scored = [p for p in papers if p["score"] is not None and p["max_score"]]
    pct = [p["score"] / p["max_score"] * 100 for p in scored]
    stats = {}
    if pct:
        stats = {
            "n": len(pct), "mean": statistics.mean(pct), "median": statistics.median(pct),
            "stdev": statistics.pstdev(pct), "max": max(pct), "min": min(pct),
        }
    hist = [0] * 10
    for v in pct:
        hist[min(9, int(v // 10))] += 1
    by_type = db.rows(
        """SELECT q.qtype, COUNT(*) AS n, SUM(COALESCE(a.score, 0)) AS got, SUM(q.points) AS total
           FROM questions q JOIN papers p ON p.id = q.paper_id LEFT JOIN answers a ON a.question_id = q.id
           WHERE p.exam_id = ? AND p.status IN ('submitted', 'graded') AND NOT (a.id IS NOT NULL AND a.score IS NULL) GROUP BY q.qtype""",
        (exam_id,),
    )
    by_topic = db.rows(
        """SELECT q.topic, COUNT(*) AS n, SUM(COALESCE(a.score, 0)) AS got, SUM(q.points) AS total
           FROM questions q JOIN papers p ON p.id = q.paper_id LEFT JOIN answers a ON a.question_id = q.id
           WHERE p.exam_id = ? AND p.status IN ('submitted', 'graded') AND q.topic != '' AND NOT (a.id IS NOT NULL AND a.score IS NULL)
           GROUP BY q.topic HAVING n >= 1 ORDER BY (SUM(COALESCE(a.score, 0)) * 1.0 / SUM(q.points)) ASC LIMIT 12""",
        (exam_id,),
    )
    # 위반과 점수의 관계 (위반 많은 학생의 점수가 유난히 높으면 살펴볼 만함)
    suspicious = [p for p in scored if p["violation_count"] >= 2 and pct and p["score"] / p["max_score"] * 100 >= stats["mean"] + stats["stdev"]]
    trapped = [p for p in papers if p["ai_trap"]]
    pending_essays = db.scalar(
        """SELECT COUNT(*) FROM answers a JOIN papers p ON p.id = a.paper_id
           WHERE p.exam_id = ? AND a.graded_by = 'ai' AND a.reviewed = 0""", (exam_id,))
    threshold = db.get_exam(exam_id)["settings"]["review_confidence"]
    review = review_counts(exam_id, threshold, is_manual(db.get_exam(exam_id)))
    # 안별 평균: 차이가 크면 난이도 보정 판단 근거
    by_version = []
    for v in sorted({p["version"] for p in scored if p["version"]}):
        vals = [p["score"] / p["max_score"] * 100 for p in scored if p["version"] == v]
        by_version.append({"version": v, "n": len(vals), "mean": statistics.mean(vals)})
    ranked = sorted(papers, key=lambda p: (p["score"] is None, -(p["score"] or 0), p["student_no"]))
    return {"papers": papers, "ranked": ranked, "stats": stats, "hist": hist, "by_type": by_type, "by_topic": by_topic,
            "suspicious": suspicious, "ai_graded": pending_essays, "trapped": trapped, "review": review, "by_version": by_version,
            "submitted": sum(1 for p in papers if p["status"] in ("submitted", "graded"))}


@router.get("/{exam_id}/results")
async def results(request: Request, exam_id: int, prof: dict = Depends(require_professor)):
    exam = require_exam_owner(exam_id, prof)
    return render(request, "monitor/results.html", exam=exam, r=results_data(exam_id),
                  job=db.latest_job(exam_id, "grade"), llm_mode=llm.mode_label())


class GradeBody(BaseModel):
    regrade: bool = False


@router.post("/{exam_id}/grade")
async def grade(exam_id: int, body: GradeBody, prof: dict = Depends(require_professor)):
    require_exam_owner(exam_id, prof)
    if db.row("SELECT id FROM jobs WHERE exam_id = ? AND kind = 'grade' AND status = 'running'", (exam_id,)):
        raise HTTPException(409, "이미 채점 중입니다")
    job_id = grading.start_grading(exam_id, body.regrade)
    if job_id is None:
        raise HTTPException(400, "채점할 제출 답안이 없습니다")
    return {"job_id": job_id}


@router.get("/api/{exam_id}/grade-status")
async def grade_status(exam_id: int, prof: dict = Depends(require_professor)):
    require_exam_owner(exam_id, prof)
    return {"job": db.latest_job(exam_id, "grade")}


@router.get("/{exam_id}/results.csv")
async def results_csv(exam_id: int, detail: int = 0, prof: dict = Depends(require_professor)):
    exam = require_exam_owner(exam_id, prof)
    buf = io.StringIO()
    w = csv.writer(buf)
    data = results_data(exam_id)
    if detail:
        w.writerow(["학번", "이름", "문항", "유형", "주제", "배점", "점수", "채점", "답안", "채점 근거"])
        for p in data["papers"]:
            answers = db.get_answers(p["id"])
            for q in db.get_questions(p["id"]):
                a = answers.get(q["id"], {})
                w.writerow([p["student_no"], p["name"], q["seq"], db.QTYPE_LABELS[q["qtype"]], q["topic"], q["points"],
                            a.get("score", ""), a.get("graded_by", ""), a.get("response", ""), a.get("feedback", "")])
    else:
        w.writerow(["학번", "이름", "상태", "점수", "만점", "백분율", "위반 횟수", "응시 시작", "제출", "추적 코드"])
        for p in data["papers"]:
            pct = f"{p['score'] / p['max_score'] * 100:.1f}" if p["score"] is not None and p["max_score"] else ""
            w.writerow([p["student_no"], p["name"], p["status"], common.fmt_score(p["score"]), common.fmt_score(p["max_score"]),
                        pct, p["violation_count"], p["started_at"] or "", p["submitted_at"] or "", p["trace_code"]])
    filename = f"exam{exam['id']}_{'answers' if detail else 'scores'}.csv"
    return StreamingResponse(
        iter(["﻿" + buf.getvalue()]),  # 엑셀에서 한글 안 깨지게 BOM
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/{exam_id}/release")
async def release_scores(request: Request, exam_id: int, show: str = Form("1"), prof: dict = Depends(require_professor)):
    import json

    exam = require_exam_owner(exam_id, prof)
    s = dict(exam["settings"])
    s["show_score_after_submit"] = show == "1"
    db.execute("UPDATE exams SET settings_json = ? WHERE id = ?", (json.dumps(s, ensure_ascii=False), exam_id))
    flash(request, "학생에게 점수를 공개했습니다" if show == "1" else "점수 공개를 껐습니다")
    return go(f"/monitor/{exam_id}/results")


# ------------------------------------------------------------------ 채점 검토 큐
# 답안을 "A안 3번"처럼 같은 문항끼리 묶어, 같은 기준으로 연달아 채점한다.
#   manual(교수 직접): 서술형 전부 + 단답 근접 오답. 점수는 교수가 (루브릭 체크리스트로 부분점수 합산)
#   assist(AI 제안): AI 신뢰도가 기준보다 낮은 답만. 신뢰도 높은 것은 한 번에 확정
REVIEW_FROM = """FROM answers a JOIN questions q ON q.id = a.question_id JOIN papers p ON p.id = a.paper_id
                 JOIN students s ON s.id = p.student_id
                 WHERE p.exam_id = ? AND p.status IN ('submitted', 'graded') AND a.reviewed = 0"""
# assist: AI·자동 채점이 끝난 답 중
REVIEW_BASE = REVIEW_FROM + " AND a.graded_by IN ('ai', 'auto') AND a.score IS NOT NULL"
# manual: 서술형(무응답 제외) + 신뢰도 낮은 자동 채점(단답 근접 오답)
MANUAL_COND = """ AND ((q.qtype = 'essay' AND COALESCE(a.graded_by, '') != 'auto')
                       OR (a.graded_by = 'auto' AND COALESCE(a.ai_confidence, 1) < 0.5))"""
STOP = set("그리고 그러나 또는 하지만 때문에 위해 대한 통해 있다 없다 한다 된다 것이 것을 경우 각각 같은 이를 이것 설명 서술 제시 포함 점수 기준 항목 개념".split())


def is_manual(exam: dict) -> bool:
    return exam["settings"].get("grading_mode", "manual") != "assist"


def parse_rubric(rubric: str, points: float) -> list[dict]:
    """'개념 정의 4점 / 사례 적용 4점 / 근거 2점' 또는 '... 40% / ...' → 체크리스트 항목"""
    items = []
    for part in re.split(r"\s*(?:/|\n|·|;)\s*", rubric or ""):
        part = part.strip(" -•")
        if not part:
            continue
        m = re.search(r"(\d+(?:\.\d+)?)\s*점", part)
        pct = re.search(r"(\d+(?:\.\d+)?)\s*%", part)
        if m:
            pts = float(m.group(1))
        elif pct:
            pts = round(points * float(pct.group(1)) / 100 * 2) / 2
        else:
            continue
        name = re.sub(r"\(?\s*\d+(?:\.\d+)?\s*(?:점|%)\s*\)?", "", part).strip(" :-") or part
        items.append({"name": name, "points": pts})
    total = sum(i["points"] for i in items)
    return items if items and abs(total - points) <= max(0.5, points * 0.25) else []


def key_terms(q: dict) -> list[str]:
    words = re.findall(r"[가-힣A-Za-z][가-힣A-Za-z0-9]{1,}", f"{q.get('answer', '')} {q.get('rubric', '')}")
    out = []
    for w in words:
        w = re.sub(r"(은|는|이|가|을|를|의|에|와|과|로|으로|에서|이다|하다|한다)$", "", w)
        if len(w) >= 2 and w not in STOP and not w.endswith("점") and w not in out:
            out.append(w)
    return sorted(out, key=len, reverse=True)[:14]


def highlight(text: str, word: str, terms: list[str] | None = None) -> Markup:
    """함정 단어는 빨간 <mark class=trap>, 채점 기준 핵심어는 <mark class=kw> (점수에는 영향 없음)"""
    marks: list[tuple[int, int, str]] = []
    def add(term: str, cls: str) -> None:
        for m in re.finditer(re.escape(term), text):
            if not any(s < m.end() and m.start() < e for s, e, _ in marks):
                marks.append((m.start(), m.end(), cls))
    if word:
        add(word, "trap")
    for t in terms or []:
        add(t, "kw")
    out, pos = Markup(""), 0
    for s, e, cls in sorted(marks):
        out += escape(text[pos:s]) + Markup(f'<mark class="{cls}">') + escape(text[s:e]) + Markup("</mark>")
        pos = e
    return out + escape(text[pos:])


def group_label(key: str, it: dict) -> tuple[str, str]:
    if key.startswith("ver:"):
        _, letter, seq = key.split(":")
        return f"{letter}안 {seq}번", "version"
    if key.startswith("common-"):
        return f"전원 공통 · {it['seq']}번", "common"
    return f"{it['student_no']} · {it['seq']}번", "single"


def review_counts(exam_id: int, threshold: float, manual: bool = False) -> dict:
    if manual:
        low = db.scalar(f"SELECT COUNT(*) {REVIEW_FROM} {MANUAL_COND}", (exam_id,)) or 0
        sure = 0
    else:
        low = db.scalar(f"SELECT COUNT(*) {REVIEW_BASE} AND COALESCE(a.ai_confidence, 0) < ?", (exam_id, threshold)) or 0
        sure = db.scalar(f"SELECT COUNT(*) {REVIEW_BASE} AND a.graded_by = 'ai' AND COALESCE(a.ai_confidence, 0) >= ?", (exam_id, threshold)) or 0
    done = db.scalar("""SELECT COUNT(*) FROM answers a JOIN papers p ON p.id = a.paper_id
                        WHERE p.exam_id = ? AND a.reviewed = 1""", (exam_id,)) or 0
    return {"low": low, "sure": sure, "done": done, "manual": manual}


@router.get("/{exam_id}/review")
async def review_page(request: Request, exam_id: int, show: str = "low", prof: dict = Depends(require_professor)):
    exam = require_exam_owner(exam_id, prof)
    threshold = exam["settings"]["review_confidence"]
    manual = is_manual(exam)
    if manual:
        where, params = f"{REVIEW_FROM} {MANUAL_COND}", (exam_id,)
    elif show == "low":
        where, params = f"{REVIEW_BASE} AND COALESCE(a.ai_confidence, 0) < ?", (exam_id, threshold)
    else:
        where, params = f"{REVIEW_BASE} AND a.graded_by = 'ai'", (exam_id,)
    items = db.rows(
        f"""SELECT a.id AS answer_id, a.response, a.score, a.feedback, a.ai_confidence, a.graded_by, a.rubric_checks,
                   q.id AS question_id, q.seq, q.qtype, q.prompt, q.answer, q.rubric, q.points, q.common_key, q.trap_choice,
                   q.trap_word, q.source, p.id AS paper_id, p.version, s.student_no, s.name
            {where}
            ORDER BY q.qtype = 'essay' DESC, COALESCE(q.common_key, ''), q.seq, COALESCE(a.ai_confidence, 0), s.student_no""",
        params,
    )
    groups: dict[str, dict] = {}
    for it in items:
        key = it["common_key"] or f"q{it['question_id']}"
        if key not in groups:
            label, kind = group_label(key, it)
            groups[key] = {"key": key, "label": label, "kind": kind, "seq": it["seq"], "qtype": it["qtype"],
                           "prompt": it["prompt"], "answer": it["answer"], "rubric": it["rubric"], "points": it["points"],
                           "source": it["source"], "checklist": parse_rubric(it["rubric"], it["points"]) if it["qtype"] == "essay" else [],
                           "terms": key_terms(it) if it["qtype"] == "essay" else [], "rows": []}
        g = groups[key]
        it["trap_hit"] = grading.check_trap_word(it, it["response"])
        it["response_html"] = highlight(it["response"] or "(무응답)", it["trap_word"] if it["trap_hit"] else "", g["terms"])
        it["checks"] = json.loads(it["rubric_checks"]) if it["rubric_checks"] else []
        g["rows"].append(it)
    return render(request, "monitor/review.html", exam=exam, groups=list(groups.values()), total=len(items),
                  threshold=threshold, show=show, manual=manual, counts=review_counts(exam_id, threshold, manual))


class ReviewBody(BaseModel):
    score: float
    feedback: str | None = None
    checks: list[int] | None = None


@router.post("/api/answer/{answer_id}/review")
async def review_answer(answer_id: int, body: ReviewBody, prof: dict = Depends(require_professor)):
    a = db.row("SELECT a.*, q.points FROM answers a JOIN questions q ON q.id = a.question_id WHERE a.id = ?", (answer_id,))
    if not a:
        raise HTTPException(404)
    paper, exam = owned_paper(a["paper_id"], prof)
    score = max(0.0, min(float(a["points"]), round(body.score * 2) / 2))
    changed = score != a["score"]
    feedback = body.feedback if body.feedback is not None else (a["feedback"] or "")
    checks = json.dumps(body.checks) if body.checks is not None else (a["rubric_checks"] or "")
    db.execute("UPDATE answers SET score = ?, feedback = ?, reviewed = 1, graded_by = ?, rubric_checks = ? WHERE id = ?",
               (score, feedback, "professor" if changed or a["graded_by"] not in ("ai", "auto") else a["graded_by"], checks, answer_id))
    grading.recompute(paper["id"])
    return {"ok": True, "score": score, "changed": changed,
            "counts": review_counts(exam["id"], exam["settings"]["review_confidence"], is_manual(exam))}


@router.post("/{exam_id}/review/bulk")
async def review_bulk(request: Request, exam_id: int, prof: dict = Depends(require_professor)):
    """AI 점수 제안 모드: 신뢰도가 기준 이상인 답안을 한 번에 확정"""
    exam = require_exam_owner(exam_id, prof)
    ids = [r["answer_id"] for r in db.rows(
        f"SELECT a.id AS answer_id {REVIEW_BASE} AND a.graded_by = 'ai' AND COALESCE(a.ai_confidence, 0) >= ?",
        (exam_id, exam["settings"]["review_confidence"]))]
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        db.execute(f"UPDATE answers SET reviewed = 1 WHERE id IN ({','.join('?' * len(chunk))})", tuple(chunk))
    flash(request, f"신뢰도 높은 채점 {len(ids)}건을 확정했습니다")
    return go(f"/monitor/{exam_id}/review")
