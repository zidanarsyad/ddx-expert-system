"""The diagnosis of a case computed in SPARQL, from the case's answers and the knowledge graph alone.

The engine (engine.py) reads the graph into memory and reasons in Python. This module writes the same reasoning as one
SPARQL SELECT query, so that a SPARQL processor that holds the graph and the case's answers (GraphDB with the
repository loaded by scripts/load_graphdb.py, or the SPARQL page of the web interface, which runs rdflib) derives the
same differential diagnosis, with the same probabilities and certainty factors, without the engine and without its
provenance.

What the query does, in the order of the engine (engine.py, case.py, kb.py, certainty.py):

1. The status of every question for the case, in three-valued logic (Case.status): 1 = present, 0 = absent, 2 =
   unknown. A yes/no question is present when the patient said yes (:hasEvidence), absent when they said no
   (:deniesEvidence); another question is present when one of its answers differs from the question's default value,
   absent when every answer is the default. A question nobody asked is absent when the case is a complete record
   (closed world: every case unless it says :closedWorld false, as a consultation does) or when its parent question
   is absent, and unknown otherwise. The facts about each question and its parent are counted in one pass: every
   UNION branch finds one kind of fact and binds a flag variable of its own, and COUNT(?flag) per question counts them.
2. The status of every condition of every rule, level by level. SPARQL has no recursion, so level k is a subquery
   that reads the statuses of level k-1. At level 0 the conditions on the case have a status (a question present,
   an answer in a value set, a scale or the age compared with a threshold) and every other condition is unknown. At
   level k each status of level k-1 is passed to the conditions that read it, and each condition counts its operands
   that hold and that fail: an AllOf fails when one operand fails and holds when all hold, an AnyOf holds when one
   operand holds and fails when all fail, an AtLeast n holds when n operands hold and fails when fewer than n can
   still hold, a Not swaps holds and fails, a ConceptHolds takes the status of the premise of the rule that concludes
   the concept, and a ScoreComparison adds the points of the scoring rules whose premise holds and keeps the points of
   those still unknown as pending (Kleene's three-valued logic, as in Engine.evaluate). The number of levels is the
   depth of the deepest diagnostic premise, counting the concepts and scores it reads (levels()); every abstraction
   and scoring rule has certainty factor 1, so a premise that holds does so with certainty 1, and a diagnostic rule
   whose premise holds contributes its own certainty factor.
3. Parsimonious set covering (Reggia et al. 1983): the candidates are the pathologies whose expert profile
   (:characterizedBy) leaves the fewest present symptoms unexplained.
4. For each candidate d the log likelihood ratios are added (Heckerman's reading of MYCIN's combination):
   - every diagnostic rule that concludes d and whose premise holds: log(1 / (1 - cf)), or log(1 + cf) for cf < 0;
   - every feature f of the case (a yes answer, an answer value, a scale value) whose question is in d's profile:
     log(P(f | d) / P(f | not d)), with P(f | d) = (c + 1) / (n_d + 2) and P(f | not d) = (T_f - c + 1) / (N - n_d + 2),
     where c is the :patientCount of d's :EvidenceStrength node for f (0 without one), T_f the sum of the counts of f
     over all pathologies, n_d = :validationPatients of d and N their sum: the counts of the validation split, with
     Laplace smoothing, as kb.strength computes them;
   - every yes/no question of d's profile that is absent: log(P(not e | d) / P(not e | not d)), likewise from the
     counts of the "absent" :EvidenceStrength nodes (kb.absent_strength).
5. The log odds are log(prior / (1 - prior)) plus that sum, and the probabilities their normalised exponentials over
   the candidates. The certainty factor is Heckerman's mapping of the likelihood ratio, (lr - 1) / lr or lr - 1.

Each part is computed once. Where a value per pathology is needed together with a value over all pathologies (a
pathology's unexplained symptoms and the fewest of any, a candidate's odds and their sum), every pathology is paired
with every other and the pairs are grouped, instead of repeating the subquery. The counts of a pathology and a feature
are read from its :EvidenceStrength node, whose IRI scripts/build_kg.py derives from both (:S_<pathology>_<feature>,
:A_<pathology>_<question>), so the query looks the node up instead of searching the 2,816 nodes.

Logarithms and exponentials are not part of SPARQL 1.1; the query uses the math functions of GraphDB (namespace
http://www.ontotext.com/sparql/functions/, ofn:log and ofn:exp), which register_math() also adds to rdflib. Every
division is done in xsd:double, as Python does, so the numbers agree with the engine to the last few digits.

The query is also written for rdflib's evaluator, which joins two subquery results by comparing every row with every
row, and which orders the triples of a pattern before it knows which variables are bound: the levels pass each status
up with an OPTIONAL (rdflib evaluates its pattern once per row, with the row's variables bound), and every pattern
evaluated per row starts from the bound variable (a property path, or a one-triple group of its own). GraphDB runs it
in about a second; rdflib in about 16 s, after 3 to 4 s to parse it, which derive() does once per process.
"""
from __future__ import annotations

