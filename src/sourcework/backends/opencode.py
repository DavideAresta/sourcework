"""OpenCode CLI as a generation backend (``opencode-cli``).

Shells out to ``opencode run --format json`` and folds the newline-delimited
event stream back into one answer. Authentication is OpenCode's own provider
configuration, which is what makes this the backend of choice for running the
pipeline against models SourceWork has no credentials for.

The awkward parts, all of them load-bearing:

* **The message is the first argument.** ``-f/--file`` is a greedy array flag -
  any positional after it is eaten as another filename, and the CLI fails with
  ``File not found: SYSTEM:``.

* **There is no system-prompt flag**, so the system prompt is folded into the
  first message, which is also why oversized prompts hit the argv ceiling here
  sooner than anywhere else: system and user are concatenated into one argument.

* **OpenCode does not mark the final answer.** Narration and answer both arrive
  as ``type: "text"`` events. A tool-less agent (installed on first use, below)
  removes the narration at the source; the parser still separates the parts
  rather than concatenating them, because gluing produced strings like
  ``"...reproduce the run.Let me verify..."``.

* **Model entitlement is provider state, not configuration.** A quota window
  can demote an account to a smaller model list mid-run, and the model that
  worked ten minutes ago starts returning "not supported". That is retried once
  on the provider default rather than failing the call.

* **The model listing's flags drift between releases.** v2.2.4 removed
  ``models --verbose`` and ``--refresh`` and refuses the whole command over
  either, so a listing that asked for both got nothing at all. A flag the CLI
  names as unrecognised is dropped and remembered; display names then come from
  ``opencode api model.list``, and whatever cannot be recovered is said once.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from sourcework.backends import process
from sourcework.backends.base import (
    COST_USD,
    BackendError,
    BackendRequest,
    BackendResult,
    EmptyBackendResponseError,
    LLMBackend,
    LLMUsage,
    StreamChunk,
    classify,
)

logger = logging.getLogger(__name__)

ANSWER_AGENT = "sourcework-answer"

_ANSWER_AGENT_BODY = """---
description: Single-shot answerer for SourceWork - no tools, no narration.
mode: primary
tools:
  write: false
  edit: false
  patch: false
  bash: false
  read: false
  grep: false
  glob: false
  list: false
  webfetch: false
  todowrite: false
  todoread: false
  task: false
  skill: false
---
You answer in exactly one message.

