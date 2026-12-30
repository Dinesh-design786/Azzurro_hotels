"""Deterministic parsers for guest booking comments and guest messages."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from models import ALLOWED_TOPICS, ROOM_TYPE_RANK, room_floor, room_type_from_number

FLOOR_WORDS: dict[str, int] = {
    "ground": 1,
    "first": 1,
    "1st": 1,
    "one": 1,
    "1": 1,
    "second": 2,
    "2nd": 2,
    "two": 2,
    "2": 2,
    "third": 3,
    "3rd": 3,
    "three": 3,
    "3": 3,
    "fourth": 4,
    "4th": 4,
    "four": 4,
    "4": 4,
    "top": 4,
}


@dataclass
class CommentPreferences:
    raw: str = ""
    require_floor_1: bool = False
    preferred_floors: list[int] = field(default_factory=list)
    avoid_floors: set[int] = field(default_factory=set)
    prefer_high_floor: bool = False
    prefer_low_floor: bool = False
    prefer_quiet: bool = False
    exact_room: int | None = None
    avoid_rooms: set[int] = field(default_factory=set)
    min_room_type: str | None = None
    prefer_larger_room: bool = False
    wants_adjacent_booking_id: str | None = None
    wants_adjacent_name: str | None = None
    wants_near_group: bool = False
    notes: list[str] = field(default_factory=list)


@dataclass
class MessageAnalysis:
    topics: list[str]
    escalate: bool
    needs_repair: bool
    repair_safety: bool
    mentioned_room: int | None
    reply_text: str


def _valid_hotel_room(num: int) -> bool:
    return num in (
        101, 102, 103, 104, 105,
        201, 202, 203, 204, 205,
        301, 302, 303, 304, 305,
        401, 402, 403, 404, 405,
    )


def parse_comment(comment: str | None) -> CommentPreferences:
    prefs = CommentPreferences(raw=(comment or "").strip())
    if not prefs.raw:
        return prefs

    text = prefs.raw.lower()

    # Negative floor / room constraints first so we don't also treat them as positive.
    neg_floor_pattern = re.compile(
        r"\b(?:not|no|avoid|except|hate|dislike|away from)\s+(?:the\s+)?(?:floor\s+)?(ground|first|second|third|fourth|1st|2nd|3rd|4th|top|[1-4])(?:\s+floor)?\b"
    )
    for m in neg_floor_pattern.finditer(text):
        word = m.group(1)
        if word in FLOOR_WORDS:
            prefs.avoid_floors.add(FLOOR_WORDS[word])
            prefs.notes.append(f"avoid_floor_{FLOOR_WORDS[word]}")

    neg_room_pattern = re.compile(r"\b(?:not|no|avoid|except)\s+(?:room\s+)?([1-4]0[1-5])\b")
    for m in neg_room_pattern.finditer(text):
        r = int(m.group(1))
        if _valid_hotel_room(r):
            prefs.avoid_rooms.add(r)
            prefs.notes.append(f"avoid_room_{r}")

    # "nothing above the second floor" / "scared of heights" / "fear of heights"
    above_match = re.search(
        r"\b(?:nothing|not|no higher than)\s+(?:above|higher than)\s+(?:the\s+)?(?:floor\s+)?(ground|first|second|third|fourth|1st|2nd|3rd|4th|[1-4])(?:\s+floor)?\b",
        text,
    )
    if above_match:
        max_fl = FLOOR_WORDS.get(above_match.group(1))
        if max_fl:
            for fl in (1, 2, 3, 4):
                if fl > max_fl:
                    prefs.avoid_floors.add(fl)
                    prefs.notes.append(f"avoid_floor_{fl}")
            prefs.prefer_low_floor = True
    if any(kw in text for kw in ("scared of heights", "fear of heights", "afraid of heights", "vertigo", "acrophobia")):
        prefs.prefer_low_floor = True
        prefs.avoid_floors.update((3, 4))
        prefs.notes.append("fear_of_heights")

    # Step-free / floor 1 mobility needs
    step_free_keywords = (
        "step free", "step-free", "stepfree", "wheelchair", "mobility", "no stairs",
        "cannot climb", "can't climb", "cant climb", "bad knee", "bad leg", "bad back",
        "crutches", "walker", "stroller", "pram", "buggy", "elderly", "disabled",
        "accessible", "disability", "ground floor", "ground-floor", "floor 1", "1st floor",
        "first floor", "no lift", "no elevator", "broken lift", "hurt knee", "hip replacement",
        "struggle with stairs", "difficulty with stairs", "stairs are hard",
    )
    if any(kw in text for kw in step_free_keywords) and 1 not in prefs.avoid_floors:
        if any(
            kw in text
            for kw in (
                "step free", "step-free", "stepfree", "wheelchair", "mobility", "no stairs",
                "cannot climb", "can't climb", "cant climb", "bad knee", "bad leg",
                "crutches", "walker", "stroller", "pram", "buggy", "elderly", "disabled",
                "accessible", "disability", "ground floor", "ground-floor", "no lift",
                "no elevator", "struggle with stairs", "difficulty with stairs",
                "hip replacement", "hurt knee", "stairs are hard",
            )
        ):
            prefs.require_floor_1 = True
            if 1 not in prefs.preferred_floors:
                prefs.preferred_floors.append(1)
            prefs.notes.append("require_floor_1")
        else:
            if 1 not in prefs.preferred_floors:
                prefs.preferred_floors.append(1)
            prefs.notes.append("prefer_floor_1")

    # Explicit positive floor mentions
    floor_patterns = [
        re.compile(r"\bfloor\s*([1-4])\b"),
        re.compile(r"\blevel\s*([1-4])\b"),
        re.compile(r"\b(first|second|third|fourth|1st|2nd|3rd|4th)\s+floor\b"),
    ]
    for pat in floor_patterns:
        for m in pat.finditer(text):
            # Skip if immediately preceded by negation
            prefix = text[max(0, m.start() - 15) : m.start()]
            if re.search(r"\b(?:not|no|avoid|except|hate|dislike)\s+(?:the\s+)?$", prefix):
                continue
            fl = FLOOR_WORDS.get(m.group(1))
            if fl and fl not in prefs.avoid_floors and fl not in prefs.preferred_floors:
                prefs.preferred_floors.append(fl)
                prefs.notes.append(f"prefer_floor_{fl}")

    # High / low floor preferences
    if any(kw in text for kw in ("high floor", "higher floor", "top floor", "upper floor", "great view", "good view", "nice view", "best view")):
        if 4 not in prefs.avoid_floors:
            prefs.prefer_high_floor = True
            prefs.notes.append("prefer_high_floor")

    if any(kw in text for kw in ("low floor", "lower floor", "bottom floor")):
        prefs.prefer_low_floor = True
        prefs.notes.append("prefer_low_floor")

    # Quiet / noise sensitive
    quiet_keywords = (
        "quiet", "light sleeper", "noise", "peaceful", "silent", "away from lift",
        "away from elevator", "away from road", "away from street", "away from lobby",
        "away from stairs", "away from kids", "away from families", "migraine", "insomnia",
        "need to sleep", "working night", "night shift", "studying", "exam", "sleeping baby",
    )
    if any(kw in text for kw in quiet_keywords):
        prefs.prefer_quiet = True
        prefs.notes.append("prefer_quiet")

    # Exact room request
    for m in re.finditer(r"\broom\s*([1-4]0[1-5])\b", text):
        prefix = text[max(0, m.start() - 15) : m.start()]
        if re.search(r"\b(?:not|no|avoid|except)\s+$", prefix):
            continue
        r = int(m.group(1))
        if _valid_hotel_room(r) and r not in prefs.avoid_rooms:
            prefs.exact_room = r
            prefs.notes.append(f"exact_room_{r}")
            break

    # Family / bigger room / crib hints
    family_keywords = ("family room", "crib", "cot", "baby bed", "extra bed", "rollaway", "bunk", "playpen")
    larger_keywords = (
        "spacious", "larger room", "bigger room", "larger bed", "bigger bed",
        "upgrade", "extra space", "joining me", "joining us", "is coming too",
        "extra guest", "two of us", "2 of us", "couple", "double bed",
    )
    if any(kw in text for kw in family_keywords):
        prefs.min_room_type = "family"
        prefs.notes.append("min_family")
    elif any(kw in text for kw in larger_keywords):
        prefs.prefer_larger_room = True
        prefs.min_room_type = "double"
        prefs.notes.append("prefer_larger")

    # Adjacent / group / connecting hints
    bk_match = re.search(r"\b(bk[-_]?\w+|b[-_]?\d{2,})\b", text)
    if any(kw in text for kw in ("next to", "adjacent", "connecting", "same floor", "close to", "near ", "together with", "traveling with", "travelling with")):
        prefs.wants_near_group = True
        if bk_match:
            prefs.wants_adjacent_booking_id = bk_match.group(1).upper()
        prefs.notes.append("wants_near_group")

    return prefs


def _has_any(text: str, patterns: tuple[str, ...]) -> bool:
    for p in patterns:
        if p.startswith("re:"):
            if re.search(p[3:], text):
                return True
        elif p in text:
            return True
    return False


def analyze_message(text: str, guest_name: str = "") -> MessageAnalysis:
    raw = (text or "").strip()
    low = raw.lower()
    topics: list[str] = []

    # 1. Safety (highest priority — 30 min SLA, escalate=True!)
    safety_patterns = (
        "hurt", "injur", "bleed", "blood", "cut my", "cut our", "cut on", "fell", "fall ",
        "slipped", "slippery", "tripped", "trip hazard", "burn", "scald", "electrocut",
        "electric shock", "spark", "smoke", "fire", "gas smell", "smell gas", "smells like gas",
        "carbon monoxide", "fumes", "broken glass", "shattered", "sharp edge", "exposed wire",
        "live wire", "locked in", "locked out", "trapped", "stuck in", "intruder", "break-in",
        "break in", "stranger", "unsafe", "danger", "hazard", "emergency", "ambulance",
        "hospital", "doctor", "faint", "unconscious", "allergic", "asthma", "threat",
        "assault", "violence", "police", "security", "panic", "smoke alarm", "alarm going off",
        "collapsed", "mold allergy", "chest pain", "can't breathe", "cannot breathe",
        "water near socket", "leaking onto", "flooding", "door won't lock", "lock broken",
        "broken lock", "doesn't lock", "does not lock", "can't lock", "cannot lock",
        # Multilingual (ES/FR/DE/IT/PT)
        "fuego", "humo", "incendio", "peligro", "emergencia", "herido", "sangre", "chispa", "gas ",
        "olor a gas", "atrapado", "seguridad", "ambulancia", "policía", "policia", "descarga eléctrica",
        "feu", "fumée", "urgence", "blessé", "danger", "étincelle", "gaz", "piégé", "sécurité",
        "feuer", "rauch", "notfall", "verletzt", "blut", "gefahr", "funke", "stromschlag", "sicherheit",
        "fuoco", "fumo", "emergenza", "ferito", "sangue", "pericolo", "scintilla", "sicurezza",
    )
    is_safety = _has_any(low, safety_patterns)
    if is_safety:
        topics.append("safety")

    # 2. Refund (escalate=True! NEVER promise money back!)
    refund_patterns = (
        "refund", "money back", "reimburs", "compensat", "discount", "partial refund",
        "full refund", "waive", "overcharg", "charged twice", "double charg", "billing error",
        "chargeback", "charge back", "free night", "voucher", "credit back", "pay back",
        "want my money", "give me back", "get my money", "reduction", "money-back",
        "knock off", "take off the bill", "price off", "reduce the price", "lower the bill",
        "complain about the bill", "refunded",
        # Multilingual (ES/FR/DE/IT/PT)
        "reembolso", "devolucion", "devolución", "devuelvan", "dinero de vuelta", "descuento", "compensación", "compensacion",
        "remboursement", "rembourser", "réduction", "dédommagement", "mon argent",
        "erstattung", "rückerstattung", "geld zurück", "rabatt", "entschädigung",
        "rimborso", "ridare i soldi", "sconto", "risarcimento",
        "reembolso", "dinheiro de volta", "desconto",
    )
    is_refund = _has_any(low, refund_patterns)
    if is_refund:
        topics.append("refund")

    # 3. Room problem (maintenance / housekeeping / defect)
    room_problem_patterns = (
        "broken", "doesn't work", "does not work", "not working", "stopped working",
        "out of order", "faulty", "defect", "malfunction", "leak", "drip", "flood",
        "air con", "air-con", "aircon", "a/c", "heating", "heater", "radiator",
        "thermostat", "freezing", "boiling", "boiler", "no hot water", "no water",
        "cold water only", "water pressure", "shower", "toilet", "flush", "faucet",
        "drain", "clog", "blocked", "wifi", "wi-fi", "internet", "television",
        "remote", "bulb", "socket", "outlet", "plug", "power", "electric", "fuse",
        "tripped breaker", "fridge", "kettle", "window", "curtain", "blind",
        "handle", "hinge", "keycard", "key card", "mattress", "pillow", "sheet",
        "towel", "stain", "dirty", "filthy", "smell", "stink", "damp", "mould",
        "mold", "insect", "cockroach", "spider", "mouse", "mice", "rodent",
        "hairdryer", "hair dryer", "mirror", "chair", "table", "squeak",
        "no electricity", "crack", "hole", "loose", "peeling", "spark",
        "smoke alarm", "blind stuck", "jammed", "stuck", "won't close",
        "won't open", "cannot close", "cannot open",
        "re:\\blight(?:s|ing)?\\b", "re:\\blamp\\b", "re:\\btap\\b", "re:\\bsink\\b",
        "re:\\bbath\\b", "re:\\block(?:ed)?\\b", "re:\\bbed\\b",
        "re:\\bbug(?:s)?\\b", "re:\\bant(?:s)?\\b", "re:\\biron\\b",
        "re:\\bac\\b", "re:\\btv\\b", "re:\\bfan\\b", "re:\\bsafe\\b",
        "door broken", "broken door", "door stuck", "door jammed", "door handle",
        "door lock", "door won't", "door doesn't", "door does not", "door hinge",
        # Multilingual (ES/FR/DE/IT/PT)
        "ducha", "no funciona", "roto", "rota", "averiado", "fuga", "gotea", "gotera",
        "agua fría", "agua fria", "poca agua", "sin agua", "aire acondicionado", "calefacción",
        "calefaccion", "inodoro", "váter", "lavabo", "desagüe", "grifo", "enchufe", "bombilla",
        "cerradura", "puerta", "ventana", "arreglar", "reparar", "reparación", "humedad",
        "douche", "ne marche pas", "ne fonctionne pas", "cassé", "cassée", "fuite", "eau froide",
        "climatisation", "chauffage", "toilettes", "robinet", "serrure", "fenêtre", "réparer",
        "dusche", "funktioniert nicht", "kaputt", "leck", "kaltes wasser", "klimaanlage",
        "heizung", "toilette", "wasserhahn", "schloss", "fenster", "reparieren", "defekt",
        "doccia", "non funziona", "rotto", "rotta", "perdita", "acqua fredda", "aria condizionata",
        "riscaldamento", "rubinetto", "serratura", "finestra", "riparare", "guasto",
        "chuveiro", "não funciona", "quebrado", "vazamento", "torneira", "consertar",
    )
    is_room_problem = _has_any(low, room_problem_patterns)
    if is_room_problem:
        topics.append("room_problem")

    # 4. Noise
    noise_patterns = (
        "noise", "noisy", "loud", "music", "party", "banging", "shouting", "screaming",
        "barking", "stomping", "construction", "drilling", "hammering", "slamming",
        "argu", "fighting", "club", "traffic", "footstep", "thin wall", "can't sleep",
        "cannot sleep", "keep me awake", "keeping us awake", "kept awake", "kept me up",
        "next door", "above us", "upstairs", "corridor", "hallway", "elevator", "lift noise",
        # Multilingual
        "ruido", "ruidoso", "música", "musica", "fiesta", "no puedo dormir", "molestia",
        "bruit", "bruyant", "musique", "fête", "ne peux pas dormir",
        "lärm", "laut", "musik", "kann nicht schlafen",
        "rumore", "rumoroso", "musica", "festa", "non riesco a dormire",
        "barulho", "barulhento", "não consigo dormir",
    )
    is_noise = _has_any(low, noise_patterns)
    if is_noise:
        topics.append("noise")

    # 5. Late arrival
    late_patterns = (
        "late arrival", "arrive late", "arriving late", "check in late", "checking in late",
        "delayed", "flight delay", "train delay", "running late", "stuck in traffic",
        "arrive after", "arriving after", "coming late", "be there late", "past midnight",
        "after 22", "after 10", "after 9", "after 8", "miss check-in", "miss checkin",
        "late tonight", "arriving at 2", "arriving around 2", "won't arrive until",
        "will not arrive until", "delay", "eta ", "around 11pm", "around 10pm", "after 11",
        # Multilingual
        "llegada tarde", "llegaré tarde", "llegaremos tarde", "retraso", "retrasado", "vuelo retrasado",
        "arrivée tardive", "en retard", "vol retardé", "arriverai tard",
        "späte anreise", "verspätung", "komme spät", "flug verspätet",
        "arrivo in ritardo", "in ritardo", "volo in ritardo", "arriverò tardi",
        "chegada tardia", "atrasado", "vou chegar tarde",
    )
    is_late = _has_any(low, late_patterns)
    if is_late:
        topics.append("late_arrival")

    # 6. Early check-in
    early_patterns = (
        "early check-in", "early checkin", "early check in", "check in early",
        "checking in early", "arrive early", "arriving early", "room ready early",
        "earlier than", "before check-in", "before checkin", "before 15", "before 14",
        "before 3", "drop off bags", "drop bags", "leave my bags", "store luggage",
        "luggage storage", "bag storage", "early arrival", "get in early", "come early",
        # Multilingual
        "antes del check-in", "llegar temprano", "entrar antes", "dejar maletas", "equipaje",
        "arriver tôt", "enregistrement anticipé", "avant le check-in", "bagages",
        "früher einchecken", "frühe anreise", "gepäck", "vor dem check-in",
        "check-in anticipato", "arrivare presto", "prima del check-in", "bagagli",
        "check-in antecipado", "chegar cedo", "malas",
    )
    is_early = _has_any(low, early_patterns)
    if is_early:
        topics.append("early_checkin")

    # 7. Lost property
    lost_patterns = (
        "left behind", "forgot my", "forgot our", "forgot a ", "forgotten", "lost my",
        "lost our", "missing my", "missing our", "left my", "left our", "left in room",
        "left in the room", "left a ", "found my", "did i leave", "did we leave",
        "charger", "passport", "wallet", "headphones", "earring", "bracelet",
        "necklace", "teddy", "stuffed animal", "glasses", "spectacles", "umbrella",
        "laptop", "ipad", "tablet", "keys in", "jacket in", "coat in", "ring in",
        "watch in", "phone in", "bag in", "lost property", "lost and found",
        "handed it in", "handed in",
        # Multilingual
        "olvidé", "olvide", "dejé", "deje", "perdido", "perdida", "objeto perdido", "chaqueta", "cargador",
        "oublié", "laissé", "perdu", "objets trouvés", "veste", "chargeur",
        "vergessen", "liegen lassen", "verloren", "fundbüro", "jacke", "ladegerät",
        "dimenticato", "lasciato", "perso", "oggetti smarriti", "giacca", "caricatore",
        "esqueci", "deixei", "perdido", "jaqueta", "carregador",
    )
    is_lost = _has_any(low, lost_patterns)
    if is_lost:
        topics.append("lost_property")

    # 8. Question
    question_patterns = (
        "?", "what time", "where is", "where are", "how do", "how can", "is there",
        "are there", "do you have", "do you offer", "can i ", "can we ", "could i ",
        "could we ", "would it be possible", "breakfast", "parking", "password",
        "check-out time", "checkout time", "check out time", "gym", "pool",
        "restaurant", "direction", "taxi", "shuttle", "airport", "pet", "smoking",
        "extra towel", "extra pillow", "ironing", "adapter", "laundry", "recommendation",
    )
    is_question = _has_any(low, question_patterns)
    if is_question:
        topics.append("question")

    # Deduplicate and filter to allowed enum, ensure at least one topic if totally ambiguous
    clean_topics = [t for t in ALLOWED_TOPICS if t in topics]
    if not clean_topics:
        clean_topics = ["question"]

    # Determine if a repair person should be dispatched
    repair_keywords = (
        "broken", "doesn't work", "does not work", "not working", "stopped working",
        "out of order", "faulty", "defect", "malfunction", "leak", "drip", "flood",
        "no hot water", "no water", "toilet", "flush", "drain", "clog", "blocked",
        "faucet", "shower", "heating", "heater", "radiator", "thermostat",
        "air con", "air-con", "aircon", "boiler", "bulb", "socket",
        "outlet", "plug", "power", "electric", "fuse", "breaker", "spark", "window",
        "handle", "hinge", "fridge", "kettle", "television",
        "smoke alarm", "broken glass", "exposed wire", "live wire",
        "jammed", "stuck", "won't close", "won't open", "cannot close", "cannot open",
        "re:\\blight(?:s|ing)?\\b", "re:\\blamp\\b", "re:\\btap\\b", "re:\\bsink\\b",
        "re:\\block(?:ed)?\\b", "re:\\btv\\b", "re:\\bfan\\b",
        "re:\\bsafe\\b", "re:\\bac\\b", "re:\\ba/c\\b",
        "door broken", "broken door", "door stuck", "door jammed", "door handle",
        "door lock", "door won't", "door doesn't", "door does not", "door hinge",
        # Multilingual (ES/FR/DE/IT/PT)
        "ducha", "no funciona", "roto", "rota", "averiado", "fuga", "gotea", "gotera",
        "poca agua", "sin agua", "aire acondicionado", "calefacción", "calefaccion",
        "inodoro", "lavabo", "desagüe", "grifo", "enchufe", "bombilla", "cerradura",
        "arreglar", "reparar", "reparación",
        "douche", "ne marche pas", "ne fonctionne pas", "cassé", "cassée", "fuite",
        "climatisation", "chauffage", "toilettes", "robinet", "serrure", "réparer",
        "dusche", "funktioniert nicht", "kaputt", "leck", "klimaanlage", "heizung",
        "wasserhahn", "schloss", "reparieren", "defekt",
        "doccia", "non funziona", "rotto", "rotta", "perdita", "aria condizionata",
        "riscaldamento", "rubinetto", "serratura", "riparare", "guasto",
        "chuveiro", "não funciona", "quebrado", "vazamento", "torneira", "consertar",
    )
    # Exclude pure wifi password questions or pure housekeeping (dirty/stain/towel/noise/refund-only)
    non_repair_only = (
        "wifi password" in low or "wi-fi password" in low
    ) and not _has_any(low, ("broken", "leak", "drip", "shower", "toilet", "heater", "lock", "lamp", "socket", "spark", "window", "door", "heating", "air con"))
    needs_repair = (not non_repair_only) and _has_any(low, repair_keywords)
    # Avoid false positive repair on "forgot my charger" or "left my key" or "door noise"
    if needs_repair and is_lost and not is_room_problem:
        needs_repair = False
    if needs_repair and is_noise and not _has_any(low, ("broken", "leak", "drip", "shower", "toilet", "flush", "heater", "heating", "air con", "air-con", "aircon", "lock", "spark", "socket", "bulb", "light", "lamp", "window", "tap", "faucet", "drain", "clog", "blocked", "boiler", "no hot water", "no water", "fridge", "kettle", "smoke alarm", "broken glass", "exposed wire", "live wire")):
        needs_repair = False
    if needs_repair and is_late and not is_room_problem:
        needs_repair = False

    # Escalation rule: strictly True for refund or safety, False for everything else
    escalate = ("refund" in clean_topics) or ("safety" in clean_topics)

    # Check if message explicitly references a room number
    mentioned_room: int | None = None
    m = re.search(r"\b(?:room\s*)?([1-4]0[1-5])\b", low)
    if m:
        candidate = int(m.group(1))
        if _valid_hotel_room(candidate):
            mentioned_room = candidate

    reply_text = _build_reply_text(clean_topics, needs_repair, is_safety, is_refund, guest_name)
    return MessageAnalysis(
        topics=clean_topics,
        escalate=escalate,
        needs_repair=needs_repair,
        repair_safety=is_safety and needs_repair,
        mentioned_room=mentioned_room,
        reply_text=reply_text,
    )


def _build_reply_text(
    topics: list[str],
    needs_repair: bool,
    is_safety: bool,
    is_refund: bool,
    guest_name: str,
) -> str:
    greeting = f"Hello {guest_name}," if guest_name else "Hello,"
    parts: list[str] = [greeting]

    if is_safety:
        parts.append(
            "Thank you for alerting us immediately. Your safety is our top priority — "
            "I have escalated this to our manager right away for urgent attention."
        )
    if needs_repair:
        parts.append(
            "I am sorry for the issue in your room. I have logged a maintenance request "
            "and our repair technician will attend to it as soon as possible."
        )
    elif "room_problem" in topics:
        parts.append(
            "I am sorry to hear about the issue with your room. We have noted it and "
            "our team is looking into it promptly."
        )
    if "noise" in topics:
        parts.append(
            "We apologize for the disturbance and will look into reducing the noise right away."
        )
    if "late_arrival" in topics:
        parts.append(
            "Thank you for letting us know about your late arrival. We have noted it on your booking "
            "and will keep your room ready for you."
        )
    if "early_checkin" in topics:
        parts.append(
            "Thank you for letting us know you may arrive early. We cannot guarantee an early room "
            "until it is vacated and cleaned, but we will prioritize having a suitable room ready when possible."
        )
    if "lost_property" in topics:
        parts.append(
            "We have logged your lost property report and will check with housekeeping right away "
            "and follow up as soon as we have an update."
        )
    if is_refund:
        parts.append(
            "I have escalated your request regarding billing/charges to our manager for review. "
            "Only a manager can make decisions on refunds, so they will follow up with you directly."
        )
    if "question" in topics and len(parts) == 1:
        parts.append(
            "Thank you for reaching out. We have received your message and our front desk team "
            "will be happy to assist you."
        )

    parts.append("Kind regards, Azzurro Hotels Reception")
    return " ".join(parts)


@dataclass
class NoticeAction:
    rooms_to_block: list[int] = field(default_factory=list)
    floors_to_block: list[int] = field(default_factory=list)
    must_be_empty: bool = False
    must_be_clean: bool = False
    deadline_minutes: int | None = None
    hold_until_minutes: int | None = None
    raw: str = ""


def parse_notice(text: str) -> NoticeAction:
    """Extract actionable room/floor closures, evacuations, and deadlines from a plain-English notice."""
    from models import parse_hotel_minutes

    act = NoticeAction(raw=(text or "").strip())
    low = act.raw.lower()

    # Check if notice asks to empty/move guests/close/keep clean
    must_empty = any(
        kw in low
        for kw in (
            "empty", "moved", "move guest", "move all", "evacuat", "vacate",
            "out of service", "closed", "close ", "shut down", "unavailable",
            "fumigat", "inspection", "inspector", "no guests", "clear ",
        )
    )
    must_clean = "clean" in low
    act.must_be_empty = must_empty
    act.must_be_clean = must_clean

    # Extract explicit valid room numbers mentioned
    for m in re.finditer(r"\b([1-4]0[1-5])\b", low):
        rnum = int(m.group(1))
        if _valid_hotel_room(rnum) and rnum not in act.rooms_to_block:
            act.rooms_to_block.append(rnum)

    # Extract explicit floor numbers mentioned (only if phrased as floor N / Nth floor)
    if must_empty:
        for pat in (
            re.compile(r"\bfloor\s*([1-4])\b"),
            re.compile(r"\b(first|second|third|fourth|1st|2nd|3rd|4th)\s+floor\b"),
        ):
            for m in pat.finditer(low):
                fl = FLOOR_WORDS.get(m.group(1))
                if fl and fl not in act.floors_to_block:
                    act.floors_to_block.append(fl)

    # Extract deadline time (e.g. "at 16:41", "by 15:00", "before 4:30pm")
    time_match = re.search(r"\b(?:at|by|before|from|until)\s+(\d{1,2}:\d{2}(?:\s*[ap]m)?)\b", low)
    if time_match:
        t_min = parse_hotel_minutes(time_match.group(1).replace(" ", ""))
        act.deadline_minutes = t_min
        if t_min is not None:
            if "one hour" in low or "1 hour" in low or "an hour" in low:
                act.hold_until_minutes = t_min + 60
            elif "two hours" in low or "2 hours" in low:
                act.hold_until_minutes = t_min + 120
            else:
                dur_m = re.search(r"\bfor\s+(\d+)\s*(minute|min|hour|hr)s?\b", low)
                if dur_m:
                    val = int(dur_m.group(1))
                    unit = dur_m.group(2)
                    act.hold_until_minutes = t_min + (val * 60 if unit.startswith("h") else val)

    return act

