"""BoardLint RulePilot (reversible branch, original project upgrade).

Three-layer config (default/company/project) with per-type tightening
semantics, conflict blocks auto-write, batch plan grouped by root cause
with dependencies + per-group approval, selective repair on a snapshot
copy only. Never writes an EDA project; patches are proposals verified
on the copy. Missing data -> UNKNOWN, never assumed pass.

Safety invariants (Dot independent review 2026-12-27, 4 blocking defects):
1. merge_config knows each key's direction (min/max/enum/set/bool).
   A weaker hard value, clearing a hard value with None, or dropping a
   hard rule via rules_enabled is a conflict and is NOT applied, unless
   the caller passes an explicit authorized waiver for that exact key.
   Config is wired into run_checks(), not just stored.
2. selective_repair never deletes by designator, and identical
   value/nets do NOT make two entries one device: two 4.7k resistors
   in parallel between 3V3-SDA at different schematic coordinates are
   two physical instances whose multiplicity is part of the function.
   Distinct stable UUIDs are therefore distinct physical instances by
   default -> manual relabel, never auto-deleted on batch approval.
   Auto-dedup is allowed only for a traceably duplicated EXPORT ROW
   of the same original object: either the same stable UUID repeated
   with no conflicting attributes, or distinct record UUIDs sharing
   a provenance id (source_object_id / origin_object_id /
   original_object_id / export_source_object_id) with identical
   function AND identical placement (page/x/y). Missing provenance
   or placement evidence is UNKNOWN, not permission. Removing a real
   (non-duplicate) device requires a separate explicit design-intent
   patch (approvals[group]["design_intent_patches"] naming the exact
   UUID, action="remove-device", and a reason); that is a design
   CHANGE -- multiplicity/function change is reported as such, never
   claimed "function unchanged". The netlist invariant is a multiset
   over physical instance ids + pin endpoints, so parallel devices
   keep their multiplicity.
3. Finding counts always carry error/warning/info keys (default 0).
4. plan() groups by root cause with depends_on + approval state;
   unknown rules are reported as unknown-unhandled, never dropped.
   Repair requires per-group approval, checks for ANY new finding
   (not just error count), verifies netlist/attribute invariants, and
   reports every unresolved/unknown group.
"""
from __future__ import annotations

import copy
import json
import math
import re
from collections import Counter
from pathlib import Path

# --------------------------------------------------------------------------
# Rule registry: hard rules can never be disabled by a config layer.
# --------------------------------------------------------------------------
HARD_RULES = frozenset({
    "incomplete-snapshot", "duplicate-designator", "sch-not-in-pcb",
    "footprint-mismatch", "pin-count-mismatch", "net-case-mismatch",
    "power-rail-short", "power-cross-domain",
    "drc-schematic", "drc-pcb",
})
SOFT_RULES = frozenset({
    "pcb-not-in-sch", "component-overlap", "floating-net",
    "missing-lcsc", "invalid-lcsc-format", "missing-value",
    "no-decoupling-on-power-net", "decoupling-too-far",
    "bom-lcsc-conflict", "bom-multiple-lcsc-same-value",
    "extended-library-part", "double-sided-smt",
    "silkscreen-over-pad", "silkscreen-text-too-small",
    "silkscreen-stroke-too-thin",
    "typec-cc-missing-pulldown", "typec-cc-not-in-snapshot",
    "typec-cc-pulldown-value", "typec-cc-shared",
    "i2c-missing-pullup", "i2c-pair-incomplete", "i2c-pullup-value",
    "power-pin-net-mismatch", "regulator-output-mismatch",
    "layer-not-allowed", "warning-budget",  # emitted by run_checks
})
ALL_RULES = HARD_RULES | SOFT_RULES

# --------------------------------------------------------------------------
# Config schema. kind defines tightening:
#   min   : larger is stricter (e.g. min clearance)
#   max   : smaller is stricter (e.g. max decoupling distance)
#   enum  : higher rank in "values" is stricter
#   set   : subset is stricter (allowed_layers); adding = weaker,
#           incomparable change = conflict (not a pure tightening)
#   bool  : True is stricter
# "applies" names how run_checks consumes the value; None = no checker
# consumes it yet, so a set value is reported UNKNOWN, never fake-pass.
# --------------------------------------------------------------------------
CONFIG_SPECS = {
    "hard.min_clearance_mm": {
        "kind": "min", "applies": None,
        "note": "no geometry checker consumes clearance yet -> UNKNOWN"},
    "hard.decoupling_max_mm": {
        "kind": "max", "applies": "boardlint.decoupling_max_mm"},
    "hard.silk_min_height_mm": {
        "kind": "min", "applies": "boardlint.silk_min_height_mm"},
    "hard.allowed_layers": {
        "kind": "set", "applies": "layer-not-allowed",
        "values": ("top", "bottom")},
    "hard.inspection_level": {
        "kind": "enum", "applies": None,
        "values": ("basic", "standard", "strict"),
        "note": "recorded only; no checker branches on it yet -> UNKNOWN"},
    "hard.require_verified_lcsc": {
        "kind": "bool", "applies": "escalate-lcsc-findings"},
    "soft.prefer_same_lcsc": {"kind": "bool", "applies": None},
    "soft.max_warnings": {"kind": "max", "applies": "warning-budget"},
}

