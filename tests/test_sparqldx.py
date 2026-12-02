"""The diagnosis derived in SPARQL (sparqldx): one SELECT query over the knowledge graph and a case's answers gives the
engine's differential, the same pathologies with the same probabilities and certainty factors, for a complete demo
record (closed world) and for a consultation part-way through (open world). Run in rdflib, as on the SPARQL page; the
same query in GraphDB was checked against the engine for 49 demo patients and 52 consultation stages (report 5.6)."""
from rdflib import Literal

from ddxes import sparqldx
from ddxes.case import Case
from ddxes.consult import Consultation
from ddxes.paths import DDX
from ddxes.provenance import result_to_graph

TOL = 1e-9


def _iri(result):
    return DDX[f"Patient_{result.case.id.replace(' ', '_')}"]


def _derive(kb, result):
    return sparqldx.derive(lambda: kb.graph + result_to_graph(result, kb), _iri(result), kb)


def _assert_same(kb, result, rows):
    want = [(kb.pathologies[h.pathology].name, h.probability, h.cf) for h in result.differential()]
    assert [w[0] for w in want] == [r[0] for r in rows]
    for (_, p, cf), (_, q, cg) in zip(want, rows):
        assert abs(p - q) <= TOL and abs(cf - cg) <= TOL


def _consultation(engine, rec, n):
    """A consultation of a demo patient after n questions, answered from the record (as consult.simulate does)."""
    kb = engine.kb
    full = Case.from_ddxplus(rec, kb)
    cons = Consultation(engine, age=full.age, sex=full.sex, chief_complaint=rec.get("initial"), case_id=f"test_{rec['id']}")
    for _ in range(n):
        q = cons.next_question()
        if q is None:
            break
        ev = kb.evidences[q.evidence]
        ans = (q.evidence in full.yes if ev.dtype == "B" else
               full.scales.get(q.evidence, int(ev.default or 0)) if ev.is_scale else full.answers.get(q.evidence, {ev.default}))
        cons.answer(q.evidence, ans)
    return cons


def test_the_query_names_the_case_and_reads_the_rules_level_by_level(kb):
    q = sparqldx.diagnosis_query(":Patient_T002456", kb)
    k = sparqldx.levels(kb)
    assert k >= 3
    assert q.count(":Patient_T002456") > 10 and "?case" not in q
    assert "ofn:log(" in q and "ofn:exp(" in q
    assert q.count("SELECT ?n ?st WHERE") == k + 1          # level 0, then one subquery per level
    assert q.startswith("# DDX-ES: the diagnosis of :Patient_T002456")


def test_question_statuses_follow_the_three_valued_case(kb, engine):
    """Step 1 alone: the status of every question in SPARQL (1 present, 0 absent, 2 unknown) is Case.status, in an
    open-world case with a yes, a no to a question that has follow-up questions, and an answer at its default value."""
    parent = next(p for p, ev in sorted(kb.evidences.items())
                  if ev.dtype == "B" and any(c.parent == p for c in kb.evidences.values()))
    default = next(e for e, ev in sorted(kb.evidences.items())
                   if ev.dtype != "B" and not ev.is_scale and ev.default and not ev.parent)
    yes = next(e for e, ev in sorted(kb.evidences.items()) if ev.dtype == "B" and e != parent and not ev.parent)
    case = Case(id="test_statuses", age=40, sex="F", closed_world=False)
    case.answer(kb, yes, True)
    case.answer(kb, parent, False)
    case.answer(kb, default, kb.evidences[default].default)
    g = kb.graph + result_to_graph(engine.run(case), kb)
    q = sparqldx.PREFIXES + sparqldx._evidence_status(":Patient_test_statuses")
    got = {str(r.e).split("#")[1]: int(r.est) for r in sparqldx.in_big_stack(lambda: list(g.query(q)))}
    want = {e: {True: 1, False: 0, None: 2}[case.status(kb, e)] for e in kb.evidences}
    assert got == want
    assert got[yes] == 1 and got[parent] == 0 and got[default] == 0
    assert any(v == 0 for e, v in got.items() if kb.evidences[e].parent == parent)     # absent with its parent
    assert any(v == 2 for v in got.values())                                           # not asked: unknown


def test_a_consultation_says_what_is_absent(kb, engine, sample):
    cons = _consultation(engine, sample[0], 4)
    g = result_to_graph(cons.result, kb)
    pat = _iri(cons.result)
    assert set(g.objects(pat, DDX.deniesEvidence)) == {DDX[e] for e in cons.case.no}
    assert (pat, DDX.closedWorld, Literal(False)) in g
    record = engine.run(Case.from_ddxplus(sample[0], kb))
    assert not list(result_to_graph(record, kb).objects(_iri(record), DDX.closedWorld))    # a complete record


def test_the_differential_of_a_demo_patient(kb, engine, sample):
    rec = next(r for r in sample if r["id"] == "T002456")
    result = engine.run(Case.from_ddxplus(rec, kb))
    run = sparqldx.derive(lambda: kb.graph + result_to_graph(result, kb), _iri(result), kb, key="test-T002456")
    _assert_same(kb, result, run["rows"])
    assert run["rows"] and not run["cached"]
    again = sparqldx.derive(lambda: kb.graph + result_to_graph(result, kb), _iri(result), kb, key="test-T002456")
    assert again["cached"] and again["rows"] == run["rows"]


def test_the_differential_of_a_consultation(kb, engine, sample):
    rec = next(r for r in sample if r["id"] == "T021630")
    cons = _consultation(engine, rec, 3)
    assert cons.case.no or cons.case.answers          # answers beyond the main complaint
    _assert_same(kb, cons.result, _derive(kb, cons.result)["rows"])
