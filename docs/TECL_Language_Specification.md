# TECL Language Specification

**Trial Eligibility Criteria Language**

TECL is the canonical backend-independent language for representing clinical trial eligibility criteria. This document is the normative specification for TECL syntax, semantics, validation constraints, and downstream binding boundaries.

The specification is organized in three parts. Sections 1 and 2 define the boundary and the overall model of the language: what TECL does and does not define, and how a TECLDocument, its Criteria, their Clauses, and the LogicTree fit together. Sections 3 through 9 are the normative core: the basic types (§3), subjects and states (§4), qualifiers and temporal expressions (§5), logic trees (§6), the A-H operator families (§7), the conformance constraints C01-C28 (§8), and the binding and human-review boundary (§9). Sections 10 and 11 are supporting material: end-to-end examples (§10) and the closed whitelist of accepted surface variants (§11). Worked examples pairing real source criteria with canonical TECL are collected separately in `TECL_Canonical_Examples.md`.

## 1. Specification Scope

### 1.1 What TECL Is

TECL is a JSON-serialized domain-specific language for expressing the structured semantics of clinical trial eligibility criteria. The goal of TECL is to convert natural-language eligibility criteria into a stable, verifiable, backend-independent intermediate representation that can be bound to backend queries or reviewed by humans.

The TECL language defines only the following:

- The JSON root structure.
- `Criterion`, `Clause`, `LogicTree`, `Qualifier`, `TemporalExpression`, `ComparableExpr`.
- The closed enumerations for `Subject`, `state`, `operator.op`, expression functions, temporal relations, and so on.
- The A-H Clause operator families.
- TECL conformance constraints and evaluation semantics.

The TECL language does not define the following:

- Trial metadata, NCT IDs, source files, or original-text offsets.
- LLM prompts, repair prompts, or output wrappers.
- Terminology binding, synonym expansion, or unit-normalization dictionaries.
- The concrete schema mapping for SQL/ES/FHIR/OMOP.
- The human-review UI, annotators, or review-conclusion tracking.
- The general semantics of arbitrary natural-language queries to database queries.

### 1.2 TECL and the Method Layer

TECL is the single normative language. Backend binding, evaluation gold standards, and human-review archives SHOULD use valid TECL rather than raw LLM drafts or any intermediate JSON.

The method layer MAY accept controlled shorthand, loose notation, or LLM drafts, but such input MUST pass through a deterministic canonicalizer before it becomes TECL. The goal of the canonicalizer is not to "guess an alternative meaning" but to convert several equivalent notations into a single valid TECL expression. When deterministic conversion is not possible, it MUST raise an error or emit a review warning. A review warning here means "a warning that requires human or upstream handling"; the canonicalizer MUST NOT silently produce TECL that looks valid but is semantically distorted.

This document refers collectively to backend-binding materials such as terminology, attributes, units, scales, temporal anchors, cohort statistics, text indices, and human-adjudication policy as **external computability resources**. These resources are not part of the TECL core clause, but binding to SQL/ES/FHIR/OMOP queries MAY depend on them.

### 1.3 Boundaries of Language Expressiveness

A TECLDocument expresses only an eligibility predicate. The following inputs are not valid TECLDocuments:

- "What is the success rate of medication ...?"
- "How many patients ...?"
- "List patients with ..."
- "Return average lab value ..."
- Any SQL, SPARQL, Cypher, or Elasticsearch query request.

This specification does not define a return format for such inputs. If an external system insists that all inputs be converted to TECL, the only option is to use `non_computable` as a human-review placeholder, but this SHOULD NOT be treated as a recommended path.

### 1.4 Keywords

MUST, MUST NOT, SHOULD, SHOULD NOT and MAY carry their usual RFC 2119 force. A document that violates a MUST is not valid TECL; a SHOULD may be departed from with justification.

### 1.5 Enumeration Openness

TECL divides values into three classes:

| Type | Rule | Examples |
|---|---|---|
| Closed enumeration | TECL may use only the listed valid values | `Subject`, `state`, `operator.op`, `TemporalRelation`, `Comparator`, `LogicTree` node |
| Controlled fallback enumeration | Recommended values are listed; `other` is allowed but requires a supplementary field | `RelatedPersonRole`, `SourceModality` |
| Open vocabulary | Uses a non-empty string, with terminology binding performed externally | `concept`, `anatomic_site`, `route`, `purpose`, `ClinicalScale` |

A closed enumeration MUST NOT have an unlisted `unknown` or `other` added ad hoc as a fallback. If a closed enumeration in this document explicitly lists `unknown`, that value denotes an actual "unknown/unrecorded" state present in the clinical data, not an arbitrary fallback category. Use `Observation` for a patient fact that cannot be reliably classified but is still a fact; use the H-family `non_computable` when something cannot be computed automatically.

### 1.6 Method-layer Terms

The language constructs are defined where they are introduced (§2-§7). Four method-layer terms recur throughout and are fixed here:

| Term | Meaning |
|---|---|
| sugar / surface shorthand | Loose notation or aliases that appear in drafts for writing convenience. Sugar is not TECL syntax; it must be deterministically converted into valid TECL (§11), and when it cannot be, a review warning or validation failure must be raised. |
| canonicalizer | A deterministic normalization program. It converts only equivalent surface notations into canonical form and makes no medical guesses. |
| validator | A validation program for JSON structure, fields, enumerations, logic references, and operator parameters. Passing the validator does not guarantee that the semantics are correct. |
| review warning | A diagnostic that requires human or upstream handling, for example a non-deterministic normalization or an ambiguous anchor. A warning must never be written into a clause as if it were a TECL field. |

---

## 2. Overall Model

### 2.1 Root Structure

A TECLDocument is a non-empty array of `Criterion`:

```json
[
  {
    "polarity": "inclusion",
    "logic_tree": "c1",
    "clauses": [
      {
        "id": "c1",
        "subject": "Person",
        "operator": {
          "op": "compare",
          "lhs": { "attr": "Person.age" },
          "comparator": ">=",
          "rhs": { "number": 18, "unit": "a" }
        }
      }
    ]
  }
]
```

The root array MUST NOT be wrapped in another layer such as `criteria`, `tecl`, `trial`, or `document`. These wrappers MAY serve as method-layer sugar, but they are not TECL syntax.

### 2.2 Criterion

```text
Criterion = {
  polarity   : "inclusion" | "exclusion",
  logic_tree : LogicTree,
  clauses    : list<Clause>
}
```

| Field | Required | Description |
|---|---|---|
| `polarity` | MUST | Whether the criterion is inclusion or exclusion, determined solely by the section in which the original text appears |
| `logic_tree` | MUST | The Boolean combination of the Clauses within the current Criterion |
| `clauses` | MUST | At least one Clause |

`polarity` does not express sentence-internal negation. Sentence-internal negation MUST be expressed by `LogicTree.NOT`.

### 2.3 Clause

```text
Clause = {
  id                : String,
  subject           : Subject,
  state             : SubjectState?,
  concept           : Concept?,
  operator          : Operator,
  qualifier         : Qualifier?,
  coreference_group : String?
}
```

| Field | Required | Description |
|---|---|---|
| `id` | MUST | Unique within the same Criterion; used for references from `logic_tree` and `TimeRef` |
| `subject` | MUST | The clinical subject of the current Clause |
| `state` | MAY | The clinical or record state of the subject |
| `concept` | Depends on operator | A clinical concept, human-readable label, or open-vocabulary string |
| `operator` | MUST | An A-H family TECL operator |
| `qualifier` | MAY | Qualifications such as time, source, severity, dose, frequency, or related person |
| `coreference_group` | MAY | Indicates that several Clauses refer to the same event instance |

TECL does not include a `datatype` field. If an external draft emits `datatype`, it can only be handled by the method layer.

In formal presentations of the language the operator discriminator `operator.op` is written `operator.family`; in this specification `family` refers to the A-H operator groups.

Optional fields that are not used in valid TECL SHOULD be omitted rather than written as `null`. The method layer MAY accept `null` as a draft placeholder, but it must be removed before TECL is generated, unless this document explicitly allows a given field to take `null`.

### 2.4 Clause id and Normalization

`Clause.id` is an internal label and does not carry clinical meaning. Using `c1`, `c2`, `c3` is recommended. Before evaluation or diffing, id alpha-renaming SHOULD be performed:

1. Map ids to `c1`, `c2`, ... in the order of the `clauses` array.
2. Simultaneously replace the ClauseRefs in `logic_tree`.
3. Simultaneously replace all `@ClauseId`-type `TimeRef`s.
4. `coreference_group` MAY be normalized to `g1`, `g2`, ... in order of first occurrence.

### 2.5 Trial-level Assembly

The trial-level semantics of a TECLDocument are fixed as:

