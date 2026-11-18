from conftest import AUTH
from services.textnorm import norm_name


def test_ai_settings_requires_auth(client):
    assert client.get("/ai/settings").status_code == 401


def test_get_and_patch_ai_settings(client):
    r = client.get("/ai/settings", headers=AUTH)
    assert r.status_code == 200
    assert r.json()["default_model"] == "claude-sonnet-4-6"
    assert "id" not in r.json()

    r = client.patch("/ai/settings", json={"anthropic_api_key": "sk-test"}, headers=AUTH)
    assert r.status_code == 200
    assert r.json()["anthropic_api_key"] == "sk-test"

    # 부분 patch: 다른 필드는 유지되어야 한다
    r = client.patch("/ai/settings", json={"default_model": "claude-haiku-4-5"}, headers=AUTH)
    assert r.json()["anthropic_api_key"] == "sk-test"
    assert r.json()["default_model"] == "claude-haiku-4-5"


def test_chat_requires_auth(client):
    r = client.post(
        "/ai/chat",
        json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r.status_code == 401


def test_chat_stream_reports_error_without_key(client):
    r = client.post(
        "/ai/chat",
        json={"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]},
        headers=AUTH,
    )
    assert r.status_code == 200
    assert "error" in r.text


def test_chat_builds_system_context_from_note(client, monkeypatch):
    from routers import ai as ai_router

    note = client.post(
        "/notes", json={"title": "컨텍스트 노트", "content": "본문 내용"}, headers=AUTH
    ).json()

    captured = {}

    def fake_stream_chat(model, system, messages):
        captured["system"] = system
        yield "안녕"

    monkeypatch.setattr(ai_router.anthropic_client, "stream_chat", fake_stream_chat)

    r = client.post(
        "/ai/chat",
        json={
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "hi"}],
            "context_note_id": note["id"],
        },
        headers=AUTH,
    )
    assert r.status_code == 200
    assert "컨텍스트 노트" in captured["system"]
    assert "본문 내용" in captured["system"]


def test_ollama_models_requires_auth(client):
    assert client.get("/ai/ollama/models").status_code == 401


def test_ollama_models_endpoint(client, monkeypatch):
    from routers import ai as ai_router

    monkeypatch.setattr(
        ai_router.ollama_client, "list_models", lambda: [{"name": "llama3:8b"}]
    )
    r = client.get("/ai/ollama/models", headers=AUTH)
    assert r.status_code == 200
    assert r.json() == [{"name": "llama3:8b"}]


def test_ollama_list_models_unavailable(client, monkeypatch):
    # 서버가 안 떠 있으면(연결 거부) 오류 대신 빈 목록
    from services import ollama_client

    from db import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE settings SET ollama_base_url = 'http://127.0.0.1:9'")
    assert ollama_client.list_models() == []


def test_chat_routes_ollama_prefix_to_ollama_client(client, monkeypatch):
    from routers import ai as ai_router

    captured = {}

    def fake_stream_chat(model, system, messages):
        captured["model"] = model
        yield "로컬 응답"

    monkeypatch.setattr(ai_router.ollama_client, "stream_chat", fake_stream_chat)

    r = client.post(
        "/ai/chat",
        json={
            "model": "ollama:llama3:8b",
            "messages": [{"role": "user", "content": "hi"}],
        },
        headers=AUTH,
    )
    assert r.status_code == 200
    assert "로컬 응답" in r.text
    assert captured["model"] == "llama3:8b"


def test_chat_routes_gpt_prefix_to_openai_client(client, monkeypatch):
    from routers import ai as ai_router

    captured = {}

    def fake_stream_chat(model, system, messages):
        captured["model"] = model
        yield "GPT 응답"

    monkeypatch.setattr(ai_router.openai_client, "stream_chat", fake_stream_chat)

    r = client.post(
        "/ai/chat",
        json={"model": "gpt-6-luna", "messages": [{"role": "user", "content": "hi"}]},
        headers=AUTH,
    )
    assert r.status_code == 200
    assert "GPT 응답" in r.text
    assert captured["model"] == "gpt-6-luna"


def _capture_system(client, monkeypatch, body):
    from routers import ai as ai_router

    captured = {}

    def fake_stream_chat(model, system, messages):
        captured["system"] = system
        yield "ok"

    monkeypatch.setattr(ai_router.anthropic_client, "stream_chat", fake_stream_chat)
    r = client.post("/ai/chat", json={"model": "claude-sonnet-4-6", **body}, headers=AUTH)
    assert r.status_code == 200
    return captured["system"]


