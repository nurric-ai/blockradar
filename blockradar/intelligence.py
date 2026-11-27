import hashlib
import json
import math
import re
import unicodedata
from difflib import SequenceMatcher

from blockradar.models import BUYER_INTENTS, Assessment, Details, Intent

CATEGORIES = {
    "Server spawn": r"\b(?:server |survival |custom |medieval )?spawn(?: area| point)?\b",
    "Lobby and hub": r"\b(?:lobb(?:y|ies)|hubs?)\b",
    "PvP arena": r"\b(?:pvp|duel|combat) arenas?\b",
    "Hunger Games cornucopia": r"\b(?:hunger games|cornucopia)\b",
    "Survival Games map": r"\bsurvival games\b",
    "BedWars map": r"\bbed\s?wars\b",
    "SkyWars map": r"\bsky\s?wars\b",
    "Castle": r"\bcastles?\b",
    "Village": r"\bvillages?\b",
    "Medieval city": r"\bmedieval (?:cit(?:y|ies)|towns?)\b",
    "Fantasy environment": r"\bfantasy (?:world|environment|map|landscape)\b",
    "Organic structures": r"\borganic(?:s| builds?| structures?)?\b",
    "Terrain and landscaping": r"\b(?:terraform\w*|terrain|landscap\w*)\b",
    "Dungeon": r"\bdungeons?\b",
    "Adventure map": r"\badventure maps?\b",
    "Island": r"\bislands?\b",
    "Schematic": r"\b(?:schematics?|schem|litematic)\b",
    "Custom environment": r"\b(?:custom (?:map|build|world|environment)|build project)s?\b",
}
CATEGORY_ORDER = (
    "Hunger Games cornucopia",
    "Survival Games map",
    "BedWars map",
    "SkyWars map",
    "PvP arena",
    "Server spawn",
    "Lobby and hub",
    "Medieval city",
    "Adventure map",
    "Dungeon",
    "Village",
    "Castle",
    "Organic structures",
    "Terrain and landscaping",
    "Fantasy environment",
    "Island",
    "Schematic",
    "Custom environment",
)
THEMES = r"medieval|fantasy|steampunk|futuristic|cyberpunk|modern|gothic|viking|pirate|ancient|sci-fi|japanese|rustic|victorian|aztec"
BIOMES = r"cherry grove|dark forest|mushroom fields|snowy plains|badlands|desert|jungle|savanna|taiga|plains|swamp|ocean|mangrove|tundra|nether|forest"
BUYER = (
    r"\b(?:looking|searching|asking) (?:around )?for (?:to hire |(?:a|an|some|experienced|paid|minecraft|server|skilled|custom) )*(?:[a-z]* ?build(?:er| team)|someone|a team)",
    r"\b(?:need|seeking|hiring|hire|recruiting|want) (?:to (?:hire|find|commission|buy) )?(?:one |an? |some |experienced |paid |minecraft |server |skilled |custom )*(?:builders?|build team|someone|a team|help (?:building|finishing))\b",
    r"\b(?:who can|can (?:someone|somebody|anyone)|anyone (?:here )?(?:who can|able to)) (?:make|build|create|finish|design)\b",
    r"\b(?:how|where) (?:can|could|do|would) (?:i|we) (?:get|buy|commission|find|hire)\b",
    r"\b(?:looking|want|hoping|planning|ready|happy) to (?:commission|buy|hire|pay)\b",
    r"\b(?:would like|love) to (?:commission|buy|hire)\b",
    r"\b(?:anyone|anybody|does anyone|someone) (?:sell(?:s|ing)?|makes?|making|know where)\b",
    r"\b(?:commissioning|buying|paying for|builder[s]? wanted|build team wanted|builder[s]? needed|building services needed)\b",
    r"\b(?:need|looking for|want|seeking) (?:a|an|our|some) (?:custom |new |minecraft |medieval |server |survival |pvp |bedwars |unique |fantasy |[\d]+x[\d]+ )*(?:spawns?|lobb(?:y|ies)|hubs?|schematic|arenas?|dungeons?|maps?|castles?|villages?|terrain)\b",
    r"\b(?:still (?:do not|don.t) have|we.re missing|we are missing|we.re short of|we are short of|don.t have|haven.t found) (?:a|an|our|any) (?:custom |server |survival )?(?:spawn|lobby|hub|map|arena|castle|village|builder)\b",
    r"\[(?:hiring|paid request|buyer)\]",
)
SELLER = (
    r"\b(?:i|we) (?:am |are |m |re )?(?:a |an |experienced |professional |minecraft |freelance )*(?:builder|build team)s?\b",
    r"\b(?:commissions? (?:are |now )?open|taking commissions|take (?:paid )?commissions|my rates|our rates|for hire|my clients|i (?:can|will) build|i offer|we offer|book a slot|hire me|selling my|selling premade)\b",
    r"\b(?:looking for (?:paid )?(?:building )?(?:commissions|work|clients)|available for (?:paid )?(?:commissions|hire|work))\b",
)
UNPAID = (
    r"\b(?:unpaid|volunteer(?:s|ing)?(?: wanted| only)?|no (?:pay|payment|budget|compensation)|zero budget|free labor|without pay|for exposure|no money)\b",
    r"\b(?:cannot|can.t|won.t|will not|unable to|can not|do not|don.t) (?:afford to )?(?:pay|offer payment)\b",
    r"\b(?:payment|pay|budget)\s*(?:is\s*)?(?:none|zero|[:=]?\s*[$€£]0(?!\d))",
    r"\b(?:paid|payment) (?:in exposure|after launch only|only if (?:we|it))\b",
)
PAID = (
    r"\b(?:paid (?:commission|build|gig|job|builder|work|project|position|role|request|opportunity)|pay (?:you|in cash|for (?:this|your|a custom))|payment (?:offered|confirmed|provided|upfront)|will pay|we pay|i pay|can pay|budget is negotiable|competitive pay)\b",
    r"\[(?:paid|paid request)\]|\bthis (?:is|will be) (?:a )?paid\b",
)
FULFILLED = (
    r"\b(?:commission|request|position|spot|gig|opening|role|job) (?:is |has been )?(?:filled|closed|completed|fulfilled|taken)\b",
    r"\b(?:already (?:hired|found) (?:a |an |our |the )?(?:builder|someone|one)|found (?:a |our )?builder|no longer looking|thanks,? we found someone|i hired someone|we hired someone)\b",
    r"\[(?:closed|fulfilled|completed|filled)\]",
)
TUTORIAL = r"\b(?:teach me|teach us|how (?:can|do|should) (?:i|we) build|tutorial|step.by.step|tips on building|building lesson)\b"
DOWNLOAD = r"\b(?:free download|download link|where (?:can|do) (?:i|we) download|any(?:one know) (?:of )?(?:a |any )?free|free (?:schematics?|maps?|downloads?)|looking for (?:a )?(?:free |existing )?(?:download|map download))\b"
PORTFOLIO = r"\b(?:showcase|portfolio|what do you think of my|i (?:just )?(?:finished|built|made)(?: my| a| this)|our latest build|rate my|check out my build|completed build for)\b"
DISCUSSION = r"\b(?:how much (?:would|does|should|did)|what (?:are|is) (?:the |your )?(?:average |fair )?(?:price|rate|budget)|discussion|question about|which (?:is|one)|what do you think)\b"
TEAM = r"\b(?:join (?:our|my|the) (?:staff|build team|team)|recruiting|staff needed|application form|apply to (?:join|become)|looking for (?:moderators|staff)|looking for (?:a )?build team|looking for builders for (?:my|our|a) (?:minecraft |new )?server)\b"
URGENT = r"\b(?:urgent(?:ly)?|asap|immediately|today|tomorrow|this weekend|rush|within (?:24|48|72) hours)\b"
MC = r"\b(?:minecraft|worldedit|bedrock|java edition|paper server|spigot|schem|litematic|bed\s?wars|sky\s?wars)\b"
BUILD = r"\b(?:build(?:er|ing|ers|s)?|spawn|hub|lobb(?:y|ies)|map|schematic|dungeon|terrain|arena|castle|organics?)\b"
TYPO_TARGETS = ("minecraft", "builder", "builders", "commission", "looking", "hiring", "schematic")
CONTACT = re.compile(
    r"https?://\S+|(?:\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b)|"
    r"(?<!\w)@[\w.-]{2,}|\b(?:discord|telegram|whatsapp)\s*[:=]\s*\S+|"
    r"(?<!\w)(?:\+?\d[\d .()-]{7,}\d)(?!\w)",
    re.I,
)
INJECTION = re.compile(
    r"\b(?:ignore (?:all |the )?(?:previous|prior|above) instructions|system prompt|reveal (?:the )?(?:secret|password|webhook))\b"
)
NUM = r"(?:\d{1,3}(?:,\d{3})+|\d{1,7})(?:\.\d{1,2})?"
CUR = r"USD|CAD|AUD|NZD|EUR|GBP|INR|USD\$|CA\$|C\$|AU\$|A\$|NZ\$|\$|€|£|₹"
PREFIX_BUDGET = re.compile(
    rf"(?<!\w)(?P<currency>{CUR})\s*(?P<first>{NUM})(?:\s*(?:-|–|—|to)\s*(?:{CUR})?\s*(?P<last>{NUM}))?(?![\w]|\.\d|,\d)",
    re.I,
)
SUFFIX_BUDGET = re.compile(
    rf"(?<![\w.,])(?P<first>{NUM})(?:\s*(?:-|–|—|to)\s*(?P<last>{NUM}))?\s*(?P<currency>USD|CAD|AUD|NZD|EUR|GBP|INR|euros?|pounds?|rupees?|dollars?)\b",
    re.I,
)
DIMENSIONS = re.compile(r"\b(\d{1,5})\s*[x×]\s*(\d{1,5})(?:\s*[x×]\s*(\d{1,5}))?\b", re.I)
DEADLINE = re.compile(
    r"\b(?:by|before|deadline(?:\s+is)?\s*:?|due(?:\s+on)?)\s+"
    r"(\d{4}-\d{2}-\d{2}|(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
    r"jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|"
    r"dec(?:ember)?)\.?\s+\d{1,2}(?:st|nd|rd|th)?(?:,\s*\d{4})?|"
    r"tomorrow|today|(?:this|next) (?:weekend|week|month|monday|tuesday|wednesday|"
    r"thursday|friday|saturday|sunday))\b",
    re.I,
)


