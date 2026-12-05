import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))

import find_emails  # noqa: E402
from test_find_emails import lead, nofounder  # noqa: E402
from test_prospeo import FakePost, Resp, _run, hunter_out, prospeo_out, sleeps  # noqa: E402,F401


def gp_out(*a):
    raise RuntimeError("GetProspect credits used up")


# ---- the waterfall: Hunter, then Prospeo, then GetProspect ----

def test_getprospect_is_asked_only_after_hunter_and_prospeo_found_nothing(monkeypatch):
    calls = []
    hunter = lambda f, l, d, k: calls.append("hunter") or (None, 0)
    prospeo = lambda f, l, d, k: calls.append("prospeo") or ""
    gp = lambda f, l, d, k: calls.append("getprospect") or ("gp@a.com", "valid")
    ups = _run(monkeypatch, [lead()], hunter, prospeo, getprospect=gp, gkey="g")
    assert calls == ["hunter", "prospeo", "getprospect"]
    assert ups[0][1] == {"Suggested email": "gp@a.com", "Email confidence": "valid via GetProspect (check before use)"}


def test_later_sources_are_not_asked_once_one_finds_an_email(monkeypatch):
    ups = _run(monkeypatch, [lead()], lambda *a: ("h@a.com", 90), gkey="g")  # prospeo / getprospect fakes would raise
    assert ups[0][1]["Suggested email"] == "h@a.com"


def test_nobody_finds_it_writes_none_found_listing_who_tried(monkeypatch):
    ups = _run(monkeypatch, [lead()], lambda *a: (None, 0), lambda *a: "", getprospect=lambda *a: "", gkey="g")
    assert ups[0][1] == {"Suggested email": "none found",
                         "Email confidence": "Hunter 0; no match (Prospeo, other contacts too); GetProspect no match"}


def test_none_found_rows_are_retried_only_by_sources_that_have_not_answered(monkeypatch):
    rows = [lead(**{"Suggested email": "none found", "Email confidence": "Hunter 0; Prospeo no match"})]
    ups = _run(monkeypatch, rows, getprospect=lambda *a: ("gp@a.com", "valid"), gkey="g")  # hunter / prospeo never called
    assert ups[0][1]["Suggested email"] == "gp@a.com"
    rows = [lead(**{"Suggested email": "none found", "Email confidence": "Hunter 0; Prospeo no match"})]
    ups = _run(monkeypatch, rows, getprospect=lambda *a: "", gkey="g")
    assert ups[0][1]["Email confidence"] == "Hunter 0; Prospeo no match; GetProspect no match"
    rows = [lead(**{"Suggested email": "none found", "Email confidence": "Hunter 0; Prospeo no match; GetProspect no match"})]
    assert _run(monkeypatch, rows, gkey="g") == []                       # everyone answered already


def test_failed_or_exhausted_sources_are_not_recorded_as_having_answered(monkeypatch):
    ups = _run(monkeypatch, [lead()], hunter_out, lambda *a: "", getprospect=lambda *a: None, gkey="g")
    assert ups[0][1]["Email confidence"] == "no match (Prospeo, other contacts too)"   # Hunter ran out, GetProspect errored: retry later


def test_getprospect_running_out_does_not_stop_the_other_sources(monkeypatch, capsys):
    rows = [lead(_row=2), lead(_row=3, Website="https://b.com")]
    ups = _run(monkeypatch, rows, lambda f, l, d, k: (None, 0), lambda f, l, d, k: ("p@" + d, "VERIFIED"),
               getprospect=gp_out, gkey="g")
    assert [u[1]["Suggested email"] for u in ups] == ["p@a.com", "p@b.com"]


def test_all_three_out_stops_cleanly(monkeypatch, capsys):
    assert _run(monkeypatch, [lead()], hunter_out, prospeo_out, getprospect=gp_out, gkey="g") == []
    assert "Stopped early: GetProspect credits used up" in capsys.readouterr().out


