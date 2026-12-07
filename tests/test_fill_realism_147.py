"""Issue #210 / #147: operator CLI fee-rate + depth tighten, plus remaining #147 floors.

Offline. No network, no credentials. config/risk.toml is read, never written.
"""
from __future__ import annotations

import argparse
from pathlib import Path

import pytest

import src.paper_ledger as paper_ledger
from src.podlib import load_risk


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(paper_ledger, "PAPER_PATH", tmp_path / "paper.jsonl")
    monkeypatch.setattr(paper_ledger, "QUOTES_PATH", tmp_path / "quotes.jsonl")
    monkeypatch.setattr(paper_ledger, "bus", lambda *args, **kwargs: None)
    return tmp_path / "paper.jsonl"


def _cli(**kw) -> argparse.Namespace:
    """Same shape as tests/test_category.py::_cli (the operator CLI's parsed args)."""
    base = dict(
        strategy="manual",
        market="m1",
        side="buy",
        model_prob=0.7,
        market_price=0.4,
        slippage=0.005,
        fee_rate=0.04,
        liquidity=20000.0,
        spread=0.01,
        token_id="t",
        book_ts=paper_ledger.utc_now(),
        note="",
        tags="us",
        min_order_size=5.0,
    )
    base.update(kw)
    return argparse.Namespace(**base)


def test_cli_fee_rate_has_no_zero_default():
    """#147 item 6: --fee-rate must be required (or None); a silent 0.0 books free trades."""
    args = ["--strategy", "manual", "--market", "m1", "--model-prob", "0.7", "--market-price", "0.4"]
    try:
        parsed = paper_ledger.build_parser().parse_args(args)
    except SystemExit:
        return  # required argument: the stricter outcome
    assert parsed.fee_rate is None, f"--fee-rate defaults to {parsed.fee_rate!r}"


def test_operator_cli_without_book_levels_books_nothing(ledger):
    """#147 item 1: operator CLI has no ask levels / depth evidence, so it must not book."""
    result = paper_ledger.run_cli_intent(_cli(), load_risk())
    assert result["allow"] is False, "operator CLI booked a fill with no depth evidence"
    reasons = set(result["decision"]["reasons"])
    assert {"missing_book_levels", "insufficient_depth"} & reasons
    assert not ledger.exists() or ledger.read_text() == ""


def test_cli_without_a_fee_rate_never_books_a_zero_fee(ledger):
    """Explicit fee_rate=None must refuse; never book as a free (0) fee."""
    result = paper_ledger.run_cli_intent(_cli(fee_rate=None), load_risk())
    assert result["allow"] is False
    assert {"missing_fee_data", "invalid_fee_rate"} & set(result["decision"]["reasons"])
    assert not ledger.exists() or ledger.read_text() == ""


@pytest.mark.parametrize(
    "asks",
    [True, "levels", "0.4:100", [], [(0.4, 0.0)], [(0.4, float("nan"))], [(float("nan"), 100.0)], [(0.4, 1e-9)]],
    ids=["true", "string", "string_levels", "empty", "zero_depth", "nan_size", "nan_price", "tiny_shares"],
)
def test_operator_cli_ignores_any_asks_and_books_nothing(ledger, asks):
    """Poly风控 6178561328 / Codex P1 6178323003: no asks value (True, string, 0 depth, NaN, tiny size)
    may reach commit; the CLI always vetoes missing_book_levels and books no ledger row."""
    result = paper_ledger.run_cli_intent(_cli(asks=asks), load_risk())
    assert result["allow"] is False
    assert "missing_book_levels" in result["decision"]["reasons"]
    assert not ledger.exists() or ledger.read_text() == ""


