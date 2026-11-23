# TECL Canonical Examples

This document is the canonical example set for the TECL language. Every criterion is real, taken from public eligibility corpora, and every JSON block is a canonical TECL `Criterion` as defined in `TECL_Language_Specification.md`; the enclosing document array is omitted so each example stands alone. Examples 1 and 2 are two criteria from the same source record.

Each example gives its provenance in the source corpus, the source criterion quoted verbatim together with the inclusion/exclusion section it came from (the section is what `polarity` is recovered from), the canonical TECL criterion, and two notes — "How to read it" on the representation and "Execution implication" on how the clauses would reach a backend or a reviewer. A criterion is quoted as it appears in the source record, including its original spelling and punctuation.

The `source_dataset`, `source_nct_id` and `split` fields identify where the criterion came from; they are not part of TECL. A Clause uses only `id`, `subject`, `state`, `concept`, `operator`, `qualifier`, and `coreference_group`.

The JSON is reproduced as the pipeline produced it, so a few units appear in their everyday spelling (`mmHg`) rather than the UCUM spelling the specification asks for (`mm[Hg]`); the specification is normative on that point, and the reference validator does not enforce unit spelling.

## Example 1. Exclusion with local residual judgment and OR logic

**Provenance.** `source_dataset=CHIA; source_nct_id=NCT00050349; split=train`

**Source criterion** (`Exclusion criterion:` section). "Patients with symptomatic CNS metastases or leptomeningeal involvement"

**Canonical TECL criterion.**

```json
{
  "clauses": [
    {
      "concept": "central nervous system metastases",
      "id": "c1",
      "operator": {
        "op": "exists"
      },
      "subject": "Condition"
    },
    {
      "concept": "symptomatic status of central nervous system metastases",
      "id": "c2",
      "operator": {
        "kind": "clinically_significant_without_threshold",
        "op": "non_computable",
        "rationale": "The text excludes symptomatic CNS metastases, but symptom attribution and clinical significance are not threshold-defined in the selected text."
      },
      "subject": "Observation"
    },
    {
      "concept": "leptomeningeal involvement",
      "id": "c3",
      "operator": {
        "op": "exists"
      },
      "subject": "Condition"
    }
  ],
  "logic_tree": {
    "OR": [
      {
        "AND": [
          "c1",
          "c2"
        ]
      },
      "c3"
    ]
  },
  "polarity": "exclusion"
}
```

**How to read it.** This example shows that exclusion polarity is not equivalent to sentence-internal negation. CNS metastases is a structured Condition; the symptomatic status is split out into an H-family non_computable because the original text gives no executable threshold; leptomeningeal involvement is another Condition. The logic_tree is an OR in which CNS metastases triggers its branch only when it is satisfied together with the symptomatic residual judgment.

**Execution implication.** The two `exists` clauses over `Condition` become structured presence checks once their diagnosis concepts are bound to terminology. The H-family `non_computable` clause has no automatic backend route and is reserved for a human reviewer. The OR logic keeps both paths inside one Criterion. Under the four-valued semantics the review requirement still reaches the criterion value whenever the decided clauses leave the outcome open; it stops mattering only once they already force it, for example when leptomeningeal involvement alone triggers the exclusion.

## Example 2. Unless-style exception expressed as Boolean logic

**Provenance.** `source_dataset=CHIA; source_nct_id=NCT00050349; split=train`

**Source criterion** (`Exclusion criterion:` section). "Patients with known brain metastases, unless these metastases have been treated and/or have been stable for at least six months prior to study start."

**Canonical TECL criterion.**