def test_no_name_rows_use_getprospect_domain_lookup(monkeypatch):
    ups = _run(monkeypatch, [nofounder()], prospeo_domain=lambda d, k: "", getprospect_domain=lambda d, k: (
        "al@a.com", "valid", "Al Lee", "CEO"), gkey="g")
    assert ups[0][1]["Suggested email"] == "al@a.com"


def test_run_keeps_going_until_the_target_of_emails_is_found(monkeypatch, capsys):
    monkeypatch.setattr(find_emails, "TARGET", 3)
    answers = iter([("a@a.com", 90), (None, 0), ("c@a.com", 90), (None, 0), ("e@a.com", 90), ("f@a.com", 90)])
    rows = [lead(_row=i) for i in range(2, 8)]
    ups = _run(monkeypatch, rows, lambda *a: next(answers), lambda *a: "", gkey=None)
    assert [u[1]["Suggested email"] for u in ups] == ["a@a.com", "none found", "c@a.com", "none found", "e@a.com"]
    out = capsys.readouterr().out
    assert "suggested 3 of target 3" in out and "target of 3 emails reached" in out


def test_target_not_reached_is_fine(monkeypatch, capsys):
    ups = _run(monkeypatch, [lead(_row=2), lead(_row=3)], lambda *a: ("x@a.com", 90), gkey=None)
    assert len(ups) == 2
    out = capsys.readouterr().out
    assert "suggested 2 of target 20" in out and "target not reached, that is fine" in out


def test_row_and_time_caps(monkeypatch, capsys):
    monkeypatch.setattr(find_emails, "MAX_ROWS", 2)
    rows = [lead(_row=i) for i in range(2, 7)]
    ups = _run(monkeypatch, rows, lambda *a: (None, 0), lambda *a: "", gkey=None)
    assert len(ups) == 2 and "row limit of 2 reached" in capsys.readouterr().out
    monkeypatch.setattr(find_emails, "MAX_ROWS", 100)
    monkeypatch.setattr(find_emails, "MAX_MINUTES", -1)
    assert _run(monkeypatch, rows, lambda *a: ("x@a.com", 90), gkey=None) == []
    assert "time budget" in capsys.readouterr().out


# ---- the HTTP layer, with a fake requests module (no network) ----

def found(addr="emily@a.com", status="valid"):
    return Resp(200, {"success": True, "data": {"email": addr, "status": status, "domain": "a.com"}})


NOT_FOUND = {"success": False, "data": None, "errors": [{"name": "NOT_FOUND"}]}


def test_getprospect_find_request_shape_and_result(monkeypatch):
    post = FakePost(found())
    monkeypatch.setattr(find_emails.requests, "post", post)
    assert find_emails.getprospect_find("Emily", "Carter", "docs.a.com", "SECRET") == ("emily@a.com", "valid")
    url, headers, body = post.calls[0]
    assert url == "https://api.getprospect.com/v2/email/find" and headers["x-api-key"] == "SECRET"
    assert body == {"data": {"first_name": "Emily", "last_name": "Carter", "domain": "a.com"}}


def test_getprospect_find_not_found_and_errors(monkeypatch):
    def run(resp):
        monkeypatch.setattr(find_emails.requests, "post", FakePost(resp))
        return find_emails.getprospect_find("E", "C", "a.com", "k")
    assert run(Resp(200, NOT_FOUND)) == ""
    assert run(Resp(400, {"success": False, "errors": [{"name": "VALIDATION_ERROR"}]})) is None
    assert run(Resp(408, {"success": False, "errors": [{"name": "TIMEOUT"}]})) is None
    assert run(Resp(500, {})) is None
    for resp, msg in ((Resp(401, {}), "rejected the API key"), (Resp(402, {}), "credits used up"),
                      (Resp(429, {"errors": [{"name": "RATE_LIMIT", "payload": {"code": "monthly_limit_reached"}}]}),
                       "monthly limit")):
        monkeypatch.setattr(find_emails.requests, "post", FakePost(resp))
        with pytest.raises(RuntimeError, match=msg) as exc:
            find_emails.getprospect_find("E", "C", "a.com", "SECRET")
        assert "SECRET" not in str(exc.value)


