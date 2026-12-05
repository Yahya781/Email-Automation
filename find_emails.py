"""Suggests an email address for leads that have a website but no email yet.

Goal per run: find EMAIL_TARGET emails (default 20), working down the sheet. Each row is tried with up to three
sources in turn, the next one only if the one before found nothing:
  1. Hunter     Email Finder when there is a founder name, else Domain Search for the founder/CEO.
  2. Prospeo    PROSPEO_API_KEY (+ _2, _3): Enrich Person with a name, else Search Person + Enrich for the founder/CEO.
  3. GetProspect  GETPROSPECT_API_KEY (+ _2, _3): Email Finder with a name, else People Search + Enrich for the founder/CEO.
A source whose credits, daily limit or key give out is skipped for the rest of the run (a second key takes over
first). If all of them together cannot reach the target, that is fine: the run ends when the rows are used up.
Prospeo's and GetProspect's answers are used even when not verified (the sheet shows the status);
PROSPEO_ONLY_VERIFIED=1 limits Prospeo to verified.

It ONLY writes the 'Suggested email' and 'Email confidence' columns. It never fills 'Verified email' and never
changes Status: you look at the suggestion, check it, copy it into 'Verified email' and set Status to Ready.
Set DRY_RUN=1 to print only."""
import os
import re
import time
from urllib.parse import urlparse

import requests

from google_io import Queue, credentials

DRY = os.environ.get("DRY_RUN") == "1"
TARGET = int(os.environ.get("EMAIL_TARGET") or "20")  # keep looking until this many emails are found in a run
MAX_ROWS = int(os.environ.get("EMAIL_MAX_ROWS") or "100")  # safety cap on rows looked up per run
MAX_MINUTES = float(os.environ.get("EMAIL_MAX_MINUTES") or "30")  # stop starting new rows after this long
MIN_SCORE = int(os.environ.get("EMAIL_MIN_SCORE", "70"))
FOUNDER_COL = "Founder / decision maker (check on LinkedIn)"
log = lambda *a: print(*a, flush=True)

STATUSES = ("Needs email", "Needs review")  # rows we look up; the bot never changes Status itself
SKIP_WORDS = ("not found", "not confirmed", "skipped", "see ")


def founder_name(cell: str):
    """'Dima Goncharov, co-founder & CEO (GitHub)' -> ('Dima', 'Goncharov'). None if there is no usable name."""
    text = (cell or "").strip()
    if not text or text.lower().startswith(SKIP_WORDS):
        return None
    name = re.split(r"[,(;]| appears | founded ", text)[0].strip()
    parts = [p for p in re.findall(r"[A-Za-zÀ-ÿ'’\-]+", name) if p]
    if len(parts) < 2:
        return None
    return parts[0], parts[-1]


def domain_of(url: str):
    host = urlparse(url if "//" in (url or "") else "//" + (url or "")).netloc.lower()
    host = host.removeprefix("www.")
    return host or None


def _check_limits(r):
    """Stop the whole run (never write 'none found') when Hunter says the key, rate limit or credits are the problem."""
    if r.status_code == 429:
        raise RuntimeError("Hunter usage limit reached (credits used up)")
    if r.status_code == 403:
        raise RuntimeError("Hunter rate limit reached")
    if r.status_code == 401:
        raise RuntimeError("Hunter rejected the API key")


def hunter_lookup(first, last, domain, key):
    """Returns (email, score) or (None, 0). Costs one Hunter credit only when an address is found."""
    r = requests.get("https://api.hunter.io/v2/email-finder",
                     params={"domain": domain, "first_name": first, "last_name": last, "api_key": key}, timeout=30)
    _check_limits(r)
    if r.status_code != 200:
        return None, 0
    data = (r.json() or {}).get("data") or {}
    return data.get("email"), int(data.get("score") or 0)


def hunter_domain_search(domain, key):
    """Returns the list of email entries Hunter knows for the domain ([] if none), or None on an unexpected error.
    Costs credits (about one per 10 addresses returned), so it is only asked for rows that need it."""
    r = requests.get("https://api.hunter.io/v2/domain-search",
                     params={"domain": domain, "limit": 10, "api_key": key}, timeout=30)
    _check_limits(r)
    if r.status_code != 200:
        return None
    return ((r.json() or {}).get("data") or {}).get("emails") or []


