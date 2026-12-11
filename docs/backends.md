# Backends, models and configuration

An agent calls `llm.structured(...)`. What sits behind that is configuration:

| Backend | How | Auth |
|---|---|---|
| `litellm` | HTTPS to a hosted API | provider credentials |
| `azure` | Azure OpenAI via LiteLLM | `AZURE_API_KEY`/`AZURE_API_BASE`/`AZURE_API_VERSION` |
| `bedrock` | AWS Bedrock via LiteLLM | `AWS_REGION_NAME` + access/secret keys |
| `vertex-ai` | Google Vertex AI via LiteLLM | `GOOGLE_APPLICATION_CREDENTIALS` + project/region |
| `openai` | OpenAI via LiteLLM | `OPENAI_API_KEY` |
| `claude-code` | `claude -p --output-format json` | the CLI's own login (`claude auth login`) |
| `opencode-cli` | `opencode run --format json` | OpenCode's provider config |
| `copilot-cli` | `copilot -p --output-format json` | `copilot login` |
| `codex-cli` | `codex exec --json` | `codex login` |
| `agy-cli` | `agy --print --output-format json` | its own sign-in |

**Which backends a distribution offers differs.** The local distribution offers
everything above — the hosted API backends *and* the CLIs, side by side, since a
CLI you are signed into needs no key plumbed through SourceWork. The hosted
distribution offers the API backends only: it has no CLIs, no local
`llama-server`, and no developer logins to lean on. Its settings page serves
the same allow-list filtered down to `litellm`/`azure`/`bedrock`/`vertex-ai`/
`openai`, so a tenant cannot even save a CLI backend by posting it by hand —
the value is dropped, not stored.

The five CLI backends carry **their own** authentication, so if you are signed
into one of those tools the entire pipeline runs on that subscription with no
key plumbed through SourceWork:

```bash
SOURCEWORK_LLM__BACKEND=claude-code
SOURCEWORK_LLM__CLAUDE_CODE_MODELS__DEFAULT=haiku
SOURCEWORK_LLM__CLAUDE_CODE_MODELS__REASONING=sonnet
```

SourceWork never manages that login, so it can lapse under a running mesh.
When the `claude` CLI has no usable login, the run report says
`claude-code is not signed in (…)` with the CLI's own reason and tells you to
run `claude auth login`; the call moves on to the next backend in the failover
order, if there is one.