```text
eligible(patient, D) =
      AND(inclusion criteria satisfied)
  AND AND(exclusion criteria not satisfied)
```

TECL does not provide a customizable trial-level Boolean tree. The same outer AND, applied over the four-valued criterion values rather than Boolean ones, yields the four-valued document value defined in Section 2.6.

Clause evaluation results use four values:

| Value | Meaning |
|---|---|
| `true` | Data is sufficient and the predicate holds |
| `false` | Data is sufficient and the predicate does not hold |
| `unknown` | It is known what to look for, but the data is missing or the backend cannot execute it |
| `requires_review` | A requirement, such as consent or investigator judgment, that the deployment policy reserves for a human reviewer |

### 2.6 Evaluation Semantics

The four values partition into decided values, `true` and `false`, and undecided values, `unknown` and `requires_review`. A leaf of a `logic_tree` is decided or undecided according to the value assigned to its clause.

Each operator is defined over the multiset of its child values, so the result does not depend on child order. The threshold operator `K-of-M(k; v1..vm)` reads as "at least `k` of its `m` children are `true`", with an integer threshold `1 <= k <= m`. With `t` and `f` the numbers of children whose value is `true` and `false`:

- `K-of-M(k; v1..vm)` is `true` if `t >= k`.
- It is `false` if `m - f < k`, so too few non-`false` children remain for the count ever to reach `k`.
- Otherwise it is undecided. It is `requires_review` if some child is `requires_review`, and `unknown` otherwise.

`AND(v1..vm)` and `OR(v1..vm)` are the cases `k = m` and `k = 1`. `NOT(v)` swaps `true` and `false` and maps each undecided value to itself.

A node is thus decided as soon as its decided children determine the result, and an undecided node is `requires_review` if some child is `requires_review`. For example, `AND(unknown, requires_review)` is `requires_review`, whereas `AND(false, requires_review)` is `false`.

The criterion value is the value of its `logic_tree` under the clause assignment, and an exclusion criterion triggers when its value is `true`. The document value is the outer AND of Section 2.5 lifted into the four-valued domain: `AND` over the inclusion criterion values together with `NOT` of each exclusion criterion value. A deployment policy maps the document value to an action: `true` and `false` admit or reject, `unknown` flags missing evidence, and `requires_review` enters a review queue. The language fixes the value; the policy fixes the action.

This semantics has two properties, and review requirements propagate by a fixed rule:

- **Classical conservativity.** When every leaf is decided, `t + f = m` at every node, so the undecided cases are unreachable. `AND`, `OR`, and `NOT` then reduce to ordinary Boolean logic and `K-of-M` to threshold counting, and the document value coincides with the two-valued `eligible(patient, D)` predicate above. Nothing changes on the cases a two-valued backend already decides.
- **Refinement stability.** A decided criterion value stays valid as backends gain capability, provided the added capability leaves every decided clause value unchanged. Call a leaf assignment `alpha'` a refinement of `alpha` when `alpha'` keeps the value of every leaf that `alpha` decides, so a refinement may resolve undecided leaves and keeps every decided leaf fixed. If a criterion value is decided under `alpha`, it has the same value under every refinement `alpha'`, and the same holds for the document value. In particular, every assignment of `true` or `false` to the undecided leaves gives the same decided value, so a criterion whose decided leaves do not settle it is reported as `unknown` or `requires_review`, never as a spurious `true` or `false`.
- **Review propagation.** By the operator rule above, an undecided review requirement propagates as `requires_review` through every operator that its subtree leaves undecided. It drops out when the decided children already force a subtree that contains it, for example when the other branch of an `OR` is satisfied. The review item then no longer affects the outcome. Execution may turn `unknown` leaves into decided values as capability grows, but it cannot silently soften a review requirement that still matters to the result.

`unknown` and `requires_review` MUST be distinguished. The backend binding MUST NOT silently treat `requires_review` as `false`, `true`, or an empty condition.

---

## 3. Basic Types

### 3.1 Quantity

```json
{ "number": 18, "unit": "a" }
```

| Field | Required | Description |
|---|---|---|
| `number` | MUST | The numeric value |
| `unit` | MUST | A UCUM unit; use `"1"` for dimensionless |
| `relative_to` | MAY | `"ULN"` (upper limit of normal), `"LLN"` (lower limit of normal), `"baseline"`, `"reference"` |

Example:

```json
{ "number": 2.0, "unit": "1", "relative_to": "ULN" }
```

### 3.2 Duration

```json
{ "number": 6, "unit": "month" }
```

`Duration.unit` is a closed enumeration:

```text
"second" | "minute" | "hour" | "day" | "week" | "month" | "year"
```

Age uses `Quantity`; a time window uses `Duration`.

### 3.3 Range

```json
{
  "low": { "number": 18, "unit": "a" },
  "high": { "number": 75, "unit": "a" },
  "low_inclusive": true,
  "high_inclusive": true
}
```

At least one of `low` and `high` must be present. If both are present, their units must be comparable. `low_inclusive` and `high_inclusive` default to `true`.

### 3.4 IntegerRange

`IntegerRange` denotes a count interval. Its structure is similar to `Range`, but the bounds are non-negative integers rather than `Quantity`:

```json
{
  "low": 1,
  "high": 4,
  "low_inclusive": true,
  "high_inclusive": true
}
```

Constraints:

- At least one of `low` and `high` must be present.
- If present, `low` and `high` must be non-negative integers.
- `low_inclusive` and `high_inclusive` default to `true`.

### 3.5 Percentage

`Percentage` denotes a percentage threshold:

```json
{ "value": 20, "scale": 100 }
```

`scale` defaults to `100` and must be greater than 0. `value` may be an integer or a float. The `p` in relative-change operators MUST use `Percentage`.

### 3.6 DatePoint

`DatePoint` is an ISO 8601 date or date-time string:

```text
"2024-01-15"
"2024-01-15T13:30:00Z"
```

Relative time does not use `DatePoint`; use `TimeRef` and `TemporalConstraint` instead.

### 3.7 Frequency and Dose

`Frequency`:

```json
{
  "count": 2,
  "per_window": { "number": 1, "unit": "day" }
}
```

`count` MUST be a positive integer. `per_window` MUST be a `Duration`.

`Dose`:

```json
{
  "amount": { "number": 500, "unit": "mg" },
  "frequency": {
    "count": 2,
    "per_window": { "number": 1, "unit": "day" }
  },
  "route": "oral"
}
```

`amount` MUST be a `Quantity`. `frequency` and `route` may be omitted.

### 3.8 Concept and ValueSet

`Concept` is a non-empty string expressing the human-readable form of a clinical concept:

```text
"type 2 diabetes mellitus"
"HbA1c"
"platinum-containing chemotherapy"
```

TECL does not carry CUI, LOINC, SNOMED, RxNorm, descendant expansions, or post-coordinated expressions in `concept`. Terminology binding is a method-layer external computability resource.

`ValueSet`:

```json
{ "values": ["male", "female"] }
```

`values` must be non-empty.

### 3.9 ComparableExpr

`ComparableExpr` denotes a comparable value:

```text
ComparableExpr ::= Quantity
                 | Duration
                 | AttributeRef
                 | AggregateExpr
                 | TemporalDerivedExpr
```

AttributeRef:

```json
{ "attr": "Person.age" }
```

`attr` is an open string, but it SHOULD come from the whitelist of the method-layer `attribute_mapping`. If the backend cannot recognize an attr, the binding classification should be `backend_predicate_with_external_resources` or `invalid`; it MUST NOT be silently changed to a near-equivalent field.

Common attribute paths:

| Category | path |
|---|---|
| Person | `Person.age`, `Person.sex`, `Person.birth_date`, `Person.pregnancy_status`, `Person.language` |
| Condition | `Condition.onset_time`, `Condition.resolution_time`, `Condition.severity` |
| Drug | `Drug.dose`, `Drug.route`, `Drug.frequency`, `Drug.exposure_start`, `Drug.exposure_end`, `Drug.duration` |
| LabResult | `LabResult.value`, `LabResult.flag` |
| Measurement | `Measurement.value`, `Measurement.unit` |
| Vital signs | `vital_signs.systolic_bp`, `vital_signs.diastolic_bp`, `vital_signs.heart_rate`, `vital_signs.bmi` |
| Visit | `Visit.start_time`, `Visit.end_time`, `Visit.length_of_stay`, `Visit.type` |
| Observation | `Observation.value`, `Observation.text` |

AggregateExpr:

| fn | Description |
|---|---|
| `mean_value` | Mean |
| `median_value` | Median |
| `max_value` | Maximum |
| `min_value` | Minimum |
| `stddev` | Standard deviation |
| `variance` | Variance |
| `percentile` | Percentile within the patient's own series |
| `latest_value` | Most recent value |
| `first_value` | First value |
| `sum_value` | Cumulative value |

