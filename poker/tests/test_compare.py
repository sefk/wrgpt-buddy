import json

import pytest
from django.core.management import call_command

from poker.advice import compare, local, sonnet
from poker.models import Hand, Recommendation

from .test_advice import FIXTURES

pytestmark = pytest.mark.django_db

QWEN = {"model": "qwen/qwen3.6-35b-a3b", "label": "Qwen", "action": "call", "amount": None,
        "command": "call *", "reasoning": "odds", "error": "", "seconds": 3.0}
SONNET = {"model": "sonnet", "label": "Sonnet", "action": "fold", "amount": None,
          "command": "$0", "reasoning": "weak", "error": "", "seconds": 4.0}
MODELS = [("Qwen 3.6", "stored:qwen/qwen3.6"), ("Qwen4", "q4"), ("Haiku", "haiku")]


def sc(n, critique=""):
    return {"action_score": n, "sizing_score": n, "reasoning_score": n, "overall_score": n, "critique": critique}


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


def write_answers(d, recs, source, **over):
    for r in recs:
        compare.append(compare.answers_path(d, source), {"rec": r.id, **dict(QWEN, model=source, **over)})


def test_decisions_take_newest_per_point_with_good_answers(recs):
    _, newer, flop = recs
    assert [r.id for r in compare.decisions("qwen/qwen3.6")] == [newer.id, flop.id]


def test_order_is_deterministic_and_balanced():
    names = ["a", "b", "c"]
    assert compare.order_for(7, names) == compare.order_for(7, names)
    firsts = [compare.order_for(i, names)[0] for i in range(900)]
    assert all(250 < firsts.count(n) < 350 for n in names)


def test_judge_maps_blind_letters_back(recs, monkeypatch):
    _, rec, _ = recs
    seen = {}
    answers = {"Qwen 3.6": QWEN, "Qwen4": dict(QWEN, reasoning="FOUR"), "Haiku": dict(QWEN, reasoning="HAIKU")}
    order = compare.order_for(rec.id, list(answers))
    four = "ABC"[order.index("Qwen4")]

    def fake_invoke(prompt, resume=None, schema=None, system=None, model=None):
        seen.update(prompt=prompt, schema=schema)
        out = {x: sc(3) for x in "ABC"}
        out[four] = sc(9)
        rest = [x for x in "ABC" if x != four]
        return {"structured_output": {"best_action": "fold", **out, "ranking": [four, *rest], "summary": "s"},
                "total_cost_usd": 0.02}

    monkeypatch.setattr(sonnet, "_invoke", fake_invoke)
    row = compare.judge_one(rec, answers)
    assert not row["error"], row
    assert "actually" not in seen["prompt"]  # the player's move is never shown
    assert set(seen["schema"]["required"]) >= {"A", "B", "C", "ranking"}
    assert row["ranking"][0] == "Qwen4" and row["scores"]["Qwen4"]["overall_score"] == 9
    assert "FOUR" in seen["prompt"].split(f"Coach {four} answered:")[1].split("Coach")[0]


def test_judge_rejects_a_bad_ranking(recs, monkeypatch):
    monkeypatch.setattr(sonnet, "_invoke", lambda *a, **k: {"structured_output": {
        "best_action": "f", "A": sc(1), "B": sc(1), "ranking": ["A", "A"], "summary": ""}})
    row = compare.judge_one(recs[1], {"x": QWEN, "y": QWEN})
    assert "permutation" in row["error"]


