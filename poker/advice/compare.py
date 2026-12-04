"""Offline experiment: compare models' advice on past decisions.

Phases, each resumable (results append to JSONL files under one directory, keyed by
Recommendation id):
- answer: ask a model the exact stored prompt of each decision, through LM Studio, the claude
  CLI (exactly as Sonnet is asked live) or the codex CLI (an OpenAI model on the ChatGPT
  subscription, read-only in an empty directory, with the recommendation schema).
- judge: Sonnet scores every model's answer blind (labelled A, B, C… in a per-decision random
  order) and ranks them, without the player's actual move, so hindsight can't leak in.
- report: markdown summary, including mechanical grades against Sonnet's stored answer and
  against the move actually played.

A model in a comparison is "Name=source": source `stored:<model id prefix>` takes the answer
the live app recorded (e.g. Qwen 3.6), anything else names an answers file from the answer
phase. Nothing here writes to Recommendation rows.
"""

from __future__ import annotations

import itertools
import json
import random
import re
import statistics
import string
import subprocess
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path

from poker.models import Recommendation

from . import grading, local, sonnet
from .prompt import RECOMMENDATION_SCHEMA

POINT_RE = re.compile(r"^r(\d+)n\d+$")
STREETS = {1: "preflop", 2: "flop", 3: "turn", 4: "river"}
SCORES = ("overall_score", "action_score", "sizing_score", "reasoning_score")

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
JUDGE_SYSTEM = (
    "You are an expert no-limit hold'em coach grading other coaches' advice for one player in a "
    "slow email tournament. You always answer with the structured output. Be strict and specific."
)
JUDGE_INSTRUCTIONS = """\
{n} coaches, {letters}, were each given exactly the situation above and asked for the single best action.

First decide for yourself what the best action is (`best_action`, one short line such as "fold" or "raise to $2,400").
Then score each answer from 1 (terrible) to 10 (what a strong professional would do):
- action_score: is the action (fold/check/call/bet/raise/all-in) right?
- sizing_score: is the amount right? If the action takes no amount (fold/check/call), score whether choosing an unsized action was right (same as action_score unless sizing was the real question).
- reasoning_score: is the reasoning correct, relevant and free of factual errors about the situation (cards, position, pot, stacks)?
- overall_score: your overall grade for the answer as advice to act on.
- critique: 1-3 sentences on what is right or wrong.
`ranking` lists every coach's letter once, best answer first. `summary` is 1-3 sentences.
{answers}"""


def letters(n: int) -> list[str]:
    return list(string.ascii_uppercase[:n])


def judge_schema(n: int) -> dict:
    ls = letters(n)
    props = {
        "best_action": {"type": "string"},
        **{x: _assessment for x in ls},
        "ranking": {"type": "array", "items": {"type": "string", "enum": ls}, "minItems": n, "maxItems": n},
        "summary": {"type": "string"},
    }
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


def parse_models(specs: list[str]) -> list[tuple[str, str]]:
    out = []
    for s in specs:
        if "=" not in s:
            raise ValueError(f"model spec {s!r} is not Name=source")
        name, src = s.split("=", 1)
        out.append((name.strip(), src.strip()))
    return out


def slug(source: str) -> str:
    return source.replace("/", "_")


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
    """A model's successful opinion stored in `rec` (matched by model id prefix)."""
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


def answers_path(d: Path, source: str) -> Path:
    return d / f"{slug(source)}.answers.jsonl"


CODEX_BIN = "codex"
CODEX_TIMEOUT_S = 300


