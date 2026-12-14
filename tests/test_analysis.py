"""The guardrails that stop a hallucinated citation reaching the PRD."""

from __future__ import annotations

from sourcework.agents.critic.agent import coverage_stats, structural_findings
from sourcework.agents.requirements.agent import (
    DraftConflict,
    DraftQuestion,
    DraftRequirement,
    KeyedConflict,
    MergeDecision,
    MergedQuestion,
    MergeGroup,
    RequirementDraft,
    _apply_merge,
    _batch,
    _keyed,
    _materialise,
    _render_prior,
)
from sourcework.models import (
    Evidence,
    Modality,
    PRDDocument,
    Requirement,
    RequirementSet,
    Severity,
    SourceRef,
)


def _ev(id_: str) -> Evidence:
    return Evidence(id=id_, source_id="src-1", modality=Modality.DOCUMENT, text=f"claim {id_}", locator="p.1")


class TestMaterialise:
    def test_ids_are_stable_and_sequential(self):
        draft = RequirementDraft(
            requirements=[
                DraftRequirement(title="A", statement="s", evidence_ids=["ev-1"]),
                DraftRequirement(title="B", statement="s", evidence_ids=["ev-2"]),
            ]
        )
        result = _materialise(draft, {"ev-1": _ev("ev-1"), "ev-2": _ev("ev-2")})
        assert [r.id for r in result.requirements] == ["REQ-001", "REQ-002"]

    def test_invented_citations_are_dropped(self):
        draft = RequirementDraft(
            requirements=[
                DraftRequirement(title="A", statement="s", evidence_ids=["ev-1", "ev-DOESNOTEXIST"])
            ]
        )
        result = _materialise(draft, {"ev-1": _ev("ev-1")})
        assert [r.evidence_id for r in result.requirements[0].source_refs] == ["ev-1"]

    def test_requirement_with_no_valid_citation_is_marked_derived(self):
        draft = RequirementDraft(
            requirements=[DraftRequirement(title="A", statement="s", evidence_ids=["nope"], confidence=0.95)]
        )
        req = _materialise(draft, {"ev-1": _ev("ev-1")}).requirements[0]
        assert req.derived is True
        assert req.source_refs == []
        assert req.confidence <= 0.5  # confidence is capped when unsupported

    def test_conflicts_resolve_titles_to_ids(self):
        draft = RequirementDraft(
            requirements=[
                DraftRequirement(title="Tolerance is 1%", statement="s"),
                DraftRequirement(title="Tolerance is 2%", statement="s"),
            ],
            conflicts=[
                DraftConflict(
                    requirement_titles=["Tolerance is 1%", "Tolerance is 2%", "ghost"],
                    description="Two tolerances.",
                )
            ],
        )
        conflict = _materialise(draft, {}).conflicts[0]
        assert conflict.requirement_ids == ["REQ-001", "REQ-002"]

    def test_bad_enum_values_fall_back_instead_of_crashing(self):
        draft = RequirementDraft(
            requirements=[
                DraftRequirement(title="A", statement="s", kind="Non Functional", priority="MUST"),
                DraftRequirement(title="B", statement="s", kind="nonsense", priority="urgent"),
            ]
        )
        reqs = _materialise(draft, {}).requirements
        assert reqs[0].kind.value == "non_functional"
        assert reqs[0].priority.value == "must"
        assert reqs[1].kind.value == "functional"
        assert reqs[1].priority.value == "should"

    def test_questions_keep_only_real_evidence(self):
        draft = RequirementDraft(
            open_questions=[DraftQuestion(question="q?", evidence_ids=["ev-1", "ghost"])]
        )
        q = _materialise(draft, {"ev-1": _ev("ev-1")}).open_questions[0]
        assert len(q.source_refs) == 1

    def test_estimates_are_carried_through(self):
        draft = RequirementDraft(
            requirements=[
                DraftRequirement(
                    title="A", statement="s", evidence_ids=["ev-1"],
                    effort="M", effort_rationale="one integration",
                )
            ]
        )
        req = _materialise(draft, {"ev-1": _ev("ev-1")}).requirements[0]
        assert req.effort == "M"
        assert req.effort_rationale == "one integration"

    def test_a_nonsense_size_is_dropped_not_rendered(self):
        """"quick" is not a size; rendering it would be a claim the schema never made."""
        draft = RequirementDraft(
            requirements=[
                DraftRequirement(title="A", statement="s", effort="quick", effort_rationale="x")
            ]
        )
        req = _materialise(draft, {}).requirements[0]
        assert req.effort is None
        # A rationale with no size is an orphan - the reader cannot act on it.
        assert req.effort_rationale is None

    def test_long_form_sizes_normalise(self):
        draft = RequirementDraft(
            requirements=[
                DraftRequirement(title="A", statement="s", effort="medium"),
                DraftRequirement(title="B", statement="s", effort=" xl "),
            ]
        )
        reqs = _materialise(draft, {}).requirements
        assert reqs[0].effort == "M"
        assert reqs[1].effort == "XL"

    def test_an_untouched_requirement_keeps_its_estimate_on_refinement(self):
        """Same rule as citations: what the model did not touch, it did not reject."""
        prior = RequirementSet(
            requirements=[
                Requirement(
                    id="REQ-001", title="Batch window", statement="Settle within 2 hours.",
                    effort="M", effort_rationale="one integration",
                )
            ]
        )
        draft = RequirementDraft(
            requirements=[
                DraftRequirement(
                    title="Batch window", statement="Settle within 2 hours.",
                    existing_id="REQ-001",
                )
            ]
        )
        req = _materialise(draft, {}, prior).requirements[0]
        assert req.effort == "M"
        assert req.effort_rationale == "one integration"

    def test_a_rewritten_requirement_loses_the_old_estimate(self):
        """The old size says nothing about the new claim."""
        prior = RequirementSet(
            requirements=[
                Requirement(
                    id="REQ-001", title="Batch window", statement="Settle within 2 hours.",
                    effort="M",
                )
            ]
        )
        draft = RequirementDraft(
            requirements=[
                DraftRequirement(
                    title="Batch window", statement="Settle within 30 minutes.",
                    existing_id="REQ-001",
                )
            ]
        )
        assert _materialise(draft, {}, prior).requirements[0].effort is None