When `AggregateExpr.fn = "percentile"`, the expression MUST also include `p: Integer[1..99]`.

Example:

```json
{
  "fn": "mean_value",
  "attribute": "vital_signs.systolic_bp",
  "window": { "number": 1, "unit": "month" }
}
```

TemporalDerivedExpr:

| fn | Signature | Returns |
|---|---|---|
| `age_at_event` | `age_at_event(event: TimeRef)` | Quantity |
| `era` | `era(event: TimeRef \| "self", max_gap: Duration)` | Duration |

### 3.10 ValuePredicate

`ValuePredicate` is a lightweight value predicate used internally by sequence operators. It is not a Clause operator and MUST NOT contain an `op` field.

```text
ValuePredicate ::= ComparePredicate | RangePredicate | SetPredicate
```

The three forms are mutually exclusive; exactly one may be used:

```json
{ "comparator": ">=", "rhs": { "number": 7.0, "unit": "%" } }
```

```json
{
  "range": {
    "low": { "number": 100, "unit": "mg/dL" },
    "high": { "number": 125, "unit": "mg/dL" }
  }
}
```

```json
{ "value_set": { "values": ["normal", "borderline"] } }
```

### 3.11 Comparator

```text
">=" | "<=" | "=" | "!=" | ">" | "<"
```

`gte`, `lte`, `eq`, `ne`, `≥`, `≤` are method-layer sugar, not TECL comparators.

### 3.12 TimeRef

```text
TimeRef ::= StandardEvent
          | "@" ClauseId [ ":" Occurrence ]
          | DatePoint
```

`Occurrence`:

```text
"first" | "last" | "any"
```

Standard events:

```text
"screening"
| "baseline"
| "enrollment"
| "study_enrollment"
| "randomization"
| "informed_consent"
| "first_visit"
| "first_dose"
| "dosing"
| "last_dose"
| "study_period"
| "study_completion"
| "study_drug_discontinuation"
| "follow_up"
| "admission"
| "check_in_day"
| "study_day_minus_1"
| "study_day_0"
| "study_day_1"
| "index_date"
| "evaluation_time"
| "birth_date"
```

`evaluation_time` and `index_date` are bound by the external environment. Protocol-relative anchors such as `study_day_1`, `study_day_0`, `study_day_minus_1`, and `check_in_day` must also be bound to actual dates by an external computability resource in the protocol calendar or the data-construction stage; the TECL document itself does not carry today's date.

---

## 4. Subject and state

### 4.1 Subject

| Subject | Meaning |
|---|---|
| `Person` | Demographic subject |
| `Condition` | Disease, diagnosis, or problem |
| `Drug` | Drug or treatment exposure |
| `Device` | Medical device, implant, or device exposure |
| `Procedure` | An operation or treatment procedure |
| `Measurement` | Non-laboratory measurement, sign, or vital sign |
| `LabResult` | Laboratory result |
| `AllergyIntolerance` | Allergy or intolerance |
| `VitalStatus` | Survival status or death event |
| `CommunicationAbility` | Ability to communicate, read/write, or understand language |
| `Observation` | Observation item, categorical item, or fallback patient fact |
| `Visit` | Encounter or hospitalization event |
| `History` | Broad past history |
| `LifestyleFactor` | Lifestyle such as smoking, drinking, or exercise |
| `FamilyHistory` | Family history |
| `AdministrativeStatus` | Trial-process status, such as informed consent |
| `UnstructuredEvidence` | Unstructured evidence such as clinical records, reports, imaging, or pathology |

Subject is a closed enumeration. Non-TECL names such as `Patient`, `Medication`, `DiagnosticReport` MUST NOT be used; the method layer may map them to a TECL Subject.

### 4.2 state Semantics

`state` expresses the clinical or record state of a Subject. `state` is not a value type, not an attribute type, and not a natural-language entity type. Most Clauses may omit `state`.

By default, LLM drafts and human drafts SHOULD omit `state`, filling it in only when the original text explicitly expresses a Subject-specific state listed in this document. Do not fill in natural-state words such as `current`, `present`, `measured`, `completed`, `diagnosed`, `male`, `compliant` merely to "look complete"; these belong to method-layer aliases or should go into `operator`, `qualifier`, `concept`, `related_person`, or `non_computable`.

| Subject | Valid state |
|---|---|
| `Person` | No dedicated state |
| `Condition` | `active`, `resolved`, `suspected`, `confirmed`, `ruled_out`, `historical` |
| `Drug` | `active`, `administered`, `prescribed`, `dispensed`, `discontinued`, `planned` |
| `Device` | `implanted`, `in_use`, `used`, `removed`, `planned` |
| `Procedure` | `performed`, `planned`, `not_performed` |
| `Measurement` | `value_recorded`, `ordered`, `result_pending`, `abnormal_flag` |
| `LabResult` | `value_recorded`, `ordered`, `result_pending`, `abnormal_flag` |
| `AllergyIntolerance` | `confirmed`, `suspected`, `ruled_out`, `historical` |
| `VitalStatus` | `alive`, `deceased`, `unknown` |
| `CommunicationAbility` | `recorded`, `insufficient`, `unknown` |
| `Observation` | `recorded`, `ruled_out`, `unknown` |
| `Visit` | `completed`, `ongoing`, `scheduled`, `cancelled` |
| `History` | No dedicated state |
| `LifestyleFactor` | No dedicated state |
| `FamilyHistory` | No dedicated state |
| `AdministrativeStatus` | No dedicated state |
| `UnstructuredEvidence` | No dedicated state |

The following are not valid context-free `state` values: `age`, `sex`, `numeric`, `string`, `code`, `condition`, `procedure`, `non_computable`, `current`, `present`, `measured`, `diagnosed`, `past`, `prior_to`. These should go into `operator`, `concept`, `qualifier.temporal`, or method-layer review, respectively. A word such as `completed` is valid only when it is explicitly listed in the Subject-specific table, for example `Visit.completed`; it must not be generalized to `Procedure`, `LabResult`, or an arbitrary Subject.

### 4.3 Subject Disambiguation

- Use `LabResult` for laboratory tests; use `Measurement` for blood pressure, BMI, body temperature, scale scores, and the like.
- Use `Condition` + `state: "historical"` for the past history of a specific disease; use `History` for broad medical history.
- Use `Device` for the device itself as a patient state; use `Procedure` for the implantation or removal action.
- Use `FamilyHistory` or `Condition` + `qualifier.related_person` for a family member's disease risk; do not treat a relative as a `Person` subject.
- Use `UnstructuredEvidence` for textual evidence from pathology, imaging, clinical records, interviews, or questionnaires.

---

## 5. Qualifier and Time

### 5.1 Qualifier

```text
Qualifier = {
  temporal?             : TemporalExpression,
  certainty?            : Certainty,
  source_modality?      : SourceModality,
  source_modality_detail?: String,
  anatomic_site?        : String,
  severity?             : Severity,
  frequency?            : Frequency,
  dose?                 : Dose,
  route?                : String,
  purpose?              : String,
  polarity_of_finding?  : FindingPolarity,
  related_person?       : RelatedPerson
}
```

A Qualifier only qualifies the event or fact described by the current Clause; it does not restate a threshold already expressed by the operator.

`Certainty`:

```text
"definite" | "probable" | "possible" | "suspected" | "ruled_out" | "unknown"
```

`SourceModality`:

```text
"clinical_note" | "laboratory" | "imaging" | "pathology" | "genetic_test"
| "ecg" | "procedure_report" | "patient_report" | "device_record" | "registry"
| "other"
```

If `source_modality` is `other`, `source_modality_detail` MUST be a non-empty string.

`Severity`:

```text
"mild" | "moderate" | "severe" | "life_threatening" | "fatal"
```

Scale grades, Pap III, CTCAE grade, and the like should not be forced into `severity`; use a G-family operator or `non_computable`.

`FindingPolarity`:

```text
"present" | "absent"
```

`present` means the evidence supports that the finding exists; `absent` means the evidence supports that the finding does not exist. Suspected, possible, or undetermined are not polarity values; they should be retained in `qualifier.certainty`, `concept` text, or a separate judgment clause.

### 5.2 RelatedPerson

```text
RelatedPerson = {
  role         : RelatedPersonRole,
  role_detail? : String,
  relationship?: String,
  attribute?   : String,
  value?       : String | Boolean | Quantity | DatePoint | ValueSet
}
```

`RelatedPersonRole`:

```text
"donor" | "caregiver" | "parent" | "guardian" | "spouse"
| "sexual_partner" | "family_member" | "legally_authorized_representative"
| "study_partner" | "household_contact" | "other"
```

The patient's own attributes MUST NOT be written into `related_person`.

