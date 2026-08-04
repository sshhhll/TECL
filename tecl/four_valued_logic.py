"""Four-valued logic evaluator for TECL criterion logic trees.

TECL (Trial Eligibility Criteria Language) represents each eligibility
criterion as a logic tree whose leaves are clause identifiers.  When a
patient record is checked against a criterion, every leaf clause is
assigned one of FOUR truth values:

    - ``true``            : the clause is established for this patient;
    - ``false``           : the clause is established to be violated;
    - ``unknown``         : the requirement is accepted but its evidence
                            is absent or not extractable under the
                            available backend;
    - ``requires_review`` : the requirement, such as consent or
                            investigator judgment, is reserved by the
                            deployment policy for a human reviewer -- it
                            is also undecided, but with higher severity
                            than ``unknown``.

``true`` and ``false`` are the *decided* values; ``unknown`` and
``requires_review`` are the *undecided* values, ordered by severity as
``unknown < requires_review``.  The join of two undecided values is the
higher-severity one.

Evaluation semantics (see :func:`eval_logic`):

The tree is evaluated compositionally, one operator at a time, over the
multiset of child values:

    - ``AND``  : ``false`` if any child is ``false``; ``true`` if every
      child is ``true``; otherwise the highest-severity undecided value
      among its undecided children.
    - ``OR``   : ``true`` if any child is ``true``; ``false`` if every
      child is ``false``; otherwise the highest-severity undecided value
      among its undecided children.
    - ``NOT``  : swaps ``true``/``false``; an undecided value passes
      through unchanged.
    - ``AT_LEAST_N_OF(n; ...)`` : ``true`` as soon as ``n`` children are
      ``true``; ``false`` as soon as too few non-``false`` children
      remain to reach ``n``; otherwise the highest-severity undecided
      value among its undecided children.  ``AND`` and ``OR`` are the
      ``n = m`` and ``n = 1`` special cases.
    - ``AT_MOST_N_OF`` / ``EXACTLY_N_OF`` : the analogous threshold
      rules (decided as soon as the decided children force the count
      comparison either way; otherwise the undecided join).

This gives the evaluator two conservativity properties.  First, a value
forced by the decided children is returned directly, so a decided result
never depends on an undecided leaf: resolving ``unknown`` or
``requires_review`` leaves later can never overturn a ``true``/``false``
verdict (refinement stability).  Second, an undecided review requirement
propagates as ``requires_review`` through every operator that its
subtree leaves undecided; it drops out only when the decided children
already force a subtree that contains it -- for example, when the other
branch of an ``OR`` is already satisfied -- so the review item no longer
affects the outcome.

With every leaf decided the semantics reduces to ordinary two-valued
Boolean logic (classical conservativity); :func:`bool_eval` and
:func:`completions_for` expose that classical layer.  Running this
module as a script prints worked examples with their expected values and
then checks the three properties, the undecided-value severity rule, and
rejection of malformed input, exhaustively over every four-valued
assignment of a small set of trees.

Supported logic-tree shapes (after :func:`normalize_logic`):

    "clause_id"                                       -- a leaf
    {"AND": [subtree, ...]}
    {"OR":  [subtree, ...]}
    {"NOT": subtree}
    {"AT_LEAST_N_OF": {"n": k, "of": [subtree, ...]}}
    {"AT_MOST_N_OF":  {"n": k, "of": [subtree, ...]}}
    {"EXACTLY_N_OF":  {"n": k, "of": [subtree, ...]}}

Canonical TECL writes the threshold payload with ``of`` and ``n``; the
child-list aliases ``children``/``clauses``/``items`` and the count
aliases ``threshold``/``at_least`` are tolerated so that pre-canonical
trees can also be evaluated.

This module is standalone: standard library only, no file or network I/O.
"""

from __future__ import annotations

import itertools
from typing import Any


# The four truth values of TECL clause outcomes; ``VALUES`` is the set a
# leaf assignment may draw from (anything else is rejected as malformed).
TRUTH = "true"
FALSE = "false"
UNKNOWN = "unknown"
REVIEW = "requires_review"
VALUES = [TRUTH, FALSE, UNKNOWN, REVIEW]

# The decided/undecided partition and the severity order over the
# undecided values: unknown < requires_review.
DECIDED = {TRUTH, FALSE}
UNDECIDED = {UNKNOWN, REVIEW}

