"""Plan one assay run on the Flex: plate map, dilution math, step list, checks.

The plan is plain JSON-able data. The same `ops` list drives
- render_flex.py: the protocol file the Opentrons App imports,
- sim.py: the seeded simulator,
- plr_flex.py: the PyLabRobot runner.

Layout (96-well format, 8-channel pipette, 1 column per stroke):
- Dilution plate (deep well, C2): rows A-D = compounds 1-4, series 1;
  rows E-H = the same compounds, series 2 (an independent dilution series).
  Column 1 = vehicle (diluent only). Columns 2..top = 3-fold steps, top highest.
  HTRF: column 12 holds Std0..Std7 (rows A-H), loaded by hand from the manual's
  standard dilution.
- Assay plate (B2): assay column c receives dilution column c. HTRF column 12 =
  negative control (no acceptor). beta-arrestin uses all 12 columns as the kit
  manual does (tube 1 = no agonist, tube 12 = top).
- 384-well format: dilution column c goes to assay column c twice (row offsets
  0 and 1), so each series has 2 technical wells. Columns 13-14 = standards,
  column 12 = negative control, column 15 (offset 0) = standard negative control.
"""
from __future__ import annotations

import copy
import math
from dataclasses import asdict, dataclass, field

from . import labware as L
from .targets import target
from .vendor import kit

DEAD_DEEP_UL = 20.0       # left behind in a deep well after the last 8-channel aspirate (estimate)
DEAD_RES_UL = 600.0       # left in a NEST 12-well trough (estimate; measure at the bench)
DEAD_PCR_UL = 8.0
ASP_Z = 1.0               # Di's doctrine: aspirate low, 1.0 mm on flat bottoms
DISP_Z_CONTACT = 1.0      # dispense low when the tip is fresh or the well is empty
ABOVE_LIQUID_MM = 0.8     # shared tips stay this far above the post-dispense liquid
WASTE_Z = 10.0            # dispense waste high in the trough: no contact
MIN_DILUENT_UL = 60.0     # the beta-arrestin manual's 60 uL per tube; also good for mixing
STOCK_UL_TARGET = {"p1000": 10.0, "p50": 2.0}


@dataclass
class Compound:
    name: str
    role: str = "test"            # "reference" | "test" | "vehicle"
    top_final_uM: float = 10.0    # highest concentration in the assay well
    master_stock_mM: float = 10.0 # operator's stock in 100% DMSO


@dataclass
class Config:
    assay: str = "ip1"
    fmt: str = "96"               # "96" | "384"
    pipette: str = "p1000"        # "p1000" (8-ch 1000 uL) | "p50" (8-ch 50 uL)
    compounds: list = field(default_factory=list)
    fold: float = 3.0
    final_dmso_pct: float = 0.5
    stim_minutes: float | None = None
    fsk_minutes: float | None = None
    fsk_final_uM: float | None = None
    plating_hours: float = 24.0
    dye_top_fraction: float = 0.5  # dye run: top well = this fraction of the dye stock
    dye_layout: str = "plate"      # dye run: "plate" = dilute in the 96-well plate itself (12-well
                                   # reservoir + 96-well plates only); "deep_well" = dilute in a 2 mL
                                   # deep-well plate, then stamp 100 uL into the read plate


def default_compounds(assay: str) -> list:
    ref = target(assay)["reference"]
    if assay == "dye":
        return [Compound("dye stock", "reference", 1.0, 1.0)]  # relative units: stock = 1
    return [
        Compound(ref, "reference", 10.0, 10.0),
        Compound("test-1", "test", 10.0, 10.0),
        Compound("test-2", "test", 10.0, 10.0),
        Compound("test-3", "test", 10.0, 10.0),
    ]


# ----------------------------------------------------------------------------- helpers

def _ceil5(x: float) -> float:
    return float(math.ceil(x / 5.0) * 5.0)


def _push_out(vol: float) -> float:
    """About 10 percent of the volume (Di's blowout rule), at least 0.5, at most 5 uL."""
    return round(min(5.0, max(0.5, 0.1 * vol)), 2)


