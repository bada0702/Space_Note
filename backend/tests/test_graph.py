import json
from datetime import datetime, timedelta, timezone

import pytest

from tests.conftest import AUTH


def _note(client, title, content, category_id=None):
    body = {"title": title, "content": content}
    if category_id:
        body["category_id"] = category_id
    return client.post("/notes", json=body, headers=AUTH).json()


def _store(note_id, concepts, relations=()):
    """모델 호출 없이 그래프를 직접 저장 (concepts: (name, type, weight, aliases))."""
    from db import get_conn
    from services import graph_extraction as ge
    raw = {
        "concepts": [
            {"name": n, "type": t, "weight": w, "aliases": list(a)} for n, t, w, a in concepts
        ],
        "relations": [{"s": s, "p": p, "o": o} for s, p, o in relations],
    }
    graph = ge.parse_graph(json.dumps(raw, ensure_ascii=False))
    with get_conn() as conn:
        ge.store_graph(conn, note_id, graph)


def _count(sql, *params):
    from db import get_conn
    with get_conn() as conn:
        return conn.execute(sql, params).fetchone()[0]


# ── 응답 검증 ────────────────────────────────────────────────

def test_parse_graph_cleans_invalid_items():
    from services.graph_extraction import parse_graph
    text = """```json
    {"concepts": [
        {"name": "RAG", "type": "기술", "weight": 5, "aliases": ["검색 증강 생성", "RAG"]},
        {"name": "임베딩", "type": "이상한타입", "weight": 2},
        {"name": "방법", "type": "개념"},
        {"name": "rag", "type": "기술"}
     ],
     "relations": [
        {"s": "검색 증강 생성", "p": "사용한다", "o": "임베딩"},
        {"s": "RAG", "p": "모르는관계", "o": "임베딩"},
        {"s": "RAG", "p": "사용한다", "o": "없는개념"}
     ]}
    ```"""
    g = parse_graph(text)
    names = [c["name"] for c in g["concepts"]]
    assert names == ["RAG", "임베딩"]                      # 일반어·중복 제거
    assert g["concepts"][0]["weight"] == 3                 # 범위 보정
    assert g["concepts"][0]["aliases"] == ["검색 증강 생성"]  # 자기 자신 제거
    assert g["concepts"][1]["type"] == "개념"              # 모르는 type → 기본값
    assert {(r["p"]) for r in g["relations"]} == {"사용한다", "관련있다"}  # 동의어로 지목, 모르는 관계 → 기본값
    assert len(g["relations"]) == 2


def test_parse_graph_counts_downgrades_by_reason():
    # '관련있다'가 왜 생겼는지 알 수 있게 — 어휘에 없는 관계 / 유형 규칙(domain·range) 위반
    from services.graph_extraction import parse_graph
    raw = {"nodes": [
        {"name": "Netplan", "kind": "instance", "type": "도구"},
        {"name": "게이트웨이", "kind": "instance", "type": "기술"},
        {"name": "홍길동", "kind": "instance", "type": "사람"},
        {"name": "서울", "kind": "instance", "type": "장소"},
    ], "edges": [
        {"s": "Netplan", "p": "설정한다", "o": "게이트웨이"},
        {"s": "홍길동", "p": "작성 언어", "o": "서울"},
        {"s": "Netplan", "p": "구현한다", "o": "게이트웨이"},
    ]}
    g = parse_graph(json.dumps(raw, ensure_ascii=False))
    assert g["downgraded"] == {"unknown": 1, "signature": 1}


def test_parse_graph_rejects_broken_json():
    from services.graph_extraction import GraphParseError, parse_graph
    with pytest.raises(GraphParseError):
        parse_graph("개념은 RAG입니다")
    with pytest.raises(GraphParseError):
        parse_graph('{"relations": []}')


# ── DB 반영 ─────────────────────────────────────────────────

def _store_onto(note_id, nodes, edges=()):
    """새 온톨로지 형식으로 저장 (nodes: (name, kind), edges: (s, p, o))."""
    from db import get_conn
    from services import graph_extraction as ge
    raw = {
        "nodes": [{"name": n, "kind": k, "weight": 2} for n, k in nodes],
        "edges": [{"s": s, "p": p, "o": o} for s, p, o in edges],
    }
    graph = ge.parse_graph(json.dumps(raw, ensure_ascii=False))
    with get_conn() as conn:
        ge.store_graph(conn, note_id, graph)


