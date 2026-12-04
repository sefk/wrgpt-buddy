"""Offline experiment: compare a candidate local model with a baseline one on past decisions.

Phases, each resumable (results append to JSONL files, keyed by Recommendation id):
- answer: ask the candidate model the exact stored prompt the baseline answered.
- judge: Sonnet scores both answers blind (labelled A/B in a per-decision random order),
  without the player's actual move, so hindsight can't leak in.
- report: markdown summary, including mechanical grades against Sonnet's stored answer and
  against the move actually played.

Nothing here writes to Recommendation rows.
"""

from __future__ import annotations

import json
import random
import re
import statistics
import time
from collections import Counter, defaultdict
from pathlib import Path

from poker.models import Recommendation

from . import grading, local, sonnet

POINT_RE = re.compile(r"^r(\d+)n\d+$")
STREETS = {1: "preflop", 2: "flop", 3: "turn", 4: "river"}

_score = {"type": "integer", "minimum": 1, "maximum": 10}
_assessment_props = {
    "action_score": _score,
    "sizing_score": _score,
    "reasoning_score": _score,
    "overall_score": _score,
    "critique": {"type": "string"},
}
_assessment = {
    "type": "object",
    "properties": _assessment_props,
    "required": list(_assessment_props),
    "additionalProperties": False,
}
_judge_props = {
    "best_action": {"type": "string"},
    "A": _assessment,
    "B": _assessment,
    "better": {"type": "string", "enum": ["A", "B", "tie"]},
    "summary": {"type": "string"},
}
JUDGE_SCHEMA = {
    "type": "object",
    "properties": _judge_props,
    "required": list(_judge_props),
    "additionalProperties": False,
}
JUDGE_SYSTEM = (
    "You are an expert no-limit hold'em coach grading other coaches' advice for one player in a "
    "slow email tournament. You always answer with the structured output. Be strict and specific."
)
JUDGE_INSTRUCTIONS = """\
Two coaches, A and B, were each given exactly the situation above and asked for the single best action.

First decide for yourself what the best action is (`best_action`, one short line such as "fold" or "raise to $2,400").
Then score each answer from 1 (terrible) to 10 (what a strong professional would do):
- action_score: is the action (fold/check/call/bet/raise/all-in) right?
- sizing_score: is the amount right? If the action takes no amount (fold/check/call), score whether choosing an unsized action was right (same as action_score unless sizing was the real question).
- reasoning_score: is the reasoning correct, relevant and free of factual errors about the situation (cards, position, pot, stacks)?
- overall_score: your overall grade for the answer as advice to act on.
- critique: 1-3 sentences on what is right or wrong.
`better` is "A", "B", or "tie" (only if they are equally good). `summary` is 1-3 sentences.

Coach A answered:
{a}

Coach B answered:
{b}"""


def decisions(baseline_prefix: str) -> list[Recommendation]:
    """The newest done Recommendation per decision with a good baseline answer and a good Sonnet answer."""
    latest = {}
    for r in Recommendation.objects.filter(status=Recommendation.DONE).order_by("created_at", "id"):
        if opinion(r, baseline_prefix) and _good(r, "Sonnet"):
            latest[(r.hand_id, r.point or r.decision_key)] = r
    return sorted(latest.values(), key=lambda r: r.id)


def _good(rec, label):
    return next((o for o in rec.opinions if o.get("label") == label and not o.get("error")), None)


def opinion(rec, model_prefix: str) -> dict | None:
    """The baseline model's successful opinion in `rec` (matched by model id prefix)."""
    return next((o for o in rec.opinions
                 if (o.get("model") or "").startswith(model_prefix) and not o.get("error")), None)


def load(path: Path) -> dict[int, dict]:
    out = {}
    if path.exists():
        for line in path.read_text().splitlines():
            if line.strip():
                row = json.loads(line)
                out[row["rec"]] = row
    return out


