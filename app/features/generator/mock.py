"""샘플 출제기: API 키가 없을 때 강의자료 문장으로 그럴듯한 문항을 만든다.

진짜 AI 만큼 좋지는 않지만, 화면 흐름(생성 → 검토 → 응시 → 채점)을 키 없이 시연하기 위한 것.
"""
import random
import re

TERM_RE = re.compile(r"^[-•·*\d.)\s]*(?P<term>[^,.:()]{2,24}?)(?:\((?P<en>[A-Za-z][A-Za-z \-]{1,30})\))?(?:은|는|이란|란)\s+(?P<body>.{8,})$")


def extract_facts(materials: list[dict]) -> list[dict]:
    facts = []
    seen = set()
    for m in materials:
        page = 0
        for raw in re.split(r"[\n]|(?<=다\.)\s", m["content"]):
            line = raw.strip()
            pm = re.match(r"^\[(\d+)쪽\]$", line)
            if pm:
                page = int(pm.group(1))
                continue
            match = TERM_RE.match(line)
            if not match:
                continue
            term = match.group("term").strip()
            if term in seen or len(term) > 20 or term.endswith(("같", "한", "된", "인", "의")) or len(term.split()) > 3:
                continue
            seen.add(term)
            body = match.group("body").strip().rstrip(".")
            src = m["title"] + (f" {page}쪽" if page else "")
            facts.append({"term": term, "en": (match.group("en") or "").strip(), "body": body, "line": line, "source": src})
    if len(facts) < 4:
        base = ["지도학습", "비지도학습", "강화학습", "과적합", "역전파", "활성화 함수", "트랜스포머", "환각"]
        facts += [{"term": t, "en": "", "body": f"{t}에 관한 강의 내용이다", "line": t} for t in base if t not in seen]
    return facts


def _mask(body: str, term: str) -> str:
    return body.replace(term, "○○")


def make_question(qtype: str, fact: dict, facts: list[dict], rng: random.Random, difficulty: str) -> dict:
    q = _make_question(qtype, fact, facts, rng, difficulty)
    q["source"] = fact.get("source", "")
    return q


def _make_question(qtype: str, fact: dict, facts: list[dict], rng: random.Random, difficulty: str) -> dict:
    others = [f for f in facts if f["term"] != fact["term"]]
    diff = difficulty if difficulty in ("easy", "medium", "hard") else rng.choice(["easy", "medium"])
    if qtype == "mcq":
        distractors = rng.sample(others, min(4, len(others)))
        choices = [fact["term"]] + [d["term"] for d in distractors[:3]]
        decoy = distractors[3]["term"] if len(distractors) > 3 else "위 설명과 관계없는 개념"
        rng.shuffle(choices)
        return {
            "qtype": "mcq",
            "prompt": f"다음 설명에 해당하는 개념은?\n\n\"{_mask(fact['body'], fact['term'])}\"",
            "choices": choices,
            "answer": str(choices.index(fact["term"]) + 1),
            "explanation": fact["line"],
            "rubric": "",
            "topic": fact["term"],
            "difficulty": diff,
            "decoy": decoy,
        }
    if qtype == "ox":
        truthy = rng.random() < 0.5 or not others
        subject = fact["term"] if truthy else rng.choice(others)["term"]
        return {
            "qtype": "ox",
            "prompt": f"{subject}{'은' if _has_final(subject) else '는'} {fact['body']}.",
            "choices": [],
            "answer": "O" if truthy else "X",
            "explanation": fact["line"],
            "rubric": "",
            "topic": fact["term"],
            "difficulty": diff,
        }
    if qtype == "short":
        answers = [fact["term"]] + ([fact["en"]] if fact["en"] else [])
        return {
            "qtype": "short",
            "prompt": f"다음 설명에 해당하는 용어를 쓰시오.\n\n\"{_mask(fact['body'], fact['term'])}\"",
            "choices": [],
            "answer": "|".join(answers),
            "explanation": fact["line"],
            "rubric": "",
            "topic": fact["term"],
            "difficulty": diff,
        }
    other = rng.choice(others)["term"] if others else "다른 개념"
    angle = rng.choice([
        f"'{fact['term']}'의 개념을 설명하고, '{other}'와 어떤 점이 다른지 비교하시오.",
        f"'{fact['term']}'을(를) 실제 상황에 적용한 예를 하나 들고, 그 예에서 생길 수 있는 문제점을 서술하시오.",
        f"'{fact['term']}'이(가) 왜 중요한지 강의 내용을 근거로 설명하고, '{other}'과(와)의 관계를 서술하시오.",
    ])
    return {
        "qtype": "essay",
        "prompt": angle,
        "choices": [],
        "answer": f"{fact['line']} / {other} 와의 차이·관계를 강의 내용에 근거해 설명",
        "explanation": "",
        "rubric": "개념 정의 40% / 비교·적용의 정확성 40% / 근거와 구체성 20%",
        "topic": fact["term"],
        "difficulty": diff,
    }


def _has_final(word: str) -> bool:
    ch = word[-1]
    if "가" <= ch <= "힣":
        return (ord(ch) - 0xAC00) % 28 != 0
    return False


def generate_paper(blueprints: list[dict], materials: list[dict], seed: str) -> list[dict]:
    rng = random.Random(seed)
    facts = extract_facts(materials)
    order = facts[:]
    rng.shuffle(order)
    out = []
    i = 0
    for b in blueprints:
        for _ in range(b["count"]):
            fact = order[i % len(order)]
            i += 1
            out.append(make_question(b["qtype"], fact, facts, rng, b["difficulty"]))
    return out


def generate_pool(b: dict, how_many: int, materials: list[dict], seed: str) -> list[dict]:
    rng = random.Random(seed)
    facts = extract_facts(materials)
    return [make_question(b["qtype"], facts[i % len(facts)], facts, rng, b["difficulty"]) for i in range(how_many)]


def concepts(materials: list[dict]) -> list[dict]:
    return [{"name": f["term"], "summary": f["body"][:80], "weight": 2} for f in extract_facts(materials)]
