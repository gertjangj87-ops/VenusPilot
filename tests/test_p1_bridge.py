"""Tests for the standalone Homey Energy Dongle P1-Bridge."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from venuspilot.core.config import P1BridgeConfig
from venuspilot.p1_bridge import (
    DsmrStreamBuffer,
    compute_dsmr_crc16,
    create_p1_bridge_app,
    parse_dsmr_telegram,
    verify_dsmr_crc,
)


def _make_dsmr(
    import_kw: str = "01.250",
    export_kw: str = "00.000",
    include_totals: bool = True,
    l1_imp: str = "05.000",  # Deliberately mismatched phase value to verify it is NOT used
) -> str:
    lines = [
        "/XMX5LGBBFG1012345678",
        "",
        "1-3:0.2.8(50)",
        "0-0:1.0.0(261219213000W)",
        "1-0:1.8.1(001234.567*kWh)",
        "1-0:1.8.2(002345.678*kWh)",
        "1-0:2.8.1(000345.678*kWh)",
        "1-0:2.8.2(000456.789*kWh)",
    ]
    if include_totals:
        lines.append(f"1-0:1.7.0({import_kw}*kW)")
        lines.append(f"1-0:2.7.0({export_kw}*kW)")
    lines.extend(
        [
            f"1-0:21.7.0({l1_imp}*kW)",
            "1-0:41.7.0(00.100*kW)",
            "1-0:61.7.0(00.100*kW)",
            "!",
        ]
    )
    body = "\r\n".join(lines)
    crc = compute_dsmr_crc16(body.encode("ascii"))
    return f"{body}{crc:04X}\r\n"


def test_parse_dsmr_strictly_uses_net_total_registers() -> None:
    telegram = _make_dsmr(import_kw="00.840", export_kw="00.000", l1_imp="04.999")
    assert verify_dsmr_crc(telegram)

    reading = parse_dsmr_telegram(telegram)
    assert reading is not None
    # Strictly 1-0:1.7.0 - 1-0:2.7.0 = 840 W (ignoring the 4999 W phase register)
    assert reading.power_w == 840.0
    assert reading.import_w == 840.0
    assert reading.export_w == 0.0
    assert reading.import_t1_kwh == 1234.567
    assert reading.export_t2_kwh == 456.789


def test_parse_dsmr_net_export_is_negative() -> None:
    telegram = _make_dsmr(import_kw="00.000", export_kw="02.345")
    reading = parse_dsmr_telegram(telegram)
    assert reading is not None
    assert reading.power_w == -2345.0
    assert reading.export_w == 2345.0


def test_parse_dsmr_rejects_bad_crc_and_missing_totals() -> None:
    good = _make_dsmr(import_kw="01.000", export_kw="00.000")
    corrupt = good[:-6] + "FFFF\r\n"
    assert not verify_dsmr_crc(corrupt)
    assert parse_dsmr_telegram(corrupt) is None

    no_totals = _make_dsmr(include_totals=False, l1_imp="01.500")
    assert verify_dsmr_crc(no_totals)
    # Must NOT fall back to individual phase sums!
    assert parse_dsmr_telegram(no_totals) is None


def test_stream_buffer_reassembles_fragmented_chunks() -> None:
    t1 = _make_dsmr(import_kw="00.500", export_kw="00.000")
    t2 = _make_dsmr(import_kw="00.000", export_kw="00.750")
    combined = "garbage" + t1 + t2

    buf = DsmrStreamBuffer()
    extracted: list[str] = []
    # Feed in arbitrary 17-byte chunks
    for i in range(0, len(combined), 17):
        extracted.extend(buf.feed(combined[i : i + 17].encode("ascii")))

    assert len(extracted) == 2
    r1 = parse_dsmr_telegram(extracted[0])
    r2 = parse_dsmr_telegram(extracted[1])
    assert r1 is not None and r1.power_w == 500.0
    assert r2 is not None and r2.power_w == -750.0


def test_p1_bridge_http_returns_503_when_stale_and_200_when_fresh() -> None:
    cfg = P1BridgeConfig(stale_after_s=15.0)
    app, state = create_p1_bridge_app(cfg, start_ws_task=False)
    client = TestClient(app)

    # Initially empty -> stale -> 503 fail-safe
    resp = client.get("/api/p1")
    assert resp.status_code == 503
    assert resp.json()["stale"] is True

    # Fresh reading -> 200
    reading = parse_dsmr_telegram(_make_dsmr(import_kw="00.620", export_kw="00.000"))
    assert reading is not None
    state.connected = True
    state.update(reading)

    resp_ok = client.get("/api/p1")
    assert resp_ok.status_code == 200
    assert resp_ok.json()["power_w"] == 620.0
    assert resp_ok.json()["stale"] is False

    health = client.get("/health").json()
    assert health["status"] == "ok"
    assert health["telegrams_received"] == 1

    # Simulate stale timestamp (>15s old)
    stale_reading = parse_dsmr_telegram(
        _make_dsmr(import_kw="00.620", export_kw="00.000"),
        now=datetime.now(timezone.utc) - timedelta(seconds=30),
    )
    assert stale_reading is not None
    state.latest = stale_reading

    assert client.get("/api/p1").status_code == 503
    resp_allow = client.get("/api/p1?allow_stale=true")
    assert resp_allow.status_code == 200
    assert resp_allow.json()["stale"] is True


def test_p1_bridge_stale_http_mode_zero() -> None:
    """Item 11: P1_STALE_HTTP_MODE=zero returns HTTP 200 with power_w=0.0 when stale."""
    cfg = P1BridgeConfig(stale_after_s=15.0, stale_http_mode="zero")
    app, _state = create_p1_bridge_app(cfg, start_ws_task=False)
    client = TestClient(app)

    resp = client.get("/api/p1")
    assert resp.status_code == 200
    body = resp.json()
    assert body["power_w"] == 0.0
    assert body["stale"] is True


def test_stream_buffer_no_oom_on_leading_slash_garbage_and_preserves_valid_telegram() -> None:
    """Audit 7.4: Leading `/` + 40 KiB garbage without `!` drops cleanly; valid telegram extracted first."""
    buf = DsmrStreamBuffer()
    # Leading `/` at index 0 + 40 KiB garbage without `!` or another `/` -> MUST NOT leak memory!
    out = buf.feed("/" + ("X" * 40000))
    assert out == []
    assert len(buf._buf) == 0

    # Valid telegram followed by 40 KiB garbage + trailing `/` -> valid telegram MUST still be extracted!
    valid = _make_dsmr(import_kw="00.900", export_kw="00.000")
    out2 = buf.feed(valid + ("Z" * 40000) + "/XMX5PARTIAL")
    assert len(out2) == 1
    parsed = parse_dsmr_telegram(out2[0])
    assert parsed is not None and parsed.power_w == 900.0
    assert buf._buf == b"/XMX5PARTIAL"


def test_stale_log_reflects_zero_mode(caplog) -> None:
    """Audit 7.4: Stale warning log matches `stale_http_mode='zero'` (not hardcoded HTTP 503)."""
    cfg = P1BridgeConfig(stale_after_s=15.0, stale_http_mode="zero")
    app, state = create_p1_bridge_app(cfg, start_ws_task=False)
    old_reading = parse_dsmr_telegram(
        _make_dsmr(import_kw="00.500", export_kw="00.000"),
        now=datetime.now(timezone.utc) - timedelta(seconds=30),
    )
    assert old_reading is not None
    state.latest = old_reading

    client = TestClient(app)
    with caplog.at_level("WARNING", logger="venuspilot.p1_bridge"):
        resp = client.get("/api/p1")
    assert resp.status_code == 200
    assert any("stale_http_mode=zero" in r.message for r in caplog.records)
    assert not any("returning HTTP 503" in r.message for r in caplog.records)


def test_dsmr_rejects_non_ascii_corruption_before_crc_and_absurd_spike() -> None:
    """SIL-4 #18: Non-ASCII bytes (>=0x80) rejected BEFORE CRC16; >30kW spikes rejected."""
    valid_bytes = _make_dsmr(import_kw="00.500", export_kw="00.000").encode("ascii")
    corrupt_bytes = valid_bytes[:20] + b"\xff\xfe\x80" + valid_bytes[20:]

    buf = DsmrStreamBuffer()
    frames = buf.feed(corrupt_bytes)
    assert len(frames) == 1
    assert isinstance(frames[0], bytes)
    assert verify_dsmr_crc(frames[0]) is False
    assert parse_dsmr_telegram(frames[0], validate_crc=True) is None
    assert parse_dsmr_telegram(frames[0], validate_crc=False) is None

    # Valid CRC16 but absurd 99999.999 kW (~100 MW) spike -> dropped!
    spike = _make_dsmr(import_kw="99999.999", export_kw="00.000")
    assert verify_dsmr_crc(spike) is True
    assert parse_dsmr_telegram(spike, max_plausible_power_w=30000.0) is None