GENERIC_LOCALPARTS = {"info", "support", "hello", "hi", "contact", "sales", "team", "admin", "help", "office",
                      "mail", "press", "careers", "jobs", "hr", "billing", "marketing", "enquiries", "inquiries",
                      "customerservice", "noreply", "no-reply"}
# Lower rank is preferred: founder / CEO first, then owner / head of product.
_RANK0 = re.compile(r"\bco-?founders?\b|\bfounders?\b|\bceo\b|\bchief executive\b", re.I)
_RANK1 = re.compile(r"(?<!product )\bowner\b|\bhead of product\b", re.I)


def _role_rank(position: str):
    if _RANK0.search(position or ""):
        return 0
    if _RANK1.search(position or ""):
        return 1
    return None


def _candidates(emails):
    """Named, non-generic people with a matching role: (rank, score, email, name, position)."""
    for e in emails or []:
        addr = (e.get("value") or "").strip()
        if not addr or "@" not in addr or e.get("type") == "generic":
            continue
        if addr.split("@")[0].lower() in GENERIC_LOCALPARTS:
            continue
        position = (e.get("position_raw") or e.get("position") or "").strip()
        rank = _role_rank(position)
        try:
            score = int(e.get("confidence") or 0)
        except (TypeError, ValueError):
            score = 0
        name = " ".join(p for p in (e.get("first_name"), e.get("last_name")) if p).strip()
        if rank is None or not name:
            continue
        yield rank, score, addr, name, position


def pick_person(emails, min_score):
    """Pick ONE named person from Domain Search results: founder/CEO preferred, then owner/head of product.
    Ignores generic addresses and anything under min_score. Returns (email, score, name, position) or None."""
    ok = [c for c in _candidates(emails) if c[1] >= min_score]
    if not ok:
        return None
    rank, score, addr, name, position = min(ok, key=lambda c: (c[0], -c[1]))
    return addr, score, name, position


def best_score(emails):
    """Highest confidence among role-matching people (0 if none), written next to 'none found'."""
    return max((c[1] for c in _candidates(emails)), default=0)


def hunter_credits_left(key):
    """Credits (or searches) left this billing period from the free GET /v2/account call, else None.
    Hunter's lookup responses only say how much that one request used, so this asks the account once per run."""
    try:
        r = requests.get("https://api.hunter.io/v2/account", params={"api_key": key}, timeout=30)
        if r.status_code != 200:
            return None
        reqs = ((r.json() or {}).get("data") or {}).get("requests") or {}
        for kind in ("credits", "searches"):
            b = reqs.get(kind) or {}
            if b.get("available") is not None and b.get("used") is not None:
                return max(int(b["available"]) - int(b["used"]), 0)
    except (requests.RequestException, ValueError, TypeError):
        pass
    return None


PROSPEO_URL = "https://api.prospeo.io"
PROSPEO_ONLY_VERIFIED = (os.environ.get("PROSPEO_ONLY_VERIFIED") or "0") == "1"  # default: any email Prospeo finds
PROSPEO_DELAY = float(os.environ.get("PROSPEO_DELAY") or "1")  # seconds before each Prospeo request
PROSPEO_RETRIES = 3  # extra tries after an HTTP 429 before giving up for this run
_TWO_PART_TLDS = {"co", "com", "org", "net", "gov", "ac", "edu"}


def root_domain(domain: str) -> str:
    """Prospeo wants root domains only: 'docs.acme.io' -> 'acme.io', 'shop.acme.co.uk' -> 'acme.co.uk'."""
    parts = domain.split(".")
    if len(parts) > 2:
        keep = 3 if parts[-2] in _TWO_PART_TLDS and len(parts[-1]) == 2 else 2
        return ".".join(parts[-keep:])
    return domain


