#!/usr/bin/env python3
"""Text-to-TECL prompt-repair method.

This file implements a complete text-to-TECL inference pipeline. It serves a
single goal: converting a natural-language eligibility criterion into legal
TECL JSON (TECL = Trial Eligibility Criteria Language, a JSON DSL for
clinical-trial eligibility criteria). TECL is the one and only final
representation; the handful of surface spellings tolerated in the prompt exist
solely to accommodate LLM generation habits, and every such spelling must be
normalized into canonical TECL by the deterministic canonicalizer before the
final result is saved.

Method goal
===========

The input is a piece of natural-language eligibility text. The
inclusion/exclusion scope must appear in the text itself -- for example the
original `Inclusion Criteria:` / `Exclusion Criteria:` headings, or the
`Inclusion criterion:` / `Exclusion criterion:` prefixes added during dataset
standardization. The output is a legal TECL JSON document; the model must
recover each Criterion's `polarity` on its own from the scope visible in the
text. No hidden metadata is used to fill in polarity.

The flow has exactly two stages:

1. Source-constrained generation
   The LLM is first asked to generate a result that directly targets canonical
   TECL. To reduce dropped semantics, the program extracts a set of *source
   obligations* from the original text -- for example: if the source mentions
   ECOG, score_threshold semantics should be preserved; if it says
   "at least 2 of", the N-of-M logic should be preserved; if it mentions
   CT/MRI/biopsy/report, the evidence source should be preserved. These
   obligations are not gold labels; they are only hints that can be read off
   the source text with high confidence.

2. Validator/source-guided repair
   The program parses the LLM output, applies a narrowly scoped deterministic
   sugar canonicalization, then runs the TECL validator. If the result is
   invalid, or it visibly misses source obligations, the same (or another) LLM
   is called to repair it. The repair prompt is given only:
   - the original text;
   - the current candidate TECL;
   - the validator errors;
   - the source obligation issues;
   - a small number of templated repair hints.

Why this design
===============

- Keep the language layer simple: the final target is TECL and nothing else --
  no "draft language" and no second schema.
- Let the method layer accommodate the LLM: LLMs occasionally emit wrappers,
  comparator aliases, logic-ref objects, related_person lists, source-modality
  near-synonyms, and other spellings whose equivalence to canonical TECL is
  certain; the program may normalize those deterministically. Anything whose
  equivalence is *not* certain is left to the validator/repair loop instead of
  being silently guessed. The pipeline never invents clinical facts.
- Repair is not "reinvent the answer": the repair step uses the validator and
  the source-text obligations to localize errors and makes minimal local
  adjustments, avoiding the failure mode where a perfectly compilable
  numeric/temporal/laboratory condition gets rewritten into a vague
  non_computable clause.

Usage examples
==============

Offline self-test (deterministic; no API calls, no network needed):

    python3 tecl/text2tecl.py --offline-self-test

Calling an OpenAI-compatible API:

    export OPENAI_API_KEY=...
    python3 tecl/text2tecl.py \
      --api-base https://api.openai.com/v1 \
      --model gpt-4.1-mini \
      --sample-ids G1_ecog_0_2 L2_at_least_two_of \
      --concurrency 4 \
      --output out.jsonl

A single free-form text can also be converted directly:

    python3 tecl/text2tecl.py \
      --text "Inclusion criterion: ECOG performance status 0-2."

All "sugar" handled in this file belongs to the method layer only; the
`canonical` field returned by `evaluate_tecl` is the TECL that downstream
saving, evaluation, or compilation should use.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import importlib.util
import json
import os
import pathlib
import re
import types
import urllib.error
import urllib.request
from typing import Any

try:
    from openai import AsyncOpenAI
except ImportError:  # pragma: no cover - exercised on minimal remote runtimes.
    AsyncOpenAI = None


ROOT = pathlib.Path(__file__).resolve().parent


def load_tecl_runtime() -> Any:
    """Load the local TECL validator/canonicalizer runtime as a module.

    The runtime (schema constants, deterministic canonicalizer, validator,
    compile-class classifier, and sample bank) lives in
    ``tecl/tecl_core_runtime.py``. This loader searches a small list of
    filesystem locations relative to this file, in priority order:

    1. the same directory as this file (the release ``tecl/`` layout);
    2. a ``tecl/`` subdirectory of the parent directory;
    3. the parent directory itself (flat single-directory installs).

    Returns the loaded module object. Raises ImportError if no candidate file
    exists or the module cannot be executed.
    """

    candidates = [
        ROOT / "tecl_core_runtime.py",
        ROOT.parent / "tecl" / "tecl_core_runtime.py",
        ROOT.parent / "tecl_core_runtime.py",
    ]
    candidates = [path for path in candidates if path.exists()]
    if not candidates:
        raise ImportError("Cannot find a local TECL validator runtime.")
    spec = importlib.util.spec_from_file_location("tecl_runtime", candidates[0])
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load TECL validator runtime from {candidates[0]}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


base = load_tecl_runtime()
DEFAULT_API_BASE = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")


POLARITY_HEADING_RE = re.compile(
    r"\b(?:key\s+)?(?:inclusion|exclusion)\s+(?:criteria|criterion)\b|"
    r"\bnon[-\s]+inclusion\s+(?:criteria|criterion)\b|"
    r"\b(?:inclusion|exclusion)\s*:",
    re.I,
)
INCLUSION_HEADING_RE = re.compile(
    r"(?<!non )(?<!non-)\b(?:key\s+)?inclusion\s+(?:criteria|criterion)\b|"
    r"(?<!non )(?<!non-)\binclusion\s*:",
    re.I,
)
EXCLUSION_HEADING_RE = re.compile(
    r"\b(?:key\s+)?exclusion\s+(?:criteria|criterion)\b|"
    r"\bnon[-\s]+inclusion\s+(?:criteria|criterion)\b|"
    r"\bexclusion\s*:",
    re.I,
)
TEMPORAL_QUANTITY_RE = re.compile(
    r"\b([0-9]+(?:\.[0-9]+)?)\s*"
    r"(h|hr|hrs|hour|hours|d|day|days|wk|wks|week|weeks|mo|mos|month|months|yr|yrs|year|years)\b",
    re.I,
)


def eligibility_text_scope(text: str) -> str:
    """Describe where polarity information appears in the input text.

    Returns "inclusion" or "exclusion" when only one kind of heading/prefix is
    visible, "mixed" when both appear (a full eligibility block), and
    "unmarked" when no scope heading can be found. This is purely a surface
    check on the text the LLM sees; it is used for diagnostics and for the
    polarity-recovery consistency checks, never to silently fill polarity.
    """

    has_inclusion = bool(INCLUSION_HEADING_RE.search(text))
    has_exclusion = bool(EXCLUSION_HEADING_RE.search(text))
    if has_inclusion and has_exclusion:
        return "mixed"
    if has_inclusion:
        return "inclusion"
    if has_exclusion:
        return "exclusion"
    return "unmarked"


def normalize_eligibility_input_text(text: str, source_section: str | None = None) -> str:
    """Put legacy section metadata into the text itself.

    The method's model input is text-only. When older samples provide a separate
    `polarity`/`section` field and the text has no explicit heading, we convert
    that metadata into a visible text prefix ("Inclusion criterion:" or
    "Exclusion criterion:") so the model can recover polarity from the text
    alone. The validator later checks the model's emitted TECL polarity; it is
    not silently filled from metadata. Text that already carries a heading is
    returned unchanged (stripped).
    """

    clean = text.strip()
    if source_section in {"inclusion", "exclusion"} and not POLARITY_HEADING_RE.search(clean):
        prefix = "Inclusion criterion:" if source_section == "inclusion" else "Exclusion criterion:"
        return f"{prefix}\n{clean}"
    return clean


def canonical_temporal_unit(unit: str) -> str:
    """Normalize common time-unit spellings for source-obligation checks.

    Maps abbreviations and plurals (h/hr/hrs, d/days, wk/wks, mo/mos, yr/yrs,
    ...) onto the canonical singular forms hour/day/week/month/year. Unknown
    units are returned lowercased so callers can still compare them literally.
    """

    low = unit.lower()
    if low in {"h", "hr", "hrs", "hour", "hours"}:
        return "hour"
    if low in {"d", "day", "days"}:
        return "day"
    if low in {"wk", "wks", "week", "weeks"}:
        return "week"
    if low in {"mo", "mos", "month", "months"}:
        return "month"
    if low in {"yr", "yrs", "year", "years"}:
        return "year"
    return low


def serialized_has_temporal_quantity(serialized: str, number: str, unit: str) -> bool:
    """Return true if a canonical TECL string appears to preserve a source duration.

    Given the JSON-serialized candidate and a (number, canonical-unit) pair
    extracted from the source text, checks -- by substring matching over a few
    tolerated number renderings (int vs ".0" float) and unit spellings
    (singular/plural/abbreviation, including UCUM codes like "a" for years) --
    that the quantity plausibly survived into the output. This is a cheap
    recall-oriented heuristic used only to raise a missing_temporal_quantity
    obligation issue; it never modifies the candidate.
    """

    try:
        numeric = float(number)
    except ValueError:
        numeric = None
    number_forms = {number}
    if numeric is not None and numeric.is_integer():
        number_forms.add(str(int(numeric)))
        number_forms.add(f"{numeric:.1f}")
    unit_forms = {
        "hour": {"hour", "hours", "hr", "hrs", "\"h\""},
        "day": {"day", "days", "\"d\""},
        "week": {"week", "weeks", "wk", "wks"},
        "month": {"month", "months", "mo", "mos"},
        "year": {"year", "years", "yr", "yrs", "\"a\""},
    }.get(unit, {unit})
    return any(n in serialized for n in number_forms) and any(u in serialized for u in unit_forms)


# ---------------------------------------------------------------------------
# 1. Source obligations: extract "semantic hints that must not be dropped"
#    from the original eligibility text
# ---------------------------------------------------------------------------


def extract_source_obligations(text: str) -> list[dict[str, str]]:
    """Extract deterministic semantic obligations from the source text.

    No medical entity recognition is performed here, and no gold labels are
    used. Each obligation comes from a fairly unambiguous surface signal in the
    raw text (a regex match on wording such as "ECOG", "at least N of",
    "consecutive", "within N days", "confirmed by CT", ...). The purpose is to
    remind the generation/repair stages that a particular family of TECL
    structure very likely must not be omitted from the output.

    Input: the raw eligibility text (with its Inclusion/Exclusion heading or
    prefix, if any).
    Output: a list of obligation dicts, each with at least ``kind`` (a short
    machine-checkable tag), ``reason`` (why it fired), and ``hint`` (a concrete
    instruction inserted into the LLM prompt); temporal-quantity obligations
    additionally carry ``number`` and ``unit``.

    Conservative-behavior guarantee: obligations are hints only, never
    fabricated clinical facts. Signals that cannot be read off the text with
    confidence produce no obligation; ambiguity is left for the
    validator/repair step to resolve.
    """

    low = text.lower()
    obligations: list[dict[str, str]] = []

    def add(kind: str, reason: str, hint: str, **extra: str) -> None:
        item = {"kind": kind, "reason": reason, "hint": hint}
        item.update(extra)
        obligations.append(item)

    if re.search(r"\becog\b|eastern cooperative oncology group", low):
        add(
            "score_threshold",
            "source mentions ECOG",
            "Use operator.op='score_threshold' with scale='ECOG' and the stated threshold/range.",
        )
    if re.search(r"\bnyha\b|new york heart association", low):
        add(
            "qualitative_classification",
            "source mentions NYHA class",
            "Use qualitative_classification, or score_threshold if the text gives a numeric threshold.",
        )
    if re.search(r"\bctcae\b|grade\s*[0-9ivx]+\b", low):
        add(
            "qualitative_classification",
            "source mentions CTCAE/grade wording",
            "Preserve the named grade/class semantics instead of generic severity text.",
        )
    if re.search(r"\bmeld\b|child[- ]pugh|karnofsky", low):
        add(
            "score_or_composite",
            "source mentions a named clinical scale/composite",
            "Use score_threshold, qualitative_classification, or composite_index.",
        )
    if re.search(
        r"\bat least\b[^.]{0,120}\bno more than\b|"
        r"\bno more than\b[^.]{0,120}\bat least\b|"
        r"\bprior\s+(?:[a-z-]+\s+){0,4}regimens?\b|"
        r"\b\d+\s+or\s+more\s+[a-z-]+\s+episodes?\b",
        low,
    ):
        add(
            "count",
            "source contains count/range wording",
            "Use operator.op='count' with operator.range.low/high when counting events/regimens/items.",
        )
    if re.search(r"\bconsecutive\b", low):
        add(
            "consecutive",
            "source contains consecutive wording",
            "Use n_consecutive_values or another explicit sequence operator.",
        )
    if re.search(r"\b(?:continuous|in use)\b[^.]{0,80}\bfor at least\s+\d+\s+(?:consecutive\s+)?(?:days?|weeks?|months?|years?)\b", low):
        add(
            "duration_continuous",
            "source contains a continuous duration requirement",
            "Use continuous_for or duration_at_least for continuous time spans; do not treat months as consecutive measured values.",
        )
    if re.search(r"\bstable\b|\bwithout (?:dose )?change\b|no interruption", low):
        add(
            "stability",
            "source contains stable/no-interruption wording",
            "Use stable_within, continuous_for, or no_interruption_longer_than.",
        )
    has_temporal_cue = re.search(
        r"\bwithin\b|\bbefore\b|\bafter\b|\bprior to\b|\bprevious\b|\bscreening\b|\blast dose\b|\bvisit\s*\d|"
        r"\bprior\s+(?:chemotherapy|therapy|treatment|regimens?|medications?|radiotherap|systemic)",
        low,
    )
    if has_temporal_cue:
        add(
            "temporal",
            "source contains temporal anchors/windows",
            "Represent the time constraint in qualifier.temporal.",
        )
        seen_temporal_quantities: set[tuple[str, str]] = set()
        for m in TEMPORAL_QUANTITY_RE.finditer(low):
            number = m.group(1)
            unit = canonical_temporal_unit(m.group(2))
            key = (number, unit)
            if key in seen_temporal_quantities:
                continue
            seen_temporal_quantities.add(key)
            add(
                "temporal_quantity",
                f"source contains temporal quantity {number} {unit}",
                "Preserve the stated temporal number and unit in qualifier.temporal.window or an equivalent temporal expression.",
                number=number,
                unit=unit,
            )
    if re.search(r"\bunless\b|\bexcept\b|\bexception\b", low):
        add(
            "exception_logic",
            "source contains exception wording",
            "Encode exceptions explicitly with Boolean logic, usually OR(exception_clause, main_requirement_tree).",
        )
    if re.search(
        r"\bif\b|\bunless\b|\bexcept\b|\bfor males?\b|\bfor females?\b|\bin males?\b|\bin females?\b|"
        r"\bwith(?:out)? liver metastasis\b",
        low,
    ):
        add(
            "conditional_logic",
            "source contains conditional/applicability/exception wording",
            "Encode the condition as Boolean logic, commonly OR(NOT condition, requirement).",
        )
    evidence_modality = r"\bct\b|\bmri\b|radiograph|radiographic|imaging|histolog|cytolog|biopsy|\breport\b|\breports\b|\bmedical records?\b"
    evidence_context = re.search(
        rf"\b(?:confirmed|documented|verified|proven|diagnosed|visible|shown|detected|demonstrated|identified|ruled out)\b[^.{{}}]{{0,100}}(?:{evidence_modality})|"
        rf"(?:{evidence_modality})[^.{{}}]{{0,100}}\b(?:confirm|confirms|confirmed|document|documents|documented|show|shows|shown|demonstrate|demonstrates|demonstrated|reveal|reveals|revealed|rule out|ruled out|visible|detected)\b|"
        r"\b(?:biopsy-proven|histologically confirmed|cytologically confirmed|pathology report|medical record)\b",
        low,
    )
    if evidence_context:
        add(
            "evidence",
            "source contains evidence-source wording",
            "Use UnstructuredEvidence with evidence_supports/mentions and source_modality.",
        )
    if evidence_context and re.search(
        r"\bruled out\b|\bconfirmed by\b|\bconfirmed\b|\bdocumented\b|\bverified\b|\bproven\b|\bvisible\b|\bshown\b|\bdemonstrated\b|\bto document\b",
        low,
    ):
        add(
            "evidence_supports",
            "source contains an evidence conclusion rather than a bare text mention",
            "Use evidence_supports for confirmed, documented, or ruled-out evidence conclusions; mentions is not enough.",
        )
    if re.search(r"\bfamily history\b|\bfirst[- ]degree relatives?\b|\bparents?\b|\bguardians?\b|\bspouses?\b|\bpartners?\b|\bdonors?\b|\bcaregivers?\b", low):
        add(
            "related_person",
            "source refers to another person",
            "Represent that person in qualifier.related_person, not as if it were always the patient.",
        )
    if re.search(
        r"investigator|judged|suitable|adequate|clinically significant|significant medical|"
        r"interfer(?:e|es|ing) with|ability to partake|alter (?:the )?(?:absorption|distribution|metabolism|excretion)|"
        r"contraindication|willing|able to comply|understand",
        low,
    ):
        add(
            "review",
            "source contains judgmental or underspecified wording",
            "Use non_computable for the judgmental part rather than inventing a clean predicate.",
        )
    if re.search(r"percentile|cohort|cdc", low):
        add(
            "cohort",
            "source contains percentile/cohort wording",
            "Use percentile_in_cohort or a related cohort operator.",
        )
    if re.search(r"percent (?:decrease|increase|change)|%\s*(?:decrease|increase|change)", low):
        add(
            "percent_change",
            "source contains percent-change wording",
            "Use percent_change_at_least or percent_change_at_most.",
        )
    # Do not treat every "or" as a criterion-level OR: many "A, B, or C"
    # phrases are just concept/value lists. Only the more explicit
    # N-of-M / any-of / either signals produce a strong obligation here.
    if re.search(r"\beither\b|any of|one or more of|at least \d+ of", low):
        add(
            "or_or_n_of_m",
            "source contains disjunction or N-of-M wording",
            "Use OR, or AT_LEAST_N_OF for 'at least N of' structures.",
        )
    return obligations


def source_obligation_issues(obligations: list[dict[str, str]], ev: dict[str, Any]) -> list[str]:
    """Check whether a valid-looking candidate forgot obvious source obligations.

    Inputs: the obligations extracted by :func:`extract_source_obligations`
    and the evaluation dict produced by :func:`evaluate_tecl` (which supplies
    the candidate's operator set, logic shape, temporal flag, and serialized
    canonical form). Output: a de-duplicated, stably ordered list of issue
    tags such as ``missing_temporal`` or ``missing_count``.

    The check is intentionally structural: each obligation kind is mapped to
    the family of TECL operators or logic shapes that would satisfy it, and an
    issue is emitted only when none of them appear in the candidate. As a
    guard in the opposite direction, ``unjustified_review_operator`` fires
    when the candidate uses non_computable although the source text contains
    no judgmental wording -- this protects computable predicates from being
    lazily downgraded to review-only clauses.
    """

    ops = set(ev.get("ops") or [])
    shape = ev.get("logic_shape") or {}
    serialized = json.dumps(ev.get("canonical") or ev.get("parsed") or {}, ensure_ascii=False).lower()
    issues: list[str] = []

    for ob in obligations:
        kind = ob["kind"]
        if kind == "score_threshold" and "score_threshold" not in ops:
            issues.append("missing_score_threshold")
        elif kind == "qualitative_classification" and not ({"qualitative_classification", "score_threshold"} & ops):
            issues.append("missing_qualitative_classification")
        elif kind == "score_or_composite" and not ({"score_threshold", "composite_index", "qualitative_classification"} & ops):
            issues.append("missing_score_or_composite")
        elif kind == "count" and "count" not in ops:
            issues.append("missing_count")
        elif kind == "consecutive" and not ({"n_consecutive_values", "continuous_for", "duration_at_least"} & ops):
            issues.append("missing_consecutive_operator")
        elif kind == "duration_continuous" and not ({"continuous_for", "duration_at_least"} & ops):
            issues.append("missing_continuous_duration_operator")
        elif kind == "stability" and not ({"stable_within", "continuous_for", "no_interruption_longer_than"} & ops):
            issues.append("missing_stability_operator")
        elif kind == "temporal" and not ev.get("has_temporal"):
            issues.append("missing_temporal")
        elif kind == "temporal_quantity" and not serialized_has_temporal_quantity(
            serialized, ob.get("number", ""), ob.get("unit", "")
        ):
            issues.append("missing_temporal_quantity")
        elif kind == "exception_logic" and not (shape.get("OR") or (shape.get("NOT") and shape.get("AND"))):
            issues.append("missing_exception_or_logic")
        elif kind == "conditional_logic" and not (shape.get("OR") or shape.get("NOT")):
            issues.append("missing_conditional_logic")
        elif kind == "evidence" and not ({"mentions", "evidence_supports"} & ops):
            issues.append("missing_evidence_operator")
        elif kind == "evidence_supports" and "evidence_supports" not in ops:
            issues.append("missing_evidence_supports_operator")
        elif kind == "related_person" and "related_person" not in serialized:
            issues.append("missing_related_person")
        elif kind == "review" and "non_computable" not in ops:
            issues.append("missing_review_operator")
        elif kind == "cohort" and not ({"percentile_in_cohort", "compared_to_cohort", "top_n_in_cohort", "bottom_n_in_cohort"} & ops):
            issues.append("missing_cohort_operator")
        elif kind == "percent_change" and not ({"percent_change_at_least", "percent_change_at_most"} & ops):
            issues.append("missing_percent_change_operator")
        elif kind == "or_or_n_of_m" and not (shape.get("OR") or shape.get("AT_LEAST_N_OF")):
            issues.append("missing_or_or_n_of_m")

    has_review_signal = any(ob["kind"] == "review" for ob in obligations)
    if "non_computable" in ops and not has_review_signal:
        issues.append("unjustified_review_operator")

    # De-duplicate while keeping a stable order, which makes the issue list
    # reproducible in prompts and easier to inspect while debugging.
    return list(dict.fromkeys(issues))


def criterion_polarities(doc: Any) -> list[str]:
    """Collect Criterion-level polarities from a TECL-like document.

    Returns the polarity string of every top-level Criterion object in
    document order (including malformed values, which the caller filters).
    Non-list input yields an empty list.
    """

    if not isinstance(doc, list):
        return []
    polarities: list[str] = []
    for crit in doc:
        if isinstance(crit, dict) and isinstance(crit.get("polarity"), str):
            polarities.append(crit["polarity"])
    return polarities


def polarity_recovery_issues(source_text: str, ev: dict[str, Any]) -> list[str]:
    """Check that Criterion polarity follows visible Inclusion/Exclusion scope.

    This is still a text-only check: it reads the same eligibility_text that the
    LLM receives. No hidden dataset metadata is used to fill or judge polarity.

    Rules: if the text scope is unmarked, the input itself is rejected with
    ``eligibility_scope_unmarked_in_text``: inclusion/exclusion scope must be
    visible in the text, and a candidate whose polarity cannot be grounded in
    the text is not acceptable. If the candidate has no recognizable
    polarities, nothing further is checked. If the text carries a single
    scope, every Criterion must match it (otherwise
    ``polarity_mismatch_<scope>_text``). If the text carries both scopes, the
    output must cover both polarities (otherwise
    ``missing_mixed_polarity_coverage``). Returns at most one issue tag;
    issues feed the repair prompt rather than mutating the candidate.
    """

    scope = eligibility_text_scope(source_text)
    if scope == "unmarked":
        return ["eligibility_scope_unmarked_in_text"]

    doc = ev.get("canonical") or ev.get("parsed")
    polarities = [p for p in criterion_polarities(doc) if p in {"inclusion", "exclusion"}]
    if not polarities:
        return []

    if scope in {"inclusion", "exclusion"} and any(p != scope for p in polarities):
        return [f"polarity_mismatch_{scope}_text"]

    if scope == "mixed" and not {"inclusion", "exclusion"}.issubset(set(polarities)):
        return ["missing_mixed_polarity_coverage"]

    return []


# ---------------------------------------------------------------------------
# 2. Method-layer canonicalizer: normalize ONLY sugar whose equivalence to
#    canonical TECL is certain; anything ambiguous is left to validator/repair
# ---------------------------------------------------------------------------


def _duration_from_text(text: str) -> dict[str, Any] | None:
    """Parse the first "<number> <time-unit>" span in a string.

    Used only when converting simple temporal alias strings such as
    "within 14 days before first dose" into a structured TECL window.
    Returns a ``{"number": ..., "unit": ...}`` dict with a canonical unit
    (day/week/month/hour/year), or None when no duration span is present.
    """

    m = re.search(
        r"([0-9]+(?:\.[0-9]+)?)\s*(d|day|days|wk|wks|week|weeks|mo|mos|month|months|h|hr|hrs|hour|hours|yr|yrs|year|years)\b",
        text,
        re.I,
    )
    if not m:
        return None
    number = float(m.group(1))
    if number.is_integer():
        number = int(number)
    unit = m.group(2).lower()
    unit = {
        "d": "day",
        "days": "day",
        "day": "day",
        "wk": "week",
        "wks": "week",
        "weeks": "week",
        "week": "week",
        "mo": "month",
        "mos": "month",
        "months": "month",
        "month": "month",
        "h": "hour",
        "hr": "hour",
        "hrs": "hour",
        "hours": "hour",
        "hour": "hour",
        "yr": "year",
        "yrs": "year",
        "years": "year",
        "year": "year",
    }[unit]
    return {"number": number, "unit": unit}


def _normalize_source_modality(value: Any, warnings: list[str]) -> Any:
    """Map common surface source words to TECL SourceModality enum values.

    Unwraps single-key objects and singleton lists, maps recognized alias
    groups (CT/MRI/radiograph -> imaging, biopsy/histology -> pathology,
    medical record/report -> clinical_note, lab/biomarker -> laboratory,
    EKG -> ecg, self report -> patient_report), and degrades irreducible
    objects/lists to "other" (the caller preserves the original text in
    source_modality_detail). Unknown strings pass through unchanged so the
    validator can flag them. Every rewrite is recorded in ``warnings``.
    """

    if isinstance(value, dict):
        for key in ["source_modality", "modality", "type", "name", "label", "text"]:
            if isinstance(value.get(key), str):
                warnings.append("source_modality_object_alias")
                return _normalize_source_modality(value[key], warnings)
        warnings.append("source_modality_object_to_other")
        return "other"
    if isinstance(value, list):
        clean = [v for v in value if v not in (None, "", {})]
        if len(clean) == 1:
            warnings.append("source_modality_singleton_list")
            return _normalize_source_modality(clean[0], warnings)
        if clean:
            warnings.append("source_modality_list_to_other")
            return "other"
        return value
    if not isinstance(value, str):
        return value

    low = value.lower().strip().replace("-", " ").replace("_", " ")
    groups = [
        (
            "imaging",
            {"ct", "ct scan", "ct scan report", "computed tomography", "mri", "magnetic resonance imaging", "radiograph", "radiographic", "radiography", "imaging", "imaging report"},
        ),
        (
            "pathology",
            {"biopsy", "histology", "histologic", "histological", "cytology", "cytologic", "pathology", "pathology report"},
        ),
        (
            "clinical_note",
            {"clinical record", "clinical records", "clinical note", "medical record", "medical records", "documentation", "documented", "report", "medical report"},
        ),
        ("laboratory", {"afp", "lab", "labs", "laboratory", "laboratory test", "biomarker", "serum marker"}),
        ("ecg", {"ekg", "electrocardiogram", "ecg"}),
        ("patient_report", {"self report", "self reported", "patient report", "patient reported"}),
    ]
    for normalized, aliases in groups:
        if low in aliases:
            warnings.append("source_modality_alias")
            return normalized
    return value


def _normalize_related_person(value: Any, warnings: list[str]) -> Any:
    """Normalize related_person sugar into a single object with an allowed role.

    Handles: singleton lists (unwrapped), multi-element lists (collapsed to
    role "other" with the originals preserved in role_detail), bare strings
    (wrapped into {"role": ...}), relationship/relation/type key aliases,
    nested role objects and singleton role lists, and a role-alias table
    (mother/father -> parent, partner variants -> sexual_partner,
    first-degree relative -> family_member, etc.). Non-string roles that
    cannot be resolved become role "other" with the original stringified into
    role_detail, so no information is dropped. Rewrites are recorded in
    ``warnings``; unknown role strings pass through for the validator.
    """

    if isinstance(value, list):
        clean = [v for v in value if v not in (None, "", {})]
        if len(clean) == 1:
            warnings.append("related_person_singleton_list")
            return _normalize_related_person(clean[0], warnings)
        if clean:
            warnings.append("related_person_list_to_other")
            return {"role": "other", "role_detail": "; ".join(str(v) for v in clean)}
        return value
    if isinstance(value, str):
        warnings.append("related_person_string_to_object")
        value = {"role": value}
    if not isinstance(value, dict):
        return value

    value = dict(value)
    if "role" not in value:
        for key in ["relationship", "relation", "type"]:
            if isinstance(value.get(key), str):
                value["role"] = value[key]
                warnings.append("related_person_relationship_to_role")
                break
    role = value.get("role")
    if isinstance(role, dict):
        for key in ["role", "relationship", "relation", "type", "name", "label", "text"]:
            if isinstance(role.get(key), str):
                value["role"] = role[key]
                role = value["role"]
                warnings.append("related_role_object_alias")
                break
    if isinstance(role, list):
        clean = [x for x in role if x not in (None, "", {})]
        if len(clean) == 1:
            value["role"] = clean[0]
            role = value["role"]
            warnings.append("related_role_singleton_list")
    if not isinstance(role, str):
        value["role"] = "other"
        value.setdefault("role_detail", str(role))
        warnings.append("related_role_nonstring_to_other")
        return value

    low = role.lower().strip().replace("-", " ").replace("_", " ")
    role_map = {
        "mother": "parent",
        "father": "parent",
        "parent": "parent",
        "guardian": "guardian",
        "parent guardian": "guardian",
        "legally authorized representative": "legally_authorized_representative",
        "lar": "legally_authorized_representative",
        "partner": "sexual_partner",
        "male partner": "sexual_partner",
        "female partner": "sexual_partner",
        "sexual partner": "sexual_partner",
        "spouse": "spouse",
        "donor": "donor",
        "related donor": "donor",
        "unrelated donor": "donor",
        "caregiver": "caregiver",
        "study partner": "study_partner",
        "household contact": "household_contact",
    }
    if low in {"first degree relative", "first-degree relative", "relative", "family", "family member"}:
        value["role"] = "family_member"
        value.setdefault("role_detail", low)
        warnings.append("related_role_family_alias")
    elif low in {"spouse or partner", "spouse/partner", "spouse_or_partner", "partner spouse"}:
        value["role"] = "sexual_partner"
        value.setdefault("role_detail", low)
        warnings.append("related_role_spouse_partner_alias")
    elif low in role_map:
        value["role"] = role_map[low]
        if low in {"related donor", "unrelated donor"}:
            value.setdefault("role_detail", low)
        warnings.append("related_role_alias")
    return value


def _normalize_temporal_sugar(value: Any, warnings: list[str]) -> Any:
    """Normalize very local temporal sugar into TECL TemporalExpression shape.

    This is *not* a natural-language time parser; it only handles structural
    aliases that LLMs commonly emit (``period``/``event``/``point``/``at``/
    ``anchor``/``reference`` keys, ``during``/``prior_to``/``following``
    relations, relative_to objects) plus a few unambiguous string aliases such
    as "within 14 days before first dose". Complex temporal semantics remain
    the responsibility of LLM generation or the repair stage -- nothing here
    guesses beyond deterministic equivalences.

    Each rewrite appends a tag to ``warnings`` so runs remain auditable.
    """

    if isinstance(value, str):
        low = value.lower()
        anchor = None
        if "screen" in low:
            anchor = "screening"
        elif "first dose" in low or "first study dose" in low:
            anchor = "first_dose"
        elif "last dose" in low:
            anchor = "last_dose"
        elif "informed consent" in low or "consent" in low:
            anchor = "informed_consent"
        if anchor and "within" in low:
            duration = _duration_from_text(low)
            if duration:
                warnings.append("temporal_string_within_alias")
                return {"relation": "within", "relative_to": anchor, "window": duration}
        if anchor and "after" in low:
            warnings.append("temporal_string_after_alias")
            return {"relation": "after", "relative_to": anchor}
        if anchor and ("before" in low or "prior" in low):
            warnings.append("temporal_string_before_alias")
            return {"relation": "before", "relative_to": anchor}
        if anchor:
            warnings.append("temporal_string_at_alias")
            return {"relation": "at", "relative_to": anchor}
        return value

    if not isinstance(value, dict):
        return value

    value = dict(value)
    if "period" in value and "relation" not in value:
        period = str(value.pop("period")).lower().strip().replace("-", "_").replace(" ", "_")
        if period in {"study", "study_period", "during_study"}:
            value["relation"] = "overlaps"
            value["relative_to"] = "study_period"
            warnings.append("temporal_period_study_alias")
    if "event" in value and "relation" not in value:
        event = str(value.pop("event")).lower().strip().replace("-", "_").replace(" ", "_")
        if event in {"during_study", "study", "study_period"}:
            value["relation"] = "overlaps"
            value["relative_to"] = "study_period"
        else:
            value["relation"] = "at"
            value["relative_to"] = event
        warnings.append("temporal_event_alias")
    if value.get("relation") == "during":
        value["relation"] = "overlaps"
        if str(value.get("relative_to", "")).lower() in {"study", "the study", "study period"}:
            value["relative_to"] = "study_period"
        warnings.append("temporal_during_alias")
    if "point" in value and "relation" not in value:
        value["relation"] = "at"
        value["relative_to"] = value.pop("point")
        warnings.append("temporal_point_alias")
    if "at" in value and "relation" not in value:
        value["relation"] = "at"
        value["relative_to"] = value.pop("at")
        warnings.append("temporal_at_alias")
    if "anchor" in value and "relative_to" not in value:
        value["relative_to"] = value.pop("anchor")
        warnings.append("temporal_anchor_alias")
    if "reference" in value and "relative_to" not in value:
        value["relative_to"] = value.pop("reference")
        warnings.append("temporal_reference_alias")
    if value.get("relation") == "prior_to":
        value["relation"] = "before"
        warnings.append("temporal_prior_to_alias")
    if value.get("relation") == "following":
        value["relation"] = "after"
        warnings.append("temporal_following_alias")
    if isinstance(value.get("relative_to"), dict):
        for key in ["time_ref", "ref", "event"]:
            if isinstance(value["relative_to"].get(key), str):
                value["relative_to"] = value["relative_to"][key]
                warnings.append("temporal_relative_to_object")
                break
    return value


def canonicalize_method_surface(obj: Any) -> tuple[Any, list[str]]:
    """Canonicalize only deterministic, method-layer sugar.

    The boundary of this step matters. Most of it is an equivalence-preserving
    format rewrite, for example ``gte -> >=``, ``{"ref": "c1"} -> "c1"``, or
    ``source_modality="CT scan" -> "imaging"``. A documented minority is not:
    completion defaults fill a required field the model omitted, and shape
    rewrites restructure a clause (both are tabulated in
    docs/Text2TECL_Method.md). It never force-guesses plain natural language
    into TECL; anything whose canonical form cannot be determined with
    certainty is left as-is for the validator to flag and the repair stage to
    fix, and no clinical threshold, terminology code, or time window is ever
    invented.

    Input: the parsed JSON candidate (any shape the LLM produced).
    Output: ``(normalized_object, warnings)`` where ``warnings`` is a list of
    short tags recording every rewrite that was applied, so each
    transformation is auditable after the fact.
    """

    warnings: list[str] = []
    x = copy.deepcopy(obj)

    def clean(v: Any) -> Any:
        """Recursively drop null values from lists and objects."""
        if isinstance(v, list):
            return [clean(i) for i in v if i is not None]
        if isinstance(v, dict):
            return {k: clean(val) for k, val in v.items() if val is not None}
        return v

    def norm_polarity(v: Any) -> Any:
        """Map unambiguous polarity aliases (include/positive/eligible ->
        inclusion; exclude/negative/ineligible -> exclusion). Unknown values
        pass through for the validator to flag."""
        if not isinstance(v, str):
            return v
        low = v.lower().strip()
        if low in {"include", "included", "positive", "eligible", "inclusion_criterion"}:
            warnings.append("polarity_alias")
            return "inclusion"
        if low in {"exclude", "excluded", "negative", "ineligible", "exclusion_criterion"}:
            warnings.append("polarity_alias")
            return "exclusion"
        return v

    def norm_logic(t: Any) -> Any:
        """Normalize method-layer logic-tree sugar: call-style strings like
        "AND(c1,c2)" / "NOT(c1)", {"ATOM": ...} wrappers, ref objects
        ($ref/ref/clause_id/leaf/var), typed operator nodes with
        operands/children/args/of child lists, N-of-M spellings, lowercase
        and/or/not keys, and NOT singleton lists. Unrecognized shapes pass
        through unchanged for the validator."""
        if isinstance(t, str):
            m = re.fullmatch(r"\s*(AND|OR)\(([^()]+)\)\s*", t, flags=re.I)
            if m:
                refs = [part.strip() for part in m.group(2).split(",") if part.strip()]
                if len(refs) >= 2:
                    warnings.append("logic_call_string_alias")
                    return {m.group(1).upper(): refs}
            m = re.fullmatch(r"\s*NOT\(([^()]+)\)\s*", t, flags=re.I)
            if m:
                warnings.append("logic_call_string_alias")
                return {"NOT": m.group(1).strip()}
            return t
        if isinstance(t, dict):
            if "ATOM" in t and len(t) == 1:
                warnings.append("logic_atom_alias")
                return norm_logic(t["ATOM"])
            for key in ["$ref", "ref", "clause_id", "leaf", "var"]:
                if isinstance(t.get(key), str) and len(t) <= 2:
                    warnings.append("logic_ref_alias")
                    return t[key]
            op = t.get("operator") or t.get("op") or t.get("type")
            if isinstance(op, str):
                low = op.lower()
                children = t.get("operands", t.get("children", t.get("args", t.get("of", []))))
                if low in {"and", "or"} and isinstance(children, list):
                    warnings.append("logic_operator_alias")
                    return {low.upper(): [norm_logic(i) for i in children]}
                if low == "not":
                    child = t.get("child", children[0] if isinstance(children, list) and children else children)
                    warnings.append("logic_operator_alias")
                    return {"NOT": norm_logic(child)}
                if low in {"at_least_n_of", "at_least", "at_least_n"} and isinstance(children, list):
                    warnings.append("logic_n_of_m_alias")
                    return {"AT_LEAST_N_OF": {"n": t.get("n", t.get("threshold", t.get("count"))), "of": [norm_logic(i) for i in children]}}
                if low in {"at_most_n_of", "at_most", "at_most_n"} and isinstance(children, list):
                    warnings.append("logic_n_of_m_alias")
                    return {"AT_MOST_N_OF": {"n": t.get("n", t.get("threshold", t.get("count"))), "of": [norm_logic(i) for i in children]}}
                if low in {"exactly_n_of", "exactly", "exactly_n"} and isinstance(children, list):
                    warnings.append("logic_n_of_m_alias")
                    return {"EXACTLY_N_OF": {"n": t.get("n", t.get("threshold", t.get("count"))), "of": [norm_logic(i) for i in children]}}
        if isinstance(t, dict):
            out = {}
            for key, val in t.items():
                up = key.upper() if key.lower() in {"and", "or", "not"} else key
                if up in {"AND", "OR"} and isinstance(val, list):
                    out[up] = [norm_logic(i) for i in val]
                elif up == "NOT":
                    if isinstance(val, list) and len(val) == 1:
                        warnings.append("logic_not_singleton_list")
                        val = val[0]
                    out[up] = norm_logic(val)
                elif up in {"AT_LEAST_N_OF", "AT_MOST_N_OF", "EXACTLY_N_OF"} and isinstance(val, dict):
                    vv = dict(val)
                    if isinstance(vv.get("of"), list):
                        vv["of"] = [norm_logic(i) for i in vv["of"]]
                    out[up] = vv
                else:
                    out[key] = val
            return out
        if isinstance(t, list):
            return [norm_logic(i) for i in t]
        return t

    def materialize_logic_leaves(t: Any, clauses: list[dict[str, Any]]) -> Any:
        """Turn clause-like objects embedded in logic_tree into real clauses.

        This is intentionally narrow. It handles the common LLM mistake:
        {"AT_LEAST_N_OF":{"of":[{"non_computable":"Fever present"}, ...]}}
        Anything without recoverable text is left in place for the validator.
        New clauses get "Observation exists" semantics with a trailing
        "(is) present" suffix stripped from the concept text.
        """

        if isinstance(t, dict):
            for key in ["AND", "OR"]:
                if isinstance(t.get(key), list):
                    t[key] = [materialize_logic_leaves(child, clauses) for child in t[key]]
            if "NOT" in t:
                t["NOT"] = materialize_logic_leaves(t["NOT"], clauses)
            for key in ["AT_LEAST_N_OF", "AT_MOST_N_OF", "EXACTLY_N_OF"]:
                node = t.get(key)
                if isinstance(node, dict) and isinstance(node.get("of"), list):
                    new_children = []
                    for child in node["of"]:
                        if isinstance(child, str):
                            new_children.append(child)
                            continue
                        if isinstance(child, dict):
                            cid = child.get("id") if isinstance(child.get("id"), str) else f"c{len(clauses) + 1}"
                            if {"subject", "concept"}.intersection(child):
                                clause = dict(child)
                                clause.setdefault("id", cid)
                            else:
                                text = child.get("concept") or child.get("text") or child.get("label") or child.get("non_computable")
                                if isinstance(text, dict):
                                    text = text.get("text") or text.get("label") or text.get("rationale")
                                if isinstance(text, str) and text.strip():
                                    concept = re.sub(r"\s+(is\s+)?present\s*$", "", text.strip(), flags=re.I)
                                    clause = {
                                        "id": cid,
                                        "subject": "Observation",
                                        "state": "recorded",
                                        "concept": concept,
                                        "operator": {"op": "exists"},
                                    }
                                else:
                                    new_children.append(child)
                                    continue
                            clauses.append(norm_clause(clause))
                            new_children.append(cid)
                            warnings.append("logic_embedded_leaf_to_clause")
                        else:
                            new_children.append(child)
                    node["of"] = new_children
        return t

    def apply_method_negations(t: Any, negated_ids: set[str], under_not: bool = False) -> Any:
        """Move method-only absence markers into TECL logic_tree NOT nodes.

        When norm_operator translated an absence operator (e.g. op="absent")
        into exists + a _method_negate_ref marker, this pass wraps every
        reference to that clause in NOT -- unless it is already under a NOT,
        in which case double negation is avoided by leaving it alone.
        """

        if isinstance(t, str):
            if t in negated_ids and not under_not:
                warnings.append("absence_clause_ref_wrapped_in_not")
                return {"NOT": t}
            return t
        if isinstance(t, list):
            return [apply_method_negations(i, negated_ids, under_not=under_not) for i in t]
        if isinstance(t, dict):
            out = {}
            for key, value in t.items():
                if key == "NOT":
                    out[key] = apply_method_negations(value, negated_ids, under_not=True)
                elif key in {"AND", "OR"} and isinstance(value, list):
                    out[key] = [apply_method_negations(i, negated_ids, under_not=under_not) for i in value]
                elif key in {"AT_LEAST_N_OF", "AT_MOST_N_OF", "EXACTLY_N_OF"} and isinstance(value, dict):
                    vv = dict(value)
                    if isinstance(vv.get("of"), list):
                        vv["of"] = [apply_method_negations(i, negated_ids, under_not=under_not) for i in vv["of"]]
                    out[key] = vv
                else:
                    out[key] = value
            return out
        return t

    def norm_operator(op: Any, clause: dict[str, Any]) -> Any:
        """Normalize one operator object (and occasionally its clause).

        Handles: operator strings and op-name wrappers (lists/objects), op
        aliases from other schema dialects (type/operator/name keys), shape
        inference when op is missing but the fields identify it
        (compare/score_threshold/qualitative_classification), comparator
        aliases and comparator-as-op sugar, absence ops rewritten to exists
        plus a method-level negation marker consumed later by
        apply_method_negations, and per-op field sugar for compare, between,
        count, in_value_set, score_threshold, and non_computable (the last
        gets minimal kind/rationale defaults so the validator can pass it).
        Person "male"/"female" existence clauses become the canonical
        Person.sex in_value_set form. Unrecognized content passes through
        for the validator; the clause dict may be updated in place.
        """
        if isinstance(op, str):
            warnings.append("operator_string_to_object")
            op = {"op": op}
        if not isinstance(op, dict):
            return op

        op = dict(op)
        if isinstance(op.get("op"), list):
            clean = [v for v in op["op"] if v not in (None, "", {})]
            if len(clean) == 1:
                op["op"] = clean[0]
                warnings.append("operator_op_singleton_list")
            else:
                op["op"] = "invalid_list_op"
                warnings.append("operator_op_list_not_equivalent")
        if isinstance(op.get("op"), dict):
            for key in ["op", "type", "name", "label", "text"]:
                if isinstance(op["op"].get(key), str):
                    op["op"] = op["op"][key]
                    warnings.append("operator_op_object_alias")
                    break
            if isinstance(op.get("op"), dict):
                op["op"] = "invalid_object_op"
                warnings.append("operator_op_object_not_equivalent")
        if "op" not in op:
            for alias_key in ["type", "operator", "name"]:
                if isinstance(op.get(alias_key), str):
                    op["op"] = op.pop(alias_key)
                    warnings.append("operator_type_alias")
                    break
        if "op" not in op and {"lhs", "comparator", "rhs"}.issubset(op):
            op["op"] = "compare"
            warnings.append("operator_missing_op_compare_shape")
        if "op" not in op and "classification" in op:
            op["op"] = "qualitative_classification"
            warnings.append("operator_missing_op_classification_shape")
        if "op" not in op and {"scale", "threshold"}.issubset(op):
            op["op"] = "score_threshold"
            warnings.append("operator_missing_op_score_shape")

        if "comparison" in op and "comparator" not in op:
            op["comparator"] = op.pop("comparison")
            warnings.append("comparison_to_comparator")
        if isinstance(op.get("comparator"), list):
            clean = [v for v in op["comparator"] if v not in (None, "", {})]
            if len(clean) == 1:
                op["comparator"] = clean[0]
                warnings.append("comparator_singleton_list")
        if isinstance(op.get("comparator"), dict):
            for key in ["comparator", "op", "symbol", "name", "text"]:
                if isinstance(op["comparator"].get(key), str):
                    op["comparator"] = op["comparator"][key]
                    warnings.append("comparator_object_alias")
                    break
            if isinstance(op.get("comparator"), dict):
                op["comparator"] = str(op["comparator"])
                warnings.append("comparator_object_to_string")
        if "comparator" in op:
            op["comparator"] = base.normalize_comparator(op["comparator"])

        opname = op.get("op")
        if isinstance(opname, str):
            low = opname.lower()
            comparator_aliases = {
                "gt": ">",
                "greater_than": ">",
                "greater_than_or_equal": ">=",
                "greater_than_or_equal_to": ">=",
                "more_than": ">",
                "gte": ">=",
                "ge": ">=",
                "at_least": ">=",
                "lt": "<",
                "less_than": "<",
                "less_than_or_equal": "<=",
                "less_than_or_equal_to": "<=",
                "lte": "<=",
                "le": "<=",
                "at_most": "<=",
                "eq": "=",
                "equals": "=",
                "ne": "!=",
                "neq": "!=",
            }
            if low in {"has", "present", "is_present", "exists_present"}:
                op["op"] = "exists"
                warnings.append("existence_operator_alias")
            elif low in {"absent", "not_present", "not_exists", "not_found", "none"}:
                op["op"] = "exists"
                clause["_method_negate_ref"] = True
                warnings.append("absence_operator_to_logic_not")
            elif low in comparator_aliases:
                op["op"] = "compare"
                op.setdefault("comparator", comparator_aliases[low])
                warnings.append("comparator_operator_alias")
            elif low == "stable_for":
                op["op"] = "stable_within"
                if "duration" in op and "window" not in op:
                    op["window"] = op.pop("duration")
                warnings.append("stable_for_operator_alias")
            elif low == "percent_change":
                comp = str(op.get("comparator") or "").lower()
                op["op"] = "percent_change_at_most" if comp in {"<", "<=", "decrease", "decreased"} else "percent_change_at_least"
                warnings.append("percent_change_operator_alias")

        if op.get("op") == "compare":
            if "comparator" not in op and isinstance(op.get("code"), str):
                op["comparator"] = base.normalize_comparator(op["code"])
                warnings.append("compare_code_to_comparator")
            if "lhs" not in op and "attribute" in op:
                op["lhs"] = {"attr": op.pop("attribute")}
                warnings.append("compare_attribute_to_lhs")
            if "rhs" not in op and "value" in op:
                op["rhs"] = op.pop("value")
                warnings.append("compare_value_to_rhs")
            if ("lhs" not in op or "comparator" not in op) and "rhs" in op and str(op.get("comparator")) in {"=", "eq"}:
                subject = clause.get("subject") if isinstance(clause.get("subject"), str) else "Observation"
                rhs_value = op.get("rhs")
                op.clear()
                op.update({"op": "in_value_set", "attribute": f"{subject}.value", "value_set": {"values": [rhs_value]}})
                warnings.append("incomplete_positive_compare_to_value_set")
        if op.get("op") == "between":
            if "range" not in op and ("low" in op or "high" in op):
                op["range"] = {k: op.pop(k) for k in ["low", "high"] if k in op}
                warnings.append("between_low_high_to_range")
            if "lhs" not in op and "attribute" in op:
                op["lhs"] = {"attr": op.pop("attribute")}
                warnings.append("between_attribute_to_lhs")
        if op.get("op") == "count" and isinstance(op.get("range"), dict):
            for bound in ["low", "high"]:
                value = op["range"].get(bound)
                if isinstance(value, dict):
                    number = value.get("number", value.get("value"))
                    unit = value.get("unit", "1")
                    if unit == "1" and isinstance(number, (int, float)) and float(number).is_integer():
                        op["range"][bound] = int(number)
                        warnings.append("count_quantity_bound_to_int")
                elif isinstance(value, float) and value.is_integer():
                    op["range"][bound] = int(value)
                    warnings.append("count_float_bound_to_int")
        if op.get("op") == "in_value_set":
            if op.get("attribute") == "sex":
                op["attribute"] = "Person.sex"
                warnings.append("sex_attribute_alias")
            if isinstance(op.get("value_set"), list):
                op["value_set"] = {"values": op["value_set"]}
                warnings.append("value_set_list_to_object")
        if op.get("op") == "score_threshold":
            if "scale" not in op and isinstance(clause.get("concept"), str):
                for scale in ["ECOG", "NYHA", "Karnofsky", "CTCAE", "MELD", "Child-Pugh"]:
                    if scale.lower() in clause["concept"].lower():
                        op["scale"] = scale
                        warnings.append("score_scale_from_concept")
                        break
            if "threshold" not in op and "range" in op:
                op["threshold"] = op.pop("range")
                warnings.append("score_range_to_threshold")
            if isinstance(op.get("threshold"), list) and len(op["threshold"]) == 2:
                op["threshold"] = {"low": op["threshold"][0], "high": op["threshold"][1]}
                op["comparator"] = "between"
                warnings.append("score_threshold_list_to_range")
            if "comparator" not in op and "threshold" in op:
                op["comparator"] = "between" if isinstance(op["threshold"], dict) else "<="
                warnings.append("score_default_comparator")
        if op.get("op") == "non_computable":
            op.setdefault("kind", "underspecified")
            op.setdefault("rationale", "The criterion requires judgment or missing external information.")
            warnings.append("fill_noncomputable_minimum")

        if (
            op.get("op") == "exists"
            and clause.get("subject") == "Person"
            and isinstance(clause.get("concept"), str)
            and clause["concept"].strip().lower() in {"male", "female"}
        ):
            sex = clause["concept"].strip().lower()
            clause["concept"] = "sex"
            op = {"op": "in_value_set", "attribute": "Person.sex", "value_set": {"values": [sex]}}
            warnings.append("person_sex_exists_to_in_value_set")
        return op

    def norm_clause(cl: dict[str, Any]) -> dict[str, Any]:
        """Normalize one clause object: subject aliases, operator sugar,
        misplaced qualifier fields, and a few unambiguous shape rewrites.
        Anything not certainly equivalent is left for the validator to flag."""

        cl = dict(cl)

        # LLMs sometimes write the subject as {"type": "Person"} or as a
        # single-element list. Unwrap the cases whose meaning is certain back
        # to a plain string; turn the uncertain ones into a validatable
        # illegal string so that the validator reports invalid_subject
        # instead of Python raising a TypeError deep inside the pipeline.
        subj = cl.get("subject")
        if isinstance(subj, list):
            clean = [v for v in subj if v not in (None, "", {})]
            if len(clean) == 1:
                cl["subject"] = clean[0]
                subj = cl["subject"]
                warnings.append("subject_singleton_list")
            else:
                cl["subject"] = "InvalidSubjectList"
                warnings.append("subject_list_not_equivalent")
        if isinstance(subj, dict):
            for key in ["subject", "type", "name", "label", "text"]:
                if isinstance(subj.get(key), str):
                    cl["subject"] = subj[key]
                    warnings.append("subject_object_alias")
                    break
            if isinstance(cl.get("subject"), dict):
                cl["subject"] = "InvalidSubjectObject"
                warnings.append("subject_object_not_equivalent")
        if isinstance(cl.get("subject"), str):
            raw_subject = cl["subject"]
            low_subject = raw_subject.lower().strip().replace("-", " ").replace("_", " ")
            subject_aliases = {
                **{s.lower(): s for s in base.SUBJECTS},
                "patient": "Person",
                "individual": "Person",
                "participant": "Person",
                "study subject": "Person",
                "subject": "Person",
                "medication": "Drug",
                "diagnostic report": "UnstructuredEvidence",
                "pathology report": "UnstructuredEvidence",
                "imaging study": "UnstructuredEvidence",
            }
            if low_subject in subject_aliases and raw_subject != subject_aliases[low_subject]:
                cl["subject"] = subject_aliases[low_subject]
                warnings.append("subject_string_alias")

        # Move common wrapper fields into the position TECL allows for them.
        # Unknown extra fields are deliberately kept so the validator reports
        # them (extra_clause_fields) instead of losing information silently.
        if "operator" not in cl and isinstance(cl.get("op"), str):
            cl["operator"] = {"op": cl.pop("op")}
            warnings.append("clause_op_to_operator")
        if "operator" not in cl and any(k in cl for k in ["lhs", "comparator", "rhs", "attribute", "value"]):
            lhs = cl.pop("lhs", None)
            if lhs is None and "attribute" in cl:
                lhs = {"attr": cl.pop("attribute")}
            rhs = cl.pop("rhs", None)
            if rhs is None and "value" in cl:
                rhs = cl.pop("value")
            cl["operator"] = {"op": "compare", "lhs": lhs, "comparator": cl.pop("comparator", None), "rhs": rhs}
            warnings.append("top_level_compare_to_operator")

        if "non_computable" in cl and "operator" not in cl:
            nc = cl.pop("non_computable")
            op = {"op": "non_computable"}
            if isinstance(nc, dict):
                op.update(nc)
            cl["operator"] = op
            warnings.append("clause_noncomputable_to_operator")
        if "operator" not in cl and cl.get("concept"):
            # Many models write {"concept": "fever", "state": "present"} and
            # omit the operator entirely. When there is no other structure
            # (no comparison, range, etc.), the most conservative equivalent
            # interpretation is a bare existence check.
            cl["operator"] = {"op": "exists"}
            warnings.append("missing_operator_default_exists")

        # Move fields that models frequently place at the wrong level --
        # source/related_person/temporal information -- into the qualifier
        # object where TECL expects them.
        q = cl.get("qualifier") if isinstance(cl.get("qualifier"), dict) else {}
        for key in ["source_modality", "confirmation_method", "evidence_source", "source", "modality"]:
            if key in cl and "source_modality" not in q:
                q["source_modality"] = cl.pop(key)
                warnings.append(f"{key}_to_qualifier_source_modality")
        for key in ["related_person", "relationship"]:
            if key in cl and "related_person" not in q:
                q["related_person"] = cl.pop(key)
                warnings.append(f"{key}_to_qualifier_related_person")
        if "temporal" in cl and "temporal" not in q:
            q["temporal"] = cl.pop("temporal")
            warnings.append("temporal_to_qualifier")

        if q:
            evidence = q.pop("evidence", None)
            if isinstance(evidence, dict):
                # Common model output: a patient-diagnosis clause plus
                # qualifier.evidence={type: UnstructuredEvidence,
                # source_modality: imaging, ...}. Such a nested object already
                # states unambiguously that the clause is evidence-supported,
                # not an ordinary patient-field comparison, so we lift its
                # source/temporal parts into the qualifier and, when the
                # evidence marker is explicit, retarget the clause to
                # UnstructuredEvidence with evidence_supports.
                if "source_modality" not in q and "source_modality" in evidence:
                    q["source_modality"] = evidence["source_modality"]
                    warnings.append("nested_evidence_source_to_qualifier")
                if "temporal" not in q and isinstance(evidence.get("temporal"), (dict, str)):
                    q["temporal"] = evidence["temporal"]
                    warnings.append("nested_evidence_temporal_to_qualifier")
                if (
                    str(evidence.get("type", "")).lower() == "unstructuredevidence"
                    or "evidence_supports" in evidence
                    or "mentions" in evidence
                ):
                    cl["subject"] = "UnstructuredEvidence"
                    if "operator" not in cl or (
                        isinstance(cl.get("operator"), dict)
                        and cl["operator"].get("op") in {None, "compare", "exists"}
                    ):
                        concept = cl.get("concept")
                        op = cl.get("operator")
                        if not concept and isinstance(op, dict):
                            rhs = op.get("rhs")
                            if isinstance(rhs, str):
                                concept = rhs
                            elif isinstance(rhs, dict):
                                concept = rhs.get("text") or rhs.get("display")
                        if concept:
                            cl["concept"] = concept
                        cl["operator"] = {"op": "evidence_supports"}
                        warnings.append("nested_evidence_to_evidence_supports")
            if "source_modality" in q:
                original = q["source_modality"]
                q["source_modality"] = _normalize_source_modality(original, warnings)
                if q["source_modality"] == "other":
                    q.setdefault("source_modality_detail", str(original))
            if "related_person" in q:
                q["related_person"] = _normalize_related_person(q["related_person"], warnings)
            if "temporal" in q:
                q["temporal"] = _normalize_temporal_sugar(q["temporal"], warnings)
            cl["qualifier"] = q

        if "operator" in cl:
            cl["operator"] = norm_operator(cl["operator"], cl)
            op = cl["operator"] if isinstance(cl["operator"], dict) else {}
            opname = op.get("op")
            if (
                cl.get("subject") == "Person"
                and isinstance(cl.get("concept"), str)
                and cl["concept"].strip().lower() in {"male", "female"}
                and opname in {"exists", "non_computable"}
            ):
                sex = cl["concept"].strip().lower()
                cl["concept"] = "sex"
                cl["operator"] = {"op": "in_value_set", "attribute": "Person.sex", "value_set": {"values": [sex]}}
                cl.pop("state", None)
                op = cl["operator"]
                opname = op["op"]
                warnings.append("person_sex_clause_to_in_value_set")
            if opname in {"score_threshold", "qualitative_classification", "composite_index"} and cl.get("subject") == "Person":
                cl["subject"] = "Measurement"
                cl.pop("state", None)
                warnings.append("person_score_clause_to_measurement")
            if opname in {"score_threshold", "qualitative_classification", "composite_index"} and cl.get("subject") == "Measurement":
                if isinstance(cl.get("state"), str) and cl["state"].lower() in {"has", "has_value", "present", "recorded", "value"}:
                    cl["state"] = "value_recorded"
                    warnings.append("measurement_score_state_alias")
            if (
                opname == "exists"
                and cl.get("subject") == "Person"
                and isinstance(cl.get("state"), str)
                and cl["state"].lower() in {"present", "has", "has_observation", "has_condition"}
                and isinstance(cl.get("concept"), str)
                and cl["concept"].lower() not in {"sex", "male", "female"}
            ):
                cl["subject"] = "Observation"
                cl["state"] = "recorded"
                warnings.append("person_present_exists_to_observation")
            if (
                opname == "exists"
                and cl.get("subject") == "LabResult"
                and isinstance(cl.get("state"), str)
                and cl["state"].lower() in {"positive", "negative", "detected", "not_detected", "undetected"}
            ):
                value = cl["state"].lower()
                cl["operator"] = {"op": "in_value_set", "attribute": "LabResult.value", "value_set": {"values": [value]}}
                cl.pop("state", None)
                warnings.append("lab_result_state_value_to_in_value_set")
            if (
                opname == "compare"
                and str(op.get("comparator")) == "="
                and str(op.get("lhs")).lower() in {"sex", "person.sex", "{'attr': 'sex'}", "{'attr': 'person.sex'}"}
                and str(op.get("rhs")).lower() in {"male", "female"}
            ):
                sex = str(op["rhs"]).lower()
                cl["subject"] = "Person"
                cl["concept"] = "sex"
                cl["operator"] = {"op": "in_value_set", "attribute": "Person.sex", "value_set": {"values": [sex]}}
                cl.pop("state", None)
                warnings.append("sex_compare_to_in_value_set")
            if cl.get("subject") == "UnstructuredEvidence":
                cl.pop("state", None)
            if "description" in cl and isinstance(cl.get("operator"), dict) and cl["operator"].get("op") == "non_computable":
                cl["operator"].setdefault("rationale", cl.pop("description"))
                warnings.append("noncomputable_description_to_rationale")
        return cl

    x = clean(x)
    if isinstance(x, dict):
        if "tecl" in x:
            x = x["tecl"]
            warnings.append("unwrap_tecl")
        elif "criteria" in x:
            x = x["criteria"]
            warnings.append("unwrap_criteria")
        elif "candidate_tecl" in x:
            x = x["candidate_tecl"]
            warnings.append("unwrap_candidate_tecl")
        elif "criterion" in x:
            x = x["criterion"]
            warnings.append("unwrap_criterion")

    if isinstance(x, dict) and {"polarity", "logic_tree", "clauses"}.issubset(x.keys()):
        x = [x]
        warnings.append("wrap_single_criterion")

    if isinstance(x, list):
        for crit in x:
            if not isinstance(crit, dict):
                continue
            if "section" in crit and "polarity" not in crit:
                crit["polarity"] = crit.pop("section")
                warnings.append("section_to_polarity")
            if "polarity" in crit:
                crit["polarity"] = norm_polarity(crit["polarity"])
            if "logic_tree" in crit:
                crit["logic_tree"] = norm_logic(crit["logic_tree"])
            clauses: list[dict[str, Any]] = []
            if isinstance(crit.get("clauses"), list):
                clauses = [norm_clause(cl) if isinstance(cl, dict) else cl for cl in crit["clauses"]]
            if "logic_tree" in crit:
                crit["logic_tree"] = materialize_logic_leaves(crit["logic_tree"], clauses)
            negated_ids = {
                cl.get("id")
                for cl in clauses
                if isinstance(cl, dict) and cl.pop("_method_negate_ref", False) and isinstance(cl.get("id"), str)
            }
            if negated_ids and "logic_tree" in crit:
                crit["logic_tree"] = apply_method_negations(crit["logic_tree"], negated_ids)
            if clauses:
                crit["clauses"] = clauses
    return x, warnings


def normalize_count_ranges_for_validator(doc: Any, warnings: list[str]) -> None:
    """Keep count.range bounds as integers after the shared canonicalizer runs.

    The core canonicalizer wraps range bounds into Quantity objects, which is
    right for measurements but wrong for count ranges (the validator requires
    integer low/high). This post-pass converts unitless integral quantity
    bounds back to plain ints, in place, recording each rewrite in
    ``warnings``. Bounds with real units or fractional values are left for the
    validator to flag.
    """

    if not isinstance(doc, list):
        return
    for crit in doc:
        if not isinstance(crit, dict):
            continue
        for clause in crit.get("clauses", []):
            if not isinstance(clause, dict):
                continue
            op = clause.get("operator")
            if not isinstance(op, dict) or op.get("op") != "count" or not isinstance(op.get("range"), dict):
                continue
            for bound in ["low", "high"]:
                value = op["range"].get(bound)
                if isinstance(value, dict):
                    number = value.get("number", value.get("value"))
                    unit = value.get("unit", "1")
                    if unit == "1" and isinstance(number, (int, float)) and float(number).is_integer():
                        op["range"][bound] = int(number)
                        warnings.append("post_count_quantity_bound_to_int")


# ---------------------------------------------------------------------------
# 3. Evaluation and repair feedback
# ---------------------------------------------------------------------------


def evaluate_tecl(candidate: str | Any, source_text: str = "") -> dict[str, Any]:
    """Parse, canonicalize and validate one candidate TECL document.

    Input: the candidate as raw model text (JSON is extracted from it) or an
    already-parsed object, plus optionally the source eligibility text. The
    processing order is: JSON extraction -> method-layer sugar
    canonicalization (this file) -> core canonicalization (the shared
    runtime) -> count-range post-pass -> validation -> structural summaries
    -> source-obligation and polarity-recovery checks (only when
    ``source_text`` is provided).

    Output: an evaluation dict whose key fields are ``canonical`` (the TECL
    that downstream consumers should use), ``canonical_valid``,
    ``validator_errors``, ``canonical_warnings`` (the tags of the deterministic
    rewrites, which aid inspection but are not a complete audit trail),
    ``compile_class``, ``ops``/``subjects``/
    ``logic_shape``/``has_temporal`` summaries, and
    ``source_obligation_issues``.

    Unexpected canonicalizer/validator exceptions (LLMs can produce very
    surprising JSON shapes) are converted into an invalid-but-repairable
    evaluation instead of crashing a batch run. Nothing in this function
    invents clinical facts; ambiguous input surfaces as errors and issues for
    the repair step.
    """

    ev: dict[str, Any] = {
        "json_parse": False,
        "canonical_valid": False,
        "validator_errors": [],
        "canonical_warnings": [],
        "method_canonical_warnings": [],
        "source_obligation_issues": [],
        "compile_class": "parse_failed",
    }

    try:
        parsed = base.extract_json(candidate) if isinstance(candidate, str) else candidate
        ev["json_parse"] = True
        ev["parsed"] = parsed
    except Exception as exc:
        ev["parse_error"] = f"{type(exc).__name__}: {exc}"
        return ev

    try:
        method_doc, method_warnings = canonicalize_method_surface(parsed)
        core_doc, core_warnings = base.canonicalize(method_doc)
        normalize_count_ranges_for_validator(core_doc, method_warnings)
        valid, errors = base.validate(core_doc, expected_outside=False)
    except Exception as exc:
        # Validator/canonicalizer should normally return structured errors, but
        # LLMs can produce surprising JSON shapes. Treat unexpected exceptions as
        # repairable invalid candidates instead of crashing a batch run.
        ev.update(
            {
                "canonical": parsed,
                "canonical_valid": False,
                "validator_errors": [f"canonicalizer_exception:{type(exc).__name__}: {exc}"],
                "compile_class": "invalid",
            }
        )
        if source_text:
            obligations = extract_source_obligations(source_text)
            ev["source_obligations"] = obligations
            ev["source_obligation_issues"] = list(
                dict.fromkeys(source_obligation_issues(obligations, ev) + polarity_recovery_issues(source_text, ev))
            )
        return ev

    ev.update(
        {
            "canonical": core_doc,
            "canonical_valid": valid,
            "validator_errors": errors,
            "method_canonical_warnings": method_warnings,
            "canonical_warnings": method_warnings + core_warnings,
            "compile_class": base.classify_compile(core_doc, valid),
            "ops": base.flatten_ops(core_doc),
            "subjects": base.flatten_subjects(core_doc),
            "logic_shape": dict(base.logic_shape(core_doc)),
            "has_temporal": base.has_temporal(core_doc),
        }
    )
    if source_text:
        obligations = extract_source_obligations(source_text)
        ev["source_obligations"] = obligations
        ev["source_obligation_issues"] = list(
            dict.fromkeys(source_obligation_issues(obligations, ev) + polarity_recovery_issues(source_text, ev))
        )
    return ev


def repair_hints(ev: dict[str, Any]) -> list[str]:
    """Convert validator/source issues into short, concrete repair instructions.

    Maps recognized validator error substrings and source-obligation issue
    tags to one-sentence, actionable instructions phrased against the TECL
    schema (e.g. which operator to use, where a field belongs). Returns a
    de-duplicated list capped at 20 hints so the repair prompt stays compact.
    Unrecognized errors produce no hint -- the raw validator feedback is
    passed to the model separately.
    """

    hints: list[str] = []
    for err in ev.get("validator_errors", []):
        if "root_not_nonempty_array" in err:
            hints.append("Return a non-empty JSON array; do not wrap it in an object.")
        if "invalid_polarity" in err:
            hints.append("criterion.polarity must be exactly inclusion or exclusion, recovered from the input text heading or prefix.")
        if "logic_tree_no_refs" in err or "orphan_clause" in err or "logic_ref_missing" in err:
            hints.append("logic_tree must reference actual clause ids. Use AND/OR/NOT/N-of-M over ids such as c1, c2.")
        if "operator_missing" in err:
            hints.append("Every clause must have operator.op. If lhs/comparator/rhs exist, set operator.op='compare'.")
        if "bad_comparator" in err:
            hints.append("Use TECL comparators only: >=, <=, =, !=, >, <.")
        if "missing_compare" in err:
            hints.append("For compare, provide operator.lhs, operator.comparator, and operator.rhs.")
        if "range_not_object" in err or "range_no_bounds" in err:
            hints.append("For ranges, use operator.range.low/high.")
        if "invalid_source_modality" in err:
            hints.append("Map source_modality to allowed enum: clinical_note, laboratory, imaging, pathology, genetic_test, ecg, procedure_report, patient_report, device_record, registry, other.")
        if "related_person" in err:
            hints.append("qualifier.related_person must be a single object with an allowed role, not a list or free string.")
        if "temporal" in err:
            hints.append("Use a TECL TemporalExpression object under qualifier.temporal.")
        if "before_forbidden_window" in err or "after_forbidden_window" in err:
            hints.append(
                "Do not put window under relation before/after. For 'more than' or 'at least' N before/after, use min_gap; for 'within N before/after', use relation='within' with window and window_direction."
            )
        if "extra_clause_fields" in err or "extra_criterion_fields" in err:
            hints.append("Remove free-form fields; put meaning under operator, qualifier, concept, or logic_tree.")

    issue_hint = {
        "missing_score_threshold": "Source mentions ECOG; use score_threshold with scale ECOG.",
        "missing_qualitative_classification": "Source mentions a named grade/class; preserve it with qualitative_classification or score_threshold.",
        "missing_score_or_composite": "Source mentions a score/composite; use score_threshold, qualitative_classification, or composite_index.",
        "missing_count": "Source contains count/range wording; use count.range.",
        "missing_consecutive_operator": "Source contains consecutive wording; use n_consecutive_values if applicable.",
        "missing_continuous_duration_operator": "Source contains a continuous duration requirement; use continuous_for or duration_at_least rather than n_consecutive_values over months.",
        "missing_stability_operator": "Source contains stable/no-interruption wording; use stable_within, continuous_for, or no_interruption_longer_than.",
        "missing_temporal": "Source contains temporal anchors/windows; add qualifier.temporal.",
        "missing_temporal_quantity": "Source contains a numeric temporal quantity; preserve the stated number and unit in qualifier.temporal.window or another equivalent temporal expression.",
        "missing_exception_or_logic": "Source contains exception wording such as except/unless; encode the exception with explicit OR logic.",
        "missing_conditional_logic": "Source contains if/unless/except or sex-specific applicability; encode as Boolean logic, often OR(NOT condition, requirement).",
        "missing_evidence_operator": "Source contains CT/MRI/biopsy/report evidence wording; use UnstructuredEvidence with evidence_supports/mentions and source_modality.",
        "missing_evidence_supports_operator": "Source contains confirmed/documented/ruled-out evidence; use evidence_supports, not only mentions.",
        "missing_related_person": "Source refers to another person; add qualifier.related_person.",
        "missing_review_operator": "Source contains judgmental wording; use non_computable for that part.",
        "missing_cohort_operator": "Source contains percentile/cohort wording; use a cohort operator.",
        "missing_percent_change_operator": "Source contains percent-change wording; use percent_change_at_least/at_most.",
        "missing_or_or_n_of_m": "Source contains OR or N-of-M wording; use OR or AT_LEAST_N_OF.",
        "unjustified_review_operator": "The source does not contain judgmental or underspecified wording; preserve computable facts instead of using non_computable.",
        "polarity_mismatch_inclusion_text": "The input text is an Inclusion criterion/section; all Criterion.polarity values from this text must be inclusion.",
        "polarity_mismatch_exclusion_text": "The input text is an Exclusion criterion/section; all Criterion.polarity values from this text must be exclusion.",
        "missing_mixed_polarity_coverage": "The input text contains both Inclusion and Exclusion sections; output Criterion objects for both scopes when both sections contain criterion statements.",
        "eligibility_scope_unmarked_in_text": "The input text carries no visible Inclusion/Exclusion heading or prefix, so criterion polarity cannot be grounded in the text. This is an input problem: the caller must supply text with visible scope; repair cannot fix it.",
    }
    hints.extend(issue_hint[i] for i in ev.get("source_obligation_issues", []) if i in issue_hint)
    return list(dict.fromkeys(hints))[:20]


def compact_feedback(ev: dict[str, Any]) -> dict[str, Any]:
    """Keep feedback short enough for a repair prompt.

    Projects a full evaluation dict down to the fields the repair LLM needs
    (validity flags, truncated error/issue/warning lists, compile class, and
    the structural summaries), dropping the large parsed/canonical documents
    which are sent separately as the candidate.
    """

    return {
        "json_parse": ev.get("json_parse"),
        "canonical_valid": ev.get("canonical_valid"),
        "validator_errors": ev.get("validator_errors", [])[:20],
        "source_obligation_issues": ev.get("source_obligation_issues", [])[:20],
        "compile_class": ev.get("compile_class"),
        "ops": ev.get("ops", []),
        "subjects": ev.get("subjects", []),
        "logic_shape": ev.get("logic_shape", {}),
        "has_temporal": ev.get("has_temporal"),
        "canonical_warnings": ev.get("canonical_warnings", [])[:20],
    }


# ---------------------------------------------------------------------------
# 4. LLM prompts and API call
# ---------------------------------------------------------------------------


def _join_values(values: Any) -> str:
    """Render a set/list of enum values as a sorted, comma-separated string
    for insertion into the schema card (deterministic prompt text)."""
    return ", ".join(sorted(str(v) for v in values))


def build_tecl_schema_card() -> str:
    """Build the compact TECL schema card inserted into LLM prompts.

    The card's enumerations are generated from the runtime's schema constants
    (SUBJECTS, STATE_BY_SUBJECT, OPS, CORE_REQS, COMPARATORS, SOURCE_MODALITY,
    RELATED_ROLES, TEMPORAL_REL), so those cannot drift apart from what the
    validator enforces; the temporal rules, the worked examples and the prose
    policies alongside them are hand-written. It spells out the
    root/Criterion/Clause structure, the logic-tree node forms, per-operator
    required fields with worked examples, qualifier and temporal constraints,
    and the semantic policies (polarity recovery from text scope, negation vs.
    exclusion, evidence handling, when non_computable is and is not allowed).
    Both the generation and repair system prompts embed this card verbatim. It
    is not the full qualifier surface of the specification: fields the
    validator does not check, such as polarity_of_finding and
    window_direction, do not appear on it.
    """

    state_lines = []
    for subject in sorted(base.STATE_BY_SUBJECT):
        state_lines.append(f"- {subject}: {_join_values(base.STATE_BY_SUBJECT[subject])}")
    operator_lines = []
    for op in sorted(base.OPS):
        reqs = base.CORE_REQS.get(op, [])
        required = ", ".join(reqs) if reqs else "no extra required fields"
        operator_lines.append(f"- {op}: required fields = {required}")

    return f"""TECL SCHEMA CARD