# Threshold-node payload keys: canonical first, tolerated aliases after.
_CHILD_KEYS = ("of", "children", "clauses", "items")
_COUNT_KEYS = ("n", "threshold", "at_least")

# Threshold-node kinds.
_AT_LEAST = {"AT_LEAST_N_OF"}
_AT_MOST = {"AT_MOST_N_OF"}
_EXACTLY = {"EXACTLY_N_OF"}
_THRESHOLD = _AT_LEAST | _AT_MOST | _EXACTLY


def join(u1: str, u2: str) -> str:
    """Join of two undecided values: the higher-severity one.

    ``unknown < requires_review``, so the join is ``requires_review``
    exactly when either argument is ``requires_review``.
    """
    return REVIEW if REVIEW in (u1, u2) else UNKNOWN


def _threshold_children(value: Any) -> list[Any]:
    """Extract the child list of a threshold-node payload.

    Canonical TECL stores the children under ``of``; the tolerated
    aliases ``children``/``clauses``/``items`` are also accepted so the
    evaluator works on pre-canonical trees as well.  A payload carrying
    no child list at all is malformed and raises, rather than silently
    evaluating as a threshold over zero children.
    """
    if isinstance(value, dict):
        for key in _CHILD_KEYS:
            children = value.get(key)
            if isinstance(children, list):
                return children
    raise ValueError(f"Threshold node has no child list: {value!r}")


def _threshold_count(value: Any) -> int:
    """Extract the count ``n`` of a threshold-node payload.

    ``n`` is required by the language, so a payload without it is
    malformed and raises rather than defaulting to some threshold the
    document never stated.
    """
    if isinstance(value, dict):
        for key in _COUNT_KEYS:
            if value.get(key) is not None:
                # First key present wins; a non-integer there is malformed and
                # must not silently fall through to another alias, which would
                # evaluate the node against a threshold nobody wrote.
                n = value[key]
                if isinstance(n, int) and not isinstance(n, bool):
                    return n
                raise ValueError(f"Threshold count {key!r} is not an integer: {n!r}")
    raise ValueError(f"Threshold node has no integer count n: {value!r}")


def normalize_logic(node: Any) -> Any:
    """Normalize a logic tree node to canonical upper-case operator keys.

    Accepts operator keys in any case (``and``/``And``/``AND`` ...) and
    rewrites them to the canonical upper-case spelling, recursing into
    children.  Leaves (strings) and unrecognized shapes are returned
    unchanged, so normalization is a no-op on already-canonical trees.
    """
    if isinstance(node, dict) and len(node) == 1:
        key, value = next(iter(node.items()))
        upper = str(key).upper()
        if upper in {"AND", "OR"}:
            if not isinstance(value, list):
                return node
            return {upper: [normalize_logic(x) for x in value]}
        if upper in {"NOT"}:
            return {upper: normalize_logic(value)}
        if upper in _THRESHOLD:
            if isinstance(value, dict):
                payload = dict(value)
                for child_key in _CHILD_KEYS:
                    if isinstance(payload.get(child_key), list):
                        payload[child_key] = [normalize_logic(x) for x in payload[child_key]]
                        break
                return {upper: payload}
            return {upper: value}
    if isinstance(node, list):
        return [normalize_logic(x) for x in node]
    return node


def leaf_ids(node: Any) -> list[str]:
    """Collect the clause-id leaves of a logic tree, in traversal order.

    Duplicates are preserved (the same clause id may appear in several
    branches); callers that need the distinct set can dedupe.  Threshold
    nodes may store their children under ``of`` (canonical) or the
    tolerated aliases ``children``/``clauses``/``items``.  A node this
    module does not recognize contributes no leaves rather than raising;
    :func:`eval_logic` is where an unrecognized node is rejected.
    """
    node = normalize_logic(node)
    if isinstance(node, str):
        return [node]
    if isinstance(node, dict) and node:
        key, value = next(iter(node.items()))
        if key in {"AND", "OR"} and isinstance(value, list):
            out: list[str] = []
            for child in value:
                out.extend(leaf_ids(child))
            return out
        if key == "NOT":
            return leaf_ids(value)
        if key in _THRESHOLD:
            try:
                children = _threshold_children(value)
            except ValueError:
                return []
            out = []
            for child in children:
                out.extend(leaf_ids(child))
            return out
    return []


