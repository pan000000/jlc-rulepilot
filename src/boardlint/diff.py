"""Revision diff between two snapshots (own implementation).

Catches the classic respin traps: footprint changed but LCSC number kept,
pin silently moved to another net, part value changed without BOM update.
"""
from __future__ import annotations


def _by_id(snapshot):
    out = {}
    for c in snapshot.get("schematic_components") or []:
        if isinstance(c, dict) and c.get("designator") is not None \
                and str(c["designator"]).strip():
            # Same normalisation as rules._components: 1 and "1" are one part,
            # not an added+removed pair.
            out.setdefault(str(c["designator"]).strip(), c)
    return out


def diff_snapshots(old: dict, new: dict) -> dict:
    a, b = _by_id(old), _by_id(new)
    changes, warnings = [], []
    for d in sorted(set(b) - set(a)):
        changes.append({"designator": d, "kind": "added",
                        "detail": f"新增器件 {d}（{b[d].get('value','')}）"})
    for d in sorted(set(a) - set(b)):
        changes.append({"designator": d, "kind": "removed",
                        "detail": f"删除器件 {d}（{a[d].get('value','')}）"})
    for d in sorted(set(a) & set(b)):
        x, y = a[d], b[d]
        for field, label in (("value", "标称值"), ("footprint", "封装"),
                             ("lcsc", "立创编号")):
            if str(x.get(field) or "") != str(y.get(field) or ""):
                changes.append({"designator": d, "kind": f"{field}-changed",
                                "detail": f"{d} {label} {x.get(field)!r} -> {y.get(field)!r}"})
        if (x.get("footprint") != y.get("footprint")
                and x.get("lcsc") and x.get("lcsc") == y.get("lcsc")):
            warnings.append({"designator": d, "kind": "footprint-changed-lcsc-kept",
                             "detail": f"{d} 换了封装（{x.get('footprint')}->{y.get('footprint')}）"
                                       f"但立创编号仍是 {x.get('lcsc')}，疑似忘改料号，SMT 会贴错料"})
        pins_a = {p.get("name"): p.get("net") for p in x.get("pins") or []
                  if isinstance(p, dict)}
        pins_b = {p.get("name"): p.get("net") for p in y.get("pins") or []
                  if isinstance(p, dict)}
        for name in sorted(set(pins_a) & set(pins_b), key=str):
            if pins_a[name] != pins_b[name]:
                changes.append({"designator": d, "kind": "pin-net-changed",
                                "detail": f"{d}.{name} 网络 {pins_a[name]} -> {pins_b[name]}"
                                          "（固件引脚定义需同步）"})
    return {"changes": changes, "warnings": warnings,
            "summary": f"变更 {len(changes)} 项，风险警告 {len(warnings)} 项"}


def diff_to_markdown(result: dict) -> str:
    lines = ["# 改版对比报告", "", f"**{result['summary']}**", ""]
    for w in result["warnings"]:
        lines.append(f"- ⚠️ [{w['kind']}] {w['detail']}")
    for c in result["changes"]:
        lines.append(f"- [{c['kind']}] {c['detail']}")
    if not result["changes"] and not result["warnings"]:
        lines.append("两版快照无器件级差异。")
    return "\n".join(lines) + "\n"
