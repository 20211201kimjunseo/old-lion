"""AI 출제

/gen/{exam_id}                 출제 화면 (방식 선택, 미리보기, 진행률, 시험지 목록)
/gen/paper/{paper_id}          학생 시험지 검토·수정·문항 다시 만들기
/gen/{exam_id}/compare         두 학생 시험지 나란히 비교
/gen/{exam_id}/similarity      학생 간 문항 겹침 리포트
/gen/{exam_id}/print           종이 시험용 인쇄 (학생별 워터마크)
"""
import json
import random

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from app import common, db, llm
from app.common import flash, render, require_exam_owner, require_professor

from . import service

router = APIRouter(prefix="/gen", tags=["generator"])
common.register_exam_action("AI 출제", "/gen/{exam_id}", "강의자료로 A·B·C안 시험지를 만들고 좌석에 배정합니다", order=10, primary=True, icon="file-plus")
common.register_exam_action("종이 시험지 인쇄", "/gen/{exam_id}/print", "좌석 순으로 안별 시험지와 정답표를 인쇄합니다", order=60, icon="printer")


def owned_paper(paper_id: int, prof: dict) -> tuple[dict, dict]:
    paper = db.get_paper(paper_id)
    if not paper:
        raise HTTPException(404, "시험지 없음")
    exam = require_exam_owner(paper["exam_id"], prof)
    return paper, exam


def paper_rows(exam_id: int) -> list[dict]:
    return db.rows(
        """SELECT p.id, p.status, p.gen_error, p.trace_code, p.version, s.seat_row, s.seat_col, s.student_no, s.name,
                  (SELECT COUNT(*) FROM questions q WHERE q.paper_id = p.id) AS qcount,
                  (SELECT GROUP_CONCAT(topic, ' · ') FROM (SELECT topic FROM questions q WHERE q.paper_id = p.id ORDER BY seq LIMIT 4)) AS topics
           FROM students s LEFT JOIN papers p ON p.student_id = s.id
           WHERE s.exam_id = ? ORDER BY s.student_no""",
        (exam_id,),
    )


@router.get("/{exam_id}")
async def gen_page(request: Request, exam_id: int, prof: dict = Depends(require_professor)):
    exam = require_exam_owner(exam_id, prof)
    blueprints = db.get_blueprints(exam_id)
    q_count, total_points = db.blueprint_total(exam_id)
    mat = db.row("SELECT COUNT(*) AS n, COALESCE(SUM(LENGTH(content)), 0) AS chars FROM materials WHERE exam_id = ?", (exam_id,))
    papers = paper_rows(exam_id)
    return render(
        request, "gen/index.html",
        exam=exam, blueprints=blueprints, q_count=q_count, total_points=total_points, mat=mat, papers=papers,
        job=db.latest_job(exam_id, "generate"), live=llm.is_live(), llm_mode=llm.mode_label(),
        ai_check=service.ai_check_summary(exam_id),
    )


@router.post("/{exam_id}/ai-check")
async def ai_check(exam_id: int, prof: dict = Depends(require_professor)):
    """AI 안경처럼 문제만 보고(강의자료 없이) AI 가 맞히는지 검사"""
    require_exam_owner(exam_id, prof)
    if not llm.is_live():
        raise HTTPException(400, "AI 가 연결되어 있어야 검사할 수 있습니다")
    result = await service.ai_solve_check(exam_id)
    return {**result, **service.ai_check_summary(exam_id)}


class StartBody(BaseModel):
    mode: str = "individual"
    scope: str = "missing"


@router.post("/{exam_id}/start")
async def start(exam_id: int, body: StartBody, prof: dict = Depends(require_professor)):
    require_exam_owner(exam_id, prof)
    if body.mode not in ("abc", "individual", "pool") or body.scope not in ("missing", "all", "errors"):
        raise HTTPException(400, "잘못된 옵션")
    if not db.get_blueprints(exam_id):
        raise HTTPException(400, "문항 구성이 비어 있습니다. 시험 관리에서 먼저 정해 주세요")
    if not db.scalar("SELECT COUNT(*) FROM students WHERE exam_id = ?", (exam_id,)):
        raise HTTPException(400, "학생 명단이 비어 있습니다")
    running = db.row("SELECT id FROM jobs WHERE exam_id = ? AND kind = 'generate' AND status = 'running'", (exam_id,))
    if running:
        raise HTTPException(409, "이미 생성 중입니다")
    job_id = service.start_job(exam_id, body.mode, body.scope)
    if job_id is None:
        raise HTTPException(400, "새로 만들 시험지가 없습니다 (응시를 시작한 시험지는 바꾸지 않습니다)")
    return {"job_id": job_id}


