"""Deterministic backend-binding layer for canonical TECL documents.

This module is the rule layer that sits between a *canonical TECL
document* (the JSON DSL for trial eligibility criteria) and concrete
evidence backends.  It does three things, all with plain deterministic
rules -- no LLM calls, no network, no file I/O:

(a) **Flatten** a canonical TECL document into per-clause "atoms"
    (:func:`atoms_from_tecl` / :func:`atom_from_clause`).  Each atom is
    a flat dict carrying the clause's subject, operator, concept, and
    the operator/qualifier payload fields, together with the enclosing
    criterion's polarity (inclusion/exclusion) and logic tree.

(b) **Assign candidate evidence routes** to each atom
    (:func:`atom_routes`).  A route names a family of backends that
    could in principle answer the clause:

        - ``sql_structured`` : structured relational query (OMOP-style);
        - ``fhir_query``     : FHIR REST search.  Clauses answered by a
                               FHIR template count toward structured
                               matching, but the route is enabled both by
                               the comparison rule and by the
                               concept-presence rule, so it also appears
                               on clauses that get no ``sql_structured``;
        - ``text_search``    : retrieval over clinical free text;
        - ``tecl_temporal``  : TECL's own temporal-window evaluation on
                               top of retrieved events;
        - ``residual``       : no automatic route.  As a conservative
                               over-approximation this fallback routes the
                               clause to human review (the
                               ``requires_review`` outcome); an
                               admissibility planner distinguishes
                               "no compatible operator" (``unknown``)
                               from policy-driven review routing.

    Scope note: this rule layer hard-codes a single capability profile
    covering the structured, text, and temporal evidence routes plus
    review routing.  The language's cohort operators are specified and
    validated, but no cohort-aggregation or model-adjudication *route*
    exists here, so such a clause receives ordinary candidate routes that
    the binder then reports as ``operator_gap``.  An admissibility planner
    parameterized by an explicit backend capability profile sits above
    this layer.

(c) **Bind atoms to backend templates**: :func:`omop_query_for` emits an
    illustrative OMOP-CDM-style SQL template and :func:`fhir_search_for`
    an illustrative FHIR search template; :func:`binding_reason`
    explains, per atom and per backend, whether the binding succeeds and
    if not, which gap class blocks it.

Binding invariant: this layer only ever *attaches* an annotation -- a set
of candidate routes, a backend template, or a review routing.  The
criterion polarity, the logic tree, the clause identifiers, and the
clause fields (including the qualifier and the coreference group) are
carried through unchanged, so the same logical query can be bound again
under a different capability profile without being rewritten.

Important caveat: the SQL/FHIR strings are *illustrative bindings* that
demonstrate binding feasibility, not the output of a production terminology
service.  Real deployments would resolve concepts through OMOP
vocabularies / FHIR terminology servers; here concepts are passed
through as normalized text placeholders.

Standard library only; importing this module performs no side effects.
"""

from __future__ import annotations

import re
from typing import Any


# The TECL comparator set (specification section 3.11), repeated here so
# this module stays standalone.
COMPARATORS = {">=", "<=", "=", "!=", ">", "<"}

# The keys an atom owns itself; a hoisted operator field must never take one
# of these over (see atom_from_clause).
_ATOM_FRAME = {"polarity", "logic", "id", "subject", "state", "concept", "op", "qualifier", "coreference_group"}


def compact(text: str, n: int = 220) -> str:
    """Collapse whitespace and truncate to at most ``n`` characters.

    Truncation appends ``...`` (counted inside the budget) so downstream
    logs and retrieval queries stay bounded.
    """
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= n else text[: n - 3] + "..."


# ---------------------------------------------------------------------------
# (a) Canonical TECL document -> flat per-clause atoms
# ---------------------------------------------------------------------------