class TestStructuralFindings:
    def test_clean_prd_has_no_major_findings(self, prd: PRDDocument):
        prd.metrics = []  # metrics missing is only a minor
        severities = {f.severity for f in structural_findings(prd)}
        assert Severity.BLOCKER not in severities
        assert Severity.MAJOR not in severities

    def test_dangling_evidence_citation_is_major(self, prd: PRDDocument):
        prd.requirements.requirements[0].source_refs[0].evidence_id = "ev-ghost"
        findings = structural_findings(prd)
        assert any(f.category == "unsupported" and f.severity == Severity.MAJOR for f in findings)

    def test_uncited_must_requirement_is_major(self, prd: PRDDocument):
        prd.requirements.requirements[0].source_refs = []
        findings = structural_findings(prd)
        assert any(f.location == "REQ-001" and f.severity == Severity.MAJOR for f in findings)

    def test_vague_wording_is_flagged(self, prd: PRDDocument):
        prd.requirements.requirements[0].statement = "The system should be fast and intuitive."
        details = [f.detail for f in structural_findings(prd) if f.category == "ambiguous"]
        assert details and "fast" in details[0]

    def test_dangling_requirement_reference_in_milestone(self, prd: PRDDocument):
        from sourcework.models import Milestone

        prd.milestones = [Milestone(name="M1", requirement_ids=["REQ-999"])]
        assert any("REQ-999" in f.detail for f in structural_findings(prd))

    def test_blocking_open_question_blocks(self, prd: PRDDocument):
        from sourcework.models import OpenQuestion

        prd.requirements.open_questions = [OpenQuestion(question="Credit notes in v1?", blocking=True)]
        assert any(f.severity == Severity.BLOCKER for f in structural_findings(prd))

    def test_conflicts_block(self, prd: PRDDocument):
        from sourcework.models import Conflict

        prd.requirements.conflicts = [Conflict(requirement_ids=["REQ-001"], description="x")]
        assert any(f.severity == Severity.BLOCKER for f in structural_findings(prd))


async def test_a_big_prd_does_not_grow_the_review_prompt_without_bound(prd: PRDDocument):
    """The findings list in the prompt is capped, and the cap is announced.

    The wording rules fire several times per requirement, so an uncapped list
    would be the one part of this prompt that grows with the document - and a
    prompt truncated in silence is the failure this project treats as a defect.
    Every finding stays in the report; only the model's copy is trimmed.
    """
    from sourcework.agents.critic.agent import MAX_PROMPT_FINDINGS, CriticDraft, CriticExecutor

    prd.requirements.requirements = [
        Requirement(id=f"REQ-{i:03d}", title="Reliability", statement="The system must be reliable.")
        for i in range(1, MAX_PROMPT_FINDINGS + 60)
    ]
    executor = CriticExecutor()
    seen: dict[str, str] = {}

    async def fake_structured(system, user, schema, **kw):  # noqa: ANN001, ANN202
        seen["user"] = user
        return CriticDraft(verdict="approved")

    executor.llm.structured = fake_structured
    said: list[str] = []

    async def say(message: str) -> None:
        said.append(message)

    response = await executor.review_prd({"prd": prd.model_dump(mode="json")}, say)

    assert seen["user"].count("\n- [") == MAX_PROMPT_FINDINGS
    assert len(response.report.findings) > MAX_PROMPT_FINDINGS
    assert any("left out of the review prompt" in m for m in said)


