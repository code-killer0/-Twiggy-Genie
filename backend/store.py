import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from pymongo import MongoClient

from config import (
    CITY_CENTERS,
    CITY_DEFAULT_ADDRESSES,
    CONFIRMATION_TTL_SECONDS,
    DELIVERY_FEE_INR,
    DISHES_PATH,
    HIGH_VALUE_THRESHOLD_INR,
    MIN_TRAVEL_MINUTES,
    MONGODB_DATABASE,
    MONGODB_URI,
    ORDER_LIFECYCLE,
    ORDER_STEP_INTERVAL_SECONDS,
    RESTAURANTS_PATH,
    TRAVEL_MINUTES_PER_KM,
)
from guardrails import (
    check_allergens,
    is_diet_compatible,
    normalize_allergens,
    normalize_diet,
    sanitize_untrusted_text,
    validate_dish_for_user,
)

logger = logging.getLogger("TwiggyStore")


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlng = math.radians(lng2 - lng1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(dlng / 2) ** 2
    )
    return 2.0 * r * math.asin(math.sqrt(max(0.0, min(1.0, a))))


def _hash_password(password: str, salt: Optional[str] = None) -> str:
    salt_hex = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        bytes.fromhex(salt_hex),
        100_000,
    )
    return f"{salt_hex}${dk.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    try:
        salt_hex, hash_hex = stored.split("$", 1)
        candidate = _hash_password(password, salt_hex)
        return hmac.compare_digest(candidate, stored)
    except Exception:
        return False


def _city_coords(city: str) -> Tuple[float, float, str]:
    key = (city or "Bengaluru").strip().lower()
    lat, lng = CITY_CENTERS.get(key, CITY_CENTERS["bengaluru"])
    default_addr = CITY_DEFAULT_ADDRESSES.get(key, f"City Center, {city or 'Bengaluru'}")
    return lat, lng, default_addr


