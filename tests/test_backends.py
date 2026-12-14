"""Backend layer: command construction, output parsing, failover.

Nothing here starts a process. Each CLI backend funnels through
``process.run``, which is replaced with a stub that records the argv it was
handed and replays canned output - so the tests assert on the exact invocation
and the exact parse, which is where these integrations actually break.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pydantic
import pytest

from sourcework import usage as usage_module
from sourcework.backends import base, process, resolve_chain
from sourcework.backends.agy import AgyBackend
from sourcework.backends.agy import parse_output as agy_output
from sourcework.backends.base import (
    BackendQuotaError,
    BackendRequest,
    BackendUnavailableError,
    EmptyBackendResponseError,
    ImageInput,
    LLMUsage,
    OutputTruncatedError,
    looks_like_quota,
)
from sourcework.backends.claude_code import ClaudeCodeBackend
from sourcework.backends.codex import CodexBackend
from sourcework.backends.codex import parse_events as codex_events
from sourcework.backends.copilot import CopilotBackend
from sourcework.backends.copilot import parse_events as copilot_events
from sourcework.backends.opencode import OpenCodeBackend, _parse_verbose_models, parse_events
from sourcework.config import LLMSettings, settings

PIXEL = base64.b64encode(bytes.fromhex("89504e470d0a1a0a")).decode()


@pytest.fixture
def cli(monkeypatch):
    """Replace the subprocess runner; record argv, replay a scripted result."""
    calls: list[dict] = []
    scripted: list[process.ProcessResult] = []

    async def fake_run(argv, *, cwd=None, env=None, without=None, stdin_text=None,
                       timeout_s=300.0, on_line=None):
        calls.append(
            {"argv": list(argv), "cwd": str(cwd) if cwd else None, "env": env or {},
             "without": tuple(without or ()),
             "stdin": stdin_text, "timeout": timeout_s, "streamed": on_line is not None}
        )
        result = scripted.pop(0) if scripted else process.ProcessResult(0, "", "")
        if on_line is not None:
            # The real runner feeds each line to the sink as it arrives. Replaying
            # the scripted stdout the same way is what lets a test assert on what
            # a backend would have streamed.
            for line in (result.stdout or "").splitlines():
                on_line(line)
        return result

    monkeypatch.setattr(process, "run", fake_run)

    class Harness:
        def script(self, stdout="", *, exit_code=0, stderr="", timed_out=False):
            scripted.append(process.ProcessResult(exit_code, stdout, stderr, timed_out))

        @property
        def calls(self):
            return calls

        @property
        def argv(self):
            return calls[-1]["argv"]

    return Harness()


def request(**kwargs) -> BackendRequest:
    return BackendRequest(**{"system": "SYS", "user": "USR", **kwargs})


# ---------------------------------------------------------------------------
# claude-code
# ---------------------------------------------------------------------------


def _claude_json(result="hello", **extra):
    return json.dumps({"is_error": False, "result": result, **extra})


def test_claude_code_offers_aliases_then_the_curated_fallback(monkeypatch):
    # With no API key there is no listing source - the CLI has no models
    # command and exposes no registry - so the fallback must be the aliases
    # (which resolve to each tier's latest build inside the CLI) plus the
    # current pinned generation. A list that pins a retired generation would
    # hand the user a suggestion that fails, which is the failure the
    # docstring says it avoids.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    models = ClaudeCodeBackend().list_models()
    assert models[:4] == ["default", "opus", "sonnet", "haiku"]
    assert "claude-opus-5" in models
    assert "claude-sonnet-5" in models
    assert "claude-haiku-4-5" in models
    assert "claude-opus-4-6" not in models
    assert "claude-sonnet-4-5" not in models


def test_claude_code_lists_the_account_models_live_when_a_key_is_set(monkeypatch):
    # With ANTHROPIC_API_KEY - the key the CLI itself would bill against - the
    # picker must reflect the account's real catalogue, so a model released
    # yesterday is offered tomorrow instead of waiting for a curated refresh.
    import httpx

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    seen: dict = {}

    def fake_get(url, **kwargs):  # noqa: ANN001, ANN003, ANN202
        seen["url"] = url
        seen["headers"] = kwargs.get("headers")
        seen["timeout"] = kwargs.get("timeout")
        return SimpleNamespace(
            status_code=200,
            text="",
            json=lambda: {"data": [
                {"id": "claude-opus-5"},
                {"id": "claude-sonnet-5"},
                {"id": "claude-haiku-4-5"},
                {"id": "claude-fable-5"},
                {"id": "claude-3-5-haiku-20241022"},
            ]},
        )

    monkeypatch.setattr(httpx, "get", fake_get)
    models = ClaudeCodeBackend().list_models()

    assert seen["url"] == "https://api.anthropic.com/v1/models"
    assert seen["headers"]["x-api-key"] == "sk-ant-test"
    assert seen["timeout"] == 3.0
    # The dated twin of haiku-4-5 is the same model; offering both would
    # clutter the picker.
    assert models == ["default", "opus", "sonnet", "haiku",
                      "claude-opus-5", "claude-sonnet-5", "claude-haiku-4-5", "claude-fable-5"]


def test_claude_code_falls_back_and_logs_when_the_models_endpoint_fails(monkeypatch, caplog):
    # A rejected key must not hang or crash the settings page, and the loss of
    # the live list must be reported: quiet degradation is treated as a defect.
    import httpx

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-bad")

    def refuse(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        return SimpleNamespace(status_code=401, text="authentication_error", json=lambda: {})

    monkeypatch.setattr(httpx, "get", refuse)
    models = ClaudeCodeBackend().list_models()
    assert models == ["default", "opus", "sonnet", "haiku",
                      "claude-opus-5", "claude-sonnet-5", "claude-haiku-4-5"]
    assert any("models list failed (HTTP 401)" in r.message for r in caplog.records)


async def test_claude_code_plain_generation_disables_tools_and_mcp(cli):
    cli.script(_claude_json())
    out = await ClaudeCodeBackend().generate(request(model="haiku", effort="low"))

    assert out.text == "hello"
    argv = cli.argv
    # No tools: the whole point of the plain-generation path.
    assert argv[argv.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in argv
    assert argv[argv.index("--system-prompt") + 1] == "SYS"
    assert argv[argv.index("--model") + 1] == "haiku"
    assert argv[argv.index("--effort") + 1] == "low"
    assert argv[-1] == "USR", "the prompt must be the final positional argument"
    # A coding CLI must never inherit the project checkout as its cwd.
    assert cli.calls[-1]["cwd"] == str(process.neutral_cwd())


async def test_claude_code_default_model_alias_is_not_passed_through(cli):
    cli.script(_claude_json())
    await ClaudeCodeBackend().generate(request(model="default"))
    assert "--model" not in cli.argv


async def test_claude_code_grants_read_only_for_images(cli):
    cli.script(_claude_json())
    await ClaudeCodeBackend().generate(request(images=[ImageInput(media_type="image/png", data_b64=PIXEL)]))

    argv = cli.argv
    assert argv[argv.index("--allowed-tools") + 1] == "Read"
    assert "--tools" not in argv, "an empty tool list would revoke the Read grant"
    # --allowed-tools is variadic: a flag has to follow it, never the prompt.
    assert argv[argv.index("--allowed-tools") + 2].startswith("--")
    assert "ATTACHED IMAGE FILES" in argv[-1]


async def test_claude_code_oversized_prompt_goes_on_stdin(cli):
    cli.script(_claude_json())
    big = "x" * (process.MAX_ARGV_PROMPT_BYTES + 1)
    await ClaudeCodeBackend().generate(request(user=big))

    assert cli.calls[-1]["stdin"] == big
    assert big not in cli.argv, "an oversized prompt on argv fails execve with E2BIG"


async def test_claude_code_raises_output_cap_only_when_worth_raising(cli):
    cli.script(_claude_json())
    await ClaudeCodeBackend().generate(request(max_tokens=64_000))
    assert cli.calls[-1]["env"]["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "64000"

    cli.script(_claude_json())
    await ClaudeCodeBackend().generate(request(max_tokens=8_000))
    assert "CLAUDE_CODE_MAX_OUTPUT_TOKENS" not in cli.calls[-1]["env"]


async def test_claude_code_reports_usage_as_api_equivalent_not_dollars(cli):
    cli.script(
        _claude_json(
            usage={"input_tokens": 184, "output_tokens": 31, "cache_read_input_tokens": 12},
            total_cost_usd=0.0023,
            duration_ms=1500,
        )
    )
    out = await ClaudeCodeBackend().generate(request())

    assert out.usage.input_tokens == 184
    assert out.usage.cache_read_tokens == 12
    # Under a subscription the CLI's figure is not what anyone is billed, and
    # summing it with a real dollar figure would be meaningless.
    assert out.usage.cost_unit == base.COST_USD_API_EQUIVALENT


async def test_claude_code_truncation_never_reaches_the_parser(cli):
    cli.script(
        json.dumps(
            {"is_error": False, "result": '{"partial": ', "stop_reason": "max_tokens",
             "usage": {"output_tokens": 8192}}
        )
    )
    with pytest.raises(OutputTruncatedError, match="output limit"):
        await ClaudeCodeBackend().generate(request())


async def test_claude_code_usage_limit_is_a_quota_error(cli):
    cli.script(json.dumps({"is_error": True, "result": "You've reached your usage limit."}))
    with pytest.raises(BackendQuotaError):
        await ClaudeCodeBackend().generate(request())


async def test_claude_code_session_limit_is_a_quota_error(cli):
    """The subscription wording ("session limit") differs from the API wording
    ("usage limit"), and it is the one that arrives without a JSON error field
    on the is_error path. Missing it made a quota hit look terminal instead of
    moving to the next configured backend."""
    cli.script(
        json.dumps({"is_error": True, "result": "You've hit your session limit · resets 2:50pm"})
    )
    with pytest.raises(BackendQuotaError):
        await ClaudeCodeBackend().generate(request())


_EXPIRED = "Failed to authenticate: OAuth session expired and could not be refreshed"


def _claude_failed_stream(result_text, **assistant_extra):
    """stream-json as the CLI writes it when the API refuses the call: an
    assistant event carrying the error, then the usual final `result` event.
    Shapes trimmed from a live capture of `claude -p` with a lapsed login."""
    assistant = {
        "type": "assistant",
        "message": {"model": "<synthetic>", "role": "assistant",
                    "content": [{"type": "text", "text": result_text}]},
        **assistant_extra,
    }
    final = {"type": "result", "subtype": "success", "is_error": True,
             "terminal_reason": "api_error", "api_error_status": None,
             "result": result_text, "usage": {"input_tokens": 0, "output_tokens": 0}}
    return json.dumps(assistant) + "\n" + json.dumps(final) + "\n"


async def test_claude_code_an_expired_login_says_how_to_sign_in_instead_of_dumping_events(cli):
    """The CLI exits 1 here, and the exit path used to report whichever event
    had an `error` key - a 2 KB assistant message the user had to read to
    learn their login had lapsed. The run report must name the cause and the
    one command that fixes it."""
    cli.script(
        _claude_failed_stream(_EXPIRED, error="authentication_failed",
                              api_error_params={"login_expired": True}),
        exit_code=1,
    )
    with pytest.raises(BackendUnavailableError) as raised:
        await ClaudeCodeBackend().generate(request(on_chunk=lambda chunk: None))
    message = str(raised.value)
    assert "OAuth session expired" in message
    assert "claude auth login" in message
    assert '"type"' not in message


async def test_claude_code_no_login_at_all_is_missing_credentials(cli):
    """Plain JSON output, the CLI's exact wording when it has never been
    signed in. Treated as a generic failure it read as a pipeline fault."""
    cli.script(
        json.dumps({"type": "result", "is_error": True,
                    "result": "Not logged in · Please run /login"}),
        exit_code=1,
    )
    with pytest.raises(BackendUnavailableError, match="claude auth login"):
        await ClaudeCodeBackend().generate(request())


async def test_claude_code_a_failed_exit_still_reads_the_clis_own_verdict(cli):
    """A quota hit also exits 1. Its reason is the result event, not stderr -
    which holds whatever the CLI warned about on the way (here the stdin
    notice it prints when nothing is piped) and would have been reported
    instead."""
    cli.script(
        _claude_failed_stream("You've hit your session limit · resets 2:50pm"),
        exit_code=1,
        stderr="Warning: no stdin data received in 3s, proceeding without it.",
    )
    with pytest.raises(BackendQuotaError) as raised:
        await ClaudeCodeBackend().generate(request())
    assert "session limit" in str(raised.value)
    assert "stdin" not in str(raised.value)


async def test_claude_code_never_hands_the_shared_anthropic_key_to_the_cli(cli, monkeypatch):
    """The key exists in this process for litellm's `anthropic/…` ids and the
    model listing; the CLI treats it as an auth source that takes precedence
    over the stored login and refuses to run - the failure that broke a whole
    extraction stage. Demonstrated live before the fix."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-invalid-but-present")
    cli.script(json.dumps({"is_error": False, "result": "ok"}))
    await ClaudeCodeBackend().generate(request())
    assert cli.calls[-1]["without"] == ("ANTHROPIC_API_KEY",)


