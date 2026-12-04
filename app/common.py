"""모든 기능이 같이 쓰는 것: 템플릿, 로그인 확인, 시간 계산, 기능 간 연결(registry/hooks).

기능끼리 서로 import 하지 않게 하는 게 핵심이다.
  - 다른 기능 화면으로 가는 버튼   → register_exam_action()
  - 다른 기능이 할 일을 알리기     → emit("paper_submitted", paper_id=...)
  - 그 알림을 받기                 → @on("paper_submitted")
이렇게 하면 PR 을 어떤 순서로 합쳐도 깨지지 않는다.
"""
import hashlib
import hmac
import inspect
import json
import random
import re
import secrets
import string
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from fastapi import Request
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from jinja2 import ChoiceLoader, FileSystemLoader

from . import config, db

APP_DIR = Path(__file__).resolve().parent

# ---------------------------------------------------------------- templates
# app/templates 와 app/features/*/templates 를 모두 찾는다.
_template_dirs = [str(APP_DIR / "templates")] + [
    str(p) for p in sorted((APP_DIR / "features").glob("*/templates")) if p.is_dir()
]
templates = Jinja2Templates(directory=_template_dirs[0])
templates.env.loader = ChoiceLoader([FileSystemLoader(d) for d in _template_dirs])


def fmt_dt(value: str | None, pattern: str = "%m/%d %H:%M") -> str:
    if not value:
        return "-"
    try:
        return parse_dt(value).strftime(pattern)
    except ValueError:
        return value


def fmt_score(value: Any) -> str:
    if value is None:
        return "-"
    v = float(value)
    return str(int(v)) if v.is_integer() else f"{v:.1f}"


templates.env.filters["dt"] = fmt_dt
templates.env.filters["score"] = fmt_score
templates.env.globals["QTYPE_LABELS"] = db.QTYPE_LABELS
templates.env.globals["SITE_NAME"] = config.SITE_NAME
templates.env.globals["SAMPLE_CODE"] = "SAMPLE"
templates.env.globals["SITE_TAGLINE"] = config.SITE_TAGLINE
templates.env.globals["DIFFICULTY_LABELS"] = db.DIFFICULTY_LABELS


def render(request: Request, name: str, **ctx: Any):
    ctx.setdefault("professor", current_professor(request))
    ctx.setdefault("nav_items", NAV_ITEMS)
    ctx.setdefault("flash", pop_flash(request))
    return templates.TemplateResponse(request, name, ctx)


def flash(request: Request, message: str, kind: str = "ok") -> None:
    request.session["flash"] = {"message": message, "kind": kind}


def pop_flash(request: Request) -> dict | None:
    return request.session.pop("flash", None)


# ---------------------------------------------------------------- 시간
def parse_dt(value: str) -> datetime:
    value = value.replace(" ", "T")
    for pattern in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(value[:19] if len(value) > 16 else value, pattern)
        except ValueError:
            continue
    raise ValueError(f"시간 형식 오류: {value}")


def exam_phase(exam: dict, now: datetime | None = None) -> str:
    """before | open | after  (교수가 수동으로 닫으면 after)"""
    now = now or datetime.now()
    if exam["status"] == "closed":
        return "after"
    start, end = parse_dt(exam["start_at"]), parse_dt(exam["end_at"])
    if now < start:
        return "before"
    if now > end:
        return "after"
    return "open"


PHASE_LABELS = {"before": "시작 전", "open": "진행 중", "after": "종료"}
templates.env.globals["PHASE_LABELS"] = PHASE_LABELS

# ---------------------------------------------------------------- A·B·C안 · 좌석
VERSION_LETTERS = "ABCD"


def seat_of(index: int, cols: int) -> tuple[int, int]:
    """학번 순 index(0부터)를 좌석 (줄, 번)으로. 좌석 배치표가 없을 때 쓴다."""
    cols = max(1, cols)
    return index // cols + 1, index % cols + 1


