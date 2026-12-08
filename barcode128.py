"""Code 128 barcodes, drawn as SVG, for location labels a Zebra scanner reads.

Code set B (letters, digits and punctuation: everything a location code holds), with its check
character, as ISO/IEC 15417 lays it out. Each symbol is six widths (bar, space, bar, space, bar,
space) of one to four modules; the stop symbol has a seventh, the final bar.
"""
from html import escape

# The 107 symbols: 0-102 values, 103-105 starts A/B/C, 106 stop.
PATTERNS = (
    "212222", "222122", "222221", "121223", "121322", "131222", "122213", "122312", "132212", "221213",
    "221312", "231212", "112232", "122132", "122231", "113222", "123122", "123221", "223211", "221132",
    "221231", "213212", "223112", "312131", "311222", "321122", "321221", "312212", "322112", "322211",
    "212123", "212321", "232121", "111323", "131123", "131321", "112313", "132113", "132311", "211313",
    "231113", "231311", "112133", "112331", "132131", "113123", "113321", "133121", "313121", "211331",
    "231131", "213113", "213311", "213131", "311123", "311321", "331121", "312113", "312311", "332111",
    "314111", "221411", "431111", "111224", "111422", "121124", "121421", "141122", "141221", "112214",
    "112412", "122114", "122411", "142112", "142211", "241211", "221114", "413111", "241112", "134111",
    "111242", "121142", "121241", "114212", "124112", "124211", "411212", "421112", "421211", "212141",
    "214121", "412121", "111143", "111341", "131141", "114113", "114311", "411113", "411311", "113141",
    "114131", "311141", "411131", "211412", "211214", "211232", "2331112",
)
START_B, STOP = 104, 106


def encode(text):
    """The symbol values for `text` in code set B, start and check character included."""
    if not text:
        raise ValueError("Nothing to encode.")
    values = [START_B]
    for ch in text:
        code = ord(ch)
        if not 32 <= code <= 126:
            raise ValueError(f"{ch!r} can't go in a Code 128 B barcode.")
        values.append(code - 32)
    check = (values[0] + sum(i * v for i, v in enumerate(values[1:], 1))) % 103
    return values + [check, STOP]


def modules(text):
    """[(is bar, width in modules)] for `text`, quiet zones not included."""
    out = []
    for value in encode(text):
        for i, w in enumerate(PATTERNS[value]):
            out.append((i % 2 == 0, int(w)))
    return out


def svg(text, height=60, module=2, quiet=10, label=True):
    """An SVG of `text` as a Code 128 barcode: `module` px per module, a quiet zone of `quiet`
    modules each side, and the text under it when `label`."""
    x = quiet * module
    rects = []
    for bar, width in modules(text):
        if bar:
            rects.append(f'<rect x="{x}" y="0" width="{width * module}" height="{height}"/>')
        x += width * module
    total = x + quiet * module
    text_h = 18 if label else 0
    caption = (f'<text x="{total / 2}" y="{height + 15}" text-anchor="middle" font-family="monospace" '
               f'font-size="14">{escape(text)}</text>') if label else ""
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{total}" height="{height + text_h}" '
            f'viewBox="0 0 {total} {height + text_h}" role="img" aria-label="Barcode {escape(text)}">'
            f'<rect width="100%" height="100%" fill="#fff"/><g fill="#000">{"".join(rects)}</g>{caption}</svg>')
