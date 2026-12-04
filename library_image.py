"""Render a page of the song library with bundled artwork and type."""

from io import BytesIO
from pathlib import Path
from unicodedata import normalize

_ASSETS = Path(__file__).with_name("assets")
_WIDTH = 840
_TABLE_TOP = 258
_LINE_HEIGHT = 37
_MAX_HEIGHT = 2048
_INK = "#202b45"
_MUTED = "#53617a"
_PAPER = "#fffdf6"
_BADGES = {"整首": ("#e3f3ed", "#275d50"), "片段": ("#ffecd8", "#874520")}


def _wrap_title(title, font, width):
    lines = []
    line = ""
    for char in title:
        if line and font.getlength(line + char) > width:
            before, _, after = line.rpartition(" ")
            if before and char != " ":
                lines.append(before)
                line = after
            else:
                lines.append(line.rstrip())
                line = ""
        if line or char != " ":
            line += char
    return [*lines, line.rstrip()]


def render_page(rows, page_number, page_count, total):
    # Load Pillow here so a broken installation can still serve the text list.
    from PIL import Image, ImageDraw, ImageFont

    font_path = _ASSETS / "NotoSansSC-Regular.otf"
    heading_font = ImageFont.truetype(str(font_path), 62)
    song_font = ImageFont.truetype(str(font_path), 29)
    number_font = ImageFont.truetype(str(font_path), 23)
    label_font = ImageFont.truetype(str(font_path), 22)

    titles = [normalize("NFC", " ".join(title.split())) for _, title, _ in rows]
    missing = bytes(song_font.getmask("\U0010ffff"))
    if any(bytes(song_font.getmask(char)) == missing for char in set("".join(titles))):
        raise ValueError("歌库列表包含字体无法显示的字符。")

    number_x = 63
    widest_number = max(
        round(number_font.getlength(reference)) for reference, _, _ in rows
    )
    number_width = 28 + max(51, widest_number)
    title_x = number_x + number_width + 24
    scope_x = 726
    title_width = scope_x - 60 - title_x
    wrapped_titles = [_wrap_title(title, song_font, title_width) for title in titles]
    heights = [22 + _LINE_HEIGHT * len(lines) for lines in wrapped_titles]
    table_bottom = _TABLE_TOP + sum(heights)
    height = table_bottom + 84
    if height > _MAX_HEIGHT:
        raise ValueError("歌库列表超出图片高度。")

    canvas = Image.new("RGBA", (_WIDTH, height), "#f1eee5")
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((24, 26, 814, height - 22), 32, _PAPER, _INK, width=3)
    draw.rounded_rectangle((27, 29, 811, 200), 29, _INK)
    for inset in (0, 17, 34):
        draw.arc(
            (451 + inset, 49 + inset, 765 - inset, 183 - inset),
            190,
            348,
            fill="#4b5875",
            width=2,
        )
    draw.text(
        (64, 91), "歌库", font=heading_font, fill=_PAPER, anchor="lm", stroke_width=1
    )
    draw.text(
        (68, 153), f"{total} 首曲目", font=label_font, fill="#ffe3a2", anchor="lm"
    )

    with Image.open(_ASSETS / "kekeko-singing.png") as source:
        sticker = source.convert("RGBA")
    bounds = sticker.getbbox()
    if bounds is None:
        raise ValueError("歌库边框插画为空。")
    sticker = sticker.crop(bounds)
    sticker.thumbnail((223, 211), Image.Resampling.LANCZOS)
    canvas.alpha_composite(sticker, (828 - sticker.width, 7))

    draw.text((number_x, 234), "编号", font=label_font, fill=_MUTED, anchor="lm")
    draw.text((title_x, 234), "歌名", font=label_font, fill=_MUTED, anchor="lm")
    draw.text((scope_x, 234), "范围", font=label_font, fill=_MUTED, anchor="mm")

    y = _TABLE_TOP
    for (reference, _, scope), lines, row_height in zip(rows, wrapped_titles, heights):
        center_y = y + row_height // 2
        draw.rounded_rectangle((47, y, 791, y + row_height - 5), 12, "#f7f5ef")
        draw.rounded_rectangle(
            (number_x, center_y - 19, number_x + number_width, center_y + 17),
            10,
            "#e8eaf3",
        )
        draw.text(
            (number_x + 14, center_y),
            reference,
            font=number_font,
            fill=_INK,
            anchor="lm",
        )
        for index, line in enumerate(lines):
            draw.text(
                (title_x, y + 28 + index * _LINE_HEIGHT),
                line,
                font=song_font,
                fill=_INK,
                anchor="lm",
            )
        if scope:
            background, foreground = _BADGES[scope]
            draw.rounded_rectangle(
                (scope_x - 38, center_y - 19, scope_x + 38, center_y + 17),
                10,
                background,
            )
            draw.text(
                (scope_x, center_y),
                scope,
                font=label_font,
                fill=foreground,
                anchor="mm",
            )
        y += row_height

    draw.line((63, table_bottom + 7, 775, table_bottom + 7), fill="#deddd7", width=2)
    draw.text(
        (64, table_bottom + 37),
        f"点播示例  /点歌 {rows[0][0]}",
        font=label_font,
        fill=_INK,
        anchor="lm",
    )
    draw.text(
        (775, table_bottom + 37),
        f"{page_number} / {page_count} 页",
        font=label_font,
        fill=_MUTED,
        anchor="rm",
    )

    with BytesIO() as output:
        canvas.convert("RGB").save(output, "PNG")
        return output.getvalue()