Root:
- Output must be a non-empty JSON array.
- Each array item is a Criterion object with exactly these fields:
  polarity, logic_tree, clauses.
- polarity must be "inclusion" or "exclusion".
- Recover polarity from explicit eligibility scope in the input text, such as
  "Inclusion Criteria:", "Exclusion Criteria:", "Inclusion criterion:", or
  "Exclusion criterion:".
- If the input text contains both inclusion and exclusion sections, output one
  TECL Criterion per recovered criterion, each with its own polarity.
- clauses must be a non-empty array.

Clause:
- Each Clause has these allowed fields only:
  id, subject, state, concept, operator, qualifier, coreference_group.
- id is a non-empty string unique inside the Criterion, commonly c1, c2, c3.
- subject must be one of:
  {_join_values(base.SUBJECTS)}
- concept is an open human-readable string when the operator needs a clinical concept.
- state is optional and must only be used when it is listed for that subject.
- Do not use free-form subject words such as patient, participant, individual, subject.
- Do not use pseudo states such as has, present, current, prior, measured, diagnosed, male, female, willing.

Allowed state values by subject:
{chr(10).join(state_lines)}

LogicTree:
- A clause reference is the clause id string, e.g. "c1".
- AND node: {{"AND":["c1","c2"]}}
- OR node: {{"OR":["c1","c2"]}}
- NOT node: {{"NOT":"c1"}}. NOT takes one child, not a list.
- N-of-M nodes:
  {{"AT_LEAST_N_OF":{{"n":2,"of":["c1","c2","c3"]}}}}
  {{"AT_MOST_N_OF":{{"n":2,"of":["c1","c2","c3"]}}}}
  {{"EXACTLY_N_OF":{{"n":2,"of":["c1","c2","c3"]}}}}