def test_rag_selects_notes_relevant_to_question(client, monkeypatch):
    client.post(
        "/notes",
        json={"title": "Agent Loop 구현 방법", "content": "도구 호출 결과를 다시 모델에 넣는 루프"},
        headers=AUTH,
    )
    for i in range(6):
        client.post(
            "/notes", json={"title": f"최근 잡담 {i}", "content": "점심 메뉴 방법"}, headers=AUTH
        )

    system = _capture_system(client, monkeypatch, {
        "messages": [{"role": "user", "content": "작년에 정리한 Agent Loop 구현 방법 알려줘"}],
        "use_rag": True,
    })
    ctx = system.split("[참고 노트]", 1)[1]
    assert ctx.strip().startswith("# Agent Loop 구현 방법")
    assert "도구 호출 결과" in ctx


def test_rag_excludes_archived_and_falls_back_to_recent(client, monkeypatch):
    note = client.post(
        "/notes", json={"title": "XRDP 세션 로그", "content": "세션 종료"}, headers=AUTH
    ).json()
    client.post("/notes", json={"title": "다른 노트", "content": "무관한 내용"}, headers=AUTH)
    from db import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE notes SET is_archived = 1 WHERE id = ?", (note["id"],))

    system = _capture_system(client, monkeypatch, {
        "messages": [{"role": "user", "content": "XRDP 세션 문제"}],
        "use_rag": True,
    })
    assert "XRDP 세션 로그" not in system
    assert "다른 노트" in system


def test_rag_excerpt_centers_on_keyword(client, monkeypatch):
    content = "서론 " * 1000 + "핵심키워드 설명 본문"
    client.post("/notes", json={"title": "긴 노트", "content": content}, headers=AUTH)

    system = _capture_system(client, monkeypatch, {
        "messages": [{"role": "user", "content": "핵심키워드"}],
        "use_rag": True,
    })
    assert "핵심키워드 설명 본문" in system


def test_retrieve_requires_auth(client):
    assert client.get("/ai/retrieve", params={"q": "x"}).status_code == 401


