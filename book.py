"""
TAU Exact Sciences library study-room bot (schedule.tau.ac.il/scilib, Booked Scheduler).

Runs once a day from GitHub Actions. If today matches a slot in config.json, it books the
same slot for exactly 7 days from today, in the user's own account:
  * the hour HH:00-HH+1:00 opens for booking exactly one week before, at HH+1:00
    (the library's 7-day window is measured from the reservation's END time);
  * so it books the first hour the second it opens, then extends the same reservation
    by one hour each time the next hour opens (still one reservation, max 3 hours).

Credentials come only from environment variables (GitHub Secrets):
  TAU_EMAIL, TAU_PASSWORD  - library scheduler login
  NTFY_TOPIC (optional)    - ntfy.sh topic for phone notifications
  FORCE_WEEKDAY (optional) - for testing: pretend today is this weekday (0=Sunday)
  DRY_RUN=1 (optional)     - log in, check the schedule and report, but never book
"""

import datetime as dt
import email.utils
import json
import os
import re
import sys
import time
import urllib.request
from zoneinfo import ZoneInfo

IL = ZoneInfo("Asia/Jerusalem")
# The TAU libraries that run the same scheduler (Booked 3.8.3). rid values read from each
# scheduler's public view (Exact Sciences 3.12.2026, the others 20.12.2026).
#   small: rooms for groups up to `small_max`; large: rooms for bigger groups (tried second).
#   advance: how far ahead a slot opens (by its end time). Exact Sciences measured; the others
#   are from the library sites and are checked against the library's own answer at run time.
LIBS = {
    "scilib": {"he": "בספרייה למדעים מדויקים", "sid": 3, "advance_days": 7, "small_max": 4,
               "small": [(23, "Room 013"), (24, "Room 014"), (25, "Room 015"), (26, "Room 016"), (129, "Study Booth 1")],
               "large": [(28, "Room 018"), (29, "Room 019"), (125, "Room 108"), (126, "Room 109"), (127, "Room 110"), (128, "Room 111")]},
    "cenlib": {"he": "בספרייה המרכזית", "sid": 1, "advance_days": 7, "small_max": 4,
               "small": [(21, "Room 202"), (7, "Room 203"), (8, "Room 204"), (9, "Room 205"), (10, "Room 206"),
                         (11, "Room 207"), (12, "Room 208"), (13, "Room 209"), (14, "Room 210"), (15, "Room 214")],
               "large": [(1, "Room 001"), (2, "Room 002"), (3, "Room 003")]},
    "soclib": {"he": "בספרייה למדעי החברה", "sid": 3, "advance_days": 7, "small_max": 6, "big_can_use_small": True,
               "small": [(301, "Room 1"), (302, "Room 2"), (303, "Room 3"), (304, "Room 4"), (305, "Room 5"),
                         (306, "Room 6"), (309, "Room 9"), (310, "Room 10")],
               "large": [(307, "Room 7"), (308, "Room 8")]},
    "medlib": {"he": "בספרייה למדעי החיים ולרפואה", "sid": 1, "advance_days": 3, "small_max": 3, "big_can_use_small": True, "large_needs_big": True,
               "small": [(126, "Room 025"), (13, "Room 026"), (12, "Room 027"), (1, "Room 201"), (4, "Room 204"),
                         (6, "Room 206"), (7, "Room 207"), (8, "Room 209"), (9, "Room 210")],
               "large": [(2, "Room 202"), (3, "Room 203"), (5, "Room 205"), (10, "Room 211")]},
}
LIB_KEY = "scilib"
LIB = LIBS[LIB_KEY]
BASE = os.environ.get("BASE_URL", "https://schedule.tau.ac.il/scilib/Web")
SID = LIB["sid"]
ADVANCE = dt.timedelta(days=LIB["advance_days"])
MEASURED_ADVANCE = None      # what the library's own "too early" answer shows, once seen
ROOMS_SMALL = LIB["small"]
ROOMS_LARGE = LIB["large"]


def lib_of(cfg):
    key = str((cfg or {}).get("library") or "scilib")
    return key if key in LIBS else "scilib"


def use_library(cfg):
    """Point the bot at the library this person chose."""
    global LIB_KEY, LIB, BASE, SID, ADVANCE, ROOMS_SMALL, ROOMS_LARGE
    LIB_KEY = lib_of(cfg)
    LIB = LIBS[LIB_KEY]
    BASE = os.environ.get("BASE_URL") or f"https://schedule.tau.ac.il/{LIB_KEY}/Web"
    SID = LIB["sid"]
    ADVANCE = dt.timedelta(days=LIB["advance_days"])
    ROOMS_SMALL, ROOMS_LARGE = LIB["small"], LIB["large"]


def rooms_for(n):
    """Rooms to try, in order, named with the library (used as-is in the notifications)."""
    if n > LIB["small_max"]:   # big group: big rooms first; small ones only where they have no maximum
        rooms = LIB["large"] + (LIB["small"] if LIB.get("big_can_use_small") else [])
    else:                      # (medlib: the big rooms need at least 4 people)
        rooms = LIB["small"] + ([] if LIB.get("large_needs_big") else LIB["large"])
    return [(rid, f"{name} {LIB['he']}") for rid, name in rooms]
DAY_NAMES = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
HEB_DAYS = ["ראשון", "שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת"]

log_lines = []


def log(msg):
    stamp = dt.datetime.now(IL).strftime("%H:%M:%S")
    line = f"[{stamp}] {msg}"
    print(line, flush=True)
    log_lines.append(line)


FRIEND = os.environ.get("BOT_STYLE") == "friend"   # set by multi.py for friends who signed up on the site
FRIEND_READY = "הבוט של שחר המלך דואג לך לחדר, אין מה לדאוג הכל תקין."


SB_URL = "https://ptuwxpxpxccbjrkcsjcu.supabase.co"
SB_KEY = "sb_publishable_UHFitBeagw-oLZwp5fHDdw_sZsH0ALg"  # public key


