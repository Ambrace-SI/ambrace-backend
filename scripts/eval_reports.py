"""Run the evaluation agent on synthetic viva transcripts, for comparing models and prompts.

    uv run python scripts/eval_reports.py scripts/fixtures/viva_transcripts.json \
        --model google_genai:gemini-3.8-flash --model google_genai:gemini-3.5-flash-lite

The input is a JSON list of {"case": name, "input": EvaluationInput}. Each
model's report per case is printed and written to `--out` (default: the
gitignored scratch folder `eval-output/`) with its timing. `--case` limits the
run to named cases. Use synthetic transcripts only, never real students.
"""

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings  # noqa: E402
from app.evaluation import build_evaluator  # noqa: E402
from app.evaluation.contracts import EvaluationInput  # noqa: E402
from app.evaluation.ports import EvaluationFailed  # noqa: E402


async def _run(cases: list[dict], specs: list[str], out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    for spec in specs:
        evaluator = build_evaluator(
            spec,
            google_api_key=settings.GOOGLE_API_KEY,
            anthropic_api_key=settings.ANTHROPIC_API_KEY,
        )
        for case in cases:
            data = EvaluationInput.model_validate(case["input"])
            started = time.perf_counter()
            try:
                report = (await evaluator.evaluate(data)).model_dump(mode="json")
                error = None
            except EvaluationFailed as failure:
                report, error = None, str(failure)
            record = {
                "case": case["case"],
                "generator_id": evaluator.id,
                "duration_ms": round((time.perf_counter() - started) * 1000),
                "error": error,
                "report": report,
            }
            name = f"{case['case']}__{evaluator.id.replace(':', '_')}.json"
            (out / name).write_text(
                json.dumps(record, indent=2, ensure_ascii=False), "utf-8"
            )
            print(json.dumps(record, indent=2, ensure_ascii=False))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("input", type=Path, help="JSON list of synthetic cases")
    parser.add_argument(
        "--model",
        action="append",
        help=f"provider:model, repeatable (default {settings.EVALUATION_MODEL})",
    )
    parser.add_argument("--case", action="append", help="run only these cases")
    parser.add_argument("--out", type=Path, default=Path("eval-output"))
    args = parser.parse_args()

    cases = json.loads(args.input.read_text("utf-8"))
    if args.case:
        cases = [c for c in cases if c["case"] in args.case]
    asyncio.run(_run(cases, args.model or [settings.EVALUATION_MODEL], args.out))


if __name__ == "__main__":
    main()
