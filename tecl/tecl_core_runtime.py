#!/usr/bin/env python3
"""TECL validator and canonicalizer runtime.

TECL (Trial Eligibility Criteria Language) is a JSON DSL for clinical-trial
eligibility criteria. A TECL document is a non-empty JSON array of Criterion
objects; each Criterion has a `polarity` ("inclusion"/"exclusion"), a
`logic_tree` (Boolean structure over clause ids), and a non-empty list of
`clauses` (each with an id, a subject drawn from a closed vocabulary, an
operator object, and optional state/concept/qualifier fields).

This module contains the TECL schema constants, deterministic canonicalizer,
validator, compile-class classifier, source sample bank, and small inspection
helpers used by the Text2TECL prompt-and-repair method. It deliberately contains
no provider-specific API call path; LLM inference is implemented in the
translation module (tecl/text2tecl.py).

Design note: normalization here is deterministic, and most of it is an
equivalence-preserving rewrite of common surface aliases (comparator spellings,
unit spellings, wrapper objects, logic-tree sugar). A documented minority is
not equivalence-preserving: completion defaults fill in a required field the
model omitted, and a few shape rewrites restructure a clause. Both groups are
tabulated in docs/Text2TECL_Method.md. No rewrite invents a clinical threshold,
a terminology code, or a time window; input whose canonical form is ambiguous
is left as-is so that the validator reports it and the repair step of the
pipeline can fix it explicitly.
"""

from __future__ import annotations

import copy
import json
import re
from collections import Counter
from typing import Any


# ---------------------------------------------------------------------------
# TECL schema constants
#
# These closed vocabularies define the TECL schema surface enforced by
# validate(). The *_ALIAS tables list surface spellings whose canonical form
# is unambiguous; canonicalize() rewrites them deterministically.
# ---------------------------------------------------------------------------

# Allowed values for Clause.subject: the kind of clinical entity a clause is
# about (patient demographics, a condition, a drug exposure, a lab result, a
# free-text evidence source, ...).
SUBJECTS = {
    "Person",
    "Condition",
    "Drug",
    "Device",
    "Procedure",
    "Measurement",
    "LabResult",
    "AllergyIntolerance",
    "VitalStatus",
    "CommunicationAbility",
    "Observation",
    "Visit",
    "History",
    "LifestyleFactor",
    "FamilyHistory",
    "AdministrativeStatus",
    "UnstructuredEvidence",
}

# Unambiguous surface-subject aliases (mostly FHIR-flavored names emitted by
# LLMs) rewritten to canonical subjects by canonicalize().
SUBJECT_ALIAS = {
    "Patient": "Person",
    "Demographics": "Person",
    "Medication": "Drug",
    "MedicationStatement": "Drug",
    "MedicationRequest": "Drug",
    "DiagnosticReport": "UnstructuredEvidence",
    "PathologyReport": "UnstructuredEvidence",
    "ImagingStudy": "UnstructuredEvidence",
}

# Allowed Clause.state values, per subject. `state` is optional; when present
# it must be one of the values listed for that clause's subject. Subjects not
# listed here (e.g. Person, History) accept no state at all.
STATE_BY_SUBJECT = {
    "Condition": {"active", "resolved", "suspected", "confirmed", "ruled_out", "historical"},
    "Drug": {"active", "administered", "prescribed", "dispensed", "discontinued", "planned"},
    "Device": {"implanted", "in_use", "used", "removed", "planned"},
    "Procedure": {"performed", "planned", "not_performed"},
    "Measurement": {"value_recorded", "ordered", "result_pending", "abnormal_flag"},
    "LabResult": {"value_recorded", "ordered", "result_pending", "abnormal_flag"},
    "AllergyIntolerance": {"confirmed", "suspected", "ruled_out", "historical"},
    "VitalStatus": {"alive", "deceased", "unknown"},
    "CommunicationAbility": {"recorded", "insufficient", "unknown"},
    "Observation": {"recorded", "ruled_out", "unknown"},
    "Visit": {"completed", "ongoing", "scheduled", "cancelled"},
}

# Allowed values for operator.op: the full closed set of TECL clause
# operators, spanning existence/counting, numeric comparison, deltas and
# ratios, durations and episodes, sequences and trends, cohort statistics,
# unstructured-evidence checks, clinical scores/classifications, and the
# non_computable escape hatch for criteria that require human judgment.
OPS = {
    "exists",
    "count",
    "compare",
    "between",
    "in_value_set",
    "delta_at_least",
    "delta_at_most",
    "percent_change_at_least",
    "percent_change_at_most",
    "ratio_at_least",
    "ratio_at_most",
    "duration_at_least",
    "duration_at_most",
    "continuous_for",
    "episode_count_at_least",
    "no_interruption_longer_than",
    "n_consecutive_values",
    "n_increasing_values",
    "n_decreasing_values",
    "trend",
    "returned_to_baseline",
    "stable_within",
    "change_at_least",
    "percentile_in_cohort",
    "compared_to_cohort",
    "top_n_in_cohort",
    "bottom_n_in_cohort",
    "mentions",
    "evidence_supports",
    "score_threshold",
    "composite_index",
    "qualitative_classification",
    "non_computable",
}

# Allowed comparator symbols. validate() enum-checks them for the compare
# operator only; a comparator on another operator is not checked, and the
# range spelling "between" that score_threshold uses is deliberately not a
# member of this set (specification 7.G). Also listed are the
# unambiguous alias spellings (words, Unicode symbols, doubled symbols) that
# normalize_comparator() rewrites to them.
COMPARATORS = {">=", "<=", "=", "!=", ">", "<"}
COMP_ALIAS = {
    "gte": ">=",
    "ge": ">=",
    "≥": ">=",
    "=>": ">=",
    "lte": "<=",
    "le": "<=",
    "≤": "<=",
    "=<": "<=",
    "eq": "=",
    "equals": "=",
    "==": "=",
    "ne": "!=",
    "neq": "!=",
    "≠": "!=",
    "gt": ">",
    "lt": "<",
}

# Per-subject state aliases: surface state words whose canonical state is
# unambiguous given the subject (e.g. Condition "present" -> "active",
# Procedure "done" -> "performed"). Applied by canonicalize().
STATE_ALIAS = {
    "Condition": {
        "present": "active",
        "current": "active",
        "diagnosed": "confirmed",
        "diagnosis": "confirmed",
        "past": "historical",
        "prior": "historical",
    },
    "LabResult": {
        "present": "value_recorded",
        "current": "value_recorded",
        "measured": "value_recorded",
        "completed": "value_recorded",
        "available": "value_recorded",
    },
    "Measurement": {
        "present": "value_recorded",
        "current": "value_recorded",
        "measured": "value_recorded",
        "recorded": "value_recorded",
    },
    "Observation": {
        "present": "recorded",
        "current": "recorded",
        "evaluated": "recorded",
        "documented": "recorded",
    },
    "Procedure": {
        "completed": "performed",
        "done": "performed",
        "past": "performed",
        "administered": "performed",
        "future": "planned",
        "scheduled": "planned",
        "expected": "planned",
    },
    "Drug": {
        "current": "active",
        "past": "administered",
        "received": "administered",
        "scheduled": "planned",
        "expected": "planned",
        "stable": "active",
    },
}

