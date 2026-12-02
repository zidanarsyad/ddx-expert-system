"""DDX-ES web interface: Starlette routes and Jinja2 templates.

Run with `ddxes serve` or `python -m ddxes.web` and open http://127.0.0.1:8000.

Pages: Consultation (goal-driven questioning with WHY), Case analysis (DDXPlus test patients), Knowledge base,
Graph (the knowledge graph drawn as nodes and links), SPARQL and Evaluation. Every page is rendered on the server and
works without JavaScript; `static/js/app.js` only swaps page regions in place and adds keyboard shortcuts, and
`static/js/graph.js` draws the Graph page, whose links are also listed as tables.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import pathlib
import random
import re
import secrets
import urllib.parse
import zlib

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from .. import graphdb
from ..consult import Consultation
from . import complaints as CC
from . import graphview as GV
from . import views as V

HERE = pathlib.Path(__file__).resolve().parent
COOKIE = "ddxes_session"
DEFAULT_PATIENT = "T002456"
DEFAULT_COMPLAINT = "E_201"

templates = Jinja2Templates(directory=str(HERE / "templates"))
MINUS = "−"


def _signed(v, digits=2):
    return f"{v:+.{digits}f}".replace("-", MINUS)


def _num(v, digits=3):
    return f"{v:.{digits}f}".replace("-", MINUS)


def _pct(v, digits=1):
    return f"{v * 100:.{digits}f}%"


templates.env.filters.update(signed=_signed, num=_num, pct=_pct, thousands=lambda n: f"{n:,}", ordinal=V.ordinal,
                             phrase=V.phrase, complaint=V.complaint)
def _asset_version() -> str:
    """A short hash of the stylesheet and the scripts, so that browsers fetch them again after an update."""
    h = hashlib.sha1()
    for f in ("css/app.css", "js/app.js", "js/graph.js"):
        h.update((HERE / "static" / f).read_bytes())
    return h.hexdigest()[:10]


templates.env.globals.update(TRIAGE_LEVELS=V.TRIAGE_ORDER, ASSET_VERSION=_asset_version())


def render(request: Request, name: str, section: str, **ctx) -> Response:
    return templates.TemplateResponse(request, name, {"section": section, "llm": _llm_status(request), **ctx})


# ------------------------------------------------------------------------------------------------ language-model key
# The sidebar lets a user enter an API key for the free-text intake. The key stays in that browser: it is kept in an
# HttpOnly cookie (scripts cannot read it), sent back with each request, and passed to the provider only when a
# description is read. Nothing is stored on the server, and the page shows only its last four characters.
LLM_COOKIE = "ddxes_llm"
LLM_PROVIDERS = [("groq", "Groq"), ("gemini", "Google Gemini"), ("openrouter", "OpenRouter")]
_KEY = re.compile(r"[\x21-\x7e]{10,300}")              # printable ASCII without spaces: safe in an HTTP header
_MODEL = re.compile(r"[A-Za-z0-9._/:@+-]{1,100}")


def _llm_choice(request: Request) -> dict | None:
    """The key this browser entered: {"p": provider, "k": key, "m": model}, or None."""
    raw = request.cookies.get(LLM_COOKIE)
    if not raw:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        p, k, m = data["p"], data["k"], data.get("m") or ""
    except (ValueError, TypeError, KeyError):
        return None
    if p not in dict(LLM_PROVIDERS) or not isinstance(k, str) or not _KEY.fullmatch(k) \
            or not isinstance(m, str) or (m and not _MODEL.fullmatch(m)):
        return None
    return {"p": p, "k": k, "m": m}


def _llm_env(choice: dict) -> tuple[list, dict]:
    """(providers, env) for llm.chat_json from the browser's key: that provider only, with its model if given."""
    from .. import llm
    prov = next(x for x in llm.PROVIDERS if x.name == choice["p"])
    env = {prov.key_var: choice["k"]}
    if choice["m"]:
        env[prov.model_vars[0]] = choice["m"]
    return [prov.name], env


def _llm_status(request: Request) -> dict:
    """What the sidebar shows: whose key the intake uses, never the key itself."""
    from .. import llm
    choice = _llm_choice(request)
    labels = dict(LLM_PROVIDERS)
    out = {"providers": LLM_PROVIDERS, "mine": choice is not None, "provider": "groq", "model": "", "tail": "",
           "error": request.query_params.get("llm_error", "")}
    if choice:
        providers, env = _llm_env(choice)
        model = next((m for _p, m, _k in llm.configured(providers, env)), "")
        out.update(provider=choice["p"], model=choice["m"], tail=choice["k"][-4:],
                   status=f"Your {labels[choice['p']]} key ending in …{choice['k'][-4:]}, model {model or 'none'}")
    else:
        server = llm.configured()
        out["status"] = (f"The server's key: {labels[server[0][0].name]}, model {server[0][1]}" if server
                         else "None: the free-text intake is off until a key is entered")
    return out