# ---------------------------------------------------------------------------
# opencode-cli
# ---------------------------------------------------------------------------


def _oc(*events):
    return "\n".join(json.dumps(e) for e in events)


TEXT_EVENT = {"type": "text", "part": {"text": "hello"}}


async def test_opencode_message_precedes_the_file_flag(cli):
    cli.script(_oc(TEXT_EVENT))
    await OpenCodeBackend().generate(
        request(images=[ImageInput(media_type="image/png", data_b64=PIXEL)])
    )

    argv = cli.argv
    # -f is a greedy array flag: a positional after it is eaten as a filename.
    assert argv.index("-f") > argv.index("SYSTEM:\nSYS\n\nUSER:\nUSR")
    assert argv[argv.index("--agent") + 1] == "sourcework-answer"
    assert argv[argv.index("--dir") + 1] == str(process.neutral_cwd())


async def test_opencode_raises_the_output_ceiling(cli):
    cli.script(_oc(TEXT_EVENT))
    await OpenCodeBackend().generate(request())
    env = cli.calls[-1]["env"]
    assert int(env["OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"]) >= 1_000_000
    assert env["OPENCODE_DISABLE_AUTOUPDATE"] == "true"


async def test_opencode_retries_once_on_provider_side_model_demotion(cli):
    cli.script(_oc({"type": "error", "error": {"data": {"message": "model not supported"}}}), exit_code=1)
    cli.script(_oc(TEXT_EVENT))

    out = await OpenCodeBackend().generate(request(model="opencode/big", effort="high"))

    assert out.text == "hello"
    assert len(cli.calls) == 2
    retry = cli.calls[1]["argv"]
    assert "-m" not in retry and "--variant" not in retry
    assert cli.calls[1]["stdin"] == cli.calls[0]["stdin"], "the retry must carry the message the same way"


async def test_opencode_prefers_a_standalone_json_final_block_over_narration():
    parsed = parse_events(
        _oc(
            {"type": "text", "part": {"text": "Let me think about this."}},
            {"type": "text", "part": {"text": '{"answer": 42}'}},
        )
    )
    # Concatenating would hand the JSON parser "...this.{"answer": 42}".
    assert parsed.text == '{"answer": 42}'


def test_opencode_keeps_every_part_when_the_answer_is_prose():
    parsed = parse_events(
        _oc({"type": "text", "part": {"text": "First half."}}, {"type": "text", "part": {"text": "Second half."}})
    )
    assert parsed.text == "First half.\nSecond half."


def test_opencode_sums_usage_across_steps():
    parsed = parse_events(
        _oc(
            {"type": "step_finish", "part": {"cost": 0.001, "tokens": {"input": 100, "output": 10, "cache": {"read": 5}}}},
            {"type": "step_finish", "part": {"cost": 0.002, "tokens": {"input": 200, "output": 20, "cache": {"read": 7}}}},
        )
    )
    assert parsed.usage.input_tokens == 300
    assert parsed.usage.output_tokens == 30
    assert parsed.usage.cache_read_tokens == 12
    assert parsed.usage.cost == pytest.approx(0.003)
    assert parsed.usage.cost_unit == base.COST_USD


def test_opencode_survives_non_json_noise_between_events():
    parsed = parse_events("warning: something\n" + _oc(TEXT_EVENT) + "\nnot json at all")
    assert parsed.text == "hello"


async def test_opencode_empty_stream_is_an_empty_response_error(cli):
    cli.script("")
    with pytest.raises(EmptyBackendResponseError):
        await OpenCodeBackend().generate(request())


def test_opencode_verbose_output_yields_names_beside_ids():
    """The id is what the CLI is invoked with; the name is what a person
    searches for. `opencode models --verbose` carries both, and without the
    name "DeepSeek V4.1 Flash" is unreachable behind
    `opencode-go/deepseek-flash`."""
    ids, names = _parse_verbose_models(
        "opencode-go/deepseek-flash\n"
        "{\n"
        '  "id": "deepseek-flash",\n'
        '  "providerID": "opencode-go",\n'
        '  "name": "DeepSeek V4.1 Flash",\n'
        '  "cost": {"input": 0.15, "output": 0.6}\n'
        "}\n"
        "opencode/x\n"
        "{\n"
        '  "id": "x",\n'
        '  "name": ""\n'
        "}\n"
    )
    assert ids == ["opencode-go/deepseek-flash", "opencode/x"]
    assert names == {"opencode-go/deepseek-flash": "DeepSeek V4.1 Flash"}


@pytest.fixture
def opencode_models(monkeypatch):
    """A scripted `opencode` binary for model listing.

    Records each argv and answers it with ``respond(argv) -> (exit, stdout,
    stderr)``. Also forgets what earlier tests taught the module about the
    binary's flags - that knowledge is process-wide by design.
    """
    import sourcework.backends.opencode as oc

    harness = SimpleNamespace(calls=[], respond=lambda argv: (0, "", ""))

    def fake_run(argv, **kwargs):  # noqa: ANN001, ANN202
        harness.calls.append(list(argv))
        code, out, err = harness.respond(list(argv))
        return SimpleNamespace(returncode=code, stdout=out, stderr=err)

    monkeypatch.setattr(oc.process, "which", lambda name: "/usr/bin/opencode")
    monkeypatch.setattr(oc.subprocess, "run", fake_run)
    monkeypatch.setattr(oc, "_facts", oc._CliFacts())
    harness.oc = oc
    return harness


_VERBOSE_LISTING = "opencode-go/deepseek-flash\n" '{\n  "name": "DeepSeek V4.1 Flash"\n}\n'

_V2_LISTING = "lmstudio/openai/gpt-oss-20b\nopencode-go/deepseek-flash\n"

_V2_API_MODELS = json.dumps(
    {
        "location": {"directory": "/home/someone"},
        "data": [
            {"id": "deepseek-flash", "modelID": "deepseek-flash",
             "providerID": "opencode-go", "name": "DeepSeek V4.1 Flash"},
            {"id": "openai/gpt-oss-20b", "modelID": "openai/gpt-oss-20b",
             "providerID": "lmstudio", "name": "GPT OSS 20B"},
        ],
    }
)


def _opencode_v2(*, api_works: bool = True):
    """OpenCode v2.2.4 as captured: `models` takes no flags and refuses the
    whole command over either removed one; names live behind `api model.list`."""

    def respond(argv):  # noqa: ANN001, ANN202
        if argv[1] == "models":
            removed = [flag for flag in argv[2:] if flag in ("--verbose", "--refresh")]
            if removed:
                lines = [f"  Unrecognized flag: {flag} in command opencode models"
                         for flag in removed]
                return 1, "", "\n".join(["ERRORS" if len(removed) > 1 else "ERROR", *lines])
            return 0, _V2_LISTING, ""
        if argv[1:] == ["api", "model.list"] and api_works:
            return 0, _V2_API_MODELS, ""
        return 1, "", "UnknownError: An error occurred in Effect.tryPromise"

    return respond


def test_opencode_ids_and_names_share_one_subprocess(opencode_models):
    """`probe` asks for both; running `opencode models` twice would double the
    slowest part of opening the settings page."""
    opencode_models.respond = lambda argv: (0, _VERBOSE_LISTING, "")

    backend = opencode_models.oc.OpenCodeBackend()
    assert backend.list_models() == ["opencode-go/deepseek-flash"]
    assert backend.model_names() == {"opencode-go/deepseek-flash": "DeepSeek V4.1 Flash"}
    assert opencode_models.calls == [["opencode", "models", "--verbose"]]


def test_opencode_refresh_updates_the_cli_cache_once(opencode_models):
    """`?refresh=1` must reach OpenCode's own models.dev cache - otherwise a
    just-released model stays invisible - and the ids/names pair must not run
    the (slow) refresh twice."""
    opencode_models.respond = lambda argv: (0, _VERBOSE_LISTING, "")

    backend = opencode_models.oc.OpenCodeBackend()
    backend.list_models(refresh=True)
    backend.model_names(refresh=True)
    assert opencode_models.calls == [["opencode", "models", "--verbose", "--refresh"]]


def test_opencode_v2_still_lists_models_after_verbose_and_refresh_were_removed(
    opencode_models,
):
    """OpenCode v2.2.4 refuses `opencode models` outright over `--verbose` or
    `--refresh`. Sending them anyway, retry included, emptied the model picker
    for everyone on opencode-cli; the names must come back from the API too."""
    opencode_models.respond = _opencode_v2()

    backend = opencode_models.oc.OpenCodeBackend()
    assert backend.list_models(refresh=True) == [
        "lmstudio/openai/gpt-oss-20b",
        "opencode-go/deepseek-flash",
    ]
    assert backend.model_names(refresh=True) == {
        "lmstudio/openai/gpt-oss-20b": "GPT OSS 20B",
        "opencode-go/deepseek-flash": "DeepSeek V4.1 Flash",
    }
    assert opencode_models.calls == [
        ["opencode", "models", "--verbose", "--refresh"],
        ["opencode", "models"],
        ["opencode", "api", "model.list"],
    ]


