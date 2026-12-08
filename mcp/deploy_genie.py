"""Create or update the Genie space from mcp/genie-space.json, and share it with sp-mcp-reader (CAN_RUN).

Why a script and not Terraform: the provider's databricks_genie_agent uses the Genie Agent API, which this
workspace doesn't have ("The Genie Agent API is not available in this workspace"). The older Genie Spaces API
works. This script is idempotent: it updates the space whose id is in mcp/genie-space.id, or creates it
(and writes the id) when that file is missing.

Runs as you (az login). Host, warehouse, catalog and the reader's id come from `terraform output` in
infra/02-databricks, so there is nothing to configure.

    python mcp/deploy_genie.py            # create/update + share, prints the space id
    python mcp/deploy_genie.py --dry-run  # print the serialized space, change nothing
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFINITION = ROOT / "mcp" / "genie-space.json"
SPACE_ID_FILE = ROOT / "mcp" / "genie-space.id"
TF_DIR = ROOT / "infra" / "02-databricks"
AZURE_DATABRICKS_APP_ID = "2ff814a6-3304-4ab8-85cb-cd0e6f879c1d"  # well-known resource id for Azure Databricks


def sh(cmd: list[str], cwd: Path | None = None) -> str:
    # shell=True on Windows, so az.cmd and terraform resolve from PATH.
    return subprocess.check_output(subprocess.list2cmdline(cmd), cwd=cwd, shell=True, text=True).strip()


def tf_outputs() -> dict:
    out = json.loads(sh(["terraform", "output", "-json"], cwd=TF_DIR))
    return {k: v["value"] for k, v in out.items()}


def _id(kind: str, key: str) -> str:
    # The API wants 32-character hex ids. md5 of a stable key gives the same id on every deploy.
    return hashlib.md5(f"{kind}-{key}".encode()).hexdigest()


def _lines(text: str) -> list[str]:
    # The serialized format stores text as a list of lines, each keeping its newline.
    return text.splitlines(keepends=True) or [""]


def serialize(defn: dict, gold: str) -> dict:
    sub = lambda s: s.replace("{gold}", gold)  # noqa: E731
    examples = sorted(defn["examples"], key=lambda e: _id("ex", e["key"]))
    benchmarks = sorted(defn["benchmarks"], key=lambda b: _id("bm", b["key"]))
    return {
        "version": 1,
        "config": {
            "sample_questions": [{"id": _id("ex", e["key"]), "question": [e["question"]]} for e in examples],
        },
        "data_sources": {
            "tables": [
                {"identifier": f"{gold}.{name}", "description": [desc]} for name, desc in sorted(defn["tables"].items())
            ],
        },
        "instructions": {
            "text_instructions": [{"id": _id("text", "main"), "content": _lines("\n".join(defn["instructions"]))}],
            "example_question_sqls": [
                {"id": _id("ex", e["key"]), "question": [e["question"]], "sql": _lines(sub(e["sql"]))} for e in examples
            ],
        },
        "benchmarks": {
            "questions": [
                {
                    "id": _id("bm", b["key"]),
                    "question": [b["question"]],
                    "answer": [{"format": "SQL", "content": _lines(sub(b["sql"]))}],
                }
                for b in benchmarks
            ],
        },
    }


class Api:
    def __init__(self, host: str):
        self.host = host.rstrip("/")
        self.token = sh(
            [
                "az",
                "account",
                "get-access-token",
                "--resource",
                AZURE_DATABRICKS_APP_ID,
                "--query",
                "accessToken",
                "-o",
                "tsv",
            ]
        )

    def __call__(self, method: str, path: str, body: dict | None = None) -> dict:
        req = urllib.request.Request(
            self.host + path,
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req) as resp:
                txt = resp.read().decode()
                return json.loads(txt) if txt else {}
        except urllib.error.HTTPError as e:
            sys.exit(f"{method} {path} failed: HTTP {e.code}: {e.read().decode()}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    tf = tf_outputs()
    gold = f"{tf['catalog_name']}.gold"
    defn = json.loads(DEFINITION.read_text(encoding="utf-8"))
    space = serialize(defn, gold)
    if args.dry_run:
        print(json.dumps(space, indent=2, ensure_ascii=False))
        return

    api = Api(tf["workspace_url"])
    body = {
        "title": defn["title"],
        "description": defn["description"].replace("{gold}", gold),
        "warehouse_id": tf["sql_warehouse_id"],
        "serialized_space": json.dumps(space, ensure_ascii=False),
    }

    # The space id is kept in mcp/genie-space.id (committed, not a secret). The list endpoint can't be used to
    # find the space by title: it returned nothing in this workspace, and a second create just appends a
    # timestamp to the title instead of failing.
    if SPACE_ID_FILE.exists():
        space_id = SPACE_ID_FILE.read_text(encoding="utf-8").strip()
        api("PATCH", f"/api/2.0/genie/spaces/{space_id}", body)
        print(f"Updated Genie space {space_id}")
    else:
        # Not /Shared: there the group `users` (every identity, the reader too) inherits CAN_MANAGE.
        space_id = api("POST", "/api/2.0/genie/spaces", {**body, "parent_path": tf["workspace_folder"]})["space_id"]
        SPACE_ID_FILE.write_text(space_id + "\n", encoding="utf-8")
        print(f"Created Genie space {space_id} (id saved in {SPACE_ID_FILE.relative_to(ROOT)}, commit it)")

    # Share with the reader. PATCH adds to the ACL and leaves other entries alone.
    api(
        "PATCH",
        f"/api/2.0/permissions/genie/{space_id}",
        {
            "access_control_list": [
                {"service_principal_name": tf["mcp_reader_application_id"], "permission_level": "CAN_RUN"},
            ],
        },
    )
    print(f"Shared with sp-mcp-reader ({tf['mcp_reader_application_id']}): CAN_RUN")
    print(f"MCP URL: {tf['workspace_url'].rstrip('/')}/api/2.0/mcp/genie/{space_id}")


if __name__ == "__main__":
    main()
