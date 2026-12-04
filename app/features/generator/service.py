"""학생별 시험지 생성 로직.

두 가지 방식
  individual (학생별 개별 출제)
      1) 강의자료에서 핵심 개념 지도를 뽑는다 (1회 호출)
      2) 학생마다 다른 개념 묶음을 배정한다
      3) 학생 수만큼 동시에 출제한다 (강의자료는 프롬프트 캐시로 재사용 → 2번째부터 싸고 빠름)
      → 문제 자체가 학생마다 다르다. 품질·보안 최고, 호출 수 = 학생 수 + 1
  pool (문항 풀 + 조합)
      유형별로 넉넉한 문항 풀을 만들고 학생마다 무작위로 뽑은 뒤 보기 순서를 섞는다.
      → 호출 수가 적고 빠르다. 일부 문항은 다른 학생과 겹칠 수 있다.
"""
from __future__ import annotations

import asyncio
import json
import random
import re
from typing import Any

from app import common, config, db, llm

from . import mock, prompts

_running: set[asyncio.Task] = set()
_concept_cache: dict[tuple[int, int], list[dict]] = {}

LOCKED_STATUSES = ("in_progress", "submitted", "graded")


# ------------------------------------------------------------------ 준비
def load(exam_id: int) -> tuple[dict, list[dict], list[dict]]:
    exam = db.get_exam(exam_id)
    blueprints = db.get_blueprints(exam_id)
    materials = db.rows("SELECT title, content FROM materials WHERE exam_id = ? ORDER BY id", (exam_id,))
    return exam, blueprints, materials


def ensure_papers(exam_id: int) -> int:
    """명단에 있는데 시험지 행이 없는 학생에게 빈 시험지를 만든다. 만든 수를 돌려준다."""
    missing = db.rows(
        "SELECT s.id FROM students s LEFT JOIN papers p ON p.student_id = s.id WHERE s.exam_id = ? AND p.id IS NULL",
        (exam_id,),
    )
    ts = db.now_str()
    for s in missing:
        db.execute(
            "INSERT INTO papers (exam_id, student_id, status, trace_code, created_at) VALUES (?, ?, 'pending', ?, ?)",
            (exam_id, s["id"], common.new_trace_code(), ts),
        )
    return len(missing)


def target_papers(exam_id: int, scope: str) -> list[dict]:
    """scope: missing(아직 없는 것만) | all(응시 시작 전 전부 다시) | errors(실패한 것만)"""
    ensure_papers(exam_id)
    base = """SELECT p.id, p.status, s.student_no, s.name FROM papers p JOIN students s ON s.id = p.student_id
              WHERE p.exam_id = ? AND p.status NOT IN ('in_progress', 'submitted', 'graded')"""
    if scope == "missing":
        base += " AND p.status IN ('pending', 'error')"
    elif scope == "errors":
        base += " AND p.status = 'error'"
    return db.rows(base + " ORDER BY s.student_no", (exam_id,))


# ------------------------------------------------------------------ 정리·검증
def normalize(raw: dict, bp: dict, rng: random.Random, shuffle: bool) -> dict:
    qtype = bp["qtype"]
    q = {
        "qtype": qtype,
        "prompt": str(raw.get("prompt", "")).strip(),
        "choices": [re.sub(r"^\s*(?:[①-⑤]|\(?\d\)|\d[.)])\s*", "", str(c)).strip() for c in raw.get("choices") or []],
        "answer": str(raw.get("answer", "")).strip(),
        "explanation": str(raw.get("explanation", "")).strip(),
        "rubric": str(raw.get("rubric", "")).strip(),
        "topic": str(raw.get("topic", "")).strip()[:60],
        "difficulty": raw.get("difficulty") if raw.get("difficulty") in ("easy", "medium", "hard") else "medium",
        "points": float(bp["points"]),
    }
    if not q["prompt"]:
        raise ValueError("빈 문제")
    if qtype == "mcq":
        if not 3 <= len(q["choices"]) <= 6:
            raise ValueError("객관식 보기 수 오류")
        m = re.search(r"\d+", q["answer"])
        idx = int(m.group()) if m else 0
        if not 1 <= idx <= len(q["choices"]):
            raise ValueError("객관식 정답 번호 오류")
        if shuffle:
            correct = q["choices"][idx - 1]
            rng.shuffle(q["choices"])
            idx = q["choices"].index(correct) + 1
        q["answer"] = str(idx)
    elif qtype == "ox":
        a = q["answer"].upper()
        q["answer"] = "O" if a.startswith(("O", "참", "T", "맞")) else "X"
        q["choices"] = []
    else:
        q["choices"] = []
    return q


