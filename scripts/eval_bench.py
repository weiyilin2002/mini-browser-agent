"""Real-task evaluation benchmark for mini-browser-agent (M6-3).

Runs a suite of public sandbox web tasks using the real LLM configured in ``.env``.
Each task specifies a Pydantic ``output_model`` contract so ``AgentLoop`` embeds
an inlined JSON Schema into the ``finish`` tool, enforces ``TypeAdapter``
validation, and triggers a one-shot repair turn on schema mismatch.

Outputs a Markdown summary table with Self-Reported Success, Strict Structured
Rule Check, and independent LLM-as-a-Judge pass rates alongside step/token/cost
metrics.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from pydantic import BaseModel, TypeAdapter

from mini_browser_agent.agent import AgentLoop
from mini_browser_agent.cdp import HeadlessBrowser
from mini_browser_agent.config import LLMConfig
from mini_browser_agent.judge import evaluate_run
from mini_browser_agent.llm import OpenAIClient
from mini_browser_agent.models import Usage

_ANY_ADAPTER: TypeAdapter[Any] = TypeAdapter(Any)


def _dump_output(value: Any) -> Any:
    """Convert Pydantic models / lists of models into JSON-native values."""
    if value is None:
        return None
    return _ANY_ADAPTER.dump_python(value, mode="json")


# ── Pydantic output contracts ──────────────────────────────────────


class ExamplePageResult(BaseModel):
    title: str
    h1: str | None = None
    href: str


class QuoteItem(BaseModel):
    text: str
    author: str
    tags: list[str]


class QuoteBrief(BaseModel):
    text: str
    author: str


class BookItem(BaseModel):
    title: str
    price_gbp: float
    in_stock: bool


class BookPriceBrief(BaseModel):
    title: str
    price: str


class BooksMysteryResult(BaseModel):
    category: str
    total_results: int
    books: list[BookPriceBrief]


class HttpbinHtmlResult(BaseModel):
    heading: str
    paragraph_count: int
    snippet: str


# ── Strict structural rule checks (no prose extraction fallback) ───


def _check_example(output: Any) -> bool:
    if not isinstance(output, dict):
        return False
    h1 = output.get("h1")
    return (
        bool(str(output.get("title", "")).strip())
        and (h1 is None or isinstance(h1, str))
        and "http" in str(output.get("href", ""))
    )


def _check_quotes_top5(output: Any) -> bool:
    if not isinstance(output, list) or len(output) != 5:
        return False
    return all(
        isinstance(item, dict)
        and bool(str(item.get("text", "")).strip())
        and bool(str(item.get("author", "")).strip())
        and isinstance(item.get("tags"), list)
        for item in output
    )


def _check_quotes_page2(output: Any) -> bool:
    if not isinstance(output, list) or len(output) != 3:
        return False
    return all(
        isinstance(item, dict)
        and bool(str(item.get("text", "")).strip())
        and bool(str(item.get("author", "")).strip())
        for item in output
    )


def _check_books_top5_sorted(output: Any) -> bool:
    if not isinstance(output, list) or len(output) != 5:
        return False
    prices: list[float] = []
    for item in output:
        if not isinstance(item, dict) or not str(item.get("title", "")).strip():
            return False
        price = item.get("price_gbp")
        if not isinstance(price, (int, float)) or isinstance(price, bool) or price <= 0:
            return False
        if not isinstance(item.get("in_stock"), bool):
            return False
        prices.append(float(price))
    return prices == sorted(prices)


def _check_books_mystery(output: Any) -> bool:
    if not isinstance(output, dict):
        return False
    if "mystery" not in str(output.get("category", "")).lower():
        return False
    total = output.get("total_results")
    if not isinstance(total, int) or isinstance(total, bool) or total <= 0:
        return False
    books = output.get("books")
    return (
        isinstance(books, list)
        and len(books) == 3
        and all(
            isinstance(b, dict)
            and bool(str(b.get("title", "")).strip())
            and bool(str(b.get("price", "")).strip())
            for b in books
        )
    )


def _check_httpbin_html(output: Any) -> bool:
    if not isinstance(output, dict):
        return False
    count = output.get("paragraph_count")
    return (
        bool(str(output.get("heading", "")).strip())
        and isinstance(count, int)
        and not isinstance(count, bool)
        and count >= 1
        and len(str(output.get("snippet", "")).strip()) >= 10
    )


@dataclass(frozen=True)
class BenchTask:
    name: str
    prompt: str
    output_model: Any
    rule_check: Callable[[Any], bool]


BENCHMARK_TASKS: tuple[BenchTask, ...] = (
    BenchTask(
        name="example_basic",
        prompt=(
            "Open https://example.com, read the page title, h1 heading text "
            "(use null if the page has no h1 element), and the href of the first link. "
            "Save them to result.json and finish with that JSON object."
        ),
        output_model=ExamplePageResult,
        rule_check=_check_example,
    ),
    BenchTask(
        name="quotes_top5",
        prompt=(
            "Open https://quotes.toscrape.com/ and extract the first 5 quotes as a "
            'JSON list where each item has keys "text" (string), "author" (string), '
            'and "tags" (list of strings). Save to quotes.json and finish with that JSON list.'
        ),
        output_model=list[QuoteItem],
        rule_check=_check_quotes_top5,
    ),
    BenchTask(
        name="quotes_page2",
        prompt=(
            "Open https://quotes.toscrape.com/, navigate to page 2 by clicking the Next link, "
            "and extract the first 3 quotes on page 2 as a JSON list with keys "
            '"text" (string) and "author" (string). Finish with that JSON list.'
        ),
        output_model=list[QuoteBrief],
        rule_check=_check_quotes_page2,
    ),
    BenchTask(
        name="books_top5_sorted",
        prompt=(
            "Open https://books.toscrape.com/ and extract the first 5 books on page 1. "
            'Each item must have keys "title" (string), "price_gbp" (float without £ symbol), '
            'and "in_stock" (boolean). Sort the list ascending by price_gbp in Python, '
            "save to books.json, and finish with that sorted JSON list."
        ),
        output_model=list[BookItem],
        rule_check=_check_books_top5_sorted,
    ),
    BenchTask(
        name="books_mystery_cat",
        prompt=(
            'Open https://books.toscrape.com/, navigate to the "Mystery" category page, '
            "and return a JSON object with keys: "
            '"category" (string), "total_results" (int), and "books" '
            '(list of first 3 books, each with "title" and "price" strings).'
        ),
        output_model=BooksMysteryResult,
        rule_check=_check_books_mystery,
    ),
    BenchTask(
        name="httpbin_html",
        prompt=(
            "Open https://httpbin.org/html, read the h1 heading, count the <p> paragraphs, "
            "take the first 60 characters of the first paragraph as snippet, and finish "
            'with a JSON object {"heading": ..., "paragraph_count": int, "snippet": ...}.'
        ),
        output_model=HttpbinHtmlResult,
        rule_check=_check_httpbin_html,
    ),
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run real-task benchmark for mini-browser-agent.")
    parser.add_argument("--max-steps", type=int, default=15, help="Max steps per task")
    parser.add_argument("--timeout", type=float, default=120.0, help="Timeout per task (s)")
    parser.add_argument("--cell-timeout", type=float, default=45.0, help="REPL cell timeout (s)")
    parser.add_argument("--vision", action="store_true", help="Enable screenshot vision input")
    parser.add_argument("--no-judge", action="store_true", help="Skip post-run LLM judge audit")
    parser.add_argument(
        "--tasks",
        help="Comma-separated subset of task names to run",
    )
    parser.add_argument("--out", help="Optional path to write full JSON evaluation report")
    parser.add_argument("--dry-run", action="store_true", help="List tasks without calling any API")
    return parser.parse_args()


def _select_tasks(raw_names: str | None) -> list[BenchTask]:
    if not raw_names:
        return list(BENCHMARK_TASKS)
    wanted = {name.strip() for name in raw_names.split(",") if name.strip()}
    selected = [t for t in BENCHMARK_TASKS if t.name in wanted]
    missing = wanted - {t.name for t in selected}
    if missing:
        raise ValueError(f"Unknown task name(s): {', '.join(sorted(missing))}")
    return selected


def _format_markdown(rows: list[dict[str, Any]], *, model: str, use_judge: bool) -> str:
    header = (
        "| Task | Status | Self OK | Rule OK | Judge | Score | Steps | Time (s) | Tokens | Cost ($) |\n"
        "|---|---|---|---|---|---|---|---|---|---|"
    )
    lines = [header]
    for r in rows:
        judge_str = "N/A" if not use_judge else ("PASS" if r["judge_passed"] else "FAIL")
        score_str = "N/A" if not use_judge else f"{r['judge_score']:.2f}"
        total_tok = r["total_usage"]["input_tokens"] + r["total_usage"]["output_tokens"]
        lines.append(
            f"| `{r['name']}` | {r['status']} | {'PASS' if r['success'] else 'FAIL'} "
            f"| {'PASS' if r['rule_ok'] else 'FAIL'} | {judge_str} | {score_str} "
            f"| {r['steps']} | {r['duration_s']:.1f} | {total_tok} | {r['total_cost']:.5f} |"
        )

    n = len(rows) or 1
    self_ok = sum(1 for r in rows if r["success"])
    rule_ok = sum(1 for r in rows if r["rule_ok"])
    judge_ok = sum(1 for r in rows if r["judge_passed"])
    avg_steps = sum(r["steps"] for r in rows) / n
    avg_dur = sum(r["duration_s"] for r in rows) / n
    sum_in = sum(r["total_usage"]["input_tokens"] for r in rows)
    sum_out = sum(r["total_usage"]["output_tokens"] for r in rows)
    sum_cost = sum(r["total_cost"] for r in rows)

    summary = [
        "",
        f"**Model**: `{model}` | **Tasks**: {len(rows)}",
        f"- Self-Reported Success: {self_ok}/{len(rows)} ({self_ok / n * 100:.1f}%)",
        f"- Strict Rule Check Pass Rate: {rule_ok}/{len(rows)} ({rule_ok / n * 100:.1f}%)",
    ]
    if use_judge:
        summary.append(f"- Judge Pass Rate: {judge_ok}/{len(rows)} ({judge_ok / n * 100:.1f}%)")
    summary.extend([
        f"- Avg Steps: {avg_steps:.2f} | Avg Duration: {avg_dur:.1f}s",
        f"- Total Tokens: {sum_in + sum_out} (in={sum_in}, out={sum_out})",
        f"- Total Estimated Cost: ${sum_cost:.5f}",
    ])
    return "\n".join(lines + summary)


async def run_benchmark(args: argparse.Namespace) -> int:
    load_dotenv(override=False)
    tasks = _select_tasks(args.tasks)

    if args.dry_run:
        print(f"Benchmark tasks ({len(tasks)}):")
        for task in tasks:
            print(f"  - {task.name}: {task.prompt}")
        return 0

    llm_cfg = LLMConfig.from_env()
    if not llm_cfg.api_key:
        print("Error: LLM_API_KEY is not set in environment or .env.", file=sys.stderr)
        return 1

    use_judge = not args.no_judge
    rows: list[dict[str, Any]] = []

    async with OpenAIClient(llm_cfg) as client, HeadlessBrowser() as browser:
        for idx, task in enumerate(tasks, start=1):
            print(f"[{idx}/{len(tasks)}] Running {task.name} ...", flush=True)
            tab = await browser.new_tab("about:blank")
            with tempfile.TemporaryDirectory(prefix=f"mba-eval-{task.name}-") as tmp_dir:
                ws_dir = Path(tmp_dir)
                try:
                    loop = AgentLoop(
                        client,
                        task=task.prompt,
                        workspace=ws_dir,
                        cdp_ws_url=tab.ws_url,
                        output_model=task.output_model,
                        max_steps=args.max_steps,
                        timeout_s=args.timeout,
                        cell_timeout_s=args.cell_timeout,
                        vision=args.vision,
                    )
                    result = await loop.run()
                    dumped_output = _dump_output(result.output)

                    rule_ok = False
                    if dumped_output is not None:
                        try:
                            rule_ok = bool(task.rule_check(dumped_output))
                        except Exception:
                            rule_ok = False

                    judge_passed = False
                    judge_score = 0.0
                    judge_reason = ""
                    judge_issues: list[str] = []
                    judge_usage = Usage()
                    judge_cost = 0.0
                    if use_judge:
                        judge_input = result.model_copy(update={"output": dumped_output})
                        verdict = await evaluate_run(
                            client,
                            task=task.prompt,
                            result=judge_input,
                            workspace=ws_dir,
                            vision=args.vision,
                        )
                        judge_passed = verdict.passed
                        judge_score = verdict.score
                        judge_reason = verdict.reason
                        judge_issues = verdict.issues
                        judge_usage = verdict.usage
                        judge_cost = verdict.cost

                    total_usage = result.usage + judge_usage
                    total_cost = round(result.cost + judge_cost, 8)
                    row = {
                        "name": task.name,
                        "status": str(result.status),
                        "success": result.success,
                        "rule_ok": rule_ok,
                        "judge_passed": judge_passed,
                        "judge_score": judge_score,
                        "judge_reason": judge_reason,
                        "judge_issues": judge_issues,
                        "steps": result.steps,
                        "duration_s": round(result.duration_s, 2),
                        "agent_usage": result.usage.model_dump(),
                        "judge_usage": judge_usage.model_dump(),
                        "total_usage": total_usage.model_dump(),
                        "agent_cost": result.cost,
                        "judge_cost": judge_cost,
                        "total_cost": total_cost,
                        "output": dumped_output,
                        "error": result.error,
                    }
                    rows.append(row)
                    status_line = (
                        f"    -> status={row['status']} self={row['success']} "
                        f"rule={row['rule_ok']} judge={judge_passed if use_judge else 'N/A'} "
                        f"steps={row['steps']} dur={row['duration_s']:.1f}s "
                        f"cost=${total_cost:.5f}"
                    )
                    if row["error"]:
                        status_line += f" err={row['error'][:120]}"
                    print(status_line, flush=True)
                finally:
                    await browser.close_tab(tab.target_id)

    report_md = _format_markdown(rows, model=llm_cfg.model, use_judge=use_judge)
    print("\n" + report_md)

    if args.out:
        out_path = Path(args.out)
        out_path.write_text(
            json.dumps({"model": llm_cfg.model, "tasks": rows}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"\nSaved full report to {out_path}")

    return 0


def main() -> int:
    return asyncio.run(run_benchmark(parse_args()))


if __name__ == "__main__":
    sys.exit(main())
