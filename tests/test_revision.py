"""A revision that fails costs the revision, not the run."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from sourcework.a2a_common import RemoteAgentError
from sourcework.agents.orchestrator import pipeline
from sourcework.models import (
    Evidence,
    ExtractionResult,
    InputRef,
    Modality,
    PRDDocument,
    PRDRequest,
    RequirementSet,
    ReviewFinding,
    ReviewReport,
    Severity,
    SourceDocument,
)


class RevisionPool:
    """Answers every stage, numbering drafts, and fails the call it is told to.

    ``fail`` names a skill and the zero-based call of it that dies, so
    ``("write_prd", 1)`` is the revision and ``("write_prd", 0)`` the first
    draft. Every review asks for a revision, so a run always reaches round 1.
    """

    def __init__(self, *, fail: tuple[str, int] | None = None) -> None:
        self.fail = fail
        self.counts: dict[str, int] = {}
        self.usage = SimpleNamespace(as_dict=dict)

    async def discover(self) -> dict[str, list[str]]:
        return {
            "ingestion": ["extract_document"],
            "requirements": ["analyse_requirements"],
            "writer": ["write_prd"],
            "critic": ["review_prd"],
        }

    async def call(self, agent: str, skill: str, payload, on_progress=None):  # noqa: ANN001
        nth = self.counts.get(skill, 0)
        self.counts[skill] = nth + 1
        if self.fail == (skill, nth):
            raise RemoteAgentError(agent, skill, "claude-code timed out after 600s")
        if skill == "extract_document":
            source = SourceDocument(
                id="src-1", uri="inline:note", title="Note", modality=Modality.FREETEXT
            )
            return ExtractionResult(
                source=source,
                evidence=[Evidence(
                    id="ev-1", source_id="src-1", modality=Modality.FREETEXT,
                    text="Returns must be free.", locator="note",
                )],
            ).model_dump(mode="json")
        if skill == "analyse_requirements":
            return RequirementSet().model_dump(mode="json")
        if skill == "write_prd":
            prd = PRDDocument(title="Returns", summary=f"draft {nth}")
            return {
                "prd": prd.model_dump(mode="json"),
                "markdown": f"# draft {nth}",
                "confluence_storage": f"<p>draft {nth}</p>",
            }
        if skill == "review_prd":
            report = ReviewReport(findings=[ReviewFinding(
                severity=Severity.MAJOR, category="ambiguous", location="Summary",
                detail=f"review {nth} wants another pass",
            )])
            return {"report": report.model_dump(mode="json"), "verdict": "needs_revision"}
        raise AssertionError(f"unexpected call to {skill}")


def _request() -> PRDRequest:
    return PRDRequest(
        title="Returns",
        inputs=[InputRef(uri="inline:note", text="Returns must be free.", title="Note")],
        review_rounds=1,
    )


async def test_a_revision_that_times_out_ships_the_reviewed_draft_instead_of_nothing():
    """The failure this exists for: claude-code took 613s over a 600s limit on
    the revision, and the run died one call from the end - discarding a
    complete first draft and a ten-minute review that were already paid for."""
    pool = RevisionPool(fail=("write_prd", 1))

    result = await pipeline.run(_request(), pool)

    assert result.prd.summary == "draft 0"
    assert result.review is not None
    assert result.review.findings[0].detail == "review 0 wants another pass"
    assert any(
        "revision round 1 (writer)" in f and "timed out" in f for f in result.stats["failures"]
    )


async def test_a_revised_draft_nobody_reviewed_does_not_ship_under_the_old_verdict():
    """When the critic dies on the revision, the newest draft has no review of
    its own. Attaching round 0's would print findings about text the document no
    longer contains, so the pair that belongs together ships instead."""
    pool = RevisionPool(fail=("review_prd", 1))

    result = await pipeline.run(_request(), pool)

    assert result.prd.summary == "draft 0"
    assert result.review.findings[0].detail == "review 0 wants another pass"
    assert any("revision round 1 (critic)" in f for f in result.stats["failures"])


async def test_the_shipped_fallback_carries_its_review_in_the_rendered_document():
    """The renderers run after the loop on whichever pair survived, so the
    markdown a reader downloads matches the draft and verdict in the result."""
    pool = RevisionPool(fail=("write_prd", 1))

    result = await pipeline.run(_request(), pool)

    assert "draft 0" in result.markdown
    assert "review 0 wants another pass" in result.markdown


@pytest.mark.parametrize("fail", [("write_prd", 0), ("review_prd", 0)])
async def test_a_first_round_failure_still_fails_the_run(fail):
    """Before anything has been reviewed there is no self-consistent document to
    fall back to, and shipping an unreviewed draft as if it were the result is
    the quiet degradation this project treats as a defect."""
    with pytest.raises(RemoteAgentError, match="timed out"):
        await pipeline.run(_request(), RevisionPool(fail=fail))
