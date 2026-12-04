"""Render the song library as compact lists under the night-lake artwork."""

from bisect import bisect_right
from dataclasses import dataclass
from io import BytesIO
from itertools import accumulate
from math import ceil
from pathlib import Path
from unicodedata import normalize

_ASSETS = Path(__file__).with_name("assets")
_WIDTH = 1040
_BANNER_HEIGHT = 254
_TABLE_TOP = 258
_ROWS_TOP = 298
_FOOTER_HEIGHT = 58
_MAX_HEIGHT = 4096
_MARGIN = 43
_COLUMN_GAP = 28
_CELL_PADDING = 13
_SCOPE_WIDTH = 67
_SINGLE_COLUMN_ROWS = 12
_ROW_HEIGHT = 44
_ELLIPSIS = "..."
_BACKDROP = "#091922"
_INK = "#f2eee6"
_GOLD = "#e6c998"
_MUTED = "#b4c9cc"
_RULE = "#29434d"
_SCOPE_COLORS = {"整首": "#a0dfca", "片段": "#f1b496"}


@dataclass(frozen=True)
class _TrackRow:
    reference: str
    title_lines: list[str]
    scope: str
    height: int


def _shorten_title(title, font, width):
    if font.getlength(title) <= width:
        return title
    lo, hi = 0, len(title)
    while lo + 1 < hi:
        middle = (lo + hi) // 2
        candidate = title[:middle].rstrip() + _ELLIPSIS
        if font.getlength(candidate) <= width:
            lo = middle
        else:
            hi = middle
    return title[:lo].rstrip() + _ELLIPSIS


def _wrap_title(title, font, width):
    if font.getlength(title) <= width:
        return [title]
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


def _fit_columns(tracks, column_count, available_height):
    heights = list(accumulate((track.height for track in tracks), initial=0))
    first_end = bisect_right(heights, available_height) - 1
    if first_end < 1:
        raise ValueError("歌库曲目超出图片高度。")
    if column_count == 1:
        return (tracks[:first_end],), heights[first_end], first_end

    end = bisect_right(heights, heights[first_end] + available_height) - 1
    if end == 1:
        return (tracks[:1],), heights[1], 1
    # Keep songs in order down each column and balance by the wrapped row heights.
    split = min(range(1, end), key=lambda index: abs(heights[end] - 2 * heights[index]))
    height = max(heights[split], heights[end] - heights[split])
    return (tracks[:split], tracks[split:end]), height, end


def _draw_column(draw, rows, left, width, number_width, fonts, bottom):
    song_font, number_font, label_font = fonts
    right = left + width
    number_x = left + _CELL_PADDING
    title_x = number_x + number_width
    scope_x = right - _CELL_PADDING
    draw.rectangle((left, _TABLE_TOP, right, bottom), fill="#102630")
    draw.rectangle((left, _TABLE_TOP, right, _ROWS_TOP), fill="#17333e")
    draw.line((left, _TABLE_TOP, right, _TABLE_TOP), fill="#887456")
    head_y = (_TABLE_TOP + _ROWS_TOP) // 2
    draw.text((number_x, head_y), "编号", font=label_font, fill=_MUTED, anchor="lm")
    draw.text((title_x, head_y), "歌名", font=label_font, fill=_MUTED, anchor="lm")
    draw.text((scope_x, head_y), "范围", font=label_font, fill=_MUTED, anchor="rm")

    for y in range(_ROWS_TOP + _ROW_HEIGHT, bottom + 1, _ROW_HEIGHT):
        draw.line((left, y, right, y), fill=_RULE)

    y = _ROWS_TOP + _ROW_HEIGHT // 2
    for row in rows:
        draw.text(
            (number_x, y),
            row.reference,
            font=number_font,
            fill=_GOLD,
            anchor="lm",
        )
        for index, line in enumerate(row.title_lines):
            draw.text(
                (title_x, y + index * _ROW_HEIGHT),
                line,
                font=song_font,
                fill=_INK,
                anchor="lm",
            )
        if row.scope:
            draw.text(
                (scope_x, y),
                row.scope,
                font=label_font,
                fill=_SCOPE_COLORS[row.scope],
                anchor="rm",
            )
        y += row.height


