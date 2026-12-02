"""Smoke tests of the web interface: every page renders and a consultation runs from start to finish.

A minimal ASGI driver keeps the test free of an HTTP client dependency.
"""
import asyncio
import re
import urllib.parse

import pytest

from ddxes.paths import PROCESSED, RESULTS

pytestmark = pytest.mark.skipif(not (PROCESSED / "sample_patients.json").exists(), reason="demo patients not built")


def call(app, method, path, form=None, cookies=None):
    path_only, _, query = path.partition("?")
    body = urllib.parse.urlencode(form or {}, doseq=True).encode()
    headers = [(b"host", b"testserver")]
    if form is not None:
        headers.append((b"content-type", b"application/x-www-form-urlencoded"))
    if cookies:
        headers.append((b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode()))
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
             "path": path_only, "raw_path": path_only.encode(), "query_string": query.encode(), "root_path": "",
             "headers": headers, "client": ("127.0.0.1", 50000), "server": ("testserver", 80)}
    inbox = [{"type": "http.request", "body": body, "more_body": False}]
    sent = []

    async def receive():
        if inbox:
            return inbox.pop(0)
        await asyncio.Event().wait()     # the client stays connected until the response is complete

    async def send(message):
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    headers = [(k.decode().lower(), v.decode()) for k, v in start["headers"]]
    text = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode("utf-8", "replace")
    return start["status"], headers, text


@pytest.fixture(scope="module")
def app():
    from ddxes.web.app import create_app
    return create_app()


def test_pages_render(app):
    for path, needle in [("/consult", "Start a consultation"), ("/cases", "Case analysis"), ("/kb", "Knowledge base"),
                         ("/kb?tab=pathologies&d=Pneumonia", "Pneumonia"), ("/kb?tab=sources", "Wells"),
                         ("/kb?f=1&cat=triage&fid=faithful&fid=partial&fid=proxy&q=sepsis", "Kind of rule"),
                         ("/sparql", "Query the knowledge graph"), ("/graph", "Explore the knowledge graph"),
                         ("/static/css/app.css", "--ink"), ("/static/js/graph.js", "Fruchterman")]:
        status, _, text = call(app, "GET", path)
        assert status == 200, path
        assert needle in text, path
    if (RESULTS / "main.json").exists():
        assert "Diagnostic accuracy" in call(app, "GET", "/evaluation")[2]


def test_case_explanations(app):
    for tab in ("how", "whynot", "concepts", "trace", "provenance", "sparql"):
        status, _, text = call(app, "GET", f"/cases?patient=T002456&tab={tab}")
        assert status == 200, tab
        assert "Pulmonary embolism" in text
    assert '<svg class="proof"' in call(app, "GET", "/cases?patient=T002456&tab=how")[2]
    sparql = call(app, "GET", "/cases?patient=T002456&tab=sparql")[2]
    assert "DiagnosisInference" in sparql and "T-PE" in sparql and "/sparql?patient=T002456&amp;query=" in sparql
    status, headers, ttl = call(app, "GET", "/cases/T002456/provenance.ttl")
    assert status == 200 and dict(headers)["content-type"].startswith("text/turtle") and "prov:" in ttl


def test_sparql(app):
    q12 = (PROCESSED.parent.parent / "queries" / "q12-ask-guideline.rq").read_text(encoding="utf-8")
    assert "Answer: yes" in call(app, "POST", "/sparql", form={"query": q12, "patient": ""})[2]
    assert "did not run" in call(app, "POST", "/sparql", form={"query": "SELECT nonsense", "patient": ""})[2]


def _keep_cookies(cookies, headers):
    """Update the cookie jar from Set-Cookie headers, as a browser does (the consultation lives in the cookie)."""
    for k, v in headers:
        if k == "set-cookie":
            name, _, rest = v.partition("=")
            value = rest.split(";")[0]
            if "max-age=0" in v.lower() or "expires=thu, 01 jan 1970" in v.lower():
                cookies.pop(name, None)
            else:
                cookies[name] = value
    return cookies


