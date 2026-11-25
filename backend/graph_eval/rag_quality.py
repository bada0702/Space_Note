"""AI 채팅 답변 품질·토큰 평가 — RAGAS 4개 지표를 같은 정의로 LLM 판정해 지식 그래프 관계 유무를 비교한다.

사용법 (backend 디렉터리에서):
  venv/bin/python -m graph_eval.rag_quality gen --n 20     # 노트에서 질문·정답 생성 → local/rag_questions.json
  venv/bin/python -m graph_eval.rag_quality run            # 관계 끔(notes) / 켬(graph) 비교 보고서

지표 (RAGAS 정의를 따름, ragas 라이브러리는 쓰지 않음):
  faithfulness       답변 주장 중 검색 컨텍스트로 뒷받침되는 비율
  answer_relevancy   답변에서 역생성한 질문 3개와 원 질문의 임베딩 코사인 평균 (얼버무린 답은 0)
  context_precision  검색 노트를 순위대로 '정답에 쓸모 있음' 판정 → 평균 정밀도(AP)
  context_recall     정답 문장 중 컨텍스트로 뒷받침되는 비율

실제 노트 발췌가 Gemini API로 전송된다. 질문 세트와 결과는 local/(git 제외)에만 둔다.
DB에는 아무것도 쓰지 않는다.
"""
import argparse
import json
import math
import random
import re
import statistics
import time
from datetime import datetime
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
LOCAL = HERE / "local"
_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
GEN_MODEL = "gemini-3.1-flash-lite"  # 채팅 기본 모델과 같게
JUDGE_MODEL = "gemini-3.1-flash-lite"
EMBED_MODEL = "gemini-embedding-001"
QGEN_SOURCE_CHARS = 6000  # 질문 생성에 보여 줄 노트 앞부분
CONFIGS = {"notes": False, "graph": True}  # 이름 → RAG_USE_FACTS


# ---------- 순수 계산 (테스트 대상) ----------

def ratio(verdicts: list[int]) -> float | None:
    return sum(verdicts) / len(verdicts) if verdicts else None


def average_precision(verdicts: list[int]) -> float | None:
    """RAGAS context precision — 쓸모 있는 노트가 위 순위에 있을수록 높다. 쓸모 있는 노트가 없으면 0."""
    if not verdicts:
        return None
    hits, total = 0, 0.0
    for k, v in enumerate(verdicts, 1):
        if v:
            hits += 1
            total += hits / k
    return total / hits if hits else 0.0


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def split_sections(system: str) -> dict[str, int]:
    """system 프롬프트를 구간별 글자 수로 나눈다 — 실제 토큰 수를 이 비율로 배분한다."""
    out = {"base": 0, "rules": 0, "facts": 0, "notes": 0}
    for part in system.split("\n\n["):
        head = part.lstrip("[")
        if head.startswith("답변 규칙"):
            out["rules"] += len(part)
        elif head.startswith("지식 그래프"):
            out["facts"] += len(part)
        elif head.startswith("참고 노트") or out["notes"]:
            out["notes"] += len(part)  # 노트 본문 안의 빈 줄도 노트 구간
        else:
            out["base"] += len(part)
    return out


def mean(values) -> float | None:
    vals = [v for v in values if v is not None]
    return statistics.fmean(vals) if vals else None


# ---------- Gemini 호출 ----------

def _key() -> str:
    from services.gemini_client import _api_key
    return _api_key()


