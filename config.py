import os
from dotenv import load_dotenv

load_dotenv()

SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASS = os.getenv("SMTP_PASS", "")
ALERT_EMAIL = os.getenv("ALERT_EMAIL", "dom@kdaproperty.com")

TOTAL_FUND_GBP = float(os.getenv("TOTAL_FUND_GBP", "87500"))
NUM_POSITIONS = int(os.getenv("NUM_POSITIONS", "4"))

FMP_API_KEY = os.getenv("FMP_API_KEY", "")

# VAX fundamental thresholds
VAX_MIN_ROE = 0.10          # 10%
VAX_MIN_ROI = 0.10
VAX_MIN_ROA = 0.10
VAX_MIN_EPS_THIS_YEAR = 0.10
VAX_MIN_EPS_NEXT_YEAR = 0.10
VAX_MIN_EPS_5YR = 0.10
VAX_MAX_PEG = 1.0
VAX_MAX_DEBT_EQUITY = 0.35  # 35%
VAX_MIN_QUICK_RATIO = 1.0
VAX_MIN_CURRENT_RATIO = 2.0
VAX_MIN_INSTITUTIONAL = 0.30  # 30%
VAX_MAX_INSTITUTIONAL = 2.00  # effectively no cap — yfinance reports >100% for heavily
                               # shorted stocks due to short interest, which is a data
                               # artifact not a real ownership figure; Finviz has no cap
VAX_MIN_MARKET_CAP = 1_000_000_000  # $1 billion USD

# Signal thresholds
MRH_MIN_RISE_PCT = 0.20     # Stock must rise 20% from trough to establish MRH
MRH_MIN_DROP_FOR_ENTRY = 0.20  # Must drop 20% from MRH for first entry
APPROACHING_BUFFER = 0.10   # Warn when within 10% of ready threshold

# Available calculators and their properties
CALCULATORS = {
    40: {"entries": [-0.10, -0.20, -0.30, -0.40], "first_pct": 0.17344},
    50: {"entries": [-0.20, -0.30, -0.40, -0.50], "first_pct": 0.17344},
    70: {"entries": [-0.20, -0.30, -0.40, -0.50, -0.60, -0.70], "first_pct": 0.08882},
    80: {"entries": [-0.20, -0.30, -0.40, -0.50, -0.60, -0.70, -0.80], "first_pct": 0.0665},
    90: {"entries": [-0.20, -0.30, -0.40, -0.50, -0.60, -0.70, -0.80, -0.90], "first_pct": 0.0504},
}
FULLY_INVESTED = 0.95  # Share of a position's budget that counts as all of it (fees, FX, rounding)
RATIO = 1.25  # Each entry level gets 1.25x the previous allocation

HISTORY_YEARS = 5           # Years of price history for trough analysis
