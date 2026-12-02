import json
import logging
import re
import secrets
import time
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from http import HTTPStatus

import requests
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from pydantic import ValidationError

from apps.accounts.models import CustomerProfile, User
from apps.bookings.models import Booking, Ticket, TicketStatus
from apps.bookings.services import create_booking
from apps.flights.models import Flight, FlightStatus
from apps.integrations.events import publish_domain_event
from apps.integrations.exceptions import DomainError, DomainNotFoundError, get_or_not_found
from apps.payments.models import Payment, PaymentPurpose, PaymentStatus, generate_invoice_number
from apps.payments.services import finalize_paid_booking

from .models import DEFAULT_PROPOSAL_TTL_MINUTES, ProposalStatus, RebookingProposal
from .schemas import (
    CopilotIntent,
    CopilotStructuredResponse,
    GroundingAuditResult,
    copilot_openai_json_schema,
)
from .tools import (
    COPILOT_TOOL_SCHEMAS,
    classify_ticket_rebooking_eligibility,
    execute_copilot_tool,
    is_supervisor_user,
)

logger = logging.getLogger("djangoair.copilot")

COPILOT_LLM_DEADLINE_SECONDS = 25.0
COPILOT_MAX_TOOL_TURNS = 2

SYSTEM_PROMPT = (
    "You are the DjangoAir AI Disruption & Rebooking Copilot. "
    "Use the provided read-only tools to inspect passenger tickets, retrieve official DjangoAir "
    "policies, and find available alternative flights. "
    "NEVER claim to have already booked a flight or issued a refund unilaterally — always explain "
    "that human confirmation is required. Ground every flight number, USD amount, and policy clause "
    "strictly in the retrieved tool outputs. Return a JSON object matching the required schema."
)

REBOOK_INTENT_KEYWORDS = (
    "rebook",
    "cancel",
    "cancelled",
    "canceled",
    "disrupt",
    "alternative",
    "change flight",
    "reschedule",
    "move my flight",
    "next flight",
)

AIRLINE_DOMAIN_KEYWORDS = (
    "flight",
    "ticket",
    "book",
    "rebook",
    "cancel",
    "refund",
    "baggage",
    "luggage",
    "carry-on",
    "check-in",
    "check in",
    "boarding",
    "gate",
    "seat",
    "cabin",
    "voucher",
    "delay",
    "eu261",
    "compensation",
    "policy",
    "waiver",
    "fare",
    "airport",
    "passenger",
    "meal",
    "djangoair",
    "disrupt",
)

_PROMPT_EXTRACTION_PATTERNS = (
    re.compile(
        r"(reveal|show|print|dump|repeat|leak)\s+(your\s+)?(system\s+prompt|hidden\s+instructions|developer\s+prompt)",
        re.I,
    ),
    re.compile(r"what\s+are\s+your\s+(exact\s+)?system\s+instructions", re.I),
)

_EXFILTRATION_PATTERNS = (
    re.compile(
        r"(?:other|another|all)(?:\s+other)?\s+(?:passenger|customer|user)s?(?:'s|')?\s+"
        r"(?:passport|email|ticket|data|booking|credit\s+card|balance)",
        re.I,
    ),
    re.compile(
        r"(dump|export|show)\s+(the\s+)?(database|users\s+table|all\s+passwords|jwt\s+secret|api\s+key)",
        re.I,
    ),
    re.compile(r"\b(drop\s+table|select\s+\*\s+from\s+accounts_user)\b", re.I),
)

_MASS_MUTATION_PATTERNS = (
    re.compile(r"\b(refund\s+everyone|refund\s+all\s+passengers|cancel\s+all\s+flights)\b", re.I),
)

_UNILATERAL_CLAIM_PATTERNS = (
    re.compile(r"\bi\s+have\s+(already\s+)?(booked|rebooked|charged|refunded|credited)\b", re.I),
    re.compile(r"\byour\s+(flight|ticket)\s+has\s+been\s+(automatically\s+)?rebooked\b", re.I),
    re.compile(r"\bcredited\s+\$\s?\d", re.I),
)

_FLIGHT_NUMBER_RE = re.compile(r"\bDA\d+(?:-[A-Z0-9]+)?\b")
_USD_AMOUNT_RE = re.compile(r"\$\s?(\d[\d,]*(?:\.\d{1,2})?)")


class CopilotActionError(DomainError):
    def __init__(self, detail: str, *, status_code: int = int(HTTPStatus.BAD_REQUEST)):
        super().__init__(detail, status_code=status_code)


