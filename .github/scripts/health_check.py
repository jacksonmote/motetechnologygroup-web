#!/usr/bin/env python3
"""Weekly health check for the live site, its domains and its DNS.

Standard library only, plus the `gh` CLI for the GitHub Pages settings.
Every check returns (name, PASS|WARN|FAIL, message). A network error inside one
check becomes a WARN for that check; it never stops the run.

Exit code: 0 all PASS, 1 at least one FAIL, 2 WARN but no FAIL.
Writes a Markdown table to stdout, to $GITHUB_STEP_SUMMARY and (if set) to the
file named by HC_REPORT. Writes fail_count and warn_count to $GITHUB_OUTPUT.

Every constant below can be overridden with the environment variable named in
its comment, so each check can be tested without touching any real setting.
"""

import html
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

PASS, WARN, FAIL = "PASS", "WARN", "FAIL"


def env(name, default):
    """Environment override; an empty value counts as unset."""
    return os.environ.get(name) or default


def env_int(name, default):
    return int(env(name, str(default)))


# --- Constants (update these in the same PR when a domain, DNS record or page changes) ---
SITE = env("HC_SITE", "https://motetechnologygroup.com").rstrip("/")  # HC_SITE
HOST = urllib.parse.urlparse(SITE).hostname
PAGES = env("HC_PAGES", "/,/home/,/business/,/faq/,/privacy/").split(",")  # HC_PAGES
KEYWORD = env("HC_KEYWORD", "Start a conversation")  # HC_KEYWORD (UptimeRobot keyword)
MISSING_PATH = "/health-check-no-such-page/"
UNSERVED_PATHS = ["/.github/README.md", "/.github/AGENTS.md"]  # repo documents that must not be part of the site
INDEX_FILE = env("HC_INDEX_FILE", "index.html")  # HC_INDEX_FILE (checked-out home page)
CERT_HOST = env("HC_CERT_HOST", HOST)  # HC_CERT_HOST
CERT_FAIL_DAYS = env_int("HC_CERT_FAIL_DAYS", 14)  # HC_CERT_FAIL_DAYS
CERT_WARN_DAYS = env_int("HC_CERT_WARN_DAYS", 21)  # HC_CERT_WARN_DAYS
WWW_HOST = "www." + HOST
SECURITY_TXT_FILE = env("HC_SECURITY_TXT_FILE", "")  # HC_SECURITY_TXT_FILE (read instead of live file)
SECTXT_FAIL_DAYS = env_int("HC_SECTXT_FAIL_DAYS", 30)  # HC_SECTXT_FAIL_DAYS
SECTXT_WARN_DAYS = env_int("HC_SECTXT_WARN_DAYS", 60)  # HC_SECTXT_WARN_DAYS
SECURITY_CONTACT = env("HC_SECURITY_CONTACT", "mailto:security@" + HOST)  # HC_SECURITY_CONTACT
DOMAINS = env("HC_DOMAINS", "motetechnologygroup.com,jacksonmote.com,motejackson.com").split(",")  # HC_DOMAINS
RDAP_URL = env("HC_RDAP_URL", "https://rdap.verisign.com/com/v1/domain/")  # HC_RDAP_URL
DOMAIN_FAIL_DAYS = env_int("HC_DOMAIN_FAIL_DAYS", 30)  # HC_DOMAIN_FAIL_DAYS
DOMAIN_WARN_DAYS = env_int("HC_DOMAIN_WARN_DAYS", 60)  # HC_DOMAIN_WARN_DAYS
EXPECTED_CAA = env("HC_EXPECTED_CAA", '0 issue "letsencrypt.org"')  # HC_EXPECTED_CAA
WWW_TARGET = env("HC_WWW_TARGET", "jacksonmote.github.io")  # HC_WWW_TARGET
EXPECTED_MX = env("HC_EXPECTED_MX", "smtp.google.com")  # HC_EXPECTED_MX (Google Workspace mail)
THIS_YEAR = env_int("HC_THIS_YEAR", datetime.now(timezone.utc).year)  # HC_THIS_YEAR (test the footer year check)
DOH_SERVERS = [
    ("https://dns.google/resolve", {}),
    ("https://cloudflare-dns.com/dns-query", {"accept": "application/dns-json"}),
]
WORKFLOW_FILE = env("HC_WORKFLOW_FILE", ".github/workflows/checks.yml")  # HC_WORKFLOW_FILE (where the CI tool versions are pinned)
TOOL_BEHIND_DAYS = env_int("HC_TOOL_BEHIND_DAYS", 30)  # HC_TOOL_BEHIND_DAYS (a pinned tool may trail a newer release in its major version this long)
USER_AGENT = "Mozilla/5.0 (compatible; mote-health-check; +" + SITE + ")"
TIMEOUT = 20


