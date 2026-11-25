from graph_eval import rag_quality as rq


def test_average_precision_rewards_useful_notes_on_top():
    assert rq.average_precision([1, 0, 0]) == 1.0
    assert rq.average_precision([0, 0, 1]) == 1 / 3
    assert rq.average_precision([1, 0, 1]) == (1 + 2 / 3) / 2
    assert rq.average_precision([0, 0]) == 0.0
    assert rq.average_precision([]) is None


def test_ratio_and_mean_skip_empty():
    assert rq.ratio([1, 0, 1, 1]) == 0.75
    assert rq.ratio([]) is None
    assert rq.mean([None, 0.5, 1.0]) == 0.75


def test_cosine():
    assert rq.cosine([1, 0], [1, 0]) == 1.0
    assert rq.cosine([1, 0], [0, 1]) == 0.0
    assert rq.cosine([0, 0], [1, 0]) == 0.0


def test_split_sections_keeps_note_body_blank_lines_in_notes():
    system = ("You are assistant.\n\n[답변 규칙]\n- 규칙\n\n[지식 그래프]\n- A —사용한다→ B"
              "\n\n[참고 노트]\n# 제목\n본문\n\n[본문 속 대괄호] 계속")
    s = rq.split_sections(system)
    assert s["base"] == len("You are assistant.")
    assert s["rules"] > 0 and s["facts"] > 0
    assert s["notes"] == len("참고 노트]\n# 제목\n본문") + len("본문 속 대괄호] 계속")


def test_facts_block_excludes_note_bullets():
    system = "b\n\n[지식 그래프]\n- A —x→ B\n- C —y→ D\n\n[참고 노트]\n# t\n- 본문 글머리표"
    assert rq._facts_block(system).count("\n- ") == 2
    assert rq._facts_block("b\n\n[참고 노트]\n- x") == ""


def test_rag_context_starts_at_retrieved_part():
    assert rq._rag_context("base\n\n[답변 규칙]\nx\n\n[지식 그래프]\ny\n\n[참고 노트]\nz").startswith("[지식 그래프]")
    assert rq._rag_context("base\n\n[참고 노트]\nz") == "[참고 노트]\nz"
    assert rq._rag_context("base") == ""