def bool_eval(node: Any, leaves: dict[str, bool]) -> bool:
    """Evaluate a logic tree under an ordinary two-valued assignment.

    ``leaves`` maps every clause id to a plain Boolean.  This is the
    classical layer of the semantics: with every leaf decided, the
    four-valued evaluation of :func:`eval_logic` coincides with this
    function (classical conservativity), and property tests use it to
    verify that coincidence.

    Raises ``ValueError`` on an unsupported node shape and ``KeyError``
    if a leaf id is missing from ``leaves`` -- both indicate a malformed
    input rather than a legitimate "unknown".
    """
    node = normalize_logic(node)
    if isinstance(node, str):
        return bool(leaves[node])
    if isinstance(node, dict) and node:
        key, value = next(iter(node.items()))
        if key in {"AND", "OR"}:
            if not isinstance(value, list):
                raise ValueError(f"{key} payload must be a list: {value!r}")
            return all(bool_eval(x, leaves) for x in value) if key == "AND" else any(
                bool_eval(x, leaves) for x in value)
        if key == "NOT":
            return not bool_eval(value, leaves)
        if key in _THRESHOLD:
            n = _threshold_count(value)
            count = sum(1 for child in _threshold_children(value) if bool_eval(child, leaves))
            if key in _AT_MOST:
                return count <= n
            if key in _EXACTLY:
                return count == n
            return count >= n
    raise ValueError(f"Unsupported bool logic: {node!r}")


def completions_for(leaves: dict[str, str]) -> list[dict[str, bool]]:
    """Enumerate all Boolean completions of a four-valued leaf assignment.

    ``leaves`` maps clause ids to one of the four TECL values.  Leaves
    valued ``true``/``false`` are pinned to the corresponding Boolean;
    leaves valued ``unknown``/``requires_review`` are "flexible" and
    take both False and True across the product.  The result is a list
    of 2^k plain Boolean assignments (k = number of flexible leaves),
    each covering every leaf id.

    This helper serves property tests: whenever :func:`eval_logic`
    returns a decided value, every completion of the leaves of that tree
    must agree with it (a decided result never depends on an undecided
    leaf).  Flexible leaves are ordered by sorted id, so the enumeration
    order is deterministic.
    """
    ids = sorted(leaves)
    flexible = [x for x in ids if leaves[x] in UNDECIDED]
    fixed = {x: (leaves[x] == TRUTH) for x in ids if x not in flexible}
    out: list[dict[str, bool]] = []
    for bits in itertools.product([False, True], repeat=len(flexible)):
        row = dict(fixed)
        row.update({leaf: bit for leaf, bit in zip(flexible, bits)})
        out.append(row)
    return out


def eval_logic(node: Any, leaves: dict[str, str]) -> tuple[str, dict[str, Any]]:
    """Evaluate a logic tree under four-valued leaf outcomes.

    ``leaves`` maps clause ids to one of the four TECL values; entries
    for ids that do not occur in the tree are ignored (the result
    depends only on the leaves of the tree).  Evaluation is
    compositional, operator by operator:

      - a value forced by the decided children is returned directly
        (one ``false`` child forces ``AND`` to ``false``, one ``true``
        child forces ``OR`` to ``true``, a threshold is decided as soon
        as the count comparison is settled either way);
      - if every child is decided, the operator returns its classical
        Boolean value;
      - otherwise the result is undecided and takes the highest-severity
        undecided value among the operator's undecided children
        (``unknown < requires_review``).

    Returns ``(result, summary)``.  ``summary`` reports the tree's leaf
    counts and, for trees with at most 12 undecided leaves, the Boolean
    completion counts (how many completions of the tree's own leaves
    evaluate True/False) -- useful for property tests such as "a decided
    result must have a unanimous completion set".

    Conservativity: a decided result is forced by the decided leaves
    alone, so later resolving an undecided leaf either way can never
    overturn it.  A ``requires_review`` leaf escalates every subtree it
    leaves undecided; it drops out only when a decided subtree already
    forces the branch that contains it.
    """
    result = _eval_node(normalize_logic(node), leaves)
    ids = leaf_ids(node)
    distinct = sorted(set(ids))
    undecided_ids = [i for i in distinct if leaves.get(i) in UNDECIDED]
    summary: dict[str, Any] = {
        "n_leaves": len(distinct),
        "n_undecided_leaves": len(undecided_ids),
    }
    if len(undecided_ids) <= 12:
        tree_leaves = {i: leaves[i] for i in distinct}
        comps = completions_for(tree_leaves)
        values = [bool_eval(node, c) for c in comps]
        summary["completion_true"] = sum(1 for v in values if v)
        summary["completion_false"] = sum(1 for v in values if not v)
        summary["n_completions"] = len(values)
    return result, summary


