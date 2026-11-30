"""Provider-specific auth helpers for harness runtimes."""

from __future__ import annotations

import os


PROVIDER_ENV_KEYS: dict[str, tuple[str, ...]] = {
    "anthropic": ("ANTHROPIC_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    "google": ("GOOGLE_API_KEY", "GEMINI_API_KEY"),
    "openrouter": ("OPENROUTER_API_KEY", "LLM_API_KEY"),
    "groq": ("GROQ_API_KEY",),
    "mistral": ("MISTRAL_API_KEY",),
    "together": ("TOGETHER_API_KEY",),
    "deepseek": ("DEEPSEEK_API_KEY",),
    "xai": ("XAI_API_KEY",),
    "arc": ("ARC_LLM_API_KEY",),
    # Fireworks AI. Aliases cover the different provider ids each consumer expects:
    #   - opencode / models.dev → "fireworks-ai"
    #   - litellm / openhands    → "fireworks_ai"
    #   - scorer call_llm        → "fireworks"
    # All resolve the same key; FIREWORKS_AI_API_KEY is mirrored for litellm.
    "fireworks": ("FIREWORKS_API_KEY", "FIREWORKS_AI_API_KEY"),
    "fireworks-ai": ("FIREWORKS_API_KEY", "FIREWORKS_AI_API_KEY"),
    "fireworks_ai": ("FIREWORKS_API_KEY", "FIREWORKS_AI_API_KEY"),
    # Provider ids that exist in opencode.json but were not known here. The
    # opencode harness derives provider_id from the "<provider>/<model>" string,
    # so every provider block in opencode.json needs an entry.
    "arc2": ("ARC_LLM_API_KEY2",),
    "arc3": ("ARC_LLM_API_KEY_SETH",),
    "togetherai": ("TOGETHER_AI_API_KEY", "TOGETHER_API_KEY"),
    "togetherai2": ("TOGETHER_AI_API_KEY2",),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
}

# Local / self-hosted OpenAI-compatible servers (vLLM, SGLang, ...) that accept
# any key. Auth validation is skipped and "EMPTY" is returned as the key.
NO_AUTH_PROVIDERS: set[str] = {"vllm-local"}


def normalize_provider(provider: str | None) -> str:
    return str(provider or "").strip().lower()


def resolve_provider_api_key(provider: str | None) -> tuple[str | None, str | None]:
    """Return the configured API key for a provider and its source env var."""
    normalized = normalize_provider(provider)
    env_names = PROVIDER_ENV_KEYS.get(normalized)
    if not env_names:
        return None, None

    for env_name in env_names:
        value = os.environ.get(env_name)
        if value:
            return value, env_name
    return None, None


def claude_code_credentials_present() -> bool:
    """True when the Claude Code CLI on this host is already signed in.

    The `claude` harness runs through claude_agent_sdk, which spawns the Claude Code CLI
    rather than calling the API itself, so the CLI's own stored credentials are sufficient
    and ANTHROPIC_API_KEY is not required. Checking for the file keeps the key requirement
    for every other provider, which does call its API directly.
    """
    from pathlib import Path

    return any(Path(p).expanduser().is_file()
               for p in ("~/.claude/.credentials.json", "~/.config/claude/.credentials.json"))


def ensure_claude_agent_auth() -> str:
    """Authorize the `claude` harness, which does not call the API itself.

    claude_agent_sdk spawns the Claude Code CLI, so a signed-in CLI is sufficient and
    ANTHROPIC_API_KEY is optional. This is deliberately NOT folded into
    ensure_provider_api_key: that function's value is handed to anthropic.AsyncAnthropic in
    call_llm and mirrored into child environments by apply_provider_auth_env, where a
    placeholder would surface as a confusing 401 instead of a clear "no key configured".
    """
    value, _ = resolve_provider_api_key("anthropic")
    if value:
        return value
    if claude_code_credentials_present():
        return "CLAUDE_CODE_SESSION"
    raise RuntimeError(
        "The claude harness needs either ANTHROPIC_API_KEY or a signed-in Claude Code CLI "
        "(run `claude` once to log in)."
    )


def ensure_provider_api_key(provider: str | None) -> str:
    """Validate that the selected provider has a configured API key."""
    normalized = normalize_provider(provider)

    if normalized in NO_AUTH_PROVIDERS:
        return "EMPTY"


    env_names = PROVIDER_ENV_KEYS.get(normalized)
    if not env_names:
        raise ValueError(f"Unknown provider: {provider}")

    value, _source = resolve_provider_api_key(normalized)
    if value:
        return value

    expected = " or ".join(env_names)
    display_provider = "OpenRouter" if normalized == "openrouter" else normalized
    raise RuntimeError(
        f"{display_provider} API key not configured. Set {expected}."
    )


def apply_provider_auth_env(provider: str | None, env: dict[str, str]) -> None:
    """Mirror a provider key into all accepted env names for child processes."""
    normalized = normalize_provider(provider)
    if normalized in NO_AUTH_PROVIDERS:
        return
    value = ensure_provider_api_key(normalized)
    for env_name in PROVIDER_ENV_KEYS[normalized]:
        env.setdefault(env_name, value)


def resolve_openrouter_api_key() -> tuple[str | None, str | None]:
    """Return the first configured OpenRouter-compatible API key and its source env var."""
    return resolve_provider_api_key("openrouter")


def ensure_openrouter_api_key(provider: str | None) -> str | None:
    """Validate OpenRouter credentials when the selected provider is OpenRouter."""
    if normalize_provider(provider) != "openrouter":
        return None

    return ensure_provider_api_key("openrouter")


def apply_openrouter_env(provider: str | None, env: dict[str, str]) -> None:
    """Mirror the OpenRouter API key into both common env var names for child processes."""
    if normalize_provider(provider) != "openrouter":
        return

    apply_provider_auth_env("openrouter", env)