# Allowed TemporalExpression.relation values. within/before/after/at anchor an
# event to a reference point; between_dates uses absolute bounds; meets,
# overlaps, contains, equals are Allen-style interval relations.
TEMPORAL_REL = {
    "within",
    "before",
    "after",
    "at",
    "between_dates",
    "meets",
    "overlaps",
    "contains",
    "equals",
}

# Allowed qualifier.source_modality values: where the evidence for a clause
# comes from. "other" requires a source_modality_detail explanation.
SOURCE_MODALITY = {
    "clinical_note",
    "laboratory",
    "imaging",
    "pathology",
    "genetic_test",
    "ecg",
    "procedure_report",
    "patient_report",
    "device_record",
    "registry",
    "other",
}

# Allowed qualifier.related_person.role values, used when a clause is about a
# person other than the patient (donor, partner, family member, ...). "other"
# requires a role_detail explanation.
RELATED_ROLES = {
    "donor",
    "caregiver",
    "parent",
    "guardian",
    "spouse",
    "sexual_partner",
    "family_member",
    "legally_authorized_representative",
    "study_partner",
    "household_contact",
    "other",
}

# Required operator fields, per op. validate() reports a missing_<op>.<field>
# error for each listed field that is absent or empty. Operators not listed
# here -- exists and mentions -- either need no extra fields or are checked by
# dedicated logic in validate().
CORE_REQS = {
    "compare": ["lhs", "comparator", "rhs"],
    "between": ["lhs", "range"],
    "in_value_set": ["attribute", "value_set"],
    "count": ["range"],
    "delta_at_least": ["attribute", "delta", "window"],
    "delta_at_most": ["attribute", "delta", "window"],
    "percent_change_at_least": ["attribute", "p", "window"],
    "percent_change_at_most": ["attribute", "p", "window"],
    "ratio_at_least": ["numerator_attr", "denominator_attr", "ratio"],
    "ratio_at_most": ["numerator_attr", "denominator_attr", "ratio"],
    "duration_at_least": ["duration"],
    "duration_at_most": ["duration"],
    "continuous_for": ["duration"],
    "episode_count_at_least": ["event", "n", "episode_gap"],
    "no_interruption_longer_than": ["event", "max_gap"],
    "n_consecutive_values": ["attribute", "n", "predicate"],
    "n_increasing_values": ["attribute", "n"],
    "n_decreasing_values": ["attribute", "n"],
    "trend": ["attribute", "direction", "n_points"],
    "returned_to_baseline": ["attribute", "threshold", "baseline_window"],
    "stable_within": ["attribute", "window"],
    "change_at_least": ["attribute", "direction", "magnitude", "window", "worse_direction"],
    "percentile_in_cohort": ["attribute", "p", "cohort"],
    "compared_to_cohort": ["attribute", "stat", "cohort", "comparator", "magnitude"],
    "top_n_in_cohort": ["attribute", "n", "cohort"],
    "bottom_n_in_cohort": ["attribute", "n", "cohort"],
    "evidence_supports": [],
    "score_threshold": ["scale", "threshold", "comparator"],
    "composite_index": ["formula", "comparator", "threshold"],
    "qualitative_classification": ["classification"],
    "non_computable": ["kind", "rationale"],
}

# ---------------------------------------------------------------------------
# Source sample bank
#
# A small set of eligibility criteria -- real ones drawn from the public
# TrialGPT and Chia corpora, plus a few regression sentences written to cover
# constructs the corpora exercise rarely -- that
# together carry focus tags for every operator family (A-H) and the OR and
# N-of-M logic constructs, and whose text fires every source-obligation family
# the translation stage extracts. Each sample records its provenance, the polarity of the section it
# came from, and the schema features it exercises ("focus"). The bank is demo
# input for the `--sample-ids` mode of tecl/text2tecl.py; it is not a
# reference-parse set and carries no target TECL.
# ---------------------------------------------------------------------------

