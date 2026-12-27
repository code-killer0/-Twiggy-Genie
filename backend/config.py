import os
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(BASE_DIR, ".env"))

# Disable LangSmith background tracing if key lacks workspace access
os.environ["LANGCHAIN_TRACING_V2"] = "false"

DATA_DIR = os.path.join(BASE_DIR, "data")
if not os.path.exists(os.path.join(DATA_DIR, "restaurants.json")):
    # Fallback to parent folder if data/ wasn't populated
    DATA_DIR = os.path.dirname(BASE_DIR)

RESTAURANTS_PATH = os.path.join(DATA_DIR, "restaurants.json")
DISHES_PATH = os.path.join(DATA_DIR, "dishes.json")
INTENTS_PATH = os.path.join(DATA_DIR, "intents.json")

MONGODB_URI = os.getenv("MDB_MCP_CONNECTION_STRING") or os.getenv("MONGODB_URI") or ""
MONGODB_DATABASE = os.getenv("TWIGGY_MONGODB_DATABASE") or "Twiggy_Genie"

# Business rules & guardrails
HIGH_VALUE_THRESHOLD_INR = 2000.0
CONFIRMATION_TTL_SECONDS = 600
TRAVEL_MINUTES_PER_KM = 1.5
MIN_TRAVEL_MINUTES = 3
DELIVERY_FEE_INR = 0.0  # Keep dish pricing transparent & aligned with max_total constraints

# Default city centroids computed from the 120-restaurant dataset
CITY_CENTERS: dict[str, tuple[float, float]] = {
    "bengaluru": (12.96801, 77.58710),
    "mumbai": (19.05897, 72.87822),
    "delhi": (28.62248, 77.21457),
    "hyderabad": (17.38923, 78.48036),
    "pune": (18.51159, 73.87447),
    "chennai": (13.06893, 80.27467),
}

CITY_DEFAULT_ADDRESSES: dict[str, str] = {
    "bengaluru": "MG Road, Bengaluru",
    "mumbai": "Bandra West, Mumbai",
    "delhi": "Connaught Place, New Delhi",
    "hyderabad": "Banjara Hills, Hyderabad",
    "pune": "Koregaon Park, Pune",
    "chennai": "T. Nagar, Chennai",
}

ORDER_LIFECYCLE = [
    "PLACED",
    "ACCEPTED",
    "PREPARING",
    "OUT_FOR_DELIVERY",
    "DELIVERED",
]

# Fast simulator step interval (seconds) so live tracking & tests complete smoothly
ORDER_STEP_INTERVAL_SECONDS = float(os.getenv("ORDER_STEP_INTERVAL_SECONDS", "4.0"))
