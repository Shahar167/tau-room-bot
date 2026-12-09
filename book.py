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
import json
import os
import re
import sys
import time
import urllib.request
from zoneinfo import ZoneInfo

IL = ZoneInfo("Asia/Jerusalem")
BASE = os.environ.get("BASE_URL", "https://schedule.tau.ac.il/scilib/Web")
SID = 3
# Rooms in the order we try them. rid values read from the scheduler on 3.12.2026.
ROOMS_SMALL = [(23, "Room 013"), (24, "Room 014"), (25, "Room 015"), (26, "Room 016"),
               (129, "Study Booth 1")]
ROOMS_LARGE = [(28, "Room 018"), (29, "Room 019"), (125, "Room 108"), (126, "Room 109"),
               (127, "Room 110"), (128, "Room 111")]
DAY_NAMES = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
HEB_DAYS = ["ראשון", "שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת"]

log_lines = []


def log(msg):
    stamp = dt.datetime.now(IL).strftime("%H:%M:%S")
    line = f"[{stamp}] {msg}"
    print(line, flush=True)
    log_lines.append(line)


def notify(msg):
    log("NOTIFY: " + msg)
    topic = os.environ.get("NTFY_TOPIC", "").strip()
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
    if on_login_page(page):
        log("session expired - logging in again")
        login(page)
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_timeout(800)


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
        day = dt.date(2000 + int(m.group(4)), int(m.group(2)), int(m.group(3)))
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


def try_create(page, rid, day, h1, h2, title, open_at, dry):
    goto(page, form_url(rid, day, h1, h2))
    page.wait_for_timeout(1500)
    try:
        page.get_by_label("Title").first.fill(title)
    except Exception:
        pass
    wait_until(open_at)
    if dry:
        log(f"DRY_RUN: would click Create for rid={rid}")
        return "dry", ""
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


def try_extend(page, ref, new_end, open_at, dry):
    url = f"{BASE}/reservation/?rn={ref}"
    goto(page, url)
    page.wait_for_timeout(1500)
    end_select = page.locator("select:has(option[value='21:00'])").first
    wait_until(open_at)
    if dry:
        log(f"DRY_RUN: would extend {ref} to {new_end:02d}:00")
        return "dry", ""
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
            goto(page, url)
            page.wait_for_timeout(1000)
            end_select = page.locator("select:has(option[value='21:00'])").first
            continue
        return fk, short(text)


# ---------------------------------------------------------------- main
def main():
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    dry = os.environ.get("DRY_RUN") == "1"
    now = dt.datetime.now(IL)
    today = now.date()
    wd = int(os.environ["FORCE_WEEKDAY"]) if os.environ.get("FORCE_WEEKDAY", "").strip() else sunday_weekday(today)
    slot = next((s for s in cfg["slots"] if s["weekday"] == wd), None)
    if not slot:
        log(f"no slot for weekday {wd} - nothing to do")
        return 0
    target = today + dt.timedelta(days=7)
    if os.environ.get("FORCE_WEEKDAY", "").strip():
        target = today + dt.timedelta(days=(wd - sunday_weekday(today)) % 7 or 7)
    if target > dt.date.fromisoformat(cfg["end_date"]):
        notify(f"השריון הקבוע הסתיים (תאריך סיום {cfg['end_date']}). אפשר לכבות את ה-workflow.")
        return 0
    start, end = int(slot["start"]), int(slot["end"])
    n = int(cfg.get("group_size", 3))
    rooms = ROOMS_LARGE if n >= 5 else ROOMS_SMALL + ROOMS_LARGE
    title = f"חדר לימוד – קבוצה של {n}"
    day_txt = f"יום {HEB_DAYS[sunday_weekday(target)]} {target.day}.{target.month}"
    log(f"target {target} {start}:00-{end}:00, group {n}, dry={dry}")

    opens = [dt.datetime.combine(today, dt.time(h + 1, 0, 2), IL) for h in range(start, end)]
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
                    return 0

            # 0) "all good" notice ~15 minutes before the slot opens
            if not dry:
                wait_until(opens[0] - dt.timedelta(minutes=15), "ready notice")
                goto(page, f"{BASE}/schedule.php")  # re-checks the login, logs in again if needed
            notify("הכל תקין המלך, תכף אני אנסה לשמור לך חדר בספריה שתוכל ללמוד בפנאן")

            # 1) first hour, the second it opens
            ref, room = None, None
            for rid, rname in rooms:
                res, info = try_create(page, rid, target, start, start + 1, title, opens[0], dry)
                if res in ("ok", "dry"):
                    ref, room = info, rname
                    break
                if res == "limit":
                    notify(f"❌ המערכת סירבה בגלל מגבלה: {info}")
                    return 1
            if dry:
                notify(f"🧪 בדיקה (DRY_RUN) עברה: התחברתי, קראתי את הלוח, והייתי מזמין {day_txt} {start}:00-{end}:00.")
                return 0
            if not ref:
                notify(f"❌ נתפס לפני: אין חדר פנוי ל{day_txt} {start}:00-{start+1}:00.")
                return 0
            log(f"booked {room} ref {ref}")
            booked_end = start + 1

            # 2) extend hour by hour
            for i, h in enumerate(range(start + 1, end), start=1):
                res, info = try_extend(page, ref, h + 1, opens[i], dry)
                if res == "ok":
                    booked_end = h + 1
                    log(f"extended to {booked_end}:00")
                else:
                    notify(f"⚠️ השעה {h}:00-{h+1}:00 נתפסה לפני ({info}). ההזמנה נשארת עד {booked_end}:00.")
                    break

            notify(f"✅ שוריין: {room}, {day_txt}, {start}:00-{booked_end}:00 (אסמכתא {ref}). להגיע תוך 20 דקות מתחילת ההזמנה.")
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


