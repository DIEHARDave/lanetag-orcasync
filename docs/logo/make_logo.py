"""Generate the lanetag-orcasync logos from LaneTag's (the ESP32 Wi-Fi reader).

Usage: python make_logo.py LANETAG_LOGO_DIR Poppins-Bold.ttf OUTPUT_DIR

LANETAG_LOGO_DIR is LaneTag's docs/logo (lanetag-logo.svg, lanetag-mark.svg).
The OrcaSlicer plugin keeps LaneTag's spool and reader card. Each LaneTag
product has its own accent (LaneTag orange, LaneTag USB teal, the USB bridge
purple); OrcaSync's is rose. The ESP32 board at the cable end becomes a round
sync badge, linked to a Spoolman spool and an OrcaSlicer orca: the plugin ties
the tags, Spoolman and OrcaSlicer together. An "OrcaSync" tag sits under the
wordmark (LaneTag's canvas and wordmark size are kept, so the family logos
line up). The spool and orca glyphs are drawn here, not the projects' own
logos. The mark is LaneTag's spool with the badge and its two links; the tab
icon is the spool with a bigger badge only, so it reads at 20 px. The tag is
Poppins Bold (SIL OFL), converted to outlines like LaneTag's wordmark.
Needs fontTools.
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
GREY = "#c8d0d8"
SLATE = "#3a4e63"
SLATE_D = "#243241"
DARK_TEXT = "#eef2f6"
ROSE = "#e0407b"       # OrcaSync's accent
ROSE_D = "#a8285a"
# LaneTag's orange -> rose
ACCENT = {"#f28a1e": ROSE, "#c9650f": ROSE_D}
TITLE = "<title>LaneTag OrcaSync (lanetag-orcasync)</title>"


def f(v):
    s = "%.2f" % v
    s = s.rstrip("0").rstrip(".")
    return "0" if s == "-0" else s


def recolor(svg):
    for old, new in ACCENT.items():
        svg = svg.replace(old, new)
    return svg


def disc(cx, cy, r, fill, shadow):
    """A round badge with LaneTag's offset rim, like the spool's front flange."""
    return ('<circle cx="%s" cy="%s" r="%s" fill="%s" stroke="%s" stroke-width="3"/>\n'
            '<circle cx="%s" cy="%s" r="%s" fill="%s" stroke="%s" stroke-width="3"/>'
            % (f(cx + r * 0.1), f(cy + r * 0.07), f(r), shadow, INK, f(cx), f(cy), f(r), fill, INK))


def sync_badge(cx, cy, r, gid="sync-badge"):
    """Round badge with two chasing arrows, the usual "sync" sign."""
    ar, sw = r * 0.52, r * 0.17           # arrow arc radius and stroke
    head_l, head_w = r * 0.30, r * 0.22   # arrowhead length and half width
    o = ['<g id="%s">' % gid, disc(cx, cy, r, ROSE, ROSE_D)]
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


def spool_glyph(cx, cy, r):
    """Spoolman: a spool seen from the front, flange, filament ring and hub."""
    s = r / 100.0
    o = ['<g id="spoolman-glyph" transform="translate(%s %s) scale(%s)">' % (f(cx), f(cy), f(s))]
    o.append('<circle r="86" fill="%s" stroke="%s" stroke-width="7"/>' % (SLATE, INK))
    o.append('<circle r="68" fill="%s" stroke="%s" stroke-width="6"/>' % (ROSE, INK))
    for rr in (58, 48):
        o.append('<circle r="%d" fill="none" stroke="%s" stroke-width="4"/>' % (rr, ROSE_D))
    o.append('<circle r="36" fill="%s" stroke="%s" stroke-width="6"/>' % (SLATE, INK))
    o.append('<circle r="13" fill="%s"/>' % INK)
    o.append("</g>")
    return "\n".join(o)


def orca_glyph(cx, cy, r):
    """OrcaSlicer: an orca seen from the side, black with its white eye patch and belly."""
    s = r / 100.0
    # A blunt round head, a tall dorsal fin and big white markings tell an orca from a shark.
    body = ("M-84 4C-86-18-62-34-24-34C10-34 44-26 64-12C70-8 74-4 76 0"
            "C60 12 30 26-10 28C-48 30-82 24-84 4Z")
    fin = "M-10-32C-8-58-2-78 8-92C14-68 20-48 28-28Z"
    tail = "M62-10C72-26 84-38 96-42C94-24 90-10 86-2C92 6 96 22 98 36C86 28 74 14 62 4Z"
    flipper = "M-34 20C-40 36-34 48-20 52C-16 40-16 28-22 20Z"
    belly = "M-80 12C-62 24-30 30 8 22C-8 32-32 38-54 34C-68 30-78 22-80 12Z"
    patch = "M-60-12C-54-24-34-26-22-16C-32-6-52-2-60-12Z"
    o = ['<g id="orca-glyph" transform="translate(%s %s) scale(%s)">' % (f(cx), f(cy), f(s))]
    for d in (fin, tail, body, flipper):
        o.append('<path d="%s" fill="%s" stroke="%s" stroke-width="5" stroke-linejoin="round"/>' % (d, INK, INK))
    o.append('<path d="%s" fill="%s"/>' % (belly, WHITE))
    o.append('<path d="%s" fill="%s"/>' % (patch, WHITE))
    o.append("</g>")
    return "\n".join(o)


def link(x0, y0, x1, y1):
    """A short cable from the sync badge to a node, in LaneTag's cable style."""
    d = "M%s %sL%s %s" % (f(x0), f(y0), f(x1), f(y1))
    return ('<path d="%s" stroke="%s" stroke-width="10" stroke-linecap="round" fill="none"/>'
            '<path d="%s" stroke="%s" stroke-width="5" stroke-linecap="round" fill="none"/>' % (d, INK, d, GREY))