You have no tools. Never describe actions, plans, or intentions - no "Let me...",
no "I'll check...", no commentary before or after. Emit only the requested output
and nothing else. When a response format or schema is given, your entire message
must be that value alone.
"""


_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)+$")
"""``provider/model``, where the model part may itself contain slashes: a
provider that fronts other vendors' models lists ``lmstudio/openai/gpt-oss-20b``
(OpenCode splits the provider off at the first slash). A single-slash pattern
dropped those from the picker without a word."""

_UNRECOGNIZED_FLAG = re.compile(r"Unrecognized flag:\s*(--[A-Za-z0-9][\w-]*)")
"""How the CLI refuses a flag it does not have, captured from v2.2.4:
``Unrecognized flag: --verbose in command opencode models``. Only flags named
here are dropped and retried without: any other failure is not a flag problem,
and retrying it with fewer flags would only hide it."""


@dataclass
class _CliFacts:
    """What this process has learned about the installed ``opencode`` binary.

    Module-level rather than per instance because ``probe`` builds a fresh
    backend per call: kept per instance, every settings refresh would pay a
    failing subprocess and log the same complaint again.
    """

    binary: str | None = None
    """Path and mtime of the binary these facts describe. An upgrade or
    downgrade replaces the file, and the facts are relearned rather than
    carried over to a CLI that may accept the flags again."""
    refused: set[str] = field(default_factory=set)
    """``opencode models`` flags the binary rejected; no longer sent."""
    reported: set[str] = field(default_factory=set)
    """Lost capabilities already logged, so each is said once, not per call."""


_facts = _CliFacts()


def _current_facts() -> _CliFacts:
    global _facts
    path = process.which("opencode") or ""
    binary = path
    with contextlib.suppress(OSError):
        binary = f"{path}@{os.stat(path).st_mtime_ns}"
    if _facts.binary != binary:
        _facts = _CliFacts(binary=binary)
    return _facts


def _report_lost(capability: str, message: str, *args: object) -> None:
    """Warn that the installed CLI cannot do ``capability`` - once per binary."""
    facts = _current_facts()
    if capability in facts.reported:
        return
    facts.reported.add(capability)
    logger.warning(message, *args)


def _parse_plain_models(text: str) -> list[str]:
    """Bare ``opencode models`` -> ids, one ``provider/model`` per line."""
    return [line.strip() for line in text.splitlines() if _MODEL_ID.match(line.strip())]


def _parse_api_models(text: str) -> dict[str, str]:
    """``opencode api model.list`` -> ``{id: display name}``.

    Where v2 put the display name once ``models --verbose`` was gone. Keyed on
    ``providerID/id``: ``id`` is what ``opencode models`` prints and ``-m``
    takes, while ``modelID`` drops variant suffixes (``gpt-6.2-astra-fast`` has
    ``modelID`` ``gpt-6.2-astra``) and would put one name on two models.
    """
    try:
        payload = json.loads(text)
    except ValueError:
        return {}
    rows = payload.get("data") if isinstance(payload, dict) else None
    names: dict[str, str] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        provider, model, name = row.get("providerID"), row.get("id"), row.get("name")
        if all(isinstance(v, str) and v.strip() for v in (provider, model, name)):
            names[f"{provider}/{model}"] = name.strip()
    return names


def _parse_verbose_models(text: str) -> tuple[list[str], dict[str, str]]:
    """``opencode models --verbose`` -> ``(ids, {id: display name})``.

    The CLI prints one bare ``provider/model`` line followed by a pretty-printed
    JSON object per model. The JSON is brace-matched rather than assumed to be a
    fixed number of lines, because it already carries nested ``cost``/``limit``/
    ``capabilities`` objects and will grow more.
    """
    lines = text.splitlines()
    ids: list[str] = []
    names: dict[str, str] = {}
    i = 0
    while i < len(lines):
        candidate = lines[i].strip()
        if not _MODEL_ID.match(candidate):
            i += 1
            continue
        start = i + 1
        while start < len(lines) and "{" not in lines[start]:
            start += 1
        if start >= len(lines):
            break
        depth = 0
        end = start
        for k in range(start, len(lines)):
            depth += lines[k].count("{") - lines[k].count("}")
            if depth == 0:
                end = k
                break
        try:
            node = json.loads("\n".join(lines[start : end + 1]))
        except ValueError:
            node = None
        if isinstance(node, dict):
            ids.append(candidate)
            name = node.get("name")
            if isinstance(name, str) and name.strip():
                names[candidate] = name.strip()
            i = end + 1
        else:
            i += 1
    return ids, names


class OpenCodeBackend(LLMBackend):
    id = "opencode-cli"
    supports_vision = True

    def __init__(self, *, pure: bool = False) -> None:
        self.pure = pure
        """``--pure`` runs OpenCode without external plugins. Off by default
        because it also disables user-global plugins; on, it skips re-installing
        a ~60 MB plugin tree into the working directory on every single call."""
        self._catalog: tuple[list[str], dict[str, str]] | None = None
        """(ids, id -> display name), read once per instance. ``probe`` builds a
        fresh backend per call, so this is a per-probe cache that lets
        ``list_models`` and ``model_names`` share one subprocess."""
        self._refreshed = False
        """True once a call has asked OpenCode to refresh its models.dev cache,
        so the second call of the pair does not refresh twice."""

    def available(self) -> bool:
        return process.which("opencode") is not None

    def _opencode(self, *args: str) -> subprocess.CompletedProcess[str] | None:
        try:
            return subprocess.run(  # noqa: S603
                ["opencode", *args],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("opencode %s failed: %s", " ".join(args), exc)
            return None

    def _run_models(self, *flags: str) -> str | None:
        """``opencode models`` with whichever of ``flags`` the installed CLI takes.

        A flag the CLI names as unrecognised is remembered and the listing is
        retried once without it: an optional flag must not cost the whole list,
        and once known refused it is not sent again, so the failing first call
        is paid once per binary rather than on every settings refresh.
        """
        if not self.available():
            return None
        facts = _current_facts()
        wanted = [flag for flag in flags if flag not in facts.refused]
        completed = self._opencode("models", *wanted)
        if completed is not None and completed.returncode != 0:
            refused = set(_UNRECOGNIZED_FLAG.findall(completed.stderr or "")) & set(wanted)
            if refused:
                facts.refused |= refused
                logger.info("opencode models does not accept %s - listing without %s from now on",
                            ", ".join(sorted(refused)), "it" if len(refused) == 1 else "them")
                wanted = [flag for flag in wanted if flag not in refused]
                completed = self._opencode("models", *wanted)
        if completed is None:
            return None
        if completed.returncode != 0:
            logger.warning("opencode models exited %d: %s", completed.returncode,
                           (completed.stderr or "").strip()[:200])
            return None
        return completed.stdout

    def _api_names(self, ids: list[str]) -> dict[str, str]:
        """Display names from OpenCode's API, for a listing that carries none."""
        completed = self._opencode("api", "model.list")
        if completed is None:
            why = "could not run"
        elif completed.returncode != 0:
            why = f"exited {completed.returncode}: {(completed.stderr or '').strip()[:200]}"
        else:
            why = "named none of the listed models"
        listed = set(ids)
        names = {
            model: name
            for model, name in _parse_api_models(completed.stdout if completed else "").items()
            if model in listed
        }
        if not names:
            _report_lost(
                "names",
                "opencode exposes no model display names here (`opencode api model.list` %s)"
                " - models are offered by bare id only, such as %s",
                why,
                ids[0],
            )
        return names

    def _discover(self, *, refresh: bool = False) -> tuple[list[str], dict[str, str]]:
        # A refresh is honoured once per instance; the second half of the
        # (ids, names) pair reuses the result rather than re-running the CLI.
        if self._catalog is not None and not (refresh and not self._refreshed):
            return self._catalog
        self._catalog = ([], {})
        # --verbose carries the display name ("DeepSeek V4.1 Flash") beside the
        # id; without it the picker can only offer `opencode-go/deepseek-flash`,
        # which the person looking for that model has no way to recognise.
        # --refresh updates OpenCode's own models.dev cache, which is otherwise
        # what makes a just-released model invisible.
        extra = ["--refresh"] if refresh else []
        text = self._run_models("--verbose", *extra)
        self._refreshed = self._refreshed or refresh
        if refresh and "--refresh" in _current_facts().refused:
            _report_lost(
                "refresh",
                "opencode models no longer accepts --refresh - a refresh asked for here cannot"
                " update OpenCode's models.dev cache, so a model newer than that cache stays"
                " unlisted until OpenCode updates it",
            )
        ids, names = _parse_verbose_models(text or "")
        if not ids:
            # Not --verbose output: the flag was refused (v2.2.4), or a CLI too
            # old for it ignored it. Either way the same text still lists the
            # ids one per line - only the names are missing.
            ids = _parse_plain_models(text or "")
            if not ids and "--verbose" not in _current_facts().refused:
                # --verbose failed for a reason the CLI did not name as a flag
                # (an older CLI's wording), or printed a shape neither parser
                # reads: fall back to the plain, id-only listing.
                ids = _parse_plain_models(self._run_models(*extra) or "")
            names = self._api_names(ids) if ids else {}
        self._catalog = (ids, names)
        return self._catalog

    def list_models(self, *, refresh: bool = False) -> list[str]:
        """Live discovery, one ``provider/model`` per line."""
        return self._discover(refresh=refresh)[0]

    def model_names(self, *, refresh: bool = False) -> dict[str, str]:
        return self._discover(refresh=refresh)[1]

    async def generate(self, request: BackendRequest) -> BackendResult:
        cwd = process.neutral_cwd()
        with process.staged_media(request.images) if request.images else contextlib.nullcontext([]) as media:
            argv, stdin_text = self._build_argv(request, cwd, media or [])
            result = await process.run(
                argv,
                cwd=cwd,
                env=_env(request.max_tokens),
                stdin_text=stdin_text,
                timeout_s=request.timeout_s,
                on_line=_line_streamer(request.on_chunk),
            )

            parsed = parse_events(result.stdout)

            # Retry once without the model pin. Demotion is a property of the
            # account at this instant, not of the request, and losing a whole
            # extraction to it is a poor trade for a second attempt.
            if (
                (result.exit_code != 0 or parsed.error)
                and _model_rejected(parsed.error, result.stderr)
                and request.model
            ):
                logger.warning(
                    "opencode rejected model %r (tier/quota state) - retrying on provider default",
                    request.model,
                )
                fallback = _strip_flags(argv, {"-m", "--model", "--variant"})
                result = await process.run(
                    fallback,
                    cwd=cwd,
                    env=_env(request.max_tokens),
                    # The retry must carry the message the same way the first
                    # attempt did: with the prompt on stdin the copied argv has
                    # no positional at all, and OpenCode answers "You must
                    # provide a message or a command".
                    stdin_text=stdin_text,
                    timeout_s=request.timeout_s,
                    # Keep the stream on the retry too, or a demoted model makes
                    # the fallback call invisible to a watching user.
                    on_line=_line_streamer(request.on_chunk),
                )
                parsed = parse_events(result.stdout)

        if result.timed_out:
            raise BackendError(
                f"opencode-cli timed out after {request.timeout_s:.0f}s",
                backend=self.id,
                usage=parsed.usage,
            )
        if result.exit_code != 0 or parsed.error:
            detail = parsed.error or process.error_detail(result)
            # Whatever the provider processed before erroring was still billed,
            # and the stream is right here - report it rather than discard it.
            raise classify(
                f"opencode-cli failed (exit {result.exit_code}): {detail}",
                backend=self.id,
                usage=parsed.usage,
            )
        if not parsed.text.strip():
            raise EmptyBackendResponseError(
                "No assistant content in opencode-cli output", backend=self.id, usage=parsed.usage
            )
        return BackendResult(text=parsed.text, usage=parsed.usage, model=request.model)

    def _build_argv(
        self, request: BackendRequest, cwd: Path, media: list[Path]
    ) -> tuple[list[str], str | None]:
        argv = ["opencode", "run"]
        if self.pure:
            argv.append("--pure")

        message = f"SYSTEM:\n{request.system}\n\nUSER:\n{request.user}"
        stdin_text: str | None = None
        if process.exceeds_argv_limit(message):
            # `opencode run` reads the message from stdin when given no
            # positional - verified against the binary, which otherwise answers
            # "You must provide a message or a command".
            stdin_text = message
            logger.info(
                "opencode message is %d bytes - passing it on stdin (argv limit is %d)",
                len(message.encode("utf-8")),
                process.MAX_ARGV_PROMPT_BYTES,
            )
        else:
            argv.append(message)

        # Name the session ourselves. Left unset, OpenCode generates a title by
        # making a SECOND model call - its own "small" model, on its own
        # provider - for every single invocation. Observed live as
        # `agent=title small=true modelID=gpt-5.4-nano`: a nano-model call per
        # SourceWork call, spending an account nobody chose, on a title that is
        # never read because the plain-generation path never resumes a session.
        # It is also invisible to the usage ledger, which only sums the main
        # stream's step_finish events.
        argv += ["--title", "sourcework", "--format", "json"]
        if request.on_chunk is not None:
            # Without it the stream carries the answer but not the working: the
            # `reasoning` events simply never appear. Only asked for when someone
            # is watching, since it is the model's tokens either way.
            argv.append("--thinking")
        if request.model and request.model.strip():
            argv += ["-m", request.model.strip()]
        if request.effort and request.effort.strip():
            argv += ["--variant", request.effort.strip()]
        for path in media:
            argv += ["-f", str(path)]
        argv += ["--dir", str(cwd)]
        if _install_answer_agent(cwd):
            argv += ["--agent", ANSWER_AGENT]
        return argv, stdin_text