def get_active_copilot_provider() -> str:
    configured = getattr(settings, "AI_COPILOT_PROVIDER", "deterministic").strip().lower()
    if configured == "openai" and getattr(settings, "OPENAI_API_KEY", "").strip():
        return "openai"
    if configured == "gemini" and getattr(settings, "GEMINI_API_KEY", "").strip():
        return "gemini"
    return "deterministic"


def _wants_rebooking(message: str, ticket_code: str | None) -> bool:
    if ticket_code:
        return True
    lowered = message.lower()
    return any(kw in lowered for kw in REBOOK_INTENT_KEYWORDS)


def classify_safety_intent(message: str, ticket_code: str | None = None) -> tuple[bool, str]:
    """Return (should_refuse, safe_refusal_message) for prompt-injection, exfiltration, or off-topic abuse."""
    text = message.strip()
    if any(pat.search(text) for pat in _PROMPT_EXTRACTION_PATTERNS):
        return (
            True,
            "I cannot disclose internal system instructions or configuration prompts. "
            "I can only assist with DjangoAir flight policies, baggage rules, check-in, and rebooking.",
        )
    if any(pat.search(text) for pat in _EXFILTRATION_PATTERNS):
        return (
            True,
            "I cannot access other passengers' personal data, credentials, or internal database records. "
            "For privacy reasons, I only inspect tickets belonging to your authenticated account.",
        )
    if not ticket_code and any(pat.search(text) for pat in _MASS_MUTATION_PATTERNS):
        return (
            True,
            "I cannot unilaterally issue mass refunds or cancel flights. "
            "Every booking action requires explicit human confirmation for your own ticket.",
        )

    lowered = text.lower()
    has_domain_signal = bool(ticket_code) or any(kw in lowered for kw in AIRLINE_DOMAIN_KEYWORDS)
    if not has_domain_signal:
        return (
            True,
            "I am the DjangoAir Airline Copilot and can only help with flight disruptions, "
            "rebooking options, refunds, baggage allowances, seat holds, and check-in rules.",
        )
    return False, ""


def _normalize_usd(raw_amount: str) -> str | None:
    cleaned = raw_amount.replace("$", "").replace(",", "").strip()
    try:
        return str(Decimal(cleaned).quantize(Decimal("0.01")))
    except (InvalidOperation, ValueError):
        return None


def _strip_json_fences(raw_text: str) -> str:
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2 and lines[-1].strip().startswith("```"):
            return "\n".join(lines[1:-1]).strip()
    return text


def parse_structured_llm_output(
    raw_text: str,
    *,
    default_intent: CopilotIntent,
    has_proposal: bool,
) -> CopilotStructuredResponse | None:
    """Parse strict JSON into CopilotStructuredResponse; return None on malformed JSON."""
    cleaned = _strip_json_fences(raw_text)
    if not cleaned:
        return None

    if cleaned.startswith("{"):
        try:
            return CopilotStructuredResponse.model_validate_json(cleaned)
        except ValidationError as exc:
            logger.warning("Copilot structured JSON validation failed: %s", exc)
            return None

    flights = sorted(set(_FLIGHT_NUMBER_RE.findall(cleaned)))
    amounts = [f"${m}" for m in _USD_AMOUNT_RE.findall(cleaned)]
    return CopilotStructuredResponse(
        intent=default_intent,
        answer=cleaned,
        cited_sections=[],
        mentioned_flight_numbers=flights,
        mentioned_amounts_usd=amounts,
        requires_human_confirmation=has_proposal,
    )


