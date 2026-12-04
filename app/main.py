"""앱 진입점. 기능 폴더(app/features/*)를 자동으로 찾아서 붙인다."""
import importlib
import pkgutil
from contextlib import asynccontextmanager

from fastapi import FastAPI, Form, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from . import common, config, db, llm
from .common import APP_DIR, LoginRequired, StudentRequired, render

LOADED_FEATURES: list[str] = []


def ensure_admin() -> None:
    if not db.scalar("SELECT 1 FROM professors WHERE username = ?", (config.ADMIN_USERNAME,)):
        db.execute(
            "INSERT INTO professors (username, password_hash, name, created_at) VALUES (?, ?, ?, ?)",
            (config.ADMIN_USERNAME, common.hash_password(config.ADMIN_PASSWORD), config.ADMIN_NAME, db.now_str()),
        )


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    ensure_admin()
    yield


app = FastAPI(title=f"{config.SITE_NAME} · {config.SITE_TAGLINE}", lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=config.SECRET_KEY, max_age=60 * 60 * 12, same_site="lax")


def load_features() -> None:
    """app/features/<이름>/router.py 의 router 를 붙이고, static 폴더가 있으면 /static/<이름> 으로 연다."""
    features_dir = APP_DIR / "features"
    for info in sorted(pkgutil.iter_modules([str(features_dir)]), key=lambda m: m.name):
        if not info.ispkg:
            continue
        try:
            module = importlib.import_module(f"app.features.{info.name}.router")
        except ModuleNotFoundError as exc:
            if exc.name == f"app.features.{info.name}.router":
                continue
            raise
        app.include_router(module.router)
        static_dir = features_dir / info.name / "static"
        if static_dir.is_dir():
            app.mount(f"/static/{info.name}", StaticFiles(directory=static_dir), name=f"static-{info.name}")
        LOADED_FEATURES.append(info.name)
    print(f"[{config.SITE_NAME}] 불러온 기능: {', '.join(LOADED_FEATURES) or '(없음)'}")


load_features()
# 공용 /static 은 기능별 /static/<이름> 보다 뒤에 붙여야 기능 static 이 가려지지 않는다
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")


# ---------------------------------------------------------------- 예외 → 이동
@app.exception_handler(LoginRequired)
async def _login_required(request: Request, _: LoginRequired):
    return RedirectResponse(f"/login?next={request.url.path}", status_code=303)


@app.exception_handler(StudentRequired)
async def _student_required(request: Request, _: StudentRequired):
    return RedirectResponse("/exam", status_code=303)


# ---------------------------------------------------------------- 공통 화면
@app.get("/")
async def home(request: Request):
    if request.session.get("professor_id"):
        return RedirectResponse("/admin", status_code=303)
    return render(request, "home.html")


@app.get("/login")
async def login_page(request: Request, next: str = "/admin"):
    return render(request, "login.html", next=next, error=None)


@app.post("/login")
async def login(request: Request, username: str = Form(...), password: str = Form(...), next: str = Form("/admin")):
    prof = db.row("SELECT * FROM professors WHERE username = ?", (username.strip(),))
    if not prof or not common.verify_password(password, prof["password_hash"]):
        return render(request, "login.html", next=next, error="아이디 또는 비밀번호가 맞지 않습니다")
    request.session.clear()
    request.session["professor_id"] = prof["id"]
    if not next.startswith("/") or next.startswith("//"):
        next = "/admin"
    return RedirectResponse(next, status_code=303)


@app.get("/signup")
async def signup_page(request: Request):
    return render(request, "signup.html", error=None)


@app.post("/signup")
async def signup(request: Request, username: str = Form(...), password: str = Form(...), name: str = Form(...)):
    username = username.strip()
    if len(username) < 3 or len(password) < 6:
        return render(request, "signup.html", error="아이디는 3자, 비밀번호는 6자 이상")
    if db.scalar("SELECT 1 FROM professors WHERE username = ?", (username,)):
        return render(request, "signup.html", error="이미 있는 아이디입니다")
    pid = db.execute(
        "INSERT INTO professors (username, password_hash, name, created_at) VALUES (?, ?, ?, ?)",
        (username, common.hash_password(password), name.strip(), db.now_str()),
    )
    request.session.clear()
    request.session["professor_id"] = pid
    return RedirectResponse("/admin", status_code=303)


@app.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=303)


@app.get("/health")
async def health():
    return {"ok": True, "features": LOADED_FEATURES, "llm": llm.mode_label()}