def seat_version(row: int, col: int, count: int) -> str:
    """(줄 + 번) 을 안 개수로 나눈 나머지 → 좌우·앞뒤 자리는 항상 다른 안"""
    count = max(2, min(len(VERSION_LETTERS), count))
    return VERSION_LETTERS[(row + col) % count]


templates.env.globals["VERSION_LETTERS"] = VERSION_LETTERS
templates.env.globals["exam_phase"] = exam_phase


# ---------------------------------------------------------------- 코드 생성
def random_code(length: int = 6, alphabet: str = string.ascii_uppercase + string.digits) -> str:
    # 헷갈리는 글자(0/O, 1/I) 제외
    alphabet = "".join(ch for ch in alphabet if ch not in "0O1IL")
    return "".join(secrets.choice(alphabet) for _ in range(length))


def new_access_code() -> str:
    while True:
        code = random_code(6)
        if not db.scalar("SELECT 1 FROM exams WHERE access_code = ?", (code,)):
            return code


def new_trace_code() -> str:
    while True:
        code = random_code(5)
        if not db.scalar("SELECT 1 FROM papers WHERE trace_code = ?", (code,)):
            return code


# ---------------------------------------------------------------- 비밀번호
def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(8)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 120_000).hex()
    return f"{salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, _ = stored.split("$", 1)
    except ValueError:
        return False
    return hmac.compare_digest(hash_password(password, salt), stored)


# ---------------------------------------------------------------- 로그인
class LoginRequired(Exception):
    """교수 로그인이 필요한 화면에서 던지면 main.py 가 /login 으로 보낸다."""


class StudentRequired(Exception):
    """학생 입장이 필요한 화면에서 던지면 main.py 가 시험 입장 화면으로 보낸다."""


def current_professor(request: Request) -> dict | None:
    pid = request.session.get("professor_id")
    if not pid:
        return None
    return db.row("SELECT id, username, name FROM professors WHERE id = ?", (pid,))


def require_professor(request: Request) -> dict:
    """FastAPI Depends 로 쓴다: prof: dict = Depends(require_professor)"""
    prof = current_professor(request)
    if not prof:
        raise LoginRequired()
    return prof


def require_exam_owner(exam_id: int, prof: dict) -> dict:
    from fastapi import HTTPException

    exam = db.get_exam(exam_id)
    # 예시 시험은 모든 교수가 함께 본다 (내 시험이 아니어도 열람·체험 가능)
    if not exam or (exam["professor_id"] != prof["id"] and not exam.get("is_sample")):
        raise HTTPException(404, "시험을 찾을 수 없습니다")
    return exam


# ---------- 예시 시험 ----------
SAMPLE_CODE = "SAMPLE"   # 예시 시험 응시 코드 (누구나 체험)


