import json

import pytest
from django.core.management import call_command

from poker.advice import compare, sonnet
from poker.models import Hand, Recommendation

from .test_advice import FIXTURES

pytestmark = pytest.mark.django_db

QWEN = {"model": "qwen/qwen3.6-35b-a3b", "label": "Qwen", "action": "call", "amount": None,
        "command": "call *", "reasoning": "odds", "error": "", "seconds": 3.0}
SONNET = {"model": "sonnet", "label": "Sonnet", "action": "fold", "amount": None,
          "command": "$0", "reasoning": "weak", "error": "", "seconds": 4.0}


@pytest.fixture
def recs():
    call_command("import_eml", str(FIXTURES))
    h = Hand.objects.get(table__name="b17", number=2)
    mk = lambda point, ops, **kw: Recommendation.objects.create(  # noqa: E731
        hand=h, point=point, decision_key=f"pt-{point}-{len(ops)}-{kw.get('n', 0)}", status="done",
        prompt=f"situation {point}", opinions=ops, actual={"action": "fold", "amount": None},
        snapshot={"to_call": 400, "my_stack": 9000})
    older = mk("r1n1", [QWEN, SONNET])
    newer = mk("r1n1", [QWEN, SONNET], n=1)  # same decision analyzed again: the newer one counts
    flop = mk("r2n1", [QWEN, SONNET])
    mk("r3n1", [dict(QWEN, error="boom", action=""), SONNET])  # baseline failed: excluded
    mk("r4n1", [QWEN, dict(SONNET, error="x")])  # no Sonnet answer: excluded
    return older, newer, flop


def test_decisions_take_newest_per_point_with_good_answers(recs):
    _, newer, flop = recs
    assert [r.id for r in compare.decisions("qwen/qwen3.6")] == [newer.id, flop.id]


def test_order_is_deterministic_and_roughly_balanced():
    assert compare.order_for(7) == compare.order_for(7)
    assert 400 < sum(compare.order_for(i) for i in range(1000)) < 600


def test_judge_maps_blind_labels_back(recs, monkeypatch):
    _, rec, _ = recs
    seen = {}

    def fake_invoke(prompt, resume=None, schema=None, system=None):
        seen.update(prompt=prompt, schema=schema)
        a = {"action_score": 8, "sizing_score": 8, "reasoning_score": 8, "overall_score": 8, "critique": "a"}
        b = dict(a, overall_score=3, critique="b")
        return {"structured_output": {"best_action": "fold", "A": a, "B": b, "better": "A", "summary": "s"},
                "total_cost_usd": 0.02}

    monkeypatch.setattr(sonnet, "_invoke", fake_invoke)
    cand = dict(QWEN, model="qwen4", action="fold", reasoning="CANDIDATE")
    row = compare.judge_one(rec, QWEN, cand)
    assert seen["schema"] is compare.JUDGE_SCHEMA
    assert "actually" not in seen["prompt"]  # the player's move is never shown
    winner = "baseline" if row["baseline_is_A"] else "candidate"
    assert row["better"] == winner
    assert row[winner]["overall_score"] == 8
    a_text = seen["prompt"].split("Coach A answered:")[1].split("Coach B")[0]
    assert ("CANDIDATE" in a_text) != row["baseline_is_A"]


def test_judge_error_is_recorded(recs, monkeypatch):
    monkeypatch.setattr(sonnet, "_invoke", lambda *a, **k: (_ for _ in ()).throw(sonnet.ClaudeError("nope")))
    row = compare.judge_one(recs[1], QWEN, QWEN)
    assert "nope" in row["error"]


def test_report_and_resume(recs, tmp_path, monkeypatch):
    _, newer, flop = recs
    p = tmp_path / "a.jsonl"
    compare.append(p, {"rec": newer.id, **dict(QWEN, model="qwen4", action="fold"), "seconds": 9.0})
    compare.append(p, {"rec": flop.id, **dict(QWEN, model="qwen4"), "seconds": 11.0})
    answers = compare.load(p)
    assert set(answers) == {newer.id, flop.id}
    sc = lambda n: {"action_score": n, "sizing_score": n, "reasoning_score": n, "overall_score": n, "critique": ""}  # noqa: E731
    judged = {
        newer.id: {"rec": newer.id, "baseline_is_A": True, "baseline": sc(4), "candidate": sc(9),
                   "better": "candidate", "best_action": "fold", "summary": "s", "cost": 0.02, "error": ""},
        flop.id: {"rec": flop.id, "error": "timeout"},
    }
    md = compare.report(compare.decisions("qwen/qwen3.6"), answers, judged, "qwen/qwen3.6", "Qwen 3.6", "Qwen4")
    assert "Better answer: Qwen4 1, Qwen 3.6 0, tie 0." in md
    assert "| Qwen4 | 9.00 |" in md
    assert "| preflop | 1 |" in md
    # Mechanical: Qwen4 folded once (agrees with Sonnet and the actual fold), called once.
    assert "| Qwen4 | 50% | 0% | 50% | 50% | 0% | 50% |" in md


def test_answer_phase_resumes(recs, tmp_path, monkeypatch, settings):
    from poker.advice import local
    calls = []
    monkeypatch.setattr(local, "ensure_model", lambda m, log=None: "")
    monkeypatch.setattr(local, "_post", lambda url, payload, timeout, headers=None: (
        calls.append(payload) or {"choices": [{"message": {"content": json.dumps(
            {"action": "fold", "amount": None, "command": "$0", "reasoning": "r"})}}]}))
    call_command("compare_models", "answer", "--dir", str(tmp_path), "--candidate", "q4", "--no-schema")
    call_command("compare_models", "answer", "--dir", str(tmp_path), "--candidate", "q4")
    assert len(calls) == 2 and "response_format" not in calls[0]
    assert len(compare.load(tmp_path / "q4.answers.jsonl")) == 2