def test_opencode_does_not_resend_a_flag_the_cli_refused(opencode_models):
    """`probe` builds a fresh backend per settings refresh. Relearning per
    instance would pay a failing subprocess - and log its complaint - on every
    page load, which is the log noise this was found by."""
    opencode_models.respond = _opencode_v2()

    opencode_models.oc.OpenCodeBackend().list_models()
    opencode_models.calls.clear()
    opencode_models.oc.OpenCodeBackend().list_models()
    assert opencode_models.calls == [["opencode", "models"], ["opencode", "api", "model.list"]]


def test_opencode_says_once_that_it_cannot_refresh_any_more(opencode_models, caplog):
    """A refresh the CLI can no longer do must be reported rather than dropped
    in silence - and once, not on every settings page load."""
    opencode_models.respond = _opencode_v2()

    with caplog.at_level("INFO", logger="sourcework.backends.opencode"):
        for _ in range(3):
            opencode_models.oc.OpenCodeBackend().list_models(refresh=True)
    lost = [r for r in caplog.records
            if r.levelname == "WARNING" and "--refresh" in r.getMessage()]
    assert len(lost) == 1
    # The flag's refusal itself is handled, not a failure to warn about.
    assert not any("exited" in r.getMessage() for r in caplog.records)


def test_opencode_says_once_when_display_names_are_lost(opencode_models, caplog):
    """With no `--verbose` and no working API, the picker can only offer bare
    ids. That must be said - once - and must not cost the ids themselves."""
    opencode_models.respond = _opencode_v2(api_works=False)

    with caplog.at_level("WARNING", logger="sourcework.backends.opencode"):
        for _ in range(3):
            backend = opencode_models.oc.OpenCodeBackend()
            assert backend.list_models() == [
                "lmstudio/openai/gpt-oss-20b",
                "opencode-go/deepseek-flash",
            ]
            assert backend.model_names() == {}
    lost = [r for r in caplog.records if "display names" in r.getMessage()]
    assert len(lost) == 1


def test_opencode_relearns_its_flags_when_the_binary_changes(opencode_models, monkeypatch):
    """What one binary refused says nothing about its replacement: a downgrade
    back to a CLI with `--verbose` must get its names back without a restart."""
    opencode_models.respond = _opencode_v2()
    opencode_models.oc.OpenCodeBackend().list_models()

    monkeypatch.setattr(opencode_models.oc.process, "which", lambda name: "/opt/opencode")
    opencode_models.respond = lambda argv: (0, _VERBOSE_LISTING, "")
    opencode_models.calls.clear()
    backend = opencode_models.oc.OpenCodeBackend()
    assert backend.model_names() == {"opencode-go/deepseek-flash": "DeepSeek V4.1 Flash"}
    assert opencode_models.calls == [["opencode", "models", "--verbose"]]


def test_opencode_falls_back_to_the_plain_listing_when_verbose_fails_unnamed(opencode_models):
    """An older CLI that rejects `--verbose` in words other than v2's must
    still list its models, refresh included, as it did before."""

    def respond(argv):  # noqa: ANN001, ANN202
        if "--verbose" in argv:
            return 1, "", "error: unknown option"
        if argv[1] == "models":
            return 0, "opencode/x\n", ""
        return 1, "", "no such command: api"

    opencode_models.respond = respond
    assert opencode_models.oc.OpenCodeBackend().list_models(refresh=True) == ["opencode/x"]
    assert opencode_models.calls[:2] == [
        ["opencode", "models", "--verbose", "--refresh"],
        ["opencode", "models", "--refresh"],
    ]


def test_opencode_lists_ids_whose_model_part_has_a_slash():
    """A provider fronting other vendors' models lists
    `lmstudio/openai/gpt-oss-20b`. A one-slash pattern dropped every such
    model from the picker without a word."""
    from sourcework.backends.opencode import _parse_plain_models

    assert _parse_plain_models("lmstudio/openai/gpt-oss-20b\nanthropic/claude-opus-5-5\n") == [
        "lmstudio/openai/gpt-oss-20b",
        "anthropic/claude-opus-5-5",
    ]


def test_opencode_names_follow_the_listed_id_not_the_base_model():
    """`modelID` drops variant suffixes, so `gpt-6.2-astra-fast` and
    `gpt-6.2-astra` share one. Keyed on it, one model's name lands on the
    other and the fast variant shows up unnamed."""
    from sourcework.backends.opencode import _parse_api_models

    names = _parse_api_models(json.dumps({"data": [
        {"id": "gpt-6.2-astra-fast", "modelID": "gpt-6.2-astra",
         "providerID": "openai", "name": "GPT-6.2 Astra Fast"},
        {"id": "gpt-6.2-astra", "modelID": "gpt-6.2-astra",
         "providerID": "openai", "name": "GPT-6.2 Astra"},
    ]}))
    assert names == {
        "openai/gpt-6.2-astra-fast": "GPT-6.2 Astra Fast",
        "openai/gpt-6.2-astra": "GPT-6.2 Astra",
    }


# ---------------------------------------------------------------------------
# copilot-cli
# ---------------------------------------------------------------------------


async def test_copilot_disables_tools_but_not_when_attaching_images(cli):
    cli.script(json.dumps({"type": "assistant.message", "data": {"content": "hi"}}))
    await CopilotBackend().generate(request())
    assert "--available-tools=" in cli.argv

    cli.script(json.dumps({"type": "assistant.message", "data": {"content": "hi"}}))
    await CopilotBackend().generate(
        request(images=[ImageInput(media_type="image/png", data_b64=PIXEL)])
    )
    assert "--available-tools=" not in cli.argv
    assert "--attachment" in cli.argv


async def test_copilot_honours_a_dedicated_home(cli):
    cli.script(json.dumps({"type": "assistant.message", "data": {"content": "hi"}}))
    await CopilotBackend(home="/tmp/sourcework-copilot").generate(request())
    assert cli.calls[-1]["env"]["COPILOT_HOME"] == "/tmp/sourcework-copilot"


async def test_copilot_profile_maps_to_a_profile_home(cli, monkeypatch):
    cli.script(json.dumps({"type": "assistant.message", "data": {"content": "hi"}}))
    monkeypatch.setenv("COPILOT_HOME_ARESTADAV", "/tmp/copilot-aresta")
    monkeypatch.setenv("COPILOT_GH_HOST_ARESTADAV", "github.example.com")
    await CopilotBackend(profile="ArestaDav").generate(request())
    assert cli.calls[-1]["env"]["COPILOT_HOME"] == "/tmp/copilot-aresta"
    assert cli.calls[-1]["env"]["COPILOT_GH_HOST"] == "github.example.com"


async def test_copilot_profile_falls_back_to_the_conventional_home(cli):
    cli.script(json.dumps({"type": "assistant.message", "data": {"content": "hi"}}))
    await CopilotBackend(profile="ArestaDav").generate(request())
    assert cli.calls[-1]["env"]["COPILOT_HOME"] == str(Path.home() / ".copilot-ArestaDav")


async def test_copilot_home_override_wins_over_profile_mapping(cli, monkeypatch):
    cli.script(json.dumps({"type": "assistant.message", "data": {"content": "hi"}}))
    monkeypatch.setenv("COPILOT_HOME_ARESTADAV", "/tmp/copilot-aresta")
    await CopilotBackend(profile="ArestaDav", home="/tmp/sourcework-copilot").generate(request())
    assert cli.calls[-1]["env"]["COPILOT_HOME"] == "/tmp/sourcework-copilot"


async def test_copilot_refuses_a_prompt_it_cannot_physically_send(cli):
    # -p takes the prompt inline and the CLI does not read stdin, so this is a
    # real limit, not a policy - failing loudly lets the chain route around it.
    with pytest.raises(base.BackendError, match="cannot send"):
        await CopilotBackend().generate(request(user="x" * (process.MAX_ARGV_PROMPT_BYTES + 1)))
    assert not cli.calls


def test_copilot_complete_message_wins_over_deltas():
    text, _ = copilot_events(
        "\n".join(
            json.dumps(e)
            for e in (
                {"type": "assistant.message_delta", "data": {"deltaContent": "he"}},
                {"type": "assistant.message_delta", "data": {"deltaContent": "llo"}},
                {"type": "assistant.message", "data": {"content": "hello"}},
            )
        )
    )
    assert text == "hello"


def test_copilot_falls_back_to_deltas_when_the_stream_was_cut():
    text, _ = copilot_events(
        json.dumps({"type": "assistant.message_delta", "data": {"deltaContent": "par"}})
    )
    assert text == "par"


def test_copilot_converts_session_credits_at_the_published_rate():
    _, usage = copilot_events(
        json.dumps({"type": "session.usage_checkpoint", "data": {"totalNanoAiu": 1_600_000_000}})
    )
    assert usage.credits == pytest.approx(1.6)
    assert usage.cost == pytest.approx(0.016)
    # Never plain USD: the conversion is ours, not the provider's.
    assert usage.cost_unit == base.COST_USD_FROM_CREDITS


# ---------------------------------------------------------------------------
# codex-cli
#
# Event shapes here are copied from a real `codex exec --json` run against
# codex-cli 0.147.0, not invented.
# ---------------------------------------------------------------------------


def _codex(*events):
    return "\n".join(json.dumps(e) for e in events)


CODEX_ANSWER = {"type": "item.completed",
                "item": {"id": "item_0", "type": "agent_message", "text": "hello"}}
CODEX_USAGE = {"type": "turn.completed",
               "usage": {"input_tokens": 12852, "cached_input_tokens": 9984,
                         "cache_write_input_tokens": 0, "output_tokens": 5,
                         "reasoning_output_tokens": 0}}


async def test_codex_always_skips_the_git_repo_check(cli):
    """Without it every call fails "Not inside a trusted directory", because
    the neutral cwd is a temp directory rather than a repository. A developer
    testing the command by hand inside a checkout never sees it."""
    cli.script(_codex(CODEX_ANSWER))
    await CodexBackend().generate(request())

    argv = cli.argv
    assert "--skip-git-repo-check" in argv
    assert argv[argv.index("-C") + 1] == str(process.neutral_cwd())
    assert cli.calls[-1]["cwd"] == str(process.neutral_cwd())


async def test_codex_prompt_precedes_the_image_flags(cli):
    """`-i` is variadic (`<FILE>...`), so a positional after it is read as
    another image path - the same trap as opencode's `-f`."""
    cli.script(_codex(CODEX_ANSWER))
    await CodexBackend().generate(
        request(images=[ImageInput(media_type="image/png", data_b64=PIXEL)])
    )

    argv = cli.argv
    assert argv.index("-i") > argv.index("SYSTEM:\nSYS\n\nUSER:\nUSR")


