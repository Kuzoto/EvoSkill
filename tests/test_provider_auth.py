from __future__ import annotations

import asyncio

import pytest


def test_resolve_openrouter_api_key_prefers_provider_specific_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "provider-key")
    monkeypatch.setenv("LLM_API_KEY", "generic-key")

    from src.harness.provider_auth import resolve_openrouter_api_key

    value, source = resolve_openrouter_api_key()

    assert value == "provider-key"
    assert source == "OPENROUTER_API_KEY"


def test_apply_openrouter_env_mirrors_key_into_both_common_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "provider-key")

    from src.harness.provider_auth import apply_openrouter_env

    env: dict[str, str] = {}
    apply_openrouter_env("openrouter", env)

    assert env["OPENROUTER_API_KEY"] == "provider-key"
    assert env["LLM_API_KEY"] == "provider-key"


def test_ensure_provider_api_key_uses_provider_specific_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-key")

    from src.harness.provider_auth import ensure_provider_api_key

    assert ensure_provider_api_key("anthropic") == "anthropic-key"


def test_apply_provider_auth_env_mirrors_all_accepted_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "google-key")

    from src.harness.provider_auth import apply_provider_auth_env

    env: dict[str, str] = {}
    apply_provider_auth_env("google", env)

    assert env["GOOGLE_API_KEY"] == "google-key"
    assert env["GEMINI_API_KEY"] == "google-key"


def test_ensure_provider_api_key_raises_clear_error_when_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    from src.harness.provider_auth import ensure_provider_api_key

    with pytest.raises(RuntimeError, match="openai API key not configured"):
        ensure_provider_api_key("openai")


def test_ensure_openrouter_api_key_raises_clear_error_when_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)

    from src.harness.provider_auth import ensure_openrouter_api_key

    with pytest.raises(RuntimeError, match="OpenRouter API key not configured"):
        ensure_openrouter_api_key("openrouter")


def test_claude_harness_requires_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With neither an API key nor a signed-in CLI, the claude harness refuses.

    This used to assert "anthropic API key not configured" after deleting only
    the env var. Two things were wrong with that. The contract changed: the
    claude harness runs through claude_agent_sdk, which spawns the Claude Code
    CLI instead of calling the API, so a signed-in CLI is now sufficient and
    ANTHROPIC_API_KEY is optional. And the test read the developer's own
    machine -- it passed only where Claude Code was not installed, because
    ~/.claude/.credentials.json made the harness authorised. Both credential
    sources are stubbed here so the outcome does not depend on the host.
    """
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    # The module object, not the dotted string: src/__init__.py resolves
    # submodules through a lazy __getattr__ with an allowlist, so monkeypatch's
    # string form cannot walk src -> harness.
    from src.harness import provider_auth

    monkeypatch.setattr(provider_auth, "claude_code_credentials_present", lambda: False)

    from src.harness.claude.executor import execute_query

    with pytest.raises(RuntimeError, match="needs either ANTHROPIC_API_KEY"):
        asyncio.run(execute_query({}, "hello"))


def test_claude_harness_accepts_signed_in_cli_without_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A signed-in CLI authorises the claude harness on its own.

    Checked against ensure_claude_agent_auth rather than execute_query: on the
    success path execute_query goes on to spawn the real CLI, which a unit test
    must not do.
    """
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    # The module object, not the dotted string: src/__init__.py resolves
    # submodules through a lazy __getattr__ with an allowlist, so monkeypatch's
    # string form cannot walk src -> harness and fails with
    # "module 'src' has no attribute 'harness'" depending on import order.
    from src.harness import provider_auth

    monkeypatch.setattr(provider_auth, "claude_code_credentials_present", lambda: True)

    from src.harness.provider_auth import ensure_claude_agent_auth

    assert ensure_claude_agent_auth() == "CLAUDE_CODE_SESSION"


def test_claude_harness_prefers_an_explicit_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit key wins over the CLI session, and is returned verbatim."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    from src.harness import provider_auth

    monkeypatch.setattr(provider_auth, "claude_code_credentials_present", lambda: False)

    from src.harness.provider_auth import ensure_claude_agent_auth

    assert ensure_claude_agent_auth() == "sk-ant-test"


def test_codex_harness_requires_openai_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    from src.harness.codex.executor import execute_query

    with pytest.raises(RuntimeError, match="openai API key not configured"):
        asyncio.run(execute_query({}, "hello"))