If `role` is `other`, `role_detail` MUST be a non-empty string. `relationship` expresses the kinship or social relationship between that person and the patient; it does not replace `role`.

Natural-language phrases such as "partner/spouse pregnancy", "parent/guardian consent", "available donor", and "family history in a first-degree relative" typically require `related_person` or `FamilyHistory`. The method layer may accept surface notations such as `relationship`, `spouse_or_partner`, `parent_guardian`, `donor`, `first_degree_relative`, but these must be converted to `related_person.role` or `FamilyHistory` before TECL is generated.

### 5.3 TemporalExpression

```text
TemporalExpression ::= TemporalConstraint
                     | { "AND": [TemporalExpression, ...] }
                     | { "OR":  [TemporalExpression, ...] }
                     | { "NOT": TemporalExpression }
```

In a `TemporalExpression`, `AND` / `OR` have at least two child nodes, and `NOT` has exactly one child node.

### 5.4 TemporalConstraint

```json
{
  "relation": "within",
  "relative_to": "screening",
  "window": { "number": 6, "unit": "month" },
  "window_direction": "before"
}
```

Fields:

| Field | Type | Description |
|---|---|---|
| `relation` | TemporalRelation | The temporal relation |
| `relative_to` | TimeRef | The reference event |
| `window` | Duration | The window for `within` |
| `window_direction` | `before` / `after` / `around` | The direction for `within` |
| `min_gap` | Duration | Minimum interval |
| `max_gap` | Duration | Maximum interval |
| `exact_gap` | Duration | Exact interval |
| `between_low` | DatePoint | Absolute date lower bound |
| `between_high` | DatePoint | Absolute date upper bound |

`TemporalRelation`:

```text
"within" | "before" | "after" | "at" | "between_dates"
| "meets" | "overlaps" | "contains" | "equals"
```

Relation field constraints:

| relation | Required fields | Optional fields | Prohibited fields |
|---|---|---|---|
| `within` | `relative_to`, `window` | `window_direction` | `min_gap`, `max_gap`, `exact_gap`, `between_low`, `between_high` |
| `before` | `relative_to` | `min_gap`, `max_gap`, `exact_gap` | `window`, `between_low`, `between_high` |
| `after` | `relative_to` | `min_gap`, `max_gap`, `exact_gap` | `window`, `between_low`, `between_high` |
| `at` | `relative_to` | none | `window`, `min_gap`, `max_gap`, `exact_gap`, `between_low`, `between_high` |
| `between_dates` | at least one of `between_low` or `between_high` | none | `relative_to`, `window`, `min_gap`, `max_gap`, `exact_gap` |
| `meets` | `relative_to` | `min_gap`, `max_gap`, `exact_gap` | `window`, `between_low`, `between_high` |
| `overlaps` | `relative_to` | none | `window`, `min_gap`, `max_gap`, `exact_gap`, `between_low`, `between_high` |
| `contains` | `relative_to` | none | `window`, `min_gap`, `max_gap`, `exact_gap`, `between_low`, `between_high` |
| `equals` | `relative_to` | none | `window`, `min_gap`, `max_gap`, `exact_gap`, `between_low`, `between_high` |

`window_direction` defaults to `around`, denoting a bidirectional window centered on `relative_to`. The method layer MUST write the direction explicitly when the original text carries one: for example, "within 30 days prior to randomization" is written as `before`, and "within 30 days after surgery" is written as `after`. If the original text is merely "within 30 days of screening" and the direction cannot be determined, keep `around` or emit a review warning; do not default to `before`.

`exact_gap` is mutually exclusive with `min_gap` / `max_gap`. If both `min_gap` and `max_gap` are given, `min_gap <= max_gap` must hold. If both `between_low` and `between_high` are present, `between_low <= between_high` must hold.

`current`, `past`, `previous`, `prior`, `preoperative`, `intraoperative`, `postoperative`, `during_study` are not TECL TemporalRelations. The method layer may map them to:

- `state`, for example current disease -> `Condition.state = "active"`.
- A `TimeRef` relation, for example before dosing -> `before` + `relative_to: "dosing"`.
- `non_computable` or a review warning, if a clear anchor is missing.

---

## 6. LogicTree

`LogicTree` references the Clause ids within the same Criterion:

```text
LogicTree ::= ClauseRef
            | { "AND": [LogicTree, ...] }
            | { "OR": [LogicTree, ...] }
            | { "NOT": LogicTree }
            | { "AT_LEAST_N_OF": { "n": Integer, "of": [LogicTree, ...] } }
            | { "AT_MOST_N_OF":  { "n": Integer, "of": [LogicTree, ...] } }
            | { "EXACTLY_N_OF":  { "n": Integer, "of": [LogicTree, ...] } }
```

Constraints:

- `AND` / `OR` have at least two child nodes.
- `NOT` has exactly one child node.
- The threshold `n` of an `AT_LEAST_N_OF`, `AT_MOST_N_OF`, or `EXACTLY_N_OF` node must be a positive integer with `n <= len(of)`. For `AT_LEAST_N_OF`, `n` is the threshold `k` of Section 2.6.
- `logic_tree` must reference all `clauses[*].id`. Orphan clauses are not allowed in TECL; a draft Clause must be removed or connected into the logic tree before the method layer generates TECL.

These arity constraints are normative; a validator MUST reject a tree that violates them.

Under the four-valued evaluation semantics of Section 2.6, `AT_LEAST_N_OF` serializes the threshold operator `K-of-M` defined there, with `n` holding the threshold `k` and `of` holding the `m` children. It is decided as soon as the count of `true` children reaches `n` or too few non-`false` children remain, and an otherwise-undecided result is `requires_review` if some child is `requires_review` and `unknown` otherwise. `AT_MOST_N_OF` and `EXACTLY_N_OF` follow the same decide-as-soon-as-forced rule applied to the conditions `count <= n` and `count == n` respectively.

The core logic-tree grammar uses a single threshold operator, the at-least `K-of-M` operator written here as `AT_LEAST_N_OF`. `AT_MOST_N_OF` and `EXACTLY_N_OF` are derived threshold forms that the reference implementation accepts as conveniences; each reduces to a combination of `NOT` and `AT_LEAST_N_OF` (for example, "at most `n`" is `NOT` of "at least `n+1`"), so they add no expressive power over the core operator. The reduction is a semantic identity; at the boundary `n = m` its right-hand side is not itself a legal tree, since a validator rejects `n > len(of)`.

The keywords `AT_LEAST_N_OF`, `AT_MOST_N_OF`, and `EXACTLY_N_OF` and the field `n` keep their names for compatibility with existing TECL documents. Earlier material, including the translation prompts of `tecl/text2tecl.py`, calls this operator N-of-M.

### 6.1 Polarity and Sentence-internal Negation

A criterion in an exclusion section:

```text
No prior chemotherapy.
```

If it is itself in an exclusion section, `polarity` remains `exclusion`. The sentence-internal `No` should go into `logic_tree.NOT` rather than changing `polarity` to inclusion.

### 6.2 Conditions and Exceptions

The core does not provide `IF`, `UNLESS`, or `APPLIES_TO` nodes. Conditions and exceptions are expressed with a Boolean tree:

```text
IF A THEN B     == OR(NOT A, B)
UNLESS E, B     == OR(E, B)          -- B is the requirement the exception releases
APPLIES_TO P:B  == OR(NOT P, B)
```

The `UNLESS` identity above is stated for a *requirement* B. In an exclusion criterion the sentence usually reads "exclude A unless E", where the trigger is A and E releases it; that is `AND(A, NOT(E))`, as in Example 2 of `TECL_Canonical_Examples.md`. Identify which side is the requirement before applying the identity.

This TECL expression is uniform and verifiable, but it is not convenient for an LLM or a human to write directly. A method layer MAY therefore accept conditional sugar and deterministically rewrite it into the Boolean tree above. The reference canonicalizer does not: it expects the Boolean encoding, and the generation prompt asks the model for it directly (Section 11).

---

## 7. Clause Operator Families (A-H)

This chapter defines only the TECL values of `Clause.operator.op`. Expression functions are not part of `operator.op`; temporal relations are not part of `operator.op`; sugar operators are not part of TECL.

### 7.0 Overview

| Family | Name | Operators |
|---|---|---|
| A | Presence and count | `exists`, `count` |
| B | Comparison, set, and change | `compare`, `between`, `in_value_set`, `delta_at_least`, `delta_at_most`, `percent_change_at_least`, `percent_change_at_most`, `ratio_at_least`, `ratio_at_most` |
| C | Duration and episode | `duration_at_least`, `duration_at_most`, `continuous_for`, `episode_count_at_least`, `no_interruption_longer_than` |
| D | Sequence, trend, and stability | `n_consecutive_values`, `n_increasing_values`, `n_decreasing_values`, `trend`, `returned_to_baseline`, `stable_within`, `change_at_least` |
| E | Cross-patient cohort statistics | `percentile_in_cohort`, `compared_to_cohort`, `top_n_in_cohort`, `bottom_n_in_cohort` |
| F | Text and evidence | `mentions`, `evidence_supports` |
| G | Score and composite index | `score_threshold`, `composite_index`, `qualitative_classification` |
| H | Non-computable semantics | `non_computable` |