def test_retrieve_returns_ranked_notes_without_recent_fallback(client):
    note = client.post(
        "/notes", json={"title": "XRDP 세션 종료 로그", "content": "세션이 끊긴 원인"}, headers=AUTH
    ).json()
    client.post("/notes", json={"title": "점심 메뉴", "content": "김치찌개"}, headers=AUTH)

    r = client.get("/ai/retrieve", params={"q": "XRDP 세션이 왜 끊겨?"}, headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    assert body[0]["id"] == note["id"]
    assert "세션이 끊긴 원인" in body[0]["excerpt"]
    assert all(n["title"] != "점심 메뉴" for n in body)

    r = client.get("/ai/retrieve", params={"q": "존재하지않는키워드"}, headers=AUTH)
    assert r.json() == []


def test_summarize_requires_auth(client):
    assert client.post("/ai/summarize/x").status_code == 401


def test_summarize_unknown_note_404(client):
    assert client.post("/ai/summarize/nope", headers=AUTH).status_code == 404


def test_summarize_uses_default_model_and_note_content(client, monkeypatch):
    from routers import ai as ai_router

    note = client.post(
        "/notes", json={"title": "대화 노트", "content": "사용자: 질문\nAI: 답변 내용"}, headers=AUTH
    ).json()
    client.patch("/ai/settings", json={"default_model": "ollama:llama3:8b"}, headers=AUTH)

    captured = {}

    def fake_stream_chat(model, system, messages):
        captured["model"] = model
        captured["messages"] = messages
        yield "## 핵심\n"
        yield "- 답변 내용"

    monkeypatch.setattr(ai_router.ollama_client, "stream_chat", fake_stream_chat)

    r = client.post(f"/ai/summarize/{note['id']}", headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {"summary": "## 핵심\n- 답변 내용"}
    assert captured["model"] == "llama3:8b"
    assert "AI: 답변 내용" in captured["messages"][0]["content"]
    # 요약은 미리보기용 — 원문은 그대로여야 한다
    assert client.get(f"/notes/{note['id']}", headers=AUTH).json()["content"] == "사용자: 질문\nAI: 답변 내용"


def test_summarize_reports_provider_error(client, monkeypatch):
    from routers import ai as ai_router

    note = client.post("/notes", json={"title": "n", "content": "본문"}, headers=AUTH).json()

    def boom(model, system, messages):
        raise RuntimeError("API 키 없음")
        yield  # pragma: no cover

    monkeypatch.setattr(ai_router.anthropic_client, "stream_chat", boom)
    r = client.post(f"/ai/summarize/{note['id']}", headers=AUTH)
    assert r.status_code == 502
    assert "API 키 없음" in r.json()["detail"]


def test_summarize_empty_note_400(client):
    note = client.post("/notes", json={"title": "빈 노트", "content": "  "}, headers=AUTH).json()
    assert client.post(f"/ai/summarize/{note['id']}", headers=AUTH).status_code == 400


def test_rag_instructs_model_to_ground_answer_in_notes(client, monkeypatch):
    client.post("/notes", json={"title": "온톨로지 정리", "content": "온톨로지는 설계도"}, headers=AUTH)
    system = _capture_system(client, monkeypatch, {
        "messages": [{"role": "user", "content": "온톨로지의 정의"}],
        "use_rag": True,
    })
    # 근거 지시가 노트 목록 앞에 있어야 모델이 일반 지식 대신 노트를 근거로 답한다
    rules, ctx = system.split("[참고 노트]", 1)
    assert "[답변 규칙]" in rules
    assert "노트 외 일반 지식" in rules
    assert "온톨로지 정리" in ctx


def test_no_grounding_rules_without_rag(client, monkeypatch):
    client.post("/notes", json={"title": "온톨로지 정리", "content": "온톨로지는 설계도"}, headers=AUTH)
    system = _capture_system(client, monkeypatch, {
        "messages": [{"role": "user", "content": "온톨로지의 정의"}],
        "use_rag": False,
    })
    assert "[답변 규칙]" not in system


def test_settings_roundtrip_graph_and_ollama_fields(client):
    r = client.patch("/ai/settings", json={
        "graph_model": "ollama:qwen3:8b",
        "ollama_base_url": "http://ollama.test:11434",
        "ollama_custom_models": ["llama3.1:8b"],
    }, headers=AUTH)
    assert r.status_code == 200
    got = client.get("/ai/settings", headers=AUTH).json()
    assert got["graph_model"] == "ollama:qwen3:8b"
    assert got["ollama_base_url"] == "http://ollama.test:11434"
    assert got["ollama_custom_models"] == ["llama3.1:8b"]


def test_ollama_uses_base_url_from_settings(client, monkeypatch):
    from services import ollama_client
    client.patch("/ai/settings", json={"ollama_base_url": "http://ollama.test:11434/"}, headers=AUTH)
    assert ollama_client.base_url() == "http://ollama.test:11434"


def test_patch_settings_empty_string_deletes_api_key(client):
    client.patch("/ai/settings", json={"google_api_key": "AIza-test"}, headers=AUTH)
    assert client.get("/ai/settings", headers=AUTH).json()["google_api_key"] != ""
    r = client.patch("/ai/settings", json={"google_api_key": ""}, headers=AUTH)
    assert r.status_code == 200
    assert client.get("/ai/settings", headers=AUTH).json()["google_api_key"] == ""


def test_rag_excerpt_collects_separate_passages(client):
    # 질문 단어가 노트 곳곳에 흩어져 있으면 한 구간이 아니라 각 구간을 골라 담는다
    from routers import ai as ai_router
    filler = "\n\n".join(["관계없는 서론 문장입니다."] * 150)
    content = f"{filler}\n\n알파 설정은 이렇게 한다.\n\n{filler}\n\n베타 설정은 저렇게 한다.\n\n{filler}"
    client.post("/notes", json={"title": "흩어진 노트", "content": content}, headers=AUTH)

    r = client.get("/ai/retrieve", params={"q": "알파 베타"}, headers=AUTH).json()
    assert "알파 설정은 이렇게 한다." in r[0]["excerpt"]
    assert "베타 설정은 저렇게 한다." in r[0]["excerpt"]
    assert len(r[0]["excerpt"]) <= ai_router.RAG_EXCERPT + 20


def test_rag_new_topic_ignores_previous_question(client, monkeypatch):
    # 주제가 바뀌면(TTS → SMB) 앞 질문의 노트가 근거에 섞이지 않는다
    client.post("/notes", json={"title": "TTS 엔진 정리", "content": "TTS 음성 합성 엔진"}, headers=AUTH)
    client.post("/notes", json={"title": "SMB 공유 오류", "content": "SMB 445 포트 확인"}, headers=AUTH)
    system = _capture_system(client, monkeypatch, {
        "messages": [
            {"role": "user", "content": "TTS 뭐야"},
            {"role": "assistant", "content": "음성 합성입니다"},
            {"role": "user", "content": "SMB 안될때"},
        ],
        "use_rag": True,
    })
    assert "SMB 공유 오류" in system
    assert "TTS 엔진 정리" not in system


def test_rag_follow_up_without_topic_uses_previous_question(client, monkeypatch):
    # 이번 질문만으로 노트를 못 찾으면("그건 왜?") 앞 질문과 합쳐 다시 찾는다
    client.post("/notes", json={"title": "SMB 공유 오류", "content": "SMB 445 포트 확인"}, headers=AUTH)
    client.post("/notes", json={"title": "점심 메뉴", "content": "김치찌개"}, headers=AUTH)
    system = _capture_system(client, monkeypatch, {
        "messages": [
            {"role": "user", "content": "SMB 안될때"},
            {"role": "assistant", "content": "포트를 확인하세요"},
            {"role": "user", "content": "그건 왜?"},
        ],
        "use_rag": True,
    })
    assert "SMB 공유 오류" in system
    assert "점심 메뉴" not in system


def test_app_title_and_logo_settings(client):
    # 비어 있으면 화면은 기본값(SpaceNote, 기본 로고)을 쓴다
    s = client.get("/ai/settings", headers=AUTH).json()
    assert s["app_title"] == "" and s["app_logo"] == ""

    logo = "data:image/png;base64,iVBORw0KGgo="
    r = client.patch("/ai/settings", json={"app_title": "  내 우주 노트  ", "app_logo": logo}, headers=AUTH)
    assert r.status_code == 200
    assert r.json()["app_title"] == "내 우주 노트"   # 앞뒤 공백 제거
    assert r.json()["app_logo"] == logo
    for ok in ("data:image/svg+xml;base64,PHN2Zy8+", "data:image/jpeg;base64,/9j/", ""):
        assert client.patch("/ai/settings", json={"app_logo": ok}, headers=AUTH).status_code == 200

    assert client.patch("/ai/settings", json={"app_title": "가" * 41}, headers=AUTH).status_code == 422
    # 이미지 data URL만 받는다 (외부 주소·다른 형식 금지), 크기는 원본 200KB 안팎까지
    for bad in ("🚀", "https://example.com/logo.png", "data:text/html;base64,PGI+",
                "data:image/png;base64," + "A" * 300_000):
        assert client.patch("/ai/settings", json={"app_logo": bad}, headers=AUTH).status_code == 422


def _set_entities(conn, note_id, names):
    conn.execute("DELETE FROM entities WHERE note_id = ?", (note_id,))
    for i, name in enumerate(names):
        conn.execute(
            "INSERT INTO entities (id, note_id, name, type, norm, created_at) VALUES (?, ?, ?, 'tech', ?, '')",
            (f"{note_id}-{i}", note_id, name, norm_name(name)),
        )


def test_entity_scores_match_saved_keywords_exactly(client):
    # 저장된 키워드와 정확히 일치해야 한다 — '자바'가 '자바스크립트' 노트에 걸리지 않게
    from db import get_conn
    from routers.ai import _entity_scores
    js = client.post("/notes", json={"title": "번들러", "content": "자바스크립트 번들러"}, headers=AUTH).json()
    java = client.post("/notes", json={"title": "설치", "content": "자바 설치"}, headers=AUTH).json()
    vec = client.post("/notes", json={"title": "저장소", "content": "벡터 데이터베이스"}, headers=AUTH).json()
    with get_conn() as conn:
        _set_entities(conn, js["id"], ["자바스크립트"])
        _set_entities(conn, java["id"], ["자바"])
        _set_entities(conn, vec["id"], ["벡터 데이터베이스"])

        scores = _entity_scores(conn, ["자바"], "is_archived = 0", [])
        assert set(scores) == {java["id"]}
        assert scores[java["id"]][1] == "자바"

        # 질문에서 붙어 나온 두 단어는 합쳐서도 대조한다
        assert set(_entity_scores(conn, ["벡터", "데이터베이스"], "is_archived = 0", [])) == {vec["id"]}
