"""Compare a candidate local model with a baseline on past decisions. See poker/advice/compare.py."""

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
        parser.add_argument("--candidate", default="qwen4-35b-a3b", help="LM Studio model key")
        parser.add_argument("--candidate-name", default="Qwen4")
        parser.add_argument("--baseline", default="qwen/qwen3.6-35b-a3b", help="model id prefix in stored opinions")
        parser.add_argument("--baseline-name", default="Qwen 3.6")
        parser.add_argument("--no-schema", action="store_true", help="ask the candidate without the JSON schema")
        parser.add_argument("--dir", default=str(settings.BASE_DIR / ".tmp" / "compare"))
        parser.add_argument("--limit", type=int, default=0)
        parser.add_argument("--jobs", type=int, default=4, help="parallel Sonnet calls (judge)")
        parser.add_argument("--retry-errors", action="store_true")

    def handle(self, *args, **o):
        logging.getLogger("poker.advice").setLevel(logging.INFO)
        d = Path(o["dir"])
        slug = o["candidate"].replace("/", "_")
        answers_path, judged_path = d / f"{slug}.answers.jsonl", d / f"{slug}.judged.jsonl"
        recs = compare.decisions(o["baseline"])
        if o["limit"]:
            recs = recs[: o["limit"]]
        self.stdout.write(f"{len(recs)} decisions")
        answers = compare.load(answers_path)
        if o["phase"] == "answer":
            if o["no_schema"] and o["candidate"] not in settings.ADVICE_NO_SCHEMA_MODELS:
                settings.ADVICE_NO_SCHEMA_MODELS = [*settings.ADVICE_NO_SCHEMA_MODELS, o["candidate"]]
            todo = [r for r in recs if r.id not in answers or (o["retry_errors"] and answers[r.id].get("error"))]
            for i, r in enumerate(todo, 1):
                if settings.ADVICE_PAUSE_FILE.exists():
                    raise CommandError(f"paused ({settings.ADVICE_PAUSE_FILE} exists); rerun to resume")
                err = local.ensure_model(o["candidate"])
                row = {"rec": r.id, "error": err} if err else compare.answer_one(r, o["candidate"], o["candidate_name"])
                compare.append(answers_path, row)
                self.stdout.write(f"[{i}/{len(todo)}] rec {r.id}: {row.get('action') or ''} {row.get('amount') or ''} "
                                  f"{row.get('seconds', '')}s {row.get('error', '')[:200]}")
        elif o["phase"] == "judge":
            judged = compare.load(judged_path)
            todo = [r for r in recs if r.id in answers and not answers[r.id].get("error")
                    and (r.id not in judged or (o["retry_errors"] and judged[r.id].get("error")))]
            self.stdout.write(f"judging {len(todo)}")
            with ThreadPoolExecutor(o["jobs"]) as pool:
                futs = {pool.submit(compare.judge_one, r, compare.opinion(r, o["baseline"]), answers[r.id]): r
                        for r in todo}
                for i, f in enumerate(as_completed(futs), 1):
                    row = f.result()
                    compare.append(judged_path, row)
                    self.stdout.write(f"[{i}/{len(todo)}] rec {row['rec']}: better={row.get('better')} "
                                      f"{row['seconds']}s {row.get('error', '')[:200]}")
        else:
            judged = compare.load(judged_path)
            md = compare.report(recs, answers, judged, o["baseline"], o["baseline_name"], o["candidate_name"])
            out = d / f"{slug}.report.md"
            out.write_text(md)
            self.stdout.write(md)
            self.stdout.write(f"\nwritten to {out}")