def atom_from_clause(polarity: str, logic_tree: Any, clause: dict[str, Any]) -> dict[str, Any]:
    """Flatten one TECL clause into an "atom" dict.

    ``polarity`` and ``logic_tree`` come from the enclosing criterion
    (so every atom knows whether it belongs to an inclusion or exclusion
    criterion and can be located inside the criterion's logic).  The
    clause's ``operator`` payload is a nested object; every parameter it
    carries is hoisted to the top level of the atom for easy rule
    matching, so no operator loses its thresholds, counts, windows, or
    cohort definition on the way in.  ``qualifier`` is carried over unchanged, as is a
    non-empty ``coreference_group``: the routing and temporal layers act on ``temporal``,
    ``source_modality``, and ``related_person``, while the remaining
    qualifier fields (``polarity_of_finding``, ``certainty``,
    ``anatomic_site``, ``dose``, ...) and the coreference group must
    survive binding so that a downstream executor can still tell two
    otherwise identical clauses apart.
    """
    op = clause.get("operator") if isinstance(clause.get("operator"), dict) else {}
    qualifier = clause.get("qualifier") if isinstance(clause.get("qualifier"), dict) else {}
    atom = {
        "polarity": polarity,
        "logic": logic_tree,
        "id": clause.get("id"),
        "subject": clause.get("subject"),
        "state": clause.get("state"),
        "concept": clause.get("concept"),
        "op": op.get("op"),
        "qualifier": {},
    }
    for key, value in op.items():
        # Everything the operator carries is hoisted, except a key that would
        # overwrite the atom's own frame.  The one operator parameter that
        # shares a frame name is the F family's `concept`, restored below.
        if key not in _ATOM_FRAME:
            atom[key] = value
    if atom["concept"] is None and isinstance(op.get("concept"), str):
        # `mentions` and `evidence_supports` may name their concept on the
        # operator (specification 7.F).  Valid TECL always carries a
        # clause-level concept for `evidence_supports`; `mentions` may instead
        # carry only `operator.text`, so this rescues the concept from the
        # frame guard above when the operator is where it was written.
        atom["concept"] = op["concept"]
    if clause.get("coreference_group"):
        atom["coreference_group"] = clause["coreference_group"]
    if qualifier:
        atom["qualifier"] = dict(qualifier)
    return atom


def atoms_from_tecl(doc: Any) -> list[dict[str, Any]]:
    """Flatten a whole canonical TECL document into a list of atoms.

    A canonical document is a JSON list of criterion objects, each with
    ``polarity`` (``inclusion``/``exclusion``), a ``logic_tree`` over clause ids,
    and a ``clauses`` list.  Non-conforming inputs (non-list document,
    non-dict criteria or clauses) are skipped silently, so this is safe
    to run on partially valid parser output -- except that a non-iterable
    ``clauses`` value raises, since there is nothing to iterate over.
    """
    atoms = []
    if not isinstance(doc, list):
        return atoms
    for crit in doc:
        if not isinstance(crit, dict):
            continue
        polarity = crit.get("polarity")
        logic_tree = crit.get("logic_tree")
        for clause in crit.get("clauses", []):
            if isinstance(clause, dict):
                atoms.append(atom_from_clause(polarity, logic_tree, clause))
    return atoms


# ---------------------------------------------------------------------------
# Query-text helpers
# ---------------------------------------------------------------------------

def scalar_text(value: Any, skip: frozenset[str] = frozenset(), _depth: int = 0) -> str:
    """Render an arbitrary JSON value as flat space-joined text.

    Scalars stringify directly; lists and dict *values* are flattened
    recursively (dict keys are dropped -- only the payload text matters
    for retrieval), except for keys named in ``skip``, which are pruned
    at every depth.  ``None`` and empty branches contribute nothing.
    Used to turn structured operator payloads (ranges, value sets,
    thresholds, qualifiers) into tokens for a text-retrieval query.
    """
    if value is None:
        return ""
    if isinstance(value, (str, int, float)):
        return str(value)
    if _depth >= 12:
        # Depth cap: a retrieval query gains nothing from deeper nesting, and a
        # self-referential payload would otherwise recurse without end.
        return ""
    if isinstance(value, list):
        return " ".join(scalar_text(v, skip, _depth + 1) for v in value)
    if isinstance(value, dict):
        parts = []
        for k, v in value.items():
            if k in skip:
                continue
            t = scalar_text(v, skip, _depth + 1)
            if t:
                parts.append(t)
        return " ".join(parts)
    return str(value)