def test_p1_bridge_stale_uses_monotonic_clock_immune_to_ntp_backward_jump() -> None:
    """SIL-4 #8: Monotonic age_s still trips stale after 15s even if wall clock jumped 60s backwards."""
    from venuspilot.p1_bridge import BridgeState

    state = BridgeState(stale_after_s=15.0)
    # Reading received with monotonic=1000.0 and wall-clock=future (+60s simulating backward NTP jump!)
    reading = parse_dsmr_telegram(
        _make_dsmr(import_kw="00.700", export_kw="00.000"),
        now=datetime.now(timezone.utc) + timedelta(seconds=60),
        now_mono=1000.0,
    )
    assert reading is not None
    state.update(reading)

    # At monotonic 1010.0 -> fresh (10s <= 15s)
    snap_ok = state.snapshot(now_mono=1010.0)
    assert snap_ok["stale"] is False and snap_ok["age_s"] == 10.0

    # At monotonic 1020.0 -> STALE (20s > 15s), despite wall clock being in the future!
    snap_stale = state.snapshot(now_mono=1020.0)
    assert snap_stale["stale"] is True and snap_stale["age_s"] == 20.0


def test_dsmr_fragmented_corrupt_non_hex_checksum_and_empty_crc_rejected_by_default() -> None:
    """Commit 1 #1: Fragmented `!A1BG` (no newline) MUST NOT bypass CRC16; empty CRC rejected unless opted in."""
    valid = _make_dsmr(import_kw="00.500", export_kw="00.000")
    body = valid[: valid.rfind("!") + 1].encode("ascii")

    # 1. Corrupt 4-byte non-hex checksum without trailing newline
    buf = DsmrStreamBuffer()
    frames = buf.feed(body + b"A1BG")
    assert len(frames) == 1
    assert frames[0].endswith(b"!A1BG")
    assert verify_dsmr_crc(frames[0]) is False
    assert parse_dsmr_telegram(frames[0]) is None

    # 2. Empty checksum (DSMR 2.2 `!...!`) rejected by default, allowed only with explicit opt-in
    assert verify_dsmr_crc(body) is False
    assert parse_dsmr_telegram(body) is None
    assert verify_dsmr_crc(body, allow_empty_crc=True) is True
    parsed_v22 = parse_dsmr_telegram(body, allow_empty_crc=True)
    assert parsed_v22 is not None and parsed_v22.power_w == 500.0