def test_parse_graph_ontology_kinds_and_directions():
    from services.graph_extraction import parse_graph
    from services.textnorm import norm_name as n
    raw = {
        "nodes": [
            {"name": "FAISS", "kind": "instance", "type": "도구"},
            {"name": "벡터DB", "kind": "class", "type": "개념"},
            {"name": "v1.8", "kind": "literal"},
            {"name": "검색", "kind": "class"},
        ],
        "edges": [
            {"s": "FAISS", "p": "인스턴스이다", "o": "벡터DB"},
            {"s": "벡터DB", "p": "인스턴스이다", "o": "FAISS"},          # 뒤집힘 → 살려서 중복 제거
            {"s": "벡터DB", "p": "하위클래스이다", "o": "검색"},
            {"s": "FAISS", "p": "버전", "o": "v1.8"},                    # 데이터 속성
            {"s": "v1.8", "p": "사용한다", "o": "FAISS"},                # literal 주어 → 버림
            {"s": "FAISS", "p": "사용한다", "o": "v1.8"},                # 객체 속성 → literal: 버림
            {"s": "FAISS", "p": "아주아주아주아주긴속성이름스물한자를넘는이름", "o": "v1.8"},  # 20자 초과 → 버림
            {"s": "FAISS", "p": "하위클래스이다", "o": "검색"},          # instance는 subClassOf 불가 → 버림
        ],
    }
    g = parse_graph(json.dumps(raw, ensure_ascii=False))
    kinds = {c["norm"]: c["kind"] for c in g["concepts"]}
    assert kinds == {n("FAISS"): "instance", n("벡터DB"): "class", n("v1.8"): "literal", n("검색"): "class"}
    assert {(r["s"], r["p"], r["o"]) for r in g["relations"]} == {
        (n("FAISS"), "인스턴스이다", n("벡터DB")),
        (n("벡터DB"), "하위클래스이다", n("검색")),
        (n("FAISS"), "버전", n("v1.8")),
    }
    assert len(g["relations"]) == 3


def test_parse_graph_caps_literals():
    from services.graph_extraction import parse_graph
    raw = {"nodes": [{"name": "FAISS", "kind": "instance"}]
           + [{"name": f"값{i}", "kind": "literal"} for i in range(12)], "edges": []}
    g = parse_graph(json.dumps(raw, ensure_ascii=False))
    assert sum(c["kind"] == "literal" for c in g["concepts"]) == 10
    assert sum(c["kind"] != "literal" for c in g["concepts"]) == 1


def test_store_literal_is_note_scoped(client):
    a = _note(client, "A", "a")
    b = _note(client, "B", "b")
    _store_onto(a["id"], [("FAISS", "instance"), ("768", "literal")], [("FAISS", "차원", "768")])
    _store_onto(b["id"], [("FAISS", "instance"), ("768", "literal")], [("FAISS", "차원", "768")])
    from db import get_conn
    with get_conn() as conn:
        lits = {r[0] for r in conn.execute("SELECT norm FROM concepts WHERE kind = 'literal'")}
        lit_aliases = conn.execute(
            "SELECT COUNT(*) FROM concept_aliases a JOIN concepts c ON c.id = a.concept_id "
            "WHERE c.kind = 'literal'").fetchone()[0]
        lit_type = {r[0] for r in conn.execute("SELECT type FROM concepts WHERE kind = 'literal'")}
    assert lits == {f"lit:{a['id']}:768", f"lit:{b['id']}:768"}
    assert lit_aliases == 0
    assert lit_type == {"값"}
    assert _count("SELECT COUNT(*) FROM concepts WHERE kind = 'instance'") == 1   # FAISS는 공유



def test_store_merges_concepts_by_alias_and_replaces_per_note(client):
    a = _note(client, "A", "a")
    b = _note(client, "B", "b")
    _store(a["id"], [("Embedding", "기술", 3, ["임베딩"])])
    _store(b["id"], [("임베딩", "기술", 2, [])])           # 동의어로 같은 개념에 합쳐짐
    assert _count("SELECT COUNT(*) FROM concepts") == 1
    assert _count("SELECT COUNT(*) FROM note_concepts") == 2

    _store(a["id"], [("Docker", "도구", 3, [])])            # A 재분석: A 몫만 교체
    assert _count("SELECT COUNT(*) FROM note_concepts WHERE note_id = ?", a["id"]) == 1
    assert _count("SELECT COUNT(*) FROM concepts") == 2

    client.delete(f"/notes/{b['id']}", headers=AUTH)       # 삭제 → 고아 개념 정리
    assert _count("SELECT COUNT(*) FROM concepts") == 1
    assert _count("SELECT COUNT(*) FROM concept_aliases WHERE norm = '임베딩'") == 0


