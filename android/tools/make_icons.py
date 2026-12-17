"""
MODULE: make_icons
PURPOSE: Генерация бренд-иконок «ГАРАНТ» (PNG mipmap-* и проверка adaptive-icon ресурсов) через Pillow.
CONTRACT: Создаёт ic_launcher.png (48/72/96/144/192) и ic_launcher_round.png (круглая маска) в
          app/src/main/res/mipmap-{mdpi,hdpi,xhdpi,xxhdpi,xxxhdpi}; проверяет наличие adaptive-icon XML,
          foreground и colors.xml. Идемпотентен (детерминированные пиксели, без случайности).
DEPENDENCIES: Pillow (Image, ImageDraw, ImageChops), стандартная библиотека.
GRACE-MARKUP: v21.0
"""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
RES = ROOT / "app" / "src" / "main" / "res"

DENSITIES: dict[str, int] = {
    "mdpi": 48,
    "hdpi": 72,
    "xhdpi": 96,
    "xxhdpi": 144,
    "xxxhdpi": 192,
}

# Мастер-холст (суперсэмплинг): все координаты дизайна заданы в его системе.
MASTER = 1024

COLOR_DARK = (0x0B, 0x1B, 0x33)  # тёмно-синий (фон/градиент)
COLOR_BLUE = (0x1D, 0x4E, 0xD8)  # синий (градиент/строки)
COLOR_TEAL = (0x10, 0xB9, 0x81)  # бирюзовый (галочка)
COLOR_FOLD = (0xBF, 0xDB, 0xFE)  # загнутый уголок
COLOR_LINE_SOFT = (0x93, 0xC5, 0xFD)  # третья строка текста

# Геометрия листа документа в системе MASTER (лист по центру, вписан в безопасную зону).
SHEET_X0, SHEET_Y0, SHEET_X1, SHEET_Y1 = 307, 200, 717, 820
SHEET_RADIUS = 46
FOLD = 130
LINE_X0 = 368
LINE_H = 34
LINE_ROWS = ((408, 660), (483, 620), (558, 560))
CHECK_CENTER = (512, 706)
CHECK_RADIUS = 98
CHECK_STROKE = 26
CHECK_POINTS = ((-44, 2), (-12, 34), (46, -30))  # смещения от центра круга


def build_gradient(size: int) -> Image.Image:
    """Строит диагональный градиент #0B1B33 -> #1D4ED8 (сверху-слева вниз-вправо)."""
    n = 192  # малая сетка + бикубик: быстро и гладко
    base = Image.new("RGB", (n, n))
    px = base.load()
    denom = 2 * (n - 1)
    for y in range(n):
        for x in range(n):
            t = (x + y) / denom
            px[x, y] = (
                round(COLOR_DARK[0] + (COLOR_BLUE[0] - COLOR_DARK[0]) * t),
                round(COLOR_DARK[1] + (COLOR_BLUE[1] - COLOR_DARK[1]) * t),
                round(COLOR_DARK[2] + (COLOR_BLUE[2] - COLOR_DARK[2]) * t),
            )
    return base.resize((size, size), Image.Resampling.BICUBIC)


def draw_document(layer: Image.Image) -> None:
    """Рисует белый лист с загнутым уголком, 3 строками текста и бирюзовой галочкой в круге."""
    d = ImageDraw.Draw(layer)
    d.rounded_rectangle(
        [SHEET_X0, SHEET_Y0, SHEET_X1, SHEET_Y1], radius=SHEET_RADIUS, fill=(255, 255, 255, 255)
    )
    # Срезаем правый верхний угол (прозрачный треугольник поверх скругления).
    d.polygon(
        [(SHEET_X1 - FOLD - 3, SHEET_Y0 - 3), (SHEET_X1 + 3, SHEET_Y0 - 3),
         (SHEET_X1 + 3, SHEET_Y0 + FOLD + 3)],
        fill=(0, 0, 0, 0),
    )
    # Загнутый уголок.
    d.polygon(
        [(SHEET_X1 - FOLD, SHEET_Y0), (SHEET_X1, SHEET_Y0 + FOLD), (SHEET_X1 - FOLD, SHEET_Y0 + FOLD)],
        fill=COLOR_FOLD + (255,),
    )
    # Три строки текста (без надписей-символов).
    for idx, (y, x_end) in enumerate(LINE_ROWS):
        color = COLOR_LINE_SOFT if idx == 2 else COLOR_BLUE
        d.rounded_rectangle(
            [LINE_X0, y, x_end, y + LINE_H], radius=LINE_H // 2, fill=color + (255,)
        )
    # Бирюзовый круг с белой галочкой.
    cx, cy = CHECK_CENTER
    r = CHECK_RADIUS
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=COLOR_TEAL + (255,))
    pts = [(cx + dx, cy + dy) for dx, dy in CHECK_POINTS]
    d.line(pts, fill=(255, 255, 255, 255), width=CHECK_STROKE, joint="curve")
    cap = CHECK_STROKE // 2
    for px_x, px_y in (pts[0], pts[-1]):
        d.ellipse([px_x - cap, px_y - cap, px_x + cap, px_y + cap], fill=(255, 255, 255, 255))