# ---------------------------------------------------------------------------
# Event stream
# ---------------------------------------------------------------------------


class ParsedRun:
    __slots__ = ("text", "error", "usage", "parts")

    def __init__(self, text: str, error: str | None, usage: LLMUsage | None, parts: list[str]):
        self.text = text
        self.error = error
        self.usage = usage
        self.parts = parts


def parse_events(stdout: str | None) -> ParsedRun:
    """Fold the NDJSON event stream into text, an error and a usage total."""
    parts: list[str] = []
    error: str | None = None
    totals = LLMUsage(cost=0.0, cost_unit=COST_USD)
    saw_usage = False

    for line in (stdout or "").splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            event = json.loads(stripped)
        except ValueError:
            continue  # non-JSON noise between events
        if not isinstance(event, dict):
            continue

        type_ = event.get("type", "")
        part = event.get("part") if isinstance(event.get("part"), dict) else event

        if type_ == "text":
            text = str(part.get("text") or "")
            if text.strip():
                parts.append(text)
        elif type_ == "error":
            err = event.get("error") or {}
            data = err.get("data") if isinstance(err, dict) else {}
            error = str(
                (data or {}).get("message")
                or (err.get("name") if isinstance(err, dict) else None)
                or "unknown opencode error"
            )
        elif type_ == "step_finish":
            saw_usage = True
            totals = _accumulate(totals, part)

    # The answer is the LAST block when it stands alone as a complete JSON
    # value; anything before it was narration. Any other shape keeps every
    # part, joined with a newline so the pieces stay separable instead of
    # running together mid-sentence.
    if len(parts) > 1 and _looks_like_complete_json(parts[-1]):
        text = parts[-1]
    else:
        text = "\n".join(parts)

    return ParsedRun(text=text, error=error, usage=totals if saw_usage else None, parts=parts)