def extend_only():
    """Manual run: extend an existing reservation (EXTEND_REF) to EXTEND_TO:00, the second that hour opens today."""
    ref = os.environ["EXTEND_REF"].strip()
    to = int(os.environ["EXTEND_TO"])
    at = dt.datetime.combine(dt.datetime.now(IL).date(), dt.time(to, 0, 2), IL)
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(locale="en-US", timezone_id="Asia/Jerusalem")
        page.set_default_timeout(30000)
        try:
            login(page)
            wait_until(at - dt.timedelta(minutes=2), "extension")
            res, info = try_extend(page, ref, to, at, False)
            if res == "ok":
                notify(f"✅ הארכתי את ההזמנה {ref} עד {to}:00.")
                return 0
            notify(f"⚠️ לא הצלחתי להאריך את {ref} עד {to}:00 ({info}).")
            return 1
        except Exception as e:
            notify(f"❌ הבוט נתקע בהארכה: {e}")
            return 1
        finally:
            browser.close()


def check_due():
    """Cheap pre-check run every hour: is today's first opening within the next ~75 minutes?"""
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    now = dt.datetime.now(IL)
    forced = os.environ.get("FORCE_WEEKDAY", "").strip()
    wd = int(forced) if forced else sunday_weekday(now.date())
    slot = next((s for s in cfg["slots"] if s["weekday"] == wd), None)
    due = False
    if os.environ.get("EXTEND_REF", "").strip():
        due = True
    elif forced:
        due = slot is not None
    elif slot and now.date() + dt.timedelta(days=7) <= dt.date.fromisoformat(cfg["end_date"]):
        first_open = dt.datetime.combine(now.date(), dt.time(int(slot["start"]) + 1, 0), IL)
        delta_min = (first_open - now).total_seconds() / 60
        due = -10 < delta_min <= 75
    print(f"weekday={wd} slot={slot} due={due}")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"due={'true' if due else 'false'}\n")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--check":
        check_due()
        sys.exit(0)
    if os.environ.get("EXTEND_REF", "").strip():
        sys.exit(extend_only())
    sys.exit(main())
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
import json
import os
import re
import sys
import time
import urllib.request
from zoneinfo import ZoneInfo

IL = ZoneInfo("Asia/Jerusalem")
BASE = os.environ.get("BASE_URL", "https://schedule.tau.ac.il/scilib/Web")
SID = 3
# Rooms in the order we try them. rid values read from the scheduler on 3.12.2026.
ROOMS_SMALL = [(23, "Room 013"), (24, "Room 014"), (25, "Room 015"), (26, "Room 016"),
               (129, "Study Booth 1")]
ROOMS_LARGE = [(28, "Room 018"), (29, "Room 019"), (125, "Room 108"), (126, "Room 109"),
               (127, "Room 110"), (128, "Room 111")]
DAY_NAMES = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
HEB_DAYS = ["ראשון", "שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת"]

log_lines = []


def log(msg):
    stamp = dt.datetime.now(IL).strftime("%H:%M:%S")
    line = f"[{stamp}] {msg}"
    print(line, flush=True)
    log_lines.append(line)


def notify(msg):
    log("NOTIFY: " + msg)
    topic = os.environ.get("NTFY_TOPIC", "").strip()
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
    if on_login_page(page):
        log("session expired - logging in again")
        login(page)
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_timeout(800)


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
        day = dt.date(2000 + int(m.group(4)), int(m.group(2)), int(m.group(3)))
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


def try_create(page, rid, day, h1, h2, title, open_at, dry):
    goto(page, form_url(rid, day, h1, h2))
    page.wait_for_timeout(1500)
    try:
        page.get_by_label("Title").first.fill(title)
    except Exception:
        pass
    wait_until(open_at)
    if dry:
        log(f"DRY_RUN: would click Create for rid={rid}")
        return "dry", ""
    deadline = time.time() + 180
    while True:
        page.get_by_role("button", name=re.compile(r"^\s*Create\s*$", re.I)).first.click()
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


