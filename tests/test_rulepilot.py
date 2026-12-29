"""RulePilot tests incl. Dot 2026-12-27 counterexample regressions.

Synthetic snapshots only (plus shipped board fixtures when present);
no production project is touched.
"""
import copy
import json
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from rulepilot import (HARD_RULES, inspect_eprj3, merge_config,
                       netlist_signature, normalize_counts, plan,
                       run_checks, selective_repair)

ROOT = pathlib.Path(__file__).resolve().parents[2]


def comp(designator, value="4.7k", footprint="0603", lcsc="C1001",
         uuid=None, nets=("3V3", "SDA"), x=None, y=None, page=None,
         source_object_id=None):
    c = {"designator": designator, "value": value,
         "footprint": footprint, "lcsc": lcsc,
         "pins": [{"name": str(i + 1), "net": n}
                  for i, n in enumerate(nets)]}
    if uuid:
        c["uuid"] = uuid
    if x is not None:
        c["x"] = x
    if y is not None:
        c["y"] = y
    if page is not None:
        c["page"] = page
    if source_object_id:
        c["source_object_id"] = source_object_id
    return c


def snap(sch, pcb=None, bom=None, **extra):
    s = {"project": {"name": "synthetic"},
         "schematic_components": sch,
         "pcb_components": pcb if pcb is not None else
         [{"designator": c["designator"], "footprint": c["footprint"]}
          for c in sch],
         "bom": bom or [], "drc": {"schematic": [], "pcb": []}}
    s.update(extra)
    return s


class MergeDirection(unittest.TestCase):
    """Defect 1: per-type tightening, None-clear, hard-rule dropping."""

    def test_max_smaller_is_stricter(self):
        # Dot: decoupling_max 5->9 was allowed, 5->3 blocked (backwards)
        c = merge_config({"hard": {"decoupling_max_mm": 5}},
                         {"hard": {"decoupling_max_mm": 9}})
        self.assertFalse(c["auto_write_allowed"])
        self.assertEqual(c["hard"]["decoupling_max_mm"], 5)
        c = merge_config({"hard": {"decoupling_max_mm": 5}},
                         {"hard": {"decoupling_max_mm": 3}})
        self.assertTrue(c["auto_write_allowed"], c["conflicts"])
        self.assertEqual(c["hard"]["decoupling_max_mm"], 3)

    def test_min_larger_is_stricter(self):
        c = merge_config({"hard": {"min_clearance_mm": 0.2}},
                         {"hard": {"min_clearance_mm": 0.1}})
        self.assertFalse(c["auto_write_allowed"])
        self.assertEqual(c["hard"]["min_clearance_mm"], 0.2)
        c = merge_config({"hard": {"min_clearance_mm": 0.2}},
                         {"hard": {"min_clearance_mm": 0.3}})
        self.assertTrue(c["auto_write_allowed"], c["conflicts"])

    def test_none_cannot_clear_company_hard(self):
        # Dot: project None cleared company 0.2mm hard constraint
        c = merge_config({"hard": {"min_clearance_mm": 0.2}},
                         {"hard": {"min_clearance_mm": None}})
        self.assertFalse(c["auto_write_allowed"])
        self.assertEqual(c["hard"]["min_clearance_mm"], 0.2)

    def test_none_stays_unknown_when_never_set(self):
        c = merge_config(None, {"hard": {"min_clearance_mm": None}})
        self.assertTrue(c["auto_write_allowed"])
        self.assertIn("hard.min_clearance_mm", c["unknown_hard"])

    def test_rules_enabled_empty_cannot_drop_hard(self):
        # Dot: rules_enabled=[] dropped hard rules
        c = merge_config(None, {"rules_enabled": []})
        self.assertFalse(c["auto_write_allowed"])
        self.assertTrue(HARD_RULES <= set(c["rules_enabled"]))

    def test_soft_rule_may_be_disabled_hard_may_not(self):
        c = merge_config(None, {"rules_enabled":
                                sorted(HARD_RULES) + ["floating-net"]})
        self.assertTrue(c["auto_write_allowed"], c["conflicts"])
        self.assertNotIn("missing-lcsc", c["rules_enabled"])
        c = merge_config(None, {"rules_enabled":
                                sorted(HARD_RULES - {"drc-pcb"})})
        self.assertFalse(c["auto_write_allowed"])
        self.assertIn("drc-pcb", c["rules_enabled"])

    def test_set_subset_tightens_superset_and_incomparable_conflict(self):
        c = merge_config(None, {"hard": {"allowed_layers": ["top"]}})
        self.assertTrue(c["auto_write_allowed"], c["conflicts"])
        c = merge_config({"hard": {"allowed_layers": ["top"]}},
                         {"hard": {"allowed_layers": ["top", "bottom"]}})
        self.assertFalse(c["auto_write_allowed"])
        self.assertEqual(c["hard"]["allowed_layers"], ["top"])
        c = merge_config({"hard": {"allowed_layers": ["top"]}},
                         {"hard": {"allowed_layers": ["bottom"]}})
        self.assertFalse(c["auto_write_allowed"])  # incomparable

    def test_enum_rank_and_bool_direction(self):
        c = merge_config({"hard": {"inspection_level": "strict"}},
                         {"hard": {"inspection_level": "basic"}})
        self.assertFalse(c["auto_write_allowed"])
        c = merge_config({"hard": {"require_verified_lcsc": True}},
                         {"hard": {"require_verified_lcsc": False}})
        self.assertFalse(c["auto_write_allowed"])
        self.assertTrue(c["hard"]["require_verified_lcsc"])

    def test_unknown_and_invalid_hard_keys_rejected(self):
        for layer in ({"hard": {"made_up_mm": 1}},
                      {"hard": {"decoupling_max_mm": "far"}},
                      {"hard": {"decoupling_max_mm": True}},
                      {"hard": {"decoupling_max_mm": -1}},
                      {"hard": {"inspection_level": "paranoid"}},
                      {"rules_enabled": ["no-such-rule"]}):
            c = merge_config(None, layer)
            self.assertFalse(c["auto_write_allowed"], layer)

    def test_authorized_waiver_is_caller_side_only(self):
        layer = {"hard": {"decoupling_max_mm": 9},
                 "waivers": ["hard.decoupling_max_mm"]}
        c = merge_config(None, layer)  # self-asserted waiver: no effect
        self.assertFalse(c["auto_write_allowed"])
        c = merge_config(None, layer,
                         authorized_waivers={"hard.decoupling_max_mm"})
        self.assertTrue(c["auto_write_allowed"])
        self.assertEqual(c["hard"]["decoupling_max_mm"], 9)
        self.assertTrue(c["waived"])