async def test_codex_keeps_the_image_tool_only_when_there_are_images(cli):
    """The tool that reads the picture is the one a vision call cannot lose -
    the same trade claude-code makes by granting Read."""
    cli.script(_codex(CODEX_ANSWER))
    await CodexBackend().generate(request())
    assert "view_image" in cli.argv, "disabled when nothing needs it"

    cli.script(_codex(CODEX_ANSWER))
    await CodexBackend().generate(
        request(images=[ImageInput(media_type="image/png", data_b64=PIXEL)])
    )
    assert "view_image" not in cli.argv, "must stay enabled to read the image"
    assert "shell_tool" in cli.argv, "...but the shell stays off either way"


async def test_codex_runs_read_only_and_ignores_the_developers_setup(cli):
    cli.script(_codex(CODEX_ANSWER))
    await CodexBackend().generate(request())

    argv = cli.argv
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    for flag in ("--ephemeral", "--ignore-user-config", "--ignore-rules"):
        assert flag in argv


async def test_codex_oversized_prompt_is_read_from_stdin_via_a_bare_dash(cli):
    """A positional prompt alongside piped stdin is *appended* as a <stdin>
    block rather than replaced, so the positional has to become `-`."""
    cli.script(_codex(CODEX_ANSWER))
    big = "x" * (process.MAX_ARGV_PROMPT_BYTES + 1)
    await CodexBackend().generate(request(user=big))

    assert "-" in cli.argv
    assert cli.calls[-1]["stdin"].endswith(big)
    assert big not in cli.argv


@pytest.mark.parametrize(("asked", "sent"), [
    ("low", "low"), ("medium", "high"), ("high", "high"),
    ("xhigh", "xhigh"), ("max", "xhigh"),
])
async def test_codex_maps_the_effort_vocabulary_onto_the_three_it_takes(cli, asked, sent):
    cli.script(_codex(CODEX_ANSWER))
    await CodexBackend().generate(request(effort=asked))
    assert f"model_reasoning_effort={sent}" in cli.argv


@pytest.mark.parametrize("junk", ["banana", "", "  "])
async def test_codex_drops_an_effort_it_cannot_map(cli, junk):
    """Effort travels as `-c model_reasoning_effort=…`, a config override,
    where an unrecognised value is a hard startup error that kills the call -
    unlike a flag value, which fails validation legibly."""
    cli.script(_codex(CODEX_ANSWER))
    await CodexBackend().generate(request(effort=junk))
    assert not any(a.startswith("model_reasoning_effort") for a in cli.argv)


async def test_codex_honours_a_dedicated_home(cli):
    cli.script(_codex(CODEX_ANSWER))
    await CodexBackend(home="/tmp/codex-sourcework").generate(request())
    assert cli.calls[-1]["env"]["CODEX_HOME"] == "/tmp/codex-sourcework"


async def test_codex_never_asks_for_a_strict_output_schema(cli):
    """--output-schema requires OpenAI strict mode (additionalProperties false,
    every property required), which this project's Pydantic schemas do not
    satisfy - the same reason the litellm backend omits `strict`."""
    cli.script(_codex(CODEX_ANSWER))
    await CodexBackend().generate(
        request(json_schema={"type": "object", "properties": {"a": {"type": "string"}}})
    )
    assert "--output-schema" not in cli.argv


def test_codex_sums_usage_across_turns_and_reports_no_cost():
    text, usage, error = codex_events(_codex(CODEX_ANSWER, CODEX_USAGE, CODEX_USAGE))

    assert text == "hello"
    assert error is None
    assert usage.input_tokens == 2 * 12852
    assert usage.cache_read_tokens == 2 * 9984
    # Codex reports tokens and no money; deriving dollars would invent the
    # number the cost units exist to prevent.
    assert usage.cost is None and usage.cost_unit is None


def test_codex_prefers_a_standalone_json_final_message_over_narration():
    narration = {"type": "item.completed",
                 "item": {"id": "a", "type": "agent_message", "text": "Let me think..."}}
    answer = {"type": "item.completed",
              "item": {"id": "b", "type": "agent_message", "text": '{"value": 1}'}}
    text, _, _ = codex_events(_codex(narration, answer))
    assert text == '{"value": 1}'


def test_codex_keeps_every_message_when_the_answer_is_prose():
    first = {"type": "item.completed", "item": {"id": "a", "type": "agent_message", "text": "one"}}
    second = {"type": "item.completed", "item": {"id": "b", "type": "agent_message", "text": "two"}}
    text, _, _ = codex_events(_codex(first, second))
    assert text == "one\ntwo", "joined, never concatenated mid-sentence"


async def test_codex_streams_without_asking_for_anything_extra(cli):
    """--json is unconditional because it is how the answer is parsed at all,
    so watching a run costs no flag change - unique among the CLI backends."""
    cli.script(_codex(CODEX_ANSWER))
    await CodexBackend().generate(request())
    silent = list(cli.argv)

    chunks, sink = _sink()
    cli.script(_codex(CODEX_ANSWER))
    await CodexBackend().generate(request(on_chunk=sink))

    assert cli.argv == silent
    assert [(c.kind, c.text) for c in chunks] == [("text", "hello")]


async def test_codex_does_not_show_the_answer_twice(cli):
    """A build emitting deltas *and* a completed event for the same item would
    otherwise print the whole answer a second time."""
    delta = {"type": "item.updated",
             "item": {"id": "item_0", "type": "agent_message", "text": "hel"}}
    chunks, sink = _sink()
    cli.script(_codex(delta, CODEX_ANSWER))
    await CodexBackend().generate(request(on_chunk=sink))

    assert [c.text for c in chunks] == ["hel"]


async def test_codex_empty_stream_is_an_empty_response_error(cli):
    cli.script(_codex(CODEX_USAGE))
    with pytest.raises(EmptyBackendResponseError):
        await CodexBackend().generate(request())


async def test_codex_reports_usage_billed_before_a_failure(cli):
    cli.script(_codex(CODEX_USAGE), exit_code=1, stderr="usage limit reached")
    with pytest.raises(BackendQuotaError) as caught:
        await CodexBackend().generate(request())
    assert caught.value.usage.input_tokens == 12852


# ---------------------------------------------------------------------------
# agy-cli
#
# Shapes copied from a real `agy --print --output-format json` run against
# agy 1.1.12.
# ---------------------------------------------------------------------------

AGY_RESULT = {
    "conversation_id": "abc", "status": "SUCCESS", "response": "hello\n",
    "duration_seconds": 2.18, "num_turns": 1,
    "usage": {"input_tokens": 17744, "output_tokens": 26, "thinking_tokens": 22,
              "cache_read_tokens": 0, "total_tokens": 17770},
}


async def test_agy_never_lets_a_document_look_like_a_slash_command(cli):
    """Print mode expands slash commands and skills from the prompt text, and
    these prompts are documents - a transcript line starting "/" is content."""
    cli.script(json.dumps(AGY_RESULT))
    await AgyBackend().generate(request())
    assert "--disable-slash-commands" in cli.argv
    assert "--dangerously-skip-permissions" not in cli.argv


async def test_agy_is_told_our_timeout_not_its_own(cli):
    """agy's --print-timeout defaults to five minutes, which would cut a long
    analyst call off before this project's timeout ever applied. The shortest
    clock wins and it must not be theirs."""
    cli.script(json.dumps(AGY_RESULT))
    await AgyBackend().generate(request(timeout_s=600.0))
    assert cli.argv[cli.argv.index("--print-timeout") + 1] == "600s"


async def test_agy_sends_the_schema_it_can_actually_enforce(cli):
    """The only CLI backend that honours request.json_schema rather than only
    describing it in the prompt."""
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    cli.script(json.dumps({**AGY_RESULT, "structured_output": {"a": "x"}}))
    result = await AgyBackend().generate(request(json_schema=schema))

    assert json.loads(cli.argv[cli.argv.index("--json-schema") + 1]) == schema
    # The conforming value is the answer; `response` keeps the prose.
    assert json.loads(result.text) == {"a": "x"}


async def test_agy_asks_for_no_schema_when_none_was_given(cli):
    cli.script(json.dumps(AGY_RESULT))
    await AgyBackend().generate(request())
    assert "--json-schema" not in cli.argv


@pytest.mark.parametrize(("asked", "sent"), [
    ("low", "low"), ("medium", "medium"), ("high", "high"),
    ("xhigh", "high"), ("max", "high"),
])
async def test_agy_collapses_the_top_of_the_effort_vocabulary(cli, asked, sent):
    """agy takes three rungs; this project's vocabulary has five. Only reachable
    with no model configured - see below for why."""
    cli.script(json.dumps(AGY_RESULT))
    await AgyBackend().generate(request(model=None, effort=asked))
    assert cli.argv[cli.argv.index("--effort") + 1] == sent


@pytest.mark.parametrize("model", ["gemini-3.6-flash-low", "claude-sonnet-4-6"])
async def test_agy_never_sends_effort_alongside_a_model(cli, model):
    """Rejected by the CLI, not merged. Two messages for one rule, measured
    against agy 1.1.12:

        --model gemini-3.6-flash-low --effort high
            -> "--model gemini-3.6-flash-low conflicts with --effort=high"
        --model claude-sonnet-4-6 --effort low
            -> "--effort is not supported for model claude-sonnet-4-6"

    This code sent the flag for exactly the ids that reject it hardest - the
    untiered Claude pair - so a critic from another family, the one thing agy is
    uniquely good for, failed on every call.
    """
    cli.script(json.dumps(AGY_RESULT))
    await AgyBackend().generate(request(model=model, effort="high"))

    assert "--effort" not in cli.argv
    assert cli.argv[cli.argv.index("--model") + 1] == model


async def test_agy_oversized_prompt_goes_on_stdin_with_no_print_flag(cli):
    """agy reads a piped stdin as the prompt, so passing --print as well would
    send the whole thing twice."""
    cli.script(json.dumps(AGY_RESULT))
    big = "x" * (process.MAX_ARGV_PROMPT_BYTES + 1)
    await AgyBackend().generate(request(user=big))

    assert "--print" not in cli.argv
    assert cli.calls[-1]["stdin"].endswith(big)
    assert big not in cli.argv


def test_agy_reads_tokens_and_reports_no_cost():
    text, usage, error = agy_output(json.dumps(AGY_RESULT))

    assert text == "hello\n"
    assert error is None
    assert usage.input_tokens == 17744
    assert usage.reasoning_tokens == 22, "agy calls them thinking_tokens"
    assert usage.cost is None and usage.cost_unit is None


def test_agy_finds_the_result_inside_a_stream():
    stream = "\n".join([
        json.dumps({"event": "init"}),
        json.dumps({"event": "step_update",
                    "step_update": {"step_type": "agent_response", "state": "ACTIVE",
                                    "text_delta": "hel"}}),
        json.dumps({"event": "result", "result": AGY_RESULT}),
    ])
    text, usage, _ = agy_output(stream)
    assert text == "hello\n"
    assert usage.input_tokens == 17744


def test_agy_a_non_success_status_is_an_error():
    failed = {**AGY_RESULT, "status": "FAILED", "error": "quota exceeded"}
    _, _, error = agy_output(json.dumps(failed))
    assert "quota" in error


