"""A node-link view of the knowledge graph: the Graph page of the web interface.

The page shows one resource of the graph at a time, the focus, together with the resources it is linked to in either
direction, as the visual graph of GraphDB's Workbench does, and lets the reader follow the links: expanding a node adds
its own neighbours to the drawing, focusing on it makes it the centre. The graph is the one the engine reads (the
ontology, the knowledge base, the rules and the statistics, with their OWL 2 RL closure), optionally together with the
run of one case written as PROV-O (a demo patient, or the visitor's consultation rebuilt from the cookie), so that a
case can be followed from the patient through the rule firings to the rules and their sources.

How the neighbourhood of a focus F is built (neighbourhood()):
1. Every triple (F, p, o) and (s, p, F) is read from the graph, except rdf:type: a node's types decide its colour (its
   kind) and are listed in its details, but they are not drawn, because every resource has several and the edges would
   hide everything else. A class as focus is the exception: its instances are drawn.
2. A literal becomes an attribute of its subject (the label, the code, a certainty factor), not a node.
3. A blank node has no name that survives a restart of the server, so it cannot be a focus or be asked for later. It
   is drawn as part of the named resource that owns it: an outgoing blank node is expanded with all its triples,
   recursively (a rule's premise, an AllOf of conditions, its consequent), and an incoming one is followed upwards to
   its owner (the rule whose consequent concludes F). Its identifier is the owner's name plus the path of predicates
   and positions that leads to it, so a blank node has the same identifier in every response. An RDF list (the
   operands of an AllOf, an owl:unionOf) is drawn as its members, each linked to the list's owner by the predicate
   that holds the list, instead of a chain of rdf:first and rdf:rest cells.
4. Links are grouped by direction and predicate. Each group draws at most CAP neighbours and reports how many there
   are: 89 statistics point to pulmonary embolism, and 12 of them are drawn. The neighbours are taken in turn from
   each of their types, in the order of their labels within a type, so that a capped group still shows every kind of
   neighbour: the 59 inferences about a case include its diagnosis, its triage and its recommendations, not only the
   first twelve names in the alphabet.
5. The links among the drawn resources are added as well, so the drawing also shows how the neighbours relate to each
   other, not only to the focus.
"""
from __future__ import annotations

import re
from collections import defaultdict

from rdflib import BNode, Literal, URIRef
from rdflib.namespace import OWL, RDF, RDFS, XSD

from ..kb import short_citation
from ..paths import DCT, DDX, PROV
from .views import complaint

PREFIXES = sorted([("", str(DDX)), ("prov", str(PROV)), ("dct", str(DCT)), ("rdfs", str(RDFS)), ("rdf", str(RDF)),
                   ("owl", str(OWL)), ("xsd", str(XSD))], key=lambda x: -len(x[1]))
CAP = 12             # neighbours drawn per direction and predicate
MAX_EDGES = 400      # links among the drawn resources, at most
BLANK_DEPTH = 6      # how deep a blank-node structure is followed
_LOCAL = re.compile(r"[A-Za-z_][\w.-]*\Z")

# The kinds of node, in the fixed order of the categorical palette (app.css --k-*); the first kind whose classes a
# node has is its kind. Blank nodes are "structure", everything else "other".
KINDS = [
    ("pathology", "Pathology", (DDX.Pathology,)),
    ("evidence", "Question or answer value", (DDX.Evidence, DDX.AnswerValue)),
    ("rule", "Rule", (DDX.Rule, DDX.RuleSchema)),
    ("concept", "Concept, score or recommendation", (DDX.ClinicalConcept, DDX.ClinicalScore, DDX.Recommendation)),
    ("source", "Source", (DDX.Source,)),
    ("statistic", "Statistic (strength of evidence)", (DDX.EvidenceStrength,)),
    ("case", "Case and run (PROV-O)", (DDX.Patient, DDX.Answer, DDX.RuleFiring, DDX.Inference, DDX.ConceptInference,
                                       DDX.DiagnosisInference, DDX.ExclusionInference, DDX.TriageInference,
                                       DDX.RecommendationInference, PROV.Activity)),
]
KIND_LABELS = {k: label for k, label, _ in KINDS} | {"other": "Other (class, property, level)",
                                                      "structure": "Part of a rule (blank node)"}


