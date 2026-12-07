#!/usr/bin/env python3
"""Autonomous hotel manager.

Usage:
  HOTEL_KEY=... python3 hotel.py run            # run the day
  HOTEL_KEY=... python3 hotel.py call GET /rooms
  HOTEL_KEY=... python3 hotel.py call POST /assign '{"booking_id":"B1","room":101}'

Optional: LLM_API_KEY=... and LLM_MODEL=... enable an AI model for comments/messages/notices
(rule-based fallback otherwise).

Live overrides (edit while running, reloaded every loop): overrides.json
  {"blocked_rooms":[204], "blocked_floors":[2], "no_clean_rooms":[], "evacuate":true}
  - blocked rooms/floors are never assigned; if "evacuate" is true, guests in them are moved.
"""
import json, os, re, sys, time, urllib.request, urllib.error

BASE = os.environ.get("HOTEL_BASE", "https://ai-interview.azzurrohotels.com:3007/api/hotel/v1")
KEY = os.environ.get("HOTEL_KEY", "")
LLM_KEY = os.environ.get("LLM_API_KEY", "")
LLM_MODEL = os.environ.get("LLM_MODEL", "")
OVR_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "overrides.json")
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "run.log")

RANK = {"single": 0, "double": 1, "family": 2}
TYPE_OF = lambda r: {1: "single", 2: "single", 3: "double", 4: "double", 5: "family"}[r % 10]


def log(*a):
    line = " ".join(str(x) for x in a)
    print(line, flush=True)
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")


# ---------------- HTTP (rate limited, retries) ----------------
_last = [0.0]
DAY_OVER = [False]