def atom_query(atom: dict[str, Any]) -> str:
    """Build the flat text-search query string for an atom.

    Concatenates the clause's concept, subject, state, operator name and
    every scalar-rendered payload field into one whitespace-normalized
    string, capped at 360 characters.  This is what the ``text_search``
    route feeds to a lexical retriever (e.g. BM25) over patient notes.
    Every hoisted operator parameter contributes, so a cohort, ratio, or
    sequence clause keeps its thresholds and cohort text in the query
    rather than degrading to its concept alone.  Review metadata
    (``kind``, ``rationale``, ``missing_info``, ``suggested_evaluator``)
    and the ``coreference_group`` are excluded wherever they appear, at
    any nesting depth: they address a human reviewer or the binding
    layer, not the note index.  A non-string ``concept`` -- which the
    validator does not reject -- is rendered rather than raising.
    """
    head = [atom.get("concept"), atom.get("subject"), atom.get("state"), atom.get("op")]
    skip = {
        "polarity", "logic", "id", "subject", "state", "concept", "op",
        # review metadata: it explains the routing to a human, and putting it
        # into a lexical query would search patient notes for the reviewer's
        # own prose.
        "kind", "rationale", "missing_info", "suggested_evaluator",
        # an internal binding identifier, not a term to search notes for
        "coreference_group",
    }
    frozen = frozenset(skip)
    parts = [scalar_text(v, frozen) for v in head]
    parts += [scalar_text(v, frozen) for k, v in atom.items() if k not in frozen]
    return compact(" ".join(p for p in parts if p), 360)


def clause_attr(atom: dict[str, Any]) -> str:
    """The attribute path an atom constrains, from either spelling.

    ``lhs.attr`` wins over a bare ``attribute`` so that :func:`binding_reason`
    and the query emitters resolve the path the same way; disagreeing on the
    order made a clause report as bound while yielding no template.
    """
    return lhs_attr(atom) or str(atom.get("attribute") or "")


def lhs_attr(atom: dict[str, Any]) -> str:
    """Return the attribute path an atom compares on, or "".

    TECL operators may carry the attribute either as a structured
    ``lhs`` object (``{"attr": "Person.age", ...}``) or as a bare
    ``attribute`` string; this helper normalizes both spellings.
    """
    lhs = atom.get("lhs")
    if isinstance(lhs, dict):
        return str(lhs.get("attr") or "")
    attr = atom.get("attribute")
    return str(attr or "")


# ---------------------------------------------------------------------------
# (b) Route assignment: which evidence backends could answer this atom?
# ---------------------------------------------------------------------------

