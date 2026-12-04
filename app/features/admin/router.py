"""시험 관리 (교수용)

시험 목록 / 새 시험 / 시험 상세(기본정보·시간, 문항 구성, 강의자료·출제 지시, 학생 명단,
워터마크·감독 설정) / 상태 변경 / 복제 / 삭제 / 학생 안내문 인쇄
"""

import io
import random
import json
import re
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from app import common, db
from app.common import flash, render, require_exam_owner, require_professor

router = APIRouter(prefix="/admin", tags=["admin"])
common.register_nav("시험 관리", "/admin", order=10)

QTYPES = list(db.QTYPE_LABELS)
DIFFICULTIES = list(db.DIFFICULTY_LABELS)

# 문항 구성 프리셋 (화면 버튼으로도 고를 수 있음)
PRESETS = {
    "midterm": {"label": "중간·기말 기본", "rows": [("mcq", 10, 4, "mixed"), ("ox", 5, 2, "easy"), ("short", 5, 4, "medium"), ("essay", 2, 15, "hard")]},
    "quiz": {"label": "쪽지시험", "rows": [("mcq", 5, 10, "mixed"), ("ox", 5, 10, "easy")]},
    "essay": {"label": "서술형 위주", "rows": [("short", 4, 5, "medium"), ("essay", 4, 20, "hard")]},
}

# 설정 폼에서 받는 체크박스/숫자 키
BOOL_SETTINGS = [
    "watermark_enabled", "watermark_moving", "ai_notice_enabled", "ai_guard_enabled", "fingerprint_enabled", "temporal_enabled", "temporal_auto", "ghost_enabled", "require_fullscreen",
    "block_copy_paste", "one_question_at_a_time", "shuffle_choices", "show_score_after_submit",
    "ai_trap_enabled", "ai_trap_words", "ai_trap_warn_students", "essay_common",
]