def _run_consultation(app, before_each=lambda: None):
    """Answer every question with no (or the first option) until the consultation ends; return its last page."""
    before_each()
    status, headers, _ = call(app, "POST", "/consult/start", form={"age": "63", "sex": "F", "complaint": "E_66"})
    assert status == 303
    cookies = _keep_cookies({}, headers)
    before_each()
    page = call(app, "GET", "/consult", cookies=cookies)[2]
    assert "Question 1" in page and "Why this question" in page
    assert "A 63-year-old woman. Main complaint: shortness of breath or difficulty breathing." in page
    for _ in range(30):
        m = re.search(r'name="evidence" value="([^"]+)"', page)
        if not m:
            break
        value = re.search(r'name="value"[^>]*value="([^"]+)"', page) or re.search(r'value="([^"]+)"[^>]*name="value"', page)
        form = {"evidence": m.group(1), "value": "no" if 'value="no"' in page else value.group(1)}
        before_each()
        status, headers, _ = call(app, "POST", "/consult/answer", form=form, cookies=cookies)
        assert status == 303
        _keep_cookies(cookies, headers)
        assert len(cookies["ddxes_session"]) < 4000
        before_each()
        page = call(app, "GET", "/consult", cookies=cookies)[2]
    assert "Consultation complete" in page and 'id="explanation"' in page
    return page, cookies


def test_consultation_runs_to_the_end(app):
    _page, cookies = _run_consultation(app)
    status, headers, _ = call(app, "POST", "/consult/undo", form={}, cookies=cookies)
    assert status == 303
    _keep_cookies(cookies, headers)
    assert "Question" in call(app, "GET", "/consult", cookies=cookies)[2]
    assert "SPARQL" in call(app, "GET", "/consult?explain=1&tab=sparql", cookies=cookies)[2]
    status, headers, _ = call(app, "POST", "/consult/reset", form={}, cookies=cookies)
    assert status == 303 and "ddxes_session" not in _keep_cookies(cookies, headers)
    assert "Start a consultation" in call(app, "GET", "/consult", cookies=cookies)[2]


def test_consultation_continues_in_a_fresh_process(app):
    """A serverless host may answer every request from a new process: the consultation is rebuilt from its cookie."""
    from ddxes.web import views as V
    sessions = V.Services.get().sessions
    kept, _ = _run_consultation(app)
    rebuilt, _ = _run_consultation(app, before_each=sessions.clear)
    strip = lambda page: re.sub(r"\s+", " ", page.split('id="explanation"')[0])  # noqa: E731
    assert strip(kept) == strip(rebuilt)


def test_tampered_cookie_starts_afresh(app):
    for bad in ("garbage", "eJxLTEoGAAJNASc", ""):
        status, _, page = call(app, "GET", "/consult", cookies={"ddxes_session": bad} if bad else None)
        assert status == 200 and "Start a consultation" in page


def test_free_text_intake_flow(app, monkeypatch):
    """Description -> reading to confirm -> consultation that starts from the confirmed answers (model stubbed)."""
    from ddxes import intake, llm
    from test_intake import READING, TEXT
    monkeypatch.setattr(llm, "configured", lambda *a, **k: [(llm.PROVIDERS[0], "test-model", "not-a-key")])
    assert "Or describe the patient in your own words" in call(app, "GET", "/consult")[2]
    monkeypatch.setattr(intake, "read", lambda kb, text, **k: intake.parse(kb, TEXT, READING))
    status, _, page = call(app, "POST", "/consult/intake", form={"text": TEXT})
    assert status == 200 and "Check what the description says" in page and "really short of breath" in page
    tokens = re.findall(r'name="finding" value="([^"]+)"', page)
    assert {"E_66=yes", "E_151=yes", "E_196=yes", "E_91=no"} <= set(tokens)
    form = {"age": "39", "sex": "M", "complaint": "E_66", "finding": [t for t in tokens if t != "E_196=yes"],
            "description": TEXT}
    status, headers, _ = call(app, "POST", "/consult/start", form=form)
    sid = next(v for k, v in headers if k == "set-cookie").split(";")[0].split("=", 1)[1]
    page = call(app, "GET", "/consult", cookies={"ddxes_session": sid})[2]
    assert "From the description" in page and "Where is the swelling located?" in page
    assert "Have you had surgery within the last month?</span>" not in page      # unticked: asked, not prefilled