def node(cx, cy, r, glyph, gid):
    return '<g id="%s">\n%s\n%s\n</g>' % (gid, disc(cx, cy, r, WHITE, GREY), glyph(cx, cy, r * 0.78))


def hub(bx, by, br, nodes):
    """The sync badge with its links to Spoolman and OrcaSlicer; nodes: (cx, cy, r) for each."""
    (sx, sy, sr), (ox, oy, orr) = nodes
    o = ['<g id="sync-hub">', link(bx, by, sx, sy), link(bx, by, ox, oy),
         node(sx, sy, sr, spool_glyph, "spoolman-node"), node(ox, oy, orr, orca_glyph, "orca-node"),
         sync_badge(bx, by, br), "</g>"]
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
    """Rose tag under the wordmark, right-aligned with its ink (lanetag-nfc's tag, recolored)."""
    size, pad_x, h, gap = 40, 16, 56, 18
    _, _, x1, y1 = wordmark_ink()
    _, w = text_path(word, 0, 0, size, WHITE, "word-tag")
    tw = w + 2 * pad_x
    x, top = x1 - tw, y1 + gap
    glyphs, _ = text_path(word, x + pad_x, top + h / 2 + 0.35 * size, size, WHITE, "word-" + word.lower())
    rect = '<rect x="%s" y="%s" width="%s" height="%d" rx="12" fill="%s"/>' % (f(x), f(top), f(tw), h, ROSE)
    return '<g id="%s-tag">\n%s\n%s\n</g>' % (word.lower(), rect, glyphs)


def lockup(src_svg, lane_color):
    svg = recolor(src_svg)
    d = re.search(r'<g id="cable".*?<path d="([^"]+)"', svg, re.S).group(1)
    nums = [float(v) for v in re.findall(r"-?\d+(?:\.\d+)?", d)]
    ax, ay = nums[-2], nums[-1]           # the cable's free end
    bx, by = ax + 18, ay + 38             # about where LaneTag's ESP32 board sat
    badge = hub(bx, by, 38, [(bx - 56, by + 66, 30), (bx + 74, by + 70, 30)])
    svg, n = re.subn(r'<g id="esp32".*?\n</g>\n', badge + "\n", svg, count=1, flags=re.S)
    if not n:
        raise SystemExit("no esp32 group in " + SRC)
    svg = re.sub(r'(<path id="word-lane" fill=")[^"]+', r"\g<1>" + lane_color, svg)
    svg = svg.replace("<title>LaneTag</title>", TITLE)
    return svg.replace("</svg>", tag("OrcaSync") + "\n</svg>")


src = open(os.path.join(SRC, "lanetag-logo.svg"), encoding="utf-8").read()
for name, lane in (("lanetag-orcasync-logo.svg", SLATE_D), ("lanetag-orcasync-logo-dark.svg", DARK_TEXT)):
    open(os.path.join(OUT, name), "w", encoding="utf-8", newline="\n").write(lockup(src, lane))

src_mark = recolor(open(os.path.join(SRC, "lanetag-mark.svg"), encoding="utf-8").read())
src_mark = src_mark.replace("<title>LaneTag</title>", TITLE)
the_mark = src_mark.replace("</svg>", hub(300, 300, 54, [(206, 362, 30), (358, 212, 30)]) + "\n</svg>")
open(os.path.join(OUT, "lanetag-orcasync-mark.svg"), "w", encoding="utf-8", newline="\n").write(the_mark)
# Tab icon: the spool with a bigger badge only, cropped, so the sync sign still reads at 20-24 px.
icon = src_mark.replace("</svg>", sync_badge(292, 286, 100) + "\n</svg>").replace(
    'viewBox="0 0 400 400" width="400" height="400"', 'viewBox="64 40 338 338" width="64" height="64"')
open(os.path.join(OUT, "lanetag-orcasync-icon.svg"), "w", encoding="utf-8", newline="\n").write(icon)
