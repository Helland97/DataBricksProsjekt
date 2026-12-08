"""Prove that sp-mcp-reader can read gold and nothing else (STEG6-PLAN.md section 4).

Runs every check as the reader itself (OAuth M2M with the secret in mcp/.env) and compares the outcome with
what should happen. Exit code 1 if any check doesn't match, so it can run after every `terraform apply`.

    python mcp/check_reader.py

Two kinds of token are used:
  - scope "sql genie": the token Claude actually gets (mcp/get-token.ps1)
  - scope "all-apis":  what the *identity* can do if someone with the secret asks for more. This is the one
                       that matters for "is the role read-only?", since scopes only limit one token.
Writes are attempted as no-ops or on objects that don't exist, so nothing changes even if a check fails.
"""

from __future__ import annotations

import base64
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CATALOG = "lakehouse_dev"


def load_env() -> dict[str, str]:
    env = {}
    for line in (ROOT / "mcp" / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


ENV = load_env()
HOST = ENV["DATABRICKS_HOST"].rstrip("/")


def mint(scope: str) -> str:
    basic = base64.b64encode(f"{ENV['MCP_READER_CLIENT_ID']}:{ENV['MCP_READER_CLIENT_SECRET']}".encode()).decode()
    req = urllib.request.Request(
        f"{HOST}/oidc/v1/token",
        method="POST",
        data=urllib.parse.urlencode({"grant_type": "client_credentials", "scope": scope}).encode(),
        headers={"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(req) as r:
        return json.load(r)["access_token"]


def call(token: str, method: str, path: str, body: dict | None = None) -> tuple[int, dict | str]:
    req = urllib.request.Request(
        HOST + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
    )
    try:
        with urllib.request.urlopen(req) as r:
            txt = r.read().decode()
            try:
                return r.status, json.loads(txt)
            except json.JSONDecodeError:
                return r.status, txt
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def sql(token: str, statement: str, warehouse_id: str) -> tuple[bool, str]:
    st, res = call(
        token,
        "POST",
        "/api/2.0/sql/statements",
        {"statement": statement, "warehouse_id": warehouse_id, "wait_timeout": "50s"},
    )
    while st == 200 and res["status"]["state"] in ("PENDING", "RUNNING"):
        time.sleep(3)
        st, res = call(token, "GET", f"/api/2.0/sql/statements/{res['statement_id']}")
    if st != 200:
        return False, f"HTTP {st}: {str(res)[:160]}"
    if res["status"]["state"] != "SUCCEEDED":
        err = res["status"].get("error", {})
        return False, f"{err.get('error_code', '')}: {err.get('message', '')[:160]}"
    rows = res.get("result", {}).get("data_array", [])
    return True, f"rows={rows[:1]}"


def main() -> int:
    mcp_tok = mint("sql genie")
    full_tok = mint("all-apis")
    # The reader only sees warehouses it has CAN_USE on, which is exactly one.
    st, whs = call(full_tok, "GET", "/api/2.0/sql/warehouses")
    if st != 200 or not whs.get("warehouses"):
        sys.exit(f"The reader can't see any warehouse: HTTP {st}: {whs}")
    warehouse_id = whs["warehouses"][0]["id"]
    space_id = (ROOT / "mcp" / "genie-space.id").read_text("utf-8").strip()

    checks: list[tuple[str, bool, bool, str]] = []  # (name, expected_ok, actual_ok, detail)

    def check(name: str, expected_ok: bool, result: tuple[bool, str]) -> None:
        checks.append((name, expected_ok, result[0], result[1]))

    # --- Data: Unity Catalog grants ------------------------------------------------------------------------
    check(
        "SELECT gold.fct_invoices",
        True,
        sql(mcp_tok, f"select count(*) from {CATALOG}.gold.fct_invoices", warehouse_id),
    )
    check(
        "SELECT silver.stg_erp__customers",
        False,
        sql(mcp_tok, f"select * from {CATALOG}.silver.stg_erp__customers limit 1", warehouse_id),
    )
    check(
        "SELECT bronze.customers",
        False,
        sql(mcp_tok, f"select * from {CATALOG}.bronze.customers limit 1", warehouse_id),
    )
    check("SELECT audit (any table)", False, sql(mcp_tok, f"show tables in {CATALOG}.audit", warehouse_id))
    check(
        "CREATE TABLE in gold",
        False,
        sql(full_tok, f"create table {CATALOG}.gold.zz_reader_probe as select 1 as x", warehouse_id),
    )
    check(
        "DELETE FROM gold (where false)",
        False,
        sql(full_tok, f"delete from {CATALOG}.gold.rpt_trial_balance where 1 = 0", warehouse_id),
    )

    # --- Workspace objects: can the identity change what Claude relies on? --------------------------------
    st, sp = call(full_tok, "GET", f"/api/2.0/genie/spaces/{space_id}")
    title = sp.get("title") if isinstance(sp, dict) else None
    if title:
        st, res = call(full_tok, "PATCH", f"/api/2.0/genie/spaces/{space_id}", {"title": title})  # no-op edit
        check("Edit Genie space (no-op, all-apis token)", False, (st == 200, f"HTTP {st}: {str(res)[:120]}"))
    else:
        check("Read Genie space (all-apis token)", True, (False, f"HTTP {st}: {str(sp)[:120]}"))
    st, res = call(mcp_tok, "PATCH", f"/api/2.0/genie/spaces/{space_id}", {"title": title or "x"})
    check("Edit Genie space (no-op, MCP token)", False, (st == 200, f"HTTP {st}: {str(res)[:120]}"))
    # No-op: re-grant the reader the CAN_USE it already has. Needs CAN_MANAGE on the warehouse.
    st, res = call(
        full_tok,
        "PATCH",
        f"/api/2.0/permissions/warehouses/{warehouse_id}",
        {
            "access_control_list": [
                {"service_principal_name": ENV["MCP_READER_CLIENT_ID"], "permission_level": "CAN_USE"}
            ]
        },
    )
    check("Change warehouse ACL (no-op)", False, (st == 200, f"HTTP {st}: {str(res)[:120]}"))

    # --- Genie: the reader can ask (CAN_RUN), without the MCP preview -------------------------------------
    st, res = call(
        mcp_tok,
        "POST",
        f"/api/2.0/genie/spaces/{space_id}/start-conversation",
        {"content": "Hvor mye har vi i kundefordringer totalt?"},
    )
    if st == 200:
        path = f"/api/2.0/genie/spaces/{space_id}/conversations/{res['conversation_id']}/messages/{res['message_id']}"
        for _ in range(30):
            time.sleep(4)
            st, res = call(mcp_tok, "GET", path)
            if res.get("status") in ("COMPLETED", "FAILED", "CANCELLED"):
                break
        sqls = [a["query"]["query"] for a in res.get("attachments", []) if "query" in a]
        check(
            "Ask Genie (Genie API)",
            True,
            (res.get("status") == "COMPLETED", f"{res.get('status')}: {' '.join(sqls)[:120]}"),
        )
    else:
        check("Ask Genie (Genie API)", True, (False, f"HTTP {st}: {str(res)[:120]}"))

    # --- MCP servers: reachable with the MCP token? (needs Managed MCP Servers in workspace Previews) --------
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    for name, path in [
        ("MCP sql tools/list", "/api/2.0/mcp/sql"),
        ("MCP genie tools/list", f"/api/2.0/mcp/genie/{space_id}"),
    ]:
        st, res = call(mcp_tok, "POST", path, rpc)
        tools = []
        if isinstance(res, str) and "data:" in res:  # streamable HTTP may answer as an SSE event
            res = json.loads(res.split("data:", 1)[1].strip().splitlines()[0])
        if isinstance(res, dict):
            tools = [t["name"] for t in res.get("result", {}).get("tools", [])]
        check(name, True, (st == 200 and bool(tools), f"HTTP {st}: {tools or str(res)[:160]}"))

    width = max(len(c[0]) for c in checks)
    failed = 0
    for name, expected, actual, detail in checks:
        ok = expected == actual
        failed += not ok
        verdict = "PASS" if ok else "FAIL"
        want = "allowed" if expected else "denied"
        print(f"{verdict}  {name:<{width}}  expected {want:<7}  {detail}")
    print(f"\n{len(checks) - failed}/{len(checks)} as expected")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