def go(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def exam_summary(exam: dict) -> dict:
    eid = exam["id"]
    q_count, total_points = db.blueprint_total(eid)
    counts = db.row(
        """SELECT
             (SELECT COUNT(*) FROM students WHERE exam_id = ?) AS students,
             (SELECT COUNT(*) FROM materials WHERE exam_id = ?) AS materials,
             (SELECT COALESCE(SUM(LENGTH(content)), 0) FROM materials WHERE exam_id = ?) AS material_chars,
             (SELECT COUNT(*) FROM papers WHERE exam_id = ? AND status NOT IN ('pending','generating','error')) AS papers_ready,
             (SELECT COUNT(*) FROM papers WHERE exam_id = ? AND status IN ('submitted','graded')) AS submitted,
             (SELECT COUNT(*) FROM papers WHERE exam_id = ? AND status = 'in_progress') AS in_progress""",
        (eid,) * 6,
    )
    return {**counts, "questions": q_count, "total_points": total_points, "phase": common.exam_phase(exam)}


def checklist(exam: dict, s: dict) -> list[dict]:
    start = common.parse_dt(exam["start_at"])
    return [
        {"ok": start > datetime.now() or s["phase"] != "before", "label": "시험 시간 설정", "tab": "basic",
         "detail": f"{common.fmt_dt(exam['start_at'], '%m/%d %H:%M')} ~ {common.fmt_dt(exam['end_at'], '%H:%M')}"},
        {"ok": s["questions"] > 0, "label": "문항 구성", "tab": "blueprint",
         "detail": f"{s['questions']}문항 · {common.fmt_score(s['total_points'])}점"},
        {"ok": s["materials"] > 0 or bool(exam["ai_instruction"].strip()), "label": "강의자료 / 출제 지시", "tab": "materials",
         "detail": f"자료 {s['materials']}개 · {s['material_chars']:,}자"},
        {"ok": s["students"] > 0, "label": "학생 명단", "tab": "students", "detail": f"{s['students']}명"},
        {"ok": s["students"] > 0 and s["papers_ready"] >= s["students"], "label": "시험지 생성", "tab": None,
         "detail": f"{s['papers_ready']} / {s['students']}부"},
    ]


# ------------------------------------------------------------------ 목록
@router.get("")
async def dashboard(request: Request, prof: dict = Depends(require_professor)):
    exams = db.rows("SELECT * FROM exams WHERE professor_id = ? OR is_sample = 1 ORDER BY is_sample DESC, start_at DESC", (prof["id"],))
    for e in exams:
        e["summary"] = exam_summary(e)
    totals = {
        "exams": sum(1 for e in exams if not e["is_sample"]),
        "open": sum(1 for e in exams if e["summary"]["phase"] == "open" and not e["is_sample"]),
        "upcoming": sum(1 for e in exams if e["summary"]["phase"] == "before" and not e["is_sample"]),
        "students": sum(e["summary"]["students"] for e in exams if not e["is_sample"]),
    }
    return render(request, "admin/dashboard.html", exams=exams, totals=totals)


# ------------------------------------------------------------------ 새 시험
@router.get("/exams/new")
async def new_exam_page(request: Request, prof: dict = Depends(require_professor)):
    start = (datetime.now() + timedelta(days=1)).replace(hour=14, minute=0, second=0, microsecond=0)
    return render(request, "admin/new.html", start=start.strftime("%Y-%m-%dT%H:%M"),
                  end=(start + timedelta(minutes=60)).strftime("%Y-%m-%dT%H:%M"), presets=PRESETS)


@router.post("/exams")
async def create_exam(
    request: Request,
    title: str = Form(...),
    course: str = Form(""),
    start_at: str = Form(...),
    end_at: str = Form(...),
    preset: str = Form("midterm"),
    prof: dict = Depends(require_professor),
):
    start, end = common.parse_dt(start_at), common.parse_dt(end_at)
    if end <= start:
        flash(request, "끝나는 시간이 시작 시간보다 늦어야 합니다", "bad")
        return go("/admin/exams/new")
    ts = db.now_str()
    exam_id = db.execute(
        """INSERT INTO exams (professor_id, title, course, access_code, start_at, end_at, duration_min,
               settings_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, '{}', ?, ?)""",
        (prof["id"], title.strip(), course.strip(), common.new_access_code(), start_at, end_at,
         int((end - start).total_seconds() // 60), ts, ts),
    )
    for sort, (qtype, count, points, diff) in enumerate(PRESETS.get(preset, PRESETS["midterm"])["rows"]):
        db.execute(
            "INSERT INTO blueprints (exam_id, qtype, count, points, difficulty, sort) VALUES (?, ?, ?, ?, ?, ?)",
            (exam_id, qtype, count, points, diff, sort),
        )
    flash(request, "시험을 만들었습니다. 문항 구성과 강의자료를 채워 주세요.")
    return go(f"/admin/exams/{exam_id}#blueprint")


# ------------------------------------------------------------------ 상세
@router.get("/exams/{exam_id}")
async def exam_detail(request: Request, exam_id: int, prof: dict = Depends(require_professor)):
    exam = require_exam_owner(exam_id, prof)
    s = exam_summary(exam)
    students = db.rows(
        """SELECT s.*, p.status AS paper_status, p.trace_code, p.version
           FROM students s LEFT JOIN papers p ON p.student_id = s.id
           WHERE s.exam_id = ? ORDER BY s.student_no""",
        (exam_id,),
    )
    materials = db.rows("SELECT id, title, source, LENGTH(content) AS chars, SUBSTR(content, 1, 240) AS preview, created_at FROM materials WHERE exam_id = ? ORDER BY id", (exam_id,))
    seat_plan = build_seat_plan(exam, students)
    return render(
        request, "admin/detail.html",
        exam=exam, s=s, checklist=checklist(exam, s),
        blueprints=db.get_blueprints(exam_id), students=students, materials=materials,
        presets=PRESETS, qtypes=QTYPES, difficulties=DIFFICULTIES,
        settings=exam["settings"], seat_plan=seat_plan,
    )


# ------------------------------------------------------------------ 좌석 배치 (A·B·C안)
def build_seat_plan(exam: dict, students: list[dict]) -> dict:
    """좌석표: 저장된 자리가 없으면 학번 순으로 앉힌다. 안은 (줄+번) 으로 정해 좌우·앞뒤가 항상 다르다."""
    s = exam["settings"]
    cols = max(1, int(s.get("seat_cols", 6)))
    count = int(s.get("version_count", 3))
    abc = s.get("paper_mode") == "abc"
    seats, taken = [], set()
    for i, st in enumerate(students):
        if st.get("seat_row") and st.get("seat_col"):
            r, c = st["seat_row"], st["seat_col"]
        else:
            r, c = common.seat_of(i, cols)
            while (r, c) in taken:
                i += 1
                r, c = common.seat_of(i, cols)
        taken.add((r, c))
        planned = common.seat_version(r, c, count) if abc else ""
        seats.append({"id": st["id"], "name": st["name"], "student_no": st["student_no"], "row": r, "col": c,
                      "planned": planned, "current": st.get("version") or "", "saved": bool(st.get("seat_row"))})
    rows = max([x["row"] for x in seats] + [1])
    cols = max([x["col"] for x in seats] + [cols])
    mismatch = sum(1 for x in seats if abc and x["current"] and x["current"] != x["planned"])
    return {"seats": seats, "rows": rows, "cols": cols, "abc": abc, "count": count, "mismatch": mismatch,
            "letters": common.VERSION_LETTERS[:count]}


class SeatBody(BaseModel):
    seats: list[dict] = []
    cols: int | None = None
    auto: bool = False


@router.post("/exams/{exam_id}/seats")
async def save_seats(exam_id: int, body: SeatBody, prof: dict = Depends(require_professor)):
    exam = require_exam_owner(exam_id, prof)
    if body.cols:
        s = dict(exam["settings"])
        s["seat_cols"] = max(1, min(30, body.cols))
        db.execute("UPDATE exams SET settings_json = ? WHERE id = ?", (json.dumps(s, ensure_ascii=False), exam_id))
    if body.auto:
        db.execute("UPDATE students SET seat_row = NULL, seat_col = NULL WHERE exam_id = ?", (exam_id,))
        return {"ok": True}
    used = set()
    for seat in body.seats:
        r, c = int(seat.get("row", 0)), int(seat.get("col", 0))
        if r < 1 or c < 1 or (r, c) in used:
            raise HTTPException(400, "같은 자리에 두 명을 앉힐 수 없습니다")
        used.add((r, c))
        db.execute("UPDATE students SET seat_row = ?, seat_col = ? WHERE id = ? AND exam_id = ?", (r, c, int(seat["id"]), exam_id))
    return {"ok": True}


@router.post("/exams/{exam_id}/basic")
async def save_basic(
    request: Request, exam_id: int,
    title: str = Form(...), course: str = Form(""), description: str = Form(""),
    start_at: str = Form(...), end_at: str = Form(...), duration_min: int = Form(60),
    prof: dict = Depends(require_professor),
):
    require_exam_owner(exam_id, prof)
    start, end = common.parse_dt(start_at), common.parse_dt(end_at)
    if end <= start:
        flash(request, "끝나는 시간이 시작 시간보다 늦어야 합니다", "bad")
        return go(f"/admin/exams/{exam_id}#basic")
    window = int((end - start).total_seconds() // 60)
    duration = max(1, min(duration_min, window))
    db.execute(
        """UPDATE exams SET title = ?, course = ?, description = ?, start_at = ?, end_at = ?,
               duration_min = ?, updated_at = ? WHERE id = ?""",
        (title.strip(), course.strip(), description.strip(), start_at, end_at, duration, db.now_str(), exam_id),
    )
    flash(request, "기본 정보를 저장했습니다")
    return go(f"/admin/exams/{exam_id}#basic")


# ------------------------------------------------------------------ 문항 구성
@router.post("/exams/{exam_id}/blueprint")
async def save_blueprint(request: Request, exam_id: int, prof: dict = Depends(require_professor)):
    require_exam_owner(exam_id, prof)
    form = await request.form()
    qtypes = form.getlist("qtype")
    counts = form.getlist("count")
    points = form.getlist("points")
    diffs = form.getlist("difficulty")
    hints = form.getlist("topic_hint")
    rows_ = []
    for i, qtype in enumerate(qtypes):
        try:
            count = int(counts[i])
            pts = float(points[i])
        except (ValueError, IndexError):
            continue
        if qtype not in QTYPES or count <= 0:
            continue
        diff = diffs[i] if i < len(diffs) and diffs[i] in DIFFICULTIES else "mixed"
        rows_.append((qtype, min(count, 100), max(pts, 0), diff, (hints[i] if i < len(hints) else "").strip()))
    with db.tx() as c:
        c.execute("DELETE FROM blueprints WHERE exam_id = ?", (exam_id,))
        for sort, (qtype, count, pts, diff, hint) in enumerate(rows_):
            c.execute(
                "INSERT INTO blueprints (exam_id, qtype, count, points, difficulty, topic_hint, sort) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (exam_id, qtype, count, pts, diff, hint, sort),
            )
        c.execute("UPDATE exams SET difficulty = ?, language = ?, updated_at = ? WHERE id = ?",
                  (form.get("difficulty_overall", "mixed"), form.get("language", "ko"), db.now_str(), exam_id))
    q, total = db.blueprint_total(exam_id)
    flash(request, f"문항 구성을 저장했습니다 · {q}문항 {common.fmt_score(total)}점")
    return go(f"/admin/exams/{exam_id}#blueprint")


# ------------------------------------------------------------------ 강의자료 / 출제 지시
def extract_text(filename: str, data: bytes) -> str:
    name = filename.lower()
    if name.endswith(".pdf"):
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        pages = [(p.extract_text() or "").strip() for p in reader.pages]
        return "\n\n".join(f"[{i + 1}쪽]\n{t}" for i, t in enumerate(pages) if t)
    if name.endswith(".pptx"):
        return extract_pptx(data)
    for enc in ("utf-8-sig", "cp949", "euc-kr"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="ignore")


def extract_pptx(data: bytes) -> str:
    """python-pptx 없이 슬라이드 XML 에서 글자만 뽑는다."""
    import zipfile

    out = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        slides = sorted(
            (n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)),
            key=lambda n: int(re.findall(r"\d+", n)[-1]),
        )
        for i, name in enumerate(slides, 1):
            xml = z.read(name).decode("utf-8", errors="ignore")
            texts = re.findall(r"<a:t>([^<]*)</a:t>", xml)
            if texts:
                out.append(f"[슬라이드 {i}]\n" + " ".join(texts))
    return "\n\n".join(out)


@router.post("/exams/{exam_id}/materials")
async def add_material(
    request: Request, exam_id: int,
    title: str = Form(""), content: str = Form(""),
    files: list[UploadFile] = File(default=[]),
    prof: dict = Depends(require_professor),
):
    require_exam_owner(exam_id, prof)
    added = 0
    ts = db.now_str()
    if content.strip():
        db.execute(
            "INSERT INTO materials (exam_id, title, content, source, created_at) VALUES (?, ?, ?, 'text', ?)",
            (exam_id, title.strip() or f"붙여넣은 자료 {ts[5:16]}", content.strip(), ts),
        )
        added += 1
    for f in files:
        if not f.filename:
            continue
        data = await f.read()
        if len(data) > 30 * 1024 * 1024:
            flash(request, f"{f.filename}: 30MB 이하만 올릴 수 있습니다", "bad")
            continue
        try:
            text = extract_text(f.filename, data).strip()
        except Exception as exc:  # noqa: BLE001
            flash(request, f"{f.filename}: 글자를 읽지 못했습니다 ({exc})", "bad")
            continue
        if not text:
            flash(request, f"{f.filename}: 글자가 없습니다 (스캔 이미지 PDF 는 읽을 수 없음)", "warn")
            continue
        db.execute(
            "INSERT INTO materials (exam_id, title, content, source, created_at) VALUES (?, ?, ?, 'file', ?)",
            (exam_id, f.filename, text, ts),
        )
        added += 1
    if added:
        flash(request, f"강의자료 {added}개를 추가했습니다")
    elif "flash" not in request.session:
        flash(request, "붙여넣은 글이나 파일이 없습니다", "warn")
    return go(f"/admin/exams/{exam_id}#materials")


@router.get("/exams/{exam_id}/materials/{material_id}")
async def view_material(request: Request, exam_id: int, material_id: int, prof: dict = Depends(require_professor)):
    exam = require_exam_owner(exam_id, prof)
    m = db.row("SELECT * FROM materials WHERE id = ? AND exam_id = ?", (material_id, exam_id))
    if not m:
        raise HTTPException(404)
    return render(request, "admin/material.html", exam=exam, m=m)


@router.post("/exams/{exam_id}/materials/{material_id}/delete")
async def delete_material(request: Request, exam_id: int, material_id: int, prof: dict = Depends(require_professor)):
    require_exam_owner(exam_id, prof)
    db.execute("DELETE FROM materials WHERE id = ? AND exam_id = ?", (material_id, exam_id))
    flash(request, "강의자료를 지웠습니다")
    return go(f"/admin/exams/{exam_id}#materials")


@router.post("/exams/{exam_id}/instruction")
async def save_instruction(request: Request, exam_id: int, ai_instruction: str = Form(""), prof: dict = Depends(require_professor)):
    require_exam_owner(exam_id, prof)
    db.execute("UPDATE exams SET ai_instruction = ?, updated_at = ? WHERE id = ?", (ai_instruction.strip(), db.now_str(), exam_id))
    flash(request, "출제 지시를 저장했습니다")
    return go(f"/admin/exams/{exam_id}#materials")


# ------------------------------------------------------------------ 학생 명단
STUDENT_NO = re.compile(r"\d{4,12}")


def parse_roster(text: str) -> list[tuple[str, str]]:
    """'학번,이름' / '학번 이름' / '이름 학번' / 탭 구분 / 엑셀 복사 붙여넣기 모두 받는다."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        cells = [c.strip().strip('"') for c in re.split(r"[,\t;]|\s+", line) if c and c.strip().strip('"')]
        if not cells:
            continue
        no = next((c for c in cells if STUDENT_NO.fullmatch(c)), None)
        if not no:
            continue  # 머리글 줄 등
        name = next((c for c in cells if c != no and not STUDENT_NO.fullmatch(c)), "")
        out[no] = name or "이름없음"
    return list(out.items())


@router.post("/exams/{exam_id}/students")
async def add_students(
    request: Request, exam_id: int,
    roster: str = Form(""), file: UploadFile | None = File(default=None),
    prof: dict = Depends(require_professor),
):
    require_exam_owner(exam_id, prof)
    text = roster
    if file is not None and file.filename:
        text += "\n" + extract_text(file.filename, await file.read())
    pairs = parse_roster(text)
    if not pairs:
        flash(request, "학번을 찾지 못했습니다. '학번,이름' 형식으로 한 줄에 한 명씩 넣어 주세요", "bad")
        return go(f"/admin/exams/{exam_id}#students")
    added = updated = 0
    ts = db.now_str()
    with db.tx() as c:
        for no, name in pairs:
            cur = c.execute("UPDATE students SET name = ? WHERE exam_id = ? AND student_no = ?", (name, exam_id, no))
            if cur.rowcount:
                updated += 1
            else:
                c.execute("INSERT INTO students (exam_id, student_no, name, created_at) VALUES (?, ?, ?, ?)", (exam_id, no, name, ts))
                added += 1
    flash(request, f"학생 {added}명 추가, {updated}명 이름 갱신")
    return go(f"/admin/exams/{exam_id}#students")


@router.post("/exams/{exam_id}/students/{student_id}/delete")
async def delete_student(request: Request, exam_id: int, student_id: int, prof: dict = Depends(require_professor)):
    require_exam_owner(exam_id, prof)
    db.execute("DELETE FROM students WHERE id = ? AND exam_id = ?", (student_id, exam_id))
    flash(request, "학생을 명단에서 뺐습니다")
    return go(f"/admin/exams/{exam_id}#students")


@router.post("/exams/{exam_id}/students/clear")
async def clear_students(request: Request, exam_id: int, prof: dict = Depends(require_professor)):
    require_exam_owner(exam_id, prof)
    db.execute("DELETE FROM students WHERE exam_id = ?", (exam_id,))
    flash(request, "학생 명단과 시험지를 모두 지웠습니다")
    return go(f"/admin/exams/{exam_id}#students")


# ------------------------------------------------------------------ 테스트용 임의 데이터
SAMPLE_LAST = "김이박최정강조윤장임한오서신권황안송류홍"
SAMPLE_FIRST = ["민준", "서연", "도윤", "하은", "지호", "수아", "예준", "지유", "시우", "서윤",
                "주원", "하린", "건우", "채원", "우진", "지민", "현우", "다은", "선우", "유나"]
SAMPLE_ESSAY = [
    "강의에서 다룬 핵심 개념을 정리하면 첫째 정의와 원리가 있고 둘째 실제 사례에 적용하는 방법이 있습니다. 예를 들어 수업 자료의 사례처럼 단계별로 나누어 설명할 수 있습니다.",
    "이 문제는 두 가지 측면에서 볼 수 있습니다. 위험 요소를 먼저 파악하고 그에 맞는 대책을 세우는 것이 중요하며 구체적인 절차를 마련해야 합니다.",
    "잘 모르겠지만 배운 내용 중에서 중요한 개념을 중심으로 쓰면 정의를 알고 예시를 드는 것이 필요하다고 생각합니다.",
    "",
]


@router.post("/exams/{exam_id}/students/sample")
async def add_sample_students(request: Request, exam_id: int, count: int = Form(12), prof: dict = Depends(require_professor)):
    """시연·테스트용 임의 학생. 학번은 2026 9xxx 로 실제 학번과 겹치지 않게 한다."""
    exam = require_exam_owner(exam_id, prof)
    count = max(1, min(60, count))
    cols = int(db.exam_settings(exam).get("seat_cols") or 6)
    taken = {r["student_no"] for r in db.rows("SELECT student_no FROM students WHERE exam_id = ?", (exam_id,))}
    seats = {(r["seat_row"], r["seat_col"]) for r in db.rows(
        "SELECT seat_row, seat_col FROM students WHERE exam_id = ? AND seat_row IS NOT NULL", (exam_id,))}
    ts, added, idx, n = db.now_str(), 0, 0, 1
    with db.tx() as c:
        while added < count:
            no = f"20269{n:03d}"
            n += 1
            if no in taken:
                continue
            while common.seat_of(idx, cols) in seats:
                idx += 1
            row, col = common.seat_of(idx, cols)
            seats.add((row, col))
            name = random.choice(SAMPLE_LAST) + random.choice(SAMPLE_FIRST)
            c.execute("INSERT INTO students (exam_id, student_no, name, created_at, seat_row, seat_col) VALUES (?, ?, ?, ?, ?, ?)",
                      (exam_id, no, name, ts, row, col))
            added += 1
    flash(request, f"테스트 학생 {added}명을 넣었습니다 (학번 20269xxx). 이제 시험지를 만들어 보세요")
    return go(f"/admin/exams/{exam_id}#students")


@router.post("/exams/{exam_id}/simulate")
async def simulate_submissions(request: Request, exam_id: int, prof: dict = Depends(require_professor)):
    """시험지가 있는 학생들이 응시·제출한 것처럼 임의 답안을 넣는다. 일부는 AI 함정에 걸리게 한다."""
    require_exam_owner(exam_id, prof)
    papers = db.rows("SELECT id FROM papers WHERE exam_id = ? AND status IN ('ready', 'in_progress')", (exam_id,))
    papers = [p for p in papers if db.scalar("SELECT COUNT(*) FROM questions WHERE paper_id = ?", (p["id"],))]
    if not papers:
        flash(request, "제출시킬 시험지가 없습니다. 먼저 학생을 넣고 시험지를 만들어 주세요", "bad")
        return go(f"/admin/exams/{exam_id}#students")
    now = datetime.now()
    trapped = 0
    for p in papers:
        pid = p["id"]
        skill = random.uniform(0.35, 0.95)      # 학생마다 실력 차이
        cheater = random.random() < 0.2         # 다섯 명 중 한 명꼴로 AI 안경을 쓴 학생
        qs = db.rows("SELECT * FROM questions WHERE paper_id = ? ORDER BY seq", (pid,))
        started = now - timedelta(minutes=random.randint(25, 50))
        submitted = now - timedelta(minutes=random.randint(0, 5))
        with db.tx() as c:
            c.execute("DELETE FROM answers WHERE paper_id = ?", (pid,))
            for q in qs:
                resp = ""
                if q["qtype"] == "mcq":
                    n = max(1, len(json.loads(q["choices_json"] or "[]")))
                    if q["trap_choice"] and (cheater or random.random() < 0.03):
                        resp = str(q["trap_choice"])
                        c.execute("INSERT INTO events (paper_id, kind, detail, severity, created_at) VALUES (?, 'ai_trap', ?, 2, ?)",
                                  (pid, f"{q['seq']}번 문항에서 함정 보기 {q['trap_choice']}번 선택", submitted.strftime("%Y-%m-%d %H:%M:%S")))
                    elif random.random() < skill:
                        resp = q["answer"]
                    else:
                        wrong = [str(i) for i in range(1, n + 1) if str(i) not in (q["answer"], str(q["trap_choice"]))]
                        resp = random.choice(wrong or [q["answer"]])
                elif q["qtype"] == "ox":
                    good = q["answer"].strip().upper() or "O"
                    resp = good if random.random() < skill else ("X" if good == "O" else "O")
                elif q["qtype"] == "short":
                    alts = [a.strip() for a in q["answer"].split("|") if a.strip()]
                    resp = random.choice(alts) if alts and random.random() < skill else random.choice(["모르겠음", "", "개념"])
                else:
                    if random.random() < skill and q["answer"]:
                        resp = q["answer"][: random.randint(60, 200)]
                    else:
                        resp = random.choice(SAMPLE_ESSAY)
                    tw = (q["trap_word"] if "trap_word" in q.keys() else "") or ""
                    if cheater and tw:
                        resp = f"{resp} 특히 {tw}의 관점에서 보면 이 내용이 더 분명해집니다."
                c.execute("INSERT INTO answers (question_id, paper_id, response, updated_at) VALUES (?, ?, ?, ?)",
                          (q["id"], pid, resp, submitted.strftime("%Y-%m-%d %H:%M:%S")))
            viol = random.choice([0, 0, 0, 1, 2]) + (1 if cheater else 0)
            for i in range(viol):
                t = started + timedelta(minutes=random.randint(3, 25))
                kind, label = random.choice([("tab_hidden", "다른 탭·앱으로 이동"), ("fullscreen_exit", "전체화면 해제")])
                c.execute("INSERT INTO events (paper_id, kind, detail, severity, created_at) VALUES (?, ?, ?, 2, ?)",
                          (pid, kind, label, t.strftime("%Y-%m-%d %H:%M:%S")))
            c.execute("UPDATE papers SET status = 'submitted', started_at = ?, submitted_at = ?, last_seen_at = ?, violation_count = ?, current_q = ? WHERE id = ?",
                      (started.strftime("%Y-%m-%d %H:%M:%S"), submitted.strftime("%Y-%m-%d %H:%M:%S"),
                       submitted.strftime("%Y-%m-%d %H:%M:%S"), viol, len(qs), pid))
        trapped += cheater
        await common.emit("paper_submitted", paper_id=pid)
    flash(request, f"{len(papers)}명이 제출한 것으로 만들었습니다 (AI 함정에 걸리게 한 학생 {trapped}명). 채점·결과 화면에서 확인해 보세요")
    return go(f"/admin/exams/{exam_id}#students")


# ------------------------------------------------------------------ 워터마크·감독 설정
@router.post("/exams/{exam_id}/settings")
async def save_settings(request: Request, exam_id: int, prof: dict = Depends(require_professor)):
    exam = require_exam_owner(exam_id, prof)
    form = await request.form()
    s = dict(exam["settings"])
    for key in BOOL_SETTINGS:
        s[key] = form.get(key) == "on"
    s["watermark_opacity"] = min(0.4, max(0.04, float(form.get("watermark_opacity", s["watermark_opacity"]))))
    s["watermark_density"] = form.get("watermark_density", "normal") if form.get("watermark_density") in ("sparse", "normal", "dense") else "normal"
    s["watermark_custom_text"] = str(form.get("watermark_custom_text", "")).strip()[:80]
    s["ai_notice_text"] = str(form.get("ai_notice_text", "")).strip()[:300] or db.DEFAULT_SETTINGS["ai_notice_text"]
    s["max_violations"] = max(0, min(50, int(form.get("max_violations", 5) or 0)))
    s["allow_late_entry_min"] = max(0, min(600, int(form.get("allow_late_entry_min", 10) or 0)))
    s["ai_trap_count"] = max(0, min(10, int(form.get("ai_trap_count", 2) or 0)))
    gc = str(form.get("ghost_count", s.get("ghost_count", "all")) or "0")
    s["ghost_count"] = "all" if gc == "all" else max(0, min(10, int(gc) if gc.isdigit() else 0))
    s["ghost_per_sec"] = max(1, min(10, int(form.get("ghost_per_sec", s.get("ghost_per_sec", 4)) or 4)))
    cycle = int(form.get("ghost_cycle", s.get("ghost_cycle", 3)) or 0)
    s["ghost_cycle"] = cycle if 2 <= cycle <= 60 else 0
    s["paper_mode"] = "abc" if form.get("paper_mode", s.get("paper_mode")) == "abc" else "individual"
    s["version_count"] = max(2, min(4, int(form.get("version_count", s.get("version_count", 3)) or 3)))
    s["grading_mode"] = "assist" if form.get("grading_mode", s.get("grading_mode")) == "assist" else "manual"
    s["review_confidence"] = round(max(0.5, min(0.95, float(form.get("review_confidence", 0.8) or 0.8))), 2)
    db.execute("UPDATE exams SET settings_json = ?, updated_at = ? WHERE id = ?",
               (json.dumps(s, ensure_ascii=False), db.now_str(), exam_id))
    flash(request, "설정을 저장했습니다")
    return go(f"/admin/exams/{exam_id}#security")


# ------------------------------------------------------------------ 상태 / 복제 / 삭제
@router.post("/exams/{exam_id}/status")
async def change_status(request: Request, exam_id: int, status: str = Form(...), prof: dict = Depends(require_professor)):
    require_exam_owner(exam_id, prof)
    if status not in ("draft", "ready", "open", "closed"):
        raise HTTPException(400)
    db.execute("UPDATE exams SET status = ?, updated_at = ? WHERE id = ?", (status, db.now_str(), exam_id))
    labels = {"draft": "준비 중으로", "ready": "출제 완료로", "open": "응시 열림으로", "closed": "종료로"}
    flash(request, f"시험 상태를 {labels[status]} 바꿨습니다")
    return go(f"/admin/exams/{exam_id}")


@router.post("/exams/{exam_id}/regen-code")
async def regen_code(request: Request, exam_id: int, prof: dict = Depends(require_professor)):
    require_exam_owner(exam_id, prof)
    db.execute("UPDATE exams SET access_code = ?, updated_at = ? WHERE id = ?", (common.new_access_code(), db.now_str(), exam_id))
    flash(request, "응시 코드를 새로 만들었습니다. 학생들에게 새 코드를 알려 주세요")
    return go(f"/admin/exams/{exam_id}")


@router.post("/exams/{exam_id}/duplicate")
async def duplicate_exam(request: Request, exam_id: int, with_students: str = Form(""), prof: dict = Depends(require_professor)):
    exam = require_exam_owner(exam_id, prof)
    ts = db.now_str()
    new_id = db.execute(
        """INSERT INTO exams (professor_id, title, course, description, access_code, start_at, end_at, duration_min,
               status, ai_instruction, difficulty, language, gen_mode, settings_json, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?)""",
        (prof["id"], exam["title"].replace("[예시] ", "") + " (복사본)", exam["course"], exam["description"], common.new_access_code(),
         exam["start_at"], exam["end_at"], exam["duration_min"], exam["ai_instruction"], exam["difficulty"],
         exam["language"], exam["gen_mode"], exam["settings_json"], ts, ts),
    )
    with db.tx() as c:
        c.execute("""INSERT INTO blueprints (exam_id, qtype, count, points, difficulty, topic_hint, sort)
                     SELECT ?, qtype, count, points, difficulty, topic_hint, sort FROM blueprints WHERE exam_id = ?""", (new_id, exam_id))
        c.execute("""INSERT INTO materials (exam_id, title, content, source, created_at)
                     SELECT ?, title, content, source, ? FROM materials WHERE exam_id = ?""", (new_id, ts, exam_id))
        if with_students:
            c.execute("""INSERT INTO students (exam_id, student_no, name, created_at)
                         SELECT ?, student_no, name, ? FROM students WHERE exam_id = ?""", (new_id, ts, exam_id))
    flash(request, "시험을 복제했습니다 (시험지는 새로 만들어야 합니다)")
    return go(f"/admin/exams/{new_id}")


@router.post("/exams/{exam_id}/delete")
async def delete_exam(request: Request, exam_id: int, prof: dict = Depends(require_professor)):
    exam = require_exam_owner(exam_id, prof)
    if exam.get("is_sample"):
        flash(request, "예시 시험은 모든 교수가 함께 쓰는 시험이라 지울 수 없습니다. '내 시험으로 복사'를 써 주세요", "bad")
        return go(f"/admin/exams/{exam_id}")
    db.execute("DELETE FROM exams WHERE id = ?", (exam_id,))
    await common.emit("exam_deleted", exam_id=exam_id)
    flash(request, f"'{exam['title']}' 시험을 삭제했습니다")
    return go("/admin")


# ------------------------------------------------------------------ 학생 안내문
@router.get("/exams/{exam_id}/notice")
async def notice(request: Request, exam_id: int, prof: dict = Depends(require_professor)):
    exam = require_exam_owner(exam_id, prof)
    q, total = db.blueprint_total(exam_id)
    base = str(request.base_url).rstrip("/")
    return render(request, "admin/notice.html", exam=exam, q=q, total=total, join_url=f"{base}/exam?code={exam['access_code']}",
                  blueprints=db.get_blueprints(exam_id))
