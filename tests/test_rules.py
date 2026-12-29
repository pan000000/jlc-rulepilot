import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from boardlint.rules import run_all  # noqa: E402

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
BOARD = Path(__file__).resolve().parents[1] / "board"


def load(name):
    return json.loads((EXAMPLES / name).read_text(encoding="utf-8"))


def rules_of(result):
    return {f["rule"] for f in result["findings"]}


class TestCases(unittest.TestCase):
    def test_case1_clean_scores_100(self):
        result = run_all(load("case1-clean-stm32.json"))
        self.assertEqual(result["score"], 100)
        self.assertEqual(result["findings"], [])

    def test_case2_seeded_faults_all_caught(self):
        result = run_all(load("case2-seeded-faults.json"))
        expected = {
            "duplicate-designator", "sch-not-in-pcb", "footprint-mismatch",
            "missing-lcsc", "missing-value", "floating-net", "drc-pcb",
        }
        self.assertTrue(expected <= rules_of(result), rules_of(result))
        self.assertLess(result["score"], 60)

    def test_case3_power_heuristic_and_drc(self):
        result = run_all(load("case3-power-and-drc.json"))
        self.assertIn("no-decoupling-on-power-net", rules_of(result))
        self.assertIn("pcb-not-in-sch", rules_of(result))  # LOGO1 二维码
        self.assertIn("drc-schematic", rules_of(result))
        # U1(3V3) 与 U2(5V) 两条电源网络都无电容 -> 两条去耦警告
        decoupling = [f for f in result["findings"]
                      if f["rule"] == "no-decoupling-on-power-net"]
        self.assertEqual(len(decoupling), 2)

    def test_deterministic(self):
        snap = load("case2-seeded-faults.json")
        self.assertEqual(run_all(snap), run_all(snap))


class TestCase4(unittest.TestCase):
    def test_case4_new_rules_exactly(self):
        result = run_all(load("case4-interface-and-dfm.json"))
        from collections import Counter
        counts = Counter(f["rule"] for f in result["findings"])
        self.assertEqual(counts, {
            "typec-cc-missing-pulldown": 2,
            "i2c-missing-pullup": 2,
            "power-cross-domain": 1,
            "regulator-output-mismatch": 1,
            "decoupling-too-far": 1,
            "bom-multiple-lcsc-same-value": 1,
            "bom-lcsc-conflict": 1,
            "extended-library-part": 1,
            "double-sided-smt": 1,
            "silkscreen-over-pad": 2,
            "silkscreen-text-too-small": 1,
        })  # 旧规则在 case4 上不应触发
        self.assertEqual(result["score"], 34)
        self.assertEqual(result["counts"],
                         {"error": 4, "warning": 8, "info": 2})


def comp(designator, value="", footprint="0603", lcsc="C1", pins=(), **extra):
    return {"designator": designator, "value": value, "footprint": footprint,
            "lcsc": lcsc, "pins": [{"name": n, "net": net} for n, net in pins],
            **extra}


def snap(sch, pcb=None, **extra):
    if pcb is None:
        pcb = [{"designator": c["designator"], "footprint": c["footprint"]}
               for c in sch]
    return {"project": {"name": "synthetic"}, "schematic_components": sch,
            "pcb_components": pcb,
            "bom": [{"designator": c["designator"], "lcsc": c.get("lcsc", ""),
                     "footprint": c["footprint"]} for c in sch],
            "drc": {"schematic": [], "pcb": []}, **extra}


def findings_of(snapshot, rule):
    return [f for f in run_all(snapshot)["findings"] if f["rule"] == rule]


def typec_board(cc1_value="5.1k", cc2_value="5k1", shared=False):
    cc2_net = "CC1" if shared else "CC2"
    sch = [comp("J1", "TYPE-C-16P", "TYPE-C-16P-SMD", "C10",
                [("VBUS", "5V"), ("GND", "GND"), ("CC1", "CC1"),
                 ("CC2", cc2_net)]),
           comp("R1", cc1_value, lcsc="C11", pins=[("1", "CC1"), ("2", "GND")])]
    if not shared:
        sch.append(comp("R2", cc2_value, lcsc="C11",
                        pins=[("1", "CC2"), ("2", "GND")]))
    return snap(sch)