def _prospeo_post(path, body, key):
    """POST to Prospeo. Returns the parsed JSON body (always a dict). Raises RuntimeError when the run should stop
    using Prospeo (rate limit, credits used up, bad key). The key only goes in the X-KEY header, never in a message."""
    for attempt in range(PROSPEO_RETRIES + 1):
        time.sleep(PROSPEO_DELAY)  # stay under per-second limits instead of firing requests back to back
        r = requests.post(PROSPEO_URL + path, headers={"X-KEY": key, "Content-Type": "application/json"},
                          json=body, timeout=60)
        if r.status_code != 429:
            break
        h = getattr(r, "headers", None) or {}
        if str(h.get("x-daily-request-left")) == "0":  # the daily allowance is gone: waiting will not help
            raise RuntimeError("Prospeo daily request limit reached")
        if attempt == PROSPEO_RETRIES:
            raise RuntimeError("Prospeo rate limit reached")
        reset = h.get("x-minute-reset-seconds") if str(h.get("x-minute-request-left")) == "0" else None
        wait = int(reset) + 1 if str(reset).isdigit() and int(reset) <= 65 else 2 * (attempt + 1)
        log(f"Prospeo rate limit, waiting {wait}s then retrying")
        time.sleep(wait)
    try:
        data = r.json() or {}
    except ValueError:
        data = {}
    code = data.get("error_code")
    if code == "INSUFFICIENT_CREDITS":
        raise RuntimeError("Prospeo credits used up")
    if code == "INVALID_API_KEY":
        raise RuntimeError("Prospeo rejected the API key")
    return data


def _prospeo_email(data):
    """('email', 'STATUS') from an enrich-person response, or None if it has no usable address."""
    if data.get("error"):
        return None
    mail = ((data.get("person") or {}).get("email")) or {}
    addr = (mail.get("email") or "").strip()
    if "@" not in addr or "*" in addr:  # masked or missing: not usable
        return None
    return addr, str(mail.get("status") or "UNKNOWN")


def prospeo_find(first, last, domain, key):
    """Email Finder equivalent. Returns (email, status) / "" for no match / None on an unexpected error.
    1 credit only when an email is found."""
    data = _prospeo_post("/enrich-person", {"only_verified_email": PROSPEO_ONLY_VERIFIED, "data": {
        "first_name": first, "last_name": last, "company_website": root_domain(domain)}}, key)
    if data.get("error") and data.get("error_code") != "NO_MATCH":
        return None
    return _prospeo_email(data) or ""


PROSPEO_TITLES = ["Founder", "Co-Founder", "CEO", "Chief Executive Officer", "Owner"]


def prospeo_find_by_domain(domain, key):
    """Domain Search equivalent: find the founder/CEO at the domain (search, 1 credit if any result), then reveal that
    one person's email (1 credit if found). Returns (email, status, name, position) / "" / None on an error."""
    data = _prospeo_post("/search-person", {"page": 1, "filters": {
        "company": {"websites": {"include": [root_domain(domain)]}},
        "person_job_title": {"include": PROSPEO_TITLES, "match_mode": "CONTAINS"},
        "max_person_per_company": 5}}, key)
    if data.get("error"):
        return "" if data.get("error_code") == "NO_RESULTS" else None
    best = None
    for item in data.get("results") or []:
        p = (item or {}).get("person") or {}
        rank = _role_rank(p.get("current_job_title") or "")
        if rank is None or not p.get("person_id") or not (p.get("full_name") or p.get("first_name")):
            continue
        if best is None or rank < best[0]:
            best = (rank, p)
    if best is None:
        return ""
    p = best[1]
    got = _prospeo_post("/enrich-person", {"only_verified_email": PROSPEO_ONLY_VERIFIED,
                                           "data": {"person_id": p["person_id"]}}, key)
    if got.get("error") and got.get("error_code") != "NO_MATCH":
        return None
    hit = _prospeo_email(got)
    if not hit:
        return ""
    name = p.get("full_name") or " ".join(x for x in (p.get("first_name"), p.get("last_name")) if x)
    return hit[0], hit[1], name, (p.get("current_job_title") or "")


# When the founder has no findable email, try someone else senior at the company and ask them to pass it on.
OTHER_TITLES = ["Co-Founder", "Founder", "CTO", "Chief Technology Officer", "COO", "Chief Operating Officer",
                "Head of", "VP", "Vice President", "Director", "Developer Relations", "DevRel", "Support",
                "Customer Success", "Engineer", "Product"]