@router.get("/api/{exam_id}/status")
async def status(exam_id: int, prof: dict = Depends(require_professor)):
    require_exam_owner(exam_id, prof)
    job = db.latest_job(exam_id, "generate")
    counts = {r["status"]: r["n"] for r in db.rows("SELECT status, COUNT(*) AS n FROM papers WHERE exam_id = ? GROUP BY status", (exam_id,))}
    return {"job": job, "counts": counts, "papers": paper_rows(exam_id)}


@router.post("/{exam_id}/preview")
async def preview(exam_id: int, prof: dict = Depends(require_professor)):
    require_exam_owner(exam_id, prof)
    if not db.get_blueprints(exam_id):
        raise HTTPException(400, "문항 구성이 비어 있습니다")
    try:
        questions = await service.preview(exam_id)
    except llm.LLMError as exc:
        raise HTTPException(502, str(exc)) from exc
    return {"questions": questions}


# ------------------------------------------------------------------ 시험지 검토
@router.get("/paper/{paper_id}")
async def paper_page(request: Request, paper_id: int, prof: dict = Depends(require_professor)):
    paper, exam = owned_paper(paper_id, prof)
    siblings = db.rows(
        "SELECT p.id, s.name, s.student_no FROM papers p JOIN students s ON s.id = p.student_id WHERE p.exam_id = ? ORDER BY s.student_no",
        (exam["id"],),
    )
    ids = [s["id"] for s in siblings]
    i = ids.index(paper_id) if paper_id in ids else 0
    return render(
        request, "gen/paper.html", paper=paper, exam=exam, questions=db.get_questions(paper_id),
        locked=paper["status"] in service.LOCKED_STATUSES, siblings=siblings,
        prev_id=ids[i - 1] if i > 0 else None, next_id=ids[i + 1] if i + 1 < len(ids) else None,
    )


class RegenBody(BaseModel):
    reason: str = ""


@router.post("/question/{question_id}/regen")
async def regen_question(question_id: int, body: RegenBody, prof: dict = Depends(require_professor)):
    q = db.row("SELECT paper_id FROM questions WHERE id = ?", (question_id,))
    if not q:
        raise HTTPException(404)
    owned_paper(q["paper_id"], prof)
    try:
        new = await service.regenerate_question(question_id, body.reason)
    except (ValueError, llm.LLMError) as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"question": new}


@router.post("/question/{question_id}/edit")
async def edit_question(
    request: Request, question_id: int,
    prompt: str = Form(...), choices: str = Form(""), answer: str = Form(""),
    explanation: str = Form(""), rubric: str = Form(""), points: float = Form(1), trap_choice: int = Form(0),
    prof: dict = Depends(require_professor),
):
    q = db.row("SELECT * FROM questions WHERE id = ?", (question_id,))
    if not q:
        raise HTTPException(404)
    paper, _ = owned_paper(q["paper_id"], prof)
    if paper["status"] in service.LOCKED_STATUSES:
        flash(request, "이미 응시를 시작한 시험지는 고칠 수 없습니다", "bad")
        return RedirectResponse(f"/gen/paper/{paper['id']}", status_code=303)
    choice_list = [c.strip() for c in choices.splitlines() if c.strip()] if q["qtype"] == "mcq" else []
    # 함정 보기 번호: 0 이면 함정 없음. 번호가 바뀌면 유도 문구의 번호도 바꾼다
    trap = trap_choice if q["qtype"] == "mcq" and 0 < trap_choice <= len(choice_list) else 0
    if trap and trap == int(answer.strip() or 0):
        flash(request, "함정 보기와 정답 번호가 같을 수 없습니다", "bad")
        return RedirectResponse(f"/gen/paper/{paper['id']}#q{q['seq']}", status_code=303)
    hint = ""
    if trap:
        hint = q["trap_hint"].replace(f"{q['trap_choice']}번", f"{trap}번") if q["trap_hint"] and q["trap_choice"] else service.TRAP_HINTS[0].format(n=trap)
    db.execute(
        """UPDATE questions SET prompt = ?, choices_json = ?, answer = ?, explanation = ?, rubric = ?, points = ?,
               trap_choice = ?, trap_hint = ?, ai_check = CASE WHEN prompt = ? THEN ai_check ELSE '' END WHERE id = ?""",
        (prompt.strip(), json.dumps(choice_list, ensure_ascii=False), answer.strip(), explanation.strip(), rubric.strip(), points,
         trap, hint, prompt.strip(), question_id),
    )
    flash(request, f"{q['seq']}번 문항을 고쳤습니다")
    return RedirectResponse(f"/gen/paper/{paper['id']}#q{q['seq']}", status_code=303)