def _eval_node(node: Any, leaves: dict[str, str]) -> str:
    """Recursive core of :func:`eval_logic` (expects a normalized tree)."""
    if isinstance(node, str):
        value = leaves[node]
        if value not in VALUES:
            raise ValueError(f"Illegal leaf value for {node!r}: {value!r}")
        return value
    if isinstance(node, dict) and node:
        if len(node) != 1:
            raise ValueError(f"Logic node must have exactly one operator key: {node!r}")
        key, value = next(iter(node.items()))
        if key in {"AND", "OR"}:
            if not isinstance(value, list):
                raise ValueError(f"{key} payload must be a list: {value!r}")
            children = [_eval_node(x, leaves) for x in value]
            return _threshold_value(children, len(children) if key == "AND" else 1, "at_least")
        if key == "NOT":
            child = _eval_node(value, leaves)
            if child == TRUTH:
                return FALSE
            if child == FALSE:
                return TRUTH
            return child
        if key in _THRESHOLD:
            children = [_eval_node(x, leaves) for x in _threshold_children(value)]
            n = _threshold_count(value)
            if key in _AT_MOST:
                mode = "at_most"
            elif key in _EXACTLY:
                mode = "exactly"
            else:
                mode = "at_least"
            return _threshold_value(children, n, mode)
    raise ValueError(f"Unsupported logic node: {node!r}")


def _threshold_value(children: list[str], n: int, mode: str) -> str:
    """Four-valued threshold rule over a multiset of child values.

    ``at_least`` is the paper-style N-of-M operator (``AND`` and ``OR``
    are its ``n = m`` and ``n = 1`` cases): the count of ``true``
    children must reach ``n``.  It is decided as soon as the decided
    children force the comparison -- the ``true`` count reaches ``n``,
    or too few non-``false`` children remain to reach ``n``.  ``at_most``
    and ``exactly`` apply the same decide-as-soon-as-forced rule to
    ``count <= n`` and ``count == n``.  Any otherwise-undecided result
    takes the highest-severity undecided value among the undecided
    children (``unknown < requires_review``).
    """
    n_true = sum(1 for v in children if v == TRUTH)
    undecided = [v for v in children if v in UNDECIDED]
    n_possible = n_true + len(undecided)  # true count if every undecided resolved true
    if mode == "at_least":
        if n_true >= n:
            return TRUTH
        if n_possible < n:
            return FALSE
    elif mode == "at_most":
        if n_true > n:
            return FALSE
        if n_possible <= n:
            return TRUTH
    elif mode == "exactly":
        if n_true > n or n_possible < n:
            return FALSE
        if n_true == n and not undecided:
            return TRUTH
    else:  # pragma: no cover - internal misuse
        raise ValueError(f"Unknown threshold mode: {mode!r}")
    result = UNKNOWN
    for v in undecided:
        result = join(result, v)
    return result


def negate(value: str) -> str:
    """Four-valued NOT: swap true/false; pass an undecided value through."""
    if value == TRUTH:
        return FALSE
    if value == FALSE:
        return TRUTH
    return value


