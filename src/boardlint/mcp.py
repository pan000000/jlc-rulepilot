"""Minimal zero-dependency MCP stdio server (JSON-RPC 2.0, NDJSON).

Exposes the deterministic checker to AI assistants so they quote rule
findings instead of inventing pin/net facts. Read-only: it never writes
to a project directory; callers pass snapshot JSON inline.
"""
from __future__ import annotations

import json
import sys

from .diff import diff_snapshots
from .rules import run_all

TOOLS = [
    {"name": "boardlint_check",
     "description": "对嘉立创EDA工程快照 JSON 做投板前确定性体检，返回健康分与逐项问题/建议。空快照返回无法评分。",
     "inputSchema": {"type": "object", "properties": {
         "snapshot": {"type": "object"}}, "required": ["snapshot"]}},
    {"name": "boardlint_diff",
     "description": "对比两版快照，报告器件/封装/料号/引脚网络变更与换封装忘改料号风险。",
     "inputSchema": {"type": "object", "properties": {
         "old": {"type": "object"}, "new": {"type": "object"}},
         "required": ["old", "new"]}},
]


def handle(req: dict) -> dict | None:
    method, rid = req.get("method"), req.get("id")
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05",
                  "capabilities": {"tools": {}},
                  "serverInfo": {"name": "boardlint", "version": "0.3.0"}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = req.get("params") or {}
        args = params.get("arguments") or {}
        try:
            if params.get("name") == "boardlint_check":
                payload = run_all(args.get("snapshot") or {})
            elif params.get("name") == "boardlint_diff":
                payload = diff_snapshots(args.get("old") or {},
                                         args.get("new") or {})
            else:
                return {"jsonrpc": "2.0", "id": rid,
                        "error": {"code": -32602,
                                  "message": f"unknown tool {params.get('name')}"}}
        except Exception as exc:  # never crash the host session
            payload = {"error": f"{type(exc).__name__}: {exc}"}
        result = {"content": [{"type": "text",
                               "text": json.dumps(payload, ensure_ascii=False)}]}
    elif method and method.startswith("notifications/"):
        return None
    else:
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": -32601, "message": f"unknown method {method}"}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = handle(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
