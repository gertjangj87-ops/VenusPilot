#!/usr/bin/env python3
"""Pure-Python SVG chart generator for the VenusPilot simulation report.

Zero external plotting dependencies (works out-of-the-box with Python stdlib only).
Every SVG uses an explicit light card canvas (`#ffffff` + subtle `#e2e8f0` border)
so charts render crisply on both GitHub Light Mode and GitHub Dark Mode.
"""

from __future__ import annotations

from html import escape
import math
from pathlib import Path
from typing import Any

FONT_FAMILY = '-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif'

# Colorblind-friendly palette
C_VP = "#2563eb"          # Deep blue (VenusPilot primary / Net)
C_VP_LIGHT = "#93c5fd"    # Light blue (VenusPilot Gross / secondary)
C_DUMB = "#64748b"        # Slate gray (Dumb self-consumption)
C_GREEN = "#059669"       # Emerald (PV / CHARGE / Positive)
C_GREEN_BG = "#d1fae5"    # Soft green tint
C_AMBER = "#d97706"       # Warm amber (DISCHARGE / evening / warning)
C_AMBER_BG = "#fef3c7"    # Soft amber tint
C_ROSE = "#e11d48"        # Rose red (Negative / loss / capex limit)
C_VIOLET = "#7c3aed"      # Violet (Unrestricted / SoC)
C_TEAL = "#0d9488"        # Teal (No PV / Grid arbitrage)
C_TEXT = "#0f172a"        # Primary dark slate text
C_MUTED = "#475569"       # Secondary label text
C_GRID = "#e2e8f0"        # Gridline / border
C_CARD = "#ffffff"        # Card background
C_SUBCARD = "#f8fafc"     # Subplot background


def _svg_open(width: int, height: int, title: str, subtitle: str = "") -> list[str]:
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" role="img" aria-label="{escape(title)}">',
        f"  <title>{escape(title)}</title>",
        "  <style>",
        f"    text {{ font-family: {FONT_FAMILY}; fill: {C_TEXT}; }}",
        f"    .title {{ font-size: 16px; font-weight: 700; fill: {C_TEXT}; }}",
        f"    .subtitle {{ font-size: 11.5px; fill: {C_MUTED}; }}",
        f"    .panel-title {{ font-size: 12.5px; font-weight: 700; fill: {C_TEXT}; }}",
        f"    .axis-label {{ font-size: 10.5px; fill: {C_MUTED}; }}",
        f"    .tick {{ font-size: 10px; fill: {C_MUTED}; }}",
        f"    .val {{ font-size: 9.5px; font-weight: 600; fill: {C_TEXT}; }}",
        f"    .legend {{ font-size: 10.5px; fill: {C_TEXT}; }}",
        "  </style>",
        f'  <rect x="0.5" y="0.5" width="{width - 1}" height="{height - 1}" rx="10" '
        f'fill="{C_CARD}" stroke="{C_GRID}" stroke-width="1"/>',
        f'  <text x="24" y="30" class="title">{escape(title)}</text>',
    ]
    if subtitle:
        out.append(f'  <text x="24" y="47" class="subtitle">{escape(subtitle)}</text>')
    return out


