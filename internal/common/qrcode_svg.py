"""Zero-dependency ISO/IEC 18004 QR Code (Byte mode, ECC Level L) SVG renderer.

Supports Versions 1 through 14 (up to 458 UTF-8 bytes at ECC Level L), which
easily covers Quark QR login URLs (~165 bytes) without adding external packages
to ``requirements.lock``.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass

# GF(256) with primitive polynomial 0x11d
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        factor = [1, _GF_EXP[i]]
        res = [0] * (len(poly) + 1)
        for p_idx, p_val in enumerate(poly):
            for f_idx, f_val in enumerate(factor):
                res[p_idx + f_idx] ^= _gf_mul(p_val, f_val)
        poly = res
    return poly


def _rs_encode(data: list[int], ec_count: int) -> list[int]:
    gen = _rs_generator(ec_count)
    rem = data + [0] * ec_count
    for i in range(len(data)):
        coef = rem[i]
        if coef != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], coef)
    return rem[len(data) :]


@dataclass(frozen=True)
class _VersionSpec:
    version: int
    total_codewords: int
    ec_per_block: int
    # Tuple of (num_blocks, data_codewords_per_block)
    groups: tuple[tuple[int, int], ...]
    alignments: tuple[int, ...]

    @property
    def data_capacity(self) -> int:
        return sum(count * size for count, size in self.groups)


# ISO/IEC 18004 Table 9 — ECC Level L (Versions 1–14)
_VERSIONS_L: tuple[_VersionSpec, ...] = (
    _VersionSpec(1, 26, 7, ((1, 19),), ()),
    _VersionSpec(2, 44, 10, ((1, 34),), (6, 18)),
    _VersionSpec(3, 70, 15, ((1, 55),), (6, 22)),
    _VersionSpec(4, 100, 20, ((1, 80),), (6, 26)),
    _VersionSpec(5, 134, 26, ((1, 108),), (6, 30)),
    _VersionSpec(6, 172, 18, ((2, 68),), (6, 34)),
    _VersionSpec(7, 196, 20, ((2, 78),), (6, 22, 38)),
    _VersionSpec(8, 242, 24, ((2, 97),), (6, 24, 42)),
    _VersionSpec(9, 292, 30, ((2, 116),), (6, 26, 46)),
    _VersionSpec(10, 346, 18, ((2, 68), (2, 69)), (6, 28, 50)),
    _VersionSpec(11, 404, 20, ((4, 81),), (6, 30, 54)),
    _VersionSpec(12, 466, 24, ((2, 92), (2, 93)), (6, 32, 58)),
    _VersionSpec(13, 532, 26, ((4, 107),), (6, 34, 62)),
    _VersionSpec(14, 581, 30, ((3, 115), (1, 116)), (6, 26, 46, 66)),
)


def _select_version(byte_len: int) -> _VersionSpec:
    for spec in _VERSIONS_L:
        count_bits = 8 if spec.version <= 9 else 16
        # 4-bit mode indicator + count_bits + payload bits
        needed_bytes = (4 + count_bits + byte_len * 8 + 7) // 8
        if needed_bytes <= spec.data_capacity:
            return spec
    raise ValueError(f"QR payload too long ({byte_len} bytes; max 458 bytes)")


def _encode_data_codewords(payload: bytes, spec: _VersionSpec) -> list[int]:
    bits: list[int] = []

    def append_bits(value: int, length: int) -> None:
        for shift in range(length - 1, -1, -1):
            bits.append((value >> shift) & 1)

    count_bits = 8 if spec.version <= 9 else 16
    append_bits(0b0100, 4)  # Byte mode
    append_bits(len(payload), count_bits)
    for b in payload:
        append_bits(b, 8)

    cap_bits = spec.data_capacity * 8
    terminator = min(4, cap_bits - len(bits))
    bits.extend([0] * terminator)
    while len(bits) % 8 != 0:
        bits.append(0)

    codewords = [
        int("".join(str(bit) for bit in bits[i : i + 8]), 2)
        for i in range(0, len(bits), 8)
    ]
    pad_cycle = (0xEC, 0x11)
    pad_idx = 0
    while len(codewords) < spec.data_capacity:
        codewords.append(pad_cycle[pad_idx % 2])
        pad_idx += 1
    return codewords


def _interleave_blocks(data_cw: list[int], spec: _VersionSpec) -> list[int]:
    data_blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    offset = 0
    for count, size in spec.groups:
        for _ in range(count):
            block = data_cw[offset : offset + size]
            offset += size
            data_blocks.append(block)
            ec_blocks.append(_rs_encode(block, spec.ec_per_block))

    interleaved: list[int] = []
    max_data_len = max(len(b) for b in data_blocks)
    for i in range(max_data_len):
        for block in data_blocks:
            if i < len(block):
                interleaved.append(block[i])
    for i in range(spec.ec_per_block):
        for block in ec_blocks:
            interleaved.append(block[i])
    return interleaved


def _bch_format_bits(ec_bits: int, mask_id: int) -> int:
    data = (ec_bits << 3) | mask_id
    rem = data << 10
    poly = 0b10100110111
    for shift in range(14, 9, -1):
        if rem & (1 << shift):
            rem ^= poly << (shift - 10)
    return ((data << 10) | rem) ^ 0b101010000010010


def _bch_version_bits(version: int) -> int:
    rem = version << 12
    poly = 0b1111100100101
    for shift in range(17, 11, -1):
        if rem & (1 << shift):
            rem ^= poly << (shift - 12)
    return (version << 12) | rem


def _mask_condition(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return (r // 2 + c // 3) % 2 == 0
    if mask_id == 5:
        return ((r * c) % 2 + (r * c) % 3) == 0
    if mask_id == 6:
        return (((r * c) % 2 + (r * c) % 3) % 2) == 0
    return (((r + c) % 2 + (r * c) % 3) % 2) == 0


def _penalty(matrix: list[list[int]]) -> int:
    n = len(matrix)
    score = 0
    # Rule 1: 5+ consecutive same-color modules in rows and columns
    for line in matrix:
        run = 1
        for i in range(1, n):
            if line[i] == line[i - 1]:
                run += 1
            else:
                if run >= 5:
                    score += run - 2
                run = 1
        if run >= 5:
            score += run - 2
    for c in range(n):
        run = 1
        for r in range(1, n):
            if matrix[r][c] == matrix[r - 1][c]:
                run += 1
            else:
                if run >= 5:
                    score += run - 2
                run = 1
        if run >= 5:
            score += run - 2
    # Rule 2: 2x2 blocks
    for r in range(n - 1):
        for c in range(n - 1):
            v = matrix[r][c]
            if v == matrix[r][c + 1] == matrix[r + 1][c] == matrix[r + 1][c + 1]:
                score += 3
    # Rule 3: Finder-like 1:1:3:1:1 patterns
    p1 = [1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0]
    p2 = [0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1]
    for r in range(n):
        row = matrix[r]
        for c in range(n - 10):
            seg = row[c : c + 11]
            if seg == p1 or seg == p2:
                score += 40
    for c in range(n):
        col = [matrix[r][c] for r in range(n)]
        for r in range(n - 10):
            seg = col[r : r + 11]
            if seg == p1 or seg == p2:
                score += 40
    # Rule 4: Dark balance
    dark = sum(sum(row) for row in matrix)
    ratio = abs((dark * 100 // (n * n)) - 50) // 5
    score += ratio * 10
    return score


def _build_base_matrix(spec: _VersionSpec) -> tuple[list[list[int]], list[list[bool]]]:
    n = 17 + 4 * spec.version
    matrix = [[0] * n for _ in range(n)]
    reserved = [[False] * n for _ in range(n)]

    def set_fn(r: int, c: int, val: int) -> None:
        if 0 <= r < n and 0 <= c < n:
            matrix[r][c] = val
            reserved[r][c] = True

    def place_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if not (0 <= r < n and 0 <= c < n):
                    continue
                if dr in (-1, 7) or dc in (-1, 7):
                    set_fn(r, c, 0)
                elif dr in (0, 6) or dc in (0, 6):
                    set_fn(r, c, 1)
                elif 2 <= dr <= 4 and 2 <= dc <= 4:
                    set_fn(r, c, 1)
                else:
                    set_fn(r, c, 0)

    place_finder(0, 0)
    place_finder(0, n - 7)
    place_finder(n - 7, 0)

    # Timing patterns
    for i in range(8, n - 8):
        bit = 1 if i % 2 == 0 else 0
        set_fn(6, i, bit)
        set_fn(i, 6, bit)

    # Alignment patterns (skip only the three corners overlapping Finder patterns)
    for ar in spec.alignments:
        for ac in spec.alignments:
            if (
                (ar == 6 and ac == 6)
                or (ar == 6 and ac == n - 7)
                or (ar == n - 7 and ac == 6)
            ):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    val = 1 if (abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0)) else 0
                    set_fn(ar + dr, ac + dc, val)

    # Reserve format info strips + dark module
    for i in range(9):
        if i != 6:
            reserved[8][i] = True
            reserved[i][8] = True
    for i in range(8):
        reserved[8][n - 1 - i] = True
        reserved[n - 1 - i][8] = True
    set_fn(4 * spec.version + 9, 8, 1)

    # Version info (Version >= 7)
    if spec.version >= 7:
        vbits = _bch_version_bits(spec.version)
        for i in range(18):
            bit = (vbits >> i) & 1
            r = i // 3
            c = n - 11 + (i % 3)
            set_fn(r, c, bit)
            set_fn(c, r, bit)

    return matrix, reserved


def _apply_format_info(matrix: list[list[int]], mask_id: int) -> None:
    n = len(matrix)
    # ECC Level L format indicator is 01
    fmt = _bch_format_bits(0b01, mask_id)
    # Place around top-left finder
    coords_tl = [
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    ]
    for idx, (r, c) in enumerate(coords_tl):
        matrix[r][c] = (fmt >> (14 - idx)) & 1
    # Place along bottom-left (bits 14..8) and top-right (bits 7..0) finders
    for i in range(7):
        matrix[n - 1 - i][8] = (fmt >> (14 - i)) & 1
    for i in range(8):
        matrix[8][n - 8 + i] = (fmt >> (7 - i)) & 1


def encode_qr_matrix(text: str) -> list[list[int]]:
    """Encode a UTF-8 string into an ISO/IEC 18004 QR boolean matrix."""
    payload = text.encode("utf-8")
    spec = _select_version(len(payload))
    data_cw = _encode_data_codewords(payload, spec)
    codewords = _interleave_blocks(data_cw, spec)

    stream_bits: list[int] = []
    for cw in codewords:
        for shift in range(7, -1, -1):
            stream_bits.append((cw >> shift) & 1)

    base, reserved = _build_base_matrix(spec)
    n = len(base)
    unmasked = [row[:] for row in base]

    # Place data bits in upward/downward 2-column zigzag
    bit_idx = 0
    col = n - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(n - 1, -1, -1) if upward else range(n)
        for row in rows:
            for dc in (0, -1):
                c = col + dc
                if not reserved[row][c]:
                    unmasked[row][c] = stream_bits[bit_idx] if bit_idx < len(stream_bits) else 0
                    bit_idx += 1
        upward = not upward
        col -= 2

    best_matrix: list[list[int]] | None = None
    best_score: int | None = None
    for mask_id in range(8):
        candidate = [row[:] for row in unmasked]
        for r in range(n):
            for c in range(n):
                if not reserved[r][c] and _mask_condition(mask_id, r, c):
                    candidate[r][c] ^= 1
        _apply_format_info(candidate, mask_id)
        score = _penalty(candidate)
        if best_score is None or score < best_score:
            best_score = score
            best_matrix = candidate

    assert best_matrix is not None
    return best_matrix


def render_qr_svg(text: str, *, quiet_zone: int = 4) -> str:
    """Render ``text`` as a crisp vector SVG QR code."""
    matrix = encode_qr_matrix(text)
    size = len(matrix)
    total = size + quiet_zone * 2
    paths: list[str] = []
    for r, row in enumerate(matrix):
        c = 0
        while c < size:
            if row[c]:
                start = c
                while c < size and row[c]:
                    c += 1
                width = c - start
                paths.append(f"M{start + quiet_zone},{r + quiet_zone}h{width}v1h-{width}z")
            else:
                c += 1
    path_data = "".join(paths)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'shape-rendering="crispEdges">'
        f'<rect width="{total}" height="{total}" fill="#ffffff"/>'
        f'<path d="{path_data}" fill="#111827"/>'
        f"</svg>"
    )


def render_qr_svg_data_url(text: str, *, quiet_zone: int = 4) -> str:
    """Return a ``data:image/svg+xml;base64,...`` URI suitable for ``<img src>``."""
    svg = render_qr_svg(text, quiet_zone=quiet_zone).encode("utf-8")
    encoded = base64.b64encode(svg).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


def render_qr_terminal(
    text: str,
    *,
    quiet_zone: int = 2,
    invert: bool = False,
) -> str:
    """Render ``text`` as a compact UTF-8 half-block QR code for terminals.

    Two module rows are packed into each terminal line using ``█``, ``▀``,
    ``▄`` and space so the QR code stays roughly square on standard monospace
    fonts.  By default ``invert=False`` renders white modules as filled blocks
    so dark terminals display a standard high-contrast white-background QR.
    """
    matrix = encode_qr_matrix(text)
    size = len(matrix)
    qz = max(1, int(quiet_zone))
    total = size + qz * 2
    padded = [[0] * total for _ in range(total)]
    for r, row in enumerate(matrix):
        for c, bit in enumerate(row):
            padded[r + qz][c + qz] = 1 if bit else 0

    lines: list[str] = []
    for r in range(0, total, 2):
        top_row = padded[r]
        bot_row = padded[r + 1] if r + 1 < total else [0] * total
        chars: list[str] = []
        for top_dark, bot_dark in zip(top_row, bot_row):
            # On dark terminals (default invert=False), light modules are drawn
            # with filled foreground blocks so phone cameras detect a white
            # quiet zone around dark finder squares.
            top_lit = bool(top_dark) if invert else (not bool(top_dark))
            bot_lit = bool(bot_dark) if invert else (not bool(bot_dark))
            if top_lit and bot_lit:
                chars.append("█")
            elif top_lit:
                chars.append("▀")
            elif bot_lit:
                chars.append("▄")
            else:
                chars.append(" ")
        lines.append("".join(chars))
    return "\n".join(lines)