import gc
import math
import sys
import threading
import time
from collections import OrderedDict

from rdflib import Literal, Namespace
from rdflib.namespace import XSD

OFN = Namespace("http://www.ontotext.com/sparql/functions/")
PREFIXES = """PREFIX :     <http://example.org/ddx#>
PREFIX rdf:  <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
PREFIX xsd:  <http://www.w3.org/2001/XMLSchema#>
PREFIX ofn:  <http://www.ontotext.com/sparql/functions/>
"""


# ------------------------------------------------------------------------------------------------ math in rdflib
def register_math() -> None:
    """Give rdflib the two GraphDB math functions the query uses, so that it runs unchanged in both."""
    from rdflib.plugins.sparql.operators import register_custom_function

    def unary(fn):
        def f(x):
            return Literal(fn(float(x)), datatype=XSD.double)
        return f
    for name, fn in (("exp", math.exp), ("log", math.log)):
        try:
            register_custom_function(OFN[name], unary(fn))
        except ValueError:                              # registered already (rdflib refuses a second one)
            pass


# ------------------------------------------------------------------------------------------------ the query
def levels(kb) -> int:
    """How many levels the deepest diagnostic premise needs: one per AllOf / AnyOf / AtLeast / Not, plus one for each
    ConceptHolds or ScoreComparison and the depth of the premises that decide it."""
    from . import rulebase as rb
    prod: dict = {}
    for r in kb.rules:
        for c in r.consequents:
            if c.kind in ("concept", "score"):
                prod.setdefault((c.kind, c.target), []).append(r)

    def h(c) -> int:
        if isinstance(c, (rb.AllOf, rb.AnyOf, rb.AtLeast)):
            return 1 + max(h(x) for x in c.items)
        if isinstance(c, rb.Not):
            return 1 + h(c.item)
        if isinstance(c, rb.ConceptHolds):
            return 1 + max((h(r.premise) for r in prod.get(("concept", c.concept), [])), default=0)
        if isinstance(c, rb.ScoreCmp):
            return 1 + max((h(r.premise) for r in prod.get(("score", c.score), [])), default=0)
        return 0
    return max(h(r.premise) for r in kb.rules if r.category == "diagnostic")


def _indent(text: str, n: int) -> str:
    return "\n".join((" " * n + line) if line.strip() else line for line in text.splitlines())


