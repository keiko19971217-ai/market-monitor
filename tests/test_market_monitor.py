from datetime import datetime, timezone
import unittest

from market_monitor.collect import calendar_rows, candle_data, cross_check, observation
from market_monitor.indicators import indicators, trade_profile
from market_monitor.publish import batch, cell


def bar(day, close=2):
    time = int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() * 1000)
    return dict(s='BTC', i='1d', t=time, T=time+86_400_000-1, o=2, h=4, l=1, c=close, v=5)


class Calculations(unittest.TestCase):
    def test_wilder_rsi_reference(self):
        # Wilder's classic 14-change example (initial SMAs of gains and losses).
        prices = [44.34,44.09,44.15,43.61,44.33,44.83,45.10,45.42,45.84,
                  46.08,45.89,46.03,45.61,46.28,46.28]
        self.assertAlmostEqual(indicators(prices)['RSI14'], 70.4641350211, places=8)

    def test_linear_ema_sma_and_macd(self):
        result = indicators(range(1, 301))
        self.assertAlmostEqual(result['EMA7'], 297)
        self.assertAlmostEqual(result['EMA99'], 251)
        self.assertAlmostEqual(result['SMA200'], 200.5)
        self.assertAlmostEqual(result['MACD_12_26'], 7)
        self.assertAlmostEqual(result['MACD_signal9'], 7)
        self.assertAlmostEqual(result['MACD_histogram'], 0)
        self.assertEqual(result['RSI14'], 100)
        self.assertEqual(indicators([4]*40)['RSI14'], 50)
        self.assertIsNone(indicators([4]*25)['MACD_12_26'])

    def test_trade_profile_reference(self):
        profile = trade_profile([10, 11, 11], [2, 5, 1], [1, -1, 1])
        self.assertEqual(profile['cvd_series'], [2, -3, -2])
        self.assertEqual(profile['cvd'], -2)
        self.assertEqual(sum(b[2] for b in profile['vpvr_bins']), 8)
        self.assertEqual(profile['vpvr_bins'][-1][2], 6)
        self.assertEqual(trade_profile([10,10], [2,1], [1,-1])['vpvr_bins'], [[10,10,3]])


class DataQuality(unittest.TestCase):
    def test_calendar_leap_month_and_partial_current(self):
        days = [bar(f'2024-02-{i:02d}') for i in range(1, 30)] + [bar('2024-03-01', 3)]
        asof = datetime(2024,3,1,12,tzinfo=timezone.utc)
        rows, dropped = calendar_rows(days, 'BTC', '1M', asof)
        self.assertEqual(dropped, 0)
        data, closed_at, _ = candle_data(rows, 'BTC', '1M', asof)
        self.assertEqual(closed_at, datetime(2024,3,1,tzinfo=timezone.utc))
        self.assertEqual(data['latest_closed'][6], 145)
        self.assertEqual(data['latest_open'][5], 3)
        self.assertEqual(data['continuous_closed_bars'], 1)

    def test_missing_daily_bar_never_invented(self):
        days = [bar(f'2024-02-{i:02d}') for i in range(2, 30)] + [bar('2024-03-01')]
        asof = datetime(2024,3,1,12,tzinfo=timezone.utc)
        rows, dropped = calendar_rows(days, 'BTC', '1M', asof)
        self.assertEqual(dropped, 1)
        with self.assertRaises(ValueError):
            candle_data(rows, 'BTC', '1M', asof)

    def test_gap_and_conflicting_duplicate(self):
        rows = [bar('2026-11-29'),bar('2026-12-01'),bar('2026-12-02')]
        asof = datetime(2026,12,2,12,tzinfo=timezone.utc)
        data, _, warnings = candle_data(rows, 'BTC', '1d', asof)
        self.assertEqual(data['continuous_closed_bars'], 1)
        self.assertTrue(any('gap' in w for w in warnings))
        with self.assertRaises(ValueError):
            candle_data(rows + [bar('2026-12-01',3)], 'BTC', '1d', asof)

    def test_stale_values_cannot_be_used_for_cross_check(self):
        old = datetime(2026,12,1,tzinfo=timezone.utc)
        recent = datetime(2026,12,2,tzinfo=timezone.utc)
        row = observation('last_price','BTC','example','spot','JPY',
                          lambda: (dict(last=1),old,recent,[]))
        self.assertEqual(row['status'], 'stale')
        self.assertEqual(cross_check('BTC',[row])['status'], 'unverified')

    def test_sheets_atomic_ranges_and_literal_strings(self):
        payload = batch(dict(completed_at='test', records=[], cross_checks={}, gaps={}))
        self.assertEqual(len(payload['requests']), 2)
        self.assertEqual(payload['requests'][0]['updateCells']['range']['endRowIndex'], 150)
        self.assertEqual(cell('=A1')['userEnteredValue'], {'stringValue':'=A1'})


if __name__ == '__main__':
    unittest.main()
