"""Claude Code CLI as a generation backend (``claude-code``).

Shells out to ``claude -p --output-format json`` and reads the ``result``
field. Authentication is the CLI's own stored login, so a developer already
signed into Claude Code runs the whole pipeline on that subscription with no
``ANTHROPIC_API_KEY`` anywhere.

Two things are deliberate and worth not undoing:

* **No tools.** This is plain generation - there is nothing to edit and nothing
  to run - but the CLI otherwise brings its full toolset and works the question
  agentically, spending several turns and gluing its narration onto the answer.
  ``--tools ""`` disables the built-in set and collapses it to a single turn
  whose output parses as JSON directly. A denylist is not equivalent: the model
  routes around it through whichever tool was left.

* **Except when there are images**, where the *only* way in is the read-only
  ``Read`` tool. ``--tools ""`` would override that grant, and a model that
  cannot open the file answers with the tool call it wanted to make - which
  then validates as a perfectly well-formed, entirely content-free result.

* **No MCP servers.** Without ``--strict-mcp-config`` the CLI loads whatever the
  developer has configured globally. Observed live: a transcription call came
  back with the correct answer followed by a paragraph about authorising Gmail,
  Calendar and Drive connectors. Those servers are irrelevant here, they cost
  prompt tokens and start-up time, and their narration ends up inside the
  answer an agent is about to parse as JSON.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re

from sourcework.backends import process
from sourcework.backends.base import (
    COST_USD_API_EQUIVALENT,
    BackendError,
    BackendQuotaError,
    BackendRequest,
    BackendResult,
    BackendUnavailableError,
    EmptyBackendResponseError,
    LLMBackend,
    LLMUsage,
    OutputTruncatedError,
    StreamChunk,
    classify,
    looks_like_quota,
)

logger = logging.getLogger(__name__)

_DEFAULT_OUTPUT_CAP = 32_000
"""Claude Code's own default output ceiling. Raised per call when the request
asks for more, so a long PRD narrative is not silently cut at 32k."""

_ANTHROPIC_MODELS_URL = "https://api.anthropic.com/v1/models"
_ANTHROPIC_VERSION = "2023-06-01"

_CURATED_PINNED = ["claude-opus-5", "claude-sonnet-5", "claude-haiku-4-5"]
"""The fallback pinned generation, offered only when the account's live list
cannot be read. Alias entries always come first and resolve to each tier's
latest build inside the CLI, so even the fallback tracks freshness for the
common choices."""

_MODEL_ALIASES = ["default", "opus", "sonnet", "haiku"]

_KEY_OVERRIDING_LOGIN = ("ANTHROPIC_API_KEY",)
"""Credentials kept out of the ``claude`` subprocess.

This backend authenticates as the user through the CLI's stored login - that is
its whole point. ``ANTHROPIC_API_KEY`` exists in the same process for a
different job (the litellm backend's ``anthropic/…`` ids, and this backend's
model listing), and the CLI treats it as an auth source that takes precedence
over the login, refusing to run: ``claude.ai connectors are disabled because
ANTHROPIC_API_KEY … is set``. A key meant for one backend must not silently
become another's auth source, so it does not travel.
"""

_LOGIN_WARNED = False

_AUTH_SIGNATURE = re.compile(
    r"not logged in|please run /login|failed to authenticate|invalid api key"
    r"|oauth (session|token)\b.*\b(expired|revoked)",
    re.IGNORECASE,
)
"""How the CLI words "this login cannot be used", in an ``is_error`` result.

