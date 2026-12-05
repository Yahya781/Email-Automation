import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))

import find_emails  # noqa: E402
from test_find_emails import FakeQueue, lead, nofounder  # noqa: E402


@pytest.fixture(autouse=True)
def sleeps(monkeypatch):
    """Never really sleep in tests; record the waits instead."""
    waits = []
    monkeypatch.setattr(find_emails.time, "sleep", waits.append)
    return waits


def hunter_out(*a):
    raise RuntimeError("Hunter usage limit reached (credits used up)")


def prospeo_out(*a):
    raise RuntimeError("Prospeo credits used up")


def _run(monkeypatch, rows, hunter=None, prospeo=None, prospeo_domain=None, getprospect=None, getprospect_domain=None,
         dry=False, hkey="h", pkey="p", pkey2=None, gkey=None, hunter_domain=hunter_out, other=None):
    q = FakeQueue(rows)
    for name, val in (("HUNTER_API_KEY", hkey), ("PROSPEO_API_KEY", pkey), ("PROSPEO_API_KEY_2", pkey2),
                      ("PROSPEO_API_KEY_3", None), ("GETPROSPECT_API_KEY", gkey), ("GETPROSPECT_API_KEY_2", None),
                      ("GETPROSPECT_API_KEY_3", None)):
        if val:
            monkeypatch.setenv(name, val)
        else:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SHEET_ID", "s")
    monkeypatch.setattr(find_emails, "Queue", lambda *a, **k: q)
    monkeypatch.setattr(find_emails, "credentials", lambda: None)
    never = lambda *a: (_ for _ in ()).throw(AssertionError("must not be called"))
    monkeypatch.setattr(find_emails, "hunter_lookup", hunter or never)
    monkeypatch.setattr(find_emails, "hunter_domain_search", hunter_domain)  # no-name rows: Hunter is out too
    monkeypatch.setattr(find_emails, "prospeo_find", prospeo or never)
    monkeypatch.setattr(find_emails, "prospeo_find_by_domain", prospeo_domain or never)
    monkeypatch.setattr(find_emails, "prospeo_find_other_contact", other or (lambda d, k, s="": ""))
    monkeypatch.setattr(find_emails, "getprospect_find", getprospect or never)
    monkeypatch.setattr(find_emails, "getprospect_find_by_domain", getprospect_domain or never)
    monkeypatch.setattr(find_emails, "hunter_credits_left", lambda k: 7)
    monkeypatch.setattr(find_emails, "prospeo_credits_left", lambda k: 99)
    monkeypatch.setattr(find_emails, "getprospect_credits_left", lambda k: 12)
    monkeypatch.setattr(find_emails, "DRY", dry)
    find_emails.main()
    return q.updates


def test_prospeo_takes_over_when_hunter_runs_out_and_answers_that_same_row(monkeypatch, capsys):
    hunter_calls, prospeo_calls = [], []

    def hunter(f, l, d, k):
        hunter_calls.append(d)
        if len(hunter_calls) == 2:
            hunter_out()
        return "jo@a.com", 90

    def prospeo(f, l, d, k):
        prospeo_calls.append(d)
        return "pro@" + d, "VERIFIED"

    rows = [lead(_row=2), lead(_row=3, Website="https://b.com"), lead(_row=4, Website="https://c.com")]
    ups = _run(monkeypatch, rows, hunter, prospeo)
    assert hunter_calls == ["a.com", "b.com"]            # Hunter is not tried again after it ran out
    assert prospeo_calls == ["b.com", "c.com"]           # the row Hunter failed on goes straight to Prospeo
    assert [(u[0], u[1]["Suggested email"]) for u in ups] == [(2, "jo@a.com"), (3, "pro@b.com"), (4, "pro@c.com")]
    assert ups[1][1]["Email confidence"] == "VERIFIED via Prospeo (check before use)"
    assert all(set(u[1]) == {"Suggested email", "Email confidence"} for u in ups)  # never Verified email / Status
    out = capsys.readouterr().out
    assert "Hunter stopped" in out and "continuing with Prospeo" in out
    assert ("rows checked 3, suggested 3 of target 20, none found 0, failed 0; found via Hunter 1, Prospeo 2; "
            "credits left: Hunter 7, Prospeo 99") in out


