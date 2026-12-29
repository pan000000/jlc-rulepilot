"""Real-board .epcb2 static parser for RulePilot private testing.

Log-document reduction (official EasyEDA format; FORMATLOG_en.md in
easyeda/easyeda-format-skill, 2026-09-22 V3->V4 entry, checked
2026-12-27): a file is an append-only log of documents, each
introduced by DOCHEAD with ``docType``/``client``/``uuid``. One
record per line, ``{head json}||{body json}|`` where head carries
``type``/``id``/``ticket``. Only records under docType == "PCB" are
board objects; library documents must not be counted as board
components.

Format version is explicit, never guessed. V4 (current client,
e.g. 4.1.105): reduction key is (document, normalized id) -- the
record ``type`` does NOT participate, so a later VIA with the same
id supersedes an earlier LINE; largest ``ticket`` wins; on a tie
the lexicographically LARGER DOCHEAD ``client`` wins; PCB
coordinates are mil (CANVAS ``unit`` mm/mil is display only, and
only lowercase is accepted). V3 (only when explicitly declared or
strongly evidenced, e.g. PROJECT_CONFIG / id-less CANVAS): key is
(document, type, normalized id), tie goes to the SMALLER client,
coordinates are a global 0.01 inch. Version evidence is collected
from the whole file before reducing (DOCHEAD ticket/updateTime/
version, EDIT_HEAD and other V4 docTypes, CANVAS id="CANVAS" =>
V4). If the version cannot be determined and the data contains a
conflict whose outcome depends on it (same id under different
types, or a same-ticket cross-client tie with different payloads),
completeness is UNKNOWN and nothing is silently deleted; with no
such conflict an undetermined version alone does not block a
complete static parse. Conflicting V3+V4 evidence, or explicit
version contradicting strong evidence, is UNKNOWN.

An empty inner payload (``||``, ``|||`` or ``||""|``) is a deletion
tombstone, not corruption: if it wins, the record is deleted; a
higher-ticket live record resurrects it. Exception: ``META`` must
never be emptied (official docs: consumers read dataObj.title
directly and abort replay) -- an empty META is UNKNOWN and does
not delete the prior META. ``DELETE_DOC`` with
``{"isDelete": true}`` deletes the whole document and is handled
separately; an empty/false DELETE_DOC payload is ambiguous and
fail-closed UNKNOWN for a PCB document (records retained).
Same ticket + same client + different body is an unresolvable
conflict -> UNKNOWN, first value kept, never silently overwritten.
Identical same-ticket/same-client duplicates dedupe. A negative
ticket is invalid -> UNKNOWN and the record is not applied.

Line termination: every line ends ``|`` except that the final
non-empty line may omit it at EOF when head and body are complete
JSON (official samples). A missing terminator anywhere else, a
broken/unparseable line, non-dict head/body (empty-string body is
the tombstone above), missing/bad ticket, missing record id, or a
missing key endpoint (PAD_NET to unknown component, missing
pad/net, ATTR to unknown parent, component without id/Unique ID)
makes completeness UNKNOWN with explicit reasons. Only a file
with none of these is "static-parse-complete" -- a statement about
static log reduction only, never schematic/DRC/write-back/
manufacturing verification.

PAD_NET record id is a 4-tuple ["PAD_NET", component_record_id,
logic_pin_number, physical_pad_id]: e.g. e33 pin "13" has two
physical pads e56/e58 both GND -- same logic number, same net,
different physical pads is NOT a conflict (multiset preserved).
Each pin keeps logic_pin_number + physical_pad_id; pad=physical id,
endpoint_id="<uuid>:<physical_pad_id>". A 3-field id (no physical
pad id, as in mixed X86 records) is UNKNOWN, never assumed (the
3- vs 4-field schema is version-dependent; do not guess a version
to reinterpret it). Same logic number on different nets is a
conflict UNKNOWN.

Source boards are tested privately in place; this module emits only
aggregate counts, never redistributes source files.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path


def _norm_id(rid):
    """Canonical key for a record id (JSON-array ids spacing-free)."""
    if isinstance(rid, str):
        try:
            parsed = json.loads(rid)
        except (ValueError, TypeError):
            return rid
        if isinstance(parsed, (list, dict)):
            return json.dumps(parsed, sort_keys=True,
                              separators=(",", ":"))
        return rid
    return json.dumps(rid, sort_keys=True, separators=(",", ":"))


_V4_DOC_TYPES = {"EDIT_HEAD", "CONFIG", "PANEL_LIB", "FONT",
                 "SIMULATION", "SIMULATION_SCH"}
_V3_DOC_TYPES = {"PROJECT_CONFIG"}


def parse_epcb2(path, format_version=None):
    """Parse one .epcb2 file -> aggregate report + component snapshot.

    ``format_version``: None (detect from file evidence; conflicts
    that depend on an undetermined version fail closed UNKNOWN),
    or explicitly "V4" / "V3". Old versions are never guessed from
    mere absence of V4 markers.

    Phases: (1) collect records + version evidence; (2) log
    reduction by ticket/client with tombstones and DELETE_DOC
    under the determined version's key/direction; (3) endpoint
    checks on live records only. ``completeness`` is
    "static-parse-complete" only when ``completeness_reasons`` is
    empty; otherwise "UNKNOWN" and reasons list every defect class.
    """
    if format_version not in (None, "V4", "V3"):
        raise ValueError(f"format_version must be None/'V4'/'V3', "
                         f"got {format_version!r}")
    reasons = Counter()
    bad_lines = 0; total = 0
    doc_counts = Counter()
    blocks = []            # per DOCHEAD block: dict(doc_key, docType, client)
    cur = None             # current block dict or None
    seen_dochead = False
    pcb_records = []       # collected PCB records, reduced later
    log_events_pcb = 0; superseded = 0; deduped = 0
    ticket_missing = 0; tail_eof_no_terminator = 0
    deleted_docs = set(); delete_doc_events = 0
    records_after_delete = 0
    meta_empty_records = 0
    evidence_v4 = set(); evidence_v3 = set()

    def unknown(reason):
        reasons[reason] += 1

    raw_lines = Path(path).read_text(
        encoding="utf-8", errors="replace").splitlines()
    last_idx = max((i for i, ln in enumerate(raw_lines) if ln.strip()),
                   default=-1)

    for idx, raw in enumerate(raw_lines):
        line = raw.strip()
        if not line:
            continue
        total += 1
        is_tail = idx == last_idx
        parts = line.split("||", 1)
        if len(parts) < 2:
            bad_lines += 1; unknown("broken-line"); continue
        head_raw, rest = parts
        if rest.endswith("|"):
            raw_body = rest[:-1]
        elif is_tail:
            raw_body = rest  # EOF: terminator may be omitted
            tail_eof_no_terminator += 1
        else:
            bad_lines += 1; unknown("broken-line"); continue
        try:
            head = json.loads(head_raw)
        except (ValueError, TypeError):
            bad_lines += 1; unknown("broken-line"); continue
        if not isinstance(head, dict):
            bad_lines += 1; unknown("non-dict-head"); continue
        rtype = head.get("type")
        if not isinstance(rtype, str) or not rtype:
            bad_lines += 1; unknown("missing-record-type"); continue
        # Body: empty / "" is the deletion tombstone; else JSON.
        if raw_body in ("", '""'):
            body, tombstone = None, True
        else:
            tombstone = False
            try:
                body = json.loads(raw_body)
            except (ValueError, TypeError):
                bad_lines += 1; unknown("broken-line"); continue
            if not isinstance(body, dict):
                bad_lines += 1; unknown("non-dict-body"); continue

        if rtype == "DOCHEAD":
            seen_dochead = True
            if tombstone or not isinstance(body, dict) \
                    or not body.get("docType"):
                cur = None; unknown("broken-dochead")
                doc_counts[None] += 1
                continue
            doc_type = body.get("docType")
            uuid = body.get("uuid")
            client = body.get("client")
            # Version evidence (FORMATLOG 2026-09-22): V4 DOCHEAD
            # carries a ticket and updateTime/version; EDIT_HEAD and
            # the renamed/new docTypes exist only in V4. V3 is only
            # evidenced positively (PROJECT_CONFIG), never by the
            # mere absence of V4 markers.
            if "ticket" in head:
                evidence_v4.add("dochead-ticket")
                t = head.get("ticket")
                if isinstance(t, int) and not isinstance(t, bool) \
                        and t < 0:
                    unknown("record-negative-ticket")
            if "updateTime" in body or "version" in body:
                evidence_v4.add("dochead-updateTime/version")
            if doc_type in _V4_DOC_TYPES:
                evidence_v4.add(f"doctype-{doc_type}")
            if doc_type in _V3_DOC_TYPES:
                evidence_v3.add(f"doctype-{doc_type}")
            doc_key = (doc_type, uuid) if uuid else \
                (doc_type, f"block{len(blocks)}")
            cur = {"doc_key": doc_key, "docType": doc_type,
                   "block": len(blocks),
                   "client": client if isinstance(client, str) else None,
                   "uuid": uuid}
            blocks.append(cur)
            doc_counts[doc_type] += 1
            continue
        if not seen_dochead or cur is None:
            unknown("record-before-dochead"
                    if not seen_dochead else "record-in-broken-document")
            continue
        if rtype == "DELETE_DOC":
            delete_doc_events += 1
            if not tombstone and isinstance(body, dict) \
                    and body.get("isDelete") is True:
                deleted_docs.add(cur["doc_key"])
            elif cur["docType"] == "PCB":
                # Empty/false payload reads as "not deleted" in the
                # official docs -- ambiguous, retain + UNKNOWN.
                unknown("delete-doc-ambiguous")
            continue
        if rtype == "META" and tombstone:
            # META must never be emptied (official docs): consumers
            # dereference dataObj.title and abort replay. Fail
            # closed; the empty record deletes nothing here.
            meta_empty_records += 1
            unknown("meta-empty-record")
            continue
        if cur["docType"] != "PCB":
            continue
        log_events_pcb += 1
        if cur["doc_key"] in deleted_docs:
            records_after_delete += 1
            unknown("records-after-delete-doc")
            continue
        rid = head.get("id")
        if rtype == "CANVAS":
            # V4 always writes id="CANVAS"; V3 omits the outer id
            # (singleton row) -- positive V3 evidence, id implied.
            if rid == "CANVAS":
                evidence_v4.add("canvas-id")
            elif rid is None:
                evidence_v3.add("canvas-no-id")
                rid = "CANVAS"
        if rid is None:
            unknown("component-missing-id" if rtype == "COMPONENT"
                    else "record-missing-id")
            continue
        ticket = head.get("ticket")
        if ticket is None:
            ticket_missing += 1; unknown("record-missing-ticket")
        elif isinstance(ticket, bool) or not isinstance(ticket, int):
            unknown("record-bad-ticket"); continue
        elif ticket < 0:
            unknown("record-negative-ticket"); continue
        pcb_records.append(
            {"doc_key": cur["doc_key"], "type": rtype, "id": rid,
             "ticket": ticket, "client": cur["client"],
             "block": cur["block"],
             "body": body, "tombstone": tombstone, "line": line})

    # --- Determine format version (explicit > evidence > unknown).
    if format_version is not None:
        version, version_source = format_version, "explicit"
        contra = evidence_v3 if version == "V4" else evidence_v4
        if contra:
            unknown("format-version-evidence-conflict")
    elif evidence_v4 and evidence_v3:
        version, version_source = "UNKNOWN", "conflicting-evidence"
        unknown("format-version-conflicting-evidence")
    elif evidence_v4:
        version, version_source = "V4", "detected"
    elif evidence_v3:
        version, version_source = "V3", "detected"
    else:
        version, version_source = "UNKNOWN", "undetermined"

    # --- Log reduction under the determined version.
    # V4 key (document, normalized id), larger client wins ties.
    # V3 key (document, type, normalized id), smaller client wins.
    # UNKNOWN: retain per (document, type, id) so nothing is
    # silently deleted, but any same-id/different-type collision or
    # same-ticket cross-client payload conflict -- whose outcome
    # depends on the version -- fails closed UNKNOWN.
    candidates = {}
    by_doc_id = {}
    for rec in pcb_records:
        nid = _norm_id(rec["id"])
        if version == "V4":
            key = (rec["doc_key"], nid)
        else:
            key = (rec["doc_key"], rec["type"], nid)
            if version == "UNKNOWN":
                prev = by_doc_id.setdefault((rec["doc_key"], nid),
                                            rec)
                if prev["type"] != rec["type"]:
                    unknown("version-ambiguous-id-type-collision")
        old = candidates.get(key)
        if old is None:
            candidates[key] = rec; continue
        ticket = rec["ticket"]
        if ticket is None or old["ticket"] is None:
            if rec["body"] == old["body"] and \
                    rec["tombstone"] == old["tombstone"] and \
                    rec["type"] == old["type"]:
                deduped += 1
            else:
                unknown("duplicate-record-id-missing-ticket")
            continue
        if ticket != old["ticket"]:
            superseded += 1
            if ticket > old["ticket"]:
                candidates[key] = rec
            continue
        # Same ticket.
        if rec["body"] == old["body"] and \
                rec["tombstone"] == old["tombstone"] and \
                rec["type"] == old["type"]:
            deduped += 1; continue
        if rec["block"] == old["block"]:
            # Same block = same document client by construction.
            unknown("same-ticket-same-client-conflict"); continue
        if rec["client"] is None or old["client"] is None:
            unknown("same-ticket-missing-client"); continue
        if rec["client"] == old["client"]:
            unknown("same-ticket-same-client-conflict"); continue
        if version == "UNKNOWN":
            # Larger-wins (V4) vs smaller-wins (V3) undecidable.
            unknown("version-ambiguous-client-tie"); continue
        superseded += 1
        if (version == "V4" and rec["client"] > old["client"]) or \
                (version == "V3" and rec["client"] < old["client"]):
            candidates[key] = rec

    # Live = winning non-tombstone records in non-deleted PCB docs.
    live = [r for r in candidates.values()
            if not r["tombstone"] and r["doc_key"] not in deleted_docs]
    tomb_winners = [r for r in candidates.values()
                    if r["tombstone"]
                    and r["doc_key"] not in deleted_docs]
    pcb_doc_keys = {b["doc_key"] for b in blocks
                    if b["docType"] == "PCB"}
    live_pcb_docs = pcb_doc_keys - deleted_docs
    if len(live_pcb_docs) > 1:
        unknown("multiple-pcb-documents")
    if pcb_doc_keys and not live_pcb_docs:
        unknown("pcb-document-deleted")
    if not pcb_doc_keys:
        unknown("no-pcb-document")

    pcb_types = Counter(r["type"] for r in live)
    empty_by_type = Counter(r["type"] for r in tomb_winners)

    # Coordinate-unit version: V4 PCB coordinates are mil (CANVAS
    # unit is display-only, lowercase mm/mil only -- an uppercase
    # unit makes the V4 decoder drop the whole CANVAS row); V3 is a
    # global 0.01 inch. Never convert on a guessed version.
    canvas = next((r for r in live if r["type"] == "CANVAS"), None)
    canvas_unit = canvas["body"].get("unit") if canvas else None
    y_axis = canvas["body"].get("yAxisDirection") if canvas else None
    if canvas is not None and canvas_unit is not None:
        if canvas_unit not in ("mm", "mil"):
            if version != "V3":
                unknown("canvas-unit-invalid")
        # valid lowercase display unit; coordinate unit is below
    if y_axis is not None and y_axis not in ("up", "down"):
        unknown("canvas-y-axis-direction-invalid")
    coordinate_unit = {"V4": "mil", "V3": "0.01inch"}.get(
        version, "UNKNOWN-version-dependent")
    components = {}; designators = {}; footprints = {}
    designator_records = 0; pad_nets = []; attr_parents = []

    for rec in live:
        rtype, rid, body = rec["type"], rec["id"], rec["body"]
        doc_key = rec["doc_key"]
        if rtype == "COMPONENT":
            attrs = body.get("attrs") if isinstance(
                body.get("attrs"), dict) else {}
            if not attrs.get("Unique ID"):
                unknown("component-missing-unique-id")
            components[(doc_key, rid)] = {
                "id": rid, "uuid": attrs.get("Unique ID"),
                "layer_id": body.get("layerId"),
                "x": body.get("x"), "y": body.get("y"),
                "angle": body.get("angle"),
                "designator": None, "footprint": None, "pins": []}
        elif rtype == "ATTR":
            key, parent = body.get("key"), body.get("parentId")
            if parent is None:
                unknown("attr-missing-parent"); continue
            attr_parents.append((doc_key, parent))
            store = designators if key == "Designator" else \
                footprints if key == "Footprint" else None
            if store is not None:
                if key == "Designator":
                    designator_records += 1
                k = (doc_key, parent)
                if k in store and store[k] != body.get("value"):
                    unknown("attr-value-conflict")
                else:
                    store.setdefault(k, body.get("value"))
        elif rtype == "PAD_NET":
            try:
                ident = json.loads(rid) if isinstance(rid, str) else rid
                comp_id, logic_pin = ident[1], ident[2]
                physical = ident[3] if len(ident) > 3 else None
            except (ValueError, TypeError, IndexError, KeyError):
                bad_lines += 1; unknown("pad-net-bad-endpoint-id")
                continue
            net = body.get("padNet")
            if logic_pin is None or str(logic_pin).strip() == "" \
                    or net is None:
                unknown("pad-net-missing-endpoint"); continue
            if physical is None or str(physical).strip() == "":
                unknown("pad-net-missing-physical-pad-id")
                physical = None
            pad_nets.append((doc_key, comp_id, str(logic_pin),
                             str(physical) if physical else None, net))

    for (doc_key, comp_id), comp in components.items():
        comp["designator"] = designators.get((doc_key, comp_id))
        comp["footprint"] = footprints.get((doc_key, comp_id))
        if not comp["designator"]:
            unknown("component-missing-designator")
    for doc_key, parent in attr_parents:
        if (doc_key, parent) not in components:
            unknown("attr-unknown-parent")
    pad_comp_keys = set()
    for doc_key, comp_id, logic_pin, physical, net in pad_nets:
        pad_comp_keys.add((doc_key, comp_id))
        comp = components.get((doc_key, comp_id))
        if comp is not None:
            uuid = comp.get("uuid")
            comp["pins"].append({
                "pad": physical, "physical_pad_id": physical,
                "logic_pin_number": logic_pin, "name": logic_pin,
                "net": net, "component_uuid": uuid,
                "endpoint_id": f"{uuid}:{physical}"
                               if uuid and physical else None})
        else:
            unknown("pad-net-unknown-component")
    # Duplicate PHYSICAL endpoint conflict; same logic number + same
    # net + different physical pads is fine (multiset preserved).
    ep = Counter((c.get("uuid"), p["physical_pad_id"])
                 for c in components.values() for p in c["pins"]
                 if c.get("uuid") and p.get("physical_pad_id"))
    if any(n > 1 for n in ep.values()):
        unknown("duplicate-pin-endpoint")
    logic_nets = {}
    for c in components.values():
        for p in c["pins"]:
            key = (c.get("uuid"), p["logic_pin_number"])
            if key in logic_nets and logic_nets[key] != p["net"]:
                unknown("logic-pin-net-conflict")
            logic_nets.setdefault(key, p["net"])

    comps = list(components.values())
    des_values = [c["designator"] for c in comps if c["designator"]]
    dup_des = {d: n for d, n in Counter(des_values).items() if n > 1}
    uuids = [c["uuid"] for c in comps if c["uuid"]]
    if len(uuids) != len(set(uuids)):
        unknown("duplicate-unique-id")
    report = {
        "file": Path(path).name, "records_total": total,
        "bad_lines": bad_lines, "documents": dict(doc_counts),
        "pcb_documents": len(pcb_doc_keys),
        "pcb_document_blocks": sum(
            1 for b in blocks if b["docType"] == "PCB"),
        "deleted_documents": len(deleted_docs),
        "delete_doc_events": delete_doc_events,
        "records_after_delete_doc": records_after_delete,
        "log_events_pcb": log_events_pcb,
        "live_records": len(live),
        "tombstone_records": len(tomb_winners),
        "superseded_records": superseded,
        "deduped_identical_records": deduped,
        "ticket_missing_records": ticket_missing,
        "tail_eof_without_terminator": tail_eof_no_terminator,
        "format_version": version,
        "format_version_source": version_source,
        "format_version_evidence": {
            "V4": sorted(evidence_v4), "V3": sorted(evidence_v3)},
        "reduction_key": "(document, normalized id)" if version == "V4"
                         else "(document, type, normalized id)",
        "client_tie_break": {
            "V4": "larger-client (FORMATLOG 2026-09-22)",
            "V3": "smaller-client (V3 spec)",
        }.get(version, "UNKNOWN-version-dependent"),
        "coordinate_unit": coordinate_unit,
        "canvas_unit": canvas_unit,
        "y_axis_direction": y_axis,
        "meta_empty_records": meta_empty_records,
        "pcb_record_types": dict(pcb_types.most_common()),
        "components": len(comps),
        "designator_records": designator_records,
        "components_with_designator": len(des_values),
        "duplicate_designators": dup_des,
        "unique_id_missing": sum(1 for c in comps if not c["uuid"]),
        "unique_id_duplicates": len(uuids) - len(set(uuids)),
        "pad_net_records": pcb_types.get("PAD_NET", 0),
        "pad_net_nonempty": len(pad_nets),
        "pad_net_empty_body": empty_by_type.get("PAD_NET", 0),
        "pad_net_unknown_component": len(
            pad_comp_keys - set(components)),
        "pad_net_missing_physical_id": sum(
            1 for _d, _c, _l, ph, _n in pad_nets if not ph),
        "multi_physical_pad_logic_groups": sum(
            1 for (u, _), n in Counter(
                (c.get("uuid"), p["logic_pin_number"])
                for c in components.values() for p in c["pins"]
                if p.get("physical_pad_id")).items() if n > 1),
        "components_without_pad_net": sum(
            1 for c in comps if not c["pins"]),
        "line_segments": pcb_types.get("LINE", 0),
        "rules": pcb_types.get("RULE", 0),
        "empty_body_pcb_total": sum(empty_by_type.values()),
        "empty_body_by_type": dict(empty_by_type.most_common()),
        "completeness_reasons": dict(reasons.most_common()),
        "completeness": "UNKNOWN" if reasons
                        else "static-parse-complete",
        "scope": "static log reduction only; not DRC/write-back/"
                 "manufacturing",
        "not_verified": ["schematic-consistency", "DRC", "write-back",
                         "manufacturing"],
    }
    return {"report": report, "components": comps}

def check_components(components):
    """Static checks on a parsed component list (aggregate findings).

    Duplicate designator among distinct stable objects is an error and
    must never be auto-deleted (see rulepilot selective_repair).
    """
    findings = []
    by_des = defaultdict(list)
    for c in components:
        if c.get("designator"):
            by_des[c["designator"]].append(c)
        else:
            findings.append({"rule": "missing-designator",
                             "severity": "warning", "id": c.get("id")})
        if not c.get("uuid"):
            findings.append({"rule": "missing-unique-id",
                             "severity": "warning", "id": c.get("id")})
        for pin in c.get("pins") or []:
            if not (pin.get("pad") or pin.get("name")):
                findings.append({"rule": "missing-pin-id",
                                 "severity": "error", "id": c.get("id"),
                                 "designator": c.get("designator")})
        if not c.get("pins"):
            findings.append({"rule": "component-without-pad-net",
                             "severity": "warning", "id": c.get("id"),
                             "designator": c.get("designator")})
    for des, group in sorted(by_des.items()):
        if len(group) > 1:
            findings.append({
                "rule": "duplicate-designator", "severity": "error",
                "designator": des, "count": len(group),
                "uuids": [c.get("uuid") for c in group],
                "distinct_objects": len({c.get("uuid") for c in group})})
    return findings


def inject_duplicate_designators(components, n=10):
    """Controlled fault injection on an in-memory copy: rename the
    first n components' designators onto the next n distinct objects.
    Returns (mutated_copy, injected_pairs). Originals untouched."""
    import copy
    mutated = copy.deepcopy(components)
    pairs = []
    targets = mutated[n:2 * n]
    for src, dst in zip(mutated[:n], targets):
        pairs.append((src.get("designator"), dst.get("designator")))
        dst["designator"] = src.get("designator")
    return mutated, pairs


if __name__ == "__main__":
    import sys
    fv = None
    args = []
    for arg in sys.argv[1:]:
        if arg.startswith("--format-version="):
            fv = arg.split("=", 1)[1] or None
        else:
            args.append(arg)
    for arg in args:
        result = parse_epcb2(arg, format_version=fv)
        findings = check_components(result["components"])
        result["report"]["findings"] = dict(
            Counter(f["rule"] for f in findings))
        mutated, _ = inject_duplicate_designators(result["components"])
        injected = [f for f in check_components(mutated)
                    if f["rule"] == "duplicate-designator"]
        result["report"]["fault_injection"] = {
            "injected": min(10, len(result["components"]) // 2),
            "duplicate_groups_detected": len(injected)}
        print(json.dumps(result["report"], ensure_ascii=False, indent=1))