SAMPLES: list[dict[str, Any]] = [
    {
        "id": "A1_prior_chemo_count",
        "source": "trialgpt_trial_info:NCT00006267",
        "polarity": "inclusion",
        "text": "At least but no more than 2 prior chemotherapy regimens containing carboplatin, cisplatin, or another organoplatinum compound combined with paclitaxel.",
        "focus": ["A.count", "temporal.prior_history"],
    },
    {
        "id": "B1_lab_panel_many_thresholds",
        "source": "chia:NCT01850147",
        "polarity": "inclusion",
        "text": "Neutrophils > 1.5 10^9/L, Platelets > 100 10^9/L, Hemoglobin > 9 g/dL, Total bilirubin < 1.5 ULN, AST and ALT < 2.5 ULN, Alkaline phosphatase < 5 ULN, Creatinine < 1 ULN.",
        "focus": ["B.compare", "ULN", "multi_clause"],
    },
    {
        "id": "B2_conditional_liver_metastasis_uln",
        "source": "trialgpt_trial_info:NCT01096199",
        "polarity": "inclusion",
        "text": "Hepatic function: total bilirubin < 2 x ULN and AST/ALT levels < 3 x ULN without liver metastasis; total bilirubin < 3 x ULN and AST/ALT levels < 5 x ULN with liver metastasis.",
        "focus": ["B.compare", "conditional.APPLIES_TO", "negation", "ULN"],
    },
    {
        "id": "PC1_percent_decrease_baseline",
        "source": "regression_change",
        "polarity": "inclusion",
        "text": "At least a 20% decrease in tumor diameter from baseline after 8 weeks of treatment.",
        "focus": ["B.percent_change", "baseline", "temporal.after"],
    },
    {
        "id": "C1_haart_continuous_stable",
        "source": "trialgpt_trial_info:NCT01286259",
        "polarity": "inclusion",
        "text": "Documented continuous HAART for at least 18 months prior to study entry and on a stable regimen for at least 3 months prior to entry.",
        "focus": ["C.continuous_for", "D.stable_within", "temporal.prior_to"],
    },
    {
        "id": "D3_two_consecutive_pulse_measurements",
        "source": "trialgpt_trial_info:NCT00461370",
        "polarity": "exclusion",
        "text": "Supine pulse rate, after resting for 5-10 minutes, greater than 100 bpm or lower than 50 bpm on two consecutive measurements taken 5-10 minutes apart.",
        "focus": ["D.n_consecutive", "Measurement", "temporal.gap"],
    },
    {
        "id": "E2_bmi_percentile_cdc",
        "source": "trialgpt_trial_info:NCT01434368",
        "polarity": "inclusion",
        "text": "Body Mass Index between the 15th and 85th percentiles for age and sex according to the US CDC 2000 growth charts.",
        "focus": ["E.percentile_in_cohort", "external_reference"],
    },
    {
        "id": "F1_ct_confirmed_emphysema",
        "source": "chia:NCT01217671",
        "polarity": "inclusion",
        "text": "Diagnosis of emphysema confirmed by CT scan. If a report of past CT scan is not available at site documenting then a CT scan is to be performed at screening.",
        "focus": ["F.evidence_supports", "imaging", "conditional.report_missing"],
    },
    {
        "id": "F3_brain_imaging_ruled_out",
        "source": "trialgpt_trial_info:NCT01527006",
        "polarity": "inclusion",
        "text": "Brain imaging (CT or MRI) prior to Visit 1 must have ruled out a progressive cause of epilepsy.",
        "focus": ["F.evidence_supports", "polarity_of_finding.negated", "temporal.prior_to"],
    },
    {
        "id": "G1_ecog_0_2",
        "source": "chia:NCT00094861",
        "polarity": "inclusion",
        "text": "Eastern Cooperative Oncology Group (ECOG) performance status of 0 - 2.",
        "focus": ["G.score_threshold", "range"],
    },
    {
        "id": "G2_nyha_class_iii",
        "source": "chia:NCT00250640",
        "polarity": "inclusion",
        "text": "Patient with primary pulmonary hypertension and classified as NYHA functional class III.",
        "focus": ["G.qualitative_classification", "Condition"],
    },
    {
        "id": "G4_meld_composite",
        "source": "regression_composite_index",
        "polarity": "exclusion",
        "text": "MELD score greater than 15 at screening.",
        "focus": ["G.composite_index", "temporal.at"],
    },
    {
        "id": "H1_investigator_able_comply",
        "source": "trialgpt_trial_info:NCT01395420",
        "polarity": "inclusion",
        "text": "As judged by the Investigator, all subjects must be able to understand and be willing to comply with study procedures, restrictions and requirements.",
        "focus": ["H.non_computable", "ability", "willingness"],
    },
    {
        "id": "L2_at_least_two_of",
        "source": "regression_from_common_criteria",
        "polarity": "inclusion",
        "text": "At least two of the following must be present: fever, cough, dyspnea, or positive SARS-CoV-2 PCR test.",
        "focus": ["logic.AT_LEAST_N_OF", "Condition", "LabResult"],
    },
    {
        "id": "T3_surgery_radiotherapy_first_dose",
        "source": "trialgpt_trial_info:NCT00880321",
        "polarity": "exclusion",
        "text": "Any major surgery, radiotherapy, or immunotherapy within 4 weeks prior to first dose. Limited radiotherapy within 2 weeks prior to first dose.",
        "focus": ["temporal.before", "Procedure", "Drug", "logic.OR"],
    },
    {
        "id": "T4_meets_regression",
        "source": "regression_allen_temporal",
        "polarity": "inclusion",
        "text": "Antibiotic treatment must start immediately after blood culture collection, with no gap between the two events.",
        "focus": ["temporal.meets", "coreference", "Procedure/Drug"],
    },
    {
        "id": "CND2_thrombosis_exception",
        "source": "trialgpt_trial_info:NCT01403974",
        "polarity": "exclusion",
        "text": "History of thrombosis, except tumor invading great vessel, within 1 year of study or if concurrent anticoagulation is required, except low-dose warfarin up to 1 mg/day.",
        "focus": ["exception.UNLESS", "temporal.within", "dose"],
    },
    {
        "id": "RP2_male_partner_pregnancy",
        "source": "trialgpt_trial_info:NCT01555476",
        "polarity": "inclusion",
        "text": "For males: no pregnant spouse or partner at screening and willingness to protect potential spouse or partner from becoming pregnant during the study.",
        "focus": ["related_person.sexual_partner", "pregnancy", "conditional.APPLIES_TO"],
    },
    {
        "id": "RP3_available_donor",
        "source": "trialgpt_trial_info:NCT00048399",
        "polarity": "inclusion",
        "text": "Available healthy donor without any contraindications for donation, either 5/6 or 6/6 related donor or 5/6 or 6/6 unrelated donor by molecular typing for DRB1.",
        "focus": ["related_person.donor", "logic.OR", "H.review"],
    },
    {
        "id": "FH1_family_history",
        "source": "regression_common_eligibility",
        "polarity": "exclusion",
        "text": "Family history of sudden cardiac death in a first-degree relative before age 50.",
        "focus": ["FamilyHistory", "related_person.family_member", "temporal.age_at_event"],
    },
]


def extract_json(text: str) -> Any:
    """Extract the first parseable JSON value from raw LLM output.

    Tries, in order: fenced ```json``` / ``` blocks, the whole stripped text,
    and finally a manual bracket-matching scan starting at the first "[" or
    "{" (string- and escape-aware) to recover a JSON value embedded in prose.
    Returns the parsed Python value; raises ValueError when nothing parses.
    The input text is never modified or "fixed up" beyond locating the JSON
    span, so the parse either reflects exactly what the model wrote or fails.
    """
    text = text.strip()
    fenced = re.findall(r"```(?:json)?\s*(.*?)```", text, re.S | re.I)
    candidates = fenced + [text]
    for cand in candidates:
        cand = cand.strip()
        try:
            return json.loads(cand)
        except Exception:
            pass
    # Fall back to bracket matching from the first array/object start. This is
    # a small hand-rolled scanner that respects JSON string literals and
    # escapes so brackets inside strings do not confuse the match.
    starts = [i for i in [text.find("["), text.find("{")] if i >= 0]
    for start in sorted(starts):
        stack = []
        in_str = False
        esc = False
        for i, ch in enumerate(text[start:], start):
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch in "[{":
                    stack.append(ch)
                elif ch in "]}":
                    if not stack:
                        break
                    left = stack.pop()
                    if (left, ch) not in [("[", "]"), ("{", "}")]:
                        break
                    if not stack:
                        try:
                            return json.loads(text[start : i + 1])
                        except Exception:
                            break
    raise ValueError("no parseable JSON found")


def normalize_comparator(x: Any) -> Any:
    """Rewrite a comparator alias ("gte", "≥", "==", ...) to its canonical
    symbol from COMPARATORS. Non-string and unknown values pass through
    unchanged so the validator can flag them."""
    if isinstance(x, str):
        return COMP_ALIAS.get(x, x)
    return x


def normalize_range(r: Any) -> Any:
    """Rename common range-bound aliases (lower/min -> low, upper/max -> high,
    inclusive_* -> *_inclusive) inside a range object. Returns a deep copy;
    non-dict input passes through unchanged. Existing canonical keys are never
    overwritten."""
    if not isinstance(r, dict):
        return r
    r = copy.deepcopy(r)
    aliases = {
        "lower": "low",
        "lower_bound": "low",
        "min": "low",
        "upper": "high",
        "upper_bound": "high",
        "max": "high",
        "inclusive_lower": "low_inclusive",
        "inclusive_upper": "high_inclusive",
    }
    for a, b in aliases.items():
        if a in r and b not in r:
            r[b] = r.pop(a)
    return r


def concept_to_string(x: Any) -> Any:
    """Reduce a concept object ({"text": ...}, {"codes": [...]}) emitted by an
    LLM to the plain human-readable string TECL expects for Clause.concept.

    Preference order: a direct text-like key (text/term/name/display/label),
    then the display of the first code entry, then a bare code string. Input
    that is not a dict, or a dict with no usable string, is returned unchanged
    so the validator can report it rather than this function guessing.
    """
    if not isinstance(x, dict):
        return x
    for key in ["text", "term", "name", "display", "label"]:
        v = x.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    codes = x.get("codes")
    if isinstance(codes, list) and codes:
        first = codes[0]
        if isinstance(first, dict):
            for key in ["display", "text", "term", "name", "code"]:
                v = first.get(key)
                if isinstance(v, str) and v.strip():
                    return v.strip()
    if isinstance(x.get("code"), str) and x.get("code"):
        return x["code"]
    return x


