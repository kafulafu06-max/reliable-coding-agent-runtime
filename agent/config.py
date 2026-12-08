from dataclasses import dataclass, field
import os


KEY_ENV_VARS = ("LLM_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY", "LLM_FALLBACK_API_KEY")


@dataclass(frozen=True)
class AgentConfig:
    base_url: str = field(default_factory=lambda: os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1"))
    api_key: str | None = field(default_factory=lambda: next(
        (os.environ[name] for name in KEY_ENV_VARS[:3] if os.environ.get(name)), None
    ), repr=False)
    model: str = field(default_factory=lambda: os.getenv("LLM_MODEL", "deepseek-chat"))
    fallback_model: str | None = field(default_factory=lambda: os.getenv("LLM_FALLBACK_MODEL") or None)
    fallback_base_url: str | None = field(default_factory=lambda: os.getenv("LLM_FALLBACK_BASE_URL") or None)
    fallback_api_key: str | None = field(default_factory=lambda: os.getenv("LLM_FALLBACK_API_KEY") or None, repr=False)
    max_steps: int = field(default_factory=lambda: int(os.getenv("LLM_MAX_STEPS", "8")))
    max_total_tokens: int = field(default_factory=lambda: int(os.getenv("LLM_MAX_TOTAL_TOKENS", "24000")))
    request_timeout_s: float = field(default_factory=lambda: float(os.getenv("LLM_REQUEST_TIMEOUT_S", "45.0")))
    command_timeout_s: float = field(default_factory=lambda: float(os.getenv("LLM_COMMAND_TIMEOUT_S", "15.0")))
    max_retries: int = field(default_factory=lambda: int(os.getenv("LLM_MAX_RETRIES", "2")))
    retry_base_delay_s: float = field(default_factory=lambda: float(os.getenv("LLM_RETRY_BASE_DELAY_S", "0.5")))

    lease_ttl_ms: int = field(default_factory=lambda: int(os.getenv("LLM_LEASE_TTL_MS", "15000")))
    heartbeat_interval_s: float = field(default_factory=lambda: float(os.getenv("LLM_HEARTBEAT_INTERVAL_S", "3.0")))

    def __post_init__(self):
        if self.fallback_base_url is None:
            object.__setattr__(self, "fallback_base_url", self.base_url)
        if self.fallback_api_key is None:
            object.__setattr__(self, "fallback_api_key", self.api_key)
        if min(self.max_steps, self.max_total_tokens, self.max_retries, self.retry_base_delay_s) < 0:
            raise ValueError("step, token, and retry limits must be nonnegative")
        if min(self.request_timeout_s, self.command_timeout_s) <= 0:
            raise ValueError("timeouts must be positive")
        if self.lease_ttl_ms <= 0 or not self.heartbeat_interval_s > 0:
            raise ValueError("lease TTL and heartbeat interval must be positive")

    def redact(self, value: str) -> str:
        keys = {self.api_key, self.fallback_api_key, *(os.getenv(name) for name in KEY_ENV_VARS)}
        for key in sorted(filter(None, keys), key=len, reverse=True):
            value = value.replace(key, "[redacted]")
        return value


# Input (cache miss) and output USD per million tokens. Legacy DeepSeek aliases
# use the V3.2 reference rates. The current Flash estimate uses peak rates.
MODEL_RATES = {
    "deepseek-chat": (0.28, 0.42),
    "deepseek-reasoner": (0.28, 0.42),
    "deepseek-flash": (0.30, 1.20),
    "deepseek-v4-pro": (0.50, 2.00),
    "gemini-2.5-flash": (0.30, 2.50),
    "gpt-4o-mini": (0.15, 0.60),
}


def estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    input_rate, output_rate = MODEL_RATES.get(model, (5.0, 15.0))
    return (prompt_tokens * input_rate + completion_tokens * output_rate) / 1_000_000