class Union:
    """A read-only view of several graphs, the knowledge graph and one run, without copying the 43,000 triples."""

    def __init__(self, *graphs):
        self.graphs = [g for g in graphs if g is not None]

    def triples(self, pattern):
        for g in self.graphs:
            yield from g.triples(pattern)

    def objects(self, s=None, p=None):
        for _s, _p, o in self.triples((s, p, None)):
            yield o

    def predicate_objects(self, s):
        for _s, p, o in self.triples((s, None, None)):
            yield p, o

    def subject_predicates(self, o):
        for s, p, _o in self.triples((None, None, o)):
            yield s, p

    def __contains__(self, triple):
        return any(triple in g for g in self.graphs)


def curie(term) -> str:
    """:Rule_D-PE-1 for the project's namespace, prov:Plan and so on for the common ones, else the full IRI."""
    s = str(term)
    for prefix, ns in PREFIXES:
        if s.startswith(ns) and _LOCAL.match(s[len(ns):]):
            return f"{prefix}:{s[len(ns):]}"
    return s


def resolve(text: str) -> URIRef | None:
    """The resource named by a CURIE (':PulmonaryEmbolism', 'prov:Plan') or a full IRI, with or without <>."""
    text = (text or "").strip()
    if text.startswith("<") and text.endswith(">"):
        text = text[1:-1]
    if re.match(r"https?://\S+\Z", text):
        return URIRef(text)
    m = re.match(r"([A-Za-z][\w-]*)?:(\S*)\Z", text)
    if m:
        ns = dict(PREFIXES).get(m.group(1) or "")
        if ns is not None and _LOCAL.match(m.group(2)):
            return URIRef(ns + m.group(2))
    return None


def exists(g, node) -> bool:
    return next(g.triples((node, None, None)), None) is not None or next(g.triples((None, None, node)), None) is not None


def _words(name: str) -> str:
    """AllOf -> 'All of', DiagnosisConsequent -> 'Diagnosis consequent'."""
    w = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name).split()
    return " ".join([w[0]] + [x.lower() for x in w[1:]]) if w else name


def label(g, node) -> str:
    """rdfs:label in English, else any label, else the code, else the local name; a blank node by its type."""
    labels = [o for o in g.objects(node, RDFS.label) if isinstance(o, Literal)]
    for want in ("en", None):
        for o in labels:
            if o.language == want:
                return str(o)
    if labels:
        return str(labels[0])
    cite = next((o for o in g.objects(node, DCT.bibliographicCitation) if isinstance(o, Literal)), None)
    if cite is not None:                               # a source: 'Konstantinides et al. 2020', not Src_konstantinides2020
        return short_citation(str(cite))
    if isinstance(node, BNode):
        types = sorted(curie(t) for t in g.objects(node, RDF.type) if isinstance(t, URIRef))
        return _words(types[0].split(":", 1)[1]) if types else "Blank node"
    run_label = _run_label(g, node)
    if run_label:
        return run_label
    code = next((o for o in g.objects(node, DDX.code) if isinstance(o, Literal)), None)
    if code is not None:
        return str(code)
    c = curie(node)
    return c.split(":", 1)[1] if ":" in c and not c.startswith("http") else c


_INFERRED = [(DDX.DiagnosisInference, DDX.inferredPathology, "Diagnosis"),
             (DDX.ExclusionInference, DDX.inferredPathology, "Excluded"),
             (DDX.ConceptInference, DDX.inferredConcept, "Concept"),
             (DDX.TriageInference, DDX.inferredTriage, "Triage"),
             (DDX.RecommendationInference, DDX.inferredRecommendation, "Recommendation")]