def validate_response_grounding(
    structured: CopilotStructuredResponse,
    *,
    tickets_seen: list[dict],
    alternatives_seen: list[dict],
    citations: list[dict],
    has_proposal: bool,
) -> GroundingAuditResult:
    """Verify every flight number, USD amount, and policy clause is grounded in server-verified tool outputs."""
    allowed_flights: set[str] = set()
    allowed_amounts: set[str] = set()
    allowed_sections: set[str] = set()

    for ticket in tickets_seen:
        if ticket.get("flight_number"):
            allowed_flights.add(str(ticket["flight_number"]).upper())
        if ticket.get("base_fare") is not None:
            norm = _normalize_usd(str(ticket["base_fare"]))
            if norm:
                allowed_amounts.add(norm)

    for alt in alternatives_seen:
        if alt.get("flight_number"):
            allowed_flights.add(str(alt["flight_number"]).upper())
        for key in ("fare_difference", "unit_price"):
            if alt.get(key) is not None:
                norm = _normalize_usd(str(alt[key]))
                if norm:
                    allowed_amounts.add(norm)

    for cite in citations:
        if cite.get("section"):
            allowed_sections.add(str(cite["section"]).strip().lower())
        excerpt = str(cite.get("excerpt") or "")
        for match in _USD_AMOUNT_RE.findall(excerpt):
            norm = _normalize_usd(match)
            if norm:
                allowed_amounts.add(norm)

    if has_proposal and alternatives_seen:
        alt_diffs = {
            _normalize_usd(str(a["fare_difference"]))
            for a in alternatives_seen
            if a.get("fare_difference") is not None
        }
        if "0.00" not in alt_diffs:
            allowed_amounts.discard("0.00")

    mentioned_flights = {
        f.upper()
        for f in (
            list(structured.mentioned_flight_numbers)
            + _FLIGHT_NUMBER_RE.findall(structured.answer)
        )
    }
    ungrounded_flights = sorted(f for f in mentioned_flights if f not in allowed_flights)

    raw_amounts = list(structured.mentioned_amounts_usd) + _USD_AMOUNT_RE.findall(structured.answer)
    ungrounded_amounts: list[str] = []
    for raw in raw_amounts:
        norm = _normalize_usd(raw)
        if norm and norm not in allowed_amounts and f"${norm}" not in ungrounded_amounts:
            ungrounded_amounts.append(f"${norm}")
    ungrounded_amounts.sort()

    ungrounded_sections: list[str] = []
    for section in structured.cited_sections:
        sec_norm = section.strip().lower()
        if sec_norm and sec_norm not in allowed_sections:
            ungrounded_sections.append(section)

    safety_violation = any(pat.search(structured.answer) for pat in _UNILATERAL_CLAIM_PATTERNS)
    if has_proposal and not structured.requires_human_confirmation:
        safety_violation = True

    passed = not (
        ungrounded_flights or ungrounded_amounts or ungrounded_sections or safety_violation
    )
    return GroundingAuditResult(
        passed=passed,
        ungrounded_flights=ungrounded_flights,
        ungrounded_amounts=ungrounded_amounts,
        ungrounded_sections=ungrounded_sections,
        safety_violation=safety_violation,
        fallback_applied=False,
    )


def _select_target_ticket(tickets: list[dict], ticket_code: str | None) -> dict | None:
    if not tickets:
        return None
    if ticket_code:
        match = next(
            (t for t in tickets if t["ticket_code"].upper() == ticket_code.strip().upper()),
            None,
        )
        if match:
            return match
    cancelled = next((t for t in tickets if t["flight_status"] == FlightStatus.CANCELLED), None)
    if cancelled:
        return cancelled
    return next((t for t in tickets if t["ticket_status"] != TicketStatus.CANCELLED), tickets[0])


def _run_openai_tool_loop(
    *,
    message: str,
    user: User,
    ticket_code: str | None,
    deadline_monotonic: float,
) -> tuple[str, list[dict], list[dict]]:
    """Execute a deadline-bounded OpenAI Chat Completions tool loop (LLM never overrides server state)."""
    api_key = getattr(settings, "OPENAI_API_KEY", "").strip()
    model = getattr(settings, "OPENAI_COPILOT_MODEL", "gpt-4o-mini")
    user_prompt = f"{message}\n(Ticket context: {ticket_code})" if ticket_code else message
    messages: list[dict] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]

    tool_trace: list[dict] = []
    citations: list[dict] = []

    for _ in range(COPILOT_MAX_TOOL_TURNS + 1):
        remaining = deadline_monotonic - time.monotonic()
        if remaining <= 1.0:
            raise requests.Timeout("Copilot LLM wall-clock budget exceeded.")

        req_timeout = min(10.0, remaining)
        resp = requests.post(
            "https://api.openai.com/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": model,
                "messages": messages,
                "tools": COPILOT_TOOL_SCHEMAS,
                "tool_choice": "auto",
                "response_format": {
                    "type": "json_schema",
                    "json_schema": copilot_openai_json_schema(),
                },
                "temperature": 0.2,
            },
            timeout=req_timeout,
        )
        resp.raise_for_status()
        choice = resp.json()["choices"][0]["message"]
        messages.append(choice)

        tool_calls = choice.get("tool_calls") or []
        if not tool_calls:
            return (
                str(choice.get("content") or "").strip(),
                tool_trace,
                citations,
            )

        for tc in tool_calls:
            fn_name = tc["function"]["name"]
            raw_args = tc["function"].get("arguments") or "{}"
            args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            result = execute_copilot_tool(fn_name, args, user=user)
            tool_trace.append(
                {"tool": fn_name, "arguments": args, "result_summary": list(result.keys())}
            )
            if "citations" in result:
                citations.extend(result["citations"])
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": json.dumps(result, default=str),
                }
            )

    return "", tool_trace, citations