def make_quantity(v: Any) -> Any:
    """Coerce a value into the TECL Quantity shape {"number": ..., "unit": ...}.

    Handles three unambiguous cases: a dict whose "value" key is renamed to
    "number"; a bare number given unit "1" (unitless); and a simple
    "<number> <unit>" string for a small set of recognized units (year
    spellings become UCUM "a"). Anything else -- including strings this
    function cannot parse with certainty -- is returned unchanged for the
    validator to judge.
    """
    if isinstance(v, dict):
        v = copy.deepcopy(v)
        if "value" in v and "number" not in v and isinstance(v["value"], (int, float)):
            v["number"] = v.pop("value")
        return v
    if isinstance(v, (int, float)):
        return {"number": v, "unit": "1"}
    if isinstance(v, str):
        m = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(years?|year|yr|y|kg|mg|g/dL|mL/min|%)?\s*$", v, re.I)
        if m:
            unit = (m.group(2) or "1").lower()
            unit = {"year": "a", "years": "a", "yr": "a", "y": "a"}.get(unit, unit)
            return {"number": float(m.group(1)), "unit": unit}
    return v


def normalize_duration(v: Any) -> Any:
    """Normalize a duration object: rename "value" to "number", map unit
    abbreviations (d/wk/mo/yr/h and plurals) to canonical singular unit names,
    and collapse a degenerate {"low": X, "high": X} pair with equal numbers
    into a single quantity. Returns a deep copy; non-dict input passes
    through unchanged."""
    if isinstance(v, dict):
        v = copy.deepcopy(v)
        if "value" in v and "number" not in v:
            v["number"] = v.pop("value")
        unit = v.get("unit")
        if isinstance(unit, str):
            low = unit.lower()
            unit_map = {
                "d": "day",
                "day": "day",
                "days": "day",
                "wk": "week",
                "wks": "week",
                "week": "week",
                "weeks": "week",
                "mo": "month",
                "mos": "month",
                "month": "month",
                "months": "month",
                "yr": "year",
                "yrs": "year",
                "year": "year",
                "years": "year",
                "h": "hour",
                "hr": "hour",
                "hrs": "hour",
                "hour": "hour",
                "hours": "hour",
            }
            v["unit"] = unit_map.get(low, unit)
        if "low" in v and "high" in v:
            lo, hi = v["low"], v["high"]
            if isinstance(lo, dict) and isinstance(hi, dict) and lo.get("number") == hi.get("number"):
                return {"number": lo.get("number"), "unit": lo.get("unit", hi.get("unit"))}
        return v
    return v


def normalize_logic_tree(tree: Any, warnings: list[str]) -> Any:
    """Normalize logic-tree sugar into canonical TECL LogicTree form.

    Canonical form is: a clause-id string as a leaf; {"AND": [...]} /
    {"OR": [...]}; {"NOT": child}; and {"AT_LEAST_N_OF"/"AT_MOST_N_OF"/
    "EXACTLY_N_OF": {"n": int, "of": [...]}}. This function rewrites, only
    when the intent is unambiguous:

    - a redundant {"root": ...} wrapper;
    - ref objects such as {"ref": "c1"}, {"clause_id": "c1"}, {"leaf": "c1"},
      {"var": "c1"}, {"id": "c1"}, and typed refs like
      {"type": "leaf", "ref": "c1"};
    - typed operator nodes like {"op": "and", "children": [...]} (also
      accepting args/operands/of as the child key) including single-child
      collapse;
    - {"type": "at_least", "n": 2, "children": [...]} sugar and the
      count-of shape {"count": {"range": {"low": n}}, "of": [...]} into
      AT_LEAST_N_OF;
    - lowercase and/or/not keys uppercased, with recursive normalization of
      children.

    Notable rewrites append a tag to ``warnings`` for inspection, though a few
    purely syntactic ones (uppercasing an operator key, for instance) are
    untagged, so the tag list is not a complete audit trail. Structures that do
    not match a known sugar pattern are returned unchanged for the validator to
    flag; nothing is guessed.
    """
    if isinstance(tree, str):
        return tree
    if isinstance(tree, list):
        return [normalize_logic_tree(x, warnings) for x in tree]
    if not isinstance(tree, dict):
        return tree
    if "root" in tree and len(tree) == 1:
        warnings.append("logic_root_unwrap")
        return normalize_logic_tree(tree["root"], warnings)
    for key in ["ref", "clause_id", "leaf", "var"]:
        if key in tree and len(tree) == 1 and isinstance(tree[key], str):
            warnings.append("logic_ref_object")
            return tree[key]
    if "id" in tree and len(tree) == 1 and isinstance(tree["id"], str):
        warnings.append("logic_id_object")
        return tree["id"]
    # Typed leaf/ref nodes, e.g. {"type":"leaf","ref":"c1"} or
    # {"op":"ref","clause_id":"c1"}.
    typ = str(tree.get("type") or tree.get("op") or tree.get("operator") or "").lower()
    if typ in {"leaf", "ref", "reference", "clause", "condition"}:
        for key in ["ref", "clause_id", "id", "var"]:
            if isinstance(tree.get(key), str):
                warnings.append("logic_typed_ref")
                return tree[key]
    if typ in {"and", "or", "not"}:
        raw_children = tree.get("children", tree.get("args", tree.get("operands", tree.get("of"))))
        key = typ.upper()
        if typ == "not":
            child = tree.get("child", raw_children[0] if isinstance(raw_children, list) and raw_children else raw_children)
            warnings.append("logic_op_sugar")
            return {"NOT": normalize_logic_tree(child, warnings)}
        if isinstance(raw_children, list):
            children = [normalize_logic_tree(x, warnings) for x in raw_children]
            if len(children) == 1:
                warnings.append("logic_single_child_collapsed")
                return children[0]
            warnings.append("logic_op_sugar")
            return {key: children}
    if typ in {"at_least", "at_least_n"}:
        raw_children = tree.get("children", tree.get("args", tree.get("conditions", tree.get("of", []))))
        n = tree.get("n", tree.get("count"))
        if isinstance(raw_children, list) and isinstance(n, int):
            warnings.append("logic_at_least_sugar")
            return {"AT_LEAST_N_OF": {"n": n, "of": [normalize_logic_tree(x, warnings) for x in raw_children]}}
    if "count" in tree and "of" in tree:
        count = tree.get("count")
        n = None
        if isinstance(count, dict):
            r = count.get("range", {})
            if isinstance(r, dict) and isinstance(r.get("low"), dict):
                n = r["low"].get("value", r["low"].get("number"))
            elif isinstance(r, dict):
                n = r.get("low")
        if isinstance(n, int) and isinstance(tree.get("of"), list):
            warnings.append("logic_count_of_sugar")
            return {"AT_LEAST_N_OF": {"n": n, "of": [normalize_logic_tree(x, warnings) for x in tree["of"]]}}
    out = {}
    for k, v in tree.items():
        ku = k.upper() if k.lower() in {"and", "or", "not"} else k
        if ku in {"AND", "OR"} and isinstance(v, list):
            children = [normalize_logic_tree(x, warnings) for x in v]
            if len(children) == 1:
                warnings.append("logic_single_child_collapsed")
                return children[0]
            out[ku] = children
        elif ku == "NOT":
            out[ku] = normalize_logic_tree(v, warnings)
        elif ku in {"AT_LEAST_N_OF", "AT_MOST_N_OF", "EXACTLY_N_OF"} and isinstance(v, dict):
            vv = copy.deepcopy(v)
            if isinstance(vv.get("of"), list):
                vv["of"] = [normalize_logic_tree(x, warnings) for x in vv["of"]]
            out[ku] = vv
        else:
            out[k] = v
    return out