_OTHER_ORDER = [r"co-?founder|founder", r"\bcto\b|chief technology", r"\bcoo\b|chief operating",
                r"head of|\bvp\b|vice president|director", r"devrel|developer relations|support|customer success",
                r"product", r"engineer"]


def _other_rank(title):
    t = (title or "").lower()
    for i, pat in enumerate(_OTHER_ORDER):
        if re.search(pat, t):
            return i
    return None


def prospeo_find_other_contact(domain, key, skip_last=""):
    """Find another senior person at the company (not the founder we already failed on) and reveal their email.
    Returns (email, status, name, position) / "" / None on an error. Costs 1 credit for the search (when it has
    results) and 1 for the reveal (when an email is found)."""
    data = _prospeo_post("/search-person", {"page": 1, "filters": {
        "company": {"websites": {"include": [root_domain(domain)]}},
        "person_job_title": {"include": OTHER_TITLES, "match_mode": "CONTAINS"},
        "max_person_per_company": 10}}, key)
    if data.get("error"):
        return "" if data.get("error_code") == "NO_RESULTS" else None
    people = []
    for item in data.get("results") or []:
        p = (item or {}).get("person") or {}
        name = p.get("full_name") or " ".join(x for x in (p.get("first_name"), p.get("last_name")) if x)
        rank = _other_rank(p.get("current_job_title") or "")
        if rank is None or not p.get("person_id") or not name:
            continue
        if skip_last and skip_last.lower() in name.lower():
            continue  # that is the founder we already tried
        people.append((rank, name, p))
    for rank, name, p in sorted(people, key=lambda x: x[0])[:2]:  # reveal at most 2 people per company
        got = _prospeo_post("/enrich-person", {"only_verified_email": PROSPEO_ONLY_VERIFIED,
                                               "data": {"person_id": p["person_id"]}}, key)
        if got.get("error") and got.get("error_code") != "NO_MATCH":
            return None
        hit = _prospeo_email(got)
        if hit:
            return hit[0], hit[1], name, (p.get("current_job_title") or "")
    return ""


def prospeo_credits_left(key):
    """remaining_credits from the free GET /account-information call, else None."""
    try:
        r = requests.get(PROSPEO_URL + "/account-information", headers={"X-KEY": key}, timeout=30)
        if r.status_code != 200:
            return None
        v = ((r.json() or {}).get("response") or {}).get("remaining_credits")
        return None if v is None else int(v)
    except (requests.RequestException, ValueError, TypeError):
        return None


GETPROSPECT_URL = "https://api.getprospect.com"
GETPROSPECT_DELAY = float(os.environ.get("GETPROSPECT_DELAY") or "0.5")  # seconds before each GetProspect request
GETPROSPECT_RETRIES = 3  # extra tries after an HTTP 429 before giving up on this key
GETPROSPECT_TIMEOUT = 100  # their docs: client timeout of at least 95 seconds for email lookups


def _gp_errors(data):
    return [e for e in (data.get("errors") or []) if isinstance(e, dict)]


def _gp_call(method, path, key, body=None):
    """One GetProspect request. Returns (http_status, parsed JSON dict). Raises RuntimeError when this key should stop
    being used (bad key, credits used up, rate or monthly limit). The key only travels in the x-api-key header."""
    headers = {"x-api-key": key, "Content-Type": "application/json"}
    for attempt in range(GETPROSPECT_RETRIES + 1):
        time.sleep(GETPROSPECT_DELAY)
        if method == "GET":
            r = requests.get(GETPROSPECT_URL + path, headers=headers, timeout=GETPROSPECT_TIMEOUT)
        else:
            r = requests.post(GETPROSPECT_URL + path, headers=headers, json=body, timeout=GETPROSPECT_TIMEOUT)
        try:
            data = r.json() or {}
        except ValueError:
            data = {}
        if r.status_code == 401:
            raise RuntimeError("GetProspect rejected the API key")
        if r.status_code == 402:
            raise RuntimeError("GetProspect credits used up")
        if r.status_code != 429:
            return r.status_code, data
        codes = [str((e.get("payload") or {}).get("code")) for e in _gp_errors(data)]
        if "monthly_limit_reached" in codes:
            raise RuntimeError("GetProspect monthly limit reached")
        if attempt == GETPROSPECT_RETRIES:
            raise RuntimeError("GetProspect rate limit reached")
        retry_after = str((getattr(r, "headers", None) or {}).get("Retry-After", ""))
        wait = min(int(retry_after), 30) if retry_after.isdigit() else 2 * (attempt + 1)
        log(f"GetProspect rate limit, waiting {wait}s then retrying")
        time.sleep(wait)