def test_without_prospeo_key_hunter_running_out_still_stops(monkeypatch, capsys):
    ups = _run(monkeypatch, [lead(_row=2), lead(_row=3)], hunter_out, pkey=None)
    assert ups == []
    assert "Stopped early: Hunter usage limit reached" in capsys.readouterr().out


def test_prospeo_no_match_writes_none_found_so_row_is_not_repeated(monkeypatch):
    ups = _run(monkeypatch, [lead()], hunter_out, lambda *a: "")
    assert ups[0][1] == {"Suggested email": "none found", "Email confidence": "no match (Prospeo, other contacts too)"}


def test_prospeo_out_of_credits_stops_cleanly(monkeypatch, capsys):
    ups = _run(monkeypatch, [lead(_row=2), lead(_row=3)], hunter_out, prospeo_out)
    assert ups == []
    out = capsys.readouterr().out
    assert "stopping: Prospeo credits used up" in out and "Stopped early: Prospeo credits used up" in out


def test_second_prospeo_key_takes_over_and_retries_the_same_row(monkeypatch, capsys):
    used = []

    def prospeo(f, l, d, k):
        used.append((d, k))
        if k == "p1":
            raise RuntimeError("Prospeo credits used up")
        return "pro@" + d, "VERIFIED"

    rows = [lead(_row=2), lead(_row=3, Website="https://b.com")]
    ups = _run(monkeypatch, rows, hunter_out, prospeo, pkey="p1", pkey2="p2")
    assert used == [("a.com", "p1"), ("a.com", "p2"), ("b.com", "p2")]   # key 1 not tried again once it ran out
    assert [u[1]["Suggested email"] for u in ups] == ["pro@a.com", "pro@b.com"]
    out = capsys.readouterr().out
    assert "switching to Prospeo key 2" in out and "Stopped early" not in out
    assert "Prospeo keys (99, 99)" in out


def test_all_prospeo_keys_out_stops_cleanly(monkeypatch, capsys):
    assert _run(monkeypatch, [lead()], hunter_out, prospeo_out, pkey="p1", pkey2="p2") == []
    assert "Stopped early: Prospeo credits used up" in capsys.readouterr().out


def test_prospeo_failure_is_skipped_without_writing(monkeypatch):
    assert _run(monkeypatch, [lead()], hunter_out, lambda *a: None) == []


def test_only_prospeo_key_starts_on_prospeo(monkeypatch):
    ups = _run(monkeypatch, [lead()], prospeo=lambda *a: ("x@a.com", "VERIFIED"), hkey=None)
    assert ups[0][1]["Suggested email"] == "x@a.com"


def test_no_name_rows_use_prospeo_domain_lookup(monkeypatch):
    ups = _run(monkeypatch, [nofounder()], hunter_out, prospeo_domain=lambda d, k: ("al@a.com", "VERIFIED", "Al Lee", "CEO"))
    assert ups[0][1] == {"Suggested email": "al@a.com", "Email confidence": "VERIFIED via Prospeo (check before use)"}


def test_target_stops_the_run_and_dry_run_writes_nothing(monkeypatch, capsys):
    monkeypatch.setattr(find_emails, "TARGET", 2)
    calls = []
    rows = [lead(_row=i) for i in range(2, 7)]
    ups = _run(monkeypatch, rows, hunter_out, lambda *a: calls.append(a) or ("x@a.com", "VERIFIED"), dry=True)
    assert len(calls) == 2 and ups == []
    assert "Ended: target of 2 emails reached" in capsys.readouterr().out


# ---- the HTTP layer, with a fake requests module (no network) ----

class Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code, self._b = status, body if body is not None else {}
        self.headers = headers or {}

    def json(self):
        return self._b


class FakePost:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def __call__(self, url, headers=None, json=None, timeout=None):
        self.calls.append((url, headers, json))
        return self.responses.pop(0)


def ok_email(addr="jo@a.com", status="VERIFIED"):
    return Resp(200, {"error": False, "person": {"email": {"status": status, "revealed": True, "email": addr}}})