def join_sample_exam(exam: dict, student_no: str, name: str) -> dict | None:
    """예시 시험은 명단에 없어도 들어올 수 있다. 학생을 만들고, 이미 만들어 둔 같은 안의 시험지를
    그대로 복사해 준다 (AI 를 다시 부르지 않아 바로 응시 가능). 복사할 시험지가 없으면 None."""
    ts = db.now_str()
    student = db.row("SELECT * FROM students WHERE exam_id = ? AND student_no = ?", (exam["id"], student_no))
    if student is None:
        cols = int(exam["settings"].get("seat_cols") or 6)
        n = db.scalar("SELECT COUNT(*) FROM students WHERE exam_id = ?", (exam["id"],)) or 0
        row, col = seat_of(n, cols)
        sid = db.execute("INSERT INTO students (exam_id, student_no, name, created_at, seat_row, seat_col) VALUES (?, ?, ?, ?, ?, ?)",
                         (exam["id"], student_no, name, ts, row, col))
        student = db.row("SELECT * FROM students WHERE id = ?", (sid,))
    paper = db.row("SELECT * FROM papers WHERE exam_id = ? AND student_id = ?", (exam["id"], student["id"]))
    if paper and db.scalar("SELECT COUNT(*) FROM questions WHERE paper_id = ?", (paper["id"],)):
        return paper
    count = int(exam["settings"].get("version_count") or 3)
    want = seat_version(student["seat_row"] or 1, student["seat_col"] or 1, count)
    tmpl = db.row("""SELECT p.id, p.version FROM papers p WHERE p.exam_id = ? AND p.student_id != ? AND p.version = ?
                       AND EXISTS (SELECT 1 FROM questions q WHERE q.paper_id = p.id) ORDER BY RANDOM() LIMIT 1""",
                  (exam["id"], student["id"], want)) or db.row(
        """SELECT p.id, p.version FROM papers p WHERE p.exam_id = ? AND p.student_id != ?
             AND EXISTS (SELECT 1 FROM questions q WHERE q.paper_id = p.id) ORDER BY RANDOM() LIMIT 1""",
        (exam["id"], student["id"]))
    if not tmpl:
        return None
    with db.tx() as c:
        if paper:
            c.execute("DELETE FROM papers WHERE id = ?", (paper["id"],))
        cur = c.execute("INSERT INTO papers (exam_id, student_id, status, trace_code, created_at, version) VALUES (?, ?, 'ready', ?, ?, ?)",
                        (exam["id"], student["id"], new_trace_code(), ts, tmpl["version"]))
        pid = cur.lastrowid
        c.execute("""INSERT INTO questions (paper_id, seq, qtype, prompt, choices_json, answer, explanation, rubric, points, topic,
                         difficulty, trap_choice, trap_hint, common_key, trap_word, source, ai_check, swap_answer)
                     SELECT ?, seq, qtype, prompt, choices_json, answer, explanation, rubric, points, topic,
                         difficulty, trap_choice, trap_hint, common_key, trap_word, source, ai_check, swap_answer FROM questions WHERE paper_id = ?""",
                  (pid, tmpl["id"]))
    return db.row("SELECT * FROM papers WHERE id = ?", (pid,))


def reset_sample_paper(paper_id: int, student_id: int, name: str) -> None:
    """예시 시험은 이미 낸 학번으로 다시 들어오면 처음부터 다시 보게 한다 (답·기록을 비우고 새 추적 코드)."""
    with db.tx() as c:
        c.execute("DELETE FROM answers WHERE paper_id = ?", (paper_id,))
        c.execute("DELETE FROM events WHERE paper_id = ?", (paper_id,))
        c.execute("""UPDATE papers SET status = 'ready', trace_code = ?, started_at = NULL, submitted_at = NULL, last_seen_at = NULL,
                         violation_count = 0, current_q = 0, score = NULL, max_score = NULL, graded_at = NULL WHERE id = ?""",
                  (new_trace_code(), paper_id))
        c.execute("UPDATE students SET name = ? WHERE id = ?", (name, student_id))


# ---------------------------------------------------------------- 시간 분할 표시 · 가짜 문제 프레임
# 문제 글에서 {{4KB}} 처럼 감싼 부분은 학생 화면에서 '시간 분할'로 그린다:
# 무작위 점 두 프레임을 번갈아 보여 주되 글자 자리 점만 매번 뒤집는다. 눈은 두 프레임을 합쳐
# 회색 글자로 읽지만, 사진 한 장(한 프레임)에는 점 무늬만 남는다.
MARK_RE = re.compile(r"\{\{(.+?)\}\}")
_NUM_RE = re.compile(r"(?<![A-Za-z0-9_.{=])-?\d+(?:[.,]\d+)?(?:\s?(?:%|KB|MB|GB|TB|ms|Hz|kbps|Mbps|bit|비트|바이트|초|분|시간|개|명|번|회|배|층|칸|원|점|도|년|월|일|쪽))?(?![\d.])"
                     r"|(?<==)-?\d+(?:\.\d+)?")
