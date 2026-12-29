"""Deterministic rule engine. No LLM, no network: same snapshot -> same report.

Snapshot schema v1 (produced by collector/snapshot.js via lceda-pro invoke,
or hand-written for offline tests):

{
  "project": {"name": str},
  "schematic_components": [
    {"designator": "U1", "value": "STM32F103C8T6", "footprint": "LQFP-48",
     "lcsc": "C8734", "pins": [{"name": "VDD", "net": "3V3"}]}
  ],
  "pcb_components": [{"designator": "U1", "footprint": "LQFP-48"}],
  "bom": [{"designator": "U1", "lcsc": "C8734", "footprint": "LQFP-48"}],
  "drc": {"schematic": [{"severity": "error", "message": "..."}],
          "pcb": [{"severity": "warning", "message": "..."}]}
}

Optional v1.1 fields (absent field -> rule stays silent, so v1 snapshots
keep byte-identical reports):

  pcb_components[]: "x"/"y" (or "position": {"x":..,"y":..}), "unit"
    ("mm" default | "mil" | "inch" | "cm"), "layer"/"side"
    ("top"/"bottom"/"顶层"/"底层"/"F.Cu"/"B.Cu"), "pads":
    [{"x":..,"y":..,"width":..,"height":..,"layer":..}],
    "silk_overlaps_pad": bool, "silk_height_mm": float
  any component / bom row: "library_type"/"library"/"lib_type"
    ("basic"/"基础库" | "extended"/"扩展库") or "is_extended": bool
  "silkscreen": [{"designator": "U1", "text": "U1", "height_mm": 1.0,
                  "stroke_width_mm": 0.15, "overlaps_pad": false,
                  "x":..,"y":..,"width":..,"height":..,"layer":"top"}]
  "net_aliases": {"3V3": "VCC"} or [{"net": "3V3", "alias": "VCC"}]
  "boardlint": {"decoupling_max_mm": 5.0, "silk_min_height_mm": 0.8}
"""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass

SEVERITY_DEDUCTION = {"error": 10, "warning": 3, "info": 1}
POWER_NET_HINTS = ("3V3", "5V", "VCC", "VDD", "VBAT", "1V8", "2V5")
PASSIVE_PREFIXES = ("R", "C", "L")
# LCSC part-number format only (C + digits). A match does NOT prove the
# number exists, is in stock, or matches the footprint; a non-match
# (e.g. a "待核实[...]" placeholder) proves it cannot be ordered as-is.
LCSC_FORMAT = re.compile(r"^C\d+$")

# --- v0.2 thresholds (deterministic, documented, overridable via snapshot) ---
TYPEC_RD_OHM = 5100.0          # USB-C sink Rd nominal
TYPEC_RD_TOLERANCE = 0.10      # accept 4.59k..5.61k
I2C_PULLUP_RANGE_OHM = (1000.0, 10000.0)
DECOUPLING_MAX_MM = 5.0        # IC centre -> nearest same-rail cap centre
SILK_MIN_HEIGHT_MM = 0.8       # common fab lower bound for legible silk text
SILK_MIN_STROKE_MM = 0.15


@dataclass
class Finding:
    rule: str
    severity: str  # error | warning | info
    designator: str
    message: str
    suggestion: str


def _components(snapshot: dict, key: str) -> list[dict]:
    value = snapshot.get(key) or []
    if not isinstance(value, list):
        return []
    out = []
    for c in value:
        if not isinstance(c, dict):
            continue
        c = dict(c)  # never mutate the caller's snapshot
        # A collector may emit a numeric designator (e.g. 1 instead of "1");
        # rules slice/compare it as text, so normalise once at the boundary
        # instead of crashing mid-report on a malformed-but-recoverable file.
        if c.get("designator") is not None:
            c["designator"] = str(c["designator"]).strip()
        out.append(c)
    return out


def check_duplicate_designators(sch: list[dict]) -> list[Finding]:
    counts = Counter(c.get("designator", "") for c in sch)
    return [
        Finding("duplicate-designator", "error", d,
                f"原理图位号 {d} 出现 {n} 次",
                "在原理图中重新标注位号（Annotate），再同步到 PCB。")
        for d, n in sorted(counts.items()) if d and n > 1
    ]


def check_sch_pcb_mismatch(sch: list[dict], pcb: list[dict]) -> list[Finding]:
    sch_ids = {c.get("designator") for c in sch if c.get("designator")}
    pcb_ids = {c.get("designator") for c in pcb if c.get("designator")}
    findings = [
        Finding("sch-not-in-pcb", "error", d,
                f"{d} 在原理图中存在，但 PCB 中缺失",
                "在 PCB 中执行导入变更（Import Changes）后重新检查。")
        for d in sorted(sch_ids - pcb_ids)
    ]
    findings += [
        Finding("pcb-not-in-sch", "warning", d,
                f"{d} 只在 PCB 中存在，原理图无对应器件",
                "确认是否为板上附加物（如二维码/安装孔）；否则回原理图补齐。")
        for d in sorted(pcb_ids - sch_ids)
    ]
    return findings


def check_footprint_mismatch(sch: list[dict], pcb: list[dict]) -> list[Finding]:
    pcb_fp = {c.get("designator"): c.get("footprint") for c in pcb}
    return [
        Finding("footprint-mismatch", "error", c["designator"],
                f"{c['designator']} 封装不一致：原理图 {c.get('footprint')} vs PCB {pcb_fp[c['designator']]}",
                "统一封装后重新导入变更，并核对焊盘与引脚映射。")
        for c in sch
        if c.get("designator") in pcb_fp and c.get("footprint")
        and pcb_fp[c["designator"]] and c["footprint"] != pcb_fp[c["designator"]]
    ]