class TestLcscFormat(unittest.TestCase):
    """invalid-lcsc-format: a non-empty LCSC field must match ^C\\d+$.

    Format only -- a match does not prove the number exists or fits.
    """

    def board_with_lcsc(self, lcsc):
        return snap([comp("R1", "10k", lcsc=lcsc,
                          pins=[("1", "3V3"), ("2", "GND")])])

    def test_valid_format_is_clean(self):
        for lcsc in ("C1", "C8734", " C123456 "):  # surrounding space trimmed
            with self.subTest(lcsc=lcsc):
                self.assertEqual(
                    findings_of(self.board_with_lcsc(lcsc),
                                "invalid-lcsc-format"), [])

    def test_placeholder_and_malformed_flagged_once(self):
        # snap() mirrors the value into the BOM: still one finding.
        for lcsc in ("待核实[10k/0603]", "待核实", "TBD", "c123", "C",
                     "C12A", "C 123", "123", "LCSC123", "C-123"):
            with self.subTest(lcsc=lcsc):
                found = findings_of(self.board_with_lcsc(lcsc),
                                    "invalid-lcsc-format")
                self.assertEqual([f["severity"] for f in found], ["warning"])
                self.assertEqual(found[0]["designator"], "R1")

    def test_empty_is_missing_only_not_invalid(self):
        board = self.board_with_lcsc("")
        self.assertEqual(findings_of(board, "invalid-lcsc-format"), [])
        self.assertEqual(len(findings_of(board, "missing-lcsc")), 1)

    def test_placeholder_in_either_source_flagged(self):
        board = self.board_with_lcsc("C123")  # schematic fine...
        board["bom"][0]["lcsc"] = "待核实[10k/0603]"  # ...BOM placeholder
        self.assertEqual(
            len(findings_of(board, "invalid-lcsc-format")), 1)
        board = self.board_with_lcsc("待核实[10k/0603]")
        board["bom"][0]["lcsc"] = "C123"  # BOM fine, schematic placeholder
        self.assertEqual(
            len(findings_of(board, "invalid-lcsc-format")), 1)

    def test_bom_only_row_placeholder_flagged(self):
        board = self.board_with_lcsc("C123")
        board["bom"].append({"designator": "R9", "lcsc": "待核实",
                             "footprint": "0603"})
        found = findings_of(board, "invalid-lcsc-format")
        self.assertEqual([f["designator"] for f in found], ["R9"])

    def test_duplicate_designator_distinct_placeholders_each_flagged(self):
        board = snap([comp("R3", "4.7k", lcsc="待核实[4.7k/0603]",
                           pins=[("1", "3V3"), ("2", "SDA")]),
                      comp("R3", "4.7k", footprint="0805",
                           lcsc="待核实[4.7k/0805]",
                           pins=[("1", "3V3"), ("2", "SDA")])])
        self.assertEqual(
            len(findings_of(board, "invalid-lcsc-format")), 2)

    def test_demo_board_placeholders_no_longer_score_100(self):
        # Rev1.0: 20/20 placeholders -> 20 warnings -> 100-60 = 40.
        # When real numbers are verified and filled in, update this test.
        rev1 = run_all(json.loads(
            (BOARD / "snapshot-rev1.json").read_text(encoding="utf-8")))
        self.assertEqual(
            len([f for f in rev1["findings"]
                 if f["rule"] == "invalid-lcsc-format"]), 20)
        self.assertEqual(rev1["counts"], {"warning": 20})
        self.assertEqual(rev1["score"], 40)
        # Rev0.1 faulty: 17 placeholder values (incl. duplicate R3's own)
        # on top of the seeded faults -> floored at 0.
        faulty = run_all(json.loads(
            (BOARD / "snapshot-rev01-faulty.json").read_text(encoding="utf-8")))
        self.assertEqual(
            len([f for f in faulty["findings"]
                 if f["rule"] == "invalid-lcsc-format"]), 17)
        self.assertEqual(faulty["counts"], {"error": 5, "warning": 27})
        self.assertEqual(faulty["score"], 0)


