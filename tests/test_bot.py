"""Offline unit tests for bot.py (no network access)."""

import datetime as dt
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot  # noqa: E402

UTC = dt.timezone.utc


def at(day, hour, minute=0):
    return dt.datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def _no_network(*args, **kwargs):
    raise AssertionError("tests must not touch the network")


bot.urllib.request.urlopen = _no_network


class SignalTests(unittest.TestCase):
    def test_sma_needs_twenty_closes(self):
        self.assertIsNone(bot.sma([1.0] * 19))
        self.assertAlmostEqual(bot.sma(list(range(1, 31))), sum(range(11, 31)) / 20.0)

    def test_signal_above_below_unknown(self):
        closes = [100.0] * 20
        self.assertTrue(bot.momentum_signal(101.0, closes))
        self.assertFalse(bot.momentum_signal(99.0, closes))
        self.assertFalse(bot.momentum_signal(100.0, closes))  # equal is not "above"
        self.assertIsNone(bot.momentum_signal(None, closes))
        self.assertIsNone(bot.momentum_signal(101.0, closes[:10]))

    def test_daily_closes_exclude_today(self):
        now = at(23, 16)
        days = [dt.datetime(2026, 11, d, 21, 0, tzinfo=UTC) for d in range(1, 31)] + [at(23, 14, 30)]
        doc = {"chart": {"result": [{
            "meta": {"gmtoffset": -18000},
            "timestamp": [int(d.timestamp()) for d in days],
            "indicators": {"quote": [{"close": [float(i + 1) for i in range(len(days) - 1)] + [999.0]}]},
        }]}}
        closes = bot.completed_daily_closes(bot.parse_chart(doc), now)
        self.assertNotIn(999.0, closes)
        self.assertEqual(len(closes), 30)

    def test_intraday_price_freshness(self):
        now = at(23, 16)
        ts = [int((now - dt.timedelta(minutes=m)).timestamp()) for m in (3, 2, 1)]
        parsed = (ts, [10.0, 11.0, None], {})
        self.assertEqual(bot.latest_intraday_price(parsed, now), 11.0)
        stale = ([int((now - dt.timedelta(hours=2)).timestamp())], [10.0], {})
        self.assertIsNone(bot.latest_intraday_price(stale, now))

    def test_sane_price_rejects_wild_tick(self):
        self.assertIsNone(bot.sane_price(200.0, [100.0]))
        self.assertEqual(bot.sane_price(101.0, [100.0]), 101.0)


class CalendarTests(unittest.TestCase):
    def test_regular_session(self):
        self.assertFalse(bot.market_phase(at(23, 14, 29)).can_trade)
        p = bot.market_phase(at(23, 14, 30))
        self.assertTrue(p.can_trade and p.allow_buys)
        self.assertFalse(p.final_session)
        self.assertFalse(bot.market_phase(at(23, 21, 0)).can_trade)

    def test_dec24_early_close(self):
        self.assertTrue(bot.market_phase(at(24, 17, 59)).can_trade)
        self.assertFalse(bot.market_phase(at(24, 18, 0)).can_trade)
        self.assertFalse(bot.market_phase(at(24, 19, 0)).can_trade)

    def test_holiday_and_weekend_closed(self):
        for day in (25, 26, 27):
            self.assertFalse(bot.market_phase(at(day, 16)).can_trade, day)
        self.assertTrue(bot.market_phase(at(28, 16)).can_trade)
        self.assertTrue(bot.market_phase(at(29, 16)).can_trade)

    def test_final_day_wind_down_and_liquidation(self):
        p = bot.market_phase(at(30, 20, 12))
        self.assertTrue(p.allow_buys and p.final_session)
        self.assertEqual(p.exposure_scale, 1.0)
        p = bot.market_phase(at(30, 20, 13))
        self.assertFalse(p.allow_buys)
        self.assertAlmostEqual(p.exposure_scale, 1.0)
        p = bot.market_phase(at(30, 20, 28))
        self.assertAlmostEqual(p.exposure_scale, 0.5)
        p = bot.market_phase(at(30, 20, 43))
        self.assertEqual(p.exposure_scale, 0.0)
        p = bot.market_phase(at(30, 20, 45))
        self.assertTrue(p.liquidate_all and p.can_trade)
        self.assertFalse(bot.market_phase(at(30, 21, 0)).can_trade)


