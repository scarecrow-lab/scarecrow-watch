#!/usr/bin/env python3
"""
Scarecrow Watch — weekly bulletin image cards.

Two card types, both 1080x1350 (LinkedIn portrait), navy brand bg:
  ranking  — the 11 ASEAN states ranked by composite PREVENT risk score
  spotlight — one focus country: PREVENT 8-factor radar + factor bars + note

Scores come from data/assessments.json (composite = average of the 8 AIPG
PREVENT factor scores — the same number the dashboard shows). Used by the
weekly "Herald" bulletin so each LinkedIn post carries consistent on-brand
data images.

Usage:
  python3 bulletin_card.py --type ranking  --out rank.png --daterange "24-30 Nov 2026"
  python3 bulletin_card.py --type spotlight --focus Myanmar --out spot.png
  # --logo-color cream|gold  (default cream)

With --assess / --logo omitted it fetches them from the GitHub repo via `gh`.
"""
import argparse, datetime, io, math, os, subprocess
from PIL import Image, ImageDraw, ImageFont

REPO = "scarecrow-lab/scarecrow-watch"
FONTDIR = "/usr/share/fonts/truetype/dejavu"

NAVY  = (20, 24, 31)      # chip text / dark ink
# palette globals (set by apply_theme); defaults = dark theme
BG    = (20, 24, 31)      # navy #14181f
PANEL = (28, 34, 44)      # #1c222c
INK   = (233, 230, 223)   # cream #e9e6df
DIM   = (150, 160, 173)
GOLD  = (201, 154, 75)    # #c99a4b
LINE  = (51, 61, 75)      # #333d4b
GRID  = (60, 70, 84)      # radar rings / spokes
TRACK = (44, 52, 64)      # bar track
CHIP  = (20, 24, 31)      # chip label colour

THEMES = {
    "dark":  dict(BG=(20, 24, 31),  PANEL=(28, 34, 44),   INK=(233, 230, 223),
                  DIM=(150, 160, 173), LINE=(51, 61, 75),  GRID=(60, 70, 84),
                  TRACK=(44, 52, 64), CHIP=(20, 24, 31)),
    "light": dict(BG=(242, 239, 232), PANEL=(233, 228, 217), INK=(26, 30, 38),
                  DIM=(110, 104, 90),  LINE=(214, 206, 191), GRID=(206, 198, 182),
                  TRACK=(222, 215, 200), CHIP=(20, 24, 31)),
}

def apply_theme(name):
    g = globals()
    for k, v in THEMES[name].items():
        g[k] = v

SEV = {
    "SEVERE":   (176, 58, 46),
    "ELEVATED": (217, 132, 59),
    "MODERATE": (201, 154, 75),
    "LOW":      (78, 158, 120),
}
W, H, M = 1080, 1350, 72

def font(name, size):
    return ImageFont.truetype(os.path.join(FONTDIR, name), size)

_KICKER = None
def kicker_font(size=26, weight=800):
    """Montserrat ExtraBold (brand font, OFL) from assets/fonts; falls back to DejaVu Bold."""
    global _KICKER
    if _KICKER is None:
        local = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "assets", "fonts", "Montserrat.ttf")
        try:
            _KICKER = open(local, "rb").read() if os.path.exists(local) else gh_raw("assets/fonts/Montserrat.ttf")
        except Exception:
            _KICKER = b""
    if not _KICKER:
        return font("DejaVuSans-Bold.ttf", size)
    f = ImageFont.truetype(io.BytesIO(_KICKER), size)
    try:
        f.set_variation_by_axes([weight])
    except Exception:
        pass
    return f

def gh_raw(path):
    out = subprocess.run(
        ["gh", "api", "-H", "Accept: application/vnd.github.raw",
         f"repos/{REPO}/contents/{path}"], capture_output=True)
    if out.returncode != 0:
        raise RuntimeError(f"gh fetch failed for {path}: {out.stderr.decode()[:200]}")
    return out.stdout

def load_assess(p):
    import json
    data = open(p, "rb").read() if p and os.path.exists(p) else gh_raw("data/assessments.json")
    return json.loads(data)