### 7.A Presence and Count

| op | Required parameters | Semantics |
|---|---|---|
| `exists` | none | The event or fact described by the current Clause occurs at least once |
| `count` | `range: IntegerRange` | The number of occurrences of the event described by the current Clause falls within an integer interval |

Example:

```json
{
  "id": "c1",
  "subject": "Condition",
  "state": "confirmed",
  "concept": "type 2 diabetes mellitus",
  "operator": { "op": "exists" }
}
```

### 7.B Comparison, Set, and Change

`compare`:

```json
{
  "op": "compare",
  "lhs": { "attr": "Person.age" },
  "comparator": ">=",
  "rhs": { "number": 18, "unit": "a" }
}
```

`between`:

```json
{
  "op": "between",
  "lhs": { "attr": "Person.age" },
  "range": {
    "low": { "number": 18, "unit": "a" },
    "high": { "number": 75, "unit": "a" }
  }
}
```

| op | Required parameters | Semantics |
|---|---|---|
| `compare` | `lhs`, `comparator`, `rhs` | Compares two expressions |
| `between` | `lhs`, `range` | Determines that an expression falls within an interval |
| `in_value_set` | `attribute`, `value_set` | A categorical attribute belongs to a set |
| `delta_at_least` | `attribute`, `delta`, `window` | The absolute change within a window is at least a threshold |
| `delta_at_most` | `attribute`, `delta`, `window` | The absolute change within a window is at most a threshold |
| `percent_change_at_least` | `attribute`, `p`, `window` | The percentage change is at least a threshold |
| `percent_change_at_most` | `attribute`, `p`, `window` | The percentage change is at most a threshold |
| `ratio_at_least` | `numerator_attr`, `denominator_attr`, `ratio` | The ratio is at least a threshold |
| `ratio_at_most` | `numerator_attr`, `denominator_attr`, `ratio` | The ratio is at most a threshold |

Parameter types:

- `lhs`, `rhs` MUST be `ComparableExpr`.
- `attribute`, `numerator_attr`, `denominator_attr` MUST be AttributeRef path strings.
- `delta` MUST be a `Quantity`.
- `p` MUST be a `Percentage`.
- `ratio` MUST be a numeric value or a dimensionless `Quantity`.
- `window` MUST be a `Duration`.

### 7.C Duration and Episode

| op | Required parameters | Semantics |
|---|---|---|
| `duration_at_least` | `duration` | The current event lasts at least the specified length |
| `duration_at_most` | `duration` | The current event lasts at most the specified length |
| `continuous_for` | `duration`, `max_gap?` | Continues for the specified length, with an allowed maximum interruption |
| `episode_count_at_least` | `event`, `n`, `episode_gap` | After splitting into episodes by interval, occurs at least n times |
| `no_interruption_longer_than` | `event`, `max_gap` | No interruption longer than the specified length |

`event` may be a `TimeRef` or `"self"`, where `"self"` denotes the event the clause itself describes. Both operators that take it list it as required, so canonical TECL MUST write it out rather than relying on a default.

`duration_at_most` includes the boundary: it means `<= duration`. The canonical parameter name for the maximum allowed interruption is `max_gap`; longer surface spellings such as `maximum_interval` are not valid in canonical TECL.

### 7.D Sequence, Trend, and Stability

| op | Required parameters | Semantics |
|---|---|---|
| `n_consecutive_values` | `attribute`, `n`, `predicate` | n consecutive measurements satisfy the ValuePredicate |
| `n_increasing_values` | `attribute`, `n` | n consecutive increases |
| `n_decreasing_values` | `attribute`, `n` | n consecutive decreases |
| `trend` | `attribute`, `direction`, `n_points` | The most recent n points show a trend |
| `returned_to_baseline` | `attribute`, `threshold`, `baseline_window` | Returned to the baseline range |
| `stable_within` | `attribute`, `window`, `range?`, `tolerance?`, `value_set?` | Stable within a window |
| `change_at_least` | `attribute`, `direction`, `magnitude`, `window`, `worse_direction` | Improvement or worsening reaches a threshold |

`ValuePredicate` is not an operator; it MUST NOT contain an `op` field.

Parameter constraints:

- `attribute` MUST be an AttributeRef path string.
- `n` and `n_points` MUST be positive integers.
- `window` and `baseline_window` MUST be `Duration`.
- `threshold` and `magnitude` MUST be a `Quantity`, `Percentage`, or a comparable `ValuePredicate`.
- `direction` takes the values `increasing`, `decreasing`, `improving`, `worsening`, or `stable`.
- `worse_direction` takes the values `higher_is_worse`, `lower_is_worse`, or `scale_defined`. Use `scale_defined` when the scale or index itself defines the direction, and bind the scale interpretation in an external computability resource.
- At least one of `range`, `tolerance`, `value_set` should be present for `stable_within`. If all three are omitted, it can only mean "the value does not change after normalization", and the binding should generally require an explicit external computability resource or human review.

D-family operators are frequently downgraded by LLMs into `exists`, a `definition` string, or `non_computable`. Such downgrades should not be silently accepted as semantically equivalent: if the original text contains signals such as `consecutive`, `stable regimen`, `trend`, or `returned to baseline`, a method layer SHOULD require a D-family operator, an explicit review warning, or human confirmation. The reference implementation does this through its `consecutive` and `stability` source obligations.

Example, original text "two consecutive pulse measurements greater than 100 bpm":

```json
{
  "op": "n_consecutive_values",
  "attribute": "vital_signs.heart_rate",
  "n": 2,
  "predicate": {
    "comparator": ">",
    "rhs": { "number": 100, "unit": "/min" }
  }
}
```

Example, original text "stable antiparkinson medication regimen for at least 30 days before screening":

```json
{
  "op": "stable_within",
  "attribute": "Drug.dose",
  "window": { "number": 30, "unit": "day" }
}
```

The second example still requires `qualifier.temporal` to bind `before screening`, and requires an external computability resource to specify how the backend judges "stable regimen".

### 7.E Cross-patient Cohort Statistics

`CohortDef`:

```json
{
  "type": "same_age_band_and_sex",
  "age_band_width": { "number": 10, "unit": "year" },
  "sex": "same_as_patient"
}
```

`CohortDef.type`:

```text
"same_age_band" | "same_sex" | "same_age_band_and_sex" | "external_reference"
```

Field constraints:

- `same_age_band` and `same_age_band_and_sex` MUST have `age_band_width: Duration`.
- `same_sex` and `same_age_band_and_sex` MAY have `sex: "same_as_patient"`; if omitted, stratification defaults to the patient's own sex.
- `external_reference` MUST have `reference_name` or `external_uri`.
- `trial_population` is not a valid `CohortDef.type`, to avoid circular definition.
- `percentile_in_cohort.p` MUST be `Integer[1..99]`; this `p` is not the `Percentage` of §3.5.
- `top_n_in_cohort.n` and `bottom_n_in_cohort.n` MUST be positive integers.
- `stat` takes the values `mean`, `median`, `min`, `max`, `stddev`, `variance`, or `percentile`. When `stat = "percentile"`, `p: Integer[1..99]` MUST also be given.

| op | Required parameters | Semantics |
|---|---|---|
| `percentile_in_cohort` | `attribute`, `p`, `cohort` | The patient attribute is above the p-th percentile of the reference cohort |
| `compared_to_cohort` | `attribute`, `stat`, `cohort`, `comparator`, `magnitude` | Compared against a statistic of the reference cohort |
| `top_n_in_cohort` | `attribute`, `n`, `cohort` | Among the top n of the reference cohort |
| `bottom_n_in_cohort` | `attribute`, `n`, `cohort` | Among the bottom n of the reference cohort |

E-family operators generally cannot be completed by a single-patient SQL/ES table alone; they require an external cohort-statistics resource.

If the backend already has a precomputed field, for example `Measurement.bmi_percentile_for_age_and_sex`, it may be expressed with a B-family `compare` / `between`, with `attribute_mapping` and `cohort_mapping` specifying the reference standard from which that field derives. If a percentile must be computed at runtime from the patient's age, sex, or an external reference population, an E-family operator must be used. The binding MUST NOT disguise a condition that requires a dynamic cohort as an ordinary single-patient predicate.

### 7.F Text and Evidence