def _back(request: Request, form, **params) -> RedirectResponse:
    """Back to the page the sidebar was opened on (a local path only), optionally with a query parameter."""
    nxt = str(form.get("next") or "/consult")
    if not nxt.startswith("/") or nxt.startswith("//") or "\\" in nxt:
        nxt = "/consult"
    u = urllib.parse.urlsplit(nxt)
    q = [(k, v) for k, v in urllib.parse.parse_qsl(u.query) if k not in ("llm_error", "graphdb_added", "graphdb_error")]
    q += list(params.items())
    return see_other(urllib.parse.urlunsplit(("", "", u.path, urllib.parse.urlencode(q), u.fragment)))


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin") or request.headers.get("referer")
    return not origin or urllib.parse.urlsplit(origin).netloc == request.url.netloc


async def llm_save(request: Request) -> Response:
    form = await request.form()
    if not _same_origin(request):
        return Response("Forbidden", status_code=403)
    p, k, m = str(form.get("provider") or ""), str(form.get("key") or "").strip(), str(form.get("model") or "").strip()
    if p not in dict(LLM_PROVIDERS):
        return _back(request, form, llm_error="Choose a provider.")
    if not _KEY.fullmatch(k):
        return _back(request, form, llm_error="That does not look like an API key (10 to 300 characters, no spaces).")
    if m and not _MODEL.fullmatch(m):
        return _back(request, form, llm_error="A model name has letters, digits and . _ / : @ + - only.")
    if p == "openrouter" and not m:
        return _back(request, form, llm_error="OpenRouter needs a model name, for example nvidia/nemotron-3.5-super-vl:free.")
    value = base64.urlsafe_b64encode(json.dumps({"p": p, "k": k, "m": m}).encode()).decode().rstrip("=")
    resp = _back(request, form)
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    resp.set_cookie(LLM_COOKIE, value, max_age=60 * 60 * 24 * 7, httponly=True, samesite="strict", secure=secure)
    return resp


async def llm_clear(request: Request) -> Response:
    form = await request.form()
    if not _same_origin(request):
        return Response("Forbidden", status_code=403)
    resp = _back(request, form)
    resp.delete_cookie(LLM_COOKIE)
    return resp