class ConfigWiredIntoChecks(unittest.TestCase):
    """Defect 1b: config must reach the actual run, not just a dict."""

    def _decoupling_snap(self):
        sch = [comp("U1", "IC", "QFN", "C1", nets=("3V3", "GND")),
               comp("C1", "100nF", "0603", "C2", nets=("3V3", "GND"))]
        pcb = [{"designator": "U1", "footprint": "QFN", "x": 0, "y": 0},
               {"designator": "C1", "footprint": "0603", "x": 4, "y": 0}]
        return snap(sch, pcb)

    def test_decoupling_threshold_from_config(self):
        s = self._decoupling_snap()  # cap 4mm away
        loose = run_checks(s, merge_config())
        self.assertNotIn("decoupling-too-far",
                         [f["rule"] for f in loose["findings"]])
        strict = run_checks(s, merge_config(
            None, {"hard": {"decoupling_max_mm": 3}}))
        self.assertIn("decoupling-too-far",
                      [f["rule"] for f in strict["findings"]])

    def test_allowed_layers_enforced(self):
        s = snap([comp("R1")],
                 [{"designator": "R1", "footprint": "0603",
                   "layer": "bottom"}])
        rep = run_checks(s, merge_config(
            None, {"hard": {"allowed_layers": ["top"]}}))
        self.assertIn("layer-not-allowed",
                      [f["rule"] for f in rep["findings"]])

    def test_soft_rule_filtering_and_hard_always_reported(self):
        s = snap([comp("R1", lcsc=""), comp("R1", lcsc="")])
        cfg = merge_config(None, {"rules_enabled": sorted(HARD_RULES)})
        rules = [f["rule"] for f in run_checks(s, cfg)["findings"]]
        self.assertIn("duplicate-designator", rules)      # hard kept
        self.assertNotIn("missing-lcsc", rules)           # soft off

    def test_require_verified_lcsc_escalates(self):
        s = snap([comp("R1", lcsc="待核实")])
        rep = run_checks(s, merge_config(
            None, {"hard": {"require_verified_lcsc": True}}))
        f = [x for x in rep["findings"]
             if x["rule"] == "invalid-lcsc-format"]
        self.assertTrue(f and f[0]["severity"] == "error")

    def test_counts_always_have_all_severities(self):
        # Defect 3: counts without "error" key raised KeyError
        self.assertEqual(normalize_counts({}),
                         {"error": 0, "warning": 0, "info": 0})
        self.assertEqual(normalize_counts({"warning": 2})["error"], 0)
        rep = run_checks(snap([comp("R1")]), merge_config())
        self.assertEqual(set(rep["counts"]), {"error", "warning", "info"})