Both of the first two were captured from the CLI itself: ``Not logged in ·
Please run /login`` with no stored login, and ``Failed to authenticate: OAuth
session expired and could not be refreshed`` once a login lapses. Neither
carries a structured field on the result object (``api_error_status`` is null),
so the text is the only signal. Matched only on results the CLI already marked
failed, so a document that happens to say "not logged in" cannot trip it.
"""


def _warn_if_key_overrides_login() -> None:
    """Say once when the environment holds the credential being excluded."""

    global _LOGIN_WARNED
    if _LOGIN_WARNED:
        return
    _LOGIN_WARNED = True
    if os.environ.get("ANTHROPIC_API_KEY"):
        logger.warning(
            "claude-code: ANTHROPIC_API_KEY is set in this process and is NOT passed to "
            "the CLI - it would take precedence over your claude.ai login and the CLI "
            "refuses to run. Calls use the stored login. To use that key with Anthropic "
            "instead, select the litellm backend."
        )


class ClaudeCodeBackend(LLMBackend):
    id = "claude-code"
    supports_vision = True

    def available(self) -> bool:
        return process.which("claude") is not None

    def list_models(self, *, refresh: bool = False) -> list[str]:
        """Aliases first, then the account's live model list when it is readable.

        The CLI has no model-listing command and exposes no registry, so the
        models a stored login may use cannot be enumerated. With
        ``ANTHROPIC_API_KEY`` set - the same key the CLI would bill against -
        the account's real list comes from the models endpoint, and a model
        released yesterday is offered tomorrow. Without a key the picker falls
        back to the aliases plus the current pinned generation: both still
        work, the fallback just cannot promise freshness.
        """
        live = _api_models()
        if live:
            return _MODEL_ALIASES + live
        return _MODEL_ALIASES + _CURATED_PINNED

    async def generate(self, request: BackendRequest) -> BackendResult:
        has_media = bool(request.images)
        with process.staged_media(request.images) if has_media else contextlib.nullcontext([]) as media_paths:
            argv = ["claude", "-p"]

            # Both of these flags are VARIADIC: placed last they would swallow
            # the positional prompt ("Input must be provided..."). They go first,
            # terminated by the --output-format flag that follows.
            if has_media:
                argv += ["--allowed-tools", "Read"]
            else:
                argv += ["--tools", ""]
            # No --mcp-config alongside it, so this means "no MCP servers at all".
            argv.append("--strict-mcp-config")
            if request.on_chunk is not None:
                # stream-json emits events as they happen instead of one blob at
                # exit; --include-partial-messages turns that into token deltas.
                # The final `result` event carries the same fields the plain json
                # format returns, so parsing below is unchanged.
                argv += ["--output-format", "stream-json", "--verbose",
                         "--include-partial-messages"]
            else:
                argv += ["--output-format", "json"]

            if request.system and request.system.strip():
                # REPLACES Claude Code's own system prompt: this is generation,
                # not agent work, and the agentic preamble only dilutes it.
                argv += ["--system-prompt", request.system]
            if request.model and request.model.strip().lower() not in {"default", "auto"}:
                argv += ["--model", request.model.strip()]
            if request.effort and request.effort.strip():
                argv += ["--effort", request.effort.strip()]

            user = request.user
            if has_media:
                listing = "\n".join(f"- {p}" for p in media_paths or [])
                user = (
                    f"{user}\n\n=== ATTACHED IMAGE FILES ===\n"
                    "Before answering, open EACH of these images with the Read tool. They are "
                    "primary source material and your answer must reflect what they actually "
                    f"show:\n{listing}"
                )

            stdin_text: str | None = None
            if process.exceeds_argv_limit(user):
                stdin_text = user
                logger.info(
                    "claude-code prompt is %d bytes - passing it on stdin (argv limit is %d)",
                    len(user.encode("utf-8")),
                    process.MAX_ARGV_PROMPT_BYTES,
                )
            else:
                argv.append(user)

            env = {}
            requested = request.max_tokens or 0
            if requested > _DEFAULT_OUTPUT_CAP:
                env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(requested)

            _warn_if_key_overrides_login()
            result = await process.run(
                argv,
                cwd=process.neutral_cwd(),
                env=env,
                without=_KEY_OVERRIDING_LOGIN,
                stdin_text=stdin_text,
                timeout_s=request.timeout_s,
                on_line=_line_streamer(request.on_chunk),
            )

        if result.timed_out:
            raise BackendError(
                f"claude-code timed out after {request.timeout_s:.0f}s",
                backend=self.id,
            )
        if result.exit_code != 0:
            # The CLI exits 1 on an API-side failure but still writes its final
            # `result` event, whose `result` field is the one-line reason. Read
            # that first: error_detail() prefers stderr (which holds unrelated
            # warnings) and then any event with an `error` key - in stream-json
            # that is a 2 KB assistant message, which is what a user was shown
            # instead of "your login expired".
            verdict = _error_result(result.stdout)
            if verdict is not None:
                raise self._error_from(verdict)
            detail = process.error_detail(result)
            raise classify(f"claude-code failed (exit {result.exit_code}): {detail}", backend=self.id)

        return self._parse(_result_payload(result.stdout))

    def _parse(self, stdout: str) -> BackendResult:
        try:
            node = json.loads(stdout)
        except ValueError as exc:
            raise BackendError(
                f"claude-code output was not the expected JSON: {exc}", backend=self.id
            ) from exc
        if not isinstance(node, dict):
            raise BackendError("claude-code returned a non-object JSON result", backend=self.id)

        if node.get("is_error"):
            raise self._error_from(node)

        usage = _usage_from(node)

        # Truncation is not a parse problem and must not reach the parser. The
        # response is genuinely incomplete, and the largest recoverable object
        # inside it is a *fragment of a different shape* - which then fails
        # schema validation with a message describing a symptom, not the cause.
        if str(node.get("stop_reason", "")) in {"max_tokens", "max_output_tokens"}:
            produced = (usage.output_tokens if usage else None) or "?"
            raise OutputTruncatedError(
                f"claude-code stopped at the model's output limit after {produced} output "
                "tokens - the response is incomplete, so its JSON cannot be trusted. Lower the "
                "reasoning effort (thinking shares the output budget), shrink the input, or "
                "raise SOURCEWORK_LLM__MAX_TOKENS.",
                backend=self.id,
                usage=usage,
            )

        text = node.get("result") or ""
        if not str(text).strip():
            raise EmptyBackendResponseError(
                "claude-code returned an empty result field", backend=self.id, usage=usage
            )
        return BackendResult(text=str(text), usage=usage, model=_model_from(node))

    def _error_from(self, node: dict) -> BackendError:
        """The exception for a result the CLI itself marked ``is_error``.

        A missing or lapsed login is BackendUnavailableError - "no credentials"
        is what that class is for - and says the one command that fixes it.
        Without that, the run report reads as a pipeline fault, and nothing in
        it points at a CLI login that SourceWork never manages itself.
        """
        usage = _usage_from(node)
        message = str(node.get("result") or "(no detail)")
        if _AUTH_SIGNATURE.search(message):
            return BackendUnavailableError(
                f"claude-code is not signed in ({message}). SourceWork runs the claude CLI on "
                "its own stored login: run `claude auth login` in a terminal, then retry.",
                backend=self.id,
                usage=usage,
            )
        if looks_like_quota(message):
            return BackendQuotaError(
                f"claude-code usage limit: {message}", backend=self.id, usage=usage
            )
        return BackendError(f"claude-code error result: {message}", backend=self.id, usage=usage)


def _error_result(stdout: str) -> dict | None:
    """The CLI's final result object when it marks the call failed, else ``None``."""
    try:
        node = json.loads(_result_payload(stdout))
    except ValueError:
        return None
    return node if isinstance(node, dict) and node.get("is_error") else None