def _accumulate(totals: LLMUsage, part: dict) -> LLMUsage:
    tokens = part.get("tokens") or {}
    cache = tokens.get("cache") or {} if isinstance(tokens, dict) else {}

    def bump(current: int | None, value: object) -> int | None:
        if not isinstance(value, (int, float)):
            return current
        return (current or 0) + int(value)

    totals.input_tokens = bump(totals.input_tokens, tokens.get("input"))
    totals.output_tokens = bump(totals.output_tokens, tokens.get("output"))
    totals.reasoning_tokens = bump(totals.reasoning_tokens, tokens.get("reasoning"))
    totals.cache_read_tokens = bump(totals.cache_read_tokens, cache.get("read"))
    totals.cache_write_tokens = bump(totals.cache_write_tokens, cache.get("write"))
    if isinstance(part.get("cost"), (int, float)):
        totals.cost = (totals.cost or 0.0) + float(part["cost"])
    return totals


def _looks_like_complete_json(text: str) -> bool:
    candidate = text.strip()
    if not candidate.startswith(("{", "[")):
        return False
    try:
        json.loads(candidate)
    except ValueError:
        return False
    return True


def _model_rejected(error: str | None, stderr: str | None) -> bool:
    blob = f"{error or ''} {stderr or ''}".lower()
    return "not supported" in blob or "unknown model" in blob or "model not found" in blob