def test_language_model_key_sidebar(app, monkeypatch):
    """A key entered in the sidebar stays in the browser's cookie, is never shown, and is used for the intake."""
    from ddxes import intake, llm
    from test_intake import READING, TEXT
    monkeypatch.setattr(llm, "read_env_file", lambda *a, **k: {})            # no server key
    for var in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    page = call(app, "GET", "/consult")[2]
    assert "Language-model key" in page and "None: the free-text intake is off" in page
    # without a key the box is shown but disabled, says where to enter a key, and nothing asks for attention yet
    assert "Or describe the patient in your own words" in page and 'readonly aria-disabled="true"' in page
    assert "Enter your language-model key to use this box" in page and 'href="#llm-key" data-open-keys' in page
    assert "keys--attn" not in page and "btn--attn" not in page
    # a description sent anyway is not read; the page highlights both key buttons instead (top bar and under the box)
    monkeypatch.setattr(intake, "read", lambda *a, **k: pytest.fail("the intake ran without a key"))
    status, _, tried = call(app, "POST", "/consult/intake", form={"text": TEXT})
    assert status == 200 and 'class="keys keys--attn"' in tried and "Enter your language-model key" in tried
    assert '<a class="btn btn--quiet btn--attn" href="#llm-key" data-open-keys>Enter a key</a>' in tried
    assert call(app, "POST", "/consult/intake", form={"text": ""})[0] == 200      # even an empty one gets the advice

    key = "gsk_TEST-0123456789-abcd"
    status, headers, _ = call(app, "POST", "/settings/llm", form={"provider": "groq", "key": key, "model": "",
                                                                  "next": "/kb?tab=sources"})
    cookie = next(v for k, v in headers if k == "set-cookie")
    assert status == 303 and dict(headers)["location"] == "/kb?tab=sources"
    assert "httponly" in cookie.lower() and "samesite=strict" in cookie.lower()
    cookies = {"ddxes_llm": cookie.split(";")[0].split("=", 1)[1]}
    page = call(app, "GET", "/consult", cookies=cookies)[2]
    assert "Your Groq key ending in …abcd" in page and key not in page
    assert "Or describe the patient in your own words" in page and 'aria-disabled="true"' not in page

    seen = {}
    def fake_read(kb, text, **k):
        seen.update(k)
        return intake.parse(kb, TEXT, READING)
    monkeypatch.setattr(intake, "read", fake_read)
    status, _, page = call(app, "POST", "/consult/intake", form={"text": TEXT}, cookies=cookies)
    assert status == 200 and seen["providers"] == ["groq"] and seen["env"] == {"GROQ_API_KEY": key}

    status, headers, _ = call(app, "POST", "/settings/llm", form={"provider": "groq", "key": "short", "next": "/consult"})
    assert status == 303 and "llm_error=" in dict(headers)["location"]
    assert "does not look like an API key" in call(app, "GET", dict(headers)["location"])[2]
    assert call(app, "POST", "/settings/llm", form={"provider": "openrouter", "key": key, "next": "/"})[0] == 303
    status, headers, _ = call(app, "POST", "/settings/llm/clear", form={"next": "/consult"}, cookies=cookies)
    assert status == 303 and any(k == "set-cookie" and "ddxes_llm=" in v and "max-age=0" in v.lower() for k, v in headers)
    status, headers, _ = call(app, "POST", "/settings/llm", form={"provider": "groq", "key": key, "next": "//evil.example"})
    assert dict(headers)["location"] == "/consult"


SPARQL_TAB = "/consult?explain=1&tab=sparql"


def _case_of(page: str) -> str:
    """The case's IRI named on the SPARQL tab."""
    return re.search(r"describe this case as <code>(:Patient_[^<]+)</code>", page).group(1)