```json
{
  "clauses": [
    {
      "concept": "brain metastases",
      "id": "c1",
      "operator": {
        "op": "exists"
      },
      "qualifier": {
        "certainty": "definite"
      },
      "subject": "Condition"
    },
    {
      "concept": "brain metastasis treatment",
      "id": "c2",
      "operator": {
        "op": "exists"
      },
      "state": "performed",
      "subject": "Procedure"
    },
    {
      "concept": "brain metastasis stability",
      "id": "c3",
      "operator": {
        "attribute": "Observation.value",
        "op": "stable_within",
        "window": {
          "number": 6,
          "unit": "month"
        }
      },
      "qualifier": {
        "temporal": {
          "relation": "within",
          "relative_to": "study_enrollment",
          "window": {
            "number": 6,
            "unit": "month"
          },
          "window_direction": "before"
        }
      },
      "subject": "Observation"
    }
  ],
  "logic_tree": {
    "AND": [
      "c1",
      {
        "NOT": {
          "OR": [
            "c2",
            "c3"
          ]
        }
      }
    ]
  },
  "polarity": "exclusion"
}
```

**How to read it.** This example shows that "unless" is not a TECL core node but is rewritten into AND(c1, NOT(OR(c2,c3))). c1 denotes known brain metastases; c2 denotes already treated; c3 uses stable_within to denote 6 months of stability, bound in qualifier.temporal to before study start. SQL can execute c1/c2/c3 when the corresponding event fields exist, but TECL preserves the scope of the exception.

**Execution implication.** The `exists` clauses over `Condition` and `Procedure` bind to structured presence checks once their concepts are mapped. The D-family `stable_within` clause needs a dated measurement series and an external notion of stability, evaluated by TECL's temporal layer over retrieved events. The `NOT`/`OR` structure preserves the scope of the exception rather than flattening it into the enclosing conjunction.

## Example 3. Conditional laboratory thresholds

**Provenance.** `source_dataset=CHIA; source_nct_id=NCT00050349; split=train`

**Source criterion** (`Inclusion criterion:` section). "The patient has no major impairment of renal or hepatic function, as defined by the following laboratory parameters: total bilirubin <1.5 X ULN; AST, ALT<2.5X ULN (<5 X ULN if liver metastases are present)"

**Canonical TECL criterion.**

```json
{
  "clauses": [
    {
      "concept": "total bilirubin",
      "id": "c1",
      "operator": {
        "comparator": "<",
        "lhs": {
          "attr": "LabResult.value"
        },
        "op": "compare",
        "rhs": {
          "number": 1.5,
          "relative_to": "ULN",
          "unit": "1"
        }
      },
      "subject": "LabResult"
    },
    {
      "concept": "liver metastases",
      "id": "c2",
      "operator": {
        "op": "exists"
      },
      "subject": "Condition"
    },
    {
      "concept": "AST",
      "id": "c3",
      "operator": {
        "comparator": "<",
        "lhs": {
          "attr": "LabResult.value"
        },
        "op": "compare",
        "rhs": {
          "number": 2.5,
          "relative_to": "ULN",
          "unit": "1"
        }
      },
      "subject": "LabResult"
    },
    {
      "concept": "ALT",
      "id": "c4",
      "operator": {
        "comparator": "<",
        "lhs": {
          "attr": "LabResult.value"
        },
        "op": "compare",
        "rhs": {
          "number": 2.5,
          "relative_to": "ULN",
          "unit": "1"
        }
      },
      "subject": "LabResult"
    },
    {
      "concept": "AST",
      "id": "c5",
      "operator": {
        "comparator": "<",
        "lhs": {
          "attr": "LabResult.value"
        },
        "op": "compare",
        "rhs": {
          "number": 5,
          "relative_to": "ULN",
          "unit": "1"
        }
      },
      "subject": "LabResult"
    },
    {
      "concept": "ALT",
      "id": "c6",
      "operator": {
        "comparator": "<",
        "lhs": {
          "attr": "LabResult.value"
        },
        "op": "compare",
        "rhs": {
          "number": 5,
          "relative_to": "ULN",
          "unit": "1"
        }
      },
      "subject": "LabResult"
    }
  ],
  "logic_tree": {
    "AND": [
      "c1",
      {
        "OR": [
          {
            "AND": [
              {
                "NOT": "c2"
              },
              "c3",
              "c4"
            ]
          },
          {
            "AND": [
              "c2",
              "c5",
              "c6"
            ]
          }
        ]
      }
    ]
  },
  "polarity": "inclusion"
}
```

