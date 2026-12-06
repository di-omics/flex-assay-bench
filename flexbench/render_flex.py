"""Render a plan into a Python protocol the Opentrons App imports (Flex).

The protocol carries the plan's step list as data plus a small executor, so the
robot runs exactly the steps the simulator ran. Every height, flow rate and
push-out is explicit per stroke (no inherited liquid classes).
"""
from __future__ import annotations

import json

from . import labware as L

API_LEVEL = "2.20"   # runtime parameters need 2.18; 2.20 runs on Flex software 8.0 and later

ROLE_SLOT = {"pcr96": "source", "res12": "reservoir", "deep96": "dilution", "plate96": "assay",
             "plate384": "assay", "plate96s": "standards"}
LIQUID_COLORS = ["#4A90D9", "#7FB77E", "#E8A33D", "#C0504D", "#8064A2", "#4BACC6", "#F79646",
                 "#9BBB59", "#2C4D75", "#772C2A"]

EXECUTOR = r'''

def add_parameters(parameters):
    parameters.add_str(variable_name="mount", display_name="Pipette mount",
                       description="Mount holding the 8-channel pipette",
                       choices=[{"display_name": "Left", "value": "left"},
                                {"display_name": "Right", "value": "right"}],
                       default="left")
    parameters.add_bool(variable_name="dry_run", display_name="Skip pauses",
                        description="Water or motion test: comment instead of pausing for off-deck steps",
                        default=False)
    parameters.add_float(variable_name="lift_mm", display_name="Raise heights (mm)",
                         description="Added to every aspirate, dispense and mix height; for shallower stand-in wells",
                         default=0.0, minimum=0.0, maximum=3.0, unit="mm")


def run(ctx):
    mount = ctx.params.mount
    dry = ctx.params.dry_run
    lift = ctx.params.lift_mm
    if lift:
        ctx.comment(f"Every height raised by {lift:g} mm (stand-in plates)")
    racks = {}
    for tips, load_name, slot in TIPRACKS:
        racks.setdefault(tips, []).append(ctx.load_labware(load_name, slot))
    tip_cols = {t: [c[0] for r in rs for c in r.columns()] for t, rs in racks.items()}
    used = {t: 0 for t in tip_cols}
    pip = ctx.load_instrument(PIPETTE, mount, tip_racks=[r for rs in racks.values() for r in rs])
    lw = {}
    for role, (load_name, slot, label) in LABWARE.items():
        lw[role] = ctx.load_labware(load_name, slot, label=label)
    ctx.load_trash_bin(TRASH)
    for i, (role, well, name, vol) in enumerate(LIQUIDS):
        liq = ctx.define_liquid(name=name, description=name, display_color=COLORS[i % len(COLORS)])
        lw[role][well].load_liquid(liquid=liq, volume=vol)

    def at(loc):
        return lw[loc["lw"]][loc["well"]]

    mode = None
    for op in OPS:
        if op["op"] == "pause":
            if dry:
                ctx.comment("[skip pauses] " + op["text"])
            else:
                ctx.pause(op["text"])
            continue
        ctx.comment("%s %s: %s" % (op["id"], op["step"], op.get("note", "")))
        if LOW_VOLUME_PIPETTE:
            want = min(tr["vol"] for tr in op["transfers"])
            want = want if want < 5.0 else 5.0
            if want != mode:
                pip.configure_for_volume(want)
                mode = want
        t = op["tips"]
        pip.pick_up_tip(tip_cols[t][used[t]])
        used[t] += 1
        for tr in op["transfers"]:
            fl = FLOW[tr["flow"] or t]
            pip.flow_rate.aspirate = fl["aspirate"]
            pip.flow_rate.dispense = fl["dispense"]
            src, dst = at(tr["src"]), at(tr["dst"])
            if tr["mix_before"]:
                pip.mix(tr["mix_before"][0], tr["mix_before"][1], src.bottom(tr["asp_z"] + lift))
            pip.aspirate(tr["vol"], src.bottom(tr["asp_z"] + lift))
            pip.dispense(tr["vol"], dst.bottom(tr["disp_z"] + lift), push_out=tr["push_out"])
            if tr["mix_after"]:
                pip.mix(tr["mix_after"][0], tr["mix_after"][1], dst.bottom(tr["asp_z"] + lift))
        pip.drop_tip()
'''