def _svg_close(lines: list[str]) -> str:
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def _nice_ticks(lo: float, hi: float, count: int = 5) -> list[float]:
    span = max(hi - lo, 1e-6)
    raw_step = span / max(1, count)
    mag = 10 ** int(f"{raw_step:e}".split("e")[1])
    norm = raw_step / mag
    if norm <= 1.0:
        step = 1.0 * mag
    elif norm <= 2.0:
        step = 2.0 * mag
    elif norm <= 2.5:
        step = 2.5 * mag
    elif norm <= 5.0:
        step = 5.0 * mag
    else:
        step = 10.0 * mag
    start = int(lo // step) * step
    ticks: list[float] = []
    v = start
    while v <= hi + step * 0.51:
        if v >= lo - 1e-9:
            ticks.append(round(v, 6))
        v += step
    if not ticks:
        ticks = [lo, hi]
    return ticks


def _map_y(val: float, y_min: float, y_max: float, top: float, bottom: float) -> float:
    frac = (val - y_min) / max(y_max - y_min, 1e-9)
    return bottom - frac * (bottom - top)


def _draw_legend(
    lines: list[str],
    items: list[tuple[str, str, str]],
    x_start: float,
    y: float,
) -> None:
    """Draw horizontal legend. Each item is `(label, color, kind)` where kind in {'rect', 'line', 'dot'}."""
    cx = x_start
    for label, color, kind in items:
        if kind == "line":
            lines.append(
                f'  <line x1="{cx:.1f}" y1="{y - 4:.1f}" x2="{cx + 16:.1f}" y2="{y - 4:.1f}" '
                f'stroke="{color}" stroke-width="2.5"/>'
            )
        elif kind == "dashed":
            lines.append(
                f'  <line x1="{cx:.1f}" y1="{y - 4:.1f}" x2="{cx + 16:.1f}" y2="{y - 4:.1f}" '
                f'stroke="{color}" stroke-width="2.2" stroke-dasharray="4,3"/>'
            )
        elif kind == "dot":
            lines.append(f'  <circle cx="{cx + 7:.1f}" cy="{y - 4:.1f}" r="4.5" fill="{color}"/>')
        else:
            lines.append(
                f'  <rect x="{cx:.1f}" y="{y - 10:.1f}" width="12" height="10" rx="2" fill="{color}"/>'
            )
        lines.append(f'  <text x="{cx + 20:.1f}" y="{y:.1f}" class="legend">{escape(label)}</text>')
        cx += 28 + len(label) * 6.2


# ---------------------------------------------------------------------------
# Chart 1: Realism Audit — Old Simulator vs Calibrated Simulator vs NL Data
# ---------------------------------------------------------------------------
def chart_realism_benchmark(
    *,
    cal_house_kwh: dict[str, float],
    cal_pv_monthly_kwh: dict[str, float],
    cal_epex_metrics: dict[str, float],
    out_path: Path,
) -> None:
    w, h = 960, 410
    lines = _svg_open(
        w,
        h,
        "Data Realism Audit — Old Simulator vs. Calibrated Dutch Model vs. Official Benchmarks",
        "Sources: Nibud / Milieu Centraal (2025–2026), PVGIS Netherlands (4 kWp South 35°), EPEX SPOT NL (2024–2025)",
    )
    _draw_legend(
        lines,
        [
            ("Old simulator (before fix)", C_ROSE, "rect"),
            ("New calibrated simulator", C_VP, "rect"),
            ("Dutch benchmark (Nibud / PVGIS / EPEX)", C_GREEN, "rect"),
        ],
        24,
        72,
    )

    # 3 side-by-side panels
    panels = [
        {
            "title": "A. Annual House Demand (kWh/yr, excl. EV)",
            "x": 24,
            "w": 292,
            "y_max": 5500.0,
            "unit": "",
            "groups": [
                ("1-Person", 4750.0, cal_house_kwh["1p"], 1700.0),
                ("2-Person", 4750.0, cal_house_kwh["2p"], 2550.0),
                ("4-Person", 4750.0, cal_house_kwh["4p"], 3750.0),
            ],
        },
        {
            "title": "B. Monthly PV Yield — 4 kWp South (kWh/mo)",
            "x": 334,
            "w": 292,
            "y_max": 820.0,
            "unit": "",
            "groups": [
                ("Jan", 59.0, cal_pv_monthly_kwh["winter"], 110.0),
                ("Apr", 382.0, cal_pv_monthly_kwh["spring"], 430.0),
                ("Jul", 757.0, cal_pv_monthly_kwh["summer"], 495.0),
                ("Oct", 192.0, cal_pv_monthly_kwh["autumn"], 240.0),
            ],
        },
        {
            "title": "C. EPEX Market Realism (NL Spot)",
            "x": 644,
            "w": 292,
            "y_max": 320.0,
            "unit": "",
            "groups": [
                ("Jan Sprd (ct)", 25.0, cal_epex_metrics["jan_spread_ct"], 13.0),
                ("Jul Sprd (ct)", 29.9, cal_epex_metrics["jul_spread_ct"], 16.0),
                ("Neg h/yr (÷3)", 296.0, cal_epex_metrics["neg_hours_yr"] / 3.0, 174.0),
            ],
        },
    ]

    top_y, bot_y = 114.0, 355.0
    for p in panels:
        px, pw = float(p["x"]), float(p["w"])
        lines.append(
            f'  <rect x="{px:.1f}" y="86" width="{pw:.1f}" height="304" rx="6" '
            f'fill="{C_SUBCARD}" stroke="{C_GRID}"/>'
        )
        lines.append(f'  <text x="{px + 10:.1f}" y="104" class="panel-title">{escape(p["title"])}</text>')

        plot_l = px + 44
        plot_r = px + pw - 12
        y_max = float(p["y_max"])
        for tick in _nice_ticks(0.0, y_max, 4):
            if tick > y_max * 1.02:
                continue
            ty = _map_y(tick, 0.0, y_max, top_y, bot_y)
            lines.append(
                f'  <line x1="{plot_l:.1f}" y1="{ty:.1f}" x2="{plot_r:.1f}" y2="{ty:.1f}" '
                f'stroke="{C_GRID}" stroke-width="1"/>'
            )
            lbl = f"{tick:.0f}"
            lines.append(
                f'  <text x="{plot_l - 6:.1f}" y="{ty + 3.5:.1f}" text-anchor="end" class="tick">{lbl}</text>'
            )

        groups = p["groups"]
        gw = (plot_r - plot_l) / len(groups)
        bw = min(18.0, (gw - 12) / 3.0)
        colors = (C_ROSE, C_VP, C_GREEN)
        for gi, (gname, v_old, v_new, v_bench) in enumerate(groups):
            gx = plot_l + gi * gw + (gw - 3 * bw - 4) / 2.0
            for bi, val in enumerate((v_old, v_new, v_bench)):
                bx = gx + bi * (bw + 2)
                by = _map_y(min(val, y_max), 0.0, y_max, top_y, bot_y)
                bh = max(1.0, bot_y - by)
                lines.append(
                    f'  <rect x="{bx:.1f}" y="{by:.1f}" width="{bw:.1f}" height="{bh:.1f}" '
                    f'rx="2" fill="{colors[bi]}"/>'
                )
            cx = plot_l + (gi + 0.5) * gw
            lines.append(
                f'  <text x="{cx:.1f}" y="{bot_y + 15:.1f}" text-anchor="middle" class="tick">{escape(gname)}</text>'
            )

    lines.append(
        '  <text x="936" y="401" text-anchor="end" class="tick">'
        "Note: Panel C shows negative hours/yr scaled ÷3 (so 174 = 522 h/yr; old summer run implied ~888 h/yr).</text>"
    )
    out_path.write_text(_svg_close(lines), encoding="utf-8")


# ---------------------------------------------------------------------------
# Chart 2: 2x3 Faceted Matrix (Households x Battery Setups x PV/No-PV)
# ---------------------------------------------------------------------------
def chart_household_battery_pv_matrix(
    matrix_rows: list[dict[str, Any]],
    out_path: Path,
) -> None:
    """2 rows (No PV / 4 kWp South PV) x 3 cols (1p / 2p / 4p) comparing 4 battery setups."""
    w, h = 960, 620
    lines = _svg_open(
        w,
        h,
        "Annual Savings Matrix — Households (1p / 2p / 4p) × Batteries (1–3 Units) × Solar PV",
        "Annualized from 4 seasonal blocks (Jan, Apr, Jul, Oct). Gross = cash bill savings; Net = after € 0.02/kWh wear.",
    )
    _draw_legend(
        lines,
        [
            ("VenusPilot Gross Cash (€/yr)", C_VP_LIGHT, "rect"),
            ("VenusPilot Net after Wear (€/yr)", C_VP, "rect"),
            ("Dumb 24/7 Net (€/yr)", C_DUMB, "dot"),
        ],
        24,
        72,
    )

    lookup = {(r["household"], r["pv_key"], r["battery_key"]): r for r in matrix_rows}
    households = [("1p", "1-Person (~1,710 kWh/yr)"), ("2p", "2-Person (~2,630 kWh/yr)"), ("4p", "4-Person (~3,900 kWh/yr)")]
    pv_rows = [("no_pv", "Without Solar PV (0 kWp)"), ("pv_4kwp_s", "With Solar PV (4 kWp South)")]
    batt_keys = [("1x_800w", "1×800W"), ("1x_2500w", "1×2.5kW"), ("2x_2500w", "2×5kW"), ("3x_2500w", "3×7.5kW")]

    all_vals = [
        v
        for r in matrix_rows
        if r["battery_key"] in {k for k, _ in batt_keys}
        for v in (r["gross_vp_yr"], r["net_vp_yr"], r["net_dumb_yr"])
    ]
    y_min = min(-40.0, math.floor(min(all_vals) / 50.0) * 50.0) if all_vals else -50.0
    y_max = max(350.0, math.ceil(max(all_vals) / 50.0) * 50.0 + 30.0) if all_vals else 500.0
    ticks = _nice_ticks(y_min, y_max, 5)

    col_w = 294.0
    row_h = 246.0
    gap_x = 15.0
    gap_y = 18.0
    start_x = 24.0
    start_y = 88.0

    for ri, (pv_key, pv_label) in enumerate(pv_rows):
        for ci, (hh_key, hh_label) in enumerate(households):
            px = start_x + ci * (col_w + gap_x)
            py = start_y + ri * (row_h + gap_y)
            lines.append(
                f'  <rect x="{px:.1f}" y="{py:.1f}" width="{col_w:.1f}" height="{row_h:.1f}" rx="6" '
                f'fill="{C_SUBCARD}" stroke="{C_GRID}"/>'
            )
            panel_hdr = f"{hh_label.split(' ')[0]} · {pv_label}"
            lines.append(f'  <text x="{px + 10:.1f}" y="{py + 18:.1f}" class="panel-title">{escape(panel_hdr)}</text>')

            plot_l = px + 44
            plot_r = px + col_w - 10
            plot_t = py + 32
            plot_b = py + row_h - 30

            for tick in ticks:
                if tick < y_min - 1e-6 or tick > y_max + 1e-6:
                    continue
                ty = _map_y(tick, y_min, y_max, plot_t, plot_b)
                stroke = "#94a3b8" if abs(tick) < 1e-6 else C_GRID
                sw = "1.3" if abs(tick) < 1e-6 else "1"
                lines.append(
                    f'  <line x1="{plot_l:.1f}" y1="{ty:.1f}" x2="{plot_r:.1f}" y2="{ty:.1f}" '
                    f'stroke="{stroke}" stroke-width="{sw}"/>'
                )
                lines.append(
                    f'  <text x="{plot_l - 5:.1f}" y="{ty + 3.5:.1f}" text-anchor="end" class="tick">€{tick:.0f}</text>'
                )

            y0 = _map_y(0.0, y_min, y_max, plot_t, plot_b)
            gw = (plot_r - plot_l) / len(batt_keys)
            bw = 17.0
            for bi, (bk, blbl) in enumerate(batt_keys):
                row = lookup.get((hh_key, pv_key, bk))
                if row is None:
                    continue
                gx = plot_l + bi * gw + (gw - 2 * bw - 3) / 2.0
                # Gross bar
                gv = row["gross_vp_yr"]
                gy = _map_y(gv, y_min, y_max, plot_t, plot_b)
                lines.append(
                    f'  <rect x="{gx:.1f}" y="{min(gy, y0):.1f}" width="{bw:.1f}" '
                    f'height="{max(1.5, abs(y0 - gy)):.1f}" rx="2" fill="{C_VP_LIGHT}"/>'
                )
                # Net bar
                nv = row["net_vp_yr"]
                ny = _map_y(nv, y_min, y_max, plot_t, plot_b)
                ncolor = C_VP if nv >= 0 else C_ROSE
                lines.append(
                    f'  <rect x="{gx + bw + 3:.1f}" y="{min(ny, y0):.1f}" width="{bw:.1f}" '
                    f'height="{max(1.5, abs(y0 - ny)):.1f}" rx="2" fill="{ncolor}"/>'
                )
                # Value label on top of gross bar
                lbl_y = min(gy, ny) - 4 if max(gv, nv) >= 0 else max(gy, ny) + 10
                lines.append(
                    f'  <text x="{gx + bw + 1.5:.1f}" y="{lbl_y:.1f}" text-anchor="middle" class="val">'
                    f'{nv:.0f}</text>'
                )
                # Dumb dot
                dv = row["net_dumb_yr"]
                dy = _map_y(dv, y_min, y_max, plot_t, plot_b)
                lines.append(
                    f'  <circle cx="{gx + bw + 1.5:.1f}" cy="{dy:.1f}" r="4" fill="{C_DUMB}" stroke="#ffffff" stroke-width="1"/>'
                )
                # X label
                lines.append(
                    f'  <text x="{plot_l + (bi + 0.5) * gw:.1f}" y="{plot_b + 14:.1f}" '
                    f'text-anchor="middle" class="tick">{escape(blbl)}</text>'
                )

    lines.append(
        f'  <text x="936" y="{h - 8}" text-anchor="end" class="tick">'
        "Bar labels show VenusPilot Net annual savings (€/yr). Gray dots show Dumb 24/7 self-consumption Net savings.</text>"
    )
    out_path.write_text(_svg_close(lines), encoding="utf-8")


# ---------------------------------------------------------------------------
# Chart 3: Battery Scaling (800W-Capped vs Unrestricted) & Simple Payback
# ---------------------------------------------------------------------------
def chart_battery_scaling_payback(
    scaling_rows_2p_pv: list[dict[str, Any]],
    scaling_rows_4p_pv: list[dict[str, Any]],
    scaling_rows_2p_nopv: list[dict[str, Any]],
    out_path: Path,
) -> None:
    w, h = 960, 440
    lines = _svg_open(
        w,
        h,
        "Battery Scaling & Investment Payback — 1, 2, and 3 Units (800 W-Capped vs. Unrestricted)",
        "Left: Annual Gross Cash Bill Savings (€/yr). Right: Simple Payback Years (CapEx ÷ Gross Cash Savings; 10-yr LFP reference).",
    )
    _draw_legend(
        lines,
        [
            ("2-Person + 4 kWp PV", C_VP, "rect"),
            ("4-Person + 4 kWp PV", C_GREEN, "rect"),
            ("2-Person No PV (Arbitrage Only)", C_AMBER, "rect"),
            ("10-year LFP Calendar-Life Reference", C_ROSE, "dashed"),
        ],
        24,
        72,
    )

    order = ["1x_800w", "1x_2500w", "2x_800w", "2x_2500w", "3x_800w", "3x_2500w"]
    short_labels = {
        "1x_800w": "1× 800W",
        "1x_2500w": "1× 2.5kW",
        "2x_800w": "2× 800W",
        "2x_2500w": "2× 2.5kW",
        "3x_800w": "3× 800W",
        "3x_2500w": "3× 2.5kW",
    }
    m2p = {r["battery_key"]: r for r in scaling_rows_2p_pv}
    m4p = {r["battery_key"]: r for r in scaling_rows_4p_pv}
    m2n = {r["battery_key"]: r for r in scaling_rows_2p_nopv}

    # Left panel: Gross cash savings €/yr
    lp_x, lp_w = 24.0, 448.0
    rp_x, rp_w = 488.0, 448.0
    top_y, bot_y = 116.0, 378.0

    for px, pw, ptitle in (
        (lp_x, lp_w, "A. Annual Gross Bill Savings (€/yr, Cash Flow)"),
        (rp_x, rp_w, "B. Simple Payback Period (Years, Lower = Better)"),
    ):
        lines.append(
            f'  <rect x="{px:.1f}" y="86" width="{pw:.1f}" height="328" rx="6" '
            f'fill="{C_SUBCARD}" stroke="{C_GRID}"/>'
        )
        lines.append(f'  <text x="{px + 12:.1f}" y="105" class="panel-title">{escape(ptitle)}</text>')

    # Panel A data
    all_gross = [
        r["gross_vp_yr"]
        for d in (m2p, m4p, m2n)
        for k, r in d.items()
        if k in order
    ]
    g_max = max(300.0, math.ceil(max(all_gross) / 50.0) * 50.0 + 40.0) if all_gross else 600.0
    pl_l, pl_r = lp_x + 48, lp_x + lp_w - 14
    for tick in _nice_ticks(0.0, g_max, 5):
        if tick > g_max * 1.01:
            continue
        ty = _map_y(tick, 0.0, g_max, top_y, bot_y)
        lines.append(f'  <line x1="{pl_l:.1f}" y1="{ty:.1f}" x2="{pl_r:.1f}" y2="{ty:.1f}" stroke="{C_GRID}"/>')
        lines.append(f'  <text x="{pl_l - 6:.1f}" y="{ty + 3.5:.1f}" text-anchor="end" class="tick">€{tick:.0f}</text>')

    gw = (pl_r - pl_l) / len(order)
    bw = 14.0
    for idx, bk in enumerate(order):
        gx = pl_l + idx * gw + (gw - 3 * bw - 4) / 2.0
        for si, (src, col) in enumerate(((m2p, C_VP), (m4p, C_GREEN), (m2n, C_AMBER))):
            row = src.get(bk)
            if not row:
                continue
            val = max(0.0, row["gross_vp_yr"])
            by = _map_y(val, 0.0, g_max, top_y, bot_y)
            lines.append(
                f'  <rect x="{gx + si * (bw + 2):.1f}" y="{by:.1f}" width="{bw:.1f}" '
                f'height="{max(1.5, bot_y - by):.1f}" rx="2" fill="{col}"/>'
            )
        lines.append(
            f'  <text x="{pl_l + (idx + 0.5) * gw:.1f}" y="{bot_y + 16:.1f}" '
            f'text-anchor="middle" class="tick">{short_labels[bk]}</text>'
        )

    # Panel B: Simple Payback Years (capped visually at 25 yrs for readability)
    pb_cap = 25.0
    pr_l, pr_r = rp_x + 44, rp_x + rp_w - 14
    for tick in [0.0, 5.0, 10.0, 15.0, 20.0, 25.0]:
        ty = _map_y(tick, 0.0, pb_cap, top_y, bot_y)
        lines.append(f'  <line x1="{pr_l:.1f}" y1="{ty:.1f}" x2="{pr_r:.1f}" y2="{ty:.1f}" stroke="{C_GRID}"/>')
        lbl = f"{tick:.0f}y" if tick < pb_cap else "25y+"
        lines.append(f'  <text x="{pr_l - 6:.1f}" y="{ty + 3.5:.1f}" text-anchor="end" class="tick">{lbl}</text>')

    # 10-year LFP calendar-life line
    y10 = _map_y(10.0, 0.0, pb_cap, top_y, bot_y)
    lines.append(
        f'  <line x1="{pr_l:.1f}" y1="{y10:.1f}" x2="{pr_r:.1f}" y2="{y10:.1f}" '
        f'stroke="{C_ROSE}" stroke-width="1.8" stroke-dasharray="5,4"/>'
    )
    lines.append(
        f'  <text x="{pr_r - 4:.1f}" y="{y10 - 5:.1f}" text-anchor="end" class="tick" fill="{C_ROSE}">10-yr LFP life</text>'
    )

    gw2 = (pr_r - pr_l) / len(order)
    for idx, bk in enumerate(order):
        gx = pr_l + idx * gw2 + (gw2 - 3 * bw - 4) / 2.0
        for si, (src, col) in enumerate(((m2p, C_VP), (m4p, C_GREEN), (m2n, C_AMBER))):
            row = src.get(bk)
            if not row:
                continue
            pb = row["payback_years"]
            vis_pb = pb_cap if (pb is None or pb > pb_cap) else pb
            by = _map_y(vis_pb, 0.0, pb_cap, top_y, bot_y)
            lines.append(
                f'  <rect x="{gx + si * (bw + 2):.1f}" y="{by:.1f}" width="{bw:.1f}" '
                f'height="{max(1.5, bot_y - by):.1f}" rx="2" fill="{col}" opacity="0.9"/>'
            )
            if pb is not None and pb <= pb_cap:
                lines.append(
                    f'  <text x="{gx + si * (bw + 2) + bw / 2:.1f}" y="{by - 3:.1f}" '
                    f'text-anchor="middle" style="font-size:8px;fill:{C_MUTED};">{pb:.1f}</text>'
                )
        lines.append(
            f'  <text x="{pr_l + (idx + 0.5) * gw2:.1f}" y="{bot_y + 16:.1f}" '
            f'text-anchor="middle" class="tick">{short_labels[bk]}</text>'
        )

    lines.append(
        f'  <text x="936" y="{h - 8}" text-anchor="end" class="tick">'
        "CapEx assumptions (NL 2026): 1×800W €1,050 · 1×2.5kW €1,450 · 2×800W €2,100 · 2×2.5kW €2,700 · 3×800W €3,150 · 3×2.5kW €3,900.</text>"
    )
    out_path.write_text(_svg_close(lines), encoding="utf-8")


# ---------------------------------------------------------------------------
# Chart 4: 4-Season Breakdown (Winter / Spring / Summer / Autumn)
# ---------------------------------------------------------------------------
def chart_seasonal_breakdown(
    seasons_pv: list[dict[str, Any]],
    seasons_nopv: list[dict[str, Any]],
    out_path: Path,
) -> None:
    w, h = 960, 415
    lines = _svg_open(
        w,
        h,
        "Seasonal Profile — Monthly Savings & Charging Source (2-Person Home, 1× 800 W)",
        "30-day equivalent values per season (Jan, Apr, Jul, Oct). Shows PV self-consumption dominance in Apr/Jul vs. grid arbitrage in Jan/Oct.",
    )
    _draw_legend(
        lines,
        [
            ("VenusPilot Net (€/mo)", C_VP, "rect"),
            ("Dumb 24/7 Net (€/mo)", C_DUMB, "rect"),
            ("PV Charged (kWh/mo)", C_GREEN, "rect"),
            ("Grid Charged (kWh/mo)", C_AMBER, "rect"),
        ],
        24,
        72,
    )

    top_y, bot_y = 116.0, 358.0
    panels = [
        (24.0, 294.0, "A. Net Savings — With 4 kWp PV (€/mo)", seasons_pv, "savings"),
        (333.0, 294.0, "B. Net Savings — Without PV (€/mo)", seasons_nopv, "savings"),
        (642.0, 294.0, "C. Monthly Energy Charged — 4 kWp PV", seasons_pv, "energy"),
    ]

    all_sav = [
        v
        for lst in (seasons_pv, seasons_nopv)
        for s in lst
        for v in (s["net_vp_mo"], s["net_dumb_mo"])
    ]
    s_min = min(-4.0, math.floor(min(all_sav) / 4.0) * 4.0) if all_sav else -4.0
    s_max = max(24.0, math.ceil(max(all_sav) / 4.0) * 4.0 + 2.0) if all_sav else 28.0
    all_e = [s["pv_chg_mo"] + s["grid_chg_mo"] for s in seasons_pv]
    e_max = max(120.0, math.ceil(max(all_e) / 25.0) * 25.0 + 15.0) if all_e else 160.0

    for px, pw, ptitle, data, kind in panels:
        lines.append(
            f'  <rect x="{px:.1f}" y="86" width="{pw:.1f}" height="304" rx="6" '
            f'fill="{C_SUBCARD}" stroke="{C_GRID}"/>'
        )
        lines.append(f'  <text x="{px + 10:.1f}" y="105" class="panel-title">{escape(ptitle)}</text>')
        pl_l, pl_r = px + 44, px + pw - 10
        y_lo = s_min if kind == "savings" else 0.0
        y_hi = s_max if kind == "savings" else e_max
        for tick in _nice_ticks(y_lo, y_hi, 5):
            if tick < y_lo - 1e-6 or tick > y_hi + 1e-6:
                continue
            ty = _map_y(tick, y_lo, y_hi, top_y, bot_y)
            stroke = "#94a3b8" if (kind == "savings" and abs(tick) < 1e-6) else C_GRID
            lines.append(f'  <line x1="{pl_l:.1f}" y1="{ty:.1f}" x2="{pl_r:.1f}" y2="{ty:.1f}" stroke="{stroke}"/>')
            lbl = f"€{tick:.0f}" if kind == "savings" else f"{tick:.0f}"
            lines.append(f'  <text x="{pl_l - 6:.1f}" y="{ty + 3.5:.1f}" text-anchor="end" class="tick">{lbl}</text>')

        y0 = _map_y(0.0, y_lo, y_hi, top_y, bot_y)
        gw = (pl_r - pl_l) / max(1, len(data))
        for i, item in enumerate(data):
            cx = pl_l + (i + 0.5) * gw
            if kind == "savings":
                bw = 20.0
                v_vp = item["net_vp_mo"]
                v_db = item["net_dumb_mo"]
                y_vp = _map_y(v_vp, y_lo, y_hi, top_y, bot_y)
                y_db = _map_y(v_db, y_lo, y_hi, top_y, bot_y)
                lines.append(
                    f'  <rect x="{cx - bw - 1.5:.1f}" y="{min(y_vp, y0):.1f}" width="{bw:.1f}" '
                    f'height="{max(1.5, abs(y0 - y_vp)):.1f}" rx="2" fill="{C_VP if v_vp >= 0 else C_ROSE}"/>'
                )
                lines.append(
                    f'  <rect x="{cx + 1.5:.1f}" y="{min(y_db, y0):.1f}" width="{bw:.1f}" '
                    f'height="{max(1.5, abs(y0 - y_db)):.1f}" rx="2" fill="{C_DUMB}"/>'
                )
                lbl_y = y_vp - 4 if v_vp >= 0 else y_vp + 11
                lines.append(
                    f'  <text x="{cx - bw / 2 - 1.5:.1f}" y="{lbl_y:.1f}" text-anchor="middle" class="val">'
                    f'{v_vp:.1f}</text>'
                )
            else:
                # Stacked PV + Grid kWh bar
                bw = 30.0
                pv_k = item["pv_chg_mo"]
                gr_k = item["grid_chg_mo"]
                y_pv = _map_y(pv_k, 0.0, y_hi, top_y, bot_y)
                y_tot = _map_y(pv_k + gr_k, 0.0, y_hi, top_y, bot_y)
                if pv_k > 0.1:
                    lines.append(
                        f'  <rect x="{cx - bw / 2:.1f}" y="{y_pv:.1f}" width="{bw:.1f}" '
                        f'height="{max(1.5, bot_y - y_pv):.1f}" rx="2" fill="{C_GREEN}"/>'
                    )
                if gr_k > 0.1:
                    lines.append(
                        f'  <rect x="{cx - bw / 2:.1f}" y="{y_tot:.1f}" width="{bw:.1f}" '
                        f'height="{max(1.5, y_pv - y_tot):.1f}" rx="2" fill="{C_AMBER}"/>'
                    )
                lines.append(
                    f'  <text x="{cx:.1f}" y="{y_tot - 4:.1f}" text-anchor="middle" class="val">'
                    f'{pv_k + gr_k:.0f} kWh</text>'
                )
            lines.append(
                f'  <text x="{cx:.1f}" y="{bot_y + 16:.1f}" text-anchor="middle" class="tick">'
                f'{escape(item["label"])}</text>'
            )

    out_path.write_text(_svg_close(lines), encoding="utf-8")


# ---------------------------------------------------------------------------
# Chart 5: Parameter Sensitivity Tornado Chart
# ---------------------------------------------------------------------------
def chart_parameter_sensitivity_tornado(
    baseline_net_yr: float,
    baseline_gross_yr: float,
    items: list[dict[str, Any]],
    out_path: Path,
) -> None:
    """Horizontal bar chart ranking all sensitivity parameters by delta €/yr vs baseline."""
    sorted_items = sorted(items, key=lambda x: abs(x["delta_net_yr"]), reverse=True)
    row_h = 26
    top_pad = 96
    bot_pad = 48
    h = top_pad + len(sorted_items) * row_h + bot_pad
    w = 960

    lines = _svg_open(
        w,
        h,
        "Parameter Sensitivity Analysis — Impact on Annual Net Savings (€/yr vs. Baseline)",
        f"Reference baseline: 2-Person Home + 4 kWp South PV + 1× 800 W Venus E 3.0 "
        f"(Net € {baseline_net_yr:.0f}/yr · Gross cash € {baseline_gross_yr:.0f}/yr).",
    )
    _draw_legend(
        lines,
        [
            ("Increases Net Savings vs. Baseline (+€/yr)", C_GREEN, "rect"),
            ("Decreases Net Savings vs. Baseline (-€/yr)", C_ROSE, "rect"),
        ],
        24,
        72,
    )

    label_x = 294.0
    plot_l = 306.0
    plot_r = 932.0
    deltas = [it["delta_net_yr"] for it in sorted_items]
    d_lo = min(-85.0, math.floor((min(deltas) - 52.0) / 25.0) * 25.0) if deltas else -100.0
    d_hi = max(125.0, math.ceil((max(deltas) + 55.0) / 25.0) * 25.0) if deltas else 150.0

    def map_x(v: float) -> float:
        return plot_l + (v - d_lo) / max(d_hi - d_lo, 1e-9) * (plot_r - plot_l)

    x0 = map_x(0.0)
    plot_b = top_pad + len(sorted_items) * row_h

    # Grid lines
    for tick in _nice_ticks(d_lo, d_hi, 6):
        if tick < d_lo - 1e-6 or tick > d_hi + 1e-6:
            continue
        tx = map_x(tick)
        stroke = "#64748b" if abs(tick) < 1e-6 else C_GRID
        sw = "1.5" if abs(tick) < 1e-6 else "1"
        lines.append(f'  <line x1="{tx:.1f}" y1="{top_pad - 6}" x2="{tx:.1f}" y2="{plot_b}" stroke="{stroke}" stroke-width="{sw}"/>')
        lines.append(f'  <text x="{tx:.1f}" y="{plot_b + 16}" text-anchor="middle" class="tick">{tick:+.0f} €</text>')

    for idx, it in enumerate(sorted_items):
        cy = top_pad + idx * row_h + row_h / 2.0
        if idx % 2 == 0:
            lines.append(
                f'  <rect x="20" y="{top_pad + idx * row_h}" width="{w - 40}" height="{row_h}" fill="#f8fafc" opacity="0.7"/>'
            )
        lines.append(
            f'  <text x="{label_x:.1f}" y="{cy + 3.5:.1f}" text-anchor="end" class="tick" '
            f'style="fill:{C_TEXT};font-weight:500;">{escape(it["label"])}</text>'
        )
        dv = it["delta_net_yr"]
        bx = map_x(dv)
        col = C_GREEN if dv >= 0 else C_ROSE
        bar_x = min(x0, bx)
        bar_w = max(2.0, abs(bx - x0))
        lines.append(
            f'  <rect x="{bar_x:.1f}" y="{cy - 8:.1f}" width="{bar_w:.1f}" height="16" rx="3" fill="{col}"/>'
        )
        val_txt = f"{dv:+.0f} €/yr (net €{it['net_vp_yr']:.0f})"
        if dv >= 0:
            lines.append(
                f'  <text x="{bx + 6:.1f}" y="{cy + 3.5:.1f}" class="val" style="fill:{C_TEXT};">{escape(val_txt)}</text>'
            )
        else:
            lines.append(
                f'  <text x="{bx - 6:.1f}" y="{cy + 3.5:.1f}" text-anchor="end" class="val" style="fill:{C_TEXT};">{escape(val_txt)}</text>'
            )

    lines.append(
        f'  <text x="936" y="{h - 10}" text-anchor="end" class="tick">'
        "Each bar varies one parameter vs. baseline (except Heat Pump rows, which use a 4-person home + 4 kWp PV).</text>"
    )
    out_path.write_text(_svg_close(lines), encoding="utf-8")


# ---------------------------------------------------------------------------
# Chart 6: High-Resolution 15-Minute Dual-Day Dispatch Trace
# ---------------------------------------------------------------------------
def chart_typical_24h_dispatch(
    winter_day_q: list[dict[str, Any]],
    summer_day_q: list[dict[str, Any]],
    out_path: Path,
) -> None:
    """Two stacked 24-hour 15-minute traces: Winter Arbitrage Day & Summer Solar/Negative Day."""
    w, h = 960, 620
    lines = _svg_open(
        w,
        h,
        "15-Minute Closed-Loop Dispatch Traces — Winter Arbitrage vs. Summer Solar & Negative EPEX",
        "Real VenusPilot LP decisions every 15 minutes (96 slots/day) with shaded mode bands, EPEX prices, power flows, and SoC.",
    )
    _draw_legend(
        lines,
        [
            ("CHARGE band", C_GREEN_BG, "rect"),
            ("DISCHARGE band", C_AMBER_BG, "rect"),
            ("EXPORT band", "#ede9fe", "rect"),
            ("Buy Price (€/kWh)", C_ROSE, "line"),
            ("PV Actual (kW)", C_GREEN, "line"),
            ("House Load (kW)", C_DUMB, "dashed"),
            ("Battery SoC (%)", C_VIOLET, "line"),
        ],
        24,
        72,
    )

    days_spec = [
        ("A. Cold Dunkelflaute Arbitrage Day (November — Cheap Grid Charge → Hold → Evening Peak Discharge)", winter_day_q, 92.0),
        ("B. Summer Solar & Negative-Price Day (July — Midday Negative Dip + PV Absorption → Evening Self-Consumption)", summer_day_q, 356.0),
    ]

    for title, qdata, top_box in days_spec:
        box_h = 246.0
        lines.append(
            f'  <rect x="24" y="{top_box:.1f}" width="912" height="{box_h:.1f}" rx="6" '
            f'fill="{C_SUBCARD}" stroke="{C_GRID}"/>'
        )
        lines.append(f'  <text x="36" y="{top_box + 19:.1f}" class="panel-title">{escape(title)}</text>')
        if not qdata:
            continue

        pl_l, pl_r = 72.0, 888.0
        # Sub-band 1: Price + Power (top 114px) | Sub-band 2: SoC % (bottom 58px)
        p_t, p_b = top_box + 32.0, top_box + 142.0
        s_t, s_b = top_box + 166.0, top_box + 222.0
        n = len(qdata)
        slot_w = (pl_r - pl_l) / max(1, n)

        # Shaded mode bands across full height
        for idx, q in enumerate(qdata):
            mode = q["mode"]
            if mode == "CHARGE":
                fill = C_GREEN_BG
            elif mode == "DISCHARGE":
                fill = C_AMBER_BG
            elif mode == "EXPORT":
                fill = "#ede9fe"
            elif mode == "EV_PAUSE":
                fill = "#fee2e2"
            else:
                continue
            rx = pl_l + idx * slot_w
            lines.append(
                f'  <rect x="{rx:.2f}" y="{p_t:.1f}" width="{slot_w + 0.4:.2f}" height="{s_b - p_t:.1f}" '
                f'fill="{fill}" opacity="0.65"/>'
            )

        # Price axis (left) & Power axis (right)
        max_buy = max(0.45, max(q["buy"] for q in qdata) * 1.12)
        min_buy = min(0.0, min(q["buy"] for q in qdata) - 0.04)
        max_kw = max(2.5, max(max(q["pv_w"], q["load_w"]) for q in qdata) / 1000.0 * 1.15)

        for frac in (0.0, 0.5, 1.0):
            ty = p_b - frac * (p_b - p_t)
            lines.append(f'  <line x1="{pl_l:.1f}" y1="{ty:.1f}" x2="{pl_r:.1f}" y2="{ty:.1f}" stroke="{C_GRID}"/>')
            pv_val = min_buy + frac * (max_buy - min_buy)
            kw_val = frac * max_kw
            lines.append(
                f'  <text x="{pl_l - 6:.1f}" y="{ty + 3.5:.1f}" text-anchor="end" class="tick" style="fill:{C_ROSE};">€{pv_val:.2f}</text>'
            )
            lines.append(
                f'  <text x="{pl_r + 6:.1f}" y="{ty + 3.5:.1f}" class="tick" style="fill:{C_GREEN};">{kw_val:.1f} kW</text>'
            )

        # SoC gridlines (12%, 50%, 100%)
        for soc_t in (12.0, 50.0, 100.0):
            ty = _map_y(soc_t, 0.0, 100.0, s_t, s_b)
            lines.append(f'  <line x1="{pl_l:.1f}" y1="{ty:.1f}" x2="{pl_r:.1f}" y2="{ty:.1f}" stroke="{C_GRID}"/>')
            lines.append(
                f'  <text x="{pl_l - 6:.1f}" y="{ty + 3.5:.1f}" text-anchor="end" class="tick" style="fill:{C_VIOLET};">{soc_t:.0f}%</text>'
            )

        # Hour ticks along bottom
        for hr in range(0, 25, 3):
            hx = pl_l + (hr / 24.0) * (pl_r - pl_l)
            lines.append(f'  <line x1="{hx:.1f}" y1="{p_t:.1f}" x2="{hx:.1f}" y2="{s_b:.1f}" stroke="{C_GRID}" stroke-dasharray="2,3"/>')
            lines.append(f'  <text x="{hx:.1f}" y="{s_b + 14:.1f}" text-anchor="middle" class="tick">{hr:02d}:00</text>')

        # Polylines: Buy price, PV kW, House load kW, SoC %
        pts_buy = []
        pts_pv = []
        pts_load = []
        pts_soc = []
        for idx, q in enumerate(qdata):
            cx = pl_l + (idx + 0.5) * slot_w
            pts_buy.append(f"{cx:.1f},{_map_y(q['buy'], min_buy, max_buy, p_t, p_b):.1f}")
            pts_pv.append(f"{cx:.1f},{_map_y(q['pv_w'] / 1000.0, 0.0, max_kw, p_t, p_b):.1f}")
            pts_load.append(f"{cx:.1f},{_map_y(q['load_w'] / 1000.0, 0.0, max_kw, p_t, p_b):.1f}")
            pts_soc.append(f"{cx:.1f},{_map_y(q['soc'], 0.0, 100.0, s_t, s_b):.1f}")

        lines.append(f'  <polyline fill="none" stroke="{C_GREEN}" stroke-width="2" points="{" ".join(pts_pv)}"/>')
        lines.append(
            f'  <polyline fill="none" stroke="{C_DUMB}" stroke-width="1.6" stroke-dasharray="4,3" points="{" ".join(pts_load)}"/>'
        )
        lines.append(f'  <polyline fill="none" stroke="{C_ROSE}" stroke-width="2.2" points="{" ".join(pts_buy)}"/>')
        # Filled area under SoC curve
        area_pts = f"{pl_l:.1f},{s_b:.1f} " + " ".join(pts_soc) + f" {pl_r:.1f},{s_b:.1f}"
        lines.append(f'  <polygon fill="{C_VIOLET}" opacity="0.14" points="{area_pts}"/>')
        lines.append(f'  <polyline fill="none" stroke="{C_VIOLET}" stroke-width="2.2" points="{" ".join(pts_soc)}"/>')

    out_path.write_text(_svg_close(lines), encoding="utf-8")