**How to read it.** This example shows conditional thresholds: bilirubin must be <1.5 ULN; the AST/ALT threshold depends on whether liver metastases are present. TECL uses c2 to denote liver metastases and then expresses two branches in the logic_tree: when there are no liver metastases, AST/ALT <2.5 ULN; when liver metastases are present, AST/ALT <5 ULN.

**Execution implication.** The `exists` clause over `Condition` binds to a structured presence check, and the `compare` clauses over `LabResult` bind to numeric predicates once the laboratory concept and its unit are mapped. Every clause here is structured, so the whole Criterion can reach SQL or FHIR execution once terminology and units are supplied; the conditional structure decides which threshold applies.

## Example 4. Exception list for prior or concomitant malignancy

**Provenance.** `source_dataset=CHIA; source_nct_id=NCT00061308; split=train`

**Source criterion** (`Exclusion criterion:` section). "Concomitant or previous malignancies with the exception of adequately treated basal cell or squamous cell skin cancer, in situ cervical cancer, incidental carcinoid, or other cancer from which the patient has been disease free for 5 years."

**Canonical TECL criterion.**

```json
{
  "clauses": [
    {
      "concept": "concomitant malignancy",
      "coreference_group": "g1",
      "id": "c1",
      "operator": {
        "op": "exists"
      },
      "subject": "Condition"
    },
    {
      "concept": "previous malignancy",
      "coreference_group": "g1",
      "id": "c2",
      "operator": {
        "op": "exists"
      },
      "state": "historical",
      "subject": "Condition"
    },
    {
      "concept": "basal cell skin cancer",
      "coreference_group": "g1",
      "id": "c3",
      "operator": {
        "op": "exists"
      },
      "subject": "Condition"
    },
    {
      "concept": "squamous cell skin cancer",
      "coreference_group": "g1",
      "id": "c4",
      "operator": {
        "op": "exists"
      },
      "subject": "Condition"
    },
    {
      "concept": "cervical cancer in situ",
      "coreference_group": "g1",
      "id": "c5",
      "operator": {
        "op": "exists"
      },
      "subject": "Condition"
    },
    {
      "concept": "incidental carcinoid",
      "coreference_group": "g1",
      "id": "c6",
      "operator": {
        "op": "exists"
      },
      "subject": "Condition"
    },
    {
      "concept": "adequate treatment of exception malignancy",
      "coreference_group": "g1",
      "id": "c7",
      "operator": {
        "kind": "clinically_significant_without_threshold",
        "op": "non_computable",
        "rationale": "Adequate treatment of the listed exception malignancies is not defined by objective criteria in the selected text."
      },
      "subject": "Observation"
    },
    {
      "concept": "other cancer",
      "coreference_group": "g2",
      "id": "c8",
      "operator": {
        "op": "exists"
      },
      "subject": "Condition"
    },
    {
      "concept": "disease-free interval from other cancer",
      "coreference_group": "g2",
      "id": "c9",
      "operator": {
        "duration": {
          "number": 5,
          "unit": "year"
        },
        "op": "duration_at_least"
      },
      "subject": "Observation"
    }
  ],
  "logic_tree": {
    "AND": [
      {
        "OR": [
          "c1",
          "c2"
        ]
      },
      {
        "NOT": {
          "OR": [
            {
              "AND": [
                {
                  "OR": [
                    "c3",
                    "c4",
                    "c5",
                    "c6"
                  ]
                },
                "c7"
              ]
            },
            {
              "AND": [
                "c8",
                "c9"
              ]
            }
          ]
        }
      }
    ]
  },
  "polarity": "exclusion"
}
```