def load_signal_counts():
    import json, collections
    try:
        d = json.loads(gh_raw("data/signals.json")) if not os.path.exists("data/signals.json") \
            else json.load(open("data/signals.json"))
        return collections.Counter(i.get("country") for i in d.get("items", [])), d.get("window_days")
    except Exception:
        return {}, None

def load_logo(p):
    raw = open(p, "rb").read() if p and os.path.exists(p) else gh_raw("assets/logo-icon.png")
    return Image.open(io.BytesIO(raw)).convert("RGBA")

def severity(s):
    if s >= 4.0: return "SEVERE"
    if s >= 3.0: return "ELEVATED"
    if s > 2.0:  return "MODERATE"
    return "LOW"

def composite(c):
    sc = [v for v in (c.get("scores") or {}).values() if isinstance(v, (int, float))]
    return round(sum(sc) / len(sc), 1) if sc else 0.0

def tint(logo, color):
    solid = Image.new("RGBA", logo.size, color + (255,))
    solid.putalpha(logo.split()[3])
    return solid

def watermark(img, logo, opacity=0.035, height=980):
    """Faint, half-visible Scarecrow mark behind the whole card (applied last, very low alpha)."""
    mk = logo.resize((round(logo.width * height / logo.height), height), Image.LANCZOS)
    a = mk.split()[3].point(lambda v: round(v * opacity))
    mk.putalpha(a)
    base = img.convert("RGBA")
    # centred on the right edge, so only the left half of the mark shows
    base.alpha_composite(mk, (W - mk.width // 2, (H - mk.height) // 2 + 60))
    return base.convert("RGB")

def chip_fg(sev):
    """White label on the red SEVERE chip; dark label on lighter chips for contrast."""
    return (255, 255, 255) if sev == "SEVERE" else CHIP

def rchip(d, xy, text, fnt, bg, fg, pad=(14, 7), r=8):
    x, y = xy
    w = d.textlength(text, font=fnt)
    asc, desc = fnt.getmetrics()
    box = (x, y, x + w + pad[0] * 2, y + (asc + desc) + pad[1] * 2)
    d.rounded_rectangle(box, radius=r, fill=bg)
    d.text((x + pad[0], y + pad[1] - 1), text, font=fnt, fill=fg)
    return box[2] - box[0]

def wrap(d, text, fnt, maxw):
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if d.textlength(t, font=fnt) <= maxw:
            cur = t
        else:
            if cur: lines.append(cur)
            cur = w
    if cur: lines.append(cur)
    return lines

def tracked(d, xy, text, fnt, fill, tracking):
    """Draw text with custom letter spacing (negative = tighter), one glyph at a time."""
    x, y = xy
    for i, ch in enumerate(text):
        d.text((x, y), ch, font=fnt, fill=fill)
        x += d.textlength(ch, font=fnt) + tracking

def header(img, d, logo_mark, kicker):
    mh = 86
    mk = logo_mark.resize((round(logo_mark.width * mh / logo_mark.height), mh), Image.LANCZOS)
    img.paste(mk, (M, 74), mk)
    wx = M + mk.width + 22
    d.text((wx, 78), "SCARECROW WATCH", font=font("DejaVuSans-Bold.ttf", 30), fill=INK)
    tracked(d, (wx, 120), kicker, kicker_font(26, 800), GOLD, 1.5)

# ---------------------------------------------------------------- ranking
def build_ranking(assess, logo_mark, daterange):
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img, "RGBA")
    header(img, d, logo_mark, "WEEKLY RISK SNAPSHOT")
    tracked(d, (M, 196), "ASEAN Atrocity Risk", font("DejaVuSerif-Bold.ttf", 52), INK, -1.5)
    d.text((M, 266), f"AIPG PREVENT framework  ·  {daterange}",
           font=font("DejaVuSans.ttf", 25), fill=DIM)
    d.line((M, 316, W - M, 316), fill=GOLD, width=2)

    rows = sorted(((c.get("name"), composite(c)) for c in assess.get("countries", [])),
                  key=lambda r: -r[1])
    f_name  = font("DejaVuSans-Bold.ttf", 37)
    f_chip  = font("DejaVuSans-Bold.ttf", 17)
    f_score = font("DejaVuSans-Bold.ttf", 46)
    y0, rh = 344, 72
    for i, (name, comp) in enumerate(rows):
        cy = y0 + i * rh
        sev = severity(comp); col = SEV[sev]
        if i % 2 == 0:
            d.rounded_rectangle((M - 16, cy - 2, W - M + 16, cy + rh - 10), radius=10, fill=PANEL)
        d.rounded_rectangle((M - 16, cy - 2, M - 10, cy + rh - 10), radius=3, fill=col)
        d.text((M + 6, cy + 6), name, font=f_name, fill=INK)
        sstr = f"{comp:.1f}"; sw = d.textlength(sstr, font=f_score)
        d.text((W - M - sw, cy + 2), sstr, font=f_score, fill=col)
        cw = d.textlength(sev, font=f_chip) + 28
        rchip(d, (W - M - sw - 24 - cw, cy + 16), sev, f_chip, col, chip_fg(sev))

    fy = y0 + len(rows) * rh + 14
    d.line((M, fy, W - M, fy), fill=LINE, width=1)
    d.text((M, fy + 20), "scarecrowwatch.org", font=font("DejaVuSans-Bold.ttf", 26), fill=GOLD)
    d.text((M, fy + 58), "Composite PREVENT risk score (0–5) across 11 ASEAN states.",
           font=font("DejaVuSans.ttf", 22), fill=DIM)
    d.text((M, fy + 86), "Independent · non-profit · open-source early-warning monitoring.",
           font=font("DejaVuSans.ttf", 22), fill=DIM)
    return img

# ---------------------------------------------------------------- spotlight
def build_spotlight(assess, focus, logo_mark, daterange):
    countries = {c["name"]: c for c in assess.get("countries", [])}
    if focus not in countries:            # default: highest composite
        focus = max(countries.values(), key=composite)["name"]
    c = countries[focus]
    factors = assess.get("factors", [])
    scores = c.get("scores", {})
    comp = composite(c); sev = severity(comp); col = SEV[sev]
    counts, window = load_signal_counts()
    nsig = counts.get(focus, 0)

    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img, "RGBA")
    header(img, d, logo_mark, "COUNTRY SPOTLIGHT")

    # title row
    d.text((M, 188), focus, font=font("DejaVuSerif-Bold.ttf", 54), fill=INK)
    sstr = f"{comp:.1f}"; f_score = font("DejaVuSans-Bold.ttf", 54)
    sw = d.textlength(sstr, font=f_score)
    d.text((W - M - sw, 190), sstr, font=f_score, fill=col)
    cw = d.textlength(sev, font=font("DejaVuSans-Bold.ttf", 18)) + 30
    rchip(d, (W - M - sw - 26 - cw, 206), sev, font("DejaVuSans-Bold.ttf", 18), col, chip_fg(sev), pad=(15, 8))

    # note (max 3 lines)
    note = c.get("note", "")
    ny = 262
    for ln in wrap(d, note, font("DejaVuSans.ttf", 24), W - 2 * M)[:3]:
        d.text((M, ny), ln, font=font("DejaVuSans.ttf", 24), fill=DIM); ny += 34
    d.line((M, 376, W - M, 376), fill=GOLD, width=2)

    # radar
    cx, cy, R = W // 2, 600, 188
    n = len(factors)
    ang = lambda i: -math.pi / 2 + i * 2 * math.pi / n
    def pt(i, val):
        r = R * val / 5.0
        return (cx + r * math.cos(ang(i)), cy + r * math.sin(ang(i)))
    for ring in range(1, 6):                       # grid rings
        poly = [pt(i, ring) for i in range(n)]
        d.polygon(poly, outline=GRID)
    for i in range(n):                             # spokes
        d.line((cx, cy, *pt(i, 5)), fill=GRID)
    data_poly = [pt(i, scores.get(factors[i]["key"], 0)) for i in range(n)]
    d.polygon(data_poly, fill=GOLD + (70,), outline=GOLD)
    for p in data_poly:
        d.ellipse((p[0]-4, p[1]-4, p[0]+4, p[1]+4), fill=GOLD)
    f_axis = font("DejaVuSans-Bold.ttf", 22)
    for i in range(n):                             # axis numbers
        lx, ly = pt(i, 5.0)
        lx += 16 * math.cos(ang(i)); ly += 16 * math.sin(ang(i))
        t = str(i + 1); tw = d.textlength(t, font=f_axis)
        d.text((lx - tw / 2, ly - 12), t, font=f_axis, fill=DIM)

    # factor bars: two columns of 4
    f_lbl = font("DejaVuSans.ttf", 23)
    f_num = font("DejaVuSans-Bold.ttf", 23)
    by0, brh = 848, 76
    colw = (W - 2 * M - 40) // 2
    for i, fac in enumerate(factors):
        coln, rown = divmod(i, 4)
        bx = M + coln * (colw + 40)
        byy = by0 + rown * brh
        val = scores.get(fac["key"], 0)
        bcol = SEV[severity(val)]
        d.text((bx, byy), f"{i+1}", font=f_num, fill=GOLD)
        label = fac["en"]
        while d.textlength(label, font=f_lbl) > colw - 78 and " " in label:
            label = label.rsplit(" ", 1)[0]
        d.text((bx + 30, byy), label, font=f_lbl, fill=INK)
        track = (bx + 30, byy + 36, bx + colw - 36, byy + 46)
        d.rounded_rectangle(track, radius=5, fill=TRACK)
        fillw = (track[2] - track[0]) * val / 5.0
        d.rounded_rectangle((track[0], track[1], track[0] + fillw, track[3]), radius=5, fill=bcol)
        d.text((bx + colw - 26, byy + 2), str(val), font=f_num, fill=bcol)

    # footer
    fy = 1198
    d.line((M, fy, W - M, fy), fill=LINE, width=1)
    d.text((M, fy + 20), "scarecrowwatch.org", font=font("DejaVuSans-Bold.ttf", 26), fill=GOLD)
    ctx = "AIPG PREVENT 8-factor profile (1 low – 5 severe)."
    if nsig:
        ctx += f"  Reviewed against {nsig} recent signals."
    d.text((M, fy + 58), ctx, font=font("DejaVuSans.ttf", 22), fill=DIM)
    d.text((M, fy + 86), "Independent · non-profit · open-source early-warning monitoring.",
           font=font("DejaVuSans.ttf", 22), fill=DIM)
    return img