def _evidence_status(case: str) -> str:
    """Subquery: every question ?e with its status for the case (?est: 1 present, 0 absent, 2 unknown), whether it
    was answered (?eans) and whether, unanswered, it counts as absent (?eoff: a complete record, or a parent question
    that is absent)."""
    def changed(q: str) -> str:            # an answer ?x to question ?q other than the question's default value
        return (f"{case} :hasAnswer ?x . ?x :ofEvidence ?{q} .\n"
                f"  OPTIONAL {{ ?x :answerValue ?v }} OPTIONAL {{ ?x :scaleValue ?sv }}"
                f" OPTIONAL {{ ?{q} :defaultValue ?def }}\n"
                f"  FILTER(COALESCE(STRAFTER(STR(?v), \"#\"), STR(?sv)) != COALESCE(STR(?def), \"0\"))")
    return f"""SELECT ?e ?est ?eans ?eoff WHERE {{
  {{
    # per question, the facts of each kind: yes, no, answered, answered other than the default value; and the same
    # for its parent question. Each branch binds its own flag, and COUNT(?flag) counts the facts of that kind.
    SELECT ?e (COUNT(?bin) AS ?b) (COUNT(?yes) AS ?y) (COUNT(?no) AS ?n0) (COUNT(?ans) AS ?a) (COUNT(?set) AS ?s)
           (COUNT(?par) AS ?p) (COUNT(?pyes) AS ?py) (COUNT(?pno) AS ?pn) (COUNT(?pans) AS ?pa) (COUNT(?pset) AS ?ps)
    WHERE {{
      {{ ?e a :Evidence }}
      UNION {{ ?e a :BinaryEvidence . BIND(1 AS ?bin) }}
      UNION {{ {case} :hasEvidence ?e . BIND(1 AS ?yes) }}
      UNION {{ {case} :deniesEvidence ?e . BIND(1 AS ?no) }}
      UNION {{ {case} :hasAnswer ?x . ?x :ofEvidence ?e . BIND(1 AS ?ans) }}
      UNION {{
{_indent(changed("e"), 8)}
        BIND(1 AS ?set)
      }}
      UNION {{ ?e :subQuestionOf ?q . BIND(1 AS ?par) }}
      UNION {{ ?e :subQuestionOf ?q . {case} :hasEvidence ?q . BIND(1 AS ?pyes) }}
      UNION {{ ?e :subQuestionOf ?q . {case} :deniesEvidence ?q . BIND(1 AS ?pno) }}
      UNION {{ ?e :subQuestionOf ?q . {case} :hasAnswer ?x . ?x :ofEvidence ?q . BIND(1 AS ?pans) }}
      UNION {{
        ?e :subQuestionOf ?q .
{_indent(changed("q"), 8)}
        BIND(1 AS ?pset)
      }}
    }}
    GROUP BY ?e
  }}
  BIND(NOT EXISTS {{ {case} :closedWorld false }} AS ?closed)
  # the parent question is absent: answered no, answered with its default value only, or not asked in a complete record
  BIND(?p > 0 && (?pn > 0 || (?pa > 0 && ?ps = 0) || (?closed && ?py = 0 && ?pa = 0)) AS ?parentAbsent)
  BIND(?a > 0 AS ?eans)
  BIND(?closed || ?parentAbsent AS ?eoff)
  BIND(IF(?b > 0, IF(?y > 0, 1, IF(?n0 > 0, 0, IF(?eoff, 0, 2))),
                  IF(?eans, IF(?s > 0, 1, 0), IF(?eoff, 0, 2))) AS ?est)
}}"""


def _cmp(x: str) -> str:
    """x compared with ?thr by the comparator ?cmp ("ge", "gt", "le", "lt", or equality)."""
    return (f'IF(?cmp = "ge", {x} >= ?thr, IF(?cmp = "gt", {x} > ?thr, IF(?cmp = "le", {x} <= ?thr, '
            f'IF(?cmp = "lt", {x} < ?thr, {x} = ?thr))))')


def _level0(case: str) -> str:
    """Level 0: the conditions on the case itself; every other condition is unknown."""
    return f"""SELECT ?n ?st WHERE {{
  {{
    # a condition on one question: the question is present, one of its answers is in a value set, or its scale value
    # compared with a threshold
    {{
{_indent(_evidence_status(case), 6)}
    }}
    ?n :onEvidence ?e .
    OPTIONAL {{ ?n :inValueSet ?vs }}
    OPTIONAL {{ ?n :comparator ?cmp ; :threshold ?thr }}
    OPTIONAL {{ {case} :hasAnswer ?sa . ?sa :ofEvidence ?e ; :scaleValue ?scale }}
    BIND(IF(BOUND(?vs),
            IF(?eans, IF(EXISTS {{ {case} :hasAnswer ?ia . ?ia :ofEvidence ?e ; :answerValue ?iv . ?vs :hasMember ?iv }}, 1, 0),
               IF(?eoff, 0, 2)),
         IF(BOUND(?cmp),
            IF(BOUND(?scale), IF({_cmp("?scale")}, 1, 0), IF(?eoff, 0, 2)),
            ?est)) AS ?st)
  }}
  UNION {{
    ?n a :AgeComparison ; :comparator ?cmp ; :threshold ?thr .
    OPTIONAL {{ {case} :age ?age }}
    BIND(IF(BOUND(?age), IF({_cmp("?age")}, 1, 0), 2) AS ?st)
  }}
  UNION {{
    # every other condition starts unknown, so that each level has a status for every operand
    VALUES ?type {{ :AllOf :AnyOf :AtLeast :Not :ConceptHolds :ScoreComparison :BeliefAtLeast }}
    ?n a ?type .
    BIND(2 AS ?st)
  }}
}}"""


