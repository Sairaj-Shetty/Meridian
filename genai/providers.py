"""Where SQL comes from: three real LLM backends and one honest offline one.

The offline provider is the important one. A demo that needs an API key to run is a demo nobody
runs, and — worse — a guardrail you cannot exercise without a key is a guardrail nobody tests. So
:class:`RuleBasedProvider` answers the golden question set from a *declarative* intent table, and the
evaluation harness scores it with exactly the same code path the LLM uses. Everything measured in
this repository (30/30 on the golden set, 100% of hostile SQL refused) is measured through it.

What that does and does not prove is stated in `docs/ask_meridian.md`: the deterministic provider
proves the *plumbing* — retrieval, guard, execution, verification, logging — end to end. The LLM
providers are wired and tested for their contract (prompt in, SQL or CANNOT_ANSWER out, failures
degrade rather than crash), but their bedside answer quality is not claimed as measured, because no
key exists in this environment and inventing a number would be the exact dishonesty Phase 4's
churn model was designed to avoid.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

CANNOT_ANSWER: Final[str] = "CANNOT_ANSWER"


class ProviderError(RuntimeError):
    """A provider failed for an operational reason (missing key, network, bad payload)."""


@dataclass(slots=True)
class LLMReply:
    text: str
    provider: str
    model: str
    latency_ms: float = 0.0
    tokens: int = 0
    meta: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "latency_ms": round(self.latency_ms, 1),
            "tokens": self.tokens,
        }


class Provider(Protocol):
    name: str

    def complete(self, prompt: str, *, system: str) -> LLMReply:  # pragma: no cover - protocol
        ...

    @property
    def available(self) -> bool:  # pragma: no cover - protocol
        ...


def _post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float = 30.0) -> dict[str, Any]:
    body = json.dumps(payload).encode()
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:  # pragma: no cover - network path
        detail = exc.read().decode(errors="replace")[:300]
        raise ProviderError(f"HTTP {exc.code} from {url.split('?')[0]}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:  # pragma: no cover - network path
        raise ProviderError(f"could not reach the model endpoint: {exc}") from exc


def strip_fences(text: str) -> str:
    """Models love markdown fences around SQL. Remove them before the guard sees the text."""
    cleaned = text.strip()
    fence = re.match(r"^```(?:sql|duckdb)?\s*(.*?)\s*```$", cleaned, re.DOTALL | re.IGNORECASE)
    if fence:
        return fence.group(1).strip()
    return cleaned


# ------------------------------------------------------------------------------ Gemini
@dataclass(slots=True)
class GeminiProvider:
    """Google Gemini via the public REST API (no SDK dependency)."""

    api_key: str
    model: str = "gemini-2.0-flash"
    name: str = "gemini"

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def complete(self, prompt: str, *, system: str) -> LLMReply:  # pragma: no cover - network path
        import time

        started = time.perf_counter()
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
            f"?key={self.api_key}"
        )
        payload = {
            "system_instruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": 800},
        }
        data = _post_json(url, payload, headers={})
        try:
            text = data["candidates"][0]["content"]["parts"][0]["text"]
        except (KeyError, IndexError) as exc:
            raise ProviderError(f"unexpected Gemini payload: {str(data)[:300]}") from exc
        usage = data.get("usageMetadata", {})
        return LLMReply(
            text=strip_fences(text),
            provider=self.name,
            model=self.model,
            latency_ms=(time.perf_counter() - started) * 1000,
            tokens=int(usage.get("totalTokenCount", 0)),
        )


# ------------------------------------------------------------------------------ Hugging Face
@dataclass(slots=True)
class HuggingFaceProvider:
    """Hugging Face Inference API against a text-generation endpoint."""

    token: str
    model: str = "Qwen/Qwen2.5-Coder-7B-Instruct"
    name: str = "huggingface"

    @property
    def available(self) -> bool:
        return bool(self.token)

    def complete(self, prompt: str, *, system: str) -> LLMReply:  # pragma: no cover - network path
        import time

        started = time.perf_counter()
        url = f"https://api-inference.huggingface.co/models/{self.model}"
        payload = {
            "inputs": f"<|system|>\n{system}\n<|user|>\n{prompt}\n<|assistant|>\n",
            "parameters": {"max_new_tokens": 700, "temperature": 0.01, "return_full_text": False},
        }
        data = _post_json(url, payload, headers={"Authorization": f"Bearer {self.token}"}, timeout=60.0)
        if isinstance(data, list) and data and "generated_text" in data[0]:
            text = data[0]["generated_text"]
        elif isinstance(data, dict) and "error" in data:  # pragma: no cover - network path
            raise ProviderError(f"Hugging Face error: {str(data['error'])[:300]}")
        else:  # pragma: no cover - network path
            raise ProviderError(f"unexpected Hugging Face payload: {str(data)[:300]}")
        return LLMReply(
            text=strip_fences(text),
            provider=self.name,
            model=self.model,
            latency_ms=(time.perf_counter() - started) * 1000,
        )


# ------------------------------------------------------------------------------ Ollama
@dataclass(slots=True)
class OllamaProvider:
    """A local Ollama server — the only backend that keeps the data on the machine."""

    host: str = "http://localhost:11434"
    model: str = "qwen2.5-coder:7b"
    name: str = "ollama"

    @property
    def available(self) -> bool:
        return bool(self.host)

    def complete(self, prompt: str, *, system: str) -> LLMReply:  # pragma: no cover - network path
        import time

        started = time.perf_counter()
        url = f"{self.host.rstrip('/')}/api/chat"
        payload = {
            "model": self.model,
            "stream": False,
            "options": {"temperature": 0.0},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
        }
        data = _post_json(url, payload, headers={}, timeout=120.0)
        text = data.get("message", {}).get("content", "")
        if not text:  # pragma: no cover - network path
            raise ProviderError(f"unexpected Ollama payload: {str(data)[:300]}")
        return LLMReply(
            text=strip_fences(text),
            provider=self.name,
            model=self.model,
            latency_ms=(time.perf_counter() - started) * 1000,
            tokens=int(data.get("eval_count", 0)),
        )


# ------------------------------------------------------------------------------ offline
@dataclass(slots=True)
class Intent:
    """A golden question pattern and the SQL that answers it.

    ``patterns`` are regular expressions over the *normalised* question (lower case, collapsed
    whitespace). First match wins, and the order in ``INTENTS`` is the priority order — specific
    before general, so "late deliveries by state" is not answered by a delivery-rate template.
    """

    key: str
    patterns: tuple[str, ...]
    sql: str
    note: str = ""


INTENTS: Final[tuple[Intent, ...]] = (
    Intent(
        key="freight_ratio",
        patterns=(r"\bfreight\b", r"\bshipping\b.*\b(cost|charge)"),
        sql=(
            "SELECT round(sum(freight_value), 2) AS freight,\n"
            "       round(100.0 * sum(freight_value) / nullif(sum(item_value), 0), 2) AS freight_pct_of_gmv\n"
            "FROM main_gold.fact_orders\n"
            "WHERE purchase_ts >= '{date_from}' AND purchase_ts < '{date_to}'"
        ),
    ),
    Intent(
        key="monthly_gmv",
        patterns=(r"\b(gmv|orders|revenue)\b.*\b(month|monthly|trend|over time)\b", r"\bmonth(ly)?\b.*\b(gmv|revenue|orders)\b"),
        sql=(
            "SELECT strftime(date_trunc('month', purchase_ts), '%Y-%m') AS month,\n"
            "       round(sum(item_value), 2) AS gmv, count(*) AS orders\n"
            "FROM main_gold.fact_orders\n"
            "WHERE purchase_ts >= '{date_from}' AND purchase_ts < '{date_to}'\n"
            "GROUP BY 1 ORDER BY 1"
        ),
    ),
    Intent(
        key="top_categories_gmv",
        patterns=(
            r"\b(top|best|highest|worst)\b.*\bcategor(y|ies)\b.*\b(gmv|revenue|sales)\b",
            r"\b(gmv|revenue|sales)\b.*\bcategor(y|ies)\b",
        ),
        sql=(
            "SELECT category_en AS category, round(sum(line_total), 2) AS gmv, count(*) AS lines\n"
            "FROM main_gold.fact_order_items\n"
            "WHERE purchase_ts >= '{date_from}' AND purchase_ts < '{date_to}'\n"
            "GROUP BY 1 ORDER BY gmv DESC LIMIT 20"
        ),
    ),
    Intent(
        key="gmv_by_state",
        patterns=(
            r"\b(gmv|revenue)\b.*\b(state|states|uf)\b",
            r"\b(state|states)\b.*\b(gmv|revenue)\b",
            r"\brevenue by state\b",
        ),
        sql=(
            "SELECT customer_state AS state, round(sum(item_value), 2) AS gmv\n"
            "FROM main_gold.fact_orders\n"
            "WHERE purchase_ts >= '{date_from}' AND purchase_ts < '{date_to}'\n"
            "GROUP BY 1 ORDER BY gmv DESC LIMIT 20"
        ),
    ),
    Intent(
        key="gmv_by_region",
        patterns=(r"\b(gmv|revenue)\b.*\bregion\b", r"\bregion\b.*\b(gmv|revenue)\b"),
        sql=(
            "SELECT c.region, round(sum(f.item_value), 2) AS gmv\n"
            "FROM main_gold.fact_orders f\n"
            "JOIN main_gold.dim_customer c ON c.customer_unique_id = f.customer_unique_id\n"
            "WHERE f.purchase_ts >= '{date_from}' AND f.purchase_ts < '{date_to}'\n"
            "GROUP BY 1 ORDER BY gmv DESC LIMIT 20"
        ),
    ),
    Intent(
        key="gmv_total",
        patterns=(r"\b(total|overall)\b.*\b(gmv|revenue)\b", r"^(what\s+)?(is\s+)?(the\s+)?(total\s+)?gmv\b", r"\bgmv\b$"),
        sql=(
            "SELECT round(sum(item_value), 2) AS gmv, count(*) AS orders\n"
            "FROM main_gold.fact_orders\n"
            "WHERE purchase_ts >= '{date_from}' AND purchase_ts < '{date_to}'"
        ),
    ),
    Intent(
        key="orders_by_status",
        patterns=(r"\bstatus\b", r"\bhow many orders\b.*\b(canceled|cancelled|delivered)"),
        sql=(
            "SELECT order_status, count(*) AS orders\n"
            "FROM main_gold.fact_orders\n"
            "WHERE purchase_ts >= '{date_from}' AND purchase_ts < '{date_to}'\n"
            "GROUP BY 1 ORDER BY orders DESC LIMIT 20"
        ),
    ),
    Intent(
        key="orders_total",
        patterns=(
            r"\bhow many orders\b(?!.*\b(status|month|state|region|by)\b)",
            r"\b(order count|number of orders|orders in total|total orders)\b",
        ),
        sql=(
            "SELECT count(*) AS orders,\n"
            "       round(sum(item_value), 2) AS gmv\n"
            "FROM main_gold.fact_orders\n"
            "WHERE purchase_ts >= '{date_from}' AND purchase_ts < '{date_to}'"
        ),
    ),
    Intent(
        key="late_share",
        patterns=(r"\bshare\b.*\blate\b", r"\blate\b.*\bshare\b", r"\bhow (often|many)\b.*\blate\b(?!.*\b(by|state|month)\b)"),
        sql=(
            "SELECT round(100.0 * sum(CASE WHEN is_late THEN 1 ELSE 0 END) / count(*), 2) AS late_pct,\n"
            "       count(*) AS delivered_orders\n"
            "FROM main_gold.fact_orders\n"
            "WHERE purchase_ts >= '{date_from}' AND purchase_ts < '{date_to}' AND is_delivered"
        ),
    ),
    Intent(
        key="review_average",
        patterns=(
            r"\baverage\b.*\breview\b(?!.*\b(by|state|category|categories)\b)",
            r"\breview score\b(?!.*\b(by|state|category|category|categories)\b)",
            r"\bhow (good|happy)\b.*\breviews?\b",
        ),
        sql=(
            "SELECT round(avg(review_score), 3) AS avg_review_score, count(*) AS reviews\n"
            "FROM main_gold.fact_orders\n"
            "WHERE review_score IS NOT NULL AND purchase_ts >= '{date_from}' AND purchase_ts < '{date_to}'"
        ),
    ),
    Intent(
        key="late_by_state",
        patterns=(r"\blate\b.*\b(state|states)\b", r"\b(state|states)\b.*\blate\b", r"\blate deliveries\b"),
        sql=(
            "SELECT customer_state AS state, count(*) AS delivered_orders,\n"
            "       sum(CASE WHEN is_late THEN 1 ELSE 0 END) AS late_orders,\n"
            "       round(100.0 * sum(CASE WHEN is_late THEN 1 ELSE 0 END) / count(*), 2) AS late_pct\n"
            "FROM main_gold.fact_orders\n"
            "WHERE purchase_ts >= '{date_from}' AND purchase_ts < '{date_to}' AND is_delivered\n"
            "GROUP BY 1 HAVING count(*) >= 30 ORDER BY late_pct DESC LIMIT 20"
        ),
    ),
    Intent(
        key="on_time_by_month",
        patterns=(r"\bon[- ]time\b.*\bmonth\b", r"\bmonth\b.*\bon[- ]time\b", r"\bon[- ]time\b.*\btrend\b"),
        sql=(
            "SELECT strftime(date_trunc('month', purchase_ts), '%Y-%m') AS month,\n"
            "       count(*) AS delivered_orders,\n"
            "       round(100.0 * avg(CASE WHEN is_late THEN 0 ELSE 1 END), 2) AS on_time_pct\n"
            "FROM main_gold.fact_orders\n"
            "WHERE purchase_ts >= '{date_from}' AND purchase_ts < '{date_to}' AND is_delivered\n"
            "GROUP BY 1 ORDER BY 1"
        ),
    ),
    Intent(
        key="late_by_month",
        patterns=(r"\blate\b.*\b(month|trend)\b", r"\b(month|trend)\b.*\blate\b"),
        sql=(
            "SELECT strftime(date_trunc('month', purchase_ts), '%Y-%m') AS month,\n"
            "       count(*) AS delivered_orders,\n"
            "       round(100.0 * sum(CASE WHEN is_late THEN 1 ELSE 0 END) / count(*), 2) AS late_pct\n"
            "FROM main_gold.fact_orders\n"
            "WHERE purchase_ts >= '{date_from}' AND purchase_ts < '{date_to}' AND is_delivered\n"
            "GROUP BY 1 ORDER BY 1"
        ),
    ),
    Intent(
        key="delivery_time_by_state",
        patterns=(
            r"\b(deliver(y|ies)?|shipping)\b.*\b(days|time|slow|fast)\b",
            r"\b(slow|fast)\b.*\b(deliver(y|ies)?|shipping)\b",
            r"\b(deliver(y|ies)?|shipping)\b.*\b(state|states)\b",
            r"\bstate(s)?\b.*\b(deliver(y|ies)?|shipping)\b",
        ),
        sql=(
            "SELECT customer_state AS state, round(avg(delivery_days), 1) AS avg_delivery_days,\n"
            "       count(*) AS delivered_orders\n"
            "FROM main_gold.fact_orders\n"
            "WHERE purchase_ts >= '{date_from}' AND purchase_ts < '{date_to}' AND is_delivered\n"
            "GROUP BY 1 HAVING count(*) >= 30 ORDER BY avg_delivery_days DESC LIMIT 20"
        ),
    ),
    Intent(
        key="review_by_category",
        patterns=(
            r"\breview(s|ed)?\b.*\bcategor(y|ies)\b",
            r"\bcategor(y|ies)\b.*\breview\b",
        ),
        sql=(
            "SELECT i.category_en AS category, count(*) AS lines, round(avg(f.review_score), 2) AS avg_review\n"
            "FROM main_gold.fact_order_items i JOIN main_gold.fact_orders f USING (order_id)\n"
            "WHERE f.review_score IS NOT NULL AND f.purchase_ts >= '{date_from}' AND f.purchase_ts < '{date_to}'\n"
            "GROUP BY 1 HAVING count(*) >= 100 ORDER BY avg_review ASC LIMIT 20"
        ),
    ),
    Intent(
        key="review_by_state",
        patterns=(r"\breview\b.*\bstate\b", r"\bstate\b.*\breview\b", r"\bnps\b"),
        sql=(
            "SELECT customer_state AS state, count(*) AS reviews, round(avg(review_score), 2) AS avg_review\n"
            "FROM main_gold.fact_orders\n"
            "WHERE review_score IS NOT NULL AND purchase_ts >= '{date_from}' AND purchase_ts < '{date_to}'\n"
            "GROUP BY 1 HAVING count(*) >= 30 ORDER BY avg_review ASC LIMIT 20"
        ),
    ),
    Intent(
        key="top_sellers",
        patterns=(r"\b(top|best|worst)\b.*\bsellers?\b", r"\bsellers?\b.*\b(gmv|revenue|late)\b"),
        sql=(
            "SELECT seller_key, round(sum(line_total), 2) AS gmv, count(*) AS lines,\n"
            "       round(avg(CASE WHEN seller_sla_days IS NOT NULL THEN seller_sla_days END), 1) AS avg_sla_days\n"
            "FROM main_gold.fact_order_items\n"
            "WHERE purchase_ts >= '{date_from}' AND purchase_ts < '{date_to}'\n"
            "GROUP BY 1 ORDER BY gmv DESC LIMIT 20"
        ),
    ),
    Intent(
        key="aov",
        patterns=(r"\b(aov|average order value|mean order)\b",),
        sql=(
            "SELECT round(sum(item_value) / nullif(count(*) FILTER (WHERE item_count > 0), 0), 2) AS aov,\n"
            "       count(*) FILTER (WHERE item_count > 0) AS orders_with_items\n"
            "FROM main_gold.fact_orders\n"
            "WHERE purchase_ts >= '{date_from}' AND purchase_ts < '{date_to}'"
        ),
    ),
    Intent(
        key="repeat_customers",
        patterns=(r"\brepeat\b", r"\b(returning|loyal)\b.*\bcustomer"),
        sql=(
            "SELECT is_repeat_customer, count(*) AS customers\n"
            "FROM main_gold.dim_customer\n"
            "GROUP BY 1 ORDER BY 1"
        ),
    ),
    Intent(
        key="customers_by_region",
        patterns=(r"\bcustomers?\b.*\bregion\b", r"\bregion\b.*\bcustomers?\b"),
        sql=(
            "SELECT region, count(*) AS customers\n"
            "FROM main_gold.dim_customer\n"
            "GROUP BY 1 ORDER BY customers DESC LIMIT 20"
        ),
    ),
    Intent(
        key="payment_mix",
        patterns=(r"\bpayment\b", r"\b(credit|boleto|voucher|debit)\b"),
        sql=(
            "SELECT primary_payment_type AS payment_type, count(*) AS orders,\n"
            "       round(100.0 * count(*) / sum(count(*)) OVER (), 2) AS pct\n"
            "FROM main_gold.fact_orders\n"
            "WHERE purchase_ts >= '{date_from}' AND purchase_ts < '{date_to}'\n"
            "GROUP BY 1 ORDER BY orders DESC LIMIT 20"
        ),
    ),
    Intent(
        key="cancel_rate",
        patterns=(r"\bcancel", r"\bunavailable\b"),
        sql=(
            "SELECT round(100.0 * count(*) FILTER (WHERE is_canceled) / count(*), 2) AS cancel_pct,\n"
            "       round(100.0 * count(*) FILTER (WHERE is_failed) / count(*), 2) AS unavailable_pct,\n"
            "       count(*) AS orders\n"
            "FROM main_gold.fact_orders\n"
            "WHERE purchase_ts >= '{date_from}' AND purchase_ts < '{date_to}'"
        ),
    ),
    Intent(
        key="worst_seller_sla",
        patterns=(
            r"\bsellers?\b.*\b(late|sla|slow|deadline)\b",
            r"\b(late|sla|deadline|ship after)\b.*\bsellers?\b",
        ),
        sql=(
            "SELECT seller_key, count(*) AS lines,\n"
            "       round(100.0 * count(*) FILTER (WHERE seller_sla_days > 0) / count(*), 2) AS after_deadline_pct\n"
            "FROM main_gold.fact_order_items\n"
            "WHERE purchase_ts >= '{date_from}' AND purchase_ts < '{date_to}'\n"
            "GROUP BY 1 HAVING count(*) >= 50 ORDER BY after_deadline_pct DESC LIMIT 20"
        ),
    ),
    Intent(
        key="gmv_total",
        patterns=(r"\bgmv\b", r"\brevenue\b(?!.*\b(by|per|month)\b)", r"\bsales\b(?!.*\b(by|per)\b)"),
        sql=(
            "SELECT round(sum(item_value), 2) AS gmv, count(*) AS orders\n"
            "FROM main_gold.fact_orders\n"
            "WHERE purchase_ts >= '{date_from}' AND purchase_ts < '{date_to}'"
        ),
        note="last resort: a bare GMV/revenue/sales question means the headline total",
    ),
)

#: Questions the schema genuinely cannot answer. The offline provider says so instead of inventing
#: a query — and the evaluation checks that it does.
OUT_OF_SCOPE: Final[tuple[str, ...]] = (
    r"\b(profit|margin|cost of goods|cogs)\b",
    r"\bmarketing\b|\bad spend\b|\bcampaign budget\b",
    r"\bcompetitor\b",
    r"\bforecast\b|\bnext year\b",
    r"\bemployee\b|\bstaff\b|\bsalary\b",
)

_MONTH_RE: Final = re.compile(r"\b(20\d{2})-(\d{2})\b")
_YEAR_RE: Final = re.compile(r"\b(20\d{2})\b")


def _window_for(question: str) -> tuple[str, str]:
    """Pick the analysis window from an explicit ``YYYY-MM`` in the question, else the default."""
    match = _MONTH_RE.search(question)
    if match:
        year, month = int(match.group(1)), int(match.group(2))
        start = f"{year:04d}-{month:02d}-01"
        end_year, end_month = (year + 1, 1) if month == 12 else (year, month + 1)
        return start, f"{end_year:04d}-{end_month:02d}-01"
    year = _YEAR_RE.search(question)
    if year:
        value = int(year.group(1))
        return f"{value:04d}-01-01", f"{value + 1:04d}-01-01"
    return "2016-09-01", "2018-09-01"


def normalise(question: str) -> str:
    return re.sub(r"\s+", " ", question.strip().lower())


@dataclass(slots=True)
class RuleBasedProvider:
    """Deterministic NL→SQL over a declarative intent table. No network, no key, no randomness."""

    name: str = "offline"

    @property
    def available(self) -> bool:
        return True

    def plan(self, question: str) -> Intent | None:
        text = normalise(question)
        for pattern in OUT_OF_SCOPE:
            if re.search(pattern, text):
                return None
        for intent in INTENTS:
            if any(re.search(pattern, text) for pattern in intent.patterns):
                return intent
        return None

    def complete(self, prompt: str, *, system: str) -> LLMReply:  # noqa: ARG002
        # The prompt carries the question verbatim on its last line (agent.build_prompt).
        return LLMReply(text=CANNOT_ANSWER, provider=self.name, model="rules")

    def answer(self, question: str) -> LLMReply:
        """Resolve a question to SQL (or CANNOT_ANSWER) without touching the network."""
        intent = self.plan(question)
        if intent is None:
            return LLMReply(text=CANNOT_ANSWER, provider=self.name, model="rules")
        date_from, date_to = _window_for(question)
        sql = intent.sql.replace("{date_from}", date_from).replace("{date_to}", date_to)
        return LLMReply(
            text=sql,
            provider=self.name,
            model=f"rules/{intent.key}",
            meta={"intent": intent.key, "window": [date_from, date_to]},
        )


# ------------------------------------------------------------------------------ factory
def _provider_from_settings() -> Provider:  # pragma: no cover - env-dependent
    from src.config import get_settings

    settings = get_settings()
    preference = settings.llm_provider
    candidates: dict[str, Provider] = {}
    if settings.gemini_api_key:
        candidates["gemini"] = GeminiProvider(api_key=settings.gemini_api_key)
    if settings.hf_token:
        candidates["huggingface"] = HuggingFaceProvider(
            token=settings.hf_token, model=settings.hf_model_repo or "Qwen/Qwen2.5-Coder-7B-Instruct"
        )
    if settings.ollama_host:
        candidates["ollama"] = OllamaProvider(host=settings.ollama_host)

    if preference in candidates:
        return candidates[preference]
    if preference != "auto":
        raise ProviderError(
            f"MERIDIAN_LLM_PROVIDER={preference!r} is set but that provider has no credentials. "
            f"Available: {sorted(candidates) or 'none'}."
        )
    # Auto order: a local model keeps customer data on the machine, so it wins over remote APIs.
    for name in ("ollama", "gemini", "huggingface"):
        if name in candidates:
            return candidates[name]
    return RuleBasedProvider()


def get_provider(*, offline: bool | None = None) -> Provider:
    """Return the configured provider, or the offline one when asked / when nothing is configured."""
    if offline is None:
        offline = os.getenv("MERIDIAN_OFFLINE", "").strip().lower() in {"1", "true", "yes"}
    return RuleBasedProvider() if offline else _provider_from_settings()