# --- HTTP helpers ---
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def http(url, method="GET", follow=True, headers=None, limit=2_000_000):
    """Return (status, headers, body). HTTP error statuses are returned, not raised.

    The body is cut off after `limit` bytes; raise it for large JSON documents.
    """
    req = urllib.request.Request(url, method=method)
    req.add_header("User-Agent", USER_AGENT)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    opener = urllib.request.build_opener() if follow else urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=TIMEOUT) as resp:
            return resp.status, resp.headers, resp.read(limit)
    except urllib.error.HTTPError as err:
        return err.code, err.headers, err.read(limit) if method == "GET" else b""


def get_text(path):
    status, _, body = http(SITE + path)
    return status, body.decode("utf-8", "replace")


_page_cache = {}


def page(path):
    if path not in _page_cache:
        _page_cache[path] = get_text(path)
    return _page_cache[path]


def days_until(when):
    return int((when - datetime.now(timezone.utc)).total_seconds() // 86400)


def by_days(days, fail_under, warn_under, what):
    if days < 0:
        return FAIL, f"{what}, expired {-days} days ago"
    if days < fail_under:
        return FAIL, f"{what} in {days} days"
    if days < warn_under:
        return WARN, f"{what} in {days} days"
    return PASS, f"{what} in {days} days"


# --- Checks ---
def check_pages():
    out, bad = [], []
    for path in PAGES:
        status, _ = page(path)
        if status != 200:
            bad.append(f"{path} returned {status}")
    out.append(("Pages respond", FAIL if bad else PASS, "; ".join(bad) or f"{len(PAGES)} pages return 200"))
    home = page("/")[1]
    out.append(("Home page keyword", PASS if KEYWORD in home else FAIL,
                f'Found "{KEYWORD}"' if KEYWORD in home else f'"{KEYWORD}" not found on the home page'))
    status, _ = get_text(MISSING_PATH)
    out.append(("Missing page returns 404", PASS if status == 404 else FAIL, f"Made-up path returned {status}"))
    served = [path for path in UNSERVED_PATHS if get_text(path)[0] != 404]
    out.append(("Repo documents not served", WARN if served else PASS,
                "Served by the site: " + ", ".join(served) if served else f"{len(UNSERVED_PATHS)} paths under /.github/ return 404"))
    year = re.search(r"(?:©|&copy;)\s*(\d{4})", home)
    if not year:
        out.append(("Footer year", WARN, "No copyright year found in the home page footer"))
    elif int(year.group(1)) < THIS_YEAR:
        out.append(("Footer year", WARN, f"Footer says {year.group(1)}; it is {THIS_YEAR}"))
    else:
        out.append(("Footer year", PASS, f"Footer says {year.group(1)}"))
    return out


def check_sitemap():
    """sitemap.xml lists exactly the live pages, and robots.txt points to it."""
    out = []
    status, text = get_text("/sitemap.xml")
    listed = sorted(re.findall(r"<loc>(.*?)</loc>", text)) if status == 200 else []
    expected = sorted(SITE + path for path in PAGES)
    if status != 200:
        out.append(("Sitemap", FAIL, f"/sitemap.xml returned {status}"))
    elif listed != expected:
        missing = [u for u in expected if u not in listed]
        extra = [u for u in listed if u not in expected]
        out.append(("Sitemap", FAIL, "; ".join(filter(None, [
            "Not listed: " + ", ".join(missing) if missing else "", "Unexpected: " + ", ".join(extra) if extra else ""]))
            or "A page is listed twice"))
    else:
        out.append(("Sitemap", PASS, f"Lists the {len(PAGES)} pages"))
    status, text = get_text("/robots.txt")
    wanted = f"Sitemap: {SITE}/sitemap.xml"
    if status != 200:
        out.append(("robots.txt", FAIL, f"/robots.txt returned {status}"))
    else:
        found = any(line.strip() == wanted for line in text.splitlines())
        out.append(("robots.txt", PASS if found else FAIL, "Points to the sitemap" if found else f'No "{wanted}" line'))
    return out


def check_live_matches_main():
    pattern = re.compile(r"/styles\.css\?v=(\d+)")
    live = pattern.search(page("/")[1])
    with open(INDEX_FILE, encoding="utf-8") as f:
        local = pattern.search(f.read())
    if not live or not local:
        return [("Live matches main", WARN, "Could not find the stylesheet version in " + ("the live page" if not live else INDEX_FILE))]
    if live.group(1) == local.group(1):
        return [("Live matches main", PASS, f"Live stylesheet is v={live.group(1)}, same as main")]
    return [("Live matches main", FAIL, f"Live stylesheet is v={live.group(1)}, main has v={local.group(1)} (deploy may have failed)")]


def check_certificate():
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((CERT_HOST, 443), timeout=TIMEOUT) as sock:
            with ctx.wrap_socket(sock, server_hostname=CERT_HOST) as tls:
                not_after = tls.getpeercert()["notAfter"]
    except ssl.SSLCertVerificationError as err:
        return ("Certificate", FAIL, f"{CERT_HOST} certificate is not valid: {err.verify_message}")
    expires = datetime.fromtimestamp(ssl.cert_time_to_seconds(not_after), timezone.utc)
    status, msg = by_days(days_until(expires), CERT_FAIL_DAYS, CERT_WARN_DAYS, f"Certificate expires {expires:%Y-%m-%d}")
    return ("Certificate", status, msg)


def check_pages_settings():
    try:
        proc = subprocess.run(["gh", "api", "repos/{owner}/{repo}/pages"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as err:
        return [("Pages HTTPS setting", WARN, f"Could not run gh: {err}")]
    if proc.returncode != 0:
        return [("Pages HTTPS setting", WARN, "GitHub Pages settings could not be read")]
    data = json.loads(proc.stdout)
    out = []
    enforced = data.get("https_enforced")
    out.append(("Pages HTTPS setting", PASS if enforced else FAIL, "Enforce HTTPS is on" if enforced else "Enforce HTTPS is off"))
    state = (data.get("https_certificate") or {}).get("state")
    out.append(("Pages certificate state", PASS if state == "approved" else WARN, f"Certificate state is {state}"))
    verified = data.get("protected_domain_state")
    out.append(("Pages domain verified", PASS if verified == "verified" else WARN,
                "Custom domain is verified on the GitHub account" if verified == "verified" else f"Domain verification state is {verified}"))
    return out


def check_redirects():
    out = []
    for name, url, want_host in (("HTTP redirects to HTTPS", f"http://{HOST}/", HOST), ("www redirects to apex", f"https://{WWW_HOST}/", HOST)):
        status, headers, _ = http(url, follow=False)
        location = headers.get("Location", "") if headers else ""
        parsed = urllib.parse.urlparse(location)
        ok = status in (301, 302, 307, 308) and parsed.scheme == "https" and parsed.hostname == want_host
        out.append((name, PASS if ok else FAIL, f"{url} -> {status} {location}".strip() if not ok else f"{url} redirects ({status}) to {location}"))
    return out


def check_security_txt():
    if SECURITY_TXT_FILE:
        with open(SECURITY_TXT_FILE, encoding="utf-8") as f:
            text = f.read()
    else:
        status, text = get_text("/.well-known/security.txt")
        if status != 200:
            return [("security.txt", FAIL, f"/.well-known/security.txt returned {status}")]
    out = []
    contacts = re.findall(r"^Contact:\s*(\S+)", text, re.M)
    if not contacts:
        out.append(("security.txt contact", FAIL, "No Contact line"))
    elif SECURITY_CONTACT not in contacts:
        out.append(("security.txt contact", FAIL, f"Contact is {', '.join(contacts)}, expected {SECURITY_CONTACT}"))
    else:
        out.append(("security.txt contact", PASS, f"Contact is {SECURITY_CONTACT}"))
    m = re.search(r"^Expires:\s*(\S+)", text, re.M)
    if not m:
        out.append(("security.txt expiry", FAIL, "No Expires line"))
        return out
    expires = datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
    status, msg = by_days(days_until(expires), SECTXT_FAIL_DAYS, SECTXT_WARN_DAYS, f"security.txt expires {expires:%Y-%m-%d}")
    out.append(("security.txt expiry", status, msg))
    return out


def check_domain(domain):
    name = f"Domain expiry: {domain}"
    try:
        status, _, body = http(RDAP_URL + domain, headers={"accept": "application/rdap+json"})
        if status != 200:
            return (name, WARN, f"Registry lookup returned {status}")
        events = json.loads(body)["events"]
        date = next(e["eventDate"] for e in events if e["eventAction"] == "expiration")
        expires = datetime.fromisoformat(date.replace("Z", "+00:00"))
    except (StopIteration, KeyError, ValueError):
        return (name, WARN, "Registry reply had no expiration date")
    s, msg = by_days(days_until(expires), DOMAIN_FAIL_DAYS, DOMAIN_WARN_DAYS, f"{domain} registration expires {expires:%Y-%m-%d}")
    return (name, s, msg)


_doh_cache = {}


def doh(name, rtype):
    """DNS-over-HTTPS JSON query; Google first, Cloudflare as a fallback."""
    key = (name, rtype)
    if key not in _doh_cache:
        last = None
        for base, headers in DOH_SERVERS:
            try:
                url = f"{base}?name={urllib.parse.quote(name)}&type={rtype}&do=1"
                status, _, body = http(url, headers=headers)
                if status == 200:
                    _doh_cache[key] = json.loads(body)
                    break
                last = RuntimeError(f"{base} returned {status}")
            except (OSError, ValueError) as err:
                last = err
        else:
            raise last
    return _doh_cache[key]


def answers(name, rtype, code):
    return [a["data"] for a in doh(name, rtype).get("Answer", []) if a.get("type") == code]


def txt_value(data):
    parts = re.findall(r'"([^"]*)"', data)
    return "".join(parts) if parts else data


def caa_text(data):
    """Google returns `0 issue "x"`; Cloudflare returns hex (`\\# 22 00 05 ...`)."""
    if data.startswith("\\#"):
        raw = bytes.fromhex("".join(data.split()[2:]))
        return f'{raw[0]} {raw[2:2 + raw[1]].decode()} "{raw[2 + raw[1]:].decode()}"'
    return data


def check_dns():
    out = []
    caa = sorted(caa_text(d) for d in answers(HOST, "CAA", 257))
    out.append(("DNS: CAA", PASS if caa == [EXPECTED_CAA] else FAIL,
                f"CAA is {', '.join(caa)}" if caa else "No CAA record found"))
    ad = doh(HOST, "A").get("AD")
    out.append(("DNS: DNSSEC", PASS if ad else FAIL, "DNSSEC validates (AD flag set)" if ad else "DNSSEC did not validate (AD flag not set)"))
    spf = [txt_value(d) for d in answers(HOST, "TXT", 16) if txt_value(d).startswith("v=spf1")]
    out.append(("DNS: SPF", PASS if spf else FAIL, "SPF record present" if spf else "No SPF TXT record on the apex"))
    mx = sorted(d.split()[-1].rstrip(".").lower() for d in answers(HOST, "MX", 15))
    out.append(("DNS: MX", PASS if mx == [EXPECTED_MX] else FAIL,
                "No MX record found" if not mx else f"Mail goes to {', '.join(mx)}" + ("" if mx == [EXPECTED_MX] else f", expected {EXPECTED_MX}")))
    dmarc = [txt_value(d) for d in answers("_dmarc." + HOST, "TXT", 16) if txt_value(d).startswith("v=DMARC1")]
    if not dmarc:
        out.append(("DNS: DMARC", FAIL, "No DMARC record at _dmarc"))
    else:
        tags = dict(t.strip().split("=", 1) for t in dmarc[0].split(";") if "=" in t)
        policy = tags.get("p", "").lower()
        if policy not in ("quarantine", "reject"):
            out.append(("DNS: DMARC", WARN, f"DMARC policy is p={policy or 'missing'}, expected quarantine or reject"))
        elif not tags.get("rua"):
            out.append(("DNS: DMARC", WARN, f"DMARC policy is p={policy} but no rua reporting address is set"))
        else:
            out.append(("DNS: DMARC", PASS, f"DMARC policy is p={policy} with reports to {tags['rua']}"))
    cname = [d.rstrip(".").lower() for d in answers(WWW_HOST, "CNAME", 5)]
    out.append(("DNS: www CNAME", PASS if cname == [WWW_TARGET] else FAIL,
                f"www points to {cname[0]}" if cname else "www has no CNAME record"))
    return out


def check_security_meta():
    """Every page must carry exactly one CSP and one referrer meta tag, identical across pages."""
    csp_re = re.compile(r'<meta http-equiv="Content-Security-Policy" content="([^"]*)"', re.I)
    ref_re = re.compile(r'<meta name="referrer" content="([^"]*)"', re.I)
    pages = {path: page(path)[1] for path in PAGES}
    pages[MISSING_PATH] = page(MISSING_PATH)[1]  # the 404 page
    csps = {p: csp_re.findall(t) for p, t in pages.items()}
    refs = {p: ref_re.findall(t) for p, t in pages.items()}
    bad = [p for p in pages if len(csps[p]) != 1 or len(refs[p]) != 1]
    if bad:
        return ("Security meta tags", FAIL, "Not exactly one CSP and one referrer tag on: " + ", ".join(bad))
    if len({csps[p][0] for p in pages}) > 1 or len({refs[p][0] for p in pages}) > 1:
        return ("Security meta tags", FAIL, "The CSP or referrer tag differs between pages")
    csp = csps[PAGES[0]][0]
    if "unsafe-" in csp or "*" in csp or "script-src" in csp:
        return ("Security meta tags", FAIL, "The CSP was loosened (unsafe-, wildcard or script-src): " + csp)
    return ("Security meta tags", PASS, f"Same CSP and referrer tag on all {len(pages)} pages")


def check_personal_domains():
    """The other domains must forward to the main site over HTTPS only, with no plain-HTTP hop."""
    out = []
    for domain in (d for d in DOMAINS if d != HOST):
        name = f"Forwarding: {domain}"
        url, hops, plain = f"https://{domain}/", [], False
        for _ in range(5):
            status, headers, _ = http(url, follow=False)
            location = headers.get("Location", "") if headers else ""
            if status not in (301, 302, 307, 308) or not location:
                break
            url = urllib.parse.urljoin(url, location)
            hops.append(url)
            plain = plain or url.startswith("http://")
        final = urllib.parse.urlparse(url)
        if final.scheme != "https" or final.hostname != HOST:
            out.append((name, FAIL, f"Ends at {url}, expected https://{HOST}"))
        elif plain:
            out.append((name, WARN, "Redirect chain passes through plain HTTP: " + " -> ".join(hops)))
        else:
            out.append((name, PASS, f"Forwards to {url} over HTTPS only"))
    return out


def version_tuple(text):
    return tuple(int(n) for n in re.findall(r"\d+", text)[:3])


def release_steps(pinned, newer):
    """Describe newer releases by step from the one before: "1 minor and 2 patch releases behind"."""
    counts, prev = {"major": 0, "minor": 0, "patch": 0}, pinned
    for v in newer:
        counts["major" if v[0] > prev[0] else "minor" if v[1] > prev[1] else "patch"] += 1
        prev = v
    parts = [f"{n} {kind}" for kind, n in counts.items() if n]
    words = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    return f"{words} release{'s' if len(newer) > 1 else ''} behind"


def judge_tool(name, pinned, releases, advisories, now, lookup_error=""):
    """The tool-version policy, with no network access, so it can be tested offline.

    releases: (version, released) pairs of stable releases, in any order; for Node
    only its pinned major line. advisories: what is known to affect the pinned
    version, or None when the lookup failed (lookup_error says why).
    PASS when the pinned version is current, or every newer release is in the same
    major version and the oldest of them is under TOOL_BEHIND_DAYS old. WARN on a
    known advisory (whatever the age), a newer major version, or being behind for
    TOOL_BEHIND_DAYS or more, counted from the first newer release.
    """
    row = f"Tool: {name}"
    if pinned is None:
        return (row, WARN, f"Could not find the pinned version in {WORKFLOW_FILE}")
    p = version_tuple(pinned)
    newer = sorted((version_tuple(v), v, when) for v, when in releases if version_tuple(v) > p)
    if newer:
        age = (now - newer[0][2]).days
        status_text = f"Pinned {pinned}, {release_steps(p, [n[0] for n in newer])} (latest {newer[-1][1]}), oldest {age} day{'' if age == 1 else 's'}"
        if newer[-1][0][0] > p[0]:
            status, why = WARN, "a newer major version exists"
        elif age >= TOOL_BEHIND_DAYS:
            status, why = WARN, f"over the {TOOL_BEHIND_DAYS}-day limit"
        else:
            status, why = PASS, "within policy"
        msg = f"{status_text}: {why}"
    else:
        status, msg = PASS, f"{pinned} is the latest"
    if advisories:
        return (row, WARN, f"Pinned {pinned} is affected by {', '.join(advisories)}: update now. {msg}")
    if advisories is None:
        return (row, WARN, f"{msg}; the security advisory lookup failed" + (f": {lookup_error}" if lookup_error else ""))
    return (row, status, msg)


def github_headers():
    headers = {"accept": "application/vnd.github+json"}
    if os.environ.get("GH_TOKEN"):  # the workflow's token avoids the shared-runner rate limit
        headers["authorization"] = "Bearer " + os.environ["GH_TOKEN"]
    return headers


def get_json(url, headers=None, limit=2_000_000):
    status, _, body = http(url, headers=headers, limit=limit)
    if status != 200:
        raise RuntimeError(f"{url} returned {status}")
    return json.loads(body)


def utc(stamp):
    """An ISO date or timestamp as an aware UTC datetime; a bare date counts as midnight UTC."""
    when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def github_advisories(ecosystem, packages, version):
    """IDs of the reviewed and malware advisories in GitHub's database that affect any of packages at version."""
    found = []
    for package in packages:
        for kind in ("reviewed", "malware"):
            query = urllib.parse.urlencode({"ecosystem": ecosystem, "affects": f"{package}@{version}", "type": kind, "per_page": 100})
            for adv in get_json("https://api.github.com/advisories?" + query, github_headers()):
                label = f"{adv['ghsa_id']} ({adv.get('severity') or kind})"
                if not adv.get("withdrawn_at") and label not in found:
                    found.append(label)
    return found


def npm_releases(tool, pinned):
    """Stable npm releases with their publish dates. The full document is only read when behind:
    Playwright's is about 17 MB, because of its nightly builds."""
    latest = get_json(f"https://registry.npmjs.org/{tool}/latest")["version"]
    if version_tuple(latest) <= version_tuple(pinned):
        return []
    data = get_json(f"https://registry.npmjs.org/{tool}", limit=64_000_000)
    return [(v, utc(data["time"][v])) for v in data["versions"] if "-" not in v and v in data["time"]]


def lychee_releases():
    """lychee's GitHub releases; the repo also tags lychee-lib releases and a nightly build."""
    rels = get_json("https://api.github.com/repos/lycheeverse/lychee/releases?per_page=100", github_headers())
    return [(r["tag_name"][len("lychee-v"):], utc(r["published_at"])) for r in rels
            if r["tag_name"].startswith("lychee-v") and not r["prerelease"] and not r["draft"] and r.get("published_at")]


def check_tool_versions():
    """Dependabot cannot see tools pinned inside workflow text, so compare them with their releases.

    The policy is in judge_tool. Advisories come from GitHub's advisory database
    for the npm tools and lychee. Node's own release index marks security
    releases, so a newer security release in the pinned major line counts as an
    advisory for Node. Node is only compared within its pinned major line (an
    even-numbered LTS line is supported long after the next one comes out). Each
    tool is checked on its own, so one failed lookup costs only its own row.
    """
    with open(WORKFLOW_FILE, encoding="utf-8") as f:
        workflow = f.read()

    def pin(pattern):
        m = re.search(pattern, workflow)
        return m.group(1) if m else None

    def node():
        pinned = pin(r"NODE_VERSION:\s*(\d+\.\d+\.\d+)")
        if pinned is None:
            return pinned, [], []
        line = [r for r in get_json("https://nodejs.org/dist/index.json")
                if re.fullmatch(rf"v{version_tuple(pinned)[0]}\.\d+\.\d+", r["version"])]
        releases = [(r["version"][1:], utc(r["date"])) for r in line]
        security = [f"security release {r['version'][1:]}" for r in reversed(line)
                    if r.get("security") and version_tuple(r["version"]) > version_tuple(pinned)]
        return pinned, releases, security

    def npm(tool):
        pinned = pin(re.escape(tool) + r"@(\d+\.\d+\.\d+)")
        return pinned, (npm_releases(tool, pinned) if pinned else []), ("npm", [tool])

    def lychee():
        # The lychee binary and its lychee-lib crate are released together under the same version.
        pinned = pin(r"lycheeVersion:\s*v(\d+\.\d+\.\d+)")
        return pinned, (lychee_releases() if pinned else []), ("rust", ["lychee", "lychee-lib"])

    now = datetime.now(timezone.utc)
    out = []
    for name, lookup in (("Node", node), *[(t, lambda t=t: npm(t)) for t in ("html-validate", "pa11y-ci", "playwright")], ("lychee", lychee)):
        try:
            pinned, releases, advisories = lookup()
        except Exception as err:  # noqa: BLE001 - one tool's failed lookup must not hide the others
            out.append((f"Tool: {name}", WARN, f"Could not read its releases: {type(err).__name__}: {err}"))
            continue
        lookup_error = ""
        if isinstance(advisories, tuple):  # (ecosystem, packages): look them up in GitHub's database
            try:
                advisories = github_advisories(*advisories, pinned) if pinned else []
            except Exception as err:  # noqa: BLE001 - reported in the row
                advisories, lookup_error = None, f"{type(err).__name__}: {err}"
        out.append(judge_tool(name, pinned, releases, advisories, now, lookup_error))
    return out


def is_linkedin(url):
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return host == "linkedin.com" or host.endswith(".linkedin.com")


def check_external_links():
    """Each unique outside URL gets exactly one GET per run, however many pages link it.

    One request, no retry: the footer puts the LinkedIn link on every page, and a
    second request to a rate-limited site only makes the limit more likely.
    LinkedIn answers automated requests with 999 or 429, so both pass for it; a
    429 from any other host still warns.
    """
    link = re.compile(r'<a\b[^>]*?\bhref="(https://[^"]+)"', re.I)
    urls = set()
    for path in PAGES:
        for u in link.findall(page(path)[1]):
            u = urllib.parse.urldefrag(html.unescape(u)).url
            if urllib.parse.urlparse(u).hostname not in (HOST, WWW_HOST):
                urls.add(u)
    out = []
    for u in sorted(urls):
        name = "Link: " + u
        try:
            status, _, _ = http(u)
        except OSError as err:
            out.append((name, WARN, f"Could not connect: {getattr(err, 'reason', err)}"))
            continue
        if status in (429, 999) and is_linkedin(u):
            out.append((name, PASS, f"Returned {status}: LinkedIn blocks automated checks (expected)"))
        elif status < 400:
            out.append((name, PASS, f"Returned {status}"))
        else:
            out.append((name, WARN, f"Returned {status}"))
    return out


def run(label, func):
    """Run one check; any unexpected error becomes a WARN for that check."""
    try:
        result = func()
    except Exception as err:  # noqa: BLE001 - one broken check must not stop the run
        return [(label, WARN, f"Check could not run: {type(err).__name__}: {err}")]
    return result if isinstance(result, list) else [result]


def main():
    results = []
    for label, func in (
        ("Site", check_pages),
        ("Sitemap", check_sitemap),
        ("Live matches main", check_live_matches_main),
        ("Certificate", check_certificate),
        ("Pages settings", check_pages_settings),
        ("Redirects", check_redirects),
        ("Security meta", check_security_meta),
        ("Forwarding", check_personal_domains),
        ("Tool versions", check_tool_versions),
        ("security.txt", check_security_txt),
        *[(f"Domain {d}", lambda d=d: check_domain(d)) for d in DOMAINS],
        ("DNS", check_dns),
        ("External links", check_external_links),
    ):
        results.extend(run(label, func))

    fails = sum(r[1] == FAIL for r in results)
    warns = sum(r[1] == WARN for r in results)
    rows = ["| Check | Result | Details |", "| --- | --- | --- |"]
    for name, status, msg in results:
        shown = status if status == PASS else f"**{status}**"
        rows.append(f"| {name} | {shown} | {msg.replace('|', '/')} |".replace("\n", " "))
    table = "\n".join(rows)
    summary = f"{len(results)} checks: {len(results) - fails - warns} passed, {warns} warning(s), {fails} failure(s)."

    print(table + "\n\n" + summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(f"## Health check\n\n{table}\n\n{summary}\n")
    if os.environ.get("HC_REPORT"):
        with open(os.environ["HC_REPORT"], "w", encoding="utf-8") as f:
            f.write(f"{table}\n\n{summary}\n")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"fail_count={fails}\nwarn_count={warns}\n")
    return 1 if fails else 2 if warns else 0


if __name__ == "__main__":
    sys.exit(main())
