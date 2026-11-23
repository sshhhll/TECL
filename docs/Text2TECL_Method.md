# Text2TECL Method: Schema-Guided Prompt-and-Repair Semantic Parsing

This document specifies the inference-time method for converting natural-language clinical-trial eligibility criteria into TECL. The method is a two-stage prompt-and-repair pipeline: schema-guided generation first asks the LLM to produce TECL directly, and validator-guided repair then fixes residual formal or faithfulness problems. It uses a standard OpenAI-compatible LLM API together with deterministic canonicalization, TECL validation, source-obligation checking, schema-policy guidance, and local repair. TECL is the only final target representation.

The method is designed for black-box LLMs: the model proposes and repairs TECL, while deterministic modules enforce the target-language contract and expose missed source meanings. The system outputs canonical TECL when the result is valid and source-consistent; otherwise it returns the best canonical candidate with structured diagnostics.

---

## Method-specific Terms

TECL constructs (Criterion, Clause, `polarity`, `logic_tree`, `non_computable`, ...) are defined in `TECL_Language_Specification.md`. Four terms belong to this method rather than to the language:

| Term | Meaning in this document |
|---|---|
| Source obligation | A conservative reminder extracted by rules from the input text, such as "this text mentions ECOG" or "this text has an MRI-confirmed finding". It is not a label, not a reference translation, and not a second target language. |
| Schema card | A compact prompt section, generated from the validator runtime, listing legal TECL fields, subjects, operators, logic forms, and policy rules. |
| Repair prompt | A second LLM call that receives the original text, the current TECL, the validator errors, and the unmet source obligations, then edits the TECL locally. |
| Diagnostics | The structured record of what passed, what failed, and which source obligations or validator rules remain unresolved. |

The central rule of the method is simple: every automatic step may enforce TECL form or remind the model of visible source obligations, but no automatic step may invent missing medical thresholds; the few rewrites that do drop content are tabulated in §5.

---

## 1. Task Definition

Given an eligibility text `x`, the goal is to produce one canonical TECL document `y`: the implementation reads one text string and writes one JSON TECL document.

An acceptable output must satisfy three requirements:

1. **Formal validity.** The output must be a non-empty JSON array of TECL Criterion objects. Clause fields, operator names, operator arguments, comparator values, temporal expressions, related-person structures, and logic-tree references must satisfy the TECL schema.
2. **Source faithfulness.** Thresholds, units, named scales, time windows, evidence sources, related persons, branch conditions, exception scope, sequence/stability semantics, underspecified judgment phrases, and inclusion/exclusion scope in the source text must not be silently dropped or invented.
3. **TECL policy consistency.** Semantically similar criteria should use the same operator family. For example, ECOG/NYHA/MELD should be represented with score or classification operators; CT/MRI/biopsy confirmation should preserve evidence semantics; partner, family, donor, parent, or guardian criteria should use related-person qualifiers.

The task input is exactly one field: `eligibility_text`. Inclusion/exclusion polarity must therefore be visible in that text, either through original headings such as `Inclusion Criteria:` / `Exclusion Criteria:` or through normalized prefixes such as `Inclusion criterion:` / `Exclusion criterion:`. The model must recover each Criterion's `polarity` from this visible scope; no metadata field supplies it. When an input file carries the section in a separate `polarity`/`section` field, the loader folds it into the text prefix before inference rather than passing it as a hidden answer.

The method does not introduce a second target language, does not generate multiple candidates for voting, and does not depend on downstream query backends. Downstream backend binding can use the canonical TECL result; human reviewers can inspect the same canonical TECL and diagnostics.

---

## 2. Method Overview

The method is a two-stage prompt-and-repair pipeline.

| Stage | Name | Main function |
|---|---|---|
| 1 | Schema-guided TECL generation | Ask the LLM to generate TECL directly from eligibility text whose inclusion/exclusion scope is visible in the text, with source obligations and a compact TECL schema card in the prompt. |
| 2 | Validator-guided semantic repair | Canonicalize the output, validate it, check source coverage and policy-sensitive obligations, then ask the LLM for minimal local repair if needed. |

