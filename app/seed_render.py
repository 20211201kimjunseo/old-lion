"""배포 서버 시작 전 실행:  python -m app.seed_render

DB 가 비어 있을 때만 예시 시험(SAMPLE)·AI 촬영 테스트(AITEST)·10문항 테스트(TEST10)와
발표 시연용 응시 결과(app.seed_demo, 학번 20268xxx)를 넣는다.
Render 무료 플랜은 재시작·재배포 때 파일이 지워지므로, 매번 이 세 시험이 다시 만들어진다.
(디스크를 붙인 유료 플랜이면 처음 한 번만 넣고 이후엔 그대로 둔다)
"""
from . import db


def main() -> None:
    db.init_db()
    if db.scalar("SELECT COUNT(*) FROM exams"):
        print("기존 데이터가 있어 시드를 건너뜁니다")
        return
    from . import seed, seed_aitest, seed_demo, seed_test10
    for mod in (seed, seed_aitest, seed_test10, seed_demo):   # seed_demo: 발표용 응시 결과 (결과 화면이 비지 않게)
        mod.seed()


if __name__ == "__main__":
    main()