def see_other(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


# ------------------------------------------------------------------------------------------------ consultation state
class ConsultState:
    """One consultation in progress: the engine's consultation plus what the page needs to show changes."""

    def __init__(self, cons: Consultation, description: str = ""):
        self.cons = cons
        self.description = description            # the free-text description the consultation started from, if any
        self.question = cons.next_question()      # computed once per answer: next_question() has side effects
        self.prev_triage = None
        self.prev_probs = None

    def answer(self, evidence, value):
        res = self.cons.result
        self.prev_triage = res.triage
        self.prev_probs = {h.pathology: h.probability for h in res.hypotheses}
        self.cons.answer(evidence, value)
        self.question = self.cons.next_question()

    def undo(self, svc):
        """Replay every answer but the last on a fresh consultation (selection is deterministic)."""
        old = self.cons
        cons = Consultation(svc.engine, age=old.age, sex=old.sex, chief_complaint=old.chief_complaint,
                            prefilled=old.prefilled, case_id=old.case_id)
        for e, v in old.asked[:-1]:
            cons.next_question()
            cons.answer(e, v)
        self.__init__(cons, self.description)


# The consultation lives in the browser's cookie, not in this process: the cookie holds the inputs (age, sex, complaint,
# prefilled findings, the answers so far), and the server rebuilds the consultation by replaying them, which the
# deterministic question selection makes exact. Any process can therefore continue any consultation, as on a
# serverless host that runs several short-lived instances. The rebuilt states are cached per cookie value.
MAX_ANSWERS = 150
MAX_COOKIE = 3800
CASE_ID = re.compile(r"consultation|C[0-9a-f]{8}")     # :Patient_C1a2b3c4d in the graph, one per consultation


def _encode_value(v):
    return v if isinstance(v, (bool, int)) else sorted(v)


def _decode_value(kb, evidence: str, v):
    ev = kb.evidences.get(evidence)
    if ev is None:
        raise ValueError(evidence)
    if ev.dtype == "B":
        if not isinstance(v, bool):
            raise ValueError(v)
        return v
    if ev.is_scale:
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 10:
            raise ValueError(v)
        return v
    if not isinstance(v, list) or not v or not all(isinstance(x, str) and x in ev.values for x in v):
        raise ValueError(v)
    return set(v)


def _encode_state(state: ConsultState) -> str:
    c = state.cons
    data = {"v": 1, "id": c.case_id, "age": c.age, "sex": c.sex, "cc": c.chief_complaint, "desc": state.description,
            "pre": [[e, _encode_value(v)] for e, v in c.prefilled], "asked": [[e, _encode_value(v)] for e, v in c.asked]}
    while True:
        raw = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        token = base64.urlsafe_b64encode(zlib.compress(raw, 9)).decode("ascii").rstrip("=")
        if len(token) <= MAX_COOKIE or not data["desc"]:
            return token
        data["desc"] = data["desc"][: len(data["desc"]) // 2]       # keep the cookie under the browsers' limit


def _decode_state(svc, token: str) -> ConsultState | None:
    """Rebuild a consultation from its cookie; anything malformed or inconsistent gives None (a fresh start)."""
    try:
        packed = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        z = zlib.decompressobj()
        raw = z.decompress(packed, 64_000)
        if z.unconsumed_tail:
            return None
        data = json.loads(raw)
        kb = svc.kb
        age, sex, cc, desc = data["age"], data["sex"], data["cc"], data.get("desc") or ""
        cid = data.get("id") or "consultation"
        if not isinstance(cid, str) or not CASE_ID.fullmatch(cid):
            return None
        if (data.get("v") != 1 or isinstance(age, bool) or not isinstance(age, int) or not 0 <= age <= 110
                or sex not in ("F", "M") or cc not in kb.evidences or not isinstance(desc, str)):
            return None
        pre = [(e, _decode_value(kb, e, v)) for e, v in data["pre"][:MAX_ANSWERS]]
        asked = [(e, _decode_value(kb, e, v)) for e, v in data["asked"][:MAX_ANSWERS]]
    except (ValueError, TypeError, KeyError, zlib.error, json.JSONDecodeError):
        return None
    state = ConsultState(Consultation(svc.engine, age=age, sex=sex, chief_complaint=cc, prefilled=pre, case_id=cid),
                         desc[:1500])
    for e, v in asked:
        if state.question is None or state.question.evidence != e:
            break                                   # the stored answers no longer match the questions: stop here
        state.answer(e, v)
    return state


def _session(request: Request):
    """(cookie value, consultation state or None)."""
    token = request.cookies.get(COOKIE)
    if not token:
        return None, None
    svc = V.Services.get()
    state = svc.sessions.touch(token)
    if state is None:
        state = _decode_state(svc, token)
        if state is not None:
            svc.sessions.put(token, state)
    return token, state


def _save(svc, resp: Response, old_token: str | None, state: ConsultState) -> Response:
    """Store a changed consultation: a new cookie value, and the cache entry under it."""
    if old_token:
        svc.sessions.pop(old_token, None)
    token = _encode_state(state)
    svc.sessions.put(token, state)
    resp.set_cookie(COOKIE, token, httponly=True, samesite="lax", max_age=60 * 60 * 12)
    return resp


def _parse_answer(svc, q, form):
    ev = svc.kb.evidences[q.evidence]
    if q.dtype == "B":
        v = form.get("value")
        return None if v not in ("yes", "no") else v == "yes"
    if q.dtype == "scale":
        try:
            return max(0, min(10, int(form.get("value", ""))))
        except ValueError:
            return None
    if q.dtype == "M":
        chosen = {v for v in form.getlist("value") if v in ev.values}
        return chosen or {ev.default}
    v = form.get("value")
    return {v} if v in ev.values else None


def _intake_ctx(request: Request) -> dict:
    """Whether the optional free-text intake can run (a key from the sidebar or the server) and which model reads."""
    from .. import llm
    choice = _llm_choice(request)
    pairs = llm.configured(*_llm_env(choice)) if choice else llm.configured()
    return {"intake_ready": bool(pairs), "intake_model": f"{pairs[0][0].name.title()} ({pairs[0][1]})" if pairs else ""}


def _token(evidence: str, value) -> str:
    """A finding as a form value: 'E_66=yes', 'E_56=7', 'E_152=V_29|V_30'."""
    if isinstance(value, bool):
        v = "yes" if value else "no"
    elif isinstance(value, int):
        v = str(value)
    else:
        v = "|".join(sorted(value))
    return f"{evidence}={v}"


def _parse_findings(kb, tokens, complaint: str) -> list:
    """The findings ticked on the confirmation page, checked against the knowledge base, in the page's order."""
    found = {}
    for t in tokens:
        e, _, v = str(t).partition("=")
        ev = kb.evidences.get(e)
        if ev is None or e == complaint:
            continue
        if ev.dtype == "B":
            if v in ("yes", "no"):
                found[e] = v == "yes"
        elif ev.is_scale:
            if v.isdigit() and 0 <= int(v) <= 10:
                found[e] = int(v)
        elif vals := {x for x in v.split("|") if x in ev.values}:
            found[e] = vals
    def kept(e):                                    # a follow-up answer needs its parent to be present
        parent = kb.evidences[e].parent
        return not parent or parent == complaint or found.get(parent) is True
    return [(e, v) for e, v in found.items() if kept(e)]


async def consult(request: Request) -> Response:
    svc = await run_in_threadpool(V.Services.get)
    _token, state = await run_in_threadpool(_session, request)
    if state is None:
        return render(request, "consult_start.html", "consult", picker=CC.picker(svc, DEFAULT_COMPLAINT),
                      age=45, sex="F", **_intake_ctx(request))
    cons, res = state.cons, state.cons.result
    qp = request.query_params
    done = state.question is None
    show = done or qp.get("explain") == "1"
    ctx = {
        "q": V.question_view(svc, state.question), "number": len(cons.asked) + 1, "done": done,
        "vignette": V.vignette(cons.age, cons.sex, svc.kb.label("evidence", cons.chief_complaint)),
        "answers": [{"q": svc.kb.evidences[e].question, "a": V.answer_text(svc, e, v)} for e, v in cons.asked],
        "prefilled": [{"q": svc.kb.evidences[e].question, "a": V.answer_text(svc, e, v)} for e, v in cons.prefilled],
        "description": state.description,
        "result": V.result_view(svc, res, state.prev_triage, state.prev_probs),
        "explain": V.explanation(svc, res, qp.get("tab", "how"), qp.get("d")) if show else None,
        "show": show, "base": "/consult?explain=1&", "ttl": "/consult/provenance.ttl",
        "path": "/consult", "keep": {"explain": "1"}, "graphdb": _graphdb_ctx(request, "consultation"),
        "sparql_params": "consultation=1", "graph_case": "mine",
    }
    return render(request, "consult.html", "consult", **ctx)


async def consult_start(request: Request) -> Response:
    svc = await run_in_threadpool(V.Services.get)
    form = await request.form()
    try:
        age = max(0, min(110, int(form.get("age", "45"))))
    except ValueError:
        age = 45
    sex = form.get("sex") if form.get("sex") in ("F", "M") else "F"
    cc = form.get("complaint") if form.get("complaint") in svc.kb.evidences else DEFAULT_COMPLAINT
    prefilled = _parse_findings(svc.kb, form.getlist("finding"), cc)
    description = " ".join(str(form.get("description") or "").split())[:1500]
    cons = Consultation(svc.engine, age=age, sex=sex, chief_complaint=cc, prefilled=prefilled,
                        case_id="C" + secrets.token_hex(4))
    state = ConsultState(cons, description if prefilled else "")
    return _save(svc, see_other("/consult"), request.cookies.get(COOKIE), state)


async def consult_intake(request: Request) -> Response:
    """Free text -> findings for the patient to confirm. Optional: it needs a language-model key, from the server's .env
    or from the visitor's sidebar; without one the request only gets the advice and the highlighted key button."""
    from .. import intake, llm
    svc = await run_in_threadpool(V.Services.get)
    form = await request.form()
    text = " ".join(str(form.get("text") or "").split())[:intake.MAX_CHARS]
    ctx = _intake_ctx(request)
    if not ctx["intake_ready"]:     # the box is disabled without a key: a try gets the advice and the highlighted button
        return render(request, "consult_start.html", "consult", picker=CC.picker(svc, DEFAULT_COMPLAINT),
                      age=45, sex="F", text=text, keys_attention=True, **ctx)
    if not text:
        return see_other("/consult")
    try:
        choice = _llm_choice(request)
        if choice:
            providers, env = _llm_env(choice)
            res = await run_in_threadpool(lambda: intake.read(svc.kb, text, providers=providers, env=env))
        else:
            res = await run_in_threadpool(intake.read, svc.kb, text)
    except (llm.LLMError, ValueError) as e:
        problem = llm.key_problem(e)
        advice = {"exhausted": "the language model's quota is used up for now. Enter another key under Language model "
                               "(top of the page), or try again later",
                  "refused": "the provider refused the key. Check it, or enter another one, under Language model "
                             "(top of the page)"}.get(problem)
        return render(request, "consult_start.html", "consult", picker=CC.picker(svc, DEFAULT_COMPLAINT),
                      age=45, sex="F", text=text, intake_error=f"{advice} ({e})" if advice else str(e),
                      keys_attention=bool(problem), **ctx)
    findings = [{"token": _token(f.evidence, f.value), "question": f.question, "answer": f.answer, "quote": f.quote,
                 "sub": bool(f.parent)} for f in res.findings]
    unstated = [w for w, v in (("age", res.age), ("sex", res.sex), ("main complaint", res.chief_complaint)) if v is None]
    return render(request, "consult_intake.html", "consult", res=res, findings=findings, unstated=unstated,
                  picker=CC.picker(svc, res.chief_complaint or DEFAULT_COMPLAINT),
                  age=res.age if res.age is not None else 45, sex=res.sex or "F")


async def consult_answer(request: Request) -> Response:
    svc = await run_in_threadpool(V.Services.get)
    token, state = await run_in_threadpool(_session, request)
    if state is None or state.question is None:
        return see_other("/consult")
    form = await request.form()
    q = state.question
    if form.get("evidence") == q.evidence:
        value = _parse_answer(svc, q, form)
        if value is not None:
            await run_in_threadpool(state.answer, q.evidence, value)
            return _save(svc, see_other("/consult"), token, state)
    return see_other("/consult")


async def consult_undo(request: Request) -> Response:
    svc = await run_in_threadpool(V.Services.get)
    token, state = await run_in_threadpool(_session, request)
    if state is not None and state.cons.asked:
        await run_in_threadpool(state.undo, svc)
        return _save(svc, see_other("/consult"), token, state)
    return see_other("/consult")


async def consult_reset(request: Request) -> Response:
    svc = await run_in_threadpool(V.Services.get)
    token = request.cookies.get(COOKIE)
    if token:
        svc.sessions.pop(token, None)
    resp = see_other("/consult")
    resp.delete_cookie(COOKIE)
    return resp


def _graphdb_ctx(request: Request, target: str) -> dict:
    """What the SPARQL tab shows about GraphDB: whether a case can be written there, and the outcome of the last write."""
    url, repo = graphdb.settings()
    qp = request.query_params
    return {"enabled": graphdb.enabled(), "url": url, "repo": repo, "target": target,
            "added": qp.get("graphdb_added", ""), "error": qp.get("graphdb_error", ""),
            "workbench": graphdb.workbench_sparql_url}


async def graphdb_push(request: Request) -> Response:
    """Write the run shown on a result page into GraphDB (a local server; switched off on Vercel)."""
    form = await request.form()
    if not _same_origin(request):
        return Response("Forbidden", status_code=403)
    if not graphdb.enabled():
        return _back(request, form, graphdb_error="Writing to GraphDB is switched off on this server.")
    svc = await run_in_threadpool(V.Services.get)
    target = str(form.get("target") or "")
    if target == "consultation":
        _token, state = await run_in_threadpool(_session, request)
        if state is None:
            return see_other("/consult")
        result, include_case = state.cons.result, True
    elif target in svc.patient:
        result, include_case = await run_in_threadpool(svc.case_result, target), False
    else:
        return see_other("/cases")
    try:
        out = await run_in_threadpool(lambda: graphdb.push_result(result, svc.kb, include_case=include_case))
    except graphdb.GraphDBError as e:
        return _back(request, form, graphdb_error=str(e))
    return _back(request, form, graphdb_added=f"{out['triples']} triples of {out['case']} in <{out['graph']}>")


def _turtle(result, svc, name: str) -> Response:
    from ..provenance import result_to_graph
    ttl = result_to_graph(result, svc.kb).serialize(format="turtle")
    return Response(ttl, media_type="text/turtle",
                    headers={"Content-Disposition": f'attachment; filename="{name}-provenance.ttl"'})


async def consult_ttl(request: Request) -> Response:
    svc = await run_in_threadpool(V.Services.get)
    _token, state = await run_in_threadpool(_session, request)
    if state is None:
        return see_other("/consult")
    return _turtle(state.cons.result, svc, "consultation")


# ------------------------------------------------------------------------------------------------ case analysis
async def cases(request: Request) -> Response:
    svc = await run_in_threadpool(V.Services.get)
    if not svc.patients:
        return render(request, "missing.html", "cases", what="the demo patients (data/processed/sample_patients.json)",
                      how="python -I scripts/prepare_data.py")
    qp = request.query_params
    pid = qp.get("patient") if qp.get("patient") in svc.patient else None
    path = qp.get("pathology") if qp.get("pathology") in svc.kb.pathologies else None
    if pid and not path:
        path = svc.patient[pid]["pathology"]
    default = svc.patient.get(DEFAULT_PATIENT)
    path = path or (default["pathology"] if default else sorted(svc.kb.pathologies)[0])
    ids = [p for p in svc.patients if p["pathology"] == path]
    if not pid or svc.patient[pid]["pathology"] != path:
        pid = DEFAULT_PATIENT if default and default["pathology"] == path else (ids[0]["id"] if ids else None)
    if pid is None:
        return see_other("/cases")
    rec = svc.patient[pid]
    result = svc.case_result(pid)
    ranking = result.ranking
    ctx = {
        "pathologies": sorted(((d, svc.name(d)) for d in svc.kb.pathologies), key=lambda x: x[1].lower()),
        "pathology": path, "patients": ids, "pid": pid, "rec": rec,
        "vignette": V.vignette(rec["age"], rec["sex"], svc.kb.label("evidence", rec["initial"])),
        "truth": svc.name(rec["pathology"]),
        "truth_rank": ranking.index(rec["pathology"]) + 1 if rec["pathology"] in ranking else None,
        "answers": [V.tidy_parens(a) for a in svc.ex.answers(result.case)],
        "reference": [(svc.name(d), p) for d, p in rec["ddx"][:10]],
        "result": V.result_view(svc, result),
        "explain": V.explanation(svc, result, qp.get("tab", "how"), qp.get("d")),
        "base": f"/cases?patient={pid}&", "ttl": f"/cases/{pid}/provenance.ttl",
        "path": "/cases", "keep": {"patient": pid}, "sparql_params": f"patient={pid}", "graph_case": pid,
        "graphdb": _graphdb_ctx(request, pid),
    }
    return render(request, "cases.html", "cases", **ctx)


async def cases_random(request: Request) -> Response:
    svc = await run_in_threadpool(V.Services.get)
    if not svc.patients:
        return see_other("/cases")
    return see_other(f"/cases?patient={random.choice(svc.patients)['id']}")


async def case_ttl(request: Request) -> Response:
    svc = await run_in_threadpool(V.Services.get)
    pid = request.path_params["pid"]
    if pid not in svc.patient:
        return see_other("/cases")
    return _turtle(svc.case_result(pid), svc, pid)


# ------------------------------------------------------------------------------------------------ knowledge base
async def kb_page(request: Request) -> Response:
    svc = await run_in_threadpool(V.Services.get)
    qp = request.query_params
    tab = qp.get("tab") if qp.get("tab") in ("rules", "pathologies", "sources") else "rules"
    ctx = {"tab": tab, "summary": V.kb_summary(svc)}
    if tab == "rules":
        submitted = qp.get("f") == "1"
        cats = [c for c in qp.getlist("cat") if c in V.CATEGORIES] if submitted else ["diagnostic"]
        fids = [f for f in qp.getlist("fid") if f in V.FIDELITY] if submitted else list(V.FIDELITY)
        query = qp.get("q", "")
        rows = V.rules_view(svc, cats, fids, query)
        rid = qp.get("rule") if qp.get("rule") in svc.kb.rule_by_id else (rows[0]["id"] if rows else None)
        params = [("f", "1")] + [("cat", c) for c in cats] + [("fid", f) for f in fids] + ([("q", query)] if query else [])
        ctx.update(cats=cats, fids=fids, query=query, rows=rows, rid=rid, detail=V.rule_detail(svc, rid) if rid else None,
                   categories=V.CATEGORIES, fidelities=V.FIDELITY, params=params)
    elif tab == "pathologies":
        d = qp.get("d") if qp.get("d") in svc.kb.pathologies else "PulmonaryEmbolism"
        ctx.update(d=d, options=sorted(((k, svc.name(k)) for k in svc.kb.pathologies), key=lambda x: x[1].lower()),
                   p=V.pathology_view(svc, d))
    else:
        ctx.update(sources=V.sources_view(svc))
    return render(request, "kb.html", "kb", **ctx)


# ------------------------------------------------------------------------------------------------ SPARQL
WITH_PATIENT = re.compile(r"--with-patient\s+(\w+)")


NO_CONSULTATION = ("There is no consultation in this browser. Start one on the Consultation page; it is kept in this "
                   "browser's cookie for 12 hours.")


async def sparql(request: Request) -> Response:
    """The SPARQL page. Besides the knowledge graph it can query the demo patients, the run of one demo patient and
    the visitor's own consultation, which lives only in the browser's cookie and is rebuilt from it here. A query
    handed over by a result page (the SPARQL tab) runs at once, over the same graph as on that tab. With
    ?diagnosis=<demo patient> or ?diagnosis=mine it runs the query that derives that case's differential diagnosis
    in SPARQL (sparqldx), which is too long for a link, and sets its rows beside the engine's."""
    svc = await run_in_threadpool(V.Services.get)
    examples = V.examples()
    by_key = {e["key"]: e for e in examples}
    _token, state = await run_in_threadpool(_session, request)
    mine = state.cons.result if state is not None else None
    result, with_mine = None, False

    async def run(query, with_cases, patient):
        if not query.strip():
            return {"error": "Write a query first, or pick one of the examples."}
        if with_mine and mine is None:
            return {"error": NO_CONSULTATION}
        return await run_in_threadpool(V.run_sparql, svc, query, with_cases, patient, mine if with_mine else None)

    if request.method == "POST":
        form = await request.form()
        query = form.get("query", "")
        with_cases = form.get("with_cases") == "on"
        with_mine = form.get("with_consultation") == "on"
        patient = (form.get("patient") or "").strip()
        example = form.get("example") if form.get("example") in by_key else None
        result = await run(query, with_cases, patient)
    elif request.query_params.get("diagnosis"):        # the diagnosis query of a demo patient or of this consultation
        which = request.query_params["diagnosis"].strip()[:20]
        example, with_cases, patient = None, False, ""
        if which == "mine":
            res, with_mine = mine, True
        else:
            res = await run_in_threadpool(svc.case_result, which) if which in svc.patient else None
            patient = which if res is not None else ""
        if res is None:
            query = ""
            result = {"error": NO_CONSULTATION if which == "mine" else
                      f"There is no demo patient {which}. Patient identifiers look like T002456."}
        else:
            query = V.diagnosis_text(svc, res)["query"]
            result = await run_in_threadpool(V.derive_view, svc, res)
    elif request.query_params.get("query"):            # a query handed over by a result page (SPARQL tab)
        qp = request.query_params
        query, example, with_cases = qp["query"][:20000], None, False
        patient = qp.get("patient", "") if qp.get("patient", "") in svc.patient else ""
        with_mine = qp.get("consultation") == "1"
        result = await run(query, with_cases, patient)
    else:
        example = request.query_params.get("example")
        example = example if example in by_key else examples[0]["key"]
        query = by_key[example]["text"]
        hint = WITH_PATIENT.search(query.splitlines()[0]) if query else None
        patient = hint.group(1) if hint else ""
        with_cases = False
    mine_iri = f":Patient_{mine.case.id.replace(' ', '_')}" if mine is not None else ""
    return render(request, "sparql.html", "sparql", examples=examples, example=example, query=query,
                  with_cases=with_cases, patient=patient, result=result, mine=mine_iri, with_mine=with_mine)


# ------------------------------------------------------------------------------------------------ graph
DEFAULT_FOCUS = ":PulmonaryEmbolism"


def _graph_source(svc, request: Request, case: str):
    """The graph to draw: the knowledge graph, plus on request the run of one case as PROV-O, with its patient and
    answers (a demo patient, or 'mine' for the consultation in this browser's cookie). Returns (graph, run graph,
    the case's IRI, error)."""
    from ..provenance import result_to_graph
    if not case:
        return svc.kb.graph, None, None, None
    if case == "mine":
        _token, state = _session(request)
        if state is None:
            return None, None, None, NO_CONSULTATION
        res = state.cons.result
    elif case in svc.patient:
        res = svc.case_result(case)
    else:
        return None, None, None, f"There is no demo patient {case}. Patient identifiers look like T002456."
    run = result_to_graph(res, svc.kb, include_case=True)
    return GV.Union(svc.kb.graph, run), run, f":Patient_{res.case.id.replace(' ', '_')}", None


def _graph_view(svc, request: Request) -> dict:
    """Everything the Graph page and its data route need: the neighbourhood of the focus, or the reason there is none,
    and the search results when a query was given."""
    qp = request.query_params
    case = (qp.get("case") or "").strip()[:20]
    g, run, patient, error = _graph_source(svc, request, case)
    out = {"case": case, "error": error, "data": None, "query": (qp.get("q") or "")[:100], "results": None}
    if g is None:
        return out
    exact = None
    if out["query"].strip():
        out["results"] = GV.search(svc.kb.graph, out["query"], extra=run)
        exact = GV.only_exact(out["results"])          # a name the box suggested: centre on it at once
    text = (qp.get("node") or "").strip()[:300] or (exact or {}).get("id") or patient or DEFAULT_FOCUS
    focus = GV.resolve(text)
    if focus is None or not GV.exists(g, focus):
        out["error"] = f"Nothing in the graph is called {text}. Search for it by name, or give its IRI."
        return out
    out["data"] = GV.neighbourhood(g, focus)
    return out


async def graph_page(request: Request) -> Response:
    """The knowledge graph drawn as nodes and links around one resource (static/js/graph.js), with the same links
    listed as tables, which is also the page without JavaScript."""
    svc = await run_in_threadpool(V.Services.get)
    view = await run_in_threadpool(_graph_view, svc, request)
    _token, state = await run_in_threadpool(_session, request)
    data = view["data"]
    focus = next((n for n in data["nodes"] if n.get("focus")), None) if data else None
    qp = request.query_params
    exploring = any(qp.get(k) for k in ("node", "case", "q"))      # the starting points stay folded once one is taken
    return render(request, "graph.html", "graph", **view, focus=focus, table=GV.table(data) if data else None,
                  kinds=GV.KIND_LABELS, has_consultation=state is not None, graphdb_url=graphdb.settings()[0],
                  graphdb_repo=graphdb.settings()[1], start_open=not exploring,
                  start=GV.start_points(svc.kb, CC.picker(svc, None)["common"]), names=_graph_names(svc))


_GRAPH_NAMES: list = []


def _graph_names(svc) -> list[str]:
    if not _GRAPH_NAMES:
        _GRAPH_NAMES.extend(GV.names(svc.kb.graph, svc.kb))
    return _GRAPH_NAMES


async def graph_data(request: Request) -> Response:
    """The neighbourhood of one resource as JSON, for expanding a node on the Graph page."""
    svc = await run_in_threadpool(V.Services.get)
    view = await run_in_threadpool(_graph_view, svc, request)
    if view["data"] is None:
        return JSONResponse({"error": view["error"]}, status_code=404)
    return JSONResponse(view["data"])


# ------------------------------------------------------------------------------------------------ evaluation
async def evaluation(request: Request) -> Response:
    svc = await run_in_threadpool(V.Services.get)
    ev = V.evaluation_view(svc)
    if ev is None:
        return render(request, "missing.html", "evaluation", what="the evaluation results (results/main.json)",
                      how="python -I scripts/evaluate.py")
    return render(request, "evaluation.html", "evaluation", ev=ev)


async def home(request: Request) -> Response:
    return see_other("/consult")


@contextlib.asynccontextmanager
async def lifespan(app):
    await run_in_threadpool(V.Services.get)      # load the knowledge base before the first request
    yield


def create_app() -> Starlette:
    routes = [
        Route("/", home),
        Route("/consult", consult),
        Route("/consult/start", consult_start, methods=["POST"]),
        Route("/consult/intake", consult_intake, methods=["POST"]),
        Route("/settings/llm", llm_save, methods=["POST"]),
        Route("/graphdb/push", graphdb_push, methods=["POST"]),
        Route("/settings/llm/clear", llm_clear, methods=["POST"]),
        Route("/consult/answer", consult_answer, methods=["POST"]),
        Route("/consult/undo", consult_undo, methods=["POST"]),
        Route("/consult/reset", consult_reset, methods=["POST"]),
        Route("/consult/provenance.ttl", consult_ttl),
        Route("/cases", cases),
        Route("/cases/random", cases_random),
        Route("/cases/{pid}/provenance.ttl", case_ttl),
        Route("/kb", kb_page),
        Route("/graph", graph_page),
        Route("/graph/data", graph_data),
        Route("/sparql", sparql, methods=["GET", "POST"]),
        Route("/evaluation", evaluation),
        Mount("/static", StaticFiles(directory=str(HERE / "static")), name="static"),
    ]
    return Starlette(routes=routes, lifespan=lifespan)


app = create_app()