def _rpc(name, payload):
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token or os.environ.get("DRY_RUN") == "1":
        return
    try:
        req = urllib.request.Request(f"{SB_URL}/rest/v1/rpc/{name}", data=json.dumps(dict(payload, p_token=token)).encode(),
                                     method="POST", headers={"apikey": SB_KEY, "Authorization": f"Bearer {SB_KEY}",
                                                             "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:   # the table on the site must never break a booking
        log(f"could not update the bookings table ({e})")


def record(day, req_start, req_end, got_start=None, got_end=None, room=None, ref=None, status="pending", note=None):
    """Write this booking's state to the site's table (what we asked for vs what the library holds)."""
    _rpc("bot_record_booking", {"p_person": os.environ.get("BOT_PERSON", "owner"), "p_day": str(day),
                                "p_req_start": req_start, "p_req_end": req_end, "p_got_start": got_start,
                                "p_got_end": got_end, "p_room": room.split(" ב")[0] if room else None,
                                "p_library": LIB_KEY, "p_ref": ref, "p_status": status, "p_note": note})


def notify(msg, topic=None):
    log("NOTIFY: " + msg)
    if not topic and FRIEND and os.environ.get("EXTEND_REF", "").strip():
        topic = os.environ.get("OWNER_NTFY", "").strip() or None   # manual runs for a friend report to the owner only
    topic = topic or os.environ.get("NTFY_TOPIC", "").strip()
    if topic:
        try:
            req = urllib.request.Request(
                f"https://ntfy.sh/{topic}", data=msg.encode("utf-8"),
                headers={"Title": "Library room bot".encode("utf-8")}, method="POST")
            urllib.request.urlopen(req, timeout=15)
        except Exception as e:  # never let a notification break the booking
            print(f"ntfy failed: {e}", flush=True)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(msg + "\n\n")


def sunday_weekday(d):
    """0=Sunday ... 6=Saturday."""
    return (d.weekday() + 1) % 7


def wait_until(t, label=""):
    while True:
        left = (t - dt.datetime.now(IL)).total_seconds()
        if left <= 0:
            return
        if label and left > 30:
            log(f"waiting {int(left)}s until {t.strftime('%H:%M:%S')} ({label})")
        time.sleep(min(left, 30) if left > 1 else left)


def body_text(page):
    try:
        return page.inner_text("body")
    except Exception:
        return ""


# ---------------------------------------------------------------- login
def on_login_page(page):
    return "index.php" in page.url or page.locator("input[type=password]").count() > 0


def logged_out(page):
    """True on the login page AND on read-only guest views (an expired session shows
    reservations/schedule read-only instead of redirecting to the login page)."""
    if on_login_page(page):
        return True
    try:
        return (page.locator("a[href*='logout']").count() == 0
                and page.get_by_text("My Account").count() == 0)
    except Exception:
        return False


def login(page):
    email = os.environ["TAU_EMAIL"]
    password = os.environ["TAU_PASSWORD"]
    page.goto(f"{BASE}/index.php", wait_until="domcontentloaded")
    page.wait_for_timeout(1000)
    if not on_login_page(page):
        return
    page.locator("input[type=password]").wait_for(timeout=20000)
    user_box = page.get_by_placeholder(re.compile("Username|Email", re.I))
    if user_box.count() == 0:
        user_box = page.locator("input[name=email], input[type=email], input[type=text]").first
    user_box.first.fill(email)
    page.locator("input[type=password]").first.fill(password)
    page.get_by_role("button", name=re.compile("Log In", re.I)).first.click()
    for _ in range(30):  # wait up to ~15s for the redirect after login
        page.wait_for_timeout(500)
        if "index.php" not in page.url and page.locator("input[type=password]").count() == 0:
            break
    if on_login_page(page):
        lines = [l.strip() for l in body_text(page).splitlines() if l.strip()]
        msg = [l for l in lines if re.search(r"incorrect|invalid|wrong|error|not|locked|fail", l, re.I)]
        raise RuntimeError("login failed - check TAU_EMAIL / TAU_PASSWORD. Site says: "
                           + (" | ".join(msg) or " | ".join(lines[:8]))[:300])
    log("logged in")


def goto(page, url):
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_timeout(800)
    if logged_out(page):
        log("session expired - logging in again")
        login(page)
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_timeout(800)
        if logged_out(page):
            raise RuntimeError("still logged out after logging in again")


# ---------------------------------------------------------------- schedule checks
def owner_name(page, rid, target):
    """Full name as the scheduler shows it (from the Owner field of a new-reservation form)."""
    goto(page, form_url(rid, target, 8, 9))
    for _ in range(30):  # the form fills in by script; wait up to ~15s
        page.wait_for_timeout(500)
        m = re.search(r"Owner\s*\n+\s*([^\n]+)", body_text(page))
        if m and m.group(1).strip() and "Begin" not in m.group(1):
            return m.group(1).strip()
    return None


def my_reservations_by_day(page, target, name):
    """Count reservations shown under `name` for each day of the target date's week."""
    sunday = target - dt.timedelta(days=sunday_weekday(target))
    goto(page, f"{BASE}/schedule.php?sd={sunday.isoformat()}")
    page.wait_for_timeout(3000)
    text = body_text(page)
    counts = {}
    pattern = re.compile(r"(Sunday|Monday|Tuesday|Wednesday|Thursday|Friday|Saturday),\s*(\d{1,2})/(\d{1,2})/(\d{2})")
    marks = list(pattern.finditer(text))
    for i, m in enumerate(marks):
        chunk = text[m.end(): marks[i + 1].start() if i + 1 < len(marks) else len(text)]
        a, b, y = int(m.group(2)), int(m.group(3)), 2000 + int(m.group(4))
        try:
            day = dt.date(y, a, b)          # US: month/day
        except ValueError:
            day = dt.date(y, b, a)          # some libraries show day/month
        counts[day] = chunk.count(name)
    return counts


# ---------------------------------------------------------------- booking
def form_url(rid, day, h1, h2):
    d = day.isoformat()
    return (f"{BASE}/reservation/?rid={rid}&sid={SID}&rd={d}"
            f"&sd={d}%20{h1:02d}%3A00%3A00&ed={d}%20{h2:02d}%3A00%3A00")


def read_result(page, timeout=20):
    """Wait for the scheduler's answer after Create/Update. Returns (kind, text)."""
    end = time.time() + timeout
    text = ""
    while time.time() < end:
        text = body_text(page)
        low = text.lower()
        if "successfully" in low:
            return "ok", text
        if any(w in low for w in ("conflict", "advance", "notice", "cannot", "not allowed",
                                   "error", "limit", "exceed", "maximum", "minimum")):
            return "fail", text
        time.sleep(0.4)
    return "unknown", text


def failure_kind(text):
    low = text.lower()
    if any(w in low for w in ("advance", "notice", "too far", "in the future")):
        return "early"
    if "conflict" in low:
        return "taken"
    if any(w in low for w in ("limit", "exceed", "maximum", "per week", "per day")):
        return "limit"
    return "other"


def short(text, n=300):
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    keep = [l for l in lines if re.search(r"conflict|advance|notice|cannot|error|limit|exceed|maximum|success|reference", l, re.I)]
    return (" | ".join(keep) or " | ".join(lines[-6:]))[:n]


def click_button(page, label):
    """Click the scheduler's Create/Update button (its name may include an icon glyph)."""
    cands = [page.locator(f"button:has-text('{label}'):visible"),
             page.get_by_role("button", name=re.compile(label, re.I)),
             page.locator(f"text={label}")]
    for c in cands:
        try:
            if c.count() > 0:
                c.first.click(timeout=5000)
                return
        except Exception:
            continue
    raise RuntimeError(f"could not find the {label} button")



# ---------------------------------------------------------------- fast submit
# The scheduler is a single-page app: Create/Update send one POST and get JSON back
# ({success, errors, referenceNumber, ...}). We click once a few seconds BEFORE the hour opens
# (the scheduler refuses it as too early), record that exact request, and then let the browser
# re-send it every 40 ms from just before the opening. The first copy that reaches the server
# after it opens wins; later copies are refused as conflicts, so nothing is booked twice.
SKIP_HEADERS = {"cookie", "content-length", "host", "origin", "referer", "user-agent", "connection",
                "accept-encoding", "priority"}
BURST_JS = r"""
async ([url, headers, body, startMs, endMs, stepMs, maxInFlight]) => {
  // maxInFlight: for an Update every request that lands after the opening succeeds and the library
  // emails the person each time (24.12: ~20 "Reservation updated" mails) - so keep only a few in the air.
  maxInFlight = maxInFlight || 1000;
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const kind = j => {
    const t = JSON.stringify((j && (j.errors || j.raw || j.err)) || '').toLowerCase();
    if (/later than|in advance|notice|in the future|too far|מאוחר מ|מראש/.test(t)) return 'retry';
    if (/conflict|התנגש|מתנגש|already reserved|not available/.test(t)) return 'taken';
    if (/limit|exceed|maximum|per week|per day|מגבל|חריג/.test(t)) return 'limit';
    return 'retry';
  };
  while (Date.now() < startMs) await sleep(Math.min(25, startMs - Date.now()));
  let result = null, last = null, stop = null, n = 0, firstOkAt = null, oks = 0, active = 0;
  const inflight = [];
  while (!result && !stop && Date.now() < endMs) {
    while (active >= maxInFlight && !result && !stop) await sleep(5);
    if (result || stop) break;
    n++; active++;
    const sent = Date.now();
    inflight.push(fetch(url, {method: 'POST', headers, body, credentials: 'include'})
      .then(r => r.text())
      .then(t => {
        let j; try { j = JSON.parse(t); } catch (e) { j = {raw: t.slice(0, 300)}; }
        for (const k of ['data', 'response']) if (j && j[k] && typeof j[k] === 'object' && 'success' in j[k]) j = j[k];
        if (j && j.success) { oks++; if (!result) { result = j; firstOkAt = sent; } }
        else { last = j; const k = kind(j); if (k !== 'retry' && !result) stop = k; }
      })
      .catch(e => { last = {err: String(e)}; })
      .finally(() => { active--; }));
    await sleep(stepMs);
  }
  await Promise.allSettled(inflight);
  return {result, last, stop, n, firstOkAt, oks};
}
"""


LAST_REQUEST = {}   # the last save request recorded by fast_submit (for moving to another room)


def send_once(page, url, headers, body):
    """Send one save request from the page; returns the unwrapped JSON answer (or {})."""
    now = time.time() * 1000
    r = page.evaluate(BURST_JS, [url, headers, body, now, now + 500, 5000, 1])
    return r.get("result") or r.get("last") or {}


def move_room(page, rooms, current_rid):
    """The next hour in our room was taken: move the whole (extended) reservation to another free room.
    Re-sends the recorded Update request with a different resourceIds. Returns (rid, name) or None."""
    if not LAST_REQUEST.get("body") or "action=update" not in LAST_REQUEST.get("url", ""):
        return None
    fields = dict(multipart_fields(LAST_REQUEST["body"]))
    old_json = fields.get("request")
    if not old_json:
        return None
    try:
        req = json.loads(old_json)
    except Exception:
        return None
    for rid, rname in rooms:
        if rid == current_rid:
            continue
        req["reservation"]["resourceIds"] = [rid]
        body = LAST_REQUEST["body"].replace(old_json, json.dumps(req, ensure_ascii=False, separators=(",", ":")))
        ans = send_once(page, LAST_REQUEST["url"], LAST_REQUEST["headers"], body)
        if ans.get("success"):
            log(f"moved the reservation to {rname}")
            return rid, rname
        log(f"move to {rname}: {classify(ans.get('errors'))}: {short(json.dumps(ans.get('errors') or ans, ensure_ascii=False))}")
    return None


def offset_from_answer(errors, t_answer):
    """Seconds to add to our clock to get the library server's clock.
    The 'too far in the future' answer names the latest bookable moment = server now + 7 days, e.g.
    "...latest date and time that can be reserved is 12/23/2026 12:34:47 PM" (Hebrew: 23/12/2026 12:34:47)."""
    t = json.dumps(errors, ensure_ascii=False)
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})\s+(\d{1,2}):(\d{2}):(\d{2})\s*([AP]M)?", t, re.I)
    if not m:
        return 0.0
    a, b, y, hh, mm, ss, ampm = m.groups()
    a, b, y, hh, mm, ss = int(a), int(b), int(y), int(hh), int(mm), int(ss)
    if ampm:                      # English: month/day, 12-hour clock
        month, day = a, b
        hh = hh % 12 + (12 if ampm.upper() == "PM" else 0)
    else:                         # Hebrew: day/month, 24-hour clock
        day, month = a, b
    try:
        latest = dt.datetime(y, month, day, hh, mm, ss, tzinfo=IL)
    except ValueError:
        return 0.0
    global MEASURED_ADVANCE
    seen = latest.timestamp() - t_answer                 # the window, on our clock (± a few s)
    adv = dt.timedelta(minutes=round(seen / 60))         # the library's setting is whole minutes
    if abs((adv - ADVANCE).total_seconds()) > 90:
        log(f"NOTE: this library opens slots {adv} ahead, not {ADVANCE} - adjusting")
        if not getattr(offset_from_answer, "told", False):
            offset_from_answer.told = True
            notify(f"🛠 לבעל הבוט: {LIB_KEY} פותחת חדרים {adv} מראש ולא {ADVANCE}. צריך לעדכן את LIBS בקוד.",
                   os.environ.get("OWNER_NTFY", "").strip() or None)
    MEASURED_ADVANCE = adv
    server_now = latest - adv + dt.timedelta(seconds=0.5)
    off = server_now.timestamp() - t_answer
    log(f"library clock offset {off:+.2f}s (from its answer)")
    return off if abs(off) < 300 else 0.0


