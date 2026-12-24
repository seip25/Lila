"""Lila Framework Two-Factor Authentication (TOTP / RFC 6238).

Generates Base32 secrets, computes and validates 6-digit TOTP tokens with
replay protection, manages single-use recovery backup codes, and produces
scannable inline SVG QR codes for Google Authenticator / Authy with zero
external dependencies or third-party network calls.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import html
import json
import os
import secrets
import struct
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple


# ──────────────────────────────────────────────────────────────────────────────
# Pure-Python ISO/IEC 18004 QR Code encoder (Versions 1-12, ECC Level M, Byte)
# Guarantees scannable Google Authenticator QR SVGs without extra packages.
# ──────────────────────────────────────────────────────────────────────────────

# (total_codewords, ec_per_block, g1_blocks, g1_data, g2_blocks, g2_data)
_QR_M_PARAMS: Dict[int, Tuple[int, int, int, int, int, int]] = {
    1: (26, 10, 1, 16, 0, 0),
    2: (44, 16, 1, 28, 0, 0),
    3: (70, 26, 1, 44, 0, 0),
    4: (100, 18, 2, 32, 0, 0),
    5: (134, 24, 2, 43, 0, 0),
    6: (172, 16, 4, 27, 0, 0),
    7: (196, 18, 4, 31, 0, 0),
    8: (242, 22, 2, 38, 2, 39),
    9: (292, 22, 3, 36, 2, 37),
    10: (346, 26, 4, 43, 1, 44),
    11: (404, 30, 1, 50, 4, 51),
    12: (466, 22, 6, 36, 2, 37),
}

_QR_ALIGN_CENTERS: Dict[int, List[int]] = {
    1: [],
    2: [6, 18],
    3: [6, 22],
    4: [6, 26],
    5: [6, 30],
    6: [6, 34],
    7: [6, 22, 38],
    8: [6, 24, 42],
    9: [6, 26, 46],
    10: [6, 28, 50],
    11: [6, 30, 54],
    12: [6, 32, 58],
}

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256


def _init_gf256() -> None:
    x = 1
    for i in range(255):
        _GF_EXP[i] = x
        _GF_LOG[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        _GF_EXP[i] = _GF_EXP[i - 255]


_init_gf256()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(degree: int) -> List[int]:
    poly = [1]
    for i in range(degree):
        root = _GF_EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, root)
        poly = nxt
    return poly


def _rs_encode(data: List[int], ec_len: int) -> List[int]:
    gen = _rs_generator(ec_len)
    rem = list(data) + [0] * ec_len
    for i in range(len(data)):
        factor = rem[i]
        if factor != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], factor)
    return rem[len(data):]


def _bch_format_bits(ec_indicator: int, mask: int) -> int:
    data = ((ec_indicator & 0x3) << 3) | (mask & 0x7)
    rem = data << 10
    for i in range(4, -1, -1):
        if rem & (1 << (i + 10)):
            rem ^= 0x537 << i
    return ((data << 10) | rem) ^ 0x5412


def _bch_version_bits(version: int) -> int:
    rem = version << 12
    for i in range(5, -1, -1):
        if rem & (1 << (i + 12)):
            rem ^= 0x1F25 << i
    return (version << 12) | rem


def _qr_mask_cond(mask: int, r: int, c: int) -> bool:
    if mask == 0:
        return (r + c) % 2 == 0
    if mask == 1:
        return r % 2 == 0
    if mask == 2:
        return c % 3 == 0
    if mask == 3:
        return (r + c) % 3 == 0
    if mask == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _qr_penalty(grid: List[List[int]]) -> int:
    n = len(grid)
    score = 0
    # Rule 1: runs of 5+ same color in rows/cols
    for r in range(n):
        run_c = grid[r][0]
        run_len = 1
        for c in range(1, n):
            if grid[r][c] == run_c:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_c = grid[r][c]
                run_len = 1
        if run_len >= 5:
            score += 3 + (run_len - 5)
    for c in range(n):
        run_c = grid[0][c]
        run_len = 1
        for r in range(1, n):
            if grid[r][c] == run_c:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_c = grid[r][c]
                run_len = 1
        if run_len >= 5:
            score += 3 + (run_len - 5)
    # Rule 2: 2x2 blocks
    for r in range(n - 1):
        row0 = grid[r]
        row1 = grid[r + 1]
        for c in range(n - 1):
            v = row0[c]
            if v == row0[c + 1] == row1[c] == row1[c + 1]:
                score += 3
    # Rule 3: finder-like patterns
    p1 = (1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0)
    p2 = (0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1)
    for r in range(n):
        row = grid[r]
        for c in range(n - 10):
            seg = tuple(row[c:c + 11])
            if seg == p1 or seg == p2:
                score += 40
    for c in range(n):
        for r in range(n - 10):
            seg = tuple(grid[r + k][c] for k in range(11))
            if seg == p1 or seg == p2:
                score += 40
    # Rule 4: dark module balance
    dark = sum(sum(row) for row in grid)
    total = n * n
    k = abs(dark * 20 - total * 10) // total
    score += k * 10
    return score


def _encode_qr_matrix(payload: str) -> Optional[List[List[int]]]:
    """Encodes UTF-8 text into a QR matrix (Versions 1-12, Level M, Byte mode)."""
    data = payload.encode("utf-8")
    version = None
    for v in range(1, 13):
        _, _, g1_b, g1_d, g2_b, g2_d = _QR_M_PARAMS[v]
        data_cw = g1_b * g1_d + g2_b * g2_d
        count_bits = 8 if v <= 9 else 16
        # 4-bit mode + count_bits + 8*len(data) must fit in data_cw * 8
        if 4 + count_bits + len(data) * 8 <= data_cw * 8:
            version = v
            break
    if version is None:
        return None

    _, ec_len, g1_b, g1_d, g2_b, g2_d = _QR_M_PARAMS[version]
    data_cw = g1_b * g1_d + g2_b * g2_d
    count_bits = 8 if version <= 9 else 16

    # Build bit stream: Byte mode (0100) + length + data + terminator + pad
    bits: List[int] = [0, 1, 0, 0]
    for shift in range(count_bits - 1, -1, -1):
        bits.append((len(data) >> shift) & 1)
    for b in data:
        for shift in range(7, -1, -1):
            bits.append((b >> shift) & 1)

    max_bits = data_cw * 8
    term = min(4, max_bits - len(bits))
    bits.extend([0] * term)
    if len(bits) % 8:
        bits.extend([0] * (8 - (len(bits) % 8)))

    codewords: List[int] = []
    for i in range(0, len(bits), 8):
        val = 0
        for bit in bits[i:i + 8]:
            val = (val << 1) | bit
        codewords.append(val)

    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(codewords) < data_cw:
        codewords.append(pad_bytes[pad_idx & 1])
        pad_idx += 1

    # Split into RS blocks & compute EC codewords
    data_blocks: List[List[int]] = []
    ec_blocks: List[List[int]] = []
    offset = 0
    for _ in range(g1_b):
        blk = codewords[offset:offset + g1_d]
        offset += g1_d
        data_blocks.append(blk)
        ec_blocks.append(_rs_encode(blk, ec_len))
    for _ in range(g2_b):
        blk = codewords[offset:offset + g2_d]
        offset += g2_d
        data_blocks.append(blk)
        ec_blocks.append(_rs_encode(blk, ec_len))

    # Interleave data then EC codewords
    stream_bytes: List[int] = []
    max_d = max(len(b) for b in data_blocks)
    for i in range(max_d):
        for blk in data_blocks:
            if i < len(blk):
                stream_bytes.append(blk[i])
    for i in range(ec_len):
        for blk in ec_blocks:
            stream_bytes.append(blk[i])

    stream_bits: List[int] = []
    for b in stream_bytes:
        for shift in range(7, -1, -1):
            stream_bits.append((b >> shift) & 1)

    n = 17 + 4 * version
    base = [[0] * n for _ in range(n)]
    func = [[False] * n for _ in range(n)]

    def _set_func(r: int, c: int, val: int) -> None:
        if 0 <= r < n and 0 <= c < n:
            base[r][c] = val
            func[r][c] = True

    def _finder(r0: int, c0: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if 0 <= r < n and 0 <= c < n:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    on_border = dr in (0, 6) or dc in (0, 6)
                    in_center = 2 <= dr <= 4 and 2 <= dc <= 4
                    _set_func(r, c, 1 if (in_outer and (on_border or in_center)) else 0)

    _finder(0, 0)
    _finder(0, n - 7)
    _finder(n - 7, 0)

    # Alignment patterns
    centers = _QR_ALIGN_CENTERS[version]
    for r0 in centers:
        for c0 in centers:
            if (r0 <= 8 and c0 <= 8) or (r0 <= 8 and c0 >= n - 9) or (r0 >= n - 9 and c0 <= 8):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    val = 1 if (max(abs(dr), abs(dc)) in (0, 2)) else 0
                    _set_func(r0 + dr, c0 + dc, val)

    # Timing patterns
    for i in range(8, n - 8):
        bit = 1 if i % 2 == 0 else 0
        if not func[6][i]:
            _set_func(6, i, bit)
        if not func[i][6]:
            _set_func(i, 6, bit)

    # Dark module
    _set_func(4 * version + 9, 8, 1)

    # Reserve format info cells
    for i in range(9):
        if not func[8][i]:
            func[8][i] = True
        if not func[i][8]:
            func[i][8] = True
    for i in range(8):
        func[8][n - 1 - i] = True
        func[n - 1 - i][8] = True

    # Version info (V >= 7)
    if version >= 7:
        vbits = _bch_version_bits(version)
        for i in range(18):
            bit = (vbits >> i) & 1
            r = i // 3
            c = n - 11 + (i % 3)
            _set_func(r, c, bit)
            _set_func(c, r, bit)

    # Place data bits (2-column zigzag right-to-left, skipping col 6)
    bit_idx = 0
    col = n - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(n - 1, -1, -1) if upward else range(n)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not func[r][c]:
                    if bit_idx < len(stream_bits):
                        base[r][c] = stream_bits[bit_idx]
                        bit_idx += 1
                    else:
                        base[r][c] = 0
        upward = not upward
        col -= 2

    def _apply_format(grid: List[List[int]], mask: int) -> None:
        # Level M indicator is 0b00
        fmt = _bch_format_bits(0b00, mask)
        # Copy 1 around top-left finder
        coords_tl = [
            (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
            (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
        ]
        # Copy 2 split between bottom-left and top-right
        coords_split = [
            (n - 1, 8), (n - 2, 8), (n - 3, 8), (n - 4, 8), (n - 5, 8), (n - 6, 8), (n - 7, 8),
            (8, n - 8), (8, n - 7), (8, n - 6), (8, n - 5), (8, n - 4), (8, n - 3), (8, n - 2), (8, n - 1),
        ]
        for i in range(15):
            bit = (fmt >> (14 - i)) & 1
            r1, c1 = coords_tl[i]
            grid[r1][c1] = bit
            r2, c2 = coords_split[i]
            grid[r2][c2] = bit

    best_grid: Optional[List[List[int]]] = None
    best_score = 10**9
    for mask in range(8):
        cand = [row[:] for row in base]
        for r in range(n):
            for c in range(n):
                if not func[r][c] and _qr_mask_cond(mask, r, c):
                    cand[r][c] ^= 1
        _apply_format(cand, mask)
        sc = _qr_penalty(cand)
        if sc < best_score:
            best_score = sc
            best_grid = cand
    return best_grid


def _matrix_to_svg(grid: List[List[int]], size: int = 220, border: int = 4) -> str:
    n = len(grid)
    total = n + border * 2
    paths: List[str] = []
    for r, row in enumerate(grid):
        c = 0
        while c < n:
            if row[c]:
                start = c
                while c < n and row[c]:
                    c += 1
                width = c - start
                paths.append(f"M{start + border},{r + border}h{width}v1h-{width}z")
            else:
                c += 1
    d = "".join(paths)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'width="{size}" height="{size}" role="img" aria-label="Google Authenticator QR code" '
        f'shape-rendering="crispEdges">'
        f'<rect width="{total}" height="{total}" fill="#ffffff"/>'
        f'<path d="{d}" fill="#0f172a"/>'
        f"</svg>"
    )


# ──────────────────────────────────────────────────────────────────────────────
# TOTP Engine + Replay Protection + Recovery Backup Codes
# ──────────────────────────────────────────────────────────────────────────────

_BACKUP_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_REPLAY_LOCK = threading.Lock()
_REPLAY_USED: Dict[str, float] = {}
_REPLAY_MAX = 4096


def _replay_cleanup(now: float) -> None:
    if len(_REPLAY_USED) > _REPLAY_MAX // 2:
        expired = [k for k, exp in _REPLAY_USED.items() if exp <= now]
        for k in expired:
            _REPLAY_USED.pop(k, None)
    if len(_REPLAY_USED) > _REPLAY_MAX:
        # Evict oldest entries
        for k in list(_REPLAY_USED.keys())[: len(_REPLAY_USED) - _REPLAY_MAX]:
            _REPLAY_USED.pop(k, None)


def _normalize_backup_code(code: str) -> str:
    return "".join(ch for ch in str(code or "").strip().upper() if ch.isalnum())


class TwoFactor:
    """RFC 6238 TOTP Engine with replay protection, backup codes, and inline QR SVG."""

    @staticmethod
    def generate_secret(length: int = 20) -> str:
        """Generates a random Base32 secret (160 bits / 32 chars if length=32, 20 chars default)."""
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
        return "".join(secrets.choice(alphabet) for _ in range(length))

    @staticmethod
    def get_totp_code(secret: str, interval: int = 30, for_time: Optional[float] = None) -> str:
        """Computes 6-digit TOTP code for timestamp according to RFC 6238."""
        if for_time is None:
            for_time = time.time()

        secret_clean = str(secret or "").upper().replace(" ", "").rstrip("=")
        if not secret_clean:
            raise ValueError("Empty TOTP secret")
        missing_padding = len(secret_clean) % 8
        if missing_padding:
            secret_clean += "=" * (8 - missing_padding)

        key = base64.b32decode(secret_clean, casefold=True)
        time_counter = int(for_time // interval)
        msg = struct.pack(">Q", time_counter)
        hmac_digest = hmac.new(key, msg, hashlib.sha1).digest()

        offset = hmac_digest[-1] & 0x0F
        code_int = struct.unpack(">I", hmac_digest[offset:offset + 4])[0] & 0x7FFFFFFF
        otp = code_int % 1000000
        return f"{otp:06d}"

    @classmethod
    def _match_step(
        cls, secret: str, code: str, window: int = 1, interval: int = 30, now: Optional[float] = None
    ) -> Optional[int]:
        if not secret or not code:
            return None
        clean_code = str(code).strip().replace(" ", "").replace("-", "")
        if len(clean_code) != 6 or not clean_code.isdigit():
            return None
        ts = time.time() if now is None else now
        for i in range(-window, window + 1):
            target_time = ts + (i * interval)
            try:
                expected = cls.get_totp_code(secret, interval=interval, for_time=target_time)
            except (binascii.Error, ValueError, TypeError):
                return None
            if hmac.compare_digest(expected, clean_code):
                return int(target_time // interval)
        return None

    @classmethod
    def verify_code(
        cls,
        secret: str,
        code: str,
        window: int = 1,
        interval: int = 30,
        subject: Optional[str] = None,
    ) -> bool:
        """Verifies a 6-digit TOTP code with optional replay protection per ``subject``."""
        now = time.time()
        matched_step = cls._match_step(secret, code, window=window, interval=interval, now=now)
        if matched_step is None:
            return False

        if subject:
            replay_key = f"totp:used:{subject}:{matched_step}"
            ttl = interval * (window + 2)
            with _REPLAY_LOCK:
                _replay_cleanup(now)
                if _REPLAY_USED.get(replay_key, 0.0) > now:
                    return False
                _REPLAY_USED[replay_key] = now + ttl
        return True

    @classmethod
    async def verify_code_async(
        cls,
        secret: str,
        code: str,
        window: int = 1,
        interval: int = 30,
        subject: Optional[str] = None,
    ) -> bool:
        """Async TOTP verification with shared Cache-backed replay protection across workers."""
        now = time.time()
        matched_step = cls._match_step(secret, code, window=window, interval=interval, now=now)
        if matched_step is None:
            return False

        if subject:
            replay_key = f"totp:used:{subject}:{matched_step}"
            ttl = interval * (window + 2)
            # Claim the code in one step, first in this process and then in the
            # shared Cache. A separate get + set lets parallel requests on other
            # workers read "unused" and all accept the same code.
            with _REPLAY_LOCK:
                _replay_cleanup(now)
                if _REPLAY_USED.get(replay_key, 0.0) > now:
                    return False
                _REPLAY_USED[replay_key] = now + ttl
            try:
                from lila.core.cache import Cache

                if await Cache.incr_async(replay_key, ttl=ttl) > 1:
                    return False
            except Exception:
                pass
        return True

    @staticmethod
    def get_otpauth_url(secret: str, user_label: str, issuer: str = "LilaApp") -> str:
        """Returns otpauth:// URI compatible with Google Authenticator and Authy."""
        label_encoded = urllib.parse.quote(f"{issuer}:{user_label}")
        issuer_encoded = urllib.parse.quote(issuer)
        return (
            f"otpauth://totp/{label_encoded}?secret={secret}"
            f"&issuer={issuer_encoded}&algorithm=SHA1&digits=6&period=30"
        )

    provisioning_uri = get_otpauth_url

    @classmethod
    def generate_qr_svg(cls, otpauth_uri: str, size: int = 220) -> str:
        """Generates a scannable inline QR Code SVG for Google Authenticator.

        Uses ``qrcode`` or ``segno`` when installed, and otherwise uses Lila's
        built-in pure-Python ISO/IEC 18004 QR encoder — never sending secrets
        to any third-party service.
        """
        try:
            import qrcode
            import qrcode.image.svg
            import io

            factory = qrcode.image.svg.SvgPathImage
            img = qrcode.make(otpauth_uri, image_factory=factory, box_size=10)
            buf = io.BytesIO()
            img.save(buf)
            return buf.getvalue().decode("utf-8")
        except ImportError:
            pass

        try:
            import segno
            import io

            qr = segno.make(otpauth_uri)
            buf = io.BytesIO()
            qr.save(buf, kind="svg", border=2, dark="#0f172a", light="#ffffff")
            return buf.getvalue().decode("utf-8")
        except ImportError:
            pass

        matrix = _encode_qr_matrix(otpauth_uri)
        if matrix is not None:
            return _matrix_to_svg(matrix, size=size)

        # Fallback only if URI exceeds Version 12 (>287 UTF-8 bytes)
        return (
            '<div class="flex flex-col items-center justify-center gap-3 p-4 bg-white rounded-2xl border border-slate-200 dark:border-slate-800">'
            '<p class="text-xs text-slate-500 m-0">Add this account manually in Google Authenticator:</p>'
            f'<code class="text-[11px] break-all bg-slate-50 p-2 rounded">{html.escape(otpauth_uri)}</code>'
            "</div>"
        )

    qr_svg = generate_qr_svg

    # ── Recovery / Backup Codes ───────────────────────────────────────────────

    @staticmethod
    def generate_backup_codes(count: int = 8) -> List[str]:
        """Generates ``count`` human-readable single-use recovery codes (e.g. ABCD-EF12)."""
        codes: List[str] = []
        for _ in range(max(1, min(count, 20))):
            raw = "".join(secrets.choice(_BACKUP_ALPHABET) for _ in range(8))
            codes.append(f"{raw[:4]}-{raw[4:]}")
        return codes

    @staticmethod
    def hash_backup_codes(codes: List[str]) -> str:
        """Hashes backup codes with SHA-256 and returns a JSON array string for DB storage."""
        digests = [
            hashlib.sha256(_normalize_backup_code(c).encode("utf-8")).hexdigest()
            for c in codes
            if _normalize_backup_code(c)
        ]
        return json.dumps(digests)

    @staticmethod
    def count_backup_codes(stored_json: Optional[str]) -> int:
        if not stored_json:
            return 0
        try:
            parsed = json.loads(stored_json)
            return len(parsed) if isinstance(parsed, list) else 0
        except Exception:
            return 0

    @staticmethod
    def verify_backup_code(code: str, stored_json: Optional[str]) -> Tuple[bool, Optional[str]]:
        """Verifies a single-use recovery code and consumes it.

        Returns ``(True, updated_json)`` when valid, or ``(False, stored_json)``.
        """
        norm = _normalize_backup_code(code)
        if not norm or not stored_json:
            return False, stored_json
        try:
            digests = json.loads(stored_json)
        except Exception:
            return False, stored_json
        if not isinstance(digests, list):
            return False, stored_json

        candidate = hashlib.sha256(norm.encode("utf-8")).hexdigest()
        matched_idx = -1
        for idx, stored in enumerate(digests):
            if isinstance(stored, str) and hmac.compare_digest(stored, candidate):
                matched_idx = idx
        if matched_idx < 0:
            return False, stored_json

        remaining = [d for i, d in enumerate(digests) if i != matched_idx]
        return True, json.dumps(remaining)

    @staticmethod
    async def use_backup_code_async(row: Any, code: str, column: str = "totp_backup_codes") -> bool:
        """Verifies a recovery code of ``row`` (a model instance) and spends it.

        Use this to sign in instead of ``verify_backup_code`` plus an update:
        between those two steps a parallel request could reuse the code, or
        write back a list where codes already spent are valid again.
        """
        from sqlalchemy import select

        model = type(row)
        row_id = getattr(row, model._primary_key)
        stored = getattr(row, column, None)
        for _ in range(20):  # each retry means that another code was spent meanwhile
            valid, remaining = TwoFactor.verify_backup_code(code, stored)
            if not valid:
                return False
            if await model.update_if_async(row_id, {column: stored}, {column: remaining}):
                return True
            async with model.get_connection().transaction() as session:
                query = select(getattr(model, column)).where(getattr(model, model._primary_key) == row_id)
                stored = (await session.execute(query)).scalar()
        return False


TOTP = TwoFactor
