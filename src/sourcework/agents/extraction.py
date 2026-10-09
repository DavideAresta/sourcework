"""Shared evidence-extraction logic.

Four agents (documents, transcripts, images, Confluence) all do the same core
job: take content, return :class:`Evidence`. Only the prompt framing and the
locator semantics differ, so the loop lives here once.

The contract with the model is narrow on purpose - it returns claims, not
requirements. Turning claims into requirements is the requirements analyst's
job, and keeping the two apart is what stops the pipeline inventing scope
during ingestion.
"""

from __future__ import annotations

import logging
import re

from pydantic import BaseModel, Field

from sourcework.agents.prompts import load
from sourcework.llm import LLM, ImageInput
from sourcework.models import Evidence, Modality, SourceDocument

logger = logging.getLogger(__name__)

Block = tuple[str, str]


class EvidenceItem(BaseModel):
    text: str = Field(description="The claim, restated as one self-contained sentence.")
    locator: str | None = Field(
        default=None,
        description=(
            "Where in the source this came from. Copy the [[locator]] of the block, "
            "or give a more precise one shown inside it - a transcript block lists a "
            "timestamp per line, and the line's timestamp is better than the block's."
        ),
    )
    speaker: str | None = Field(default=None, description="Who said it, if known.")
    kind: str = Field(
        default="statement",
        description="One of: statement, decision, action_item, constraint, question, metric.",
    )
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)


class EvidenceDraft(BaseModel):
    summary: str = Field(description="Two or three sentences on what this source is about.")
    items: list[EvidenceItem] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


BASE_SYSTEM = load("extraction_base")

MODALITY_HINTS = {
    Modality.DOCUMENT: load("extraction_document"),
    Modality.TRANSCRIPT: load("extraction_transcript"),
    Modality.IMAGE: load("extraction_image"),
    Modality.CONFLUENCE: load("extraction_confluence"),
    Modality.SPREADSHEET: load("extraction_spreadsheet"),
    Modality.FREETEXT: load("extraction_freetext"),
}