def getprospect_find(first, last, domain, key):
    """Email Finder. Returns (email, status) / "" for no match / None on an unexpected error.
    1 email credit only when an email is found."""
    status, data = _gp_call("POST", "/v2/email/find", key, {"data": {
        "first_name": first, "last_name": last, "domain": root_domain(domain)}})
    if status != 200:
        return None
    if data.get("success"):
        d = data.get("data") or {}
        addr = (d.get("email") or "").strip()
        return (addr, str(d.get("status") or "valid")) if "@" in addr else ""
    return "" if any(e.get("name") == "NOT_FOUND" for e in _gp_errors(data)) else None


GETPROSPECT_TITLES = PROSPEO_TITLES


def getprospect_find_by_domain(domain, key):
    """Domain lookup: People Search for the founder/CEO at the domain (free), then reveal that one person's email
    (1 credit if found). Returns (email, status, name, position) / "" / None on an unexpected error."""
    status, data = _gp_call("POST", "/v2/people/search", key, {"filters": {
        "person_job_title": {"include": GETPROSPECT_TITLES, "match_mode": "CONTAINS"},
        "company": {"domain": {"include": [root_domain(domain)], "match_mode": "PRIMARY"}}}, "enrich_email": False})
    if status != 200:
        return None
    best = None
    for p in data.get("data") or []:
        pos = (p or {}).get("primary_position") or {}
        rank = _role_rank(pos.get("job_title") or "")
        if rank is None or not p.get("id") or not (p.get("full_name") or p.get("first_name")):
            continue
        if best is None or rank < best[0]:
            best = (rank, p)
    if best is None:
        return ""
    p = best[1]
    name = p.get("full_name") or " ".join(x for x in (p.get("first_name"), p.get("last_name")) if x)
    title = (p.get("primary_position") or {}).get("job_title") or ""
    addr = ((p.get("email") or {}).get("address") or "").strip()
    if "@" in addr:  # already revealed in this workspace: free
        return addr, str((p.get("email") or {}).get("status") or "valid"), name, title
    em = {}
    for attempt in range(3):  # a slow first lookup answers 'searching' with a retry_after; asking again is not charged
        status, got = _gp_call("POST", "/v2/people/enrich", key, {"data": {"id": p["id"]}, "enrich_email": True,
                                                                  "enrich_phone": False})
        if status != 200:
            return None
        if not got.get("success"):
            return "" if any(e.get("name") == "NOT_FOUND" for e in _gp_errors(got)) else None
        em = (got.get("data") or {}).get("email") or {}
        if str(em.get("status")) != "searching":
            break
        wait = em.get("retry_after")
        time.sleep(min(int(wait), 60) if str(wait).isdigit() else 5)
    addr = (em.get("address") or "").strip()
    if "@" in addr:
        return addr, str(em.get("status") or "valid"), name, title
    return None if str(em.get("status")) == "searching" else ""


def getprospect_credits_left(key):
    """Email-search credits left from the free GET /v2/credits call, else None."""
    try:
        r = requests.get(GETPROSPECT_URL + "/v2/credits", headers={"x-api-key": key}, timeout=30)
        if r.status_code != 200:
            return None
        v = (((r.json() or {}).get("data") or {}).get("email_search") or {}).get("available")
        return None if v is None else int(v)
    except (requests.RequestException, ValueError, TypeError):
        return None


# ---- one lookup per provider, same result shape ----
# ('email', 'confidence text for the sheet', 'log note') | ('none', 'piece for the none-found note', 'log text')
# | None when the lookup failed and nothing should be written.

def _hunter_result(r, name, domain, key):
    if name:  # a founder name exists: Email Finder
        email, score = hunter_lookup(name[0], name[1], domain, key)
        note = ""
    else:  # no usable founder name: Domain Search for a founder/CEO
        emails = hunter_domain_search(domain, key)
        if emails is None:
            return None
        hit = pick_person(emails, MIN_SCORE)
        email, score = (hit[0], hit[1]) if hit else (None, best_score(emails))
        note = f", {hit[3]}" if hit else ""
    if not email or score < MIN_SCORE:
        return "none", f"Hunter {score}", f"Hunter score {score}"
    return email, f"{score} (check before use)", f", score {score}{note}"