The F family is used to express findings from unstructured or semi-structured evidence. It serves not only pathology but also clinical records, imaging reports, pathology reports, genetic test reports, surgical records, device records, questionnaires, interviews, and patient reports. The Subject of an F-family operator MUST be `UnstructuredEvidence`.

The F family has two strength levels:

- `mentions`: the evidence text contains or mentions a concept, typically suitable for text indexing, recall, or weak evidence.
- `evidence_supports`: the evidence content supports, confirms, or records a clinical fact, typically requiring extraction, a structured report result, or human-review confirmation.

| op | Required parameters | Semantics |
|---|---|---|
| `mentions` | `text` or `concept` | The unstructured evidence mentions the specified content |
| `evidence_supports` | `concept` | The unstructured or semi-structured evidence supports the specified clinical fact |

`concept` is preferably written in the Clause-level field. `mentions` MAY hold in `operator.text` the surface phrase that must be matched directly by the text index; if the Clause `concept` and `operator.text` both exist, they must express the same finding, and one must not describe a disease while the other describes an unrelated keyword. `evidence_supports` must have a non-empty Clause `concept`.

The evidence source is expressed with `qualifier.source_modality`, for example `clinical_note`, `imaging`, `pathology`, `genetic_test`, `procedure_report`, `patient_report`, or `device_record`. The polarity of a text finding is expressed with `qualifier.polarity_of_finding`.

Humans and LLMs often write "CT-confirmed emphysema" as `Condition` + `confirmation_method: "CT scan"`. This is not a valid TECL form. The method layer may accept this human-friendly notation, but before generating TECL it must be converted to the F-family `UnstructuredEvidence.evidence_supports`. `Condition.state = "confirmed"` denotes only the diagnostic state; it does not indicate that the confirmation comes from imaging, pathology, or a report.

For example, the original text "biopsy-proven hepatocellular carcinoma" should not use a dedicated pathology operator but should be expressed as:

```json
{
  "id": "c1",
  "subject": "UnstructuredEvidence",
  "concept": "hepatocellular carcinoma",
  "operator": { "op": "evidence_supports" },
  "qualifier": {
    "source_modality": "pathology",
    "polarity_of_finding": "present"
  }
}
```

The original text "MRI shows brain metastases" can use the same TECL operator:

```json
{
  "id": "c1",
  "subject": "UnstructuredEvidence",
  "concept": "brain metastases",
  "operator": { "op": "evidence_supports" },
  "qualifier": {
    "source_modality": "imaging",
    "polarity_of_finding": "present"
  }
}
```

### 7.G Score and Composite Index

| op | Required parameters | Semantics |
|---|---|---|
| `score_threshold` | `scale`, `threshold`, `comparator` | A scale score satisfies a threshold |
| `composite_index` | `formula`, `comparator`, `threshold` | A composite index satisfies a threshold |
| `qualitative_classification` | `classification`, `value_set?` | A categorical grade or category matches |

Parameter constraints:

- `scale` is an open string, for example `ECOG`, `NYHA`, `Child-Pugh`, `MELD`; the specific scale interpretation is an external computability resource.
- `threshold` MUST be a `Quantity` or a comparable categorical value; if the scale direction determines the comparison semantics, it must be bound in an external computability resource.
- `comparator` normally draws from the closed set of §3.11. A scale stated as a range in the source text, such as "ECOG 0-2", is written with a `Range` threshold, and the reference implementation spells its comparator `between`; that spelling is a reference-implementation convention for the range form of this operator, not a member of the §3.11 comparator set.
- `formula` is the name of a composite index or a controlled formula identifier, not arbitrary executable code. The formula definition is an external computability resource.
- `classification` is the name of the grade or category to be judged. If `value_set` is used, it means the classification must fall within that set.

If the backend already has a precomputed field for a scale score, for example `Observation.ecog_score`, it may be expressed with a B-family `compare` / `between`, but an external computability resource such as `scale_mapping` or `attribute_mapping` must specify the scale direction, value range, and field source. If the original semantics depend on the scale, grade, or composite index itself, for example ECOG, NYHA, CTCAE, MELD, Child-Pugh, TECL SHOULD prefer the G family, to avoid dropping the scale direction and formula semantics into a plain numeric comparison.

Example:

```json
{
  "op": "score_threshold",
  "scale": "ECOG",
  "comparator": "<=",
  "threshold": { "number": 1, "unit": "1" }
}
```

### 7.H Non-computable Semantics

```json
{
  "op": "non_computable",
  "kind": "investigator_judgment",
  "rationale": "Appropriateness is determined by the treating physician."
}
```

| Field | Required | Description |
|---|---|---|
| `op` | MUST | Fixed as `non_computable` |
| `kind` | MUST | The non-computable type |
| `rationale` | MUST | A human-readable reason |
| `missing_info` | MAY | Missing information or an out-of-scope note |
| `suggested_evaluator` | MAY | The suggested reviewer role |

Recommended `kind`:

```text
"investigator_judgment"
| "clinically_significant_without_threshold"
| "ability"
| "willingness"
| "compliance"
| "protocol_defined"
| "underspecified"
| "requires_external_knowledge"
| "out_of_scope"
```

`non_computable` is the only review-placeholder operator in TECL. The binding MUST generate a human-review obligation and MUST NOT disguise it as an ordinary SQL/ES condition.

---

## 8. Conformance Constraints

Core constraints:

| ID | Constraint |
|---|---|
| C01 | The root must be a non-empty array of Criterion |
| C02 | A Criterion may contain only `polarity`, `logic_tree`, `clauses` |
| C03 | A Clause may contain only `id`, `subject`, `state`, `concept`, `operator`, `qualifier`, `coreference_group` |
| C04 | `datatype` is not a TECL field |
| C05 | Clause ids must be unique within the same Criterion |
| C06 | `logic_tree` must reference only Clause ids that exist within the same Criterion |
| C07 | Orphan clauses must not exist in TECL |
| C08 | `Subject` must belong to the closed enumeration |
| C09 | `state`, if present, must belong to the valid states of that Subject |
| C10 | `operator` must be an object containing a valid `op` |
| C11 | Operator parameters must conform to the required fields and type constraints defined by each A-H family |
| C12 | Expression functions may appear only in `ComparableExpr.fn` |
| C13 | Temporal relations may appear only in `qualifier.temporal.relation` |
| C14 | `compare` must contain `lhs`, `comparator`, `rhs` |
| C15 | `between` must contain `lhs`, `range` |
| C16 | `Range` and `IntegerRange` must contain at least one bound; if both bounds exist, their order must be valid |
| C17 | `TemporalConstraint` fields must conform to the relation-specific required/optional/prohibited rules |
| C18 | The `@ClauseId` of a `TimeRef` must reference a Clause that exists within the same Criterion |
| C19 | A `ValuePredicate` must use exactly one of the three forms compare, range, value_set, and must not contain `op` |
| C20 | The Subject of an F-family operator must be `UnstructuredEvidence` |
| C21 | `exists`, `count`, `evidence_supports` must have a non-empty `concept`; `mentions` must have a non-empty `concept` or `operator.text` |
| C22 | When `source_modality = "other"`, `source_modality_detail` must be non-empty |
| C23 | When `related_person.role = "other"`, `role_detail` must be non-empty |
| C24 | When `related_person` is present, it must contain `role`; `attribute` and `value`, if used for an attribute assertion, should appear as a pair |
| C25 | `non_computable` must contain a non-empty `kind` and `rationale` |
| C26 | The E-family `cohort` must conform to the `CohortDef` field constraints |
| C27 | Method-layer sugar fields or operators, such as `datatype`, `attribute_compare`, `lower_bound`, `IF`, `UNLESS`, must not appear in valid TECL |
| C28 | Non-eligibility inputs should not be encoded as a TECLDocument |

The constraints are normative requirements on a TECL document. The reference validator implements a decidable subset of them, and the boundary matters when reading the reliability numbers a validator produces, so it is stated exactly here.

**Fully machine-checked:** C01-C03, C05-C10, C14, C15, C20, C21, C22, C23, C25, and the structural part of C26 (an E-family operator must carry `cohort`).

**Partially machine-checked:**