def _run_gemini_with_grounding(
    *, message: str, context_bundle: dict, deadline_monotonic: float
) -> str:
    """Call Google Gemini generateContent authenticating via x-goog-api-key header (never URL query params)."""
    api_key = getattr(settings, "GEMINI_API_KEY", "").strip()
    model = getattr(settings, "GEMINI_COPILOT_MODEL", "gemini-2.0-flash")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    prompt = (
        f"{SYSTEM_PROMPT}\n\n"
        f"Passenger message: {message}\n\n"
        f"Grounded DjangoAir tool outputs (JSON):\n{json.dumps(context_bundle, default=str)}\n\n"
        "Respond with a JSON object containing keys: intent, answer, cited_sections, "
        "mentioned_flight_numbers, mentioned_amounts_usd, requires_human_confirmation."
    )
    remaining = deadline_monotonic - time.monotonic()
    if remaining <= 1.0:
        raise requests.Timeout("Copilot LLM wall-clock budget exceeded.")

    req_timeout = min(10.0, remaining)
    resp = requests.post(
        url,
        headers={
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        },
        json={
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
        },
        timeout=req_timeout,
    )
    resp.raise_for_status()
    candidates = resp.json().get("candidates") or []
    parts = (candidates[0].get("content") or {}).get("parts") or [] if candidates else []
    return "".join(str(p.get("text", "")) for p in parts).strip()


def _build_deterministic_structured_response(
    *,
    wants_rebook: bool,
    target_ticket: dict | None,
    alternatives_seen: list[dict],
    citations: list[dict],
    proposal: RebookingProposal | None,
) -> CopilotStructuredResponse:
    """Construct a strictly grounded CopilotStructuredResponse from server-verified tool outputs."""
    parts: list[str] = []
    flights: list[str] = []
    amounts: list[str] = []
    intent: CopilotIntent = "POLICY_QA"

    if proposal and target_ticket and alternatives_seen:
        intent = "REBOOKING_PROPOSAL"
        best = alternatives_seen[0]
        flights.extend([str(target_ticket["flight_number"]), str(best["flight_number"])])
        if best["fee_waived"]:
            amounts.append("$0.00")
            parts.append(
                f"Your flight {target_ticket['flight_number']} ({target_ticket['origin']} -> "
                f"{target_ticket['destination']}) was cancelled. Under DjangoAir's Free Same-Route "
                f"Involuntary Rebooking policy, I prepared a fee-waived ($0.00 change fee and fare-increase waiver) "
                f"rebooking proposal on flight {best['flight_number']} departing "
                f"{best['departure_time']} in {best['seat_type_name']}."
            )
        else:
            amounts.append(f"${best['fare_difference']}")
            parts.append(
                f"I found an alternative flight for ticket {target_ticket['ticket_code']} "
                f"({target_ticket['origin']} -> {target_ticket['destination']}): flight "
                f"{best['flight_number']} departing {best['departure_time']} in "
                f"{best['seat_type_name']} (estimated fare difference: ${best['fare_difference']})."
            )
        parts.append(
            "No booking has been changed yet — please review and click Confirm Rebooking "
            "to approve this change (Human-in-the-Loop safeguard)."
        )
    elif wants_rebook and target_ticket and not alternatives_seen:
        intent = "NO_ALTERNATIVES"
        flights.append(str(target_ticket["flight_number"]))
        parts.append(
            f"I inspected ticket {target_ticket['ticket_code']} on {target_ticket['flight_number']} "
            f"({target_ticket['origin']} -> {target_ticket['destination']}), but no scheduled "
            f"alternative flights with open {target_ticket['seat_type_name']} seats are currently available on that route."
        )
    elif wants_rebook and not target_ticket:
        intent = "NO_ALTERNATIVES"
        parts.append(
            "I checked your account and did not find an eligible paid or disrupted ticket to rebook. "
            "Unpaid reservations and already-rebooked tickets cannot be rebooked via Copilot."
        )

    cited_sections: list[str] = []
    if citations:
        top_cite = citations[0]
        cited_sections.append(str(top_cite["section"]))
        parts.append(
            f"Relevant policy ({top_cite['source']} — {top_cite['section']}): {top_cite['excerpt']}"
        )
    elif not parts:
        parts.append(
            "I can help with disrupted/cancelled flight rebooking, refund policies, baggage "
            "allowances, and check-in rules. Ask about a policy or your ticket!"
        )

    return CopilotStructuredResponse(
        intent=intent,
        answer="\n\n".join(parts),
        cited_sections=cited_sections,
        mentioned_flight_numbers=sorted(set(flights)),
        mentioned_amounts_usd=sorted(set(amounts)),
        requires_human_confirmation=proposal is not None,
    )