NO_MATCH_ALL = "no match (Prospeo, other contacts too)"


def _other_contact_result(domain, key, skip_last=""):
    hit = prospeo_find_other_contact(domain, key, skip_last)
    if hit is None:
        return None
    if hit == "":
        return "none", NO_MATCH_ALL, "Prospeo no match, other contacts too"
    conf = f"{hit[1]} via Prospeo, OTHER CONTACT: {hit[2]} ({hit[3]}), ask to forward to founder (check before use)"
    return hit[0], conf, f", Prospeo {hit[1]}, other contact {hit[2]} ({hit[3]})"


def _prospeo_result(r, name, domain, key):
    """Prospeo has no numeric score, so the sheet gets its email status instead. When the founder has no findable
    email, another senior person at the company is tried (marked OTHER CONTACT)."""
    if r.get("_other_only"):  # an older run already tried the founder on Prospeo: only the other-contact try is left
        return _other_contact_result(domain, key, name[1] if name else "")
    if name:
        hit = prospeo_find(name[0], name[1], domain, key)
        note_extra = ""
    else:
        hit = prospeo_find_by_domain(domain, key)
        note_extra = f", {hit[3]}" if hit else ""
    if hit is None:
        return None
    if hit == "":
        return _other_contact_result(domain, key, name[1] if name else "")
    return hit[0], f"{hit[1]} via Prospeo (check before use)", f", Prospeo {hit[1]}{note_extra}"


def _getprospect_result(r, name, domain, key):
    if name:
        hit = getprospect_find(name[0], name[1], domain, key)
        note_extra = ""
    else:
        hit = getprospect_find_by_domain(domain, key)
        note_extra = f", {hit[3]}" if hit else ""
    if hit is None:
        return None
    if hit == "":
        return "none", "GetProspect no match", "GetProspect no match"
    return hit[0], f"{hit[1]} via GetProspect (check before use)", f", GetProspect {hit[1]}{note_extra}"


class Provider:
    """One email source with one or more API keys. When a key stops (credits used up, rate or daily limit, bad key) the
    next key takes over; when the last key stops the provider is dead for the rest of the run."""

    def __init__(self, name, keys, run, credits):
        self.name, self.keys, self.run, self.credits = name, keys, run, credits
        self.i, self.dead = 0, False

    def lookup(self, r, name, domain):
        while True:
            try:
                return self.run(r, name, domain, self.keys[self.i])
            except RuntimeError as e:
                if self.i + 1 < len(self.keys):
                    self.i += 1
                    log(f"{self.name} key {self.i} stopped ({e}); switching to {self.name} key {self.i + 1}")
                    continue
                self.dead = True
                raise


def _tried(conf: str) -> set:
    """Which providers already answered 'none' for a 'none found' row, read from its 'Email confidence' text. A bare
    number is the old Hunter-only format."""
    c = (conf or "").strip().lower()
    tried = set()
    if "hunter" in c or re.fullmatch(r"\d+", c):
        tried.add("Hunter")
    if "prospeo" in c:
        tried.add("Prospeo")
    if "getprospect" in c:
        tried.add("GetProspect")
    return tried


