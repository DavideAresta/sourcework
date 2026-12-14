"""Requirements analyst agent (port 8005).

The pivot of the whole system. Everything upstream produces evidence; this
agent turns evidence into a normalised, de-duplicated, prioritised, conflict-
checked requirement set, and it is the only place allowed to *infer* anything.

Two safeguards are enforced in code rather than left to the prompt:

* every ``source_ref`` is checked against the real evidence ids, and invented
  ones are stripped. A model that hallucinates a citation loses the citation.
* a requirement left with no valid refs is forced to ``derived=True`` so the
  PRD renders it as an inference rather than a sourced fact.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from pydantic import BaseModel, Field

from sourcework import checkpoint, stream
from sourcework.a2a_common import Progress, SkillError, SkillExecutor, build_card, public_url, skill
from sourcework.agents.prompts import load
from sourcework.agents.schemas import AnalyseRequest
from sourcework.config import effective_llm, settings
from sourcework.llm import LLM, register_stub
from sourcework.models import (
    Conflict,
    Evidence,
    OpenQuestion,
    Priority,
    ReqKind,
    Requirement,
    RequirementSet,
    SourceRef,
    SuggestedAnswer,
)

logger = logging.getLogger(__name__)

PORT = 8005

MAX_CONCURRENT_SLICES = 3
"""Slices analysed at once. These are subprocesses on a personal subscription,
so the ceiling is about not tripping a rate limit, not about CPU."""

SYSTEM = load("requirements_system")

REFINEMENT = load("requirements_refinement")


ESTIMATE = load("requirements_estimate")

EARS = load("requirements_ears")

SLICE = load("requirements_slice")

MERGE_SYSTEM = load("requirements_merge")


class DraftRequirement(BaseModel):
    title: str
    statement: str
    kind: str = "functional"
    priority: str = "should"
    rationale: str | None = None
    acceptance_criteria: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    confidence: float = 0.8
    derived: bool = False
    effort: str | None = None
    """S, M, L or XL. Only when the request asked for estimates."""
    effort_rationale: str | None = None
    existing_id: str | None = Field(
        default=None,
        description=(
            "On a refinement, the REQ-xxx id this requirement continues. Set it "
            "whenever you are carrying forward or revising an existing "
            "requirement rather than raising a new one. Omit it for genuinely "
            "new requirements."
        ),
    )


class DraftConflict(BaseModel):
    requirement_titles: list[str] = Field(default_factory=list)
    description: str
    resolution_hint: str | None = None


MAX_SUGGESTED_ANSWERS = 4
"""Options kept per open question. Past four the list stops being a choice and
becomes a second document to read; extra ones are dropped, and logged."""


class DraftSuggestion(BaseModel):
    answer: str = Field(
        description=(
            "A short, self-contained statement that would settle the question if "
            "the requester chose it, e.g. 'Marketplace returns are in scope for "
            "phase 1'."
        )
    )
    rationale: str | None = Field(
        default=None, description="One clause on why this option is on the table."
    )
    evidence_ids: list[str] = Field(
        default_factory=list,
        description="Evidence that points at this option, if any. Exact ids only.",
    )


class DraftQuestion(BaseModel):
    question: str
    why_it_matters: str | None = None
    blocking: bool = False
    evidence_ids: list[str] = Field(default_factory=list)
    suggested_answers: list[DraftSuggestion] = Field(
        default_factory=list,
        description=(
            "Two to four distinct answers the requester is most likely choosing "
            "between. Options for them to decide, not findings."
        ),
    )


class MergedQuestion(DraftQuestion):
    """A question the merge pass keeps, and which slice questions it came from.

    The merge never sees the evidence, so it cannot write citations - and asking
    it to transcribe each slice's suggested answers back is asking it to drop
    some, the same reason requirement merges are applied in code. ``keys`` lets
    :func:`_apply_merge` carry both over from the questions it consolidates.
    """

    keys: list[str] = Field(
        default_factory=list,
        description="The Q-xxx keys this question carries forward or folds together.",
    )


class RequirementDraft(BaseModel):
    summary: str = ""
    requirements: list[DraftRequirement] = Field(default_factory=list)
    conflicts: list[DraftConflict] = Field(default_factory=list)
    open_questions: list[DraftQuestion] = Field(default_factory=list)
    glossary: dict[str, str] = Field(default_factory=dict)


class MergeGroup(BaseModel):
    keys: list[str] = Field(
        default_factory=list, description="The D-xxx keys describing one and the same need."
    )
    title: str | None = Field(default=None, description="Wording for the merged requirement.")
    statement: str | None = None


class KeyedConflict(BaseModel):
    keys: list[str] = Field(default_factory=list)
    description: str
    resolution_hint: str | None = None


class MergeDecision(BaseModel):
    """Decisions, not content.

    The merge pass deliberately does not re-emit every requirement: its output
    would then be as large as its input, which is the exact failure mode
    batching exists to avoid. It says what to merge and what conflicts; the
    merging itself is done in code, where it cannot lose a citation.
    """

    summary: str = ""
    duplicates: list[MergeGroup] = Field(default_factory=list)
    conflicts: list[KeyedConflict] = Field(default_factory=list)
    open_questions: list[MergedQuestion] = Field(default_factory=list)
    glossary: dict[str, str] = Field(default_factory=dict)


class AnalysisResult(RequirementSet):
    summary: str = ""
    warnings: list[str] = Field(default_factory=list)
    """Anything the analyst could not cover - a failed evidence slice, for
    instance. Carried so the run can report that the requirement set was built
    from part of the evidence rather than all of it."""


class RequirementsExecutor(SkillExecutor):
    def __init__(self) -> None:
        self.llm = LLM(role="reasoning")
        self.skills = {"analyse_requirements": self.analyse_requirements}
        self.default_skill = "analyse_requirements"
        super().__init__()

    async def analyse_requirements(
        self, payload: dict[str, Any], progress: Progress
    ) -> AnalysisResult:
        req = AnalyseRequest.model_validate(payload)
        if not req.evidence:
            raise SkillError("No evidence supplied; nothing to analyse.")

        by_id = {e.id: e for e in req.evidence}
        source_titles = {s.id: s.title for s in req.sources}
        await progress(
            f"Analysing {len(req.evidence)} evidence item(s) from {len(req.sources)} source(s)"
        )

        rendered = _render_evidence(req.evidence, source_titles)
        instructions = f"\n\nAdditional instruction from the requester: {req.instructions}" if req.instructions else ""

        system = SYSTEM
        # EARS is part of the prompt, not just the review: the analyst is asked
        # to write in the shapes the critic will then check for.
        if settings().quality.ears:
            system += "\n\n" + EARS
        if req.estimate:
            system += "\n\n" + ESTIMATE
        previous = ""
        if req.prior and req.prior.requirements:
            system = system + "\n\n" + REFINEMENT
            previous = f"\n\n<<<PREVIOUS VERSION>>>\n{_render_prior(req.prior)}"
            await progress(
                f"Refining {len(req.prior.requirements)} existing requirement(s) "
                f"and {len(req.prior.open_questions)} open question(s)"
            )

        def prompt_for(body: str) -> str:
            return (
                f"Product: {req.title}\nAudience: {req.audience}{instructions}"
                f"{previous}\n\n<<<CONTENT>>>\n{body}"
            )

        cfg = effective_llm()
        batches = _batch(
            req.evidence, source_titles, cfg.analysis_batch_chars, cfg.analysis_batch_items
        )
        slice_warnings: list[str] = []
        if len(batches) == 1:
            draft = await self.llm.structured(
                system, prompt_for(rendered), RequirementDraft, role="reasoning"
            )
        else:
            draft, slice_warnings = await self._analyse_in_batches(
                batches,
                source_titles,
                system,
                prompt_for,
                progress,
                checkpoint.Checkpoint(run_id=req.run_id, scope="analyst", resume=req.resume),
                # Which model answers is part of what produced a slice, so a run
                # resumed on a different backend recomputes rather than mixing.
                checkpoint.digest(cfg.model_dump(mode="json")),
            )
        await progress(f"Model proposed {len(draft.requirements)} requirement(s); validating citations")

        result = _materialise(draft, by_id, req.prior)
        result.warnings = slice_warnings
        dropped = sum(1 for r in result.requirements if r.derived and not r.source_refs)
        if dropped:
            await progress(f"{dropped} requirement(s) had no valid citation and were marked derived")
        # Said rather than left for the Refine panel to discover: a question
        # with no options still works (it is answered in free text), but a model
        # that has stopped offering them should be visible in the run's log.
        bare = sum(1 for q in result.open_questions if not q.suggested_answers)
        if bare:
            logger.info("%d open question(s) have no suggested answers", bare)
            await progress(
                f"{bare} of {len(result.open_questions)} open question(s) came with no "
                "suggested answers; they will be answered in free text"
            )
        if req.prior:
            kept = {r.id for r in result.requirements} & {r.id for r in req.prior.requirements}
            await progress(
                f"{len(kept)} requirement(s) carried forward, "
                f"{len(result.requirements) - len(kept)} new, "
                f"{len(req.prior.requirements) - len(kept)} retired"
            )
        return result


    # -- batched analysis --------------------------------------------------

    async def _analyse_in_batches(
        self,
        batches: list[list[Evidence]],
        titles: dict[str, str],
        system: str,
        prompt_for,  # noqa: ANN001
        progress: Progress,
        saved: checkpoint.Checkpoint,
        config_fp: str,
    ) -> tuple[RequirementDraft, list[str]]:
        """Map over slices of the evidence, then reduce to one draft.

        The map calls run concurrently but bounded: these are subprocesses on a
        personal subscription, and eight at once is how you find a rate limit.
        A slice that fails is a warning, not a failed run - the same rule
        ingestion follows, and for the same reason: losing one of six slices
        should not cost the user the other five.

        Each slice is written down as it finishes, so an interruption costs the
        slices still in flight rather than all of them. This is the longest
        phase of a run by a wide margin - minutes per slice - and it is the one
        the stage-level checkpoint cannot help with, because it lives *inside* a
        single stage.

        A slice is keyed by the prompt it answered, not by its position. Change
        the batch size and the boundaries move: keying by index would hand slice
        3 the answer to a question that used to be slice 3 and is now half of
        slice 2. Keyed by content, a reshuffle simply misses and recomputes.
        """
        await progress(
            f"Evidence is too large for one pass - analysing it in {len(batches)} slices"
        )
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_SLICES)
        drafts: list[RequirementDraft | None] = [None] * len(batches)
        failures: list[str] = []

        async def analyse(index: int, batch: list[Evidence]) -> None:
            prompt = prompt_for(_render_evidence(batch, titles))
            stage = f"slice:{checkpoint.digest(system, prompt, config_fp)}"

            stored = await saved.aload(stage, config_fp, RequirementDraft.model_validate)
            if stored is not None:
                drafts[index] = stored
                await progress(
                    f"Slice {index + 1}/{len(batches)}: reusing "
                    f"{len(stored.requirements)} requirement(s) from the interrupted run"
                )
                return

            async with semaphore:
                await progress(f"Slice {index + 1}/{len(batches)}: {len(batch)} evidence item(s)")
                try:
                    # Its own lane, because the slices run at once under one
                    # task and would otherwise narrate as a single stream with
                    # their words shuffled together.
                    with stream.lane(f"slice {index + 1}/{len(batches)}"):
                        drafts[index] = await self.llm.structured(
                            system + "\n\n" + SLICE, prompt, RequirementDraft, role="reasoning"
                        )
                except Exception as exc:  # noqa: BLE001 - one slice must not kill the set
                    logger.exception("evidence slice %d failed", index + 1)
                    failures.append(f"slice {index + 1}: {type(exc).__name__}: {exc}")
                    await progress(f"Slice {index + 1} failed ({type(exc).__name__}); continuing")
                    return
            # Outside the semaphore: writing a file must not hold a slot that
            # another slice is waiting on.
            await saved.asave(stage, config_fp, drafts[index])

        await asyncio.gather(*(analyse(i, b) for i, b in enumerate(batches)))

        produced = [d for d in drafts if d is not None]
        if not produced:
            raise SkillError(
                "Every slice of the evidence failed to analyse. The model could not be "
                "reached, or the batch size is still too large for it."
            )

        total = sum(len(d.requirements) for d in produced)
        await progress(f"{total} requirement(s) across {len(produced)} slice(s); merging")
        keyed = _keyed(produced)
        try:
            decision = await self.llm.structured(
                MERGE_SYSTEM, _render_for_merge(keyed, produced), MergeDecision, role="reasoning"
            )
        except Exception as exc:  # noqa: BLE001 - the slices are worth more than the merge
            # A slice failing is already survivable; the merge failing was not,
            # and it is the *last* call in the longest phase of the run. One
            # timeout here discarded 82 requirements and twenty minutes of
            # extraction that had already succeeded.
            logger.exception("merge pass failed")
            await progress(
                f"Merge pass failed ({type(exc).__name__}); consolidating in code instead"
            )
            decision = _merge_in_code(keyed, produced, why=f"{type(exc).__name__}: {exc}")
        merged = _apply_merge(keyed, produced, decision)
        await progress(
            f"Merged {total} into {len(merged.requirements)} requirement(s), "
            f"{len(merged.conflicts)} conflict(s)"
        )
        # A slice that failed is evidence that was never analysed. The run can
        # carry on, but the result must say so - otherwise the PRD describes a
        # requirement set built from the surviving slices as if it covered all
        # of them.
        warnings = (
            [f"{len(failures)} evidence slice(s) failed and were not analysed"] + failures
            if failures
            else []
        )
        if warnings:
            await progress(
                f"{len(failures)} of {len(batches)} slice(s) failed; the requirement set "
                "covers the rest"
            )
        return merged, warnings


def _batch(
    evidence: list[Evidence], titles: dict[str, str], limit: int, items: int = 0
) -> list[list[Evidence]]:
    """Slice the evidence so each slice fits under ``limit`` chars and ``items``.

    Splits on source boundaries wherever it can. Evidence from one document
    read together produces one coherent requirement; the same evidence split
    across two calls produces two half-requirements that the merge pass then
    has to guess were the same thing. A single source larger than a slice is
    split anyway - there is nothing else to do - and that is the case the merge
    pass exists for.

    **Two limits, because two different things blow up.** Characters bound the
    prompt: forty transcript cues and forty PDF paragraphs are an order of
    magnitude apart, and it is the characters that reach the model. Item count
    bounds the *answer*, which is the one that actually failed - 176 items
    rendered to only 45k characters, comfortably under any prompt limit, while
    the requirement set covering them ran to 33k output tokens and stopped at
    the ceiling. A short prompt is no guarantee of a short reply.
    """
    if limit <= 0 and items <= 0:
        return [list(evidence)]
    limit = limit or 10**9
    items = items or 10**9

    groups: list[list[Evidence]] = []
    for item in evidence:
        if groups and groups[-1][0].source_id == item.source_id:
            groups[-1].append(item)
        else:
            groups.append([item])

    def too_big(candidate: list[Evidence]) -> bool:
        return len(candidate) > items or len(_render_evidence(candidate, titles)) > limit

    batches: list[list[Evidence]] = []
    current: list[Evidence] = []
    for group in groups:
        if too_big(group):
            # One source bigger than a whole slice: flush, then split it.
            if current:
                batches.append(current)
                current = []
            part: list[Evidence] = []
            for item in group:
                if part and too_big([*part, item]):
                    batches.append(part)
                    part = []
                part.append(item)
            if part:
                current = part
            continue
        if current and too_big([*current, *group]):
            batches.append(current)
            current = []
        current.extend(group)
    if current:
        batches.append(current)
    return batches or [list(evidence)]


def _keyed(drafts: list[RequirementDraft]) -> dict[str, DraftRequirement]:
    """Every drafted requirement under a stable D-xxx key, in slice order."""
    return {
        f"D-{index:03d}": item
        for index, item in enumerate(
            (r for draft in drafts for r in draft.requirements), start=1
        )
    }


def _keyed_questions(drafts: list[RequirementDraft]) -> dict[str, DraftQuestion]:
    """Every slice's open question under a stable Q-xxx key, in slice order.

    The one numbering both the merge prompt and :func:`_apply_merge` use, so a
    key the model names is the question it was shown.
    """
    return {
        f"Q-{index:03d}": question
        for index, question in enumerate(
            (q for draft in drafts for q in draft.open_questions), start=1
        )
    }


def _render_for_merge(
    keyed: dict[str, DraftRequirement], drafts: list[RequirementDraft]
) -> str:
    """The merge prompt: requirements and questions, no evidence.

    This is what keeps the merge bounded. The evidence was the large thing; the
    requirements derived from it are an order of magnitude smaller, so this
    prompt does not grow with the size of the input material.
    """
    lines = ["REQUIREMENTS FROM ALL PASSES:"]
    for key, item in keyed.items():
        lines.append(f"{key} [{item.priority}/{item.kind}] {item.title}")
        lines.append(f"  {item.statement}")
        if item.acceptance_criteria:
            lines.append("  criteria: " + " | ".join(item.acceptance_criteria[:4]))

    questions = _keyed_questions(drafts)
    if questions:
        lines.append("\nOPEN QUESTIONS RAISED:")
        for key, q in questions.items():
            lines.append(
                f"{key} {q.question}" + (f" (why: {q.why_it_matters})" if q.why_it_matters else "")
            )
            # Shown so the merge can tell which questions are the same decision;
            # carried over in code from `keys`, so it need not copy them back.
            if q.suggested_answers:
                lines.append("  options: " + " | ".join(s.answer for s in q.suggested_answers))

    glossary = {term: d for draft in drafts for term, d in draft.glossary.items()}
    if glossary:
        lines.append("\nGLOSSARY TERMS DEFINED:")
        lines += [f"- {term}: {definition}" for term, definition in glossary.items()]
    return "\n".join(lines)


def _merge_in_code(
    keyed: dict[str, DraftRequirement],
    drafts: list[RequirementDraft],
    *,
    why: str,
) -> MergeDecision:
    """The merge the model would have made, minus the judgement.

    Fed through :func:`_apply_merge` like any other decision, so the fallback
    path is the same code as the normal one and cannot rot separately.

    What survives is what can be decided without a model: two requirements
    whose statements match after normalising whitespace and case are the same
    requirement, by :func:`_same_claim`'s reasoning. What does not survive is
    what the merge pass is actually for - recognising that "orders must be
    returnable within 30 days" and "the returns window is one month" are one
    need. Those stay as two, and the summary says so rather than presenting a
    degraded set as a clean one.

    Open questions are kept from every slice, deduplicated by text. The normal
    path lets the model drop a question another slice answered; here nothing
    knows which those are, and an extra question is cheaper than a lost one.
    """
    by_statement: dict[str, list[str]] = {}
    for key, item in keyed.items():
        by_statement.setdefault(" ".join(item.statement.split()).casefold(), []).append(key)
    duplicates = [
        MergeGroup(keys=keys, title=keyed[keys[0]].title, statement=keyed[keys[0]].statement)
        for keys in by_statement.values()
        if len(keys) > 1
    ]

    # Keyed like the model's answer would be, so the same `_apply_merge` code
    # pools the duplicates' citations and suggested answers on both paths.
    by_fingerprint: dict[str, MergedQuestion] = {}
    for key, question in _keyed_questions(drafts).items():
        fingerprint = " ".join(question.question.split()).casefold()
        if fingerprint in by_fingerprint:
            kept = by_fingerprint[fingerprint]
            kept.keys.append(key)
            # Either slice saying it blocks is enough: nothing here can judge
            # which of them was wrong, and under-reporting a blocker is worse.
            kept.blocking = kept.blocking or question.blocking
        else:
            by_fingerprint[fingerprint] = MergedQuestion(
                question=question.question,
                why_it_matters=question.why_it_matters,
                blocking=question.blocking,
                keys=[key],
            )
    questions = list(by_fingerprint.values())

    folded = sum(len(g.keys) - 1 for g in duplicates)
    return MergeDecision(
        summary=(
            f"{len(keyed) - folded} requirement(s) from {len(drafts)} slice(s) of the "
            f"evidence. The consolidation pass did not run ({why}), so only exact "
            "duplicates were folded - requirements that say the same thing in "
            "different words are still listed separately, and no conflicts between "
            "slices have been identified."
        ),
        duplicates=duplicates,
        open_questions=questions,
    )


def _apply_merge(
    keyed: dict[str, DraftRequirement],
    drafts: list[RequirementDraft],
    decision: MergeDecision,
) -> RequirementDraft:
    """Carry out the merge the model decided on.

    In code, not in the prompt, because the thing being merged is citations:
    a merged requirement must inherit the evidence ids of *every* draft folded
    into it, and asking a model to transcribe them back is asking it to drop
    some.
    """
    merged_into: dict[str, str] = {}  # key -> canonical key
    groups: dict[str, MergeGroup] = {}
    for group in decision.duplicates:
        members = [k for k in group.keys if k in keyed and k not in merged_into]
        if len(members) < 2:
            continue  # a group of one is not a merge
        canonical = members[0]
        groups[canonical] = group
        for key in members:
            merged_into[key] = canonical

    requirements: list[DraftRequirement] = []
    key_to_title: dict[str, str] = {}
    for key, item in keyed.items():
        canonical = merged_into.get(key, key)
        if canonical != key:
            continue  # folded into an earlier one

        folded = [k for k, target in merged_into.items() if target == key and k != key]
        combined = item.model_copy(deep=True)
        for other_key in folded:
            other = keyed[other_key]
            combined.evidence_ids += [
                e for e in other.evidence_ids if e not in combined.evidence_ids
            ]
            combined.acceptance_criteria += [
                c for c in other.acceptance_criteria if c not in combined.acceptance_criteria
            ]
            combined.tags += [t for t in other.tags if t not in combined.tags]
            combined.priority = _stronger(combined.priority, other.priority)
            combined.confidence = max(combined.confidence, other.confidence)
            # The merged requirement is the union of its parts, so its estimate
            # is the larger part's, never the smaller's.
            combined.effort = _bigger_effort(combined.effort, other.effort)
            combined.effort_rationale = combined.effort_rationale or other.effort_rationale
            # Sourced beats inferred: if any pass found real evidence for this
            # need, the merged requirement is not an inference.
            combined.derived = combined.derived and other.derived
            combined.existing_id = combined.existing_id or other.existing_id

        group = groups.get(key)
        if group is not None:
            combined.title = (group.title or combined.title).strip() or combined.title
            combined.statement = (group.statement or combined.statement).strip() or combined.statement

        key_to_title[key] = combined.title
        for other_key in folded:
            key_to_title[other_key] = combined.title
        requirements.append(combined)

    conflicts = [
        DraftConflict(
            requirement_titles=[
                key_to_title[k] for k in c.keys if k in key_to_title
            ],
            description=c.description,
            resolution_hint=c.resolution_hint,
        )
        for c in decision.conflicts
    ]

    glossary = {term: d for draft in drafts for term, d in draft.glossary.items()}
    glossary.update(decision.glossary)

    return RequirementDraft(
        summary=decision.summary
        or f"{len(requirements)} requirement(s) merged from {len(keyed)} across "
        f"{len(drafts)} slice(s) of the evidence.",
        requirements=requirements,
        conflicts=conflicts,
        # The merge pass sees every slice's questions and decides which survive;
        # a per-slice question answered by another slice must not come through.
        open_questions=_carry_questions(decision.open_questions, _keyed_questions(drafts)),
        glossary=glossary,
    )


def _carry_questions(
    merged: list[MergedQuestion], slices: dict[str, DraftQuestion]
) -> list[DraftQuestion]:
    """The merge's questions, with what it could not write filled in from ``keys``.

    Citations come only from the slice questions: the merge never saw an
    evidence id, so any it emits were guessed. Suggested answers come from the
    slices unless the merge reworded them, which it may need to when it folds
    two questions into one; where it did not, the slices' options are pooled,
    first wording wins.

    A question with no keys is matched to a slice question by its text, so a
    merge that forgot to say where a question came from loses nothing when it
    kept the wording.
    """
    by_text = {" ".join(q.question.split()).casefold(): k for k, q in slices.items()}
    carried: list[DraftQuestion] = []
    for question in merged:
        keys = question.keys or [
            k for k in [by_text.get(" ".join(question.question.split()).casefold())] if k
        ]
        sources = [slices[k] for k in keys if k in slices]
        unknown = [k for k in keys if k not in slices]
        if unknown:
            logger.warning("merge named unknown question keys %s; ignored", unknown)
        evidence_ids = list(dict.fromkeys(e for s in sources for e in s.evidence_ids))
        suggestions = question.suggested_answers
        if not suggestions:
            seen: set[str] = set()
            suggestions = []
            for option in (o for s in sources for o in s.suggested_answers):
                fingerprint = " ".join(option.answer.split()).casefold()
                if fingerprint and fingerprint not in seen:
                    seen.add(fingerprint)
                    suggestions.append(option)
        carried.append(
            DraftQuestion(
                question=question.question,
                why_it_matters=question.why_it_matters,
                blocking=question.blocking,
                evidence_ids=evidence_ids,
                suggested_answers=suggestions,
            )
        )
    return carried


_TSHIRT_ORDER = ["S", "M", "L", "XL"]


def _tshirt(value: str | None) -> str | None:
    """Normalise an estimate to S/M/L/XL, or None for anything else.

    A model that answers "medium" gets its M; one that answers "quick" gets
    nothing, because rendering "quick" as a size would be a claim the schema
    never made.
    """
    if not value:
        return None
    normalised = value.strip().upper()
    if normalised.startswith("M"):  # "M", "medium"
        return "M"
    for size in _TSHIRT_ORDER:
        if normalised.startswith(size):
            return size
    return None


def _bigger_effort(left: str | None, right: str | None) -> str | None:
    """The larger of two T-shirt sizes. A merged requirement is the union of
    its parts, and the union is never smaller than the largest part - taking
    the smaller estimate would be the model arithmetic error this rule exists
    to prevent."""
    if left is None:
        return right
    if right is None:
        return left
    return left if _TSHIRT_ORDER.index(left) >= _TSHIRT_ORDER.index(right) else right


_PRIORITY_ORDER = ["wont", "could", "should", "must"]


def _stronger(left: str, right: str) -> str:
    """The higher MoSCoW priority of two. A merged need keeps the stronger claim."""

    def rank(value: str) -> int:
        try:
            return _PRIORITY_ORDER.index(str(value).strip().lower())
        except ValueError:
            return 1

    return left if rank(left) >= rank(right) else right


def _render_evidence(evidence: list[Evidence], titles: dict[str, str]) -> str:
    lines: list[str] = []
    for e in evidence:
        meta = [f"id={e.id}", f"source={titles.get(e.source_id, e.source_id)}", f"type={e.kind}"]
        if e.locator:
            meta.append(f"at={e.locator}")
        if e.speaker:
            meta.append(f"said_by={e.speaker}")
        if e.confidence < 0.7:
            meta.append(f"confidence={e.confidence:.2f}")
        lines.append(f"[{'; '.join(meta)}]\n{e.text}")
    return "\n\n".join(lines)


def _same_claim(a: str, b: str) -> bool:
    """Do two statements assert the same thing, allowing for reformatting?

    Whitespace and case only. Deliberately not fuzzy: the question being asked
    is "may this requirement keep citing evidence gathered for the previous
    wording", and anything looser starts guessing that a rewrite was harmless.
    A false negative costs a `derived` tag on a requirement somebody can re-cite;
    a false positive puts a quote under a claim it does not support.
    """
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


def _materialise(
    draft: RequirementDraft,
    by_id: dict[str, Evidence],
    prior: RequirementSet | None = None,
) -> AnalysisResult:
    """Assign stable ids and strip citations the model invented.

    On a first run ids are positional - REQ-001 downwards. On a refinement that
    is exactly wrong: inserting one requirement in the middle would renumber
    everything after it, and every citation in the PRD a reader already has,
    every Jira ticket that quotes a REQ id, silently starts pointing at a
    different requirement. So an id claimed via ``existing_id`` is honoured,
    and new requirements are allocated from above the highest id ever issued -
    never reusing the number of something that was dropped.
    """
    requirements: list[Requirement] = []
    title_to_id: dict[str, str] = {}

    known = {r.id for r in (prior.requirements if prior else [])}
    prior_refs = {r.id: r.source_refs for r in (prior.requirements if prior else [])}
    prior_statements = {r.id: r.statement for r in (prior.requirements if prior else [])}
    prior_effort = {r.id: (r.effort, r.effort_rationale) for r in (prior.requirements if prior else [])}
    taken: set[str] = set()
    next_free = max((_id_number(r) for r in known), default=0) + 1

    def allocate(item: DraftRequirement) -> str:
        nonlocal next_free
        claimed = (item.existing_id or "").strip().upper()
        if claimed in known and claimed not in taken:
            taken.add(claimed)
            return claimed
        if claimed and claimed not in known:
            logger.warning("ignoring unknown existing_id %r on %r", claimed, item.title)
        while f"REQ-{next_free:03d}" in known or f"REQ-{next_free:03d}" in taken:
            next_free += 1
        new_id = f"REQ-{next_free:03d}"
        taken.add(new_id)
        return new_id

    for index, item in enumerate(draft.requirements, start=1):
        req_id = allocate(item) if prior else f"REQ-{index:03d}"
        title_to_id[item.title.strip().lower()] = req_id

        refs: list[SourceRef] = []
        for ev_id in item.evidence_ids:
            evidence = by_id.get(ev_id)
            if evidence is None:
                logger.warning("dropping invented citation %r on %s", ev_id, req_id)
                continue
            if not (evidence.locator or "").strip():
                # No location means a reader cannot go and check the quote,
                # which is the whole of what a citation is for. Treated exactly
                # like an invented id: dropped, so the requirement renders
                # `derived` rather than sourced against a blank cell.
                logger.warning(
                    "dropping unlocatable citation %r on %s - it becomes derived", ev_id, req_id
                )
                continue
            refs.append(
                SourceRef(
                    evidence_id=evidence.id,
                    source_id=evidence.source_id,
                    locator=evidence.locator,
                    quote=evidence.text[:400],
                )
            )

        # A requirement the refinement did not touch tends to come back with no
        # citations at all - the model re-cites what the new material justifies
        # and lets the rest go. Left alone that demotes every untouched
        # requirement to `derived`, and the PRD starts telling the reader that
        # facts it sourced last week were inferred. The prior version's
        # citations are still valid evidence, so inherit them.
        #
        # Only when the *statement* is unchanged. Inheriting by id alone cannot
        # tell "untouched" from "rewritten and uncited", and the second case
        # attaches evidence for the old claim to the new one: a requirement
        # rewritten from "refund within 14 days" to "within 24 hours" would keep
        # citing a quote that says 14, render as sourced rather than derived,
        # and print the contradiction in the traceability matrix as though it
        # were provenance. A claim nobody cited is `derived` - that is what the
        # word is for.
        if not refs and prior_refs.get(req_id):
            if _same_claim(item.statement, prior_statements.get(req_id, "")):
                # An inherited citation is only as good as the evidence it
                # names. A baseline can carry a dangling id or one with no
                # locator; both would render as provenance for a quote nobody
                # can find, so both are dropped exactly like a model's invented
                # id. Whatever survives still resolves to evidence this run has.
                carried = [
                    ref
                    for ref in prior_refs[req_id]
                    if ref.evidence_id in by_id and (ref.locator or "").strip()
                ]
                dropped = len(prior_refs[req_id]) - len(carried)
                if dropped:
                    logger.warning(
                        "dropped %d invalid inherited citation(s) on %s", dropped, req_id
                    )
                refs = carried
                logger.debug("carried %d citation(s) forward onto %s", len(refs), req_id)
            else:
                logger.info(
                    "%s was rewritten without citations - it becomes `derived` rather than "
                    "inheriting evidence for the previous wording", req_id
                )

        effort = _tshirt(item.effort)
        effort_rationale = (item.effort_rationale or "").strip() or None
        # Same inheritance rule as citations: an untouched requirement keeps
        # its estimate. A *rewritten* one does not - the old size says nothing
        # about the new claim, and keeping it would be the quiet kind of wrong.
        if effort is None and _same_claim(item.statement, prior_statements.get(req_id, "")):
            effort, prior_rationale = prior_effort.get(req_id, (None, None))
            effort_rationale = effort_rationale or prior_rationale
        requirements.append(
            Requirement(
                id=req_id,
                title=item.title.strip() or req_id,
                statement=item.statement.strip(),
                kind=_enum(ReqKind, item.kind, ReqKind.FUNCTIONAL),
                priority=_enum(Priority, item.priority, Priority.SHOULD),
                rationale=item.rationale,
                acceptance_criteria=[c for c in item.acceptance_criteria if c.strip()],
                source_refs=refs,
                tags=item.tags,
                confidence=min(item.confidence, 0.5) if not refs else item.confidence,
                derived=item.derived or not refs,
                effort=effort,
                effort_rationale=effort_rationale if effort else None,
            )
        )

    conflicts = [
        Conflict(
            requirement_ids=[
                title_to_id[t.strip().lower()]
                for t in c.requirement_titles
                if t.strip().lower() in title_to_id
            ],
            description=c.description,
            resolution_hint=c.resolution_hint,
        )
        for c in draft.conflicts
    ]

    questions = [
        OpenQuestion(
            question=q.question,
            why_it_matters=q.why_it_matters,
            blocking=q.blocking,
            source_refs=[
                SourceRef(
                    evidence_id=e,
                    source_id=by_id[e].source_id,
                    locator=by_id[e].locator,
                    quote=by_id[e].text[:400],
                )
                for e in q.evidence_ids
                if e in by_id
            ],
            suggested_answers=_suggestions(q, by_id),
        )
        for q in draft.open_questions
    ]

    return AnalysisResult(
        requirements=requirements,
        conflicts=conflicts,
        open_questions=questions,
        glossary=draft.glossary,
        summary=draft.summary
        or f"{len(requirements)} requirement(s), {len(conflicts)} conflict(s), "
        f"{len(questions)} open question(s).",
    )


def _suggestions(question: DraftQuestion, by_id: dict[str, Evidence]) -> list[SuggestedAnswer]:
    """A question's suggested answers, deduplicated, capped and with real citations.

    The labelling, not the citation, is what keeps a picked suggestion honest:
    a refinement answer re-enters the pipeline as a new source attributed to
    the requester who chose it, never as anything the original sources said,
    so a suggestion with no citation is still a fair option to offer. The
    citations are there to help that person decide, and the rule for them is
    the one requirements follow - an invented or unlocatable id is dropped,
    because a citation the reader cannot go and check is worse than none.
    """
    kept: list[SuggestedAnswer] = []
    seen: set[str] = set()
    for option in question.suggested_answers:
        answer = option.answer.strip()
        fingerprint = " ".join(answer.split()).casefold()
        if not fingerprint or fingerprint in seen:
            continue
        seen.add(fingerprint)
        refs: list[SourceRef] = []
        for ev_id in option.evidence_ids:
            evidence = by_id.get(ev_id)
            if evidence is None or not (evidence.locator or "").strip():
                logger.warning(
                    "dropping invented or unlocatable citation %r on a suggested answer to %r",
                    ev_id, question.question,
                )
                continue
            refs.append(
                SourceRef(
                    evidence_id=evidence.id,
                    source_id=evidence.source_id,
                    locator=evidence.locator,
                    quote=evidence.text[:400],
                )
            )
        kept.append(SuggestedAnswer(answer=answer, rationale=option.rationale, source_refs=refs))
    if len(kept) > MAX_SUGGESTED_ANSWERS:
        logger.warning(
            "keeping %d of %d suggested answers to %r",
            MAX_SUGGESTED_ANSWERS, len(kept), question.question,
        )
    return kept[:MAX_SUGGESTED_ANSWERS]


def _enum(enum_cls, value: str, default):  # noqa: ANN001, ANN202
    try:
        return enum_cls(str(value).strip().lower().replace(" ", "_").replace("-", "_"))
    except ValueError:
        return default


def card():  # noqa: ANN201
    return build_card(
        name="Requirements Analyst",
        description=(
            "Normalises evidence from every source into one de-duplicated, MoSCoW-"
            "prioritised requirement set with conflicts, open questions and a glossary. "
            "Citations are validated against real evidence ids."
        ),
        url=public_url(PORT),
        skills=[
            skill(
                "analyse_requirements",
                "Analyse evidence into requirements",
                "Cluster, de-duplicate, prioritise and conflict-check evidence, producing "
                "testable requirements each traceable to its source.",
                tags=["requirements", "analysis", "prd"],
            )
        ],
    )


def executor() -> SkillExecutor:
    return RequirementsExecutor()


# -- stub mode --------------------------------------------------------------
# Lets the whole pipeline run end-to-end with no API key: each evidence id in
# the prompt becomes one requirement citing itself.


def _stub_requirements(user: str) -> dict[str, Any]:
    ids = re.findall(r"\[id=(ev-[0-9a-f]+)", user)
    return {
        "summary": f"[stub] {len(ids)} requirement(s) derived one-per-evidence.",
        "requirements": [
            {
                "title": f"Stub requirement {i + 1}",
                "statement": f"The system must satisfy the claim recorded in {ev}.",
                "kind": "functional",
                "priority": "should",
                "acceptance_criteria": [f"Behaviour traceable to {ev} is observable."],
                "evidence_ids": [ev],
                "confidence": 0.5,
            }
            for i, ev in enumerate(ids[:25])
        ],
        "open_questions": [
            {
                "question": "Stub mode was used; no real analysis happened.",
                # Options citing the first evidence id, so the demo and the
                # suite exercise the same validation a real answer goes through.
                "suggested_answers": [
                    {
                        "answer": "Re-run with a real model backend before relying on this PRD.",
                        "rationale": "[stub] the requirements above were not analysed.",
                        "evidence_ids": ids[:1],
                    },
                    {
                        "answer": "Keep this stub output as a wiring check only.",
                        "rationale": "[stub] useful for testing the pipeline end to end.",
                    },
                ],
            }
        ],
        "glossary": {},
    }


register_stub("RequirementDraft", _stub_requirements)


def _id_number(req_id: str) -> int:
    """The numeric part of REQ-014, or 0 for anything that is not one."""
    match = re.search(r"(\d+)", req_id or "")
    return int(match.group(1)) if match else 0


def _render_prior(prior: RequirementSet) -> str:
    """The previous version, compactly, for the refinement prompt.

    Ids first and prominent, because the one thing the model must get right is
    reusing them. Acceptance criteria are included: without them the model
    rewrites criteria it has never seen and calls it a revision.
    """
    lines: list[str] = []
    for r in prior.requirements:
        head = f"{r.id} [{r.priority.value}/{r.kind.value}] {r.title}"
        # Existing estimates are shown so the model can carry them forward;
        # without them in view, a refinement quietly loses every size it had.
        if r.effort:
            head += f" (effort: {r.effort})"
        lines.append(f"{head}\n  {r.statement}")
        for criterion in r.acceptance_criteria:
            lines.append(f"  - {criterion}")
    if prior.open_questions:
        lines.append("\nOpen questions still recorded:")
        lines += [
            f"  ? {q.question}" + (" (blocking)" if q.blocking else "")
            for q in prior.open_questions
        ]
    if prior.conflicts:
        lines.append("\nConflicts still recorded:")
        lines += [f"  ! {', '.join(c.requirement_ids)}: {c.description}" for c in prior.conflicts]
    return "\n".join(lines)
