"""Order units a catalogue product can be sold in.

The voice layer used to guess the pack in several places, and some paths
(quantity updates, "और जोड़ो", corrections) never checked it, so a strip
tablet could be ordered in boxes or a bottle in strips. OrderService now
enforces these rules on every add and every unit change, whichever path
called it.

Unknown packs return None: they are allowed and logged, never blocked, until
a rule here (or an allowed_units column in the catalogue) covers them.
Run scripts/audit_pack_units.py against the catalogue to see every row.

Place this file at app/services/pack_rules.py.
"""
from __future__ import annotations

import re

from app.core.enums import OrderUnit

# "112MG BOTT 100'S" is one bottle of 100 tablets; eye/ear drops are bottles.
_BOTTLE = re.compile(r"(?<![A-Za-z])(?:BOTT|BOTTLE|DROPS?)(?![A-Za-z])", re.IGNORECASE)
_BOX = re.compile(r"(?<![A-Za-z])BOX(?:ES)?(?![A-Za-z])", re.IGNORECASE)
# Balm, cream, gel: counted in pieces only.
_PIECE = re.compile(r"(?<!\w)(?:balm|cream|gel|oint|ointment|tube)(?!\w)", re.IGNORECASE)
# Oil, lotion, spray: a bottle, or a piece as callers often say.
_BOTTLE_OR_PIECE = re.compile(r"(?<!\w)(?:oil|lotion|spray)(?!\w)", re.IGNORECASE)
_LIQUID = re.compile(r"(?<!\w)(?:syp|syrup|susp|suspension|liquid)(?!\w)", re.IGNORECASE)
_ONLY_VOLUME = re.compile(r"^\s*\d+(?:\.\d+)?\s*ML\s*$", re.IGNORECASE)  # SAFI "100ML"
# "15'S", "10 S", "1*S": a strip of tablets.
_TABLET_STRIP = re.compile(r"(?<!\w)\d+\s*['*]?\s*s(?!\w)", re.IGNORECASE)


def allowed_units(
    name: str, description: str | None, *, loose_tablets: bool = False
) -> frozenset[OrderUnit] | None:
    """The units this product may be ordered in, or None when the pack is unknown.

    A strip tablet is ordered in strips; bottles, creams and oils may also
    come by the box (a carton the pharmacy ships). loose_tablets=True also
    allows single tablets.
    """
    desc = description or ""
    both = f"{name} {desc}"
    if _BOTTLE.search(desc):
        return frozenset({OrderUnit.BOTTLE, OrderUnit.BOX})
    if _BOX.search(desc):
        return frozenset({OrderUnit.BOX})
    if _PIECE.search(both):
        return frozenset({OrderUnit.UNIT, OrderUnit.BOX})
    if _BOTTLE_OR_PIECE.search(both):
        return frozenset({OrderUnit.BOTTLE, OrderUnit.UNIT, OrderUnit.BOX})
    if _LIQUID.search(both) or _ONLY_VOLUME.match(desc):
        return frozenset({OrderUnit.BOTTLE, OrderUnit.BOX})
    if _TABLET_STRIP.search(desc):
        if loose_tablets:
            return frozenset({OrderUnit.STRIP, OrderUnit.TABLET})
        return frozenset({OrderUnit.STRIP})
    return None