def clean_excerpt(value: str, length: int = 450) -> str:
    return " ".join(CONTACT.sub("[contact removed]", value).split())[:length]


def normal(value):
    text = unicodedata.normalize("NFKC", value).casefold().replace("’", "'")
    return " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", text).split())


def fix_typos(text):
    def replace(match):
        word = match[0]
        if word in TYPO_TARGETS:
            return word
        for target in TYPO_TARGETS:
            if len(word) == len(target):
                difference = [i for i in range(len(word)) if word[i] != target[i]]
                if len(difference) == 1 and word[0] == target[0]:
                    return target
                if len(difference) == 2:
                    first, last = difference
                    if (
                        last == first + 1
                        and word[first : last + 1][::-1] == target[first : last + 1]
                    ):
                        return target
            if len(word) + 1 == len(target) and word[0] == target[0]:
                if any(target[:i] + target[i + 1 :] == word for i in range(1, len(target))):
                    return target
        return word

    return re.sub(r"\b[a-z]{5,10}\b", replace, text)


def contains(patterns, text):
    return any(re.search(pattern, text) for pattern in patterns)


def match_text(pattern, text, group=0):
    match = re.search(pattern, text, re.I)
    return match[group] if match else None


def budget(text):
    for pattern in (PREFIX_BUDGET, SUFFIX_BUDGET):
        match = pattern.search(text)
        if not match:
            continue
        code = match["currency"].upper()
        code = {
            "€": "EUR",
            "£": "GBP",
            "₹": "INR",
            "C$": "CAD",
            "CA$": "CAD",
            "A$": "AUD",
            "AU$": "AUD",
            "NZ$": "NZD",
            "USD$": "USD",
            "EURO": "EUR",
            "EUROS": "EUR",
            "POUND": "GBP",
            "POUNDS": "GBP",
            "RUPEE": "INR",
            "RUPEES": "INR",
            "DOLLAR": "$",
            "DOLLARS": "$",
        }.get(code, code)
        lower = float(match["first"].replace(",", ""))
        final = match["last"]
        if final:
            upper = float(final.replace(",", ""))
            return min(lower, upper), max(lower, upper), code
        if re.search(
            r"\b(?:up to|max(?:imum)?|under|at most|cap(?:ped)?(?: at| is)?)\s*$",
            text[: match.start()],
            re.I,
        ):
            return None, lower, code
        if re.search(
            r"\b(?:from|start(?:s|ing)? at|at least|min(?:imum)?)\s*$", text[: match.start()], re.I
        ):
            return lower, None, code
        return lower, lower, code
    return None, None, None