**How to read it.** This example shows an exception list within an exclusion criterion. c1/c2 are concomitant or previous malignancy; c3-c6 are the cancer types allowed as exceptions; c7 is the local non_computable for adequate treatment; c8/c9 express other cancer disease-free for 5 years. The logic_tree combines "has a malignancy" with "does not satisfy any exception", avoiding crudely writing the whole sentence as a single exists or a single non_computable.

**Execution implication.** The `exists` clauses bind to structured presence checks, while the C-family `duration_at_least` clause needs a dated history and TECL's temporal evaluation. The H-family `non_computable` judgment is reserved for a reviewer. The exception logic keeps the computable and review-only parts in the same Criterion, so the review item is carried into evaluation rather than dropped at translation time.

## Example 5. N consecutive values

**Provenance.** `source_dataset=CHIA; source_nct_id=NCT02348918; split=train`

**Source criterion** (`Exclusion criterion:` section). "Uncontrolled hypertension defined as systolic >180 mmHg or > 160 mmHg on 2 consecutive measurements or diastolic > 100 mmHg on optimal medical regimen" (the source block continues with a separate HbA1c criterion, which this Criterion does not cover)

**Canonical TECL criterion.**

```json
{
  "clauses": [
    {
      "concept": "systolic blood pressure",
      "id": "c1",
      "operator": {
        "comparator": ">",
        "lhs": {
          "attr": "vital_signs.systolic_bp"
        },
        "op": "compare",
        "rhs": {
          "number": 180,
          "unit": "mmHg"
        }
      },
      "subject": "Measurement"
    },
    {
      "concept": "systolic blood pressure",
      "id": "c2",
      "operator": {
        "attribute": "vital_signs.systolic_bp",
        "n": 2,
        "op": "n_consecutive_values",
        "predicate": {
          "comparator": ">",
          "rhs": {
            "number": 160,
            "unit": "mmHg"
          }
        }
      },
      "subject": "Measurement"
    },
    {
      "concept": "diastolic blood pressure",
      "id": "c3",
      "operator": {
        "comparator": ">",
        "lhs": {
          "attr": "vital_signs.diastolic_bp"
        },
        "op": "compare",
        "rhs": {
          "number": 100,
          "unit": "mmHg"
        }
      },
      "subject": "Measurement",
      "coreference_group": "g_diastolic_bp_optimal_regimen"
    },
    {
      "concept": "optimal medical regimen status",
      "id": "c4",
      "operator": {
        "kind": "investigator_judgment",
        "op": "non_computable",
        "rationale": "Optimal medical regimen is not defined by a treatment list, dose, duration, or adherence threshold in the criterion."
      },
      "subject": "Observation",
      "coreference_group": "g_diastolic_bp_optimal_regimen"
    }
  ],
  "logic_tree": {
    "OR": [
      "c1",
      "c2",
      {
        "AND": [
          "c3",
          "c4"
        ]
      }
    ]
  },
  "polarity": "exclusion"
}
```

**How to read it.** This example shows n_consecutive_values. The ">160 mmHg on 2 consecutive measurements" in the original text is not an ordinary one-off compare; TECL uses n_consecutive_values in c2 to denote satisfying the threshold on two consecutive occasions. c4 still retains non_computable because judging the optimal medical regimen depends on an external treatment-adequacy standard.

**Execution implication.** The `compare` clause over `Measurement` binds to a numeric predicate, but the D-family `n_consecutive_values` clause needs an ordered measurement series evaluated by TECL's sequence layer, and the H-family `non_computable` regimen judgment is reserved for a reviewer. The coreference group on the diastolic-pressure clause and the regimen judgment ties those two to the same episode, so the judgment is not satisfied by an unrelated regimen note.

## Example 6. Cohort-relative percentile and predicted adult height

**Provenance.** `source_dataset=CHIA; source_nct_id=NCT02137538; split=train`