def _run_label(g, node) -> str | None:
    """The nodes of a run have no rdfs:label: name them by what they say ("Diagnosis: Pulmonary embolism", "Firing 12:
    S-WELLS-DVT", "Coughing up blood: yes") rather than by their identifiers."""
    one = lambda p: next(iter(g.objects(node, p)), None)  # noqa: E731
    types = set(g.objects(node, RDF.type))
    for cls, pred, word in _INFERRED:
        if cls in types and (o := one(pred)) is not None:
            return f"{word}: {label(g, o)}"
    if DDX.RuleFiring in types:
        rule, step = one(DDX.firedRule), one(DDX.step)
        code = next(iter(g.objects(rule, DDX.code)), None) if rule is not None else None
        return f"Firing {step}: {code or (label(g, rule) if rule is not None else '?')}"
    if DDX.Answer in types and (e := one(DDX.ofEvidence)) is not None:
        v, n = one(DDX.answerValue), one(DDX.scaleValue)
        return f"{label(g, e)}: {label(g, v) if v is not None else f'{n}/10'}"
    if DDX.Patient in types and (c := one(DDX.code)) is not None:
        return f"Patient {c}"
    return None


def kind(g, node) -> str:
    if isinstance(node, BNode):
        return "structure"
    types = set(g.objects(node, RDF.type))
    for key, _label, classes in KINDS:
        if types.intersection(classes):
            return key
    return "other"


def is_class(g, node) -> bool:
    return (node, RDF.type, OWL.Class) in g or (node, RDF.type, RDFS.Class) in g


def node_info(g, node, nid: str) -> dict:
    """What the drawing and the details need about one node. A rule is drawn under its code (D-PE-1), since its label
    is a sentence; the sentence is its title."""
    types = sorted({curie(t) for t in g.objects(node, RDF.type) if isinstance(t, URIRef)} - {"owl:Thing"},
                   key=lambda c: (not c.startswith(":"), c))
    attrs = []
    for p, o in g.predicate_objects(node):
        if isinstance(o, Literal) and len(attrs) < 14:
            v = str(o)
            attrs.append([curie(p), v if len(v) <= 300 else v[:299] + "…", o.language or ""])
    attrs.sort(key=lambda a: (a[0] != "rdfs:label", a[0]))
    k, title = kind(g, node), label(g, node)
    code = next((str(o) for o in g.objects(node, DDX.code) if isinstance(o, Literal)), None)
    return {"id": nid, "iri": None if isinstance(node, BNode) else str(node),
            "label": code if k == "rule" and code else title, "title": title, "kind": k,
            "blank": isinstance(node, BNode), "types": types[:12], "attrs": attrs}


def pick(g, items, cap: int) -> list:
    """At most cap of the named items: in turn from each type (the first of its types in alphabetical order), in the
    order of their labels within a type; returned in the order of their labels."""
    by_type: dict = defaultdict(list)
    for x in sorted(items, key=lambda o: label(g, o).lower()):
        key = min((curie(t) for t in g.objects(x, RDF.type) if isinstance(t, URIRef)), default="")
        by_type[key].append(x)
    queues, out = [by_type[k] for k in sorted(by_type)], []
    while len(out) < cap and any(queues):
        for q in queues:
            if q and len(out) < cap:
                out.append(q.pop(0))
    return sorted(out, key=lambda o: label(g, o).lower())


def is_list(g, node) -> bool:
    """A cell of an RDF list (rdf:first / rdf:rest)."""
    return isinstance(node, BNode) and next(g.triples((node, RDF.first, None)), None) is not None


def list_items(g, head) -> list:
    items, cell, seen = [], head, set()
    while isinstance(cell, BNode) and cell not in seen:
        seen.add(cell)
        items += list(g.objects(cell, RDF.first))
        cell = next(iter(g.objects(cell, RDF.rest)), None)
    return items


def _blank_index(g, s, p, b) -> int:
    """The position of blank node b among the blank objects of (s, p) that are not lists, in the graph's (parse)
    order."""
    blanks = [o for o in g.objects(s, p) if isinstance(o, BNode) and not is_list(g, o)]
    return blanks.index(b) if b in blanks else 0