def check_bom_readiness(sch: list[dict], bom: list[dict]) -> list[Finding]:
    bom_by_id = {row.get("designator"): row for row in bom}
    findings = []
    seen_invalid: set[tuple[str, str]] = set()

    def check_lcsc_format(designator: str, raw) -> None:
        """Flag a non-empty LCSC field that is not ^C\\d+$ (placeholder etc.).

        Checked for every distinct value a designator carries across the
        schematic and the BOM, so a placeholder hiding in either source
        cannot pass; the same value repeated in both counts once. Empty
        stays missing-lcsc only (no double penalty). Surrounding
        whitespace is trimmed; case is not (``c123`` is not ``C123``).
        """
        value = str(raw or "").strip()
        if not value or LCSC_FORMAT.fullmatch(value):
            return
        if (designator, value) in seen_invalid:
            return
        seen_invalid.add((designator, value))
        findings.append(Finding(
            "invalid-lcsc-format", "warning", designator,
            f"{designator} 立创编号 {value!r} 格式不合规（应为 C+数字，"
            "匹配 ^C\\d+$），疑似占位符/未核实编号，BOM 无法直接下单/SMT",
            "在立创商城逐个核实真实编号后回填原理图与 BOM；注意格式通过"
            "不等于编号存在/有库存/封装匹配，投板前仍须逐项人工核对。"))

    for c in sch:
        d = c.get("designator", "")
        if not d:
            continue
        lcsc = (bom_by_id.get(d) or {}).get("lcsc") or c.get("lcsc")
        if not str(lcsc or "").strip():
            findings.append(Finding(
                "missing-lcsc", "warning", d,
                f"{d} 缺少立创商城编号，BOM 无法直接下单/SMT",
                "在器件属性中绑定立创编号，或在报告中标记为自备料。"))
        check_lcsc_format(d, c.get("lcsc"))
        check_lcsc_format(d, (bom_by_id.get(d) or {}).get("lcsc"))
        if d[:1] in PASSIVE_PREFIXES and not c.get("value"):
            findings.append(Finding(
                "missing-value", "warning", d,
                f"{d} 缺少标称值（value）",
                "补齐阻值/容值/感值，避免 BOM 选型歧义。"))
    for row in bom:  # BOM-only rows: a placeholder there must not pass either
        d = row.get("designator", "")
        if d:
            check_lcsc_format(d, row.get("lcsc"))
    return findings


def check_floating_nets(sch: list[dict]) -> list[Finding]:
    net_pins: dict[str, list[str]] = defaultdict(list)
    for c in sch:
        for pin in _pins(c):
            net = str(pin.get("net") or "").strip()
            if net:
                net_pins[net].append(f"{c.get('designator')}.{pin.get('name')}")
    return [
        Finding("floating-net", "warning", pins[0].split(".")[0],
                f"网络 {net} 只连接了 1 个引脚（{pins[0]}），疑似悬空或漏连",
                "确认是否为测试点/预留；否则补齐连接或加 No-Connect 标记。")
        for net, pins in sorted(net_pins.items()) if len(pins) == 1
    ]


def check_power_decoupling(sch: list[dict]) -> list[Finding]:
    """Heuristic only: an IC power pin whose net has no capacitor at all.

    Deliberately conservative (net-level, no distance claim) so the report
    never overstates what a snapshot can prove.
    """
    cap_nets: set[str] = set()
    for c in sch:
        if str(c.get("designator", "")).startswith("C"):
            for pin in _pins(c):
                if pin.get("net"):
                    cap_nets.add(pin["net"])
    findings = []
    for c in sch:
        d = str(c.get("designator", ""))
        if not d.startswith("U"):
            continue
        for pin in _pins(c):
            net = str(pin.get("net") or "").upper()
            if any(hint in net for hint in POWER_NET_HINTS) and pin["net"] not in cap_nets:
                findings.append(Finding(
                    "no-decoupling-on-power-net", "warning", d,
                    f"{d} 电源引脚 {pin.get('name')} 所在网络 {pin['net']} 上没有任何电容",
                    "在该电源网络上添加去耦电容并就近放置（距离需在 PCB 中人工确认）。"))
                break  # one finding per IC is enough signal
    return findings


def check_drc(snapshot: dict) -> list[Finding]:
    findings = []
    drc = snapshot.get("drc") if isinstance(snapshot.get("drc"), dict) else {}
    for scope in ("schematic", "pcb"):
        items = drc.get(scope) if isinstance(drc.get(scope), list) else []
        for item in items:
            if not isinstance(item, dict):
                continue
            severity = item.get("severity", "warning")
            if severity not in SEVERITY_DEDUCTION:
                severity = "warning"
            findings.append(Finding(
                f"drc-{scope}", severity, "-",
                f"{scope} DRC: {item.get('message', '(无消息)')}",
                "在嘉立创EDA中定位该 DRC 项并修复后重跑体检。"))
    return findings


# ---------------------------------------------------------------------------
# v0.2 helpers: value / net parsing. All pure functions; unparseable input
# returns None and the calling rule either stays silent or says so plainly.
# ---------------------------------------------------------------------------

def _designator(comp: dict) -> str:
    return str(comp.get("designator") or "")


def _pins(comp: dict) -> list[dict]:
    pins = comp.get("pins")
    return [p for p in pins if isinstance(p, dict)] if isinstance(pins, list) else []


def _pin_nets(comp: dict) -> list[str]:
    return [str(p.get("net")).strip() for p in _pins(comp) if p.get("net")]


def parse_resistance(value) -> float | None:
    """'5.1k'/'5k1'/'4R7'/'100R'/'0R'/'10KΩ'/'10000' -> ohms, else None."""
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").strip().upper().replace("Ω", "").replace("OHM", "")
    text = text.replace(" ", "").replace(",", "")
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([KMR]?)(\d*)", text)
    if not m:
        return None
    whole, unit, frac = m.groups()
    unit = unit.strip()
    if frac and "." in whole:
        return None
    number = float(whole + ("." + frac if frac else ""))
    return number * {"": 1.0, "R": 1.0, "K": 1e3, "M": 1e6}[unit]