**Source criterion** (`Inclusion criterion:` section). "Current height less than 5th percentile AND/OR Predicted adult height (based on bone age) more than 10 cm below target height (mid parental height) Evidence of puberty: physical signs and serum luteinizing hormone > 0.3 IU/L and testosterone > 15 ng/dl"

**Canonical TECL criterion.**

```json
{
  "clauses": [
    {
      "concept": "height at or above 5th percentile",
      "id": "c1",
      "operator": {
        "attribute": "Measurement.value",
        "cohort": {
          "type": "external_reference",
          "reference_name": "age-sex height reference cohort"
        },
        "op": "percentile_in_cohort",
        "p": 5
      },
      "subject": "Measurement"
    },
    {
      "concept": "predicted adult height deficit below target height",
      "id": "c2",
      "operator": {
        "comparator": ">",
        "lhs": {
          "attr": "Measurement.value"
        },
        "op": "compare",
        "rhs": {
          "number": 10,
          "unit": "cm"
        }
      },
      "qualifier": {
        "source_modality": "other",
        "source_modality_detail": "bone-age prediction and mid-parental target-height calculation"
      },
      "subject": "Measurement"
    },
    {
      "concept": "physical signs of puberty",
      "id": "c3",
      "operator": {
        "op": "exists"
      },
      "subject": "Observation"
    },
    {
      "concept": "serum luteinizing hormone",
      "id": "c4",
      "operator": {
        "comparator": ">",
        "lhs": {
          "attr": "LabResult.value"
        },
        "op": "compare",
        "rhs": {
          "number": 0.3,
          "unit": "[IU]/L"
        }
      },
      "subject": "LabResult"
    },
    {
      "concept": "serum testosterone",
      "id": "c5",
      "operator": {
        "comparator": ">",
        "lhs": {
          "attr": "LabResult.value"
        },
        "op": "compare",
        "rhs": {
          "number": 15,
          "unit": "ng/dL"
        }
      },
      "subject": "LabResult"
    }
  ],
  "logic_tree": {
    "AND": [
      {
        "OR": [
          {
            "NOT": "c1"
          },
          "c2"
        ]
      },
      "c3",
      "c4",
      "c5"
    ]
  },
  "polarity": "inclusion"
}
```

**How to read it.** This example shows an E-family cohort-relative operator. A current height below the 5th percentile is not a single-patient static field unless the backend has already precomputed it; TECL uses percentile_in_cohort to make explicit that the condition depends on an age/sex height reference cohort. The difference between predicted adult height and target height is expressed with compare, and puberty evidence is expressed by combining exists with lab compares.

**Execution implication.** The `exists` and `compare` clauses bind to structured checks, but the E-family `percentile_in_cohort` clause is cohort-relative: it compares the patient against an external reference population rather than a per-patient field, so this Criterion cannot be answered by structured matching alone and requires cohort statistics.

## Example 7. Continuous therapy with interruption constraints

**Provenance.** `source_dataset=TrialGPT; source_nct_id=NCT02155985; split=test`

**Source criterion** (`Inclusion criterion:` section). "Currently on continuous ART for ≥48 weeks prior to study entry. NOTE: This is defined as continuous active therapy with no treatment interruption longer than 7 consecutive days and a total duration off-treatment of no more than 14 days during the 48 weeks prior to entry."

**Canonical TECL criterion.**