class TestTypecCc(unittest.TestCase):
    def test_correct_rd_each_cc_is_clean(self):
        result = run_all(typec_board())
        self.assertFalse([f for f in result["findings"]
                          if f["rule"].startswith("typec-")])

    def test_wrong_rd_value_flagged(self):
        found = findings_of(typec_board(cc1_value="10k"),
                            "typec-cc-pulldown-value")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["designator"], "R1")

    def test_shared_cc_flagged_once_not_missing(self):
        board = typec_board(shared=True)
        self.assertEqual(len(findings_of(board, "typec-cc-shared")), 1)
        self.assertEqual(findings_of(board, "typec-cc-missing-pulldown"), [])

    def test_typec_without_cc_pins_is_info_only(self):
        board = snap([comp("J1", "USB-C", "TYPE-C", "C10",
                           [("VBUS", "5V"), ("GND", "GND")])])
        found = findings_of(board, "typec-cc-not-in-snapshot")
        self.assertEqual([f["severity"] for f in found], ["info"])


class TestI2cPullups(unittest.TestCase):
    def board(self, pullup=None):
        sch = [comp("U1", "MCU", "LQFP-48", "C20",
                    [("VDD", "3V3"), ("GND", "GND"),
                     ("SDA", "I2C_SDA"), ("SCL", "I2C_SCL")]),
               comp("C1", "100nF", lcsc="C21",
                    pins=[("1", "3V3"), ("2", "GND")])]
        if pullup:
            sch += [comp("R1", pullup, lcsc="C22",
                         pins=[("1", "3V3"), ("2", "I2C_SDA")]),
                    comp("R2", pullup, lcsc="C22",
                         pins=[("1", "3V3"), ("2", "I2C_SCL")])]
        return snap(sch)

    def test_missing_pullups_flagged_both_lines(self):
        self.assertEqual(len(findings_of(self.board(), "i2c-missing-pullup")), 2)

    def test_4k7_pullups_clean(self):
        result = run_all(self.board("4.7k"))
        self.assertFalse([f for f in result["findings"]
                          if f["rule"].startswith("i2c-")])

    def test_weak_pullup_value_flagged(self):
        self.assertEqual(
            len(findings_of(self.board("100k"), "i2c-pullup-value")), 2)

    def test_parallel_pullups_use_equivalent(self):
        board = self.board("4.7k")
        board["schematic_components"].append(
            comp("R3", "4.7k", lcsc="C22", pins=[("1", "3V3"), ("2", "I2C_SDA")]))
        board["pcb_components"].append({"designator": "R3", "footprint": "0603"})
        # 4.7k // 4.7k = 2.35k, still in range -> no value finding on SDA
        self.assertEqual(findings_of(board, "i2c-pullup-value"), [])