def parse_capacitance(value) -> float | None:
    """'100nF'/'0.1uF'/'10uF'/'104'(code) -> farads, else None."""
    text = str(value or "").strip().replace("µ", "u").replace("μ", "u")
    text = text.replace(" ", "")
    if re.fullmatch(r"\d{3}", text):  # ceramic code: 104 = 10 x 10^4 pF
        return int(text[:2]) * 10 ** int(text[2]) * 1e-12
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([pnuUmM]?)[fF]?", text)
    if not m or (not m.group(2) and not text.upper().endswith("F")):
        return None
    scale = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "U": 1e-6,
             "m": 1e-3, "M": 1e-3, "": 1.0}[m.group(2)]
    return float(m.group(1)) * scale


def parse_inductance(value) -> float | None:
    text = str(value or "").strip().replace("µ", "u").replace("μ", "u")
    text = text.replace(" ", "")
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([nuUmM]?)[hH]", text)
    if not m:
        return None
    scale = {"n": 1e-9, "u": 1e-6, "U": 1e-6, "m": 1e-3, "M": 1e-3, "": 1.0}
    return float(m.group(1)) * scale[m.group(2)]


def _is_gnd(net: str) -> bool:
    return bool(re.fullmatch(r"[ADP]?GND(_.*)?|GROUND|VSS(_.*)?",
                             str(net or "").strip().upper()))


def _net_voltage(net: str) -> float | None:
    """Voltage encoded in a net name: 3V3->3.3, 5V/5V_USB->5, VBUS->5."""
    upper = str(net or "").strip().upper()
    if upper.startswith("VBUS"):
        return 5.0
    m = re.search(r"(?<![\d.])(\d+)V(\d)(?!\d)", upper)
    if m:
        return int(m.group(1)) + int(m.group(2)) / 10
    m = re.search(r"(?<![\d.])(\d+(?:\.\d+)?)V(?![A-Z0-9])", upper)
    return float(m.group(1)) if m else None


def _is_power_net(net: str) -> bool:
    upper = str(net or "").strip().upper()
    if _is_gnd(upper):
        return False
    return _net_voltage(upper) is not None or any(
        hint in upper for hint in POWER_NET_HINTS + ("VBUS", "VIN"))


def _rail_identity(net: str):
    """Comparable rail id, or None when the name proves nothing.

    Only voltage-bearing names (and GND) get an identity: 'VCC' vs '3V3'
    may legitimately be the same rail under two names, so a 0R between
    them is not flagged; '5V' vs '3V3' (or vs GND) provably is a short.
    """
    if _is_gnd(net):
        return "GND"
    voltage = _net_voltage(net)
    return ("V", voltage) if voltage is not None else None


def _resistors_between(sch: list[dict], net_a: str, predicate) -> list[dict]:
    """Resistors with one pin on net_a and the other pin satisfying predicate."""
    found = []
    for c in sch:
        if not _designator(c).startswith("R"):
            continue
        nets = _pin_nets(c)
        if net_a in nets and any(predicate(n) for n in nets if n != net_a):
            found.append(c)
    return found


def _fmt_ohm(ohms: float) -> str:
    if ohms >= 1000:
        return f"{ohms / 1000:g}kΩ"
    return f"{ohms:g}Ω"


# ---------------------------------------------------------------------------
# v0.2 rules
# ---------------------------------------------------------------------------

def check_typec_cc_pulldown(sch: list[dict]) -> list[Finding]:
    """USB-C sink: CC1/CC2 each need their own 5.1k Rd to GND.

    Without Rd the source never sees a sink: no VBUS, board looks dead
    on a C-to-C cable (works on A-to-C, which is why this ships so often).
    """
    findings = []
    for c in sch:
        d = _designator(c)
        label = f"{c.get('value') or ''} {c.get('footprint') or ''}".upper()
        cc_pins = [p for p in _pins(c)
                   if str(p.get("name") or "").strip().upper() in ("CC1", "CC2", "CC")]
        is_typec = any(tag in label for tag in
                       ("TYPE-C", "TYPEC", "USB-C", "USBC")) or bool(cc_pins)
        if not is_typec:
            continue
        if not cc_pins:
            findings.append(Finding(
                "typec-cc-not-in-snapshot", "info", d,
                f"{d} 疑似 Type-C 连接器，但快照中没有 CC1/CC2 引脚，无法确认 CC 下拉",
                "确认 CC1/CC2 各有 5.1kΩ 下拉到 GND；采集器补齐引脚名后可自动判定。"))
            continue
        cc_nets = [str(p.get("net")).strip() for p in cc_pins if p.get("net")]
        if len(cc_nets) != len(set(cc_nets)):
            findings.append(Finding(
                "typec-cc-shared", "error", d,
                f"{d} 的 CC1/CC2 接在同一网络 {cc_nets[0]}，共用一路下拉",
                "CC1、CC2 必须各接一只独立的 5.1kΩ 下拉到 GND，否则方向识别/电流档位会出错。"))
        for net in sorted(set(cc_nets)):
            if _is_gnd(net):
                findings.append(Finding(
                    "typec-cc-missing-pulldown", "error", d,
                    f"{d} 的 CC 引脚直接接 GND，没有 5.1kΩ Rd 下拉",
                    "CC 经 5.1kΩ 电阻下拉到 GND（CC1/CC2 各一只）。"))
                continue
            pulldowns = _resistors_between(sch, net, _is_gnd)
            if not pulldowns:
                findings.append(Finding(
                    "typec-cc-missing-pulldown", "error", d,
                    f"{d} 的 CC 网络 {net} 没有下拉电阻到 GND（缺 5.1kΩ Rd）",
                    "在该 CC 网络与 GND 之间加 5.1kΩ 电阻；缺了它 C-to-C 线不供电。"))
                continue
            for r in pulldowns:
                ohms = parse_resistance(r.get("value"))
                if ohms is None:
                    findings.append(Finding(
                        "typec-cc-pulldown-value", "warning", _designator(r),
                        f"{_designator(r)} 是 {d} CC 网络 {net} 的下拉，但阻值 "
                        f"{r.get('value')!r} 无法解析，不能确认是否为 5.1kΩ",
                        "把阻值标称写成 5.1k 这类可解析形式并核对实物。"))
                elif abs(ohms - TYPEC_RD_OHM) > TYPEC_RD_OHM * TYPEC_RD_TOLERANCE:
                    findings.append(Finding(
                        "typec-cc-pulldown-value", "warning", _designator(r),
                        f"{_designator(r)} 作为 {d} CC 网络 {net} 的下拉是 "
                        f"{_fmt_ohm(ohms)}，不是 5.1kΩ Rd",
                        "换成 5.1kΩ；阻值决定源端识别的电流档位，10k 等常见误植会降档或不供电。"))
    return findings