def test_prospeo_find_request_shape_and_result(monkeypatch):
    post = FakePost(ok_email())
    monkeypatch.setattr(find_emails.requests, "post", post)
    monkeypatch.setattr(find_emails, "PROSPEO_ONLY_VERIFIED", True)
    assert find_emails.prospeo_find("Jo", "Smith", "docs.a.com", "SECRET") == ("jo@a.com", "VERIFIED")
    url, headers, body = post.calls[0]
    assert url == "https://api.prospeo.io/enrich-person" and headers["X-KEY"] == "SECRET"
    assert body == {"only_verified_email": True,
                    "data": {"first_name": "Jo", "last_name": "Smith", "company_website": "a.com"}}


def test_prospeo_find_no_match_masked_and_errors(monkeypatch):
    def run(resp):
        monkeypatch.setattr(find_emails.requests, "post", FakePost(resp))
        return find_emails.prospeo_find("Jo", "Smith", "a.com", "k")
    assert run(Resp(400, {"error": True, "error_code": "NO_MATCH"})) == ""
    assert run(ok_email("jo.*****@a.com")) == ""                       # masked address is never suggested
    assert run(Resp(400, {"error": True, "error_code": "INVALID_DATAPOINTS"})) is None
    for resp, msg in ((Resp(400, {"error": True, "error_code": "INSUFFICIENT_CREDITS"}), "credits used up"),
                      (Resp(400, {"error": True, "error_code": "INVALID_API_KEY"}), "rejected the API key"),
                      (Resp(429, {}), "rate limit")):
        monkeypatch.setattr(find_emails.requests, "post", FakePost(*[resp] * (find_emails.PROSPEO_RETRIES + 1)))
        with pytest.raises(RuntimeError, match=msg) as exc:
            find_emails.prospeo_find("Jo", "Smith", "a.com", "SECRET")
        assert "SECRET" not in str(exc.value)


def search_resp(*people):
    return Resp(200, {"error": False, "results": [{"person": p} for p in people]})


def pp(pid, title, name="Al Lee"):
    return {"person_id": pid, "full_name": name, "current_job_title": title}


def test_prospeo_domain_search_picks_founder_then_reveals_only_that_person(monkeypatch):
    post = FakePost(search_resp(pp("p1", "Head of Product"), pp("p2", "Co-Founder & CEO", "Fay Wu"), pp("p3", "Engineer")),
                    ok_email("fay@a.com"))
    monkeypatch.setattr(find_emails.requests, "post", post)
    got = find_emails.prospeo_find_by_domain("www.a.com", "k")
    assert got == ("fay@a.com", "VERIFIED", "Fay Wu", "Co-Founder & CEO")
    assert post.calls[0][0].endswith("/search-person")
    assert post.calls[0][2]["filters"]["company"] == {"websites": {"include": ["a.com"]}}
    assert post.calls[1][2]["data"] == {"person_id": "p2"}              # exactly one reveal


def test_prospeo_domain_search_no_results_plan_error_and_no_role(monkeypatch):
    def run(*resps):
        monkeypatch.setattr(find_emails.requests, "post", FakePost(*resps))
        return find_emails.prospeo_find_by_domain("a.com", "k")
    assert run(Resp(400, {"error": True, "error_code": "NO_RESULTS"})) == ""
    assert run(Resp(400, {"error": True, "error_code": "PLAN_REQUIRED", "filter_error": "x (PRO+)"})) is None
    assert run(search_resp(pp("p1", "Engineer"))) == ""                  # nobody matching: no reveal credit spent
    assert run(search_resp(pp("p1", "CEO")), Resp(400, {"error": True, "error_code": "NO_MATCH"})) == ""


def test_root_domain():
    r = find_emails.root_domain
    assert r("docs.acme.io") == "acme.io" and r("acme.io") == "acme.io"
    assert r("shop.acme.co.uk") == "acme.co.uk" and r("acme.co.uk") == "acme.co.uk"


def test_prospeo_credits_left(monkeypatch):
    def get(resp):
        monkeypatch.setattr(find_emails.requests, "get", lambda *a, **k: resp)
    get(Resp(200, {"error": False, "response": {"remaining_credits": 250, "used_credits": 50}}))
    assert find_emails.prospeo_credits_left("k") == 250
    get(Resp(400, {"error": True}))
    assert find_emails.prospeo_credits_left("k") is None
    get(Resp(200, {"response": {}}))
    assert find_emails.prospeo_credits_left("k") is None