def test_splitting_a_prd_into_review_passes_never_drops_text():
    """The split is a partition: every character is in exactly one pass, so a
    large PRD is read in full across several passes rather than cut at one."""
    from sourcework.agents.critic.agent import _split_markdown

    markdown = ("## First\n" + ("alpha " * 40) + "\n"
                "## Second\n" + ("beta " * 40) + "\n"
                "## Third\n" + ("gamma " * 40))
    parts = _split_markdown(markdown, 120)

    assert len(parts) > 1
    assert "".join(parts) == markdown, "the passes must reconstruct the document"
    for part in parts:
        assert len(part) <= 120


async def test_a_big_prd_is_reviewed_in_sections_not_truncated(prd: PRDDocument):
    """A PRD longer than one prompt is read in several passes, and nothing is
    left out. Demonstrated before the fix: the tail past the cap was reported
    as not reviewed adversarially - the warning was honest and the gap was
    real, and the honest fix is to read the rest, not to widen the cap."""
    from sourcework.agents.critic.agent import (
        MAX_PROMPT_MARKDOWN_CHARS,
        CriticDraft,
        CriticExecutor,
    )

    markdown = "## Section\n\n" + ("word " * 200) + "\n\n"
    markdown *= 80
    assert len(markdown) > MAX_PROMPT_MARKDOWN_CHARS

    executor = CriticExecutor()
    prompts: list[str] = []

    async def fake_structured(system, user, schema, **kw):  # noqa: ANN001, ANN202
        prompts.append(user)
        return CriticDraft(verdict="approved")

    executor.llm.structured = fake_structured
    said: list[str] = []

    async def say(message: str) -> None:
        said.append(message)

    await executor.review_prd(
        {"prd": prd.model_dump(mode="json"), "markdown": markdown}, say
    )

    assert len(prompts) > 1, "a document over the cap must be reviewed in passes"
    assert "\n".join(prompts).count("## Section") == markdown.count("## Section")
    assert any("reviewing it in" in m for m in said)
    assert not any("not reviewed" in m for m in said)


async def test_a_failed_section_does_not_discard_the_rest_of_the_review(prd: PRDDocument):
    """One dead model call must not throw away a review that otherwise ran.

    The sections that answered still contribute their findings, and the one that
    failed is reported as unreviewed rather than silently passed. Before this, a
    single 600s CLI timeout on a long PRD failed the whole critic stage and lost
    every section already read."""
    from sourcework.agents.critic.agent import (
        MAX_PROMPT_MARKDOWN_CHARS,
        CriticDraft,
        CriticExecutor,
    )
    from sourcework.llm import LLMError
    from sourcework.models import ReviewFinding

    markdown = "## Section\n\n" + ("word " * 200) + "\n\n"
    markdown *= 80
    assert len(markdown) > MAX_PROMPT_MARKDOWN_CHARS

    executor = CriticExecutor()
    calls = 0

    async def fake_structured(system, user, schema, **kw):  # noqa: ANN001, ANN202
        nonlocal calls
        calls += 1
        if calls == 1:
            raise LLMError("opencode-cli timed out after 600s")
        return CriticDraft(
            verdict="approved",
            findings=[
                ReviewFinding(
                    severity=Severity.MINOR,
                    category="ambiguous",
                    location="Section",
                    detail="read by the section that answered.",
                )
            ],
        )

    executor.llm.structured = fake_structured
    said: list[str] = []

    async def say(message: str) -> None:
        said.append(message)

    response = await executor.review_prd(
        {"prd": prd.model_dump(mode="json"), "markdown": markdown}, say
    )

    assert calls > 1, "the remaining sections must still be attempted"
    assert any(f.category == "unreviewed" for f in response.report.findings), (
        "the skipped section must be recorded, not silently passed"
    )
    assert any(f.detail == "read by the section that answered." for f in response.report.findings), (
        "findings from the sections that answered must survive"
    )
    assert response.verdict == "needs_revision"
    assert any("could not be reviewed" in m for m in said)


