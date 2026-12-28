"""Standard-library-only configuration. Environment overrides .env."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent
def load_env():
    path = ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if key and key.replace("_", "").isalnum():
            os.environ.setdefault(key, value)
load_env()

def number(key, default, low, high):
    value = int(os.getenv(key, str(default)))
    if not low <= value <= high:
        raise ValueError(f"{key}: допустимо {low}–{high}")
    return value

TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = number("ADMIN_ID", 0, 0, 10**15)
DATA_DIR = Path(os.getenv("DATA_DIR", str(ROOT / "data"))).resolve()
HISTORY_DAYS = number("HISTORY_DAYS", 730, 10, 3650)
TRAIN_DAYS = number("TRAIN_DAYS", 365, 10, 730)
POLL_SECONDS = number("POLL_SECONDS", 60, 30, 300)
CONTEXT_SECONDS = number("CONTEXT_SECONDS", 300, 180, 1800)
NEWS_SECONDS = number("NEWS_SECONDS", 1800, 600, 7200)
TRIAL_DAYS = number("TRIAL_DAYS", 7, 1, 30)
PRICE_STARS = number("PRICE_STARS", 500, 1, 10000)
BILLING_READY = os.getenv("BILLING_READY", "0") == "1"
SUPPORT = os.getenv("SUPPORT_CONTACT", "").strip()
TERMS_URL = os.getenv("TERMS_URL", "").strip()
INTERVAL = 900
HORIZONS = (4, 8, 16)
THRESHOLD = .02
SYMBOL = "BTCUSDT"