def _ops_for_robot(plan: dict, days) -> list[dict]:
    out = []
    for op in plan["ops"]:
        if days is not None and op.get("day", 1) not in days:
            continue
        if op["op"] == "pause":
            out.append({"op": "pause", "id": op["id"], "step": op["step"], "text": op["text"]})
            continue
        trs = []
        for tr in op["transfers"]:
            t = {k: tr[k] for k in ("vol", "asp_z", "disp_z", "flow", "mix_before", "mix_after", "push_out")}
            t["src"] = {"lw": tr["src"]["lw"], "well": L.target_well(tr["src"]["lw"], tr["src"]["col"], tr["src"]["off"])}
            t["dst"] = {"lw": tr["dst"]["lw"], "well": L.target_well(tr["dst"]["lw"], tr["dst"]["col"], tr["dst"]["off"])}
            trs.append(t)
        out.append({"op": "group", "id": op["id"], "step": op["step"], "tips": op["tips"],
                    "note": op.get("note", ""), "transfers": trs})
    return out


def _liquids(plan: dict, days) -> list:
    out = []
    used = {tr[s]["lw"] for op in plan["ops"] if op["op"] == "group" and (days is None or op.get("day", 1) in days)
            for tr in op["transfers"] for s in ("src",)}
    if "res12" in used:
        # only the troughs this file draws from (a two-day protocol loads each trough on its own day)
        drawn = {L.target_well("res12", tr["src"]["col"], tr["src"]["off"])
                 for op in plan["ops"] if op["op"] == "group" and (days is None or op.get("day", 1) in days)
                 for tr in op["transfers"] if tr["src"]["lw"] == "res12"}
        for w, r in plan["reservoir"].items():
            if w in drawn:
                out.append(["res12", w, r["contents"], r["load_uL"]])
    if "pcr96" in used:
        for r in plan["rows"]:
            w = f"{r['row']}1"
            if w in plan["source_load_uL"]:
                label = (f"{r['compound']} {r['intermediate_mM']:g} mM in DMSO" if r["role"] != "vehicle"
                         else "DMSO only (vehicle row)")
                out.append(["pcr96", w, label, plan["source_load_uL"][w]])
    if plan.get("standards_load_uL") and "deep96" in used:
        for i in range(8):
            w = f"{L.ROWS[i]}12"
            out.append(["deep96", w, plan["dilution_map"][w]["compound"], plan["standards_load_uL"]])
    return out


