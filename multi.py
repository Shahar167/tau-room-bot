"""
Runs the booking bot for the owner (config.json + TAU_* secrets) and for every friend who
signed up on the website (docs/index.html -> Supabase table `members`).

  python multi.py --check   -> is anyone's booking due soon? (writes due=true/false for the workflow)
  python multi.py           -> start one book.py process per person whose slot opens soon,
                               keep checking for more until every process has finished.

Friends' passwords are encrypted in their browser with the bot's public key (ECDH P-256 +
HKDF-SHA256 + AES-GCM). The matching private key, and the token that lets the bot read the
member list, are both derived from the BOT_KEY secret if it exists, otherwise from TAU_PASSWORD;
both live only in GitHub Secrets.
"""

import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
import urllib.request
from zoneinfo import ZoneInfo

IL = ZoneInfo("Asia/Jerusalem")
SB_URL = "https://ptuwxpxpxccbjrkcsjcu.supabase.co"
SB_KEY = "sb_publishable_UHFitBeagw-oLZwp5fHDdw_sZsH0ALg"  # public key, safe to publish
WINDOW_MIN = 170        # start up to ~3h before the first opening (GitHub's cron is unreliable)
BUDGET_MIN = 340        # the job's timeout is 350 minutes
HERE = os.path.dirname(os.path.abspath(__file__))
P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
HKDF_INFO = b"tau-room-bot v1"


def log(msg):
    print(f"[{dt.datetime.now(IL).strftime('%H:%M:%S')}] {msg}", flush=True)


def b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64(s):
    s = s.replace("-", "+").replace("_", "/")
    return base64.b64decode(s + "=" * (-len(s) % 4))


# ---------------------------------------------------------------- keys and crypto
def bot_keys():
    """(token, private_key, public_jwk) derived from BOT_KEY, or None if it isn't set."""
    master = os.environ.get("BOT_KEY", "").strip()
    if len(master) < 16:
        # No separate secret: derive the keys from the owner's library password (already a secret).
        # Changing TAU_PASSWORD later changes the keys, and friends must then sign up again.
        pw = os.environ.get("TAU_PASSWORD", "")
        if not pw:
            return None
        master = "tau-pw:" + pw
    from cryptography.hazmat.primitives.asymmetric import ec
    m = master.encode()
    token = hmac.new(m, b"tau-room-bot/token", hashlib.sha256).hexdigest()
    print(f"::add-mask::{token}", flush=True)   # never show it in the log
    d = int.from_bytes(hmac.new(m, b"tau-room-bot/ecdh", hashlib.sha256).digest(), "big") % (P256_N - 1) + 1
    priv = ec.derive_private_key(d, ec.SECP256R1())
    nums = priv.public_key().public_numbers()
    jwk = {"kty": "EC", "crv": "P-256",
           "x": b64u(nums.x.to_bytes(32, "big")), "y": b64u(nums.y.to_bytes(32, "big"))}
    return token, priv, jwk


def decrypt_password(priv, secret):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    epk = secret["epk"]
    peer = ec.EllipticCurvePublicNumbers(int.from_bytes(unb64(epk["x"]), "big"),
                                         int.from_bytes(unb64(epk["y"]), "big"),
                                         ec.SECP256R1()).public_key()
    shared = priv.exchange(ec.ECDH(), peer)
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=b"\0" * 32, info=HKDF_INFO).derive(shared)
    return AESGCM(key).decrypt(unb64(secret["iv"]), unb64(secret["ct"]), None).decode("utf-8")