class OpBuilder:
    def __init__(self, cfg: Config, pip: dict):
        self.cfg, self.pip = cfg, pip
        self.ops: list[dict] = []
        self.n = 0

    def _tip_for(self, vol: float, mix_vol: float = 0.0) -> str:
        need = max(vol, mix_vol)
        if self.cfg.pipette == "p50":
            return "t50"
        for t in ("t50", "t200", "t1000"):
            if need <= L.TIPS[t]["max_ul"] * 0.9:
                return t
        return "t1000"

    def trip_max(self, tips: str, vol_hint: float) -> float:
        cap = L.TIPS[tips]["max_ul"]
        if self.cfg.pipette == "p50" and vol_hint < 5.0:
            cap = min(cap, L.PIPETTES["p50"]["low_volume_max_ul"])
        return cap * 0.95

    def group(self, step: str, transfers: list[dict], tips: str | None = None, day: int = 1,
              note: str = "") -> dict:
        self.n += 1
        if tips is None:
            biggest = max(max(t["vol"], (t.get("mix_after") or [0, 0])[1],
                              (t.get("mix_before") or [0, 0])[1]) for t in transfers)
            tips = self._tip_for(biggest)
        # never mix more than the tip holds
        mix_cap = round(L.TIPS[tips]["max_ul"] * 0.9, 1)
        for t in transfers:
            for m in ("mix_before", "mix_after"):
                if t.get(m) and t[m][1] > mix_cap:
                    t[m] = [t[m][0], mix_cap]
        # split any transfer larger than one tip-load into trips
        out = []
        for t in transfers:
            cap = self.trip_max(tips, t["vol"])
            if t["vol"] <= cap:
                out.append(t)
                continue
            k = int(math.ceil(t["vol"] / cap))
            part = round(t["vol"] / k, 3)
            for i in range(k):
                tt = copy.deepcopy(t)
                tt["vol"] = part
                tt["push_out"] = _push_out(part)
                if i < k - 1:
                    tt["mix_after"] = None
                if i > 0:
                    tt["mix_before"] = None
                out.append(tt)
        g = {"op": "group", "id": f"g{self.n:03d}", "step": step, "day": day, "tips": tips,
             "transfers": out, "note": note}
        self.ops.append(g)
        return g

    def pause(self, step: str, text: str, minutes: float | None = None, where: str = "",
              day: int = 1) -> None:
        self.n += 1
        self.ops.append({"op": "pause", "id": f"p{self.n:03d}", "step": step, "day": day,
                         "text": text, "minutes": minutes, "where": where})


def xfer(src, dst, vol, asp_z=ASP_Z, disp_z=DISP_Z_CONTACT, flow=None, mix_before=None,
         mix_after=None, note=""):
    return {"src": {"lw": src[0], "col": src[1], "off": src[2] if len(src) > 2 else 0},
            "dst": {"lw": dst[0], "col": dst[1], "off": dst[2] if len(dst) > 2 else 0},
            "vol": round(float(vol), 3), "asp_z": asp_z, "disp_z": round(disp_z, 2),
            "flow": flow, "mix_before": mix_before, "mix_after": mix_after,
            "push_out": _push_out(vol), "note": note}


# ----------------------------------------------------------------------------- planner