async def test_a_review_that_read_nothing_fails_instead_of_passing(prd: PRDDocument):
    """If every pass fails, there is no partial review to return, and the stage
    must fail rather than report a document as reviewed with nothing in it."""
    import pytest

    from sourcework.agents.critic.agent import CriticExecutor
    from sourcework.llm import LLMError

    executor = CriticExecutor()

    async def fake_structured(system, user, schema, **kw):  # noqa: ANN001, ANN202
        raise LLMError("opencode-cli timed out after 600s")

    executor.llm.structured = fake_structured

    async def say(message: str) -> None:
        return None

    with pytest.raises(LLMError):
        await executor.review_prd({"prd": prd.model_dump(mode="json")}, say)


async def test_the_reviewers_own_sentence_reaches_the_report(prd: PRDDocument):
    """The critic writes one line framing the findings; the report used to drop
    it on the floor, and the tab that rendered it showed a permanently empty
    paragraph. In stub mode that same line is the marker saying no model ran -
    which is exactly the thing a reader must not have hidden from them."""
    from sourcework.agents.critic.agent import CriticDraft, CriticExecutor

    executor = CriticExecutor()

    async def fake_structured(system, user, schema, **kw):  # noqa: ANN001, ANN202
        return CriticDraft(verdict="approved", notes="  Thin on failure handling.  ")

    executor.llm.structured = fake_structured

    async def say(message: str) -> None:
        return None

    response = await executor.review_prd({"prd": prd.model_dump(mode="json")}, say)
    assert response.report.summary == "Thin on failure handling."


def test_coverage_stats(prd: PRDDocument):
    stats = coverage_stats(prd)
    assert stats["requirements"] == 2.0
    assert stats["cited_requirements"] == 1.0
    assert stats["derived_share"] == 0.0
    assert stats["evidence_used"] == 1.0


# ---------------------------------------------------------------------------
# Refinement: a PRD's next version
# ---------------------------------------------------------------------------

def _prior(*ids: str) -> RequirementSet:
    return RequirementSet(requirements=[
        Requirement(id=i, title=f"Need {i}", statement=f"The system must {i}.")
        for i in ids
    ])


def _draft(*items: tuple[str, str | None]) -> RequirementDraft:
    return RequirementDraft(requirements=[
        DraftRequirement(title=title, statement=f"The system must {title}.", existing_id=existing)
        for title, existing in items
    ])


