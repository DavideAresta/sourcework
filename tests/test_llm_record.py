"""Every run records the model configuration it actually used."""

from __future__ import annotations

import json
import zipfile
from io import BytesIO
from types import SimpleNamespace

from sourcework import audit
from sourcework.agents.orchestrator import pipeline
from sourcework.config import LLMOverrides
from sourcework.models import (
    Evidence,
    ExtractionResult,
    InputRef,
    Modality,
    PRDDocument,
    PRDRequest,
    RequirementSet,
    SourceDocument,
)
from sourcework.ui.store import Run, now_iso


class Pool:
    """Answers every stage with the least that lets a run finish."""

    usage = SimpleNamespace(as_dict=dict)

    async def discover(self) -> dict[str, list[str]]:
        return {"ingestion": ["extract_document"], "requirements": ["analyse_requirements"],
                "writer": ["write_prd"]}

    async def call(self, agent, skill, payload, on_progress=None):  # noqa: ANN001, ANN201
        if skill == "extract_document":
            source = SourceDocument(id="s", uri="inline:n", title="N", modality=Modality.FREETEXT)
            return ExtractionResult(source=source, evidence=[Evidence(
                id="e", source_id="s", modality=Modality.FREETEXT, text="t", locator="n",
            )]).model_dump(mode="json")
        if skill == "analyse_requirements":
            return RequirementSet().model_dump(mode="json")
        return {"prd": PRDDocument(title="T").model_dump(mode="json"),
                "markdown": "# T", "confluence_storage": "<p>T</p>"}


def _request(llm: LLMOverrides | None = None) -> PRDRequest:
    return PRDRequest(
        title="T", inputs=[InputRef(uri="inline:n", text="t", title="N")], review_rounds=0, llm=llm
    )


async def test_a_run_on_the_configured_default_records_what_that_default_was():
    """"(configured default)" was the whole record, and it stopped meaning
    anything the first time somebody changed the settings after the run."""
    result = await pipeline.run(_request(), Pool())

    llm = result.stats["llm"]
    assert llm["backend"] == "stub"  # what the suite's settings resolve to
    assert llm["source"] == "settings"
    assert set(llm["models"]) == {"default", "reasoning", "vision", "critic"}


async def test_a_run_that_chose_its_model_records_the_choice_resolved():
    overrides = LLMOverrides(
        backend="claude-code",
        models={"reasoning": "opus"},
        failover_order=["copilot-cli"],
        effort="high",
    )
    result = await pipeline.run(_request(overrides), Pool())

    llm = result.stats["llm"]
    assert (llm["backend"], llm["source"], llm["effort"], llm["failover"]) == (
        "claude-code", "run", "high", ["copilot-cli"]
    )
    assert llm["models"]["reasoning"] == "opus"
    # The roles nobody picked are recorded as what they resolved to - the
    # backend's configured defaults - which is the part the request never held.
    assert set(llm["models"]) == {"default", "reasoning", "vision", "critic"}


def test_a_role_left_to_the_backend_reads_as_its_default_not_as_a_blank():
    line = pipeline.describe_llm({
        "backend": "llama-cpp", "source": "settings",
        "models": {"default": None, "reasoning": "qwen3-32b"}, "effort": None, "failover": [],
    })

    assert line == (
        "llama-cpp (configured default); default backend default, reasoning qwen3-32b; "
        "effort model default; failover none"
    )


async def test_a_running_run_says_what_it_runs_on_before_reading_anything():
    """The structured record arrives with the result, minutes later. The line
    is what a run in progress shows, so it has to come before the first model
    call, not after."""
    told: list[str] = []

    async def notify(message: str) -> None:
        told.append(message)

    overrides = LLMOverrides(backend="claude-code", models={"reasoning": "opus"})
    await pipeline.run(_request(overrides), Pool(), notify=notify)

    line = next(m for m in told if m.startswith("Models: "))
    assert "claude-code (chosen for this run)" in line
    assert "reasoning opus" in line
    assert told.index(line) < next(i for i, m in enumerate(told) if m.startswith("Ingesting"))


def _finished_run(stats: dict) -> Run:
    return Run(
        id="r1", title="T", status="ok", created_at=now_iso(), finished_at=now_iso(),
        request={"title": "T"},
        result={"markdown": "# T", "prd": {"title": "T"}, "stats": stats},
    )


def test_the_history_names_the_backend_a_run_resolved_to():
    run = _finished_run({"llm": {"backend": "claude-code", "models": {}}})

    assert run.summary()["backend"] == "claude-code"


def test_a_run_from_before_the_record_still_says_configured_default():
    assert _finished_run({}).summary()["backend"] == "(configured default)"


def test_the_audit_manifest_names_the_models_that_produced_the_document():
    """The bundle exists to say what produced a document. It said
    "(configured default)" and an empty model map for every run that did not
    pick its own - which is most of them."""
    llm = {"backend": "claude-code", "source": "settings",
           "models": {"reasoning": "opus"}, "effort": None, "failover": []}
    bundle = audit.build_bundle(_finished_run({"llm": llm}))
    with zipfile.ZipFile(BytesIO(bundle)) as z:
        manifest = json.loads(z.read("manifest.json"))

    assert manifest["backend"] == "claude-code"
    assert manifest["models"] == {"reasoning": "opus"}
    assert manifest["llm"] == llm