def neighbourhood(g, focus: URIRef, cap: int = CAP) -> dict:
    """The focus, its neighbours in both directions and the links among them; see the module's docstring."""
    nodes: dict[str, dict] = {}
    ids: dict = {}
    edges: list[tuple[str, str, str]] = []
    seen: set = set()
    groups: list[dict] = []

    def add(term, nid: str | None = None) -> str:
        nid = nid or ids.get(term) or curie(term)
        ids[term] = nid
        if nid not in nodes:
            nodes[nid] = node_info(g, term, nid)
        return nid

    def link(s: str, p, o: str) -> None:
        key = (s, curie(p), o)
        if key not in seen:
            seen.add(key)
            edges.append(key)

    def objects_of(s, p, objs: list, sid: str, depth: int) -> None:
        """Draw the objects of (s, p): named ones as they are, blank ones expanded, lists as their members."""
        n = 0
        for o in objs:
            if is_list(g, o):
                for i, item in enumerate(list_items(g, o)):
                    if isinstance(item, BNode):
                        cid = f"{sid}/{curie(p)}[{i}]"
                        link(sid, p, add(item, cid))
                        expand_blank(item, cid, depth + 1)
                    elif not isinstance(item, Literal):
                        link(sid, p, add(item))
            elif isinstance(o, BNode):
                cid = f"{sid}/{curie(p)}[{n}]"
                n += 1
                link(sid, p, add(o, cid))
                expand_blank(o, cid, depth + 1)
            elif not isinstance(o, Literal):
                link(sid, p, add(o))

    def expand_blank(b, bid: str, depth: int) -> None:
        if depth > BLANK_DEPTH:
            return
        by_pred: dict = defaultdict(list)
        for p, o in g.predicate_objects(b):
            if p != RDF.type and not isinstance(o, Literal):
                by_pred[p].append(o)
        for p, objs in by_pred.items():
            objects_of(b, p, objs, bid, depth)

    def owner_path(b) -> list:
        """From blank node b up to the named resource that owns it: [(s, p, o, position), …] from the owner down to b.
        A list is climbed to its owner: the member then hangs from the list's owner, at its position in the list."""
        path, cur = [], b
        for _ in range(BLANK_DEPTH * 2):
            parent = next(iter(g.subject_predicates(cur)), None)
            if parent is None:
                break
            s, p = parent
            pos = None
            if p == RDF.first:                          # cur is a member of a list: find the list's head and owner
                cell, pos = s, 0
                while (prev := next((x for x, q in g.subject_predicates(cell) if q == RDF.rest), None)) is not None:
                    cell, pos = prev, pos + 1
                owner = next(iter(g.subject_predicates(cell)), None)
                if owner is None:
                    break
                s, p = owner
            path.append((s, p, cur, pos))
            if not isinstance(s, BNode):
                break
            cur = s
        return list(reversed(path))

    fid = add(focus)
    nodes[fid]["focus"] = True

    out: dict = defaultdict(list)
    for p, o in g.predicate_objects(focus):
        if p != RDF.type and not isinstance(o, Literal):
            out[p].append(o)
    for p in sorted(out, key=curie):
        objs = []
        for o in out[p]:                                # a list stands for its members
            objs += [x for x in list_items(g, o) if not isinstance(x, Literal)] if is_list(g, o) else [o]
        named = sorted({o for o in objs if not isinstance(o, BNode)}, key=lambda o: label(g, o).lower())
        lists = [o for o in out[p] if is_list(g, o)]
        blanks = [o for o in out[p] if isinstance(o, BNode) and not is_list(g, o)]
        for o in pick(g, named, cap):
            link(fid, p, add(o))
        for i, b in enumerate(blanks[:cap]):
            bid = f"{fid}/{curie(p)}[{i}]"
            link(fid, p, add(b, bid))
            expand_blank(b, bid, 1)
        for head in lists:                              # blank members of a list, at their position in it
            for i, item in enumerate(list_items(g, head)[:cap]):
                if isinstance(item, BNode):
                    bid = f"{fid}/{curie(p)}[{i}]"
                    link(fid, p, add(item, bid))
                    expand_blank(item, bid, 1)
        n_blank = len(blanks) + sum(isinstance(x, BNode) for h in lists for x in list_items(g, h))
        groups.append({"dir": "out", "predicate": curie(p), "total": len(named) + n_blank,
                       "shown": min(cap, len(named)) + min(cap, n_blank)})

    inc: dict = defaultdict(list)
    for s, p in g.subject_predicates(focus):
        if p == RDF.first and is_list(g, s):            # the focus is a member of a list: it hangs from the list's owner
            cell = s
            while (prev := next((x for x, q in g.subject_predicates(cell) if q == RDF.rest), None)) is not None:
                cell = prev
            owner = next(iter(g.subject_predicates(cell)), None)
            if owner is None:
                continue
            s, p = owner
        if p != RDF.type or is_class(g, focus):
            inc[p].append(s)
    for p in sorted(inc, key=curie):
        named = sorted({s for s in inc[p] if not isinstance(s, BNode)}, key=lambda s: label(g, s).lower())
        blanks = list(dict.fromkeys(s for s in inc[p] if isinstance(s, BNode)))
        for s in pick(g, named, cap):
            link(add(s), p, fid)
        for b in blanks[:cap]:
            path = owner_path(b)
            if not path:
                continue
            top = path[0][0]
            prev = add(top) if not isinstance(top, BNode) else add(top, f"_:{len(nodes)}")
            for s, pp, o, pos in path:
                oid = f"{ids[s]}/{curie(pp)}[{pos if pos is not None else _blank_index(g, s, pp, o)}]"
                link(prev, pp, add(o, oid))
                prev = oid
            link(prev, p, fid)
        groups.append({"dir": "in", "predicate": curie(p), "total": len(named) + len(blanks),
                       "shown": min(cap, len(named)) + min(cap, len(blanks))})

    drawn = {t: i for t, i in ids.items() if not isinstance(t, BNode)}
    for t, sid in drawn.items():                       # links among the drawn resources
        if t == focus or len(edges) >= MAX_EDGES:
            continue
        for p, o in g.predicate_objects(t):           # links to the focus are counted in the groups already
            if p != RDF.type and o in drawn and o != focus and len(edges) < MAX_EDGES:
                link(sid, p, drawn[o])

    return {"focus": fid, "nodes": list(nodes.values()),
            "edges": [{"s": s, "p": p, "o": o} for s, p, o in edges], "groups": groups}