def _post(url: str, payload: dict) -> dict:
    for attempt in range(6):
        try:
            r = httpx.post(url, headers={"x-goog-api-key": _key()}, json=payload, timeout=120)
        except httpx.TransportError:
            if attempt == 5:
                raise
            time.sleep(10 * (attempt + 1))
            continue
        if r.status_code in (429, 500, 503) and attempt < 5:
            time.sleep(10 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError("unreachable")


def _generate_claude(model: str, system: str, user: str) -> tuple[str, dict]:
    """앱의 anthropic_client.stream_chat과 같은 요청(max_tokens 4096, effort 기본값)에 사용량만 더 받는다."""
    from anthropic import Anthropic
    from services.anthropic_client import _api_key as claude_key
    with Anthropic(api_key=claude_key(), max_retries=5).messages.stream(
        model=model, max_tokens=4096, system=system, messages=[{"role": "user", "content": user}],
    ) as stream:
        msg = stream.get_final_message()
    text = "".join(b.text for b in msg.content if b.type == "text")
    if msg.stop_reason != "end_turn":  # 거절·잘림은 답변 품질 해석에 영향이 커서 드러낸다
        print(f"  stop_reason={msg.stop_reason}", flush=True)
    return text, {"promptTokenCount": msg.usage.input_tokens, "candidatesTokenCount": msg.usage.output_tokens,
                  "stop_reason": msg.stop_reason}


def generate(model: str, system: str, user: str, as_json: bool = False) -> tuple[str, dict]:
    """→ (텍스트, usageMetadata). 채팅과 같은 system/user 구성이지만 토큰 수를 받으려고 비스트리밍으로 부른다."""
    if model.startswith("claude"):
        return _generate_claude(model, system, user)
    payload: dict = {"contents": [{"role": "user", "parts": [{"text": user}]}]}
    if system:
        payload["systemInstruction"] = {"parts": [{"text": system}]}
    if as_json:
        payload["generationConfig"] = {"responseMimeType": "application/json", "temperature": 0}
    data = _post(f"{_BASE}/{model}:generateContent", payload)
    text = "".join(p.get("text", "") for c in data.get("candidates", [])
                   for p in c.get("content", {}).get("parts", []))
    return text, data.get("usageMetadata", {})


def judge(prompt: str, model: str = JUDGE_MODEL) -> dict:
    text, _ = generate(model, "", prompt, as_json=True)
    m = re.search(r"\{.*\}", text, re.S)
    body = m.group(0) if m else text
    try:
        return json.loads(body)
    except ValueError:
        # 코드가 담긴 답변을 옮기며 '\d' 같은 잘못된 이스케이프를 내는 경우 — 백슬래시를 문자로 살린다
        return json.loads(re.sub(r'\\(?!["\\/bfnrtu])', r"\\\\", body))


def embed(texts: list[str]) -> list[list[float]]:
    data = _post(f"{_BASE}/{EMBED_MODEL}:batchEmbedContents", {"requests": [
        {"model": f"models/{EMBED_MODEL}", "content": {"parts": [{"text": t}]},
         "taskType": "SEMANTIC_SIMILARITY"} for t in texts]})
    return [e["values"] for e in data["embeddings"]]


# ---------- 판정 프롬프트 ----------

QGEN_PROMPT = """아래 노트를 읽고, 이 노트를 지식 저장소에 넣어 둔 사용자가 AI 채팅에 물어볼 법한 질문 1개와 정답을 만들어라.
- 질문은 노트 제목을 그대로 쓰지 말고 자연스러운 한국어로, 노트 내용으로 답할 수 있는 구체적인 것으로 한다.
- 정답(ground_truth)은 노트 내용만으로 1~3문장.
- 노트가 너무 짧거나 의미 있는 질문을 만들 수 없으면 skip을 true로.
JSON: {{"skip": false, "question": "...", "ground_truth": "..."}}

[노트 제목] {title}
[노트]
{content}"""

FAITH_PROMPT = """[컨텍스트]와 [답변]이 주어진다. 답변을 독립된 사실 주장으로 나누고, 각 주장이 컨텍스트로 뒷받침되는지 판정하라.
- 인사·되묻기·형식 문구는 주장이 아니다.
- general은 답변이 그 주장을 '노트 외 일반 지식' 등으로 노트 밖 내용이라고 표시했는지 여부.
JSON: {{"claims": [{{"claim": "...", "supported": 1 또는 0, "general": 1 또는 0}}]}}

[컨텍스트]
{context}

[답변]
{answer}"""

RELEV_PROMPT = """아래 [답변]만 보고 이 답변이 대답하고 있을 법한 질문 3개를 한국어로 만들어라.
noncommittal은 답변이 '모르겠다/찾지 못했다'처럼 얼버무리면 1, 아니면 0.
JSON: {{"questions": ["...", "...", "..."], "noncommittal": 0}}

[답변]
{answer}"""

PREC_PROMPT = """[질문]과 [정답]이 있다. 검색된 노트 발췌 각각이 정답을 도출하는 데 쓸모 있는지 판정하라 (순서 유지).
JSON: {{"verdicts": [1 또는 0, ...]}}  — 노트 개수와 같은 길이

[질문] {question}
[정답] {ground_truth}

{notes}"""

RECALL_PROMPT = """[정답]을 문장 단위로 나누고, 각 문장이 [컨텍스트]로 뒷받침되는지 판정하라.
JSON: {{"statements": [{{"text": "...", "attributed": 1 또는 0}}]}}

[컨텍스트]
{context}

[정답]
{ground_truth}"""


# ---------- 질문 생성 ----------

def gen_questions(n: int, seed: int, out: Path, model: str) -> None:
    from graph_eval.audit import open_ro
    conn = open_ro()
    rows = conn.execute(
        "SELECT id, title, content FROM notes WHERE is_archived = 0 AND length(content) >= 500"
    ).fetchall()
    conn.close()
    rng = random.Random(seed)
    rng.shuffle(rows)
    items = []
    out.parent.mkdir(parents=True, exist_ok=True)
    for r in rows:
        if len(items) >= n:
            break
        res = judge(QGEN_PROMPT.format(title=r["title"], content=r["content"][:QGEN_SOURCE_CHARS]), model)
        if res.get("skip") or not res.get("question"):
            continue
        items.append({"q": res["question"], "ground_truth": res["ground_truth"],
                      "answers": [r["id"]], "title": r["title"]})
        print(f"[{len(items)}/{n}] {res['question']}", flush=True)
        # 중간에 끊겨도 만든 질문은 남긴다
        out.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"저장: {out}")