- Every clause id must appear in logic_tree, and every logic_tree reference must point to an existing clause.

Operator:
- operator is an object with field op.
- Allowed op values and required fields:
{chr(10).join(operator_lines)}
- compare uses:
  {{"op":"compare","lhs":{{"attr":"Person.age"}},"comparator":">=","rhs":{{"number":18,"unit":"a"}}}}
- Comparator must be one of: {_join_values(base.COMPARATORS)}
- Quantity uses {{"number": value, "unit": UCUM_unit}}. Use unit "1" for unitless values.
- Range uses {{"low": value, "high": value}}; count ranges use integer low/high.
- in_value_set uses {{"op":"in_value_set","attribute":"Person.sex","value_set":{{"values":["male"]}}}}
- score_threshold uses scale, comparator, threshold. A threshold range should use comparator "between" and threshold {{"low":0,"high":2}}.
- qualitative_classification uses classification, e.g. NYHA class III.
- composite_index uses formula, comparator, threshold for named composite scores.
- non_computable uses kind and rationale. Use it only for judgment, willingness, ability, investigator assessment, or underspecified criteria.

Qualifier:
- qualifier is optional.
- source_modality, if present, must be one of:
  {_join_values(base.SOURCE_MODALITY)}
- related_person, if present, must be one object with role. Allowed roles:
  {_join_values(base.RELATED_ROLES)}