def test_each_consultation_is_a_case_of_its_own(app):
    """A consultation gets its own case IRI, kept in the cookie: through a fresh process and an undo, never reused."""
    from ddxes.web import views as V
    _page, cookies = _run_consultation(app)
    case = _case_of(call(app, "GET", SPARQL_TAB, cookies=cookies)[2])
    assert re.fullmatch(r":Patient_C[0-9a-f]{8}", case)
    V.Services.get().sessions.clear()
    assert _case_of(call(app, "GET", SPARQL_TAB, cookies=cookies)[2]) == case
    _keep_cookies(cookies, call(app, "POST", "/consult/undo", form={}, cookies=cookies)[1])
    assert _case_of(call(app, "GET", SPARQL_TAB, cookies=cookies)[2]) == case
    _page, other = _run_consultation(app)
    assert _case_of(call(app, "GET", SPARQL_TAB, cookies=other)[2]) != case


def test_add_a_case_to_graphdb(app, monkeypatch):
    """The SPARQL tab writes the run shown into GraphDB, into the case's own named graph (GraphDB stubbed)."""
    from rdflib import RDF, Graph

    from ddxes import graphdb
    from ddxes.paths import DDX
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.delenv("DDXES_GRAPHDB", raising=False)
    puts = []
    monkeypatch.setattr(graphdb, "put_turtle",
                        lambda data, graph, **k: puts.append((Graph().parse(data=data, format="turtle"), graph)))

    _page, cookies = _run_consultation(app)
    page = call(app, "GET", SPARQL_TAB, cookies=cookies)[2]
    cid = _case_of(page).removeprefix(":Patient_")
    assert "Add this case to GraphDB" in page and page.count(">Open in GraphDB</a>") == 4
    assert "http://localhost:7200/sparql?repositoryId=ddx-es&amp;query=PREFIX" in page
    assert f"DROP SILENT GRAPH &lt;http://example.org/ddx/graph/provenance-{cid}&gt;" in page   # the update, as well
    status, headers, _ = call(app, "POST", "/graphdb/push", form={"target": "consultation",
                                                                  "next": SPARQL_TAB + "#explanation"}, cookies=cookies)
    location = dict(headers)["location"]
    assert status == 303 and location.startswith(SPARQL_TAB + "&graphdb_added=") and location.endswith("#explanation")
    g, graph = puts[-1]
    assert graph == f"http://example.org/ddx/graph/provenance-{cid}"
    assert (DDX[f"Patient_{cid}"], RDF.type, DDX.Patient) in g          # a consultation brings its own answers
    shown = call(app, "GET", location.partition("#")[0], cookies=cookies)[2]
    assert f"Added to GraphDB: {len(g)} triples of :Patient_{cid}" in shown

    # a demo patient's answers are already in the graph `cases`: only the run is written
    back = "/cases?patient=T002456&tab=sparql"
    assert call(app, "POST", "/graphdb/push", form={"target": "T002456", "next": back})[0] == 303
    g, graph = puts[-1]
    assert graph.endswith("/provenance-T002456") and (DDX.Patient_T002456, RDF.type, DDX.Patient) not in g
    assert (None, DDX.aboutCase, DDX.Patient_T002456) in g

    def down(*a, **k):
        raise graphdb.GraphDBError("GraphDB is not reachable at http://localhost:7200: connection refused.")
    monkeypatch.setattr(graphdb, "put_turtle", down)
    status, headers, _ = call(app, "POST", "/graphdb/push", form={"target": "T002456", "next": back})
    assert "graphdb_error=" in dict(headers)["location"]
    assert "GraphDB is not reachable" in call(app, "GET", dict(headers)["location"])[2]
    assert dict(call(app, "POST", "/graphdb/push", form={"target": "nobody", "next": back})[1])["location"] == "/cases"