class TestPowerShorts(unittest.TestCase):
    def test_zero_ohm_to_gnd_is_short(self):
        board = snap([comp("R1", "0R", pins=[("1", "5V"), ("2", "GND")])])
        self.assertEqual(len(findings_of(board, "power-rail-short")), 1)

    def test_divider_between_rails_is_not_a_short(self):
        board = snap([comp("R1", "10k", pins=[("1", "3V3"), ("2", "5V")])])
        self.assertEqual(findings_of(board, "power-cross-domain"), [])
        self.assertEqual(findings_of(board, "power-rail-short"), [])

    def test_zero_ohm_vcc_to_3v3_not_flagged_alias_may_be_same_rail(self):
        board = snap([comp("R1", "0R", pins=[("1", "VCC"), ("2", "3V3")])])
        self.assertEqual(findings_of(board, "power-cross-domain"), [])

    def test_power_and_ground_pin_mismatch(self):
        board = snap([comp("U1", "IC", "SOP-8", "C30",
                           [("VDD", "GND"), ("GND", "3V3")])])
        self.assertEqual(
            len(findings_of(board, "power-pin-net-mismatch")), 2)

    def test_regulator_match_clean_mismatch_flagged(self):
        ok = snap([comp("U1", "AMS1117-3.3", "SOT-223", "C31",
                        [("VIN", "5V"), ("VOUT", "3V3"), ("GND", "GND")])])
        self.assertEqual(findings_of(ok, "regulator-output-mismatch"), [])
        bad = snap([comp("U1", "AMS1117-3.3", "SOT-223", "C31",
                         [("VIN", "5V"), ("VOUT", "5V"), ("GND", "GND")])])
        self.assertEqual(
            len(findings_of(bad, "regulator-output-mismatch")), 1)

    def test_net_alias_merging_distinct_rails(self):
        board = snap([], net_aliases={"3V3": "5V"})
        self.assertEqual(len(findings_of(board, "power-cross-domain")), 1)
        board = snap([], net_aliases=[{"net": "3V3", "alias": "VCC"}])
        self.assertEqual(findings_of(board, "power-cross-domain"), [])


class TestDecouplingDistance(unittest.TestCase):
    def board(self, cap_xy=None, unit=None, **extra):
        sch = [comp("U1", "MCU", "LQFP-48", "C40",
                    [("VDD", "3V3"), ("GND", "GND")]),
               comp("C1", "100nF", lcsc="C41",
                    pins=[("1", "3V3"), ("2", "GND")])]
        pcb = [{"designator": "U1", "footprint": "LQFP-48", "x": 0, "y": 0},
               {"designator": "C1", "footprint": "0603"}]
        if cap_xy:
            pcb[1].update({"x": cap_xy[0], "y": cap_xy[1]})
        if unit:
            for row in pcb:
                row["unit"] = unit
        return snap(sch, pcb=pcb, **extra)

    def test_no_coordinates_no_finding_backward_compatible(self):
        self.assertEqual(findings_of(self.board(), "decoupling-too-far"), [])

    def test_near_cap_clean_far_cap_flagged_with_distance(self):
        self.assertEqual(
            findings_of(self.board((3, 0)), "decoupling-too-far"), [])
        found = findings_of(self.board((6, 8)), "decoupling-too-far")
        self.assertEqual(len(found), 1)
        self.assertIn("10.0mm", found[0]["message"])

    def test_mil_units_converted(self):
        # 100 mil = 2.54mm (clean); 400 mil = 10.16mm (flagged)
        self.assertEqual(findings_of(self.board((100, 0), unit="mil"),
                                     "decoupling-too-far"), [])
        self.assertEqual(len(findings_of(self.board((400, 0), unit="mil"),
                                         "decoupling-too-far")), 1)

    def test_threshold_configurable(self):
        board = self.board((10, 0), boardlint={"decoupling_max_mm": 15})
        self.assertEqual(findings_of(board, "decoupling-too-far"), [])

    def test_pad_distance_overrides_centre_for_large_module(self):
        # Module centre 10mm from cap centre, but power pad 1.2mm from
        # cap pad: pad distance is the real loop, must not flag.
        board = self.board((10, 0))
        board["pcb_components"][0]["pads"] = [
            {"x": 8.8, "y": 0, "net": "3V3"}]
        board["pcb_components"][1]["pads"] = [
            {"x": 10, "y": 0, "net": "3V3"}]
        self.assertEqual(findings_of(board, "decoupling-too-far"), [])
        # Same centres, cap pad moved away: flagged with pad distance.
        board["pcb_components"][1]["pads"] = [
            {"x": 17.3, "y": 0, "net": "3V3"}]
        found = findings_of(board, "decoupling-too-far")
        self.assertEqual(len(found), 1)
        self.assertIn("8.5mm", found[0]["message"])