def atom_routes(atom: dict[str, Any]) -> list[str]:
    """Assign the ordered, de-duplicated list of candidate routes.

    A route is a *candidate* family, not a guarantee: it says which kind
    of backend could plausibly answer the clause.  Whether a concrete
    template exists is decided separately by :func:`binding_reason`, so
    a clause may well carry ``sql_structured`` and still be reported as
    ``operator_gap`` by the binder.  The rules, in order:

    1.  A review-only clause short-circuits to ``["residual"]``
        (:func:`is_review_only`: the ``non_computable`` operator, or a
        ``kind`` marker saying the same): TECL was told this clause
        cannot be automated, so it must go to review.  It is the only
        rule that routes to review by policy; rule 6 also lands on
        ``residual``, for a different reason.
    2.  Value-comparison operators (compare/between/score_threshold/
        count/duration_*/continuous_for/stable_within/in_value_set) get
        ``sql_structured`` and ``fhir_query``: comparisons over numeric
        values, codes, and durations are exactly what structured EHR
        stores answer well.
    3.  Concept-bearing clauses (a coded/named clinical ``concept`` is
        present) and existence/text-flavored operators (exists/
        evidence_supports/mentions/qualitative_classification) get
        ``text_search`` and ``fhir_query``: presence-of-concept
        questions can be answered from free-text notes, and FHIR
        resources also index concepts.
    4.  A temporal qualifier, or an inherently temporal operator
        (duration_*/continuous_for/stable_within), additionally enables
        ``tecl_temporal``: the window/duration constraint is evaluated
        by TECL's own temporal layer on top of retrieved events.
    5.  Demographics and lab subjects (Person/LabResult/Measurement) or
        any ``Person.*`` attribute additionally enable
        ``sql_structured``: these live in well-typed structured tables
        regardless of operator.
    6.  If nothing matched, fall back to ``["residual"]``.

    Rule 6 is reached only by a clause that satisfies all of: no
    ``concept``; an operator outside rule 2's comparison set (the delta,
    ratio, percent-change, sequence, trend, episode, cohort, and
    composite-index families, 19 of the 33 operators); no temporal
    qualifier; and a subject outside Person/LabResult/Measurement with
    no ``Person.*`` attribute.  Give the same clause a ``concept`` and
    rule 3 sends it to text search; put it on a ``Measurement`` and rule
    5 sends it to SQL.  Whether such a clause reaches review therefore
    depends on how much of it was filled in, not on the operator alone.

    ``residual`` therefore carries two different meanings at once: the
    policy-driven review of rule 1, and rule 6's "no rule matched".  The
    admissibility planner of the paper separates them, marking a
    clause ``unknown`` when no operator fits and reserving review for
    policy; making that distinction here would need the backend
    capability profile that sits above this layer.  Within this layer
    the two are told apart only by :func:`binding_reason`'s gap classes.

    Order of first mention is preserved while duplicates are dropped, so
    the first route reflects the highest-priority rule that fired.
    """
    op = str(atom.get("op") or "")
    subject = str(atom.get("subject") or "")
    concept = atom.get("concept")
    attr = clause_attr(atom)
    routes = []
    if is_review_only(atom):
        return ["residual"]
    if op in {"compare", "between", "score_threshold", "count", "duration_at_least", "duration_at_most", "continuous_for", "stable_within", "in_value_set"}:
        routes.append("sql_structured")
        routes.append("fhir_query")
    if concept or op in {"exists", "evidence_supports", "mentions", "qualitative_classification"}:
        routes.append("text_search")
        routes.append("fhir_query")
    if atom.get("qualifier", {}).get("temporal") or op in {"duration_at_least", "duration_at_most", "continuous_for", "stable_within"}:
        routes.append("tecl_temporal")
    if subject in {"Person", "LabResult", "Measurement"} or attr.startswith("Person."):
        routes.append("sql_structured")
    if not routes:
        routes.append("residual")
    seen = set()
    return [r for r in routes if not (r in seen or seen.add(r))]


# ---------------------------------------------------------------------------
# (c) Backend templates: OMOP-style SQL and FHIR-style search
# ---------------------------------------------------------------------------

def subject_to_omop(subject: str | None) -> str | None:
    """Map a TECL subject to its OMOP-CDM table name (or None).

    Both ``Measurement`` and ``LabResult`` land in OMOP's
    ``measurement`` table.  ``UnstructuredEvidence`` deliberately has NO
    OMOP mapping -- free-text evidence has no home in a purely
    structured CDM, which :func:`binding_reason` reports as
    ``text_only_gap``.
    """
    if not isinstance(subject, str):
        return None
    return {
        "Person": "person",
        "Condition": "condition_occurrence",
        "Drug": "drug_exposure",
        "Procedure": "procedure_occurrence",
        "Measurement": "measurement",
        "LabResult": "measurement",
        "Observation": "observation",
        "Visit": "visit_occurrence",
    }.get(subject or "")


def subject_to_fhir(subject: str | None) -> str | None:
    """Map a TECL subject to its FHIR resource type (or None).

    Unlike OMOP, FHIR does cover unstructured evidence: TECL's
    ``UnstructuredEvidence`` subject maps to ``DocumentReference``.
    Measurements, lab results, and observations all bind to the FHIR
    ``Observation`` resource.
    """
    if not isinstance(subject, str):
        return None
    return {
        "Person": "Patient",
        "Condition": "Condition",
        "Drug": "MedicationStatement",
        "Procedure": "Procedure",
        "Measurement": "Observation",
        "LabResult": "Observation",
        "Observation": "Observation",
        "Visit": "Encounter",
        "UnstructuredEvidence": "DocumentReference",
    }.get(subject or "")