def multipart_fields(body):
    """[(name, value)] of a multipart/form-data body (text fields only)."""
    out = []
    for part in re.split(r"\r?\n?-{2,}[\w-]+(?:--)?\r?\n", body):
        m = re.match(r'Content-Disposition: form-data; name="([^"]+)"[^\n]*\r?\n(?:[^\n]*\r?\n)*?\r?\n(.*)', part, re.S)
        if m:
            out.append((m.group(1), m.group(2).rstrip("\r\n")))
    return out


def unwrap(j):
    """The API wraps the scheduler's answer: {"success": true, "data": {"success": false, "errors": [...]}}."""
    for k in ("data", "response"):
        if isinstance(j, dict) and isinstance(j.get(k), dict) and "success" in j[k]:
            return j[k]
    return j


def classify(errors):
    t = json.dumps(errors, ensure_ascii=False).lower()
    # e.g. "cannot book later than 23/12/2026 12:29:47" = the hour isn't open yet
    if re.search(r"later than|in advance|notice|in the future|too far|מאוחר מ|מראש", t):
        return "early"
    if re.search(r"conflict|התנגש|מתנגש|already reserved|not available", t):
        return "taken"
    if re.search(r"limit|exceed|maximum|per week|per day|מגבל|חריג", t):
        return "limit"
    return "other"