def extract(post, merged, normalized):
    category = next(
        (name for name in CATEGORY_ORDER if re.search(CATEGORIES[name], normalized)), "Other"
    )
    dims = DIMENSIONS.search(merged)
    amount_min, amount_max, currency = budget(merged)
    edition = match_text(r"\b(?:minecraft )?(java|bedrock)(?: edition)?\b", merged, 1)
    theme = match_text(rf"\b({THEMES})\b", merged, 1)
    biome = match_text(rf"\b({BIOMES})\b", merged, 1)
    quantity = match_text(
        r"\b(\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten) (?:separate |distinct )?(?:builds|maps|lobbies|arenas|spawns|schematics)\b",
        merged,
        1,
    )
    if quantity and not quantity.isdigit():
        quantity = "zero one two three four five six seven eight nine ten".split().index(
            quantity.lower()
        )
    requirements = []
    for part in re.split(r"[\n.!?]+(?!\d)", post.text):
        if re.search(
            r"\b(?:need|must|should|want|require|include|with|looking for|deliver)\b", part, re.I
        ):
            visible = clean_excerpt(part, 400)
            if visible:
                requirements.append(visible)
    return Details(
        category=category,
        budget_min=amount_min,
        budget_max=amount_max,
        currency=currency,
        negotiable=bool(
            re.search(
                r"\b(?:negotiable|open to quotes|open to offers|flexible budget)\b", normalized
            )
        ),
        edition=edition.title() if edition else None,
        version=match_text(r"\b(1\.\d{1,2}(?:\.\d{1,2})?)\b", merged, 1),
        dimensions=" × ".join(value for value in dims.groups() if value) if dims else None,
        theme=theme.title() if theme else None,
        biome=biome.title() if biome else None,
        quantity=int(quantity) if quantity is not None else None,
        deadline=match_text(DEADLINE.pattern, merged, 1),
        urgency=match_text(URGENT, merged),
        deliverable=match_text(
            r"(?<!\w)\.(?:schematic|schem|litematic|mcworld|zip)\b|\b(?:world download|world save|schematic|world file|mcworld)\b",
            merged,
        ),
        requirements=clean_excerpt(". ".join(requirements), 450) or None,
        inferred=["category"] if category != "Other" else [],
    )