DEFAULTS = {
    "version": "jlc-default-2026-12-26",
    "source": "https://jlcpcb.com/capabilities/Capabilities "
              "(conditional, verify per process)",
    "hard": {
        "min_clearance_mm": None,       # UNKNOWN until process known
        "decoupling_max_mm": 5.0,
        "silk_min_height_mm": 0.8,
        "allowed_layers": ["top", "bottom"],
        "inspection_level": "standard",
        "require_verified_lcsc": False,
    },
    "soft": {"prefer_same_lcsc": True, "max_warnings": None},
    "rules_enabled": sorted(ALL_RULES),
}


def _is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) \
        and math.isfinite(v)


def _validate(spec, v):
    """Return error string or None. None handled by caller (clearing)."""
    kind = spec["kind"]
    if kind in ("min", "max"):
        if not _is_number(v):
            return f"expected finite number, got {v!r}"
        if v < 0:
            return f"negative value {v!r} not allowed"
    elif kind == "bool":
        if not isinstance(v, bool):
            return f"expected bool, got {v!r}"
    elif kind == "enum":
        if v not in spec["values"]:
            return f"expected one of {spec['values']}, got {v!r}"
    elif kind == "set":
        if not isinstance(v, (list, tuple, set)) or \
                not all(isinstance(x, str) for x in v):
            return f"expected list of strings, got {v!r}"
        unknown = set(v) - set(spec.get("values", ()))
        if spec.get("values") and unknown:
            return f"unknown members {sorted(unknown)}"
        if not v:
            return "empty set would forbid everything; refusing"
    return None


def _weaker(spec, old, new):
    """True if new is weaker than old (or incomparable for sets)."""
    kind = spec["kind"]
    if kind == "min":
        return new < old
    if kind == "max":
        return new > old
    if kind == "bool":
        return old is True and new is False
    if kind == "enum":
        return spec["values"].index(new) < spec["values"].index(old)
    if kind == "set":
        return not set(new) <= set(old)  # superset or incomparable
    return True


def merge_config(company=None, project=None, authorized_waivers=()):
    """Merge default <- company <- project.

    A layer may only TIGHTEN hard constraints. Weakening, clearing with
    None, disabling a hard rule, or an unknown/invalid hard key is a
    conflict: the weaker value is not applied and auto-write is blocked.
    The only escape is an explicit caller-side waiver naming the exact
    key ("hard.decoupling_max_mm" or "rule:duplicate-designator");
    a waiver written inside the layer data itself is not authorization.
    Soft keys may move either way but are still type-checked.
    """
    waivers = set(authorized_waivers or ())
    cfg = copy.deepcopy(DEFAULTS)
    conflicts, waived = [], []
    for layer, name in [(company, "company"), (project, "project")]:
        if layer is None:
            continue
        if not isinstance(layer, dict):
            conflicts.append(f"{name}: layer is not an object, ignored")
            continue
        for sect in ("hard", "soft"):
            values = layer.get(sect)
            if values is None:
                continue
            if not isinstance(values, dict):
                conflicts.append(f"{name}.{sect}: not an object, ignored")
                continue
            for k, v in values.items():
                key = f"{sect}.{k}"
                spec = CONFIG_SPECS.get(key)
                if spec is None:
                    conflicts.append(
                        f"{name}.{key}: unknown config key, not applied")
                    continue
                old = cfg[sect].get(k)
                if v is None:
                    if sect == "hard" and old is not None:
                        if key in waivers:
                            cfg[sect][k] = None
                            waived.append(f"{name}.{key} cleared by waiver")
                        else:
                            conflicts.append(
                                f"{name}.{key}=None would clear hard "
                                f"constraint {old!r}: not applied, "
                                "auto-write blocked")
                    else:
                        cfg[sect][k] = None  # still UNKNOWN / soft clear
                    continue
                err = _validate(spec, v)
                if err:
                    conflicts.append(f"{name}.{key}: {err}, not applied")
                    continue
                if sect == "hard" and old is not None and _weaker(spec, old, v):
                    if key in waivers:
                        cfg[sect][k] = copy.deepcopy(v)
                        waived.append(
                            f"{name}.{key}={v!r} weaker than {old!r}, "
                            "applied under authorized waiver")
                    else:
                        conflicts.append(
                            f"{name}.{key}={v!r} weaker than {old!r} "
                            f"({spec['kind']}): not applied, "
                            "auto-write blocked")
                    continue
                cfg[sect][k] = copy.deepcopy(v)
        if "rules_enabled" in layer:
            wanted = layer["rules_enabled"]
            if wanted is None:
                conflicts.append(
                    f"{name}.rules_enabled=None would clear rule set: "
                    "not applied, auto-write blocked")
            elif not isinstance(wanted, (list, tuple, set)) or \
                    not all(isinstance(r, str) for r in wanted):
                conflicts.append(
                    f"{name}.rules_enabled: expected list of rule names, "
                    "not applied")
            else:
                wanted = set(wanted)
                unknown = wanted - ALL_RULES
                if unknown:
                    conflicts.append(
                        f"{name}.rules_enabled: unknown rules "
                        f"{sorted(unknown)}, not applied")
                dropped_hard = (set(cfg["rules_enabled"]) & HARD_RULES) - wanted
                unwaived = {r for r in dropped_hard
                            if f"rule:{r}" not in waivers}
                if unwaived:
                    conflicts.append(
                        f"{name}.rules_enabled drops hard rules "
                        f"{sorted(unwaived)}: kept enabled, "
                        "auto-write blocked")
                waived_dropped = dropped_hard - unwaived
                if waived_dropped:
                    waived.append(
                        f"{name} hard rules {sorted(waived_dropped)} "
                        "disabled under authorized waiver")
                # Soft rules may be dropped freely; hard rules survive
                # unless waived. Unknown names never enter the set.
                cfg["rules_enabled"] = sorted(
                    (wanted & ALL_RULES) | unwaived)
        cfg[name + "_version"] = layer.get("version", "unversioned")
    cfg["conflicts"] = conflicts
    cfg["waived"] = waived
    cfg["auto_write_allowed"] = not conflicts
    cfg["unknown_hard"] = [
        k for k, spec in CONFIG_SPECS.items()
        if k.startswith("hard.")
        and (cfg["hard"].get(k.split(".", 1)[1]) is None
             or spec["applies"] is None
             and cfg["hard"].get(k.split(".", 1)[1]) is not None)]
    return cfg


