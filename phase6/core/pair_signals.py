#!/usr/bin/env python3
"""Single SSOT entry for pair RSI + sentiment.

Brad product law (2026-12-10):
  - Paid X is **event-scoped**: only after RSI (and other non-sent gates) qualify a pair.
  - No module should invent its own full-basket calendar X refresh for decisioning.
  - Read path is shared: get_pair_signals / ensure_pair_signals.

Modes (config global_settings.sentiment_fetch_mode):
  - event_only (default when unset + probe KILL / live-2x paused posture):
      rebalance does **not** require fresh full-basket paid X
      paid fetch only via ensure_pair_signals(..., allow_paid_x=True) for named pairs
  - calendar_basket (legacy): pre-rebal may refresh whole basket (old 2×/day world)

This module never places orders.
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

logger = logging.getLogger(__name__)

RSI_STALE_SEC = 20 * 60
SENTIMENT_STALE_SEC = 45 * 60

MODE_EVENT_ONLY = "event_only"
MODE_CALENDAR = "calendar_basket"


def _project_root() -> Path:
    try:
        from phase6.core.paths import PROJECT_ROOT

        return Path(PROJECT_ROOT)
    except Exception:
        return Path(__file__).resolve().parents[2]


def _state_dir(root: Optional[Path] = None) -> Path:
    return (root or _project_root()) / "data" / "state"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def paid_x_probe_killed(root: Optional[Path] = None) -> bool:
    return (_state_dir(root) / "rsi_event_x_probe_KILL").exists()


def load_global_settings(root: Optional[Path] = None) -> Dict[str, Any]:
    root = root or _project_root()
    cfg_path = root / "config" / "trading_config_phase6.json"
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        return dict(data.get("global_settings") or {})
    except Exception:
        return {}


def sentiment_fetch_mode(root: Optional[Path] = None, runner: Any = None) -> str:
    """SSOT mode for when paid/full-basket sentiment may run."""
    gs: Dict[str, Any] = {}
    if runner is not None:
        try:
            gs = dict((getattr(runner, "config_dict", None) or {}).get("global_settings") or {})
        except Exception:
            gs = {}
    if not gs:
        gs = load_global_settings(root)
    raw = str(gs.get("sentiment_fetch_mode") or "").strip().lower()
    if raw in (MODE_EVENT_ONLY, "event", "rsi_event", "pair_event"):
        return MODE_EVENT_ONLY
    if raw in (MODE_CALENDAR, "calendar", "basket", "full_basket", "2x"):
        return MODE_CALENDAR
    # Default: event-only. Legacy calendar only when explicitly configured.
    # Probe KILL / GO-A posture reinforces event-only (no silent full-basket X).
    return MODE_EVENT_ONLY


def is_event_only_sentiment(root: Optional[Path] = None, runner: Any = None) -> bool:
    return sentiment_fetch_mode(root=root, runner=runner) == MODE_EVENT_ONLY


@dataclass
class PairSignal:
    pair: str
    rsi: Optional[float] = None
    sentiment: Optional[float] = None
    rsi_age_sec: Optional[float] = None
    sentiment_age_sec: Optional[float] = None
    sentiment_source: str = "none"  # x|free|cache|aged|missing
    rsi_ok: bool = False
    sentiment_present: bool = False
    rsi_stale: bool = True
    sentiment_stale: bool = True

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class PairSignalsResult:
    mode: str
    pairs: List[str] = field(default_factory=list)
    by_pair: Dict[str, PairSignal] = field(default_factory=dict)
    paid_x_attempted: bool = False
    paid_x_pairs: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "pairs": list(self.pairs),
            "by_pair": {k: v.as_dict() for k, v in self.by_pair.items()},
            "paid_x_attempted": self.paid_x_attempted,
            "paid_x_pairs": list(self.paid_x_pairs),
            "notes": list(self.notes),
        }


def _load_rsi_map(root: Path) -> Dict[str, Any]:
    p = root / "data/state/rsi_cache.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("rsi", {}) or {}
    except Exception:
        return {}


def _parse_ts(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        # heuristic: ms vs sec
        v = float(raw)
        if v > 1e12:
            v /= 1000.0
        return v
    s = str(raw).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def get_pair_signals(
    pairs: Sequence[str],
    *,
    root: Optional[Path] = None,
    runner: Any = None,
    now: Optional[float] = None,
) -> PairSignalsResult:
    """Read-only RSI + sentiment for pairs (shared by rebalance, tryout, monitors)."""
    root = root or _project_root()
    now = float(now if now is not None else time.time())
    mode = sentiment_fetch_mode(root=root, runner=runner)
    pairs_n = [str(p).strip().upper() for p in pairs if str(p).strip()]
    out = PairSignalsResult(mode=mode, pairs=pairs_n)

    rsi_map = _load_rsi_map(root)
    rsi_file_m = 0.0
    try:
        rsi_file_m = (root / "data/state/rsi_cache.json").stat().st_mtime
    except OSError:
        pass

    sent_scores: Dict[str, float] = {}
    sent_meta: Dict[str, Any] = {}
    try:
        from phase6.core.sentiment_scorer import load_sentiment_scores_detailed

        detailed = load_sentiment_scores_detailed(pairs_n)  # type: ignore[misc]
        if isinstance(detailed, dict):
            # shapes vary: scores dict or pair->detail
            if "scores" in detailed and isinstance(detailed["scores"], dict):
                for k, v in detailed["scores"].items():
                    try:
                        sent_scores[str(k).upper()] = float(v)
                    except Exception:
                        pass
                sent_meta = detailed
            else:
                for k, v in detailed.items():
                    ku = str(k).upper()
                    if not ku or "-USD" not in ku:
                        continue
                    if isinstance(v, dict):
                        raw = v.get("sentiment", v.get("score", v.get("sentiment_score")))
                        try:
                            if raw is not None:
                                sent_scores[ku] = float(raw)
                        except Exception:
                            pass
                        sent_meta[ku] = v
                    elif isinstance(v, (int, float)):
                        sent_scores[ku] = float(v)
    except Exception:
        try:
            from phase6.core.sentiment_scorer import load_sentiment_scores

            loaded = load_sentiment_scores(pairs_n) or {}
            for k, v in loaded.items():
                try:
                    sent_scores[str(k).upper()] = float(v)
                except Exception:
                    pass
        except Exception as exc:
            out.notes.append(f"sentiment_load_fail:{type(exc).__name__}")

    # free cache ages as fallback presence
    free_m = 0.0
    try:
        free_m = (root / "data/state/sentiment_cache_free.json").stat().st_mtime
    except OSError:
        pass
    live_m = 0.0
    try:
        live_m = (root / "data/state/sentiment_cache.json").stat().st_mtime
    except OSError:
        pass

    for pair in pairs_n:
        entry = rsi_map.get(pair, {})
        rsi_val = None
        rsi_ts = None
        if isinstance(entry, dict):
            if entry.get("rsi") is not None:
                try:
                    rsi_val = float(entry["rsi"])
                except Exception:
                    rsi_val = None
            rsi_ts = _parse_ts(entry.get("timestamp") or entry.get("ts") or entry.get("as_of"))
        rsi_age = (now - rsi_ts) if rsi_ts else ((now - rsi_file_m) if rsi_file_m else None)
        rsi_stale = True if rsi_val is None else (rsi_age is not None and rsi_age > RSI_STALE_SEC)

        sent_val = sent_scores.get(pair)
        src = "missing"
        sent_age = None
        if sent_val is not None:
            src = "cache"
            # prefer free mtime if fresher (event-only often lives on free shadow)
            base_m = max(free_m, live_m)
            if base_m:
                sent_age = now - base_m
            meta = sent_meta.get(pair) if isinstance(sent_meta.get(pair), dict) else None
            if isinstance(meta, dict):
                src = str(meta.get("source") or meta.get("primary") or src)
                ts = _parse_ts(meta.get("timestamp") or meta.get("ts") or meta.get("as_of"))
                if ts:
                    sent_age = now - ts
        sent_stale = True if sent_val is None else (sent_age is not None and sent_age > SENTIMENT_STALE_SEC)

        sig = PairSignal(
            pair=pair,
            rsi=rsi_val,
            sentiment=sent_val,
            rsi_age_sec=rsi_age,
            sentiment_age_sec=sent_age,
            sentiment_source=src if sent_val is not None else "missing",
            rsi_ok=rsi_val is not None,
            sentiment_present=sent_val is not None,
            rsi_stale=bool(rsi_stale),
            sentiment_stale=bool(sent_stale),
        )
        out.by_pair[pair] = sig
    return out


def ensure_pair_signals(
    pairs: Sequence[str],
    *,
    root: Optional[Path] = None,
    runner: Any = None,
    allow_paid_x: bool = False,
    refresh_rsi: bool = True,
    reason: str = "",
    timeout_s: float = 120.0,
) -> PairSignalsResult:
    """Ensure signals for **named pairs only**.

    Paid X runs only when allow_paid_x=True **and** not probe-KILL **and** mode allows
    event spend. Calendar full-basket refresh does **not** live here.
    """
    root = root or _project_root()
    mode = sentiment_fetch_mode(root=root, runner=runner)
    pairs_n = [str(p).strip().upper() for p in pairs if str(p).strip()]
    result = get_pair_signals(pairs_n, root=root, runner=runner)
    result.notes.append(f"ensure_reason={reason or 'unspecified'}")

    # RSI refresh via existing script if any pair stale/missing
    need_rsi = [p for p, s in result.by_pair.items() if (not s.rsi_ok) or s.rsi_stale]
    if refresh_rsi and need_rsi:
        try:
            from phase6.core.pre_rebalance_data_refresh import _run_refresh_script

            ok = _run_refresh_script(root, "scripts/refresh_rsi_prices.py", min(timeout_s, 60.0))
            result.notes.append(f"rsi_refresh={'ok' if ok else 'fail'} for {need_rsi[:6]}")
        except Exception as exc:
            result.notes.append(f"rsi_refresh_err:{type(exc).__name__}")
        result = get_pair_signals(pairs_n, root=root, runner=runner)
        result.notes.append(f"ensure_reason={reason or 'unspecified'}")

    if not allow_paid_x:
        result.notes.append("paid_x_skipped:allow_paid_x=false")
        return result
    if paid_x_probe_killed(root):
        result.notes.append("paid_x_skipped:rsi_event_x_probe_KILL")
        return result
    if mode == MODE_CALENDAR:
        # calendar path is owned by explicit live-2x job, not ad-hoc ensure
        result.notes.append("paid_x_skipped:calendar_mode_use_live_2x_job")
        return result
    if os.environ.get("COMPOSER_GO_X", "0") in ("0", "false", "False") and os.environ.get(
        "PROBE_GO", "0"
    ) in ("0", "false", "False"):
        # both spend arming envs off → refuse silent spend
        if os.environ.get("PAIR_SIGNALS_FORCE_X", "0") not in ("1", "true", "True"):
            result.notes.append("paid_x_skipped:PROBE_GO/COMPOSER_GO_X off")
            return result

    need_sent = [
        p
        for p, s in result.by_pair.items()
        if (not s.sentiment_present) or s.sentiment_stale
    ]
    if not need_sent:
        result.notes.append("paid_x_skipped:sentiment_fresh")
        return result

    try:
        from phase6.core.rsi_event_x_probe import fetch_x_for_pairs

        result.paid_x_attempted = True
        result.paid_x_pairs = list(need_sent)
        meta = fetch_x_for_pairs(need_sent, timeout_s=int(timeout_s))
        result.notes.append(f"paid_x_fetch_ok={bool(meta.get('ok'))} n={len(need_sent)}")
    except Exception as exc:
        result.notes.append(f"paid_x_err:{type(exc).__name__}:{exc}")

    result = get_pair_signals(pairs_n, root=root, runner=runner)
    result.paid_x_attempted = True
    result.paid_x_pairs = list(need_sent)
    result.notes.append(f"ensure_reason={reason or 'unspecified'}")
    return result


def rebalance_sentiment_blocks_gate(runner: Any = None, root: Optional[Path] = None) -> bool:
    """False under event_only: full-basket stale X must not defer rebalance forever."""
    return not is_event_only_sentiment(root=root, runner=runner)