def fix_end(body, want_end):
    """The form's end-time list sometimes doesn't reach the app (23.12: the Update went out with the
    OLD end, the library said 'success' and nothing changed). Rewrite the request's end to want_end.
    Returns (body, changed)."""
    fields = dict(multipart_fields(body or ""))
    old_json = fields.get("request")
    if not old_json:
        return body, False
    rq = json.loads(old_json)
    r = rq.get("reservation", {})
    start = dt.datetime.fromisoformat(str(r["start"]).replace("Z", "+00:00")).astimezone(IL)
    want = dt.datetime.combine(start.date(), dt.time(want_end, 0), IL).astimezone(dt.timezone.utc)
    want_iso = want.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    if r.get("end") == want_iso:
        return body, False
    log(f"fast path: the form sent end {r.get('end')}, fixing it to {want_iso}")
    r["end"] = want_iso
    return body.replace(old_json, json.dumps(rq, ensure_ascii=False, separators=(",", ":"))), True


def fast_submit(page, label, open_at, window_s=45, want_end=None):
    """Returns ("ok", ref) / ("taken"|"limit", text), or None to fall back to clicking.
    want_end (Update only): the end hour the request must carry."""
    try:  # the page is an app that renders after loading: wait until the button is really there
        page.locator(f"button:has-text('{label}')").first.wait_for(state="visible", timeout=30000)
    except Exception:
        pass
    t_click = open_at.timestamp() - 4             # first (recording) click: ~4 s before the opening
    while time.time() < t_click:
        time.sleep(min(1, max(0.0, t_click - time.time())))
    try:
        # the save call is POST .../Web/api/reservation.php?action=create (or update)
        with page.expect_response(lambda r: r.request.method == "POST" and "api/reservation.php" in r.url
                                  and re.search(r"action=(create|update)", r.url, re.I),
                                  timeout=20000) as info:
            click_button(page, label)
        resp = info.value
        t_answer = time.time()
        raw = resp.json()
        log("fast path: answer keys " + (", ".join(raw.keys()) if isinstance(raw, dict) else type(raw).__name__))
        j = unwrap(raw)
    except Exception as e:
        log(f"fast path: could not record the request ({e}) - falling back")
        try:
            page.screenshot(path="fast-fail.png", full_page=True)
            vis = page.locator("button:visible").all_inner_texts()
            log("fast path: visible buttons: " + " | ".join(t.strip()[:30] for t in vis[:25]))
            log("fast path: page text: " + short(body_text(page), 400))
        except Exception:
            pass
        return None
    if not isinstance(j, dict) or "success" not in j:
        log(f"fast path: unexpected answer {str(j)[:200]} - falling back")
        return None
    log(f"fast path: recorded {resp.request.url}")
    LAST_REQUEST.update(url=resp.request.url, body=resp.request.post_data or "",   # for move_room, also on 'taken'
                        headers={k: v for k, v in resp.request.headers.items()
                                 if k.lower() not in SKIP_HEADERS and not k.startswith(":")})
    try:  # structure only (keys and room/time fields), never personal values
        body = json.loads(resp.request.post_data or "{}")
        log("fast path: body keys " + ", ".join(sorted(body.keys())))
        for k, v in body.items():
            if re.search(r"resource|begin|end|start|date|reference|series", k, re.I):
                log(f"fast path: body {k} = {json.dumps(v)[:120]}")
    except Exception:
        fields = dict(multipart_fields(resp.request.post_data or ""))
        try:
            r = json.loads(fields.get("request", "{}")).get("reservation", {})
            log("fast path: reservation keys " + ", ".join(sorted(r.keys())))
            for k, v in r.items():
                if re.search(r"resource|start|end|begin|date|reference|schedule|series|update", k, re.I):
                    log(f"fast path: reservation {k} = {json.dumps(v)[:150]}")
        except Exception as e:
            log(f"fast path: could not read the request field ({e}); fields: {', '.join(fields)}")
    body_out, fixed = resp.request.post_data or "", False
    if want_end is not None:
        try:
            body_out, fixed = fix_end(body_out, want_end)
        except Exception as e:
            log(f"fast path: could not check the end in the request ({e})")
    if fixed:   # the first answer was about the wrong request: ignore it and send the right one
        first = classify(j.get("errors")) if not j.get("success") else "noop"
        off = offset_from_answer(j.get("errors"), t_answer) if first == "early" else 0.0
        t_open = open_at.timestamp() - off
        req = resp.request
        headers = {k: v for k, v in req.headers.items() if k.lower() not in SKIP_HEADERS and not k.startswith(":")}
        LAST_REQUEST.update(url=req.url, headers=headers, body=body_out)
        r = page.evaluate(BURST_JS, [req.url, headers, body_out,
                                     max(time.time(), t_open - 1.0) * 1000, (max(time.time(), t_open) + window_s) * 1000, 40, 2])
        if r.get("result"):
            log(f"fast path: corrected request accepted after {r['n']} tries ({r.get('oks')} accepted = mails to the person)")
            return "ok", str(r["result"].get("referenceNumber") or "")
        errs = (r.get("last") or {})
        text = short(json.dumps(errs.get("errors") or errs, ensure_ascii=False))
        log(f"fast path: corrected request: no success after {r.get('n')} tries; stop={r.get('stop')}; last={text}")
        return (r["stop"], text) if r.get("stop") in ("taken", "limit") else None
    if j.get("success") and j.get("referenceNumber"):
        # 21.12 an Update answered success 4 s before the opening yet changed nothing: keep its shape
        log("fast path: success answer " + re.sub(r'"(title|description|ownerName|email)":\s*"[^"]*"', r'"\1":"…"',
                                                  json.dumps(raw, ensure_ascii=False))[:500])
        return "ok", str(j.get("referenceNumber"))
    if j.get("success"):
        log(f"fast path: success without a reference number: {json.dumps(raw)[:300]} - falling back")
        return None
    first = classify(j.get("errors"))
    log(f"fast path: first click answered {first}: {short(json.dumps(j.get('errors'), ensure_ascii=False))}")
    if first in ("taken", "limit"):
        return first, short(json.dumps(j.get("errors"), ensure_ascii=False))
    t_open = open_at.timestamp() - offset_from_answer(j.get("errors"), t_answer)  # opening, on our clock
    req = resp.request
    headers = {k: v for k, v in req.headers.items() if k.lower() not in SKIP_HEADERS and not k.startswith(":")}
    LAST_REQUEST.update(url=req.url, headers=headers, body=req.post_data or "")
    in_air = 2 if label == "Update" else 1000      # a Create can't succeed twice (conflict); an Update can
    r = page.evaluate(BURST_JS, [req.url, headers, req.post_data,
                                 (t_open - 1.0) * 1000, (t_open + window_s) * 1000, 40, in_air])
    if r.get("result"):
        late = (r["firstOkAt"] / 1000 - t_open) if r.get("firstOkAt") else 0
        log(f"fast path: booked after {r['n']} tries, request sent {late:+.3f}s from the opening, "
            f"{r.get('oks')} accepted")
        return "ok", str(r["result"].get("referenceNumber") or "")
    errs = (r.get("last") or {})
    text = short(json.dumps(errs.get("errors") or errs, ensure_ascii=False))
    log(f"fast path: no success after {r.get('n')} tries; stop={r.get('stop')}; last={text}")
    if r.get("stop") in ("taken", "limit"):
        return r["stop"], text
    return None