async def test_agy_streams_deltas_only_when_someone_is_watching(cli):
    cli.script(json.dumps(AGY_RESULT))
    await AgyBackend().generate(request())
    assert cli.argv[cli.argv.index("--output-format") + 1] == "json"

    stream = "\n".join([
        json.dumps({"event": "step_update",
                    "step_update": {"step_type": "agent_response", "state": "ACTIVE",
                                    "text_delta": "hel"}}),
        json.dumps({"event": "result", "result": AGY_RESULT}),
    ])
    chunks, sink = _sink()
    cli.script(stream)
    await AgyBackend().generate(request(on_chunk=sink))

    assert cli.argv[cli.argv.index("--output-format") + 1] == "stream-json"
    assert [(c.kind, c.text) for c in chunks] == [("text", "hel")]


async def test_agy_cannot_carry_images_and_says_so():
    """Stated rather than fudged: resolve_chain drops it from an image call so
    the vision role fails over, instead of it answering about nothing."""
    assert AgyBackend().supports_vision is False

    cfg = LLMSettings(backend="agy-cli", failover_order=["codex-cli"])
    assert resolve_chain(cfg, needs_vision=True) == ["codex-cli"]
    assert resolve_chain(cfg) == ["agy-cli", "codex-cli"]


# ---------------------------------------------------------------------------
# Chain resolution
# ---------------------------------------------------------------------------


def test_chain_is_just_the_active_backend_without_failover():
    assert resolve_chain(LLMSettings(backend="claude-code")) == ["claude-code"]


def test_chain_appends_failover_targets_and_drops_duplicates():
    cfg = LLMSettings(backend="claude-code", failover_order=["claude-code", "opencode-cli", "nonsense"])
    assert resolve_chain(cfg) == ["claude-code", "opencode-cli"]


def test_chain_survives_underscored_backend_ids_from_the_environment():
    cfg = LLMSettings(backend="claude_code", failover_order=["opencode_cli"])
    assert resolve_chain(cfg) == ["claude-code", "opencode-cli"]


def test_failover_order_accepts_a_comma_separated_string():
    # .env files cannot write JSON lists comfortably.
    cfg = LLMSettings(failover_order="claude-code, opencode-cli")
    assert cfg.failover_order == ["claude-code", "opencode-cli"]


def test_a_model_id_never_travels_to_another_backend():
    cfg = LLMSettings(backend="litellm", default_model="anthropic/claude-sonnet-4-5")
    assert cfg.model_for("default") == "anthropic/claude-sonnet-4-5"
    # An OpenRouter-style id means nothing to the claude CLI; None means
    # "use your own default", which is the only safe answer.
    assert cfg.model_for("default", "claude-code") is None


def test_per_backend_models_fall_back_to_that_backend_default_role():
    cfg = LLMSettings(backend="claude-code", claude_code_models={"default": "haiku", "reasoning": "opus"})
    assert cfg.model_for("reasoning") == "opus"
    assert cfg.model_for("vision") == "haiku"


def test_cli_backends_get_the_longer_timeout():
    cfg = LLMSettings(timeout_s=180, cli_timeout_s=600)
    assert cfg.timeout_for("litellm") == 180
    assert cfg.timeout_for("llama-cpp") == 180
    assert cfg.timeout_for("opencode-cli") == 600


def test_build_passes_the_selected_copilot_profile_to_the_backend():
    from sourcework.backends import build

    backend = build("copilot-cli", LLMSettings(backend="copilot-cli", copilot_profile="ArestaDav"))
    assert isinstance(backend, CopilotBackend)
    assert backend.profile == "ArestaDav"


async def test_an_unavailable_backend_reports_its_own_detail(monkeypatch):
    import shutil

    from sourcework.llm import LLM, LLMError

    monkeypatch.setattr(shutil, "which", lambda command: None)
    with pytest.raises(LLMError, match="llama-server is not installed"):
        await LLM(cfg=LLMSettings(backend="llama-cpp")).text("SYS", "USR")


def test_llama_cpp_is_a_local_backend_with_its_own_endpoint_and_models(monkeypatch):
    """Picking llama.cpp must not reuse a hosted gateway's credentials or models."""
    import shutil

    from sourcework.backends import build

    monkeypatch.setattr(shutil, "which", lambda command: "/usr/bin/llama-server")
    cfg = LLMSettings(
        backend="llama-cpp",
        api_base="https://hosted-gateway.example/v1",
        llama_cpp_api_base="http://127.0.0.1:8081/v1",
        llama_cpp_models={"default": "openai/local"},
    )

    backend = build("llama-cpp", cfg)
    assert backend.id == "llama-cpp"
    assert backend.api_base == "http://127.0.0.1:8081/v1"
    assert backend.available()
    assert cfg.model_for("default") == "openai/local"


def test_llama_cpp_lists_local_ggufs_when_the_server_is_not_running(monkeypatch, tmp_path):
    """The Settings picker still works before llama-server has been launched."""
    import shutil

    import httpx

    from sourcework.backends import build

    model = tmp_path / "Qwen3.5-9B-Q4_K_M.gguf"
    model.write_bytes(b"gguf")
    (tmp_path / "mmproj-Qwen3.5-9B-BF16.gguf").write_bytes(b"projector")
    monkeypatch.setenv("SOURCEWORK_MODEL_DIRS", str(tmp_path))
    monkeypatch.setattr(shutil, "which", lambda command: "/usr/bin/llama-server")
    monkeypatch.setattr(httpx, "get", lambda *args, **kwargs: (_ for _ in ()).throw(
        httpx.ConnectError("server is down")
    ))

    cfg = LLMSettings(backend="llama-cpp", llama_cpp_api_base="http://127.0.0.1:8081/v1")
    assert build("llama-cpp", cfg).list_models() == ["openai/qwen3.5-9b"]


# ---------------------------------------------------------------------------
# Named hosted providers (azure / bedrock / vertex-ai / openai)
# ---------------------------------------------------------------------------


def test_the_named_hosted_providers_are_first_class_backends():
    """A backend id the settings page lists must build into the backend that
    answers for it, carrying its own provider kwargs - the credentials a run
    actually sends to LiteLLM, not the gateway's."""
    from sourcework.backends import build

    cfg = LLMSettings(
        backend="azure",
        azure_models={"default": "azure/gpt-5.4", "reasoning": "azure/gpt-5.4"},
        azure_api_base="https://sw.openai.azure.com/",
        azure_api_key="sk-az",
        azure_api_version="2024-06-01",
    )
    backend = build("azure", cfg)

    assert backend.id == "azure"
    assert backend.provider_kwargs["api_version"] == "2024-06-01"
    assert cfg.model_for("default") == "azure/gpt-5.4"
    # A deployment name is meaningless to a CLI; None means "its own default".
    assert cfg.model_for("default", "claude-code") is None


async def test_the_azure_provider_sends_its_own_credentials(litellm_api):
    from sourcework.backends.litellm_backend import AzureBackend

    await AzureBackend(
        api_base="https://sw.openai.azure.com/",
        api_key="sk-az",
        api_version="2024-06-01",
    ).generate(request(model="azure/gpt-5.4"))

    sent = litellm_api.calls[0]
    assert sent["model"] == "azure/gpt-5.4"
    assert sent["api_base"] == "https://sw.openai.azure.com/"
    assert sent["api_key"] == "sk-az"
    assert sent["api_version"] == "2024-06-01"


async def test_the_bedrock_provider_sends_the_aws_credentials(litellm_api):
    from sourcework.backends.litellm_backend import BedrockBackend

    await BedrockBackend(
        region_name="eu-west-1", access_key_id="AKIA", secret_access_key="s3cret",
        session_token="tok",
    ).generate(request(model="bedrock/anthropic.claude-haiku-5-v1"))

    sent = litellm_api.calls[0]
    assert sent["model"] == "bedrock/anthropic.claude-haiku-5-v1"
    assert sent["aws_region_name"] == "eu-west-1"
    assert sent["aws_access_key_id"] == "AKIA"
    assert sent["aws_secret_access_key"] == "s3cret"
    assert sent["aws_session_token"] == "tok"