def render(plan: dict, days=None, title_suffix: str = "",
           status: str = "NOT yet checked with opentrons_simulate; NOT yet run on a robot.") -> str:
    ops = _ops_for_robot(plan, days)
    roles = {}
    for op in ops:
        if op["op"] != "group":
            continue
        for tr in op["transfers"]:
            for s in ("src", "dst"):
                roles[tr[s]["lw"]] = True
    labware = {}
    for role in roles:
        deck_role = "read" if (plan["assay"] == "dye" and role == "plate96") else ROLE_SLOT[role]
        slot = L.DECK[deck_role]
        dye_label = "read plate" if "deep96" in roles else "dilution and read plate"
        label = {"pcr96": "compound stocks (column 1)", "res12": "reagent reservoir",
                 "deep96": "dilution plate", "plate96": dye_label if plan["assay"] == "dye" else "assay plate",
                 "plate384": "assay plate (384)", "plate96s": "HTRF standards plate"}[role]
        labware[role] = [L.LABWARE[role]["load_name"], slot, label]
    used_tips = {op["tips"] for op in ops if op["op"] == "group"}
    tipracks = [[r["tips"], r["load_name"], r["slot"]] for r in plan["tip_racks"] if r["tips"] in used_tips]
    pip = L.PIPETTES[plan["pipette"]]["load_name"]
    k = plan["kit"]
    name = f"{plan['assay']} {plan['fmt']}-well {title_suffix}".strip()
    if plan["assay"] == "dye":
        in_plate = plan["config"].get("dye_layout") == "plate"
        name = f"dyed-water serial dilution ({'96-well plate' if in_plate else 'deep-well + stamp'})"
        desc = "11-point, 2-fold dilution of food dye in water, 8 replicate rows, water blank. No biology."
    else:
        desc = k["kit"] + "; " + k["manual"]
    fails = [c for c in plan["checks"] if not c["ok"] and c.get("level", "fail") == "fail"]
    warns = [c for c in plan["checks"] if not c["ok"] and c.get("level") == "warn"]
    deck_lines = [f"#   {v[1]:>3}  {v[2]} ({v[0]})" for v in labware.values()]
    deck_lines += [f"#   {r[2]:>3}  tips {r[0]} ({r[1]})" for r in tipracks]
    deck_lines.append(f"#   {L.TRASH_SLOT:>3}  trash bin")
    liquids = _liquids(plan, days)
    load_lines = [f"#   {lw_} {w}: {name_} -- {vol:g} uL" for lw_, w, name_, vol in liquids]
    load_lines += [f"#   res12 {w}: leave EMPTY (waste)" for w in plan.get("reservoir_empty", [])]
    load_lines.append("# Tips: full racks; the protocol takes tips from column 1 of each rack onward.")
    header = [
        '"""Flex protocol generated by flexbench from a plan. Edit the plan, not this file.',
        "",
        *([f"Assay: dyed-water {len(plan['dilution_map']) // 8}-point serial dilution "
           f"({'in the 96-well plate' if plan['config'].get('dye_layout') == 'plate' else 'deep-well plate, then stamp'}); "
           "motion and dilution check, no biology"] if plan["assay"] == "dye" else
          [f"Assay: {plan['assay']} ({plan['target'].get('receptor', '')})",
           f"Kit: {k['kit']}",
           f"Manual: {k['manual']}",
           f"Source: {k['url']}"]),
        f"Status: {status}",
        '"""',
        "# Deck",
        *deck_lines,
        "# Load before starting (volumes include dead volume)",
        *load_lines,
        f"# Robot time estimate (timing model, untested): {plan['robot_seconds_nominal'] / 60:.1f} min of motion",
    ]
    if fails:
        header.append("# BLOCKING CHECKS FAILED: " + "; ".join(c["name"] for c in fails))
    for c in warns:
        header.append(f"# warning: {c['name']}: {c['detail']}")
    body = [
        "import json",
        "",
        "from opentrons import protocol_api",
        "",
        f'metadata = {{"protocolName": {json.dumps("flexbench " + name)}, "author": "Di Hu",',
        f'            "description": {json.dumps(desc)}}}',
        f'requirements = {{"robotType": "Flex", "apiLevel": "{API_LEVEL}"}}',
        "",
        f"PIPETTE = {json.dumps(pip)}",
        f"LOW_VOLUME_PIPETTE = {plan['pipette'] == 'p50'}",
        f"TRASH = {json.dumps(L.TRASH_SLOT)}",
        f"LABWARE = {json.dumps(labware, indent=1)}",
        f"TIPRACKS = {json.dumps(tipracks)}",
        f"FLOW = {json.dumps(L.FLOW)}",
        f"COLORS = {json.dumps(LIQUID_COLORS)}",
        f"LIQUIDS = {json.dumps(liquids, indent=1)}",
        "OPS = json.loads(r\"\"\"" + json.dumps(ops, separators=(",", ":")) + "\"\"\")",
    ]
    return "\n".join(header) + "\n" + "\n".join(body) + EXECUTOR
