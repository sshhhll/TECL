# TECL: A Backend-Agnostic Query Language for Clinical Trial Eligibility Criteria

TECL (Trial Eligibility Criteria Language) is an intermediate query representation for clinical-trial eligibility criteria. A language model translates a criterion once into a TECL document, a logical query that does not depend on the backend executing it, and the document is bound afterwards to an execution engine such as a SQL database. This repository holds the language definition and its reference implementation.

## Files

- `docs/TECL_Language_Specification.md` — normative definition of the language: data model, JSON syntax, closed enumerations, conformance constraints, four-valued semantics, capability-profile format.
- `docs/TECL_Canonical_Examples.md` — real eligibility criteria paired with their canonical TECL.
- `docs/Text2TECL_Method.md` — how the translation stage works: schema card, source obligations, generation and repair.
- `tecl/tecl_core_runtime.py` — the language runtime: schema constants, deterministic canonicalizer, validator. No LLM calls; `backend_binding.py` and `four_valued_logic.py` are standalone and do not import it.
- `tecl/text2tecl.py` — translates eligibility text into canonical TECL through an OpenAI-compatible API, with validator-guided repair.
- `tecl/backend_binding.py` — flattens a document into per-clause units, assigns each a list of candidate evidence routes, and emits OMOP-style SQL and FHIR-style search templates for the clauses that bind.
- `tecl/four_valued_logic.py` — combines per-clause outcomes (`true`, `false`, `unknown`, `requires_review`) into a criterion value and a document value.

Nothing needs installing: `text2tecl.py` loads `tecl_core_runtime.py` from beside it.

## Translate eligibility text into TECL

```bash
python3 tecl/text2tecl.py --api-key sk-... --model gpt-4.1-mini \
  --text "Inclusion criterion: Age >= 18 years and ECOG performance status <= 2."
```

Any OpenAI-compatible endpoint works; `--api-base`, `--api-key` and `--model` default to `OPENAI_BASE_URL`, `OPENAI_API_KEY` and `OPENAI_MODEL`. The input text must carry its own `Inclusion criterion:` / `Exclusion criterion:` scope, since that is where `polarity` comes from. Use `--samples-jsonl` for a batch of `{id, text}` records, or `--sample-ids` for a built-in sample.

## Route clauses to a backend

Binding is deterministic and calls no model. The demo prints the routes, the retrieval query and the SQL/FHIR templates for a small document:

```bash
python3 tecl/backend_binding.py
```

## Evaluate a criterion's logic tree

Composition is deterministic too. The demo prints worked examples with their expected values, then checks the semantics over every four-valued assignment of a set of trees:

```bash
python3 tecl/four_valued_logic.py
```

## Validate a TECL document

```python
import sys; sys.path.insert(0, "tecl")
import tecl_core_runtime as tecl

doc = [{"polarity": "inclusion", "logic_tree": "c1", "clauses": [
    {"id": "c1", "subject": "Person", "operator": {
        "op": "compare", "lhs": {"attr": "Person.age"},
        "comparator": ">=", "rhs": {"number": 18, "unit": "a"}}}]}]

canonical, warnings = tecl.canonicalize(doc)     # equivalence-preserving rewrites, plus the
ok, errors = tecl.validate(canonical)            # documented exceptions; see the method doc
print(ok, errors, tecl.classify_compile(canonical, ok))
```

## Requirements

Python 3.10+ and the standard library; the `openai` package is used for the translation stage when it is installed.

## License

Apache License 2.0; see `LICENSE`.
