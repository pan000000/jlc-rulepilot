"""Synthetic .epcb2 fixtures only -- no real source board is bundled."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from realboard import (check_components, inject_duplicate_designators,
                       parse_epcb2)


def rec(rtype, rid, body, ticket=1):
    head = {"type": rtype, "ticket": ticket}
    if rid is not None:
        head["id"] = rid
    head = json.dumps(head)
    if body is None:
        return f"{head}|||"  # empty inner payload = tombstone
    return f"{head}||{json.dumps(body)}|"


def dochead(doc_type="PCB", client=None, uuid=None, ticket=1):
    body = {"docType": doc_type}
    if client is not None:
        body["client"] = client
    if uuid is not None:
        body["uuid"] = uuid
    return rec("DOCHEAD", None, body, ticket=ticket)


def fixture(empty_pad=False):
    lines = [
        rec("DOCHEAD", None, {"docType": "SYMBOL"}),
        rec("ATTR", "s1", {"key": "Designator", "parentId": "x",
                           "value": "ZZ9"}),  # library doc: ignored
        rec("DOCHEAD", None, {"docType": "PCB"}),
    ]
    for i in range(4):
        lines.append(rec("COMPONENT", f"e{i}", {
            "layerId": 1, "x": i, "y": 0, "angle": 0,
            "attrs": {"Unique ID": f"u{i}"}}))
        lines.append(rec("ATTR", f"e{i}-d", {
            "key": "Designator", "parentId": f"e{i}", "value": f"R{i+1}"}))
        lines.append(rec("PAD_NET", json.dumps(["PAD_NET", f"e{i}", "1", f"p{i}"]),
                         None if (empty_pad and i == 0)
                         else {"padNet": "GND"}))
    lines.append(rec("LINE", "l1", {"x": 0}))
    lines.append(rec("RULE", json.dumps(["RULE", "SAFE", "x"]), {}))
    return "\n".join(lines) + "\n"


class RealBoardTest(unittest.TestCase):
    def parse(self, text, format_version=None):
        with tempfile.NamedTemporaryFile(
                "w", suffix=".epcb2", delete=False) as fh:
            fh.write(text)
            path = fh.name
        return parse_epcb2(path, format_version=format_version)

    def test_pcb_doc_only_and_counts(self):
        r = self.parse(fixture())
        rep = r["report"]
        self.assertEqual(rep["components"], 4)
        self.assertEqual(rep["pad_net_nonempty"], 4)
        self.assertEqual(rep["line_segments"], 1)
        self.assertEqual(rep["rules"], 1)
        self.assertEqual(rep["completeness"], "static-parse-complete")
        self.assertEqual(check_components(r["components"]), [])

    def test_empty_body_is_tombstone_not_corruption(self):
        # Formal log semantics: empty inner payload deletes the atom.
        r = self.parse(fixture(empty_pad=True))
        rep = r["report"]
        self.assertEqual(rep["empty_body_by_type"], {"PAD_NET": 1})
        self.assertEqual(rep["tombstone_records"], 1)
        self.assertEqual(rep["pad_net_nonempty"], 3)
        self.assertEqual(r["components"][0]["pins"], [])
        self.assertEqual(rep["completeness"], "static-parse-complete")

    def test_fault_injection_detected_distinct_objects(self):
        r = self.parse(fixture())
        mutated, pairs = inject_duplicate_designators(r["components"], n=2)
        dups = [f for f in check_components(mutated)
                if f["rule"] == "duplicate-designator"]
        self.assertEqual(len(dups), 2)
        self.assertTrue(all(f["distinct_objects"] == 2 for f in dups))
        # originals untouched
        self.assertEqual(check_components(r["components"]), [])


if __name__ == "__main__":
    unittest.main()


class FailClosedTest(unittest.TestCase):
    parse = RealBoardTest.parse
    def assert_unknown(self, text, reason):
        rep = self.parse(text)["report"]
        self.assertEqual(rep["completeness"], "UNKNOWN", rep)
        self.assertIn(reason, rep["completeness_reasons"], rep)
        return rep

    def test_broken_line_after_dochead(self):  # Dot counterexample
        text = rec("DOCHEAD", None, {"docType": "PCB"}) + "\nBROKEN\n"
        rep = self.assert_unknown(text, "broken-line")
        self.assertEqual(rep["bad_lines"], 1)

    def test_non_dict_body_and_head(self):
        base = rec("DOCHEAD", None, {"docType": "PCB"}) + "\n"
        self.assert_unknown(base + '{"type":"LINE","id":"l1"}||[1,2]|\n',
                            "non-dict-body")
        self.assert_unknown(base + '[1,2]||{}|\n', "non-dict-head")
        self.assert_unknown(base + '{"type":"LINE","id":"l1"}||"x"|\n',
                            "non-dict-body")

    def test_duplicate_record_id_conflict_no_overwrite(self):
        text = fixture() + rec("COMPONENT", "e0", {
            "layerId": 2, "x": 99, "y": 99,
            "attrs": {"Unique ID": "uOTHER"}}) + "\n"
        r = self.parse(text)
        self.assertEqual(r["report"]["completeness"], "UNKNOWN")
        self.assertIn("same-ticket-same-client-conflict",
                      r["report"]["completeness_reasons"])
        e0 = [c for c in r["components"] if c["id"] == "e0"][0]
        self.assertEqual(e0["uuid"], "u0")  # first value kept
        self.assertEqual(e0["x"], 0)

    def test_duplicate_identical_same_ticket_dedupes(self):
        line = rec("LINE", "l1", {"x": 0})
        rep = self.parse(fixture() + line + "\n")["report"]
        self.assertEqual(rep["completeness"], "static-parse-complete")
        self.assertEqual(rep["deduped_identical_records"], 1)
        self.assertEqual(rep["line_segments"], 1)

    def test_missing_endpoints(self):
        base = fixture()
        self.assert_unknown(base + rec(
            "PAD_NET", json.dumps(["PAD_NET", "ghost", "1", "p9"]),
            {"padNet": "GND"}) + "\n", "pad-net-unknown-component")
        self.assert_unknown(base + rec(
            "PAD_NET", json.dumps(["PAD_NET", "e0", "", "p9"]),
            {"padNet": "GND"}) + "\n", "pad-net-missing-endpoint")
        self.assert_unknown(base + rec(
            "PAD_NET", json.dumps(["PAD_NET", "e0", "2", "p9"]),
            {"padNet": None}) + "\n", "pad-net-missing-endpoint")
        self.assert_unknown(base + rec(
            "ATTR", "zz", {"key": "Designator", "parentId": "ghost",
                           "value": "R99"}) + "\n", "attr-unknown-parent")

    def test_pin_endpoint_unified_with_uuid(self):
        r = self.parse(fixture())
        pin = r["components"][0]["pins"][0]
        self.assertEqual(pin["physical_pad_id"], "p0")
        self.assertEqual(pin["logic_pin_number"], "1")
        self.assertEqual(pin["pad"], "p0")
        self.assertEqual(pin["component_uuid"], "u0")
        self.assertEqual(pin["endpoint_id"], "u0:p0")
        # duplicate physical endpoint -> UNKNOWN
        self.assert_unknown(fixture() + rec(
            "PAD_NET", json.dumps(["PAD_NET", "e0", "1", "p0"]),
            {"padNet": "VCC"}) + "\n",
            "same-ticket-same-client-conflict")


class PadNetFourTupleTest(unittest.TestCase):
    parse = RealBoardTest.parse
    def test_same_logic_same_net_two_physical_pads_ok(self):
        # RA6E2 e33: logic 13 -> physical e56/e58 both GND; 14 -> e57/e59
        text = fixture()
        for logic, phys in [("13", "e56"), ("13", "e58"),
                            ("14", "e57"), ("14", "e59")]:
            text += rec("PAD_NET", json.dumps(
                ["PAD_NET", "e0", logic, phys]), {"padNet": "GND"}) + "\n"
        r = self.parse(text)
        self.assertEqual(r["report"]["completeness"],
                         "static-parse-complete", r["report"])
        self.assertEqual(r["report"]["multi_physical_pad_logic_groups"], 2)
        pins = [p for p in r["components"][0]["pins"]
                if p["logic_pin_number"] == "13"]
        self.assertEqual({p["physical_pad_id"] for p in pins},
                         {"e56", "e58"})  # multiset preserved
    def test_three_field_missing_physical_unknown(self):
        text = fixture() + rec("PAD_NET", json.dumps(
            ["PAD_NET", "e0", "9"]), {"padNet": "GND"}) + "\n"
        rep = self.parse(text)["report"]
        self.assertEqual(rep["completeness"], "UNKNOWN")
        self.assertIn("pad-net-missing-physical-pad-id",
                      rep["completeness_reasons"])
    def test_same_logic_different_net_conflict(self):
        text = fixture()
        for phys, net in [("pa", "GND"), ("pb", "VCC")]:
            text += rec("PAD_NET", json.dumps(
                ["PAD_NET", "e0", "13", phys]), {"padNet": net}) + "\n"
        rep = self.parse(text)["report"]
        self.assertEqual(rep["completeness"], "UNKNOWN")
        self.assertIn("logic-pin-net-conflict",
                      rep["completeness_reasons"])
    def test_same_physical_pad_duplicate_unknown(self):
        text = fixture() + rec("PAD_NET", json.dumps(
            ["PAD_NET", "e0", "2", "p0"]), {"padNet": "GND"}) + "\n"
        rep = self.parse(text)["report"]
        self.assertEqual(rep["completeness"], "UNKNOWN")
        self.assertIn("duplicate-pin-endpoint",
                      rep["completeness_reasons"])


class LogReductionTest(unittest.TestCase):
    """Formal log reduction: ticket/client/tombstone/DELETE_DOC/EOF."""
    parse = RealBoardTest.parse

    def assert_unknown(self, text, reason):
        rep = self.parse(text)["report"]
        self.assertEqual(rep["completeness"], "UNKNOWN", rep)
        self.assertIn(reason, rep["completeness_reasons"], rep)
        return rep

    def test_higher_ticket_update_wins_any_order(self):
        upd = rec("COMPONENT", "e0", {
            "layerId": 1, "x": 42, "y": 0,
            "attrs": {"Unique ID": "u0"}}, ticket=9)
        r = self.parse(fixture() + upd + "\n")
        self.assertEqual(r["report"]["completeness"],
                         "static-parse-complete", r["report"])
        self.assertEqual(r["report"]["superseded_records"], 1)
        self.assertEqual(
            [c for c in r["components"] if c["id"] == "e0"][0]["x"], 42)
        # Lower ticket appended later must not overwrite.
        stale = rec("COMPONENT", "e0", {
            "layerId": 1, "x": 7, "y": 0,
            "attrs": {"Unique ID": "u0"}}, ticket=3)
        r2 = self.parse(fixture() + upd + "\n" + stale + "\n")
        self.assertEqual(
            [c for c in r2["components"] if c["id"] == "e0"][0]["x"], 42)

    def test_tombstone_higher_ticket_deletes_atom(self):
        for tomb in (rec("LINE", "l1", None, ticket=9),
                     '{"type":"LINE","id":"l1","ticket":9}||""|'):
            r = self.parse(fixture() + tomb + "\n")
            self.assertEqual(r["report"]["line_segments"], 0)
            self.assertEqual(r["report"]["tombstone_records"], 1)
            self.assertEqual(r["report"]["completeness"],
                             "static-parse-complete", r["report"])

    def test_tombstone_lower_ticket_then_resurrect(self):
        text = fixture() + rec("LINE", "l1", None, ticket=0) + "\n"
        r = self.parse(text)  # live ticket=1 beats tombstone ticket=0
        self.assertEqual(r["report"]["line_segments"], 1)
        self.assertEqual(r["report"]["tombstone_records"], 0)
        text += rec("LINE", "l1", None, ticket=5) + "\n"
        text += rec("LINE", "l1", {"x": 1}, ticket=6) + "\n"
        r = self.parse(text)
        self.assertEqual(r["report"]["line_segments"], 1)
        self.assertEqual(r["report"]["completeness"],
                         "static-parse-complete", r["report"])

    def test_padnet_tombstone_keeps_other_physical_pad(self):
        text = fixture()
        text += rec("PAD_NET", json.dumps(["PAD_NET", "e0", "13", "e56"]),
                    {"padNet": "GND"}) + "\n"
        text += rec("PAD_NET", json.dumps(["PAD_NET", "e0", "13", "e58"]),
                    {"padNet": "GND"}) + "\n"
        text += rec("PAD_NET", json.dumps(["PAD_NET", "e0", "13", "e56"]),
                    None, ticket=9) + "\n"
        r = self.parse(text)
        pins = [p["physical_pad_id"] for p in r["components"][0]["pins"]]
        self.assertEqual(sorted(pins), ["e58", "p0"])  # multiset kept
        self.assertEqual(r["report"]["completeness"],
                         "static-parse-complete", r["report"])

    def test_same_ticket_larger_client_wins_v4(self):
        # Same document (uuid) in two blocks, different clients.
        text = dochead("PCB", client="bbbbbbbbbbbbbbbb",
                       uuid="doc1") + "\n"
        text += rec("COMPONENT", "e0", {
            "x": 1, "attrs": {"Unique ID": "u0"}}, ticket=5) + "\n"
        text += rec("ATTR", "a0", {"key": "Designator",
                    "parentId": "e0", "value": "R1"}, ticket=5) + "\n"
        text += dochead("PCB", client="aaaaaaaaaaaaaaaa",
                        uuid="doc1") + "\n"
        text += rec("COMPONENT", "e0", {
            "x": 2, "attrs": {"Unique ID": "u0"}}, ticket=5) + "\n"
        r = self.parse(text)
        # V4 (FORMATLOG 2026-09-22): larger client wins the tie.
        self.assertEqual(r["components"][0]["x"], 1)
        self.assertEqual(r["report"]["format_version"], "V4")
        self.assertEqual(r["report"]["pcb_documents"], 1)
        self.assertEqual(r["report"]["pcb_document_blocks"], 2)
        self.assertEqual(r["report"]["completeness"],
                         "static-parse-complete", r["report"])

    def test_same_ticket_missing_client_unknown(self):
        text = dochead("PCB", uuid="doc1") + "\n"
        text += rec("LINE", "l1", {"x": 1}, ticket=5) + "\n"
        text += dochead("PCB", client="aaaaaaaaaaaaaaaa",
                        uuid="doc1") + "\n"
        text += rec("LINE", "l1", {"x": 2}, ticket=5) + "\n"
        self.assert_unknown(text, "same-ticket-missing-client")

    def test_missing_ticket_unknown_not_assumed_order(self):
        text = fixture() + '{"type":"LINE","id":"l9"}||{"x":0}|\n'
        rep = self.assert_unknown(text, "record-missing-ticket")
        self.assertEqual(rep["ticket_missing_records"], 1)
        bad = fixture() + \
            '{"type":"LINE","id":"l9","ticket":"9"}||{"x":0}|\n'
        self.assert_unknown(bad, "record-bad-ticket")

    def test_delete_doc_pcb(self):
        text = fixture() + rec("DELETE_DOC", None,
                               {"isDelete": True}, ticket=9) + "\n"
        r = self.parse(text)
        self.assertEqual(r["report"]["components"], 0)
        self.assertEqual(r["report"]["deleted_documents"], 1)
        self.assert_unknown(text, "pcb-document-deleted")

    def test_delete_doc_library_doc_ignored(self):
        text = dochead("SYMBOL", uuid="sym1") + "\n"
        text += rec("DELETE_DOC", None, {"isDelete": True}) + "\n"
        text += fixture()
        rep = self.parse(text)["report"]
        self.assertEqual(rep["components"], 4)
        self.assertEqual(rep["completeness"], "static-parse-complete")

    def test_delete_doc_empty_payload_ambiguous_retained(self):
        text = fixture() + rec("DELETE_DOC", None, None, ticket=9) + "\n"
        r = self.parse(text)
        self.assertEqual(r["report"]["components"], 4)  # not deleted
        self.assert_unknown(text, "delete-doc-ambiguous")

    def test_records_after_delete_doc_unknown(self):
        text = fixture() + rec("DELETE_DOC", None,
                               {"isDelete": True}, ticket=9) + "\n"
        text += rec("LINE", "l2", {"x": 0}, ticket=10) + "\n"
        self.assert_unknown(text, "records-after-delete-doc")

    def test_tail_eof_without_terminator_allowed(self):
        text = fixture().rstrip("\n")
        assert text.endswith("|")
        r = self.parse(text[:-1])  # last line: complete JSON, no |
        self.assertEqual(r["report"]["tail_eof_without_terminator"], 1)
        self.assertEqual(r["report"]["completeness"],
                         "static-parse-complete", r["report"])

    def test_middle_line_without_terminator_unknown(self):
        lines = fixture().splitlines()
        lines[3] = lines[3][:-1]  # strip | mid-file
        rep = self.assert_unknown("\n".join(lines) + "\n", "broken-line")
        self.assertGreaterEqual(rep["bad_lines"], 1)

    def test_tail_incomplete_json_unknown(self):
        text = fixture() + '{"type":"LINE","id":"l9","ticket":9}||{"x":'
        self.assert_unknown(text, "broken-line")

    def test_multiple_pcb_documents_unknown(self):
        text = dochead("PCB", client="aaaaaaaaaaaaaaaa",
                       uuid="docA") + "\n"
        text += rec("LINE", "l1", {"x": 1}) + "\n"
        text += dochead("PCB", client="bbbbbbbbbbbbbbbb",
                        uuid="docB") + "\n"
        text += rec("LINE", "l1", {"x": 2}) + "\n"
        self.assert_unknown(text, "multiple-pcb-documents")


def dochead_no_ticket(doc_type="PCB", client=None, uuid=None):
    """V3-style DOCHEAD line: no outer ticket (no V4 evidence)."""
    body = {"docType": doc_type}
    if client is not None:
        body["client"] = client
    if uuid is not None:
        body["uuid"] = uuid
    return f'{json.dumps({"type": "DOCHEAD"})}||{json.dumps(body)}|'


class V4ReductionKeyTest(unittest.TestCase):
    """Dot counterexamples (V4 client 4.1.105) + version fail-closed."""
    parse = RealBoardTest.parse

    def test_counterexample1_larger_client_live_beats_tombstone(self):
        # Same id, ticket 2: client1 tombstone, client2 live LINE.
        # V4 larger client wins -> 1 live (was 0 + complete).
        text = dochead("PCB", client="client1", uuid="doc1") + "\n"
        text += rec("LINE", "x1", None, ticket=2) + "\n"
        text += dochead("PCB", client="client2", uuid="doc1") + "\n"
        text += rec("LINE", "x1", {"x": 1}, ticket=2) + "\n"
        r = self.parse(text, format_version="V4")
        self.assertEqual(r["report"]["live_records"], 1, r["report"])
        self.assertEqual(r["report"]["pcb_record_types"], {"LINE": 1})
        self.assertEqual(r["report"]["completeness"],
                         "static-parse-complete", r["report"])
        self.assertEqual(r["report"]["reduction_key"],
                         "(document, normalized id)")

    def test_counterexample2_same_id_type_change_supersedes(self):
        # Same id: LINE ticket 2, VIA ticket 3. V4 key excludes
        # type -> 1 live VIA (was 2 live + complete).
        text = dochead("PCB", client="client1", uuid="doc1") + "\n"
        text += rec("LINE", "x1", {"x": 1}, ticket=2) + "\n"
        text += rec("VIA", "x1", {"x": 1}, ticket=3) + "\n"
        r = self.parse(text, format_version="V4")
        self.assertEqual(r["report"]["live_records"], 1, r["report"])
        self.assertEqual(r["report"]["pcb_record_types"], {"VIA": 1})
        self.assertEqual(r["report"]["completeness"],
                         "static-parse-complete", r["report"])

    def test_counterexample3_negative_ticket_unknown(self):
        text = dochead("PCB", client="client1", uuid="doc1") + "\n"
        text += rec("LINE", "x1", {"x": 1}, ticket=-1) + "\n"
        r = self.parse(text, format_version="V4")
        self.assertEqual(r["report"]["completeness"], "UNKNOWN")
        self.assertIn("record-negative-ticket",
                      r["report"]["completeness_reasons"])
        self.assertEqual(r["report"]["live_records"], 0)

    def test_unknown_version_conflicts_fail_closed(self):
        # No version evidence + same-id type collision -> UNKNOWN,
        # both retained (nothing silently deleted).
        text = dochead_no_ticket("PCB", client="client1",
                                 uuid="doc1") + "\n"
        text += rec("LINE", "x1", {"x": 1}, ticket=2) + "\n"
        text += rec("VIA", "x1", {"x": 1}, ticket=3) + "\n"
        r = self.parse(text)
        self.assertEqual(r["report"]["format_version"], "UNKNOWN")
        self.assertEqual(r["report"]["completeness"], "UNKNOWN")
        self.assertIn("version-ambiguous-id-type-collision",
                      r["report"]["completeness_reasons"])
        self.assertEqual(r["report"]["live_records"], 2)
        # Same-ticket cross-client payload conflict, version unknown.
        text = dochead_no_ticket("PCB", client="client1",
                                 uuid="doc1") + "\n"
        text += rec("LINE", "x1", None, ticket=2) + "\n"
        text += dochead_no_ticket("PCB", client="client2",
                                  uuid="doc1") + "\n"
        text += rec("LINE", "x1", {"x": 1}, ticket=2) + "\n"
        r = self.parse(text)
        self.assertEqual(r["report"]["completeness"], "UNKNOWN")
        self.assertIn("version-ambiguous-client-tie",
                      r["report"]["completeness_reasons"])

    def test_unknown_version_no_conflict_still_complete(self):
        text = dochead_no_ticket("PCB", client="client1",
                                 uuid="doc1") + "\n"
        text += rec("LINE", "x1", {"x": 1}, ticket=2) + "\n"
        r = self.parse(text)
        self.assertEqual(r["report"]["format_version"], "UNKNOWN")
        self.assertEqual(r["report"]["coordinate_unit"],
                         "UNKNOWN-version-dependent")
        self.assertEqual(r["report"]["completeness"],
                         "static-parse-complete", r["report"])

    def test_v3_explicit_smaller_client_and_type_key(self):
        text = dochead_no_ticket("PCB", client="client2",
                                 uuid="doc1") + "\n"
        text += rec("LINE", "x1", {"x": 2}, ticket=2) + "\n"
        text += rec("VIA", "x1", {"x": 9}, ticket=3) + "\n"
        text += dochead_no_ticket("PCB", client="client1",
                                  uuid="doc1") + "\n"
        text += rec("LINE", "x1", {"x": 1}, ticket=2) + "\n"
        r = self.parse(text, format_version="V3")
        # V3: (type,id) key keeps LINE+VIA; smaller client wins LINE.
        self.assertEqual(r["report"]["live_records"], 2, r["report"])
        self.assertEqual(r["report"]["coordinate_unit"], "0.01inch")
        self.assertEqual(r["report"]["completeness"],
                         "static-parse-complete", r["report"])

    def test_meta_empty_record_unknown_retained(self):
        text = dochead("PCB", client="client1", uuid="doc1") + "\n"
        text += rec("META", "meta1", {"title": "Board"}, ticket=1) + "\n"
        text += rec("META", "meta1", None, ticket=9) + "\n"
        r = self.parse(text, format_version="V4")
        self.assertEqual(r["report"]["completeness"], "UNKNOWN")
        self.assertIn("meta-empty-record",
                      r["report"]["completeness_reasons"])
        self.assertEqual(r["report"]["meta_empty_records"], 1)
        self.assertEqual(r["report"]["pcb_record_types"], {"META": 1})

    def test_canvas_unit_and_coordinate_version(self):
        text = dochead("PCB", client="client1", uuid="doc1") + "\n"
        text += rec("CANVAS", "CANVAS",
                    {"unit": "mm", "yAxisDirection": "up"},
                    ticket=1) + "\n"
        r = self.parse(text)
        self.assertEqual(r["report"]["format_version"], "V4")
        self.assertEqual(r["report"]["coordinate_unit"], "mil")
        self.assertEqual(r["report"]["canvas_unit"], "mm")
        self.assertEqual(r["report"]["completeness"],
                         "static-parse-complete", r["report"])
        bad = text.replace('"mm"', '"MM"')
        r = self.parse(bad)
        self.assertEqual(r["report"]["completeness"], "UNKNOWN")
        self.assertIn("canvas-unit-invalid",
                      r["report"]["completeness_reasons"])