def test_requests_are_paced_and_429_is_retried_with_a_wait(monkeypatch, sleeps):
    post = FakePost(Resp(429, {}), Resp(429, {}), ok_email())
    monkeypatch.setattr(find_emails.requests, "post", post)
    assert find_emails.prospeo_find("Jo", "Smith", "a.com", "k") == ("jo@a.com", "VERIFIED")
    assert len(post.calls) == 3                                   # two 429s, then success: the run carries on
    assert sleeps == [find_emails.PROSPEO_DELAY, 2, find_emails.PROSPEO_DELAY, 4, find_emails.PROSPEO_DELAY]


def test_429_waits_for_the_minute_reset_header(monkeypatch, sleeps):
    limited = Resp(429, {}, {"x-minute-request-left": "0", "x-minute-reset-seconds": "17"})
    monkeypatch.setattr(find_emails.requests, "post", FakePost(limited, ok_email()))
    find_emails.prospeo_find("Jo", "Smith", "a.com", "k")
    assert 18 in sleeps


def test_429_gives_up_after_the_retries_and_stops_the_run_cleanly(monkeypatch):
    post = FakePost(*[Resp(429, {}) for _ in range(find_emails.PROSPEO_RETRIES + 1)])
    monkeypatch.setattr(find_emails.requests, "post", post)
    with pytest.raises(RuntimeError, match="rate limit reached"):
        find_emails.prospeo_find("Jo", "Smith", "a.com", "k")
    assert len(post.calls) == find_emails.PROSPEO_RETRIES + 1


def test_429_with_no_daily_requests_left_stops_without_waiting(monkeypatch, sleeps):
    post = FakePost(Resp(429, {}, {"x-daily-request-left": "0"}))
    monkeypatch.setattr(find_emails.requests, "post", post)
    with pytest.raises(RuntimeError, match="daily request limit"):
        find_emails.prospeo_find("Jo", "Smith", "a.com", "k")
    assert len(post.calls) == 1 and sleeps == [find_emails.PROSPEO_DELAY]


def test_hunter_none_found_rows_are_retried_on_prospeo_only(monkeypatch):
    rows = [lead(_row=2, **{"Suggested email": "none found", "Email confidence": "0"}),
            lead(_row=3, **{"Suggested email": "none found", "Email confidence": "55"}),
            lead(_row=4, **{"Suggested email": "x@a.com", "Email confidence": "90 (check before use)"})]
    calls = []
    ups = _run(monkeypatch, rows, prospeo=lambda f, l, d, k: calls.append(d) or ("pro@a.com", "VERIFIED"))
    assert len(calls) == 2                                   # Hunter (the 'never' fake) was not called at all
    assert [(u[0], u[1]["Suggested email"]) for u in ups] == [(2, "pro@a.com"), (3, "pro@a.com")]
    assert all(set(u[1]) == {"Suggested email", "Email confidence"} for u in ups)


def test_prospeo_none_found_rows_are_not_retried_again(monkeypatch):
    for text in ("Prospeo no match", "no match (Prospeo, other contacts too)"):
        rows = [lead(**{"Suggested email": "none found", "Email confidence": text})]
        assert _run(monkeypatch, rows, hkey=None) == []      # Prospeo already answered; nobody else is configured


def test_founder_not_found_tries_other_contact_and_marks_it(monkeypatch):
    seen = []

    def other(d, k, skip=""):
        seen.append((d, skip))
        return "cto@a.com", "VERIFIED", "Sam Roe", "CTO"
    ups = _run(monkeypatch, [lead()], hunter_out, lambda *a: "", other=other)
    assert seen and seen[0][0] == "a.com" and seen[0][1]                 # founder's last name is skipped
    assert ups[0][1]["Suggested email"] == "cto@a.com"
    assert ups[0][1]["Email confidence"] == ("VERIFIED via Prospeo, OTHER CONTACT: Sam Roe (CTO), "
                                             "ask to forward to founder (check before use)")


def test_old_prospeo_no_match_rows_get_one_other_contact_try_only(monkeypatch):
    rows = [lead(**{"Suggested email": "none found", "Email confidence": "no match (Prospeo)"})]
    ups = _run(monkeypatch, rows, other=lambda d, k, s="": ("pm@a.com", "VERIFIED", "Ann Lee", "Head of Product"))
    assert ups[0][1]["Suggested email"] == "pm@a.com"                     # founder lookup and Hunter are never called
    rows = [lead(**{"Suggested email": "none found", "Email confidence": "no match (Prospeo)"})]
    ups = _run(monkeypatch, rows)
    assert ups[0][1] == {"Suggested email": "none found", "Email confidence": "no match (Prospeo, other contacts too)"}