def fit_to_blueprint(items: list[dict], blueprints: list[dict], rng: random.Random, shuffle: bool) -> list[dict]:
    """AI 가 준 문항을 구성표 순서·개수에 맞춘다. 모자라면 ValueError."""
    by_type: dict[str, list[dict]] = {}
    for it in items:
        by_type.setdefault(it.get("qtype", ""), []).append(it)
    out = []
    for bp in blueprints:
        pool = by_type.get(bp["qtype"], [])
        got = 0
        while got < bp["count"] and pool:
            try:
                out.append(normalize(pool.pop(0), bp, rng, shuffle))
                got += 1
            except ValueError:
                continue
        if got < bp["count"]:
            raise ValueError(f"{db.QTYPE_LABELS[bp['qtype']]} {bp['count']}문항 중 {got}문항만 생성됨")
    return out


def save_questions(paper_id: int, questions: list[dict]) -> None:
    with db.tx() as c:
        c.execute("DELETE FROM questions WHERE paper_id = ?", (paper_id,))
        for seq, q in enumerate(questions, 1):
            c.execute(
                """INSERT INTO questions (paper_id, seq, qtype, prompt, choices_json, answer, explanation, rubric,
                       points, topic, difficulty) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (paper_id, seq, q["qtype"], q["prompt"], json.dumps(q["choices"], ensure_ascii=False), q["answer"],
                 q["explanation"], q["rubric"], q["points"], q["topic"], q["difficulty"]),
            )
        c.execute("UPDATE papers SET status = 'ready', gen_error = '' WHERE id = ?", (paper_id,))


def recent_prompts(exam_id: int, limit: int = 30) -> list[str]:
    rs = db.rows(
        """SELECT q.prompt FROM questions q JOIN papers p ON p.id = q.paper_id
           WHERE p.exam_id = ? ORDER BY q.id DESC LIMIT ?""",
        (exam_id, limit),
    )
    return [re.sub(r"\s+", " ", r["prompt"])[:90] for r in rs]


# ------------------------------------------------------------------ 개념 지도
async def concept_map(exam: dict, materials: list[dict]) -> list[dict]:
    key = (exam["id"], hash((exam["ai_instruction"], tuple(m["content"][:200] + str(len(m["content"])) for m in materials))))
    if key in _concept_cache:
        return _concept_cache[key]
    if llm.is_live():
        data = await llm.complete_json(
            system=prompts.system_blocks(exam, materials), user=prompts.CONCEPT_REQUEST,
            schema=prompts.CONCEPT_SCHEMA, effort="medium", max_tokens=16000,
        )
        concepts = data.get("concepts", [])
    else:
        concepts = mock.concepts(materials)
    _concept_cache[key] = concepts
    return concepts


def assign_focus(concepts: list[dict], index: int, per_student: int, seed: int) -> list[str]:
    """중요도만큼 반복한 개념 목록을 섞고, 학생마다 다른 구간을 잘라 준다 → 시험 범위는 고르게, 문제는 다르게."""
    if not concepts:
        return []
    bag = []
    for c in concepts:
        bag += [f"{c['name']}: {c['summary']}"] * max(1, min(3, int(c.get("weight", 1))))
    random.Random(seed).shuffle(bag)
    start = (index * per_student) % len(bag)
    picked = []
    for i in range(len(bag)):
        item = bag[(start + i) % len(bag)]
        if item not in picked:
            picked.append(item)
        if len(picked) >= per_student:
            break
    return picked


# ------------------------------------------------------------------ 한 부 만들기
async def build_paper(exam: dict, blueprints: list[dict], materials: list[dict], *, variant: int, total: int,
                      focus: list[str], seed: str) -> list[dict]:
    rng = random.Random(seed)
    shuffle = exam["settings"]["shuffle_choices"]
    if not llm.is_live():
        await asyncio.sleep(0.15)  # 진행률이 보이도록
        return fit_to_blueprint(mock.generate_paper(blueprints, materials, seed), blueprints, rng, shuffle)
    last_error: Exception | None = None
    for _attempt in range(2):
        data = await llm.complete_json(
            system=prompts.system_blocks(exam, materials),
            user=prompts.paper_request(blueprints, variant, total, focus, recent_prompts(exam["id"])),
            schema=prompts.PAPER_SCHEMA,
        )
        try:
            return fit_to_blueprint(data.get("questions", []), blueprints, rng, shuffle)
        except ValueError as exc:
            last_error = exc
    raise llm.LLMError(str(last_error))


# ------------------------------------------------------------------ 작업 실행
def start_job(exam_id: int, mode: str, scope: str) -> int | None:
    papers = target_papers(exam_id, scope)
    if not papers:
        return None
    db.execute("UPDATE exams SET gen_mode = ? WHERE id = ?", (mode, exam_id))
    job_id = db.job_create(exam_id, "generate", len(papers), f"{'학생별 개별 출제' if mode == 'individual' else '문항 풀 조합'} 시작")
    for p in papers:
        db.execute("UPDATE papers SET status = 'generating', gen_error = '' WHERE id = ?", (p["id"],))
    runner = run_individual if mode == "individual" else run_pool
    task = asyncio.create_task(_guard(job_id, runner(exam_id, job_id, papers)))
    _running.add(task)
    task.add_done_callback(_running.discard)
    return job_id


async def _guard(job_id: int, coro) -> None:
    try:
        await coro
    except Exception as exc:  # noqa: BLE001
        db.job_update(job_id, status="error", message=f"중단됨: {exc}")
        row = db.row("SELECT exam_id FROM jobs WHERE id = ?", (job_id,))
        if row:
            db.execute("UPDATE papers SET status = 'error', gen_error = ? WHERE exam_id = ? AND status = 'generating'", (str(exc)[:300], row["exam_id"]))


async def run_individual(exam_id: int, job_id: int, papers: list[dict]) -> None:
    exam, blueprints, materials = load(exam_id)
    per_student = sum(b["count"] for b in blueprints)
    db.job_update(job_id, message="강의자료에서 핵심 개념을 뽑는 중")
    concepts = await concept_map(exam, materials)
    db.job_update(job_id, message=f"개념 {len(concepts)}개 · 학생별 출제 중")
    sem = asyncio.Semaphore(max(1, config.LLM_CONCURRENCY))
    total = len(papers)

    async def one(i: int, p: dict) -> None:
        async with sem:
            try:
                qs = await build_paper(exam, blueprints, materials, variant=i + 1, total=total,
                                       focus=assign_focus(concepts, i, per_student, exam_id),
                                       seed=f"{exam_id}-{p['student_no']}-{p['id']}")
                save_questions(p["id"], qs)
                db.job_bump(job_id, ok=True)
            except Exception as exc:  # noqa: BLE001
                db.execute("UPDATE papers SET status = 'error', gen_error = ? WHERE id = ?", (str(exc)[:300], p["id"]))
                db.job_bump(job_id, ok=False)

    await asyncio.gather(*(one(i, p) for i, p in enumerate(papers)))
    finish(job_id, exam_id)


async def run_pool(exam_id: int, job_id: int, papers: list[dict]) -> None:
    exam, blueprints, materials = load(exam_id)
    shuffle = exam["settings"]["shuffle_choices"]
    n = len(papers)
    pools: dict[int, list[dict]] = {}
    for bp in blueprints:
        # 학생 수가 많을수록 풀을 키운다: 최소 3배, 학생 절반 × 문항 수까지
        want = min(60, max(bp["count"] * 3, (n * bp["count"]) // 2))
        db.job_update(job_id, message=f"{db.QTYPE_LABELS[bp['qtype']]} 문항 풀 {want}개 만드는 중")
        items: list[dict] = []
        while len(items) < want:
            batch = min(12, want - len(items))
            if llm.is_live():
                data = await llm.complete_json(
                    system=prompts.system_blocks(exam, materials),
                    user=prompts.pool_request(bp, batch, [i["prompt"][:80] for i in items]),
                    schema=prompts.PAPER_SCHEMA,
                )
                got = data.get("questions", [])
            else:
                got = mock.generate_pool(bp, batch, materials, f"{exam_id}-{bp['id']}-{len(items)}")
            valid = []
            for g in got:
                try:
                    valid.append(normalize({**g, "qtype": bp["qtype"]}, bp, random.Random(0), shuffle=False))
                except ValueError:
                    continue
            if not valid:
                raise llm.LLMError("문항 풀을 만들지 못했습니다")
            items += valid
        pools[bp["id"]] = items
    db.job_update(job_id, message="학생별로 문항을 뽑아 섞는 중")
    for p in papers:
        rng = random.Random(f"{exam_id}-{p['id']}")
        qs = []
        for bp in blueprints:
            for q in rng.sample(pools[bp["id"]], min(bp["count"], len(pools[bp["id"]]))):
                q = json.loads(json.dumps(q))
                if shuffle and q["qtype"] == "mcq":
                    correct = q["choices"][int(q["answer"]) - 1]
                    rng.shuffle(q["choices"])
                    q["answer"] = str(q["choices"].index(correct) + 1)
                qs.append(q)
        save_questions(p["id"], qs)
        db.job_bump(job_id)
    finish(job_id, exam_id)


def finish(job_id: int, exam_id: int) -> None:
    job = db.row("SELECT * FROM jobs WHERE id = ?", (job_id,))
    msg = f"완료: {job['done']}부 생성" + (f", {job['failed']}부 실패 (다시 시도 가능)" if job["failed"] else "")
    db.job_update(job_id, status="done", message=msg)
    if not job["failed"]:
        db.execute("UPDATE exams SET status = CASE WHEN status = 'draft' THEN 'ready' ELSE status END WHERE id = ?", (exam_id,))
    task = asyncio.create_task(common.emit("papers_generated", exam_id=exam_id))
    _running.add(task)
    task.add_done_callback(_running.discard)


# ------------------------------------------------------------------ 미리보기 / 한 문항 다시
async def preview(exam_id: int) -> list[dict]:
    exam, blueprints, materials = load(exam_id)
    concepts = await concept_map(exam, materials)
    per = sum(b["count"] for b in blueprints)
    seed = random.randint(0, 10**6)
    return await build_paper(exam, blueprints, materials, variant=1, total=1,
                             focus=assign_focus(concepts, seed % 50, per, exam_id), seed=str(seed))


async def regenerate_question(question_id: int, reason: str = "") -> dict:
    q = db.row("SELECT q.*, p.exam_id, p.status AS paper_status FROM questions q JOIN papers p ON p.id = q.paper_id WHERE q.id = ?", (question_id,))
    if not q:
        raise ValueError("문항 없음")
    if q["paper_status"] in LOCKED_STATUSES:
        raise ValueError("이미 응시를 시작한 시험지는 바꿀 수 없습니다")
    exam, _bps, materials = load(q["exam_id"])
    bp = {"qtype": q["qtype"], "count": 1, "points": q["points"], "difficulty": q["difficulty"] or "medium", "topic_hint": ""}
    others = [re.sub(r"\s+", " ", o["prompt"])[:90] for o in db.rows("SELECT prompt FROM questions WHERE paper_id = ? AND id != ?", (q["paper_id"], question_id))]
    rng = random.Random()
    if llm.is_live():
        data = await llm.complete_json(system=prompts.system_blocks(exam, materials),
                                       user=prompts.replace_request(q, q["points"], reason, others),
                                       schema=prompts.PAPER_SCHEMA, max_tokens=16000)
        new = fit_to_blueprint(data.get("questions", []), [bp], rng, exam["settings"]["shuffle_choices"])[0]
    else:
        new = fit_to_blueprint(mock.generate_pool(bp, 1, materials, str(rng.random())), [bp], rng, True)[0]
    db.execute(
        """UPDATE questions SET prompt = ?, choices_json = ?, answer = ?, explanation = ?, rubric = ?, topic = ?, difficulty = ?
           WHERE id = ?""",
        (new["prompt"], json.dumps(new["choices"], ensure_ascii=False), new["answer"], new["explanation"], new["rubric"],
         new["topic"], new["difficulty"], question_id),
    )
    return new


# ------------------------------------------------------------------ 겹침 검사
def _grams(text: str) -> set[str]:
    t = re.sub(r"\s+", "", text)
    return {t[i:i + 3] for i in range(max(1, len(t) - 2))}


def similarity_report(exam_id: int, threshold: float = 0.6) -> dict[str, Any]:
    """학생 시험지끼리 비슷한 문항이 얼마나 되는지 (3글자 조각 Jaccard 유사도)."""
    rs = db.rows(
        """SELECT q.id, q.paper_id, q.seq, q.qtype, q.prompt, s.name, s.student_no
           FROM questions q JOIN papers p ON p.id = q.paper_id JOIN students s ON s.id = p.student_id
           WHERE p.exam_id = ?""",
        (exam_id,),
    )
    if not rs:
        return {"questions": 0, "papers": 0, "dup_ratio": 0, "pairs": [], "avg_max": 0}
    grams = {r["id"]: _grams(r["prompt"]) for r in rs}
    by_type: dict[str, list[dict]] = {}
    for r in rs:
        by_type.setdefault(r["qtype"], []).append(r)
    best: dict[int, tuple[float, dict]] = {}
    for items in by_type.values():
        for i, a in enumerate(items):
            ga = grams[a["id"]]
            for b in items[i + 1:]:
                if a["paper_id"] == b["paper_id"]:
                    continue
                gb = grams[b["id"]]
                sim = len(ga & gb) / (len(ga | gb) or 1)
                if sim > best.get(a["id"], (0, None))[0]:
                    best[a["id"]] = (sim, b)
                if sim > best.get(b["id"], (0, None))[0]:
                    best[b["id"]] = (sim, a)
    maxes = [best.get(r["id"], (0, None))[0] for r in rs]
    dup = [r for r in rs if best.get(r["id"], (0, None))[0] >= threshold]
    pairs = sorted(
        ({"a": r, "b": best[r["id"]][1], "sim": best[r["id"]][0]} for r in dup),
        key=lambda x: -x["sim"],
    )
    seen, uniq = set(), []
    for p in pairs:
        key = tuple(sorted((p["a"]["id"], p["b"]["id"])))
        if key not in seen:
            seen.add(key)
            uniq.append(p)
    return {
        "questions": len(rs),
        "papers": len({r["paper_id"] for r in rs}),
        "dup_ratio": len(dup) / len(rs),
        "avg_max": sum(maxes) / len(maxes),
        "pairs": uniq[:15],
        "threshold": threshold,
    }