TEMPORAL_AUTO_MAX = 3   # 자동 표시는 문항당 숫자 3곳까지


def unmark(text: str) -> str:
    """표시를 지운 원래 글 ({{원래|바뀐}} 은 원래 쪽)"""
    return MARK_RE.sub(lambda m: m.group(1).split("|")[0], text or "")


def swapped(text: str) -> str:
    """사진 한 장에 찍히는 '바뀐 문제' 글 ({{원래|바뀐}} 의 바뀐 쪽, 나머지 표시는 원래 글)"""
    return MARK_RE.sub(lambda m: m.group(1).split("|")[1] if "|" in m.group(1) else m.group(1), text or "")


def auto_mark(text: str, limit: int = TEMPORAL_AUTO_MAX) -> str:
    """교수가 {{ }} 로 직접 지정하지 않은 문항은 숫자·단위 앞에서부터 limit 곳을 자동 지정"""
    text = text or ""
    if MARK_RE.search(text):
        return text
    n = 0

    def rep(m: re.Match) -> str:
        nonlocal n
        if n >= limit:
            return m.group(0)
        n += 1
        return "{{" + m.group(0) + "}}"
    return _NUM_RE.sub(rep, text)


def temporal_text(text: str, settings: dict, auto: bool = True) -> str:
    """학생 화면에 보낼 글. 켜져 있으면 표시를 남기고(필요하면 숫자 자동 표시), 꺼져 있으면 표시를 지운다."""
    if not settings.get("temporal_enabled", True):
        return unmark(text)
    return auto_mark(text) if auto and settings.get("temporal_auto", True) else (text or "")


def camera_view(text: str, settings: dict, auto: bool = True) -> str:
    """사진 한 장에 남는 글: 시간 분할 부분은 □ 로 가려진다 (AI 풀이 검사가 카메라를 흉내 낼 때)"""
    # 단어 바꾸기 부분은 바뀐 단어가, 시간 분할 부분은 점 무늬(□)가 찍힌다
    return MARK_RE.sub(lambda m: m.group(1).split("|")[1] if "|" in m.group(1) else "□", temporal_text(text, settings, auto))


def tmark_html(text: str, settings: dict | None = None, auto: bool = True) -> Markup:
    """교수 화면: 시간 분할 부분을 형광펜으로 표시"""
    t = temporal_text(text, settings, auto) if settings is not None else (text or "")
    out, last = [], 0
    for m in MARK_RE.finditer(t):
        out.append(escape(t[last:m.start()]))
        real, _, fake = m.group(1).partition("|")
        if fake:
            out.append(Markup('<mark class="tmark swap" title="단어 바꾸기: 눈에는 원래 단어, 사진 한 장에는 바뀐 단어">') + escape(real)
                       + Markup('<small> → ') + escape(fake) + Markup("</small></mark>"))
        else:
            out.append(Markup('<mark class="tmark" title="시간 분할 표시: 사진 한 장에는 찍히지 않습니다">') + escape(real) + Markup("</mark>"))
        last = m.end()
    out.append(escape(t[last:]))
    return Markup("").join(out)


templates.env.filters["unmark"] = unmark
templates.env.filters["tmark"] = tmark_html

# 가짜 문제 프레임: 함정 보기가 있는 객관식 몇 문항에, 다른 문항을 '가짜 문제'로 한 프레임씩 번쩍 띄운다.
# 사람 눈엔 거의 안 보이지만 그 순간 찍힌 사진에는 가짜 문제가 담긴다. 가짜 문제의 정답 번호를
# 진짜 문항의 함정 보기 번호에 맞춰 두어, AI 답을 옮긴 학생은 함정 보기를 고르게 된다.
GHOST_FILLERS = ["위 보기 모두 해당하지 않는다", "주어진 조건만으로는 정할 수 없다", "둘 이상이 정답이다"]