def canonicalize(obj: Any) -> tuple[Any, list[str]]:
    """Deterministically canonicalize a parsed TECL candidate document.

    Input: any parsed JSON value (typically what an LLM produced). Output:
    ``(canonical_doc, warnings)`` where ``warnings`` lists the tags of the
    notable rewrites, in order. A few purely syntactic rewrites are untagged,
    so the list aids inspection but is not a complete audit trail.

    The pass, working on a deep copy of the input:

    - drops null-valued dict fields (a null inside a list, including a logic
      tree, is left in place; the validator does not flag it either);
    - unwraps {"tecl": ...} / {"criteria": ...} wrappers and wraps a bare
      single Criterion object into the required top-level array;
    - normalizes each criterion's logic_tree (see normalize_logic_tree) and
      fills a trivially inferable logic_tree for a single-clause criterion;
    - per clause: maps subject aliases, reduces concept objects to strings,
      salvages a misplaced "datatype" field into "state" when valid, lifts a
      clause-level non_computable object into the operator, expands operator
      strings to {"op": ...}, applies per-subject state aliases (dropping
      clearly invalid Person states), expands comparator-shortcut and
      attribute_compare/attribute_between operator sugar into canonical
      compare/between, maps evidence-style pseudo-ops (biopsy_proven,
      imaging_confirmed, ...) onto UnstructuredEvidence + evidence_supports
      with the right source_modality, and normalizes ranges, quantities,
      durations, and temporal qualifiers.

    Conservative-behavior guarantee: no ambiguous input is rewritten into a
    different meaning. A few unusable fields (an invalid ``datatype``, a
    non-object clause-level ``non_computable``) are dropped; everything else is
    left for validate() to report and the repair step to address. No clinical threshold, terminology code, or time window is ever
    invented. Some rewrites are not equivalence-preserving -- an evidence alias
    also sets ``polarity_of_finding``, a bare number becomes a dimensionless
    Quantity, an unmappable Person state is dropped -- and those are tabulated
    in docs/Text2TECL_Method.md.
    """
    warnings: list[str] = []

    def clean(x: Any) -> Any:
        if isinstance(x, list):
            return [clean(v) for v in x]
        if isinstance(x, dict):
            return {k: clean(v) for k, v in x.items() if v is not None}
        return x

    obj = clean(copy.deepcopy(obj))

    if isinstance(obj, dict) and "tecl" in obj:
        warnings.append("unwrap_tecl")
        obj = obj["tecl"]
    if isinstance(obj, dict) and "criteria" in obj:
        warnings.append("unwrap_criteria")
        obj = obj["criteria"]
    if isinstance(obj, dict) and {"polarity", "logic_tree", "clauses"}.issubset(obj.keys()):
        warnings.append("wrap_single_criterion")
        obj = [obj]
    if not isinstance(obj, list):
        return obj, warnings

    for crit in obj:
        if not isinstance(crit, dict):
            continue
        if "logic_tree" in crit:
            crit["logic_tree"] = normalize_logic_tree(crit["logic_tree"], warnings)
        clauses = crit.get("clauses")
        if not isinstance(clauses, list):
            continue
        if not crit.get("logic_tree") and len(clauses) == 1 and isinstance(clauses[0], dict) and clauses[0].get("id"):
            crit["logic_tree"] = clauses[0]["id"]
            warnings.append("fill_single_clause_logic")
        for cl in clauses:
            if not isinstance(cl, dict):
                continue
            if cl.get("subject") in SUBJECT_ALIAS:
                cl["subject"] = SUBJECT_ALIAS[cl["subject"]]
                warnings.append("subject_alias")
            if isinstance(cl.get("concept"), dict):
                cl["concept"] = concept_to_string(cl["concept"])
                warnings.append("concept_object_to_string")
            if "datatype" in cl and "state" not in cl:
                dt = cl.pop("datatype")
                subj = cl.get("subject")
                if subj in STATE_BY_SUBJECT and dt in STATE_BY_SUBJECT[subj]:
                    cl["state"] = dt
                    warnings.append("datatype_to_state")
                else:
                    warnings.append("drop_invalid_datatype")
            if "non_computable" in cl and "operator" not in cl:
                nc = cl.pop("non_computable")
                if isinstance(nc, dict):
                    op = {"op": "non_computable"}
                    op.update(nc)
                    cl["operator"] = op
                    warnings.append("clause_non_computable_to_operator")
            op = cl.get("operator")
            if isinstance(op, str):
                cl["operator"] = {"op": op}
                op = cl["operator"]
                warnings.append("operator_string_to_object")
            subj = cl.get("subject")
            state = cl.get("state")
            if isinstance(subj, str) and isinstance(state, str):
                mapped = STATE_ALIAS.get(subj, {}).get(state)
                if mapped:
                    cl["state"] = mapped
                    warnings.append("state_alias")
                elif state not in STATE_BY_SUBJECT.get(subj, set()):
                    if subj == "Person":
                        cl.pop("state", None)
                        warnings.append("drop_person_state_alias")
            if isinstance(op, dict):
                if "comparator" in op:
                    op["comparator"] = normalize_comparator(op["comparator"])
                if op.get("op") in COMP_ALIAS and "attribute" in op and "value" in op:
                    comp = COMP_ALIAS[op["op"]]
                    cl["operator"] = {
                        "op": "compare",
                        "lhs": {"attr": op["attribute"]},
                        "comparator": comp,
                        "rhs": make_quantity(op.get("value")),
                    }
                    warnings.append("operator_comparator_shortcut")
                    op = cl["operator"]
                if op.get("op") == "attribute_compare":
                    cl["operator"] = {
                        "op": "compare",
                        "lhs": {"attr": op.get("attribute")},
                        "comparator": normalize_comparator(op.get("comparator")),
                        "rhs": make_quantity(op.get("value", op.get("rhs"))),
                    }
                    warnings.append("attribute_compare")
                    op = cl["operator"]
                if op.get("op") == "attribute_between":
                    cl["operator"] = {
                        "op": "between",
                        "lhs": {"attr": op.get("attribute")},
                        "range": normalize_range({"low": op.get("low"), "high": op.get("high")}),
                    }
                    warnings.append("attribute_between")
                    op = cl["operator"]
                if op.get("op") in {"biopsy_proven", "pathology_confirmed", "imaging_confirmed", "MRI_shows"}:
                    old = op.get("op")
                    op["op"] = "evidence_supports"
                    cl["subject"] = "UnstructuredEvidence"
                    q = cl.setdefault("qualifier", {})
                    q["source_modality"] = "imaging" if old in {"imaging_confirmed", "MRI_shows"} else "pathology"
                    q.setdefault("polarity_of_finding", "present")
                    warnings.append("evidence_alias")
                if "range" in op:
                    op["range"] = normalize_range(op["range"])
                    if isinstance(op["range"], dict):
                        # count ranges must keep plain integer bounds (the
                        # validator requires them); only measurement-style
                        # ranges get Quantity-wrapped bounds.
                        if op.get("op") == "count":
                            for bound in ["low", "high"]:
                                v = op["range"].get(bound)
                                if isinstance(v, dict):
                                    num = v.get("number")
                                    unit = v.get("unit")
                                    if (
                                        isinstance(num, (int, float))
                                        and not isinstance(num, bool)
                                        and float(num).is_integer()
                                        and unit in (None, "", "1")
                                    ):
                                        op["range"][bound] = int(num)
                                elif (
                                    isinstance(v, float)
                                    and v.is_integer()
                                ):
                                    op["range"][bound] = int(v)
                        else:
                            for bound in ["low", "high"]:
                                if bound in op["range"]:
                                    op["range"][bound] = make_quantity(op["range"][bound])
                if "rhs" in op:
                    op["rhs"] = make_quantity(op["rhs"])
                if "value" in op and "rhs" not in op and op.get("op") == "compare":
                    op["rhs"] = make_quantity(op.pop("value"))
                for key in ["window", "duration", "max_gap", "min_gap", "exact_gap", "baseline_window", "episode_gap"]:
                    if key in op:
                        op[key] = normalize_duration(op[key])
            normalize_temporal(cl.get("qualifier"), warnings)
    return obj, warnings