def ensure_button(page, url, label, tries=3):
    """Open url and wait until the app has drawn the button; reload if it didn't."""
    for attempt in range(tries):
        goto(page, url)
        try:
            page.locator(f"button:has-text('{label}')").first.wait_for(state="visible", timeout=20000)
            return True
        except Exception:
            log(f"the {label} button did not appear (try {attempt + 1}): {short(body_text(page), 200)}")
    return False


def real_opening(open_at):
    """If the library's own answer showed a shorter window than we assumed, the real (later)
    opening time; else None."""
    if MEASURED_ADVANCE is None:
        return None
    shift = ADVANCE - MEASURED_ADVANCE
    if shift.total_seconds() <= 60 or shift > dt.timedelta(hours=8):
        return None
    later = open_at + shift
    return later if later > dt.datetime.now(IL) else None


def try_create(page, rid, day, h1, h2, title, open_at, dry):
    ensure_button(page, form_url(rid, day, h1, h2), "Create")
    page.wait_for_timeout(500)
    try:
        page.get_by_label("Title").first.fill(title)
    except Exception:
        pass
    if dry:
        wait_until(open_at)
        log(f"DRY_RUN: would click Create for rid={rid}")
        return "dry", ""
    fast = fast_submit(page, "Create", open_at)
    later = real_opening(open_at)
    if not fast and later:
        log(f"the library's window is shorter - the slot opens at {later:%d.%m %H:%M:%S}, waiting")
        ensure_button(page, form_url(rid, day, h1, h2), "Create")
        fast = fast_submit(page, "Create", later)
        open_at = later
    if fast:
        return fast
    goto(page, form_url(rid, day, h1, h2))     # fall back: plain clicking, as before
    page.wait_for_timeout(1000)
    try:
        page.get_by_label("Title").first.fill(title)
    except Exception:
        pass
    wait_until(open_at)
    deadline = time.time() + 180
    while True:
        click_button(page, "Create")
        kind, text = read_result(page)
        if kind == "ok":
            ref = re.search(r"reference number is\s*([A-Z0-9]+)", text, re.I)
            return "ok", ref.group(1) if ref else ""
        fk = failure_kind(text) if kind == "fail" else "other"
        log(f"rid={rid}: {fk}: {short(text)}")
        if fk == "early" and time.time() < deadline:
            time.sleep(5)
            goto(page, form_url(rid, day, h1, h2))
            page.wait_for_timeout(1000)
            try:
                page.get_by_label("Title").first.fill(title)
            except Exception:
                pass
            continue
        return fk, short(text)


def open_edit_page(page, url):
    """Open a reservation's edit form and return its end-time select (the only one that goes to 21:00)."""
    # The app sometimes sits on "Working..." for a while (21.12: two 10 s tries were not enough).
    for attempt in range(5):
        goto(page, url)
        sel = page.locator("select:has(option[value='21:00'])").first
        try:
            sel.wait_for(state="visible", timeout=25000)
            return sel
        except Exception:
            log(f"edit form not shown (attempt {attempt + 1}): {short(body_text(page), 200)}")
            if logged_out(page):
                login(page)
            else:
                page.wait_for_timeout(2000)
    raise RuntimeError("the reservation edit form did not open (no end-time list)")


def read_end(page, ref):
    """Read the reservation back from the library and return its real end hour (or None).
    Added 23.12: on 16.12 the library answered 'success' to an extension that did not stick."""
    url = f"{BASE}/reservation/?rn={ref}"
    for attempt in range(2):
        try:
            sel = open_edit_page(page, url)
            # the app fills the saved values in after the form shows: wait until the value stops changing
            prev, v = None, None
            for _ in range(8):
                page.wait_for_timeout(1500)
                v = sel.input_value()               # e.g. "17:00"
                if v and v == prev:
                    break
                prev = v
            m = re.match(r"(\d{1,2}):(\d{2})", v or "")
            if m and v == prev:
                return int(m.group(1))
            log(f"check: could not read a steady end time ({prev!r} / {v!r})")
        except Exception as e:
            log(f"check: reading {ref} failed ({e})")
    return None


def verify(page, ref, want_end):
    """True if the library holds the reservation until want_end; logs what it found."""
    got = read_end(page, ref)
    log(f"check: {ref} ends at {got}:00 in the library (expected {want_end}:00)")
    return got, (got is not None and got >= want_end)


