#!/usr/bin/env python3
"""Render Figure 1 (1200x630 hero + OG social card) from committed results.json.

Panel (a): Prefill step-1 vocabulary logit drift vs. batch size B (log2 axis,
           B=2..128) in head-scale bfloat16 ulps, showing all 8 prompt curves,
           the 8-prompt maximum, and the 8-prompt mean against the 8.0-ulp
           preregistered threshold (A) and 2.0-ulp dense step-1 ceiling (B).
Panel (b): Flipped B=1 top-two candidate margins at observed divergence onsets
           vs. batch size B in top-candidate bfloat16 ulps, showing individual
           diverging cells, the per-batch maximum, and the per-batch median
           against the 8.0-ulp threshold (A) and 4.0-ulp dense margin ceiling (C).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
FONT_PATH = ROOT / "fonts" / "hanken-grotesk.woff2"
RESULTS_PATH = HERE / "results.json"
SLUG = "2026-11-28-moe-routing-amplification"
OUT_PATH = ROOT / "images" / f"{SLUG}-hero.png"

W, H = 1200, 630
CREAM = (245, 242, 234)          # #f5f2ea
PANEL_BG = (251, 250, 246)       # #fbfaf6
INK = (26, 29, 43)               # #1a1d2b
GRID = (214, 209, 198)
MUTED_LINE = (186, 191, 207)
LIFTED_INDIGO = (112, 140, 214)
DEEP_INDIGO = (47, 65, 122)      # #2f417a
SLATE_DASH = (110, 115, 132)

BATCHES = [2, 3, 4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128]
XTICKS = [2, 4, 8, 16, 32, 64, 128]
YTICKS = [0, 2, 4, 6, 8, 10]


def x_map(b: float, x0: int, x1: int) -> int:
    pad = 24
    lo = math.log2(2.0)
    hi = math.log2(128.0)
    frac = (math.log2(b) - lo) / (hi - lo)
    return int(round((x0 + pad) + frac * ((x1 - x0) - 2 * pad)))


def draw_rotated_ylabel(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    rx: int,
    y0: int,
    y1: int,
) -> None:
    tb = draw.textbbox((0, 0), text, font=font)
    lw = tb[2] - tb[0] + 8
    lh = tb[3] - tb[1] + 8
    txt_img = Image.new("RGBA", (lw, lh), (0, 0, 0, 0))
    txt_draw = ImageDraw.Draw(txt_img)
    txt_draw.text((4 - tb[0], 4 - tb[1]), text, fill=(*INK, 255), font=font)
    rot_img = txt_img.rotate(90, expand=True)
    ry = (y0 + y1) // 2 - rot_img.height // 2
    draw._image.paste(rot_img, (rx, ry), rot_img)


def draw_dashed_hline(
    draw: ImageDraw.ImageDraw,
    x0: int,
    x1: int,
    y: int,
    color: tuple[int, int, int],
) -> None:
    cx = x0
    while cx < x1:
        draw.line([(cx, y), (min(cx + 10, x1), y)], fill=color, width=2)
        cx += 18


def draw_polyline_markers(
    draw: ImageDraw.ImageDraw,
    pts: list[tuple[int, int]],
    color: tuple[int, int, int],
    width: int,
    radius: int,
    square: bool = False,
) -> None:
    if len(pts) >= 2:
        draw.line(pts, fill=color, width=width)
    for px, py in pts:
        if radius > 0:
            if square:
                draw.rectangle(
                    [px - radius, py - radius, px + radius, py + radius],
                    fill=color,
                    outline=INK,
                    width=1,
                )
            else:
                draw.ellipse(
                    [px - radius, py - radius, px + radius, py + radius],
                    fill=color,
                    outline=INK,
                    width=1,
                )


def draw_legend_two_row(
    draw: ImageDraw.ImageDraw,
    font: ImageFont.FreeTypeFont,
    x_right: int,
    y_top: int,
    top_label: str,
    bot_label: str,
) -> None:
    tb1 = draw.textbbox((0, 0), top_label, font=font)
    tb2 = draw.textbbox((0, 0), bot_label, font=font)
    box_w = max(tb1[2] - tb1[0], tb2[2] - tb2[0]) + 68
    box_h = 84
    lx0 = x_right - box_w
    ly0 = y_top
    draw.rectangle([lx0, ly0, x_right, ly0 + box_h], fill=PANEL_BG, outline=GRID, width=2)

    r1y = ly0 + 23
    draw.line([(lx0 + 12, r1y), (lx0 + 42, r1y)], fill=LIFTED_INDIGO, width=3)
    draw.ellipse([lx0 + 22, r1y - 5, lx0 + 32, r1y + 5], fill=LIFTED_INDIGO, outline=INK, width=1)
    draw.text((lx0 + 52, r1y - (tb1[3] - tb1[1]) // 2 - tb1[1]), top_label, fill=INK, font=font)

    r2y = ly0 + 61
    draw.line([(lx0 + 12, r2y), (lx0 + 42, r2y)], fill=DEEP_INDIGO, width=4)
    draw.rectangle([lx0 + 22, r2y - 5, lx0 + 32, r2y + 5], fill=DEEP_INDIGO, outline=INK, width=1)
    draw.text((lx0 + 52, r2y - (tb2[3] - tb2[1]) // 2 - tb2[1]), bot_label, fill=INK, font=font)


def render_image() -> Image.Image:
    res = json.loads(RESULTS_PATH.read_text(encoding="utf-8"))
    font_32 = ImageFont.truetype(str(FONT_PATH), size=32)

    img = Image.new("RGB", (W, H), CREAM)
    draw = ImageDraw.Draw(img)

    xlab = "batch size B"
    tb_x = draw.textbbox((0, 0), xlab, font=font_32)
    ymax = 11.8

    def draw_rule_callout(cx: int, cy: int, letter: str) -> None:
        tb = draw.textbbox((0, 0), letter, font=font_32)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        px = cx - tw // 2
        py = cy - th // 2
        draw.rectangle([px - 6, py - 3, px + tw + 6, py + th + 3], fill=PANEL_BG)
        draw.text((px - tb[0], py - tb[1]), letter, fill=INK, font=font_32)

    # --- Panel (a): Step-1 prefill drift (bf16 ulps) vs batch size B ---
    ax0, ay0, ax1, ay1 = 124, 36, 576, 518
    draw.rectangle([ax0, ay0, ax1, ay1], fill=PANEL_BG)

    def ya_px(val: float) -> int:
        return int(round(ay1 - (val / ymax) * (ay1 - ay0)))

    for tick in YTICKS:
        yp = ya_px(float(tick))
        if tick > 0:
            draw.line([(ax0, yp), (ax1, yp)], fill=GRID, width=2)
        draw.line([(ax0 - 7, yp), (ax0, yp)], fill=INK, width=2)
        lbl = str(tick)
        tb = draw.textbbox((0, 0), lbl, font=font_32)
        draw.text(
            (ax0 - 13 - (tb[2] - tb[0]), yp - (tb[3] - tb[1]) // 2 - tb[1]),
            lbl,
            fill=INK,
            font=font_32,
        )

    # Reference lines: A = 8.0 ulps (preregistered gate), B = 2.0 ulps (dense step-1 ceiling)
    draw_dashed_hline(draw, ax0, ax1, ya_px(8.0), SLATE_DASH)
    draw_dashed_hline(draw, ax0, ax1, ya_px(2.0), SLATE_DASH)

    for pdata in res["prompts"].values():
        pts = [
            (x_map(b, ax0, ax1), ya_px(float(pdata["batches"][str(b)]["step1_logit_diff_ulp_vs_b1"])))
            for b in BATCHES
        ]
        draw.line(pts, fill=MUTED_LINE, width=2)

    max_s1_pts = [
        (x_map(b, ax0, ax1), ya_px(float(res["batch_size_curve"][str(b)]["max_step1_logit_diff_ulp"])))
        for b in BATCHES
    ]
    mean_s1_pts = [
        (x_map(b, ax0, ax1), ya_px(float(res["batch_size_curve"][str(b)]["mean_step1_logit_diff_ulp"])))
        for b in BATCHES
    ]
    draw_polyline_markers(draw, max_s1_pts, LIFTED_INDIGO, width=3, radius=5, square=False)
    draw_polyline_markers(draw, mean_s1_pts, DEEP_INDIGO, width=4, radius=6, square=True)

    # Callout letters A (8.0 ulps) and B (2.0 ulps) centered on dashed rules in open spans
    draw_rule_callout(x_map(78.0, ax0, ax1), ya_px(8.0), "A")
    draw_rule_callout(x_map(2.45, ax0, ax1), ya_px(2.0), "B")

    for bt in XTICKS:
        xp = x_map(bt, ax0, ax1)
        draw.line([(xp, ay1), (xp, ay1 + 7)], fill=INK, width=2)
        lbl = str(bt)
        tb = draw.textbbox((0, 0), lbl, font=font_32)
        draw.text((xp - (tb[2] - tb[0]) // 2, ay1 + 10 - tb[1]), lbl, fill=INK, font=font_32)

    draw.text(
        ((ax0 + ax1) // 2 - (tb_x[2] - tb_x[0]) // 2, ay1 + 54 - tb_x[1]),
        xlab,
        fill=INK,
        font=font_32,
    )
    draw_rotated_ylabel(draw, "step-1 drift (ulps)", font_32, ax0 - 98, ay0, ay1)

    draw.line([(ax0, ay0), (ax0, ay1)], fill=INK, width=3)
    draw.line([(ax0, ay1), (ax1, ay1)], fill=INK, width=3)
    draw.text((ax0 + 14, ay0 + 6), "(a)", fill=INK, font=font_32)
    draw_legend_two_row(draw, font_32, ax1 - 10, ay0 + 8, "max", "mean")

    # --- Panel (b): Flipped B=1 margin (bf16 ulps) vs batch size B ---
    bx0, by0, bx1, by1 = 724, 36, 1176, 518
    draw.rectangle([bx0, by0, bx1, by1], fill=PANEL_BG)

    def yb_px(val: float) -> int:
        return int(round(by1 - (val / ymax) * (by1 - by0)))

    for tick in YTICKS:
        yp = yb_px(float(tick))
        if tick > 0:
            draw.line([(bx0, yp), (bx1, yp)], fill=GRID, width=2)
        draw.line([(bx0 - 7, yp), (bx0, yp)], fill=INK, width=2)
        lbl = str(tick)
        tb = draw.textbbox((0, 0), lbl, font=font_32)
        draw.text(
            (bx0 - 13 - (tb[2] - tb[0]), yp - (tb[3] - tb[1]) // 2 - tb[1]),
            lbl,
            fill=INK,
            font=font_32,
        )

    # Reference lines: A = 8.0 ulps (preregistered gate), C = 4.0 ulps (dense margin ceiling)
    draw_dashed_hline(draw, bx0, bx1, yb_px(8.0), SLATE_DASH)
    draw_dashed_hline(draw, bx0, bx1, yb_px(4.0), SLATE_DASH)

    # Individual diverging (prompt, B) points in muted slate
    max_m_pts = []
    med_m_pts = []
    for b in BATCHES:
        b_str = str(b)
        xp = x_map(b, bx0, bx1)
        vals = []
        for pdata in res["prompts"].values():
            bd = pdata["batches"][b_str]
            if bd["diverged"]:
                v = float(bd["b1_margin_ulp_at_onset"])
                vals.append(v)
                yp = yb_px(v)
                draw.ellipse([xp - 4, yp - 4, xp + 4, yp + 4], fill=MUTED_LINE)
        max_m_pts.append((xp, yb_px(max(vals))))
        med_m_pts.append((xp, yb_px(float(statistics.median(vals)))))

    draw_polyline_markers(draw, max_m_pts, LIFTED_INDIGO, width=3, radius=5, square=False)
    draw_polyline_markers(draw, med_m_pts, DEEP_INDIGO, width=4, radius=6, square=True)

    draw_rule_callout(x_map(3.2, bx0, bx1), yb_px(8.0), "A")
    draw_rule_callout(x_map(3.2, bx0, bx1), yb_px(4.0), "C")

    for bt in XTICKS:
        xp = x_map(bt, bx0, bx1)
        draw.line([(xp, by1), (xp, by1 + 7)], fill=INK, width=2)
        lbl = str(bt)
        tb = draw.textbbox((0, 0), lbl, font=font_32)
        draw.text((xp - (tb[2] - tb[0]) // 2, by1 + 10 - tb[1]), lbl, fill=INK, font=font_32)

    draw.text(
        ((bx0 + bx1) // 2 - (tb_x[2] - tb_x[0]) // 2, by1 + 54 - tb_x[1]),
        xlab,
        fill=INK,
        font=font_32,
    )
    draw_rotated_ylabel(draw, "flipped margin (ulps)", font_32, bx0 - 98, by0, by1)

    draw.line([(bx0, by0), (bx0, by1)], fill=INK, width=3)
    draw.line([(bx0, by1), (bx1, by1)], fill=INK, width=3)
    draw.text((bx0 + 14, by0 + 6), "(b)", fill=INK, font=font_32)
    draw_legend_two_row(draw, font_32, bx1 - 10, by0 + 8, "max", "median")

    return img


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()

    img = render_image()
    if args.check:
        if not OUT_PATH.is_file():
            print(f"{OUT_PATH} is missing", file=sys.stderr)
            return 1
        tmp = Path("/tmp/moe_div_hero_check.png")
        img.save(tmp, format="PNG")
        same = (
            hashlib.sha256(tmp.read_bytes()).hexdigest()
            == hashlib.sha256(OUT_PATH.read_bytes()).hexdigest()
        )
        tmp.unlink(missing_ok=True)
        if not same:
            print(f"{OUT_PATH} does not match canonical regeneration", file=sys.stderr)
            return 1
        print(f"{OUT_PATH.name} matches canonical regeneration (1200x630)")
        return 0

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    img.save(OUT_PATH, format="PNG")
    print(f"wrote {OUT_PATH.relative_to(ROOT)} ({img.size[0]}x{img.size[1]})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