def _i2c_role(net: str) -> str | None:
    for token in re.split(r"[^A-Z0-9]+", str(net or "").upper()):
        m = re.fullmatch(r"(SDA|SCL)\d*", token)
        if m:
            return m.group(1)
    return None


def check_i2c_pullups(sch: list[dict]) -> list[Finding]:
    """I2C is open-drain: SDA/SCL need a pull-up to a power rail.

    Warning, not error: the pull-up may live on a module or inside a
    chip, which a snapshot cannot prove either way.
    """
    nets = sorted({n for c in sch for n in _pin_nets(c) if _i2c_role(n)})
    findings = []
    roles = {_i2c_role(n) for n in nets}
    if nets and roles != {"SDA", "SCL"}:
        findings.append(Finding(
            "i2c-pair-incomplete", "info", "-",
            f"只发现 {'/'.join(sorted(roles))} 网络，未见配对的另一根 I2C 线",
            "确认命名是否一致（如 SDA/SCL 成对出现）；若是单线协议可忽略。"))
    for net in nets:
        pullups = _resistors_between(sch, net, _is_power_net)
        if not pullups:
            findings.append(Finding(
                "i2c-missing-pullup", "warning", "-",
                f"I2C 网络 {net} 未见上拉电阻到电源轨",
                "加 4.7kΩ 左右上拉到该总线电源（如 3V3）；若模块/芯片内部已上拉，"
                "在原理图上注明后可忽略本条。"))
            continue
        values = [parse_resistance(r.get("value")) for r in pullups]
        if all(v and v > 0 for v in values):
            equivalent = 1.0 / sum(1.0 / v for v in values)
            low, high = I2C_PULLUP_RANGE_OHM
            if not low <= equivalent <= high:
                findings.append(Finding(
                    "i2c-pullup-value", "warning",
                    _designator(pullups[0]),
                    f"I2C 网络 {net} 上拉等效阻值 {_fmt_ohm(equivalent)}，"
                    f"不在常用 {_fmt_ohm(low)}–{_fmt_ohm(high)} 范围",
                    "阻值过大上升沿太慢、过小灌电流超标；标准/快速模式常用 4.7kΩ，"
                    "高速或长走线可适当减小。"))
    return findings


_REGULATOR_PREFIXES = ("AMS1117", "LM1117", "NCP1117", "LD1117", "SPX1117",
                       "HT7333", "HT7350", "ME6211", "XC6206", "AP2112")


def check_power_shorts(sch: list[dict], snapshot: dict) -> list[Finding]:
    """Provable power faults only: 0R/alias between distinct rails,
    power pin tied to GND (or ground pin to a rail), regulator output
    voltage disagreeing with its net name."""
    findings = []

    def rail_fault(a: str, b: str, designator: str, how: str):
        id_a, id_b = _rail_identity(a), _rail_identity(b)
        if id_a is None or id_b is None or id_a == id_b:
            return
        if "GND" in (id_a, id_b):
            findings.append(Finding(
                "power-rail-short", "error", designator,
                f"{how}把电源网络 {a if id_b == 'GND' else b} 直接短接到 GND",
                "删除该短接；若是 0Ω 跳线选通，确认只装一处且选通的是目标电源。"))
        else:
            findings.append(Finding(
                "power-cross-domain", "error", designator,
                f"{how}把两个不同电压的电源网络 {a} 与 {b} 直接连通",
                "不同电压轨之间只能经稳压器/电平转换连接；若是 0Ω 选通跳线，"
                "确认只装一处。"))

    for c in sch:
        d = _designator(c)
        if d.startswith("R") and parse_resistance(c.get("value")) == 0:
            nets = _pin_nets(c)
            if len(nets) >= 2:
                rail_fault(nets[0], nets[1], d, f"0Ω 电阻 {d} ")
        # pin-name vs net-name contradiction
        for pin in _pins(c):
            name = str(pin.get("name") or "").strip().upper()
            net = str(pin.get("net") or "").strip()
            if not name or not net:
                continue
            if re.fullmatch(r"[ADP]?GND|GROUND|VSS", name) and _is_power_net(net):
                findings.append(Finding(
                    "power-pin-net-mismatch", "error", d,
                    f"{d} 的地引脚 {name} 接在电源网络 {net} 上",
                    "核对符号引脚映射与网络名，地脚应接 GND。"))
            elif re.fullmatch(r"V(DD|CC|BAT|BUS|IN|OUT)(_.*)?", name) and _is_gnd(net):
                findings.append(Finding(
                    "power-pin-net-mismatch", "error", d,
                    f"{d} 的电源引脚 {name} 接在 GND 上",
                    "核对符号引脚映射与网络名，电源脚不应接 GND（除非器件手册明确要求）。"))
        # regulator fixed-output voltage vs output net name
        value = str(c.get("value") or "").strip().upper()
        if value.startswith(_REGULATOR_PREFIXES):
            m = re.search(r"[-_](\d)[._](\d)V?$|[-_](\d)V(\d)$|[-_](\d+(?:\.\d+)?)V$",
                          value)
            expected = None
            if m:
                groups = [g for g in m.groups() if g is not None]
                expected = (float(groups[0]) if len(groups) == 1
                            else int(groups[0]) + int(groups[1]) / 10)
            if expected is not None:
                for pin in _pins(c):
                    if str(pin.get("name") or "").strip().upper() in ("VOUT", "OUT", "VO"):
                        actual = _net_voltage(str(pin.get("net") or ""))
                        if actual is not None and abs(actual - expected) > 0.15:
                            findings.append(Finding(
                                "regulator-output-mismatch", "warning", d,
                                f"{d}（{c.get('value')}）标称输出 {expected:g}V，"
                                f"但输出引脚接在 {pin.get('net')} 网络上",
                                "核对稳压器型号后缀与输出网络名，二者必有一处写错。"))

    aliases = snapshot.get("net_aliases")
    pairs: list[tuple[str, str]] = []
    if isinstance(aliases, dict):
        pairs = [(str(k), str(v)) for k, v in aliases.items()]
    elif isinstance(aliases, list):
        pairs = [(str(a.get("net")), str(a.get("alias")))
                 for a in aliases if isinstance(a, dict) and a.get("net") and a.get("alias")]
    for a, b in sorted(pairs):
        rail_fault(a, b, "-", f"网络别名 {a}={b} ")
    return findings