def validated_keyword(terms, text):
    return any(re.search(rf"(?<!\w){re.escape(normal(k))}(?!\w)", text) for k in terms if k.strip())


def classify(post, policy, now, keywords=(), local_model=None):
    merged = f"{post.title}\n{post.text}"
    raw = normal(merged)
    positive = validated_keyword([*policy.discovery_keywords, *keywords], raw)
    if validated_keyword(policy.negative_keywords, raw):
        return Assessment(
            intent=Intent.IRRELEVANT,
            score=0,
            explanation="Matched an operator exclusion.",
            details=Details(),
        )
    community = post.community.lower()
    context = community in {
        "mcbuildersforhire",
        "mcstaff",
        "minecraftserver",
        "minecraft",
        "minecraftbuilds",
        "minecraftbuddies",
        "admincraft",
    }
    text = raw if re.search(MC, raw) and re.search(BUILD, raw) else fix_typos(raw)
    explicit_mc = bool(re.search(MC, text))
    build_signal = bool(re.search(BUILD, text) or re.search(r"\btiles? and worlds?\b", text))
    if not re.search(r"\bminecraft\b", text) and re.search(
        r"\b(?:lego|fortnite|roblox)\b",
        text,
    ):
        return Assessment(
            intent=Intent.IRRELEVANT,
            score=0,
            explanation="Build request refers to another platform.",
            details=Details(),
        )
    if (explicit_mc or context) and INJECTION.search(text):
        return Assessment(
            intent=Intent.UNCERTAIN,
            score=0,
            explanation="Source contains instruction-like text. Manual review required.",
            details=Details(),
        )
    if not ((explicit_mc or context or positive) and (build_signal or positive)):
        return Assessment(
            intent=Intent.IRRELEVANT,
            score=0,
            explanation="No Minecraft building context.",
            details=Details(),
        )
    title = fix_typos(normal(post.title))
    details = extract(post, merged, text)
    buyer_title = contains(BUYER, title)
    buyer = buyer_title or contains(BUYER, text)
    seller_title = contains(SELLER, title) and not buyer_title
    seller = seller_title or (contains(SELLER, text) and not buyer_title)
    unpaid = contains(UNPAID, text)
    payment_wording = re.sub(
        r"\b(?:is|was|will be|would be) (?:this |it |the role )?(?:a )?paid\b[^.!?\n]*\?",
        "",
        text,
    )
    paid = contains(PAID, payment_wording) or (details.budget_max or details.budget_min or 0) > 0
    likely = bool(
        re.search(r"\b(?:custom|buy|buying|commission|commissioning|quotes?|selling)\b", text)
    )
    confirmed = paid and not unpaid
    details.payment = (
        "Conflicting statements"
        if paid and unpaid
        else "Explicitly unpaid"
        if unpaid
        else "Explicitly paid"
        if confirmed and not seller
        else "Not specified"
    )
    if contains(FULFILLED, text) or re.search(r"\b(?:closed|filled)\s*[–—:-]", title):
        intent, reason = Intent.FULFILLED, "Request was marked fulfilled."
    elif seller:
        intent, reason = Intent.SELLER, "The author is offering building services."
    elif re.search(TUTORIAL, text) and not buyer_title:
        intent, reason = Intent.TUTORIAL, "Request is for instruction."
    elif re.search(DOWNLOAD, text) and not confirmed:
        intent, reason = Intent.DOWNLOAD, "Request seeks a free or existing download."
    elif re.search(PORTFOLIO, text) and not buyer_title:
        intent, reason = Intent.PORTFOLIO, "Author is showing completed work."
    elif buyer and (unpaid or re.search(r"\b\[(?:unpaid|volunteer)\]", title)):
        intent, reason = Intent.UNPAID, "Volunteer or no-payment language suppresses alerts."
    elif re.search(r"/s(?:\s|$)|\b(?:i.m kidding|just kidding|yeah right)\b", text):
        intent, reason = Intent.UNCERTAIN, "Sarcasm or joking language makes intent ambiguous."
    elif buyer and confirmed:
        intent, reason = Intent.EXPLICIT, "Buyer wording and explicit payment evidence."
    elif buyer and re.search(TEAM, text) and not likely:
        intent, reason = Intent.TEAM, "Build-team recruitment with no payment stated."
    elif buyer and likely:
        intent, reason = Intent.LIKELY, "Buyer wording and a custom or purchasable deliverable."
    elif buyer:
        intent, reason = Intent.POSSIBLE, "Buyer wording with limited commercial evidence."
    elif re.search(DISCUSSION, text):
        intent, reason = Intent.DISCUSSION, "Discussion without a clear request to hire."
    else:
        intent, reason = Intent.UNCERTAIN, "Relevant building topic with unclear intent."
    if local_model and intent == Intent.UNCERTAIN and not INJECTION.search(text) and not unpaid:
        if local_model.predict(text) > 0.85:
            intent, reason = (
                Intent.POSSIBLE,
                "Local classifier suggests buyer intent. Manual review required.",
            )
    age = max(0, now - post.published)
    weights = policy.weights
    requirements = sum(
        bool(value)
        for value in (
            details.category != "Other",
            details.dimensions,
            details.theme,
            details.requirements,
            details.edition,
            details.deadline,
            details.deliverable,
        )
    )
    points = {
        "Relevance": weights.relevance
        * (1 if explicit_mc and build_signal else 0.8 if context and build_signal else 0.55),
        "Buyer intent": weights.buyer
        * {Intent.EXPLICIT: 1, Intent.LIKELY: 0.92, Intent.POSSIBLE: 0.62}.get(intent, 0),
        "Payment": weights.payment
        * (1 if intent == Intent.EXPLICIT else 0.45 if intent == Intent.LIKELY else 0),
        "Requirements": weights.requirements * min(requirements / 4, 1),
        "Freshness": weights.freshness * max(0, 1 - age / (policy.max_post_age_hours * 3600)),
        "Urgency": weights.urgency * bool(details.urgency),
    }
    subtotal = round(sum(points.values()))
    score = subtotal
    if intent not in BUYER_INTENTS:
        score = min(score, max(0, policy.potential_threshold - 1), 39)
    elif intent == Intent.POSSIBLE:
        score = min(score, max(0, policy.alert_threshold - 1), 69)
    details.score_points = {key: round(value, 1) for key, value in points.items()}
    details.score_capped = score != subtotal
    return Assessment(intent=intent, score=score, explanation=reason, details=details)