def test_none_found_rows_stay_untouched_without_a_prospeo_key(monkeypatch):
    rows = [lead(**{"Suggested email": "none found", "Email confidence": "0"})]
    assert _run(monkeypatch, rows, pkey=None) == []


def test_retry_that_finds_nothing_marks_it_prospeo_so_it_is_not_repeated(monkeypatch):
    rows = [lead(**{"Suggested email": "none found", "Email confidence": "0"})]
    ups = _run(monkeypatch, rows, prospeo=lambda *a: "")
    assert ups[0][1] == {"Suggested email": "none found", "Email confidence": "Hunter 0; no match (Prospeo, other contacts too)"}


def test_retry_rows_do_not_switch_the_rest_of_the_run_off_hunter(monkeypatch):
    rows = [lead(_row=2, **{"Suggested email": "none found", "Email confidence": "0"}), lead(_row=3, Website="https://b.com")]
    hunter_calls = []
    ups = _run(monkeypatch, rows, lambda f, l, d, k: hunter_calls.append(d) or ("h@b.com", 90),
               lambda *a: ("pro@a.com", "VERIFIED"))
    assert hunter_calls == ["b.com"]
    assert [u[1]["Suggested email"] for u in ups] == ["pro@a.com", "h@b.com"]


def _fresh_find_emails(monkeypatch, value):
    import importlib.util
    if value is None:
        monkeypatch.delenv("PROSPEO_ONLY_VERIFIED", raising=False)
    else:
        monkeypatch.setenv("PROSPEO_ONLY_VERIFIED", value)
    spec = importlib.util.spec_from_file_location(
        "find_emails_copy", os.path.join(os.path.dirname(os.path.dirname(__file__)), "find_emails.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.PROSPEO_ONLY_VERIFIED


def test_prospeo_accepts_unverified_emails_unless_told_otherwise(monkeypatch):
    assert _fresh_find_emails(monkeypatch, None) is False
    assert _fresh_find_emails(monkeypatch, "") is False
    assert _fresh_find_emails(monkeypatch, "0") is False
    assert _fresh_find_emails(monkeypatch, "1") is True


def test_unverified_prospeo_email_is_suggested_with_its_status(monkeypatch):
    monkeypatch.setattr(find_emails, "PROSPEO_ONLY_VERIFIED", False)
    post = FakePost(ok_email("jo@a.com", "UNVERIFIED"))
    monkeypatch.setattr(find_emails.requests, "post", post)
    assert find_emails.prospeo_find("Jo", "Smith", "a.com", "k") == ("jo@a.com", "UNVERIFIED")
    assert post.calls[0][2]["only_verified_email"] is False


def test_other_contact_skips_founder_ranks_cto_first_and_reveals_at_most_two(monkeypatch):
    search = search_resp(pp("f", "Founder & CEO", "Jo Smith"), pp("e", "Software Engineer", "Eve Ng"),
                         pp("c", "CTO", "Cy Park"), pp("x", "Marketing Intern", "Ix Ray"))
    post = FakePost(search, Resp(400, {"error": True, "error_code": "NO_MATCH"}), ok_email("eve@a.com"))
    monkeypatch.setattr(find_emails.requests, "post", post)
    got = find_emails.prospeo_find_other_contact("www.a.com", "k", skip_last="Smith")
    assert got == ("eve@a.com", "VERIFIED", "Eve Ng", "Software Engineer")
    assert [c[2]["data"]["person_id"] for c in post.calls[1:]] == ["c", "e"]   # CTO first, founder skipped
    assert post.calls[0][2]["filters"]["company"]["websites"]["include"] == ["a.com"]


def test_other_contact_none_when_nobody_found(monkeypatch):
    monkeypatch.setattr(find_emails.requests, "post", FakePost(Resp(400, {"error": True, "error_code": "NO_RESULTS"})))
    assert find_emails.prospeo_find_other_contact("a.com", "k") == ""