def test_report(recs, tmp_path):
    _, newer, flop = recs
    write_answers(tmp_path, [newer, flop], "q4", action="fold")
    write_answers(tmp_path, [newer], "haiku")
    compare.append(compare.answers_path(tmp_path, "haiku"), {"rec": flop.id, "error": "timeout"})
    src = compare.Sources(MODELS, tmp_path)
    assert src.all_answered(newer) and not src.all_answered(flop)
    judged = {newer.id: {"rec": newer.id, "order": ["Haiku", "Qwen4", "Qwen 3.6"],
                         "scores": {"Qwen 3.6": sc(4), "Qwen4": sc(9), "Haiku": sc(6, "meh\"}")},
                         "ranking": ["Qwen4", "Haiku", "Qwen 3.6"], "best_action": "fold", "summary": "s",
                         "cost": 0.02, "error": ""}}
    md = compare.report(compare.decisions("qwen/qwen3.6"), src, judged)
    assert "Answered: Qwen 3.6 2, Qwen4 2, Haiku 1" in md
    assert "| Qwen4 | 9.00 | 9.00 | 9.00 | 9.00 | 1 | 1.00 |" in md
    assert "| Qwen4 vs Haiku | 1 | 0 |" in md
    assert "| Qwen 3.6 vs Haiku | 0 | 1 |" in md
    assert "shown first won A 0, B 1, C 0" in md
    assert "meh\"}" not in md and "meh" in md
    # Mechanical: Qwen4 folded both (agrees with Sonnet and the fold played); Qwen 3.6 called.
    assert "| Qwen4 | 100% | 0% | 0% | 100% | 0% | 0% |" in md
    assert "| Qwen 3.6 | 0% | 0% | 100% | 0% | 0% | 100% |" in md


def test_answer_phase_lmstudio_resumes(recs, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(local, "ensure_model", lambda m, log=None: "")
    monkeypatch.setattr(local, "_post", lambda url, payload, timeout, headers=None: (
        calls.append(payload) or {"choices": [{"message": {"content": json.dumps(
            {"action": "fold", "amount": None, "command": "$0", "reasoning": "r"})}}]}))
    call_command("compare_models", "answer", "--dir", str(tmp_path), "--model", "q4", "--no-schema")
    call_command("compare_models", "answer", "--dir", str(tmp_path), "--model", "q4")
    assert len(calls) == 2 and "response_format" not in calls[0]
    assert len(compare.load(tmp_path / "q4.answers.jsonl")) == 2


def test_answer_phase_claude_asks_like_sonnet(recs, tmp_path, monkeypatch):
    seen = []

    def fake_invoke(prompt, resume=None, schema=None, system=None, model=None):
        seen.append((prompt, schema, model))
        return {"session_id": "s", "total_cost_usd": 0.004, "structured_output": {
            "recommendation": {"action": "fold", "amount": None, "command": "$0", "reasoning": "r"},
            "judgement": None}}

    monkeypatch.setattr(sonnet, "_invoke", fake_invoke)
    call_command("compare_models", "answer", "--dir", str(tmp_path), "--model", "haiku", "--via", "claude",
                 "--label", "Haiku")
    rows = compare.load(tmp_path / "haiku.answers.jsonl")
    assert {r["label"] for r in rows.values()} == {"Haiku"}
    assert all(r["action"] == "fold" and r["cost"] == 0.004 for r in rows.values())
    assert {m for _, _, m in seen} == {"haiku"} and all(s is None for _, s, _ in seen)  # live schema
    assert {p for p, _, _ in seen} == {"situation r1n1", "situation r2n1"}


def test_codex_answer(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        out = cmd[cmd.index("-o") + 1]
        schema = json.loads(open(cmd[cmd.index("--output-schema") + 1]).read())
        assert schema["required"] == ["action", "amount", "command", "reasoning"]
        open(out, "w").write(json.dumps({"action": "raise", "amount": "$2,400", "command": "RAISE $2000",
                                         "reasoning": ["a", "b"]}))
        events = '{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":5}}\n'
        return type("P", (), {"returncode": 0, "stdout": events, "stderr": ""})()

    monkeypatch.setattr(compare.subprocess, "run", fake_run)
    o = compare.ask_codex("gpt-6-luna", "Luna", "situation")
    assert not o["error"], o
    assert (o["action"], o["amount"], o["reasoning"]) == ("raise", 2400, "a b")
    assert o["usage"]["output_tokens"] == 5
    cmd = seen["cmd"]
    assert cmd[:2] == ["codex", "exec"] and "--ephemeral" in cmd
    assert cmd[cmd.index("-s") + 1] == "read-only" and cmd[cmd.index("-m") + 1] == "gpt-6-luna"
    assert cmd[-1].endswith("situation")


def test_codex_failure_is_recorded(monkeypatch):
    monkeypatch.setattr(compare.subprocess, "run", lambda cmd, **kw: type(
        "P", (), {"returncode": 1, "stdout": "", "stderr": "rate limited"})())
    assert "rate limited" in compare.ask_codex("m", "M", "p")["error"]
