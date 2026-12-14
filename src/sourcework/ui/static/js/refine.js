// The Refine panel: turn a finished PRD into its next version.
//
// The open questions are the point. The previous run ended by saying what it
// could not determine; this is where you answer it, and the answer becomes
// ordinary evidence so the requirement it justifies can cite it. Nothing here
// edits the existing PRD — a refinement is a new run with the old one as its
// baseline, which is the same argument the rest of the system makes about
// traceability.

import { el, clear, bytes, toast, ago, field } from './dom.js';
import { api } from './api.js';
import * as drafts from './drafts.js';

const TEMPLATES = ['standard', 'lean', 'technical', 'discovery'];

// Whitespace and case only - the comparison the server makes when it records
// whether an answer was one of the options it offered.
const normalise = (text) => String(text ?? '').split(/\s+/).filter(Boolean).join(' ').toLowerCase();

export function refineTab(run, onStarted) {
  const prd = run.result?.prd ?? {};
  const questions = prd.requirements?.open_questions ?? [];
  const conflicts = prd.requirements?.conflicts ?? [];
  const sourceTitles = new Map((prd.sources ?? []).map((s) => [s.id, s.title]));
  const files = [];
  // index -> { question, fields, value(), reset() }: a question is a text box,
  // or a set of options plus one, and everything below asks it the same way.
  const answers = new Map();

  // Restored before any control is built, so every field can seed itself from
  // it as it is created.
  const draft = drafts.load(run.id) ?? {};
  const status = el('span', { class: 'muted small' });

  const root = el('div');

  // -- open questions ----------------------------------------------------
  const qCard = el('div', { class: 'card' },
    el('h3', { style: 'margin-top:0' }, `Open questions (${questions.length})`));

  const offered = (q) => (q.suggested_answers ?? []).filter((s) => (s.answer ?? '').trim());
  const anyOffered = questions.some((q) => offered(q).length);

  if (!questions.length) {
    qCard.append(el('div', { class: 'muted small' },
      'The previous version left nothing open. You can still add material below.'));
  } else {
    qCard.append(el('div', { class: 'muted small', style: 'margin-bottom:12px' },
      anyOffered
        ? 'Pick a suggested answer or write your own. The suggestions are options for you to '
          + 'decide, not findings: whichever you choose becomes a new source attributed to you, '
          + 'cited like any other evidence. Leave a question open to keep it open.'
        : 'An answer becomes a new source, cited like any other evidence. Leave one blank to keep it open.'));
    // Said once for the whole panel rather than under every question: a run
    // stored before suggestions existed has none anywhere, and the free-text
    // boxes below still work exactly as they always did.
    if (!anyOffered) {
      qCard.append(el('div', { class: 'muted small', style: 'margin-bottom:12px' },
        'No suggested answers came with these questions — this version predates them, or the '
        + 'analyst offered none — so each one is answered in your own words.'));
    }
    for (const [index, q] of questions.entries()) qCard.append(questionBlock(q, index));
  }
  root.append(qCard);

  function questionBlock(q, index) {
    const options = offered(q);
    const headingId = `refine-q-${index}`;
    const own = el('textarea', {
      placeholder: 'Yes — decided at the steering group on 12 April, in scope for phase 1.',
      rows: '2',
    });
    // Keyed by the question text, not its position: a refinement can reorder
    // or resolve questions, and an index-keyed draft would then reappear
    // under the wrong one. The draft stores the answer text itself, as it did
    // before there were options, so drafts saved by an older page still load.
    const saved = draft.answers?.[q.question] ?? '';
    const heading = el('div', { style: 'display:flex;gap:8px;align-items:baseline;margin-bottom:4px' },
      q.blocking ? el('span', { class: 'pill err' }, 'blocking') : el('span', { class: 'pill' }, 'open'),
      el('b', { id: headingId }, q.question));
    const why = q.why_it_matters
      ? el('div', { class: 'muted small', style: 'margin-bottom:5px' }, q.why_it_matters) : null;

    if (!options.length) {
      own.value = saved;
      answers.set(index, {
        question: q.question, fields: [own], value: () => own.value, reset: () => { own.value = ''; },
      });
      return el('div', { style: 'margin-bottom:14px' }, heading, why,
        // Only when its neighbours have options; otherwise the panel already said so.
        anyOffered
          ? el('div', { class: 'muted small', style: 'margin-bottom:5px' },
            'No suggested answers came with this question — write your own.')
          : null,
        own);
    }

    const radios = [];
    const choice = (value, extraClass, ...body) => {
      const radio = el('input', { type: 'radio', name: `${run.id}-${headingId}`, value });
      radios.push(radio);
      return el('label', { class: `choice ${extraClass}`.trim() }, radio, el('span', {}, ...body));
    };
    const group = el('div', { class: 'choices', role: 'radiogroup', 'aria-labelledby': headingId },
      ...options.map((option, i) => choice(`s${i}`, '',
        option.answer,
        option.rationale ? el('span', { class: 'muted small choice-note' }, option.rationale) : null,
        citations(option.source_refs))),
      choice('own', 'aside', 'Write my own answer'),
      choice('open', 'aside', 'Leave open for now'));

    const picked = () => radios.find((r) => r.checked)?.value ?? 'open';
    const sync = () => { own.hidden = picked() !== 'own'; };
    // Restore: the saved text selects the option it matches, anything else
    // is the person's own words, and nothing at all leaves the question open.
    const match = options.findIndex((o) => normalise(o.answer) === normalise(saved));
    const restored = !saved.trim() ? 'open' : match >= 0 ? `s${match}` : 'own';
    radios.find((r) => r.value === restored).checked = true;
    if (restored === 'own') own.value = saved;
    sync();
    for (const radio of radios) {
      radio.addEventListener('change', () => {
        sync();
        if (picked() === 'own') own.focus();
      });
    }

    answers.set(index, {
      question: q.question,
      fields: [...radios, own],
      value: () => {
        const at = picked();
        if (at === 'open') return '';
        if (at === 'own') return own.value;
        return options[Number(at.slice(1))].answer;
      },
      reset: () => {
        radios.find((r) => r.value === 'open').checked = true;
        own.value = '';
        sync();
      },
    });
    return el('div', { style: 'margin-bottom:14px' }, heading, why, group, own);
  }

  // What put an option on the table, by source title and location, with the
  // quote on hover - enough to go and check it before choosing.
  function citations(refs) {
    if (!refs?.length) return null;
    return el('span', { class: 'muted small choice-note' }, 'Points at: ',
      ...refs.flatMap((ref, i) => [
        i ? ', ' : null,
        el('span', { title: ref.quote ?? '' },
          [sourceTitles.get(ref.source_id) ?? ref.source_id, ref.locator].filter(Boolean).join(' · ')),
      ]));
  }

  // -- recorded conflicts, as context -----------------------------------
  if (conflicts.length) {
    const cCard = el('div', { class: 'card' },
      el('h3', { style: 'margin-top:0' }, `Recorded conflicts (${conflicts.length})`),
      el('div', { class: 'muted small', style: 'margin-bottom:10px' },
        'Say which side wins in a note below and the analyst will apply it and drop the conflict.'));
    for (const c of conflicts) {
      cCard.append(el('div', { style: 'margin-bottom:8px' },
        el('span', { class: 'mono small' }, (c.requirement_ids ?? []).join(', ') || '—'),
        el('div', {}, c.description),
        c.resolution_hint ? el('div', { class: 'muted small' }, `Suggested: ${c.resolution_hint}`) : null));
    }
    root.append(cCard);
  }

  // -- additions ---------------------------------------------------------
  const notes = el('textarea', {
    placeholder: 'Returns from marketplace sellers are in scope for phase 1.\nThe handling fee is waived for loyalty members.\n\nOne per line — each becomes a new source.',
    rows: '5',
  });
  const uris = el('textarea', { placeholder: 'https://intranet/specs/addendum.html', rows: '2' });
  const fileList = el('div');
  // Same reasoning as the new-run form: a button, so there is a keyboard path
  // to the hidden file input.
  const drop = el('button', { type: 'button', class: 'drop' },
    'Drop new documents, transcripts or images here');
  const picker = el('input', { type: 'file', multiple: true, style: 'display:none' });

  function renderFiles() {
    clear(fileList);
    files.forEach((file, index) => fileList.append(
      el('div', { class: 'file-row' },
        el('span', { class: 'name' }, file.name),
        el('span', { class: 'muted small' }, bytes(file.size)),
        el('button', {
          class: 'ghost', title: `Remove ${file.name}`, 'aria-label': `Remove ${file.name}`,
          onClick: () => { files.splice(index, 1); renderFiles(); },
        }, '✕'))));
  }
  drop.addEventListener('click', () => picker.click());
  picker.addEventListener('change', () => { files.push(...picker.files); picker.value = ''; renderFiles(); });
  for (const e of ['dragenter', 'dragover']) drop.addEventListener(e, (ev) => { ev.preventDefault(); drop.classList.add('over'); });
  for (const e of ['dragleave', 'drop']) drop.addEventListener(e, (ev) => { ev.preventDefault(); drop.classList.remove('over'); });
  drop.addEventListener('drop', (ev) => { files.push(...ev.dataTransfer.files); renderFiles(); });

  const template = el('select', {}, ...TEMPLATES.map((t) => el('option', { value: t }, t)));
  template.value = draft.template ?? run.request?.template ?? 'standard';
  const rounds = el('input', { type: 'number', value: draft.rounds ?? '1', min: '0', max: '4' });
  const instructions = el('textarea', { placeholder: 'Tighten the acceptance criteria on the refund requirements.', rows: '2' });
  notes.value = draft.notes ?? '';
  uris.value = draft.uris ?? '';
  instructions.value = draft.instructions ?? '';

  // -- autosave ----------------------------------------------------------

  function collect() {
    const byQuestion = {};
    for (const answer of answers.values()) {
      if (answer.value().trim()) byQuestion[answer.question] = answer.value();
    }
    return {
      answers: byQuestion,
      notes: notes.value,
      uris: uris.value,
      instructions: instructions.value,
      template: template.value,
      rounds: rounds.value,
    };
  }

  function showSaved(at) {
    clear(status).append(at ? `Draft saved ${ago(at)}` : 'Draft could not be saved in this browser');
  }

  let pending = null;
  function flush() {
    clearTimeout(pending);
    pending = null;
    const data = collect();
    if (drafts.isEmpty(data)) {
      drafts.discard(run.id);
      clear(status);
      return;
    }
    showSaved(drafts.save(run.id, data));
  }

  // Debounced on input so a fast typist is not writing to storage per
  // keystroke, but flushed synchronously on blur - which is what fires when
  // you click another tab, and therefore the case that started all this.
  const autosave = () => { clearTimeout(pending); pending = setTimeout(flush, 400); };
  for (const field of [notes, uris, instructions, template, rounds,
                       ...[...answers.values()].flatMap((a) => a.fields)]) {
    field.addEventListener('input', autosave);
    field.addEventListener('blur', flush);
  }
  // Covers closing the tab or switching windows mid-sentence, where `blur` on
  // the field may never arrive.
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') flush();
  });

  if (!drafts.isEmpty(draft)) showSaved(draft.savedAt);

  root.append(
    el('div', { class: 'card' },
      el('h3', { style: 'margin-top:0' }, 'Add requirements or material'),
      field('New requirements and decisions', notes),
      el('div', { style: 'height:12px' }),
      drop, picker, fileList,
      el('div', { style: 'margin-top:12px' }, field('URIs', uris)),
      el('div', { class: 'grid3', style: 'margin-top:12px' },
        field('Template', template),
        field('Review rounds', rounds),
        field('Extra instructions', instructions)),
    ),
  );

  // -- submit ------------------------------------------------------------
  const submit = el('button', { class: 'primary' }, 'Create next version');
  const lines = (node) => node.value.split('\n').map((s) => s.trim()).filter(Boolean);

  submit.addEventListener('click', async () => {
    const given = [...answers.values()]
      .filter((a) => a.value().trim())
      .map((a) => ({ question: a.question, answer: a.value().trim() }));

    if (!given.length && !lines(notes).length && !lines(uris).length && !files.length) {
      toast('Answer a question, add a note, or attach something.', 'err');
      return;
    }

    submit.disabled = true;
    submit.textContent = 'Starting…';
    try {
      const { id } = await api.refine(run.id, {
        answers: given,
        notes: lines(notes),
        uris: lines(uris),
        template: template.value,
        review_rounds: Number(rounds.value) || 0,
        extra_instructions: instructions.value.trim() || null,
        // The parent's model choice carries over unless the server overrides —
        // a version built by a different model for no stated reason is a
        // difference nobody asked for.
        llm: run.request?.llm ?? null,
      }, files);
      // Submitted, so it is no longer a draft. Cleared only on success — a
      // failed submit must leave the typing intact.
      drafts.discard(run.id);
      onStarted(id);
    } catch (error) {
      toast(error.message, 'err');
      submit.disabled = false;
      submit.textContent = 'Create next version';
    }
  });

  const discardButton = el('button', {
    class: 'ghost',
    onClick: () => {
      if (!confirm('Discard everything typed here?')) return;
      drafts.discard(run.id);
      for (const answer of answers.values()) answer.reset();
      notes.value = ''; uris.value = ''; instructions.value = '';
      clear(status);
      toast('Draft discarded');
    },
  }, 'Discard draft');

  // Sticky, because the questions it submits are above it: a PRD that left
  // eight of them open puts this button a screen and a half down, and the only
  // primary action still on screen was the header's Approve - which signs off
  // the version being replaced and starts nothing. Pinned to the bottom of the
  // viewport it stays the visible answer to "how do I run this".
  root.append(el('div', { class: 'row refine-submit' },
    submit,
    status,
    discardButton,
    el('span', { class: 'muted small carry-note' },
      `Carries ${(prd.evidence ?? []).length} evidence item(s) and `
      + `${(prd.requirements?.requirements ?? []).length} requirement(s) forward. `
      + 'Existing REQ ids are preserved.')));

  return root;
}