- Use related_person for spouse, partner, parent, guardian, donor, caregiver, family member, representative, study partner, or household contact.
- temporal, if present, must be a TemporalExpression.

TemporalExpression:
- relation must be one of:
  {_join_values(base.TEMPORAL_REL)}
- within requires relative_to and window.
- before, after, meets require relative_to.
- at requires relative_to.
- between_dates requires between_low or between_high.
- overlaps, contains, equals require relative_to.
- Common time anchors may be strings such as screening, baseline, first_dose, last_dose, study_period, informed_consent.

Semantic policies:
- Section polarity is not sentence negation. Recover polarity from the text heading/prefix; encode sentence negation with NOT.
- Do not infer exclusion merely from words such as no, without, absent, denies, or free of.
- If a text block contains both inclusion and exclusion headings, do not collapse them into one Criterion.
- "or", "either", "any of" becomes OR unless it is only a concept/value list.
- "at least N of" becomes AT_LEAST_N_OF.
- if, for, unless, except, applicable-to become explicit Boolean logic, often OR(NOT condition, requirement).
- unless/except exception wording should usually contain an OR node that preserves the exception branch.
- Sex-specific applicability such as "For males" means OR(NOT male_clause, requirement) unless the text says only males are eligible.
- CT, MRI, radiographic, biopsy, histology, cytology, documented report evidence should use UnstructuredEvidence with source_modality.
- Confirmed, documented, supported, or ruled-out evidence conclusions should use evidence_supports. Use mentions only for bare textual mention requirements.
- ECOG, NYHA, CTCAE, MELD, Child-Pugh, Karnofsky should preserve score/classification/composite semantics.
- Stable, continuous, no interruption, consecutive, trend, returned to baseline should use the corresponding sequence or stability operator.
- Continuous time spans such as "in use for at least 6 consecutive months" should use continuous_for or duration_at_least. Use n_consecutive_values for repeated measurements/cycles/values, not for months as a duration.
- Keep computable numeric, lab, symptom, test, and time predicates computable. Do not replace them with non_computable.
- If a criterion contains both computable and judgmental parts, encode the computable parts normally and only the judgmental part as non_computable.
"""


TECL_SCHEMA_CARD = build_tecl_schema_card()


# System prompt for stage 1 (source-constrained generation). The user message
# sent alongside it is a JSON object with eligibility_text and the extracted
# source_obligations.
GENERATION_SYSTEM_PROMPT = (
    """You convert clinical-trial eligibility criteria into TECL JSON.