def test_graphdb_is_off_when_deployed(app, monkeypatch):
    """A hosted deployment cannot reach GraphDB on the visitor's computer: no button, and the route refuses. The page
    hands over the run as a SPARQL update instead, and its links open the visitor's own Workbench."""
    from ddxes import graphdb
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setattr(graphdb, "put_turtle", lambda *a, **k: pytest.fail("GraphDB written to on Vercel"))
    page = call(app, "GET", "/cases?patient=T002456&tab=sparql")[2]
    assert "Add this case to GraphDB" not in page and "this server cannot reach" in page
    assert 'data-copy="gdb-update"' in page and 'id="gdb-update"' in page
    assert "DROP SILENT GRAPH &lt;http://example.org/ddx/graph/provenance-T002456&gt;" in page
    assert page.count(">Open in GraphDB</a>") == 4 and "http://localhost:7200/sparql?repositoryId=ddx-es" in page
    status, headers, _ = call(app, "POST", "/graphdb/push", form={"target": "T002456", "next": "/cases?patient=T002456"})
    assert status == 303 and "graphdb_error=" in dict(headers)["location"]


def test_update_for_the_workbench_writes_the_run():
    """The SPARQL update handed to the Workbench, applied to an empty store, gives exactly the run's PROV-O graph in
    the case's named graph (with or without the patient's answers), and running it again replaces it."""
    from rdflib import Dataset, URIRef
    from rdflib.compare import isomorphic

    from ddxes import graphdb
    from ddxes.provenance import result_to_graph
    from ddxes.web import views as V
    svc = V.Services.get()
    res = svc.case_result("T002456")
    for include_case in (False, True):
        g = result_to_graph(res, svc.kb, include_case=include_case)
        up = graphdb.graph_update(g, res.case.id)
        assert up["graph"] == "http://example.org/ddx/graph/provenance-T002456" and up["triples"] == len(g)
        assert up["text"].startswith("# DDX-ES") and "\nDROP SILENT GRAPH <" in up["text"]
        ds = Dataset()
        ds.update(up["text"])
        ds.update(up["text"])
        assert isomorphic(ds.graph(URIRef(up["graph"])), g), include_case
        assert len(ds.default_graph) == 0                   # nothing outside the named graph


def test_sparql_page_reads_your_consultation(app):
    """A consultation lives only in the browser's cookie. Its SPARQL tab links to the SPARQL page, which rebuilds it
    from the cookie and returns the same rows; without the cookie the page says so instead of returning nothing."""
    _page, cookies = _run_consultation(app)
    tab = call(app, "GET", SPARQL_TAB, cookies=cookies)[2]
    counts = [int(n) for n in re.findall(r"(\d+) rows? in \d+ ms", tab)]
    links = [h.replace("&amp;", "&") for h in re.findall(r'href="(/sparql\?consultation=1&amp;query=[^"]+)"', tab)]
    assert len(counts) == len(links) == 4
    case = _case_of(tab)
    for n, link in zip(counts, links):
        page = call(app, "GET", link, cookies=cookies)[2]
        found = re.search(r'id="res-title">\s*([\d,]+) rows?', page)
        assert found and int(found.group(1).replace(",", "")) == n, link
        assert f"your consultation {case}" in page and f"Add my consultation <code>{case}</code>" in page
    assert "There is no consultation in this browser" in call(app, "GET", links[0])[2]
    form = {"query": urllib.parse.parse_qs(links[0].partition("?")[2])["query"][0], "patient": "",
            "with_consultation": "on"}
    assert f"{counts[0]} row" in call(app, "POST", "/sparql", form=form, cookies=cookies)[2]