def test_getprospect_429_waits_for_retry_after_then_retries(monkeypatch, sleeps):
    limited = Resp(429, {"errors": [{"name": "RATE_LIMIT"}]}, {"Retry-After": "7"})
    monkeypatch.setattr(find_emails.requests, "post", FakePost(limited, found()))
    assert find_emails.getprospect_find("E", "C", "a.com", "k") == ("emily@a.com", "valid")
    assert 7 in sleeps
    post = FakePost(*[Resp(429, {"errors": [{"name": "RATE_LIMIT"}]}) for _ in range(find_emails.GETPROSPECT_RETRIES + 1)])
    monkeypatch.setattr(find_emails.requests, "post", post)
    with pytest.raises(RuntimeError, match="rate limit reached"):
        find_emails.getprospect_find("E", "C", "a.com", "k")


def person(pid, title, name="Al Lee", address=None):
    return {"id": pid, "full_name": name, "primary_position": {"job_title": title},
            "email": {"status": "valid", "address": address}}


def test_getprospect_domain_lookup_picks_founder_and_reveals_only_that_person(monkeypatch):
    search = Resp(200, {"success": True, "data": [person("p1", "Head of Product"), person("p2", "Co-Founder & CEO", "Fay Wu"),
                                                 person("p3", "Engineer")]})
    enrich = Resp(200, {"success": True, "data": {"email": {"status": "valid", "address": "fay@a.com"}}})
    post = FakePost(search, enrich)
    monkeypatch.setattr(find_emails.requests, "post", post)
    assert find_emails.getprospect_find_by_domain("www.a.com", "k") == ("fay@a.com", "valid", "Fay Wu", "Co-Founder & CEO")
    assert post.calls[0][0].endswith("/v2/people/search")
    assert post.calls[0][2]["filters"]["company"]["domain"]["include"] == ["a.com"]
    assert post.calls[0][2]["enrich_email"] is False                      # searching is free; nobody is revealed here
    assert post.calls[1][0].endswith("/v2/people/enrich") and post.calls[1][2]["data"] == {"id": "p2"}


def test_getprospect_domain_lookup_uses_an_already_revealed_address_for_free(monkeypatch):
    post = FakePost(Resp(200, {"success": True, "data": [person("p1", "CEO", address="al@a.com")]}))
    monkeypatch.setattr(find_emails.requests, "post", post)
    assert find_emails.getprospect_find_by_domain("a.com", "k")[0] == "al@a.com"
    assert len(post.calls) == 1


def test_getprospect_domain_lookup_edge_cases(monkeypatch, sleeps):
    def run(*resps):
        monkeypatch.setattr(find_emails.requests, "post", FakePost(*resps))
        return find_emails.getprospect_find_by_domain("a.com", "k")
    assert run(Resp(200, {"success": True, "data": []})) == ""
    assert run(Resp(200, {"success": True, "data": [person("p1", "Engineer")]})) == ""   # no reveal credit spent
    assert run(Resp(500, {})) is None
    search = Resp(200, {"success": True, "data": [person("p1", "CEO")]})
    assert run(search, Resp(200, NOT_FOUND)) == ""
    searching = Resp(200, {"success": True, "data": {"email": {"status": "searching", "retry_after": 3}}})
    ready = Resp(200, {"success": True, "data": {"email": {"status": "valid", "address": "al@a.com"}}})
    assert run(search, searching, ready)[0] == "al@a.com" and 3 in sleeps
    assert run(search, searching, searching, searching) is None                  # still searching: try again next run


def test_getprospect_credits_left(monkeypatch):
    def get(resp):
        monkeypatch.setattr(find_emails.requests, "get", lambda *a, **k: resp)
    get(Resp(200, {"data": {"email_search": {"available": 482, "allowance": 500}}}))
    assert find_emails.getprospect_credits_left("k") == 482
    get(Resp(401, {}))
    assert find_emails.getprospect_credits_left("k") is None
    get(Resp(200, {"data": {}}))
    assert find_emails.getprospect_credits_left("k") is None
