"""프레임 테스트용 시험 2개 넣기:  python -m app.seed_frametest

  [프레임 테스트 1] 정상 vs 프레임 비교 (2문항)   응시 코드 FRAME2
      1번 정상 문제 / 2번 프레임 적용 문제(시간 분할 표시 + 가짜 문제 프레임)
  [프레임 테스트 2] 프레임 전체 적용 (20문항)     응시 코드 FRAME20
      AI 가 강의자료로 출제한 객관식 20문항 전부에 시간 분할 표시 + 가짜 문제 프레임

가짜 문제는 60프레임 중 1프레임 (60Hz 화면이면 1초에 한 번).
프레임 효과만 보이도록 나머지 장치(문항 머리말, AI 경고 띠, 유도 문구, 보기 섞기, 전체화면 강제)는 끈다.
학생은 명단 없이 아무 학번·이름으로 입장 (다시 들어오면 처음부터).
교수 로그인(.env ADMIN_USERNAME) 계정의 시험으로 만들고, 그 계정의 예전 시험은 지운다 (예시 시험 SAMPLE 은 남김).
"""
import asyncio
import json
import random
from datetime import datetime, timedelta

from . import common, config, db, llm
from .features.generator import service

BASE = {
    "temporal_enabled": True,
    "ghost_enabled": True,
    "ghost_cycle": 60,             # 진짜 59 : 가짜 1
    "ai_guard_enabled": False,
    "ai_notice_enabled": False,
    "ai_trap_enabled": False,
    "shuffle_choices": False,
    "require_fullscreen": False,
    "one_question_at_a_time": True,
    "paper_mode": "abc",
    "version_count": 1,
}

# 1번 정상: 표시 없음 / 2번 프레임: {{ }} 부분은 사진 한 장에 안 찍힘, 함정 보기 4번 = 가짜 문제의 정답 자리
TEST1 = [
    ("다음 중 지도학습에 해당하는 것은?",
     ["K-means 군집화", "PCA 차원 축소", "스팸 메일 분류", "보상 기반 게임 플레이 학습"], "3", 0),
    ("훈련 데이터 정확도가 {{98%}}, 검증 데이터 정확도가 {{61%}}인 모델에서 가장 의심되는 문제와 대응으로 옳은 것은?",
     ["과적합 - 드롭아웃·정규화 적용", "과소적합 - 층을 줄여 단순화", "데이터 누수 - 학습률을 크게 높임",
      "위 보기 모두 해당하지 않는다", "기울기 소실 - 시그모이드로 교체"], "1", 4),
]

MARK_SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {"seq": {"type": "integer"}, "spans": {"type": "array", "items": {"type": "string"}}},
        "required": ["seq", "spans"], "additionalProperties": False}}},
    "required": ["items"], "additionalProperties": False,
}
MARK_SYSTEM = ("시험 문항 글에서 정답을 고르는 데 꼭 필요한 핵심 부분(수치, 용어, 조건)을 문항마다 2~3곳 고른다. "
               "각 부분은 문항 글에 그대로 있는 2~12글자 문자열이어야 하고, 서로 겹치지 않아야 한다.")


def prof_id() -> int:
    prof = db.row("SELECT id FROM professors WHERE username = ?", (config.ADMIN_USERNAME,))
    return prof["id"] if prof else db.execute(
        "INSERT INTO professors (username, password_hash, name, created_at) VALUES (?, ?, ?, ?)",
        (config.ADMIN_USERNAME, common.hash_password(config.ADMIN_PASSWORD), config.ADMIN_NAME, db.now_str()))


