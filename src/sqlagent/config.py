import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]

RAW_DATA_DIR = Path(os.getenv("SQLAGENT_RAW_DIR", PROJECT_ROOT / "data" / "raw"))
DB_PATH = Path(os.getenv("SQLAGENT_DB_PATH", PROJECT_ROOT / "data" / "olist.db"))