_UNIT_TO_MM = {"mm": 1.0, "mil": 0.0254, "inch": 25.4, "in": 25.4, "cm": 10.0}


def _to_mm(number, unit) -> float | None:
    try:
        return float(number) * _UNIT_TO_MM.get(str(unit or "mm").strip().lower(), 1.0)
    except (TypeError, ValueError):
        return None


def _position_mm(comp: dict, default_unit) -> tuple[float, float] | None:
    unit = comp.get("unit") or comp.get("units") or default_unit
    x, y = comp.get("x"), comp.get("y")
    if x is None or y is None:
        for key in ("position", "center", "pos", "location"):
            pos = comp.get(key)
            if isinstance(pos, dict):
                x, y = pos.get("x"), pos.get("y")
                unit = pos.get("unit") or unit
                break
    x_mm, y_mm = _to_mm(x, unit), _to_mm(y, unit)
    if x_mm is None or y_mm is None:
        return None
    return x_mm, y_mm


def check_decoupling_distance(sch: list[dict], pcb: list[dict],
                              snapshot: dict) -> list[Finding]:
    """Physical decoupling distance, only when the snapshot has PCB
    coordinates. When both sides carry pad coordinates with net names
    (pcb_components[].pads[]: x/y/net), distance is power-pad to
    cap-pad -- the loop that actually matters, and the only fair
    measure for a large module whose centre is far from its power pin.
    Otherwise it falls back to centre-to-centre. A cap on the back
    side under the IC still counts (good practice, not a fault)."""
    config = snapshot.get("boardlint") if isinstance(snapshot.get("boardlint"), dict) else {}
    try:
        max_mm = float(config.get("decoupling_max_mm", DECOUPLING_MAX_MM))
    except (TypeError, ValueError):
        max_mm = DECOUPLING_MAX_MM
    default_unit = snapshot.get("pcb_unit") or snapshot.get("units")
    positions = {}
    for c in pcb:
        pos = _position_mm(c, default_unit)
        if pos and _designator(c):
            positions[_designator(c)] = pos
    if not positions:
        return []

    def pad_positions(designator: str, net: str):
        """Pad centres on `net` for a PCB component, [] when absent."""
        out = []
        for c in pcb:
            if _designator(c) != designator:
                continue
            for pad in c.get("pads") or []:
                if not isinstance(pad, dict):
                    continue
                if str(pad.get("net") or "").strip() != net:
                    continue
                pos = _position_mm(pad, c.get("unit") or default_unit)
                if pos:
                    out.append(pos)
        return out

    # rail -> [(cap designator, centre pos)] for caps tied rail-to-GND
    caps_by_rail: dict[str, list[tuple[str, tuple[float, float]]]] = defaultdict(list)
    for c in sch:
        d = _designator(c)
        if not d.startswith("C") or d not in positions:
            continue
        nets = _pin_nets(c)
        for net in nets:
            if _is_power_net(net) and any(_is_gnd(n) for n in nets if n != net):
                caps_by_rail[net].append((d, positions[d]))
    findings = []
    for c in sch:
        d = _designator(c)
        if not d.startswith("U") or d not in positions:
            continue
        worst = None  # (distance, rail, nearest cap, basis)
        rails = sorted({str(p.get("net")).strip() for p in _pins(c)
                        if p.get("net") and _is_power_net(str(p.get("net")))})
        for rail in rails:
            candidates = caps_by_rail.get(rail) or []
            if not candidates:
                continue  # net-level rule already covers "no cap at all"
            ic_pads = pad_positions(d, rail)
            scored = []
            for cap, cap_pos in candidates:
                cap_pads = pad_positions(cap, rail)
                if ic_pads and cap_pads:
                    dist = min(math.dist(a, b) for a in ic_pads for b in cap_pads)
                    scored.append((dist, cap, "电源脚到电容焊盘距"))
                else:
                    scored.append((math.dist(positions[d], cap_pos), cap, "中心距"))
            distance, nearest_cap, basis = min(scored)
            if worst is None or distance > worst[0]:
                worst = (distance, rail, nearest_cap, basis)
        if worst and worst[0] > max_mm:
            distance, rail, cap, basis = worst
            findings.append(Finding(
                "decoupling-too-far", "warning", d,
                f"{d} 的 {rail} 去耦电容最近的是 {cap}，{basis} {distance:.1f}mm，"
                f"超过 {max_mm:g}mm 参考上限",
                "把该轨的 100nF 去耦移到 IC 电源脚旁（或背面正下方），"
                "并缩短电源/地回路。"))
    return findings


