#!/usr/bin/env python3
"""Isolation: pair_signals SSOT + event_only rebalance gate + SIGNAL-DQ suppress."""
from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from phase6.core.pair_signals import (  # noqa: E402
    MODE_EVENT_ONLY,
    get_pair_signals,
    is_event_only_sentiment,
    sentiment_fetch_mode,
)
from phase6.core.rebalance_quality_gate import assess_data_readiness  # noqa: E402
from phase6.core.signal_dq_monitor import evaluate_signal_dq  # noqa: E402


def test_mode_default_event_only(tmp_path: Path):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "trading_config_phase6.json").write_text(
        json.dumps({"global_settings": {"signal_freshness_enforced": True}})
    )
    (tmp_path / "data" / "state").mkdir(parents=True)
    # point load via monkeypatch root — use runner config instead
    r = MagicMock()
    r.config_dict = {"global_settings": {"sentiment_fetch_mode": "event_only"}}
    assert is_event_only_sentiment(runner=r) is True
    r2 = MagicMock()
    r2.config_dict = {"global_settings": {"sentiment_fetch_mode": "calendar_basket"}}
    assert is_event_only_sentiment(runner=r2) is False
    print("mode_default_event_only OK", sentiment_fetch_mode(runner=r))


def test_gate_ignores_stale_sentiment_event_only():
    r = MagicMock()
    r.config_dict = {
        "global_settings": {
            "signal_freshness_enforced": True,
            "sentiment_fetch_mode": "event_only",
        }
    }
    ok, reasons = assess_data_readiness(
        r,
        {
            "complete": True,
            "missing_rsi": [],
            "stale_rsi": [],
            "stale_sentiment": ["BTC-USD", "ETH-USD", "INJ-USD"],
            "missing_sentiment": [],
            "signal_complete": False,
        },
    )
    assert ok is True, reasons
    assert reasons == []
    print("gate_ignores_stale_sentiment_event_only OK")


def test_gate_still_blocks_stale_rsi_event_only():
    r = MagicMock()
    r.config_dict = {
        "global_settings": {
            "signal_freshness_enforced": True,
            "sentiment_fetch_mode": "event_only",
        }
    }
    ok, reasons = assess_data_readiness(
        r,
        {
            "complete": False,
            "missing_rsi": [],
            "stale_rsi": ["BTC-USD"],
            "stale_sentiment": ["ETH-USD"],
            "missing_sentiment": [],
        },
    )
    assert ok is False
    assert any("stale_rsi" in x for x in reasons)
    assert not any("stale_sentiment" in x for x in reasons)
    print("gate_still_blocks_stale_rsi_event_only OK", reasons)


def test_gate_calendar_still_blocks_stale_sent():
    r = MagicMock()
    r.config_dict = {
        "global_settings": {
            "signal_freshness_enforced": True,
            "sentiment_fetch_mode": "calendar_basket",
        }
    }
    ok, reasons = assess_data_readiness(
        r,
        {
            "complete": True,
            "stale_rsi": [],
            "stale_sentiment": ["BTC-USD"],
            "signal_complete": True,
        },
    )
    assert ok is False
    assert any("stale_sentiment" in x for x in reasons)
    print("gate_calendar_still_blocks_stale_sent OK")


def test_signal_dq_suppresses_sentiment_only():
    td = Path(tempfile.mkdtemp())
    log = td / "runner.log"
    state = td / "dq.json"
    lines = "\n".join(
        [
            "[REBALANCE DEFER] slot=2026-12-10|09:00 reasons=['stale_sentiment:BTC-USD,ETH-USD']",
            "[REBALANCE DEFER] slot=2026-12-10|09:00 reasons=['stale_sentiment:BTC-USD,ETH-USD']",
            "[REBALANCE DEFER] slot=2026-12-10|09:00 reasons=['stale_sentiment:BTC-USD,ETH-USD']",
            "[REBALANCE DEFER] slot=2026-12-10|09:00 reasons=['stale_sentiment:BTC-USD,ETH-USD']",
        ]
    )
    log.write_text(lines + "\n")
    d = evaluate_signal_dq(
        log_path=log,
        state_path=state,
        min_streak=3,
        cooldown_minutes=60,
        now=datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc),
    )
    assert d.should_alert is False, d.message
    assert "suppressed" in d.message.lower() or d.level == "ok"
    print("signal_dq_suppresses_sentiment_only OK", d.message[:120])


def test_get_pair_signals_smoke():
    r = get_pair_signals(["BTC-USD", "ETH-USD"])
    assert r.mode == MODE_EVENT_ONLY or r.mode in ("event_only", "calendar_basket")
    assert "BTC-USD" in r.by_pair
    print("get_pair_signals_smoke OK", r.mode, list(r.by_pair))


if __name__ == "__main__":
    test_mode_default_event_only(Path(tempfile.mkdtemp()))
    test_gate_ignores_stale_sentiment_event_only()
    test_gate_still_blocks_stale_rsi_event_only()
    test_gate_calendar_still_blocks_stale_sent()
    test_signal_dq_suppresses_sentiment_only()
    test_get_pair_signals_smoke()
    # legacy suites
    import runpy

    runpy.run_path(str(ROOT / "phase6/tests/test_isolation_rebalance_quality_gate.py"), run_name="__main__")
    runpy.run_path(str(ROOT / "phase6/tests/test_isolation_signal_dq_monitor.py"), run_name="__main__")
    print("[PAIR-SIGNALS-EVENT-ONLY] PASSED")
