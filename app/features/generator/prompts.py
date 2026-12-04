"""AI 출제 프롬프트와 응답 형식(JSON 스키마)."""
from app import db

QUESTION_SCHEMA = {
    "type": "object",
    "properties": {
        "qtype": {"type": "string", "enum": ["mcq", "ox", "short", "essay"]},
        "prompt": {"type": "string", "description": "문제 본문"},
        "choices": {"type": "array", "items": {"type": "string"}, "description": "객관식 보기 (객관식이 아니면 빈 배열)"},
        "answer": {"type": "string", "description": "객관식: 정답 보기 번호(1부터), OX: O 또는 X, 단답형: 정답(동의어는 | 로 구분), 서술형: 모범답안"},
        "explanation": {"type": "string", "description": "해설"},
        "rubric": {"type": "string", "description": "서술형 채점 기준 (항목별 배점 포함). 다른 유형은 빈 문자열"},
        "topic": {"type": "string", "description": "다루는 개념 (짧게)"},
        "difficulty": {"type": "string", "enum": ["easy", "medium", "hard"]},
        "decoy": {"type": "string", "description": "객관식만: 보기에 하나 더 끼워 넣을 '그럴듯하지만 확실히 틀린' 추가 보기. 다른 유형은 빈 문자열"},
        "source": {"type": "string", "description": "출제 근거가 된 강의자료 위치. 자료 제목과 쪽 표시([n쪽])를 써서 예: '3주차 신경망 12쪽'"},
    },
    "required": ["qtype", "prompt", "choices", "answer", "explanation", "rubric", "topic", "difficulty", "decoy", "source"],
    "additionalProperties": False,
}

PAPER_SCHEMA = {
    "type": "object",
    "properties": {"questions": {"type": "array", "items": QUESTION_SCHEMA}},
    "required": ["questions"],
    "additionalProperties": False,
}

