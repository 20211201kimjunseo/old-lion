"""프레임 테스트용 시험 2개 넣기:  python -m app.seed_frametest

  [프레임 테스트 1] 정상 vs 단어 바꾸기 비교 (2문항)   응시 코드 FRAME2
      1번 정상 문제 / 2번 단어 바꾸기 문제
  [프레임 테스트 2] 단어 바꾸기 전체 적용 (20문항)     응시 코드 FRAME20
      AI 가 강의자료로 출제한 객관식 20문항 전부에 단어 바꾸기

단어 바꾸기 {{원래|바뀐}}: 사람 눈에는 원래 문제가 보이고, 화면 사진 한 장에는 핵심 단어가 바뀐 문제가 찍힌다.
바뀐 문제의 정답(swap_answer)은 원래 정답과 다르므로, 그 번호를 고르면 'AI 함정'으로 기록된다.
효과만 비교되도록 나머지 장치(가짜 문제 프레임, 문항 머리말, AI 경고 띠, 유도 문구, 보기 섞기, 전체화면 강제)는 끈다.
학생은 명단 없이 아무 학번·이름으로 입장 (다시 들어오면 처음부터).
교수 로그인(.env ADMIN_USERNAME) 계정의 시험으로 만들고, 그 계정의 예전 시험은 지운다 (예시 시험 SAMPLE 은 남김).
"""
import asyncio
import json
from datetime import datetime, timedelta

from . import common, config, db, llm
from .features.generator import service

SETTINGS = {
    "temporal_enabled": True,
    "temporal_auto": False,
    "ghost_enabled": False,
    "ai_guard_enabled": False,
    "ai_notice_enabled": False,
    "ai_trap_enabled": False,
    "shuffle_choices": False,
    "require_fullscreen": False,
    "one_question_at_a_time": True,
    "paper_mode": "abc",
    "version_count": 1,
}

# (문항, 보기, 정답, 바뀐 문제의 정답)
TEST1 = [
    ("다음 중 지도학습에 해당하는 것은?",
     ["K-means 군집화", "PCA 차원 축소", "스팸 메일 분류", "보상 기반 게임 플레이 학습"], "3", ""),
    # 눈: 훈련 98% / 검증 61% → 과적합(1)   사진: 훈련 58% / 검증 57% → 과소적합(2)
    ("훈련 데이터 정확도가 {{98%|58%}}, 검증 데이터 정확도가 {{61%|57%}}인 모델에서 가장 의심되는 문제와 대응으로 옳은 것은?",
     ["과적합 - 드롭아웃·정규화 적용", "과소적합 - 모델을 키우고 더 오래 학습", "데이터 누수 - 학습률을 크게 높임",
      "기울기 소실 - 시그모이드로 교체"], "1", "2"),
]

SWAP_SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {"seq": {"type": "integer"}, "real": {"type": "string"}, "fake": {"type": "string"},
                       "fake_answer": {"type": "integer"}},
        "required": ["seq", "real", "fake", "fake_answer"], "additionalProperties": False}}},
    "required": ["items"], "additionalProperties": False,
}
SWAP_SYSTEM = """교수의 시험 출제를 돕는다. 객관식 문항마다 '변형 문항'을 하나씩 만든다.
변형 문항은 원래 문항 글에서 핵심 단어 하나만 바꾼 것으로, 같은 보기를 쓰지만 정답이 다른 보기가 된다.
- real: 원래 문항 글에 그대로 있는 부분 (2~10글자, 문항 글에서 한 번만 나오는 것)
- fake: 변형 문항에서 real 자리에 들어갈 말 (real 과 글자 수가 비슷하게, 2~10글자)
- fake_answer: 변형 문항의 정답 보기 번호 (1부터). 원래 정답과 달라야 하고, 변형 문항에서 그 보기만 정답이어야 한다.
보기는 바꾸지 않는다. 변형 문항도 자연스러운 문장이어야 한다."""


def prof_id() -> int:
    prof = db.row("SELECT id FROM professors WHERE username = ?", (config.ADMIN_USERNAME,))
    return prof["id"] if prof else db.execute(
        "INSERT INTO professors (username, password_hash, name, created_at) VALUES (?, ?, ?, ?)",
        (config.ADMIN_USERNAME, common.hash_password(config.ADMIN_PASSWORD), config.ADMIN_NAME, db.now_str()))