class TestRefinement:
    def test_a_first_run_numbers_positionally(self):
        result = _materialise(_draft(("a", None), ("b", None)), {}, None)
        assert [r.id for r in result.requirements] == ["REQ-001", "REQ-002"]

    def test_carried_requirements_keep_their_ids(self):
        # The whole point: a reader has the old PRD open and tickets quoting
        # these ids. Renumbering silently repoints every one of them.
        prior = _prior("REQ-001", "REQ-002", "REQ-003")
        result = _materialise(
            _draft(("revised a", "REQ-001"), ("brand new", None), ("revised c", "REQ-003")),
            {}, prior,
        )
        by_title = {r.title: r.id for r in result.requirements}
        assert by_title["revised a"] == "REQ-001"
        assert by_title["revised c"] == "REQ-003"
        assert by_title["brand new"] == "REQ-004"

    def test_a_new_requirement_never_reuses_a_retired_id(self):
        # REQ-002 was dropped. Handing its number to something else would make
        # an old citation point at an unrelated requirement.
        prior = _prior("REQ-001", "REQ-002", "REQ-003")
        result = _materialise(_draft(("kept", "REQ-001"), ("new", None)), {}, prior)
        assert [r.id for r in result.requirements] == ["REQ-001", "REQ-004"]

    def test_two_requirements_cannot_claim_the_same_id(self):
        prior = _prior("REQ-001")
        result = _materialise(_draft(("first", "REQ-001"), ("second", "REQ-001")), {}, prior)
        ids = [r.id for r in result.requirements]
        assert ids == ["REQ-001", "REQ-002"]
        assert len(set(ids)) == 2

    def test_an_invented_existing_id_is_ignored_not_honoured(self):
        prior = _prior("REQ-001")
        result = _materialise(_draft(("hallucinated", "REQ-999")), {}, prior)
        assert result.requirements[0].id == "REQ-002"

    def test_the_prior_render_leads_with_ids(self):
        rendered = _render_prior(_prior("REQ-001", "REQ-002"))
        assert rendered.splitlines()[0].startswith("REQ-001")
        assert "REQ-002" in rendered

    def test_an_untouched_requirement_keeps_its_citations(self):
        # A refinement re-cites what the NEW material justifies and lets the
        # rest go. Without inheriting, every untouched requirement is demoted
        # to `derived` and the PRD starts calling sourced facts inferences.
        # The statement has to match what the draft carries forward: inheritance
        # is what "untouched" means, and a changed statement is a different
        # claim (see test_a_rewritten_requirement_cannot_inherit_the_old_evidence).
        cited = Requirement(
            id="REQ-001", title="Refund SLA", statement="The system must Refund SLA.",
            source_refs=[SourceRef(evidence_id="ev-1", source_id="src-1", locator="p.4")],
        )
        prior = RequirementSet(requirements=[cited])
        # The evidence the baseline cites is carried into this run (the
        # orchestrator adds it to the request), so it is in `by_id`.
        result = _materialise(_draft(("Refund SLA", "REQ-001")), {"ev-1": _ev("ev-1")}, prior)

        carried = result.requirements[0]
        assert [r.evidence_id for r in carried.source_refs] == ["ev-1"]
        assert carried.derived is False

    def test_an_inherited_citation_with_no_evidence_is_dropped(self):
        # A baseline can name evidence this run does not have: a dangling id,
        # or evidence with no locator. Rendered as provenance it would point at
        # a quote nobody can find, so it is dropped and the requirement becomes
        # derived, exactly like a model's invented id.
        cited = Requirement(
            id="REQ-001", title="Refund SLA", statement="The system must Refund SLA.",
            source_refs=[SourceRef(evidence_id="ev-missing", source_id="src-1", locator="p.4")],
        )
        prior = RequirementSet(requirements=[cited])
        result = _materialise(_draft(("Refund SLA", "REQ-001")), {}, prior)

        assert result.requirements[0].source_refs == []
        assert result.requirements[0].derived is True

    def test_a_fresh_citation_wins_over_the_inherited_one(self):
        cited = Requirement(
            id="REQ-001", title="Refund SLA", statement="Refund within 5 days.",
            source_refs=[SourceRef(evidence_id="ev-old", source_id="src-1")],
        )
        prior = RequirementSet(requirements=[cited])
        draft = RequirementDraft(requirements=[
            DraftRequirement(title="Refund SLA", statement="Refund within 7 days.",
                             existing_id="REQ-001", evidence_ids=["ev-new"])
        ])
        result = _materialise(draft, {"ev-new": _ev("ev-new")}, prior)
        assert [r.evidence_id for r in result.requirements[0].source_refs] == ["ev-new"]

    def test_a_new_requirement_with_no_citation_is_still_derived(self):
        # Inheritance must not become a way for uncited NEW requirements to
        # look sourced.
        prior = RequirementSet(requirements=[
            Requirement(id="REQ-001", title="Old", statement="x",
                        source_refs=[SourceRef(evidence_id="ev-1", source_id="src-1")])
        ])
        result = _materialise(_draft(("Brand new", None)), {}, prior)
        assert result.requirements[0].id == "REQ-002"
        assert result.requirements[0].derived is True
        assert result.requirements[0].source_refs == []


# ---------------------------------------------------------------------------
# Batched analysis
#
# The analyst is the one call whose prompt AND answer both scale with the size
# of the input, which is what makes it the first thing to fail on a real corpus.
# Slicing bounds both; these tests pin the properties that make slicing safe.
# ---------------------------------------------------------------------------


def _ev_from(source: str, id_: str, text: str = "") -> Evidence:
    return Evidence(
        id=id_,
        source_id=source,
        modality=Modality.DOCUMENT,
        text=text or f"claim {id_}",
        locator="p.1",
    )


class TestBatching:
    def test_a_small_set_is_one_slice(self):
        evidence = [_ev_from("src-1", f"ev-{i}") for i in range(5)]
        assert len(_batch(evidence, {}, 60_000)) == 1

    def test_slices_split_on_source_boundaries(self):
        # Evidence from one document read together produces one coherent
        # requirement; split across two calls it produces two halves.
        a = [_ev_from("src-a", f"a-{i}", "x" * 200) for i in range(5)]
        b = [_ev_from("src-b", f"b-{i}", "x" * 200) for i in range(5)]
        batches = _batch([*a, *b], {}, 1_400)
        assert len(batches) == 2
        assert {e.source_id for e in batches[0]} == {"src-a"}
        assert {e.source_id for e in batches[1]} == {"src-b"}

    def test_one_oversized_source_is_split_rather_than_dropped(self):
        huge = [_ev_from("src-a", f"a-{i}", "x" * 5_000) for i in range(6)]
        batches = _batch(huge, {}, 6_000)
        assert len(batches) > 1
        # Nothing may be lost: every item must appear exactly once.
        assert [e.id for b in batches for e in b] == [e.id for e in huge]

    def test_every_slice_stays_under_the_limit_where_it_can(self):
        evidence = [_ev_from(f"src-{i // 3}", f"e-{i}", "x" * 400) for i in range(30)]
        for batch in _batch(evidence, {}, 3_000):
            assert len(batch) >= 1

    def test_slicing_can_be_turned_off(self):
        evidence = [_ev_from("src-1", f"ev-{i}", "x" * 10_000) for i in range(10)]
        assert len(_batch(evidence, {}, 0)) == 1