def _level(previous: str) -> str:
    """Level k: every condition ?n from the statuses ?stm of its operands ?m at level k-1."""
    score = (f'IF(?cmp = "ge" || ?cmp = "gt", IF({_cmp("?total")}, 1, IF({_cmp("?reach")}, 2, 0)),\n'
             f'          IF(?cmp = "le" || ?cmp = "lt", IF({_cmp("?reach")}, 1, IF({_cmp("?total")}, 2, 0)),\n'
             f'             IF(?pending = 0, IF({_cmp("?total")}, 1, 0), 2)))')
    return f"""SELECT ?n ?st WHERE {{
  {{
    # per condition ?n: its operands ?m, how many hold (?t) and how many fail (?f); for a score, the points of the
    # scoring rules whose premise holds (?total) and of those still unknown (?pending)
    SELECT ?n ?kind ?min ?cmp ?thr (COUNT(?m) AS ?c) (SUM(IF(?stm = 1, 1, 0)) AS ?t) (SUM(IF(?stm = 0, 1, 0)) AS ?f)
           (SUM(IF(?stm = 1, COALESCE(?pts, 0), 0)) AS ?total) (SUM(IF(?stm = 2, COALESCE(?pts, 0), 0)) AS ?pending)
    WHERE {{
      {{
        SELECT (?n AS ?m) (?st AS ?stm) WHERE {{
{_indent(previous, 10)}
        }}
      }}
      # the conditions ?n that read ?m; a condition on the case reads itself, and passes its status on
      OPTIONAL {{
        {{ ?m :onEvidence ?x . BIND(?m AS ?n) }}
        UNION {{ ?m a :AgeComparison . BIND(?m AS ?n) }}
        UNION {{ ?m a :BeliefAtLeast . BIND(?m AS ?n) }}
        UNION {{
          ?m ^rdf:first/^rdf:rest*/^:operands ?n .
          OPTIONAL {{ ?n :minCount ?min }}
          BIND(IF(BOUND(?min), "least", IF(EXISTS {{ ?n a :AllOf }}, "all", "any")) AS ?kind)
        }}
        UNION {{ ?n :operand ?m . BIND("not" AS ?kind) }}
        UNION {{ ?m ^:premise/:asserts/:concludesConcept/^:onConcept ?n }}
        UNION {{
          {{ ?m ^:premise/:asserts ?sc }}
          ?sc :points ?pts ; :onScore/^:onScore ?n .
          ?n :comparator ?cmp ; :threshold ?thr .
          BIND("score" AS ?kind)
        }}
      }}
    }}
    GROUP BY ?n ?kind ?min ?cmp ?thr
    HAVING (BOUND(?n))       # an operand that no condition reads (the premise of a rule) leaves no row
  }}
  BIND(?total + ?pending AS ?reach)
  # no ?kind: a ConceptHolds, which takes the status of the premise that concludes its concept, or a condition on
  # the case, which keeps its own; both read one operand and are decided like an AnyOf
  BIND(COALESCE(?kind, "any") AS ?k)
  BIND(IF(?k = "all", IF(?f > 0, 0, IF(?t = ?c, 1, 2)),
       IF(?k = "least", IF(?t >= ?min, 1, IF(?c - ?f < ?min, 0, 2)),
       IF(?k = "not", IF(?f > 0, 1, IF(?t > 0, 0, 2)),
       IF(?k = "score", {score},
          IF(?t > 0, 1, IF(?f = ?c, 0, 2)))))) AS ?st)
}}"""


def _premise_statuses(case: str, k: int) -> str:
    text = _level0(case)
    for _ in range(k):
        text = _level(text)
    return text