def ghost_ids(paper_id: int, questions: list[dict], settings: dict) -> list[int]:
    if not settings.get("ghost_enabled", True):
        return []
    cands = [q for q in questions if q["qtype"] == "mcq" and q.get("trap_choice")]
    if settings.get("ghost_seqs"):   # 문항 번호를 직접 지정한 경우 (AI 촬영 테스트처럼 어느 문항인지 정해 둘 때)
        return [q["id"] for q in cands if q["seq"] in settings["ghost_seqs"]]
    rng = random.Random(f"ghost-{paper_id}")
    return [q["id"] for q in rng.sample(cands, min(int(settings.get("ghost_count", 2) or 0), len(cands)))]


def ghost_cards(paper_id: int, exam_id: int, questions: list[dict], settings: dict) -> dict[int, dict]:
    ids = ghost_ids(paper_id, questions, settings)
    if not ids:
        return {}
    pool = db.rows("""SELECT q.prompt, q.choices_json, q.answer, q.trap_choice FROM questions q JOIN papers p ON p.id = q.paper_id
                      WHERE p.exam_id = ? AND q.qtype = 'mcq'""", (exam_id,))
    rng = random.Random(f"ghost-src-{paper_id}")
    out: dict[int, dict] = {}
    for q in (q for q in questions if q["id"] in ids):
        src = [g for g in pool if unmark(g["prompt"]) != unmark(q["prompt"]) and str(g["answer"]).isdigit()]
        if not src:
            continue
        g = rng.choice(src)
        ch = [unmark(c) for c in json.loads(g["choices_json"] or "[]")]
        a = int(g["answer"])
        if not 1 <= a <= len(ch):
            continue
        wrong = [c for i, c in enumerate(ch, 1) if i != a and i != g["trap_choice"]]
        n, t = len(q["choices"]), int(q["trap_choice"])
        wrong = (wrong + [f for f in GHOST_FILLERS if f not in wrong])[: n - 1]
        wrong.insert(t - 1, ch[a - 1])   # 가짜 문제의 정답이 진짜 문항의 함정 보기 자리에 오게
        out[q["id"]] = {"prompt": unmark(g["prompt"]), "choices": wrong}
    return out


def current_paper_id(request: Request) -> int | None:
    return request.session.get("paper_id")


# ---------------------------------------------------------------- 기능 간 연결
@dataclass
class NavItem:
    label: str
    href: str
    order: int = 50


@dataclass
class ExamAction:
    """시험 상세 화면에 뜨는 버튼. href 의 {exam_id} 가 채워진다."""

    label: str
    href: str
    description: str = ""
    order: int = 50
    primary: bool = False
    icon: str = ""


NAV_ITEMS: list[NavItem] = []
EXAM_ACTIONS: list[ExamAction] = []
_HOOKS: dict[str, list[Callable[..., Any]]] = {}


def register_nav(label: str, href: str, order: int = 50) -> None:
    NAV_ITEMS.append(NavItem(label, href, order))
    NAV_ITEMS.sort(key=lambda n: n.order)


def register_exam_action(label: str, href: str, description: str = "", order: int = 50, primary: bool = False, icon: str = "") -> None:
    EXAM_ACTIONS.append(ExamAction(label, href, description, order, primary, icon))
    EXAM_ACTIONS.sort(key=lambda a: a.order)


def exam_actions_for(exam_id: int) -> list[dict]:
    return [
        {**a.__dict__, "href": a.href.format(exam_id=exam_id)}
        for a in EXAM_ACTIONS
    ]


templates.env.globals["exam_actions_for"] = exam_actions_for


def on(event: str):
    """@on("paper_submitted") 로 다른 기능의 알림을 받는다."""

    def deco(fn: Callable[..., Any]):
        _HOOKS.setdefault(event, []).append(fn)
        return fn

    return deco


async def emit(event: str, **kwargs: Any) -> None:
    """등록된 함수들을 차례로 부른다. 하나가 실패해도 나머지는 계속."""
    for fn in _HOOKS.get(event, []):
        try:
            result = fn(**kwargs)
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # noqa: BLE001
            print(f"[hook:{event}] {fn.__name__} 실패: {exc}")