def _strip_flags(argv: list[str], flags: set[str]) -> list[str]:
    out: list[str] = []
    skip = False
    for arg in argv:
        if skip:
            skip = False
            continue
        if arg in flags:
            skip = True
            continue
        out.append(arg)
    return out


def _env(max_tokens: int | None) -> dict[str, str]:
    """Environment overrides. All of them are defaults a caller can override.

    ``OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX`` matters most: OpenCode computes
    ``min(model.limit.output, this)``, so a high sentinel falls through to the
    model's real ceiling instead of OpenCode's 32k default - which is what stops
    a large requirement set truncating mid-JSON. The two disable flags are pure
    cost on a pipeline making hundreds of calls, and a network dependency in the
    middle of a run.
    """
    return {
        "OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX": str(max(max_tokens or 0, 1_000_000)),
        "OPENCODE_DISABLE_AUTOUPDATE": "true",
        "OPENCODE_DISABLE_LSP_DOWNLOAD": "true",
    }


def _install_answer_agent(cwd: Path) -> bool:
    """Write the tool-less agent definition into the scratch project.

    Best effort: without the file ``--agent`` would fail the call outright, so a
    failure here just means keeping OpenCode's default behaviour.
    """
    try:
        directory = cwd / ".opencode" / "agent"
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{ANSWER_AGENT}.md"
        # Rewrite only on change - this runs on every single call.
        if not target.exists() or target.read_text(encoding="utf-8") != _ANSWER_AGENT_BODY:
            target.write_text(_ANSWER_AGENT_BODY, encoding="utf-8")
        return True
    except OSError as exc:
        # Not debug: without this file OpenCode's narration can be glued into
        # the JSON an agent parses, which is exactly what the agent prevents.
        logger.warning("could not install the opencode no-narration agent: %s", exc)
        return False


def _line_streamer(on_chunk):  # noqa: ANN001, ANN202
    """Turn OpenCode's NDJSON into normalised chunks, one line at a time."""
    if on_chunk is None:
        return None

    def handle(line: str) -> None:
        line = line.strip()
        if not line.startswith("{"):
            return
        try:
            event = json.loads(line)
        except ValueError:
            return
        kind = {"reasoning": "reasoning", "text": "text"}.get(event.get("type"))
        if not kind:
            return
        part = event.get("part") if isinstance(event.get("part"), dict) else event
        text = str(part.get("text") or "")
        if text:
            on_chunk(StreamChunk(kind=kind, text=text))

    return handle