async def extract_evidence(
    llm: LLM,
    source: SourceDocument,
    blocks: list[Block],
    *,
    focus: str | None = None,
    images: list[ImageInput] | None = None,
    locators: set[str] | None = None,
    role: str = "default",
    max_chars_per_batch: int = 12000,
) -> tuple[list[Evidence], str, list[str]]:
    """Run the extraction over ``blocks``, batching to stay inside context.

    ``locators`` widens what a claim is allowed to cite beyond the block markers.
    A transcript block is a window of twenty-five cues carrying the *first* cue's
    locator, so without this the finest attribution possible is one point per
    twenty-five - and a model that correctly cited the line it read would have
    that answer thrown away for not matching a block marker.

    Returns ``(evidence, summary, warnings)``.
    """
    system = BASE_SYSTEM + "\n\n" + MODALITY_HINTS.get(source.modality, "")
    if focus:
        system += "\n\n" + load("extraction_focus", focus=focus)

    batches = _batch(blocks, max_chars_per_batch)
    if not batches and images:
        batches = [[("image", "(see attached image)")]]

    evidence: list[Evidence] = []
    summaries: list[str] = []
    warnings: list[str] = []
    unplaced: list[str | None] = []  # what the model called each claim nothing could place

    for index, batch in enumerate(batches, start=1):
        rendered = "\n\n".join(f"[[{loc}]]\n{text}" for loc, text in batch)
        user = (
            f"Source: {source.title} ({source.modality.value})\n"
            f"Part {index} of {len(batches)}.\n\n<<<CONTENT>>>\n{rendered}"
        )
        try:
            draft = await llm.structured(
                system,
                user,
                EvidenceDraft,
                images=images if index == 1 else None,
                role=role,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("extraction failed on batch %d of %s", index, source.title)
            warnings.append(f"batch {index} failed: {type(exc).__name__}: {exc}")
            continue

        summaries.append(draft.summary)
        warnings.extend(draft.warnings)
        allowed = {loc for loc, _ in batch} | (locators or set())
        # Only when the batch *is* one block: then every claim in it demonstrably
        # came from that block. Across several, the old fallback to the first
        # one attributed the whole batch to whatever happened to be at the top -
        # a locator that is precise, confident and wrong, which is worse for a
        # reader than the empty cell they would otherwise have questioned.
        fallback = batch[0][0] if len(batch) == 1 else None
        for item in draft.items:
            if not item.text.strip():
                continue
            locator = (
                _resolve_locator(item.locator, allowed)
                or _locate_by_reference(item.locator, batch)
                or _locate_by_text(item.text, batch)
                or fallback
            )
            if locator is None:
                unplaced.append(item.locator)
            evidence.append(
                Evidence(
                    source_id=source.id,
                    modality=source.modality,
                    text=item.text.strip(),
                    locator=locator,
                    speaker=item.speaker,
                    kind=item.kind,
                    confidence=item.confidence,
                )
            )

    if unplaced:
        # Said out loud, with what the model actually wrote. An unplaced claim
        # used to lose its locator silently; the first sign was the analyst
        # dropping its citations, in the mesh log and never in the run's stats.
        # A demo-pack run on claude-code lost half of one PDF's locators that
        # way and could not be diagnosed afterwards, because nothing had kept
        # the locators it had been given.
        named = sorted({c.strip() for c in unplaced if c and c.strip()})
        given = (
            "locators given: " + ", ".join(repr(c) for c in named[:3])
            + (f" and {len(named) - 3} more" if len(named) > 3 else "")
            if named
            else "no locator given"
        )
        warnings.append(
            f"{len(unplaced)} of {len(evidence)} claim(s) could not be placed in the "
            f"source, so any citation of them will be dropped ({given})"
        )
        logger.warning("unplaced claims in %s, locators given: %r", source.title, unplaced)

    return evidence, " ".join(summaries).strip(), warnings


def _locate_by_reference(claimed: str | None, batch: list[Block]) -> str | None:
    """The block containing the reference a model cited, when only one does.

    Specs number themselves. Asked where a claim came from, a model reading a
    requirements document answers `BR-04`, not `p.2` - which is a real reference
    a reader could search for, and is not a locator this code can validate,
    because an invented one looks identical.

    Unless it appears in the text. `BR-04` occurring in exactly one block is
    evidence the model read it there, and that block's locator is the position
    the reader actually needs. Measured on the demo pack: this is the difference
    between 30 of 37 claims from a spec being unplaced and almost none.

    Kept separate from :func:`_locate_by_text`, which matches the *claim*: this
    matches the reference and so needs no length floor - `BR-04` is short
    precisely because it is an identifier.
    """
    if not claimed or len(claimed.strip()) < 3:
        return None
    needle = " ".join(claimed.split()).casefold()
    hits = [loc for loc, body in batch if needle in " ".join(body.split()).casefold()]
    return hits[0] if len(hits) == 1 else None


def _locate_by_text(claim: str, batch: list[Block]) -> str | None:
    """The block a claim was quoted from, when exactly one contains it.

    A model that cites `BR-04` rather than `p.2` has named something real and
    unmatchable - the reference is inside the page, and the page is what the
    reader needs. But the claim text is usually lifted almost verbatim from the
    block, and *that* can be checked rather than guessed.

    Only when exactly one block matches. Two blocks containing the same sentence
    means this cannot tell them apart, and the whole point of the surrounding
    code is that a locator nobody can stand behind is worse than none.
    """
    needle = " ".join(claim.split()).casefold()
    if len(needle) < 24:  # too short to identify a block rather than coincide
        return None
    hits = [loc for loc, body in batch if needle in " ".join(body.split()).casefold()]
    return hits[0] if len(hits) == 1 else None


_TIMESTAMP = re.compile(r"\d{1,2}:\d{2}(?::\d{2})?")

_LABEL = re.compile(r"(?:heading|section)\s*:\s*", re.IGNORECASE)
"""A section label. Some readers put it in their locators, some models in their
answers, and the two do not agree on when."""

_QUALIFIER = re.compile(r"\s*(?:[(\[,;:]|[-–—]\s)")
"""What separates a locator from detail a model appended to it: ``p.2 (BR-05)``,
``slide 4, title``, ``Scope - exceptions``. A bare space is deliberately not
one, or the heading ``Return`` would claim ``Return window``."""


def _resolve_locator(claimed: str | None, allowed: set[str]) -> str | None:
    """The canonical locator a model meant, or ``None`` if it named nothing real.

    Five passes, each looser than the last and all stricter than the model's
    likely sloppiness:

    * exact, which is what the prompt asks for and usually gets;
    * ignoring case, surrounding whitespace and the ``[[ ]]`` a model sometimes
      copies along with the value;
    * ignoring a ``heading:`` / ``section:`` label on either side. The
      markdown and HTML readers name a section by its bare heading, Confluence
      by ``heading: Scope``, and a model writes whichever it last saw. The
      label is not part of the place, yet it cost every one of 26 claims from
      the demo pack's refinement notes their locator on claude-code;
    * a real locator with detail appended - ``p.2 (BR-05)``. The model was more
      precise than asked, and the same run lost 31 of 39 page numbers from the
      business requirements to it. The position is what the reader can check,
      so that is what is kept; the qualifier is the model's word and is
      dropped rather than trusted;
    * for anything containing a timestamp, matching on the timestamp alone -
      a transcript locator is ``00:12:40 Priya Raman`` and a model citing the
      line it read writes ``00:12:40``. Returning the canonical form keeps the
      speaker attached.

    ``None`` for anything else, deliberately. A locator is a promise that a
    reader can go and look; one that resolves to the wrong place is worth less
    than an empty cell, because the empty cell gets questioned.
    """
    if not claimed:
        return None
    if claimed in allowed:
        return claimed

    def tidy(value: str) -> str:
        return value.strip().strip("[]").strip().casefold()

    wanted = tidy(claimed)
    by_tidy = {tidy(a): a for a in allowed}
    if wanted in by_tidy:
        return by_tidy[wanted]

    def unlabelled(value: str) -> str:
        found = _LABEL.match(value)
        return value[found.end():] if found else value

    bare = unlabelled(wanted)
    by_bare: dict[str, str] = {}
    # Unlabelled first, so where a DOCX offers both `heading: Scope` (the
    # heading line alone) and `Scope` (the text under it), the text wins.
    for key in sorted(by_tidy, key=lambda k: bool(_LABEL.match(k))):
        by_bare.setdefault(unlabelled(key), by_tidy[key])
    if bare in by_bare:
        return by_bare[bare]

    # Longest first: with both `Scope` and `Scope (phase 1)` on offer,
    # `Scope (phase 1), BR-02` means the second, and only the order can tell.
    for key in sorted(by_bare, key=len, reverse=True):
        if key and bare.startswith(key) and _QUALIFIER.match(bare, len(key)):
            return by_bare[key]

    stamp = _TIMESTAMP.search(claimed)
    if stamp is None:
        return None
    for candidate in allowed:
        found = _TIMESTAMP.search(candidate)
        if found and found.group() == stamp.group():
            return candidate
    return None


def _batch(blocks: list[Block], max_chars: int) -> list[list[Block]]:
    batches: list[list[Block]] = []
    current: list[Block] = []
    size = 0
    for block in blocks:
        if current and size + len(block[1]) > max_chars:
            batches.append(current)
            current, size = [], 0
        current.append(block)
        size += len(block[1])
    if current:
        batches.append(current)
    return batches