Return JSON only. TECL is the final target language; do not invent another schema.

Use the schema card below as the complete output contract.
"""
    + "\n\n"
    + TECL_SCHEMA_CARD
    + """

Generation instructions:
- Build the smallest TECL document that preserves the source eligibility text.
- Recover inclusion/exclusion polarity from headings or prefixes inside the text.
- Use one Criterion for one criterion-level statement. If the input contains multiple bullets or both inclusion and exclusion sections, output multiple Criterion objects.
- Prefer canonical TECL. If a minor surface alias is unavoidable, keep it close to the schema so deterministic canonicalization can normalize it.
- Do not return explanations, markdown, or comments.
"""
)


# System prompt for stage 2 (validator/source-guided repair). The user message
# carries the original text, the current candidate, compact validator
# feedback, the source obligations and their outstanding issues, and the
# templated repair hints. The instructions insist on minimal, meaning-
# preserving edits rather than regeneration from scratch.
REPAIR_SYSTEM_PROMPT = (
    """You repair a TECL candidate.

Return JSON only. Keep the original clinical meaning and change the minimum necessary fields.
You are given original eligibility text, current candidate, validator feedback,
source obligations, source obligation issues, and repair hints.

Use the schema card below as the complete output contract.
"""
    + "\n\n"
    + TECL_SCHEMA_CARD
    + """