def normalize_temporal(q: Any, warnings: list[str]) -> None:
    """Normalize a qualifier object in place: map common source-modality
    synonyms (CT/MRI -> imaging, biopsy/histology -> pathology, EKG -> ecg)
    onto the SOURCE_MODALITY enum and recurse into the temporal expression.
    Non-dict input is ignored. Rewrites are recorded in ``warnings``."""
    if not isinstance(q, dict):
        return
    sm = q.get("source_modality")
    if isinstance(sm, str):
        low = sm.lower().replace("-", " ").replace("_", " ")
        if low in {"ct", "ct scan", "mri", "magnetic resonance imaging", "computed tomography", "radiograph", "radiographic"}:
            q["source_modality"] = "imaging"
            warnings.append("source_modality_alias")
        elif low in {"biopsy", "histology", "histologic", "histological", "cytology", "cytologic", "pathology report"}:
            q["source_modality"] = "pathology"
            warnings.append("source_modality_alias")
        elif low in {"ekg", "electrocardiogram"}:
            q["source_modality"] = "ecg"
            warnings.append("source_modality_alias")
    t = q.get("temporal")
    if isinstance(t, dict):
        normalize_temporal_expr(t, warnings)


def normalize_temporal_expr(t: Any, warnings: list[str]) -> None:
    """Normalize one TemporalExpression in place.

    Rewrites relation aliases (prior_to -> before, following -> after),
    unwraps relative_to objects ({"time_ref"/"ref"/"event": name} -> name),
    converts "#clause" references to the canonical "@clause" spelling,
    normalizes all duration fields, and recurses through AND/OR/NOT children.
    Non-dict input is ignored; unknown structure is left for validate()."""
    if not isinstance(t, dict):
        return
    if "relation" in t:
        rel = t["relation"]
        if rel == "prior_to":
            t["relation"] = "before"
            warnings.append("temporal_prior_to")
        elif rel == "following":
            t["relation"] = "after"
            warnings.append("temporal_following")
    if isinstance(t.get("relative_to"), dict):
        rt = t["relative_to"]
        for key in ["time_ref", "ref", "event"]:
            if isinstance(rt.get(key), str):
                t["relative_to"] = rt[key]
                warnings.append("temporal_relative_to_object")
                break
    if isinstance(t.get("relative_to"), str) and t["relative_to"].startswith("#"):
        t["relative_to"] = "@" + t["relative_to"][1:]
        warnings.append("temporal_hash_clause_ref")
    for key in ["window", "min_gap", "max_gap", "exact_gap"]:
        if key in t:
            t[key] = normalize_duration(t[key])
    for k in ["AND", "OR"]:
        if isinstance(t.get(k), list):
            for child in t[k]:
                normalize_temporal_expr(child, warnings)
    if isinstance(t.get("NOT"), dict):
        normalize_temporal_expr(t["NOT"], warnings)


def iter_logic_refs(tree: Any) -> list[str]:
    """Collect every clause-id reference in a logic tree, in document order.

    Walks string leaves, AND/OR child lists, NOT children, and the "of" lists
    of the N-of-M nodes. Duplicates are preserved; validate() uses the result
    to detect dangling references and orphan clauses.
    """
    refs: list[str] = []
    if isinstance(tree, str):
        refs.append(tree)
    elif isinstance(tree, dict):
        for key in ["AND", "OR"]:
            if key in tree and isinstance(tree[key], list):
                for child in tree[key]:
                    refs.extend(iter_logic_refs(child))
        if "NOT" in tree:
            refs.extend(iter_logic_refs(tree["NOT"]))
        for key in ["AT_LEAST_N_OF", "AT_MOST_N_OF", "EXACTLY_N_OF"]:
            if key in tree and isinstance(tree[key], dict):
                for child in tree[key].get("of", []):
                    refs.extend(iter_logic_refs(child))
    return refs


