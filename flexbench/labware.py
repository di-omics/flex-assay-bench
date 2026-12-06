"""Labware, deck slots and well geometry.

Geometry is copied from the Opentrons labware definitions shipped with the
opentrons 10.1.0 package (opentrons_shared_data, schema 2). Each physical item
on the bench is a stand-in until Labware Position Check and a measured custom
definition say otherwise; `stand_in_for` names what we will really put down.
"""
from __future__ import annotations

import math

LABWARE = {
    "plate96": {
        "load_name": "corning_96_wellplate_360ul_flat",
        "rows": 8, "cols": 12, "depth": 10.668, "area_mm2": math.pi * (6.858 / 2) ** 2,
        "max_ul": 360.0,
        "stand_in_for": "white solid 96-well TC plate (kit plate or Corning 3917); clear Weysat "
                        "plates for the dye run",
        "dye_run": "clear Weysat 96-well plates",
    },
    "plate384": {
        "load_name": "corning_384_wellplate_112ul_flat",
        "rows": 16, "cols": 24, "depth": 11.43, "area_mm2": 3.632 * 3.632,
        "max_ul": 112.0,
        "stand_in_for": "384-well low volume white plate (e.g. Greiner 784075); a measured "
                        "custom definition is needed before biology",
    },
    "deep96": {
        "load_name": "nest_96_wellplate_2ml_deep",
        "rows": 8, "cols": 12, "depth": 38.05, "area_mm2": 8.2 * 8.2,
        "max_ul": 2000.0,
        "stand_in_for": "PEKYBIO 2 mL round U-bottom deep-well plate (in hand)",
        "dye_run": "PEKYBIO 2 mL round U-bottom deep-well plate",
    },
    "pcr96": {
        "load_name": "nest_96_wellplate_100ul_pcr_full_skirt",
        "rows": 8, "cols": 12, "depth": 14.78, "area_mm2": math.pi * (5.34 / 2) ** 2,
        "max_ul": 100.0,
        "stand_in_for": "NEST full-skirt PCR plate holding compound stocks",
    },
    "res12": {
        "load_name": "nest_12_reservoir_15ml",
        "rows": 1, "cols": 12, "depth": 26.85, "area_mm2": 8.35 * 71.25,
        "max_ul": 15000.0,
        "stand_in_for": "NEST 12-well reservoir, 15 mL",
    },
}

# the HTRF standards plate (96-well format) is a second copy of plate96 in slot B3
LABWARE["plate96s"] = dict(LABWARE["plate96"], stand_in_for="second white 96-well plate for the "
                           "HTRF standard curve")

TIPS = {
    "t50": {"load_name": "opentrons_flex_96_filtertiprack_50ul", "max_ul": 50.0},
    "t200": {"load_name": "opentrons_flex_96_filtertiprack_200ul", "max_ul": 200.0},
    "t1000": {"load_name": "opentrons_flex_96_filtertiprack_1000ul", "max_ul": 1000.0},
}

PIPETTES = {
    # min/max are what the Opentrons 10.1.0 simulator reports (6 Dec 2026)
    "p1000": {"load_name": "flex_8channel_1000", "min_ul": 5.0, "max_ul": 1000.0,
              "tips": ["t50", "t200", "t1000"]},
    "p50": {"load_name": "flex_8channel_50", "min_ul": 1.0, "max_ul": 50.0,
            "low_volume_min_ul": 0.5, "low_volume_max_ul": 30.0, "tips": ["t50"]},
}

# Explicit flow rates (uL/s) per tip size. Opentrons' simulator reports 716 uL/s
# for the 8-channel 1000 uL pipette whatever the tip, which is far too fast for
# 5 uL. These are starting points to tune at the bench, set on every stroke.
FLOW = {
    "t50": {"aspirate": 25.0, "dispense": 50.0},
    "t200": {"aspirate": 80.0, "dispense": 120.0},
    "t1000": {"aspirate": 300.0, "dispense": 400.0},
    "cells": {"aspirate": 40.0, "dispense": 40.0},
}

# Deck: slot -> role. Trash in A3. Tip racks fill the TIP_SLOTS in order.
DECK = {
    "source": "D1",      # compound intermediate stocks, column 1
    "reservoir": "D2",
    "dilution": "C2",
    "assay": "B2",
    "standards": "B3",   # HTRF in 96-well format only
    "read": "B2",        # dye run: the clear read plate sits where the assay plate would
}
TIP_SLOTS = ["A1", "A2", "B1", "C1", "C3", "D3"]
TRASH_SLOT = "A3"

ROWS = "ABCDEFGHIJKLMNOP"


def liquid_height_mm(lw: str, volume_ul: float) -> float:
    """Flat-bottom estimate: volume over well area. Good enough for dispense heights."""
    return max(0.0, volume_ul) / LABWARE[lw]["area_mm2"]


def well_name(lw: str, channel: int, col: int, off: int = 0) -> str:
    """Well that channel `channel` (0 = rear, A1 nozzle) reaches when the 8-channel
    is sent to column `col` (1-based) with row offset `off` (384 only)."""
    if lw == "res12":
        return f"A{col}"
    if LABWARE[lw]["rows"] == 16:
        return f"{ROWS[2 * channel + off]}{col}"
    return f"{ROWS[channel]}{col}"


def target_well(lw: str, col: int, off: int = 0) -> str:
    """The well the 8-channel is addressed to (its A1 nozzle) in the Opentrons API."""
    if lw == "res12":
        return f"A{col}"
    return f"{ROWS[off]}{col}"


def well_key(w: str) -> tuple:
    """Sort key for well names in plate order: A1, A2, ..., A10 (not A1, A10, A2). Keeps a "prefix:" if any."""
    prefix, _, name = w.rpartition(":")
    row, col = name[:1], name[1:]
    return (prefix, row, int(col)) if col.isdigit() else (prefix, name, 0)