def default_range():
    today = datetime.date.today(); start = today - datetime.timedelta(days=6)
    return (f"{start.day}–{today.day} {today:%b %Y}" if start.month == today.month
            else f"{start:%d %b}–{today:%d %b %Y}")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--type", choices=["ranking", "spotlight"], default="ranking")
    ap.add_argument("--focus")
    ap.add_argument("--assess"); ap.add_argument("--logo")
    ap.add_argument("--logo-color", choices=["cream", "gold"], default="cream")
    ap.add_argument("--theme", choices=["dark", "light"], default="dark")
    ap.add_argument("--out", default="bulletin_card.png")
    ap.add_argument("--daterange")
    ap.add_argument("--watermark-opacity", type=float, default=0.035)
    ap.add_argument("--no-watermark", action="store_true")
    a = ap.parse_args()
    apply_theme(a.theme)
    assess = load_assess(a.assess)
    mark = tint(load_logo(a.logo), GOLD if a.logo_color == "gold" else INK)
    dr = a.daterange or default_range()
    img = (build_spotlight(assess, a.focus or "", mark, dr) if a.type == "spotlight"
           else build_ranking(assess, mark, dr))
    if not a.no_watermark:
        img = watermark(img, tint(load_logo(a.logo), INK), a.watermark_opacity)
    img.save(a.out, "PNG")
    print("wrote", a.out, img.size)

if __name__ == "__main__":
    main()