def _api_models() -> list[str]:
    """The account's models from Anthropic's endpoint, or ``[]`` on any failure.

    Best-effort by contract - the model list is a convenience in the UI, and a
    settings page must still render when the endpoint is down or the key is
    rejected. Failures are logged rather than hidden: the fallback list hides
    the loss silently, and the warning is the only trace that a live list was
    attempted at all.
    """
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return []
    try:
        import httpx

        response = httpx.get(
            _ANTHROPIC_MODELS_URL,
            headers={"x-api-key": key, "anthropic-version": _ANTHROPIC_VERSION},
            timeout=3.0,
        )
        if response.status_code != 200:
            logger.warning(
                "anthropic models list failed (HTTP %d): %s",
                response.status_code,
                (response.text or "")[:200],
            )
            return []
        ids: list[str] = []
        for node in response.json().get("data") or []:
            model_id = str((node or {}).get("id") or "")
            # Dated ids (claude-3-5-haiku-20241022) are the same model as their
            # dateless twin; offering both would clutter the picker.
            if model_id.startswith("claude-") and not re.search(r"-\d{8}$", model_id) and model_id not in ids:
                ids.append(model_id)
        return ids
    except Exception as exc:  # noqa: BLE001 - any transport or parse failure is offline behaviour
        logger.warning("anthropic models list unavailable: %s", exc)
        return []