def append(path: Path, row: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(json.dumps(row) + "\n")


def answer_one(rec, model: str, label: str) -> dict:
    o = local.ask(model, label, rec.prompt)
    return {"rec": rec.id, **o}


def order_for(rec_id: int, seed: str = "compare") -> bool:
    """True if the baseline is shown as A. Deterministic per decision, balanced overall."""
    return random.Random(f"{seed}-{rec_id}").random() < 0.5


def judge_prompt(rec, a: dict, b: dict) -> str:
    return rec.prompt + "\n\n" + JUDGE_INSTRUCTIONS.format(a=sonnet._fmt(a), b=sonnet._fmt(b))


def judge_one(rec, base: dict, cand: dict) -> dict:
    """Blind Sonnet comparison. Returns a row with scores mapped back to baseline/candidate."""
    base_is_a = order_for(rec.id)
    a, b = (base, cand) if base_is_a else (cand, base)
    t0 = time.monotonic()
    row = {"rec": rec.id, "baseline_is_A": base_is_a}
    try:
        data = sonnet._invoke(judge_prompt(rec, a, b), schema=JUDGE_SCHEMA, system=JUDGE_SYSTEM)
        j = data["structured_output"]
        row.update(
            best_action=j["best_action"], summary=j["summary"],
            baseline=j["A" if base_is_a else "B"], candidate=j["B" if base_is_a else "A"],
            better={"tie": "tie", "A": "baseline" if base_is_a else "candidate",
                    "B": "candidate" if base_is_a else "baseline"}[j["better"]],
            cost=float(data.get("total_cost_usd") or 0), error="",
        )
    except Exception as e:  # noqa: BLE001 - recorded; rerun retries it
        row["error"] = f"{type(e).__name__}: {e}"
    row["seconds"] = round(time.monotonic() - t0, 1)
    return row


def street(rec) -> str:
    m = POINT_RE.match(rec.point or "")
    if m:
        return STREETS.get(int(m[1]), "?")
    return (rec.snapshot or {}).get("street") or "live"


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return f"{statistics.mean(xs):.2f}" if xs else "-"


def report(recs, answers: dict, judged: dict, base_prefix: str, base_name: str, cand_name: str) -> str:
    """Markdown summary of the experiment."""
    by_id = {r.id: r for r in recs}
    lines = [f"# {cand_name} vs {base_name}", ""]
    n = len(recs)
    ok_c = [i for i, a in answers.items() if i in by_id and not a.get("error")]
    lines += [f"Decisions: {n}. {cand_name} answered {len(ok_c)} "
              f"({sum(1 for a in answers.values() if a.get('error'))} errors). "
              f"Sonnet judged {sum(1 for j in judged.values() if not j.get('error'))}.", ""]

    # Mechanical grades vs Sonnet's stored answer and vs the move actually played.
    lines += ["## Agreement (mechanical)", "",
              "| | vs Sonnet: agree | size differs | different action | vs your move: agree | size differs | different action |",
              "|---|---|---|---|---|---|---|"]
    for name, get in ((base_name, lambda r: opinion(r, base_prefix)), (cand_name, lambda r: answers.get(r.id))):
        vs_s, vs_a = Counter(), Counter()
        for r in recs:
            o = get(r)
            if not o or o.get("error"):
                continue
            snap = r.snapshot or {}
            vs_s[grading.grade(o, _good(r, "Sonnet"), snap.get("to_call"), snap.get("my_stack"))] += 1
            if r.actual:
                vs_a[grading.grade(o, r.actual, snap.get("to_call"), snap.get("my_stack"))] += 1

        def pct(c, k):
            tot = sum(v for kk, v in c.items() if kk)
            return f"{100 * c[k] / tot:.0f}%" if tot else "-"
        lines.append(f"| {name} | " + " | ".join(pct(vs_s, k) for k in (grading.AGREE, grading.SIZE, grading.DIFFERENT))
                     + " | " + " | ".join(pct(vs_a, k) for k in (grading.AGREE, grading.SIZE, grading.DIFFERENT)) + " |")
    lines.append("")

    good = [(by_id[i], j) for i, j in judged.items() if i in by_id and not j.get("error")]
    if good:
        lines += ["## Sonnet's blind scores (1-10)", "",
                  "| | overall | action | sizing | reasoning |", "|---|---|---|---|---|"]
        for side, name in (("baseline", base_name), ("candidate", cand_name)):
            lines.append(f"| {name} | " + " | ".join(
                _mean(j[side][k] for _, j in good)
                for k in ("overall_score", "action_score", "sizing_score", "reasoning_score")) + " |")
        better = Counter(j["better"] for _, j in good)
        lines += ["", f"Better answer: {cand_name} {better['candidate']}, {base_name} {better['baseline']}, "
                  f"tie {better['tie']}.", ""]
        # Position bias check: how often A won, whichever model it was.
        a_wins = sum(1 for _, j in good if (j["better"] == "baseline") == j["baseline_is_A"] and j["better"] != "tie")
        lines += [f"(Position check: the answer shown as A won {a_wins} of "
                  f"{sum(1 for _, j in good if j['better'] != 'tie')} non-ties.)", ""]

        lines += ["### By street", "", f"| street | n | {base_name} overall | {cand_name} overall | {cand_name} better | {base_name} better | tie |",
                  "|---|---|---|---|---|---|---|"]
        groups = defaultdict(list)
        for r, j in good:
            groups[street(r)].append(j)
        order = ["preflop", "flop", "turn", "river"]
        for s in sorted(groups, key=lambda s: order.index(s) if s in order else 9):
            js = groups[s]
            c = Counter(j["better"] for j in js)
            lines.append(f"| {s} | {len(js)} | {_mean(j['baseline']['overall_score'] for j in js)} | "
                         f"{_mean(j['candidate']['overall_score'] for j in js)} | {c['candidate']} | {c['baseline']} | {c['tie']} |")
        lines.append("")

        diffs = sorted(good, key=lambda rj: rj[1]["candidate"]["overall_score"] - rj[1]["baseline"]["overall_score"])
        for title, sel in ((f"Biggest {base_name} wins", diffs[:5]), (f"Biggest {cand_name} wins", diffs[::-1][:5])):
            lines += [f"### {title}", ""]
            for r, j in sel:
                d = j["candidate"]["overall_score"] - j["baseline"]["overall_score"]
                if (d >= 0 if "Biggest " + base_name in title else d <= 0):
                    continue
                b, c = opinion(r, base_prefix), answers[r.id]
                lines += [f"- **{r.hand} {r.point}** ({street(r)}): {base_name} {_act(b)} → {j['baseline']['overall_score']}, "
                          f"{cand_name} {_act(c)} → {j['candidate']['overall_score']}. Sonnet: {j['best_action']}. "
                          f"{j['summary'].strip().rstrip('\"}').strip()}"]
            lines.append("")

    secs_c = [a["seconds"] for i, a in answers.items() if i in by_id and not a.get("error")]
    secs_b = [opinion(r, base_prefix)["seconds"] for r in recs]
    cost = sum(j.get("cost", 0) for j in judged.values())
    lines += ["## Cost and speed", "",
              f"- Median answer time: {base_name} {statistics.median(secs_b):.1f}s (as recorded live), "
              f"{cand_name} {statistics.median(secs_c):.1f}s." if secs_c else "",
              f"- Sonnet judging: ${cost:.2f} at API list prices (covered by the subscription).", ""]
    return "\n".join(lines)


def _act(o):
    return f"{o['action']}" + (f" ${o['amount']:,}" if o.get("amount") is not None else "")