def test_a_named_provider_is_available_only_with_its_credential(monkeypatch):
    """The settings page cannot offer a backend nobody is logged into.

    Each named provider gates "available" on its own credential - the key the
    run would actually bill - so a fresh tenant sees azure/bedrock/vertex-ai/
    openai light up only once the right field is set. Cheap and network-free,
    like every availability check.
    """
    from sourcework.backends import build

    for name in ("AZURE_API_KEY", "AWS_REGION_NAME", "AWS_ACCESS_KEY_ID",
                 "AWS_SECRET_ACCESS_KEY", "GCP_PROJECT_ID", "GCP_REGION_NAME",
                 "GOOGLE_CLOUD_PROJECT", "GCP_VERTEX_LOCATION", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    assert not build("azure", LLMSettings(backend="azure")).available()
    assert not build("bedrock", LLMSettings(backend="bedrock")).available()
    assert not build("vertex-ai", LLMSettings(backend="vertex-ai")).available()
    assert not build("openai", LLMSettings(backend="openai")).available()

    assert build("azure", LLMSettings(backend="azure", azure_api_key="sk")).available()
    assert build("bedrock", LLMSettings(
        backend="bedrock", aws_region_name="eu-west-1",
        aws_access_key_id="AKIA", aws_secret_access_key="secret"
    )).available()
    assert build("vertex-ai", LLMSettings(
        backend="vertex-ai", vertex_project="p", vertex_location="us-central1"
    )).available()
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    assert build("openai", LLMSettings(backend="openai")).available()


def test_an_unavailable_named_provider_names_the_missing_credential(monkeypatch):
    """The "what is missing" message points at the settings field, so fixing it
    is one box on the page rather than a hunt through provider docs."""
    from sourcework.backends import build

    monkeypatch.delenv("AZURE_API_KEY", raising=False)
    azure = build("azure", LLMSettings(backend="azure"))
    assert not azure.available()
    assert "SOURCEWORK_LLM__AZURE_API_KEY" in azure.unavailable_detail()

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    openai = build("openai", LLMSettings(backend="openai"))
    assert "OPENAI_API_KEY" in openai.unavailable_detail()


def test_vertex_ai_reads_project_and_region_from_the_gcp_environment(monkeypatch):
    """The settings fields and the environment LiteLLM reads both count.

    A tenant that fills SOURCEWORK_LLM__VERTEX_PROJECT in one box and nothing
    in the other still sees vertex-ai as available - the environment supplies
    the rest, exactly as it does for a bare LiteLLM deployment.
    """
    from sourcework.backends import build

    for name in ("GCP_PROJECT_ID", "GCP_REGION_NAME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "gcp-proj")
    monkeypatch.setenv("GCP_VERTEX_LOCATION", "europe-west4")

    backend = build("vertex-ai", LLMSettings(backend="vertex-ai"))
    assert backend.available()


def test_probe_narrows_to_the_distributions_offer(monkeypatch):
    """``probe(allowed=…)`` is the ``/api/backends`` offering: no CLI rows on a
    hosted install, and a credential-less provider marked unavailable with the
    reason the settings page shows."""
    from sourcework.backends import probe
    from sourcework.config import API_BACKEND_IDS

    for name in ("AZURE_API_KEY", "AWS_REGION_NAME", "AWS_ACCESS_KEY_ID",
                 "AWS_SECRET_ACCESS_KEY", "GCP_PROJECT_ID", "GCP_REGION_NAME",
                 "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    rows = probe(LLMSettings(backend="litellm"), allowed=API_BACKEND_IDS)
    assert [r["id"] for r in rows] == list(API_BACKEND_IDS)
    assert rows[0]["id"] == "litellm" and rows[0]["available"] is True
    assert all(r["available"] is False for r in rows[1:])
    assert "AZURE_API_KEY" in rows[1]["detail"]
    assert "OPENAI_API_KEY" in rows[4]["detail"]


# ---------------------------------------------------------------------------
# Quota classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "detail",
    [
        "You've reached your usage limit. Your limit resets 11:30pm",
        "You've hit your session limit · resets 2:50pm",
        "quota exceeded for this model",
        "insufficient balance",          # OpenCode's wording for an empty wallet
        "not enough credits",
        "429 Too Many Requests",
    ],
)
def test_quota_signatures_are_recognised_across_backend_vocabularies(detail):
    assert looks_like_quota(detail)
    assert isinstance(base.classify(detail), BackendQuotaError)


def test_an_ordinary_failure_is_not_mistaken_for_a_quota_hit():
    assert not looks_like_quota("unexpected server error")
    assert not isinstance(base.classify("unexpected server error"), BackendQuotaError)


# ---------------------------------------------------------------------------
# Usage ledger
# ---------------------------------------------------------------------------


def test_ledger_never_adds_costs_denominated_in_different_units():
    with usage_module.track() as ledger:
        usage_module.record("claude-code", LLMUsage(output_tokens=10, cost=0.05, cost_unit=base.COST_USD_API_EQUIVALENT))
        usage_module.record("opencode-cli", LLMUsage(output_tokens=20, cost=0.01, cost_unit=base.COST_USD))

    totals = ledger.as_dict()["backends"]
    assert totals["claude-code"]["cost"] == {base.COST_USD_API_EQUIVALENT: 0.05}
    assert totals["opencode-cli"]["cost"] == {base.COST_USD: 0.01}


def test_recording_outside_a_tracked_block_is_a_no_op():
    usage_module.record("claude-code", LLMUsage(output_tokens=1))  # must not raise
    assert usage_module.current() is None


def test_a_backend_that_reports_nothing_still_counts_as_a_call():
    with usage_module.track() as ledger:
        usage_module.record("copilot-cli", None)
    assert ledger.calls == 1


def test_the_ledger_counts_what_answered_not_what_was_tried():
    """A run's configuration says what it asked for; this is what answered. A
    failed attempt is a call - it cost time and maybe money - but it wrote
    nothing, so it is not counted against a model."""
    with usage_module.track() as ledger:
        usage_module.record("claude-code", None, "claude-opus-5-5", answered=True)
        usage_module.record("claude-code", None, "claude-opus-5-5", answered=True)
        usage_module.record("claude-code", None, "claude-sonnet-5-5", answered=True)
        usage_module.record("claude-code", None)  # a timeout
        usage_module.record("copilot-cli", None, None, answered=True)

    totals = ledger.as_dict()["backends"]
    assert totals["claude-code"]["calls"] == 4
    assert totals["claude-code"]["models"] == {"claude-opus-5-5": 2, "claude-sonnet-5-5": 1}
    assert totals["copilot-cli"]["models"] == {usage_module.DEFAULT_MODEL: 1}


def test_which_model_answered_survives_the_trip_across_the_mesh():
    """Every agent is its own process and returns its ledger to the caller,
    which folds them. Dropping `models` in the fold would leave the run record
    saying what it cost but not what produced it."""
    with usage_module.track() as writer:
        usage_module.record("claude-code", None, "claude-opus-5-5", answered=True)
    with usage_module.track() as critic:
        usage_module.record("claude-code", None, "claude-opus-5-5", answered=True)

    total = usage_module.UsageLedger()
    total.merge(writer.as_dict())
    total.merge(critic.as_dict())

    assert total.as_dict()["backends"]["claude-code"]["models"] == {"claude-opus-5-5": 2}


async def test_claude_code_names_the_model_that_actually_answered(cli):
    """The result object has no `model` field, so reading one reported no model
    for every call. The id is the key of `modelUsage`; with a helper model on
    the side, the one that wrote the answer is the one that wrote the most."""
    cli.script(_claude_json(modelUsage={
        "claude-haiku-5-5": {"outputTokens": 12},
        "claude-opus-5-5": {"outputTokens": 4100},
    }))
    out = await ClaudeCodeBackend().generate(request())

    assert out.model == "claude-opus-5-5"


async def test_claude_code_without_a_model_record_says_so_rather_than_guessing(cli):
    cli.script(_claude_json())
    out = await ClaudeCodeBackend().generate(request())

    assert out.model is None


# ---------------------------------------------------------------------------
# Process helpers
# ---------------------------------------------------------------------------


def test_argv_limit_counts_bytes_not_characters():
    # 40k CJK characters are ~120KB to execve; a length check would wave them by.
    assert process.exceeds_argv_limit("漢" * 40_000)
    assert not process.exceeds_argv_limit("a" * 40_000)


def test_error_detail_digs_the_reason_out_of_json_on_stdout():
    result = process.ProcessResult(
        1, json.dumps({"type": "error", "error": {"message": "boom"}}), ""
    )
    # Trusting stderr alone reports "failed: " with the reason sitting in stdout.
    assert "boom" in process.error_detail(result)


def test_error_detail_prefers_stderr_when_there_is_one():
    assert process.error_detail(process.ProcessResult(1, "{}", "real reason")) == "real reason"


async def test_run_captures_output_and_exit_code():
    result = await process.run(["sh", "-c", "echo out; echo err >&2; exit 3"], timeout_s=30)
    assert result.exit_code == 3
    assert result.stdout.strip() == "out"
    assert result.stderr.strip() == "err"


async def test_run_without_removes_a_key_from_the_child_environment():
    """``env`` merges over the parent, so a credential SourceWork carries for
    one backend would otherwise reach every CLI subprocess - and the claude CLI
    refuses to run when ANTHROPIC_API_KEY, held here for litellm and model
    listing, takes precedence over its stored login."""
    argv = ["sh", "-c", 'echo "key=${ANTHROPIC_API_KEY:-unset}"']

    inherited = await process.run(argv, env={"ANTHROPIC_API_KEY": "sk-test"}, timeout_s=30)
    assert inherited.stdout.strip() == "key=sk-test"

    excluded = await process.run(
        argv, env={"ANTHROPIC_API_KEY": "sk-test"},
        without=("ANTHROPIC_API_KEY",), timeout_s=30,
    )
    assert excluded.stdout.strip() == "key=unset"


async def test_run_kills_a_hung_process_and_still_reports_what_it_said():
    result = await process.run(["sh", "-c", "echo partial; sleep 30"], timeout_s=1.5)
    assert result.timed_out
    # The output produced before the kill is usually the only clue about the hang.
    assert "partial" in result.stdout


async def test_cancelling_a_call_kills_the_process_it_started():
    """Unwinding the coroutine stops nothing on its own.

    This is where the money is: the child is a CLI answering a model prompt,
    and left alone it runs to completion and bills for every token of an answer
    nobody is waiting for. Watched happening before this - the Python side
    reported "cancelled" while the subprocess was still going.
    """
    marker = Path(tempfile.mkdtemp()) / "still-running"
    started = Path(str(marker) + ".started")
    call = asyncio.create_task(
        process.run(
            ["sh", "-c", f"touch {started}; sleep 5; touch {marker}"], timeout_s=30
        )
    )
    for _ in range(100):  # wait for the child to be up, without a fixed sleep
        if started.exists():
            break
        await asyncio.sleep(0.05)

    call.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await call

    await asyncio.sleep(0.3)
    assert started.exists(), "the child never ran, so this proves nothing"
    assert not marker.exists(), "the child outlived the call that started it"


async def test_cancelling_a_call_kills_what_the_child_started_too():
    """The group, not the process. Every backend here is a CLI that shells out
    further, and killing only the direct child leaves the grandchildren holding
    the work."""
    marker = Path(tempfile.mkdtemp()) / "grandchild-finished"
    started = Path(str(marker) + ".started")
    call = asyncio.create_task(
        process.run(
            ["sh", "-c", f"(sleep 5; touch {marker}) & touch {started}; wait"], timeout_s=30
        )
    )
    for _ in range(100):
        if started.exists():
            break
        await asyncio.sleep(0.05)

    call.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await call

    await asyncio.sleep(0.3)
    assert started.exists(), "the child never ran, so this proves nothing"
    assert not marker.exists(), "a grandchild outlived the call that started it"


async def test_run_survives_a_child_that_ignores_stdin():
    result = await process.run(["sh", "-c", "echo done"], stdin_text="x" * 200_000, timeout_s=30)
    assert result.stdout.strip() == "done"


def test_staged_media_writes_files_and_cleans_up_after():
    image = ImageInput(media_type="image/jpeg", data_b64=PIXEL)
    with process.staged_media([image]) as paths:
        assert paths[0].suffix == ".jpg"
        assert paths[0].read_bytes() == image.raw_bytes()
        directory = paths[0].parent
    assert not directory.exists()


# ---------------------------------------------------------------------------
# Empty-response resilience
# ---------------------------------------------------------------------------


class _Flaky(base.LLMBackend):
    """Answers on the Nth attempt; returns nothing before that."""

    id = "litellm"
    supports_vision = True

    def __init__(self, succeed_on: int) -> None:
        self.succeed_on = succeed_on
        self.calls = 0

    async def generate(self, req):  # noqa: ANN001, ANN201
        self.calls += 1
        if self.calls < self.succeed_on:
            raise EmptyBackendResponseError("no content", backend=self.id)
        return base.BackendResult(text="answered")


async def test_an_empty_response_is_retried_on_the_same_backend(monkeypatch):
    from sourcework import llm as llm_module
    from sourcework.config import LLMSettings

    flaky = _Flaky(succeed_on=2)
    monkeypatch.setattr(llm_module, "build", lambda backend_id, cfg: flaky)

    cfg = LLMSettings(backend="litellm", default_model="m", empty_retries=1)
    assert await llm_module.LLM(cfg=cfg).text("s", "u") == "answered"
    # One empty answer must not cost the whole extraction.
    assert flaky.calls == 2


async def test_a_persistently_empty_backend_gives_actionable_advice(monkeypatch):
    from sourcework import llm as llm_module
    from sourcework.config import LLMSettings

    flaky = _Flaky(succeed_on=99)
    monkeypatch.setattr(llm_module, "build", lambda backend_id, cfg: flaky)

    cfg = LLMSettings(backend="litellm", default_model="m", empty_retries=1)
    with pytest.raises(llm_module.LLMError, match="reasoning effort"):
        await llm_module.LLM(cfg=cfg).text("s", "u")
    assert flaky.calls == 2  # bounded: 1 + empty_retries


async def test_a_truncated_answer_is_reported_not_handed_to_the_parser(monkeypatch):
    """A response cut at the output limit is a prefix, not a finished answer.
    Every backend that reports `finish_reason` through usage must be caught
    centrally - previously only claude-code raised, so litellm's fragment went
    to the JSON parser and surfaced as a misleading schema error."""
    from sourcework import llm as llm_module
    from sourcework.config import LLMSettings

    class Truncating(base.LLMBackend):
        id = "litellm"
        supports_vision = True

        async def generate(self, req):  # noqa: ANN001, ANN201
            return base.BackendResult(
                text='{"requirements": [', usage=base.LLMUsage(finish_reason="length")
            )

    monkeypatch.setattr(llm_module, "build", lambda backend_id, cfg: Truncating())
    cfg = LLMSettings(backend="litellm", default_model="m")
    with pytest.raises(llm_module.LLMError, match="truncated"):
        await llm_module.LLM(cfg=cfg).text("s", "u")


async def test_a_quota_error_is_not_retried_on_the_same_backend(monkeypatch):
    from sourcework import llm as llm_module
    from sourcework.config import LLMSettings

    class Exhausted(base.LLMBackend):
        id = "litellm"
        supports_vision = True

        def __init__(self) -> None:
            self.calls = 0

        async def generate(self, req):  # noqa: ANN001, ANN201
            self.calls += 1
            raise BackendQuotaError("usage limit", backend=self.id)

    exhausted = Exhausted()
    monkeypatch.setattr(llm_module, "build", lambda backend_id, cfg: exhausted)

    cfg = LLMSettings(backend="litellm", default_model="m", empty_retries=2)
    with pytest.raises(llm_module.LLMError):
        await llm_module.LLM(cfg=cfg).text("s", "u")
    # Repeating a quota error only burns wall clock.
    assert exhausted.calls == 1


async def test_opencode_names_its_own_session(cli):
    # Without --title, OpenCode makes a second model call per invocation on its
    # own "small" model just to invent a session title nobody reads.
    cli.script(_oc(TEXT_EVENT))
    await OpenCodeBackend().generate(request())
    argv = cli.argv
    assert argv[argv.index("--title") + 1] == "sourcework"


# ---------------------------------------------------------------------------
# Streaming
#
# The chunk sink is opt-in: without it every backend must invoke exactly as it
# did before, because the flags that enable streaming are not free (an extra
# output format for claude-code, --thinking for opencode).
# ---------------------------------------------------------------------------


def _sink() -> tuple[list, object]:
    chunks: list = []
    return chunks, chunks.append


async def test_opencode_streams_reasoning_and_text(cli):
    chunks, sink = _sink()
    cli.script(_oc({"type": "reasoning", "part": {"text": "weighing options"}}, TEXT_EVENT))
    await OpenCodeBackend().generate(request(on_chunk=sink))

    assert "--thinking" in cli.argv
    assert [(c.kind, c.text) for c in chunks] == [
        ("reasoning", "weighing options"),
        ("text", "hello"),
    ]


async def test_opencode_asks_for_thinking_only_when_someone_is_watching(cli):
    cli.script(_oc(TEXT_EVENT))
    await OpenCodeBackend().generate(request())
    assert "--thinking" not in cli.argv


async def test_claude_code_streams_deltas_and_still_parses_its_result(cli):
    chunks, sink = _sink()
    cli.script(
        "\n".join(
            json.dumps(e)
            for e in [
                {"type": "system", "subtype": "init"},
                {"type": "stream_event",
                 "event": {"delta": {"type": "thinking_delta", "thinking": ""}}},
                {"type": "stream_event",
                 "event": {"delta": {"type": "text_delta", "text": "half "}}},
                {"type": "stream_event",
                 "event": {"delta": {"type": "text_delta", "text": "an answer"}}},
                {"type": "result", "is_error": False, "result": "half an answer",
                 "usage": {"input_tokens": 3, "output_tokens": 4}},
            ]
        )
    )
    result = await ClaudeCodeBackend().generate(request(on_chunk=sink))

    argv = cli.argv
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert "--include-partial-messages" in argv
    # The result event carries the same fields the plain json format returns, so
    # switching format must not change what the caller gets back.
    assert result.text == "half an answer"
    assert result.usage.output_tokens == 4
    assert [c.text for c in chunks if c.kind == "text"] == ["half ", "an answer"]


async def test_claude_code_keeps_plain_json_when_nobody_is_streaming(cli):
    cli.script(json.dumps({"type": "result", "is_error": False, "result": "done"}))
    result = await ClaudeCodeBackend().generate(request())
    argv = cli.argv
    assert argv[argv.index("--output-format") + 1] == "json"
    assert "--include-partial-messages" not in argv
    assert result.text == "done"


async def test_copilot_streams_reasoning_and_message_deltas(cli):
    chunks, sink = _sink()
    cli.script(
        "\n".join(
            json.dumps(e)
            for e in [
                {"type": "assistant.reasoning_delta", "data": {"deltaContent": "weighing "}},
                {"type": "assistant.reasoning_delta", "data": {"deltaContent": "options"}},
                {"type": "assistant.message_delta", "data": {"deltaContent": "one "}},
                {"type": "assistant.message_delta", "data": {"deltaContent": "two"}},
                {"type": "assistant.message", "data": {"content": "one two"}},
                # Repeats the whole summary that already streamed; ignored, or
                # the panel shows the reasoning twice.
                {"type": "assistant.reasoning", "data": {"content": "weighing options"}},
            ]
        )
    )
    result = await CopilotBackend().generate(request(on_chunk=sink))
    assert result.text == "one two"
    assert "--enable-reasoning-summaries" in cli.argv
    assert [(c.kind, c.text) for c in chunks] == [
        ("reasoning", "weighing "),
        ("reasoning", "options"),
        ("text", "one "),
        ("text", "two"),
    ]


async def test_copilot_asks_for_reasoning_only_when_someone_is_watching(cli):
    cli.script(json.dumps({"type": "assistant.message", "data": {"content": "hi"}}))
    await CopilotBackend().generate(request())
    assert "--enable-reasoning-summaries" not in cli.argv


async def test_claude_code_reports_withheld_thinking_as_a_step(cli):
    chunks, sink = _sink()
    # Verified against the CLI at --effort high: thinking deltas do arrive, and
    # every one carries an empty `thinking` with the content only present as an
    # encrypted signature. The token estimate is the one honest thing to show.
    cli.script(
        "\n".join(
            json.dumps(e)
            for e in [
                {"type": "stream_event", "event": {"delta": {
                    "type": "thinking_delta", "thinking": "", "estimated_tokens": 50}}},
                {"type": "stream_event", "event": {"delta": {
                    "type": "thinking_delta", "thinking": "", "estimated_tokens": 100}}},
                {"type": "result", "is_error": False, "result": "done"},
            ]
        )
    )
    await ClaudeCodeBackend().generate(request(on_chunk=sink))

    # A step, not `reasoning` - putting a status line in a panel headed with the
    # model's name reads as something the model said.
    assert [c.kind for c in chunks] == ["step", "step"]
    assert "~150 tokens" in chunks[-1].text


async def test_a_huge_event_survives_the_streaming_reader(tmp_path):
    """The regression that broke a real run.

    These CLIs emit one JSON object per line, so a large answer is a single
    very long line. ``StreamReader.readline`` raises above its 64 KB limit and
    clears its buffer on the way out, which does not merely fail to deliver the
    event - it destroys it, and the captured stdout comes back short. The
    analyst hit this on a 223-evidence-item run.
    """
    import sys

    emitter = tmp_path / "emit.py"
    emitter.write_text(
        "import json, sys\n"
        "big = json.dumps({'type': 'text', 'part': {'text': 'x' * 200_000}})\n"
        "sys.stdout.write(big + chr(10))\n"
        "sys.stdout.write('{\"type\":\"step_finish\"}' + chr(10))\n",
        encoding="utf-8",
    )
    expected = json.dumps({"type": "text", "part": {"text": "x" * 200_000}})

    lines: list[str] = []
    result = await process.run([sys.executable, str(emitter)], on_line=lines.append)

    assert expected in result.stdout, "the captured output must not be truncated"
    assert lines[0] == expected, "the sink must see the whole event, not a fragment"
    assert len(lines) == 2

    # ...and the non-streaming path, which was never affected, still agrees.
    plain = await process.run([sys.executable, str(emitter)])
    assert plain.stdout == result.stdout


# ---------------------------------------------------------------------------
# Constrained decoding
#
# The schema is in the prompt for every backend. On an OpenAI-compatible server
# it can also be *enforced*, and these tests pin the difference: what goes on
# the wire, and what happens when the server will not take it.
# ---------------------------------------------------------------------------


@pytest.fixture
def litellm_api(monkeypatch):
    """Replace ``litellm.acompletion``; record kwargs, replay a scripted answer."""
    import litellm

    calls: list[dict] = []
    failures: list[Exception] = []

    async def fake_acompletion(**kwargs):  # noqa: ANN003, ANN202
        calls.append(kwargs)
        if failures:
            raise failures.pop(0)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'),
                                     finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        )

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    class Harness:
        def __init__(self) -> None:
            self.calls = calls

        def fail_first(self, exc: Exception) -> None:
            failures.append(exc)

    return Harness()


def _schema_request(**overrides):  # noqa: ANN003, ANN202
    base_kwargs = {
        "system": "s",
        "user": "u",
        "model": "openai/local",
        "json_schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
        "schema_name": "Answer",
    }
    return BackendRequest(**{**base_kwargs, **overrides})


async def test_a_schema_is_enforced_not_merely_described(litellm_api):
    from sourcework.backends.litellm_backend import LiteLLMBackend

    await LiteLLMBackend().generate(_schema_request())

    sent = litellm_api.calls[0]["response_format"]
    assert sent["type"] == "json_schema"
    assert sent["json_schema"]["name"] == "Answer"
    assert sent["json_schema"]["schema"]["properties"] == {"ok": {"type": "boolean"}}
    # `strict` would make OpenAI reject every optional field the pipeline's
    # models legitimately have, and llama.cpp/vLLM constrain without it.
    assert "strict" not in sent["json_schema"]


async def test_no_schema_means_no_response_format_at_all(litellm_api):
    from sourcework.backends.litellm_backend import LiteLLMBackend

    await LiteLLMBackend().generate(_schema_request(json_schema=None, schema_name=None))

    assert "response_format" not in litellm_api.calls[0]


async def test_a_server_that_cannot_compile_the_schema_still_answers(litellm_api):
    """The prompt carries the schema too, so an unconstrained retry is a real
    answer rather than a lost call."""
    from sourcework.backends.litellm_backend import LiteLLMBackend

    litellm_api.fail_first(ValueError("Invalid schema for response_format"))
    result = await LiteLLMBackend().generate(_schema_request())

    assert result.text == '{"ok": true}'
    assert len(litellm_api.calls) == 2
    assert "response_format" not in litellm_api.calls[1]


async def test_an_unrelated_failure_does_not_get_a_second_chance(litellm_api):
    """Retrying a quota error without the schema only spends the wait twice."""
    from sourcework.backends.litellm_backend import LiteLLMBackend

    litellm_api.fail_first(RuntimeError("rate limit exceeded"))
    with pytest.raises(BackendQuotaError):
        await LiteLLMBackend().generate(_schema_request())

    assert len(litellm_api.calls) == 1


async def test_litellm_internal_retries_are_configurable(litellm_api):
    """Three attempts at a 20-minute local timeout is an hour of the same news."""
    from sourcework.backends import build

    cfg = LLMSettings(backend="litellm", default_model="openai/local", litellm_retries=0)
    await build("litellm", cfg).generate(_schema_request())

    assert litellm_api.calls[0]["num_retries"] == 0


async def test_structured_hands_the_schema_to_the_backend(monkeypatch):
    from sourcework import llm as llm_module

    seen: list[BackendRequest] = []

    class Recorder(base.LLMBackend):
        id = "litellm"
        supports_vision = True

        async def generate(self, req):  # noqa: ANN001, ANN201
            seen.append(req)
            return base.BackendResult(text='{"value": 1}')

    monkeypatch.setattr(llm_module, "build", lambda backend_id, cfg: Recorder())

    class Answer(pydantic.BaseModel):
        value: int

    cfg = LLMSettings(backend="litellm", default_model="m")
    assert (await llm_module.LLM(cfg=cfg).structured("s", "u", Answer)).value == 1

    assert seen[0].schema_name == "Answer"
    assert seen[0].json_schema["properties"] == {"value": {"title": "Value", "type": "integer"}}
    # ...and the prompt still describes it, for backends that cannot enforce.
    assert "JSON Schema" in seen[0].system

    seen.clear()
    off = LLMSettings(backend="litellm", default_model="m", constrained_json=False)
    await llm_module.LLM(cfg=off).structured("s", "u", Answer)
    assert seen[0].json_schema is None


def test_a_reasoning_trace_never_reaches_the_json_parser():
    """First-`{`-to-last-`}` is positional, and a model reasoning *about* a
    schema writes braces while it does so."""
    from sourcework.llm import _extract_json

    trace = '<think>Maybe {"value": 99} fits?</think>\n{"value": 1}'
    assert json.loads(_extract_json(trace)) == {"value": 1}

    # The truncated case: the opening tag was never streamed, the closing one was.
    cut = 'weighing {"value": 99}</think>{"value": 1}'
    assert json.loads(_extract_json(cut)) == {"value": 1}

    # A body that merely mentions the word is not a trace.
    assert json.loads(_extract_json('{"value": 1, "note": "think about it"}')) == {
        "value": 1, "note": "think about it"
    }


def test_the_critic_can_be_a_different_family_from_the_writer():
    """The point of the role: a critic trained alongside the writer finds the
    same phrasing natural, so it confirms rather than challenges."""
    cfg = LLMSettings(
        backend="litellm",
        default_model="openai/qwen3.5-9b",
        reasoning_model="openai/qwen3.6-27b",
        critic_model="openai/gemma-4-12b",
    )
    assert cfg.model_for("reasoning") == "openai/qwen3.6-27b"
    assert cfg.model_for("critic") == "openai/gemma-4-12b"


def test_an_unset_critic_reviews_at_the_reasoning_model_not_the_cheap_one():
    """Reviewing a PRD is the same weight of work as writing one. Falling back
    to `default` would make the review weaker than the thing it reviews."""
    cfg = LLMSettings(
        backend="litellm",
        default_model="openai/small",
        reasoning_model="openai/big",
    )
    assert cfg.model_for("critic") == "openai/big"

    # Same rule for a CLI backend, where the models live in a sub-model.
    cli = LLMSettings(backend="claude-code")
    cli = cli.model_copy(update={
        "claude_code_models": cli.claude_code_models.model_copy(
            update={"default": "haiku", "reasoning": "opus"}
        )
    })
    assert cli.model_for("critic") == "opus"


def test_a_local_endpoint_offers_the_models_it_actually_serves(monkeypatch):
    import httpx

    from sourcework.backends.litellm_backend import LiteLLMBackend

    seen: dict = {}

    def fake_get(url, **kwargs):  # noqa: ANN001, ANN003, ANN202
        seen["url"] = url
        seen["headers"] = kwargs.get("headers")
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"data": [{"id": "qwen3.5-9b"}, {"id": "gemma-4-12b"}]},
        )

    monkeypatch.setattr(httpx, "get", fake_get)

    models = LiteLLMBackend(api_base="http://127.0.0.1:8081/v1", api_key="local").list_models()

    assert seen["url"] == "http://127.0.0.1:8081/v1/models"
    assert seen["headers"] == {"Authorization": "Bearer local"}
    # Prefixed, because a bare id copied out of this picker routes at OpenAI
    # rather than at api_base and fails the moment it is saved.
    assert models == ["openai/gemma-4-12b", "openai/qwen3.5-9b"]