@router.post("/paper/{paper_id}/regen")
async def regen_paper(request: Request, paper_id: int, prof: dict = Depends(require_professor)):
    paper, exam = owned_paper(paper_id, prof)
    if paper["status"] in service.LOCKED_STATUSES:
        flash(request, "이미 응시를 시작한 시험지는 다시 만들 수 없습니다", "bad")
        return RedirectResponse(f"/gen/paper/{paper_id}", status_code=303)
    exam_, blueprints, materials = service.load(exam["id"])
    try:
        qs = await service.build_paper(exam_, blueprints, materials, variant=1, total=1, focus=[], seed=f"re-{paper_id}-{db.now_str()}")
        service.save_questions(paper_id, service.apply_trap_words(qs, exam_["settings"], exam["id"], paper_id, random.Random()))
        flash(request, "시험지를 새로 만들었습니다")
    except llm.LLMError as exc:
        flash(request, f"다시 만들기 실패: {exc}", "bad")
    return RedirectResponse(f"/gen/paper/{paper_id}", status_code=303)


# ------------------------------------------------------------------ 비교 · 겹침 · 인쇄
@router.get("/{exam_id}/compare")
async def compare(request: Request, exam_id: int, a: int | None = None, b: int | None = None, prof: dict = Depends(require_professor)):
    exam = require_exam_owner(exam_id, prof)
    papers = db.rows(
        """SELECT p.id, s.name, s.student_no FROM papers p JOIN students s ON s.id = p.student_id
           WHERE p.exam_id = ? AND EXISTS (SELECT 1 FROM questions q WHERE q.paper_id = p.id) ORDER BY s.student_no""",
        (exam_id,),
    )
    if len(papers) >= 2:
        a = a or papers[0]["id"]
        b = b or papers[1]["id"]
    left = db.get_paper(a) if a else None
    right = db.get_paper(b) if b else None
    if (left and left["exam_id"] != exam_id) or (right and right["exam_id"] != exam_id):
        raise HTTPException(404)
    return render(
        request, "gen/compare.html", exam=exam, papers=papers, a=a, b=b, left=left, right=right,
        lq=db.get_questions(a) if a else [], rq=db.get_questions(b) if b else [],
    )


@router.get("/{exam_id}/similarity")
async def similarity(request: Request, exam_id: int, prof: dict = Depends(require_professor)):
    exam = require_exam_owner(exam_id, prof)
    return render(request, "gen/similarity.html", exam=exam, report=service.similarity_report(exam_id))


@router.get("/{exam_id}/print")
async def print_all(request: Request, exam_id: int, paper: int | None = None, answers: int = 0, keys: int = 0,
                    prof: dict = Depends(require_professor)):
    """학생용(좌석 순) / 정답 포함 / keys=1 이면 A·B·C안 정답표 한 장씩"""
    exam = require_exam_owner(exam_id, prof)
    sql = """SELECT p.*, s.student_no, s.name AS student_name, s.seat_row, s.seat_col FROM papers p JOIN students s ON s.id = p.student_id
             WHERE p.exam_id = ? AND EXISTS (SELECT 1 FROM questions q WHERE q.paper_id = p.id)"""
    args: list = [exam_id]
    if paper:
        sql += " AND p.id = ?"
        args.append(paper)
    papers = db.rows(sql + " ORDER BY COALESCE(s.seat_row, 9999), COALESCE(s.seat_col, 9999), s.student_no", args)
    if keys:
        seen: dict[str, dict] = {}
        for p in papers:
            seen.setdefault(p["version"] or "-", p)
        papers = [seen[k] for k in sorted(seen)]
    for p in papers:
        p["questions"] = db.get_questions(p["id"])
    _, total = db.blueprint_total(exam_id)
    return render(request, "gen/print.html", exam=exam, papers=papers, show_answers=bool(answers or keys), keys=bool(keys), total=total)