def is_review_only(atom: dict[str, Any]) -> bool:
    """True when the clause is explicitly reserved for human review.

    That is the ``non_computable`` operator, or the ``kind`` marker that
    says the same thing on a clause the validator let through with a
    stray operator field.  Both :func:`atom_routes` and
    :func:`binding_reason` consult this, so routing and binding can never
    disagree about which clauses are review-only.  A non-string ``op``
    (junk input) is compared safely rather than hashed into a set.
    """
    op = atom.get("op")
    kind = atom.get("kind")
    return op == "non_computable" or (isinstance(kind, str) and kind == "non_computable")


def binding_reason(atom: dict[str, Any], route: str) -> tuple[bool, str]:
    """Decide whether an atom lowers onto a backend, and why (not).

    ``route`` is ``"omop"`` or ``"fhir"``.  Returns ``(ok, reason)``:

      - ``(False, "review_only")``          : explicitly non-computable;
      - ``(True,  "mapped")``               : the binding succeeds;
      - ``(False, "person_attribute_gap")`` : on the ``omop`` route, a
        Person clause other than the two supported demographics
        templates (age compare, sex value-set) -- OMOP's person table is
        narrow, so other person attributes have no template here.  The
        ``fhir`` route maps Person to ``Patient`` generically and never
        reports this class;
      - ``(False, "operator_gap")``         : the subject maps to a
        table/resource but the operator is outside the supported set
        (FHIR additionally supports ``evidence_supports`` because
        DocumentReference/Observation can carry narrative evidence);
      - ``(False, "text_only_gap")``        : UnstructuredEvidence with
        no structured home on this route;
      - ``(False, "model_gap")``            : the subject itself has no
        mapping into the backend's data model.
    """
    if is_review_only(atom):
        return False, "review_only"
    # A non-string operator cannot match any operator set; normalizing it to None
    # keeps the gap classes below reporting on the subject and operator that the
    # clause actually has, rather than collapsing everything to model_gap.
    op = atom.get("op") if isinstance(atom.get("op"), str) else None
    subject = atom.get("subject")
    if not isinstance(subject, str):
        return False, "model_gap"
    if route == "omop" and subject_to_omop(subject):
        if subject == "Person":
            attr = clause_attr(atom)
            if op == "compare" and attr == "Person.age":
                return True, "mapped"
            if op == "in_value_set" and attr == "Person.sex":
                return True, "mapped"
            return False, "person_attribute_gap"
        if op in {"exists", "compare", "between", "in_value_set", "score_threshold", "duration_at_least", "duration_at_most", "continuous_for"}:
            return True, "mapped"
        return False, "operator_gap"
    if route == "fhir" and subject_to_fhir(subject):
        if op in {"exists", "compare", "between", "in_value_set", "score_threshold", "duration_at_least", "duration_at_most", "continuous_for", "evidence_supports"}:
            return True, "mapped"
        return False, "operator_gap"
    if subject in {"UnstructuredEvidence"}:
        return False, "text_only_gap"
    return False, "model_gap"