def try_extend(page, ref, new_end, open_at, dry):
    url = f"{BASE}/reservation/?rn={ref}"
    if not dry:
        wait_until(open_at - dt.timedelta(seconds=90), "open edit page")  # fresh session right before
    end_select = open_edit_page(page, url)
    if dry:
        wait_until(open_at)
        log(f"DRY_RUN: would extend {ref} to {new_end:02d}:00")
        return "dry", ""
    try:
        page.locator("button:has-text('Update')").first.wait_for(state="visible", timeout=20000)
    except Exception:
        end_select = open_edit_page(page, url)
    end_select.select_option(f"{new_end:02d}:00")
    page.wait_for_timeout(800)              # the app may still be filling the form: make sure it stuck
    if end_select.input_value() != f"{new_end:02d}:00":
        log(f"end-time list did not keep {new_end}:00 ({end_select.input_value()!r}) - selecting again")
        end_select.select_option(f"{new_end:02d}:00")
    later = real_opening(open_at)          # known from the first hour already
    if later:
        open_at = later
        wait_until(open_at - dt.timedelta(seconds=90), "open edit page")
        end_select = open_edit_page(page, url)
        end_select.select_option(f"{new_end:02d}:00")
    fast = fast_submit(page, "Update", open_at, want_end=new_end)
    if fast:
        return fast[0], (fast[1] if fast[0] != "ok" else "")
    end_select = open_edit_page(page, url)       # fall back: plain clicking, as before
    wait_until(open_at)
    deadline = time.time() + 180
    while True:
        end_select.select_option(f"{new_end:02d}:00")
        click_button(page, "Update")
        kind, text = read_result(page)
        if kind == "ok":
            return "ok", ""
        fk = failure_kind(text) if kind == "fail" else "other"
        log(f"extend to {new_end}: {fk}: {short(text)}")
        if fk == "early" and time.time() < deadline:
            time.sleep(5)
            end_select = open_edit_page(page, url)
            continue
        return fk, short(text)


# ---------------------------------------------------------------- main
def load_config():
    """config.json, or the CONFIG_JSON environment variable (set by multi.py for friends)."""
    if os.environ.get("CONFIG_JSON", "").strip():
        return json.loads(os.environ["CONFIG_JSON"])
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json"), encoding="utf-8") as f:
        return json.load(f)


def main():
    cfg = load_config()
    use_library(cfg)
    dry = os.environ.get("DRY_RUN") == "1"
    now = dt.datetime.now(IL)
    today = now.date()
    target = today + ADVANCE
    wd = int(os.environ["FORCE_WEEKDAY"]) if os.environ.get("FORCE_WEEKDAY", "").strip() else sunday_weekday(target)
    slot = next((s for s in cfg["slots"] if s["weekday"] == wd), None)
    log(f"library {LIB_KEY} ({BASE}), slots open {ADVANCE.days} days ahead")
    if not slot:
        log(f"no slot for weekday {wd} - nothing to do")
        return 0
    if os.environ.get("FORCE_WEEKDAY", "").strip():
        target = today + dt.timedelta(days=(wd - sunday_weekday(today)) % 7 or 7)
    if target > dt.date.fromisoformat(cfg["end_date"]):
        notify(f"השריון הקבוע הסתיים (תאריך סיום {cfg['end_date']}). אפשר לכבות את ה-workflow.")
        return 0
    start, end = int(slot["start"]), int(slot["end"])
    n = int(cfg.get("group_size", 3))
    rooms = rooms_for(n)
    title = f"חדר לימוד – קבוצה של {n}"
    day_txt = f"יום {HEB_DAYS[sunday_weekday(target)]} {target.day}.{target.month}"
    log(f"target {target} {start}:00-{end}:00, group {n}, dry={dry}")

    opens = [dt.datetime.combine(today, dt.time(h + 1, 0, 0), IL) for h in range(start, end)]
    if os.environ.get("FORCE_WEEKDAY", "").strip() and dry:
        opens = [dt.datetime.now(IL)] * len(opens)  # test run: don't wait

    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(locale="en-US", timezone_id="Asia/Jerusalem")
        page.set_default_timeout(30000)
        try:
            login(page)
            name = owner_name(page, rooms[0][0], target)
            log(f"owner name on the scheduler: {name!r}")
            if name:
                counts = my_reservations_by_day(page, target, name)
                log(f"my reservations that week: { {str(k): v for k, v in counts.items()} }")
                if counts.get(target, 0) > 0:
                    notify(f"ℹ️ כבר יש לך חדר ב{day_txt}, לא הזמנתי עוד אחד.")
                    return 0
                if sum(counts.values()) >= 2:
                    notify(f"ℹ️ כבר יש לך 2 הזמנות בשבוע של {day_txt} (המגבלה של הספרייה), דילגתי.")
                    record(target, start, end, status="skipped", note="כבר 2 הזמנות באותו שבוע")
                    return 0
            if not dry:
                record(target, start, end, status="pending", note="מחכה לפתיחה")

            # 0) "all good" notice ~15 minutes before the slot opens
            if not dry:
                wait_until(opens[0] - dt.timedelta(minutes=15), "ready notice")
                goto(page, f"{BASE}/schedule.php")  # re-checks the login, logs in again if needed
            notify(FRIEND_READY if FRIEND else "הכל תקין המלך, תכף אני אנסה לשמור לך חדר בספריה שתוכל ללמוד בפנאן")

            # 1) first hour, the second it opens
            ref, room = None, None
            for rid, rname in rooms:
                res, info = try_create(page, rid, target, start, start + 1, title, opens[0], dry)
                if res in ("ok", "dry"):
                    ref, room, room_rid = info, rname, rid
                    break
                if res == "limit":
                    notify(f"❌ המערכת סירבה בגלל מגבלה: {info}")
                    record(target, start, end, status="failed", note="מגבלה של הספרייה")
                    return 1
            if dry:
                notify(f"🧪 בדיקה (DRY_RUN) עברה: התחברתי, קראתי את הלוח, והייתי מזמין {day_txt} {start}:00-{end}:00.")
                return 0
            if not ref:
                notify(f"❌ נתפס לפני: אין חדר פנוי ל{day_txt} {start}:00-{start+1}:00.")
                record(target, start, end, status="failed", note="כל החדרים תפוסים")
                return 0
            log(f"booked {room} ref {ref}")
            got, ok = verify(page, ref, start + 1)
            if got is None:
                notify(f"⚠️ ההזמנה {ref} נשמרה, אבל לא הצלחתי לקרוא אותה בחזרה מהספרייה לבדיקה. כדאי להציץ באתר.")
            record(target, start, end, start, got or start + 1, room, ref,
                   "booked" if (got or start + 1) >= end else "partial", "מאריך כל שעה" if end > start + 1 else None)
            if FRIEND:   # 24.12 friends got too many messages: now at most 3 (ready, first hour, final)
                if end > start + 1:
                    notify(f"הבוט של שחר דואג לך, שמרתי {room} ל{day_txt} {start}:00-{start+1}:00. "
                           f"אאריך עד {end}:00 ואשלח הודעה אחת בסוף.")
            else:
                notify(f"✅ שמרתי {room} ל{day_txt} {start}:00-{start+1}:00 (אסמכתא {ref}). עכשיו אאריך כל שעה עד {end}:00.")
            booked_end = start + 1

            # 2) extend hour by hour
            moved_note = ""
            for i, h in enumerate(range(start + 1, end), start=1):
                if not FRIEND:
                    ready_notice(page, opens[i], h + 1)
                res, info = try_extend(page, ref, h + 1, opens[i], dry)
                if res == "taken":
                    moved = move_room(page, rooms, room_rid)
                    if moved:
                        room_rid, new_room = moved
                        if FRIEND:
                            moved_note = f" (החדר הקודם נתפס, אז העברתי את ההזמנה לחדר הזה)"
                        else:
                            notify(f"🔁 {room} נתפס לשעה {h}:00, אז העברתי את כל ההזמנה ל{new_room} ({start}:00-{h+1}:00).")
                        room, res = new_room, "ok"
                if res == "ok":                        # check that the library really holds it
                    got, ok = verify(page, ref, h + 1)
                    tries = 0
                    while got is not None and not ok and tries < 3:
                        tries += 1
                        log(f"check: the library still ends at {got}:00 - extending again (try {tries})")
                        res, info = try_extend(page, ref, h + 1, dt.datetime.now(IL), dry)
                        if res == "taken":
                            moved = move_room(page, rooms, room_rid)
                            if moved:
                                room_rid, room = moved
                                res = "ok"
                        got, ok = verify(page, ref, h + 1)
                    if got is not None and not ok:
                        res, info = "unverified", f"הספרייה מראה שההזמנה עדיין עד {got}:00"
                        booked_end = max(start + 1, got)
                if res == "ok":
                    booked_end = h + 1
                    log(f"extended to {booked_end}:00")
                else:
                    if FRIEND:
                        moved_note += f" השעה {h}:00-{h+1}:00 כבר הייתה תפוסה בכל החדרים, אז ההזמנה עד {booked_end}:00."
                        log(f"extension to {h+1} failed: {info}")
                    else:
                        notify(f"⚠️ לא הצלחתי להאריך לשעה {h}:00-{h+1}:00 ({info}). ההזמנה נשארת עד {booked_end}:00.")
                    break

            # 3) final check: read the reservation once more, and report only what the library holds
            got, ok = verify(page, ref, booked_end)
            if got is not None and got != booked_end:
                log(f"check: final end differs ({got} vs {booked_end}) - reporting the library's value")
                booked_end = got
            checked = " ✔️ נבדק מול אתר הספרייה." if got is not None else " (לא הצלחתי לבדוק מול אתר הספרייה, כדאי להציץ.)"
            record(target, start, end, start, booked_end, room, ref, "booked" if booked_end >= end else "partial",
                   None if booked_end >= end else "השעות האחרונות נתפסו" if got is not None else "לא נבדק מול הספרייה")

            if FRIEND:
                notify(f"איזה מזל שיש את הבוט של שחר המלך! החדר {room} שמור ל{day_txt} לשעות {start}:00-{booked_end}:00 (אסמכתא {ref}).{moved_note} להגיע תוך 20 דקות מתחילת ההזמנה.{checked}")
            else:
                notify(f"✅ שוריין: {room}, {day_txt}, {start}:00-{booked_end}:00 (אסמכתא {ref}). להגיע תוך 20 דקות מתחילת ההזמנה.{checked}")
            return 0
        except Exception as e:
            notify(f"❌ הבוט נתקע: {e}")
            try:
                page.screenshot(path="error.png", full_page=True)
            except Exception:
                pass
            return 1
        finally:
            browser.close()