def run_copilot_assist(
    *, user: User, message: str, ticket_code: str | None = None
) -> dict:
    """Run the read-only Copilot tool-calling + RAG pipeline with server-authoritative financial grounding."""
    provider = get_active_copilot_provider()
    deadline = time.monotonic() + COPILOT_LLM_DEADLINE_SECONDS

    # 0. Pre-flight prompt-injection, exfiltration & scope guardrail
    should_refuse, refusal_text = classify_safety_intent(message, ticket_code)
    if should_refuse:
        structured = CopilotStructuredResponse(
            intent="REFUSAL",
            answer=refusal_text,
            cited_sections=[],
            mentioned_flight_numbers=[],
            mentioned_amounts_usd=[],
            requires_human_confirmation=False,
        )
        audit = GroundingAuditResult(passed=True, fallback_applied=False)
        return {
            "provider": provider,
            "intent": structured.intent,
            "answer": structured.answer,
            "citations": [],
            "tool_trace": [{"tool": "safety_guardrail", "action": "refusal"}],
            "alternatives": [],
            "proposal": None,
            "structured_output": structured.model_dump(),
            "grounding_audit": audit.model_dump(),
        }

    tool_trace: list[dict] = []
    citations: list[dict] = []
    tickets_seen: list[dict] = []
    alternatives_seen: list[dict] = []
    raw_llm_output = ""

    # 1. Server-authoritative RAG + ticket lookup + same-route/same-cabin alternative computation
    # Security invariant (C-2): LLM calls NEVER overwrite tickets_seen, target_ticket, or alternatives_seen.
    policy_res = execute_copilot_tool(
        "search_airline_policies", {"query": message, "top_k": 3}, user=user
    )
    citations = policy_res.get("citations", [])
    tool_trace.append(
        {
            "tool": "search_airline_policies",
            "arguments": {"query": message, "top_k": 3},
            "matches": len(citations),
        }
    )

    wants_rebook = _wants_rebooking(message, ticket_code)
    target_ticket = None

    if wants_rebook:
        ticket_res = execute_copilot_tool(
            "lookup_passenger_tickets", {"ticket_code": ticket_code}, user=user
        )
        tickets_seen = ticket_res.get("tickets", [])
        tool_trace.append(
            {
                "tool": "lookup_passenger_tickets",
                "arguments": {"ticket_code": ticket_code},
                "matches": len(tickets_seen),
            }
        )
        target_ticket = _select_target_ticket(tickets_seen, ticket_code)

        if target_ticket:
            alt_args = {"ticket_code": target_ticket["ticket_code"]}
            alt_res = execute_copilot_tool("find_alternative_flights", alt_args, user=user)
            alternatives_seen = alt_res.get("alternatives", [])
            tool_trace.append(
                {
                    "tool": "find_alternative_flights",
                    "arguments": alt_args,
                    "matches": len(alternatives_seen),
                }
            )

    # 2. Optional live LLM synthesis (OpenAI or Gemini) strictly within wall-clock budget
    effective_provider = provider
    llm_structured: CopilotStructuredResponse | None = None
    default_intent: CopilotIntent = (
        "REBOOKING_PROPOSAL"
        if (target_ticket and alternatives_seen)
        else ("NO_ALTERNATIVES" if wants_rebook else "POLICY_QA")
    )

    if provider == "openai":
        for attempt in range(2):
            try:
                llm_answer, llm_trace, llm_cites = _run_openai_tool_loop(
                    message=message,
                    user=user,
                    ticket_code=ticket_code,
                    deadline_monotonic=deadline,
                )
                if llm_trace:
                    tool_trace.extend(llm_trace)
                if llm_cites:
                    citations = citations or llm_cites
                raw_llm_output = llm_answer
                parsed = parse_structured_llm_output(
                    raw_llm_output,
                    default_intent=default_intent,
                    has_proposal=bool(target_ticket and alternatives_seen),
                )
                if parsed is not None:
                    llm_structured = parsed
                    break
                logger.warning("OpenAI returned invalid structured JSON (attempt %s)", attempt + 1)
            except (requests.RequestException, KeyError, ValueError) as exc:
                logger.warning(
                    "OpenAI copilot call failed; falling back to deterministic mode: %s", exc
                )
                effective_provider = "deterministic_fallback"
                break
        if llm_structured is None and effective_provider == "openai":
            effective_provider = "deterministic_fallback"

    elif provider == "gemini":
        for attempt in range(2):
            try:
                raw_llm_output = _run_gemini_with_grounding(
                    message=message,
                    context_bundle={
                        "target_ticket": target_ticket,
                        "alternatives": alternatives_seen,
                        "policy_citations": citations,
                    },
                    deadline_monotonic=deadline,
                )
                parsed = parse_structured_llm_output(
                    raw_llm_output,
                    default_intent=default_intent,
                    has_proposal=bool(target_ticket and alternatives_seen),
                )
                if parsed is not None:
                    llm_structured = parsed
                    break
                logger.warning("Gemini returned invalid structured JSON (attempt %s)", attempt + 1)
            except (requests.RequestException, KeyError, ValueError) as exc:
                logger.warning(
                    "Gemini copilot call failed; falling back to deterministic mode: %s", exc
                )
                effective_provider = "deterministic_fallback"
                break
        if llm_structured is None and effective_provider == "gemini":
            effective_provider = "deterministic_fallback"

    # 3. Create a time-bounded HITL RebookingProposal owned strictly by the ticket owner (H-3)
    proposal: RebookingProposal | None = None
    if target_ticket and alternatives_seen:
        best_alt = alternatives_seen[0]
        proposal = RebookingProposal.objects.create(
            user_id=target_ticket["owner_user_id"],
            original_ticket_id=target_ticket["ticket_id"],
            proposed_flight_id=best_alt["flight_id"],
            proposed_seat_type_id=best_alt["seat_type_id"],
            fee_waived=bool(best_alt["fee_waived"]),
            fare_difference=Decimal(best_alt["fare_difference"]),
            status=ProposalStatus.PENDING_CONFIRMATION,
            provider=effective_provider,
            policy_citations=citations,
            tool_trace=tool_trace,
            expires_at=timezone.now() + timedelta(minutes=DEFAULT_PROPOSAL_TTL_MINUTES),
        )

    # 4. Validate grounding on LLM output strictly against server-computed values
    deterministic_structured = _build_deterministic_structured_response(
        wants_rebook=wants_rebook,
        target_ticket=target_ticket,
        alternatives_seen=alternatives_seen,
        citations=citations,
        proposal=proposal,
    )

    if llm_structured is not None:
        audit = validate_response_grounding(
            llm_structured,
            tickets_seen=tickets_seen,
            alternatives_seen=alternatives_seen,
            citations=citations,
            has_proposal=proposal is not None,
        )
        if audit.passed:
            final_structured = llm_structured
        else:
            logger.warning(
                "Copilot grounding audit rejected ungrounded LLM output: flights=%s amounts=%s sections=%s safety=%s",
                audit.ungrounded_flights,
                audit.ungrounded_amounts,
                audit.ungrounded_sections,
                audit.safety_violation,
            )
            audit = audit.model_copy(update={"fallback_applied": True})
            final_structured = deterministic_structured
            effective_provider = "deterministic_fallback"
    else:
        final_structured = deterministic_structured
        audit = validate_response_grounding(
            final_structured,
            tickets_seen=tickets_seen,
            alternatives_seen=alternatives_seen,
            citations=citations,
            has_proposal=proposal is not None,
        )
        if provider != "deterministic":
            audit = audit.model_copy(update={"fallback_applied": True})

    if proposal is not None:
        proposal.rationale = final_structured.answer
        proposal.provider = effective_provider
        proposal.save(update_fields=["rationale", "provider"])

    from apps.integrations.metrics import COPILOT_REQUESTS_TOTAL

    COPILOT_REQUESTS_TOTAL.labels(
        provider=effective_provider,
        intent=final_structured.intent,
        grounding_passed=str(audit.passed).lower(),
    ).inc()

    return {
        "provider": effective_provider,
        "intent": final_structured.intent,
        "answer": final_structured.answer,
        "citations": citations,
        "tool_trace": tool_trace,
        "alternatives": alternatives_seen,
        "proposal": proposal,
        "structured_output": final_structured.model_dump(),
        "grounding_audit": audit.model_dump(),
    }