def document_value(criteria: list[tuple[str, str]]) -> str:
    """Four-valued eligibility value of a whole document.

    Implements the document lift: the eligibility value is the four-valued
    ``AND`` of the inclusion criterion values together with the ``NOT`` of
    each exclusion criterion value. Each input pair is
    ``(polarity, value)`` where ``polarity`` is ``"inclusion"`` or
    ``"exclusion"`` and ``value`` is the four-valued value of that
    criterion's logic tree (as returned by :func:`eval_logic`). An empty
    document is vacuously ``true``; a conforming TECL document is
    non-empty, so that case does not arise for valid input.

    A deployment policy maps the returned value to an action: ``true`` and
    ``false`` admit or reject, ``unknown`` flags missing evidence, and
    ``requires_review`` enters a review queue. The language fixes the
    value; the policy fixes the action.

    A polarity outside ``{"inclusion", "exclusion"}``, or a value outside
    the four truth values, raises: silently treating an unrecognized
    polarity as an inclusion would turn a triggered exclusion into an
    admission, and an unrecognized value would silently be counted as
    ``false``.
    """
    criteria = list(criteria)  # a one-shot iterable must not be consumed by the checks below
    for polarity, value in criteria:
        if not isinstance(polarity, str) or polarity not in ("inclusion", "exclusion"):
            raise ValueError(f"Illegal criterion polarity: {polarity!r}")
        if not isinstance(value, str) or value not in VALUES:
            raise ValueError(f"Illegal criterion value: {value!r}")
    args = [negate(value) if polarity == "exclusion" else value for polarity, value in criteria]
    return _threshold_value(args, len(args), "at_least")