| Constraint | Checked | Not checked |
|---|---|---|
| C04 | `datatype` as a clause field | `datatype` sitting inside an `operator`, a `qualifier`, or a `range` object |
| C11 | that every required operator field is present and neither `null` nor an empty string | the *type* of the value (`n: "two"`, `n_points: -3`, a `window` given as a string, `p` outside 1..99) and empty containers (`value_set: []`, `cohort: {}`, `predicate: {}`) |
| C12, C13 | that `operator.op` is one of the 33 TECL operators, so an expression function or temporal relation cannot be used *as* an operator | a stray `fn` or `relation` key sitting elsewhere inside an operator object |
| C16 | that a `between` range and a `count` range carry at least one bound, and that an `IntegerRange` bound is an integer | the ordering of the two bounds (`low: 9, high: 1` passes), the non-negativity of an `IntegerRange` bound, and bound presence in any other range-shaped parameter (a `score_threshold` threshold, a `stable_within` range, a `ValuePredicate` range) |
| C17 | the relation-specific required/optional/prohibited field table, when `relation` is present | a `TemporalExpression` with no `relation` key at all (including `{}`), the `exact_gap` versus `min_gap`/`max_gap` exclusivity, `min_gap <= max_gap`, and whether a `relative_to` string is a legal `TimeRef` |
| C24 | that `related_person` carries a legal `role` | the pairing of `attribute` with `value` |
| C27 | sugar appearing as a clause field or as an `operator.op` | sugar keys sitting inside an operator, a qualifier, or a range object |

**Not machine-checked:** the `logic_tree` arity rules when a child is `null` (a `NOT` with a null child, or a null among `AND`/`OR`/threshold-node children, all pass), the requirement that `concept` be a string rather than any non-empty value, the `window_direction` enumeration, the exclusion of booleans from `IntegerRange` bounds, empty containers where a required field is expected, extra keys inside a threshold-node payload, C18 (a `@ClauseId` in a `TimeRef` must resolve — the validator checks this for `logic_tree` references under C06, but not for temporal anchors), C19 (the `ValuePredicate` form rule), the internal field constraints of `CohortDef`, and the scope judgment of C28. The closed enumerations of `Certainty`, `Severity`, `FindingPolarity`, and `Duration.unit`, the requirement that a `Quantity` carry a `unit`, the comparator enumeration outside the `compare` operator, and the closed qualifier field list are likewise unenforced, so a document can be valid to the reference validator and still violate this specification. Validity as reported by the reference validator is therefore a lower bound on conformance, not a proof of it.

---

## 9. Backend Binding and Human Review

This section writes SQL for a relational backend and ES for a text-retrieval backend of the Elasticsearch kind. Binding TECL to either depends on a set of external computability resources:

- `concept_binding`: mapping from a concept to a code/value set.
- `attribute_mapping`: mapping from `AttributeRef.attr` to a database field or ES path.
- `unit_mapping`: unit normalization and ULN/LLN interpretation.
- `time_anchor_binding`: mapping from a TimeRef to a backend date field or execution parameter.
- `cohort_mapping`: the statistical source of an E-family cohort.
- `scale_mapping`: G-family scale, score direction, formula, and classification interpretation.
- `text_index_mapping`: mapping from F-family evidence to a text index.
- `review_policy`: the operators reserved for a person (Section 9.1).

The binding result should be classified as:

| Classification | Meaning |
|---|---|
| `backend_predicate` | Can be bound directly to SQL/ES queries (the reference implementation reports `backend_predicate_with_external_resources` for all bindable documents, since terminology and unit resources are always external) |
| `backend_predicate_with_external_resources` | Can be bound once external computability resources are available |
| `needs_external_cohort` | E-family or similar cohort statistics, requiring external statistics |
| `text_index_or_review` | F-family, requiring a text index or human review |
| `requires_review` | H-family, cannot be bound directly |
| `invalid` | Not valid TECL |

The binding MUST NOT swallow `requires_review` merely to "have a query to run".

The design goal is to keep the two-way responsibility clear: a condition that could originally be expressed in SQL/ES should, after passing through TECL, still be bindable to an equivalent predicate when the external computability resources are complete; a condition that could not originally be reliably bound should, after passing through TECL, become a readable, traceable human-review obligation rather than being disguised as an empty query or a loose filter.

### 9.1 Capability Profile and Admissibility Planning

A capability profile describes what the backends of a deployment can do. The profile is physical, while a TECL document describes what the criterion means. A profile has four parts:

- `backends` lists each backend with its engine, the operators it answers, the qualifier keys it can verify, the parameters it requires, and the values it may emit.
- `preference` orders the backends.
- `review_policy` reserves operators for a person. It always covers `non_computable`, and it may also reserve a subject and operator family, as for a willingness or investigator-judgment clause.
- `world` declares how absence is read. Under an open world, absent evidence gives `unknown`.

The admissibility planner takes an accepted TECL document and a capability profile and records, for every clause, which operators may answer it. An evidence action is a specific backend operator that is admissible for a clause. A clause that `review_policy` covers is routed to review. Any other clause receives its admissible evidence actions, or is marked `unknown` when no operator fits. When several actions are admissible, the planner records them all and does not choose among them by cost. The executor selects among them by the fixed order that `preference` declares.

Planning attaches annotations only. The criterion polarity, the logic tree, the clause identifiers, the clause fields, and the recorded source constraints stay fixed, so a change of profile changes the plan and leaves the logical query unchanged. By refinement stability (Section 2.6), a criterion already decided stays decided under a richer profile, provided the new profile keeps every decided clause value.

The reference binder in `tecl/backend_binding.py` works below this planner. It hard-codes a single profile and routes a clause that no rule matches to review, where a planner would mark it `unknown`.

---

## 10. End-to-end Examples

### 10.1 Age + Diagnosis

```json
[
  {
    "polarity": "inclusion",
    "logic_tree": { "AND": ["c1", "c2"] },
    "clauses": [
      {
        "id": "c1",
        "subject": "Person",
        "operator": {
          "op": "compare",
          "lhs": { "attr": "Person.age" },
          "comparator": ">=",
          "rhs": { "number": 18, "unit": "a" }
        }
      },
      {
        "id": "c2",
        "subject": "Condition",
        "state": "confirmed",
        "concept": "type 2 diabetes mellitus",
        "operator": { "op": "exists" }
      }
    ]
  }
]
```

### 10.2 Number of Prior Treatments

```json
[
  {
    "polarity": "inclusion",
    "logic_tree": "c1",
    "clauses": [
      {
        "id": "c1",
        "subject": "History",
        "concept": "prior chemotherapy regimen",
        "operator": {
          "op": "count",
          "range": {
            "low": 1,
            "high": 4,
            "low_inclusive": true,
            "high_inclusive": true
          }
        }
      }
    ]
  }
]
```

Note: this uses `History` + `count` and does not force an anchorless `before`. If the original text explicitly says "before first dose", a `qualifier.temporal` may be added.

### 10.3 Sentence-internal Negation

```json
[
  {
    "polarity": "inclusion",
    "logic_tree": { "NOT": "c1" },
    "clauses": [
      {
        "id": "c1",
        "subject": "Condition",
        "concept": "active infection",
        "operator": { "op": "exists" }
      }
    ]
  }
]
```

### 10.4 TECL Expression of a Conditional Threshold

Original text:

```text
For elderly subjects, SBP must be between 100 and 160 mmHg.
```

TECL:

```json
[
  {
    "polarity": "inclusion",
    "logic_tree": {
      "OR": [
        { "NOT": "c_elderly" },
        "c_sbp"
      ]
    },
    "clauses": [
      {
        "id": "c_elderly",
        "subject": "Person",
        "operator": {
          "op": "compare",
          "lhs": { "attr": "Person.age" },
          "comparator": ">=",
          "rhs": { "number": 65, "unit": "a" }
        }
      },
      {
        "id": "c_sbp",
        "subject": "Measurement",
        "concept": "systolic blood pressure",
        "operator": {
          "op": "between",
          "lhs": { "attr": "vital_signs.systolic_bp" },
          "range": {
            "low": { "number": 100, "unit": "mm[Hg]" },
            "high": { "number": 160, "unit": "mm[Hg]" }
          }
        }
      }
    ]
  }
]
```

The method layer may express this with `APPLIES_TO(c_elderly, c_sbp)`, but canonical TECL must be as above.

### 10.5 Non-computable Criterion

```json
[
  {
    "polarity": "exclusion",
    "logic_tree": "c1",
    "clauses": [
      {
        "id": "c1",
        "subject": "Condition",
        "concept": "clinically significant disease that increases study risk",
        "operator": {
          "op": "non_computable",
          "kind": "investigator_judgment",
          "rationale": "The criterion depends on clinical judgment without explicit thresholds."
        }
      }
    ]
  }
]
```

### 10.6 Evidence Source

Original text:

```text
Diagnosis of emphysema confirmed by CT scan.
```

TECL:

```json
[
  {
    "polarity": "inclusion",
    "logic_tree": "c1",
    "clauses": [
      {
        "id": "c1",
        "subject": "UnstructuredEvidence",
        "concept": "emphysema",
        "operator": { "op": "evidence_supports" },
        "qualifier": {
          "source_modality": "imaging",
          "polarity_of_finding": "present"
        }
      }
    ]
  }
]
```

The review UI may display this as "emphysema, confirmed by CT scan", but in TECL the evidence source still belongs to the F family.

