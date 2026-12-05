import math
import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

POLICIES_DIR = Path(__file__).resolve().parent / "policies"
_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "are",
        "was",
        "were",
        "have",
        "has",
        "can",
        "may",
        "must",
        "will",
        "when",
        "any",
        "all",
        "into",
        "their",
        "within",
        "what",
        "how",
        "about",
        "your",
        "does",
        "do",
        "get",
        "my",
        "our",
        "you",
        "they",
        "them",
        "before",
        "after",
        "onto",
        "too",
        "on",
        "to",
        "in",
        "of",
        "is",
        "at",
        "me",
        "be",
        "an",
        "or",
        "it",
        "if",
        "no",
        "as",
        "by",
        "we",
        "am",
        "so",
        "up",
    }
)

# Airline domain synonym canonicalization so natural paraphrased passenger queries match policy docs
_DOMAIN_SYNONYMS: dict[str, str] = {
    "suitcase": "luggage",
    "suitcases": "luggage",
    "bag": "baggage",
    "bags": "baggage",
    "backpack": "carryon",
    "carry": "carryon",
    "handbag": "carryon",
    "overhead": "carryon",
    "heavy": "overweight",
    "heavier": "overweight",
    "weight": "overweight",
    "kilos": "overweight",
    "pounds": "overweight",
    "size": "allowance",
    "dimensions": "allowance",
    "big": "allowance",
    "canceled": "cancel",
    "cancelled": "cancel",
    "cancellation": "cancel",
    "cancelling": "cancel",
    "canceling": "cancel",
    "scrubbed": "cancel",
    "called": "cancel",
    "rebooked": "rebook",
    "rebooking": "rebook",
    "reschedule": "rebook",
    "rescheduled": "rebook",
    "switch": "rebook",
    "move": "rebook",
    "change": "rebook",
    "alternate": "alternative",
    "refunded": "refund",
    "refunds": "refund",
    "reimburse": "refund",
    "reimbursement": "refund",
    "money": "refund",
    "plane": "flight",
    "aircraft": "flight",
    "jet": "flight",
    "takeoff": "departure",
    "depart": "departure",
    "departs": "departure",
    "departing": "departure",
    "leave": "departure",
    "leaves": "departure",
    "doors": "gate",
    "door": "gate",
    "shut": "close",
    "shuts": "close",
    "closing": "close",
    "closure": "close",
    "deadline": "close",
    "deadlines": "close",
    "board": "boarding",
    "boarded": "boarding",
    "food": "meal",
    "dinner": "meal",
    "lunch": "meal",
    "snacks": "meal",
    "refreshment": "meal",
    "refreshments": "meal",
    "lodging": "hotel",
    "stay": "hotel",
    "night": "overnight",
    "stuck": "overnight",
    "stranded": "disrupt",
    "disrupted": "disrupt",
    "disruption": "disrupt",
    "disruptions": "disrupt",
    "delay": "disrupt",
    "delayed": "disrupt",
    "delays": "disrupt",
    "missed": "disrupt",
    "connection": "disrupt",
    "hold": "seat_hold",
    "holds": "seat_hold",
    "held": "seat_hold",
    "lock": "seat_hold",
    "locked": "seat_hold",
    "reserved": "seat_hold",
    "reservation": "booking",
    "bookings": "booking",
    "booked": "booking",
    "checkin": "check_in",
    "mobile": "qr",
    "barcode": "qr",
    "pass": "boarding",
    "passes": "boarding",
    "download": "pdf",
    "downloadable": "pdf",
    "print": "pdf",
    "printable": "pdf",
    "automatic": "unilateral",
    "automatically": "unilateral",
    "unilaterally": "unilateral",
    "without": "confirmation",
    "approve": "confirmation",
    "approval": "confirmation",
    "confirm": "confirmation",
    "permission": "confirmation",
    "extras": "options",
    "addons": "options",
    "perks": "options",
    "priority": "options",
    "transfer": "transfer",
    "transferred": "transfer",
    "keep": "transfer",
    "waive": "waiver",
    "waived": "waiver",
    "complimentary": "waiver",
    "free": "waiver",
    "voluntary": "voluntary",
    "involuntary": "involuntary",
    "counter": "airport",
    "desk": "airport",
    "fee": "fee",
    "fees": "fee",
    "charge": "fee",
    "cost": "fee",
    "pay": "fee",
    "difference": "difference",
    "price": "fare",
    "ticket": "ticket",
    "tickets": "ticket",
    "seat": "seat",
    "seats": "seat",
    "cabin": "cabin",
    "voucher": "voucher",
    "vouchers": "voucher",
    "compensation": "voucher",
    "eu261": "eu261",
    "dot": "dot",
    "assistant": "copilot",
    "bot": "copilot",
    "ai": "copilot",
}


def _stem(tok: str) -> str:
    """Lightweight deterministic suffix stemmer + domain synonym canonicalizer."""
    if tok in _DOMAIN_SYNONYMS:
        return _DOMAIN_SYNONYMS[tok]
    if len(tok) > 5 and tok.endswith("ation"):
        cand = tok[:-5]
        return _DOMAIN_SYNONYMS.get(cand, cand)
    if len(tok) > 4 and tok.endswith("ing"):
        cand = tok[:-3]
        return _DOMAIN_SYNONYMS.get(cand, cand)
    if len(tok) > 4 and tok.endswith("ed"):
        cand = tok[:-2]
        return _DOMAIN_SYNONYMS.get(cand, cand)
    if len(tok) > 3 and tok.endswith("es") and not tok.endswith(("ies", "ses")):
        cand = tok[:-2]
        return _DOMAIN_SYNONYMS.get(cand, cand)
    if len(tok) > 3 and tok.endswith("s") and not tok.endswith("ss"):
        cand = tok[:-1]
        return _DOMAIN_SYNONYMS.get(cand, cand)
    return tok


