import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]

RAW_DATA_DIR = Path(os.getenv("SQLAGENT_RAW_DIR", PROJECT_ROOT / "data" / "raw"))
DB_PATH = Path(os.getenv("SQLAGENT_DB_PATH", PROJECT_ROOT / "data" / "olist.db"))


def load_env_file(path: Path = PROJECT_ROOT / ".env") -> None:
    """프로젝트 루트의 .env를 읽어 환경 변수로 설정한다. 이미 설정된 값은 덮어쓰지 않는다."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if value.strip():
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))