class TagStateTests(unittest.TestCase):
    def test_tag_format(self):
        self.assertEqual(bot.make_tag("deadbeef", 7), "mf1.deadbeef.7")
        self.assertRegex(bot.make_tag("0123abcd", 12), r"^mf1\.[0-9a-f]{8}\.\d+$")

    def test_seq_persists_across_restart(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.json")
            st = bot.load_state(path)
            self.assertEqual(bot.next_tag(st, path, "deadbeef"), "mf1.deadbeef.1")
            self.assertEqual(bot.next_tag(st, path, "deadbeef"), "mf1.deadbeef.2")
            st2 = bot.load_state(path)
            self.assertEqual(bot.next_tag(st2, path, "deadbeef"), "mf1.deadbeef.3")

    def test_state_keeps_start_equity_halt_and_fills(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.json")
            st = bot.load_state(path)
            self.assertTrue(bot.pin_start_equity(st, 10000.0, at(23, 15)))
            self.assertFalse(bot.pin_start_equity(st, 12000.0, at(23, 16)))
            st["halted"] = True
            st["filled_order_ids"] = ["a", "b"]
            bot.save_state(path, st)
            st2 = bot.load_state(path)
            self.assertEqual(st2["start_equity"], 10000.0)
            self.assertTrue(st2["halted"])
            self.assertEqual(st2["filled_order_ids"], ["a", "b"])

    def test_corrupt_state_never_reuses_tags(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.json")
            with open(path, "w") as fh:
                fh.write("{not json")
            st = bot.load_state(path)
            self.assertGreater(st["seq"], 1000000)
            self.assertFalse(os.path.exists(path))


class SizingTests(unittest.TestCase):
    normal = bot.Phase("normal", True, True, 1.0, False, False)

    def test_caps_and_cash_buffer(self):
        sig = {s: True for s in bot.SYMBOLS}
        intents = bot.plan_rebalance(10000.0, 10000.0, {}, sig, self.normal)
        buys = [i for i in intents if i["side"] == "buy"]
        self.assertEqual(len(buys), 5)
        total = sum(i["notional"] for i in buys)
        self.assertLessEqual(total, 7500.0)
        for i in buys:
            self.assertLessEqual(i["notional"], 2000.0)

    def test_single_bullish_symbol_limited_to_20pct(self):
        sig = {"SPY": True, "AAPL": False}
        intents = bot.plan_rebalance(10000.0, 10000.0, {}, sig, self.normal)
        self.assertEqual(len(intents), 1)
        self.assertLessEqual(intents[0]["notional"], 2000.0)
        self.assertGreater(intents[0]["notional"], 1990.0)

    def test_cash_buffer_limits_buys(self):
        sig = {"SPY": True}
        intents = bot.plan_rebalance(10000.0, 500.0, {}, sig, self.normal)
        self.assertLessEqual(intents[0]["notional"], 300.0)

    def test_sell_below_sma_and_hold_unknown(self):
        holdings = {"SPY": {"qty": 3.0, "value": 1500.0}, "AAPL": {"qty": 5.0, "value": 1000.0}}
        intents = bot.plan_rebalance(10000.0, 7500.0, holdings, {"SPY": False, "AAPL": None}, self.normal)
        self.assertEqual([(i["symbol"], i["side"], i["qty"]) for i in intents], [("SPY", "sell", 3.0)])

    def test_position_cap_trims_oversized(self):
        holdings = {"NVDA": {"qty": 10.0, "value": 3000.0}}
        intents = bot.plan_rebalance(10000.0, 7000.0, holdings, {"NVDA": None}, self.normal)
        self.assertEqual(intents[0]["side"], "sell")
        self.assertAlmostEqual(intents[0]["qty"], 10.0 / 3.0, places=5)

    def test_wind_down_scales_to_zero(self):
        holdings = {"SPY": {"qty": 4.0, "value": 2000.0}, "MSFT": {"qty": 4.0, "value": 2000.0}}
        sig = {"SPY": True, "MSFT": True}
        half = bot.Phase("wind_down", True, False, 0.5, False, True)
        intents = bot.plan_rebalance(10000.0, 6000.0, holdings, sig, half)
        self.assertTrue(all(i["side"] == "sell" for i in intents))
        sold = sum(i["qty"] for i in intents)
        self.assertAlmostEqual(sold, 8.0 * (1 - 3750.0 / 4000.0), places=4)
        zero = bot.Phase("wind_down", True, False, 0.0, False, True)
        intents = bot.plan_rebalance(10000.0, 6000.0, holdings, sig, zero)
        self.assertEqual(sorted((i["symbol"], i["full"]) for i in intents), [("MSFT", True), ("SPY", True)])

    def test_liquidation_sells_everything(self):
        holdings = {"SPY": {"qty": 1.5, "value": 900.0}}
        liq = bot.Phase("liquidate", True, False, 0.0, True, True)
        intents = bot.plan_rebalance(10000.0, 0.0, holdings, {"SPY": True}, liq)
        self.assertEqual(intents, [bot.sell_all("SPY", holdings["SPY"], "final liquidation")])

    def test_closed_market_never_trades(self):
        closed = bot.market_phase(at(25, 16))
        self.assertEqual(bot.plan_rebalance(10000.0, 10000.0, {}, {"SPY": True}, closed), [])

    def test_gate_round_trip_sizing(self):
        final = bot.Phase("normal", True, True, 1.0, False, True)
        self.assertEqual(bot.gate_trade_size(100000.0), 10.0)
        self.assertEqual(bot.gate_trade_size(1000.0), 5.0)
        out = bot.plan_gate_buys(final, False, 4, {}, {"SPY": {"qty": 1, "value": 500}}, 10000.0, 9000.0,
                                 ["SPY", "AAPL", "NVDA", "MSFT", "AMZN"])
        self.assertEqual([o["symbol"] for o in out], ["AAPL", "NVDA", "MSFT"])
        self.assertTrue(all(o["notional"] == 10.0 for o in out))
        self.assertEqual(bot.plan_gate_buys(final, False, 10, {}, {}, 10000.0, 9000.0, ["AAPL"]), [])
        self.assertEqual(bot.plan_gate_buys(final, True, 0, {}, {}, 10000.0, 9000.0, ["AAPL"]), [])
        not_final = bot.Phase("normal", True, True, 1.0, False, False)
        self.assertEqual(bot.plan_gate_buys(not_final, False, 0, {}, {}, 10000.0, 9000.0, ["AAPL"]), [])

    def test_gate_respects_exposure_cap(self):
        final = bot.Phase("normal", True, True, 1.0, False, True)
        full = {"SPY": {"qty": 1, "value": 7500.0}}
        self.assertEqual(bot.plan_gate_buys(final, False, 0, {}, full, 10000.0, 2500.0, ["AAPL"]), [])


class DrawdownTests(unittest.TestCase):
    def test_threshold(self):
        self.assertFalse(bot.drawdown_breached(10000.0, 9401.0))
        self.assertTrue(bot.drawdown_breached(10000.0, 9400.0))
        self.assertTrue(bot.drawdown_breached(10000.0, 8000.0))
        self.assertFalse(bot.drawdown_breached(None, 1.0))


class FakeApi:
    def __init__(self, equity, cash, positions):
        self.equity, self.cash, self.positions = equity, cash, positions
        self.orders = []
        self.post_status = "filled"
        self.order_status = "filled"
        self.order_filled_qty = "1"
        self.session_closed = False
        self.apply_fills = False

    def get(self, path):
        if path == "/v1/account":
            return {"equity": str(self.equity), "cash": str(self.cash)}
        if path == "/v1/positions":
            return {"items": [{"symbol": s, "qty": q if isinstance(q, str) else str(q), "mark_price": "100",
                               "asset_class": "stock"} for s, q in self.positions.items()]}
        if path.startswith("/v1/fills"):
            return {"items": []}
        if path.startswith("/v1/orders/"):
            return {"order": {"id": path.rsplit("/", 1)[1], "status": self.order_status,
                              "filled_qty": self.order_filled_qty}}
        raise AssertionError(path)

    def post(self, path, body):
        if self.session_closed:
            raise bot.SessionClosed(422, '{"error":{"code":"session_closed"}}', path)
        self.orders.append(body)
        n = len(self.orders)
        if self.apply_fills and self.post_status == "filled":
            sym = body["symbol"]
            cur = float(self.positions.get(sym, 0))
            if body["side"] == "buy":
                self.positions[sym] = cur + float(body["notional"]) / 100.0
            else:
                left = cur - float(body["qty"])
                if left > 1e-9:
                    self.positions[sym] = left
                else:
                    self.positions.pop(sym, None)
        return {"order": {"id": "o%d" % n, "status": self.post_status, "filled_qty": "0"},
                "receipt": {"order_id": "o%d" % n}}


class FakeFeed:
    def __init__(self, snap):
        self.snap = snap

    def snapshot(self, symbols, now):
        return {s: self.snap.get(s, (None, [])) for s in symbols}


class BotCycleTests(unittest.TestCase):
    def make(self, d, api, snap):
        return bot.Bot(api, "deadbeef", os.path.join(d, "s.json"), feed=FakeFeed(snap))

    def test_drawdown_halts_and_liquidates_permanently(self):
        with tempfile.TemporaryDirectory() as d:
            api = FakeApi(10000.0, 8000.0, {"SPY": 20})
            b = self.make(d, api, {"SPY": (110.0, [100.0] * 20)})
            b.cycle(at(23, 15))
            api.equity = 9300.0
            b.cycle(at(23, 16))
            self.assertTrue(b.state["halted"])
            self.assertEqual(api.orders[-1]["side"], "sell")
            api.equity, api.positions = 11000.0, {}
            n = len(api.orders)
            b2 = self.make(d, api, {"SPY": (110.0, [100.0] * 20)})
            b2.cycle(at(28, 15))
            self.assertTrue(b2.state["halted"])
            self.assertEqual(len(api.orders), n)

    def test_orders_are_tagged_stock_day_market(self):
        with tempfile.TemporaryDirectory() as d:
            api = FakeApi(10000.0, 10000.0, {})
            b = self.make(d, api, {"SPY": (110.0, [100.0] * 20)})
            b.cycle(at(23, 15))
            self.assertEqual(len(api.orders), 1)
            o = api.orders[0]
            self.assertEqual((o["asset_class"], o["time_in_force"], o["type"]), ("stock", "day", "market"))
            self.assertEqual(o["client_order_id"], "mf1.deadbeef.1")
            self.assertEqual(b.fill_count(), 1)

    def test_full_sell_uses_exact_api_qty(self):
        with tempfile.TemporaryDirectory() as d:
            api = FakeApi(10000.0, 8000.0, {"SPY": "3.1234567"})
            b = self.make(d, api, {"SPY": (90.0, [100.0] * 20)})
            b.cycle(at(23, 15))
            self.assertEqual(api.orders[0]["qty"], "3.1234567")

    def test_partial_fill_blocks_duplicate_sell(self):
        with tempfile.TemporaryDirectory() as d:
            api = FakeApi(10000.0, 8000.0, {"SPY": 10})
            api.post_status = "accepted"
            b = self.make(d, api, {"SPY": (90.0, [100.0] * 20)})
            b.cycle(at(23, 15))
            self.assertEqual(len(api.orders), 1)
            api.positions = {"SPY": 6}            # 4 of 10 filled, order still working
            api.order_status, api.order_filled_qty = "partially_filled", "4"
            b.cycle(at(23, 15, 30))
            b.cycle(at(23, 16, 0))                # beyond the soft TTL? no: still confirmed open
            self.assertEqual(len(api.orders), 1)
            self.assertEqual(b.fill_count(), 1)
            api.order_status = "canceled"         # remainder expired -> residue sold again
            b.cycle(at(23, 16, 30))
            self.assertEqual(len(api.orders), 2)
            self.assertEqual(api.orders[1]["qty"], "6")

    def test_session_closed_422_does_not_crash(self):
        with tempfile.TemporaryDirectory() as d:
            api = FakeApi(10000.0, 10000.0, {})
            api.session_closed = True
            b = self.make(d, api, {s: (110.0, [100.0] * 20) for s in bot.SYMBOLS})
            self.assertEqual(b.cycle(at(23, 15)), "normal")
            self.assertEqual(api.orders, [])
            self.assertEqual(b.state["seq"], 1)  # tag consumed, never reused

    def test_final_day_gate_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            api = FakeApi(10000.0, 10000.0, {})
            api.apply_fills = True
            b = self.make(d, api, {})          # feed down: no momentum trades
            b.state["start_equity"] = 10000.0
            b.cycle(at(30, 15, 0))
            buys = [o for o in api.orders if o["side"] == "buy"]
            self.assertEqual(len(buys), 5)
            self.assertTrue(all(o["notional"] == "10.00" for o in buys))
            b.cycle(at(30, 15, 2))
            sells = [o for o in api.orders if o["side"] == "sell"]
            self.assertEqual(len(sells), 5)
            self.assertEqual(api.positions, {})
            b.cycle(at(30, 15, 4))
            self.assertEqual(b.fill_count(), 10)
            self.assertEqual(len(api.orders), 10)
            self.assertEqual(b.state["gate_legs"], {})
            tags = [o["client_order_id"] for o in api.orders]
            self.assertEqual(tags, ["mf1.deadbeef.%d" % i for i in range(1, 11)])

    def test_gate_never_runs_before_final_session(self):
        with tempfile.TemporaryDirectory() as d:
            api = FakeApi(10000.0, 10000.0, {})
            b = self.make(d, api, {})
            b.cycle(at(29, 15))
            self.assertEqual(api.orders, [])

    def test_no_orders_when_closed(self):
        with tempfile.TemporaryDirectory() as d:
            api = FakeApi(10000.0, 10000.0, {})
            b = self.make(d, api, {"SPY": (110.0, [100.0] * 20)})
            b.cycle(at(25, 15))
            self.assertEqual(api.orders, [])
            self.assertEqual(b.state["start_equity"], 10000.0)


if __name__ == "__main__":
    unittest.main()