def dup_snap():
    """Traceable duplicate EXPORT ROWS of one original R3 object:
    distinct record UUIDs, shared provenance, identical placement.
    SDA/3V3 have other real endpoints."""
    return snap(
        [comp("U1", "IC", "QFN", "C9", uuid="u0", nets=("3V3", "SDA")),
         comp("R3", uuid="u1", x=0, y=0, page="P1",
              source_object_id="obj-r3"),
         comp("R3", uuid="u2", x=0, y=0, page="P1",
              source_object_id="obj-r3")],
        pcb=[{"designator": "U1", "footprint": "QFN"},
             {"designator": "R3", "footprint": "0603"}])


def parallel_snap():
    """Dot counterexample: two REAL parallel 4.7k R3, same nets,
    same page, different coordinates x=0 / x=20, distinct UUIDs."""
    return snap(
        [comp("U1", "IC", "QFN", "C9", uuid="u0", nets=("3V3", "SDA")),
         comp("R3", uuid="u1", x=0, y=0, page="P1"),
         comp("R3", uuid="u2", x=20, y=0, page="P1")],
        pcb=[{"designator": "U1", "footprint": "QFN"},
             {"designator": "R3", "footprint": "0603"}])


class SelectiveRepairSafety(unittest.TestCase):
    """Defect 2: no blind designator deletion."""

    def test_distinct_devices_same_designator_never_deleted(self):
        # Dot counterexample: R3 4.7k->SDA and R3 10k->SCL
        s = snap([comp("R3", "4.7k", uuid="u1", nets=("3V3", "SDA")),
                  comp("R3", "10k", lcsc="C1002", uuid="u2",
                       nets=("3V3", "SCL"))],
                 pcb=[{"designator": "R3", "footprint": "0603"}])
        out, rep = selective_repair(
            s, merge_config(),
            {"duplicate-designator": {"objects": ["u2"],
                                      "approved_by": "pan"}})
        self.assertEqual(len(out["schematic_components"]), 2)
        self.assertEqual(rep["applied"], [])
        self.assertTrue(any("distinct real devices" in u
                            for u in rep["unresolved"]))

    def test_exact_duplicate_with_uuid_and_approval_removed(self):
        s = dup_snap()
        out, rep = selective_repair(
            s, merge_config(),
            {"duplicate-designator": {"objects": ["u2"],
                                      "approved_by": "pan"}})
        self.assertEqual(len(out["schematic_components"]), 2)
        self.assertIn("u1", [c.get("uuid") for c in out["schematic_components"]])
        self.assertNotIn("u2", [c.get("uuid") for c in out["schematic_components"]])
        self.assertTrue(rep["applied"])
        self.assertEqual(rep["after"]["error"], 0)
        self.assertEqual(rep["new_findings"], [])

    def test_no_approval_no_deletion(self):
        s = dup_snap()
        out, rep = selective_repair(s, merge_config())
        self.assertEqual(len(out["schematic_components"]), 3)
        self.assertTrue(any("awaiting per-group approval" in u
                            for u in rep["unresolved"]))

    def test_approval_must_name_exact_object(self):
        s = dup_snap()
        out, rep = selective_repair(
            s, merge_config(),
            {"duplicate-designator": {"objects": ["someone-else"]}})
        self.assertEqual(len(out["schematic_components"]), 3)
        self.assertEqual(rep["applied"], [])

    def test_identical_without_uuid_not_deleted(self):
        # v5-style: identical records, no stable identity -> manual
        s = snap([comp("R3"), comp("R3")],
                 pcb=[{"designator": "R3", "footprint": "0603"}])
        out, rep = selective_repair(
            s, merge_config(),
            {"duplicate-designator": {"objects": ["u2"]}})
        self.assertEqual(len(out["schematic_components"]), 2)
        self.assertTrue(any("no stable UUID" in u
                            for u in rep["unresolved"]))

    def test_input_snapshot_not_mutated(self):
        s = dup_snap()
        before = copy.deepcopy(s)
        selective_repair(s, merge_config(),
                         {"duplicate-designator": {"objects": ["u2"]}})
        self.assertEqual(s, before)

    def test_repair_to_zero_errors_no_keyerror(self):
        # Defect 3 exact shape: fixed snapshot + one duplicate item
        s = dup_snap()
        out, rep = selective_repair(
            s, merge_config(),
            {"duplicate-designator": {"objects": ["u2"]}})
        self.assertEqual(rep["before"]["error"], 1)
        self.assertEqual(rep["after"]["error"], 0)


