"""Dry-run or apply deterministic repair of legacy knowledge evidence offsets."""

import argparse
from datetime import datetime, timezone
from pathlib import Path
import shutil
import sys

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import Settings
from app.db import Database
from app.repositories.knowledge_repository import KnowledgeRepository


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    settings = Settings()
    database = Database(settings.app_data_dir)
    database.initialize()
    if args.apply:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = database.path.with_suffix(f".sqlite3.evidence-backup-{stamp}")
        shutil.copy2(database.path, backup)
        print({"backup": str(backup)})
    result = KnowledgeRepository(database).repair_evidence_offsets(apply=args.apply)
    print({"mode": "apply" if args.apply else "dry-run", **result})


if __name__ == "__main__":
    main()