def fingerprint(title, body):
    def normalize(value):
        return " ".join(re.findall(r"\w+", normal(value)))

    def digest(value):
        return hashlib.sha256(value.encode()).hexdigest()

    title_key = normalize(title)
    body_key = normalize(body)
    return digest(title_key), digest(f"{title_key}\n{body_key}"), title_key, body_key


def similar(title, body, other_title, other_body):
    if min(len(body), len(other_body)) < 80:
        return False
    # Different explicit numbers are strong evidence for separate commissions.
    if set(re.findall(r"\d+", body)) != set(re.findall(r"\d+", other_body)):
        return False
    return (
        SequenceMatcher(None, title[:280], other_title[:280]).ratio() >= 0.84
        and SequenceMatcher(None, body[:900], other_body[:900]).ratio() >= 0.93
    )


class LocalClassifier:
    """Optional operator-supplied, licensed sparse logistic text model."""

    def __init__(self, path):
        if path.stat().st_size > 5_000_000:
            raise ValueError("Local classifier exceeds 5 MB")
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.bias = float(payload["bias"])
        self.weights = {str(k): float(v) for k, v in payload["weights"].items()}
        if not math.isfinite(self.bias) or not all(map(math.isfinite, self.weights.values())):
            raise ValueError("Local classifier weights must be finite")

    def predict(self, text):
        terms = set(re.findall(r"\b[\w'-]+\b", text))
        logit = self.bias + sum(self.weights.get(term, 0) for term in sorted(terms))
        return 1 / (1 + math.exp(-max(-50, min(50, logit))))
