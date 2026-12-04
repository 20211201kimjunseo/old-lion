"""답안 입력 기록 · 분석 · 재생

학생 (세션으로 확인, 로그인 없음)
  GET  /process/api/state   이어서 기록할 상태 (새로고침해도 이어짐)
  POST /process/api/save    기록 저장 (static/recorder.js 가 몇 초마다 보냄)
교수
  GET  /process/{exam_id}                     학생별 입력 기록 요약 (의심 표시 먼저)
  GET  /process/{exam_id}/paper/{paper_id}    타임라인 + 재생

다른 기능과는 DB 의 writing_process 테이블과 이벤트(process_flag)로만 연결된다.
"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request

from app import common, db
from app.common import render, require_exam_owner, require_professor

from . import analysis

router = APIRouter(prefix="/process", tags=["process"])
common.register_exam_action("답안 입력 기록", "/process/{exam_id}",
                            "서술형·단답 답안을 어떻게 썼는지 재생합니다. AI 답을 보고 옮겨 쓴 받아쓰기 패턴을 표시", order=32, icon="edit")

SCOPE = "exam"
TEXT_TYPES = ("short", "essay")
LATE_SAVE = timedelta(minutes=5)   # 제출 직후 마지막 기록(sendBeacon)도 받아 준다
_running: set[asyncio.Task] = set()


def epoch_ms(value: str | None) -> int:
    return int(common.parse_dt(value).timestamp() * 1000) if value else int(time.time() * 1000)


def recently(value: str | None) -> bool:
    return bool(value) and common.parse_dt(value) + LATE_SAVE > common.parse_dt(db.now_str())


def target_for(paper_id: int) -> dict | None:
    paper = db.get_paper(paper_id)
    if not paper:
        return None
    qs = db.rows("SELECT id, seq, qtype, prompt FROM questions WHERE paper_id = ? ORDER BY seq", (paper_id,))
    text_qs = [q for q in qs if q["qtype"] in TEXT_TYPES]
    answers = db.get_answers(paper_id)
    return {
        "paper": paper, "started": paper["started_at"],
        "writable": paper["status"] == "in_progress" or (paper["status"] in ("submitted", "graded") and recently(paper["submitted_at"])),
        "keys": {q["id"] for q in text_qs},
        "answers": {q["id"]: answers.get(q["id"], {}).get("response", "") for q in text_qs},
        "labels": {q["id"]: f"{q['seq']}번" for q in text_qs},
        "prompts": {q["id"]: q["prompt"] for q in text_qs},
    }


def load(paper_id: int) -> dict:
    r = db.row("SELECT data FROM writing_process WHERE paper_id = ? AND scope = ?", (paper_id, SCOPE))
    try:
        return json.loads(r["data"]) if r else {"segs": [], "blurs": []}
    except json.JSONDecodeError:
        return {"segs": [], "blurs": []}


def analyze_paper(paper_id: int) -> dict | None:
    t = target_for(paper_id)
    if not t:
        return None
    proc = load(paper_id)
    result = analysis.analyze(proc, t["answers"], lambda q: t["labels"].get(q, str(q)))
    return {"target": t, "proc": proc, "analysis": result}


def refresh(paper_id: int) -> list[str]:
    """분석해서 flags_json 저장. 제출이 끝난 뒤면 이벤트로도 남긴다 (감독판·학생 상세에 보이게)."""
    data = analyze_paper(paper_id)
    if not data:
        return []
    flags = data["analysis"]["flags"]
    with db.tx() as c:
        c.execute("""INSERT INTO writing_process (paper_id, scope, data, flags_json, updated_at) VALUES (?, ?, '{"segs":[],"blurs":[]}', ?, ?)
                     ON CONFLICT(paper_id, scope) DO UPDATE SET flags_json = excluded.flags_json""",
                  (paper_id, SCOPE, json.dumps(flags, ensure_ascii=False), db.now_str()))
    if data["target"]["paper"]["status"] in ("submitted", "graded"):
        for f in flags:
            if not db.scalar("SELECT 1 FROM events WHERE paper_id = ? AND kind = 'process_flag' AND detail = ?", (paper_id, f[:500])):
                db.log_event(paper_id, "process_flag", f, 1)
    return flags


# ------------------------------------------------------------------ 학생
def student_paper_id(request: Request) -> int:
    pid = request.session.get("paper_id")
    if not pid:
        raise HTTPException(401, "응시 중이 아닙니다")
    return int(pid)


@router.get("/api/state")
async def state(request: Request):
    pid = student_paper_id(request)
    t = target_for(pid)
    if not t or not t["writable"] or not t["started"]:
        return {"enabled": False}
    proc = load(pid)
    texts = {str(q): analysis.replay_text(proc["segs"], q) for q in t["keys"]}
    return {"enabled": True, "segs": proc["segs"], "blurs": proc["blurs"], "texts": texts,
            "started_ms": epoch_ms(t["started"]), "server_ms": int(time.time() * 1000)}


@router.post("/api/save")
async def save(request: Request):
    try:
        body = json.loads(await request.body() or b"{}")
    except json.JSONDecodeError:
        raise HTTPException(400, "형식 오류")
    pid = student_paper_id(request)
    t = target_for(pid)
    if not t or not t["writable"]:
        raise HTTPException(409, "기록을 저장할 수 없는 상태입니다")
    proc = analysis.sanitize(body, t["keys"])
    data = json.dumps(proc, ensure_ascii=False)
    if len(data) > 3_000_000:
        raise HTTPException(413, "기록이 너무 깁니다")
    with db.tx() as c:
        c.execute("""INSERT INTO writing_process (paper_id, scope, data, updated_at) VALUES (?, ?, ?, ?)
                     ON CONFLICT(paper_id, scope) DO UPDATE SET data = excluded.data, updated_at = excluded.updated_at""",
                  (pid, SCOPE, data, db.now_str()))
    refresh(pid)
    return {"ok": True, "segs": len(proc["segs"])}


@common.on("paper_submitted")
async def on_submitted(paper_id: int) -> None:
    """제출 뒤 마지막 기록이 들어올 시간을 조금 주고 분석한다 (기록이 아예 없는 답안도 여기서 표시)."""
    async def run():
        await asyncio.sleep(4)
        try:
            refresh(paper_id)
        except Exception as exc:  # noqa: BLE001
            print(f"[process] 분석 실패 paper={paper_id}: {exc}")

    task = asyncio.create_task(run())
    _running.add(task)
    task.add_done_callback(_running.discard)


# ------------------------------------------------------------------ 교수
def summary_rows(exam_id: int) -> list[dict]:
    papers = db.rows(
        """SELECT p.id, p.status, p.version, s.student_no, s.name FROM papers p JOIN students s ON s.id = p.student_id
           WHERE p.exam_id = ? AND p.status IN ('in_progress', 'submitted', 'graded') ORDER BY s.student_no""",
        (exam_id,),
    )
    out = []
    for p in papers:
        data = analyze_paper(p["id"])
        out.append({**p, "a": data["analysis"], "blurs": len(data["proc"].get("blurs", []))})
    out.sort(key=lambda r: (-len(r["a"]["flags"]), r["student_no"]))
    return out


@router.get("/{exam_id:int}")
async def index(request: Request, exam_id: int, prof: dict = Depends(require_professor)):
    exam = require_exam_owner(exam_id, prof)
    return render(request, "process/index.html", exam=exam, rows=summary_rows(exam_id))


@router.get("/{exam_id:int}/paper/{paper_id:int}")
async def detail(request: Request, exam_id: int, paper_id: int, prof: dict = Depends(require_professor)):
    exam = require_exam_owner(exam_id, prof)
    paper = db.get_paper(paper_id)
    if not paper or paper["exam_id"] != exam_id:
        raise HTTPException(404)
    data = analyze_paper(paper_id)
    t, proc = data["target"], data["proc"]
    keys = list(t["labels"])  # 문항 순서
    end = max([exam["duration_min"] * 60000] + [s["t1"] for s in proc["segs"]] + [1])
    view = {
        "segs": proc["segs"], "blurs": proc.get("blurs", []), "end": end,
        "rows": [{"q": q, "label": t["labels"][q], "prompt": t["prompts"].get(q, ""), "answer": t["answers"].get(q, "")} for q in keys],
        "stats": {str(x["q"]): x for x in data["analysis"]["questions"]},
        "bursts": data["analysis"]["bursts"],
    }
    return render(request, "process/detail.html", exam=exam, paper=paper, a=data["analysis"], view=view, blurs=len(view["blurs"]))