def validate(doc: Any, expected_outside: bool = False) -> tuple[bool, list[str]]:
    """Validate a (canonicalized) TECL document against the schema.

    Input: the document (expected to be a non-empty array of Criterion
    objects) and the ``expected_outside`` flag, kept for interface stability
    (polarity must come from the document itself; it is never filled in from
    outside metadata). Output: ``(is_valid, errors)`` where each error is a
    JSONPath-like string, e.g. "$[0].clauses[1]: invalid_op:foo".

    Checks per criterion: only the polarity/logic_tree/clauses fields, a legal
    polarity value, non-empty clauses, unique clause ids, and full
    logic_tree/clauses consistency (every reference resolves, no orphan
    clause). Checks per clause: only the allowed fields, a subject from
    SUBJECTS, a state legal for that subject, an operator with a known op and
    all CORE_REQS fields, comparator/range well-formedness, mandatory concept
    for exists/count/evidence ops, the UnstructuredEvidence subject
    requirement for text operators, kind+rationale for non_computable, and
    recursive qualifier/temporal validation.

    The validator never mutates or repairs the document -- it only reports.
    All repair happens upstream (deterministic canonicalization) or in the
    pipeline's LLM repair step.
    """
    errors: list[str] = []
    if not isinstance(doc, list) or not doc:
        return False, errors + ["root_not_nonempty_array"]
    for ci, crit in enumerate(doc):
        path = f"$[{ci}]"
        if not isinstance(crit, dict):
            errors.append(path + ": criterion_not_object")
            continue
        extra = set(crit) - {"polarity", "logic_tree", "clauses"}
        if extra:
            errors.append(path + ": extra_criterion_fields:" + ",".join(sorted(extra)))
        if crit.get("polarity") not in {"inclusion", "exclusion"}:
            errors.append(path + ": invalid_polarity")
        clauses = crit.get("clauses")
        if not isinstance(clauses, list) or not clauses:
            errors.append(path + ": clauses_not_nonempty")
            continue
        ids = []
        for j, cl in enumerate(clauses):
            cpath = f"{path}.clauses[{j}]"
            if not isinstance(cl, dict):
                errors.append(cpath + ": clause_not_object")
                continue
            extra = set(cl) - {"id", "subject", "state", "concept", "operator", "qualifier", "coreference_group"}
            if extra:
                errors.append(cpath + ": extra_clause_fields:" + ",".join(sorted(extra)))
            cid = cl.get("id")
            if not isinstance(cid, str) or not cid:
                errors.append(cpath + ": bad_id")
            else:
                ids.append(cid)
            subj = cl.get("subject")
            if subj not in SUBJECTS:
                errors.append(cpath + f": invalid_subject:{subj}")
            state = cl.get("state")
            if state is not None:
                if not isinstance(state, str):
                    errors.append(cpath + ": state_not_string")
                elif state not in STATE_BY_SUBJECT.get(subj, set()):
                    errors.append(cpath + f": invalid_state:{subj}.{state}")
            op = cl.get("operator")
            if not isinstance(op, dict) or "op" not in op:
                errors.append(cpath + ": operator_missing")
                continue
            opname = op.get("op")
            if opname not in OPS:
                errors.append(cpath + f": invalid_op:{opname}")
                continue
            for req in CORE_REQS.get(opname, []):
                if req not in op or op.get(req) in (None, ""):
                    errors.append(cpath + f": missing_{opname}.{req}")
            if opname == "compare" and op.get("comparator") not in COMPARATORS:
                errors.append(cpath + ": bad_comparator")
            if opname == "between":
                check_range(op.get("range"), errors, cpath + ".operator.range")
            if opname == "count":
                check_range(op.get("range"), errors, cpath + ".operator.range", integer=True)
            if opname in {"exists", "count", "evidence_supports"} and not cl.get("concept"):
                errors.append(cpath + f": missing_concept_for_{opname}")
            if opname == "mentions" and not (cl.get("concept") or op.get("text")):
                errors.append(cpath + ": mentions_missing_concept_or_text")
            if opname in {"mentions", "evidence_supports"} and subj != "UnstructuredEvidence":
                errors.append(cpath + ": F_subject_not_UnstructuredEvidence")
            if opname == "non_computable":
                if not op.get("kind") or not op.get("rationale"):
                    errors.append(cpath + ": non_computable_missing_kind_or_rationale")
            q = cl.get("qualifier")
            if q is not None:
                validate_qualifier(q, errors, cpath + ".qualifier")
        if len(ids) != len(set(ids)):
            errors.append(path + ": duplicate_clause_ids")
        refs = iter_logic_refs(crit.get("logic_tree"))
        if not refs:
            errors.append(path + ": logic_tree_no_refs")
        for r in refs:
            if r not in ids:
                errors.append(path + f": logic_ref_missing:{r}")
        for cid in ids:
            if cid not in refs:
                errors.append(path + f": orphan_clause:{cid}")
        validate_logic_shape(crit.get("logic_tree"), errors, path + ".logic_tree")
    return not errors, errors


def validate_logic_shape(tree: Any, errors: list[str], path: str) -> None:
    """Validate structural constraints of a logic tree node.

    Enforces the arity rules of the logic-tree grammar: AND/OR need at
    least two children, NOT exactly one child (a ``null`` child counts,
    so ``{"NOT": null}`` is not flagged), and a threshold node
    (AT_LEAST_N_OF / AT_MOST_N_OF / EXACTLY_N_OF) needs a positive
    integer ``n`` with ``n <= len(of)`` over a non-empty ``of`` list.
    String leaves are reference-checked separately by the caller.
    Problems are appended to ``errors`` with the given ``path`` prefix.
    """
    if isinstance(tree, str) or tree is None:
        return
    if not isinstance(tree, dict):
        errors.append(path + ": logic_node_not_object")
        return
    op_keys = [k for k in tree if k in {"AND", "OR", "NOT", "AT_LEAST_N_OF", "AT_MOST_N_OF", "EXACTLY_N_OF"}]
    if len(op_keys) != 1 or len(tree) != 1:
        errors.append(path + ": logic_node_not_single_operator")
        return
    for key in ["AND", "OR"]:
        if key in tree:
            children = tree[key]
            if not isinstance(children, list) or len(children) < 2:
                errors.append(path + f": {key}_needs_two_children")
            else:
                for i, child in enumerate(children):
                    validate_logic_shape(child, errors, path + f".{key}[{i}]")
    if "NOT" in tree:
        validate_logic_shape(tree["NOT"], errors, path + ".NOT")
    for key in ["AT_LEAST_N_OF", "AT_MOST_N_OF", "EXACTLY_N_OF"]:
        if key in tree and isinstance(tree[key], dict):
            payload = tree[key]
            of = payload.get("of")
            n = payload.get("n")
            if not isinstance(of, list) or not of:
                errors.append(path + f": {key}_empty_of")
            if not isinstance(n, int) or isinstance(n, bool) or n < 1:
                errors.append(path + f": {key}_n_not_positive_integer")
            elif isinstance(of, list) and of and n > len(of):
                errors.append(path + f": {key}_n_exceeds_children")
            if isinstance(of, list):
                for i, child in enumerate(of):
                    validate_logic_shape(child, errors, path + f".{key}[{i}]")


def check_range(r: Any, errors: list[str], path: str, integer: bool = False) -> None:
    """Validate one range object: it must be a dict with at least one of
    low/high, and (for count ranges, ``integer=True``) integer bounds.
    Problems are appended to ``errors`` with the given ``path`` prefix."""
    if not isinstance(r, dict):
        errors.append(path + ": range_not_object")
        return
    if "low" not in r and "high" not in r:
        errors.append(path + ": range_no_bounds")
    if integer:
        for key in ["low", "high"]:
            if key in r and not isinstance(r[key], int):
                errors.append(path + f": {key}_not_integer")


def validate_qualifier(q: Any, errors: list[str], path: str) -> None:
    """Validate one clause qualifier: source_modality must be in the
    SOURCE_MODALITY enum ("other" requires source_modality_detail),
    related_person must be a single object with an allowed role ("other"
    requires role_detail), and any temporal expression is validated
    recursively. Problems are appended to ``errors``."""
    if not isinstance(q, dict):
        errors.append(path + ": qualifier_not_object")
        return
    sm = q.get("source_modality")
    if sm is not None:
        if sm not in SOURCE_MODALITY:
            errors.append(path + f": invalid_source_modality:{sm}")
        if sm == "other" and not q.get("source_modality_detail"):
            errors.append(path + ": other_source_without_detail")
    rp = q.get("related_person")
    if rp is not None:
        if not isinstance(rp, dict):
            errors.append(path + ": related_person_not_object")
        else:
            role = rp.get("role")
            if role not in RELATED_ROLES:
                errors.append(path + f": invalid_related_role:{role}")
            if role == "other" and not rp.get("role_detail"):
                errors.append(path + ": other_role_without_detail")
    if "temporal" in q:
        validate_temporal(q["temporal"], errors, path + ".temporal")