def _normalized_value(comp: dict):
    """Hashable value identity: 100nF == 0.1uF, 10k == 10000, else text."""
    d = _designator(comp)
    value = comp.get("value")
    parsed = None
    if d.startswith("R"):
        parsed = parse_resistance(value)
    elif d.startswith("C"):
        parsed = parse_capacitance(value)
    elif d.startswith("L"):
        parsed = parse_inductance(value)
    if parsed is not None:
        return ("num", round(parsed, 15))
    text = re.sub(r"\s+", "", str(value or "")).upper()
    return ("text", text) if text else None


def check_bom_duplicate_parts(sch: list[dict], bom: list[dict]) -> list[Finding]:
    """Same value+footprint split over several LCSC numbers (extra SMT
    feeder/setup cost), and one LCSC number claiming two different
    values/footprints (one of them is simply wrong)."""
    bom_by_id = {row.get("designator"): row for row in bom if isinstance(row, dict)}
    rows = []
    for c in sch:
        d = _designator(c)
        if not d:
            continue
        merged = dict(c)
        row = bom_by_id.get(d) or {}
        for key in ("lcsc", "value", "footprint"):
            if not merged.get(key) and row.get(key):
                merged[key] = row[key]
        rows.append(merged)

    findings = []
    groups: dict[tuple, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for c in rows:
        d = _designator(c)
        if d[:1] not in PASSIVE_PREFIXES or not c.get("lcsc"):
            continue
        value_key = _normalized_value(c)
        if value_key is None:
            continue
        key = (d[:1], value_key, str(c.get("footprint") or "").strip().upper())
        groups[key][str(c["lcsc"]).strip().upper()].append(d)
    for (prefix, _value, footprint), by_lcsc in sorted(groups.items()):
        if len(by_lcsc) > 1:
            designators = sorted(d for ds in by_lcsc.values() for d in ds)
            sample = next(c for c in rows if _designator(c) == designators[0])
            findings.append(Finding(
                "bom-multiple-lcsc-same-value", "warning", designators[0],
                f"{'/'.join(designators)} 同为 {sample.get('value')} "
                f"{footprint or '(无封装)'}，却用了 {len(by_lcsc)} 个立创编号"
                f"（{'、'.join(sorted(by_lcsc))}）",
                "合并为同一料号，减少 SMT 上料位与换料费用；若是精度/耐压差异，"
                "在 value 中写明以免误合并。"))

    by_lcsc: dict[str, list[dict]] = defaultdict(list)
    for c in rows:
        if c.get("lcsc"):
            by_lcsc[str(c["lcsc"]).strip().upper()].append(c)
    for lcsc, comps in sorted(by_lcsc.items()):
        values = {_normalized_value(c) for c in comps} - {None}
        footprints = {str(c.get("footprint")).strip().upper()
                      for c in comps if c.get("footprint")}
        if len(values) > 1 or len(footprints) > 1:
            designators = sorted(_designator(c) for c in comps)
            findings.append(Finding(
                "bom-lcsc-conflict", "error", designators[0],
                f"立创编号 {lcsc} 同时对应 {'/'.join(designators)} 的不同"
                f"标称值或封装（值 {'、'.join(str(c.get('value')) for c in comps)}；"
                f"封装 {'、'.join(sorted(footprints)) or '-'}）",
                "同一料号只能是一种器件，逐个核对并修正错误一方的编号/标称值。"))
    return findings


def _is_extended(comp: dict) -> bool:
    for key in ("is_extended", "extended_library", "extended"):
        if comp.get(key) is True:
            return True
    for key in ("library_type", "library", "lib_type", "jlc_library", "料库"):
        text = str(comp.get(key) or "").strip().lower()
        if "extended" in text or "扩展" in text:
            return True
    return False


def _side(comp: dict) -> str | None:
    text = str(comp.get("layer") or comp.get("side") or "").strip().lower()
    if text in ("top", "顶层", "f.cu", "front", "t"):
        return "top"
    if text in ("bottom", "底层", "b.cu", "back", "b"):
        return "bottom"
    return None


def check_manufacturing_hints(sch: list[dict], pcb: list[dict],
                              bom: list[dict]) -> list[Finding]:
    """Cost hints that only fire when the snapshot carries the field:
    extended-library parts and double-sided SMT. Aggregated into one
    info each so a big board does not tank its score on hints."""
    findings = []
    extended = sorted({_designator(c) for c in sch + pcb + bom
                       if _designator(c) and _is_extended(c)})
    if extended:
        shown = "/".join(extended[:8]) + ("…" if len(extended) > 8 else "")
        findings.append(Finding(
            "extended-library-part", "info", extended[0],
            f"{len(extended)} 个器件来自扩展库（{shown}），SMT 可能收扩展库上料费",
            "能用基础库同规格替代的优先替换；保留的按嘉立创当前计费规则预估上料费。"))
    sides = {_designator(c): _side(c) for c in pcb if _designator(c)}
    bottom = sorted(d for d, s in sides.items() if s == "bottom")
    if bottom and any(s == "top" for s in sides.values()):
        shown = "/".join(bottom[:8]) + ("…" if len(bottom) > 8 else "")
        findings.append(Finding(
            "double-sided-smt", "info", bottom[0],
            f"PCB 双面贴片：底层 {len(bottom)} 个器件（{shown}），"
            "SMT 需二次上机/翻面",
            "确认双面贴片的加费与工艺（大件/高件在底层需点胶等）；"
            "能挪到顶层的尽量单面化。"))
    return findings


def _rect_mm(item: dict, default_unit):
    """(x1,y1,x2,y2) in mm from x/y/width/height or x1..y2, else None."""
    unit = item.get("unit") or item.get("units") or default_unit
    if all(item.get(k) is not None for k in ("x1", "y1", "x2", "y2")):
        vals = [_to_mm(item[k], unit) for k in ("x1", "y1", "x2", "y2")]
    elif item.get("x") is not None and item.get("y") is not None:
        cx, cy = _to_mm(item["x"], unit), _to_mm(item["y"], unit)
        w = _to_mm(item.get("width", item.get("w", 0)), unit) or 0.0
        h = _to_mm(item.get("height", item.get("h", 0)), unit) or 0.0
        if cx is None or cy is None:
            return None
        vals = [cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2]
    else:
        return None
    if any(v is None for v in vals):
        return None
    return min(vals[0], vals[2]), min(vals[1], vals[3]), \
        max(vals[0], vals[2]), max(vals[1], vals[3])


def check_silkscreen(pcb: list[dict], snapshot: dict) -> list[Finding]:
    """Silk over pads / tiny silk text, only when the snapshot carries
    silkscreen fields (explicit flags, heights, or bboxes + pad rects)."""
    config = snapshot.get("boardlint") if isinstance(snapshot.get("boardlint"), dict) else {}
    try:
        min_height = float(config.get("silk_min_height_mm", SILK_MIN_HEIGHT_MM))
    except (TypeError, ValueError):
        min_height = SILK_MIN_HEIGHT_MM
    default_unit = snapshot.get("pcb_unit") or snapshot.get("units")

    items: list[dict] = []
    raw = snapshot.get("silkscreen") or snapshot.get("silkscreens") \
        or snapshot.get("silk") or []
    if isinstance(raw, list):
        items += [i for i in raw if isinstance(i, dict)]
    for c in pcb:  # per-component silk fields, normalised to item shape
        item = {"designator": _designator(c), "layer": c.get("layer")}
        if c.get("silk_overlaps_pad") is not None:
            item["overlaps_pad"] = c["silk_overlaps_pad"]
        if c.get("silkscreen_overlaps_pad") is not None:
            item["overlaps_pad"] = c["silkscreen_overlaps_pad"]
        for key in ("silk_height_mm", "silkscreen_height_mm", "font_height_mm"):
            if c.get(key) is not None:
                item["height_mm"] = c[key]
        if len(item) > 2:
            items.append(item)
    if not items:
        return []

    pads = []  # (owner, rect, side)
    for c in pcb:
        for pad in c.get("pads") or []:
            if isinstance(pad, dict):
                rect = _rect_mm(pad, default_unit)
                if rect:
                    pads.append((_designator(c), rect,
                                 _side(pad) or _side(c)))

    findings, seen = [], set()

    def add(rule, severity, designator, message, suggestion):
        key = (rule, designator, message)
        if key not in seen:
            seen.add(key)
            findings.append(Finding(rule, severity, designator, message, suggestion))

    for item in items:
        d = str(item.get("designator") or item.get("text") or "-")
        overlap_pads = item.get("overlap_pads") or item.get("overlaps_pads")
        if item.get("overlaps_pad") is True or item.get("overlap_pad") is True \
                or overlap_pads:
            detail = f"（{overlap_pads}）" if overlap_pads else ""
            add("silkscreen-over-pad", "warning", d,
                f"丝印 {d} 压在焊盘上{detail}，焊接时丝印油墨可能影响上锡/被刮除",
                "把丝印移出焊盘与阻焊开窗范围；位号放不下时可缩小或移到器件旁。")
        else:
            rect = _rect_mm(item, default_unit)
            if rect and pads:
                side = _side(item)
                for owner, pad_rect, pad_side in pads:
                    if side and pad_side and side != pad_side:
                        continue
                    if rect[0] < pad_rect[2] and pad_rect[0] < rect[2] \
                            and rect[1] < pad_rect[3] and pad_rect[1] < rect[3]:
                        add("silkscreen-over-pad", "warning", d,
                            f"丝印 {d} 的范围与 {owner} 的焊盘相交，"
                            "焊接时丝印油墨可能影响上锡/被刮除",
                            "把丝印移出焊盘与阻焊开窗范围；位号放不下时可缩小或移到器件旁。")
                        break
        height = None
        for key in ("height_mm", "font_height_mm", "text_height_mm"):
            if item.get(key) is not None:
                height = _to_mm(item[key], item.get("unit") or "mm")
                break
        if height is None and item.get("height") is not None \
                and item.get("width") is None:
            height = _to_mm(item["height"], item.get("unit") or default_unit)
        if height is not None and height < min_height:
            add("silkscreen-text-too-small", "warning", d,
                f"丝印 {d} 字高 {height:.2f}mm，低于 {min_height:g}mm 参考下限，"
                "成品可能糊字或被厂家删改",
                "字高提到 0.8mm 以上（空间允许时 1.0mm），并确认线宽足够。")
        stroke = item.get("stroke_width_mm", item.get("line_width_mm"))
        stroke_mm = _to_mm(stroke, item.get("unit") or "mm") \
            if stroke is not None else None
        if stroke_mm is not None and stroke_mm < SILK_MIN_STROKE_MM:
            add("silkscreen-stroke-too-thin", "warning", d,
                f"丝印 {d} 线宽 {stroke_mm:.2f}mm，低于 {SILK_MIN_STROKE_MM:g}mm "
                "参考下限，成品可能断线/糊字",
                "丝印线宽提到 0.15mm 以上。")
    return findings


def check_snapshot_completeness(snapshot: dict, sch: list[dict], pcb: list[dict]) -> list[Finding]:
    """Fail closed: an empty/partial snapshot must never look like a clean board.

    The collector skeleton historically returned empty arrays; scoring that
    100 would be a false pass at exactly the gate this tool exists to guard.
    """
    findings=[]
    if not sch:
        findings.append(Finding("incomplete-snapshot","error","-",
            "快照中没有原理图器件（schematic_components 为空），无法评分：这不是干净板，而是采集未完成/数据缺失",
            "先用采集器从真实工程重新采集；确认工程里确有器件后再体检。空快照禁止投板放行。"))
    elif not any(_pins(c) for c in sch):
        findings.append(Finding("incomplete-snapshot","error","-",
            "快照有器件但没有任何引脚/网络数据，网络类规则未检查，无法给出可信健康分",
            "采集器须补齐 pins[].net 后重跑；在此之前不要把报告当作通过。"))
    if sch and not pcb:
        findings.append(Finding("incomplete-snapshot","warning","-",
            "快照中没有 PCB 器件（pcb_components 为空），原理图-PCB 一致性未检查",
            "补采 PCB 侧器件后重跑；若工程确实还没转 PCB，本报告只能作原理图预检。"))
    return findings


def check_net_case_mismatch(sch: list[dict]) -> list[Finding]:
    """Nets differing only by case (SDA vs sda) are usually a false connection:
    most EDA tools treat net names case-sensitively, so the wire the engineer
    thinks is joined is actually two separate nets."""
    by_lower: dict[str,set[str]] = defaultdict(set)
    owners: dict[str,str] = {}
    for c in sch:
        for pin in _pins(c):
            net=str(pin.get("net") or "").strip()
            if net:
                by_lower[net.lower()].add(net)
                owners.setdefault(net,_designator(c))
    findings=[]
    for lower,names in sorted(by_lower.items()):
        if len(names)>1:
            shown=" / ".join(sorted(names))
            findings.append(Finding("net-case-mismatch","error",owners[sorted(names)[0]],
                f"网络名仅大小写不同：{shown}，在多数 EDA 中是不同网络，疑似假连接",
                "统一网络名大小写后重新同步 PCB，并复查该网络连通性。"))
    return findings


def check_pin_count_mismatch(sch: list[dict], pcb: list[dict]) -> list[Finding]:
    """When both sides carry pin/pad counts, a mismatch means the footprint
    was swapped without updating the symbol (or vice versa)."""
    pcb_by={_designator(c):c for c in pcb if _designator(c)}
    findings=[]
    for c in sch:
        d=_designator(c); other=pcb_by.get(d)
        if not other: continue
        sch_n=len(_pins(c))
        # Only explicit counts: a "pads" list may be a partial sample
        # (e.g. silk-check geometry), counting it would false-positive.
        pcb_n=other.get("pin_count", other.get("pad_count"))
        try: pcb_n=int(pcb_n) if pcb_n is not None else None
        except (TypeError,ValueError): pcb_n=None
        if sch_n and pcb_n is not None and sch_n!=pcb_n:
            findings.append(Finding("pin-count-mismatch","error",d,
                f"{d} 原理图引脚数 {sch_n} 与 PCB 焊盘数 {pcb_n} 不一致，疑似换封装未同步符号",
                "核对符号引脚与封装焊盘一一对应后重新导入变更。"))
    return findings


def check_component_overlap(pcb: list[dict], snapshot: dict) -> list[Finding]:
    """Same-side footprint bbox overlap (only when x/y/width/height present).
    Axis-aligned approximation; rotated parts need native DRC confirmation."""
    default_unit=snapshot.get("pcb_unit") or snapshot.get("units")
    boxes=[]
    for c in pcb:
        rect=_rect_mm(c,default_unit)
        if rect and (c.get("width") or c.get("w")):
            boxes.append((_designator(c),rect,_side(c)))
    findings=[]
    for i in range(len(boxes)):
        for j in range(i+1,len(boxes)):
            d1,r1,s1=boxes[i]; d2,r2,s2=boxes[j]
            if s1 and s2 and s1!=s2: continue
            if r1[0]<r2[2] and r2[0]<r1[2] and r1[1]<r2[3] and r2[1]<r1[3]:
                findings.append(Finding("component-overlap","warning",d1,
                    f"{d1} 与 {d2} 的封装范围在同面重叠，贴片/焊接可能干涉",
                    "在 PCB 中拉开间距或确认是允许的叠放（如屏蔽罩下器件），并以原生 DRC 为准。"))
    return findings



def run_all(snapshot: dict) -> dict:
    sch = _components(snapshot, "schematic_components")
    pcb = _components(snapshot, "pcb_components")
    bom = _components(snapshot, "bom")
    findings: list[Finding] = []
    findings += check_snapshot_completeness(snapshot, sch, pcb)
    findings += check_net_case_mismatch(sch)
    findings += check_pin_count_mismatch(sch, pcb)
    findings += check_component_overlap(pcb, snapshot)
    findings += check_duplicate_designators(sch)
    findings += check_sch_pcb_mismatch(sch, pcb)
    findings += check_footprint_mismatch(sch, pcb)
    findings += check_bom_readiness(sch, bom)
    findings += check_floating_nets(sch)
    findings += check_power_decoupling(sch)
    findings += check_typec_cc_pulldown(sch)
    findings += check_i2c_pullups(sch)
    findings += check_power_shorts(sch, snapshot)
    findings += check_decoupling_distance(sch, pcb, snapshot)
    findings += check_bom_duplicate_parts(sch, bom)
    findings += check_manufacturing_hints(sch, pcb, bom)
    findings += check_silkscreen(pcb, snapshot)
    findings += check_drc(snapshot)
    order = {"error": 0, "warning": 1, "info": 2}
    findings.sort(key=lambda f: (order[f.severity], f.rule, f.designator))
    incomplete = any(f.rule=="incomplete-snapshot" and f.severity=="error" for f in findings)
    score = None if incomplete else max(0, 100 - sum(SEVERITY_DEDUCTION[f.severity] for f in findings))
    project = snapshot.get("project")
    return {
        "project": project.get("name", "(unnamed)")
        if isinstance(project, dict) else "(unnamed)",
        "score": score,
        "counts": dict(Counter(f.severity for f in findings)),
        "findings": [asdict(f) for f in findings],
    }