Repair instructions:
- Produce legal TECL JSON, not a draft language.
- Fix every validator error.
- Resolve every source obligation issue.
- Recover each Criterion polarity from the text heading or prefix; do not treat sentence negation as section polarity.
- Preserve computable predicates. Do not use non_computable unless the source truly requires judgment or missing external information.
- Keep clause ids and logic_tree consistent.
- Do not return explanations, markdown, or comments.
"""
)


class _HTTPChatCompletions:
    """Tiny async OpenAI-compatible chat client used when openai is unavailable.

    Implements just enough of the ``chat.completions.create`` interface for
    this file, over urllib in a worker thread. Responses are wrapped in
    SimpleNamespace objects mirroring the openai SDK attribute shape
    (choices[0].message.content, finish_reason, usage)."""

    def __init__(self, api_key: str, api_base: str, timeout_s: int) -> None:
        self.api_key = api_key
        self.api_base = api_base.rstrip("/")
        self.timeout_s = timeout_s

    async def create(self, **kwargs: Any) -> Any:
        return await asyncio.to_thread(self._create_sync, kwargs)

    def _create_sync(self, kwargs: dict[str, Any]) -> Any:
        extra_body = kwargs.pop("extra_body", None) or {}
        body = dict(kwargs)
        body.update(extra_body)
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"{self.api_base}/chat/completions",
            data=data,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc
        choice = (payload.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        return types.SimpleNamespace(
            choices=[
                types.SimpleNamespace(
                    message=types.SimpleNamespace(content=message.get("content", "")),
                    finish_reason=choice.get("finish_reason"),
                )
            ],
            usage=payload.get("usage"),
        )


class _HTTPAsyncOpenAICompat:
    """Subset of AsyncOpenAI needed by this file.

    Exposes ``client.chat.completions.create`` (via _HTTPChatCompletions) and
    an async ``close``. Used as a drop-in fallback on minimal runtimes where
    the openai package is not installed."""

    def __init__(self, api_key: str, base_url: str, timeout: int, max_retries: int = 0) -> None:
        self.chat = types.SimpleNamespace(completions=_HTTPChatCompletions(api_key, base_url, timeout))

    async def close(self) -> None:
        return None


def make_client(api_key: str, api_base: str, timeout_s: int) -> AsyncOpenAI:
    """Create the OpenAI-compatible async client used by all requests.

    Prefers the real openai SDK when installed; otherwise returns the built-in
    urllib-based fallback with the same call surface. Retries are handled by
    request_chat, so SDK-level retries are disabled (max_retries=0).
    """

    if AsyncOpenAI is None:
        return _HTTPAsyncOpenAICompat(api_key=api_key, base_url=api_base, timeout=timeout_s, max_retries=0)
    return AsyncOpenAI(api_key=api_key, base_url=api_base, timeout=timeout_s, max_retries=0)


def _usage_to_dict(usage: Any) -> Any:
    """Convert an SDK usage object to a plain dict (JSON-serializable for the
    run record); passes through None and already-plain values."""
    if usage is None:
        return None
    if hasattr(usage, "model_dump"):
        return usage.model_dump()
    if hasattr(usage, "dict"):
        return usage.dict()
    return usage


async def request_chat(
    client: AsyncOpenAI,
    model: str,
    system_prompt: str,
    user_obj: dict[str, Any],
    temperature: float = 0,
    max_tokens: int = 3200,
    retries: int = 2,
) -> dict[str, Any]:
    """Call an OpenAI-compatible chat completion endpoint asynchronously.

    Sends ``system_prompt`` plus the JSON-serialized ``user_obj`` as one
    system/user message pair (temperature 0 by default, for reproducibility).
    Retries up to ``retries`` extra times, backing off longer for
    connection-level failures than for HTTP errors. For deepseek models an
    extra_body flag disables provider-side "thinking" output.

    Returns a dict that always records the outcome: on success ``ok_http``
    is True with content, finish_reason, usage, latency, and the attempt
    index; after exhausting retries it is the last failure record
    (``ok_http`` False, status, truncated error text). It never raises for
    transport errors, so batch runs degrade gracefully.
    """

    last: dict[str, Any] | None = None
    for attempt in range(retries + 1):
        start = asyncio.get_running_loop().time()
        try:
            request_kwargs = {
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": json.dumps(user_obj, ensure_ascii=False)},
                ],
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            if "deepseek" in model.lower():
                request_kwargs["extra_body"] = {"thinking": {"type": "disabled"}}

            response = await client.chat.completions.create(**request_kwargs)
            message = response.choices[0].message
            return {
                "ok_http": True,
                "status": 200,
                "latency_s": round(asyncio.get_running_loop().time() - start, 2),
                "content": message.content or "",
                "finish_reason": getattr(response.choices[0], "finish_reason", None),
                "usage": _usage_to_dict(getattr(response, "usage", None)),
                "attempt": attempt,
            }
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            body = getattr(exc, "body", None)
            detail = body if body else str(exc)
            last = {
                "ok_http": False,
                "status": status,
                "error": f"{type(exc).__name__}: {detail}"[:1500],
                "attempt": attempt,
            }
            if attempt < retries:
                detail_text = f"{type(exc).__name__}: {detail}"
                if status is None or "Connection refused" in detail_text or "URLError" in detail_text:
                    await asyncio.sleep(min(90, 12 * (attempt + 1)))
                else:
                    await asyncio.sleep(2 + attempt * 3)

    assert last is not None
    return last


async def convert_one_text(
    *,
    text: str,
    model: str,
    client: AsyncOpenAI,
    max_repairs: int = 2,
    retries: int = 2,
) -> dict[str, Any]:
    """Convert one eligibility text to TECL.

    This function is the per-sample main flow and makes the two-stage method
    explicit:

    1. Generation stage:
       The LLM is constrained with the eligibility text (which carries its
       inclusion/exclusion scope) plus the extracted source obligations, and
       asked to generate the target TECL directly. The response is
       immediately parsed, canonicalized, and validated.

    2. Repair stage:
       If the first-stage result is invalid, or it visibly misses source
       obligations, the candidate TECL together with the validator feedback,
       the source obligation issues, and the templated repair hints is sent
       back to the LLM for a localized repair. After every repair round the
       deterministic canonicalization and validation run again. At most
       ``max_repairs`` rounds are attempted; the loop stops early as soon as
       the candidate is valid and obligation-clean.

    Inputs: the eligibility ``text``, the ``model`` name, an
    OpenAI-compatible async ``client``, and the repair/retry budgets.
    Output: a record dict. ``final_tecl`` is the candidate from the last attempt, which
    is not necessarily the best one: a repair round returning unparseable
    output replaces a valid earlier candidate;
    ``attempts`` preserves the full generation and repair history for error
    analysis and auditing; ``success`` is True only when the
    final candidate is valid TECL with no outstanding source obligation
    issues.

    Conservative-behavior guarantee: this function never invents clinical
    facts. Content the model leaves ambiguous is surfaced through validator
    errors and obligation issues for the repair step (or a human reviewer via
    non_computable), not silently filled in.
    """

    input_text = text.strip()
    obligations = extract_source_obligations(input_text)
    generation_user = {
        "eligibility_text": input_text,
        "source_obligations": obligations,
    }

    record: dict[str, Any] = {
        "text": input_text,
        "input_diagnostics": {
            "detected_text_scope": eligibility_text_scope(input_text),
        },
        "model": model,
        "source_obligations": obligations,
        "attempts": [],
    }

    # Stage 1: generate TECL directly from the original criterion.
    response = await request_chat(
        client,
        model,
        GENERATION_SYSTEM_PROMPT,
        generation_user,
        retries=retries,
    )
    if not response.get("ok_http"):
        record["error"] = response
        record["success"] = False
        return record

    current_ev = evaluate_tecl(response["content"], source_text=input_text)
    current_candidate = current_ev.get("canonical") or current_ev.get("parsed") or response["content"]
    record["attempts"].append({"stage": "generation", "response": response, "eval": current_ev})

    # Stage 2: repair only when validator/source checks say the candidate is not ready.
    for step in range(max_repairs):
        if current_ev.get("canonical_valid") and not current_ev.get("source_obligation_issues"):
            break

        repair_user = {
            "eligibility_text": input_text,
            "candidate_tecl": current_candidate,
            "validator_feedback": compact_feedback(current_ev),
            "source_obligations": obligations,
            "source_obligation_issues": current_ev.get("source_obligation_issues", []),
            "repair_hints": repair_hints(current_ev),
            "attempt": step + 1,
            "max_attempts": max_repairs,
        }
        repair = await request_chat(
            client,
            model,
            REPAIR_SYSTEM_PROMPT,
            repair_user,
            retries=retries,
        )
        attempt: dict[str, Any] = {"stage": f"repair_{step + 1}", "response": repair, "repair_user": repair_user}
        if not repair.get("ok_http"):
            attempt["error"] = repair
            record["attempts"].append(attempt)
            break

        current_ev = evaluate_tecl(repair["content"], source_text=input_text)
        current_candidate = current_ev.get("canonical") or current_ev.get("parsed") or repair["content"]
        attempt["eval"] = current_ev
        record["attempts"].append(attempt)

    record["final_eval"] = current_ev
    record["final_tecl"] = current_candidate
    record["success"] = bool(current_ev.get("canonical_valid") and not current_ev.get("source_obligation_issues"))
    return record


# ---------------------------------------------------------------------------
# 5. Offline self-test and CLI
# ---------------------------------------------------------------------------


def run_offline_self_test() -> dict[str, Any]:
    """Small deterministic tests for the method-layer canonicalizer/evaluator.

    Runs entirely offline (no LLM, no network): a battery of hand-written
    candidate documents exercising the sugar rewrites (comparator/polarity
    aliases, related_person and source_modality normalization, logic-tree
    sugar, embedded logic leaves, sex clauses, count-range bounds, temporal
    string aliases, ...) that must all canonicalize into valid TECL, plus
    targeted checks of the guard rails: source-obligation detection (missing
    temporal / missing temporal quantity), the unjustified-non_computable
    guard, polarity must-not-be-filled and polarity-recovery-from-text-scope
    behavior, mixed-scope coverage, legacy section-prefix folding, and two
    obligation-extractor boundary cases (MRI contraindication wording is not
    evidence; "apparent" does not trigger related_person).

    Returns a summary dict whose ``passed`` key is True only when every case
    and every check succeeded; ``failures`` lists the details otherwise.
    The CLI exposes this via ``--offline-self-test`` and exits nonzero on
    failure.
    """

    cases = [
        {
            "name": "compare_missing_op_and_polarity_alias",
            "doc": {
                "polarity": "include",
                "logic_tree": {"ref": "c1"},
                "clauses": [
                    {
                        "id": "c1",
                        "subject": "Person",
                        "operator": {"lhs": {"attr": "Person.age"}, "comparator": "gte", "rhs": 18},
                    }
                ],
            },
        },
        {
            "name": "related_person_singleton_list_and_role_alias",
            "doc": [
                {
                    "polarity": "exclusion",
                    "logic_tree": "c1",
                    "clauses": [
                        {
                            "id": "c1",
                            "subject": "Condition",
                            "state": "active",
                            "concept": "pregnancy",
                            "operator": "exists",
                            "qualifier": {"related_person": [{"relationship": "spouse or partner"}]},
                        }
                    ],
                }
            ],
        },
        {
            "name": "source_modality_alias",
            "doc": [
                {
                    "polarity": "inclusion",
                    "logic_tree": "c1",
                    "clauses": [
                        {
                            "id": "c1",
                            "subject": "UnstructuredEvidence",
                            "concept": "emphysema",
                            "operator": "evidence_supports",
                            "qualifier": {"source_modality": "CT scan"},
                        }
                    ],
                }
            ],
        },
        {
            "name": "subject_and_modality_object_aliases",
            "doc": [
                {
                    "polarity": "inclusion",
                    "logic_tree": "c1",
                    "clauses": [
                        {
                            "id": "c1",
                            "subject": {"type": "UnstructuredEvidence"},
                            "concept": "emphysema",
                            "operator": {"op": {"name": "evidence_supports"}},
                            "qualifier": {"source_modality": {"text": "CT scan"}},
                        }
                    ],
                }
            ],
        },
        {
            "name": "at_least_n_logic_sugar",
            "doc": [
                {
                    "polarity": "inclusion",
                    "logic_tree": {"operator": "at_least_n_of", "n": 2, "children": [{"ref": "c1"}, {"ref": "c2"}, {"ref": "c3"}]},
                    "clauses": [
                        {"id": "c1", "subject": "Condition", "state": "active", "concept": "hypertension", "operator": "exists"},
                        {"id": "c2", "subject": "Condition", "state": "active", "concept": "diabetes", "operator": "exists"},
                        {"id": "c3", "subject": "Condition", "state": "active", "concept": "hyperlipidemia", "operator": "exists"},
                    ],
                }
            ],
        },
        {
            "name": "present_concept_missing_operator",
            "doc": [
                {
                    "polarity": "inclusion",
                    "logic_tree": {"AT_LEAST_N_OF": {"n": 2, "of": ["c1", "c2"]}},
                    "clauses": [
                        {"id": "c1", "subject": "individual", "state": "present", "concept": "fever"},
                        {"id": "c2", "subject": "individual", "state": "present", "concept": "cough"},
                    ],
                }
            ],
        },
        {
            "name": "embedded_logic_leaves_to_clauses",
            "doc": [
                {
                    "polarity": "inclusion",
                    "logic_tree": {
                        "AT_LEAST_N_OF": {
                            "n": 2,
                            "of": [
                                {"non_computable": "Fever present"},
                                {"non_computable": "Cough present"},
                                {"non_computable": "Dyspnea present"},
                            ],
                        }
                    },
                }
            ],
        },
        {
            "name": "person_sex_exists_to_value_set",
            "doc": [
                {
                    "polarity": "inclusion",
                    "logic_tree": "c1",
                    "clauses": [{"id": "c1", "subject": "Person", "concept": "male", "operator": "exists"}],
                }
            ],
        },
        {
            "name": "absence_operator_and_incomplete_positive_compare",
            "doc": [
                {
                    "polarity": "inclusion",
                    "logic_tree": {"AND": ["c1", "c2"]},
                    "clauses": [
                        {
                            "id": "c1",
                            "subject": "Person",
                            "concept": "pregnancy",
                            "operator": {"op": "absent"},
                            "qualifier": {"related_person": "spouse"},
                        },
                        {
                            "id": "c2",
                            "subject": "Observation",
                            "state": "recorded",
                            "concept": "SARS-CoV-2 PCR test",
                            "operator": {"op": "compare", "code": "eq", "rhs": "positive"},
                        },
                    ],
                }
            ],
        },
        {
            "name": "not_singleton_list_logic",
            "doc": [
                {
                    "polarity": "inclusion",
                    "logic_tree": {"OR": [{"NOT": ["c1"]}, "c2"]},
                    "clauses": [
                        {"id": "c1", "subject": "Person", "concept": "male", "operator": "exists"},
                        {"id": "c2", "subject": "Person", "concept": "female", "operator": "exists"},
                    ],
                }
            ],
        },
        {
            "name": "atom_logic_and_temporal_reference_alias",
            "doc": [
                {
                    "polarity": "inclusion",
                    "logic_tree": {"ATOM": {"ref": "c1"}},
                    "clauses": [
                        {
                            "id": "c1",
                            "subject": "Measurement",
                            "state": "has_value",
                            "concept": "ECOG performance status",
                            "operator": {"op": "score_threshold", "scale": "ECOG", "threshold": [0, 2]},
                            "qualifier": {"temporal": {"relation": "at", "reference": "screening"}},
                        }
                    ],
                }
            ],
        },
        {
            "name": "logic_call_string_and_lab_value_state",
            "doc": [
                {
                    "polarity": "inclusion",
                    "logic_tree": "AND(c1,c2)",
                    "clauses": [
                        {
                            "id": "c1",
                            "subject": "Measurement",
                            "concept": "ECOG performance status",
                            "operator": {"op": "score_threshold", "scale": "ECOG", "comparator": ">=", "threshold": 0},
                        },
                        {
                            "id": "c2",
                            "subject": "LabResult",
                            "state": "positive",
                            "concept": "SARS-CoV-2 PCR test",
                            "operator": "exists",
                        },
                    ],
                }
            ],
        },
        {
            "name": "measurement_score_state_and_threshold_list",
            "doc": {
                "polarity": "inclusion",
                "logic_tree": "c1",
                "clauses": [
                    {
                        "id": "c1",
                        "subject": "Measurement",
                        "state": "has",
                        "concept": "ECOG performance status",
                        "operator": {"op": "score_threshold", "scale": "ECOG", "threshold": [0, 2], "comparator": "<="},
                    }
                ],
            },
        },
        {
            "name": "count_quantity_bounds_to_integer",
            "doc": [
                {
                    "polarity": "inclusion",
                    "logic_tree": "c1",
                    "clauses": [
                        {
                            "id": "c1",
                            "subject": "History",
                            "concept": "prior chemotherapy regimens",
                            "operator": {
                                "op": "count",
                                "range": {
                                    "low": {"number": 1, "unit": "1"},
                                    "high": {"number": 2.0, "unit": "1"},
                                },
                            },
                        }
                    ],
                }
            ],
        },
        {
            "name": "temporal_string_alias",
            "doc": [
                {
                    "polarity": "inclusion",
                    "logic_tree": "c1",
                    "clauses": [
                        {
                            "id": "c1",
                            "subject": "Measurement",
                            "concept": "ECOG performance status",
                            "operator": {"op": "score_threshold", "scale": "ECOG", "comparator": "<=", "threshold": 2},
                            "temporal": "within 14 days before first dose",
                        }
                    ],
                }
            ],
        },
    ]

    results: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for case in cases:
        ev = evaluate_tecl(case["doc"], source_text="")
        item = {
            "name": case["name"],
            "valid": ev["canonical_valid"],
            "errors": ev.get("validator_errors", []),
            "warnings": ev.get("canonical_warnings", []),
        }
        results.append(item)
        if not ev["canonical_valid"]:
            failures.append(item)

    # Separately exercise the source-obligation mechanism: when a candidate is
    # structurally valid but drops the temporal constraint present in the
    # source text, the issue list must call it out.
    source_text = "ECOG performance status 0-2 within 14 days before first dose."
    no_temporal_doc = [
        {
            "polarity": "inclusion",
            "logic_tree": "c1",
            "clauses": [
                {
                    "id": "c1",
                    "subject": "Measurement",
                    "concept": "ECOG performance status",
                    "operator": {"op": "score_threshold", "scale": "ECOG", "comparator": "<=", "threshold": 2},
                }
            ],
        }
    ]
    ev = evaluate_tecl(no_temporal_doc, source_text=source_text)
    obligation_ok = "missing_temporal" in ev.get("source_obligation_issues", [])
    if not obligation_ok:
        failures.append({"name": "source_obligation_missing_temporal", "valid": False, "errors": ev.get("source_obligation_issues", [])})

    unjustified_review_doc = [
        {
            "polarity": "inclusion",
            "logic_tree": "c1",
            "clauses": [
                {
                    "id": "c1",
                    "subject": "Observation",
                    "concept": "fever",
                    "operator": {"op": "non_computable", "kind": "underspecified", "rationale": "not structured"},
                }
            ],
        }
    ]
    ev = evaluate_tecl(unjustified_review_doc, source_text="Fever must be present.")
    review_guard_ok = "unjustified_review_operator" in ev.get("source_obligation_issues", [])
    if not review_guard_ok:
        failures.append({"name": "source_obligation_unjustified_review", "valid": False, "errors": ev.get("source_obligation_issues", [])})

    missing_polarity_doc = [{"logic_tree": "c1", "clauses": [{"id": "c1", "subject": "Person", "concept": "male", "operator": "exists"}]}]
    ev = evaluate_tecl(missing_polarity_doc, source_text="Inclusion criterion:\nMale participants.")
    polarity_ok = (not ev.get("canonical_valid")) and any("polarity" in err for err in ev.get("validator_errors", []))
    if not polarity_ok:
        failures.append({"name": "missing_polarity_must_not_be_filled", "valid": False, "errors": ev.get("validator_errors", [])})

    wrong_polarity_doc = [
        {
            "polarity": "inclusion",
            "logic_tree": "c1",
            "clauses": [
                {"id": "c1", "subject": "Observation", "concept": "active infection", "operator": {"op": "exists"}}
            ],
        }
    ]
    ev = evaluate_tecl(wrong_polarity_doc, source_text="Exclusion criterion:\nActive infection.")
    polarity_recovery_ok = "polarity_mismatch_exclusion_text" in ev.get("source_obligation_issues", [])
    if not polarity_recovery_ok:
        failures.append({"name": "polarity_mismatch_from_text_scope", "valid": False, "errors": ev.get("source_obligation_issues", [])})

    mixed_scope_doc = [
        {
            "polarity": "inclusion",
            "logic_tree": "c1",
            "clauses": [{"id": "c1", "subject": "Person", "concept": "sex", "operator": "exists"}],
        }
    ]
    mixed_text = "Inclusion Criteria:\nAge >= 18 years.\nExclusion Criteria:\nPregnancy."
    ev = evaluate_tecl(mixed_scope_doc, source_text=mixed_text)
    mixed_polarity_ok = "missing_mixed_polarity_coverage" in ev.get("source_obligation_issues", [])
    if not mixed_polarity_ok:
        failures.append({"name": "mixed_scope_requires_both_polarities", "valid": False, "errors": ev.get("source_obligation_issues", [])})

    prefixed = normalize_eligibility_input_text("ECOG performance status 0-2.", "inclusion")
    prefix_ok = prefixed.startswith("Inclusion criterion:")
    if not prefix_ok:
        failures.append({"name": "legacy_section_prefix_into_text", "valid": False, "errors": [prefixed]})

    missing_temporal_quantity_doc = [
        {
            "polarity": "inclusion",
            "logic_tree": {"OR": [{"NOT": "c1"}, "c2"]},
            "clauses": [
                {"id": "c1", "subject": "Drug", "concept": "systemic therapy", "operator": {"op": "exists"}},
                {
                    "id": "c2",
                    "subject": "Drug",
                    "concept": "adjuvant chemotherapy",
                    "operator": {"op": "exists"},
                    "qualifier": {"temporal": {"relation": "before", "relative_to": "enrollment"}},
                },
            ],
        }
    ]
    ev = evaluate_tecl(
        missing_temporal_quantity_doc,
        source_text="Inclusion criterion: No prior systemic therapy, except adjuvant chemotherapy completed more than 6 months before enrollment.",
    )
    temporal_quantity_ok = "missing_temporal_quantity" in ev.get("source_obligation_issues", [])
    if not temporal_quantity_ok:
        failures.append({"name": "missing_temporal_quantity_check", "valid": False, "errors": ev.get("source_obligation_issues", [])})

    mri_contra_obs = extract_source_obligations(
        "Exclusion criterion: standard contraindications for MR imaging such as non-MRI compatible implanted devices."
    )
    mri_contra_ok = "evidence" not in {ob["kind"] for ob in mri_contra_obs}
    if not mri_contra_ok:
        failures.append({"name": "mri_contraindication_not_evidence_source", "valid": False, "errors": mri_contra_obs})

    apparent_obs = extract_source_obligations("Exclusion criterion: more than one clinically apparent stroke.")
    related_boundary_ok = "related_person" not in {ob["kind"] for ob in apparent_obs}
    if not related_boundary_ok:
        failures.append({"name": "related_person_word_boundary", "valid": False, "errors": apparent_obs})

    return {
        "passed": not failures,
        "cases": results,
        "failures": failures,
        "source_obligation_check": obligation_ok,
        "review_guard_check": review_guard_ok,
        "missing_polarity_check": polarity_ok,
        "polarity_recovery_check": polarity_recovery_ok,
        "mixed_polarity_check": mixed_polarity_ok,
        "legacy_section_prefix_check": prefix_ok,
        "missing_temporal_quantity_check": temporal_quantity_ok,
        "mri_contraindication_not_evidence_check": mri_contra_ok,
        "related_person_word_boundary_check": related_boundary_ok,
    }


def _sample_by_id() -> dict[str, dict[str, Any]]:
    """Index the runtime's built-in sample bank by sample id (for --sample-ids)."""
    return {sample["id"]: sample for sample in base.SAMPLES}


