"""CLI: python -m boardlint.cli snapshot.json [--format md|json] [--fail-on error|warning|info]
Exit 2 = snapshot unreadable/invalid (gate fails closed); exit 1 = findings at/above --fail-on.

Exit code 1 when a finding at/above --fail-on exists, so the tool can gate
a CI step before Gerber export. Default: never fail (report-only).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .diff import diff_snapshots, diff_to_markdown
from .report import to_html, to_json, to_markdown
from .rules import run_all

RANK = {"info": 0, "warning": 1, "error": 2}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="boardlint", description="嘉立创EDA投板前体检")
    parser.add_argument("snapshot", help="snapshot JSON 路径（collector 生成或 examples/ 示例）")
    parser.add_argument("--format", choices=("md", "json", "html"), default="md")
    parser.add_argument("--diff", metavar="OLD_SNAPSHOT", help="与旧版快照对比（改版检查），当前快照为新版")
    parser.add_argument("--fail-on", choices=("error", "warning", "info", "never"),
                        default="never")
    args = parser.parse_args(argv)

    # Gate must fail closed: an unreadable/invalid snapshot is exit 2,
    # never a traceback that CI might misread or a silent pass.
    try:
        snapshot = json.loads(Path(args.snapshot).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"boardlint: cannot read snapshot {args.snapshot!r}: {exc}",
              file=sys.stderr)
        return 2
    if not isinstance(snapshot, dict):
        print(f"boardlint: snapshot must be a JSON object, got "
              f"{type(snapshot).__name__}", file=sys.stderr)
        return 2
    if args.diff:
        try:
            old = json.loads(Path(args.diff).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            print(f"boardlint: cannot read snapshot {args.diff!r}: {exc}", file=sys.stderr)
            return 2
        if not isinstance(old, dict):
            print("boardlint: old snapshot must be a JSON object", file=sys.stderr)
            return 2
        result = diff_snapshots(old, snapshot)
        sys.stdout.write(to_json(result) if args.format == "json" else diff_to_markdown(result))
        return 1 if result["warnings"] else 0
    result = run_all(snapshot)
    render = {"json": to_json, "html": to_html}.get(args.format, to_markdown)
    sys.stdout.write(render(result))
    if args.fail_on != "never" and any(
        RANK[f["severity"]] >= RANK[args.fail_on] for f in result["findings"]
    ):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
