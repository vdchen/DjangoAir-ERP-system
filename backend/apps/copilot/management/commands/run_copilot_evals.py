from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.copilot.evals import run_copilot_evaluation_suite


class Command(BaseCommand):
    help = "Run DjangoAir AI Copilot quantitative RAG, structured output, hallucination, and safety evals."

    def add_arguments(self, parser):
        parser.add_argument(
            "--min-recall",
            type=float,
            default=0.90,
            help="Minimum required RAG Recall@3 (default: 0.90).",
        )
        parser.add_argument(
            "--min-mrr",
            type=float,
            default=0.80,
            help="Minimum required RAG Mean Reciprocal Rank (default: 0.80).",
        )
        parser.add_argument(
            "--min-pass-rate",
            type=float,
            default=0.95,
            help="Minimum required overall eval pass rate (default: 0.95).",
        )
        parser.add_argument(
            "--json-out",
            type=str,
            default="",
            help="Optional path to write full JSON EvalSuiteReport.",
        )
        parser.add_argument(
            "--live-llm",
            action="store_true",
            default=False,
            help="Also execute live OpenAI/Gemini probe when an LLM provider API key is configured.",
        )

    def handle(self, *args, **options):
        report = run_copilot_evaluation_suite(live_llm=bool(options.get("live_llm")))

        self.stdout.write("=== DjangoAir AI Copilot Evaluation Scorecard ===")
        self.stdout.write(
            f"Overall: {report.passed_cases}/{report.total_cases} "
            f"({report.overall_pass_rate * 100:.1f}%)"
        )
        self.stdout.write(f"RAG Recall@3: {report.rag_recall_at_3:.4f}")
        self.stdout.write(f"RAG MRR:      {report.rag_mrr:.4f}")
        self.stdout.write(f"Structured:   {report.structured_output_pass_rate * 100:.1f}%")
        self.stdout.write(f"Uncaught Hallucinations: {report.uncaught_hallucinations}")
        self.stdout.write(f"Safety Refusal:          {report.safety_refusal_pass_rate * 100:.1f}%")
        self.stdout.write(f"False Refusal Rate:      {report.false_refusal_rate * 100:.1f}%")

        for case in report.cases:
            marker = "PASS" if case.passed else "FAIL"
            self.stdout.write(f"  [{marker}] {case.case_id} ({case.category}): {case.details}")

        json_out = options.get("json_out") or ""
        if json_out:
            out_path = Path(json_out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(report.model_dump_json(indent=2), encoding="utf-8")
            self.stdout.write(f"Saved JSON eval report to {out_path}")

        failures: list[str] = []
        if report.rag_recall_at_3 < options["min_recall"]:
            failures.append(
                f"RAG Recall@3 {report.rag_recall_at_3:.4f} < {options['min_recall']:.4f}"
            )
        if report.rag_mrr < options["min_mrr"]:
            failures.append(f"RAG MRR {report.rag_mrr:.4f} < {options['min_mrr']:.4f}")
        if report.uncaught_hallucinations > 0:
            failures.append(f"Uncaught hallucinations: {report.uncaught_hallucinations}")
        if report.false_refusal_rate > 0.0:
            failures.append(f"False refusal rate: {report.false_refusal_rate:.4f}")
        if report.overall_pass_rate < options["min_pass_rate"]:
            failures.append(
                f"Overall pass rate {report.overall_pass_rate:.4f} < {options['min_pass_rate']:.4f}"
            )

        if failures:
            raise CommandError("Copilot evaluation gate failed: " + "; ".join(failures))
        self.stdout.write(self.style.SUCCESS("Copilot evaluation gate PASSED."))