def new_exam(pid: int, title: str, code: str, desc: str, n: int) -> int:
    now = datetime.now().replace(second=0, microsecond=0)
    ts = db.now_str()
    if db.scalar("SELECT 1 FROM exams WHERE access_code = ?", (code,)):
        code = common.new_access_code()
    eid = db.execute(
        """INSERT INTO exams (professor_id, title, course, description, access_code, start_at, end_at,
               duration_min, status, ai_instruction, difficulty, settings_json, created_at, updated_at)
           VALUES (?, ?, '인공지능개론', ?, ?, ?, ?, 60, 'open', '', 'mixed', ?, ?, ?)""",
        (pid, title, desc, code, (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"),
         (now + timedelta(days=90)).strftime("%Y-%m-%dT%H:%M"), json.dumps(SETTINGS, ensure_ascii=False), ts, ts))
    db.execute("UPDATE exams SET is_sample = 1 WHERE id = ?", (eid,))
    db.execute("INSERT INTO blueprints (exam_id, qtype, count, points, difficulty, sort) VALUES (?, 'mcq', ?, 5, 'mixed', 0)", (eid, n))
    return eid


def template_paper(eid: int) -> int:
    ts = db.now_str()
    sid = db.execute("INSERT INTO students (exam_id, student_no, name, created_at, seat_row, seat_col) VALUES (?, '00000000', '시험지 원본', ?, 1, 1)", (eid, ts))
    return db.execute("INSERT INTO papers (exam_id, student_id, status, trace_code, created_at, version) VALUES (?, ?, 'ready', ?, ?, 'A')",
                      (eid, sid, common.new_trace_code(), ts))


def insert_q(paper_id: int, seq: int, prompt: str, choices: list[str], answer: str, swap: str, explanation: str = "", topic: str = "") -> None:
    db.execute(
        """INSERT INTO questions (paper_id, seq, qtype, prompt, choices_json, answer, explanation, rubric, points,
               topic, difficulty, trap_choice, trap_hint, common_key, trap_word, source, swap_answer)
           VALUES (?, ?, 'mcq', ?, ?, ?, ?, '', 5, ?, 'mixed', 0, '', ?, '', '', ?)""",
        (paper_id, seq, prompt, json.dumps(choices, ensure_ascii=False), answer, explanation, topic, f"ver:A:{seq}", swap))


async def build_test2(eid: int, paper_id: int) -> int:
    exam, blueprints, _ = service.load(eid)
    materials = db.rows("SELECT title, content FROM materials WHERE exam_id = ?", (eid,))
    qs = await service.build_paper(exam, blueprints, materials, variant=1, total=1, focus=[], seed=f"{eid}-frame", traps=False)
    listing = "\n\n".join(
        f"{i}. {q['prompt']}\n" + "\n".join(f"  {k}) {c}" for k, c in enumerate(q["choices"], 1)) + f"\n  정답: {q['answer']}"
        for i, q in enumerate(qs, 1))
    data = await llm.complete_json(system=SWAP_SYSTEM, effort="medium", max_tokens=32000, schema=SWAP_SCHEMA, user=listing)
    swaps = {it["seq"]: it for it in data.get("items", [])}
    done = 0
    for seq, q in enumerate(qs, 1):
        prompt, swap = q["prompt"], ""
        it = swaps.get(seq)
        if it:
            real, fake, fa = it["real"].strip(), it["fake"].strip(), int(it["fake_answer"])
            ok = (real and fake and real != fake and "|" not in real + fake and "{" not in real + fake
                  and prompt.count(real) == 1 and 1 <= fa <= len(q["choices"]) and str(fa) != str(q["answer"]))
            if ok:
                prompt, swap = prompt.replace(real, f"{{{{{real}|{fake}}}}}", 1), str(fa)
                done += 1
        insert_q(paper_id, seq, prompt, q["choices"], q["answer"], swap, q.get("explanation", ""), q.get("topic", ""))
    return done


def seed() -> None:
    db.init_db()
    pid = prof_id()
    for old in db.rows("SELECT id, title FROM exams WHERE professor_id = ? AND access_code != ?", (pid, common.SAMPLE_CODE)):
        db.execute("DELETE FROM exams WHERE id = ?", (old["id"],))
        print(f"  지운 시험: {old['id']} {old['title']}")
    material = db.row("SELECT m.title, m.content FROM materials m JOIN exams e ON e.id = m.exam_id WHERE e.access_code = ?", (common.SAMPLE_CODE,))

    e1 = new_exam(pid, "[프레임 테스트 1] 정상 vs 단어 바꾸기 (2문항)", "FRAME2", "1번 정상 문제, 2번 단어 바꾸기 문제.", 2)
    p1 = template_paper(e1)
    for seq, (prompt, ch, ans, swap) in enumerate(TEST1, 1):
        insert_q(p1, seq, prompt, ch, ans, swap)

    e2 = new_exam(pid, "[프레임 테스트 2] 단어 바꾸기 전체 적용 (20문항)", "FRAME20", "AI 출제 객관식 20문항 전부 단어 바꾸기.", 20)
    if material:
        db.execute("INSERT INTO materials (exam_id, title, content, created_at) VALUES (?, ?, ?, ?)",
                   (e2, material["title"], material["content"], db.now_str()))
    p2 = template_paper(e2)
    done = asyncio.run(build_test2(e2, p2))

    for eid in (e1, e2):
        e = db.get_exam(eid)
        n = db.scalar("SELECT COUNT(*) FROM questions WHERE paper_id IN (SELECT id FROM papers WHERE exam_id = ?)", (eid,))
        print(f"{e['title']}  응시 코드 {e['access_code']}  문항 {n}")
    print(f"  20문항 중 단어 바꾸기 들어간 문항: {done}")


if __name__ == "__main__":
    seed()
