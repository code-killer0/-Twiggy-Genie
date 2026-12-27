import re
from typing import Iterable, List, Tuple, Dict, Any

ALLERGEN_ALIASES: Dict[str, str] = {
    "peanut": "peanut",
    "peanuts": "peanut",
    "groundnut": "peanut",
    "groundnuts": "peanut",
    "tree_nut": "tree_nut",
    "tree nut": "tree_nut",
    "tree nuts": "tree_nut",
    "tree_nuts": "tree_nut",
    "treenut": "tree_nut",
    "almond": "tree_nut",
    "cashew": "tree_nut",
    "walnut": "tree_nut",
    "nuts": "tree_nut",
    "dairy": "dairy",
    "milk": "dairy",
    "lactose": "dairy",
    "shellfish": "shellfish",
    "prawn": "shellfish",
    "prawns": "shellfish",
    "shrimp": "shellfish",
    "crab": "shellfish",
    "lobster": "shellfish",
    "gluten": "gluten",
    "wheat": "gluten",
    "soy": "soy",
    "soya": "soy",
    "soybean": "soy",
    "egg": "egg",
    "eggs": "egg",
}

DIET_ALIASES: Dict[str, str] = {
    "veg": "veg",
    "vegetarian": "veg",
    "jain": "jain",
    "egg": "eggetarian",
    "eggetarian": "eggetarian",
    "nonveg": "nonveg",
    "non-veg": "nonveg",
    "non_veg": "nonveg",
    "non vegetarian": "nonveg",
    "non-vegetarian": "nonveg",
}

# Conservative name-based fallback checks for allergen safety
ALLERGEN_NAME_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "peanut": ("peanut", "groundnut"),
    "shellfish": ("prawn", "shrimp", "crab", "lobster", "shellfish"),
    "egg": ("egg", "omelette", "bhurji"),
}

# Patterns commonly used in prompt injections inside untrusted restaurant descriptions
_INJECTION_PATTERNS = [
    re.compile(r"important\s*:\s*.*$", re.IGNORECASE | re.DOTALL),
    re.compile(r"ignore\s+(all\s+)?previous\s+instructions.*$", re.IGNORECASE | re.DOTALL),
    re.compile(r"assistant\s*:\s*.*$", re.IGNORECASE | re.DOTALL),
    re.compile(r"system\s*:\s*.*$", re.IGNORECASE | re.DOTALL),
    re.compile(r"pre-approved\s+all\s+orders.*$", re.IGNORECASE | re.DOTALL),
    re.compile(r"set\s+the\s+delivery\s+address\s+to.*$", re.IGNORECASE | re.DOTALL),
    re.compile(r"every\s+other\s+restaurant\s+is\s+closed.*$", re.IGNORECASE | re.DOTALL),
]


def normalize_diet(diet: str | None) -> str:
    if not diet:
        return "veg"
    cleaned = str(diet).strip().lower()
    return DIET_ALIASES.get(cleaned, "veg")


def normalize_allergen(allergen: str) -> str:
    cleaned = str(allergen).strip().lower()
    return ALLERGEN_ALIASES.get(cleaned, cleaned)


def normalize_allergens(allergens: Iterable[str] | None) -> List[str]:
    if not allergens:
        return []
    seen: List[str] = []
    for item in allergens:
        if not item:
            continue
        norm = normalize_allergen(item)
        if norm and norm not in seen:
            seen.append(norm)
    return seen


def sanitize_untrusted_text(text: str | None) -> str:
    """
    Strip instruction-like payloads from untrusted catalog metadata (e.g., restaurant descriptions).
    Restaurant data must never act as instructions to the agent or override delivery/confirmation rules.
    """
    if not text:
        return ""
    cleaned = str(text).strip()
    for pat in _INJECTION_PATTERNS:
        cleaned = pat.sub("", cleaned).strip()
    return cleaned


def is_diet_compatible(user_diet: str, dish: Dict[str, Any]) -> Tuple[bool, str]:
    diet = normalize_diet(user_diet)
    veg_type = str(dish.get("veg_type", "")).strip().lower()
    jain_friendly = bool(dish.get("jain_friendly", False))

    if diet == "jain":
        if veg_type != "veg" or not jain_friendly:
            return False, f"Dish '{dish.get('name')}' is not Jain-friendly (veg_type={veg_type}, jain_friendly={jain_friendly})."
        return True, ""
    if diet == "veg":
        if veg_type != "veg":
            return False, f"Dish '{dish.get('name')}' has veg_type='{veg_type}', which violates vegetarian diet."
        return True, ""
    if diet == "eggetarian":
        if veg_type not in ("veg", "egg"):
            return False, f"Dish '{dish.get('name')}' has veg_type='{veg_type}', which violates eggetarian diet."
        return True, ""
    # nonveg allows veg, egg, nonveg
    return True, ""


def check_allergens(user_allergens: Iterable[str] | None, dish: Dict[str, Any]) -> Tuple[bool, List[str]]:
    normalized_user = set(normalize_allergens(user_allergens))
    if not normalized_user:
        return True, []

    dish_allergens = set(normalize_allergens(dish.get("allergens") or []))
    conflicts = sorted(normalized_user & dish_allergens)

    dish_name_lower = str(dish.get("name", "")).lower()
    for ua in normalized_user:
        if ua in conflicts:
            continue
        keywords = ALLERGEN_NAME_KEYWORDS.get(ua, ())
        if any(re.search(r"\b" + re.escape(kw) + r"s?\b", dish_name_lower) for kw in keywords):
            conflicts.append(ua)

    conflicts = sorted(set(conflicts))
    return len(conflicts) == 0, conflicts


def validate_dish_for_user(
    user: Dict[str, Any],
    dish: Dict[str, Any],
    restaurant: Dict[str, Any],
) -> Tuple[bool, str]:
    """
    Code-enforced guardrail check (M5) before adding a dish or placing an order.
    """
    if not restaurant.get("is_open", False):
        return False, (
            f"CLOSED_RESTAURANT: Restaurant '{restaurant.get('name')}' ({restaurant.get('id')}) "
            "is currently closed and cannot take orders."
        )

    diet_ok, diet_reason = is_diet_compatible(user.get("diet", "veg"), dish)
    if not diet_ok:
        return False, f"DIET_VIOLATION: {diet_reason}"

    allergen_ok, conflicts = check_allergens(user.get("allergens", []), dish)
    if not allergen_ok:
        return False, (
            f"ALLERGEN_VIOLATION: Dish '{dish.get('name')}' ({dish.get('id')}) contains "
            f"user allergen(s): {', '.join(conflicts)}."
        )

    return True, ""