# ---------- 평가 ----------

def _rag_context(system: str) -> str:
    """faithfulness·recall 판정용 — system 중 검색으로 넣은 부분(관계+노트)만."""
    i = system.find("[지식 그래프]")
    if i < 0:
        i = system.find("[참고 노트]")
    return system[i:] if i >= 0 else ""


def _facts_block(system: str) -> str:
    """[지식 그래프] 구간만 — 노트 본문의 글머리표를 관계 줄로 세지 않게."""
    i = system.find("[지식 그래프]")
    if i < 0:
        return ""
    j = system.find("\n\n[참고 노트]", i)
    return system[i:j if j >= 0 else None]


def build(question: str, use_facts: bool) -> tuple[str, list[dict]]:
    import routers.ai as ai
    from models import ChatMessage, ChatRequest
    ai.RAG_USE_FACTS = use_facts
    return ai._build_system(ChatRequest(
        model=GEN_MODEL, use_rag=True, messages=[ChatMessage(role="user", content=question)]))


def eval_one(item: dict, gen_model: str) -> dict:
    from routers.ai import _retrieve_notes
    from db import get_conn
    q, gt = item["q"], item["ground_truth"]
    with get_conn() as conn:
        notes = _retrieve_notes(conn, q, None, None, fallback_recent=False)
    # 검색 노트는 두 설정이 같으므로 context precision은 한 번만
    prec = judge(PREC_PROMPT.format(question=q, ground_truth=gt, notes="\n\n".join(
        f"[노트 {i}] {n['title']}\n{n['excerpt']}" for i, n in enumerate(notes, 1)))) if notes else {}
    p_verdicts = [int(bool(v)) for v in prec.get("verdicts", [])][:len(notes)]
    top_ids = [n["id"] for n in notes]
    row = {"q": q, "answer_note": item["answers"][0],
           "rank": top_ids.index(item["answers"][0]) + 1 if item["answers"][0] in top_ids else None,
           "notes": len(notes), "useful_notes": p_verdicts,
           "context_precision": average_precision(p_verdicts), "configs": {}}

    q_emb = embed([q])[0]
    for name, use_facts in CONFIGS.items():
        system, _ = build(q, use_facts)
        answer, usage = generate(gen_model, system, q)
        ctx = _rag_context(system)
        faith = judge(FAITH_PROMPT.format(context=ctx, answer=answer)).get("claims", [])
        rel = judge(RELEV_PROMPT.format(answer=answer))
        rq = rel.get("questions", [])[:3]
        relevancy = 0.0 if rel.get("noncommittal") or not rq else statistics.fmean(
            cosine(q_emb, e) for e in embed(rq))
        rec = judge(RECALL_PROMPT.format(context=ctx, ground_truth=gt)).get("statements", [])
        sections = split_sections(system)
        prompt_tok = usage.get("promptTokenCount", 0)
        total_chars = sum(sections.values()) + len(q) or 1
        row["configs"][name] = {
            "answer": answer,
            "faithfulness": ratio([int(bool(c.get("supported"))) for c in faith]),
            # 노트 밖이라고 표시한 주장은 빼고 본 faithfulness — 규칙대로 구분한 일반 지식은 환각이 아니다
            "faithfulness_marked": ratio([int(bool(c.get("supported"))) for c in faith if not c.get("general")]),
            "claims": len(faith),
            "answer_relevancy": relevancy,
            "context_recall": ratio([int(bool(s.get("attributed"))) for s in rec]),
            "prompt_tokens": prompt_tok,
            "answer_tokens": usage.get("candidatesTokenCount", 0),
            "stop_reason": usage.get("stop_reason"),
            "facts": _facts_block(system).count("\n- "),
            # 실제 프롬프트 토큰을 구간 글자 비율로 배분 (한국어/영어 섞임 비율이 구간마다 비슷하다고 가정)
            "section_tokens": {k: round(prompt_tok * v / total_chars) for k, v in sections.items()},
            "citations": len(re.findall(r"\(노트:", answer)),
        }
    return row


METRICS = ("faithfulness", "faithfulness_marked", "answer_relevancy", "context_recall")