def render_list(rows, start=0, *, shorten_titles=True, caption=""):
    """Return PNG bytes and the number of consecutive rows that fit from start."""
    # Load Pillow here so a broken installation can still serve the text list.
    from PIL import Image, ImageDraw, ImageFont

    font_path = _ASSETS / "NotoSansSC-Regular.otf"
    song_font = ImageFont.truetype(str(font_path), 28)
    number_font = ImageFont.truetype(str(font_path), 22)
    label_font = ImageFont.truetype(str(font_path), 20)

    column_count = 2 if len(rows) - start > _SINGLE_COLUMN_ROWS else 1
    available_height = _MAX_HEIGHT - _ROWS_TOP - _FOOTER_HEIGHT
    max_rows = column_count * (available_height // _ROW_HEIGHT)
    candidates = rows[start : start + max_rows]
    if not candidates:
        raise ValueError("歌库列表没有可排入图片的曲目。")
    column_width = (
        _WIDTH - 2 * _MARGIN - (column_count - 1) * _COLUMN_GAP
    ) // column_count
    widest_number = max(
        ceil(number_font.getlength(reference)) for reference, _, _ in candidates
    )
    number_width = 16 + max(widest_number, 45)
    title_width = column_width - 2 * _CELL_PADDING - number_width - _SCOPE_WIDTH
    if title_width < song_font.getlength(_ELLIPSIS):
        raise ValueError("歌库曲目编号太长，无法排入图片。")

    tracks = []
    for reference, title, scope in candidates:
        title = normalize("NFC", " ".join(title.split()))
        lines = (
            [_shorten_title(title, song_font, title_width)]
            if shorten_titles
            else _wrap_title(title, song_font, title_width)
        )
        height = _ROW_HEIGHT * len(lines)
        tracks.append(_TrackRow(reference, lines, scope, height))
    columns, body_height, count = _fit_columns(tracks, column_count, available_height)
    characters = set(
        "".join(line for row in tracks[:count] for line in row.title_lines)
    )
    missing = bytes(song_font.getmask("\U0010ffff"))
    if any(bytes(song_font.getmask(char)) == missing for char in characters):
        raise ValueError("歌库列表包含字体无法显示的字符。")

    table_bottom = _ROWS_TOP + body_height
    canvas = Image.new("RGB", (_WIDTH, table_bottom + _FOOTER_HEIGHT), _BACKDROP)
    with Image.open(_ASSETS / "song-library-night-lake.png") as banner:
        if banner.size != (_WIDTH, _BANNER_HEIGHT):
            raise ValueError("夜湖歌库插画尺寸无效。")
        canvas.paste(banner, (0, 0))
    draw = ImageDraw.Draw(canvas)
    draw.text(
        (62, 164),
        caption or f"{len(rows)} 首曲目",
        font=song_font,
        fill=_MUTED,
        anchor="lm",
    )
    for index, column in enumerate(columns):
        _draw_column(
            draw,
            column,
            _MARGIN + index * (column_width + _COLUMN_GAP),
            column_width,
            number_width,
            (song_font, number_font, label_font),
            table_bottom,
        )
    draw.text(
        (_MARGIN + 3, table_bottom + 29),
        f"点播示例  /点歌 {rows[start][0]}",
        font=label_font,
        fill=_GOLD,
        anchor="lm",
    )
    draw.text(
        (_WIDTH - _MARGIN - 3, table_bottom + 29),
        "分类  /歌库 整曲  ·  /歌库 片段",
        font=label_font,
        fill=_MUTED,
        anchor="rm",
    )
    with BytesIO() as output:
        canvas.save(output, "PNG")
        return output.getvalue(), count
