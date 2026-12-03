"""Data classification and shared-cap allocation; no network or executable imports."""
import re

RATINGS = ("noadult", "adult", "unknown")
ADULT = re.compile(
    r"成人|色情|情色|伦理片?|番号|麻豆|天美|香奶[儿兒]|黑料|杏吧|"
    r"🔞|18\+|18禁|18av|18sex|18porn|live18|\br18\b|\bnsfw\b|"
    r"里番|无码|有码|女优|果冻传媒|精东|探花|约炮|三级片?|色播|性爱|"
    r"porn|hentai|javdb|jable|hanime|missav|supjav|netflav|sukebei|"
    r"xvideos?|xnxx|onlyfans|fansly|\bxxx\b|\badult\b|\bav\b|"
    r"91精品|91av|91自拍|91资源|福利视频|福利片|福利影院|福利资源|美腿丝袜", re.I)


def classify(value, text="", hint="unknown"):
    explicit = str(value.get("contentRating", "")).strip().lower()
    # Contradictory adult evidence is never downgraded by a noadult declaration.
    if explicit == "adult" or value.get("adult") is True or hint == "adult" or ADULT.search(text):
        return "adult"
    if "contentRating" in value:
        return explicit if explicit in RATINGS else "unknown"
    if value.get("adult") is False:
        return "noadult"
    return hint if hint in RATINGS else "unknown"


def feed_hint(url, configured=None):
    if configured and url in configured:
        return configured[url]
    if re.search(r"/tvbox_nonadult(?:_cn)?\.json(?:[?#]|$)", url, re.I):
        return "noadult"
    if re.search(r"/tvbox_adult(?:_cn)?\.json(?:[?#]|$)", url, re.I):
        return "adult"
    return "unknown"


def allocate(rows, rating, total_cap, adult_cap, identity=lambda row: id(row)):
    """Normal rows have priority; adult rows have a separate cap within total cap."""
    rows = list(rows)
    # A conflicting duplicate must never turn adult evidence into ordinary data.
    restricted = {identity(row) for row in rows if rating(row) == "adult"}
    result, seen = [], set()
    for label in ("noadult", "adult", "unknown"):
        count = 0
        for row in rows:
            key = identity(row)
            if rating(row) != label or key in seen or key in restricted and label != "adult":
                continue
            if len(result) >= total_cap or label == "adult" and count >= adult_cap:
                break
            result.append(row)
            seen.add(key)
            count += 1
    return result


def counts(rows, rating, verified, normal_min, adult_min, adult_max):
    result = {}
    for label in RATINGS:
        subset = [row for row in rows if rating(row) == label]
        available = sum(bool(verified(row)) for row in subset)
        minimum = normal_min if label == "noadult" else adult_min if label == "adult" else 0
        result[label] = {"count": len(subset), "available": available,
                         "pending": len(subset) - available, "minimum": minimum,
                         "belowMinimum": available < minimum}
        if label == "adult":
            result[label]["maximum"] = adult_max
    return result