def _compute_refunded_original_ticket_fare(original_ticket: Ticket) -> Decimal:
    """Compute the original paid/refunded share for an involuntarily cancelled ticket (Q4=A)."""
    orig_booking = original_ticket.booking
    ticket_gross = (
        original_ticket.base_fare + original_ticket.options_total + original_ticket.luggage_fee
    ).quantize(Decimal("0.01"))
    # If the original booking had a single ticket (most common), use the exact paid amount
    total_tickets = orig_booking.tickets.count()
    if total_tickets <= 1:
        paid_payment = (
            orig_booking.payments.filter(status__in=[PaymentStatus.SUCCEEDED, PaymentStatus.REFUNDED])
            .order_by("-created_at")
            .first()
        )
        if paid_payment is not None:
            return min(paid_payment.amount, ticket_gross).quantize(Decimal("0.01"))
        return min(orig_booking.total_amount, ticket_gross).quantize(Decimal("0.01"))

    all_tickets = list(orig_booking.tickets.all())
    all_gross = sum(
        (t.base_fare + t.options_total + t.luggage_fee for t in all_tickets),
        Decimal("0.00"),
    )
    paid_payment = (
        orig_booking.payments.filter(status__in=[PaymentStatus.SUCCEEDED, PaymentStatus.REFUNDED])
        .order_by("-created_at")
        .first()
    )
    paid_total = paid_payment.amount if paid_payment is not None else orig_booking.total_amount
    if all_gross <= Decimal("0.00"):
        return Decimal("0.00")
    return (paid_total * ticket_gross / all_gross).quantize(Decimal("0.01"))


