"""Render docs/demo.txt into docs/demo.gif, the animation in the README.

Why a script instead of a screen recording: the demo is replayed from a text
file, so re-recording it after a change is one command, it comes out the same
every time, and nothing private on the screen can sneak in.

Needs Pillow (an image library), which Coldbrew itself doesn't use:
    pip install pillow
    python scripts/make_demo_gif.py
"""

import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
SCRIPT, OUT = ROOT / "docs" / "demo.txt", ROOT / "docs" / "demo.gif"

COLS, ROWS = 100, 30
FONT_SIZE, LINE_H, PAD, BAR = 15, 21, 22, 34
# A light, editorial look: ink on white, one blush accent.
PAPER, INK, DIM = "#ffffff", "#1c1c1c", "#8a8a8a"
COLORS = {"dim": DIM, "green": "#2f7d4f", "yellow": "#a8650a", "accent": "#c97a8a", "bold": INK}
TAG = re.compile(r"\{(dim|green|yellow|bold|accent|/)\}")

font = ImageFont.truetype("/System/Library/Fonts/Menlo.ttc", FONT_SIZE, index=0)
bold = ImageFont.truetype("/System/Library/Fonts/Menlo.ttc", FONT_SIZE, index=1)
CHAR_W = font.getlength("M")
WIDTH = int(PAD * 2 + CHAR_W * COLS)
HEIGHT = BAR + PAD * 2 + LINE_H * ROWS


def segments(line: str, start_style: str | None = None):
    """'{bold}Pure{/} found' -> [('Pure', 'bold'), (' found', None)].
    A tag at the very start colours the whole line."""
    style, out, pos = start_style, [], 0
    for m in TAG.finditer(line):
        if m.start() > pos:
            out.append((line[pos:m.start()], style))
        style = None if m.group(1) == "/" else m.group(1)
        pos = m.end()
    out.append((line[pos:], style))
    return out


def frame(lines: list[list]) -> Image.Image:
    img = Image.new("RGB", (WIDTH, HEIGHT), PAPER)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, WIDTH, BAR], fill="#f4f1ee")
    for i, c in enumerate(("#e8a5ae", "#e9d3a0", "#b9d3b0")):
        d.ellipse([16 + i * 20, 12, 26 + i * 20, 22], fill=c)
    d.text((WIDTH / 2, BAR / 2), "coldbrew", fill=DIM, font=font, anchor="mm")
    d.line([0, BAR, WIDTH, BAR], fill="#e6e1dc")
    for row, segs in enumerate(lines[-ROWS:]):
        x, y = PAD, BAR + PAD + row * LINE_H
        for text, style in segs:
            d.text((x, y), text, fill=COLORS.get(style, INK), font=bold if style == "bold" else font)
            x += CHAR_W * len(text)
    return img


def shared_palette() -> Image.Image:
    """One palette for every frame, built from equal-sized samples of each
    colour (and its soft edges on white). Letting each frame pick its own
    palette dropped the small amount of green text in favour of greys."""
    sample = Image.new("RGB", (len(COLORS) * 3 * 200, 60), PAPER)
    d = ImageDraw.Draw(sample)
    for i, color in enumerate([INK, DIM, *COLORS.values(), "#f4f1ee", "#e6e1dc", "#e8a5ae", "#e9d3a0", "#b9d3b0"]):
        d.text((i * 120, 10), "Saved $0.1", fill=color, font=bold)
    return sample.quantize(colors=96, method=Image.Quantize.MEDIANCUT)


def build():
    screen: list[list] = []
    frames: list[tuple[Image.Image, int]] = []   # (image, milliseconds on screen)

    def snap(ms: int):
        frames.append((frame(screen), ms))

    def type_out(prefix_segs, text):
        screen.append(list(prefix_segs))
        for i in range(0, len(text), 2):   # two characters per frame keeps the file small
            screen[-1] = list(prefix_segs) + [(text[: i + 2], "bold")]
            snap(45)

    screen.append([("$ ", "accent")])
    snap(700)
    for raw in SCRIPT.read_text().splitlines():
        if raw.startswith("#"):
            continue
        if raw.startswith("~"):
            if frames:
                frames[-1] = (frames[-1][0], frames[-1][1] + int(float(raw[1:]) * 1000))
            continue
        if raw.startswith("$ "):
            screen.pop()                    # replace the empty prompt
            type_out([("$ ", "accent")], raw[2:])
            snap(500)
        elif raw.startswith("?"):
            question, answer = raw[1:].split("|", 1)
            type_out([(question, "accent")], answer)
            snap(300)
        else:
            screen.append(segments(raw))
            snap(90)
    return frames


if __name__ == "__main__":
    frames = build()
    images = [f.quantize(palette=shared_palette(), dither=Image.Dither.NONE) for f, _ in frames]
    images[0].save(OUT, save_all=True, append_images=images[1:], duration=[ms for _, ms in frames],
                   loop=0, optimize=True, disposal=1)
    print(f"{OUT.relative_to(ROOT)}: {len(frames)} frames, {OUT.stat().st_size / 1024:.0f} KB, "
          f"{sum(ms for _, ms in frames) / 1000:.0f} s")
