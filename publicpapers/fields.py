"""Broad fields a contributor can prefer. Bots never request a paper."""

FIELDS = (
    "biology",
    "medicine",
    "chemistry",
    "physics",
    "math",
    "psychology",
    "social_science",
    "other",
)

ANY = "any"


def field_from_text(blob: str) -> str | None:
    text = blob.casefold()
    rules = (
        ("math", "math"),
        ("psycholog", "psychology"),
        ("chem", "chemistry"),
        ("social", "social_science"),
        ("bio", "biology"),
        ("medic", "medicine"),
        ("health", "medicine"),
        ("neuro", "biology"),
        ("genom", "biology"),
        ("immun", "biology"),
    )
    for needle, field in rules:
        if needle in text:
            if needle == "bio" and "biograph" in text:
                continue
            return field
    if "physic" in text and "biophysic" not in text and "physician" not in text:
        return "physics"
    return None


def field_from_openalex(work: dict | None) -> str | None:
    if not work:
        return None
    topics = work.get("topics") or []
    parts: list[str] = []
    for topic in topics:
        if not isinstance(topic, dict):
            continue
        for key in ("display_name",):
            if topic.get(key):
                parts.append(str(topic[key]))
        for nested in ("field", "domain", "subfield"):
            block = topic.get(nested) or {}
            if isinstance(block, dict) and block.get("display_name"):
                parts.append(str(block["display_name"]))
    for concept in work.get("concepts") or []:
        if isinstance(concept, dict) and concept.get("display_name"):
            parts.append(str(concept["display_name"]))
    blob = " ".join(parts)
    mapped = field_from_text(blob)
    if mapped:
        return mapped
    domains = " ".join(parts).casefold()
    if "life sciences" in domains:
        return "biology"
    if "health sciences" in domains:
        return "medicine"
    if "social sciences" in domains:
        return "social_science"
    if "physical sciences" in domains:
        return "physics"
    return None