def new_exam(pid: int, title: str, code: str, desc: str, settings: dict, n: int) -> int:
    now = datetime.now().replace(second=0, microsecond=0)
    ts = db.now_str()
    if db.scalar("SELECT 1 FROM exams WHERE access_code = ?", (code,)):
        code = common.new_access_code()
    eid = db.execute(
        """INSERT INTO exams (professor_id, title, course, description, access_code, start_at, end_at,
               duration_min, status, ai_instruction, difficulty, settings_json, created_at, updated_at)
           VALUES (?, ?, '인공지능개론', ?, ?, ?, ?, 60, 'open', '', 'mixed', ?, ?, ?)""",
        (pid, title, desc, code, (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"),
         (now + timedelta(days=90)).strftime("%Y-%m-%dT%H:%M"), json.dumps(settings, ensure_ascii=False), ts, ts))
    db.execute("UPDATE exams SET is_sample = 1 WHERE id = ?", (eid,))
    db.execute("INSERT INTO blueprints (exam_id, qtype, count, points, difficulty, sort) VALUES (?, 'mcq', ?, 5, 'mixed', 0)", (eid, n))
    return eid


def template_paper(eid: int) -> int:
    ts = db.now_str()
    sid = db.execute("INSERT INTO students (exam_id, student_no, name, created_at, seat_row, seat_col) VALUES (?, '00000000', '시험지 원본', ?, 1, 1)", (eid, ts))
    return db.execute("INSERT INTO papers (exam_id, student_id, status, trace_code, created_at, version) VALUES (?, ?, 'ready', ?, ?, 'A')",
                      (eid, sid, common.new_trace_code(), ts))


def insert_q(paper_id: int, seq: int, prompt: str, choices: list[str], answer: str, trap: int, explanation: str = "", topic: str = "") -> None:
    db.execute(
        """INSERT INTO questions (paper_id, seq, qtype, prompt, choices_json, answer, explanation, rubric, points,
               topic, difficulty, trap_choice, trap_hint, common_key, trap_word, source)
           VALUES (?, ?, 'mcq', ?, ?, ?, ?, '', 5, ?, 'mixed', ?, '', ?, '', '')""",
        (paper_id, seq, prompt, json.dumps(choices, ensure_ascii=False), answer, explanation, topic, trap or 0, f"ver:A:{seq}"))


def mark(prompt: str, spans: list[str]) -> str:
    for s in spans[:3]:
        s = s.strip()
        if s and s in prompt and "{{" not in s and f"{{{{{s}}}}}" not in prompt:
            prompt = prompt.replace(s, f"{{{{{s}}}}}", 1)
    return prompt


async def build_test2(eid: int, paper_id: int) -> int:
    exam, blueprints, _ = service.load(eid)
    materials = db.rows("SELECT title, content FROM materials WHERE exam_id = ?", (eid,))
    qs = await service.build_paper(exam, blueprints, materials, variant=1, total=1, focus=[], seed=f"{eid}-frame", traps=False)
    rng = random.Random(f"{eid}-trap")
    for q in qs:
        service.add_trap(q, rng)          # 가짜 문제의 정답이 들어갈 자리 (유도 문구는 안 깐다)
    data = await llm.complete_json(system=MARK_SYSTEM, effort="low", max_tokens=8000, schema=MARK_SCHEMA,
                                   user="\n".join(f"{i}. {q['prompt']}" for i, q in enumerate(qs, 1)))
    spans = {it["seq"]: it["spans"] for it in data.get("items", [])}
    marked = 0
    for seq, q in enumerate(qs, 1):
        p = mark(q["prompt"], spans.get(seq, []))
        marked += p != q["prompt"]
        insert_q(paper_id, seq, p, q["choices"], q["answer"], q["trap_choice"], q.get("explanation", ""), q.get("topic", ""))
    return marked


def seed() -> None:
    db.init_db()
    pid = prof_id()
    for old in db.rows("SELECT id, title FROM exams WHERE professor_id = ? AND access_code != ?", (pid, common.SAMPLE_CODE)):
        db.execute("DELETE FROM exams WHERE id = ?", (old["id"],))
        print(f"  지운 시험: {old['id']} {old['title']}")
    material = db.row("SELECT m.title, m.content FROM materials m JOIN exams e ON e.id = m.exam_id WHERE e.access_code = ?", (common.SAMPLE_CODE,))

    s1 = {**BASE, "temporal_auto": False, "ghost_seqs": [2]}
    e1 = new_exam(pid, "[프레임 테스트 1] 정상 vs 프레임 비교 (2문항)", "FRAME2", "1번 정상 문제, 2번 프레임 적용 문제.", s1, 2)
    p1 = template_paper(e1)
    for seq, (prompt, ch, ans, trap) in enumerate(TEST1, 1):
        insert_q(p1, seq, prompt, ch, ans, trap)

    s2 = {**BASE, "temporal_auto": True, "ghost_seqs": list(range(1, 21))}
    e2 = new_exam(pid, "[프레임 테스트 2] 프레임 전체 적용 (20문항)", "FRAME20", "AI 출제 객관식 20문항 전부 프레임 적용.", s2, 20)
    if material:
        db.execute("INSERT INTO materials (exam_id, title, content, created_at) VALUES (?, ?, ?, ?)",
                   (e2, material["title"], material["content"], db.now_str()))
    p2 = template_paper(e2)
    marked = asyncio.run(build_test2(e2, p2))

    for eid in (e1, e2):
        e = db.get_exam(eid)
        n = db.scalar("SELECT COUNT(*) FROM questions WHERE paper_id IN (SELECT id FROM papers WHERE exam_id = ?)", (eid,))
        print(f"{e['title']}  응시 코드 {e['access_code']}  문항 {n}")
    print(f"  20문항 중 핵심 부분 직접 표시된 문항: {marked}")


if __name__ == "__main__":
    seed()