### 10.7 K-of-M and Consecutive Measurements

Original text:

```text
At least two of the following must be present: fever, cough, dyspnea, or positive SARS-CoV-2 PCR test.
```

TECL:

```json
[
  {
    "polarity": "inclusion",
    "logic_tree": {
      "AT_LEAST_N_OF": {
        "n": 2,
        "of": ["c1", "c2", "c3", "c4"]
      }
    },
    "clauses": [
      {
        "id": "c1",
        "subject": "Condition",
        "state": "active",
        "concept": "fever",
        "operator": { "op": "exists" }
      },
      {
        "id": "c2",
        "subject": "Condition",
        "state": "active",
        "concept": "cough",
        "operator": { "op": "exists" }
      },
      {
        "id": "c3",
        "subject": "Condition",
        "state": "active",
        "concept": "dyspnea",
        "operator": { "op": "exists" }
      },
      {
        "id": "c4",
        "subject": "LabResult",
        "concept": "SARS-CoV-2 PCR",
        "operator": {
          "op": "in_value_set",
          "attribute": "LabResult.flag",
          "value_set": { "values": ["positive"] }
        }
      }
    ]
  }
]
```

### 10.8 Related Person

Original text:

```text
For males: no pregnant spouse or partner at screening.
```

TECL:

```json
[
  {
    "polarity": "inclusion",
    "logic_tree": {
      "OR": [
        { "NOT": "c1" },
        { "NOT": "c2" }
      ]
    },
    "clauses": [
      {
        "id": "c1",
        "subject": "Person",
        "operator": {
          "op": "in_value_set",
          "attribute": "Person.sex",
          "value_set": { "values": ["male"] }
        }
      },
      {
        "id": "c2",
        "subject": "Observation",
        "concept": "pregnancy",
        "operator": { "op": "exists" },
        "qualifier": {
          "temporal": {
            "relation": "at",
            "relative_to": "screening"
          },
          "related_person": {
            "role": "sexual_partner",
            "relationship": "spouse_or_partner"
          }
        }
      }
    ]
  }
]
```

Note: "For males" is an applicability condition, not "the patient must be male". Therefore the TECL uses `OR(NOT male, NOT partner_pregnant)`. If a separate criterion requires enrolling only males, that criterion should be expressed on its own and must not be smuggled in through this sentence.

---

## 11. Whitelist of Reasonable Language-related Sugar

The sugar listed in this chapter is closely related to the TECL language but is **not TECL syntax**. The table names the variants a writer may rely on; the reference canonicalizer accepts a wider set of spellings than it lists, so acceptance by that implementation is not evidence that a spelling is sanctioned here. It belongs only to the method-layer LLM drafts and canonicalizer. All sugar MUST be deterministically converted into the valid TECL defined earlier; when conversion is impossible, an error or review warning must be raised.

| Sugar category | Acceptable surface notation | TECL target |
|---|---|---|
| Root wrapper | `{ "tecl": [...] }`, `{ "criteria": [...] }` | Root array |
| Single Criterion | A single object containing exactly `polarity/logic_tree/clauses` | Wrapped as a single-element root array |
| Subject alias | `Patient`, `Medication`, `DiagnosticReport` | `Person`, `Drug`, `UnstructuredEvidence`, etc. |
| Logic AST | `{ "op": "AND", "children": [...] }` | `{ "AND": [...] }` |
| Logic ref | `{ "clause_id": "c1" }`, `{ "ref": "c1" }`, `{ "leaf": "c1" }`, `{ "id": "c1" }`, `{ "var": "c1" }` | `"c1"` |
| Logic wrapper | `{ "root": ... }`, `{ "type": "leaf", "ref": "c1" }`, `{ "operator": "AND", "operands": [...] }` | TECL `LogicTree` |
| K-of-M logic | `{ "type": "at_least", "count": 2, "children": [...] }` | `AT_LEAST_N_OF` |
| Missing simple logic | A single Clause with an empty `logic_tree` | `logic_tree: "c1"` |
| State alias | Controlled state near-synonyms such as `present`, `current`, `measured`, `completed`, `diagnosed`, `scheduled`, per Subject. `Drug` additionally maps `stable` to `active`, since `state` cannot express stability — the stability requirement itself belongs in a D-family operator (§7.D) | A valid `state` for that Subject. An unmappable `state` is reported by the validator unless a method-layer rewrite consumes it first — which happens on `Person`, on `UnstructuredEvidence`, on a `LabResult` state used as a value, and wherever a rewrite changes the clause's Subject (a `present`/`has` `Person` clause becoming an `Observation`, a `Person` score clause becoming a `Measurement`). Each such rewrite except the `UnstructuredEvidence` state drop carries its own warning tag |
| Comparator alias | `gte`, `lte`, `eq`, `ne`, `≥`, `≤`, `==` | `>=`, `<=`, `=`, `!=` |
| Operator string | `"operator": "exists"` | `operator: { "op": "exists" }` |
| Operator shortcut | `{ "op": "gte", "attribute": "Person.age", "value": 18 }` | `compare` |
| Attribute compare | an operator object `{"op": "attribute_compare", "attribute": ..., "comparator": ..., "value": ...}` | `compare(lhs.attr, comparator, rhs)` |
| Attribute between | an operator object `{"op": "attribute_between", "attribute": ..., "low": ..., "high": ...}` | `between(lhs.attr, range)` |
| Range alias | `lower`, `upper`, `min`, `max`, `lower_bound`, `upper_bound` | `low`, `high` |
| Literal value | `rhs: 18`, `rhs: "18 years"` | `Quantity` or raw review |
| Presence alias | `present`, `is_present`, `has` (as `operator.op`) | `exists` |
| Absence alias | `absent`, `not_present`, `not_exists`, `not_found`, `none` (as `operator.op`) | `exists`, with the clause reference wrapped in `NOT` in the logic tree. The rewrite assumes positive scope: under an enclosing `NOT` the two negations do not compose, so prefer writing `exists` with explicit logic-tree negation |
| Logic-tree leaf text | a free-text or `{"non_computable": "..."}` leaf inside the `of` list of a threshold node | materialized as an `Observation` clause with `exists`; a review-only leaf does **not** survive as `non_computable`, so write it as a clause instead |
| Evidence alias | `biopsy_proven`, `pathology_confirmed`, `imaging_confirmed`, `MRI_shows` | `evidence_supports` + `qualifier.source_modality` |
| Evidence source phrase | a clause-level `confirmation_method: "CT scan"` | `qualifier.source_modality` on the clause as written; promoting the clause to the F family is **not** automatic and remains the method layer's job (§7.F) |
| Scale/cohort phrase | a `scale` name on an operator the model already chose as `score_threshold` | the named scale is normalized; a scale or cohort phrase left in `concept` is **not** promoted to the G or E family |
| Clause-level review | `non_computable: {...}` | `operator.op = "non_computable"` |
| Temporal alias | `prior_to`, `following` | `before`, `after` |
| Temporal object | `relative_to: { "time_ref": "screening" }`, `"#c1"` | `relative_to: "screening"`, `"@c1"` |
| Duration alias | `{ "value": 30, "unit": "d" }` | `{ "number": 30, "unit": "day" }` |
| Temporal status | `current`, `past` (per Subject, via the state aliases) | a valid `state`. `previous`, `preoperative`, `during study` and the like are **not** rewritten and fail validation on every Subject except `Person`, where the state is dropped |
| Concept object | `{ "text": "diabetes", "code": "..." }` | `concept: "diabetes"` + a terminology-binding resource |
| Related person alias | `relationship`, `spouse_or_partner`, `parent_guardian`, `donor`, `first_degree_relative` | `qualifier.related_person` or `FamilyHistory` |

The reference canonicalizer implements the table above, and more besides. It does **not** rewrite the following, which the validator therefore rejects; a method layer that wants to accept them must convert them before calling the canonicalizer:

- `IF` / `UNLESS` / `APPLIES_TO` in a logic tree, whether as a node key or as a call string. The Boolean encodings of Section 6.2 have to be written out.
- Clause-level review wrappers such as `review: {...}` or `computability: "requires_review"`; use `operator.op = "non_computable"`.
- Annotation metadata such as `source_text`, `span`, `rationale` on a clause. These are not TECL fields and are rejected rather than stripped.
- Modality phrases that are not `SourceModality` values, for example `histology_or_cytology`.

Disallowed sugar:

- Any free-form JSON schema, for example treating `{id,type,section,text,clause}` as a Criterion.
- Any newly added `operator.op`.
- Placing a temporal word into `operator.op`.
- Placing an expression function into `operator.op`.
- Treating `state` as an attribute type or value type.
- Emitting a valid JSON object that lacks `polarity/logic_tree/clauses`.