def load_samples_jsonl(path: str) -> list[dict[str, str]]:
    """Load external JSONL samples.

    Preferred input has id/text only, with inclusion/exclusion scope already in
    the text. For legacy files with polarity/section/source_section, the loader
    converts that metadata into a visible text prefix when needed.

    Each line must be a JSON object with a text field (text/eligibility_text/
    criterion_text accepted); ids default to the line number. Returns a list
    of {"id", "text"} work items. Raises ValueError on a line without usable
    text so bad inputs fail fast rather than mid-run.
    """

    samples: list[dict[str, str]] = []
    for line_no, line in enumerate(pathlib.Path(path).read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        item = json.loads(line)
        sid = str(item.get("id") or f"line_{line_no}")
        text = item.get("text") or item.get("eligibility_text") or item.get("criterion_text")
        source_section = item.get("source_section") or item.get("polarity") or item.get("section")
        if source_section not in {"inclusion", "exclusion"}:
            source_section = None
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"Bad sample at {path}:{line_no}; expected text/eligibility_text.")
        samples.append({"id": sid, "text": normalize_eligibility_input_text(text, source_section)})
    return samples


def summarize_record(record: dict[str, Any]) -> dict[str, Any]:
    """Reduce one conversion record to the one-line progress summary printed
    per completed sample (id, success flag, validity, outstanding source
    issues, compile class, detected text scope, and attempt count)."""
    final = record.get("final_eval", {})
    return {
        "id": record.get("id"),
        "success": record.get("success"),
        "valid": final.get("canonical_valid"),
        "source_issues": final.get("source_obligation_issues", []),
        "compile_class": final.get("compile_class"),
        "detected_text_scope": (record.get("input_diagnostics") or {}).get("detected_text_scope"),
        "attempts": len(record.get("attempts", [])),
    }


