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
    compact_keep_recent_tools: int = field(
        default_factory=lambda: int(os.getenv("LLM_COMPACT_KEEP_RECENT_TOOLS", "6")),
    )
    compact_tool_char_threshold: int = field(
        default_factory=lambda: int(os.getenv("LLM_COMPACT_TOOL_CHAR_THRESHOLD", "800")),
    )
    compact_min_context_chars: int = field(
        default_factory=lambda: int(os.getenv("LLM_COMPACT_MIN_CONTEXT_CHARS", "24000")),
    )
    max_consecutive_tool_errors: int = field(
        default_factory=lambda: int(os.getenv("LLM_MAX_CONSECUTIVE_TOOL_ERRORS", "4")),
    )
    execution_backend: str = field(default_factory=lambda: os.getenv("AGENT_EXECUTION_BACKEND", "local"))
    docker_image: str = field(default_factory=lambda: os.getenv("AGENT_DOCKER_IMAGE", "python:3.12-slim"))
    docker_memory_mb: int = field(default_factory=lambda: int(os.getenv("AGENT_DOCKER_MEMORY_MB", "512")))
    docker_cpus: float = field(default_factory=lambda: float(os.getenv("AGENT_DOCKER_CPUS", "1.0")))
    docker_pids_limit: int = field(default_factory=lambda: int(os.getenv("AGENT_DOCKER_PIDS_LIMIT", "128")))
    docker_network: str = field(default_factory=lambda: os.getenv("AGENT_DOCKER_NETWORK", "none"))
    docker_readonly_workspace: bool = field(
        default_factory=lambda: os.getenv("AGENT_DOCKER_READONLY_WORKSPACE", "true").lower() not in ("0", "false", "no"),
    )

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
        for name in (
            "compact_keep_recent_tools", "compact_tool_char_threshold",
            "compact_min_context_chars", "max_consecutive_tool_errors",
        ):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a nonnegative integer")
        if self.execution_backend not in ("local", "docker"):
            raise ValueError("execution_backend must be local or docker")
        for name in ("docker_image", "docker_network"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a nonempty string")
        for name, minimum in (("docker_memory_mb", 64), ("docker_pids_limit", 16)):
            value = getattr(self, name)
            if type(value) is not int or value < minimum:
                raise ValueError(f"{name} must be an integer of at least {minimum}")
        if type(self.docker_cpus) not in (int, float) or not 0 < self.docker_cpus < float("inf"):
            raise ValueError("docker_cpus must be a positive finite number")
        if not isinstance(self.docker_readonly_workspace, bool):
            raise ValueError("docker_readonly_workspace must be a boolean")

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