class TestBomDuplicateParts(unittest.TestCase):
    def test_same_value_two_lcsc_normalises_units(self):
        board = snap([comp("C1", "100nF", lcsc="C50",
                           pins=[("1", "3V3"), ("2", "GND")]),
                      comp("C2", "0.1uF", lcsc="C51",
                           pins=[("1", "3V3"), ("2", "GND")])])
        self.assertEqual(
            len(findings_of(board, "bom-multiple-lcsc-same-value")), 1)

    def test_same_value_same_lcsc_clean(self):
        board = snap([comp("R1", "10k", lcsc="C52",
                           pins=[("1", "3V3"), ("2", "GND")]),
                      comp("R2", "10000", lcsc="C52",
                           pins=[("1", "3V3"), ("2", "GND")])])
        self.assertEqual(findings_of(board, "bom-multiple-lcsc-same-value"), [])
        self.assertEqual(findings_of(board, "bom-lcsc-conflict"), [])

    def test_one_lcsc_two_values_is_error(self):
        board = snap([comp("R1", "10k", lcsc="C53",
                           pins=[("1", "3V3"), ("2", "GND")]),
                      comp("R2", "4.7k", lcsc="C53",
                           pins=[("1", "3V3"), ("2", "GND")])])
        found = findings_of(board, "bom-lcsc-conflict")
        self.assertEqual([f["severity"] for f in found], ["error"])


class TestManufacturingHints(unittest.TestCase):
    def test_absent_fields_stay_silent(self):
        board = snap([comp("U1", "MCU", "LQFP-48", "C60",
                           [("VDD", "3V3"), ("GND", "GND")])])
        self.assertEqual(findings_of(board, "extended-library-part"), [])
        self.assertEqual(findings_of(board, "double-sided-smt"), [])

    def test_basic_library_and_single_side_clean(self):
        sch = [comp("U1", "MCU", "LQFP-48", "C60",
                    [("VDD", "3V3"), ("GND", "GND")], library_type="basic")]
        board = snap(sch, pcb=[{"designator": "U1", "footprint": "LQFP-48",
                                "layer": "top"}])
        self.assertEqual(findings_of(board, "extended-library-part"), [])
        self.assertEqual(findings_of(board, "double-sided-smt"), [])

    def test_extended_and_double_sided_aggregated_info(self):
        sch = [comp("U1", "MCU", "LQFP-48", "C60",
                    [("VDD", "3V3"), ("GND", "GND")], library_type="扩展库"),
               comp("U2", "SENSOR", "LGA-8", "C61",
                    [("VDD", "3V3"), ("GND", "GND")], is_extended=True)]
        board = snap(sch, pcb=[
            {"designator": "U1", "footprint": "LQFP-48", "layer": "顶层"},
            {"designator": "U2", "footprint": "LGA-8", "layer": "B.Cu"}])
        extended = findings_of(board, "extended-library-part")
        double = findings_of(board, "double-sided-smt")
        self.assertEqual([f["severity"] for f in extended], ["info"])
        self.assertIn("2 个器件", extended[0]["message"])
        self.assertEqual([f["severity"] for f in double], ["info"])