def validate_temporal(t: Any, errors: list[str], path: str) -> None:
    """Validate one TemporalExpression, including Boolean combinations.

    For each relation the required fields must be present and the fields that
    make no sense for that relation must be absent: within needs
    relative_to+window (and forbids gap/date-bound fields); before/after/meets
    and at/overlaps/contains/equals need relative_to (with their own
    forbidden-field sets); between_dates needs at least one of
    between_low/between_high and forbids relative anchoring. AND/OR children
    (minimum two) and NOT children are validated recursively. Problems are
    appended to ``errors`` with the given ``path`` prefix.
    """
    if not isinstance(t, dict):
        errors.append(path + ": temporal_not_object")
        return
    if "relation" in t:
        rel = t.get("relation")
        if rel not in TEMPORAL_REL:
            errors.append(path + f": invalid_temporal_relation:{rel}")
            return
        has = lambda k: k in t and t[k] not in (None, "")
        if rel == "within":
            for k in ["relative_to", "window"]:
                if not has(k):
                    errors.append(path + f": within_missing_{k}")
            for k in ["min_gap", "max_gap", "exact_gap", "between_low", "between_high"]:
                if has(k):
                    errors.append(path + f": within_forbidden_{k}")
        elif rel in {"before", "after", "meets"}:
            if not has("relative_to"):
                errors.append(path + f": {rel}_missing_relative_to")
            for k in ["window", "between_low", "between_high"]:
                if has(k):
                    errors.append(path + f": {rel}_forbidden_{k}")
        elif rel == "at":
            if not has("relative_to"):
                errors.append(path + ": at_missing_relative_to")
            for k in ["window", "min_gap", "max_gap", "exact_gap", "between_low", "between_high"]:
                if has(k):
                    errors.append(path + f": at_forbidden_{k}")
        elif rel == "between_dates":
            if not (has("between_low") or has("between_high")):
                errors.append(path + ": between_dates_no_bounds")
            for k in ["relative_to", "window", "min_gap", "max_gap", "exact_gap"]:
                if has(k):
                    errors.append(path + f": between_dates_forbidden_{k}")
        elif rel in {"overlaps", "contains", "equals"}:
            if not has("relative_to"):
                errors.append(path + f": {rel}_missing_relative_to")
            for k in ["window", "min_gap", "max_gap", "exact_gap", "between_low", "between_high"]:
                if has(k):
                    errors.append(path + f": {rel}_forbidden_{k}")
    for key in ["AND", "OR"]:
        if key in t:
            if not isinstance(t[key], list) or len(t[key]) < 2:
                errors.append(path + f": temporal_{key}_too_short")
            else:
                for i, child in enumerate(t[key]):
                    validate_temporal(child, errors, path + f".{key}[{i}]")
    if "NOT" in t:
        validate_temporal(t["NOT"], errors, path + ".NOT")


# ---------------------------------------------------------------------------
# Inspection helpers: cheap structural summaries used by the compile-class
# classifier and by the pipeline's source-obligation checks.
# ---------------------------------------------------------------------------


def flatten_ops(doc: Any) -> list[str]:
    """List every operator op name used across all clauses of a TECL document,
    in document order (duplicates preserved). Malformed entries are skipped
    silently -- this is an inspection helper, not a validator -- except that a
    non-iterable ``clauses`` raises, since there is nothing to skip over."""
    ops = []
    if isinstance(doc, list):
        for crit in doc:
            for cl in crit.get("clauses", []) if isinstance(crit, dict) else []:
                op = cl.get("operator") if isinstance(cl, dict) else None
                if isinstance(op, dict) and isinstance(op.get("op"), str):
                    ops.append(op["op"])
    return ops


def flatten_subjects(doc: Any) -> list[str]:
    """List every clause subject used across a TECL document, in document
    order (duplicates preserved). Malformed entries are skipped silently, but a
    non-iterable ``clauses`` raises."""
    subs = []
    if isinstance(doc, list):
        for crit in doc:
            for cl in crit.get("clauses", []) if isinstance(crit, dict) else []:
                if isinstance(cl, dict) and isinstance(cl.get("subject"), str):
                    subs.append(cl["subject"])
    return subs


def has_temporal(doc: Any) -> bool:
    """Return True if the document contains any temporal constraint: either a
    "temporal" key anywhere, or a "relation" key whose value is one of the
    TEMPORAL_REL relations. Used by the pipeline to check the source
    obligation that temporal wording in the input must not be dropped."""
    def rec(x: Any) -> bool:
        if isinstance(x, dict):
            if "temporal" in x or "relation" in x and x.get("relation") in TEMPORAL_REL:
                return True
            return any(rec(v) for v in x.values())
        if isinstance(x, list):
            return any(rec(v) for v in x)
        return False

    return rec(doc)


def logic_shape(doc: Any) -> Counter:
    """Count the Boolean node types (AND/OR/NOT/AT_LEAST_N_OF/AT_MOST_N_OF/
    EXACTLY_N_OF) appearing in the logic trees of a TECL document. The
    resulting Counter summarizes the logic structure of a candidate, for
    example to check that exception wording produced an OR.

    Each node is visited exactly once, so the traversal is linear in the
    tree size. A logic-tree node is either a clause-id string (a leaf) or a
    single-key operator object; a threshold operator carries its children
    under ``of`` (or the tolerated aliases), while AND/OR carry a child
    list and NOT a single child.
    """
    c = Counter()
    threshold = {"AT_LEAST_N_OF", "AT_MOST_N_OF", "EXACTLY_N_OF"}

    def rec(x: Any):
        if isinstance(x, list):
            for v in x:
                rec(v)
            return
        if not isinstance(x, dict):
            return
        for k in ["AND", "OR", "NOT", "AT_LEAST_N_OF", "AT_MOST_N_OF", "EXACTLY_N_OF"]:
            if k in x:
                c[k] += 1
                value = x[k]
                if k in threshold and isinstance(value, dict):
                    rec(value.get("of") or value.get("children") or value.get("clauses") or value.get("items") or [])
                else:
                    rec(value)
                return

    if isinstance(doc, list):
        for crit in doc:
            if isinstance(crit, dict):
                rec(crit.get("logic_tree"))
    return c


def classify_compile(doc: Any, valid: bool) -> str:
    """Classify how a validated TECL document can be executed downstream.

    Returns one of:
    - "invalid": the document failed validation;
    - "requires_review": contains non_computable, so a human must review at
      least part of it;
    - "needs_external_cohort": uses cohort-statistics operators that need an
      external reference population;
    - "text_index_or_review": uses mentions/evidence_supports, so it needs a
      clinical-text index or manual chart review;
    - "backend_predicate_with_external_resources": bindable to structured
      backend predicates once terminology and unit resources are supplied
      (the best case).

    The categories are checked in priority order, so a document with both a
    non_computable clause and a cohort operator is "requires_review".
    """
    if not valid:
        return "invalid"
    ops = set(flatten_ops(doc))
    if "non_computable" in ops:
        return "requires_review"
    if ops & {"percentile_in_cohort", "compared_to_cohort", "top_n_in_cohort", "bottom_n_in_cohort"}:
        return "needs_external_cohort"
    if ops & {"mentions", "evidence_supports"}:
        return "text_index_or_review"
    return "backend_predicate_with_external_resources"
