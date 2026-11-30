"""Generate the lanetag-orcasync logos from LaneTag's (the ESP32 Wi-Fi reader).

Usage: python make_logo.py LANETAG_LOGO_DIR Poppins-Bold.ttf OUTPUT_DIR

LANETAG_LOGO_DIR is LaneTag's docs/logo (lanetag-logo.svg, lanetag-mark.svg).
The OrcaSlicer plugin keeps LaneTag's spool, reader card and orange accent;
the ESP32 board at the cable end becomes a round sync badge in OrcaSlicer's
green, and an "OrcaSync" tag sits under the wordmark (LaneTag's canvas and
wordmark size are kept, so the family logos line up, as lanetag-nfc's do).
The mark is LaneTag's spool with the sync badge on its lower right; it is
also the plugin's tab icon. The tag is Poppins Bold (SIL OFL), converted to
outlines like LaneTag's wordmark. Needs fontTools.
"""
import math
import os
import re
import sys

from fontTools.pens.boundsPen import BoundsPen
from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont

SRC, FONT, OUT = sys.argv[1], sys.argv[2], sys.argv[3]

INK = "#1b2632"
WHITE = "#ffffff"
SLATE_D = "#243241"
DARK_TEXT = "#eef2f6"
ORCA = "#009688"       # OrcaSlicer's green
ORCA_D = "#00695c"
TITLE = "<title>LaneTag OrcaSync (lanetag-orcasync)</title>"


def f(v):
    s = "%.2f" % v
    s = s.rstrip("0").rstrip(".")
    return "0" if s == "-0" else s


def sync_badge(cx, cy, r, gid="sync-badge"):
    """Round badge with two chasing arrows, the usual "sync" sign."""
    ar, sw = r * 0.52, r * 0.17           # arrow arc radius and stroke
    head_l, head_w = r * 0.30, r * 0.22   # arrowhead length and half width
    o = ['<g id="%s">' % gid,
         '<circle cx="%s" cy="%s" r="%s" fill="%s" stroke="%s" stroke-width="3"/>'
         % (f(cx + r * 0.08), f(cy + r * 0.06), f(r), ORCA_D, INK),
         '<circle cx="%s" cy="%s" r="%s" fill="%s" stroke="%s" stroke-width="3"/>' % (f(cx), f(cy), f(r), ORCA, INK)]
    for start in (-165, 15):              # top arc, then bottom arc (degrees, y down)
        a0, a1 = math.radians(start), math.radians(start + 125)
        p0 = (cx + ar * math.cos(a0), cy + ar * math.sin(a0))
        p1 = (cx + ar * math.cos(a1), cy + ar * math.sin(a1))
        o.append('<path d="M%s %sA%s %s 0 0 1 %s %s" fill="none" stroke="%s" stroke-width="%s" stroke-linecap="round"/>'
                 % (f(p0[0]), f(p0[1]), f(ar), f(ar), f(p1[0]), f(p1[1]), WHITE, f(sw)))
        t = (-math.sin(a1), math.cos(a1))  # direction of travel at the arc's end
        n = (math.cos(a1), math.sin(a1))
        tip = (p1[0] + t[0] * head_l, p1[1] + t[1] * head_l)
        b1 = (p1[0] + n[0] * head_w - t[0] * 2, p1[1] + n[1] * head_w - t[1] * 2)
        b2 = (p1[0] - n[0] * head_w - t[0] * 2, p1[1] - n[1] * head_w - t[1] * 2)
        o.append('<path d="M%s %sL%s %sL%s %sZ" fill="%s" stroke="%s" stroke-width="%s" stroke-linejoin="round"/>'
                 % (f(tip[0]), f(tip[1]), f(b1[0]), f(b1[1]), f(b2[0]), f(b2[1]), WHITE, WHITE, f(sw * 0.35)))
    o.append("</g>")
    return "\n".join(o)