def _candidates(case: str) -> str:
    """Subquery: ?d for every candidate of the parsimonious set covering, the pathologies that leave the fewest present
    symptoms unexplained. Every pathology ?j with its number of unexplained symptoms ?nu is paired with every pathology
    ?d, so that the group of ?d holds the number of ?d and the fewest."""
    return f"""SELECT ?d WHERE {{
  {{
    SELECT (?d AS ?j) (SUM(?u) AS ?nu) WHERE {{
      {{ ?d a :Pathology . BIND(0 AS ?u) }}
      UNION {{
        {{
          SELECT ?e WHERE {{
            {{
{_indent(_evidence_status(case), 14)}
            }}
            FILTER(?est = 1)
            ?e a :Symptom .
          }}
        }}
        ?d a :Pathology .
        FILTER NOT EXISTS {{ ?d :characterizedBy ?e }}
        BIND(1 AS ?u)
      }}
    }}
    GROUP BY ?d
  }}
  ?d a :Pathology .
}}
GROUP BY ?d
HAVING (SUM(IF(?j = ?d, ?nu, 0)) = MIN(?nu))"""


def _rule_weights(case: str, k: int) -> str:
    """Pattern: ?d and the weight ?w of every diagnostic rule that concludes d and whose premise holds: log(1 / (1 - cf)),
    or log(1 + cf) for a negative cf."""
    return f"""{{
  SELECT (?n AS ?p) (?st AS ?pst) WHERE {{
{_indent(_premise_statuses(case, k), 4)}
  }}
}}
FILTER(?pst = 1)
?r a :DiagnosticRule ; :premise ?p ; :certaintyFactor ?rcf ; :asserts ?k .
?k :concludesPathology ?d .
OPTIONAL {{ ?k :certaintyFactor ?kcf }}
BIND(xsd:double(COALESCE(?kcf, ?rcf)) AS ?cf)
BIND(IF(?cf >= 0, ofn:log(1 / (1 - ?cf)), ofn:log(1 + ?cf)) AS ?w)"""


_TOTAL_N = "{ SELECT (SUM(?vp) AS ?N) WHERE { ?pp a :Pathology ; :validationPatients ?vp } }"


def _node(kind: str, d: str, e: str, suffix: str = "") -> str:
    """The IRI of the :EvidenceStrength node of pathology ?d and question ?e: :S_<d>_<e><suffix> for a feature that is
    present (the suffix _<value> for an answer value or a scale value), :A_<d>_<e> for an absent yes/no question, as
    scripts/build_kg.py names them; so a count is read directly, without searching the nodes."""
    tail = f", {suffix}" if suffix else ""
    return f'IRI(CONCAT(STR(:), "{kind}_", STRAFTER(STR({d}), "#"), "_", STRAFTER(STR({e}), "#"){tail}))'


def _feature_weights(case: str) -> str:
    """Pattern: ?d and the weight ?w of every feature f of the case (a yes, an answer value, a scale value) whose
    question is in the profile of d. T_f is the number of validation patients with f over all pathologies (0 when
    nobody had it), c the number among the patients of d."""
    features = (f'{{ {case} :hasEvidence ?e . BIND("" AS ?fv) }}\n'
                f'UNION {{ {case} :hasAnswer ?fa . ?fa :ofEvidence ?e ; :answerValue ?val .'
                f' BIND(CONCAT("_", STRAFTER(STR(?val), "#")) AS ?fv) }}\n'
                f'UNION {{ {case} :hasAnswer ?fa . ?fa :ofEvidence ?e ; :scaleValue ?num . BIND(CONCAT("_", STR(?num)) AS ?fv) }}')
    return f"""{{
  # the features (?e, ?fv: "" for a yes, "_<value>" for an answer or a scale value) and T_f, over all pathologies ?p1
  SELECT ?e ?fv (SUM(COALESCE(?c1, 0)) AS ?T) WHERE {{
{_indent(features, 4)}
    ?p1 a :Pathology .
    BIND({_node("S", "?p1", "?e", "?fv")} AS ?s1)
    OPTIONAL {{ ?s1 :patientCount ?c1 }}
  }}
  GROUP BY ?e ?fv
}}
?d :characterizedBy ?e ; :validationPatients ?nd .
{_TOTAL_N}
BIND({_node("S", "?d", "?e", "?fv")} AS ?s)
OPTIONAL {{ ?s :patientCount ?c0 }}
BIND(COALESCE(?c0, 0) AS ?c)
BIND(xsd:double(?c + 1) / xsd:double(?nd + 2) AS ?pd)
BIND(xsd:double(?T - ?c + 1) / xsd:double(?N - ?nd + 2) AS ?po)
BIND(ofn:log(?pd / ?po) AS ?w)"""