CONCEPT_SCHEMA = {
    "type": "object",
    "properties": {
        "concepts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "summary": {"type": "string"},
                    "weight": {"type": "integer", "description": "강의에서의 중요도 1~3"},
                },
                "required": ["name", "summary", "weight"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["concepts"],
    "additionalProperties": False,
}

QTYPE_RULES = """문항 유형 규칙
- mcq(객관식): 보기 4개(난이도 hard 면 5개). answer 는 정답 보기 번호 하나(예: "3"). 오답 보기는 그럴듯하지만 분명히 틀려야 하며 "모두 정답" "정답 없음" 같은 보기는 쓰지 않는다. 보기 앞에 번호를 붙이지 않는다.
- ox: 참/거짓이 분명한 진술 하나. answer 는 "O" 또는 "X". 부정문을 꼬아 함정을 만들지 않는다.
- short(단답형): 답이 한두 단어로 딱 떨어지게. answer 에 정답과 인정할 동의어·영문 표기를 | 로 나열 (예: "과적합|overfitting|오버피팅").
- essay(서술형): 개념을 상황에 적용·비교·분석하게. answer 에 모범답안, rubric 에 채점 기준을 항목별 점수로 (배점 합이 문항 배점과 같게).
- choices 는 객관식이 아니면 빈 배열, rubric 은 서술형이 아니면 빈 문자열.
- decoy(객관식만): 기존 보기들과 겹치지 않고, 강의자료 기준으로 분명히 틀린 추가 보기 1개. 함정 보기로 쓰이며 정답이 되면 안 된다.
- source: 문항의 근거가 된 자료 제목과 쪽(자료 안의 [n쪽] 표시)을 적는다. 교수가 원문을 바로 찾아 확인할 수 있게.
- 서술형 rubric 은 "기준이름 점수" 형태로 2~4개 항목 (예: "개념 정의 4점 / 사례 적용 4점 / 근거 2점"). 학생 답을 항목별로 채점할 수 있게 구체적으로."""

DIFF_TEXT = {"easy": "쉬움(정의·사실 확인)", "medium": "보통(이해·적용)", "hard": "어려움(분석·종합·여러 개념 연결)", "mixed": "쉬움·보통·어려움을 골고루"}
LANG_TEXT = {"ko": "한국어", "en": "영어", "mixed": "한국어로 쓰되 전문 용어는 영어를 괄호로 병기"}


def system_blocks(exam: dict, materials: list[dict]) -> list[dict]:
    """강의자료가 들어간 시스템 프롬프트. 학생마다 똑같으므로 프롬프트 캐시를 건다."""
    from app.llm import cached_text

    head = f"""당신은 대학 교수를 돕는 출제 위원입니다. 강의자료에 근거해 공정하고 정확한 시험 문항을 만듭니다.

과목: {exam['course'] or '(미정)'}
시험: {exam['title']}
출제 언어: {LANG_TEXT.get(exam['language'], '한국어')}
전체 난이도 기조: {DIFF_TEXT.get(exam['difficulty'], '골고루')}

원칙
1. 강의자료에 있는 내용만으로 풀 수 있어야 한다. 자료에 없는 사실을 정답으로 삼지 않는다.
2. 이 시험은 학생마다 서로 다른 시험지를 받는다. 같은 개념이라도 묻는 각도·상황·수치·예시를 바꿔 다른 학생의 문제와 겹치지 않게 한다.
3. 한 시험지 안에서 같은 개념을 두 번 묻지 않는다.
4. 문제 본문만 보고 정답을 짐작할 수 있는 단서(보기 길이 차이, 문법 단서)를 남기지 않는다.
5. 각 문항은 혼자 읽어도 이해되게 쓴다 ("위 문제에서" 같은 표현 금지).
6. AI 안경 대비: 시험 화면을 찍어 AI 에 물어보는 학생이 있다. 인터넷 상식만으로 풀리는 일반론 문제보다,
   이 강의자료에만 나오는 구체적인 예시·수치·사례·정의 방식·비교 기준에 기대어 '자료를 공부한 사람만' 확실히 답할 수 있게 낸다.
   단, 문제 안에서 "강의자료 몇 쪽" 같은 표현만 붙이고 내용은 일반론인 문항은 피한다.

{QTYPE_RULES}"""
    blocks = [{"type": "text", "text": head}]
    if exam.get("ai_instruction", "").strip():
        blocks.append({"type": "text", "text": f"<교수님의 출제 지시>\n{exam['ai_instruction'].strip()}\n</교수님의 출제 지시>"})
    if materials:
        joined = "\n\n".join(f"<자료 제목=\"{m['title']}\">\n{m['content']}\n</자료>" for m in materials)
        blocks.append(cached_text(f"<강의자료>\n{joined}\n</강의자료>"))
    else:
        blocks.append({"type": "text", "text": "(강의자료 없음: 과목명과 출제 지시를 바탕으로 대학 학부 수준의 표준 내용으로 출제)"})
    return blocks


def blueprint_text(blueprints: list[dict]) -> str:
    lines = []
    for i, b in enumerate(blueprints, 1):
        hint = f" · 범위/주제: {b['topic_hint']}" if b.get("topic_hint") else ""
        lines.append(f"{i}. {db.QTYPE_LABELS[b['qtype']]}({b['qtype']}) {b['count']}문항 · 문항당 {b['points']:g}점 · 난이도 {DIFF_TEXT.get(b['difficulty'], b['difficulty'])}{hint}")
    return "\n".join(lines)


def paper_request(blueprints: list[dict], variant: int, total: int, focus: list[str], avoid: list[str]) -> str:
    n = sum(b["count"] for b in blueprints)
    parts = [
        f"학생 {variant}번 시험지를 만드세요 (전체 {total}명 중). 총 {n}문항, 아래 구성 순서대로 questions 배열에 넣으세요.",
        blueprint_text(blueprints),
    ]
    if focus:
        parts.append("이 학생에게 우선 배정된 개념 (가능한 한 이 개념들로 출제, 모자라면 다른 개념 사용):\n- " + "\n- ".join(focus))
    if avoid:
        parts.append("다른 학생 시험지에 이미 나온 문제들입니다. 이것과 같은 문장·같은 질문 방식은 피하세요:\n- " + "\n- ".join(avoid))
    return "\n\n".join(parts)


def parallel_request(base: list[dict], letter: str) -> str:
    """A안과 같은 구조·같은 난이도의 다른 안"""
    lines = []
    for i, q in enumerate(base, 1):
        extra = f" / 보기: {' | '.join(q['choices'])} / 정답 {q['answer']}" if q["qtype"] == "mcq" else f" / 정답: {q['answer']}"
        lines.append(f"{i}. [{q['qtype']}, {q['points']:g}점, {q['difficulty']}] {q['prompt']}{extra}")
    return (
        f"아래는 이 시험의 첫 번째 안입니다. 이것과 문항 수·유형·순서·배점·난이도·묻는 개념이 같은 {letter}안을 만드세요.\n"
        "각 문항의 구조는 그대로 두고 조건, 숫자, 사례, 보기 표현만 바꿔서, 첫 안의 정답을 외워도 풀 수 없게 하세요.\n"
        "계산 문제는 숫자를 바꾼 뒤 정답을 다시 정확히 계산하세요. 난이도가 달라지면 안 됩니다.\n\n" + "\n".join(lines)
    )


def pool_request(b: dict, how_many: int, avoid: list[str]) -> str:
    text = (
        f"문항 풀을 만듭니다. 아래 조건으로 서로 겹치지 않는 문항 {how_many}개를 questions 배열에 넣으세요. "
        f"학생들에게 무작위로 나눠 줄 것이므로 개념을 넓게 퍼뜨리세요.\n\n"
        f"{db.QTYPE_LABELS[b['qtype']]}({b['qtype']}) · 문항당 {b['points']:g}점 · 난이도 {DIFF_TEXT.get(b['difficulty'], b['difficulty'])}"
    )
    if b.get("topic_hint"):
        text += f" · 범위/주제: {b['topic_hint']}"
    if avoid:
        text += "\n\n이미 만든 문항 (겹치지 않게):\n- " + "\n- ".join(avoid)
    return text


def replace_request(q: dict, points: float, reason: str, avoid: list[str]) -> str:
    text = (
        f"다음 문항을 대신할 새 문항 1개를 questions 배열에 넣으세요. 유형은 {q['qtype']}, 배점 {points:g}점, 같은 난이도.\n"
        f"기존 문항: {q['prompt']}\n"
    )
    if reason:
        text += f"교수님 요청: {reason}\n"
    if avoid:
        text += "이 학생 시험지의 다른 문항 (겹치지 않게):\n- " + "\n- ".join(avoid)
    return text


CONCEPT_REQUEST = "강의자료에서 시험에 낼 만한 핵심 개념을 20~60개 뽑으세요. 비슷한 것은 합치고, 출제 지시가 있으면 그 범위를 우선하세요."