class TestSilkscreen(unittest.TestCase):
    def test_absent_fields_stay_silent(self):
        board = snap([comp("U1", "MCU", "LQFP-48", "C70",
                           [("VDD", "3V3"), ("GND", "GND")])])
        self.assertFalse([f for f in run_all(board)["findings"]
                          if f["rule"].startswith("silkscreen-")])

    def test_ok_silk_clean(self):
        board = snap([], silkscreen=[{"designator": "U1", "height_mm": 1.0,
                                      "stroke_width_mm": 0.2,
                                      "overlaps_pad": False}])
        self.assertFalse([f for f in run_all(board)["findings"]
                          if f["rule"].startswith("silkscreen-")])

    def test_small_text_and_thin_stroke(self):
        board = snap([], silkscreen=[{"designator": "U1", "height_mm": 0.5,
                                      "stroke_width_mm": 0.1}])
        self.assertEqual(
            len(findings_of(board, "silkscreen-text-too-small")), 1)
        self.assertEqual(
            len(findings_of(board, "silkscreen-stroke-too-thin")), 1)

    def test_bbox_pad_intersection_and_layer_filter(self):
        sch = [comp("U1", "MCU", "LQFP-48", "C70",
                    [("VDD", "3V3"), ("GND", "GND")])]
        pcb = [{"designator": "U1", "footprint": "LQFP-48", "layer": "top",
                "pads": [{"x": 0, "y": 0, "width": 1, "height": 1,
                          "layer": "top"}]}]
        same_side = snap(sch, pcb=pcb, silkscreen=[
            {"designator": "U1", "x": 0, "y": 0, "width": 2, "height": 0.6,
             "height_mm": 1.0, "layer": "top"}])
        self.assertEqual(
            len(findings_of(same_side, "silkscreen-over-pad")), 1)
        other_side = snap(sch, pcb=pcb, silkscreen=[
            {"designator": "U1", "x": 0, "y": 0, "width": 2, "height": 0.6,
             "height_mm": 1.0, "layer": "bottom"}])
        self.assertEqual(findings_of(other_side, "silkscreen-over-pad"), [])

    def test_per_component_silk_fields(self):
        sch = [comp("U1", "MCU", "LQFP-48", "C70",
                    [("VDD", "3V3"), ("GND", "GND")])]
        board = snap(sch, pcb=[{"designator": "U1", "footprint": "LQFP-48",
                                "silk_overlaps_pad": True,
                                "silk_height_mm": 0.6}])
        self.assertEqual(len(findings_of(board, "silkscreen-over-pad")), 1)
        self.assertEqual(
            len(findings_of(board, "silkscreen-text-too-small")), 1)


class TestRobustness(unittest.TestCase):
    def test_empty_and_malformed_snapshot_do_not_crash(self):
        self.assertIsNone(run_all({})["score"])  # 空快照 fail-closed, 禁止假满分
        weird = {"schematic_components": [
                     {"designator": "U1", "pins": None},
                     {"designator": "R1", "value": object().__class__.__name__,
                      "pins": [{"name": None, "net": None}, "junk"]}],
                 "pcb_components": [{"designator": "U1", "x": "abc", "y": None,
                                     "pads": "junk"}],
                 "bom": "junk", "silkscreen": [{"height_mm": "x"}],
                 "boardlint": {"decoupling_max_mm": "x"}}
        result = run_all(weird)  # must not raise
        self.assertIn("score", result)