class ParallelMultiplicity(unittest.TestCase):
    """Dot 2026-12-27: identical parallel resistors are two physical
    instances; set signature lost multiplicity and batch approval
    deleted a real device claiming function unchanged."""

    def test_parallel_identical_batch_approval_never_deletes(self):
        s = parallel_snap()
        out, rep = selective_repair(
            s, merge_config(),
            {"duplicate-designator": {"objects": ["u2"],
                                      "approved_by": "pan"}})
        self.assertEqual(len(out["schematic_components"]), 3)
        self.assertEqual(rep["applied"], [])
        self.assertTrue(any("distinct physical instances" in u
                            or "manual relabel" in u
                            for u in rep["unresolved"]), rep["unresolved"])
        self.assertEqual(rep["after"]["error"], 1)  # not fake-fixed

    def test_same_placement_distinct_uuid_no_provenance_unknown(self):
        s = snap([comp("U1", "IC", "QFN", "C9", uuid="u0",
                       nets=("3V3", "SDA")),
                  comp("R3", uuid="u1", x=0, y=0, page="P1"),
                  comp("R3", uuid="u2", x=0, y=0, page="P1")],
                 pcb=[{"designator": "U1", "footprint": "QFN"},
                      {"designator": "R3", "footprint": "0603"}])
        out, rep = selective_repair(
            s, merge_config(),
            {"duplicate-designator": {"objects": ["u2"]}})
        self.assertEqual(len(out["schematic_components"]), 3)
        self.assertEqual(rep["applied"], [])

    def test_shared_provenance_different_placement_not_deleted(self):
        s = parallel_snap()
        for c in s["schematic_components"][1:]:
            c["source_object_id"] = "obj-r3"  # but x=0 vs x=20
        out, rep = selective_repair(
            s, merge_config(),
            {"duplicate-designator": {"objects": ["u2"]}})
        self.assertEqual(len(out["schematic_components"]), 3)
        self.assertEqual(rep["applied"], [])

    def test_shared_provenance_missing_placement_unknown(self):
        s = snap([comp("U1", "IC", "QFN", "C9", uuid="u0",
                       nets=("3V3", "SDA")),
                  comp("R3", uuid="u1", source_object_id="obj-r3"),
                  comp("R3", uuid="u2", source_object_id="obj-r3")],
                 pcb=[{"designator": "U1", "footprint": "QFN"},
                      {"designator": "R3", "footprint": "0603"}])
        out, rep = selective_repair(
            s, merge_config(),
            {"duplicate-designator": {"objects": ["u2"]}})
        self.assertEqual(len(out["schematic_components"]), 3)
        self.assertTrue(any("UNKNOWN" in u for u in rep["unresolved"]))

    def test_same_uuid_repeated_row_deduped(self):
        s = snap([comp("U1", "IC", "QFN", "C9", uuid="u0",
                       nets=("3V3", "SDA")),
                  comp("R3", uuid="u1", x=0, y=0, page="P1"),
                  comp("R3", uuid="u1", x=0, y=0, page="P1")],
                 pcb=[{"designator": "U1", "footprint": "QFN"},
                      {"designator": "R3", "footprint": "0603"}])
        out, rep = selective_repair(
            s, merge_config(),
            {"duplicate-designator": {"objects": ["u1"]}})
        self.assertEqual(len(out["schematic_components"]), 2)
        self.assertTrue(rep["applied"])

    def test_multiset_signature_preserves_multiplicity(self):
        single = snap([comp("R3", uuid="u1", x=0, y=0, page="P1")])
        parallel = snap([comp("R3", uuid="u1", x=0, y=0, page="P1"),
                         comp("R3", uuid="u2", x=20, y=0, page="P1")])
        export_dup = snap([
            comp("R3", uuid="u1", x=0, y=0, page="P1",
                 source_object_id="obj-r3"),
            comp("R3", uuid="u2", x=0, y=0, page="P1",
                 source_object_id="obj-r3")])
        self.assertNotEqual(netlist_signature(single),
                            netlist_signature(parallel))
        dev, end = netlist_signature(parallel)
        self.assertEqual(sum(dev.values()), 2)
        self.assertEqual(sum(end.values()), 4)  # 2 devices x 2 pins
        one_row = snap([comp("R3", uuid="u1", x=0, y=0, page="P1",
                             source_object_id="obj-r3")])
        self.assertEqual(netlist_signature(one_row),
                         netlist_signature(export_dup))

    def test_design_intent_patch_removes_as_design_change(self):
        s = parallel_snap()
        out, rep = selective_repair(
            s, merge_config(),
            {"duplicate-designator": {
                "objects": [],
                "design_intent_patches": [{
                    "object": "u2", "action": "remove-device",
                    "reason": "parallel pull-up not needed; keep one",
                    "approved_by": "pan"}]}})
        self.assertEqual(len(out["schematic_components"]), 2)
        self.assertTrue(any("DESIGN CHANGE" in a
                            and "not claimed function-unchanged" in a
                            for a in rep["applied"]), rep["applied"])

    def test_design_intent_patch_without_reason_ignored(self):
        s = parallel_snap()
        out, rep = selective_repair(
            s, merge_config(),
            {"duplicate-designator": {
                "objects": ["u2"],
                "design_intent_patches": [{
                    "object": "u2", "action": "remove-device"}]}})
        self.assertEqual(len(out["schematic_components"]), 3)
        self.assertEqual(rep["applied"], [])