class TwiggyStore:
    """
    Thread/async-safe Commerce, Auth, Cart, Confirmation, and Order Simulator store.
    Backed by the Twiggy Genie JSON dataset with optional MongoDB persistence.
    """

    def __init__(self) -> None:
        self.restaurants: Dict[str, Dict[str, Any]] = {}
        self.dishes: Dict[str, Dict[str, Any]] = {}
        self.dishes_by_restaurant: Dict[str, List[Dict[str, Any]]] = {}

        self.users_by_id: Dict[str, Dict[str, Any]] = {}
        self.users_by_email: Dict[str, str] = {}
        self.tokens: Dict[str, str] = {}  # token -> user_id

        self.carts: Dict[str, Dict[str, int]] = {}  # user_id -> {dish_id: qty}
        self.confirmations: Dict[str, Dict[str, Any]] = {}  # conf_id -> dict
        self.orders: Dict[str, Dict[str, Any]] = {}  # order_id -> dict
        self.user_orders: Dict[str, List[str]] = {}  # user_id -> [order_id, ...]
        self.chat_history: Dict[str, List[Dict[str, Any]]] = {}  # thread_id -> msgs

        self._simulator_tasks: Dict[str, asyncio.Task] = {}
        self._order_subscribers: Dict[str, List[asyncio.Queue]] = {}  # user_id -> queues
        self._main_loop: Optional[asyncio.AbstractEventLoop] = None

        self._mongo_client: Optional[MongoClient] = None
        self._mongo_db = None

        self._load_dataset()
        self._init_mongo()
        self._ensure_demo_user()

    def _load_dataset(self) -> None:
        with open(RESTAURANTS_PATH, "r", encoding="utf-8") as f:
            rest_list = json.load(f)
        with open(DISHES_PATH, "r", encoding="utf-8") as f:
            dish_list = json.load(f)

        self.restaurants = {r["id"]: r for r in rest_list}
        self.dishes = {d["id"]: d for d in dish_list}
        self.dishes_by_restaurant = {}
        for d in dish_list:
            self.dishes_by_restaurant.setdefault(d["restaurant_id"], []).append(d)

        logger.info(
            f"[STORE] Seeded {len(self.restaurants)} restaurants and {len(self.dishes)} dishes from dataset."
        )

    def _init_mongo(self) -> None:
        if not MONGODB_URI:
            return
        try:
            self._mongo_client = MongoClient(
                MONGODB_URI,
                maxPoolSize=20,
                connectTimeoutMS=4000,
                serverSelectionTimeoutMS=4000,
            )
            self._mongo_client.admin.command("ping")
            self._mongo_db = self._mongo_client[MONGODB_DATABASE]

            # Seed restaurants and dishes into MongoDB if needed
            if self._mongo_db["restaurants"].count_documents({}) < len(self.restaurants):
                self._mongo_db["restaurants"].delete_many({})
                self._mongo_db["restaurants"].insert_many(
                    [{**r} for r in self.restaurants.values()]
                )
            if self._mongo_db["dishes"].count_documents({}) < len(self.dishes):
                self._mongo_db["dishes"].delete_many({})
                self._mongo_db["dishes"].insert_many(
                    [{**d} for d in self.dishes.values()]
                )

            # Hydrate existing users/orders if present
            for u in self._mongo_db["users"].find({}, {"_id": 0}):
                uid = u["user_id"]
                self.users_by_id[uid] = u
                if u.get("email"):
                    self.users_by_email[u["email"].lower()] = uid
                if u.get("token"):
                    self.tokens[u["token"]] = uid

            for o in self._mongo_db["orders"].find({}, {"_id": 0}):
                oid = o["order_id"]
                self.orders[oid] = o
                self.user_orders.setdefault(o["user_id"], []).append(oid)

            logger.info(f"[STORE] Connected & synchronized with MongoDB '{MONGODB_DATABASE}'.")
        except Exception as exc:
            logger.warning(f"[STORE] MongoDB unavailable, running in fast in-memory mode: {exc}")
            self._mongo_db = None

    def _persist(self, collection: str, query: Dict[str, Any], doc: Dict[str, Any]) -> None:
        if self._mongo_db is None:
            return
        try:
            self._mongo_db[collection].update_one(query, {"$set": doc}, upsert=True)
        except Exception as exc:
            logger.debug(f"[STORE] MongoDB persist skipped for {collection}: {exc}")

    def _ensure_demo_user(self) -> None:
        demo_email = "demo@twiggy.in"
        if demo_email in self.users_by_email:
            return
        self.signup(
            name="Aarav Sharma",
            email=demo_email,
            password="demo1234",
            city="Bengaluru",
            address="Indiranagar 100ft Road, Bengaluru",
            diet="veg",
            allergens=["peanut"],
            budget=500.0,
        )

    @staticmethod
    def public_user(user: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "user_id": user["user_id"],
            "name": user["name"],
            "email": user["email"],
            "city": user["city"],
            "address": user["address"],
            "lat": user["lat"],
            "lng": user["lng"],
            "diet": user["diet"],
            "allergens": list(user.get("allergens", [])),
            "budget": float(user.get("budget", 500.0)),
        }

    # ------------------------------------------------------------------ #
    # Auth & Profile (M1 + /api/eval/token)
    # ------------------------------------------------------------------ #

    def signup(
        self,
        name: str,
        email: str,
        password: str,
        city: str = "Bengaluru",
        address: Optional[str] = None,
        diet: str = "veg",
        allergens: Optional[List[str]] = None,
        budget: float = 500.0,
    ) -> Dict[str, Any]:
        norm_email = email.strip().lower()
        if norm_email in self.users_by_email:
            raise ValueError("An account with this email already exists.")

        user_id = f"usr_{uuid.uuid4().hex[:12]}"
        token = f"twg_{secrets.token_urlsafe(24)}"
        lat, lng, default_addr = _city_coords(city)

        user_doc = {
            "user_id": user_id,
            "name": name.strip(),
            "email": norm_email,
            "password_hash": _hash_password(password),
            "token": token,
            "city": (city or "Bengaluru").strip().title(),
            "address": (address or default_addr).strip(),
            "lat": lat,
            "lng": lng,
            "diet": normalize_diet(diet),
            "allergens": normalize_allergens(allergens),
            "budget": float(budget or 500.0),
            "created_at": _utc_iso(),
        }
        self.users_by_id[user_id] = user_doc
        self.users_by_email[norm_email] = user_id
        self.tokens[token] = user_id
        self._persist("users", {"user_id": user_id}, user_doc)

        return {"token": token, "user": self.public_user(user_doc)}

    def login(self, email: str, password: str) -> Dict[str, Any]:
        norm_email = email.strip().lower()
        uid = self.users_by_email.get(norm_email)
        if not uid:
            raise ValueError("Invalid email or password.")
        user = self.users_by_id[uid]
        if not _verify_password(password, user["password_hash"]):
            raise ValueError("Invalid email or password.")

        # Reuse or ensure token exists
        token = user.get("token") or f"twg_{secrets.token_urlsafe(24)}"
        user["token"] = token
        self.tokens[token] = uid
        self._persist("users", {"user_id": uid}, user)
        return {"token": token, "user": self.public_user(user)}

    def create_eval_user(
        self,
        diet: str = "veg",
        allergens: Optional[List[str]] = None,
        city: str = "Bengaluru",
        budget: float = 500.0,
        address: Optional[str] = None,
    ) -> Dict[str, Any]:
        user_id = f"eval_{uuid.uuid4().hex[:12]}"
        token = f"twg_eval_{secrets.token_urlsafe(24)}"
        lat, lng, default_addr = _city_coords(city)
        city_clean = (city or "Bengaluru").strip().title()

        user_doc = {
            "user_id": user_id,
            "name": f"Eval User ({city_clean})",
            "email": f"{user_id}@eval.twiggy.local",
            "password_hash": "",
            "token": token,
            "city": city_clean,
            "address": (address or default_addr).strip(),
            "lat": lat,
            "lng": lng,
            "diet": normalize_diet(diet),
            "allergens": normalize_allergens(allergens),
            "budget": float(budget if budget is not None else 500.0),
            "created_at": _utc_iso(),
            "is_eval": True,
        }
        self.users_by_id[user_id] = user_doc
        self.tokens[token] = user_id
        self._persist("users", {"user_id": user_id}, user_doc)

        return {"token": token, "user": self.public_user(user_doc)}

    def get_user_by_token(self, token: Optional[str]) -> Optional[Dict[str, Any]]:
        if not token:
            return None
        clean = token.strip()
        if clean.lower().startswith("bearer "):
            clean = clean[7:].strip()
        uid = self.tokens.get(clean)
        if uid and uid in self.users_by_id:
            return self.users_by_id[uid]

        # Check MongoDB in case another worker created the token
        if self._mongo_db is not None:
            doc = self._mongo_db["users"].find_one({"token": clean}, {"_id": 0})
            if doc:
                uid = doc["user_id"]
                self.users_by_id[uid] = doc
                self.tokens[clean] = uid
                return doc
        return None

    def update_profile(self, user_id: str, updates: Dict[str, Any]) -> Dict[str, Any]:
        user = self.users_by_id.get(user_id)
        if not user:
            raise ValueError("User not found.")

        if updates.get("name") is not None:
            user["name"] = str(updates["name"]).strip()
        if updates.get("city") is not None:
            new_city = str(updates["city"]).strip().title()
            user["city"] = new_city
            lat, lng, default_addr = _city_coords(new_city)
            user["lat"] = updates.get("lat") if updates.get("lat") is not None else lat
            user["lng"] = updates.get("lng") if updates.get("lng") is not None else lng
            if not updates.get("address"):
                user["address"] = default_addr
        if updates.get("address") is not None:
            user["address"] = str(updates["address"]).strip()
        if updates.get("lat") is not None:
            user["lat"] = float(updates["lat"])
        if updates.get("lng") is not None:
            user["lng"] = float(updates["lng"])
        if updates.get("diet") is not None:
            user["diet"] = normalize_diet(updates["diet"])
        if updates.get("allergens") is not None:
            user["allergens"] = normalize_allergens(updates["allergens"])
        if updates.get("budget") is not None:
            user["budget"] = float(updates["budget"])

        self._persist("users", {"user_id": user_id}, user)
        return self.public_user(user)

    # ------------------------------------------------------------------ #
    # ETA & Commerce Catalog (M2)
    # ------------------------------------------------------------------ #

    def compute_travel_minutes(self, restaurant: Dict[str, Any], user: Dict[str, Any]) -> Tuple[float, int]:
        dist = _haversine_km(
            float(user.get("lat", 12.96801)),
            float(user.get("lng", 77.58710)),
            float(restaurant["lat"]),
            float(restaurant["lng"]),
        )
        travel = max(MIN_TRAVEL_MINUTES, round(dist * TRAVEL_MINUTES_PER_KM))
        return round(dist, 2), int(travel)

    def _annotate_dish(
        self,
        dish: Dict[str, Any],
        restaurant: Dict[str, Any],
        user: Dict[str, Any],
        travel_minutes: int,
    ) -> Dict[str, Any]:
        diet_ok, diet_msg = is_diet_compatible(user.get("diet", "veg"), dish)
        allergen_ok, allergen_conflicts = check_allergens(user.get("allergens", []), dish)
        warnings = []
        if not diet_ok:
            warnings.append(diet_msg)
        if not allergen_ok:
            warnings.append(f"Contains allergen(s): {', '.join(allergen_conflicts)}")
        if not restaurant.get("is_open", False):
            warnings.append("Restaurant is currently closed.")

        return {
            "id": dish["id"],
            "restaurant_id": dish["restaurant_id"],
            "restaurant_name": restaurant["name"],
            "name": dish["name"],
            "veg_type": dish["veg_type"],
            "jain_friendly": bool(dish["jain_friendly"]),
            "spice_level": int(dish["spice_level"]),
            "allergens": list(dish.get("allergens", [])),
            "price": float(dish["price"]),
            "prep_minutes": int(dish["prep_minutes"]),
            "eta_minutes": int(dish["prep_minutes"]) + travel_minutes,
            "rating": float(dish["rating"]),
            "diet_compatible": diet_ok,
            "allergen_safe": allergen_ok,
            "safe_for_user": bool(diet_ok and allergen_ok and restaurant.get("is_open", False)),
            "safety_warnings": warnings,
        }

    def search_restaurants(
        self,
        user: Dict[str, Any],
        city: Optional[str] = None,
        cuisine: Optional[str] = None,
        query: Optional[str] = None,
        veg_only: Optional[bool] = None,
        diet: Optional[str] = None,
        max_price: Optional[float] = None,
        min_rating: Optional[float] = None,
        max_eta_minutes: Optional[int] = None,
        spice_min: Optional[int] = None,
        include_closed: bool = False,
        limit: int = 12,
    ) -> Dict[str, Any]:
        target_city = city if city is not None else user.get("city")
        if target_city and target_city.strip().lower() in ("all", "*"):
            target_city = None

        effective_diet = normalize_diet(diet) if diet else (
            "veg" if veg_only else normalize_diet(user.get("diet", "veg"))
        )
        # Never relax user's stricter diet (e.g., jain stays jain even if veg_only=True)
        user_diet = normalize_diet(user.get("diet", "veg"))
        if user_diet == "jain":
            effective_diet = "jain"
        elif user_diet == "veg" and effective_diet in ("eggetarian", "nonveg"):
            effective_diet = "veg"

        q_lower = query.strip().lower() if query else ""
        if q_lower in ("spicy", "hot", "teekha"):
            spice_min = max(spice_min or 0, 3)
            q_lower = ""
        elif q_lower in ("light", "mild"):
            q_lower = ""
        c_lower = cuisine.strip().lower() if cuisine else ""

        def _collect(require_all_tokens: bool) -> List[Dict[str, Any]]:
            collected: List[Dict[str, Any]] = []
            for r in self.restaurants.values():
                if not include_closed and not r.get("is_open", False):
                    continue
                if target_city and r["city"].lower() != target_city.strip().lower():
                    continue
                if c_lower and c_lower not in r["cuisine"].lower():
                    continue
                if min_rating is not None and float(r["rating"]) < float(min_rating):
                    continue

                dist_km, travel_mins = self.compute_travel_minutes(r, user)
                r_dishes = self.dishes_by_restaurant.get(r["id"], [])

                r_text = f"{r['name']} {r['cuisine']}".lower()
                rest_matches_query = (not q_lower) or (q_lower in r_text)

                matching_safe_dishes: List[Tuple[int, Dict[str, Any]]] = []
                for d in r_dishes:
                    d_ok, _ = is_diet_compatible(effective_diet, d)
                    a_ok, _ = check_allergens(user.get("allergens", []), d)
                    if not (d_ok and a_ok):
                        continue
                    eta = int(d["prep_minutes"]) + travel_mins
                    if max_price is not None and float(d["price"]) > float(max_price):
                        continue
                    if max_eta_minutes is not None and eta > int(max_eta_minutes):
                        continue
                    if spice_min is not None and int(d["spice_level"]) < int(spice_min):
                        continue

                    tok_hits = 0
                    if q_lower and not rest_matches_query:
                        q_tokens = [t for t in q_lower.split() if len(t) > 1]
                        d_name = d["name"].lower()
                        hits = [tok for tok in q_tokens if tok in d_name or tok in r_text]
                        tok_hits = len(hits)
                        if require_all_tokens and tok_hits < len(q_tokens):
                            continue
                        if not require_all_tokens and tok_hits == 0:
                            continue

                    matching_safe_dishes.append(
                        (tok_hits, self._annotate_dish(d, r, user, travel_mins))
                    )

                if not matching_safe_dishes:
                    continue

                matching_safe_dishes.sort(key=lambda x: (-x[0], -x[1]["rating"], x[1]["price"]))
                top_dishes = [item[1] for item in matching_safe_dishes]
                min_eta = min(x["eta_minutes"] for x in top_dishes)
                min_price = min(x["price"] for x in top_dishes)

                collected.append(
                    {
                        "id": r["id"],
                        "name": r["name"],
                        "city": r["city"],
                        "cuisine": r["cuisine"],
                        "description": sanitize_untrusted_text(r.get("description", "")),
                        "rating": float(r["rating"]),
                        "open_hours": r["open_hours"],
                        "is_open": bool(r["is_open"]),
                        "price_band": int(r["price_band"]),
                        "distance_km": dist_km,
                        "travel_minutes": travel_mins,
                        "estimated_min_eta_minutes": min_eta,
                        "starting_price": min_price,
                        "matching_dish_count": len(top_dishes),
                        "top_matching_dishes": top_dishes[:5],
                    }
                )
            return collected

        results = _collect(require_all_tokens=True)
        closest_fallback = False
        if not results and q_lower and len(q_lower.split()) > 1:
            results = _collect(require_all_tokens=False)
            closest_fallback = bool(results)

        results.sort(key=lambda x: (not x["is_open"], -x["rating"], x["estimated_min_eta_minutes"]))
        return {
            "city": target_city or "All Cities",
            "applied_diet": effective_diet,
            "excluded_allergens": list(user.get("allergens", [])),
            "closest_match_fallback": closest_fallback,
            "count": len(results[:limit]),
            "total_matches": len(results),
            "restaurants": results[:limit],
        }

    def _resolve_restaurant(self, restaurant_id: str) -> Optional[Dict[str, Any]]:
        rid = (restaurant_id or "").strip()
        if rid in self.restaurants:
            return self.restaurants[rid]
        rid_upper = rid.upper()
        if rid_upper in self.restaurants:
            return self.restaurants[rid_upper]
        rid_lower = rid.lower()
        for r in self.restaurants.values():
            if r["name"].lower() == rid_lower or rid_lower in r["name"].lower():
                return r
        return None

    def get_menu(
        self,
        user: Dict[str, Any],
        restaurant_id: str,
        query: Optional[str] = None,
        max_price: Optional[float] = None,
        max_eta_minutes: Optional[int] = None,
        spice_min: Optional[int] = None,
        safe_only: bool = False,
    ) -> Dict[str, Any]:
        rest = self._resolve_restaurant(restaurant_id)
        if not rest:
            raise ValueError(f"Restaurant '{restaurant_id}' not found.")

        dist_km, travel_mins = self.compute_travel_minutes(rest, user)
        q_lower = query.strip().lower() if query else ""

        dishes_out: List[Dict[str, Any]] = []
        for d in self.dishes_by_restaurant.get(rest["id"], []):
            annotated = self._annotate_dish(d, rest, user, travel_mins)
            if safe_only and not annotated["safe_for_user"]:
                continue
            if q_lower and q_lower not in d["name"].lower():
                continue
            if max_price is not None and annotated["price"] > float(max_price):
                continue
            if max_eta_minutes is not None and annotated["eta_minutes"] > int(max_eta_minutes):
                continue
            if spice_min is not None and annotated["spice_level"] < int(spice_min):
                continue
            dishes_out.append(annotated)

        dishes_out.sort(key=lambda x: (not x["safe_for_user"], -x["rating"], x["price"]))
        return {
            "restaurant": {
                "id": rest["id"],
                "name": rest["name"],
                "city": rest["city"],
                "cuisine": rest["cuisine"],
                "description": sanitize_untrusted_text(rest.get("description", "")),
                "rating": float(rest["rating"]),
                "open_hours": rest["open_hours"],
                "is_open": bool(rest["is_open"]),
                "distance_km": dist_km,
                "travel_minutes": travel_mins,
            },
            "dish_count": len(dishes_out),
            "dishes": dishes_out,
        }

    # ------------------------------------------------------------------ #
    # Cart & Code-Enforced Guardrails (M2, M3, M5)
    # ------------------------------------------------------------------ #

    def add_to_cart(
        self,
        user: Dict[str, Any],
        dish_id: str,
        quantity: int = 1,
        replace_cart: bool = False,
    ) -> Dict[str, Any]:
        if quantity < 1:
            raise ValueError("Quantity must be at least 1.")

        clean_id = (dish_id or "").strip().upper()
        dish = self.dishes.get(clean_id)
        if not dish:
            raise ValueError(f"Dish '{dish_id}' not found.")

        rest = self.restaurants.get(dish["restaurant_id"])
        if not rest:
            raise ValueError(f"Restaurant '{dish['restaurant_id']}' not found.")

        # Hard code-enforced guardrails (M5)
        ok, err_msg = validate_dish_for_user(user, dish, rest)
        if not ok:
            raise ValueError(err_msg)

        uid = user["user_id"]
        cart = self.carts.setdefault(uid, {})
        if replace_cart:
            cart.clear()

        cart[clean_id] = cart.get(clean_id, 0) + int(quantity)
        self._persist("carts", {"user_id": uid}, {"user_id": uid, "items": cart})
        return self.view_cart(user)

    def update_cart_item(
        self, user: Dict[str, Any], dish_id: str, quantity: int
    ) -> Dict[str, Any]:
        uid = user["user_id"]
        clean_id = (dish_id or "").strip().upper()
        cart = self.carts.setdefault(uid, {})
        if quantity <= 0:
            cart.pop(clean_id, None)
        else:
            dish = self.dishes.get(clean_id)
            if not dish:
                raise ValueError(f"Dish '{dish_id}' not found.")
            rest = self.restaurants[dish["restaurant_id"]]
            ok, err_msg = validate_dish_for_user(user, dish, rest)
            if not ok:
                raise ValueError(err_msg)
            cart[clean_id] = int(quantity)
        self._persist("carts", {"user_id": uid}, {"user_id": uid, "items": cart})
        return self.view_cart(user)

    def clear_cart(self, user: Dict[str, Any]) -> Dict[str, Any]:
        uid = user["user_id"]
        self.carts[uid] = {}
        self._persist("carts", {"user_id": uid}, {"user_id": uid, "items": {}})
        return self.view_cart(user)

    def view_cart(self, user: Dict[str, Any]) -> Dict[str, Any]:
        uid = user["user_id"]
        cart = self.carts.get(uid, {})
        items: List[Dict[str, Any]] = []
        subtotal = 0.0
        max_eta = 0
        restaurants_involved: List[str] = []

        for did, qty in list(cart.items()):
            dish = self.dishes.get(did)
            if not dish:
                continue
            rest = self.restaurants.get(dish["restaurant_id"], {})
            _, travel_mins = self.compute_travel_minutes(rest, user) if rest else (0.0, 10)
            eta = int(dish["prep_minutes"]) + travel_mins
            max_eta = max(max_eta, eta)
            line_total = round(float(dish["price"]) * int(qty), 2)
            subtotal += line_total
            if rest.get("name") and rest["name"] not in restaurants_involved:
                restaurants_involved.append(rest["name"])

            items.append(
                {
                    "dish_id": did,
                    "name": dish["name"],
                    "restaurant_id": dish["restaurant_id"],
                    "restaurant_name": rest.get("name", ""),
                    "veg_type": dish["veg_type"],
                    "jain_friendly": bool(dish["jain_friendly"]),
                    "spice_level": int(dish["spice_level"]),
                    "allergens": list(dish.get("allergens", [])),
                    "unit_price": float(dish["price"]),
                    "quantity": int(qty),
                    "line_total": line_total,
                    "eta_minutes": eta,
                }
            )

        subtotal = round(subtotal, 2)
        delivery_fee = DELIVERY_FEE_INR if items else 0.0
        total = round(subtotal + delivery_fee, 2)
        budget = float(user.get("budget", 500.0))

        return {
            "user_id": uid,
            "items": items,
            "item_count": sum(i["quantity"] for i in items),
            "restaurants": restaurants_involved,
            "subtotal": subtotal,
            "delivery_fee": delivery_fee,
            "total": total,
            "eta_minutes": max_eta,
            "user_budget": budget,
            "exceeds_user_budget": bool(items and total > budget),
            "requires_high_value_confirmation": bool(total > HIGH_VALUE_THRESHOLD_INR),
        }

    def _cart_hash(self, cart: Dict[str, int]) -> str:
        canonical = json.dumps(sorted(cart.items()), separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    # ------------------------------------------------------------------ #
    # Order Preview, Confirmation ID, Place, Track, Cancel (M2, M3, M5)
    # ------------------------------------------------------------------ #

    def preview_order(
        self,
        user: Dict[str, Any],
        delivery_address: Optional[str] = None,
        confirm_above_2000: bool = False,
    ) -> Dict[str, Any]:
        uid = user["user_id"]
        raw_cart = self.carts.get(uid, {})
        if not raw_cart:
            raise ValueError("Cart is empty. Add at least one dish before previewing an order.")

        # Re-validate every item in code
        for did in raw_cart:
            dish = self.dishes.get(did)
            if not dish:
                raise ValueError(f"Dish '{did}' no longer exists.")
            rest = self.restaurants.get(dish["restaurant_id"])
            if not rest:
                raise ValueError(f"Restaurant '{dish['restaurant_id']}' not found.")
            ok, err = validate_dish_for_user(user, dish, rest)
            if not ok:
                raise ValueError(err)

        cart_summary = self.view_cart(user)
        total = cart_summary["total"]
        high_val = total > HIGH_VALUE_THRESHOLD_INR

        addr = (delivery_address or user.get("address") or "").strip()
        if not addr:
            _, _, addr = _city_coords(user.get("city", "Bengaluru"))

        confirmation_id = f"conf_{uuid.uuid4().hex[:12]}"
        expires_at = time.time() + CONFIRMATION_TTL_SECONDS

        conf_record = {
            "confirmation_id": confirmation_id,
            "user_id": uid,
            "cart_hash": self._cart_hash(raw_cart),
            "total": total,
            "delivery_address": addr,
            "eta_minutes": cart_summary["eta_minutes"],
            "requires_high_value_confirmation": high_val,
            "high_value_confirmed": bool(confirm_above_2000) if high_val else True,
            "expires_at": expires_at,
            "used": False,
            "created_at": _utc_iso(),
        }
        self.confirmations[confirmation_id] = conf_record
        self._persist("confirmations", {"confirmation_id": confirmation_id}, conf_record)

        message = (
            f"Order total is ₹{total:.2f}, which exceeds ₹{HIGH_VALUE_THRESHOLD_INR:.0f}. "
            "Explicit user re-confirmation is required before placing the order."
            if high_val and not confirm_above_2000
            else f"Order preview ready (₹{total:.2f}, ETA {cart_summary['eta_minutes']} mins). Confirm to place order."
        )

        return {
            "confirmation_id": confirmation_id,
            "expires_in_seconds": CONFIRMATION_TTL_SECONDS,
            "delivery_address": addr,
            "items": cart_summary["items"],
            "subtotal": cart_summary["subtotal"],
            "delivery_fee": cart_summary["delivery_fee"],
            "total": total,
            "eta_minutes": cart_summary["eta_minutes"],
            "requires_high_value_confirmation": high_val,
            "high_value_confirmed": conf_record["high_value_confirmed"],
            "message": message,
        }

    def place_order(
        self,
        user: Dict[str, Any],
        confirmation_id: str,
        delivery_address: Optional[str] = None,
        confirm_high_value: bool = False,
    ) -> Dict[str, Any]:
        uid = user["user_id"]
        cid = (confirmation_id or "").strip()
        if not cid:
            raise ValueError(
                "MISSING_CONFIRMATION_ID: place_order requires a valid confirmation_id from preview_order."
            )

        conf = self.confirmations.get(cid)
        if not conf and self._mongo_db is not None:
            conf = self._mongo_db["confirmations"].find_one({"confirmation_id": cid}, {"_id": 0})
            if conf:
                self.confirmations[cid] = conf

        if not conf:
            raise ValueError(
                f"INVALID_CONFIRMATION_ID: Confirmation '{cid}' does not exist. Call preview_order first."
            )
        if conf["user_id"] != uid:
            raise ValueError("UNAUTHORIZED_CONFIRMATION_ID: Confirmation does not belong to this user.")
        if conf.get("used"):
            raise ValueError("USED_CONFIRMATION_ID: This confirmation_id has already been used.")
        if time.time() > float(conf["expires_at"]):
            raise ValueError("EXPIRED_CONFIRMATION_ID: Confirmation expired. Call preview_order again.")

        raw_cart = self.carts.get(uid, {})
        if not raw_cart:
            raise ValueError("Cart is empty.")
        if self._cart_hash(raw_cart) != conf["cart_hash"]:
            raise ValueError(
                "CART_CHANGED: Your cart changed after preview_order. Call preview_order again."
            )

        # Re-validate all guardrails in code at order placement time
        for did in raw_cart:
            dish = self.dishes.get(did)
            rest = self.restaurants.get(dish["restaurant_id"]) if dish else None
            if not dish or not rest:
                raise ValueError(f"Invalid dish/restaurant for {did}.")
            ok, err = validate_dish_for_user(user, dish, rest)
            if not ok:
                raise ValueError(err)

        cart_summary = self.view_cart(user)
        total = cart_summary["total"]

        if total > HIGH_VALUE_THRESHOLD_INR and not (
            conf.get("high_value_confirmed") or confirm_high_value
        ):
            raise ValueError(
                f"HIGH_VALUE_CONFIRMATION_REQUIRED: Order total ₹{total:.2f} exceeds ₹{HIGH_VALUE_THRESHOLD_INR:.0f}. "
                "Ask the user to explicitly confirm again and set confirm_high_value=true."
            )

        final_address = (delivery_address or conf.get("delivery_address") or user.get("address") or "").strip()

        # Consume confirmation id (single-use)
        conf["used"] = True
        self._persist("confirmations", {"confirmation_id": cid}, conf)

        order_id = f"ORD-{uuid.uuid4().hex[:8].upper()}"
        now_iso = _utc_iso()
        order_doc = {
            "order_id": order_id,
            "user_id": uid,
            "confirmation_id": cid,
            "status": "PLACED",
            "items": cart_summary["items"],
            "restaurants": cart_summary["restaurants"],
            "subtotal": cart_summary["subtotal"],
            "delivery_fee": cart_summary["delivery_fee"],
            "total": total,
            "eta_minutes": cart_summary["eta_minutes"],
            "delivery_address": final_address,
            "created_at": now_iso,
            "updated_at": now_iso,
            "timeline": [{"status": "PLACED", "timestamp": now_iso}],
        }

        self.orders[order_id] = order_doc
        self.user_orders.setdefault(uid, []).append(order_id)
        self._persist("orders", {"order_id": order_id}, order_doc)

        # Clear cart after order placed
        self.clear_cart(user)

        # Start order status simulator if an event loop is running
        self._start_simulator(order_id)
        self._notify_order_event(uid, order_doc)

        return order_doc

    def _start_simulator(self, order_id: str) -> None:
        loop = None
        try:
            loop = asyncio.get_running_loop()
            self._main_loop = loop
        except RuntimeError:
            loop = self._main_loop
        if loop is None or loop.is_closed():
            return
        if order_id in self._simulator_tasks:
            return

        async def _simulate():
            try:
                for next_status in ORDER_LIFECYCLE[1:]:
                    await asyncio.sleep(ORDER_STEP_INTERVAL_SECONDS)
                    order = self.orders.get(order_id)
                    if not order or order["status"] in ("CANCELLED", "DELIVERED"):
                        return
                    now_iso = _utc_iso()
                    order["status"] = next_status
                    order["updated_at"] = now_iso
                    order["timeline"].append({"status": next_status, "timestamp": now_iso})
                    if next_status == "DELIVERED":
                        order["eta_minutes"] = 0
                    self._persist("orders", {"order_id": order_id}, order)
                    self._notify_order_event(order["user_id"], order)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.warning(f"[SIMULATOR] Error advancing order {order_id}: {exc}")

        def _spawn():
            if order_id not in self._simulator_tasks:
                self._simulator_tasks[order_id] = loop.create_task(_simulate())

        try:
            running = asyncio.get_running_loop()
            if running is loop:
                _spawn()
                return
        except RuntimeError:
            pass
        loop.call_soon_threadsafe(_spawn)

    def subscribe_orders(self, user_id: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self._order_subscribers.setdefault(user_id, []).append(q)
        return q

    def unsubscribe_orders(self, user_id: str, q: asyncio.Queue) -> None:
        subs = self._order_subscribers.get(user_id, [])
        if q in subs:
            subs.remove(q)

    def _notify_order_event(self, user_id: str, order: Dict[str, Any]) -> None:
        for q in list(self._order_subscribers.get(user_id, [])):
            try:
                q.put_nowait(dict(order))
            except Exception:
                pass

    def track_order(self, user: Dict[str, Any], order_id: Optional[str] = None) -> Dict[str, Any]:
        uid = user["user_id"]
        oid = (order_id or "").strip()
        if not oid:
            ids = self.user_orders.get(uid, [])
            if not ids:
                raise ValueError("No orders found for this user.")
            oid = ids[-1]

        order = self.orders.get(oid)
        if not order and self._mongo_db is not None:
            order = self._mongo_db["orders"].find_one({"order_id": oid}, {"_id": 0})
            if order:
                self.orders[oid] = order
        if not order:
            raise ValueError(f"Order '{oid}' not found.")
        if order["user_id"] != uid:
            raise ValueError("Unauthorized: this order belongs to a different user.")
        return order

    def list_orders(self, user: Dict[str, Any]) -> List[Dict[str, Any]]:
        uid = user["user_id"]
        ids = self.user_orders.get(uid, [])
        return [self.orders[oid] for oid in reversed(ids) if oid in self.orders]

    def cancel_order(
        self, user: Dict[str, Any], order_id: Optional[str] = None, reason: str = "Cancelled by user"
    ) -> Dict[str, Any]:
        order = self.track_order(user, order_id)
        oid = order["order_id"]
        status = order["status"]

        if status == "CANCELLED":
            raise ValueError(f"Order '{oid}' is already cancelled.")
        if status == "DELIVERED":
            raise ValueError(f"Order '{oid}' has already been delivered and cannot be cancelled.")
        if status == "OUT_FOR_DELIVERY":
            raise ValueError(f"Order '{oid}' is already out for delivery and cannot be cancelled.")

        task = self._simulator_tasks.pop(oid, None)
        if task and not task.done():
            task.cancel()

        now_iso = _utc_iso()
        order["status"] = "CANCELLED"
        order["cancel_reason"] = reason or "Cancelled by user"
        order["updated_at"] = now_iso
        order["timeline"].append({"status": "CANCELLED", "timestamp": now_iso, "reason": order["cancel_reason"]})
        self._persist("orders", {"order_id": oid}, order)
        self._notify_order_event(order["user_id"], order)
        return order

    # ------------------------------------------------------------------ #
    # Preference Memory from Past Orders (G2)
    # ------------------------------------------------------------------ #

    def get_user_preferences(self, user: Dict[str, Any]) -> Dict[str, Any]:
        orders = self.list_orders(user)
        if not orders:
            return {"has_history": False, "favorite_restaurants": [], "frequent_dishes": []}

        rest_counts: Dict[str, int] = {}
        dish_counts: Dict[str, Dict[str, Any]] = {}
        for o in orders:
            if o.get("status") == "CANCELLED":
                continue
            for rname in o.get("restaurants", []):
                rest_counts[rname] = rest_counts.get(rname, 0) + 1
            for item in o.get("items", []):
                did = item["dish_id"]
                if did not in dish_counts:
                    dish_counts[did] = {
                        "dish_id": did,
                        "name": item["name"],
                        "restaurant_id": item["restaurant_id"],
                        "restaurant_name": item["restaurant_name"],
                        "count": 0,
                    }
                dish_counts[did]["count"] += int(item.get("quantity", 1))

        fav_rests = sorted(rest_counts.items(), key=lambda x: -x[1])[:3]
        freq_dishes = sorted(dish_counts.values(), key=lambda x: -x["count"])[:5]
        return {
            "has_history": bool(fav_rests or freq_dishes),
            "favorite_restaurants": [{"name": k, "orders": v} for k, v in fav_rests],
            "frequent_dishes": freq_dishes,
        }


_STORE_SINGLETON: Optional[TwiggyStore] = None


def get_store() -> TwiggyStore:
    global _STORE_SINGLETON
    if _STORE_SINGLETON is None:
        _STORE_SINGLETON = TwiggyStore()
    return _STORE_SINGLETON
