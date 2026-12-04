"""디지털 지문: 학생마다 문제 문장을 뜻은 그대로 두고 아주 조금씩 다르게 보여 준다.

워터마크는 잘라 내거나 문제를 다시 타이핑하면 사라지지만, 문장 자체의 미세한 차이
("다음 중" / "아래 중", 보기 끝 마침표 등)는 유출된 글에 그대로 남는다.
유출 추적 화면에 그 글을 붙여 넣으면 차이가 가장 많이 일치하는 시험지를 찾는다.

- DB 의 문항은 바꾸지 않는다 (채점·교수 화면은 원래 문장). 학생 화면에 보낼 때만 바뀐다.
- 어느 쪽 표현을 쓸지는 (시험, 시험지, 문항, 자리) 로 정해지는 해시 1비트라 몇 번을 열어도 같다.
"""
import hashlib
import re

# 뜻이 같은 표현 쌍. 서로 겹치거나 한쪽이 다른 쪽을 포함하지 않게 고른다.
PAIRS: list[tuple[str, str]] = [
    ("다음 중", "아래 중"),
    ("무엇이라 하는가", "무엇이라고 하는가"),
    ("것은?", "것은 무엇인가?"),
    ("해당하는", "속하는"),
    ("나타나는", "생기는"),
    ("쓰는", "사용하는"),
    ("계산할 때", "계산하는 데"),
    ("줄이는", "완화하는"),
    ("줄이기 위해", "완화하기 위해"),
    ("알맞지 않은", "적절하지 않은"),
    ("제시하시오", "쓰시오"),
    ("설명하고", "서술하고"),
    ("두 가지", "2가지"),
    ("새로운 데이터", "새 데이터"),
    ("학습 데이터", "훈련 데이터"),
    ("데이터의 구조", "데이터 구조"),
    ("가중치를", "가중치 값을"),
    ("수학적 원리", "수학 원리"),
    ("관계를 계산하는", "관계를 구하는"),
    ("착용형", "웨어러블"),
    ("대학 시험", "대학교 시험"),
    ("주는 위협", "끼치는 위협"),
    ("지나치게", "너무"),
    ("주로", "흔히"),
    ("정답 레이블", "정답 라벨"),
    ("방법으로", "방법 중"),
]
assert all(a not in b and b not in a for a, b in PAIRS), "한쪽 표현이 다른 쪽을 포함하면 두 번 바뀐다"


def _bit(exam_id: int, paper_id: int, key: str) -> int:
    return hashlib.sha256(f"fp:{exam_id}:{paper_id}:{key}".encode()).digest()[0] & 1


def slots(text: str) -> list[int]:
    """이 글에서 바꿀 수 있는 표현 쌍 번호"""
    return [i for i, (a, b) in enumerate(PAIRS) if a in text or b in text]


def apply_text(text: str, exam_id: int, paper_id: int, key: str) -> str:
    for i in slots(text or ""):
        a, b = PAIRS[i]
        if _bit(exam_id, paper_id, f"{key}:{i}"):
            text = text.replace(a, b)
        else:
            text = text.replace(b, a)
    return text


def dot_bit(exam_id: int, paper_id: int, seq: int) -> int:
    return _bit(exam_id, paper_id, f"{seq}:dot")


def apply(q: dict, exam_id: int, paper_id: int) -> dict:
    """문항 하나(dict 복사본)에 지문을 입힌다: 문장 표현 + 객관식 보기 끝 마침표"""
    q = dict(q)
    q["prompt"] = apply_text(q["prompt"], exam_id, paper_id, str(q["seq"]))
    if q.get("qtype") == "mcq" and q.get("choices"):
        dot = dot_bit(exam_id, paper_id, q["seq"])
        q["choices"] = [c.rstrip(". ") + ("." if dot else "") for c in q["choices"]]
    return q


# ---------------------------------------------------------------- 유출 글로 학생 찾기
_MARK = re.compile(r"\{\{(.+?)\}\}")


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", _MARK.sub(r"\1", s or ""))


def _present(q: dict, leaked: str) -> bool:
    """유출 글에 이 문항이 들어 있는지: 바뀌는 표현을 뺀 나머지 조각이 보이면 있음"""
    t = _MARK.sub(r"\1", q["prompt"])
    for a, b in PAIRS:
        t = t.replace(a, "\0").replace(b, "\0")
    return any(len(c) >= 5 and c in leaked for c in (_norm(x) for x in t.split("\0")))


def match(questions: list[dict], exam_id: int, paper_id: int, leaked_raw: str) -> dict:
    """한 시험지가 유출 글과 지문이 몇 곳 일치하는지. 일치·불일치 자리 목록도 돌려준다."""
    leaked = _norm(leaked_raw)
    agree, spots = 0, []
    for q in questions:
        if not _present(q, leaked):
            continue
        base = q["prompt"]
        for i in slots(base):
            a, b = PAIRS[i]
            mine, other = (b, a) if _bit(exam_id, paper_id, f"{q['seq']}:{i}") else (a, b)
            has_mine, has_other = _norm(mine) in leaked, _norm(other) in leaked
            if has_mine == has_other:   # 둘 다 있거나 둘 다 없으면 판단 못 함
                continue
            agree += has_mine
            spots.append({"seq": q["seq"], "mine": mine, "ok": has_mine})
        if q.get("qtype") == "mcq":
            seen = [c.rstrip(". ") for c in q.get("choices", []) if len(_norm(c.rstrip(". "))) >= 3 and _norm(c.rstrip(". ")) in leaked]
            if seen:
                dotted = sum(_norm(c) + "." in leaked for c in seen)
                mine_dot = dot_bit(exam_id, paper_id, q["seq"])
                ok = (dotted * 2 > len(seen)) == bool(mine_dot)
                agree += ok
                spots.append({"seq": q["seq"], "mine": "보기 끝 마침표 있음" if mine_dot else "보기 끝 마침표 없음", "ok": ok})
    return {"agree": agree, "total": len(spots), "spots": spots}