```json
{
  "clauses": [
    {
      "concept": "antiretroviral therapy",
      "coreference_group": "g1",
      "id": "c1",
      "operator": {
        "duration": {
          "number": 48,
          "unit": "week"
        },
        "op": "continuous_for",
        "max_gap": {
          "number": 7,
          "unit": "day"
        }
      },
      "qualifier": {
        "temporal": {
          "relation": "within",
          "relative_to": "study_enrollment",
          "window": {
            "number": 48,
            "unit": "week"
          },
          "window_direction": "before"
        }
      },
      "state": "active",
      "subject": "Drug"
    },
    {
      "concept": "antiretroviral therapy interruption",
      "coreference_group": "g1",
      "id": "c2",
      "operator": {
        "event": "self",
        "op": "no_interruption_longer_than",
        "max_gap": {
          "number": 7,
          "unit": "day"
        }
      },
      "qualifier": {
        "temporal": {
          "relation": "within",
          "relative_to": "study_enrollment",
          "window": {
            "number": 48,
            "unit": "week"
          },
          "window_direction": "before"
        }
      },
      "subject": "Observation"
    },
    {
      "concept": "antiretroviral therapy interruption total duration",
      "coreference_group": "g1",
      "id": "c3",
      "operator": {
        "duration": {
          "number": 14,
          "unit": "day"
        },
        "op": "duration_at_most"
      },
      "qualifier": {
        "temporal": {
          "relation": "within",
          "relative_to": "study_enrollment",
          "window": {
            "number": 48,
            "unit": "week"
          },
          "window_direction": "before"
        }
      },
      "subject": "Observation"
    }
  ],
  "logic_tree": {
    "AND": [
      "c1",
      "c2",
      "c3"
    ]
  },
  "polarity": "inclusion"
}
```

**How to read it.** This example shows C-family duration constraints. continuous_for denotes that ART lasts at least 48 weeks; no_interruption_longer_than uses the canonical parameter max_gap to denote that there can be no interruption longer than 7 days; duration_at_most denotes that the total off-treatment time does not exceed 14 days.

**Execution implication.** All three operators are C-family duration and episode constraints over `Drug` and `Observation`. They need a dated event history and TECL's temporal evaluation to check continuity, the maximum allowed interruption gap, and the total off-treatment window; a structured presence check alone cannot decide them.

## Example 8. Top-N cohort-relative risk

**Provenance.** `source_dataset=TrialGPT; source_nct_id=NCT04000074; split=dev`

**Source criterion** (`Inclusion criterion:` section). "Having sufficiently high estimated risk of future avoidable utilization to rank within the top 25,000 of the potentially eligible population"

**Canonical TECL criterion.**

```json
{
  "clauses": [
    {
      "id": "c1",
      "subject": "Measurement",
      "concept": "future avoidable utilization risk rank",
      "operator": {
        "op": "top_n_in_cohort",
        "attribute": "Measurement.value",
        "n": 25000,
        "cohort": {
          "type": "external_reference",
          "reference_name": "potentially eligible population ranked by estimated future avoidable utilization risk"
        }
      }
    }
  ],
  "logic_tree": "c1",
  "polarity": "inclusion"
}
```

**How to read it.** This example shows top_n_in_cohort. It is not an ordinary SQL WHERE condition unless an external source has already provided a risk ranking over the same potentially eligible population. TECL explicitly preserves the external_reference cohort so that the backend knows it requires an external cohort-ranking resource.

**Execution implication.** The E-family `top_n_in_cohort` clause is cohort-relative: it ranks the patient against an external reference population, so deciding it needs cohort statistics that a per-patient structured query or a text-retrieval hit cannot supply. The runtime reports this as the `needs_external_cohort` binding class; the coarse rule layer in `backend_binding.py` still offers such a clause its ordinary candidate routes, which the binder then reports as `operator_gap`.

## Cross-example coverage

| Design point | Examples |
|---|---|
| inclusion/exclusion polarity | 1-8 |
| AND/OR/NOT logic_tree | 1-7 |
| unless / exception scope | 2, 4 |
| numeric compare | 3, 5, 6 |
| ULN-relative thresholds | 3 |
| non_computable residual semantics | 1, 4, 5 |
| evidence source / text evidence | 6 (`source_modality`); the F-family operators themselves are shown in specification sections 7.F and 10.6 |
| n consecutive values | 5 |
| cohort-relative percentile/top-N | 6, 8 |
| continuous therapy and interruption windows | 7 |
