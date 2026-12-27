"""Arithmetic for OrcaSlicer's flow ratio and tolerance tests, with what their labels mean."""

# note: OrcaSlicer 2.5 flow ratio tests: pass 1 squares are -20..+20 in steps of 5, pass 2 0..-9 in 1s
FLOW_PASSES = {"pass1": range(-20, 21, 5), "pass2": range(0, -10, -1)}
# note: the tolerance test (right-click the plate > Add Handy Model > Orca Tolerance Test) has
# hexagonal holes whose labels are the clearance per side for its 6 mm hex key
TOLERANCE_LABELS = (0.0, 0.05, 0.1, 0.2, 0.3, 0.4)
KEY_MM = 6.0


def flow(current: float, modifier: float, test: str = "") -> str:
    """New flow ratio from the best-looking square of a flow ratio pass."""
    if test in FLOW_PASSES and modifier not in FLOW_PASSES[test]:
        steps = list(FLOW_PASSES[test])
        return f"refused: {test} squares are {steps[0]} to {steps[-1]}; {modifier:g} isn't one of them"
    new = current * (100 + modifier) / 100
    sign = "-" if modifier < 0 else "+"
    out = (
        f"new flow ratio = {current:g} × (100 {sign} {abs(modifier):g}) / 100 = {new:.3f}\n"
        "Set it as the filament's flow ratio (Filament settings > Flow ratio) and save the preset; "
        "OrcaSlicer doesn't ask for the result."
    )
    if test == "pass1":
        out += "\nNext: pass 2 with that flow ratio, for the fine step."
    return out


NONE_FIT = -1.0


def tolerance(smallest_fit: float, current_comp: float = 0.0) -> str:
    """Hole compensation from the smallest tolerance-test hole the 6 mm key goes into
    (NONE_FIT when it goes into none of them)."""
    holes = ", ".join(f"{x:g} = {KEY_MM + 2 * x:.2f} mm" for x in TOLERANCE_LABELS)
    head = f"Labels are clearance per side for the {KEY_MM:g} mm hex key; holes across flats: {holes}."
    if smallest_fit == NONE_FIT:
        top = TOLERANCE_LABELS[-1]
        return (
            f"{head}\nThe key doesn't fit even the {top:g} hole: holes print more than {top:g} mm per side "
            f"too small at compensation {current_comp:g}. First check the key itself and that the flow "
            f"ratio is calibrated; then raise hole compensation to about {current_comp + top:g} and "
            "test again."
        )
    if smallest_fit not in TOLERANCE_LABELS:
        return (
            f"refused: the labels are {', '.join(f'{x:g}' for x in TOLERANCE_LABELS)}"
            f" (or {NONE_FIT:g} when the key fits none)"
        )
    if smallest_fit == 0:
        return (
            f"{head}\nThe key fits even the 0 hole, so holes are big enough at hole compensation "
            f"{current_comp:g}. If it is loose there, lower the compensation by 0.05 and test again."
        )
    below = TOLERANCE_LABELS[TOLERANCE_LABELS.index(smallest_fit) - 1]
    lo, hi = current_comp + below, current_comp + smallest_fit
    snug = (
        "\nThat is already a snug sliding fit, so changing it is optional."
        if smallest_fit <= TOLERANCE_LABELS[1]
        else ""
    )
    return (
        f"{head}\nFits {smallest_fit:g} but not {below:g}: holes print about {below:g}–{smallest_fit:g} mm "
        f"per side too small at compensation {current_comp:g}.\n"
        f"Set hole compensation (Quality > Precision > X-Y hole compensation) to about {(lo + hi) / 2:.3g} "
        f"(between {lo:g} and {hi:g}; higher is looser), save the print preset, and reprint the test: "
        "the key should then fit the 0 or 0.05 hole." + snug
    )