def omop_query_for(atom: dict[str, Any]) -> str | None:
    """Emit an illustrative OMOP-style SQL template for an atom.

    Returns ``None`` whenever :func:`binding_reason` reports that the
    atom does not bind on this route, so a review-only clause or an
    unsupported operator never yields a runnable query -- the language
    specification requires that a ``requires_review`` obligation is not
    disguised as an ordinary SQL condition.  It also returns ``None``
    for a Person clause whose comparator is not one of the six canonical
    symbols, since rendering it would mean guessing the direction of the
    bound.  Person atoms get one of two
    demographics templates (age threshold, sex membership); every other
    mapped subject gets a generic concept-membership template over its
    OMOP table.  The ``?`` placeholders are bound at execution time;
    concept normalization is a placeholder for a real terminology
    service.
    """
    if not binding_reason(atom, "omop")[0]:
        return None
    table = subject_to_omop(atom.get("subject"))
    if not table:
        return None
    if table == "person":
        if atom.get("op") == "compare" and clause_attr(atom) == "Person.age":
            comparator = atom.get("comparator")
            if not isinstance(comparator, str) or comparator not in COMPARATORS:
                # An alias spelling or a malformed value would have to be
                # guessed, and guessing the direction of an age bound is how
                # an upper limit turns into a lower one.  Refuse instead.
                return None
            return f"SELECT person_id FROM person WHERE age_years {comparator} ?"
        if atom.get("op") == "in_value_set" and clause_attr(atom) == "Person.sex":
            return "SELECT person_id FROM person WHERE sex IN (?)"
        return None
    return f"SELECT person_id FROM {table} WHERE normalized_concept = ?"


def fhir_search_for(atom: dict[str, Any]) -> str | None:
    """Emit an illustrative FHIR search template for an atom.

    Like :func:`omop_query_for`, returns ``None`` unless
    :func:`binding_reason` reports that the atom binds on this route.
    Uses a ``code:text`` match on the atom's concept (falling back to
    its attribute path) against the mapped resource type.  A production
    system would search coded ``code=system|value`` parameters resolved
    through a terminology service; the text match is the release's
    deliberately simple stand-in.
    """
    if not binding_reason(atom, "fhir")[0]:
        return None
    resource = subject_to_fhir(atom.get("subject"))
    if not resource:
        return None
    concept = str(atom.get("concept") or lhs_attr(atom) or atom.get("attribute") or "unknown")
    return f"GET /{resource}?code:text={concept.replace(' ', '+')}"


if __name__ == "__main__":
    import json

    # A tiny canonical TECL document (it validates against the runtime):
    # one inclusion criterion with an age comparison, a dated condition
    # clause, and a review-only clause that must not reach a backend.
    demo_doc = [
        {
            "polarity": "inclusion",
            "logic_tree": {"AND": ["c1", "c2", "c3"]},
            "clauses": [
                {
                    "id": "c1",
                    "subject": "Person",
                    "operator": {
                        "op": "compare",
                        "lhs": {"attr": "Person.age"},
                        "comparator": ">=",
                        "rhs": {"number": 18, "unit": "a"},
                    },
                },
                {
                    "id": "c2",
                    "subject": "Condition",
                    "state": "active",
                    "concept": "type 2 diabetes mellitus",
                    "operator": {"op": "exists"},
                    "qualifier": {
                        "temporal": {
                            "relation": "within",
                            "relative_to": "screening",
                            "window": {"number": 5, "unit": "year"},
                            "window_direction": "before",
                        }
                    },
                },
                {
                    "id": "c3",
                    "subject": "AdministrativeStatus",
                    "concept": "willingness to comply with study procedures",
                    "operator": {
                        "op": "non_computable",
                        "kind": "willingness",
                        "rationale": "Willingness is settled by a human reviewer, not by a query.",
                    },
                },
            ],
        }
    ]

    atoms = atoms_from_tecl(demo_doc)
    print(f"Flattened {len(atoms)} atoms from the demo TECL document.\n")
    for atom in atoms:
        print(f"atom {atom['id']}: subject={atom['subject']} op={atom['op']} concept={atom['concept']!r}")
        print(f"  routes      : {atom_routes(atom)}")
        print(f"  text query  : {atom_query(atom)!r}")
        omop_ok, omop_why = binding_reason(atom, "omop")
        fhir_ok, fhir_why = binding_reason(atom, "fhir")
        print(f"  omop        : ok={omop_ok} reason={omop_why} template={omop_query_for(atom)!r}")
        print(f"  fhir        : ok={fhir_ok} reason={fhir_why} template={fhir_search_for(atom)!r}")
        print()
    print("Full atoms as JSON:")
    print(json.dumps(atoms, indent=2))
