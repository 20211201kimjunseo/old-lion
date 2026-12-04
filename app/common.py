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
import secrets
import string
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from fastapi import Request
from fastapi.templating import Jinja2Templates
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
    if not exam or exam["professor_id"] != prof["id"]:
        raise HTTPException(404, "시험을 찾을 수 없습니다")
    return exam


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


NAV_ITEMS: list[NavItem] = []
EXAM_ACTIONS: list[ExamAction] = []
_HOOKS: dict[str, list[Callable[..., Any]]] = {}


def register_nav(label: str, href: str, order: int = 50) -> None:
    NAV_ITEMS.append(NavItem(label, href, order))
    NAV_ITEMS.sort(key=lambda n: n.order)


def register_exam_action(label: str, href: str, description: str = "", order: int = 50, primary: bool = False) -> None:
    EXAM_ACTIONS.append(ExamAction(label, href, description, order, primary))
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

