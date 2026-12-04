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
from markupsafe import Markup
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