def ask_codex(model: str, label: str, prompt: str) -> dict:
    """One `codex exec` turn: the local models' system line plus the stored prompt, answered
    under the recommendation schema. Runs read-only in an empty temp dir, nothing saved."""
    out = {"model": model, "label": label, "action": "", "amount": None, "command": "",
           "reasoning": "", "error": "", "seconds": 0.0}
    t0 = time.monotonic()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            schema, answer = Path(tmp) / "schema.json", Path(tmp) / "answer.json"
            schema.write_text(json.dumps(RECOMMENDATION_SCHEMA))
            p = subprocess.run(
                [CODEX_BIN, "exec", "--ephemeral", "--skip-git-repo-check", "-m", model, "-s", "read-only",
                 "-C", str(work), "--output-schema", str(schema), "-o", str(answer), "--json",
                 f"{local.SYSTEM}\n\n{prompt}"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=CODEX_TIMEOUT_S)
            if p.returncode != 0 or not answer.exists():
                raise RuntimeError(f"codex exited {p.returncode}: {(p.stderr or p.stdout)[-300:]}")
            out.update(local._normalize(local._parse(answer.read_text())))
            usage = next((json.loads(l).get("usage") for l in p.stdout.splitlines()
                          if '"turn.completed"' in l), None)
            if usage:
                out["usage"] = usage
    except Exception as e:  # noqa: BLE001 - recorded, never raised
        out["error"] = f"{type(e).__name__}: {e}"
    out["seconds"] = round(time.monotonic() - t0, 1)
    return out


def answer_one(rec, model: str, label: str, via: str = "lmstudio") -> dict:
    if via == "claude":
        o, _, cost = sonnet.recommend(rec.prompt, model=model, label=label)
        o = {**o, "cost": cost}
    elif via == "codex":
        o = ask_codex(model, label, rec.prompt)
    else:
        o = local.ask(model, label, rec.prompt)
    return {"rec": rec.id, **o}


class Sources:
    """Each model's answer per decision, from stored opinions or answers files."""

    def __init__(self, models: list[tuple[str, str]], d: Path):
        self.models = models
        self.files = {src: load(answers_path(d, src)) for _, src in models if not src.startswith("stored:")}

    def get(self, rec, name: str) -> dict | None:
        src = dict(self.models)[name]
        if src.startswith("stored:"):
            return opinion(rec, src.removeprefix("stored:"))
        o = self.files[src].get(rec.id)
        return o if o and not o.get("error") else None

    def all_answered(self, rec) -> bool:
        return all(self.get(rec, name) for name, _ in self.models)


def order_for(rec_id: int, names: list[str], seed: str = "compare") -> list[str]:
    """`names` in a per-decision random order (deterministic, balanced overall)."""
    order = list(names)
    random.Random(f"{seed}-{rec_id}-{len(names)}").shuffle(order)
    return order


def judge_prompt(rec, answers: list[dict]) -> str:
    ls = letters(len(answers))
    body = "".join(f"\nCoach {x} answered:\n{sonnet._fmt(a)}\n" for x, a in zip(ls, answers))
    return rec.prompt + "\n\n" + JUDGE_INSTRUCTIONS.format(
        n=len(answers), letters=", ".join(ls), answers=body)


def judge_one(rec, by_name: dict[str, dict]) -> dict:
    """Blind Sonnet comparison of every model's answer. Returns a row keyed by model name."""
    order = order_for(rec.id, list(by_name))
    ls = letters(len(order))
    t0 = time.monotonic()
    row = {"rec": rec.id, "order": order}
    try:
        data = sonnet._invoke(judge_prompt(rec, [by_name[n] for n in order]),
                              schema=judge_schema(len(order)), system=JUDGE_SYSTEM)
        j = data["structured_output"]
        name_of = dict(zip(ls, order))
        ranking = [name_of[x] for x in j["ranking"] if x in name_of]
        if sorted(ranking) != sorted(order):
            raise ValueError(f"ranking {j['ranking']} is not a permutation of {ls}")
        row.update(best_action=j["best_action"], summary=j["summary"],
                   scores={name_of[x]: j[x] for x in ls}, ranking=ranking,
                   cost=float(data.get("total_cost_usd") or 0), error="")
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


def _act(o):
    return f"{o['action']}" + (f" ${o['amount']:,}" if o.get("amount") is not None else "")


def _clean(s: str) -> str:
    return s.strip().rstrip('"}').strip()


def report(recs, src: Sources, judged: dict) -> str:
    """Markdown summary of the experiment."""
    names = [n for n, _ in src.models]
    by_id = {r.id: r for r in recs}
    lines = [f"# {' vs '.join(names)}", ""]
    good = [(by_id[i], j) for i, j in judged.items() if i in by_id and not j.get("error")]
    lines += [f"Decisions: {len(recs)}. Answered: "
              + ", ".join(f"{n} {sum(1 for r in recs if src.get(r, n))}" for n in names)
              + f". Sonnet judged {len(good)}.", ""]

    # Mechanical grades vs Sonnet's stored answer and vs the move actually played.
    lines += ["## Agreement (mechanical)", "",
              "| | vs Sonnet: agree | size differs | different action | vs your move: agree | size differs | different action |",
              "|---|---|---|---|---|---|---|"]
    for name in names:
        vs_s, vs_a = Counter(), Counter()
        for r in recs:
            o = src.get(r, name)
            if not o:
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

    if good:
        firsts = Counter(j["ranking"][0] for _, j in good)
        lines += ["## Sonnet's blind scores (1-10)", "",
                  "| | overall | action | sizing | reasoning | ranked first | avg rank |", "|---|---|---|---|---|---|---|"]
        for n in names:
            lines.append(f"| {n} | " + " | ".join(_mean(j["scores"][n][k] for _, j in good) for k in SCORES)
                         + f" | {firsts[n]} | {_mean(j['ranking'].index(n) + 1 for _, j in good)} |")
        lines.append("")
        if len(names) > 2:
            lines += ["### Head to head (from Sonnet's ranking)", "", "| | wins | losses |", "|---|---|---|"]
            for a, b in itertools.combinations(names, 2):
                aw = sum(1 for _, j in good if j["ranking"].index(a) < j["ranking"].index(b))
                lines.append(f"| {a} vs {b} | {aw} | {len(good) - aw} |")
            lines.append("")
        pos = Counter(j["order"].index(j["ranking"][0]) for _, j in good)
        lines += ["(Position check: the answer shown first won "
                  + ", ".join(f"{letters(len(names))[i]} {pos[i]}" for i in range(len(names)))
                  + f" of {len(good)}; even would be about {len(good) // len(names)} each.)", ""]

        lines += ["### Overall score by street", "",
                  "| street | n | " + " | ".join(names) + " | " + " | ".join(f"{n} first" for n in names) + " |",
                  "|---|---|" + "---|" * (2 * len(names))]
        groups = defaultdict(list)
        for r, j in good:
            groups[street(r)].append(j)
        order = ["preflop", "flop", "turn", "river"]
        for s in sorted(groups, key=lambda s: order.index(s) if s in order else 9):
            js = groups[s]
            c = Counter(j["ranking"][0] for j in js)
            lines.append(f"| {s} | {len(js)} | " + " | ".join(_mean(j["scores"][n]["overall_score"] for j in js) for n in names)
                         + " | " + " | ".join(str(c[n]) for n in names) + " |")
        lines.append("")

        lines += ["### Lowest scores per model", ""]
        for n in names:
            worst = sorted(good, key=lambda rj: rj[1]["scores"][n]["overall_score"])[:3]
            lines += [f"**{n}**", ""]
            for r, j in worst:
                lines.append(f"- {r.hand} {r.point} ({street(r)}): {_act(src.get(r, n))} → "
                             f"{j['scores'][n]['overall_score']}. Sonnet: {j['best_action']}. "
                             f"{_clean(j['scores'][n]['critique'])}")
            lines.append("")

    lines += ["## Cost and speed", ""]
    for n in names:
        rows = [src.get(r, n) for r in recs]
        secs = [o["seconds"] for o in rows if o]
        cost = sum(o.get("cost", 0) or 0 for o in rows if o)
        stored = dict(src.models)[n].startswith("stored:")
        lines.append(f"- {n}: median {statistics.median(secs):.1f}s a decision"
                     + (" (as recorded live)" if stored else "")
                     + (f", ${cost:.2f} at API list prices" if cost else "") + "." if secs else f"- {n}: no answers.")
    jc = sum(j.get("cost", 0) for _, j in good)
    lines += [f"- Sonnet judging: ${jc:.2f} at API list prices (covered by the subscription).", ""]
    return "\n".join(lines)