# ---------------------------------------------------------------- Supabase
def rpc(name, payload):
    req = urllib.request.Request(
        f"{SB_URL}/rest/v1/rpc/{name}", data=json.dumps(payload).encode(), method="POST",
        headers={"apikey": SB_KEY, "Authorization": f"Bearer {SB_KEY}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read() or b"null")


def load_members():
    """Friends from the website. Empty list if BOT_KEY is missing or anything fails."""
    keys = bot_keys()
    if not keys:
        log("no BOT_KEY or TAU_PASSWORD - friends are skipped (owner only)")
        return []
    token, priv, jwk = keys
    try:
        if not rpc("bot_claim", {"p_token": token, "p_public_key": jwk}):
            log("WARNING: BOT_KEY does not match the one the database knows - friends are skipped")
            return []
        rows = rpc("bot_members", {"p_token": token}) or []
    except Exception as e:
        log(f"WARNING: could not read friends from the database: {e}")
        return []
    people = []
    for r in rows:
        person = {"key": r["email"], "name": r["name"], "email": r["email"], "topic": r["ntfy_topic"],
                  "cfg": {"group_size": r["group_size"], "end_date": r["end_date"], "slots": r["slots"],
                          "library": r.get("library") or "scilib"}}
        try:
            person["password"] = decrypt_password(priv, r["secret"])
            print(f"::add-mask::{person['password']}", flush=True)  # never show it in the log
        except Exception as e:
            log(f"cannot decrypt the password of {r['name']}: {e}")
            person["error"] = "decrypt"
        people.append(person)
    return people


def owner():
    """The owner's hours: edited on the owner page (database), else config.json."""
    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    keys = bot_keys()
    if keys:
        try:
            row = rpc("bot_owner", {"p_token": keys[0]})
            if row and row.get("slots"):
                cfg = dict(cfg, slots=row["slots"] if row.get("active", True) else [],
                           library=row.get("library") or cfg.get("library", "scilib"),
                           group_size=row.get("group_size") or cfg.get("group_size", 4),
                           end_date=row.get("end_date") or cfg.get("end_date"))
        except Exception as e:
            log(f"owner hours from the database failed ({e}) - using config.json")
    return {"key": "owner", "name": "owner", "cfg": cfg}


# ---------------------------------------------------------------- scheduling
def sunday_weekday(d):
    return (d.weekday() + 1) % 7


def advance(cfg):
    """How many days ahead this person's library opens its rooms."""
    from book import LIBS, lib_of
    return dt.timedelta(days=LIBS[lib_of(cfg)]["advance_days"])


def todays_slot(cfg, now):
    forced = os.environ.get("FORCE_WEEKDAY", "").strip()
    wd = int(forced) if forced else sunday_weekday(now.date() + advance(cfg))
    slot = next((s for s in cfg["slots"] if int(s["weekday"]) == wd), None)
    if not slot:
        return None
    if now.date() + advance(cfg) > dt.date.fromisoformat(str(cfg["end_date"])):
        return None
    return slot


def is_due(cfg, now):
    slot = todays_slot(cfg, now)
    if not slot:
        return False
    if os.environ.get("FORCE_WEEKDAY", "").strip():
        return True
    first_open = dt.datetime.combine(now.date(), dt.time(int(slot["start"]) + 1, 0), IL)
    delta = (first_open - now).total_seconds() / 60
    return -10 < delta <= WINDOW_MIN


def finishes_at(cfg, now):
    slot = todays_slot(cfg, now)
    return dt.datetime.combine(now.date(), dt.time(int(slot["end"]), 5), IL)


def selected(people):
    only = os.environ.get("ONLY", "").strip().lower()
    if not only or only == "all":
        return people
    return [p for p in people if p["key"].lower() == only]


def notify(topic, msg):
    try:
        urllib.request.urlopen(urllib.request.Request(
            f"https://ntfy.sh/{topic}", data=msg.encode("utf-8"), method="POST",
            headers={"Title": "Library room bot"}), timeout=15)
    except Exception as e:
        log(f"ntfy failed: {e}")


def start(person):
    env = dict(os.environ)
    env.pop("BOT_KEY", None)
    keys = bot_keys()
    env["BOT_TOKEN"] = keys[0] if keys else ""          # lets book.py fill the site's bookings table
    env["BOT_PERSON"] = person["key"]
    env["CONFIG_JSON"] = json.dumps(person["cfg"], default=str)   # the owner's hours may come from the owner page
    if person["key"] != "owner":
        env.update({"TAU_EMAIL": person["email"], "TAU_PASSWORD": person["password"],
                    "NTFY_TOPIC": person["topic"], "CONFIG_JSON": json.dumps(person["cfg"]),
                    "BOT_STYLE": "friend", "OWNER_NTFY": os.environ.get("NTFY_TOPIC", "")})
        env.pop("EXTEND_REF", None)
    log(f"starting the booking for {person['name']}")
    return subprocess.Popen([sys.executable, os.path.join(HERE, "book.py")], env=env)


# ---------------------------------------------------------------- one run per person and day
def _claims_on():
    # test runs (DRY_RUN, a forced weekday) never take or block the real day's claim
    return not (os.environ.get("DRY_RUN") == "1" or os.environ.get("FORCE_WEEKDAY", "").strip())


def claim_day(key, day):
    """True if this run may book `day` for `key`. 21.12 two runs booked Yoav twice at once, which
    used up his weekly limit; and a person skipped for the limit got the same notice every hour."""
    keys = bot_keys()
    if not keys or not _claims_on():
        return True
    try:
        return bool(rpc("bot_claim_day", {"p_token": keys[0], "p_person": key, "p_day": day}))
    except Exception as e:
        log(f"claim check failed ({e}) - going ahead")
        return True


def finish_day(key, day, status):
    keys = bot_keys()
    if not keys or not day or not _claims_on():
        return
    try:
        rpc("bot_finish_day", {"p_token": keys[0], "p_person": key, "p_day": day, "p_status": status})
    except Exception as e:
        log(f"could not record the result ({e})")


# ---------------------------------------------------------------- entry points
def check():
    now = dt.datetime.now(IL)
    if os.environ.get("EXTEND_REF", "").strip() or os.environ.get("TEST_BURST", "").strip() == "1":
        due = True
    else:
        people = selected([owner()] + load_members())
        due_people = [p["name"] for p in people if is_due(p["cfg"], now)]
        log(f"due now: {due_people or 'nobody'}")
        due = bool(due_people)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"due={'true' if due else 'false'}\n")


def run():
    if os.environ.get("EXTEND_REF", "").strip() or os.environ.get("TEST_BURST", "").strip() == "1":
        # manual runs: "extend / check this reservation" or the speed test; owner unless ONLY names a friend
        only = os.environ.get("ONLY", "").strip().lower()
        if os.environ.get("EXTEND_REF", "").strip() and only and only not in ("owner", "all"):
            friend = next((p for p in load_members() if p["key"].lower() == only), None)
            if not friend or friend.get("error"):
                log("manual run: that friend was not found or their password could not be read")
                return 1
            env = dict(os.environ)
            env.pop("BOT_KEY", None)
            env.update({"BOT_TOKEN": bot_keys()[0], "BOT_PERSON": friend["key"]})
            env.update({"TAU_EMAIL": friend["email"], "TAU_PASSWORD": friend["password"],
                        "NTFY_TOPIC": friend["topic"], "CONFIG_JSON": json.dumps(friend["cfg"], default=str),
                        "BOT_STYLE": "friend", "OWNER_NTFY": os.environ.get("NTFY_TOPIC", "")})
            log(f"manual run for {friend['name']}")
            return subprocess.call([sys.executable, os.path.join(HERE, "book.py")], env=env)
        keys = bot_keys()
        env = dict(os.environ, BOT_TOKEN=keys[0] if keys else "", BOT_PERSON="owner",
                   CONFIG_JSON=json.dumps(owner()["cfg"], default=str))   # the owner's library and hours
        env.pop("BOT_KEY", None)
        return subprocess.call([sys.executable, os.path.join(HERE, "book.py")], env=env)
    began = dt.datetime.now(IL)
    budget_end = began + dt.timedelta(minutes=BUDGET_MIN)
    running, done, codes, days = {}, set(), [], {}
    people, loaded_at = [], None
    while True:
        now = dt.datetime.now(IL)
        if loaded_at is None or (now - loaded_at).total_seconds() > 600:
            people, loaded_at = selected([owner()] + load_members()), now
        for p in people:
            if p["key"] in running or p["key"] in done or not is_due(p["cfg"], now):
                continue
            if finishes_at(p["cfg"], now) > budget_end:
                continue  # would outlive this job; a later run picks it up
            if p.get("error") == "decrypt":
                notify(p["topic"], "❌ לא הצלחתי לפענח את הסיסמה שלך. תירשם שוב באתר עם הסיסמה של אתר הספרייה.")
                done.add(p["key"])
                continue
            day = (now.date() + advance(p["cfg"])).isoformat()
            if not claim_day(p["key"], day):
                log(f"{p['name']}: another run already books {day} - skipping")
                done.add(p["key"])
                continue
            running[p["key"]] = start(p)
            days[p["key"]] = day
        for k, proc in list(running.items()):
            if proc.poll() is not None:
                codes.append(proc.returncode)
                finish_day(k, days.get(k), "done" if proc.returncode == 0 else "failed")
                done.add(k)
                del running[k]
        if not running:
            break
        time.sleep(30)
    log(f"finished: {len(codes)} booking(s), exit codes {codes}")
    return 0 if all(c == 0 for c in codes) else 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--check":
        check()
        sys.exit(0)
    sys.exit(run())