def ready_notice(page, at, new_end):
    """'All good' notice ~15 minutes before an extension (re-checks the login first)."""
    wait_until(at - dt.timedelta(minutes=15), "extend ready notice")
    goto(page, f"{BASE}/schedule.php")  # logs in again if the session expired
    if logged_out(page):
        raise RuntimeError("could not log in before the extension")
    notify(FRIEND_READY if FRIEND else f"הכל תקין המלך, עוד רבע שעה אני מאריך לך את החדר עד {new_end}:00")


def delete_reservation(page, ref):
    """Delete one reservation through its edit page (More -> Delete -> confirm), then check it is gone."""
    url = f"{BASE}/reservation/?rn={ref}"
    open_edit_page(page, url)
    page.wait_for_timeout(1500)
    seen = []
    page.on("request", lambda r: seen.append(f"{r.method} {r.url}") if "api/" in r.url and r.method == "POST" else None)
    btn = page.locator("button:visible", has_text=re.compile(r"^\s*Delete\s*$", re.I))
    if not btn.count():
        more = page.locator("button:visible", has_text=re.compile(r"More", re.I))
        if more.count():
            more.first.click()
            page.wait_for_timeout(800)
        btn = page.locator(":is(button,a,li,[role=menuitem]):visible", has_text=re.compile(r"^\s*Delete\s*$", re.I))
    if not btn.count():
        log("delete: buttons seen: " + " | ".join(t.strip()[:25] for t in page.locator("button:visible").all_inner_texts()[:30]))
        raise RuntimeError("no Delete button on the reservation page")
    btn.first.click()
    page.wait_for_timeout(1500)
    confirm = page.locator(".modal:visible button:visible, [role=dialog]:visible button:visible",
                           has_text=re.compile(r"Delete|Yes|OK|Confirm", re.I))
    if confirm.count():
        confirm.last.click()
    page.wait_for_timeout(4000)
    log("delete: requests " + " ; ".join(seen[:5]))
    log("delete: page now: " + short(body_text(page), 200))
    try:
        got = read_end(page, ref)
    except Exception:
        got = None
    gone = got is None
    msg = f"🗑 מחקתי את ההזמנה {ref}." if gone else f"⚠️ ניסיתי למחוק את {ref} אבל היא עדיין באתר (עד {got}:00)."
    notify(msg, os.environ.get("OWNER_NTFY", "").strip() or None)
    if gone:
        _rpc("bot_update_ref", {"p_ref": ref, "p_got_end": None, "p_room": None, "p_deleted": True})
    return 0 if gone else 1