def main():
    def keys(*names):
        return [v.strip() for v in (os.environ.get(n) for n in names) if v and v.strip()]

    providers = [p for p in (
        Provider("Hunter", keys("HUNTER_API_KEY"), _hunter_result, hunter_credits_left),
        Provider("Prospeo", keys("PROSPEO_API_KEY", "PROSPEO_API_KEY_2", "PROSPEO_API_KEY_3"),
                 _prospeo_result, prospeo_credits_left),
        Provider("GetProspect", keys("GETPROSPECT_API_KEY", "GETPROSPECT_API_KEY_2", "GETPROSPECT_API_KEY_3"),
                 _getprospect_result, getprospect_credits_left)) if p.keys]
    if not providers:
        log("No API key is set (HUNTER_API_KEY, PROSPEO_API_KEY or GETPROSPECT_API_KEY), nothing to do")
        return
    q = Queue(credentials(), os.environ["SHEET_ID"], os.environ.get("QUEUE_TAB", "Outreach Queue"))
    rows = q.load()
    started = time.monotonic()
    checked = suggested = none_found = failed = 0  # checked = rows we asked at least one provider about
    found_by = {p.name: 0 for p in providers}
    stopped = ended = None

    def save(r, email, conf):
        if not DRY:
            q.update(r["_row"], **{"Suggested email": email, "Email confidence": conf})

    for r in rows:
        if suggested >= TARGET:
            ended = f"target of {TARGET} emails reached"
            break
        if checked >= MAX_ROWS:
            ended = f"row limit of {MAX_ROWS} reached"
            break
        if time.monotonic() - started > MAX_MINUTES * 60:
            ended = f"time budget of {MAX_MINUTES:g} minutes used"
            break
        if stopped:
            break
        if r.get("Status") not in STATUSES or r.get("Verified email", "").strip():
            continue
        suggestion, conf = r.get("Suggested email", "").strip(), r.get("Email confidence", "").strip()
        if suggestion and suggestion != "none found":
            continue
        # A 'none found' row is asked again only by providers that have not answered it yet
        tried = _tried(conf) if suggestion == "none found" else set()
        # Rows an older run marked exactly "no match (Prospeo)" (founder only) get the one other-contact try, Prospeo only
        other_only = suggestion == "none found" and conf == "no match (Prospeo)"
        if other_only:
            tried.discard("Prospeo")
        live = [p for p in providers if not p.dead and p.name not in tried]
        if other_only:
            live = [p for p in live if p.name == "Prospeo"]
            r["_other_only"] = True
        if not live:
            continue
        name, domain = founder_name(r.get(FOUNDER_COL, "")), domain_of(r.get("Website", ""))
        if not domain:
            continue
        hit, nones, none_logs, fails = None, [], [], 0
        for p in live:  # Hunter, then Prospeo, then GetProspect: the next one only if the one before found nothing
            try:
                res = p.lookup(r, name, domain)
            except RuntimeError as e:
                rest = [x.name for x in providers if not x.dead]
                if rest:
                    log(f"{p.name} stopped ({e}); continuing with {', '.join(rest)}")
                else:
                    stopped = str(e)
                    log("stopping:", e)
                continue
            if res is None:
                fails += 1
            elif res[0] == "none":
                nones.append(res[1])
                none_logs.append(res[2])
            else:
                hit = (p, res)
                break
        if hit is None and not nones and not fails:
            continue  # every provider that could have answered is out: nothing asked, nothing written
        checked += 1
        if hit:
            p, res = hit
            suggested += 1
            found_by[p.name] += 1
            log(f"[{r['Company']}] suggested {res[0]} ({res[2].lstrip(', ')})")
            save(r, res[0], res[1])
        elif nones:
            none_found += 1
            log(f"[{r['Company']}] no confident match ({'; '.join(none_logs)})")
            prior = conf if suggestion == "none found" and not other_only else ""
            prior = f"Hunter {prior}" if prior.isdigit() else prior  # keep the old Hunter-only score readable
            save(r, "none found", "; ".join(x for x in [prior] + nones if x))
        else:
            failed += 1
            log(f"[{r['Company']}] lookup failed, skipped")

    def left(p):
        vals = [p.credits(k) for k in p.keys]
        shown = ", ".join("unknown" if v is None else str(v) for v in vals)
        return f"{p.name} {shown}" if len(vals) == 1 else f"{p.name} keys ({shown})"

    summary = (f"Summary{' (dry run, nothing written)' if DRY else ''}: rows checked {checked}, "
               f"suggested {suggested} of target {TARGET}, none found {none_found}, failed {failed}; found via "
               + ", ".join(f"{n} {c}" for n, c in found_by.items())
               + "; credits left: " + ", ".join(left(p) for p in providers))
    if ended:
        summary += f". Ended: {ended}"
    elif suggested < TARGET:
        summary += ". Ended: no more rows to look up (target not reached, that is fine)"
    log(summary + (f". Stopped early: {stopped}" if stopped else ""))


if __name__ == "__main__":
    main()