def render_master(shape: str, content_scale: float) -> Image.Image:
    """Собирает мастер-иконку: градиент + маска формы (rounded|circle) + лист документа."""
    # Маска формы (белая на чёрном).
    mask = Image.new("L", (MASTER, MASTER), 0)
    md = ImageDraw.Draw(mask)
    if shape == "circle":
        md.ellipse([0, 0, MASTER - 1, MASTER - 1], fill=255)
    else:
        md.rounded_rectangle([0, 0, MASTER - 1, MASTER - 1], radius=round(0.22 * MASTER), fill=255)

    # Градиент с альфой по маске.
    base = build_gradient(MASTER).convert("RGBA")
    base.putalpha(mask)

    # Контент на отдельном слое, масштабируется вокруг центра.
    content = Image.new("RGBA", (MASTER, MASTER), (0, 0, 0, 0))
    draw_document(content)
    scaled_size = round(MASTER * content_scale)
    content = content.resize((scaled_size, scaled_size), Image.Resampling.LANCZOS)
    full_content = Image.new("RGBA", (MASTER, MASTER), (0, 0, 0, 0))
    off = (MASTER - scaled_size) // 2
    full_content.paste(content, (off, off))
    alpha = ImageChops.multiply(full_content.getchannel("A"), mask)
    full_content.putalpha(alpha)
    return Image.alpha_composite(base, full_content)


def save_sizes(master: Image.Image, filename: str) -> list[tuple[Path, int, int]]:
    """Сохраняет мастер во все плотности mipmap и возвращает сведения о файлах."""
    written: list[tuple[Path, int, int]] = []
    for density, size in DENSITIES.items():
        out_dir = RES / f"mipmap-{density}"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / filename
        img = master.resize((size, size), Image.Resampling.LANCZOS)
        img.save(out_path, format="PNG", optimize=True)
        written.append((out_path, size, out_path.stat().st_size))
    return written


def verify_all() -> list[str]:
    """Проверяет, что все PNG и обязательные ресурсы adaptive-icon созданы и валидны."""
    errors: list[str] = []
    for density, size in DENSITIES.items():
        for name in ("ic_launcher.png", "ic_launcher_round.png"):
            path = RES / f"mipmap-{density}" / name
            if not path.exists():
                errors.append(f"missing: {path}")
                continue
            with Image.open(path) as im:
                if im.size != (size, size):
                    errors.append(f"bad size: {path} = {im.size}, expected {(size, size)}")
                if im.mode != "RGBA":
                    errors.append(f"bad mode: {path} = {im.mode}")
    required = [
        RES / "mipmap-anydpi-v26" / "ic_launcher.xml",
        RES / "mipmap-anydpi-v26" / "ic_launcher_round.xml",
        RES / "drawable" / "ic_launcher_foreground.xml",
        RES / "values" / "colors.xml",
    ]
    for path in required:
        if not path.exists() or path.stat().st_size == 0:
            errors.append(f"missing resource: {path}")
    return errors


def main() -> int:
    """Точка входа: генерирует PNG-иконки, проверяет ресурсы, печатает отчёт."""
    print(f"RES: {RES}")
    square_master = render_master("rounded", 0.95)
    round_master = render_master("circle", 0.82)

    square_files = save_sizes(square_master, "ic_launcher.png")
    round_files = save_sizes(round_master, "ic_launcher_round.png")

    print("ic_launcher.png:")
    for path, size, nbytes in square_files:
        print(f"  {path.relative_to(ROOT)}  {size}x{size}  {nbytes} bytes")
    print("ic_launcher_round.png:")
    for path, size, nbytes in round_files:
        print(f"  {path.relative_to(ROOT)}  {size}x{size}  {nbytes} bytes")

    errors = verify_all()
    if errors:
        print("ICON CHECK: FAIL")
        for err in errors:
            print(f"  {err}")
        return 1
    adaptive = RES / "drawable" / "ic_launcher_foreground.xml"
    print(f"adaptive foreground: {adaptive.relative_to(ROOT)}  {adaptive.stat().st_size} bytes")
    print("ICON CHECK: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