class PlanDependenciesApprovalUnknown(unittest.TestCase):
    """Defect 4: dependencies, approval, unknown/unhandled reporting."""

    def test_plan_groups_root_cause_deps_and_approval(self):
        findings = [{"rule": "duplicate-designator"},
                    {"rule": "footprint-mismatch"},
                    {"rule": "sch-not-in-pcb"}]
        groups = plan(findings)
        by = {g["group"]: g for g in groups}
        self.assertEqual(by["duplicate-designator"]["status"],
                         "awaiting-approval")
        self.assertIn("duplicate-designator",
                      by["footprint-mismatch"]["blocked_by"])
        self.assertEqual(by["footprint-mismatch"]["status"],
                         "blocked-dependency")
        order = [g["group"] for g in groups]
        self.assertLess(order.index("duplicate-designator"),
                        order.index("footprint-mismatch"))
        self.assertLess(order.index("footprint-mismatch"),
                        order.index("sch-pcb-sync"))

    def test_plan_unknown_rule_reported_not_dropped(self):
        groups = plan([{"rule": "some-future-rule"}])
        self.assertEqual(groups[0]["status"], "unknown-unhandled")

    def test_repair_reports_unknown_and_unhandled(self):
        s = snap([comp("R1")])
        s["drc"] = {"schematic": [], "pcb": [
            {"severity": "error", "message": "clearance"}]}
        out, rep = selective_repair(s, merge_config())
        self.assertTrue(any(u.startswith("drc:") for u in rep["unresolved"]))

    def test_config_conflict_blocks_all_repair(self):
        s = dup_snap()
        cfg = merge_config(None, {"hard": {"decoupling_max_mm": 99}})
        out, rep = selective_repair(
            s, cfg, {"duplicate-designator": {"objects": ["u2"]}})
        self.assertEqual(len(out["schematic_components"]), 3)
        self.assertEqual(rep["applied"], [])


    def test_new_finding_rolls_back_even_if_errors_drop(self):
        # Duplicate is the only other endpoint of its nets: deleting it
        # would create floating nets. Error count would drop, but any
        # NEW finding rolls the group back (defect 4).
        s = snap([comp("R3", uuid="u1", x=0, y=0, page="P1",
                       source_object_id="obj-r3"),
                  comp("R3", uuid="u2", x=0, y=0, page="P1",
                       source_object_id="obj-r3")],
                 pcb=[{"designator": "R3", "footprint": "0603"}])
        out, rep = selective_repair(
            s, merge_config(),
            {"duplicate-designator": {"objects": ["u2"]}})
        self.assertEqual(len(out["schematic_components"]), 2)
        self.assertEqual(rep["applied"], [])
        self.assertTrue(any("rollback" in u for u in rep["unresolved"]))