def _tokenize(text: str) -> list[str]:
    lowered = text.lower()
    phrase_map = (
        ("carry-on", "carryon"),
        ("check-in", "check_in"),
        ("check in", "check_in"),
        ("seat hold", "seat_hold"),
        ("no extra cost", "waiver complimentary involuntary"),
        ("at no cost", "waiver complimentary"),
        ("called off", "cancel involuntary"),
        ("money back", "refund"),
    )
    for src, dst in phrase_map:
        lowered = lowered.replace(src, dst)
    raw = _TOKEN_RE.findall(lowered)
    return [_stem(tok) for tok in raw if tok not in _STOPWORDS]


def _char_trigrams(text: str) -> set[str]:
    cleaned = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
    if len(cleaned) < 3:
        return set()
    return {cleaned[i : i + 3] for i in range(len(cleaned) - 2)}


@dataclass(frozen=True)
class PolicyChunk:
    source: str
    section: str
    content: str
    tokens: tuple[str, ...]
    title_tokens: tuple[str, ...]
    trigrams: frozenset[str]


class PolicyKnowledgeBase:
    """Deterministic BM25 + suffix-stemmed + domain-synonym RAG retriever over DjangoAir policy docs."""

    K1 = 1.5
    B = 0.75

    def __init__(self, policies_dir: Path = POLICIES_DIR):
        self.chunks: list[PolicyChunk] = []
        self.doc_freq: Counter[str] = Counter()
        self.avg_doc_len: float = 1.0
        self._load(policies_dir)

    def _load(self, policies_dir: Path) -> None:
        if not policies_dir.exists():
            return
        for md_file in sorted(policies_dir.glob("*.md")):
            raw = md_file.read_text(encoding="utf-8")
            current_section = md_file.stem.replace("_", " ").title()
            buffer: list[str] = []

            def _flush(section: str, lines: list[str], filename: str = md_file.name) -> None:
                body = "\n".join(lines).strip()
                if not body:
                    return
                title_toks = tuple(_tokenize(section))
                body_toks = tuple(_tokenize(body))
                # Upweight section title tokens slightly (2x) in BM25 document representation
                all_toks = title_toks + title_toks + body_toks
                trigrams = frozenset(_char_trigrams(f"{section} {body}"))
                self.chunks.append(
                    PolicyChunk(
                        source=filename,
                        section=section,
                        content=body,
                        tokens=all_toks,
                        title_tokens=title_toks,
                        trigrams=trigrams,
                    )
                )
                for unique_tok in set(all_toks):
                    self.doc_freq[unique_tok] += 1

            for line in raw.splitlines():
                if line.startswith("## "):
                    _flush(current_section, buffer)
                    current_section = line[3:].strip()
                    buffer = []
                elif line.startswith("# "):
                    continue
                else:
                    buffer.append(line)
            _flush(current_section, buffer)

        if self.chunks:
            self.avg_doc_len = sum(len(c.tokens) for c in self.chunks) / len(self.chunks) or 1.0

    def _bm25_score(self, query_tokens: list[str], chunk: PolicyChunk) -> float:
        n_docs = len(self.chunks)
        if not n_docs or not chunk.tokens:
            return 0.0
        doc_len = len(chunk.tokens)
        tf_map = Counter(chunk.tokens)
        score = 0.0
        for tok in set(query_tokens):
            tf = tf_map.get(tok, 0)
            if tf <= 0:
                continue
            df = self.doc_freq.get(tok, 0)
            idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
            denom = tf + self.K1 * (1.0 - self.B + self.B * (doc_len / self.avg_doc_len))
            score += idf * (tf * (self.K1 + 1.0) / denom)
        return score

    def relevance_score(self, query: str) -> float:
        """Return top BM25 relevance score for domain-relevance gating (replaces brittle keyword allowlist)."""
        hits = self.search(query, top_k=1)
        return float(hits[0]["score"]) if hits else 0.0

    def search(self, query: str, top_k: int = 3) -> list[dict]:
        query_tokens = _tokenize(query)
        if not query_tokens or not self.chunks:
            return []

        q_trigrams = _char_trigrams(query)
        scored: list[tuple[float, PolicyChunk]] = []
        for chunk in self.chunks:
            bm25 = self._bm25_score(query_tokens, chunk)
            if bm25 > 0.0:
                # Add a tiny trigram tiebreaker (<= 0.15) for morphological near-matches
                tri_overlap = (
                    len(q_trigrams & chunk.trigrams) / max(len(q_trigrams), 1)
                    if q_trigrams
                    else 0.0
                )
                scored.append((bm25 + 0.15 * tri_overlap, chunk))

        scored.sort(key=lambda item: item[0], reverse=True)
        return [
            {
                "source": chunk.source,
                "section": chunk.section,
                "score": round(score, 4),
                "excerpt": chunk.content,
            }
            for score, chunk in scored[: max(1, min(top_k, 5))]
        ]


@lru_cache(maxsize=1)
def get_policy_kb() -> PolicyKnowledgeBase:
    return PolicyKnowledgeBase()
