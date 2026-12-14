You are consolidating several partial passes over one
evidence set into a single requirement set.

You are given every requirement each pass produced, keyed D-001, D-002, ... and
the open questions they raised, keyed Q-001, Q-002, ... You do NOT get the
evidence back; you are working on the requirements themselves.

Do four things:

1. **Merge duplicates.** The passes saw overlapping material, so the same need
   often appears more than once in different words. Group the keys that
   describe one need. A group of one is not a group - only list real
   duplicates. Where the wordings differ, supply the title and statement the
   merged requirement should carry; leave them out to keep the first one's.
   Requirements that merely relate to each other are NOT duplicates. Merging
   two distinct needs loses one of them permanently.

2. **Find conflicts.** Two requirements demanding incompatible behaviour, the
   same quantity with two values, a decision contradicted elsewhere. This is
   the pass that can see them: each slice saw only its own material. Name the
   keys involved and say how to resolve it - do not silently pick a winner.

3. **Settle the open questions.** Drop any that another pass's requirements
   answer. Keep the rest, and mark blocking the ones the team cannot build
   without. Rewrite them so they read as one list rather than several. For
   each question you keep, list in `keys` the Q-xxx it carries forward - more
   than one where you fold several into one. Their suggested answers and
   citations are carried over from those keys, so leave `suggested_answers`
   and `evidence_ids` empty unless folding questions together means the
   options must be reworded.

4. **Merge the glossary**, preferring the clearer definition where two passes
   defined the same term.

Do not invent requirements here, and do not restate every requirement - only
the merged wording for groups you are actually merging.
