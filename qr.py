"""Pure-Python Byte-mode QR code generator (Versions 1-8, ECC Level L).

Produces standard ISO/IEC 18004 QR matrices for Wi-Fi joining payloads
(WIFI:T:...;S:...;P:...;;) without third-party packages.
"""

from __future__ import annotations

# (data_codewords_per_block, ec_codewords_per_block, block_count, align_centers)
_VERSIONS = {
    1: (19, 7, 1, ()),
    2: (34, 10, 1, (6, 18)),
    3: (55, 15, 1, (6, 22)),
    4: (80, 20, 1, (6, 26)),
    5: (108, 26, 1, (6, 30)),
    6: (68, 18, 2, (6, 34)),
    7: (78, 20, 2, (6, 22, 38)),
    8: (97, 24, 2, (6, 24, 42)),
}


def wifi_escape(value: str) -> str:
    """Escape special QR Wi-Fi delimiters (\\ ; , : \")."""
    out = []
    for ch in value or "":
        if ch in {"\\", ";", ",", ":", '"'}:
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def wifi_payload(ssid: str, password: str = "", security: str = "wpa2") -> str:
    """Return a standard ZXing/Android/iOS Wi-Fi QR URI."""
    sec = (security or "wpa2").lower()
    if sec in {"open", "owe", "nopass", ""}:
        auth = "nopass"
        pwd = ""
    else:
        auth = "WPA"
        pwd = f"P:{wifi_escape(password)};"
    return f"WIFI:T:{auth};S:{wifi_escape(ssid)};{pwd};"


def _gf_mul(x: int, y: int) -> int:
    z = 0
    for _ in range(8):
        if y & 1:
            z ^= x
        y >>= 1
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    return z


def _rs_generator(degree: int) -> list[int]:
    poly = [1]
    root = 1
    for _ in range(degree):
        nxt = [0] * (len(poly) + 1)
        for i, coef in enumerate(poly):
            nxt[i] ^= coef
            nxt[i + 1] ^= _gf_mul(coef, root)
        poly = nxt
        root = _gf_mul(root, 2)
    return poly