class TestCliGate(unittest.TestCase):
    """投板门禁 fail-closed: 坏快照 exit 2, --fail-on info 可用。"""
    def _run(self, argv):
        import contextlib, io
        from boardlint.cli import main
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_missing_snapshot_exit2_not_traceback(self):
        code, _, err = self._run(["/nonexistent/snap.json", "--fail-on", "error"])
        self.assertEqual(code, 2)
        self.assertIn("cannot read snapshot", err)

    def test_invalid_json_and_non_object_exit2(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "bad.json"; bad.write_text("{oops", encoding="utf-8")
            self.assertEqual(self._run([str(bad)])[0], 2)
            lst = Path(td) / "list.json"; lst.write_text("[1,2]", encoding="utf-8")
            self.assertEqual(self._run([str(lst)])[0], 2)

    def test_fail_on_info_and_warning_gate_demo_board(self):
        # 演示板 Rev1.0: 20 个占位符编号 warning -> warning/info 门禁都须拦下
        snap = str(BOARD / "snapshot-rev1.json")
        self.assertEqual(self._run([snap, "--fail-on", "warning"])[0], 1)
        self.assertEqual(self._run([snap, "--fail-on", "info"])[0], 1)
        self.assertEqual(self._run([snap, "--fail-on", "error"])[0], 0)
        clean = str(EXAMPLES / "case1-clean-stm32.json")
        self.assertEqual(self._run([clean, "--fail-on", "info"])[0], 0)



class TestV03PinBridgeGapFixes(unittest.TestCase):
    def test_empty_snapshot_unscored_and_gate_fails(self):
        r=run_all({})
        self.assertIsNone(r["score"])
        self.assertEqual([f["rule"] for f in r["findings"]],["incomplete-snapshot"])
    def test_components_without_pins_unscored(self):
        r=run_all(snap([comp("U1","MCU","SOP-8","C1",[])]))
        self.assertIsNone(r["score"])
    def test_net_case_mismatch(self):
        board=snap([comp("U1","MCU","SOP-8","C1",[("SDA","SDA"),("GND","GND")]),
                    comp("U2","SENSOR","SOP-8","C2",[("SDA","sda"),("GND","GND")])])
        self.assertEqual(len(findings_of(board,"net-case-mismatch")),1)
    def test_pin_count_explicit_only(self):
        sch=[comp("U1","MCU","SOP-8","C1",[("A","N1"),("B","N2")])]
        bad=snap(sch,pcb=[{"designator":"U1","footprint":"SOP-8","pad_count":8}])
        self.assertEqual(len(findings_of(bad,"pin-count-mismatch")),1)
        partial=snap(sch,pcb=[{"designator":"U1","footprint":"SOP-8",
                               "pads":[{"x":0,"y":0,"width":1,"height":1}]}])
        self.assertEqual(findings_of(partial,"pin-count-mismatch"),[])
    def test_component_overlap_same_side_only(self):
        sch=[comp("U1","A","SOP-8","C1",[("A","N1")]),comp("U2","B","SOP-8","C2",[("A","N1")])]
        pcb=[{"designator":"U1","footprint":"SOP-8","x":0,"y":0,"width":5,"height":5,"layer":"top"},
             {"designator":"U2","footprint":"SOP-8","x":2,"y":0,"width":5,"height":5,"layer":"top"}]
        self.assertEqual(len(findings_of(snap(sch,pcb=pcb),"component-overlap")),1)
        pcb[1]["layer"]="bottom"
        self.assertEqual(findings_of(snap(sch,pcb=pcb),"component-overlap"),[])
    def test_diff_footprint_changed_lcsc_kept(self):
        from boardlint.diff import diff_snapshots
        old=snap([comp("U1","MCU","SOP-8","C123",[("PA0","LED")])])
        new=snap([comp("U1","MCU","QFN-32","C123",[("PA0","LED2")])])
        r=diff_snapshots(old,new)
        self.assertEqual([w["kind"] for w in r["warnings"]],["footprint-changed-lcsc-kept"])
        self.assertIn("pin-net-changed",{c["kind"] for c in r["changes"]})
    def test_html_report_escapes_and_unscored(self):
        from boardlint.report import to_html
        out=to_html(run_all({"project":{"name":"<script>x</script>"}}))
        self.assertIn("无法评分",out); self.assertNotIn("<script>x",out)
    def test_numeric_designator_normalised_not_crash(self):
        # Collector emitting 1 instead of "1" used to crash check_bom_readiness
        # (int subscript); it must be reported as a duplicate, not a traceback.
        board = {"schematic_components": [
            {"designator": 1, "pins": [{"name": "VDD", "net": "3V3"}]},
            {"designator": "1", "pins": [{"name": "VDD", "net": "3V3"}]}]}
        r = run_all(board)
        self.assertIn("duplicate-designator", [f["rule"] for f in r["findings"]])
        from boardlint.diff import diff_snapshots
        old = {"schematic_components": [{"designator": 1, "value": "10k"}]}
        new = {"schematic_components": [{"designator": "1", "value": "10k"}]}
        self.assertEqual(diff_snapshots(old, new)["changes"], [])
    def test_mcp_check_empty_unscored(self):
        from boardlint.mcp import handle
        resp=handle({"jsonrpc":"2.0","id":1,"method":"tools/call",
                     "params":{"name":"boardlint_check","arguments":{"snapshot":{}}}})
        self.assertIn('"score": null',resp["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
