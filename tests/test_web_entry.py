"""The ways into the web interface for a visitor who does not know the clinical names: the main-complaint picker of the
Consultation page (web/complaints.py) and the starting points of the Graph page (web/graphview.py)."""
import re

import pytest

from ddxes.paths import PROCESSED
from test_web import _keep_cookies, call

pytestmark = pytest.mark.skipif(not (PROCESSED / "sample_patients.json").exists(), reason="demo patients not built")


@pytest.fixture(scope="module")
def app():
    from ddxes.web.app import create_app
    return create_app()


@pytest.fixture(scope="module")
def svc():
    from ddxes.web.views import Services
    return Services.get()


# ------------------------------------------------------------------------------------------------ complaint picker
def test_groups_hold_every_complaint_once(svc):
    from ddxes.web.complaints import GROUPS
    grouped = [c for _key, _title, codes in GROUPS for c in codes.split()]
    assert len(grouped) == len(set(grouped)), "a complaint is in two groups"
    assert set(grouped) == {e.code for e in svc.complaints}


def test_picker_puts_the_most_common_complaints_first(svc):
    from ddxes.web.complaints import COMMON, picker
    pk = picker(svc, "E_201")
    assert [it["code"] for it in pk["common"]][:3] == ["E_53", "E_66", "E_201"]   # pain, breathlessness, cough
    assert len(pk["common"]) == COMMON and pk["counted_on"] == "validation" and 0.5 < pk["share"] < 0.7
    assert pk["selected"] == "E_201" and pk["selected_label"] == "cough" and not pk["open"]
    listed = [it["code"] for g in pk["groups"] for it in g["items"]]
    assert sorted(listed) == sorted(e.code for e in svc.complaints)            # every complaint once in the groups
    twins = {it["code"] for g in pk["groups"] for it in g["items"] if it["common"]}
    assert twins == {it["code"] for it in pk["common"]}                        # a common one is a second label there
    assert picker(svc, "E_140")["open"]                                         # black stools: not a common one
    assert "sesak" in next(it["find"] for it in pk["common"] if it["code"] == "E_66")


def test_complaints_read_as_complaints(svc):
    from ddxes.web.views import complaint
    for e in svc.complaints:
        c = complaint(e.label)
        assert not re.search(r"\byou(r)?\b", c, re.I), c                      # third person, as in a case presentation
        assert not re.match(r"(Are|Do|Does|Did|Have|Has|Is|Find|Felt|Dying|In contact)\b", c), c
        assert len(c) <= 64, c


def test_consultation_starts_from_the_picker(app):
    page = call(app, "GET", "/consult")[2]
    assert not re.search(r'<select[^>]*name="complaint"', page)                 # no long drop-down list any more
    radios = re.findall(r'<input class="cc__radio" type="radio" name="complaint" id="cc-(E_\d+)"', page)
    assert len(radios) == len(set(radios)) == 96
    assert re.search(r'id="cc-E_201" value="E_201" checked', page)
    assert "All 96 complaints, by part of the body" in page and 'for="cc-E_201"' in page
    status, headers, _ = call(app, "POST", "/consult/start", form={"age": "50", "sex": "M", "complaint": "E_140"})
    assert status == 303
    page = call(app, "GET", "/consult", cookies=_keep_cookies({}, headers))[2]
    assert "A 50-year-old man. Main complaint: black stools." in page


# ------------------------------------------------------------------------------------------------ graph page
def test_starting_points_lead_to_resources(svc):
    from ddxes.web import graphview as GV
    from ddxes.web.complaints import picker
    g = svc.kb.graph
    start = GV.start_points(svc.kb, picker(svc, None)["common"])
    for t in start["tours"]:
        if t["case"]:
            assert t["case"] in svc.patient, t
        else:
            assert GV.exists(g, GV.resolve(t["node"])), t
    ids = [d["id"] for ch in start["diseases"] for d in ch["items"]]
    assert len(ids) == start["n_diseases"] == 49 and all(GV.exists(g, GV.resolve(i)) for i in ids)
    assert start["diseases"][0]["title"] == "Lungs and airways"                 # the chapter with the most of them
    assert all(GV.exists(g, GV.resolve(c["id"])) for c in start["complaints"])
    assert set(start["kinds"]) == set(GV.KIND_LABELS)


def test_graph_page_opens_on_its_starting_points(app):
    page = call(app, "GET", "/graph")[2]
    assert '<details class="gstart" open>' in page and "Questions the graph answers" in page
    assert 'href="/graph?node=%3AE_201"' in page and '<optgroup label="Lungs and airways (ICD-10 X)">' in page
    assert '<datalist id="graph-names">' in page and '<option value="Black stools">' in page
    page = call(app, "GET", "/graph?node=%3AE_201")[2]
    assert '<details class="gstart">' in page                                   # folded once a start is taken


def test_search_centres_on_an_exact_name(app):
    page = call(app, "GET", "/graph?q=Pulmonary+embolism")[2]
    assert '<h2 class="graph__name">Pulmonary embolism</h2>' in page and "matches for" in page
    page = call(app, "GET", "/graph?q=black+stools")[2]                         # the plain name of a complaint
    assert "http://example.org/ddx#E_140" in page
    page = call(app, "GET", "/graph?q=wells")[2]                                # a source by its author
    assert "Wells et al. 2000" in page


def test_a_source_is_named_by_author_and_year(svc):
    from ddxes.web import graphview as GV
    assert GV.label(svc.kb.graph, GV.resolve(":Src_wells2000")) == "Wells et al. 2000"
    assert GV.label(svc.kb.graph, GV.resolve(":Src_konstantinides2020")) == "Konstantinides et al. 2020"