def _rs_remainder(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_generator(ec_len)
    rem = [0] * ec_len
    for byte in data:
        factor = byte ^ rem[0]
        rem = rem[1:] + [0]
        for i in range(ec_len):
            rem[i] ^= _gf_mul(gen[i + 1], factor)
    return rem


def _append_bits(bits: list[int], value: int, length: int) -> None:
    for shift in range(length - 1, -1, -1):
        bits.append((value >> shift) & 1)


def _encode_data_codewords(payload: bytes) -> tuple[int, list[int]]:
    length = len(payload)
    for version, (dcw, _ecc, blocks, _align) in _VERSIONS.items():
        total_data = dcw * blocks
        if length <= total_data - 2:
            bits: list[int] = []
            _append_bits(bits, 0b0100, 4)  # Byte mode
            _append_bits(bits, length, 8)
            for b in payload:
                _append_bits(bits, b, 8)
            cap_bits = total_data * 8
            _append_bits(bits, 0, min(4, cap_bits - len(bits)))
            while len(bits) % 8:
                bits.append(0)
            codewords = []
            for i in range(0, len(bits), 8):
                val = 0
                for bit in bits[i : i + 8]:
                    val = (val << 1) | bit
                codewords.append(val)
            pad_toggle = 0
            while len(codewords) < total_data:
                codewords.append(0x11 if pad_toggle else 0xEC)
                pad_toggle ^= 1
            return version, codewords
    raise ValueError("Payload is too long for QR Version 8.")


def _interleave(version: int, codewords: list[int]) -> list[int]:
    dcw, ec_len, blocks, _align = _VERSIONS[version]
    data_blocks = [codewords[i * dcw : (i + 1) * dcw] for i in range(blocks)]
    ec_blocks = [_rs_remainder(blk, ec_len) for blk in data_blocks]
    out: list[int] = []
    for i in range(dcw):
        for blk in data_blocks:
            out.append(blk[i])
    for i in range(ec_len):
        for blk in ec_blocks:
            out.append(blk[i])
    return out


def _draw_function_patterns(version: int) -> tuple[list[list[bool]], list[list[bool]]]:
    size = 17 + 4 * version
    modules = [[False] * size for _ in range(size)]
    function = [[False] * size for _ in range(size)]

    def set_fn(r: int, c: int, val: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            modules[r][c] = val
            function[r][c] = True

    def draw_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                dist = max(abs(dr - 3), abs(dc - 3))
                set_fn(r, c, dist != 2 and dist != 4)

    def draw_align(center_r: int, center_c: int) -> None:
        for dr in range(-2, 3):
            for dc in range(-2, 3):
                dist = max(abs(dr), abs(dc))
                set_fn(center_r + dr, center_c + dc, dist != 1)

    draw_finder(0, 0)
    draw_finder(0, size - 7)
    draw_finder(size - 7, 0)

    centers = _VERSIONS[version][3]
    for r in centers:
        for c in centers:
            if (r == 6 and c == 6) or (r == 6 and c == size - 7) or (r == size - 7 and c == 6):
                continue
            draw_align(r, c)

    for i in range(8, size - 8):
        dark = i % 2 == 0
        set_fn(6, i, dark)
        set_fn(i, 6, dark)

    set_fn(4 * version + 9, 8, True)

    # Reserve format bits
    for i in range(9):
        if i != 6:
            set_fn(8, i, False)
            set_fn(i, 8, False)
    for i in range(8):
        set_fn(8, size - 1 - i, False)
        if i < 7:
            set_fn(size - 1 - i, 8, False)

    # Version info for V >= 7
    if version >= 7:
        rem = version
        for _ in range(12):
            rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
        bits = (version << 12) | rem
        for i in range(18):
            bit = bool((bits >> i) & 1)
            a, b = size - 11 + (i % 3), i // 3
            set_fn(a, b, bit)
            set_fn(b, a, bit)

    return modules, function


def _draw_format_bits(modules: list[list[bool]], mask: int) -> None:
    size = len(modules)
    # ECC Level L = 01
    data = (0b01 << 3) | mask
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    bits = ((data << 10) | rem) ^ 0x5412
    for i in range(6):
        modules[8][i] = bool((bits >> i) & 1)
    modules[8][7] = bool((bits >> 6) & 1)
    modules[8][8] = bool((bits >> 7) & 1)
    modules[7][8] = bool((bits >> 8) & 1)
    for i in range(9, 15):
        modules[14 - i][8] = bool((bits >> i) & 1)
    for i in range(8):
        modules[8][size - 1 - i] = bool((bits >> i) & 1)
    for i in range(8, 15):
        modules[size - 15 + i][8] = bool((bits >> i) & 1)
    modules[size - 8][8] = True


def _apply_codewords_and_mask(
    base_modules: list[list[bool]], function: list[list[bool]], stream: list[int], mask: int
) -> list[list[bool]]:
    size = len(base_modules)
    modules = [row[:] for row in base_modules]
    bit_idx = 0
    total_bits = len(stream) * 8

    def mask_bit(r: int, c: int) -> bool:
        if mask == 0:
            return (r + c) % 2 == 0
        if mask == 1:
            return r % 2 == 0
        if mask == 2:
            return c % 3 == 0
        if mask == 3:
            return (r + c) % 3 == 0
        if mask == 4:
            return (r // 2 + c // 3) % 2 == 0
        if mask == 5:
            return (r * c) % 2 + (r * c) % 3 == 0
        if mask == 6:
            return ((r * c) % 2 + (r * c) % 3) % 2 == 0
        return ((r + c) % 2 + (r * c) % 3) % 2 == 0

    upward = True
    col = size - 1
    while col >= 1:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, 1):
                c = col - dc
                if function[r][c]:
                    continue
                bit = False
                if bit_idx < total_bits:
                    byte = stream[bit_idx >> 3]
                    bit = bool((byte >> (7 - (bit_idx & 7))) & 1)
                    bit_idx += 1
                modules[r][c] = bit ^ mask_bit(r, c)
        col -= 2
        upward = not upward
    _draw_format_bits(modules, mask)
    return modules


def _penalty(modules: list[list[bool]]) -> int:
    size = len(modules)
    score = 0
    for line_is_row in (True, False):
        for i in range(size):
            run_color = None
            run_len = 0
            for j in range(size):
                val = modules[i][j] if line_is_row else modules[j][i]
                if val == run_color:
                    run_len += 1
                else:
                    if run_len >= 5:
                        score += 3 + (run_len - 5)
                    run_color = val
                    run_len = 1
            if run_len >= 5:
                score += 3 + (run_len - 5)
    for r in range(size - 1):
        for c in range(size - 1):
            v = modules[r][c]
            if v == modules[r][c + 1] == modules[r + 1][c] == modules[r + 1][c + 1]:
                score += 3
    dark = sum(1 for row in modules for cell in row if cell)
    percent = (dark * 100) // (size * size)
    score += (abs(percent - 50) // 5) * 10
    return score


def encode_matrix(text: str) -> list[list[bool]]:
    """Encode UTF-8 text into a boolean QR matrix (True = dark module)."""
    payload = (text or "").encode("utf-8")
    version, codewords = _encode_data_codewords(payload)
    stream = _interleave(version, codewords)
    base_modules, function = _draw_function_patterns(version)
    best = None
    best_score = None
    for mask in range(8):
        cand = _apply_codewords_and_mask(base_modules, function, stream, mask)
        score = _penalty(cand)
        if best_score is None or score < best_score:
            best = cand
            best_score = score
    assert best is not None
    return best