if __name__ == "__main__":
    # Demonstration of the four-valued semantics.
    examples = [
        (
            "AND(a=true, b=unknown)",
            {"AND": ["a", "b"]},
            {"a": TRUTH, "b": UNKNOWN},
            UNKNOWN,  # the unknown leaf still swings the conjunction
        ),
        (
            "OR(a=true, b=unknown)",
            {"OR": ["a", "b"]},
            {"a": TRUTH, "b": UNKNOWN},
            TRUTH,  # one true child forces OR, despite the unknown leaf
        ),
        (
            "AND(a=true, r=requires_review)",
            {"AND": ["a", "r"]},
            {"a": TRUTH, "r": REVIEW},
            REVIEW,  # the review leaf is the only undecided child and it matters
        ),
        (
            "NOT(r=requires_review)",
            {"NOT": "r"},
            {"r": REVIEW},
            REVIEW,  # negation passes an undecided value through unchanged
        ),
        (
            "AND(OR(r=requires_review, b=true), c=unknown)",
            {"AND": [{"OR": ["r", "b"]}, "c"]},
            {"r": REVIEW, "b": TRUTH, "c": UNKNOWN},
            UNKNOWN,  # b forces the OR, so the review leaf drops out of a
            # decided subtree and only the unknown leaf reaches the AND
        ),
        (
            "AND(u=unknown, r=requires_review)",
            {"AND": ["u", "r"]},
            {"u": UNKNOWN, "r": REVIEW},
            REVIEW,  # the join of two undecided values is the higher severity
        ),
        (
            "AND(r=requires_review, u=unknown)",
            {"AND": ["r", "u"]},
            {"r": REVIEW, "u": UNKNOWN},
            REVIEW,  # ... in either order: the join is commutative
        ),
        (
            "AT_LEAST_N_OF(2; a=true, b=true, c=unknown)",
            {"AT_LEAST_N_OF": {"n": 2, "of": ["a", "b", "c"]}},
            {"a": TRUTH, "b": TRUTH, "c": UNKNOWN},
            TRUTH,  # two true children already reach the threshold
        ),
        (
            "NOT(a=true)",
            {"NOT": "a"},
            {"a": TRUTH},
            FALSE,  # negation of a decided child is the classical swap
        ),
        (
            "EXACTLY_N_OF(2; a=true, b=true, c=false)",
            {"EXACTLY_N_OF": {"n": 2, "of": ["a", "b", "c"]}},
            {"a": TRUTH, "b": TRUTH, "c": FALSE},
            TRUTH,  # exactly two true children, and none left undecided
        ),
        (
            "EXACTLY_N_OF(2; a=true, b=true, c=unknown)",
            {"EXACTLY_N_OF": {"n": 2, "of": ["a", "b", "c"]}},
            {"a": TRUTH, "b": TRUTH, "c": UNKNOWN},
            UNKNOWN,  # c decides whether the count stays at 2
        ),
        (
            "AT_LEAST_N_OF with a null n falling back to `threshold`",
            {"AT_LEAST_N_OF": {"n": None, "threshold": 2, "of": ["a", "b", "c"]}},
            {"a": TRUTH, "b": TRUTH, "c": FALSE},
            TRUTH,  # a null placeholder is not a stated count, so the alias applies
        ),
        (
            "AT_MOST_N_OF(1; a=true, b=false, c=unknown)",
            {"AT_MOST_N_OF": {"n": 1, "of": ["a", "b", "c"]}},
            {"a": TRUTH, "b": FALSE, "c": UNKNOWN},
            UNKNOWN,  # the unknown child decides whether the true count stays at 1
        ),
    ]
    checked = {"worked_examples": 0, "classical": 0,
               "completion": 0, "refinement": 0, "undecided_value": 0,
               "decisive": 0, "order": 0, "iterable_input": 0, "rejects_malformed": 0}
    failures: list[str] = []
    for label, tree, leaves, expected in examples:
        result, summary = eval_logic(tree, leaves)
        print(f"{label}")
        print(f"  tree    = {tree}")
        print(f"  leaves  = {leaves}")
        print(f"  result  = {result}  ({summary})")
        checked["worked_examples"] += 1
        if result != expected:
            failures.append(f"{label}: expected {expected}, got {result}")

    # Document lift (Definition 5): eligibility = AND of inclusion values
    # and NOT of each exclusion value.  These pin the polarity handling and
    # the severity order, which the property check below cannot see.
    documents = [
        ([("inclusion", TRUTH), ("inclusion", REVIEW), ("exclusion", FALSE)], REVIEW),
        ([("inclusion", TRUTH), ("exclusion", TRUTH)], FALSE),          # exclusion triggers
        ([("inclusion", TRUTH), ("exclusion", UNKNOWN)], UNKNOWN),      # undecided exclusion
        ([("inclusion", UNKNOWN), ("exclusion", REVIEW)], REVIEW),      # higher severity wins
        ([("inclusion", TRUTH)], TRUTH),
        ([], TRUTH),                                                    # vacuous
    ]
    print()
    for doc, expected in documents:
        got = document_value(doc)
        checked["worked_examples"] += 1
        print(f"document_value({doc}) = {got}")
        if got != expected:
            failures.append(f"document_value({doc}): expected {expected}, got {got}")

    # Property check of the three semantic properties, run exhaustively over
    # every four-valued assignment of the trees below:
    #   classical conservativity -- with every leaf decided, the result equals
    #     the ordinary Boolean value of the tree;
    #   ambiguous completion     -- a decided result agrees with every Boolean
    #     completion of the undecided leaves, so it is never manufactured;
    #   refinement stability     -- a decided result is unchanged by any
    #     reassignment of the undecided leaves.
    trees = [
        {"AND": ["a", {"NOT": {"OR": ["b", "c"]}}]},
        {"OR": [{"AND": ["a", "b"]}, {"NOT": "c"}]},
        {"AT_LEAST_N_OF": {"n": 2, "of": ["a", "b", "c"]}},
        {"AT_MOST_N_OF": {"n": 1, "of": ["a", "b", "c"]}},
        {"EXACTLY_N_OF": {"n": 2, "of": ["a", "b", {"NOT": "c"}]}},
    ]
    ids = ["a", "b", "c"]

    def check(condition: bool, kind: str, detail: str) -> None:
        # Failures are collected rather than asserted; the run ends with an
        # explicit SystemExit below, so `python -O` cannot turn the whole
        # check into a silent no-op the way a bare `assert` would.
        checked[kind] += 1
        if not condition:
            failures.append(f"{kind}: {detail}")

    for tree in trees:
        for values in itertools.product(VALUES, repeat=len(ids)):
            leaves = dict(zip(ids, values))
            result, _ = eval_logic(tree, leaves)
            if all(v in DECIDED for v in values):
                check(
                    (result == TRUTH) == bool_eval(tree, {i: leaves[i] == TRUTH for i in ids}),
                    "classical", f"{tree} under {leaves} gave {result}",
                )
            # Decisiveness, both directions: the result is decided exactly when
            # every Boolean completion of the undecided leaves agrees, and it
            # then equals that value.  This is what catches an operator that
            # forgets to decide as soon as its decided children force the
            # outcome -- soundness alone would let it return `unknown` forever.
            comps = completions_for(leaves)
            check(len(comps) == 2 ** sum(1 for i in ids if leaves[i] in UNDECIDED),
                  "decisive", f"completions_for({leaves}) returned {len(comps)} rows")
            agree = {bool_eval(tree, c) for c in comps}
            if len(agree) == 1:
                check(result == (TRUTH if agree.pop() else FALSE), "decisive",
                      f"{tree} under {leaves}: completions unanimous but result {result}")
            else:
                check(result in UNDECIDED, "decisive",
                      f"{tree} under {leaves}: completions disagree but result {result}")

            # Order independence: the operators are defined over the multiset of
            # child values, so permuting children cannot change the verdict.
            if isinstance(tree, dict):
                key, payload = next(iter(tree.items()))
                kids = payload if key in {"AND", "OR"} else (
                    payload.get("of") if isinstance(payload, dict) else None)
                if isinstance(kids, list) and len(kids) > 1:
                    for perm in itertools.permutations(kids):
                        shuffled = {key: list(perm)} if key in {"AND", "OR"} else {
                            key: {**payload, "of": list(perm)}}
                        check(eval_logic(shuffled, leaves)[0] == result, "order",
                              f"{tree} under {leaves} changed to {eval_logic(shuffled, leaves)[0]} when reordered")

            if result in UNDECIDED:
                # the undecided value must be one the leaves actually carry,
                # and requires_review must not be downgraded to unknown when a
                # review leaf is still able to change the outcome
                live = {leaves[i] for i in ids if leaves[i] in UNDECIDED}
                check(result in live, "undecided_value",
                      f"{tree} under {leaves} returned {result}, absent from {live}")
                if REVIEW in live and result == UNKNOWN:
                    swapped = {i: (REVIEW if leaves[i] == UNKNOWN else leaves[i]) for i in ids}
                    check(eval_logic(tree, swapped)[0] == REVIEW, "undecided_value",
                          f"{tree} under {leaves} reported unknown while a review leaf was live")
            if result in DECIDED:
                for completion in completions_for(leaves):
                    check(
                        bool_eval(tree, completion) == (result == TRUTH),
                        "completion", f"{tree} gave {result} but completion {completion} disagrees",
                    )
                undecided_ids = [i for i in ids if leaves[i] in UNDECIDED]
                for bits in itertools.product(VALUES, repeat=len(undecided_ids)):
                    refined = {**leaves, **dict(zip(undecided_ids, bits))}
                    check(
                        eval_logic(tree, refined)[0] == result,
                        "refinement", f"{tree} gave {result} but refinement {refined} changed it",
                    )
    # A one-shot iterable must be evaluated, not consumed by the checks and
    # then read as an empty document -- that failure mode admits a patient whom
    # a triggered exclusion rejects.
    checked["iterable_input"] += 1
    if document_value(pair for pair in [("inclusion", TRUTH), ("exclusion", TRUTH)]) != FALSE:
        failures.append("document_value consumed a one-shot iterable and returned the vacuous value")

    # Malformed input must be rejected rather than evaluated.
    for label, call in [
        ("illegal leaf value", lambda: eval_logic("a", {"a": "maybe"})),
        ("illegal polarity", lambda: document_value([("include", TRUTH)])),
        ("illegal criterion value", lambda: document_value([("inclusion", "maybe")])),
        ("missing leaf id", lambda: bool_eval({"AND": ["a", "zz"]}, {"a": True})),
        ("unsupported node", lambda: eval_logic({"XOR": ["a"]}, {"a": TRUTH})),
        ("AND payload not a list", lambda: eval_logic(
            {"AND": "abc"}, {"a": TRUTH, "b": TRUTH, "c": TRUTH})),
        ("OR payload not a list", lambda: bool_eval({"OR": {"x": 1}}, {"x": True})),
        ("threshold without n", lambda: eval_logic({"AT_LEAST_N_OF": {"of": ["a"]}}, {"a": TRUTH})),
        ("threshold without children", lambda: eval_logic({"AT_LEAST_N_OF": {"n": 1}}, {"a": TRUTH})),
    ]:
        checked["rejects_malformed"] += 1
        try:
            call()
        except (ValueError, KeyError):
            continue
        failures.append(f"{label}: accepted malformed input instead of raising")

    empty = [k for k, v in checked.items() if not v]
    if empty:
        failures.append(f"check families that never ran: {empty}")

    print()
    if failures:
        raise SystemExit("property check FAILED:\n  " + "\n  ".join(failures[:10]))
    print(f"property check passed: {checked}")
