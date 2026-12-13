"""Pure-stdlib ISO/IEC 18004 QR code generator for LanDrop.

Supports Byte mode (0100), Versions 1-10 (auto-selecting the smallest fit),
error correction levels 'L' and 'M', GF(256) Reed-Solomon encoding (0x11D),
standard 8-mask penalty evaluation, SVG export, and terminal rendering.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

_GF_PRIMITIVE = 0x11D
_FORMAT_MASK = 0x5412
_FORMAT_GEN = 0x537
_VERSION_GEN = 0x1F25

_EC_LEVEL_INDICATORS: dict[str, int] = {
    "L": 0b01,
    "M": 0b00,
}

# Alignment pattern center coordinates per version (ISO/IEC 18004 Table E.1).
_ALIGNMENT_COORDS: dict[int, tuple[int, ...]] = {
    1: (),
    2: (6, 18),
    3: (6, 22),
    4: (6, 26),
    5: (6, 30),
    6: (6, 34),
    7: (6, 22, 38),
    8: (6, 24, 42),
    9: (6, 26, 46),
    10: (6, 28, 50),
}

_REMAINDER_BITS: dict[int, int] = {
    1: 0,
    2: 7,
    3: 7,
    4: 7,
    5: 7,
    6: 7,
    7: 0,
    8: 0,
    9: 0,
    10: 0,
}


@dataclass(frozen=True)
class VersionSpec:
    """ISO/IEC 18004 capacity and Reed-Solomon block specification."""

    version: int
    ec_level: str
    total_data_codewords: int
    ec_codewords_per_block: int
    group1_blocks: int
    group1_data_codewords: int
    group2_blocks: int = 0
    group2_data_codewords: int = 0

    @property
    def matrix_size(self) -> int:
        return 21 + 4 * (self.version - 1)

    @property
    def char_count_bits(self) -> int:
        return 8 if self.version <= 9 else 16

    @property
    def max_byte_capacity(self) -> int:
        total_bits = self.total_data_codewords * 8
        return (total_bits - 4 - self.char_count_bits) // 8


# ISO/IEC 18004 Table 9 for Versions 1-10, EC levels 'L' and 'M'.
_VERSION_SPECS: dict[str, tuple[VersionSpec, ...]] = {
    "L": (
        VersionSpec(1, "L", 19, 7, 1, 19),
        VersionSpec(2, "L", 34, 10, 1, 34),
        VersionSpec(3, "L", 55, 15, 1, 55),
        VersionSpec(4, "L", 80, 20, 1, 80),
        VersionSpec(5, "L", 108, 26, 1, 108),
        VersionSpec(6, "L", 136, 18, 2, 68),
        VersionSpec(7, "L", 156, 20, 2, 78),
        VersionSpec(8, "L", 194, 24, 2, 97),
        VersionSpec(9, "L", 232, 30, 2, 116),
        VersionSpec(10, "L", 274, 18, 2, 68, 2, 69),
    ),
    "M": (
        VersionSpec(1, "M", 16, 10, 1, 16),
        VersionSpec(2, "M", 28, 16, 1, 28),
        VersionSpec(3, "M", 44, 26, 1, 44),
        VersionSpec(4, "M", 64, 18, 2, 32),
        VersionSpec(5, "M", 86, 24, 2, 43),
        VersionSpec(6, "M", 108, 16, 4, 27),
        VersionSpec(7, "M", 124, 18, 4, 31),
        VersionSpec(8, "M", 154, 22, 2, 38, 2, 39),
        VersionSpec(9, "M", 182, 22, 3, 36, 2, 37),
        VersionSpec(10, "M", 216, 26, 4, 43, 1, 44),
    ),
}


def _build_gf_tables() -> tuple[list[int], list[int]]:
    exp = [0] * 512
    log = [0] * 256
    value = 1
    for idx in range(255):
        exp[idx] = value
        log[value] = idx
        value <<= 1
        if value & 0x100:
            value ^= _GF_PRIMITIVE
    for idx in range(255, 512):
        exp[idx] = exp[idx - 255]
    return exp, log


_GF_EXP, _GF_LOG = _build_gf_tables()


def gf_mul(a: int, b: int) -> int:
    """Multiply two elements in GF(256) under primitive polynomial 0x11D."""
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _gf_poly_mul(p: Sequence[int], q: Sequence[int]) -> list[int]:
    result = [0] * (len(p) + len(q) - 1)
    for i, a in enumerate(p):
        if a == 0:
            continue
        for j, b in enumerate(q):
            if b != 0:
                result[i + j] ^= gf_mul(a, b)
    return result


def rs_generator_poly(degree: int) -> list[int]:
    """Compute the Reed-Solomon generator polynomial of *degree* in GF(256)."""
    if degree <= 0:
        raise ValueError("RS generator degree must be positive")
    poly = [1]
    for i in range(degree):
        poly = _gf_poly_mul(poly, [1, _GF_EXP[i]])
    return poly


def rs_encode_block(data: Sequence[int], ec_count: int) -> list[int]:
    """Compute *ec_count* Reed-Solomon error-correction codewords for *data*."""
    gen = rs_generator_poly(ec_count)
    work = list(data) + [0] * ec_count
    for i in range(len(data)):
        coef = work[i]
        if coef != 0:
            for j in range(1, len(gen)):
                work[i + j] ^= gf_mul(gen[j], coef)
    return work[len(data):]


def rs_compute_syndromes(codeword_block: Sequence[int], ec_count: int) -> list[int]:
    """Evaluate GF(256) Reed-Solomon syndromes S_0 .. S_{ec_count-1}."""
    syndromes: list[int] = []
    for root_exp in range(ec_count):
        alpha_i = _GF_EXP[root_exp]
        acc = 0
        for coeff in codeword_block:
            acc = gf_mul(acc, alpha_i) ^ coeff
        syndromes.append(acc)
    return syndromes


def select_version_spec(byte_length: int, ec_level: str = "M") -> VersionSpec:
    """Select the smallest QR Version (1-10) that fits *byte_length* in Byte mode."""
    normalized_ec = ec_level.upper()
    if normalized_ec not in _VERSION_SPECS:
        raise ValueError(f"Unsupported error correction level: {ec_level!r}")
    for spec in _VERSION_SPECS[normalized_ec]:
        if byte_length <= spec.max_byte_capacity:
            return spec
    raise ValueError(
        f"Data length ({byte_length} bytes) exceeds Version 10 capacity "
        f"for EC level {normalized_ec}"
    )


def _encode_data_codewords(payload: bytes, spec: VersionSpec) -> list[int]:
    bits: list[int] = []

    def append_bits(value: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((value >> shift) & 1)

    # Byte mode indicator: 0100
    append_bits(0b0100, 4)
    append_bits(len(payload), spec.char_count_bits)
    for byte in payload:
        append_bits(byte, 8)

    total_data_bits = spec.total_data_codewords * 8
    terminator_len = min(4, total_data_bits - len(bits))
    bits.extend([0] * terminator_len)

    while len(bits) % 8 != 0:
        bits.append(0)

    codewords: list[int] = []
    for idx in range(0, len(bits), 8):
        byte_val = 0
        for bit in bits[idx: idx + 8]:
            byte_val = (byte_val << 1) | bit
        codewords.append(byte_val)

    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(codewords) < spec.total_data_codewords:
        codewords.append(pad_bytes[pad_idx % 2])
        pad_idx += 1

    return codewords


def _split_and_interleave(
    data_codewords: list[int],
    spec: VersionSpec,
) -> tuple[list[int], list[list[int]]]:
    """Split data into RS blocks, generate ECC, and interleave into final stream.

    Returns (final_codewords, full_blocks_for_verification).
    """
    data_blocks: list[list[int]] = []
    offset = 0
    for _ in range(spec.group1_blocks):
        end = offset + spec.group1_data_codewords
        data_blocks.append(data_codewords[offset:end])
        offset = end
    for _ in range(spec.group2_blocks):
        end = offset + spec.group2_data_codewords
        data_blocks.append(data_codewords[offset:end])
        offset = end

    ec_blocks = [
        rs_encode_block(block, spec.ec_codewords_per_block)
        for block in data_blocks
    ]
    full_blocks = [d + e for d, e in zip(data_blocks, ec_blocks)]

    interleaved: list[int] = []
    max_data_len = max(len(block) for block in data_blocks)
    for col in range(max_data_len):
        for block in data_blocks:
            if col < len(block):
                interleaved.append(block[col])

    for col in range(spec.ec_codewords_per_block):
        for ec_block in ec_blocks:
            interleaved.append(ec_block[col])

    return interleaved, full_blocks


def _codewords_to_bits(codewords: Sequence[int], remainder_bits: int) -> list[int]:
    bits: list[int] = []
    for cw in codewords:
        for shift in range(7, -1, -1):
            bits.append((cw >> shift) & 1)
    bits.extend([0] * remainder_bits)
    return bits


def compute_format_bits(ec_level: str, mask_id: int) -> int:
    """Compute the 15-bit BCH(15, 5) + 0x5412 masked format word."""
    ec_indicator = _EC_LEVEL_INDICATORS[ec_level.upper()]
    if not (0 <= mask_id <= 7):
        raise ValueError(f"mask_id must be 0..7, got {mask_id}")
    data = (ec_indicator << 3) | mask_id
    rem = data << 10
    for shift in range(4, -1, -1):
        if rem & (1 << (shift + 10)):
            rem ^= _FORMAT_GEN << shift
    return ((data << 10) | rem) ^ _FORMAT_MASK


def compute_version_bits(version: int) -> int:
    """Compute the 18-bit Golay(18, 6) version info word for Version >= 7."""
    if version < 7:
        raise ValueError("Version information only applies to Version >= 7")
    rem = version << 12
    for shift in range(5, -1, -1):
        if rem & (1 << (shift + 12)):
            rem ^= _VERSION_GEN << shift
    return (version << 12) | rem


def _init_function_matrix(version: int) -> tuple[list[list[bool]], list[list[bool]]]:
    """Initialize QR matrix and reserved-module mask with fixed function patterns."""
    size = 21 + 4 * (version - 1)
    matrix = [[False] * size for _ in range(size)]
    reserved = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, val: bool) -> None:
        matrix[r][c] = val
        reserved[r][c] = True

    def place_finder(top_r: int, left_c: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                rr = top_r + dr
                cc = left_c + dc
                if not (0 <= rr < size and 0 <= cc < size):
                    continue
                if dr in (-1, 7) or dc in (-1, 7):
                    set_func(rr, cc, False)
                elif dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4):
                    set_func(rr, cc, True)
                else:
                    set_func(rr, cc, False)

    # Three 7x7 finder patterns + 1-module separators
    place_finder(0, 0)
    place_finder(0, size - 7)
    place_finder(size - 7, 0)

    # Timing patterns (row 6 and column 6)
    for idx in range(8, size - 8):
        dark = idx % 2 == 0
        set_func(6, idx, dark)
        set_func(idx, 6, dark)

    # Alignment patterns (Version >= 2)
    coords = _ALIGNMENT_COORDS[version]
    for cr in coords:
        for cc in coords:
            if (
                (cr <= 8 and cc <= 8)
                or (cr <= 8 and cc >= size - 9)
                or (cr >= size - 9 and cc <= 8)
            ):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dist = max(abs(dr), abs(dc))
                    set_func(cr + dr, cc + dc, dist in (0, 2))

    # Dark module (4*V + 9, 8) == (size - 8, 8)
    set_func(size - 8, 8, True)

    # Reserve format information strips
    for i in range(9):
        if i != 6:
            reserved[8][i] = True
            reserved[i][8] = True
    for i in range(8):
        reserved[8][size - 1 - i] = True
    for i in range(7):
        reserved[size - 1 - i][8] = True

    # Version information blocks (Version >= 7)
    if version >= 7:
        ver_bits = compute_version_bits(version)
        for bit_idx in range(18):
            bit_val = bool((ver_bits >> bit_idx) & 1)
            a = size - 11 + (bit_idx % 3)
            b = bit_idx // 3
            set_func(a, b, bit_val)
            set_func(b, a, bit_val)

    return matrix, reserved


def _place_data_bits(
    matrix: list[list[bool]],
    reserved: list[list[bool]],
    bits: Sequence[int],
) -> None:
    size = len(matrix)
    bit_idx = 0
    total_bits = len(bits)
    col = size - 1
    going_up = True

    while col > 0:
        if col == 6:
            col -= 1
        row_range = range(size - 1, -1, -1) if going_up else range(size)
        for row in row_range:
            for dc in (0, 1):
                c = col - dc
                if not reserved[row][c]:
                    if bit_idx < total_bits:
                        matrix[row][c] = bool(bits[bit_idx])
                        bit_idx += 1
                    else:
                        matrix[row][c] = False
        col -= 2
        going_up = not going_up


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
        return (r * c) % 2 + (r * c) % 3 == 0
    if mask_id == 6:
        return ((r * c) % 2 + (r * c) % 3) % 2 == 0
    if mask_id == 7:
        return ((r + c) % 2 + (r * c) % 3) % 2 == 0
    raise ValueError(f"Invalid mask_id: {mask_id}")


def _write_format_info(matrix: list[list[bool]], ec_level: str, mask_id: int) -> None:
    size = len(matrix)
    fmt = compute_format_bits(ec_level, mask_id)

    def bit(pos: int) -> bool:
        return bool((fmt >> pos) & 1)

    # Top-left copy (MSB 14 down to LSB 0)
    top_left_coords = [
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    ]
    for idx, (r, c) in enumerate(top_left_coords):
        matrix[r][c] = bit(14 - idx)

    # Bottom-left + top-right copy (MSB 14 down to LSB 0)
    split_coords = [
        (size - 1, 8), (size - 2, 8), (size - 3, 8), (size - 4, 8),
        (size - 5, 8), (size - 6, 8), (size - 7, 8),
        (8, size - 8), (8, size - 7), (8, size - 6), (8, size - 5),
        (8, size - 4), (8, size - 3), (8, size - 2), (8, size - 1),
    ]
    for idx, (r, c) in enumerate(split_coords):
        matrix[r][c] = bit(14 - idx)


def _apply_mask_copy(
    base_matrix: list[list[bool]],
    reserved: list[list[bool]],
    ec_level: str,
    mask_id: int,
) -> list[list[bool]]:
    size = len(base_matrix)
    masked = [
        [
            (not base_matrix[r][c])
            if (not reserved[r][c] and _mask_condition(mask_id, r, c))
            else base_matrix[r][c]
            for c in range(size)
        ]
        for r in range(size)
    ]
    _write_format_info(masked, ec_level, mask_id)
    return masked


_PENALTY_PATTERN_A = (True, False, True, True, True, False, True, False, False, False, False)
_PENALTY_PATTERN_B = (False, False, False, False, True, False, True, True, True, False, True)


def _evaluate_penalty(matrix: list[list[bool]]) -> int:
    """Compute ISO/IEC 18004 mask evaluation penalty (rules 1-4)."""
    size = len(matrix)
    penalty = 0

    # Rule 1: 5+ consecutive same-colored modules in rows and columns
    for r in range(size):
        row = matrix[r]
        run_color = row[0]
        run_len = 1
        for c in range(1, size):
            if row[c] == run_color:
                run_len += 1
            else:
                if run_len >= 5:
                    penalty += 3 + (run_len - 5)
                run_color = row[c]
                run_len = 1
        if run_len >= 5:
            penalty += 3 + (run_len - 5)

    for c in range(size):
        run_color = matrix[0][c]
        run_len = 1
        for r in range(1, size):
            val = matrix[r][c]
            if val == run_color:
                run_len += 1
            else:
                if run_len >= 5:
                    penalty += 3 + (run_len - 5)
                run_color = val
                run_len = 1
        if run_len >= 5:
            penalty += 3 + (run_len - 5)

    # Rule 2: 2x2 same-colored blocks
    for r in range(size - 1):
        row0 = matrix[r]
        row1 = matrix[r + 1]
        for c in range(size - 1):
            val = row0[c]
            if row0[c + 1] == val and row1[c] == val and row1[c + 1] == val:
                penalty += 3

    # Rule 3: 1:1:3:1:1 pattern adjacent to 4 light modules
    for r in range(size):
        row = tuple(matrix[r])
        for c in range(size - 10):
            window = row[c: c + 11]
            if window == _PENALTY_PATTERN_A or window == _PENALTY_PATTERN_B:
                penalty += 40

    for c in range(size):
        col_vals = tuple(matrix[r][c] for r in range(size))
        for r in range(size - 10):
            window = col_vals[r: r + 11]
            if window == _PENALTY_PATTERN_A or window == _PENALTY_PATTERN_B:
                penalty += 40

    # Rule 4: dark module proportion deviation from 50%
    dark_count = sum(1 for row in matrix for cell in row if cell)
    total = size * size
    percent = (dark_count * 100) / total
    prev_mult = int(percent // 5) * 5
    next_mult = prev_mult + 5
    penalty += min(abs(prev_mult - 50), abs(next_mult - 50)) // 5 * 10

    return penalty


def encode_qr_blocks(
    data: str,
    ec_level: str = "M",
) -> tuple[VersionSpec, list[list[int]]]:
    """Encode *data* into VersionSpec and GF(256) RS-encoded codeword blocks."""
    if not isinstance(data, str):
        raise TypeError("data must be a string")
    payload = data.encode("utf-8")
    spec = select_version_spec(len(payload), ec_level=ec_level)
    data_cw = _encode_data_codewords(payload, spec)
    _, full_blocks = _split_and_interleave(data_cw, spec)
    return spec, full_blocks


def encode_qr_matrix(data: str, ec_level: str = "M") -> list[list[bool]]:
    """Encode *data* into an N x N QR boolean matrix (True = dark module)."""
    if not isinstance(data, str):
        raise TypeError("data must be a string")
    payload = data.encode("utf-8")
    spec = select_version_spec(len(payload), ec_level=ec_level)
    data_cw = _encode_data_codewords(payload, spec)
    interleaved, _ = _split_and_interleave(data_cw, spec)
    bitstream = _codewords_to_bits(interleaved, _REMAINDER_BITS[spec.version])

    base_matrix, reserved = _init_function_matrix(spec.version)
    _place_data_bits(base_matrix, reserved, bitstream)

    best_matrix: list[list[bool]] | None = None
    best_penalty: int | None = None
    for mask_id in range(8):
        candidate = _apply_mask_copy(base_matrix, reserved, spec.ec_level, mask_id)
        score = _evaluate_penalty(candidate)
        if best_penalty is None or score < best_penalty:
            best_penalty = score
            best_matrix = candidate

    assert best_matrix is not None
    return best_matrix


def render_terminal_qr(
    data: str,
    border: int = 2,
    ascii_only: bool = False,
) -> str:
    """Render *data* as a terminal QR code string.

    Uses Unicode half-blocks (▀/▄/█/' ') by default (light quiet-zone rendered
    with foreground ink so dark-background terminals stay scannable), or pure
    ASCII ('##' / '  ') when *ascii_only* is True.
    """
    if border < 0:
        raise ValueError("border must be non-negative")

    matrix = encode_qr_matrix(data)
    size = len(matrix)
    total = size + 2 * border

    def is_dark(r: int, c: int) -> bool:
        mr = r - border
        mc = c - border
        if 0 <= mr < size and 0 <= mc < size:
            return matrix[mr][mc]
        return False

    lines: list[str] = []
    if ascii_only:
        for r in range(total):
            lines.append("".join("##" if is_dark(r, c) else "  " for c in range(total)))
        return "\n".join(lines)

    for r in range(0, total, 2):
        row_chars: list[str] = []
        for c in range(total):
            top_light = not is_dark(r, c)
            bottom_light = not is_dark(r + 1, c) if (r + 1 < total) else True
            if top_light and bottom_light:
                row_chars.append("█")
            elif top_light:
                row_chars.append("▀")
            elif bottom_light:
                row_chars.append("▄")
            else:
                row_chars.append(" ")
        lines.append("".join(row_chars))
    return "\n".join(lines)


def render_svg(
    data: str,
    border: int = 4,
    module_size: int = 8,
) -> str:
    """Render *data* as a standalone, crisp offline SVG QR code string."""
    if border < 0:
        raise ValueError("border must be non-negative")
    if module_size <= 0:
        raise ValueError("module_size must be positive")

    matrix = encode_qr_matrix(data)
    size = len(matrix)
    total_modules = size + 2 * border
    canvas_px = total_modules * module_size

    # Coalesce horizontal runs per row so adjacent modules have no subpixel gaps.
    path_parts: list[str] = []
    for r, row in enumerate(matrix):
        y = (r + border) * module_size
        c = 0
        while c < size:
            if not row[c]:
                c += 1
                continue
            run_start = c
            while c < size and row[c]:
                c += 1
            x = (run_start + border) * module_size
            width = (c - run_start) * module_size
            path_parts.append(f"M{x} {y}h{width}v{module_size}h-{width}z")

    path_data = "".join(path_parts)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'viewBox="0 0 {canvas_px} {canvas_px}" '
        f'width="{canvas_px}" height="{canvas_px}" '
        f'shape-rendering="crispEdges" role="img" aria-label="QR Code">\n'
        f'  <rect width="{canvas_px}" height="{canvas_px}" fill="#ffffff"/>\n'
        f'  <path d="{path_data}" fill="#000000"/>\n'
        '</svg>'
    )