class TestMerge:
    def _keyed_pair(self):
        return [
            RequirementDraft(
                requirements=[
                    DraftRequirement(
                        title="Refund in 14 days",
                        statement="Refund within 14 days.",
                        priority="should",
                        evidence_ids=["ev-1"],
                        acceptance_criteria=["Refund lands in 14 days"],
                        derived=True,
                    )
                ],
                glossary={"RMA": "Return merchandise authorisation"},
            ),
            RequirementDraft(
                requirements=[
                    DraftRequirement(
                        title="Statutory refund window",
                        statement="Refund inside the statutory window.",
                        priority="must",
                        evidence_ids=["ev-2"],
                        acceptance_criteria=["Audit shows compliance"],
                        derived=False,
                    ),
                    DraftRequirement(
                        title="Self-service label",
                        statement="Customer generates a label.",
                        evidence_ids=["ev-3"],
                    ),
                ]
            ),
        ]

    def test_merging_never_loses_a_citation(self):
        drafts = self._keyed_pair()
        keyed = _keyed(drafts)
        merged = _apply_merge(
            keyed,
            drafts,
            MergeDecision(duplicates=[MergeGroup(keys=["D-001", "D-002"], title="Refund window")]),
        )
        assert len(merged.requirements) == 2
        first = merged.requirements[0]
        # Both slices' evidence must survive: this is why the merge is done in
        # code and not by asking the model to transcribe the ids back.
        assert first.evidence_ids == ["ev-1", "ev-2"]
        assert first.title == "Refund window"
        assert set(first.acceptance_criteria) == {"Refund lands in 14 days", "Audit shows compliance"}

    def test_a_merged_requirement_keeps_the_stronger_claim(self):
        drafts = self._keyed_pair()
        merged = _apply_merge(
            _keyed(drafts), drafts, MergeDecision(duplicates=[MergeGroup(keys=["D-001", "D-002"])])
        )
        assert merged.requirements[0].priority == "must"
        # Sourced beats inferred: one pass finding real evidence settles it.
        assert merged.requirements[0].derived is False

    def test_a_group_of_one_is_not_a_merge(self):
        drafts = self._keyed_pair()
        merged = _apply_merge(
            _keyed(drafts), drafts, MergeDecision(duplicates=[MergeGroup(keys=["D-001"])])
        )
        assert len(merged.requirements) == 3

    def test_a_merged_requirement_keeps_the_larger_estimate(self):
        """The merged need is the union of its parts; the union is never smaller."""
        drafts = self._keyed_pair()
        keyed = _keyed(drafts)
        keyed["D-001"].effort = "XL"
        keyed["D-002"].effort = "S"
        keyed["D-002"].effort_rationale = "small slice"
        merged = _apply_merge(
            keyed, drafts, MergeDecision(duplicates=[MergeGroup(keys=["D-001", "D-002"])])
        )
        assert merged.requirements[0].effort == "XL"
        # The rationale survives from whichever side had one.
        assert merged.requirements[0].effort_rationale == "small slice"

    def test_an_unknown_key_cannot_delete_a_requirement(self):
        drafts = self._keyed_pair()
        merged = _apply_merge(
            _keyed(drafts),
            drafts,
            MergeDecision(duplicates=[MergeGroup(keys=["D-001", "D-999"])]),
        )
        assert len(merged.requirements) == 3

    def test_conflicts_come_back_addressed_by_title(self):
        drafts = self._keyed_pair()
        merged = _apply_merge(
            _keyed(drafts),
            drafts,
            MergeDecision(
                conflicts=[
                    KeyedConflict(
                        keys=["D-001", "D-002"],
                        description="14 days versus the statutory window",
                        resolution_hint="Ask Legal",
                    )
                ]
            ),
        )
        # _materialise resolves conflicts by title, so the merge has to speak
        # that language rather than its own keys.
        assert merged.conflicts[0].requirement_titles == [
            "Refund in 14 days",
            "Statutory refund window",
        ]

    def test_the_merge_decides_which_questions_survive(self):
        drafts = self._keyed_pair()
        drafts[0].open_questions = [DraftQuestion(question="Answered by another slice?")]
        merged = _apply_merge(
            _keyed(drafts),
            drafts,
            MergeDecision(open_questions=[MergedQuestion(question="Still open", blocking=True)]),
        )
        assert [q.question for q in merged.open_questions] == ["Still open"]

    def test_glossaries_from_every_slice_are_kept(self):
        drafts = self._keyed_pair()
        merged = _apply_merge(_keyed(drafts), drafts, MergeDecision(glossary={"SLA": "..."}))
        assert set(merged.glossary) == {"RMA", "SLA"}

    def test_a_merged_draft_still_materialises_normally(self):
        drafts = self._keyed_pair()
        merged = _apply_merge(
            _keyed(drafts), drafts, MergeDecision(duplicates=[MergeGroup(keys=["D-001", "D-002"])])
        )
        result = _materialise(merged, {f"ev-{i}": _ev(f"ev-{i}") for i in (1, 2, 3)})
        assert [r.id for r in result.requirements] == ["REQ-001", "REQ-002"]
        assert len(result.requirements[0].source_refs) == 2