async def convert_many(
    *,
    work_items: list[dict[str, str]],
    model: str,
    api_key: str,
    api_base: str,
    max_repairs: int,
    retries: int,
    timeout_s: int,
    concurrency: int,
    output: str | None,
) -> list[dict[str, Any]]:
    """Convert many samples concurrently and append each completed result to JSONL.

    Runs convert_one_text over ``work_items`` with a shared client and a
    semaphore capping concurrency. Per-item exceptions are captured into
    failed records instead of aborting the batch. Results are written to
    ``output`` (JSONL, flushed per record so partial runs are usable) in
    completion order, with a one-line summary printed per record. Returns the
    list of full records.
    """

    client = make_client(api_key=api_key, api_base=api_base, timeout_s=timeout_s)
    semaphore = asyncio.Semaphore(max(1, concurrency))
    output_path = pathlib.Path(output) if output else None
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)

    async def run_item(item: dict[str, str]) -> dict[str, Any]:
        async with semaphore:
            try:
                record = await convert_one_text(
                    text=item["text"],
                    model=model,
                    client=client,
                    max_repairs=max_repairs,
                    retries=retries,
                )
            except Exception as exc:
                record = {
                    "text": item["text"],
                    "model": model,
                    "success": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "attempts": [],
                }
            record["id"] = item["id"]
            return record

    tasks = [asyncio.create_task(run_item(item)) for item in work_items]
    records: list[dict[str, Any]] = []

    out_f = output_path.open("w", encoding="utf-8") if output_path else None
    try:
        for completed in asyncio.as_completed(tasks):
            record = await completed
            records.append(record)
            if out_f:
                out_f.write(json.dumps(record, ensure_ascii=False) + "\n")
                out_f.flush()
            print(json.dumps(summarize_record(record), ensure_ascii=False), flush=True)
    finally:
        if out_f:
            out_f.close()
        await client.close()

    return records


def main() -> None:
    """CLI entry point.

    Modes (see the module docstring for full examples):
    - ``--offline-self-test``: run the deterministic local tests and exit
      (nonzero on failure); no API key or network needed.
    - Conversion: collect work items from ``--samples-jsonl``,
      ``--sample-ids`` (built-in sample bank), and/or ``--text``, then run
      them concurrently against an OpenAI-compatible endpoint configured via
      ``--api-base``/``--api-key``/``--model`` (or the OPENAI_* environment
      variables), optionally writing full records to ``--output`` as JSONL.
    """
    parser = argparse.ArgumentParser(description="Run the Text-to-TECL prompt-repair method.")
    parser.add_argument("--offline-self-test", action="store_true", help="Run deterministic local tests without calling any LLM API.")
    parser.add_argument("--text", help="One eligibility text to convert. The text itself should contain Inclusion/Exclusion heading or prefix.")
    parser.add_argument("--sample-ids", nargs="*", help="Use built-in sample ids.")
    parser.add_argument("--samples-jsonl", help="External JSONL with id/text. Legacy polarity/section fields are folded into the text prefix.")
    parser.add_argument("--model", default=os.environ.get("OPENAI_MODEL", "gpt-4.1-mini"))
    parser.add_argument("--api-base", default=DEFAULT_API_BASE, help="OpenAI-compatible API base, for example https://api.openai.com/v1.")
    parser.add_argument("--api-key", default=os.environ.get("OPENAI_API_KEY"), help="API key. Defaults to OPENAI_API_KEY.")
    parser.add_argument("--max-repairs", type=int, default=2)
    parser.add_argument("--retries", type=int, default=2, help="HTTP retries per generation/repair call.")
    parser.add_argument("--timeout-s", type=int, default=240, help="HTTP timeout in seconds per generation/repair call.")
    parser.add_argument("--concurrency", type=int, default=4, help="Maximum number of samples converted in parallel.")
    parser.add_argument("--output", help="Optional JSONL output path.")
    args = parser.parse_args()

    if args.offline_self_test:
        result = run_offline_self_test()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not result["passed"]:
            raise SystemExit(1)
        return

    work_items: list[dict[str, str]] = []
    if args.samples_jsonl:
        work_items.extend(load_samples_jsonl(args.samples_jsonl))
    if args.sample_ids:
        lookup = _sample_by_id()
        for sid in args.sample_ids:
            if sid not in lookup:
                raise SystemExit(f"Unknown sample id: {sid}")
            sample = lookup[sid]
            work_items.append(
                {
                    "id": sid,
                    "text": normalize_eligibility_input_text(sample["text"], sample.get("polarity")),
                }
            )
    if args.text:
        work_items.append(
            {
                "id": "input",
                "text": args.text.strip(),
            }
        )
    if not work_items:
        raise SystemExit("Use --offline-self-test, --text, --sample-ids, or --samples-jsonl.")
    if not args.api_key:
        raise SystemExit("Provide --api-key or set OPENAI_API_KEY.")

    asyncio.run(
        convert_many(
            work_items=work_items,
            model=args.model,
            api_key=args.api_key,
            api_base=args.api_base,
            max_repairs=args.max_repairs,
            retries=args.retries,
            timeout_s=args.timeout_s,
            concurrency=args.concurrency,
            output=args.output,
        )
    )


if __name__ == "__main__":
    main()
