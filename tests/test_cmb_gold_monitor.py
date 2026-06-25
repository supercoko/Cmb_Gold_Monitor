import datetime as dt
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from analyze_log import (
    AnalysisError,
    QuoteRecord,
    filter_records,
    parse_log,
    parse_log_line,
    parse_time_arg,
    summarize,
)
from cmb_gold_monitor import (
    BackoffConfig,
    ConfigError,
    GoldQuote,
    QuoteError,
    ThresholdConfig,
    ThresholdState,
    TimeWindow,
    _next_failure_delay,
    generate_feishu_sign,
    get_disabled_until,
    load_config,
    parse_gold_quote,
)


def make_quote(price):
    return GoldQuote(
        gold_no="AU9999",
        variety="Au99.99",
        current_price=Decimal(str(price)),
        up_down=Decimal("0"),
        quote_time="10:42:36",
        source_time="2026-05-28 10:42",
    )


class ConfigTests(unittest.TestCase):
    def test_load_config_applies_defaults(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "thresholds": {
                            "buy_below": "950",
                            "sell_above": [1000, "990.5"],
                        },
                        "feishu": {
                            "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/test",
                            "secret": "",
                        },
                    }
                ),
                encoding="utf-8",
            )

            config = load_config(config_path)

        self.assertEqual(config.poll_interval_seconds, 30)
        self.assertEqual(config.poll_jitter_seconds, 5)
        self.assertEqual(config.request_timeout_seconds, 10)
        self.assertEqual(config.failure_backoff.initial_seconds, 60)
        self.assertEqual(config.failure_backoff.max_seconds, 300)
        self.assertEqual(config.failure_backoff.multiplier, 2)
        self.assertEqual(config.disabled_time_windows, ())
        self.assertEqual(config.cmb.gold_no, "AU9999")
        self.assertEqual(config.cmb.url, "https://m.cmbchina.com/api/rate/gold")
        self.assertEqual(config.thresholds.buy_below, Decimal("950"))
        self.assertEqual(config.thresholds.sell_above, (Decimal("990.5"), Decimal("1000")))
        self.assertIsNone(config.feishu.secret)

    def test_load_config_parses_backoff_jitter_and_disabled_windows(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "poll_interval_seconds": 45,
                        "poll_jitter_seconds": 3,
                        "failure_backoff": {
                            "initial_seconds": 90,
                            "max_seconds": 600,
                            "multiplier": 3,
                        },
                        "disabled_time_windows": [
                            {"start": "02:30", "end": "09:00"},
                            {"start": "23:00", "end": "09:30"},
                        ],
                        "thresholds": {"buy_below": 950, "sell_above": []},
                        "feishu": {
                            "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/test",
                        },
                    }
                ),
                encoding="utf-8",
            )

            config = load_config(config_path)

        self.assertEqual(config.poll_interval_seconds, 45)
        self.assertEqual(config.poll_jitter_seconds, 3)
        self.assertEqual(config.failure_backoff.initial_seconds, 90)
        self.assertEqual(config.failure_backoff.max_seconds, 600)
        self.assertEqual(config.failure_backoff.multiplier, 3)
        self.assertEqual(
            config.disabled_time_windows,
            (
                TimeWindow(dt.time(2, 30), dt.time(9, 0)),
                TimeWindow(dt.time(23, 0), dt.time(9, 30)),
            ),
        )

    def test_load_config_rejects_invalid_disabled_window(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "disabled_time_windows": [{"start": "09:00", "end": "09:00"}],
                        "thresholds": {"buy_below": 950, "sell_above": []},
                        "feishu": {
                            "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/test",
                        },
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaises(ConfigError):
                load_config(config_path)

    def test_load_config_requires_webhook(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "thresholds": {"buy_below": 950, "sell_above": []},
                        "feishu": {"webhook_url": ""},
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaises(ConfigError):
                load_config(config_path)


class QuoteParsingTests(unittest.TestCase):
    def test_parse_gold_quote(self):
        response = {
            "returnCode": "SUC0000",
            "errorMsg": None,
            "body": {
                "time": "2026-05-28 10:42",
                "data": [
                    {
                        "variety": "Au99.99",
                        "curPrice": "963.60",
                        "upDown": "-18.93",
                        "time": "10:42:36",
                        "goldNo": "AU9999",
                    }
                ],
            },
        }

        quote = parse_gold_quote(response, "AU9999")

        self.assertEqual(quote.gold_no, "AU9999")
        self.assertEqual(quote.variety, "Au99.99")
        self.assertEqual(quote.current_price, Decimal("963.60"))
        self.assertEqual(quote.up_down, Decimal("-18.93"))
        self.assertEqual(quote.source_time, "2026-05-28 10:42")

    def test_parse_gold_quote_requires_matching_gold_no(self):
        response = {
            "returnCode": "SUC0000",
            "body": {
                "time": "2026-05-28 10:42",
                "data": [{"goldNo": "AUTD", "curPrice": "963.58"}],
            },
        }

        with self.assertRaises(QuoteError):
            parse_gold_quote(response, "AU9999")


class ThresholdStateTests(unittest.TestCase):
    def test_buy_threshold_fires_once_until_rearmed(self):
        state = ThresholdState(ThresholdConfig(buy_below=Decimal("950"), sell_above=()))

        first = state.evaluate(make_quote("949"))
        second = state.evaluate(make_quote("948"))
        rearm = state.evaluate(make_quote("951"))
        third = state.evaluate(make_quote("949"))

        self.assertEqual([event.kind for event in first], ["buy"])
        self.assertEqual(second, [])
        self.assertEqual(rearm, [])
        self.assertEqual([event.kind for event in third], ["buy"])

    def test_sell_thresholds_fire_independently(self):
        state = ThresholdState(
            ThresholdConfig(
                buy_below=None,
                sell_above=(Decimal("1000"), Decimal("1010")),
            )
        )

        first = state.evaluate(make_quote("1005"))
        second = state.evaluate(make_quote("1008"))
        third = state.evaluate(make_quote("1011"))
        rearm_high = state.evaluate(make_quote("1009"))
        fourth = state.evaluate(make_quote("1011"))

        self.assertEqual([(event.kind, event.threshold) for event in first], [("sell", Decimal("1000"))])
        self.assertEqual(second, [])
        self.assertEqual([(event.kind, event.threshold) for event in third], [("sell", Decimal("1010"))])
        self.assertEqual(rearm_high, [])
        self.assertEqual([(event.kind, event.threshold) for event in fourth], [("sell", Decimal("1010"))])


class DisabledWindowTests(unittest.TestCase):
    def test_same_day_window(self):
        windows = (TimeWindow(dt.time(9, 0), dt.time(10, 0)),)

        self.assertEqual(
            get_disabled_until(windows, dt.datetime(2026, 5, 28, 9, 30)),
            dt.datetime(2026, 5, 28, 10, 0),
        )
        self.assertIsNone(get_disabled_until(windows, dt.datetime(2026, 5, 28, 10, 0)))

    def test_cross_midnight_window(self):
        windows = (TimeWindow(dt.time(23, 0), dt.time(9, 30)),)

        self.assertEqual(
            get_disabled_until(windows, dt.datetime(2026, 5, 28, 23, 30)),
            dt.datetime(2026, 5, 29, 9, 30),
        )
        self.assertEqual(
            get_disabled_until(windows, dt.datetime(2026, 5, 29, 8, 0)),
            dt.datetime(2026, 5, 29, 9, 30),
        )
        self.assertIsNone(get_disabled_until(windows, dt.datetime(2026, 5, 29, 12, 0)))


class BackoffTests(unittest.TestCase):
    def test_next_failure_delay(self):
        backoff = BackoffConfig(initial_seconds=60, max_seconds=300, multiplier=2)

        self.assertEqual(_next_failure_delay(backoff, None), 60)
        self.assertEqual(_next_failure_delay(backoff, 60), 120)
        self.assertEqual(_next_failure_delay(backoff, 240), 300)


class FeishuSignTests(unittest.TestCase):
    def test_generate_feishu_sign_matches_known_value(self):
        self.assertEqual(
            generate_feishu_sign("demo", 1599360473),
            "l1N0gAcBjdwBvGm1xMjOF0XSyaLRpR7tuO5dHfhAYc8=",
        )


class LogAnalysisTests(unittest.TestCase):
    SAMPLE_LOG = (
        "2026-06-21 13:13:14,078 INFO Quote AU9999 Au99.99 current=936.00 up_down=-3.18 source_time=2026-06-21 13:13\n"
        "2026-06-21 15:30:11,152 INFO Monitoring disabled by configured time window until 2026-06-21 20:00:00; sleeping 16188s\n"
        "2026-06-22 01:40:40,153 INFO Quote AU9999 Au99.99 current=0.00 up_down=0.00 source_time=2026-06-21 22:00\n"
        "2026-06-24 21:21:00,000 INFO Quote AU9999 Au99.99 current=867.00 up_down=-5.00 source_time=2026-06-24 21:21\n"
        "2026-06-25 10:50:35,000 INFO Quote AUTD Au(T+D) current=900.00 up_down=2.00 source_time=2026-06-25 10:50\n"
    )

    def _records(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            log_path = Path(temp_dir) / "log.txt"
            log_path.write_text(self.SAMPLE_LOG, encoding="utf-8")
            return parse_log(log_path)

    def test_parse_log_line_extracts_fields(self):
        record = parse_log_line(
            "2026-06-21 13:13:14,078 INFO Quote AU9999 Au99.99 current=936.00 up_down=-3.18 source_time=2026-06-21 13:13"
        )
        self.assertIsNotNone(record)
        self.assertEqual(record.gold_no, "AU9999")
        self.assertEqual(record.variety, "Au99.99")
        self.assertEqual(record.current_price, Decimal("936.00"))
        self.assertEqual(record.up_down, Decimal("-3.18"))
        self.assertEqual(record.timestamp, dt.datetime(2026, 6, 21, 13, 13, 14, 78000))

    def test_parse_log_line_ignores_non_quote_lines(self):
        self.assertIsNone(parse_log_line("2026-06-21 15:30:11,152 INFO Monitoring disabled ..."))
        self.assertIsNone(parse_log_line("garbage"))

    def test_parse_log_collects_only_quote_lines(self):
        records = self._records()
        self.assertEqual(len(records), 4)

    def test_filter_records_excludes_zero_by_default(self):
        records = self._records()
        kept = filter_records(records)
        self.assertEqual(len(kept), 3)
        self.assertTrue(all(record.current_price > 0 for record in kept))

    def test_filter_records_can_include_zero(self):
        records = self._records()
        self.assertEqual(len(filter_records(records, include_zero=True)), 4)

    def test_filter_records_by_date_and_gold_no(self):
        records = self._records()
        kept = filter_records(
            records,
            start=dt.datetime(2026, 6, 21),
            end=dt.datetime(2026, 6, 21, 23, 59, 59),
            gold_no="au9999",
        )
        self.assertEqual([record.current_price for record in kept], [Decimal("936.00")])

    def test_summarize_computes_change_and_extremes(self):
        records = filter_records(self._records(), gold_no="AU9999")
        stats = summarize(records)
        self.assertEqual(stats.count, 2)
        self.assertEqual(stats.first.current_price, Decimal("936.00"))
        self.assertEqual(stats.last.current_price, Decimal("867.00"))
        self.assertEqual(stats.change, Decimal("-69.00"))
        self.assertEqual(stats.min_record.current_price, Decimal("867.00"))
        self.assertEqual(stats.max_record.current_price, Decimal("936.00"))

    def test_summarize_rejects_empty(self):
        with self.assertRaises(AnalysisError):
            summarize([])

    def test_parse_time_arg_date_only_end_is_end_of_day(self):
        self.assertEqual(parse_time_arg("2026-06-21", is_end=False), dt.datetime(2026, 6, 21))
        self.assertEqual(
            parse_time_arg("2026-06-21", is_end=True),
            dt.datetime(2026, 6, 21, 23, 59, 59, 999999),
        )
        self.assertEqual(
            parse_time_arg("2026-06-21 13:30", is_end=False),
            dt.datetime(2026, 6, 21, 13, 30),
        )


if __name__ == "__main__":
    unittest.main()