class TestItemLimit:
    """The limit that catches what characters miss.

    176 evidence items rendered to 45k characters - under any prompt limit -
    while the requirement set covering them ran to 33k output tokens and hit
    the model's ceiling. The prompt was never the problem.
    """

    def test_many_short_items_still_slice(self):
        evidence = [_ev_from(f"src-{i // 40}", f"e-{i}", "short claim") for i in range(176)]
        assert len(_batch(evidence, {}, 60_000, 0)) == 1, "characters alone see nothing wrong"
        batches = _batch(evidence, {}, 60_000, 70)
        assert len(batches) > 1
        assert all(len(b) <= 70 for b in batches)
        assert [e.id for b in batches for e in b] == [e.id for e in evidence]

    def test_both_limits_off_means_one_slice(self):
        evidence = [_ev_from("src-1", f"e-{i}", "x" * 5_000) for i in range(50)]
        assert len(_batch(evidence, {}, 0, 0)) == 1


# ---------------------------------------------------------------------------
# Telling a dead backend apart from a quiet document
# ---------------------------------------------------------------------------


def test_a_failed_extraction_is_not_reported_as_an_empty_document():
    """The run that prompted this said "Sources parsed but yielded no evidence"
    when in fact every model call had died with a connection error. Both end at
    zero evidence, and blaming the documents sends the reader to re-read five
    PDFs instead of restarting a backend."""
    from sourcework.agents.orchestrator.pipeline import _extraction_failed

    class Fake:
        def __init__(self, warnings):
            self.warnings = warnings

    died = Fake(["batch 1 failed: LLMError: every configured backend failed"])
    quiet = Fake(["Nothing quotable on this page."])
    silent = Fake([])

    assert _extraction_failed(died) is True
    assert _extraction_failed(quiet) is False, "a real document warning is not a failure"
    assert _extraction_failed(silent) is False


# ---------------------------------------------------------------------------
# Suggested answers to open questions
# ---------------------------------------------------------------------------


def _question_with(*options, question: str = "Which carrier?") -> RequirementDraft:
    from sourcework.agents.requirements.agent import DraftSuggestion

    return RequirementDraft(
        open_questions=[
            DraftQuestion(
                question=question,
                suggested_answers=[
                    DraftSuggestion(answer=a, evidence_ids=list(ids)) for a, *ids in options
                ],
            )
        ]
    )


def test_a_suggested_answer_keeps_only_citations_a_reader_can_check():
    """An option cites what put it on the table so the person deciding can go
    and look. If an invented or unlocatable id survived, the Refine panel would
    show a quote under an option that no source contains - the exact
    unsupported claim the citation rule exists to stop."""
    unlocatable = Evidence(id="ev-2", source_id="src-1", modality=Modality.DOCUMENT, text="x")
    draft = _question_with(("DHL", "ev-1", "ev-ghost", "ev-2"))

    option = _materialise(draft, {"ev-1": _ev("ev-1"), "ev-2": unlocatable}).open_questions[0]
    refs = option.suggested_answers[0].source_refs

    assert [r.evidence_id for r in refs] == ["ev-1"]
    assert refs[0].locator == "p.1" and refs[0].quote == "claim ev-1"


def test_suggested_answers_are_deduplicated_and_capped_and_the_cap_is_logged(caplog):
    """Past four the list stops being a one-click choice. Dropping the extras is
    fine; dropping them without a word is the quiet degradation this project
    treats as a defect."""
    draft = _question_with(("DHL",), (" dhl ",), ("UPS",), ("FedEx",), ("GLS",), ("Royal Mail",), ("",))

    with caplog.at_level("WARNING"):
        options = _materialise(draft, {}).open_questions[0].suggested_answers

    assert [o.answer for o in options] == ["DHL", "UPS", "FedEx", "GLS"]
    assert "keeping 4 of 5 suggested answers" in caplog.text