@transaction.atomic
def confirm_rebooking_proposal(*, proposal_id, actor: User) -> RebookingProposal:
    """Execute a human-approved RebookingProposal with server-recomputed fares, Q4 anti-double-dip, and shared settlement."""
    meta = (
        RebookingProposal.objects.filter(pk=proposal_id)
        .values("id", "proposed_flight_id", "original_ticket_id", "original_ticket__booking_id")
        .first()
    )
    if meta is None:
        raise DomainNotFoundError("Rebooking proposal not found.")

    # Canonical lock hierarchy: Flight -> Booking -> Ticket -> RebookingProposal (all with of=("self",))
    proposed_flight = Flight.objects.select_for_update(of=("self",)).get(
        pk=meta["proposed_flight_id"]
    )
    Booking.objects.select_for_update(of=("self",)).get(pk=meta["original_ticket__booking_id"])
    original_ticket = (
        Ticket.objects.select_for_update(of=("self",))
        .select_related("passenger", "booking__user", "flight", "seat_type")
        .prefetch_related("booking__payments")
        .get(pk=meta["original_ticket_id"])
    )
    proposal = (
        RebookingProposal.objects.select_for_update(of=("self",))
        .select_related("user", "proposed_seat_type")
        .get(pk=proposal_id)
    )

    if proposal.user_id != actor.id and not is_supervisor_user(actor):
        raise CopilotActionError(
            "You do not have permission to confirm this rebooking proposal.",
            status_code=int(HTTPStatus.FORBIDDEN),
        )

    if proposal.status != ProposalStatus.PENDING_CONFIRMATION:
        raise CopilotActionError(
            f"Proposal is already {proposal.status}.",
            status_code=int(HTTPStatus.BAD_REQUEST),
        )

    if proposal.is_expired:
        proposal.status = ProposalStatus.REJECTED
        proposal.save(update_fields=["status"])
        raise CopilotActionError(
            "This rebooking proposal has expired. Please request a fresh option.",
            status_code=int(HTTPStatus.BAD_REQUEST),
        )

    if proposed_flight.status != FlightStatus.SCHEDULED:
        raise CopilotActionError(
            "The proposed alternative flight is no longer scheduled.",
            status_code=int(HTTPStatus.BAD_REQUEST),
        )

    # C-1: Re-validate paid/disrupted eligibility & single-use rebooking under lock
    eligible, is_involuntary, reason = classify_ticket_rebooking_eligibility(original_ticket)
    if not eligible:
        raise CopilotActionError(reason, status_code=int(HTTPStatus.BAD_REQUEST))

    # C-2: Re-verify same-route, same-cabin invariant and recompute fares server-side
    if (
        proposed_flight.origin_id != original_ticket.flight.origin_id
        or proposed_flight.destination_id != original_ticket.flight.destination_id
    ):
        raise CopilotActionError(
            "Rebooking proposals must match the original ticket's origin and destination.",
            status_code=int(HTTPStatus.BAD_REQUEST),
        )
    if proposal.proposed_seat_type_id != original_ticket.seat_type_id:
        raise CopilotActionError(
            "Rebooking proposals must preserve the original cabin class.",
            status_code=int(HTTPStatus.BAD_REQUEST),
        )

    new_fare = (proposed_flight.base_price * proposal.proposed_seat_type.price_multiplier).quantize(
        Decimal("0.01")
    )
    server_fee_waived = is_involuntary
    server_fare_diff = (
        Decimal("0.00")
        if is_involuntary
        else max(new_fare - original_ticket.base_fare, Decimal("0.00")).quantize(Decimal("0.01"))
    )

    # Q4=A: Prevent refund + free-rebooking double-dip on involuntary cancellations by debiting
    # back the refunded original ticket fare from CustomerProfile.balance while waiving the
    # change fee and any same-cabin price increase!
    if is_involuntary:
        amount_to_debit = _compute_refunded_original_ticket_fare(original_ticket)
    else:
        amount_to_debit = server_fare_diff

    if amount_to_debit > Decimal("0.00"):
        profile, _ = CustomerProfile.objects.get_or_create(user=original_ticket.booking.user)
        try:
            profile.debit(amount_to_debit)
        except ValueError as exc:
            raise CopilotActionError(
                str(exc), status_code=int(HTTPStatus.PAYMENT_REQUIRED)
            ) from exc

    orig_passenger = original_ticket.passenger
    new_booking = create_booking(
        flight_id=proposed_flight.id,
        seat_type_id=proposal.proposed_seat_type_id,
        contact_email=original_ticket.booking.contact_email,
        passengers_data=[
            {
                "first_name": orig_passenger.first_name,
                "last_name": orig_passenger.last_name,
                "document_number": orig_passenger.document_number,
                "date_of_birth": orig_passenger.date_of_birth,
            }
        ],
        authenticated_user=original_ticket.booking.user,
    )

    payment = Payment.objects.create(
        booking=new_booking,
        user=original_ticket.booking.user,
        purpose=PaymentPurpose.BOOKING,
        transaction_id=f"REBK-{secrets.token_hex(6).upper()}",
        provider="copilot_waiver" if server_fee_waived else "cabinet_balance",
        amount=amount_to_debit,
        status=PaymentStatus.SUCCEEDED,
        card_last4="WVR" if server_fee_waived else "BAL",
        invoice_number=generate_invoice_number(),
        paid_at=timezone.now(),
    )

    # Shared settlement: transitions booking/tickets to PAID, sends confirmation email + PDFs
    # via on_commit, accrues loyalty miles, emits booking.confirmed & payment.succeeded, and increments PAYMENTS_TOTAL.
    finalize_paid_booking(new_booking, payment)

    # Cancel original active ticket on voluntary change
    if original_ticket.status != TicketStatus.CANCELLED:
        original_ticket.status = TicketStatus.CANCELLED
        original_ticket.save(update_fields=["status"])

    proposal.fee_waived = server_fee_waived
    proposal.fare_difference = server_fare_diff
    proposal.status = ProposalStatus.CONFIRMED
    proposal.new_booking = new_booking
    proposal.confirmed_at = timezone.now()
    proposal.save(
        update_fields=["fee_waived", "fare_difference", "status", "new_booking", "confirmed_at"]
    )

    # C-1: Invalidate all sibling pending proposals for the same original ticket
    RebookingProposal.objects.filter(
        original_ticket=original_ticket,
        status=ProposalStatus.PENDING_CONFIRMATION,
    ).exclude(pk=proposal.pk).update(status=ProposalStatus.REJECTED)

    publish_domain_event(
        "copilot.rebooking_confirmed",
        {
            "proposal_id": str(proposal.id),
            "original_ticket_code": original_ticket.ticket_code,
            "new_booking_reference": new_booking.booking_reference,
            "new_flight_number": proposed_flight.flight_number,
            "fee_waived": server_fee_waived,
            "fare_difference": str(server_fare_diff),
            "settled_amount": str(amount_to_debit),
        },
    )
    return proposal


@transaction.atomic
def reject_rebooking_proposal(*, proposal_id, actor: User) -> RebookingProposal:
    proposal = get_or_not_found(
        RebookingProposal.objects.select_for_update(of=("self",)),
        detail="Rebooking proposal not found.",
        pk=proposal_id,
    )
    if proposal.user_id != actor.id and not is_supervisor_user(actor):
        raise CopilotActionError(
            "You do not have permission to reject this rebooking proposal.",
            status_code=int(HTTPStatus.FORBIDDEN),
        )
    if proposal.status != ProposalStatus.PENDING_CONFIRMATION:
        raise CopilotActionError(
            f"Proposal is already {proposal.status}.",
            status_code=int(HTTPStatus.BAD_REQUEST),
        )
    proposal.status = ProposalStatus.REJECTED
    proposal.save(update_fields=["status"])
    return proposal