def test_graph_page_draws_a_resource_with_its_links(app):
    """The Graph page and its data route: a rule's blank-node structure is drawn inside the rule, lists as their
    members, under identifiers that are the same from above and from below; big groups are capped and counted."""
    import json
    page = call(app, "GET", "/graph")[2]
    assert 'id="graph-data"' in page and "Links of Pulmonary embolism" in page and 'href="/graph"' in page
    status, _, body = call(app, "GET", "/graph/data?node=:Rule_D-PE-1")
    rule = json.loads(body)
    edges = {(e["s"], e["p"], e["o"]) for e in rule["edges"]}
    assert status == 200 and rule["focus"] == ":Rule_D-PE-1"
    assert (":Rule_D-PE-1", ":asserts", ":Rule_D-PE-1/:asserts[0]") in edges
    assert (":Rule_D-PE-1/:asserts[0]", ":concludesPathology", ":PulmonaryEmbolism") in edges
    assert not any(p in ("rdf:first", "rdf:rest") for _s, p, _o in edges)      # a list is drawn as its members
    labels = {n["id"]: n["label"] for n in rule["nodes"]}
    assert labels[":Rule_D-PE-1"] == "D-PE-1" and labels[":Rule_D-PE-1/:asserts[0]"] == "Diagnosis consequent"
    blank = {n["id"] for n in rule["nodes"] if n["blank"]}
    # from below: pulmonary embolism reaches the same consequent of D-PE-1, under the same identifier
    pe = json.loads(call(app, "GET", "/graph/data?node=:PulmonaryEmbolism")[2])
    assert ":Rule_D-PE-1/:asserts[0]" in {n["id"] for n in pe["nodes"]} and ":Rule_D-PE-1/:asserts[0]" in blank
    stats = next(g for g in pe["groups"] if g["dir"] == "in" and g["predicate"] == ":ofPathology")
    assert stats["total"] == 89 and stats["shown"] == 12
    assert sum(1 for e in pe["edges"] if e["p"] == ":ofPathology" and e["o"] == ":PulmonaryEmbolism") == 12
    assert call(app, "GET", "/graph/data?node=:NoSuchThing")[0] == 404
    assert "Nothing in the graph is called" in call(app, "GET", "/graph?node=:NoSuchThing")[2]
    found = call(app, "GET", "/graph?q=embolism")[2]
    assert "/graph?node=%3APulmonaryEmbolism" in found


def test_graph_of_a_case(app):
    """A demo patient's run and the visitor's own consultation can be drawn with the graph; the run's nodes are named
    by what they say, and a capped group still shows every kind of inference."""
    import json
    case = json.loads(call(app, "GET", "/graph/data?case=T002456")[2])
    assert case["focus"] == ":Patient_T002456"
    labels = {n["label"] for n in case["nodes"]}
    assert {"Patient T002456", "Diagnosis: Pulmonary embolism", "Triage: Emergency"} <= labels
    assert any(lab.startswith("Excluded: ") for lab in labels) and any(lab.startswith("Concept: ") for lab in labels)
    assert "Links of Patient T002456" in call(app, "GET", "/graph?case=T002456")[2]
    assert "There is no consultation in this browser" in call(app, "GET", "/graph?case=mine")[2]
    _page, cookies = _run_consultation(app)
    mine = json.loads(call(app, "GET", "/graph/data?case=mine", cookies=cookies)[2])
    assert re.fullmatch(r":Patient_C[0-9a-f]{8}", mine["focus"])
    assert 'href="/graph?case=mine"' in call(app, "GET", "/graph", cookies=cookies)[2]


def test_used_up_or_refused_key_points_to_the_sidebar(app, monkeypatch):
    """A provider that refuses for lack of quota (HTTP 429) or rejects the key (HTTP 401) gets advice, the highlighted
    Language model button and an "Enter another key" button in the warning; any other failure only reports the error."""
    from ddxes import intake, llm
    from test_intake import TEXT
    monkeypatch.setattr(llm, "configured", lambda *a, **k: [(llm.PROVIDERS[0], "test-model", "not-a-key")])
    cases = [("HTTP 429: Rate limit reached for model m on tokens per day (TPD)", "quota is used up", True),
             ("HTTP 401: Invalid API Key", "the provider refused the key", True),
             ("no connection: timed out", "no language model answered", False)]
    for reason, advice, attention in cases:
        def fail(*a, _reason=reason, **k):
            raise llm.LLMError(f"no language model answered (groq m: {_reason})", [("groq", "m", _reason)])
        monkeypatch.setattr(intake, "read", fail)
        status, _, page = call(app, "POST", "/consult/intake", form={"text": TEXT})
        assert status == 200 and advice in page and "could not be read" in page, reason
        assert ('class="keys keys--attn"' in page) is attention, reason
        assert ('btn--attn" href="#llm-key" data-open-keys>Enter another key</a>' in page) is attention, reason
    page = call(app, "GET", "/consult")[2]
    assert 'aria-disabled="true"' not in page and "keys--attn" not in page      # with a key the box is enabled
    assert "btn--attn" not in page and "Enter a key</a>" not in page