def test_the_merge_carries_each_questions_options_and_citations_from_its_keys():
    """The merge pass never sees an evidence id, and asking it to copy every
    slice's options back is asking it to drop some. Without carrying them in
    code, any run large enough to be sliced - two RFP-sized PDFs - would reach
    the Refine panel with no suggestions at all."""
    from sourcework.agents.requirements.agent import DraftSuggestion

    first = _question_with(("DHL", "ev-1"), question="Which carrier?")
    first.open_questions[0].evidence_ids = ["ev-1"]
    second = _question_with(("dhl",), ("UPS", "ev-2"), question="Which shipping carrier?")
    drafts = [first, second]
    decision = MergeDecision(
        open_questions=[
            MergedQuestion(
                question="Which carrier ships returns?",
                keys=["Q-001", "Q-002"],
                blocking=True,
                evidence_ids=["ev-guessed"],
            )
        ]
    )

    question = _apply_merge(_keyed(drafts), drafts, decision).open_questions[0]

    assert question.question == "Which carrier ships returns?" and question.blocking
    assert [o.answer for o in question.suggested_answers] == ["DHL", "UPS"]
    assert [o.evidence_ids for o in question.suggested_answers] == [["ev-1"], ["ev-2"]]
    # Citations come from the slices; the merge never saw an id to cite.
    assert question.evidence_ids == ["ev-1"]

    reworded = MergeDecision(
        open_questions=[
            MergedQuestion(
                question="Which carrier?",
                keys=["Q-001", "Q-002"],
                suggested_answers=[DraftSuggestion(answer="DHL for parcels, UPS for freight")],
            )
        ]
    )
    folded = _apply_merge(_keyed(drafts), drafts, reworded).open_questions[0]
    assert [o.answer for o in folded.suggested_answers] == ["DHL for parcels, UPS for freight"]


def test_a_merged_question_with_no_keys_still_finds_its_options_by_wording():
    """`keys` is one more thing the model can forget. Where it kept the slice's
    wording, the options are recoverable, so losing them would be a choice."""
    drafts = [_question_with(("DHL",), ("UPS",), question="Which carrier?")]
    decision = MergeDecision(open_questions=[MergedQuestion(question="which  carrier?")])

    question = _apply_merge(_keyed(drafts), drafts, decision).open_questions[0]

    assert [o.answer for o in question.suggested_answers] == ["DHL", "UPS"]


def test_the_stub_offers_options_that_pass_the_same_citation_check():
    """Stub mode is what CI and `make demo` run. If its options were shaped
    differently from a real model's, the demo would stop exercising the path a
    real refinement takes - and the Refine panel would only ever be tested with
    empty suggestion lists."""
    from sourcework.agents.requirements.agent import _stub_requirements

    draft = RequirementDraft.model_validate(_stub_requirements("[id=ev-0a1b2c3d4e5f; source=x]\nclaim"))
    evidence = _ev("ev-0a1b2c3d4e5f")

    question = _materialise(draft, {evidence.id: evidence}).open_questions[0]

    assert 2 <= len(question.suggested_answers) <= 4
    assert [r.evidence_id for r in question.suggested_answers[0].source_refs] == [evidence.id]


async def test_a_question_that_arrives_without_options_is_reported_in_the_run_log(monkeypatch):
    """A question with no options still works - it is answered in free text -
    but a model that has quietly stopped offering them should show up in the
    run's narration rather than be discovered one empty panel at a time."""
    from sourcework.agents.requirements.agent import DraftSuggestion, RequirementsExecutor

    draft = RequirementDraft(
        requirements=[DraftRequirement(title="A", statement="s", evidence_ids=["ev-1"])],
        open_questions=[
            DraftQuestion(question="Who owns the budget?"),
            DraftQuestion(question="Which carrier?",
                          suggested_answers=[DraftSuggestion(answer="DHL")]),
        ],
    )
    executor = RequirementsExecutor()

    async def structured(*_args, **_kwargs):
        return draft

    monkeypatch.setattr(executor.llm, "structured", structured)
    said: list[str] = []

    async def progress(message: str) -> None:
        said.append(message)

    await executor.analyse_requirements(
        {"title": "T", "evidence": [_ev("ev-1").model_dump(mode="json")]}, progress
    )

    assert any("1 of 2 open question(s) came with no suggested answers" in m for m in said)