def _absent_weights(case: str) -> str:
    """Pattern: ?d and the weight ?w of every yes/no question of the profile of d that is absent. The absent questions
    and the "absent" nodes of every question are grouped together per question: a group with both is an absent yes/no
    question of some profile, and the sum of its nodes' counts is T_a, the number of validation patients without it."""
    return f"""{{
  SELECT ?e (SUM(COALESCE(?ac, 0)) AS ?Ta) WHERE {{
    {{
      SELECT ?e (1 AS ?absent) WHERE {{
        {{
{_indent(_evidence_status(case), 10)}
        }}
        FILTER(?est = 0)
      }}
    }}
    UNION {{ ?as :polarity "absent" ; :ofEvidence2 ?e ; :patientCount ?ac }}
  }}
  GROUP BY ?e
  HAVING (COUNT(?absent) > 0 && COUNT(?ac) > 0)
}}
?d :characterizedBy ?e ; :validationPatients ?nd .
{_TOTAL_N}
BIND({_node("A", "?d", "?e")} AS ?s)
OPTIONAL {{ ?s :patientCount ?c0 }}
BIND(COALESCE(?c0, 0) AS ?c)
BIND(1 - xsd:double(?c + 1) / xsd:double(?nd + 2) AS ?qd)
BIND(1 - xsd:double(?Ta - ?c + 1) / xsd:double(?N - ?nd + 2) AS ?qo)
BIND(ofn:log(?qd / ?qo) AS ?w)"""


def _log_odds(case: str, k: int) -> str:
    """Subquery: ?d, its log odds ?lo and its log likelihood ratio ?llr, for every candidate of the covering."""
    return f"""SELECT ?d ?lo ?llr WHERE {{
  # the candidates (parsimonious set covering): the pathologies that leave the fewest present symptoms unexplained
  {{
{_indent(_candidates(case), 4)}
  }}
  # the sum of the log likelihood ratios of every pathology
  {{
    SELECT ?d (SUM(?w) AS ?llr) WHERE {{
      {{ ?d a :Pathology . BIND(0.0e0 AS ?w) }}
      UNION {{
        # the diagnostic rules whose premise holds
{_indent(_rule_weights(case, k), 8)}
      }}
      UNION {{
        # the features of the case whose question is in the profile of d
{_indent(_feature_weights(case), 8)}
      }}
      UNION {{
        # the yes/no questions of the profile of d that are absent
{_indent(_absent_weights(case), 8)}
      }}
    }}
    GROUP BY ?d
  }}
  # the log odds: the prior's log odds plus the log likelihood ratio
  ?d :prior ?prior .
  BIND(ofn:log(xsd:double(?prior) / (1 - xsd:double(?prior))) + ?llr AS ?lo)
}}"""


def diagnosis_query(case_iri: str, kb, min_probability: float = 0.01) -> str:
    """The SELECT query that derives the differential diagnosis of case_iri (a CURIE such as :Patient_T002456)."""
    k = levels(kb)
    body = _log_odds(case_iri, k)
    return f"""# DDX-ES: the diagnosis of {case_iri}, derived in SPARQL from its answers and the knowledge graph alone.
# The same reasoning as the engine: question statuses in three-valued logic, the rules level by level ({k} levels),
# parsimonious set covering, and the sum of log likelihood ratios from the rules and the evidence counts, normalised
# over the candidates. Needs the graph (ontology, knowledge base, rules, statistics) and the case's answers, and the
# GraphDB math functions ofn:log and ofn:exp. Probabilities below {min_probability} are left out, as on the page.
{PREFIXES}SELECT ?pathology ?probability ?certainty WHERE {{
  {{
    # every candidate ?j paired with every pathology ?d, grouped by ?d: the group of a candidate holds its own log
    # odds and log likelihood ratio (the row where ?j = ?d) and the sum of the odds of all candidates
    SELECT ?d (SUM(IF(?j = ?d, ?lo, 0)) AS ?lod) (SUM(IF(?j = ?d, ?llr, 0)) AS ?llrd) (SUM(ofn:exp(?lo)) AS ?z)
    WHERE {{
      {{
        SELECT (?d AS ?j) ?lo ?llr WHERE {{
{_indent(body, 10)}
        }}
      }}
      ?d a :Pathology .
    }}
    GROUP BY ?d
    HAVING (SUM(IF(?j = ?d, 1, 0)) = 1)
  }}
  ?d rdfs:label ?pathology . FILTER(lang(?pathology) = "en")
  BIND(ofn:exp(?lod) / ?z AS ?probability)
  BIND(ofn:exp(?llrd) AS ?lr)
  BIND(IF(?lr >= 1, (?lr - 1) / ?lr, ?lr - 1) AS ?cf)
  BIND(IF(?cf > 0.999999, 0.999999, IF(?cf < -0.999999, -0.999999, ?cf)) AS ?certainty)
  FILTER(?probability >= {min_probability})
}}
ORDER BY DESC(?probability) ?pathology"""


