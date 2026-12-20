"""One-time migration script: copy local SQLite + blobs (.local_data/) to Firestore + GCS.

Usage (from Cloud Shell or any machine authenticated with `gcloud auth application-default login`):
    GCS_BUCKET_NAME=your-bucket-name uv run python scripts/migrate_local_to_gcp.py
"""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

from app.models import ClaimRecord, PolicyRecord
from app.storage.gcp import GCPStorageBackend


def main() -> None:
    local_dir = Path(os.environ.get("LOCAL_DATA_DIR", ".local_data"))
    bucket_name = os.environ.get("GCS_BUCKET_NAME", "").strip()
    project_id = os.environ.get("GCP_PROJECT_ID", "").strip() or None
    firestore_db = os.environ.get("FIRESTORE_DATABASE", "(default)").strip() or "(default)"

    if not bucket_name:
        print("ERROR: Set GCS_BUCKET_NAME before running this script.", file=sys.stderr)
        sys.exit(1)

    db_path = local_dir / "claims.db"
    blobs_dir = local_dir / "blobs"
    if not db_path.exists():
        print(f"ERROR: Local database not found at {db_path}", file=sys.stderr)
        sys.exit(1)

    gcp = GCPStorageBackend(
        bucket_name=bucket_name,
        project_id=project_id,
        firestore_database=firestore_db,
    )

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    # 1. Customers
    customers = conn.execute("SELECT * FROM customers").fetchall()
    for row in customers:
        gcp._customers.document(row["username"]).set(dict(row))
    print(f"Migrated {len(customers)} customers.")

    # 2. Policies
    policies = conn.execute("SELECT payload FROM policies").fetchall()
    for row in policies:
        policy = PolicyRecord.model_validate_json(row["payload"])
        gcp.save_policy(policy)
    print(f"Migrated {len(policies)} policies.")

    # 3. Claims
    claims = conn.execute("SELECT payload FROM claims").fetchall()
    for row in claims:
        claim = ClaimRecord.model_validate_json(row["payload"])
        gcp.save_claim(claim)
    print(f"Migrated {len(claims)} claims.")

    # 4. Blobs
    blob_count = 0
    if blobs_dir.exists():
        for file_path in blobs_dir.rglob("*"):
            if file_path.is_file():
                rel_key = file_path.relative_to(blobs_dir).as_posix()
                gcp.save_blob(rel_key, file_path.read_bytes())
                blob_count += 1
    print(f"Migrated {blob_count} document blobs to gs://{bucket_name}/blobs/.")
    conn.close()


if __name__ == "__main__":
    main()