Source-obligation extraction and deterministic canonicalization are not separate semantic targets. They are method-side controls that help the model reach the single final TECL representation.

The single-sample flow implemented in `convert_one_text` (in `tecl/text2tecl.py`) is:

```text
Input: eligibility_text x with explicit or normalized inclusion/exclusion scope
Output: canonical TECL or structured diagnostics

1. Extract source obligations O(x): conservative reminders about facts visibly present in the input text.
2. Prompt the LLM to generate TECL using the input text, the source obligations, and the TECL schema card.
3. Parse and canonicalize deterministic surface variants.
4. Run the TECL validator and source-obligation checker.
5. If the result is valid and source-consistent, return canonical TECL.
6. Otherwise, prompt the LLM to repair the current TECL using validator feedback,
   source-obligation issues, and repair hints.
7. Repeat repair for a small fixed number of rounds, then return the final
   canonical candidate and diagnostics.
```

---

## 3. TECL Schema Card

Each LLM prompt includes a compact schema card generated from the local TECL runtime. This keeps the prompt synchronized with the validator instead of relying on a manually copied schema fragment.

The schema card contains:

| Component | Content |
|---|---|
| Root contract | Output is a non-empty JSON array; each item has `polarity`, `logic_tree`, and `clauses`. |
| Clause contract | Allowed clause fields, legal subjects, subject-specific states, and restrictions on pseudo-states. |
| Logic tree contract | `AND`, `OR`, `NOT`, `AT_LEAST_N_OF`, `AT_MOST_N_OF`, `EXACTLY_N_OF`, and valid clause-reference rules. |
| Operator contract | All legal operators and required fields for each operator, including compare, score, evidence, count, cohort, sequence, and review operators. |
| Qualifier contract | Legal `source_modality`, `related_person`, and `temporal` structures. |
| Semantic policies | Common TECL usage rules for polarity recovery, score scales, evidence conclusions, exception logic, sex-specific applicability, stability, continuous duration, and non-computable judgments. |

The schema card is how generation is constrained to the TECL schema over a black-box chat API: it carries the contract the validator enforces — legal fields, subjects, states, operators with their required parameters, logic forms, and the qualifier structures the validator checks — into every prompt (qualifier fields the validator does not check, such as `polarity_of_finding` and `window_direction`, are not on the card), and the validator then checks the decidable part of that contract on the returned candidate and reports whatever falls outside it, for the repair step to fix. The card's enumerations — subjects, states, operators and their required fields, comparators, modalities, roles, temporal relations — are generated from the validator runtime rather than copied by hand, so those cannot drift apart from what the validator enforces; the card's prose policies are written by hand alongside them. The card serves the repair step as well: when the validator reports a shape or policy problem, the contract it was judged against is already in the prompt.

---

## 4. Source Obligations