def table(data: dict) -> dict:
    """The neighbourhood as lists for the page without JavaScript: the links out of the focus and into it, by
    predicate. A blank node is listed with its own links, nested; a resource that reaches the focus through blank nodes
    is listed with the path it takes ("via")."""
    nodes = {n["id"]: n for n in data["nodes"]}
    f = data["focus"]
    children, parent = defaultdict(list), {}
    for e in data["edges"]:
        if nodes[e["s"]]["blank"]:
            children[e["s"]].append((e["p"], e["o"]))
        if nodes[e["o"]]["blank"]:
            parent[e["o"]] = (e["s"], e["p"])

    def item(nid: str, depth: int = 0) -> dict:
        n = nodes[nid]
        kids = [{"p": p, "item": item(o, depth + 1)} for p, o in children[nid]] if n["blank"] and depth < BLANK_DEPTH else []
        return {"id": nid, "label": n["label"], "title": n["title"], "kind": n["kind"], "blank": n["blank"],
                "children": kids}

    out, inc = defaultdict(list), defaultdict(list)
    for e in data["edges"]:
        if e["s"] == f:
            out[e["p"]].append(item(e["o"]))
        elif e["o"] == f:
            src, via = e["s"], []
            while nodes[src]["blank"] and src in parent:
                via.insert(0, nodes[src]["label"])
                src, p = parent[src]
                via.insert(0, p)
            it = item(src) if not nodes[src]["blank"] else item(e["s"])
            it["via"] = via
            inc[e["p"]].append(it)
    totals = {(gr["dir"], gr["predicate"]): gr for gr in data["groups"]}
    rows = lambda d, by: [{"p": p, "items": items, "more": totals[(d, p)]["total"] - totals[(d, p)]["shown"]}  # noqa: E731
                          for p, items in by.items()]
    return {"out": rows("out", out), "in": rows("in", inc)}


