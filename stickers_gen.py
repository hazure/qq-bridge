"""Seed sticker generation (code-drawn, no binary assets in repo).

The 12 cat reaction stickers used to ship as PNG files under
stickers/, but binary blobs cannot go through the GitHub connector
push path (non-UTF-8).  Instead the repo keeps only
stickers/index.json and this module draws the same 360x360 cat
faces with PIL on first use into state/stickers-seed/ (state/ is
shared across auto-updates, so generation happens once).

Drawing is deliberately simple geometry: background, ears, face,
cheeks, per-mood eyes/mouth/extras and a text label.  If no CJK
font is available on the host the label is skipped rather than
rendered as tofu boxes; the face still carries the mood.
"""
from pathlib import Path

# id -> (background, label, eyes, mouth, extra)
# eyes: happy/line/dot/wide/sleepy/angry/confused/laugh
# mouth: open/flat/o/small/sad/grin/eat
# extra: none/sweat/shock/zzz/thumb/heart/vein/question/bowl/moon
SEED_STICKERS = {
    "happy": ("#fdf3c9", "开心喵", "happy", "open", "none"),
    "speechless": ("#e8eef5", "无语", "line", "flat", "sweat"),
    "shock": ("#fde8e8", "震惊", "wide", "o", "shock"),
    "sleepy": ("#e6e2f5", "困了", "sleepy", "small", "zzz"),
    "like": ("#e2f5e4", "点赞", "happy", "grin", "thumb"),
    "hug": ("#fdeaf2", "抱抱", "happy", "small", "heart"),
    "angry": ("#fde3d8", "生气", "angry", "sad", "vein"),
    "confused": ("#e8f3fd", "疑惑", "confused", "small", "question"),
    "eat": ("#fdf0d8", "干饭", "happy", "eat", "bowl"),
    "night": ("#dde3f5", "晚安", "sleepy", "small", "moon"),
    "laugh": ("#fdf3c9", "笑死", "laugh", "open", "none"),
    "ok": ("#e2f5e4", "收到", "dot", "grin", "thumb"),
}

_FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
)

INK = "#2b3a4a"
PINK = "#f7a8b8"
CHEEK = "#f9b8c4"


def _font(size):
    from PIL import ImageFont
    for path in _FONT_CANDIDATES:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return None


def _draw_eyes(d, kind):
    w = 7
    if kind in ("happy", "laugh"):
        d.arc([105, 118, 155, 168], 180, 360, fill=INK, width=w)
        d.arc([205, 118, 255, 168], 180, 360, fill=INK, width=w)
    elif kind == "line":
        d.line([108, 145, 152, 145], fill=INK, width=w)
        d.line([208, 145, 252, 145], fill=INK, width=w)
    elif kind == "wide":
        for cx in (130, 230):
            d.ellipse([cx - 20, 118, cx + 20, 162],
                      fill="white", outline=INK, width=5)
            d.ellipse([cx - 7, 132, cx + 7, 148], fill=INK)
    elif kind == "sleepy":
        d.arc([105, 108, 155, 158], 0, 180, fill=INK, width=w)
        d.arc([205, 108, 255, 158], 0, 180, fill=INK, width=w)
    elif kind == "angry":
        d.line([105, 122, 155, 146], fill=INK, width=w)
        d.line([255, 122, 205, 146], fill=INK, width=w)
        d.ellipse([122, 150, 138, 166], fill=INK)
        d.ellipse([222, 150, 238, 166], fill=INK)
    elif kind == "confused":
        d.ellipse([122, 132, 138, 148], fill=INK)
        d.arc([205, 118, 255, 168], 180, 360, fill=INK, width=w)
    else:  # dot
        d.ellipse([120, 130, 140, 150], fill=INK)
        d.ellipse([220, 130, 240, 150], fill=INK)


def _draw_mouth(d, kind):
    if kind == "open":
        d.pieslice([148, 168, 212, 228], 0, 180, fill="#c94f5e",
                   outline=INK, width=5)
        d.line([148, 198, 212, 198], fill=INK, width=5)
    elif kind == "flat":
        d.line([158, 198, 202, 198], fill=INK, width=6)
    elif kind == "o":
        d.ellipse([164, 182, 196, 218], fill="#c94f5e",
                  outline=INK, width=5)
    elif kind == "sad":
        d.arc([152, 192, 208, 238], 180, 360, fill=INK, width=6)
    elif kind == "eat":
        d.pieslice([150, 170, 210, 224], 0, 180, fill="#c94f5e",
                   outline=INK, width=5)
        d.ellipse([166, 196, 194, 214], fill="#f28ba0")
    elif kind == "grin":
        d.arc([146, 164, 214, 224], 15, 165, fill=INK, width=6)
    else:  # small
        d.arc([162, 178, 198, 208], 15, 165, fill=INK, width=5)