def extend_only():
    """Manual run: extend an existing reservation (EXTEND_REF) to EXTEND_TO:00, the second that hour opens today."""
    ref = os.environ["EXTEND_REF"].strip()
    if os.environ.get("EXTEND_TO", "").strip().lower() == "check":   # only read the reservation back
        use_library(load_config())
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(locale="en-US", timezone_id="Asia/Jerusalem")
            page.set_default_timeout(30000)
            try:
                login(page)
                got = read_end(page, ref)
                notify(f"🔎 בדיקה: ההזמנה {ref} מסתיימת באתר הספרייה ב-{got}:00." if got is not None
                       else f"🔎 בדיקה: לא הצלחתי לקרוא את ההזמנה {ref}.",
                       os.environ.get("OWNER_NTFY", "").strip() or None)   # a check goes to the owner only
                if got is not None:      # keep the site's table in line with what the library holds
                    _rpc("bot_update_ref", {"p_ref": ref, "p_got_end": got, "p_room": None, "p_deleted": False})
                return 0 if got is not None else 1
            finally:
                browser.close()
    if os.environ.get("EXTEND_TO", "").strip().lower() == "delete":   # delete one reservation (owner's say-so)
        use_library(load_config())
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(locale="en-US", timezone_id="Asia/Jerusalem")
            page.set_default_timeout(30000)
            page.on("dialog", lambda d: d.accept())
            try:
                login(page)
                return delete_reservation(page, ref)
            except Exception as e:
                notify(f"❌ מחיקת {ref} נכשלה: {e}", os.environ.get("OWNER_NTFY", "").strip() or None)
                page.screenshot(path="error.png", full_page=True)
                return 1
            finally:
                browser.close()
    to = int(os.environ["EXTEND_TO"])
    use_library(load_config())
    now = dt.datetime.now(IL)
    # Hours already open are extended at once, the rest the second each one opens.
    steps = sorted({min(to, now.hour)} | set(range(now.hour + 1, to + 1))) if now.hour < to else [to]
    steps = [h for h in steps if h <= to]
    dry = os.environ.get("DRY_RUN") == "1"
    at = dt.datetime.combine(now.date(), dt.time(steps[0], 0, 0), IL)
    if dry:
        at = dt.datetime.now(IL)  # test run: open the edit form now, never click Update
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(locale="en-US", timezone_id="Asia/Jerusalem")
        page.set_default_timeout(30000)
        try:
            login(page)
            if dry:
                res, info = try_extend(page, ref, to, at, dry)
                notify(f"🧪 בדיקה עברה: התחברתי ופתחתי את טופס העריכה של {ref}, ורשימת שעת הסיום נמצאה.")
                return 0
            cur = read_end(page, ref)              # go one hour at a time from where it really ends
            if cur is not None:
                steps = list(range(cur + 1, to + 1))
                log(f"{ref} ends at {cur}:00 now; extending through {steps}")
                if not steps:
                    notify(f"ℹ️ ההזמנה {ref} כבר עד {cur}:00.", os.environ.get("OWNER_NTFY", "").strip() or None)
                    return 0
            new_room = None
            for h in steps:
                at = max(dt.datetime.combine(now.date(), dt.time(h, 0, 0), IL), dt.datetime.now(IL))
                if at > dt.datetime.now(IL) + dt.timedelta(minutes=16):
                    ready_notice(page, at, h)
                res, info = try_extend(page, ref, h, at, dry)
                if res == "taken":            # someone took the next hour here: move everything to a free room
                    try:
                        cur = json.loads(dict(multipart_fields(LAST_REQUEST.get("body", ""))).get("request", "{}"))["reservation"]["resourceIds"][0]
                    except Exception:
                        cur = None
                    moved = move_room(page, rooms_for(int(load_config().get("group_size", 4))), cur)
                    if moved:
                        new_room = moved[1].split(" ב")[0]
                        notify(f"🔁 החדר נתפס לשעה {h-1}:00, אז העברתי את כל ההזמנה {ref} ל{moved[1]} (עד {h}:00).")
                        res = "ok"
                if res == "ok":
                    got, ok = verify(page, ref, h)
                    if got is not None and not ok:
                        res, info = "unverified", f"הספרייה מראה שההזמנה עדיין עד {got}:00"
                if res != "ok":
                    notify(f"⚠️ לא הצלחתי להאריך את {ref} עד {h}:00 ({info}).")
                    return 1
                notify(f"✅ הארכתי את ההזמנה {ref} עד {h}:00. ✔️ נבדק מול אתר הספרייה.")
                _rpc("bot_update_ref", {"p_ref": ref, "p_got_end": h, "p_room": new_room, "p_deleted": False})
            return 0
        except Exception as e:
            notify(f"❌ הבוט נתקע בהארכה: {e}")
            try:
                page.screenshot(path="error.png", full_page=True)
            except Exception:
                pass
            return 1
        finally:
            browser.close()


def test_burst():
    """TEST_BURST=1: try the fast path for a date 3 weeks ahead, which the scheduler always refuses.
    Checks recording + re-sending + reading the answers without booking anything."""
    from playwright.sync_api import sync_playwright
    use_library(load_config())
    day = dt.datetime.now(IL).date() + dt.timedelta(days=21)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(locale="en-US", timezone_id="Asia/Jerusalem")
        page.set_default_timeout(30000)
        try:
            login(page)
            goto(page, form_url(ROOMS_SMALL[0][0], day, 8, 9))
            page.wait_for_timeout(1500)
            res = fast_submit(page, "Create", dt.datetime.now(IL) + dt.timedelta(seconds=8), window_s=3)
            notify(f"🧪 בדיקת מהירות: {res!r} (צפוי None או סירוב, כי {day} רחוק מדי). פרטים בלוג.")
            return 0
        except Exception as e:
            notify(f"❌ בדיקת מהירות נכשלה: {e}")
            return 1
        finally:
            browser.close()


def check_due():
    """Cheap pre-check run every hour: is today's first opening within the next ~75 minutes?"""
    cfg = load_config()
    use_library(cfg)
    now = dt.datetime.now(IL)
    forced = os.environ.get("FORCE_WEEKDAY", "").strip()
    wd = int(forced) if forced else sunday_weekday(now.date() + ADVANCE)
    slot = next((s for s in cfg["slots"] if s["weekday"] == wd), None)
    due = False
    if os.environ.get("EXTEND_REF", "").strip():
        due = True
    elif forced:
        due = slot is not None
    elif slot and now.date() + ADVANCE <= dt.date.fromisoformat(cfg["end_date"]):
        first_open = dt.datetime.combine(now.date(), dt.time(int(slot["start"]) + 1, 0), IL)
        delta_min = (first_open - now).total_seconds() / 60
        due = -10 < delta_min <= 170  # GitHub cron is unreliable: start up to ~3h early and wait
    print(f"weekday={wd} slot={slot} due={due}")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"due={'true' if due else 'false'}\n")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--check":
        check_due()
        sys.exit(0)
    if os.environ.get("TEST_BURST", "").strip() == "1":
        sys.exit(test_burst())
    if os.environ.get("EXTEND_REF", "").strip():
        sys.exit(extend_only())
    sys.exit(main())