Source obligations are conservative, rule-extracted reminders about meanings that are visibly present in the input text. They are not labels, not reference TECL, and not an intermediate language. They only tell the LLM and checker which source-side phenomena should not disappear. (In the accompanying paper the same objects are the checkable source constraints of the eligibility text, written there as the set extracted from the source before generation; "source obligation" is this implementation's name for them.)

Implemented obligation families include:

| Source signal | Obligation kind | Expected TECL behavior |
|---|---|---|
| ECOG, Karnofsky, NYHA, MELD, Child-Pugh, CTCAE grade | `score_threshold`, `qualitative_classification`, `score_or_composite` | Use score, classification, or composite operators rather than generic text. |
| a bounded count (“at least … no more than …”), prior regimens, repeated episodes | `count` | Use count ranges. A bare “no more than N” does not fire the cue. |
| “either”, “any of”, “at least 2 of” with a digit | `or_or_n_of_m` | Use OR, or AT_LEAST_N_OF. A spelled-out numeral (“at least two of”) does not fire the cue. |
| consecutive measurements, stable dose, no interruption, returned to baseline | `consecutive`, `stability` | Use sequence or stability operators. |
| continuous use for at least N days/weeks/months/years | `duration_continuous` | Use `continuous_for` or `duration_at_least`, not repeated-value operators. |
| within, before, after, prior to, screening, first dose, last dose; numeric windows such as 6 months or 14 days | `temporal`, `temporal_quantity` | Preserve temporal anchors and stated time quantities in `qualifier.temporal`. |
| if, unless, except, for males/females, with/without branch | `conditional_logic`, `exception_logic` | Encode applicability and exception scope with Boolean logic. |
| CT, MRI, radiographic, biopsy, histology, cytology, report, medical record | `evidence`, `evidence_supports` | Use unstructured-evidence operators and source modality; use `evidence_supports` for confirmed, documented, or ruled-out conclusions. |
| family history, first-degree relative, parent, guardian, spouse, partner, donor | `related_person` | Use `qualifier.related_person`; do not silently bind the fact to the patient. |
| investigator judgment, adequate, suitable, willing, able to comply | `review` | Represent the judgmental part with `non_computable`; keep computable parts computable. |
| percentile, cohort, CDC, percent decrease/increase/change | `cohort`, `percent_change` | Use cohort or percent-change operators. |

The extractor is intentionally conservative. A weak or ambiguous cue should not force a structure that the source text does not support, because over-triggering can cause hallucinated TECL. For example, a modality word alone is not treated as evidence unless the text says the finding is confirmed, documented, visible, shown, proven, diagnosed, or otherwise supported by that modality; this avoids forcing evidence operators for phrases such as “contraindications for MR imaging.” The fixed phrases `biopsy-proven`, `histologically`/`cytologically confirmed`, `pathology report` and `medical record` are the exception: they fire on their own.

Coverage is therefore partial by construction. The families in the table above, plus the polarity scope of §6.2, are the meanings the method can machine-check against the source. Other content — most notably a plain numeric threshold outside the score, count, temporal, and percent-change families — is checked for TECL form by the validator but not for presence against the source text; that residue is what the returned diagnostics exist for.

---

## 5. Stage 1: Schema-Guided TECL Generation

The generation step calls the LLM with:

1. `eligibility_text`, including original headings or normalized section prefixes;
2. source obligations;
3. the generated TECL schema card;
4. concise instructions to return JSON only.

The model is asked to generate TECL directly:

```text
Return JSON only. TECL is the final target language.
Build the smallest TECL document that preserves the source eligibility text.
Recover polarity from Inclusion/Exclusion headings or prefixes in the text.
Use one Criterion for one criterion-level statement; mixed eligibility blocks may produce multiple Criterion objects.
Prefer canonical TECL.
```

The method tolerates only deterministic surface variants that can be normalized without medical inference. Examples:

| Surface variant | Deterministic canonicalization |
|---|---|
| `{ "tecl": [...] }`, `{ "criteria": [...] }` | root TECL array |
| polarity aliases such as `include`, `exclude` | `inclusion`, `exclusion` |
| `gte`, `lte`, `eq`, `ne` | TECL comparator enum |
| `operator` as a string or `{ "name": ... }` | canonical operator object |
| `lhs/comparator/rhs` without `op` | add `operator.op = "compare"` |
| logic reference objects such as `{ "ref": "c1" }` | clause-id string |
| simple logic call strings or operator-form logic nodes | TECL Boolean/K-of-M logic tree |
| `source_modality: "CT scan"` or `"medical record"` | legal `source_modality` enum |
| `related_person` as a string, singleton list, or relationship alias | one legal RelatedPerson object |
| temporal anchor aliases such as “within 14 days before first dose” | TECL TemporalExpression when the anchor and window are determined; the direction is not inferred, so `window_direction` must be written explicitly as specification §5.4 requires |
| sex as `concept: "male"` plus `exists` | `in_value_set(attribute="Person.sex")` |
| count range bounds as unitless quantities | integer `low` and `high` for count ranges |

Most of these rewrites are equivalence-preserving. The canonicalizer must not turn vague medical language into invented thresholds: “adequate renal function” cannot become a creatinine cutoff unless that cutoff appears in the source. A minority is not equivalence-preserving, and a reader inspecting canonical TECL should know which.

**Completion defaults** fill a required field the model omitted, so a candidate reaches the validator as a well-formed object instead of failing on a purely formal gap:

| Situation | Default supplied | Warning tag |
|---|---|---|
| `non_computable` with no `kind`/`rationale` | `kind: "underspecified"` and a generic rationale | `fill_noncomputable_minimum` |
| a `concept` but no `operator` | `operator: {"op": "exists"}` | `missing_operator_default_exists` |
| `score_threshold` with a `threshold` but no `comparator` | `"between"` when the threshold is an object (a single `Quantity` included), `"<="` when it is a bare number | `score_default_comparator` |
| `source_modality` that normalizes to `"other"` | `source_modality_detail` from the given value | none |
| a bare number where a `Quantity` is required | `{"number": 18, "unit": "1"}` | none |

**Shape rewrites** restructure a clause instead of filling a blank. The main ones: an `lhs`-less `compare` and a `LabResult` state-as-value become `in_value_set` over the subject's `.value`; an evidence alias such as `imaging_confirmed` becomes `evidence_supports` and adds `polarity_of_finding: "present"`; a free-text leaf inside the `of` list of a threshold node is materialized as an `Observation`/`exists` clause; a `Person` state is dropped, or turns the clause into an `Observation` when written as `present`/`has` with `exists`. Each announces itself with a warning tag, and a few further rewrites of the same class do likewise.

Two of these are worth avoiding in the generated candidate. A logic-tree leaf written `{"non_computable": "consent obtained"}` is materialized as an ordinary `Observation`/`exists` clause, so review-only content must be written as a clause with `operator.op = "non_computable"` — the form the language defines and the form the binder routes to review. And the `absent` alias becomes `exists` plus a `NOT` in the logic tree, which does not compose under an enclosing `NOT`: `NOT(absent(x))` canonicalizes to `NOT(exists(x))`. Write `exists` with an explicit logic-tree `NOT` instead.

Several further rewrites can change meaning rather than form, and a candidate should be inspected for them: a `percent_change` alias reads a direction word as a bound, a two-element `threshold` list overwrites an explicitly stated comparator, an evidence retarget can replace a numeric comparison with a bare evidence check, a `count`/`of` logic form drops its upper bound, a `low`/`high` duration pair with equal numbers collapses to the lower bound, and the `absent`-alias rewrite can drop an enclosing negation. No rewrite invents a clinical threshold, a terminology code, or a time window. One more rewrite is worth knowing: a `"<number> <unit>"` string is parsed into a `Quantity` with the unit lower-cased, so a UCUM-cased unit such as `g/dL` becomes `g/dl`. Two values are placeholders rather than claims: the dimensionless `unit: "1"`, and `comparator: "between"`, which is the reference-implementation spelling for a range-valued `score_threshold` (specification §7.G) rather than a member of the closed comparator set of §3.11. The warning tags aid inspection but are not an audit trail: some rewrites emit none, and `fill_noncomputable_minimum` and `source_modality_alias` also fire on documents they did not change.

---

## 6. Stage 2: Validator-Guided Semantic Repair

After generation, the method canonicalizes the candidate and evaluates it with two explicit feedback signals: the TECL validator, which checks whether the JSON is legal TECL, and the source-obligation coverage checker, which checks whether obvious source-side requirements were dropped. TECL policy rules are supplied in the schema card and materialized as source-obligation issues or repair hints whenever they can be checked deterministically.

### 6.1 TECL Validator

The TECL validator checks formal correctness after canonicalization. It catches errors such as:

- invalid root shape;
- missing `polarity`, `logic_tree`, or `clauses`;
- illegal subject or state values;
- missing operator fields;
- illegal comparator values;
- malformed range, temporal, evidence, or related-person structures;
- logic references that point to missing clauses;
- clauses that are not referenced by the logic tree;
- free-form fields outside the TECL schema.

Recognized errors are converted into short repair hints, so the repair model receives actionable feedback; the rest reach it only as raw validator strings.

### 6.2 Source-Obligation Coverage Checker

The source checker verifies whether obvious source-side obligations are represented in the candidate. It does not need a reference TECL program. For instance:

- if the text mentions ECOG but no `score_threshold` appears, it emits `missing_score_threshold`;
- if the text says a finding is confirmed by CT/MRI/biopsy but the TECL has no evidence operator, it emits `missing_evidence_operator`;
- if the text says “ruled out by imaging” and the candidate only uses bare text mention semantics, it emits `missing_evidence_supports_operator`;
- if the text says “more than 6 months before enrollment” but the candidate only says “before enrollment,” it emits `missing_temporal_quantity`;
- if the text is headed `Exclusion criterion:` but the candidate emits `polarity: "inclusion"`, it emits a polarity-recovery issue;
- if a mixed block contains both `Inclusion Criteria:` and `Exclusion Criteria:` but the output covers only one polarity, it emits a mixed-scope coverage issue;
- if the text contains “for males” or “unless”, but the logic tree has no conditional or exception structure, it emits a conditional-logic issue;
- if the text says “continuous for at least 6 months” but the candidate treats months as repeated measured values, it emits a continuous-duration issue.

One gap is worth naming: `qualifier.polarity_of_finding` is not part of the schema card and no obligation checks it, so a candidate that records a ruled-out finding as `present` is accepted. When a criterion turns on whether evidence confirms or excludes a finding, inspect that field by hand.

The checker also guards against overusing `non_computable`: `unjustified_review_operator` fires whenever a candidate uses the review operator and the extractor found no judgmental wording in the source. The guard is deliberately blunt — it looks only for the review cue, not at what the clause says — so a criterion whose review requirement is real but whose wording matches no cue (a plain "written informed consent", for instance) is also flagged, and the candidate is not accepted until the wording or the candidate is reconciled. Widening the cue list would change acceptance behaviour, so it is left as a known boundary of this release.

### 6.3 Schema Policy Guidance

The schema card also contains policy guidance for TECL usage conventions that are more semantic than JSON shape. These policies are used by the generation prompt, the repair prompt, and the repair-hint layer. The implementation does not require a separate learned policy model or an independent policy-output field.

Covered policies include:

- **Score and classification policy:** named scales and grades should use score/classification/composite operators.
- **Evidence policy:** source modalities and evidence conclusions should be preserved.
- **Related-person policy:** non-patient actors should be represented explicitly.
- **Conditional and exception policy:** applicability, unless, except, and branch conditions should not be flattened into a plain conjunction.
- **Underspecification policy:** judgmental language should use `non_computable`, while surrounding computable facts remain structured.
- **Sequence and duration policy:** stability, consecutive values, continuous use, and interruption windows should use the correct operator family.

Policy feedback is therefore part of the same repair signal as validator errors and source-obligation issues. For example, “confirmed by MRI” is handled as evidence policy plus source evidence obligation; “willing to comply” is handled as underspecification policy plus review obligation.

### 6.4 Local Repair

If any validator error or source-obligation issue remains, the method calls the LLM again with:

1. the original eligibility text with visible polarity scope;
2. the current canonical candidate;
3. compact validator feedback;
4. source obligations and uncovered obligation issues;
5. concrete repair hints.

The repair prompt asks the model to change the minimum necessary fields, preserve valid source-supported clauses, keep clause IDs and logic references consistent, and output JSON only. Repair is bounded by what the deterministic checks can localize: the validator's formal errors (JSON shape, illegal enum values, missing operator fields, dangling or orphan logic references), and a source obligation the checker reports as dropped, in which case the repair call re-attaches the clause the source text already states. The repair prompt asks the model to leave thresholds, units, terminology and clinical content exactly as the criterion states them, and to restore rather than invent; nothing downstream verifies that it did. Unresolved problems stay in the diagnostics. Each repair output is canonicalized and checked again; the implementation uses a small fixed repair budget, two rounds by default (`--max-repairs`).

If the repair budget is exhausted, the method returns the candidate from the last attempt — which is not necessarily the best one, since a repair round that returns unparseable output replaces a valid earlier candidate — together with its validator errors, source-obligation issues, binding classification (the `compile_class` field), operations, subjects, logic shape, and warnings. This makes failures inspectable rather than silent.

---

## 7. Batch Inference Implementation

The implementation in `tecl/text2tecl.py` uses an asynchronous OpenAI-compatible client. Users provide:

- `--api-base`;
- `--api-key` or `OPENAI_API_KEY`;
- `--model` (default from `OPENAI_MODEL`, falling back to `gpt-4.1-mini`);
- `--concurrency`;
- `--timeout-s`;
- `--retries`;
- `--max-repairs`.

Inputs and outputs are selected with:

- `--text` for one eligibility text (the text itself must contain the Inclusion/Exclusion heading or prefix);
- `--sample-ids` for built-in sample ids;
- `--samples-jsonl` for an external JSONL file with `id`/`text` fields (a separate `polarity`/`section` field, if present, is folded into the text prefix);
- `--output` for an optional JSONL output path.

Batch conversion runs multiple samples concurrently under a semaphore. The output file is opened once, truncating any existing file; as soon as one sample finishes, its record is written and flushed. This avoids losing completed results during long API runs and makes large-scale batch conversion practical.

Each JSONL record includes:

| Field | Meaning |
|---|---|
| `id` | sample identifier |
| `text` | source `eligibility_text`, including original or normalized inclusion/exclusion scope |
| `input_diagnostics` | run-time diagnostics such as detected text scope; not part of the task input and not provided to the LLM |
| `model` | LLM model name |
| `source_obligations` | extracted source-side reminders |
| `attempts` | generation and repair attempts with responses and evaluations |
| `final_tecl` | final canonical TECL candidate; when the model output could not be parsed as JSON this falls back to the raw model text, and a transport failure produces a record with `error` and no `final_tecl` at all |
| `final_eval` | validator/source-check result |
| `success` | true only when canonical TECL is valid and source-obligation issues are empty |

Records with `success` false are rejection reports: they carry the best canonical candidate and its diagnostics for inspection, and they are not accepted TECL for downstream use.

`--offline-self-test` runs the deterministic parts of the pipeline — canonicalization, validation, and the source-obligation and polarity guards — over a fixed battery of surface variants, and is the regression check for changes to those layers.

---

## 8. Method Scope

This method intentionally focuses on inference-time Text2TECL conversion.

It does not include:

- model fine-tuning;
- reinforcement learning or preference optimization;
- multiple-candidate generation with voting or reranking;
- a second intermediate target language;
- backend-specific SQL, Elasticsearch, or database-query generation;
- a human-in-the-loop module.

These exclusions keep the method centered on producing valid, faithful TECL from eligibility text. The canonical TECL output and diagnostics can still be used by downstream backend binding or human reviewers after inference.

---

## 9. Summary

The Text2TECL method is schema-guided prompt-and-repair semantic parsing into one strict target language. The generation stage asks an LLM to produce TECL directly while using source obligations and a runtime-derived schema card to reduce omissions. The repair stage enforces formal validity and source faithfulness through deterministic canonicalization, validation, coverage checking, policy feedback, and minimal LLM repair.

The central design principle is a clear division of labor: LLMs handle semantic proposal and local correction; deterministic components enforce the TECL contract and expose missing source meanings. This makes the method compatible with existing OpenAI-compatible LLM APIs, robust to common surface-format variation, and suitable for both automated downstream use and human inspection.