def _draw_extra(d, kind):
    if kind == "sweat":
        d.polygon([(292, 78), (274, 112), (310, 112)],
                  fill="#7ec3e8", outline=INK)
        d.ellipse([274, 98, 310, 126], fill="#7ec3e8", outline=INK)
    elif kind == "shock":
        for x, y in ((52, 70), (308, 70), (180, 26)):
            d.line([x, y, x, y + 26], fill="#e8a13a", width=7)
    elif kind == "zzz":
        font = _font(40)
        if font:
            d.text((282, 52), "Z", font=font, fill="#7a86c9")
            d.text((306, 24), "z", font=font, fill="#7a86c9")
    elif kind == "thumb":
        d.rounded_rectangle([272, 196, 326, 262], 14,
                            fill="#ffd9a0", outline=INK, width=5)
        d.rounded_rectangle([288, 158, 318, 208], 14,
                            fill="#ffd9a0", outline=INK, width=5)
    elif kind == "heart":
        d.polygon([(296, 118), (262, 84), (330, 84)], fill="#f28ba0")
        d.ellipse([262, 62, 298, 98], fill="#f28ba0")
        d.ellipse([294, 62, 330, 98], fill="#f28ba0")
    elif kind == "vein":
        for dx, dy in ((-16, 0), (16, 0), (0, -16), (0, 16)):
            d.line([296 + dx, 72 + dy, 296 - dx, 72 - dy],
                   fill="#d9534f", width=7)
    elif kind == "question":
        font = _font(64)
        if font:
            d.text((288, 36), "?", font=font, fill="#5b8fd9")
    elif kind == "bowl":
        d.pieslice([128, 222, 232, 292], 0, 180, fill="#5b8fd9",
                   outline=INK, width=5)
        d.line([128, 257, 232, 257], fill=INK, width=5)
        d.line([216, 222, 262, 176], fill=INK, width=6)
        d.line([232, 228, 280, 188], fill=INK, width=6)
    elif kind == "moon":
        d.pieslice([262, 30, 332, 100], 90, 270, fill="#f2c94c")
        d.ellipse([288, 30, 340, 100], fill="#dde3f5")


def draw_sticker(sticker_id: str, out_path: Path) -> Path:
    from PIL import Image, ImageDraw
    bg, label, eyes, mouth, extra = SEED_STICKERS[sticker_id]
    img = Image.new("RGB", (360, 360), bg)
    d = ImageDraw.Draw(img)
    # ears
    d.polygon([(88, 108), (70, 34), (152, 66)], fill="white",
              outline=INK, width=6)
    d.polygon([(272, 108), (290, 34), (208, 66)], fill="white",
              outline=INK, width=6)
    d.polygon([(94, 92), (86, 52), (132, 70)], fill=PINK)
    d.polygon([(266, 92), (274, 52), (228, 70)], fill=PINK)
    # face
    d.ellipse([58, 62, 302, 272], fill="white", outline=INK, width=6)
    d.ellipse([82, 172, 134, 204], fill=CHEEK)
    d.ellipse([226, 172, 278, 204], fill=CHEEK)
    _draw_eyes(d, eyes)
    d.polygon([(170, 172), (190, 172), (180, 184)], fill="#f28ba0")
    _draw_mouth(d, mouth)
    _draw_extra(d, extra)
    # label
    font = _font(52)
    if font and label:
        bbox = d.textbbox((0, 0), label, font=font)
        tw = bbox[2] - bbox[0]
        x = (360 - tw) // 2
        d.rounded_rectangle([x - 22, 282, x + tw + 22, 350], 20,
                            fill="white")
        d.text((x, 288), label, font=font, fill=INK)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "PNG")
    return out_path


def ensure_seed_stickers(directory: Path) -> dict:
    """Generate any missing seed stickers into directory.

    Returns {id: Path} for seeds present afterwards.  Failures
    (no PIL etc.) yield whatever already exists; callers treat a
    missing seed as simply unavailable.
    """
    directory = Path(directory)
    out = {}
    for sid in SEED_STICKERS:
        path = directory / f"{sid}.png"
        if not path.is_file():
            try:
                draw_sticker(sid, path)
            except Exception:
                continue
        if path.is_file():
            out[sid] = path
    return out