# ------------------------------------------------------------------------------------------------ running it in rdflib
_STACK = 128 * 1024 * 1024
_RECURSION = 200_000
_PARSE = threading.Lock()
_RUN = threading.Lock()
_PREPARED: dict = {}
_RESULTS: OrderedDict = OrderedDict()
_KEEP = 32
_frozen = False


def in_big_stack(fn, *args):
    """fn(*args) on a thread with a 128 MB stack and a high recursion limit, returning what it returns. rdflib parses
    by recursive descent, one level deeper for every nested group or subquery, and the diagnosis query nests a subquery
    per rule level: on an ordinary thread the parser runs out of recursion."""
    out, err = [], []

    def work():
        try:
            out.append(fn(*args))
        except BaseException as e:  # noqa: BLE001 - raised again in the caller's thread
            err.append(e)

    if sys.getrecursionlimit() < _RECURSION:
        sys.setrecursionlimit(_RECURSION)
    old = threading.stack_size(_STACK)
    try:
        t = threading.Thread(target=work, name="ddxes-sparql")
        t.start()
    finally:
        threading.stack_size(old)
    t.join()
    if err:
        raise err[0]
    return out[0]


def prepared(kb, min_probability: float = 0.01):
    """The diagnosis query parsed by rdflib, once per process, with the case as the variable ?case: parsing its
    60,000 characters takes seconds. Binding ?case when it runs gives the query of diagnosis_query() with the case's
    IRI written in, because rdflib applies an initial binding inside every subquery as well."""
    key = (id(kb), min_probability)
    with _PARSE:
        if key not in _PREPARED:
            from rdflib.plugins.sparql import prepareQuery
            _PREPARED[key] = in_big_stack(prepareQuery, diagnosis_query("?case", kb, min_probability))
        return _PREPARED[key]


def derive(graph, case, kb, key=None, min_probability: float = 0.01) -> dict:
    """Run the diagnosis query in rdflib over `graph` (the knowledge graph with the case's answers, or a function that
    builds it) for the case IRI `case`. Returns the rows [(pathology, probability, certainty)], the number of triples,
    the time to run the query and to parse it (0 once parsed), and whether the rows were kept from an earlier run with
    the same `key`, which names what the diagnosis depends on (the case and its answers); the last 32 are kept."""
    global _frozen
    cache_key = (str(case), key) if key is not None else None
    if cache_key is not None and cache_key in _RESULTS:
        _RESULTS.move_to_end(cache_key)
        return {**_RESULTS[cache_key], "cached": True}
    register_math()
    t0 = time.perf_counter()
    pq = prepared(kb, min_probability)
    parse_ms = (time.perf_counter() - t0) * 1000
    if not _frozen:              # the knowledge graph's objects live as long as the process: keep the collector off them
        gc.collect()
        gc.freeze()
        _frozen = True
    g = graph() if callable(graph) else graph

    def run():
        return [(str(r.pathology), float(r.probability), float(r.certainty))
                for r in g.query(pq, initBindings={"case": case})]
    t1 = time.perf_counter()
    with _RUN:
        rows = in_big_stack(run)
    out = {"rows": rows, "triples": len(g), "ms": (time.perf_counter() - t1) * 1000, "parse_ms": parse_ms,
           "cached": False}
    if cache_key is not None:
        _RESULTS[cache_key] = out
        while len(_RESULTS) > _KEEP:
            _RESULTS.popitem(last=False)
    return out