# 이벤트 목록 (새로 만들면 여기 적어두기)
#   paper_submitted(paper_id)       학생이 제출함            → monitor 가 자동 채점
#   papers_generated(exam_id)       시험지 생성이 끝남
#   exam_deleted(exam_id)
EVENTS_DOC = ["paper_submitted", "papers_generated", "exam_deleted"]



# ---------- 아이콘 (Lucide 계열 선 아이콘, 이모지 대신) ----------
_ICON_PATHS = {
    "file": '<path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/><path d="M14 3v6h6"/><path d="M8 13h8M8 17h5"/>',
    "file-plus": '<path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/><path d="M14 3v6h6"/><path d="M12 12v6M9 15h6"/>',
    "shield": '<path d="M12 3l8 3v6c0 4.5-3.4 8.3-8 9-4.6-.7-8-4.5-8-9V6z"/>',
    "target": '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1.5"/>',
    "eye": '<path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>',
    "check-square": '<rect x="3" y="3" width="18" height="18" rx="3"/><path d="M8 12l3 3 5-6"/>',
    "check-circle": '<circle cx="12" cy="12" r="9"/><path d="M8 12l3 3 5-6"/>',
    "printer": '<path d="M6 9V3h12v6"/><rect x="3" y="9" width="18" height="8" rx="2"/><path d="M6 14h12v7H6z"/>',
    "bar-chart": '<path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/>',
    "users": '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c.6-3.6 3.2-6 6.5-6s5.9 2.4 6.5 6"/><path d="M16 4.5a3.5 3.5 0 0 1 0 7M18 14c2 .8 3.2 3 3.5 6"/>',
    "book": '<path d="M4 4.5A1.5 1.5 0 0 1 5.5 3H20v15H5.5A1.5 1.5 0 0 0 4 19.5z"/><path d="M4 19.5A1.5 1.5 0 0 0 5.5 21H20"/>',
    "inbox": '<path d="M3 13l3-8h12l3 8v6a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z"/><path d="M3 13h5l1.5 3h5L16 13h5"/>',
    "search": '<circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/>',
    "alert": '<path d="M12 3l10 18H2z"/><path d="M12 10v5M12 18h.01"/>',
    "edit": '<path d="M4 20h4L19 9l-4-4L4 16z"/><path d="M13.5 6.5l4 4"/>',
    "refresh": '<path d="M20 11a8 8 0 0 0-14.6-4.5L4 8"/><path d="M4 3v5h5"/><path d="M4 13a8 8 0 0 0 14.6 4.5L20 16"/><path d="M20 21v-5h-5"/>',
    "sliders": '<path d="M4 6h10M18 6h2M4 12h4M12 12h8M4 18h12M20 18h0"/><circle cx="16" cy="6" r="2"/><circle cx="10" cy="12" r="2"/><circle cx="18" cy="18" r="2"/>',
    "flask": '<path d="M9 3h6M10 3v6L4.5 18.5A1.6 1.6 0 0 0 6 21h12a1.6 1.6 0 0 0 1.5-2.5L14 9V3"/><path d="M7 15h10"/>',
    "send": '<path d="M22 2L11 13"/><path d="M22 2l-7 20-4-9-9-4z"/>',
    "clip": '<path d="M21 11l-8.5 8.5a5 5 0 0 1-7-7L14 4a3.5 3.5 0 0 1 5 5l-8.5 8.5a2 2 0 0 1-3-3L15 7"/>',
    "grid": '<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>',
}


def icon(name: str, size: int = 18, cls: str = "") -> Markup:
    body = _ICON_PATHS.get(name, _ICON_PATHS["file"])
    return Markup(
        f'<svg class="i {cls}" width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        f'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{body}</svg>'
    )


templates.env.globals["icon"] = icon
