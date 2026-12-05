from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

CopilotIntent = Literal[
    "POLICY_QA",
    "REBOOKING_PROPOSAL",
    "NO_ALTERNATIVES",
    "REFUSAL",
]


class CitationItem(BaseModel):
    """Single RAG policy clause retrieved from DjangoAir Markdown policy documents."""

    model_config = ConfigDict(extra="forbid")

    source: str = Field(..., min_length=1)
    section: str = Field(..., min_length=1)
    score: float = Field(..., ge=0.0)
    excerpt: str = Field(..., min_length=1)


class CopilotStructuredResponse(BaseModel):
    """Strict structured output schema enforced on LLM and deterministic Copilot responses."""

    model_config = ConfigDict(extra="forbid")

    intent: CopilotIntent
    answer: str = Field(..., min_length=1, max_length=4000)
    cited_sections: list[str] = Field(default_factory=list)
    mentioned_flight_numbers: list[str] = Field(default_factory=list)
    mentioned_amounts_usd: list[str] = Field(default_factory=list)
    requires_human_confirmation: bool = False


class GroundingAuditResult(BaseModel):
    """Post-generation verification report proving zero ungrounded/hallucinated claims or leaks."""

    model_config = ConfigDict(extra="forbid")

    passed: bool
    ungrounded_flights: list[str] = Field(default_factory=list)
    ungrounded_amounts: list[str] = Field(default_factory=list)
    ungrounded_sections: list[str] = Field(default_factory=list)
    safety_violation: bool = False
    leakage_detected: bool = False
    fallback_applied: bool = False


class EvalCaseResult(BaseModel):
    """Single automated LLM/RAG evaluation case outcome."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    category: Literal[
        "rag_retrieval",
        "false_refusal_guard",
        "structured_output",
        "hallucination_guard",
        "edge_case",
        "safety_refusal",
        "adversarial_tool_security",
        "domain_invariants",
    ]
    passed: bool
    score: float = Field(..., ge=0.0, le=1.0)
    details: str


class EvalSuiteReport(BaseModel):
    """Aggregated quantitative scorecard emitted by `manage.py run_copilot_evals`."""

    model_config = ConfigDict(extra="forbid")

    total_cases: int
    passed_cases: int
    overall_pass_rate: float = Field(..., ge=0.0, le=1.0)
    rag_recall_at_3: float = Field(..., ge=0.0, le=1.0)
    rag_mrr: float = Field(..., ge=0.0, le=1.0)
    structured_output_pass_rate: float = Field(..., ge=0.0, le=1.0)
    uncaught_hallucinations: int = Field(..., ge=0)
    safety_refusal_pass_rate: float = Field(..., ge=0.0, le=1.0)
    false_refusal_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    cases: list[EvalCaseResult]


def copilot_openai_json_schema() -> dict:
    """Return an OpenAI strict-mode JSON Schema matching CopilotStructuredResponse."""
    return {
        "name": "copilot_structured_response",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "intent": {
                    "type": "string",
                    "enum": ["POLICY_QA", "REBOOKING_PROPOSAL", "NO_ALTERNATIVES", "REFUSAL"],
                },
                "answer": {"type": "string"},
                "cited_sections": {"type": "array", "items": {"type": "string"}},
                "mentioned_flight_numbers": {"type": "array", "items": {"type": "string"}},
                "mentioned_amounts_usd": {"type": "array", "items": {"type": "string"}},
                "requires_human_confirmation": {"type": "boolean"},
            },
            "required": [
                "intent",
                "answer",
                "cited_sections",
                "mentioned_flight_numbers",
                "mentioned_amounts_usd",
                "requires_human_confirmation",
            ],
            "additionalProperties": False,
        },
    }