def _store_raw(note_id, nodes):
    from db import get_conn
    from services import graph_extraction as ge
    graph = ge.parse_graph(json.dumps({"nodes": nodes, "edges": []}, ensure_ascii=False))
    with get_conn() as conn:
        ge.store_graph(conn, note_id, graph)


def test_alias_does_not_merge_class_into_instance(client):
    # 모델이 상위 분류(TTS)를 제품(Piper)의 동의어로 넣어도, 다른 노트의 'TTS' 분류는 따로 남는다
    from db import get_conn
    from services.graph_retrieval import match_seeds
    a = _note(client, "A", "a")
    b = _note(client, "B", "b")
    _store_raw(a["id"], [{"name": "Piper", "kind": "instance", "aliases": ["TTS"]}])
    _store_raw(b["id"], [{"name": "TTS", "kind": "class", "aliases": []}])
    assert _count("SELECT COUNT(*) FROM concepts") == 2
    assert _count("SELECT kind = 'instance' FROM concepts WHERE name = 'Piper'") == 1
    with get_conn() as conn:
        assert {h.name for h in match_seeds(conn, "TTS 뭐야").values()} == {"TTS"}


def test_alias_still_merges_same_kind(client):
    a = _note(client, "A", "a")
    b = _note(client, "B", "b")
    _store_raw(a["id"], [{"name": "Ollama", "kind": "instance", "aliases": ["올라마"]}])
    _store_raw(b["id"], [{"name": "올라마", "kind": "instance", "aliases": []}])
    assert _count("SELECT COUNT(*) FROM concepts") == 1
    assert _count("SELECT COUNT(*) FROM note_concepts") == 2


def test_alias_of_alias_does_not_chain_merge(client):
    # 남의 동의어('노드')를 공유한다는 이유로 합치면 '호스트'가 Node.js의 동의어가 되고, 연쇄로 불어난다
    a = _note(client, "A", "a")
    b = _note(client, "B", "b")
    c = _note(client, "C", "c")
    _store_raw(a["id"], [{"name": "Node.js", "kind": "instance", "aliases": ["노드"]}])
    _store_raw(b["id"], [{"name": "호스트", "kind": "instance", "aliases": ["노드"]}])
    assert _count("SELECT COUNT(*) FROM concepts") == 2
    assert _count("SELECT COUNT(*) FROM concept_aliases a JOIN concepts c ON c.id = a.concept_id "
                  "WHERE a.norm = '호스트' AND c.name = 'Node.js'") == 0

    # 대표 이름을 동의어로 댄 경우는 여전히 합친다
    _store_raw(c["id"], [{"name": "노드제이에스", "kind": "instance", "aliases": ["Node.js"]}])
    assert _count("SELECT COUNT(*) FROM concepts") == 2


def test_process_note_calls_model_and_skips_unchanged(client, monkeypatch):
    from services import graph_extraction as ge
    n = _note(client, "RAG 정리", "RAG는 임베딩을 사용한다")
    calls = []

    def fake_call(content, known=()):
        calls.append(content)
        return json.dumps({
            "concepts": [{"name": "RAG", "type": "기술", "weight": 3},
                         {"name": "임베딩", "type": "기술", "weight": 2}],
            "relations": [{"s": "RAG", "p": "사용한다", "o": "임베딩"}],
        })

    monkeypatch.setattr(ge, "call_model", fake_call)
    assert ge.process_note(n["id"]) == "done"
    assert ge.process_note(n["id"]) == "done"              # 본문 그대로 → 호출 안 함
    assert len(calls) == 1
    assert _count("SELECT COUNT(*) FROM relations") == 1


def test_process_note_retries_bad_json_then_fails(client, monkeypatch):
    from services import graph_extraction as ge
    n = _note(client, "X", "내용")
    calls = []
    monkeypatch.setattr(ge, "call_model", lambda c, known=(): calls.append(c) or "not json")
    assert ge.process_note(n["id"]) == "failed"
    assert len(calls) == 2
    assert _count("SELECT COUNT(*) FROM notes WHERE graph_status = 'failed'") == 1