def try_extend(page, ref, new_end, open_at, dry):
    url = f"{BASE}/reservation/?rn={ref}"
    goto(page, url)
    page.wait_for_timeout(1500)
    end_select = page.locator("select:has(option[value='21:00'])").first
    wait_until(open_at)
    if dry:
        log(f"DRY_RUN: would extend {ref} to {new_end:02d}:00")
        return "dry", ""
    deadline = time.time() + 180
    while True:
        end_select.select_option(f"{new_end:02d}:00")
        page.get_by_role("button", name=re.compile(r"^\s*Update\s*$", re.I)).first.click()
        kind, text = read_result(page)
        if kind == "ok":
            return "ok", ""
        fk = failure_kind(text) if kind == "fail" else "other"
        log(f"extend to {new_end}: {fk}: {short(text)}")
        if fk == "early" and time.time() < deadline:
            time.sleep(5)
            goto(page, url)
            page.wait_for_timeout(1000)
            end_select = page.locator("select:has(option[value='21:00'])").first
            continue
        return fk, short(text)


# ---------------------------------------------------------------- main
def main():
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    dry = os.environ.get("DRY_RUN") == "1"
    now = dt.datetime.now(IL)
    today = now.date()
    wd = int(os.environ["FORCE_WEEKDAY"]) if os.environ.get("FORCE_WEEKDAY", "").strip() else sunday_weekday(today)
    slot = next((s for s in cfg["slots"] if s["weekday"] == wd), None)
    if not slot:
        log(f"no slot for weekday {wd} - nothing to do")
        return 0
    target = today + dt.timedelta(days=7)
    if os.environ.get("FORCE_WEEKDAY", "").strip():
        target = today + dt.timedelta(days=(wd - sunday_weekday(today)) % 7 or 7)
    if target > dt.date.fromisoformat(cfg["end_date"]):
        notify(f"השריון הקבוע הסתיים (תאריך סיום {cfg['end_date']}). אפשר לכבות את ה-workflow.")
        return 0
    start, end = int(slot["start"]), int(slot["end"])
    n = int(cfg.get("group_size", 3))
    rooms = ROOMS_LARGE if n >= 5 else ROOMS_SMALL + ROOMS_LARGE
    title = f"חדר לימוד – קבוצה של {n}"
    day_txt = f"יום {HEB_DAYS[sunday_weekday(target)]} {target.day}.{target.month}"
    log(f"target {target} {start}:00-{end}:00, group {n}, dry={dry}")

    opens = [dt.datetime.combine(today, dt.time(h + 1, 0, 2), IL) for h in range(start, end)]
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
                    return 0

            # 0) "all good" notice ~15 minutes before the slot opens
            if not dry:
                wait_until(opens[0] - dt.timedelta(minutes=15), "ready notice")
                goto(page, f"{BASE}/schedule.php")  # re-checks the login, logs in again if needed
            notify("הכל תקין המלך, תכף אני אנסה לשמור לך חדר בספריה שתוכל ללמוד בפנאן")

            # 1) first hour, the second it opens
            ref, room = None, None
            for rid, rname in rooms:
                res, info = try_create(page, rid, target, start, start + 1, title, opens[0], dry)
                if res in ("ok", "dry"):
                    ref, room = info, rname
                    break
                if res == "limit":
                    notify(f"❌ המערכת סירבה בגלל מגבלה: {info}")
                    return 1
            if dry:
                notify(f"🧪 בדיקה (DRY_RUN) עברה: התחברתי, קראתי את הלוח, והייתי מזמין {day_txt} {start}:00-{end}:00.")
                return 0
            if not ref:
                notify(f"❌ נתפס לפני: אין חדר פנוי ל{day_txt} {start}:00-{start+1}:00.")
                return 0
            log(f"booked {room} ref {ref}")
            booked_end = start + 1

            # 2) extend hour by hour
            for i, h in enumerate(range(start + 1, end), start=1):
                res, info = try_extend(page, ref, h + 1, opens[i], dry)
                if res == "ok":
                    booked_end = h + 1
                    log(f"extended to {booked_end}:00")
                else:
                    notify(f"⚠️ השעה {h}:00-{h+1}:00 נתפסה לפני ({info}). ההזמנה נשארת עד {booked_end}:00.")
                    break

            notify(f"✅ שוריין: {room}, {day_txt}, {start}:00-{booked_end}:00 (אסמכתא {ref}). להגיע תוך 20 דקות מתחילת ההזמנה.")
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


def check_due():
    """Cheap pre-check run every hour: is today's first opening within the next ~75 minutes?"""
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    now = dt.datetime.now(IL)
    forced = os.environ.get("FORCE_WEEKDAY", "").strip()
    wd = int(forced) if forced else sunday_weekday(now.date())
    slot = next((s for s in cfg["slots"] if s["weekday"] == wd), None)
    due = False
    if forced:
        due = slot is not None
    elif slot and now.date() + dt.timedelta(days=7) <= dt.date.fromisoformat(cfg["end_date"]):
        first_open = dt.datetime.combine(now.date(), dt.time(int(slot["start"]) + 1, 0), IL)
        delta_min = (first_open - now).total_seconds() / 60
        due = -10 < delta_min <= 75
    print(f"weekday={wd} slot={slot} due={due}")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"due={'true' if due else 'false'}\n")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--check":
        check_due()
        sys.exit(0)
    sys.exit(main())
