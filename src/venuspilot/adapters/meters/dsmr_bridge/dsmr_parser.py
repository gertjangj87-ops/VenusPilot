"""Strict DSMR 4.x/5.x ASCII + CRC16-IBM telegram parser and stream reassembler."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import re
import time

from venuspilot.core.models import MeterReading

logger = logging.getLogger("venuspilot.p1_bridge")

# OBIS patterns (DSMR 4.x / 5.x)
_RE_IMPORT_KW = re.compile(r"^1-0:1\.7\.0\(([0-9]+(?:\.[0-9]+)?)\*kW\)", re.MULTILINE)
_RE_EXPORT_KW = re.compile(r"^1-0:2\.7\.0\(([0-9]+(?:\.[0-9]+)?)\*kW\)", re.MULTILINE)
_RE_IMPORT_T1 = re.compile(r"^1-0:1\.8\.1\(([0-9]+(?:\.[0-9]+)?)\*kWh\)", re.MULTILINE)
_RE_IMPORT_T2 = re.compile(r"^1-0:1\.8\.2\(([0-9]+(?:\.[0-9]+)?)\*kWh\)", re.MULTILINE)
_RE_EXPORT_T1 = re.compile(r"^1-0:2\.8\.1\(([0-9]+(?:\.[0-9]+)?)\*kWh\)", re.MULTILINE)
_RE_EXPORT_T2 = re.compile(r"^1-0:2\.8\.2\(([0-9]+(?:\.[0-9]+)?)\*kWh\)", re.MULTILINE)

_MAX_BUFFER_BYTES = 32_768
_HEX_BYTES = frozenset(b"0123456789abcdefABCDEF")


def _to_raw_bytes(telegram: bytes | bytearray | str) -> bytes:
    if isinstance(telegram, bytes):
        return telegram
    if isinstance(telegram, bytearray):
        return bytes(telegram)
    return telegram.encode("utf-8")


def has_non_ascii_bytes(payload: bytes | bytearray) -> bool:
    """Return True if any byte >= 0x80 is present (wire corruption in ASCII DSMR frame)."""
    return any(b >= 0x80 for b in payload)


def compute_dsmr_crc16(payload: bytes) -> int:
    """Compute standard DSMR CRC16-IBM (poly 0xA001, init 0x0000)."""
    crc = 0x0000
    for byte in payload:
        crc ^= byte
        for _ in range(8):
            if crc & 0x0001:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc & 0xFFFF


def verify_dsmr_crc(
    telegram: bytes | bytearray | str,
    *,
    allow_empty_crc: bool = False,
) -> bool:
    """Verify strict ASCII integrity and CRC16 suffix (`!<4 hex>`) on raw DSMR bytes."""
    raw = _to_raw_bytes(telegram)
    if has_non_ascii_bytes(raw):
        return False

    bang_idx = raw.rfind(b"!")
    if not raw.startswith(b"/") or bang_idx == -1:
        return False

    checksum_bytes = raw[bang_idx + 1 :].strip()
    if not checksum_bytes:
        return bool(allow_empty_crc)
    if len(checksum_bytes) != 4 or not all(b in _HEX_BYTES for b in checksum_bytes):
        return False

    expected = int(checksum_bytes.decode("ascii"), 16)
    actual = compute_dsmr_crc16(raw[: bang_idx + 1])
    return actual == expected


def parse_dsmr_telegram(
    telegram: bytes | bytearray | str,
    *,
    now: datetime | None = None,
    now_mono: float | None = None,
    validate_crc: bool = True,
    allow_empty_crc: bool = False,
    max_plausible_power_w: float = 30000.0,
) -> MeterReading | None:
    """Parse a single raw DSMR telegram into a net total-power MeterReading."""
    raw = _to_raw_bytes(telegram)
    if has_non_ascii_bytes(raw):
        logger.warning("Dropping DSMR telegram containing non-ASCII bytes (>= 0x80)")
        return None

    if validate_crc and not verify_dsmr_crc(raw, allow_empty_crc=allow_empty_crc):
        logger.warning("Dropping DSMR telegram with invalid CRC16")
        return None

    text = raw.decode("ascii")
    m_imp = _RE_IMPORT_KW.search(text)
    m_exp = _RE_EXPORT_KW.search(text)
    if m_imp is None or m_exp is None:
        logger.warning(
            "Dropping DSMR telegram missing required OBIS 1-0:1.7.0 or 1-0:2.7.0"
        )
        return None

    import_w = round(float(m_imp.group(1)) * 1000.0, 1)
    export_w = round(float(m_exp.group(1)) * 1000.0, 1)
    net_power_w = round(import_w - export_w, 1)

    if (
        abs(net_power_w) > max_plausible_power_w
        or import_w > max_plausible_power_w
        or export_w > max_plausible_power_w
    ):
        logger.warning(
            "Dropping implausible DSMR power spike (net=%.1f W, imp=%.1f W, exp=%.1f W > %.0f W limit)",
            net_power_w,
            import_w,
            export_w,
            max_plausible_power_w,
        )
        return None

    def _opt_float(pattern: re.Pattern[str]) -> float | None:
        match = pattern.search(text)
        return float(match.group(1)) if match else None

    ts = now or datetime.now(timezone.utc)
    rx_mono = now_mono if now_mono is not None else (None if now is not None else time.monotonic())
    return MeterReading(
        power_w=net_power_w,
        import_w=import_w,
        export_w=export_w,
        import_t1_kwh=_opt_float(_RE_IMPORT_T1),
        import_t2_kwh=_opt_float(_RE_IMPORT_T2),
        export_t1_kwh=_opt_float(_RE_EXPORT_T1),
        export_t2_kwh=_opt_float(_RE_EXPORT_T2),
        updated_at=ts,
        received_monotonic=rx_mono,
        stale=False,
        age_s=0.0,
    )


class DsmrStreamBuffer:
    """Reassembles raw DSMR telegrams as `bytes` from potentially fragmented stream chunks."""

    def __init__(self) -> None:
        self._buf: bytearray = bytearray()

    def feed(self, chunk: bytes | bytearray | str) -> list[bytes]:
        if isinstance(chunk, (bytes, bytearray)):
            self._buf.extend(chunk)
        else:
            self._buf.extend(chunk.encode("utf-8"))

        telegrams: list[bytes] = []
        while True:
            start = self._buf.find(b"/")
            if start == -1:
                self._buf.clear()
                break
            if start > 0:
                del self._buf[:start]

            bang = self._buf.find(b"!", 1)
            if bang == -1:
                break

            after_bang = self._buf[bang + 1 :]
            if len(after_bang) < 4 and b"\n" not in after_bang:
                break

            if len(after_bang) >= 4 and all(b in _HEX_BYTES for b in after_bang[:4]):
                end = bang + 5
            else:
                nl = after_bang.find(b"\n")
                end = bang + 1 + nl if nl != -1 else bang + 5

            telegrams.append(bytes(self._buf[:end]))
            del self._buf[:end]

        if len(self._buf) > _MAX_BUFFER_BYTES:
            last_slash = self._buf.rfind(b"/")
            if last_slash > 0 and (len(self._buf) - last_slash) <= _MAX_BUFFER_BYTES:
                del self._buf[:last_slash]
            else:
                self._buf.clear()

        return telegrams