# ------------------------------------------------------------------------------------------------ search
_INDEX: dict = {}
_RANK = {"pathology": 0, "evidence": 1, "rule": 2, "concept": 3, "source": 4, "case": 5, "other": 6, "statistic": 7}


def _entries(g) -> list:
    """What a search compares: the labels, codes and citation keys of the named resources, the name each is shown
    under (a source's author and year), and for a question the plain complaint the Consultation page calls it
    ('Black stools' for 'Stools that were black (like coal)')."""
    key = (id(g), len(g) if hasattr(g, "__len__") else 0)
    if key not in _INDEX:
        found = {}
        for p in (RDFS.label, DDX.code, DDX.citationKey):
            for s, _p, o in g.triples((None, p, None)):
                if isinstance(s, URIRef) and isinstance(o, Literal):
                    found.setdefault(s, set()).add(str(o).lower())
        entries = []
        for s, texts in found.items():
            lab, k = label(g, s), kind(g, s)
            plain = {complaint(lab).lower()} if k == "evidence" else set()
            entries.append((s, texts | {lab.lower()} | plain, lab, k))
        _INDEX.clear()
        _INDEX[key] = entries
    return _INDEX[key]


def search(g, query: str, limit: int = 20, extra=None) -> list[dict]:
    """Resources whose label or code contains the query: exact matches first, then those that start with it, then
    the ones that contain a word starting with it, then any; pathologies before questions, rules and the rest."""
    q = " ".join((query or "").lower().split())
    if not q:
        return []
    entries = list(_entries(g))
    if extra is not None:                              # the run of a case: small, so not indexed
        for s, _p, o in list(extra.triples((None, RDFS.label, None))) + list(extra.triples((None, DDX.code, None))):
            if isinstance(s, URIRef) and isinstance(o, Literal):
                entries.append((s, {str(o).lower()}, str(o), kind(extra, s)))
    hits = []
    for s, texts, lab, k in entries:
        score = min((0 if t == q else 1 if t.startswith(q) else 2 if re.search(r"\b" + re.escape(q), t) else 3)
                    for t in texts) if any(q in t for t in texts) else None
        if score is not None:
            hits.append((score, _RANK.get(k, 6), lab.lower(), s, lab, k))
    hits.sort(key=lambda h: h[:3])
    seen, out = set(), []
    for sc, _r, _l, s, lab, k in hits:
        if s not in seen:
            seen.add(s)
            out.append({"id": curie(s), "label": lab, "kind": k, "kind_label": KIND_LABELS[k], "exact": sc == 0})
        if len(out) >= limit:
            break
    return out


def only_exact(results: list[dict]) -> dict | None:
    """The one result whose name or code is the query itself, if exactly one is: the page then centres on it at once
    (the visitor picked a name the search box suggested) and still lists the other matches."""
    exact = [r for r in results if r["exact"]]
    return exact[0] if len(exact) == 1 else None


# ------------------------------------------------------------------------------------------------ starting points
# For a visitor who does not know what to search for, the page opens with starting points (start_points()): questions
# the graph answers, each leading to the resource that answers it; the 49 pathologies by ICD-10 chapter, under a plain
# name of the chapter; the common complaints of the Consultation page; and what each colour of node is. The search box
# suggests the names of the pathologies, the complaints, the scores and the triage levels (names()).