class ShippedFixtures(unittest.TestCase):
    def test_eprj3_unknown(self):
        path = ROOT / "board/easyeda-project/BoardLint-DemoBoard.eprj3"
        if not path.exists():
            self.skipTest("fixture not shipped")
        r = inspect_eprj3(path)
        self.assertEqual(r["pcb_count"], 0)
        self.assertIn("UNKNOWN", r["status"])

    def test_v5_faulty_no_blind_delete_without_uuid(self):
        path = ROOT / "board/v5-correct/snapshot-v5-faulty.json"
        if not path.exists():
            self.skipTest("fixture not shipped")
        snap_v5 = json.loads(path.read_text(encoding="utf-8"))
        out, rep = selective_repair(
            snap_v5, merge_config(),
            {"duplicate-designator": {"objects": ["anything"],
                                      "approved_by": "pan"}})
        # Identical R3 records carry no UUID: reported, not deleted.
        self.assertEqual(len(out["schematic_components"]),
                         len(snap_v5["schematic_components"]))
        self.assertEqual(rep["applied"], [])
        self.assertEqual(rep["before"]["error"], 4)
        self.assertTrue(rep["unresolved"])


if __name__ == "__main__":
    unittest.main()


class PinEndpointIdentity(unittest.TestCase):
    def snap(self, pins_a, pins_b):
        a = comp("R3", uuid="u1", x=0, y=0, page=1,
                 source_object_id="orig1")
        b = comp("R3", uuid="u2", x=0, y=0, page=1,
                 source_object_id="orig1")
        a["pins"], b["pins"] = pins_a, pins_b
        return snap([comp("U1", "IC", "QFN", "C9", uuid="u0"), a, b],
                    pcb=[{"designator": "U1", "footprint": "QFN"},
                         {"designator": "R3", "footprint": "0603"}])

    def test_pad_identity_not_schematic_name(self):
        # same pad+net, different schematic names -> same endpoint
        snap = self.snap(
            [{"pad": "1", "name": "A", "net": "3V3"},
             {"pad": "2", "name": "B", "net": "SDA"}],
            [{"pad": "1", "name": "X", "net": "3V3"},
             {"pad": "2", "name": "Y", "net": "SDA"}])
        _, rep = selective_repair(
            snap, approvals={"duplicate-designator":
                             {"objects": ["u2"]}})
        self.assertTrue(any("duplicate export row" in a
                            for a in rep["applied"]), rep)
        # different pad, same name+net -> distinct endpoints, no dedup
        snap2 = self.snap(
            [{"pad": "1", "name": "A", "net": "3V3"}],
            [{"pad": "2", "name": "A", "net": "3V3"}])
        out, rep2 = selective_repair(
            snap2, approvals={"duplicate-designator":
                              {"objects": ["u2"]}})
        self.assertEqual(len(out["schematic_components"]), 3)
        self.assertFalse(rep2["applied"])

    def test_missing_pin_id_blocks_auto_repair(self):
        snap = self.snap([{"net": "3V3"}], [{"net": "3V3"}])
        out, rep = selective_repair(
            snap, approvals={"duplicate-designator":
                             {"objects": ["u2"]}})
        self.assertEqual(len(out["schematic_components"]), 3)
        self.assertTrue(any("pin endpoint identity missing" in u
                            for u in rep["unresolved"]), rep)

class EmptyPinsBlockTest(unittest.TestCase):
    def test_empty_pins_block_dedup(self):
        from rulepilot import _missing_pin_id
        self.assertTrue(_missing_pin_id({"designator": "R1", "pins": []}))
        self.assertTrue(_missing_pin_id({"designator": "R1"}))
        self.assertFalse(_missing_pin_id(
            {"designator": "MH1", "pins": [],
             "no_electrical_pins": True,
             "no_electrical_pins_evidence": "mounting-hole datasheet"}))
        self.assertTrue(_missing_pin_id(
            {"pins": [{"logic_pin_number": "13", "net": "GND"}]}))