The claude-code model picker is live when it can be: with `ANTHROPIC_API_KEY`
set, the settings page lists the account's models from Anthropic's models
endpoint, so a model released yesterday is offered tomorrow. Without a key it
falls back to the aliases (`default`/`opus`/`sonnet`/`haiku`, which resolve to
each tier's latest build inside the CLI) plus the current pinned generation.

```bash
sourcework backends          # what is usable here
sourcework backends --check  # actually call each one (spends real quota)
```

They are driven as *generation* backends, not agents: no tools, no MCP servers,
no narration, one turn, answer only. A coding CLI left to its own devices works
the question agentically and glues its reasoning onto the reply an agent is
about to parse as JSON. Costs what you would expect — the same eight-agent run
takes ~14 minutes on a CLI backend against a couple of minutes on an API,
because every call starts a process.

**Failover.** When a backend hits a usage limit — or exits cleanly having said
nothing — the call moves on rather than failing:

```bash
SOURCEWORK_LLM__FAILOVER_ORDER=claude-code,opencode-cli,litellm
```

The model does *not* travel with it. `opencode-go/glm-5` means something to
OpenCode and nothing to the `claude` CLI, so each backend uses the model
configured for it, or its own default.

**Images pick the backend.** A call carrying images only considers backends
that can transport them. A text-only backend handed an image does not error, it
answers about nothing.


## Watching the model work

A run takes minutes, and a progress log tells you *which stage* is slow, never
*why*. The coding CLIs narrate themselves — the reasoning, then the answer
forming — and a run opened in the browser gets that narration live, tagged with
the agent that produced it.

What you actually see depends on the backend, and the difference is the
provider's, not ours:

| Backend | Reasoning | Answer |
|---|---|---|
| `opencode-cli` | **yes** — real text, arriving before the answer | complete, when the call ends |
| `copilot-cli` | **yes on OpenAI models** — token by token, via `--enable-reasoning-summaries`. An Anthropic model behind Copilot returns it encrypted instead | token by token |
| `claude-code` | no — thinking blocks arrive with `thinking: ""` and the content only present as an encrypted signature. The panel shows a live token estimate instead | **token by token** |
| `codex-cli` | yes — reasoning items as they complete. Costs **no extra flag**: `--json` is already how the answer is parsed | token by token |
| `agy-cli` | yes — `text_delta` events under `--output-format stream-json` | token by token |
| `litellm` | not streamed — the API path answers in one response | — |

Reasoning only appears when the model actually does some: a trivial question
answered at `--effort high` produces none, on any of them.

Two deliberate choices:

- **Opt-in, per run.** Narration costs a different output format on
  `claude-code` and a `--thinking` flag on `opencode-cli`, so the mesh's own
  internal calls do not ask for it. A run started from the UI does.
- **Never stored.** It is megabytes per run, nothing cites it, and every stored
  event rewrites the run record. Reload a finished run and the panel is empty —
  the PRD is the artifact, this was the model getting there.


## Configuration

All via env (`SOURCEWORK_` prefix, `__` nesting) — see `.env.example`.

**Models** are routed per role so you spend where it matters, and configured
per backend because a model id from one backend is nonsense to another:

```bash
# litellm — any LiteLLM provider: openai/…, azure/…, bedrock/…, vertex_ai/…, ollama/…
SOURCEWORK_LLM__REASONING_MODEL=anthropic/claude-opus-5      # analyst, writer
SOURCEWORK_LLM__DEFAULT_MODEL=anthropic/claude-sonnet-5      # extraction
SOURCEWORK_LLM__VISION_MODEL=anthropic/claude-sonnet-5       # images
SOURCEWORK_LLM__CRITIC_MODEL=anthropic/claude-opus-5         # the adversarial review
SOURCEWORK_LLM__FAST_MODEL=anthropic/claude-haiku-4-5

# azure — the model id is your deployment name
SOURCEWORK_LLM__BACKEND=azure
SOURCEWORK_LLM__AZURE_MODELS__REASONING=azure/gpt-5.4
AZURE_API_KEY=…  AZURE_API_BASE=https://<resource>.openai.azure.com/

# bedrock — AWS model ids
SOURCEWORK_LLM__BACKEND=bedrock
SOURCEWORK_LLM__BEDROCK_MODELS__REASONING=bedrock/anthropic.claude-sonnet-5-v1
AWS_REGION_NAME=eu-west-1  AWS_ACCESS_KEY_ID=…  AWS_SECRET_ACCESS_KEY=…

# per CLI backend
SOURCEWORK_LLM__CLAUDE_CODE_MODELS__REASONING=sonnet
SOURCEWORK_LLM__OPENCODE_MODELS__DEFAULT=opencode/claude-haiku-4-5
SOURCEWORK_LLM__COPILOT_MODELS__DEFAULT=auto
SOURCEWORK_LLM__COPILOT_PROFILE=ArestaDav
# Optional profile-home override from the shell environment:
# COPILOT_HOME_ARESTADAV=/home/you/.copilot-ArestaDav
```

Anything unset means "let that backend pick its own default". Point
`SOURCEWORK_LLM__API_BASE` at a gateway for the litellm path. No code changes.

The named provider backends differ from `litellm` in exactly two ways: their
credentials are their own fields (so the settings page can show them
individually), and their profiles do not pre-fill model ids — a deployment name
only the operator knows is not something a preset can say anything true about.
`openai` is the exception, because its ids are portable.

**Usage** — every call records what the backend reported (tokens, cache hits,
cost) into a per-process ledger. Costs are kept apart by unit: Claude Code
reports what tokens *would* have cost on the API, Copilot reports converted
credits, LiteLLM reports the provider's own figure. Adding those together
produces a number that means nothing.

**Confluence** — on Cloud, an unscoped API token → `base_url` is
`https://<site>.atlassian.net/wiki`; a scoped token → it must be
`https://api.atlassian.com/ex/confluence/<cloudId>/wiki`. On Data Center (or
Server), `base_url` is the address you browse, context path included, and
`API_TOKEN` is a personal access token (Confluence 7.9 or later) sent as
`Bearer`; `EMAIL` is unused. `DEPLOYMENT=auto` picks Cloud for `*.atlassian.net`
and `api.atlassian.com` and Data Center for anything else — set it to `cloud`
for a Cloud site on a custom domain. Page URLs on the configured host are routed
to the Confluence agent, so a Data Center link works as an input like a
`confluence://` one does; a `/display/SPACE/Title` link names no page id and is
refused with a pointer to the `viewpage.action?pageId=` form. Only the
Confluence agent ever sees the credentials.

**Inter-agent auth** — set `SOURCEWORK_SECURITY__ENFORCE=1` and every agent
declares an `apiKey` security scheme on its card and rejects unauthenticated
calls.