def test_operator_cli_early_veto_is_written_to_the_bus(ledger, monkeypatch):
    calls = []
    monkeypatch.setattr(paper_ledger, "bus", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(paper_ledger, "commit_if_allowed",
                        lambda *a, **k: pytest.fail("operator CLI reached commit_if_allowed"))
    result = paper_ledger.run_cli_intent(_cli(asks=True), load_risk())
    assert result["allow"] is False
    assert len(calls) == 1
    sender, receiver, kind, market, summary = calls[0]
    assert (sender, receiver, kind, market) == ("RiskGate", "Executor", "veto", "m1")
    assert summary["decision"] == "veto" and "missing_book_levels" in summary["reasons"]
    assert not ledger.exists() or ledger.read_text() == ""


_NAN = float("nan")
_INF = float("inf")


@pytest.mark.parametrize(
    "asks",
    [True, "x", [(0.4, 0.0)], [(0.4, 0.01)], [(_NAN, 1.0)], [(_INF, 1.0)], [(0.4, _NAN)], [(0.4, _INF)],
     [(0.40, 100.0)]],
    ids=["true", "string", "zero_depth", "tiny_size", "nan_price", "inf_price", "nan_size", "inf_size",
         "plausible_levels"],
)
def test_cli_programmatic_asks_never_reach_commit(ledger, monkeypatch, asks):
    """PR #336 P1 (Poly risk option 1): any args.asks, junk or plausible, is not validated book
    depth. With the fee present (so the refusal is about book levels, not fee) the CLI refuses
    missing_book_levels and commit_if_allowed is never called."""
    calls = []
    monkeypatch.setattr(paper_ledger, "commit_if_allowed", lambda *a, **k: calls.append((a, k)) or {"allow": True})
    result = paper_ledger.run_cli_intent(_cli(asks=asks, fee_rate=0.04), load_risk())
    assert result["allow"] is False
    reasons = result["decision"]["reasons"]
    assert "missing_book_levels" in reasons
    assert "missing_fee_data" not in reasons
    assert calls == [], "commit_if_allowed was called with unvalidated asks"
    assert not ledger.exists() or ledger.read_text() == ""


# --- Issue #147 remaining acceptance (tip bf7bcb8 gaps) ---------------------------------

import math
from datetime import datetime, timedelta, timezone

from src.fees import ledger_fee, venue_fee_usd, booked_fee_usd
from src.thresholds import ASSUMED_SLIPPAGE, FILL_BOOK_MAX_AGE_S, INTENT_SHARE_STEP
from src import fee_source as fs


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def test_fill_book_max_age_is_stricter_code_constant():
    assert FILL_BOOK_MAX_AGE_S == 30.0
    assert "FILL_BOOK_MAX_AGE_S" not in (Path("config/risk.toml").read_text(encoding="utf-8"))


def test_refetch_book_rejects_moved_or_stale(ledger, monkeypatch):
    """Re-read ask up 2 ticks, or age > FILL_BOOK_MAX_AGE_S -> refuse; ledger unchanged."""
    opened = []

    def tripwire(*_a, **_k):
        opened.append(True)
        raise AssertionError("socket opened")

    monkeypatch.setattr("socket.socket", tripwire)

    now = datetime(2026, 12, 7, 8, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(paper_ledger, "utc_now", lambda: _iso(now))

    # Valid levels path so we reach commit_if_allowed with a book_getter.
    levels = [(0.40, 100.0), (0.41, 100.0)]
    args = _cli(
        book_levels=levels,
        model_prob=0.75,
        market_price=0.40,
        fee_rate=0.04,
        book_ts=_iso(now),
        min_order_size=5.0,
        liquidity=20000.0,
        spread=0.01,
        tags="us",
    )

    # Stale book (> 30 s)
    stale_ts = _iso(now - timedelta(seconds=31))

    def stale_getter(_token):
        return {"book_ts": stale_ts, "best_ask": 0.40, "asks": levels}

    stale = paper_ledger.run_cli_intent(args, load_risk(), book_getter=stale_getter)
    assert stale["allow"] is False
    assert {"fill_book_stale", "stale_book"} & set(stale["decision"]["reasons"])
    assert not ledger.exists() or ledger.read_text() == ""
    assert opened == []

    # Moved ask: 2 ticks above market_price + ASSUMED_SLIPPAGE ceiling
    # Intent market_price becomes max(VWAP, best)=0.40; ceiling = 0.405; ask 0.42 moves.
    def moved_getter(_token):
        return {"book_ts": _iso(now), "best_ask": 0.42, "asks": [(0.42, 100.0)]}

    moved = paper_ledger.run_cli_intent(args, load_risk(), book_getter=moved_getter)
    assert moved["allow"] is False
    assert "fill_book_moved" in moved["decision"]["reasons"]
    assert not ledger.exists() or ledger.read_text() == ""
    assert opened == []


def test_fee_never_below_current_formula():
    """Booked fee >= prior ledger formula pieces and >= venue shares*r*p*(1-p)."""
    prices = [0.05, 0.15, 0.28, 0.40, 0.50, 0.72, 0.90]
    rates = [0.0, 0.02, 0.04, 0.10]
    shares_grid = [5.0, 10.0, 62.05]
    for p in prices:
        for r in rates:
            for shares in shares_grid:
                eff = min(p + ASSUMED_SLIPPAGE, 0.99)
                notional = shares * eff
                booked = ledger_fee(r, p, eff, notional, shares)
                assert booked is not None
                # Prior components (without venue): notional*r and shares*fee_per_share
                prior = max(notional * r, 0.0)
                from src.fees import fee_per_share
                per = fee_per_share(r, p, eff)
                if per is not None:
                    prior = max(prior, shares * per)
                venue = venue_fee_usd(r, p, shares)
                assert venue is not None
                assert booked + 1e-12 >= prior
                assert booked + 1e-12 >= venue


def test_maker_fill_pays_fee_until_confirmed(ledger):
    """Maker fill books fee_usd > 0 with fee_basis=assumed_maker_pays until confirmed."""
    now = paper_ledger.utc_now()
    intent = paper_ledger._intent(
        strategy="maker-test",
        market="m-maker",
        side="buy",
        model_prob=0.70,
        market_price=0.40,
        fee_rate=0.04,
        hypothetical=False,
        book_ts=now,
        tags=("us",),
        min_order_size=5.0,
        liquidity_usd=20000.0,
        spread=0.01,
        token_id="tok-m",
        maker_fill=True,
    )
    result = paper_ledger.commit_if_allowed(intent, load_risk())
    assert result["allow"] is True, result
    fill = result["fill"]
    assert fill["fee_usd"] > 0
    assert fill["fee_basis"] == "assumed_maker_pays"
    # Venue floor held
    venue = venue_fee_usd(fill["fee_rate"], fill["market_price"], fill["shares"])
    assert venue is not None
    assert fill["fee_usd"] + 1e-12 >= booked_fee_usd(venue)


def test_base_fee_1000_not_used_as_rate():
    """tbf/mbf=1000 is a signing cap, not a rate; booking uses fd.r=0.04."""
    market = {
        "id": "m1",
        "feesEnabled": True,
        "feeSchedule": {"rate": 0.04, "exponent": 1, "takerOnly": True},
        "takerBaseFee": 1000,
        "makerBaseFee": 1000,
    }
    rate, problem = fs.parse_gamma_fee(market)
    assert problem is None and rate == 0.04
    # ledger path uses 0.04, never 1000
    fee = ledger_fee(rate, 0.40, 0.405, 10.0, 24.69)
    insane = ledger_fee(1000.0, 0.40, 0.405, 10.0, 24.69)
    assert fee is not None and fee < 1.0
    assert insane is not None and insane > 100.0  # would be absurd as a rate
    assert fee != insane


def test_cli_multi_level_vwap_price_and_share_step(ledger):
    """Validated book_levels: market_price = max(VWAP, best); shares on INTENT_SHARE_STEP."""
    # Two levels: 0.28 x $4.82, 0.29 x $100 — VWAP for $10 probe uses both.
    levels = [(0.28, 4.82 / 0.28), (0.29, 100.0 / 0.29)]
    walk = __import__("src.intent_builder", fromlist=["walk_asks"]).walk_asks(levels, 10.0)
    assert walk.complete and walk.valid
    expected_price = max(walk.avg_price, levels[0][0])
    args = _cli(
        book_levels=levels,
        model_prob=0.80,
        market_price=0.28,  # overridden by VWAP path
        fee_rate=0.04,
        book_ts=paper_ledger.utc_now(),
        min_order_size=5.0,
        liquidity=20000.0,
        spread=0.01,
        tags="us",
        slippage=ASSUMED_SLIPPAGE,
    )
    result = paper_ledger.run_cli_intent(args, load_risk())
    assert result["allow"] is True, result
    fill = result["fill"]
    assert abs(fill["market_price"] - expected_price) < 1e-9
    # Effective cost is market_price + ASSUMED_SLIPPAGE
    assert abs(fill["effective_price"] - (expected_price + ASSUMED_SLIPPAGE)) < 1e-6
    shares = fill["shares"]
    assert abs(shares / INTENT_SHARE_STEP - round(shares / INTENT_SHARE_STEP)) < 1e-9
    assert shares >= 5.0


def test_cli_shares_below_min_order_rejects(ledger):
    """Shares floored below orderMinSize -> refuse; ledger unchanged."""
    # Tiny depth that still completes a very small probe? Use huge min_order_size instead.
    levels = [(0.40, 1000.0)]
    args = _cli(
        book_levels=levels,
        model_prob=0.70,
        market_price=0.40,
        fee_rate=0.04,
        book_ts=paper_ledger.utc_now(),
        min_order_size=1_000_000.0,  # impossible
        liquidity=20000.0,
        spread=0.01,
        tags="us",
    )
    result = paper_ledger.run_cli_intent(args, load_risk())
    assert result["allow"] is False
    assert "size_below_min_order" in result["decision"]["reasons"]
    assert not ledger.exists() or ledger.read_text() == ""


def test_asks_escape_hatch_still_ignored_when_book_levels_absent(ledger):
    """Regression: plausible args.asks alone still never books (#336 / #210)."""
    result = paper_ledger.run_cli_intent(_cli(asks=[(0.40, 100.0)], fee_rate=0.04), load_risk())
    assert result["allow"] is False
    assert "missing_book_levels" in result["decision"]["reasons"]