def api(method, path, body=None, tries=5):
    """Returns parsed JSON. On failure: {"error": code, "body": text, "retried": bool}.
    "retried" = an earlier attempt of this same call may have reached the server."""
    retried = False
    for i in range(tries):
        wait = 0.25 - (time.time() - _last[0])  # max 4 req/s
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.time()
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(BASE + path, data=data, method=method, headers={
            "Authorization": "Bearer " + KEY, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            txt = e.read().decode(errors="replace")[:300]
            if e.code == 410:
                DAY_OVER[0] = True
            if e.code in (429,) or e.code >= 500:
                log(f"  ! {method} {path} -> {e.code} {txt} (retry {i+1})")
                retried = True
                time.sleep(1.5 * (i + 1))
                continue
            log(f"  ! {method} {path} -> {e.code} {txt}")
            return {"error": e.code, "body": txt, "retried": retried}
        except Exception as e:  # timeouts, connection resets
            log(f"  ! {method} {path} -> {e} (retry {i+1})")
            retried = True
            time.sleep(1.5 * (i + 1))
    return {"error": "failed", "retried": retried}


def hm(t):
    m = re.match(r"\s*(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)?", str(t or ""), re.I)
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
    if ap.startswith("p") and h < 12:
        h += 12
    if ap.startswith("a") and h == 12:
        h = 0
    return h * 60 + mi


# ---------------- LLM (optional) ----------------
def llm_json(prompt):
    if not LLM_KEY or not LLM_MODEL:
        return None
    try:
        req = urllib.request.Request(os.environ.get("LLM_URL", ""), data=json.dumps({
            "model": LLM_MODEL, "max_tokens": 600,
            "messages": [{"role": "user", "content": prompt + "\nRespond with ONLY a JSON object."}],
        }).encode(), headers={"x-api-key": LLM_KEY, "api-version": os.environ.get("LLM_API_VERSION", ""),
                              "content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            txt = json.loads(r.read())["content"][0]["text"]
        m = re.search(r"\{.*\}", txt, re.S)
        return json.loads(m.group(0)) if m else None
    except Exception as e:
        log("  ! llm error", e)
        return None


# ---------------- Comments -> room constraints ----------------
def parse_comment(c):
    """Returns dict: step_free, min_type, floors_ok (set or None), avoid_floors, prefer_high, prefer_low, quiet."""
    out = {"step_free": False, "min_type": None, "floors_ok": None, "avoid_floors": [],
           "prefer_high": False, "prefer_low": False}
    if not c or not c.strip():
        return out
    r = llm_json(
        "Hotel: 20 rooms, floors 1-4, rooms x01-x05; x1/x2 single, x3/x4 double, x5 family. "
        "Booking comment from guest:\n" + json.dumps(c) +
        "\nExtract only what affects which room suits them. JSON keys: "
        "step_free (bool: wheelchair/can't use stairs/mobility/needs ground floor), "
        "min_type (null|'single'|'double'|'family': if they need more space e.g. cot/extra bed/kids), "
        "floors_ok (null or list of allowed floor numbers), avoid_floors (list), "
        "prefer_high (bool), prefer_low (bool).")
    if isinstance(r, dict):
        out.update({k: r[k] for k in out if k in r and r[k] is not None})
        return out
    t = c.lower()
    ORD = {"ground": 1, "first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4, "top": 4}
    def fl(x):
        return ORD.get(x) if x in ORD else (int(x) if x.isdigit() else None)
    F = r"(ground|first|second|third|fourth|top|1st|2nd|3rd|4th|\d)"
    lo, hi = 1, 4
    for m in re.finditer(r"(?:floor|level) " + F + r" or (higher|above|up)|" + F + r" floor or (higher|above|up)", t):
        n = fl(m.group(1) or m.group(3)); lo = max(lo, n or 1)
    for m in re.finditer(r"(?:floor|level) " + F + r" or (lower|below|down)|" + F + r" floor or (lower|below|down)", t):
        n = fl(m.group(1) or m.group(3)); hi = min(hi, n or 4)
    for m in re.finditer(r"\b(above|higher than|over|below|lower than|under)\s+(?:the\s+)?(?:floor\s+)?" + F + r"(?:\s+floor)?", t):
        n = fl(m.group(2))
        if not n:
            continue
        neg = re.search(r"\b(nothing|not|no|never|don'?t|avoid)\b[^.,;]{0,25}$", t[:m.start()])
        up = m.group(1) in ("above", "higher than", "over")
        if neg:
            if up: hi = min(hi, n)          # nothing above 2 -> floors 1-2
            else: lo = max(lo, n)           # not below 3 -> floors 3-4
        else:
            if up: lo = max(lo, n + 1)      # above floor 2 -> 3-4
            else: hi = min(hi, n - 1)       # below floor 3 -> 1-2
    for m in re.finditer(r"(?:not|no|avoid|never)\s+(?:\w+\s+){0,2}?(?:on\s+)?(?:the\s+)?(?:floor\s+" + F + r"|" + F + r"\s+floor)", t):
        n = fl(m.group(1) or m.group(2))
        if n:
            out["avoid_floors"].append(n)
    m = re.search(r"(?:on|want|prefer|need)\s+(?:the\s+)?(?:floor\s+" + F + r"|" + F + r"\s+floor)(?!\s+or)", t)
    if m and lo == 1 and hi == 4 and not out["avoid_floors"]:
        n = fl(m.group(1) or m.group(2))
        if n:
            lo = hi = n
    if (lo, hi) != (1, 4):
        out["floors_ok"] = list(range(lo, hi + 1))
    if re.search(r"bigger bed|larger bed|double bed|big bed|\bking\b|\bqueen\b|joining me|partner|\bwife\b|husband|girlfriend|boyfriend|two of us|sister|brother|friend is coming|plus one|share (a|the) bed", t):
        out["min_type"] = "double"
    if re.search(r"wheelchair|step.?free|mobility|crutch|can'?t (do|climb|use|manage|take) (the )?stairs|no stairs|avoid stairs|without stairs|walker|walking frame|\bknee|\bhip\b|accessible|disabled|elderly|zimmer", t):
        out["step_free"] = True
    if re.search(r"extra bed|\bkids\b|children|family room|three of us|four of us|five of us|\bson\b|daughter|baby|\bcots?\b|\bcribs?\b|twins", t):
        out["min_type"] = "family"
    if not out["floors_ok"]:
        if re.search(r"heights|vertigo|low floor|lower floor|lowest|looks? down|looking down|panic|dizzy|ground level|low level|lower level|close to the ground|near the ground", t):
            out["floors_ok"] = [1, 2]
        elif re.search(r"high floor|top floor|\bviews?\b|upper floor|higher floor|high up|highest|upper level|top level|street noise|away from the street", t):
            out["floors_ok"] = [3, 4]
    if out["step_free"]:
        out["floors_ok"] = None  # step-free (floor 1) wins
    return out


# ---------------- Messages -> reply ----------------
KW = {
    "safety": r"(water|wet|dripping|leak\w*|damp)\b.{0,40}\b(light|lamp|socket|outlet|plug|switch|electric\w*|wires?|fuse|ceiling)|(light|lamp|socket|outlet|plug|switch|electric\w*|wires?|fuse)\b.{0,40}\b(water|wet|dripping|leak\w*|damp)|ceiling.{0,30}(collaps|falling|crack)|smell of (gas|burning|smoke)|exposed|sparking|\bspark|trapped|stuck in the (lift|elevator)|broken (step|stairs|railing|balcony)|loose (railing|balcony)|fuego|humo|incendio|herid|sangr|peligr|\bfeu\b|fum[ée]e|bless[ée]|danger|feuer|rauch|verletz|gefahr|gefährlich|fuoco|fumo|ferit|pericol|incêndio|fumaça|ferid|perigo|cortocircuito|chispa|étincelle|funken|scintill|\bgas\b|\bgaz\b|smoke|\bfire\b|spark|shock|injur|\bhurt|bleed|blood|\bfell\b|\bfall(en|ing)? (down|over|off)|slipp|unsafe|dangerous|broken glass|exposed wire|bare wire|carbon monoxide|faint|chest pain|allergic reaction|burning|burnt|\bburn\b|flood|emergenc|can'?t breathe|unconscious|electrical|electric shock|ambulance|doctor|choking",
    "room_problem": r"like an oven|like a sauna|like a fridge|too (hot|cold|warm)|boiling in here|blows? (warm|hot|cold) air|(warm|hot) air|whatever (i|we) (press|do|try)|nothing happens|won'?t (cool|heat|turn (on|off))|(not|isn'?t|doesn'?t) (cool|heat)ing|no (heat|cooling|hot)|thermostat|radiator (is )?(cold|off)|the unit|keeps (turning|switching) off|(beeping|buzzing|rattling) (noise|sound)?|no pressure|trickle|no funciona|\broto\b|\brota\b|averiad|gotea|fuga|ne (marche|fonctionne) (pas|plus)|cass[ée]|en panne|fuite|funktioniert nicht|kaputt|defekt|tropft|non funziona|\brott[oa]\b|guast|perde|não funciona|quebrad|vazament|poca agua|broken|not working|stopped working|doesn'?t work|does not work|isn'?t working|won'?t (open|close|turn|work|flush|lock|drain|start|switch|stop)|leak|dripp|no hot water|only cold water|no (water|power|electricity|heating|light|signal)|(wifi|wi-fi|internet) (is |keeps )?(not|down|doesn|isn|won|dropping|cutting)|no (wifi|wi-fi|internet)|(door|window|lock|key|drawer|toilet|lift|elevator|handle|card)\w*.{0,20}\bstuck|stuck in the (lift|elevator)|jammed|blocked|clogged|faulty|mou?ld|smell|stinks|flicker|cracked|freezing|out of order|needs? (fixing|repair)|fix (it|the|my)|repair",
    "noise": r"ruido|ruidos|bruit|bruyant|lärm|laut|rumor|rumore|barulho|noise|noisy|\bloud|\bparty\b|music|shouting|banging|snoring|can'?t sleep",
    "late_arrival": r"llegar\w* tarde|llegaremos tarde|en retard|arriver\w* tard|später an|spät ankommen|verspät|in ritardo|arriver\w* tardi|chegar\w* tarde|atrasad|arriv\w* late|late arrival|delay|after midnight|late tonight|running late|late flight|get in late|arrive after",
    "early_checkin": r"temprano|antes de la hora|plus tôt|en avance|früher|früh einchecken|prima del|in anticipo|mais cedo|early check|check.?in early|arrive early|arriving early|earlier check|before (the )?check.?in",
    "refund": r"free of charge|for free|\bfree night|amount (will be |to be )?(returned|refunded|credited)|(return|give back|credit) (the|my|our) (amount|money|payment|charge)|waive|\bcomp(ed|ensate)?\b|overcharg|charged (me )?(twice|double|too much)|double.?charged|(don'?t|won'?t|not) (want to |going to )?pay|shouldn'?t (have to )?pay|money|cancel (the|my) charge|credit (my|the) card|partial refund|reembols|devoluci|devuelvan|rembours|rückerstatt|geld zurück|erstatt|rimbors|soldi indietro|reembolso|dinheiro de volta|refund|money back|compensat|reimburs|charge back|chargeback|want my money|pay(ing)? back|give (me|us) (our|my) money",
    "lost_property": r"did (housekeeping|anyone|you|the cleaners?|staff) (find|see|pick)|has anyone (found|seen|handed)|found (a|my|our)|took (it|them) off|\b(ring|wallet|purse|passport|necklace|earrings?|bracelet|glasses|sunglasses|charger|watch|keys|jacket|scarf|umbrella)\b.*\b(find|found|left|lost|forgot|missing|seen)\b|perd[ií]|olvid[eé]|dej[ée] (mi|el|la)|perdu|oubli[ée]|verloren|vergessen|liegen gelassen|\bperso\b|dimenticat|esqueci|\blost (my|our|a|the)\b|left (my|our|behind|a .* (in|at|on)|the .* (in|at|on))|forgot (my|our|a|the)\b|(is|are|went|gone) missing|can'?t find (my|our)|lost and found|lost property|handed in",
}


def classify(text):
    r = llm_json(
        "You run a hotel front desk. A guest wrote:\n" + json.dumps(text) +
        "\nReturn JSON: topics (list, every one that applies, from: room_problem, noise, late_arrival, "
        "early_checkin, refund, lost_property, safety, question), "
        "needs_repair (bool: something in the room is broken/faulty and needs the repair person), "
        "escalate (bool: TRUE only if the guest wants money back/refund/compensation OR someone could get hurt), "
        "reply (short, warm, concrete reply; NEVER promise a refund or compensation - say a manager will review it).")
    if isinstance(r, dict) and r.get("topics"):
        topics = [t for t in r["topics"] if t in list(KW) + ["question"]]
        esc = ("refund" in topics) or ("safety" in topics)
        return topics or ["question"], bool(r.get("needs_repair")) or "room_problem" in topics, esc, r.get("reply") or ""
    t = text.lower()
    topics = [k for k, p in KW.items() if re.search(p, t)]
    if "lost_property" in topics and "room_problem" in topics and not re.search(r"broken|not working|leak|stopped working|doesn'?t work", t):
        topics.remove("room_problem")
    if not topics:
        topics = ["question"]
    elif "?" in t and re.search(r"what time|what is|when (is|does|do|can)|where (is|can|do)|how (much|long|far|do|can|late|early)|is there|are there|do you (have|offer|serve)|could you tell|which|wifi password|qu[eé] hora|d[oó]nde|cu[aá]nto|o[uù] est|quelle heure|wann|wo ist", t):
        topics.append("question")
    esc = "refund" in topics or "safety" in topics
    needs_repair = "room_problem" in topics or ("safety" in topics and re.search(r"spark|wire|electric|gas|leak|flood|glass|broken", t))
    return topics, bool(needs_repair), esc, ""


def reply_text(topics, repair, esc):
    p = ["Thank you for letting us know."]
    if "safety" in topics:
        p.append("Your safety is our priority - please stay clear of any hazard; our duty manager has been alerted and is on the way.")
    if repair:
        p.append("We have sent our maintenance technician to your room to fix this as soon as possible.")
    if "noise" in topics:
        p.append("We are dealing with the noise right away and will check the area.")
    if "refund" in topics:
        p.append("I have passed your request to our manager, who will review it and get back to you.")
    if "lost_property" in topics:
        p.append("We are checking with housekeeping and lost & found and will contact you as soon as we know more.")
    if "late_arrival" in topics:
        p.append("No problem - your booking is held and reception is open for your late arrival.")
    if "early_checkin" in topics:
        p.append("We will do our best to have your room ready early and will let you know as soon as it is.")
    if topics == ["question"] or "question" in topics:
        p.append("Our reception team is happy to help with that - we'll follow up with the details shortly.")
    return " ".join(p)


# ---------------- Hotel state ----------------
class Hotel:
    def __init__(self):
        self.after = 0
        self.rooms = {}            # room -> dict
        self.bookings = {}         # id -> dict
        self.prefs = {}            # id -> parsed comment
        self.assigned = {}         # booking -> room (our own assignments)
        self.arrived = set()
        self.departed = set()
        self.cancelled = set()
        self.cleaning = {}         # room -> started (wall time)
        self.dirty_since = {}      # room -> hotel minutes
        self.repair_q = []         # rooms waiting
        self.repairing = None      # (room, started wall time)
        self.replied = set()
        self.now = 0
        self.last_bookings_fetch = -999
        self.ovr = {}
        self.seen = set()
        self.arrived_at = {}
        self.ev_fields = {}        # booking -> fields set by events (newer than the report)
        self.last_status = 0.0
        self.pending_msgs = {}
        self.had_room = set()
        self.held = {}             # message key -> first seen (wall time), for HOLD_SECONDS review      # guests that have been in a room: never re-placed (race with checkout)     # messages whose reply failed (API down) -> retried every tick
        self.manual_repairs = set()
        try:
            st = json.load(open(STATE_FILE))
            self.replied = set(st.get("replied", []))
        except Exception:
            pass

    def save(self):
        try:
            json.dump({"replied": sorted(self.replied)}, open(STATE_FILE, "w"))
        except Exception:
            pass

    # ---- data refresh ----
    def load_overrides(self):
        try:
            with open(OVR_FILE) as f:
                self.ovr = json.load(f)
        except Exception:
            self.ovr = {}

    def blocked(self, r):
        until = hm(self.ovr.get("blocked_until", ""))
        if until is not None and self.now >= until:
            return False
        return r in self.ovr.get("blocked_rooms", []) or (r // 100) in self.ovr.get("blocked_floors", [])

    def fetch_rooms(self):
        d = api("GET", "/rooms")
        if "rooms" in d:
            self.rooms = {r["room"]: r for r in d["rooms"]}
            self.had_room |= {x["occupied_by"] for x in self.rooms.values() if x["occupied_by"]}
            if d.get("hotel_time"):
                self.now = hm(d["hotel_time"]) or self.now
            for r, x in self.rooms.items():
                if x["clean"]:
                    self.dirty_since.pop(r, None)
                elif not x["occupied_by"]:
                    self.dirty_since.setdefault(r, self.now)
                if not x["cleaner_inside"] and r in self.cleaning and x["clean"]:
                    self.cleaning.pop(r, None)

    def fetch_bookings(self):
        page, pages = 1, 1
        while page <= pages:
            d = api("GET", f"/bookings?page={page}")
            if "bookings" not in d:
                break
            pages = d.get("pages", 1)
            for b in d["bookings"]:
                self.upsert(b)
            page += 1
        self.last_bookings_fetch = self.now

    def upsert(self, b, from_event=False):
        bid = b.get("booking_id")
        if not bid:
            return
        old = self.bookings.get(bid, {})
        locked = self.ev_fields.setdefault(bid, set())
        prev_comment = old.get("comment")
        for k, v in b.items():
            if from_event:
                old[k] = v
                locked.add(k)
            elif k not in locked and (v is not None or k not in old):
                old[k] = v
        self.bookings[bid] = old
        if bid not in self.prefs or old.get("comment") != prev_comment:
            self.prefs[bid] = parse_comment(old.get("comment", ""))
            if old.get("comment"):
                log(f"  comment {bid}: {old['comment']!r} -> {{{', '.join(f'{k}: {v}' for k, v in self.prefs[bid].items() if v)}}}")
        st = old.get("status")
        if st == "in_house":
            self.arrived.add(bid)
            if old.get("room"):
                self.had_room.add(bid)
        if st in ("cancelled",):
            self.cancelled.add(bid)
        if st in ("checked_out", "departed"):
            self.departed.add(bid)

    # ---- events ----
    def poll_events(self):
        while True:
            d = api("GET", f"/events?after={self.after}")
            evs = d.get("events", [])
            for e in evs:
                self.handle(e)
            if "next" in d:
                self.after = d["next"]
            if len(evs) < 50:
                break

    def handle(self, e):
        eid = e.get("event_id") or e.get("seq")
        if eid in self.seen:
            return
        self.seen.add(eid)
        t, d = e["type"], e.get("data", {})
        log(f"[{e.get('occurred_at')}] {t} {json.dumps(d)[:300]}")
        bid = d.get("booking_id")
        if t == "booking.created":
            self.upsert(d.get("booking", d), from_event=True)
        elif t == "booking.changed":
            ch = d.get("changes") or d.get("changed") or {k: v for k, v in d.items() if k != "booking_id"}
            if isinstance(ch, dict):
                # accept {"field": new} or {"field": {"from": a, "to": b}} / {"old":..,"new":..}
                flat = {}
                for k, v in ch.items():
                    if isinstance(v, dict):
                        v = v.get("to", v.get("new", v.get("value", v)))
                    flat[k] = v
                self.upsert({"booking_id": bid, **flat}, from_event=True)
            if self.assigned.get(bid) and bid not in self.arrived:
                self.assigned.pop(bid, None)  # re-evaluate the room
        elif t == "booking.cancelled":
            self.cancelled.add(bid)
            self.assigned.pop(bid, None)
        elif t == "guest.arrived":
            self.arrived.add(bid)
            self.arrived_at.setdefault(bid, hm(e.get("occurred_at")) or self.now)
            if not self.bookings.get(bid, {}).get("room_type"):
                self.last_bookings_fetch = -999
        elif t == "guest.checked_out":
            self.departed.add(bid)
            self.assigned.pop(bid, None)
            r = d.get("room")
            if r:
                self.dirty_since[r] = hm(e.get("occurred_at")) or self.now
                if r in self.rooms:
                    self.rooms[r].update(occupied_by=None, clean=False)
        elif t == "message.received":
            self.on_message(d)
        elif t == "cleaning.finished":
            r = d.get("room")
            self.cleaning.pop(r, None)
            self.dirty_since.pop(r, None)
            if r in self.rooms:
                self.rooms[r].update(clean=True, cleaner_inside=False)
        elif t == "repair.finished":
            if self.repairing and self.repairing[0] == d.get("room"):
                self.repairing = None
            else:
                self.repairing = None
        elif t == "notice":
            log("\n" + "!" * 70 + "\nNOTICE: " + d.get("text", json.dumps(d)) + "\n" + "!" * 70 + "\n")
            self.on_notice(d.get("text", ""))

    # ---- rooms ----
    def taken_rooms(self):
        taken = {r for r, x in self.rooms.items() if x["occupied_by"]}
        for b, r in self.assigned.items():
            if b not in self.departed and b not in self.cancelled:
                taken.add(r)
        return taken

    def suitable(self, bid, r, relax=False):
        b = self.bookings.get(bid, {})
        p = dict(self.prefs.get(bid, {}))
        p.update(self.ovr.get("prefs", {}).get(bid, {}))
        if self.blocked(r):
            return False
        need = b.get("room_type", "single")
        if p.get("min_type") and RANK.get(p["min_type"], 0) > RANK.get(need, 0):
            need = p["min_type"]
        kids = b.get("children") or 0
        if kids >= 2 and RANK[need] < 2:
            need = "family"
        elif kids >= 1 and RANK[need] < 1:
            need = "double"
        if RANK[TYPE_OF(r)] < RANK.get(need, 0):
            return False
        floor = r // 100
        if (b.get("step_free") or p.get("step_free")) and floor != 1:
            return False
        if relax:
            return True
        if p.get("floors_ok") and floor not in p["floors_ok"]:
            return False
        if floor in (p.get("avoid_floors") or []):
            return False
        return True

    def score(self, bid, r):
        p = self.prefs.get(bid, {})
        b = self.bookings.get(bid, {})
        s = RANK[TYPE_OF(r)] * 10  # smallest suitable room first
        if r // 100 == 1 and not (b.get("step_free") or p.get("step_free")):
            s += 3  # keep floor 1 for step-free guests
        if p.get("prefer_high"):
            s -= (r // 100) * 2
        if p.get("prefer_low"):
            s += (r // 100) * 2
        return s

    def pick(self, bid, need_clean=True, relax=False, steal=False):
        taken = self.taken_rooms()
        if steal:  # ignore holds for guests who have not arrived yet
            taken = {r for r, x in self.rooms.items() if x["occupied_by"]} | \
                    {r for b, r in self.assigned.items() if b in self.arrived and b not in self.departed}
        cands = [r for r, x in self.rooms.items()
                 if r not in taken and not x["cleaner_inside"] and (x["clean"] or not need_clean)
                 and self.suitable(bid, r, relax)]
        return min(cands, key=lambda r: self.score(bid, r)) if cands else None

    def place(self, bid, arrival=False):
        if bid in self.cancelled or bid in self.departed or bid in self.had_room:
            return
        if any(x["occupied_by"] == bid for x in self.rooms.values()):
            return  # already in a room: never move without a good reason
        if not self.bookings.get(bid, {}).get("room_type"):
            if self.now - self.arrived_at.get(bid, self.now) < 10:
                return  # booking details not known yet; refresh and retry
            self.bookings.setdefault(bid, {})["room_type"] = "family"
            log(f"  !! {bid} unknown booking after 10 min: treating as family")
        cur = self.assigned.get(bid) or self.bookings.get(bid, {}).get("room")
        if cur and cur in self.rooms:
            x = self.rooms[cur]
            ok = self.suitable(bid, cur) and (x["occupied_by"] in (None, bid)) and x["clean"] and not x["cleaner_inside"]
            if ok:
                self.assigned[bid] = cur
                if arrival and self.bookings.get(bid, {}).get("room") != cur:
                    self.do_assign(bid, cur)
                return
        self.assigned.pop(bid, None)
        r = self.pick(bid)
        if r is None and arrival:
            r = self.pick(bid, steal=True)
            if r:
                for b2, r2 in list(self.assigned.items()):
                    if r2 == r and b2 not in self.arrived:
                        self.assigned.pop(b2)   # that later guest gets re-reserved next tick
        if r is None and arrival and self.now - self.arrived_at.get(bid, self.now) >= 20:
            r = self.pick(bid, relax=True)
            if r:
                log(f"  !! {bid} waited 20+ min: giving best available room {r} (guest would leave at 30)")
        if r is None:
            log(f"  !! no clean suitable room for {bid} yet")
            return
        self.do_assign(bid, r)

    def do_assign(self, bid, r):
        res = api("POST", "/assign", {"booking_id": bid, "room": r})
        log(f"  -> assign {bid} -> {r}: {res}")
        if "error" not in res:
            self.assigned[bid] = r
            self.bookings.setdefault(bid, {})["room"] = r
            if r in self.rooms and bid in self.arrived:
                self.rooms[r]["occupied_by"] = bid

    def upcoming(self, horizon=90):
        out = []
        for bid, b in self.bookings.items():
            if bid in self.arrived or bid in self.cancelled or bid in self.departed:
                continue
            at = hm(b.get("arrival_time") or "")
            if at is not None and at - self.now <= horizon:
                out.append((at, bid))
        return [b for _, b in sorted(out)]

    # ---- cleaning ----
    def run_cleaning(self):
        for r, started in list(self.cleaning.items()):   # forget requests /rooms no longer shows
            x = self.rooms.get(r, {})
            if x.get("clean") or (not x.get("cleaner_inside") and time.time() - started > 20):
                self.cleaning.pop(r, None)
        inside = {r for r, x in self.rooms.items() if x["cleaner_inside"]}
        busy = len(inside | set(self.cleaning))
        cap = int(self.ovr.get("max_cleaners", 2))
        if busy >= cap:
            return
        no_clean = set(self.ovr.get("no_clean_rooms", []))
        dirty = [r for r, x in self.rooms.items()
                 if not x["clean"] and not x["occupied_by"] and not x["cleaner_inside"]
                 and r not in self.cleaning and r not in no_clean]
        if not dirty:
            return
        # rooms that unblock waiting/upcoming guests first, then oldest dirty
        want = set()
        for bid in [b for b in self.arrived if b not in self.departed and b not in self.assigned] + self.upcoming(180):
            for r in dirty:
                if self.suitable(bid, r):
                    want.add(r)
        age = lambda r: self.now - self.dirty_since.get(r, self.now)
        dirty.sort(key=lambda r: (not self.blocked(r), age(r) < 150, r not in want, -age(r)))
        for r in dirty[: cap - busy]:
            res = api("POST", "/clean", {"room": r})
            log(f"  -> clean {r}: {res}")
            if "error" not in res:
                self.cleaning[r] = time.time()

    # ---- messages & repairs ----
    def on_message(self, d):
        mid, text, bid = d.get("message_id"), d.get("text", ""), d.get("booking_id")
        key = f"{mid}|{text}"
        if key in self.replied:
            return
        topics, repair, esc, txt = classify(text)
        # optional human/AI review: hold up to HOLD_SECONDS; overrides.json "msg": {"M105": {"topics":[..], "escalate":..., "repair":...}}
        hold = float(os.environ.get("HOLD_SECONDS", "0"))
        fix = self.ovr.get("msg", {}).get(mid)
        if hold > 0 and not fix:
            first = self.held.setdefault(key, time.time())
            if first == self.held[key] and time.time() - first < 0.5:
                log(f"  HOLD {mid} proposal: topics={topics} escalate={esc} repair={repair} text={text!r}")
            if time.time() - first < hold:
                self.pending_msgs[key] = d
                return
        if fix:
            topics = fix.get("topics", topics)
            esc = fix.get("escalate", ("refund" in topics) or ("safety" in topics))
            repair = fix.get("repair", repair)
            txt = ""
            log(f"  REVIEWED {mid}: topics={topics} escalate={esc} repair={repair}")
        txt = txt or reply_text(topics, repair, esc)
        if re.search(r"refund|compensat|money|reimburs|approved|confirm", txt, re.I):
            txt = reply_text(topics, repair, esc)  # never promise money
        room = self.room_of(bid)
        res = api("POST", "/reply", {"message_id": mid, "text": txt, "topics": topics, "escalate": esc})
        log(f"  -> reply {mid} topics={topics} esc={esc} repair={repair}@{room}: {res}")
        ok = "error" not in res or (res.get("retried") and "already" in str(res.get("body", "")))
        if ok or "already" in str(res.get("body", "")):
            self.replied.add(key)
            self.save()
            self.pending_msgs.pop(key, None)
        else:
            self.pending_msgs[key] = d   # API failed: retry next tick
            return
        if repair and room and ok:
            self.request_repair(room, urgent="safety" in topics)

    def room_of(self, bid):
        for r, x in self.rooms.items():
            if x["occupied_by"] == bid:
                return r
        return self.assigned.get(bid) or self.bookings.get(bid, {}).get("room")

    def request_repair(self, room, urgent=False):
        if room not in self.repair_q and (not self.repairing or self.repairing[0] != room):
            if urgent:
                self.repair_q.insert(0, room)
            else:
                self.repair_q.append(room)
        self.run_repairs()

    def run_repairs(self):
        # repair person: one job at a time; assume done if >6 real minutes with no event
        if self.repairing and time.time() - self.repairing[1] > 360:
            self.repairing = None
        if self.repairing or not self.repair_q:
            return
        r = self.repair_q.pop(0)
        res = api("POST", "/repair", {"room": r})
        log(f"  -> repair {r}: {res}")
        if "error" not in res or (res.get("retried") and res.get("error") == 409):
            self.repairing = (r, time.time())
        else:
            self.repair_q.insert(0, r)

    # ---- notice ----
    def on_notice(self, text):
        r = llm_json(
            "Hotel rooms: 101-105, 201-205, 301-305, 401-405 (floor = first digit). A notice arrived:\n"
            + json.dumps(text) + "\nReturn JSON: blocked_rooms (rooms that must not be used/assigned), "
            "blocked_floors, evacuate (bool: guests currently in those rooms must be moved), "
            "no_clean_rooms (rooms cleaners must not enter), blocked_until ('HH:MM' when the rooms may be used "
            "again, or null), max_cleaners (int or null), summary.")
        if isinstance(r, dict):
            log("  LLM notice plan:", r)
            ovr = {k: r.get(k) for k in ("blocked_rooms", "blocked_floors", "evacuate", "no_clean_rooms",
                                         "blocked_until", "max_cleaners") if r.get(k)}
            if ovr:
                self.load_overrides()
                merged = dict(self.ovr); merged.update(ovr)   # keep manual entries such as "prefs"
                with open(OVR_FILE, "w") as f:
                    json.dump(merged, f)
                log("  wrote overrides.json -- CHECK IT, edit by hand if wrong:", merged)
        else:
            ovr = parse_notice(text)
            log("  RULE notice plan:", ovr)
            if ovr:
                self.load_overrides()
                merged = dict(self.ovr); merged.update(ovr)   # keep manual entries such as "prefs"
                with open(OVR_FILE, "w") as f:
                    json.dump(merged, f)
                log("  wrote overrides.json -- CHECK IT, edit by hand if wrong:", merged)
            else:
                log("  >>> Could not understand notice: handle by hand (overrides.json / hotel.py call)")

    def run_evacuation(self):
        if not self.ovr.get("evacuate"):
            return
        for r, x in self.rooms.items():
            bid = x["occupied_by"]
            if bid and self.blocked(r):
                b = self.bookings.setdefault(bid, {})
                if RANK.get(b.get("room_type"), -1) < RANK[TYPE_OF(r)]:
                    b["room_type"] = TYPE_OF(r)   # never move a guest into a smaller room
                nr = self.pick(bid) or self.pick(bid, relax=True)
                if nr:
                    log(f"  MOVE {bid} {r} -> {nr} (notice)")
                    self.do_assign(bid, nr)
                    self.rooms[r]["occupied_by"] = None
                    self.rooms[nr]["occupied_by"] = bid

    # ---- main loop ----
    def tick(self):
        self.load_overrides()
        self.fetch_rooms()
        if self.now - self.last_bookings_fetch >= 30 or not self.bookings:
            self.fetch_bookings()
        self.poll_events()
        self.fetch_rooms()
        # arrived guests without a room
        for bid in list(self.arrived):
            if bid in self.departed or bid in self.cancelled:
                continue
            if not any(x["occupied_by"] == bid for x in self.rooms.values()):
                self.place(bid, arrival=True)
        # pre-assign guests arriving soon (only to clean rooms)
        for bid in self.upcoming(60):
            at = hm(self.bookings[bid].get("arrival_time"))
            if at is not None and self.now - at > 120:      # no-show: release the room
                self.assigned.pop(bid, None)
                continue
            r = self.assigned.get(bid)
            x = self.rooms.get(r, {}) if r else {}
            if r and (self.blocked(r) or x.get("occupied_by") not in (None, bid) or not self.suitable(bid, r)
                      or (not x.get("clean") and not x.get("cleaner_inside"))):
                self.assigned.pop(bid, None)
                r = None
            if not r:
                nr = self.pick(bid)
                if nr:
                    self.assigned[bid] = nr   # reserved; /assign is sent when the guest arrives
        for r in self.ovr.get("repair_rooms", []):
            if r not in self.manual_repairs:
                self.manual_repairs.add(r)
                self.request_repair(r)
        for d in list(self.pending_msgs.values()):
            self.on_message(d)
        self.run_evacuation()
        self.run_cleaning()
        self.run_repairs()

    def run(self):
        log("=== start", time.ctime())
        while True:
            try:
                self.tick()
            except Exception as e:
                import traceback
                log("tick error:", e, traceback.format_exc())
            if DAY_OVER[0] or time.time() - self.last_status > 20:
                self.last_status = time.time()
                st = api("GET", "/status")
                if st.get("finished"):
                    log("=== day finished", st)
                    break
                if "finished" in st:
                    DAY_OVER[0] = False
            time.sleep(2)


WORDNUM = {"one": 1, "an": 1, "a": 1, "two": 2, "three": 3, "four": 4, "half an": 0.5, "half": 0.5}


def parse_notice(text):
    """Best-effort rules for common notices. Writes the same keys as overrides.json."""
    t = text.lower()
    ovr = {}
    rooms = sorted({int(x) for x in re.findall(r"\b([1-4]0[1-5])\b", t)})
    floors = sorted({int(x) for x in re.findall(r"floor (\d)\b", t)} |
                    {{"first": 1, "second": 2, "third": 3, "fourth": 4, "top": 4, "1st": 1, "2nd": 2, "3rd": 3, "4th": 4}[x]
                     for x in re.findall(r"\b(first|second|third|fourth|top|1st|2nd|3rd|4th) floor", t)})
    closing = re.search(r"empty|vacat|move|evacuat|out of (order|service|use)|closed|clos(e|ing)|unavailable|not be used|do not use|"
                        r"don'?t use|must not|cannot be used|can'?t be used|inspect|renovat|leak|flood|no (water|power|electricity|heating)|"
                        r"unsafe|repair work|maintenance|painting|pest|contractor", t)
    if (rooms or floors) and closing:
        if rooms:
            ovr["blocked_rooms"] = rooms
        if floors and not rooms:
            ovr["blocked_floors"] = floors
        if re.search(r"move|empty|vacat|evacuat|out of (order|service)|closed|leak|flood|unsafe|no (water|power|electricity|heating)|must not|cannot be used|can'?t be used", t):
            ovr["evacuate"] = True
        times = [hm(x) for x in re.findall(r"\b(\d{1,2}:\d{2}\s*(?:[ap]\.?m\.?)?|\d{1,2}\s*[ap]\.?m\.?)", t)]
        times = [x for x in times if x is not None]
        dur = None
        m = re.search(r"(\d+|one|two|three|four|an|a|half an)\s+hours?", t)
        if m:
            dur = int((WORDNUM.get(m.group(1)) or float(m.group(1))) * 60)
        m = re.search(r"(\d+)\s+min", t)
        if m and dur is None:
            dur = int(m.group(1))
        if len(times) >= 2 and re.search(r"until|till|to|between|-", t):
            ovr["blocked_until"] = "%02d:%02d" % divmod(max(times), 60)
        elif times and dur:
            ovr["blocked_until"] = "%02d:%02d" % divmod(times[0] + dur, 60)
        elif re.search(r"rest of the day|until further notice|all day|today", t):
            pass  # blocked for the rest of the day
    if re.search(r"\bone cleaner\b|\bone of the cleaners\b|cleaners? (is |are |has |have )?(off|sick|ill|absent|unavailable|gone home|went home)", t):
        ovr["max_cleaners"] = 1
    m = re.search(r"(do not|don'?t|must not|never) (send )?(a |any )?cleaners?[^.]*?((?:[1-4]0[1-5][ ,and]*)+)", t)
    if m:
        ovr["no_clean_rooms"] = [int(x) for x in re.findall(r"[1-4]0[1-5]", m.group(4))]
    return ovr


def day_running():
    """True / False, or None if the API did not answer (treat as unknown)."""
    st = api("GET", "/status")
    return (not st["finished"]) if "finished" in st else None


def new_day_reset():
    """Forget per-day state so the next day starts fresh."""
    for f in (STATE_FILE,):
        try:
            os.remove(f)
        except FileNotFoundError:
            pass
    with open(OVR_FILE, "w") as f:
        f.write("{}")
    if os.path.exists(LOG_FILE):
        os.replace(LOG_FILE, LOG_FILE.replace(".log", time.strftime("-%Y%m%d-%H%M%S.log")))


def forever():
    """Never exits: runs a day, then waits for the next day and starts again."""
    while True:
        try:
            if day_running() is False:
                log("--- no day running; waiting for one to start...")
                new_day_reset()
                while day_running() is not True:
                    time.sleep(10)
            Hotel().run()            # returns when the day finishes
            log("=== day over; resetting for the next day")
            new_day_reset()
        except KeyboardInterrupt:
            raise
        except BaseException as e:
            import traceback
            log("!!! crashed, restarting in 5s:", e, traceback.format_exc())
            time.sleep(5)


if __name__ == "__main__":
    if not KEY:
        sys.exit("set HOTEL_KEY")
    if len(sys.argv) >= 3 and sys.argv[1] == "call":
        body = json.loads(sys.argv[4]) if len(sys.argv) > 4 else None
        print(json.dumps(api(sys.argv[2].upper(), sys.argv[3], body), indent=2))
    else:
        forever()