def test_a_hosted_provider_is_never_asked_for_its_catalogue(monkeypatch):
    """Hundreds of ids the account may not be entitled to, and a round trip to
    someone else's server every time the settings page opens."""
    import httpx

    from sourcework.backends.litellm_backend import LiteLLMBackend

    def explode(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        raise AssertionError("no network call without an explicit api_base")

    monkeypatch.setattr(httpx, "get", explode)
    assert LiteLLMBackend().list_models() == []


def test_the_settings_page_still_renders_when_the_model_server_is_down(monkeypatch):
    import httpx

    from sourcework.backends.litellm_backend import LiteLLMBackend

    def refuse(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx, "get", refuse)
    assert LiteLLMBackend(api_base="http://127.0.0.1:8081/v1").list_models() == []


# ---------------------------------------------------------------------------
# Which endpoint is actually in force, and saying so before a run starts
# ---------------------------------------------------------------------------


def test_each_backend_reports_the_endpoint_it_will_really_call():
    """`api_base` is the general litellm setting and is empty on an install that
    picked one of the others.

    Everything wanting to say "here is where your models come from" read that
    one field, so on a llama-cpp install it found no configured endpoint, probed
    the conventional ports instead, and reported whatever else was listening -
    `sourcework doctor` naming a healthy server while every run failed against a
    different, dead one.
    """
    assert LLMSettings(
        backend="llama-cpp", llama_cpp_api_base="http://127.0.0.1:8081/v1"
    ).endpoint_for() == "http://127.0.0.1:8081/v1"
    assert LLMSettings(
        backend="openai", openai_api_base="http://gw/v1"
    ).endpoint_for() == "http://gw/v1"
    assert LLMSettings(backend="litellm", api_base="http://gw/v1").endpoint_for() == "http://gw/v1"
    # No endpoint to state: the CLIs start a process, and bedrock/vertex let the
    # SDK resolve a regional host. None means "do not probe", not "unreachable".
    assert LLMSettings(backend="claude-code").endpoint_for() is None
    assert LLMSettings(backend="bedrock").endpoint_for() is None


async def test_a_dead_model_server_is_reported_before_any_source_is_read(monkeypatch):
    """The pre-flight must fail on evidence, in seconds, naming the endpoint.

    Without it the first thing a dead server meets is the extraction of source
    1, which spends its retries at the full timeout discovering nothing is
    listening and then repeats that for every remaining source. The user sees
    "extraction failed on 5 of 5 sources" many minutes later, when the fact was
    available immediately.
    """
    from sourcework import engine

    monkeypatch.setenv("SOURCEWORK_LLM__STUB", "0")
    monkeypatch.setenv("SOURCEWORK_LLM__BACKEND", "llama-cpp")
    # Port 1 is privileged and unbound: nothing can be listening there.
    monkeypatch.setenv("SOURCEWORK_LLM__LLAMA_CPP_API_BASE", "http://127.0.0.1:1/v1")
    settings.cache_clear()
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/llama-server")

    reason = await engine.preflight(timeout=0.2)
    assert reason is not None
    assert "http://127.0.0.1:1/v1" in reason
    settings.cache_clear()


async def test_the_pre_flight_never_blocks_a_run_it_cannot_rule_out():
    """It reports only when every backend in the chain is ruled out, on
    evidence.

    A pre-flight that guesses is worse than none: blocking a run that would have
    worked costs more than the minutes the check was added to save. Stub mode
    has no server by definition, and a CLI backend has no endpoint to probe -
    neither is a reason to refuse.
    """
    from sourcework import engine

    settings.cache_clear()
    assert await engine.preflight(timeout=0.2) is None  # conftest pins stub mode


async def test_an_installed_backend_with_nothing_listening_is_not_reported_ready(monkeypatch):
    """`available` and `reachable` are different questions, and the page needs
    both.

    `available()` is deliberately network-free - a binary on PATH, a library
    importable - and says nothing about whether a server is up. Rendered as a
    single green light it promised far more than it checked: llama-server on
    PATH and twenty-one GGUFs found on disk showed as "available", listing more
    models than a live server would, while nothing was listening and every run
    failed. The models have to carry their source for the same reason.
    """
    from sourcework import backends

    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/llama-server")
    backends._reachable_cache.clear()
    # Port 1 is privileged and unbound, so nothing can answer there.
    cfg = LLMSettings(backend="llama-cpp", llama_cpp_api_base="http://127.0.0.1:1/v1")
    monkeypatch.setattr(backends, "_reachable", lambda endpoint, timeout=2.0: False)

    row = next(r for r in backends.probe(cfg, allowed=("llama-cpp",)) if r["id"] == "llama-cpp")
    assert row["available"] is True       # the binary really is here
    assert row["reachable"] is False      # and it really is not answering
    assert row["endpoint"] == "http://127.0.0.1:1/v1"
    if row["models"]:
        assert row["models_from"] == "disk"


def test_a_backend_with_no_endpoint_is_never_called_unreachable(monkeypatch):
    """The CLIs, bedrock and vertex have no single URL to ask.

    `reachable` is None there rather than False, because "we did not check" and
    "we checked and nothing answered" must not render as the same warning - one
    of them would be an invented failure on a backend that works.
    """
    from sourcework import backends

    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    rows = {r["id"]: r for r in backends.probe(LLMSettings(backend="claude-code"),
                                               allowed=("claude-code",))}
    assert rows["claude-code"]["reachable"] is None
    assert rows["claude-code"]["endpoint"] is None
    if rows["claude-code"]["models"]:
        # Its own list, which is neither a server's nor a directory listing.
        assert rows["claude-code"]["models_from"] == "cli"


def test_reachability_is_not_re_probed_on_every_page_load(monkeypatch):
    """`probe` runs on every settings-page and run-form load.

    That is the same constraint that kept `available()` from probing at all, so
    the answer is cached rather than the check abandoned.
    """
    from sourcework import backends

    calls = []

    def counting_get(url, **kwargs):
        calls.append(url)
        raise OSError("nothing there")

    monkeypatch.setattr("httpx.get", counting_get)
    backends._reachable_cache.clear()
    for _ in range(3):
        backends._reachable("http://127.0.0.1:1/v1")
    assert len(calls) == 1
    backends._reachable_cache.clear()
