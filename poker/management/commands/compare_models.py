"""Compare models' advice on past decisions. See poker/advice/compare.py.

    manage.py compare_models answer --model qwen/qwen4-35b-a3b            # LM Studio
    manage.py compare_models answer --model haiku --via claude             # as Sonnet is asked live
    manage.py compare_models answer --model gpt-6-luna --via codex         # ChatGPT subscription
    manage.py compare_models judge  --run three --models "Qwen 3.6=stored:qwen/qwen3.6-35b-a3b" \\
        "Qwen4=qwen/qwen4-35b-a3b" "Haiku=haiku"
    manage.py compare_models report --run three --models ...same...
"""

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from poker.advice import compare, local


class Command(BaseCommand):
    help = "Offline model comparison: answer | judge | report (each resumable)."

    def add_arguments(self, parser):
        parser.add_argument("phase", choices=["answer", "judge", "report"])
        parser.add_argument("--model", help="answer: model to ask (LM Studio key, or claude model alias)")
        parser.add_argument("--label", default="", help="answer: label stored with each answer")
        parser.add_argument("--via", choices=["lmstudio", "claude", "codex"], default="lmstudio")
        parser.add_argument("--no-schema", action="store_true", help="answer: LM Studio without the JSON schema")
        parser.add_argument("--models", nargs="+", default=[], help='judge/report: "Name=source" each')
        parser.add_argument("--run", default="compare", help="judge/report: name of the judged/report files")
        parser.add_argument("--baseline", default="qwen/qwen3.6-35b-a3b",
                            help="decisions are those with a good stored answer from this model")
        parser.add_argument("--dir", default=str(settings.BASE_DIR / ".tmp" / "compare"))
        parser.add_argument("--limit", type=int, default=0)
        parser.add_argument("--jobs", type=int, default=4, help="parallel claude calls")
        parser.add_argument("--retry-errors", action="store_true")

    def handle(self, *args, **o):
        logging.getLogger("poker.advice").setLevel(logging.INFO)
        d = Path(o["dir"])
        recs = compare.decisions(o["baseline"])
        if o["limit"]:
            recs = recs[: o["limit"]]
        self.stdout.write(f"{len(recs)} decisions")
        if o["phase"] == "answer":
            self.answer(recs, d, o)
            return
        models = compare.parse_models(o["models"])
        if len(models) < 2:
            raise CommandError("--models needs at least two Name=source entries")
        src = compare.Sources(models, d)
        judged_path = d / f"{o['run']}.judged.jsonl"
        judged = compare.load(judged_path)
        if o["phase"] == "judge":
            todo = [r for r in recs if src.all_answered(r)
                    and (r.id not in judged or (o["retry_errors"] and judged[r.id].get("error")))]
            self.stdout.write(f"judging {len(todo)}")
            self._pool(o["jobs"], todo, judged_path,
                       lambda r: compare.judge_one(r, {n: src.get(r, n) for n, _ in models}),
                       lambda row: f"first={(row.get('ranking') or ['-'])[0]}")
        else:
            md = compare.report(recs, src, judged)
            out = d / f"{o['run']}.report.md"
            out.write_text(md)
            self.stdout.write(md)
            self.stdout.write(f"\nwritten to {out}")

    def answer(self, recs, d, o):
        model = o["model"] or ""
        if not model:
            raise CommandError("answer needs --model")
        path = compare.answers_path(d, model)
        answers = compare.load(path)
        todo = [r for r in recs if r.id not in answers or (o["retry_errors"] and answers[r.id].get("error"))]
        label = o["label"] or model
        if o["via"] in ("claude", "codex"):
            self._pool(o["jobs"], todo, path, lambda r: compare.answer_one(r, model, label, o["via"]),
                       lambda row: f"{row.get('action') or ''} {row.get('amount') or ''}")
            return
        if o["no_schema"] and model not in settings.ADVICE_NO_SCHEMA_MODELS:
            settings.ADVICE_NO_SCHEMA_MODELS = [*settings.ADVICE_NO_SCHEMA_MODELS, model]
        for i, r in enumerate(todo, 1):  # one at a time: LM Studio
            if settings.ADVICE_PAUSE_FILE.exists():
                raise CommandError(f"paused ({settings.ADVICE_PAUSE_FILE} exists); rerun to resume")
            err = local.ensure_model(model)
            row = {"rec": r.id, "error": err} if err else compare.answer_one(r, model, label)
            compare.append(path, row)
            self.stdout.write(f"[{i}/{len(todo)}] rec {r.id}: {row.get('action') or ''} {row.get('amount') or ''} "
                              f"{row.get('seconds', '')}s {row.get('error', '')[:200]}")

    def _pool(self, jobs, todo, path, fn, describe):
        with ThreadPoolExecutor(jobs) as pool:
            futs = [pool.submit(fn, r) for r in todo]
            for i, f in enumerate(as_completed(futs), 1):
                row = f.result()
                compare.append(path, row)
                self.stdout.write(f"[{i}/{len(todo)}] rec {row['rec']}: {describe(row)} "
                                  f"{row.get('seconds', '')}s {row.get('error', '')[:200]}")