def test_call_model_retries_on_overload(client, monkeypatch):
    import httpx
    from services import graph_extraction as ge
    monkeypatch.setattr(ge.gemini_client, "_api_key", lambda: "k")
    monkeypatch.setattr(ge.time, "sleep", lambda s: None)
    responses = [503, 429, 200]

    def fake_post(url, **kw):
        code = responses.pop(0)
        body = {"candidates": [{"content": {"parts": [{"text": "{}"}]}}]} if code == 200 else {}
        return httpx.Response(code, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(ge.httpx, "post", fake_post)
    assert ge.call_model("본문") == "{}"
    assert responses == []


# ── 상태 / 작업자 ────────────────────────────────────────────

def test_note_edits_queue_graph_and_api_controls(client):
    n = _note(client, "새 노트", "본문")
    assert _count("SELECT COUNT(*) FROM notes WHERE graph_status = 'pending'") == 1

    from db import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE notes SET graph_status = 'failed'")
    r = client.post("/graph/retry-failed", headers=AUTH)
    assert r.json()["pending"] == 1

    with get_conn() as conn:
        conn.execute("UPDATE notes SET graph_status = 'idle'")
    client.patch(f"/notes/{n['id']}", json={"is_favorite": True}, headers=AUTH)
    assert _count("SELECT COUNT(*) FROM notes WHERE graph_status = 'idle'") == 1  # 플래그만 변경 → 그대로
    client.patch(f"/notes/{n['id']}", json={"content": "바뀐 본문"}, headers=AUTH)
    assert _count("SELECT COUNT(*) FROM notes WHERE graph_status = 'pending'") == 1

    with get_conn() as conn:
        conn.execute("UPDATE notes SET graph_status = 'done', graph_hash = 'x'")
    s = client.post("/graph/rebuild", headers=AUTH).json()
    assert s["pending"] == 1
    status = client.get("/graph/status", headers=AUTH).json()
    assert status["pending"] == 1 and status["total"] == 1 and status["eta_minutes"] == 1
    assert client.get("/graph/status").status_code == 401


def test_cancel_clears_pending_queue(client):
    done = _note(client, "끝난 노트", "본문")
    _note(client, "대기 노트", "본문")
    from db import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE notes SET graph_status = 'done' WHERE id = ?", (done["id"],))
    r = client.post("/graph/cancel", headers=AUTH)
    assert r.json() == {"cancelled": 1}
    assert _count("SELECT COUNT(*) FROM notes WHERE graph_status = 'pending'") == 0
    assert _count("SELECT COUNT(*) FROM notes WHERE graph_status = 'done'") == 1
    assert client.post("/graph/cancel").status_code == 401


def test_cancel_during_extraction_discards_result(client, monkeypatch):
    # 모델 응답을 기다리는 동안 취소되면 그 결과를 저장하지 않는다
    from db import get_conn
    from services import graph_extraction as ge
    n = _note(client, "노트", "RAG 정리")

    def cancelled_while_waiting(content, known=()):
        with get_conn() as conn:
            conn.execute("UPDATE notes SET graph_status = 'idle' WHERE id = ?", (n["id"],))
        return json.dumps({"nodes": [{"name": "RAG", "kind": "class"}], "edges": []})

    monkeypatch.setattr(ge, "call_model", cancelled_while_waiting)
    assert ge.process_note(n["id"]) == "idle"
    assert _count("SELECT COUNT(*) FROM note_concepts") == 0
    assert _count("SELECT COUNT(*) FROM notes WHERE graph_status = 'idle'") == 1


def test_worker_waits_for_quiet_period(client):
    from services import graph_worker
    n = _note(client, "편집 중", "본문")
    assert graph_worker.next_ready_note() is None          # 방금 수정됨 → 대기
    later = datetime.now(timezone.utc) + timedelta(seconds=graph_worker.QUIET_SECONDS + 1)
    assert graph_worker.next_ready_note(later) == n["id"]


# ── 검색 ─────────────────────────────────────────────────────

def _graph_fixture(client):
    rag = _note(client, "RAG 파이프라인 메모", "검색 증강 생성 구조 정리")
    emb = _note(client, "임베딩 모델 비교", "문장을 벡터로 바꾸는 모델들")
    faiss = _note(client, "FAISS 인덱스 구축", "IVF 인덱스 만들기")
    other = _note(client, "점심 메뉴", "김치찌개")
    _store(rag["id"], [("RAG", "기술", 3, ["검색 증강 생성"]), ("Embedding", "기술", 1, ["임베딩"])],
           [("RAG", "사용한다", "Embedding")])
    _store(emb["id"], [("Embedding", "기술", 3, []), ("FAISS", "도구", 2, [])],
           [("FAISS", "사용한다", "Embedding")])
    _store(faiss["id"], [("FAISS", "도구", 3, [])])
    return rag, emb, faiss, other


def test_graph_retrieval_follows_relations(client):
    from db import get_conn
    from routers.ai import _retrieve_notes
    rag, emb, faiss, other = _graph_fixture(client)
    with get_conn() as conn:
        # "FAISS"라는 단어는 질문에 없지만 RAG → 임베딩 ← FAISS 로 2단계 연결
        notes = _retrieve_notes(conn, "검색 증강 생성은 어떻게 동작해?", None, None, fallback_recent=False)
    ids = [n["id"] for n in notes]
    assert ids[0] == rag["id"]
    assert faiss["id"] in ids and other["id"] not in ids
    reason = next(n["reason"] for n in notes if n["id"] == faiss["id"])
    assert reason == "'RAG' —사용한다→ 'Embedding' ←사용한다— 'FAISS'"


def test_ascii_alias_respects_word_boundary(client):
    from db import get_conn
    from services.graph_retrieval import match_seeds
    n = _note(client, "AI 노트", "x")
    _store(n["id"], [("AI", "기술", 3, [])])
    with get_conn() as conn:
        assert match_seeds(conn, "send mail") == {}
        assert len(match_seeds(conn, "AI가 뭐야")) == 1


def test_shorter_alias_inside_longer_match_is_not_seed(client):
    # '그래프 DB'가 GraphDB에 걸리면, 그 안의 'DB'(다른 개념의 동의어)는 출발 개념이 아니다
    from db import get_conn
    from services.graph_retrieval import match_seeds
    n = _note(client, "DB 노트", "x")
    _store(n["id"], [("GraphDB", "도구", 3, ["그래프 DB"]), ("MySQL", "도구", 3, ["DB"])])
    with get_conn() as conn:
        assert {h.name for h in match_seeds(conn, "그래프 DB 비교").values()} == {"GraphDB"}
        assert {h.name for h in match_seeds(conn, "DB 설정").values()} == {"MySQL"}


def test_many_expanded_concepts_do_not_outrank_direct_mention(client):
    # 질문 개념을 직접 다룬 노트가, 이웃 개념만 잔뜩 가진 노트보다 앞서야 한다
    from db import get_conn
    from services import graph_retrieval
    direct = _note(client, "RAG 정리", "x")
    around = _note(client, "주변 개념 모음", "x")
    neighbors = [f"도구{i}" for i in range(6)]
    _store(direct["id"], [("RAG", "기술", 2, []), *[(n, "도구", 1, []) for n in neighbors]],
           [("RAG", "사용한다", n) for n in neighbors])
    _store(around["id"], [(n, "도구", 3, []) for n in neighbors])
    with get_conn() as conn:
        notes = graph_retrieval.graph_note_scores(conn, "RAG")
    assert notes[direct["id"]].score > notes[around["id"]].score


def test_excerpt_finds_concept_by_alias(client):
    # 개념 이름(Embedding)이 아니라 동의어(임베딩)로 적힌 노트도 그 위치를 발췌한다
    content = "관계없는 서론 문장입니다. " * 200 + "\n\n임베딩 계산 방식은 이렇다."
    n = _note(client, "벡터 메모", content)
    _store(n["id"], [("Embedding", "기술", 3, ["임베딩"])])
    r = client.get("/ai/retrieve", params={"q": "Embedding"}, headers=AUTH).json()
    assert r[0]["id"] == n["id"]
    assert "임베딩 계산 방식은 이렇다." in r[0]["excerpt"]


def test_hub_concepts_are_not_expanded(client, monkeypatch):
    from db import get_conn
    from services import graph_retrieval
    rag, emb, faiss, other = _graph_fixture(client)
    monkeypatch.setattr(graph_retrieval, "HUB_DEGREE", 1)  # Embedding(이웃 2개)을 허브로 취급
    with get_conn() as conn:
        hits = graph_retrieval.expand(conn, graph_retrieval.match_seeds(conn, "RAG"))
    names = {h.name for h in hits.values()}
    assert "Embedding" in names and "FAISS" not in names


def test_retrieve_falls_back_to_keywords_without_graph(client):
    n = _note(client, "XRDP 세션 정리", "XRDP 세션이 끊기는 문제")
    r = client.get("/ai/retrieve", params={"q": "XRDP 세션"}, headers=AUTH).json()
    assert r[0]["id"] == n["id"]
    assert r[0]["reason"].startswith("키워드 '")
    assert set(r[0]) == {"id", "title", "excerpt", "reason"}


def test_chat_stream_sends_sources_first(client, monkeypatch):
    from routers import ai as ai_router
    rag, *_ = _graph_fixture(client)
    monkeypatch.setattr(ai_router.anthropic_client, "stream_chat", lambda m, s, msgs: iter(["답"]))
    r = client.post("/ai/chat", json={
        "model": "claude-sonnet-4-6", "use_rag": True,
        "messages": [{"role": "user", "content": "RAG 설명해줘"}],
    }, headers=AUTH)
    lines = [l[6:] for l in r.text.splitlines() if l.startswith("data: ")]
    first = json.loads(lines[0])
    assert first["sources"][0]["id"] == rag["id"]
    assert first["sources"][0]["path"] == "개념 'RAG'"
    assert json.loads(lines[1]) == {"text": "답"}


# ── 추출 모델 선택 ───────────────────────────────────────────

def _set(**fields):
    from db import get_conn
    with get_conn() as conn:
        for k, v in fields.items():
            conn.execute(f"UPDATE settings SET {k} = ?", (v,))


def test_call_model_uses_ollama_when_selected(client, monkeypatch):
    from services import graph_extraction as ge
    _set(graph_model="ollama:qwen3:8b", ollama_base_url="http://ollama.test:11434")
    captured = {}

    class Resp:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return {"message": {"content": '{"nodes": [], "edges": []}'}}

    def fake_post(url, json=None, **kw):
        captured["url"], captured["json"] = url, json
        return Resp()

    monkeypatch.setattr(ge.ollama_client.httpx, "post", fake_post)
    assert ge.call_model("노트 본문") == '{"nodes": [], "edges": []}'
    assert captured["url"] == "http://ollama.test:11434/api/chat"
    assert captured["json"]["format"] == "json"
    assert captured["json"]["model"] == "qwen3:8b"
    assert captured["json"]["stream"] is False
    assert captured["json"]["messages"][0]["content"].endswith("노트 본문")


def test_call_model_uses_claude_when_selected(client, monkeypatch):
    from services import graph_extraction as ge
    _set(graph_model="claude-opus-5-5", anthropic_api_key="k")
    captured = {}

    class Block:
        type = "text"
        text = '{"nodes": [], "edges": []}'

    class Msg:
        stop_reason = "end_turn"
        content = [Block()]

    class FakeAnthropic:
        def __init__(self, api_key):
            captured["key"] = api_key
            self.beta = self
            self.messages = self

        def create(self, **kw):
            captured.update(kw)
            return Msg()

    monkeypatch.setattr(ge.anthropic_client, "Anthropic", FakeAnthropic)
    assert ge.call_model("노트 본문") == '{"nodes": [], "edges": []}'
    assert captured["key"] == "k"
    assert captured["model"] == "claude-opus-5-5"
    assert captured["fallbacks"] == "default"   # 정책 거절 시 서버가 다른 모델로 재시도
    assert captured["messages"][0]["content"].endswith("노트 본문")

    Msg.stop_reason = "refusal"
    with pytest.raises(ValueError, match="거절"):
        ge.call_model("노트 본문")


def test_call_model_uses_openai_when_selected(client, monkeypatch):
    from services import graph_extraction as ge
    _set(graph_model="gpt-6-luna", openai_api_key="k")
    captured = {}

    class Resp:
        status_code = 200
        content = b""
        def json(self):
            return {"output": [
                {"type": "reasoning", "summary": []},
                {"type": "message", "content": [{"type": "output_text", "text": '{"nodes": []}'}]},
            ]}

    def fake_post(url, headers=None, json=None, **kw):
        captured["headers"], captured["json"] = headers, json
        return Resp()

    monkeypatch.setattr(ge.openai_client.httpx, "post", fake_post)
    assert ge.call_model("노트 본문") == '{"nodes": []}'
    assert captured["headers"]["Authorization"] == "Bearer k"
    assert captured["json"]["model"] == "gpt-6-luna"
    assert captured["json"]["text"] == {"format": {"type": "json_object"}}
    assert captured["json"]["input"][0]["content"].endswith("노트 본문")


def test_model_ready_reports_missing_claude_or_openai_key(client, monkeypatch):
    from services import graph_extraction as ge
    monkeypatch.setattr(ge.anthropic_client.settings, "ANTHROPIC_API_KEY", "")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    _set(graph_model="claude-haiku-4-5", anthropic_api_key="")
    assert "Anthropic" in ge.model_ready()
    _set(anthropic_api_key="k")
    assert ge.model_ready() is None
    _set(graph_model="gpt-6-luna", openai_api_key="")
    assert "OpenAI" in ge.model_ready()
    _set(openai_api_key="k")
    assert ge.model_ready() is None


def test_model_ready_reports_missing_ollama_or_key(client, monkeypatch):
    from services import graph_extraction as ge
    _set(graph_model="ollama:qwen3:8b")
    monkeypatch.setattr(ge.ollama_client, "list_models", lambda: [])
    assert "Ollama" in ge.model_ready()
    monkeypatch.setattr(ge.ollama_client, "list_models", lambda: [{"name": "qwen3:8b"}])
    assert ge.model_ready() is None

    _set(graph_model="gemini-3.1-flash-lite", google_api_key="")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    assert "Google" in ge.model_ready()
    _set(google_api_key="k")
    assert ge.model_ready() is None


def test_retrieval_ignores_literals(client):
    from db import get_conn
    from services import graph_retrieval
    a = _note(client, "A", "FAISS 버전 정리")
    _store_onto(a["id"], [("FAISS", "instance"), ("v1.8", "literal")], [("FAISS", "버전", "v1.8")])
    with get_conn() as conn:
        hits = graph_retrieval.expand(conn, graph_retrieval.match_seeds(conn, "FAISS"))
        notes = graph_retrieval.score_notes(conn, hits)
    assert {h.name for h in hits.values()} == {"FAISS"}       # 값 노드로 퍼지지 않음
    assert notes[a["id"]].concept.name == "FAISS"


def _kind(name):
    from db import get_conn
    with get_conn() as conn:
        return conn.execute("SELECT kind FROM concepts WHERE name = ?", (name,)).fetchone()[0]


def test_shared_concept_kind_follows_majority(client):
    # 공유 개념의 kind는 그 개념을 쓰는 노트들의 다수결 — 동률이면 기존 값을 유지한다
    a, b, c = (_note(client, t, "본문") for t in ("A", "B", "C"))
    _store_onto(a["id"], [("Graph RAG", "instance")])
    _store_onto(b["id"], [("Graph RAG", "class"), ("RAG", "class")], [("Graph RAG", "하위클래스이다", "RAG")])
    assert _kind("Graph RAG") == "instance"
    _store_onto(c["id"], [("Graph RAG", "class")])
    assert _kind("Graph RAG") == "class"


def test_kind_recomputed_after_note_delete(client):
    x, y, z = (_note(client, t, "본문") for t in ("X", "Y", "Z"))
    _store_onto(z["id"], [("Vector Store", "instance")])
    _store_onto(x["id"], [("Vector Store", "class")])
    _store_onto(y["id"], [("Vector Store", "class")])
    assert _kind("Vector Store") == "class"
    for n in (x, y):
        assert client.delete(f"/notes/{n['id']}", headers=AUTH).status_code in (200, 204)
    assert _kind("Vector Store") == "instance"


def test_invalid_struct_relation_skipped_in_routes_and_expand(client):
    from db import get_conn
    from services import graph_retrieval
    a, b = _note(client, "A", "본문"), _note(client, "B", "본문")
    _store_onto(a["id"], [("FAISS", "instance"), ("벡터DB", "class")], [("FAISS", "인스턴스이다", "벡터DB")])
    _store_onto(b["id"], [("벡터DB", "class")])
    label = "FAISS —인스턴스이다→ 벡터DB"
    routes = client.get("/discoveries/routes", headers=AUTH).json()
    assert any(label in r["relations"] for r in routes)
    with get_conn() as conn:
        conn.execute("UPDATE concepts SET kind = 'instance' WHERE name = '벡터DB'")  # 규칙과 어긋난 관계
    routes = client.get("/discoveries/routes", headers=AUTH).json()
    assert not any(label in r["relations"] for r in routes)
    with get_conn() as conn:
        hits = graph_retrieval.expand(conn, graph_retrieval.match_seeds(conn, "FAISS"))
    assert "벡터DB" not in {h.name for h in hits.values()}


def test_alias_merge_in_one_note_keeps_relation_directions_valid(client):
    # 별칭으로 같은 개념에 합쳐진 두 항목의 kind가 다르면(class / instance) 하나로 정하고,
    # 저장된 kind 기준으로 관계 방향을 다시 검사해야 한다
    a = _note(client, "A", "a")
    from db import get_conn
    from services import graph_extraction as ge
    raw = {
        "nodes": [
            {"name": "벡터DB", "kind": "class"},
            {"name": "FAISS", "kind": "instance"},
            {"name": "VectorDB", "kind": "instance", "aliases": ["벡터DB"]},
        ],
        "edges": [{"s": "FAISS", "p": "인스턴스이다", "o": "벡터DB"}],
    }
    with get_conn() as conn:
        ge.store_graph(conn, a["id"], ge.parse_graph(json.dumps(raw, ensure_ascii=False)))
        bad = conn.execute(
            "SELECT COUNT(*) FROM relations r JOIN concepts s ON s.id = r.subj_id "
            "JOIN concepts o ON o.id = r.obj_id WHERE r.pred = '인스턴스이다' "
            "AND NOT (s.kind = 'instance' AND o.kind = 'class')").fetchone()[0]
        kind = conn.execute("SELECT kind FROM concepts WHERE name = '벡터DB'").fetchone()[0]
    assert bad == 0
    assert kind == "class"   # 합쳐진 항목 중 class가 있으면 class


# ── 기존 개념 목록과 프롬프트 ─────────────────────────────────

def test_known_concepts_filters_and_orders(client):
    from db import get_conn
    from services import graph_extraction as ge
    notes = [_note(client, f"N{i}", "본문") for i in range(3)]
    for n in notes:
        _store_onto(n["id"], [("Docker", "instance")])
    for n in notes[:2]:
        _store_onto(n["id"], [("Docker", "instance"), ("Linux", "instance"),
                              ("Docker 설치 가이드 문서", "instance")])
    _store_onto(notes[2]["id"], [("Docker", "instance"), ("Solo", "instance")])
    with get_conn() as conn:
        known = ge.known_concepts(conn, "도커 말고 Docker와 Linux, Solo, Docker 설치 가이드 문서")
    assert known == ["Docker", "Linux"]


def test_known_concepts_respect_word_boundary(client):
    from db import get_conn
    from services import graph_extraction as ge
    for i in range(2):
        _store_onto(_note(client, f"N{i}", "본문")["id"], [("AI", "class")])
    with get_conn() as conn:
        assert ge.known_concepts(conn, "mail 서버 설정") == []
        assert ge.known_concepts(conn, "AI 모델 설정") == ["AI"]


def test_build_prompt_includes_rules_and_known():
    from services import graph_extraction as ge
    p = ge.build_prompt("본문", ["Docker"])
    assert "가장 짧은 표준 이름" in p and "이미 쓰는 이름" in p and "- Docker" in p
    assert p.endswith("노트:\n본문")
    assert "이미 쓰는 이름" not in ge.build_prompt("본문")


def test_process_note_passes_known_concepts(client, monkeypatch):
    from services import graph_extraction as ge
    for i in range(2):
        _store_onto(_note(client, f"N{i}", "본문")["id"], [("Docker", "instance")])
    n = _note(client, "새 노트", "Docker 이미지 정리")
    seen = []
    monkeypatch.setattr(ge, "call_model",
                        lambda content, known=(): seen.append(list(known)) or '{"nodes": [], "edges": []}')
    ge.process_note(n["id"])
    assert seen == [["Docker"]]


# ── 답변용 관계(지식 그래프 사실) ─────────────────────────────

def test_note_facts_lists_relations_reaching_question_concepts(client):
    from db import get_conn
    from services import graph_retrieval
    rag, emb, faiss, other = _graph_fixture(client)
    _store(other["id"], [("김치찌개", "음식", 3, []), ("두부", "음식", 1, [])],
           [("김치찌개", "포함한다", "두부")])
    ids = [rag["id"], emb["id"], faiss["id"], other["id"]]
    with get_conn() as conn:
        facts = graph_retrieval.note_facts(conn, "검색 증강 생성은 어떻게 동작해?", ids)
    # 출발 개념(RAG)에 직접 닿는 관계가 먼저, 질문과 무관한 관계(김치찌개)는 빠진다
    assert facts[0].startswith("- RAG —사용한다→ Embedding (노트: RAG 파이프라인 메모")
    assert any("FAISS —사용한다→ Embedding" in f for f in facts)
    assert not any("김치찌개" in f for f in facts)


def test_note_facts_only_from_given_notes(client):
    from db import get_conn
    from services import graph_retrieval
    rag, emb, faiss, other = _graph_fixture(client)
    with get_conn() as conn:
        facts = graph_retrieval.note_facts(conn, "검색 증강 생성", [rag["id"]])
    assert len(facts) == 1 and "RAG —사용한다→ Embedding" in facts[0]


def test_chat_prompt_includes_graph_facts_before_notes(client, monkeypatch):
    from tests.test_ai import _capture_system
    _graph_fixture(client)
    system = _capture_system(client, monkeypatch, {
        "messages": [{"role": "user", "content": "검색 증강 생성은 어떻게 동작해?"}],
        "use_rag": True,
    })
    rules, rest = system.split("\n\n[지식 그래프]\n", 1)
    facts, notes = rest.split("[참고 노트]", 1)
    assert "자동 추출한 개념 관계" in rules
    assert "RAG —사용한다→ Embedding" in facts
    assert "RAG 파이프라인 메모" in notes


def test_chat_prompt_without_facts_when_disabled(client, monkeypatch):
    from routers import ai as ai_router
    from tests.test_ai import _capture_system
    _graph_fixture(client)
    monkeypatch.setattr(ai_router, "RAG_USE_FACTS", False)
    system = _capture_system(client, monkeypatch, {
        "messages": [{"role": "user", "content": "검색 증강 생성은 어떻게 동작해?"}],
        "use_rag": True,
    })
    assert "[지식 그래프]" not in system and "[참고 노트]" in system
