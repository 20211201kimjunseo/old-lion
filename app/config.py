"""환경설정. .env 파일을 읽어서 환경변수로 넣는다 (python-dotenv 없이)."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_env_file() -> None:
    env_path = ROOT / ".env"
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env_file()


def env(key: str, default: str = "") -> str:
    return os.environ.get(key, default)


SITE_NAME = env("SITE_NAME", "FairTest")          # 화면에 나오는 서비스 이름
SITE_TAGLINE = env("SITE_TAGLINE", "AI 시대의 공정한 시험")

SECRET_KEY = env("SECRET_KEY", "dev-secret-change-me")
DB_PATH = ROOT / env("DB_PATH", "data/oldlion.db")

ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY")
# 중계 서비스 주소. 타임리(Timely) 연동 키(tgpt_ 로 시작)는 비워 두면 타임리 주소로 보낸다.
# 셸에 깔린 ANTHROPIC_BASE_URL 과 섞이지 않게 이 앱 전용 이름을 쓴다.
TIMELY_BASE_URL = "https://hello.timelyai.io/api/v2/chat/direct/anthropic"
LLM_BASE_URL = env("LLM_BASE_URL") or (TIMELY_BASE_URL if ANTHROPIC_API_KEY.startswith("tgpt_") else "")
LLM_MODEL = env("LLM_MODEL", "claude-opus-5-5")
LLM_EFFORT = env("LLM_EFFORT", "high")
LLM_CONCURRENCY = int(env("LLM_CONCURRENCY", "6"))

ADMIN_USERNAME = env("ADMIN_USERNAME", "prof")
ADMIN_PASSWORD = env("ADMIN_PASSWORD", "prof1234")
ADMIN_NAME = env("ADMIN_NAME", "김교수")