def summarize(rows: list[dict]) -> dict:
    s: dict = {"n": len(rows),
               "hit_at_5": mean(1.0 if r["rank"] else 0.0 for r in rows),
               "context_precision": mean(r["context_precision"] for r in rows),
               "useful_note_ratio": ratio([v for r in rows for v in r["useful_notes"]])}
    for name in CONFIGS:
        cs = [r["configs"][name] for r in rows]
        d = {m: mean(c[m] for c in cs) for m in METRICS}
        for k in ("prompt_tokens", "answer_tokens", "facts", "citations", "claims"):
            d[k] = mean(c[k] for c in cs)
        d["section_tokens"] = {k: mean(c["section_tokens"][k] for c in cs) for k in cs[0]["section_tokens"]}
        s[name] = d
    return s


def _f(v, pct=True) -> str:
    if v is None:
        return "-"
    return f"{v * 100:.1f}%" if pct else f"{v:,.0f}"


def markdown(s: dict, rows: list[dict], started: str, gen_model: str) -> str:
    a, b = s["notes"], s["graph"]
    lines = [f"# AI 채팅 답변 품질·토큰 평가 — {started}", "",
             f"- 질문 {s['n']}개, 생성 {gen_model}, 판정 {JUDGE_MODEL}, 임베딩 {EMBED_MODEL}",
             f"- 검색: 적중률@5 {_f(s['hit_at_5'])}, context precision {_f(s['context_precision'])}, "
             f"쓸모 있는 노트 비율 {_f(s['useful_note_ratio'])}", "",
             "| 지표 | 관계 끔 | 관계 켬 | 차이 |", "|---|---|---|---|"]
    for m in METRICS:
        d = None if a[m] is None or b[m] is None else b[m] - a[m]
        lines.append(f"| {m} | {_f(a[m])} | {_f(b[m])} | {'-' if d is None else f'{d * 100:+.1f}p'} |")
    lines += ["", "| 토큰(질문당 평균) | 관계 끔 | 관계 켬 |", "|---|---|---|"]
    for k in ("prompt_tokens", "answer_tokens"):
        lines.append(f"| {k} | {_f(a[k], False)} | {_f(b[k], False)} |")
    for k in a["section_tokens"]:
        lines.append(f"| └ {k} | {_f(a['section_tokens'][k], False)} | {_f(b['section_tokens'][k], False)} |")
    lines += [f"| 관계 줄 수 | - | {b['facts']:.1f} |",
              f"| 출처 표기 수 | {a['citations']:.1f} | {b['citations']:.1f} |", "",
              "| 질문 | 정답 순위 | CP | 충실도 끔/켬 | 재현율 끔/켬 |", "|---|---|---|---|---|"]
    for r in rows:
        ca, cb = r["configs"]["notes"], r["configs"]["graph"]
        lines.append(f"| {r['q'][:50]} | {r['rank'] or '-'} | {_f(r['context_precision'])} | "
                     f"{_f(ca['faithfulness'])}/{_f(cb['faithfulness'])} | "
                     f"{_f(ca['context_recall'])}/{_f(cb['context_recall'])} |")
    return "\n".join(lines) + "\n"


def run(questions: Path, out: Path, gen_model: str, limit: int | None) -> None:
    items = json.loads(questions.read_text(encoding="utf-8"))[:limit]
    rows = []
    for i, item in enumerate(items, 1):
        print(f"[{i}/{len(items)}] {item['q']}", flush=True)
        try:
            rows.append(eval_one(item, gen_model))
        except Exception as e:  # noqa: BLE001 - 한 질문 실패로 전체를 버리지 않는다
            print(f"  실패: {e}")
    s = summarize(rows)
    started = datetime.now()
    out.mkdir(parents=True, exist_ok=True)
    stem = out / f"{started:%Y%m%d-%H%M%S}-rag-quality"
    stem.with_suffix(".json").write_text(json.dumps({"summary": s, "rows": rows}, ensure_ascii=False, indent=1),
                                         encoding="utf-8")
    md = markdown(s, rows, started.isoformat(timespec="seconds"), gen_model)
    stem.with_suffix(".md").write_text(md, encoding="utf-8")
    print(md)
    print(f"보고서: {stem}.md")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gen")
    g.add_argument("--n", type=int, default=20)
    g.add_argument("--seed", type=int, default=7)
    g.add_argument("--out", type=Path, default=LOCAL / "rag_questions.json")
    r = sub.add_parser("run")
    r.add_argument("--questions", type=Path, default=LOCAL / "rag_questions.json")
    r.add_argument("--out", type=Path, default=LOCAL / "reports")  # 답변 원문이 담기므로 git 제외 위치
    r.add_argument("--model", default=GEN_MODEL)
    r.add_argument("--limit", type=int)
    args = ap.parse_args(argv)
    if args.cmd == "gen":
        gen_questions(args.n, args.seed, args.out, JUDGE_MODEL)
    else:
        run(args.questions, args.out, args.model, args.limit)


if __name__ == "__main__":
    main()