def inspect_eprj3(path):
    p = Path(path)
    data = json.loads(p.read_text(encoding="utf-8"))
    prof = data.get("profile", {})
    return {"name": data.get("name"), "pcb_count": data.get("pcb_count"),
            "boards": len(prof.get("boards", {})),
            "schematics": len(prof.get("schematics", {})),
            "pcbs": len(prof.get("pcbs", {})),
            "editable_pcb": bool(data.get("pcb_count")),
            "status": "UNKNOWN-no-editable-pcb" if not data.get("pcb_count")
                      else "has-pcb-needs-client-extract"}


# --------------------------------------------------------------------------
# Config wired into the actual checks.
# --------------------------------------------------------------------------
def _run_all(snapshot):
    import sys
    src = str(Path(__file__).resolve().parent.parent / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from boardlint.rules import run_all
    return run_all(snapshot)


def normalize_counts(counts):
    """Counts always carry all severities (defect 3: KeyError)."""
    counts = counts or {}
    return {sev: int(counts.get(sev, 0) or 0)
            for sev in ("error", "warning", "info")}


_LAYER_ALIASES = {"top": "top", "f.cu": "top", "front": "top", "顶层": "top",
                  "bottom": "bottom", "b.cu": "bottom", "back": "bottom",
                  "底层": "bottom"}


def run_checks(snapshot, cfg=None):
    """Run BoardLint with RulePilot config actually applied.

    - hard.decoupling_max_mm / hard.silk_min_height_mm are injected as
      the snapshot's boardlint thresholds (config wins over snapshot).
    - hard.allowed_layers adds layer-not-allowed errors.
    - hard.require_verified_lcsc escalates LCSC findings to error.
    - soft rules not in rules_enabled are filtered; hard rules are
      always reported (merge_config already refused to drop them).
    - soft.max_warnings adds a warning-budget finding when exceeded.
    Hard keys no checker consumes are listed in report["unknown_hard"].
    """
    cfg = cfg or merge_config()
    work = copy.deepcopy(snapshot)
    boardlint = work.get("boardlint") if isinstance(
        work.get("boardlint"), dict) else {}
    if cfg["hard"].get("decoupling_max_mm") is not None:
        boardlint["decoupling_max_mm"] = cfg["hard"]["decoupling_max_mm"]
    if cfg["hard"].get("silk_min_height_mm") is not None:
        boardlint["silk_min_height_mm"] = cfg["hard"]["silk_min_height_mm"]
    work["boardlint"] = boardlint
    report = _run_all(work)
    findings = list(report.get("findings") or [])

    allowed = cfg["hard"].get("allowed_layers")
    if allowed is not None:
        for c in work.get("pcb_components") or []:
            if not isinstance(c, dict):
                continue
            raw = str(c.get("layer") or c.get("side") or "").strip().lower()
            side = _LAYER_ALIASES.get(raw)
            if side and side not in allowed:
                findings.append({
                    "rule": "layer-not-allowed", "severity": "error",
                    "designator": str(c.get("designator") or "-"),
                    "message": f"{c.get('designator')} 位于 {side} 层，"
                               f"不在允许层 {sorted(allowed)} 内",
                    "suggestion": "移回允许层，或经授权放宽 allowed_layers。"})

    if cfg["hard"].get("require_verified_lcsc"):
        for f in findings:
            if f["rule"] in ("missing-lcsc", "invalid-lcsc-format"):
                f["severity"] = "error"

    enabled = set(cfg.get("rules_enabled") or ALL_RULES)
    findings = [f for f in findings
                if f["rule"] in HARD_RULES or f["rule"] in enabled]

    budget = (cfg.get("soft") or {}).get("max_warnings")
    counts = normalize_counts(Counter(f["severity"] for f in findings))
    if budget is not None and counts["warning"] > budget:
        findings.append({
            "rule": "warning-budget", "severity": "warning",
            "designator": "-",
            "message": f"警告 {counts['warning']} 条超过软预算 {budget} 条",
            "suggestion": "逐组处理警告或经审核调整预算。"})
        counts = normalize_counts(Counter(f["severity"] for f in findings))

    report["findings"] = findings
    report["counts"] = counts
    report["unknown_hard"] = cfg.get("unknown_hard", [])
    report["config_conflicts"] = cfg.get("conflicts", [])
    return report


# --------------------------------------------------------------------------
# Batch plan: root-cause groups, dependencies, approval state.
# --------------------------------------------------------------------------
# rule -> (group, root cause, depends_on groups, action)
RULE_GROUPS = {
    "incomplete-snapshot": ("snapshot-completeness", "采集不完整",
                            (), "manual-review"),
    "duplicate-designator": ("duplicate-designator", "位号重复/未重新标注",
                             ("snapshot-completeness",),
                             "auto-patch-candidate"),
    "footprint-mismatch": ("footprint-mismatch", "原理图/PCB封装不一致",
                           ("duplicate-designator",), "propose-only"),
    "sch-not-in-pcb": ("sch-pcb-sync", "原理图未同步到PCB",
                       ("duplicate-designator", "footprint-mismatch"),
                       "manual-review"),
    "pcb-not-in-sch": ("sch-pcb-sync", "PCB多出器件",
                       ("duplicate-designator",), "manual-review"),
    "pin-count-mismatch": ("footprint-mismatch", "封装引脚数不一致",
                           ("duplicate-designator",), "manual-review"),
    "layer-not-allowed": ("placement", "器件在不允许层",
                          ("sch-pcb-sync",), "manual-review"),
    "component-overlap": ("placement", "器件重叠",
                          ("sch-pcb-sync",), "manual-review"),
    "decoupling-too-far": ("decoupling", "去耦距离过远",
                           ("placement",), "manual-review"),
    "no-decoupling-on-power-net": ("decoupling", "电源网无去耦",
                                   (), "manual-review"),
    "drc-pcb": ("drc", "PCB DRC", ("placement", "footprint-mismatch"),
                "manual-review"),
    "drc-schematic": ("drc", "原理图DRC", ("duplicate-designator",),
                      "manual-review"),
    "floating-net": ("nets", "悬空网络", ("duplicate-designator",), "manual-review"),
    "net-case-mismatch": ("nets", "网络名大小写不一致", (), "manual-review"),
    "missing-lcsc": ("bom", "BOM编号缺失/未核实", ("duplicate-designator",), "manual-review"),
    "invalid-lcsc-format": ("bom", "BOM编号缺失/未核实", ("duplicate-designator",), "manual-review"),
    "missing-value": ("bom", "器件标称值缺失", (), "manual-review"),
    "bom-lcsc-conflict": ("bom", "BOM编号冲突", ("duplicate-designator",), "manual-review"),
    "bom-multiple-lcsc-same-value": ("bom", "同值多编号", (), "manual-review"),
    "extended-library-part": ("manufacturing", "制造提示", (), "manual-review"),
    "double-sided-smt": ("manufacturing", "制造提示", (), "manual-review"),
    "silkscreen-over-pad": ("silkscreen", "丝印问题", ("placement",), "manual-review"),
    "silkscreen-text-too-small": ("silkscreen", "丝印问题", (), "manual-review"),
    "silkscreen-stroke-too-thin": ("silkscreen", "丝印问题", (), "manual-review"),
    "typec-cc-missing-pulldown": ("interface", "接口电路", (), "manual-review"),
    "typec-cc-not-in-snapshot": ("interface", "接口电路", (), "manual-review"),
    "typec-cc-pulldown-value": ("interface", "接口电路", (), "manual-review"),
    "typec-cc-shared": ("interface", "接口电路", (), "manual-review"),
    "i2c-missing-pullup": ("interface", "接口电路", (), "manual-review"),
    "i2c-pair-incomplete": ("interface", "接口电路", (), "manual-review"),
    "i2c-pullup-value": ("interface", "接口电路", (), "manual-review"),
    "power-pin-net-mismatch": ("power", "电源网络", (), "manual-review"),
    "power-rail-short": ("power", "电源网络", (), "manual-review"),
    "power-cross-domain": ("power", "电源网络", (), "manual-review"),
    "regulator-output-mismatch": ("power", "电源网络", (), "manual-review"),
    "warning-budget": ("warning-budget", "警告超软预算", (), "manual-review"),
}


def _approval_for(approvals, group):
    if not approvals:
        return None
    entry = approvals.get(group)
    if entry is True:
        return {"approved": True, "objects": [],
                "design_intent_patches": []}
    if isinstance(entry, dict) and entry.get("approved", True):
        return {"approved": True,
                "objects": list(entry.get("objects") or []),
                "design_intent_patches": list(
                    entry.get("design_intent_patches") or []),
                "approved_by": entry.get("approved_by")}
    return None


def plan(findings, approvals=None):
    """Group findings by root cause; never drop an unknown rule.

    Each group: group/count/items/rules/root_cause/depends_on/
    blocked_by/approval_required/approved/action/status. Status is one
    of ready / awaiting-approval / blocked-dependency / manual-review /
    unknown-unhandled. Groups are topologically ordered (deps first).
    """
    groups = {}
    for f in findings or []:
        rule = f.get("rule", "")
        if rule in RULE_GROUPS:
            group, cause, deps, action = RULE_GROUPS[rule]
        else:
            group, cause, deps, action = (
                f"unknown:{rule}", "未知规则，未处理", (),
                "manual-review")
        g = groups.setdefault(group, {
            "group": group, "items": [], "rules": set(),
            "root_cause": cause, "depends_on": list(deps),
            "action": action})
        g["items"].append(f)
        g["rules"].add(rule)
        # A group is only auto-patchable if every rule in it is.
        if action != "auto-patch-candidate":
            g["action"] = action if g["action"] != "propose-only" \
                else g["action"]
    present = set(groups)
    out = []
    for g in groups.values():
        blocked = [d for d in g["depends_on"] if d in present]
        approval = _approval_for(approvals, g["group"])
        approval_required = g["action"] in ("auto-patch-candidate",
                                            "propose-only")
        if g["group"].startswith("unknown:"):
            status = "unknown-unhandled"
        elif blocked:
            status = "blocked-dependency"
        elif approval_required and not approval:
            status = "awaiting-approval"
        elif g["action"] == "manual-review":
            status = "manual-review"
        else:
            status = "ready"
        out.append({
            "group": g["group"], "count": len(g["items"]),
            "items": g["items"], "rules": sorted(g["rules"]),
            "root_cause": g["root_cause"],
            "depends_on": g["depends_on"], "blocked_by": blocked,
            "approval_required": approval_required,
            "approved": bool(approval),
            "approved_objects": (approval or {}).get("objects", []),
            "design_intent_patches": (approval or {}).get(
                "design_intent_patches", []),
            "action": g["action"], "status": status})

    # Topological order: dependencies before dependents, stable by name.
    ordered, done, pending = [], set(), list(out)
    while pending:
        ready = [g for g in pending
                 if all(d not in present or d in done
                        for d in g["depends_on"])]
        if not ready:  # cycle: keep remainder, mark blocked
            for g in pending:
                g["status"] = "blocked-dependency"
            ordered.extend(sorted(pending, key=lambda x: x["group"]))
            break
        for g in sorted(ready, key=lambda x: x["group"]):
            ordered.append(g)
            done.add(g["group"])
            pending.remove(g)
    return ordered


# --------------------------------------------------------------------------
# Selective repair.
# --------------------------------------------------------------------------
_ID_FIELDS = ("uuid", "component_uuid", "stable_id", "id")


def _stable_id(comp):
    for field in _ID_FIELDS:
        value = comp.get(field)
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


def _pin_id(pin):
    """Physical pin endpoint id (pad preferred over schematic name)."""
    if not isinstance(pin, dict):
        return None
    for field in ("physical_pad_id", "pad", "pin_id", "pin",
                  "number", "name"):
        value = pin.get(field)
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


def _missing_pin_id(comp):
    """Empty/missing pins block electrical dedup too: no pin evidence
    is UNKNOWN, unless verifiable no-electrical-pins evidence given."""
    pins = comp.get("pins")
    if not isinstance(pins, list) or not pins:
        return not (comp.get("no_electrical_pins") is True
                    and comp.get("no_electrical_pins_evidence"))
    return any(not isinstance(p, dict) or _pin_id(p) is None
               or ("logic_pin_number" in p
                   and not p.get("physical_pad_id")
                   and not p.get("pad"))
               for p in pins)


def _functional_key(comp):
    """Identity of what the device IS: value/footprint/lcsc/pin-net map.
    Two entries with the same designator but different functional keys
    are two real devices, not a duplicate record."""
    pins = comp.get("pins") if isinstance(comp.get("pins"), list) else []
    # Physical pin endpoint identity: pad (PCB PAD_NET) first, then
    # schematic name/pin/number. Missing identity is a distinct
    # sentinel, never "" collapsing distinct endpoints together.
    pin_map = tuple(sorted(
        (_pin_id(p) or "\0MISSING-PIN-ID",
         str(p.get("logic_pin_number") or "").strip(),
         str(p.get("net") or "").strip())
        for p in pins if isinstance(p, dict)))
    return (str(comp.get("designator") or "").strip(),
            str(comp.get("value") or "").strip(),
            str(comp.get("footprint") or "").strip(),
            str(comp.get("lcsc") or "").strip(), pin_map)


_PROVENANCE_FIELDS = ("source_object_id", "origin_object_id",
                      "original_object_id", "export_source_object_id")


def _provenance_id(comp):
    """Id of the ORIGINAL object a record was exported from, if the
    collector recorded it. Distinct record UUIDs sharing one
    provenance id are candidate duplicate export rows of one object;
    without it there is no evidence two records are one device."""
    for field in _PROVENANCE_FIELDS:
        value = comp.get(field)
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


def _placement_key(comp):
    """Schematic placement evidence (page/x/y), or None if absent.
    Two identical resistors at x=0 and x=20 are two placements, i.e.
    two physical instances (parallel), not one duplicated row."""
    page = comp.get("page", comp.get("sheet", comp.get("sheet_id")))
    x, y = comp.get("x"), comp.get("y")
    if page is None and x is None and y is None:
        return None
    return (None if page is None else str(page),
            None if x is None else float(x),
            None if y is None else float(y))


def _physical_id(comp):
    """Identity of the physical instance a record refers to:
    provenance id if recorded, else its stable UUID, else None
    (anonymous record = its own unknown instance, counted per row)."""
    return _provenance_id(comp) or _stable_id(comp)


def _netlist_signature(snapshot):
    """Multiset signature over PHYSICAL instances + pin endpoints.

    Identified instances count once per physical id (duplicate export
    rows of one original collapse), but distinct UUIDs -- e.g. two
    identical 4.7k resistors in parallel 3V3-SDA -- each count, so
    deleting one changes the signature. Anonymous records count per
    row (multiplicity preserved, identity UNKNOWN).
    Returns (devices Counter, endpoints Counter)."""
    sch = snapshot.get("schematic_components") or []
    devices, endpoints = Counter(), Counter()
    seen = set()
    for c in sch:
        if not isinstance(c, dict):
            continue
        fkey = _functional_key(c)
        pid = _physical_id(c)
        if pid is not None:
            if (pid, fkey) in seen:
                continue  # duplicate export row of same original
            seen.add((pid, fkey))
            devices[(pid, fkey)] += 1
            for name, logic, net in fkey[4]:
                if net:
                    endpoints[(net, pid, name, logic)] += 1
        else:
            devices[(None, fkey)] += 1
            for name, logic, net in fkey[4]:
                if net:
                    endpoints[(net, None, fkey[0], name, logic)] += 1
    return devices, endpoints


# Public alias for tests / independent verification.
netlist_signature = _netlist_signature


def _finding_keys(report):
    """Multiset of finding identities; digits normalised so a count in
    the message (出现3次 -> 出现2次) is not a 'new' finding."""
    return Counter(
        (f.get("rule"), f.get("severity"), f.get("designator"),
         re.sub(r"\d+", "#", str(f.get("message") or "")))
        for f in report.get("findings") or [])


def _verify_trial(base_report, trial_report, base_snap, trial_snap,
                  design_intent_removed=None):
    """Return list of rejection reasons; empty = safe to keep.

    Default (dedup): physical-instance multiset must be identical.
    Design-intent removal of a real device: the multiset must shrink
    by EXACTLY that one instance (devices + its pin endpoints) and
    nothing else -- the change is intended, but any collateral change
    still rolls back."""
    reasons = []
    new = _finding_keys(trial_report) - _finding_keys(base_report)
    if new:
        reasons.append(
            f"引入新问题 {sorted(k[0] for k in new)}，回滚本组")
    base_counts = normalize_counts(base_report.get("counts"))
    trial_counts = normalize_counts(trial_report.get("counts"))
    for sev in ("error", "warning", "info"):
        if trial_counts[sev] > base_counts[sev]:
            reasons.append(
                f"{sev} 数量 {base_counts[sev]}->{trial_counts[sev]} 增加")
    base_dev, base_end = _netlist_signature(base_snap)
    trial_dev, trial_end = _netlist_signature(trial_snap)
    if design_intent_removed is None:
        if (base_dev, base_end) != (trial_dev, trial_end):
            reasons.append(
                "网表多重集变化（物理器件重数/引脚端点不变量被破坏；"
                "并联同值器件删一即改变功能）")
    else:
        removed = design_intent_removed
        pid = _physical_id(removed)
        fkey = _functional_key(removed)
        expect_dev = Counter({(pid, fkey): 1})
        expect_end = Counter(
            (net, pid, name, logic) if pid is not None
            else (net, None, fkey[0], name, logic)
            for name, logic, net in fkey[4] if net)
        if base_dev - trial_dev != expect_dev \
                or trial_dev - base_dev \
                or base_end - trial_end != expect_end \
                or trial_end - base_end:
            reasons.append(
                "设计意图删除的网表多重集变化不止目标器件一台"
                "（附带变化），回滚")
    for section in ("pcb_components", "bom"):
        if (base_snap.get(section) or []) != (trial_snap.get(section) or []):
            reasons.append(f"{section} 被意外修改")
    return reasons


def selective_repair(snapshot, cfg=None, approvals=None):
    """Apply approved deterministic patches on a copy, group by group.

    approvals: {group: {"objects": [stable UUID, ...],
                        "approved_by": str}} -- per-group authorization
    naming the exact objects. Without it nothing is auto-applied.
    Failed/blocked/unapproved/unknown groups are all reported in
    unresolved; other groups' successes are kept.
    Returns (new_snapshot, report). Input snapshot is never mutated.
    """
    cfg = cfg or merge_config()
    work = copy.deepcopy(snapshot)
    base = run_checks(work, cfg)
    groups = plan(base.get("findings") or [], approvals)
    report = {"applied": [], "unresolved": [], "groups": groups,
              "before": normalize_counts(base.get("counts")),
              "conflicts": cfg.get("conflicts", []),
              "unknown_hard": cfg.get("unknown_hard", [])}
    if not cfg.get("auto_write_allowed", True):
        report["unresolved"].append(
            "config conflict: auto-write blocked, nothing applied")
        report["unresolved"].extend(
            f"{g['group']}: {g['status']}" for g in groups)
        report["after"] = report["before"]
        report["score_after"] = base.get("score")
        return work, report

    resolved = set()   # groups fully handled (applied or verified clean)
    for g in groups:
        name = g["group"]
        blockers = [d for d in g["blocked_by"] if d not in resolved]
        if blockers:
            report["unresolved"].append(
                f"{name}: blocked by unresolved dependency {blockers}")
            continue
        if name == "duplicate-designator":
            if not g["approved"]:
                report["unresolved"].append(
                    "duplicate-designator: awaiting per-group approval "
                    "naming exact stable UUIDs; nothing deleted")
                continue
            applied_here, notes = _repair_duplicates(
                work, cfg, set(g["approved_objects"]),
                g.get("design_intent_patches") or [])
            work = applied_here[0]
            report["applied"].extend(applied_here[1])
            report["unresolved"].extend(notes)
            if not notes:
                resolved.add(name)
        elif name == "footprint-mismatch":
            # Proposal only: changing a footprint needs real DRC/pad
            # verification this snapshot cannot provide.
            report["unresolved"].append(
                "footprint-mismatch: patch proposed on copy only, "
                "pending real DRC verification - not applied")
        elif name.startswith("unknown:"):
            report["unresolved"].append(
                f"{name}: unknown rule, unhandled - manual review "
                f"({g['count']} finding(s))")
        else:
            report["unresolved"].append(
                f"{name}: {g['status']} ({g['count']} finding(s), "
                f"root cause: {g['root_cause']})")

    final = run_checks(work, cfg)
    report["after"] = normalize_counts(final.get("counts"))
    report["score_after"] = final.get("score")
    report["new_findings"] = sorted(
        k[0] for k in _finding_keys(final) - _finding_keys(base))
    return work, report


def _same_original(a, b):
    """Evidence that records a/b are duplicate EXPORT ROWS of one
    original object. Returns (True, why) or (False, reason).

    Distinct stable UUIDs alone prove distinct physical instances
    (parallel identical devices); identical value/nets/placement
    without provenance is UNKNOWN, never permission to delete."""
    if _functional_key(a) != _functional_key(b):
        return False, "functional attributes differ"
    pa, pb = _placement_key(a), _placement_key(b)
    if pa is not None and pb is not None and pa != pb:
        return False, (f"different schematic placement {pa} vs {pb} "
                       "= distinct physical instances (e.g. parallel "
                       "devices); manual relabel required")
    ida, idb = _stable_id(a), _stable_id(b)
    if ida is not None and ida == idb:
        return True, "same stable UUID repeated (duplicate export row)"
    prov_a, prov_b = _provenance_id(a), _provenance_id(b)
    if prov_a is not None and prov_a == prov_b:
        if pa is None or pb is None:
            return False, ("shared provenance id but placement evidence "
                           "missing: UNKNOWN, manual review")
        return True, (f"shared provenance id {prov_a} with identical "
                      "function and placement (duplicate export row)")
    return False, ("distinct stable UUIDs with no shared provenance: "
                   "distinct physical instances by default (identical "
                   "value/nets may be parallel devices); manual "
                   "relabel required, batch approval does not delete")


def _repair_duplicates(work, cfg, approved_objects,
                       design_intent_patches=()):
    """Remove only (a) authorized traceable duplicate export rows, or
    (b) real devices named by an explicit design-intent patch.

    Returns ((work, applied_notes), unresolved_notes). Each removal is
    verified independently; a rejected removal rolls back only itself.
    """
    applied, unresolved = [], []
    # Validate design-intent patches up front: exact UUID + action +
    # stated reason. A patch without a reason is not authorization.
    intent = {}
    for patch in design_intent_patches or []:
        if not isinstance(patch, dict):
            unresolved.append("design-intent patch is not an object; "
                              "ignored")
            continue
        obj = patch.get("object") or patch.get("uuid")
        reason = str(patch.get("reason") or
                     patch.get("design_intent") or "").strip()
        if patch.get("action") != "remove-device" or not obj or not reason:
            unresolved.append(
                f"design-intent patch {patch!r}: needs action="
                "'remove-device', exact object UUID and a stated "
                "reason; ignored")
            continue
        intent[str(obj)] = reason

    sch = work.get("schematic_components") or []
    by_designator = {}
    for idx, c in enumerate(sch):
        if isinstance(c, dict) and c.get("designator"):
            by_designator.setdefault(str(c["designator"]).strip(),
                                     []).append(idx)
    # removals: idx -> ("dedup", why) | ("design-intent", reason)
    removals = {}
    for designator, idxs in sorted(by_designator.items()):
        if len(idxs) < 2:
            continue
        entries = [sch[i] for i in idxs]
        if any(_missing_pin_id(c) for c in entries):
            unresolved.append(
                f"duplicate-designator {designator}: pin endpoint "
                "identity missing (no pad/pin id); automatic repair "
                "blocked, UNKNOWN - manual review")
            continue
        keys = [_functional_key(c) for c in entries]
        ids = [_stable_id(c) for c in entries]
        if len(set(keys)) > 1:
            # Different value/nets: distinct devices. Only an explicit
            # design-intent patch may remove one, as a design change.
            for pos, idx in enumerate(idxs):
                if ids[pos] is not None and ids[pos] in intent:
                    removals[idx] = ("design-intent", intent[ids[pos]])
            if not any(i in removals for i in idxs):
                unresolved.append(
                    f"duplicate-designator {designator}: entries differ "
                    "in value/footprint/lcsc/pin-nets = distinct real "
                    "devices; manual relabel required, never "
                    "blind-deleted")
            continue
        # Functionally identical entries. Approval naming a UUID is
        # NOT enough: the entry must be traceably the same original
        # object as a retained entry, else it is a distinct physical
        # instance (parallel device) -> manual relabel / UNKNOWN.
        retained = list(idxs)
        for pos, idx in enumerate(idxs):
            uid = ids[pos]
            if uid is not None and uid in intent:
                removals[idx] = ("design-intent", intent[uid])
                retained.remove(idx)
                continue
            if uid is None or uid not in approved_objects:
                continue
            twins = [j for j in retained if j != idx]
            verdicts = [_same_original(sch[idx], sch[j]) for j in twins]
            ok = [why for good, why in verdicts if good]
            if ok and len(retained) > 1:
                removals[idx] = ("dedup", ok[0])
                retained.remove(idx)
            elif ok:
                unresolved.append(
                    f"duplicate-designator {designator}: refusing to "
                    "remove the last retained instance")
            else:
                unresolved.append(
                    f"duplicate-designator {designator} UUID {uid}: "
                    + (verdicts[0][1] if verdicts else
                       "no retained twin; UNKNOWN"))
        # Anything approved/intended but not removable is reported
        # above; unapproved duplicates stay for manual handling.
        leftover = [i for i in idxs if i not in removals]
        if len(leftover) > 1 and not any(
                designator in u for u in unresolved):
            if all(ids[idxs.index(i)] is None for i in leftover):
                unresolved.append(
                    f"duplicate-designator {designator}: entries have "
                    "no stable UUID; cannot authorize exact-object "
                    "removal (identity UNKNOWN)")
            else:
                unresolved.append(
                    f"duplicate-designator {designator}: duplicate "
                    "records not authorized for removal; manual "
                    "relabel/review required")

    used_intent = {_stable_id(sch[i]) for i, (k, _) in removals.items()
                   if k == "design-intent"}
    for obj in sorted(set(intent) - used_intent):
        unresolved.append(
            f"design-intent patch for UUID {obj}: object is not in a "
            "duplicate-designator group (or not found); not applied, "
            "manual review")
    for idx in sorted(removals, reverse=True):
        kind, why = removals[idx]
        base_report = run_checks(work, cfg)
        trial = copy.deepcopy(work)
        removed = trial["schematic_components"].pop(idx)
        trial_report = run_checks(trial, cfg)
        reasons = _verify_trial(
            base_report, trial_report, work, trial,
            design_intent_removed=removed if kind == "design-intent"
            else None)
        if reasons:
            unresolved.append(
                f"duplicate-designator {removed.get('designator')} "
                f"UUID {_stable_id(removed)}: rollback - "
                + "; ".join(reasons))
        elif kind == "dedup":
            work = trial
            applied.append(
                f"duplicate-designator: removed duplicate export row "
                f"{removed.get('designator')} UUID "
                f"{_stable_id(removed)} ({why}; physical-instance "
                "multiset unchanged, no new findings)")
        else:
            work = trial
            applied.append(
                f"design-intent patch: removed real device "
                f"{removed.get('designator')} UUID "
                f"{_stable_id(removed)} -- DESIGN CHANGE, device "
                f"multiplicity/function changed (reason: {why}); "
                "not claimed function-unchanged")
    return (work, applied), unresolved