def build(cfg: Config) -> dict:
    k = kit(cfg.assay)
    pip = L.PIPETTES[cfg.pipette]
    assay = cfg.assay
    htrf = assay in ("ip1", "camp_gs", "camp_gi")
    if not cfg.compounds:
        cfg.compounds = default_compounds(assay)
    if assay == "barr" and cfg.fmt != "96":
        raise ValueError("PathHunter eXpress is a 96-well kit; 384 needs DiscoverX's modified protocol")
    if assay == "dye" and cfg.fmt != "96":
        raise ValueError("the dye run uses a clear 96-well read plate")
    if cfg.fmt == "384" and cfg.pipette != "p50":
        # 3 uL (IP-One) and 1 uL (Gi forskolin) are below the 1000 uL pipette's 5 uL minimum
        pass  # reported by the pipette-range check below rather than refused here
    fold = 2.0 if assay == "dye" and cfg.fold == 3.0 else cfg.fold

    # -- compounds per dilution row: rows A-D series 1, rows E-H series 2
    comps = list(cfg.compounds)[:4]
    while len(comps) < 4:
        comps.append(Compound("vehicle", "vehicle", 0.0, 0.0))
    rows = []
    for series in (1, 2):
        for i, c in enumerate(comps):
            rows.append({"row": L.ROWS[(series - 1) * 4 + i], "compound": c.name, "role": c.role,
                         "series": series, "idx": i})

    # -- volumes per well
    plate_lw = "plate384" if cfg.fmt == "384" else "plate96"
    if assay == "barr":
        scale = 1.0
        v = {"cells": 100.0, "compound": 10.0, "detection": 55.0}
        final_vol = 165.0
        n_dose_cols = 12
    elif assay == "dye":
        if cfg.dye_layout not in ("plate", "deep_well"):
            raise ValueError("dye_layout is 'plate' or 'deep_well'")
        scale = 1.0
        v = {"well": 100.0} if cfg.dye_layout == "plate" else {"stamp": 100.0}
        final_vol = 100.0
        n_dose_cols = 11
    else:
        scale = 1.0 if cfg.fmt == "384" else 5.0
        v = {name: vol * scale for name, vol, _ in k["steps_384"] if vol is not None}
        final_vol = 20.0 * scale
        n_dose_cols = 11
    top_col = n_dose_cols
    dose_cols = list(range(1, n_dose_cols + 1))
    # assays: column 1 = vehicle. Dye: all 11 columns carry dye (Di: an 11-point curve),
    # and the read plate's column 12 is a water blank.
    vehicle_col = assay != "dye"
    dye_in_plate = assay == "dye" and cfg.dye_layout == "plate"
    wells_per_dil = 2 if cfg.fmt == "384" else 1
    factor = k["compound_factor"]

    # -- serial dilution volumes
    if dye_in_plate:
        # every well ends at the final volume: water D, carry T in and T out
        D = final_vol
        T = round(D / (fold - 1.0), 3)
    else:
        add_vol = v["stamp"] if assay == "dye" else v["compound"]
        needed = wells_per_dil * add_vol + DEAD_DEEP_UL
        D = max(MIN_DILUENT_UL, _ceil5(needed))
        T = round(D / (fold - 1.0), 3)

    # -- compound prep: stock (in DMSO) + buffer -> top working concentration
    if dye_in_plate:
        p_work = None
        V_prep = round(D + T, 3)
        v_stock = round(V_prep * cfg.dye_top_fraction, 3)
    elif assay == "dye":
        p_work = None
        v_stock = None
        V_prep = _ceil5(D + T + DEAD_DEEP_UL)
        v_stock = round(V_prep * cfg.dye_top_fraction, 3)
    else:
        p_work = cfg.final_dmso_pct / 100.0 * factor      # DMSO fraction in working solutions
        v_stock = STOCK_UL_TARGET[cfg.pipette]
        V_prep = round(v_stock / p_work, 3)
        while V_prep < D + T + DEAD_DEEP_UL:
            v_stock += 1.0
            V_prep = round(v_stock / p_work, 3)
    v_buffer = round(V_prep - v_stock, 3)

    src_rows = []
    for r in rows:
        c = comps[r["idx"]]
        if assay == "dye":
            inter_mM = None
            working_top = cfg.dye_top_fraction        # in units of the dye stock
        elif c.role == "vehicle":
            inter_mM = 0.0
            working_top = 0.0
        else:
            working_top = c.top_final_uM * factor               # uM in the working solution
            inter_mM = working_top / p_work / 1000.0             # mM intermediate in 100% DMSO
        src_rows.append({**r, "intermediate_mM": inter_mM, "working_top_uM": working_top})

    # -- dilution plate map
    dil_map = {}
    for r in src_rows:
        for col in dose_cols:
            steps_down = top_col - col
            conc_w = 0.0 if (col == 1 and vehicle_col) else r["working_top_uM"] / (fold ** steps_down)
            final = conc_w / factor if assay != "dye" else conc_w
            dil_map[f"{r['row']}{col}"] = {"compound": r["compound"], "role": r["role"],
                                          "series": r["series"], "col": col,
                                          "working_uM": conc_w, "final_uM": final}
    if htrf:
        for i, s in enumerate(k["standards_working_nM"]):
            dil_map[f"{L.ROWS[i]}12"] = {"compound": f"Std{i}", "role": "standard",
                                         "working_nM": s, "final_nM": k["standards_final_nM"][i]}

    ob = OpBuilder(cfg, pip)
    # reservoir wells
    RES = {"buffer": 1, "diluent": 2, "cells": 3, "acceptor": 4, "donor": 5, "ldb": 6,
           "forskolin": 7, "detection": 4, "water": 1, "dye": 3, "waste": 12}
    day2 = 2 if assay == "barr" else 1

    # ---------------------------------------------------------------- day 1 (barr): plate cells
    if assay == "barr":
        tr = [xfer(("res12", RES["cells"]), (plate_lw, c), v["cells"], flow="cells",
                   mix_before=[2, 150.0] if i % 4 == 0 else None,
                   note="empty well, so one tip set is fine") for i, c in enumerate(range(1, 13))]
        ob.group("plate_cells", tr, tips="t200", day=1,
                 note="kit p9: 100 uL eXpress cells per well")
        ob.pause("plate_cells", f"Lid the plate. Incubate {cfg.plating_hours:g} h at 37 C, 5% CO2 "
                 "(kit p9: 24 or 48 h, per the cell-line datasheet). Then run day 2.",
                 cfg.plating_hours * 60, "37 C, 5% CO2 incubator", day=1)

    if dye_in_plate:
        # ------------------------------------------------------------ dye, diluted in the 96-well plate itself
        # Needs only a 12-well reservoir and a 96-well plate. Water first into every well (empty wells,
        # one tip set), then the dye stock onto the top column's water, then 10 two-fold carries with fresh
        # tips. The last carry's extra volume goes to an empty waste trough, so every well ends at the same
        # volume (same liquid height = same path length for the camera).
        in_liquid = round(L.liquid_height_mm("plate96", D) * 0.5 + 0.5, 2)
        tr = [xfer(("res12", RES["water"]), ("plate96", c), v_buffer if c == top_col else D,
                   disp_z=DISP_Z_CONTACT, note="empty well") for c in [*range(1, top_col + 1), 12]]
        ob.group("diluent", tr, note="water into columns 1-11 and the column 12 blank, one tip set")
        ob.group("compound_prep", [xfer(("res12", RES["dye"]), ("plate96", top_col), v_stock,
                                        disp_z=in_liquid, mix_after=[5, round(min(0.6 * V_prep, 180.0), 1)],
                                        note="dye stock into the water, then mix")],
                 note="dye stock into column 11's water and mixed: half the stock's strength")
        for c in range(top_col, 1, -1):
            trs = [xfer(("plate96", c), ("plate96", c - 1), T, disp_z=in_liquid,
                        mix_after=[5, round(min(0.6 * (D + T), 180.0), 1)],
                        note=f"{fold:g}-fold step, fresh tips")]
            if c == 2:
                trs.append(xfer(("plate96", 1), ("res12", RES["waste"]), T, disp_z=WASTE_Z,
                                note="extra volume to the waste trough: every well ends at the same volume"))
            ob.group("serial_dilution", trs, note=f"column {c} -> {c - 1}" + (", then column 1 -> waste"
                                                                             if c == 2 else ""))
    else:
        # ------------------------------------------------------------ compound prep
        stock_note = ("dye stock" if assay == "dye"
                      else f"intermediate stock in 100% DMSO ({v_stock:g} uL -> {p_work*100:.2f}% DMSO)")
        stock_src = ("res12", RES["dye"]) if assay == "dye" else ("pcr96", 1)
        ob.group("compound_prep", [xfer(stock_src, ("deep96", top_col), v_stock,
                                        disp_z=DISP_Z_CONTACT, note=stock_note)], day=day2,
                 note=(f"dye stock first, into the empty column {top_col} well" if assay == "dye"
                       else "stock first, into the empty top well"))
        buf_src = RES["water"] if assay == "dye" else RES["buffer"]
        mixv = min(0.6 * V_prep, 800.0)
        ob.group("compound_prep", [xfer(("res12", buf_src), ("deep96", top_col), v_buffer,
                                        disp_z=L.liquid_height_mm("deep96", V_prep) + ABOVE_LIQUID_MM,
                                        mix_after=[8, round(mixv, 1)],
                                        note="buffer onto the stock, then mix")], day=day2,
                 note=("water onto the dye stock, then mix: half the stock's strength" if assay == "dye"
                       else "buffer onto the stock, then mix"))

        # ------------------------------------------------------------ diluent into columns 1..top-1
        dil_src = RES["water"] if assay == "dye" else RES["diluent"]
        tr = [xfer(("res12", dil_src), ("deep96", c), D, disp_z=DISP_Z_CONTACT,
                   note="empty well") for c in range(1, top_col)]
        ob.group("diluent", tr, day=day2,
                 note=(f"water into columns 1-{top_col - 1}, one tip set" if assay == "dye"
                       else "buffer with matched DMSO, so every well carries the same solvent"))

        # ------------------------------------------------------------ serial dilution, top -> col 2 (dye: col 1)
        last_dest = 2 if vehicle_col else 1
        for c in range(top_col, last_dest, -1):
            mv = round(min(0.75 * (D + T), 180.0 if cfg.pipette == "p1000" else 45.0), 1)
            ob.group("serial_dilution",
                     [xfer(("deep96", c), ("deep96", c - 1), T,
                           disp_z=L.liquid_height_mm("deep96", D) * 0.5 + 0.5,
                           mix_after=[5, mv], note=f"{fold:g}-fold step, fresh tips (kit: clean tip each step)")],
                     day=day2, note=f"column {c} -> {c - 1}")

    # ---------------------------------------------------------------- assay plate
    assay_map: dict[str, dict] = {}
    exp_vol: dict[str, float] = {}

    def assay_targets(col):
        return [(plate_lw, col, 0)] + ([(plate_lw, col, 1)] if cfg.fmt == "384" else [])

    if assay == "dye":
        if not dye_in_plate:
            tr = [xfer(("res12", RES["water"]), ("plate96", 12), v["stamp"], disp_z=DISP_Z_CONTACT,
                       note="water blank first, then dye from lowest to highest with the same tips")]
            tr += [xfer(("deep96", c), ("plate96", c), v["stamp"], disp_z=DISP_Z_CONTACT,
                        note="low to high, one tip set, empty wells") for c in dose_cols]
            ob.group("stamp", tr, day=day2, note="read plate: column 12 water blank, columns 1-11 dye")
        ob.pause("read", "Take the READ plate off the deck. Photograph it from above beside the hand-made "
                 "STD plate, both on the white card or light box. Read absorbance too if a reader is free.",
                 None, "bench")
        for c in dose_cols:
            for ch in range(8):
                assay_map[L.well_name("plate96", ch, c)] = {"kind": "dose", **dil_map[f"{L.ROWS[ch]}{c}"]}
        for ch in range(8):
            assay_map[f"{L.ROWS[ch]}12"] = {"kind": "blank", "compound": "water", "final_uM": 0.0}
    else:
        neg_col = 12 if htrf else None
        cell_cols = list(range(1, 13)) if not htrf else list(range(1, 13))
        if htrf:
            # cells into every assay column (dose + negative control)
            tr = []
            for i, c in enumerate(cell_cols):
                for tgt in assay_targets(c):
                    tr.append(xfer(("res12", RES["cells"]), tgt, v["cells"], flow="cells",
                                   mix_before=[2, 150.0 if cfg.pipette == "p1000" else 40.0]
                                   if len(tr) % 4 == 0 else None, note="empty well"))
            ob.group("cells", tr, tips="t200" if cfg.pipette == "p1000" else "t50", day=day2,
                     note="resuspend the trough every 4 strokes; cells settle")
        # compound: dilution col c -> assay col c, fresh tips per column
        for c in dose_cols:
            tgts = assay_targets(c)
            tr = []
            for j, tgt in enumerate(tgts):
                if assay == "barr":
                    z = 2.0  # inside the 100 uL medium, clear of the cell layer
                    note = "into medium above the cell layer; do not touch the bottom"
                else:
                    after = v["cells"] + v["compound"]
                    z = (DISP_Z_CONTACT if j == 0 and cfg.fmt == "96"
                         else L.liquid_height_mm(plate_lw, after) + ABOVE_LIQUID_MM)
                    note = "fresh tips per column"
                tr.append(xfer(("deep96", c), tgt, v["compound"], disp_z=z, note=note))
            ob.group("compound", tr, day=day2, note=f"{factor:g}X working solution")
        if htrf:
            ob.group("compound", [xfer(("res12", RES["diluent"]), tgt, v["compound"],
                                       disp_z=L.liquid_height_mm(plate_lw, v["cells"] + v["compound"]) + ABOVE_LIQUID_MM,
                                       note="matched vehicle for the negative control")
                                  for tgt in assay_targets(neg_col)], day=day2,
                     note="matched vehicle into the negative-control wells")

        # standards (HTRF)
        std_lw, std_cols = None, []
        if htrf:
            std_v = k["standard_well_uL_384"] * scale
            std_buf = k.get("standard_buffer_uL_384", 0.0) * scale
            if cfg.fmt == "96":
                std_lw = "plate96s"
                std_targets = [(std_lw, c, 0) for c in (1, 2, 3)]
                stdneg_targets = [(std_lw, 4, 0)]
            else:
                std_lw = plate_lw
                std_targets = [(plate_lw, c, o) for c in (13, 14) for o in (0, 1)]
                stdneg_targets = [(plate_lw, 15, 0)]
            ob.group("standards", [xfer(("deep96", 12), t, std_v,
                                        disp_z=DISP_Z_CONTACT if cfg.fmt == "96" else ASP_Z + 0.5,
                                        note="empty wells")
                                   for t in std_targets], day=day2,
                     note="Std0..Std7 down rows A-H, made by hand from the kit's standard dilution")
            tot = std_v
            ob.group("standards", [xfer(("res12", RES["buffer"]), t, std_v + std_buf,
                                        disp_z=DISP_Z_CONTACT, note="standard negative control")
                                   for t in stdneg_targets], day=day2,
                     note="buffer only: the standard curve's negative control")
            if std_buf:
                ob.group("standards", [xfer(("res12", RES["buffer"]), t, std_buf,
                                            disp_z=L.liquid_height_mm(plate_lw if cfg.fmt == "384" else "plate96", std_v + std_buf) + ABOVE_LIQUID_MM,
                                            note="kit: 5 uL stimulation buffer on each standard")
                                       for t in std_targets], day=day2,
                         note=f"{std_buf:g} uL stimulation buffer on each standard (kit step)")
            tot = std_v + std_buf

        # incubate with compound
        stim = cfg.stim_minutes or k.get("stim_minutes_default") or k.get("compound_minutes")
        where = "37 C"
        ob.pause("stimulate", f"Seal the assay plate, incubate {stim:g} min at {where} "
                 f"({k.get('stim_minutes_range', 'kit: 90 min at 37 C')}). Return it to {L.DECK['assay']} "
                 "in the same orientation, then resume.", stim, where, day=day2)

        def reagent_add(step, res_key, vol, cols_targets, note):
            # one tip set, dispense above the post-dispense liquid (carryover guard)
            tr = []
            for tgt, before in cols_targets:
                z = L.liquid_height_mm(tgt[0] if tgt[0] != "plate96s" else "plate96", before + vol) + ABOVE_LIQUID_MM
                tr.append(xfer(("res12", RES[res_key]), tgt, vol, disp_z=z, note=note))
            ob.group(step, tr, day=day2, note=note)

        if assay == "camp_gi":
            fsk = v["forskolin"]
            before = v["cells"] + v["compound"]
            reagent_add("forskolin", "forskolin", fsk,
                        [(t, before) for c in dose_cols for t in assay_targets(c)],
                        "forskolin to dose wells (kit step 4)")
            reagent_add("forskolin", "buffer", fsk, [(t, before) for t in assay_targets(neg_col)],
                        "negative control gets buffer instead of forskolin")
            fsk_min = cfg.fsk_minutes or k["fsk_minutes_default"]
            ob.pause("forskolin", f"Seal, incubate {fsk_min:g} min at 37 C (kit step 5), return, resume.",
                     fsk_min, "37 C", day=day2)

        if htrf:
            before = sum(x for n, x in v.items() if n in ("cells", "compound", "forskolin"))
            std_before = tot
            dose_t = [(t, before) for c in dose_cols for t in assay_targets(c)]
            neg_t = [(t, before) for t in assay_targets(neg_col)]
            std_t = [(t, std_before) for t in std_targets]
            sneg_t = [(t, std_before) for t in stdneg_targets]
            order = ["donor", "acceptor"] if assay == "camp_gi" else ["acceptor", "donor"]
            added = 0.0
            for reag in order:
                vol = v[reag]
                bump = lambda lst: [(t, b + added) for t, b in lst]
                if reag == "acceptor":
                    reagent_add("detection", "acceptor", vol, bump(dose_t) + bump(std_t),
                                "acceptor conjugate")
                    reagent_add("detection", "ldb", vol, bump(neg_t) + bump(sneg_t),
                                "negative controls: Lysis & Detection Buffer instead of acceptor")
                else:
                    reagent_add("detection", "donor", vol, bump(dose_t) + bump(neg_t) + bump(std_t) + bump(sneg_t),
                                "donor cryptate to every well")
                added += vol
            ob.pause("detect", f"Lid or seal, {k['detect_minutes']} min at room temperature, then read "
                     f"HTRF 665/620 ({k['readout']}).", k["detect_minutes"], "room temperature", day=day2)
        else:  # barr
            reagent_add("detection", "detection", v["detection"],
                        [(t, v["cells"] + v["compound"]) for c in range(1, 13) for t in assay_targets(c)],
                        "detection working solution; no mixing in the well (kit p22)")
            ob.pause("detect", f"{k['detect_minutes']} min at room temperature, then read luminescence. "
                     "Do not shake the plate (kit p22).", k["detect_minutes"], "room temperature", day=day2)

        # assay plate map
        for c in range(1, 13):
            for off in ((0, 1) if cfg.fmt == "384" else (0,)):
                for ch in range(8):
                    w = L.well_name(plate_lw, ch, c, off)
                    if htrf and c == neg_col:
                        assay_map[w] = {"kind": "neg_control", "compound": "vehicle", "final_uM": 0.0}
                    else:
                        d = dil_map[f"{L.ROWS[ch]}{c}"]
                        kind = "vehicle" if c == 1 or d["role"] == "vehicle" else "dose"
                        assay_map[w] = {"kind": kind, **d, "tech_rep": off + 1}
        if htrf:
            for (lw_, c, off) in std_targets:
                for ch in range(8):
                    w = L.well_name(lw_ if lw_ != "plate96s" else "plate96", ch, c, off)
                    key = ("standards:" if lw_ == "plate96s" else "") + w
                    s = dil_map[f"{L.ROWS[ch]}12"]
                    assay_map[key] = {"kind": "standard", "compound": s["compound"],
                                      "final_nM": s["final_nM"]}
            for (lw_, c, off) in stdneg_targets:
                for ch in range(8):
                    w = L.well_name(lw_ if lw_ != "plate96s" else "plate96", ch, c, off)
                    key = ("standards:" if lw_ == "plate96s" else "") + w
                    assay_map[key] = {"kind": "std_neg_control", "compound": "buffer"}

    plan = {
        "schema": "flexbench.plan/1",
        "config": {**asdict(cfg), "compounds": [asdict(c) for c in cfg.compounds]},
        "assay": assay, "fmt": cfg.fmt, "pipette": cfg.pipette,
        "kit": {kk: k[kk] for kk in ("kit", "manual", "url", "readout", "plate") if kk in k},
        "kit_not_in_manual": k.get("not_in_manual", []),
        "target": target(assay),
        "volumes_uL": {**v, "final": final_vol, "scale_vs_384": scale},
        "dilution": {"fold": fold, "diluent_uL": D, "carry_uL": T, "top_col": top_col,
                     "prep_volume_uL": V_prep, "stock_uL": v_stock, "buffer_uL": v_buffer,
                     "dmso_working_pct": None if p_work is None else round(p_work * 100, 4),
                     "dmso_final_pct": None if p_work is None else round(p_work * 100 / factor, 4),
                     "compound_factor": factor},
        "plate_lw": plate_lw,
        # pause whose snapshot holds the concentration the cells see (Gi: after forskolin)
        "conc_snapshot": "forskolin" if assay == "camp_gi" else "stimulate",
        # dye run: an independent standard made by hand on a second clear plate, column 1
        "hand_standard": ([{"well": f"{L.ROWS[i]}1", "fraction_of_stock": cfg.dye_top_fraction / (2 ** i)}
                           for i in range(8)] if assay == "dye" else []),
        "rows": src_rows,
        "dilution_map": dil_map,
        "assay_map": assay_map,
        "reservoir": {},   # filled by finalize()
        "ops": ob.ops,
    }
    from .checks import finalize
    finalize(plan)
    return plan