TOURS = (   # question, the focus that answers it (or a case), what the drawing then shows
    ("Which diseases can cause a cough?", ":E_201", None,
     "A question of the DDXPlus questionnaire, the diseases it is a symptom of, the rules that read it and its "
     "statistics."),
    ("What does DDX-ES know about pulmonary embolism?", ":PulmonaryEmbolism", None,
     "A disease with its symptoms, its risk factors, its ICD-10 chapter and the rules that conclude it."),
    ("Which rules can make a case an emergency?", ":Emergency", None,
     "The triage level Emergency and the red-flag rules that conclude it."),
    ("Where does a rule come from?", ":Rule_D-PE-1", None,
     "One rule: its premise and conclusion as linked parts, its certainty factor and the publication it comes from."),
    ("How is the Wells score for pulmonary embolism counted?", ":Score_WellsPE", None,
     "A clinical score, the answers it adds up and the rules that read it."),
    ("How did DDX-ES reach the diagnosis of a patient?", None, "T002456",
     "One recorded patient: the answers, the rule firings and what they concluded, written as PROV-O."),
    ("How is the ontology organised?", ":Pathology", None,
     "A class of the ontology: its superclasses, its subclasses and the diseases that are its instances."),
)

CHAPTERS = {   # ICD-10 chapter -> the plain name the starting points give it
    "I": "Infections", "II": "Cancers", "III": "Blood and immune system", "V": "Mental health",
    "VI": "Nervous system", "VIII": "Ear", "IX": "Heart and blood vessels", "X": "Lungs and airways",
    "XI": "Digestive system", "XIII": "Muscles and connective tissue", "XVIII": "Signs and symptoms",
    "XIX": "Injury, poisoning and allergy",
}

KIND_NOTES = {   # what each kind of node is, for the key of the starting points
    "pathology": "a disease that DDX-ES can conclude, with its ICD-10 chapter.",
    "evidence": "a question of the DDXPlus questionnaire, or one of its answers.",
    "rule": "an IF–THEN rule with its certainty factor; its premise and its conclusion are drawn as its parts.",
    "concept": "what rules conclude on the way: a clinical concept, a score, a recommendation.",
    "source": "the publication a rule comes from.",
    "statistic": "how often a finding goes with a disease in DDXPlus; it calibrates the certainty factors.",
    "case": "a patient, the answers, the rule firings and what they concluded (PROV-O).",
    "other": "a class or a property of the ontology, a triage level.",
    "structure": "a part of a rule with no name of its own (a blank node).",
}


def start_points(kb, common: list[dict]) -> dict:
    """The starting points of the Graph page: the TOURS, the pathologies by ICD-10 chapter (most pathologies first),
    the common complaints (from complaints.picker()) and the key to the kinds of node."""
    by_chapter: dict = defaultdict(list)
    for d, p in kb.pathologies.items():
        by_chapter[p.chapter].append({"id": ":" + d, "name": p.name})
    diseases = [{"chapter": c, "title": CHAPTERS.get(c, f"ICD-10 {c}"),
                 "items": sorted(by_chapter[c], key=lambda x: x["name"].lower())}
                for c in sorted(by_chapter, key=lambda c: (-len(by_chapter[c]), c))]
    tours = [{"question": q, "node": node, "case": case, "what": what} for q, node, case, what in TOURS]
    complaints = [{"id": ":" + c["code"], "label": c["label"]} for c in common]
    return {"tours": tours, "diseases": diseases, "n_diseases": len(kb.pathologies), "complaints": complaints,
            "kinds": KIND_NOTES}


def names(g, kb) -> list[str]:
    """The names the search box suggests: the pathologies, the complaints (under the plain names of the Consultation
    page, which the search knows as well), the clinical scores and the triage levels."""
    found = {label(g, DDX[d]) for d in kb.pathologies}
    found |= {complaint(e.label) for e in kb.evidences.values() if e.dtype == "B" and e.kind == "symptom"}
    for cls in (DDX.ClinicalScore, DDX.TriageLevel):
        found |= {label(g, s) for s in g.subjects(RDF.type, cls) if isinstance(s, URIRef)}
    return sorted(found, key=str.lower)