def text_path(text, x, baseline, size, color, path_id, tracking=0.02):
    """text in Poppins Bold as one outlined path; returns (svg, width)."""
    font = TTFont(FONT)
    gs, cmap = font.getGlyphSet(), font.getBestCmap()
    s = size / font["head"].unitsPerEm
    px, ds = x, []
    for ch in text:
        pen = SVGPathPen(gs, ntos=f)
        gs[cmap[ord(ch)]].draw(TransformPen(pen, (s, 0, 0, -s, px, baseline)))
        ds.append(pen.getCommands())
        px += gs[cmap[ord(ch)]].width * s + tracking * size
    return '<path id="%s" fill="%s" d="%s"/>' % (path_id, color, "".join(ds)), px - x - tracking * size


def wordmark_ink():
    """Ink box of LaneTag's wordmark (LaneTag make_logo.py: x 444, baseline 244, size 128, tracking -0.01)."""
    font = TTFont(FONT)
    gs, cmap = font.getGlyphSet(), font.getBestCmap()
    s = 128 / font["head"].unitsPerEm
    pen_x, box = 444, None
    for ch in "LaneTag":
        g = gs[cmap[ord(ch)]]
        bp = BoundsPen(gs)
        g.draw(TransformPen(bp, (s, 0, 0, -s, pen_x, 244)))
        if bp.bounds:
            b = bp.bounds
            box = b if box is None else (min(box[0], b[0]), min(box[1], b[1]), max(box[2], b[2]), max(box[3], b[3]))
        pen_x += g.width * s - 0.01 * 128
    return box


def tag(word):
    """Green tag under the wordmark, right-aligned with its ink (lanetag-nfc's tag, recolored)."""
    size, pad_x, h, gap = 40, 16, 56, 18
    _, _, x1, y1 = wordmark_ink()
    _, w = text_path(word, 0, 0, size, WHITE, "word-tag")
    tw = w + 2 * pad_x
    x, top = x1 - tw, y1 + gap
    glyphs, _ = text_path(word, x + pad_x, top + h / 2 + 0.35 * size, size, WHITE, "word-" + word.lower())
    rect = '<rect x="%s" y="%s" width="%s" height="%d" rx="12" fill="%s"/>' % (f(x), f(top), f(tw), h, ORCA)
    return '<g id="%s-tag">\n%s\n%s\n</g>' % (word.lower(), rect, glyphs)


def lockup(src_svg, lane_color):
    svg = src_svg
    d = re.search(r'<g id="cable".*?<path d="([^"]+)"', svg, re.S).group(1)
    nums = [float(v) for v in re.findall(r"-?\d+(?:\.\d+)?", d)]
    ax, ay = nums[-2], nums[-1]           # the cable's free end
    badge = sync_badge(ax + 22, ay + 44, 46)
    svg, n = re.subn(r'<g id="esp32".*?\n</g>\n', badge + "\n", svg, count=1, flags=re.S)
    if not n:
        raise SystemExit("no esp32 group in " + SRC)
    svg = re.sub(r'(<path id="word-lane" fill=")[^"]+', r"\g<1>" + lane_color, svg)
    svg = svg.replace("<title>LaneTag</title>", TITLE)
    return svg.replace("</svg>", tag("OrcaSync") + "\n</svg>")


def mark(src_svg, cx=318, cy=318, r=64):
    svg = src_svg.replace("<title>LaneTag</title>", TITLE)
    return svg.replace("</svg>", sync_badge(cx, cy, r, "sync-badge") + "\n</svg>")


src = open(os.path.join(SRC, "lanetag-logo.svg"), encoding="utf-8").read()
for name, lane in (("lanetag-orcasync-logo.svg", SLATE_D), ("lanetag-orcasync-logo-dark.svg", DARK_TEXT)):
    open(os.path.join(OUT, name), "w", encoding="utf-8", newline="\n").write(lockup(src, lane))
src_mark = open(os.path.join(SRC, "lanetag-mark.svg"), encoding="utf-8").read()
open(os.path.join(OUT, "lanetag-orcasync-mark.svg"), "w", encoding="utf-8", newline="\n").write(mark(src_mark))
# Tab icon: a bigger badge and a crop to the spool, so the sync sign still reads at 20-24 px.
icon = mark(src_mark, 292, 286, 100).replace('viewBox="0 0 400 400" width="400" height="400"',
                                             'viewBox="64 40 338 338" width="64" height="64"')
open(os.path.join(OUT, "lanetag-orcasync-icon.svg"), "w", encoding="utf-8", newline="\n").write(icon)