def _model_from(node: dict) -> str | None:
    """The model that actually answered, as the CLI names it.

    Not ``node["model"]``: the result object has no such field, so reading it
    reported no model for every call. The id lives in ``modelUsage``, keyed by
    model - and with an alias like ``opus`` or no ``--model`` at all, it is the
    only place that says which model that turned out to be. More than one key
    means the CLI used a helper model on the side; the one that wrote the most
    is the one that answered.
    """
    if node.get("model"):
        return str(node["model"])
    per_model = node.get("modelUsage")
    if not isinstance(per_model, dict) or not per_model:
        return None

    def written(item: tuple[str, object]) -> int:
        row = item[1]
        return int(row.get("outputTokens") or 0) if isinstance(row, dict) else 0

    return max(per_model.items(), key=written)[0]


def _usage_from(node: dict) -> LLMUsage | None:
    """Read the accounting fields off the result object, if it carried any."""
    usage = node.get("usage") or {}
    if not isinstance(usage, dict):
        usage = {}
    cost = node.get("total_cost_usd")
    fields = {
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "cache_read_tokens": usage.get("cache_read_input_tokens"),
        "cache_write_tokens": usage.get("cache_creation_input_tokens"),
        "duration_ms": node.get("duration_ms"),
    }
    if not any(v is not None for v in fields.values()) and cost is None:
        return None
    return LLMUsage(
        **fields,
        cost=cost,
        # NOT plain dollars: the CLI reports what these tokens would have cost
        # on the API, which under a subscription is nobody's actual bill.
        cost_unit=COST_USD_API_EQUIVALENT if cost is not None else None,
        finish_reason=node.get("stop_reason"),
    )


def _result_payload(stdout: str) -> str:
    """The object to parse, whichever output format produced ``stdout``.

    Plain ``--output-format json`` is a single object. ``stream-json`` is NDJSON
    whose last ``type: "result"`` event carries the same fields, so the parser
    below needs no second implementation.
    """
    stripped = (stdout or "").strip()
    if stripped.startswith("{") and "\n" not in stripped.rstrip("\n"):
        return stripped
    for line in reversed(stripped.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            return line
    return stripped


def _line_streamer(on_chunk):  # noqa: ANN001, ANN202
    """Turn Claude Code's stream-json into normalised chunks.

    The answer streams token by token. The reasoning does not, and cannot:
    ``thinking_delta`` events do arrive, but every one carries ``thinking: ""``
    and the content is only present as an encrypted ``signature`` blob. Verified
    against the CLI at ``--effort high``, which produced eight thinking deltas
    totalling zero characters.

    What those events *do* carry is ``estimated_tokens``, so the one honest
    thing to report is how much thinking is happening. That goes out as a
    ``step`` chunk - a status that supersedes the last one - rather than as
    ``reasoning``, which would put words the model never said in a panel headed
    with its name.
    """
    if on_chunk is None:
        return None

    thought = 0

    def handle(line: str) -> None:
        nonlocal thought
        line = line.strip()
        if not line.startswith("{"):
            return
        try:
            event = json.loads(line)
        except ValueError:
            return
        if event.get("type") != "stream_event":
            return
        delta = (event.get("event") or {}).get("delta") or {}
        if delta.get("type") == "text_delta" and delta.get("text"):
            on_chunk(StreamChunk(kind="text", text=str(delta["text"])))
        elif delta.get("type") == "thinking_delta":
            if text := str(delta.get("thinking") or ""):
                on_chunk(StreamChunk(kind="reasoning", text=text))  # if it ever ships
                return
            estimated = delta.get("estimated_tokens")
            if isinstance(estimated, (int, float)):
                thought += int(estimated)
            on_chunk(
                StreamChunk(kind="step", text=f"thinking… ~{thought} tokens (content withheld)")
            )

    return handle
