#!/usr/bin/env python3
"""Monitor CMB public gold quotes and send Feishu webhook alerts."""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import hmac
import json
import logging
import logging.handlers
import random
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


CMB_GOLD_URL = "https://m.cmbchina.com/api/rate/gold"
CMB_BUSINESS_ID = "LB5010CmbMobileBff"
DEFAULT_CONFIG_PATH = "config.json"
DEFAULT_POLL_INTERVAL_SECONDS = 30.0
DEFAULT_POLL_JITTER_SECONDS = 5.0
DEFAULT_REQUEST_TIMEOUT_SECONDS = 10.0
DEFAULT_FAILURE_BACKOFF_INITIAL_SECONDS = 60.0
DEFAULT_FAILURE_BACKOFF_MAX_SECONDS = 300.0
DEFAULT_FAILURE_BACKOFF_MULTIPLIER = 2.0
DEFAULT_GOLD_NO = "AU9999"
DEFAULT_LOG_LEVEL = "INFO"
DEFAULT_LOG_FILE = ".log/cmb_gold_monitor.log"
DEFAULT_LOG_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_LOG_BACKUP_COUNT = 5
DEFAULT_LOG_TO_CONSOLE = True
LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"
VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


class MonitorError(Exception):
    """Base class for expected monitor failures."""


class ConfigError(MonitorError):
    """Raised when the configuration file is invalid."""


class QuoteError(MonitorError):
    """Raised when the CMB quote payload cannot be parsed."""


class NotificationError(MonitorError):
    """Raised when a Feishu notification cannot be sent."""


@dataclass(frozen=True)
class CmbConfig:
    gold_no: str
    url: str


@dataclass(frozen=True)
class ThresholdConfig:
    buy_below: Decimal | None
    sell_above: tuple[Decimal, ...]


@dataclass(frozen=True)
class FeishuConfig:
    webhook_url: str
    secret: str | None


@dataclass(frozen=True)
class BackoffConfig:
    initial_seconds: float
    max_seconds: float
    multiplier: float


@dataclass(frozen=True)
class TimeWindow:
    start: dt.time
    end: dt.time


@dataclass(frozen=True)
class LoggingConfig:
    level: str
    file: str | None
    max_bytes: int
    backup_count: int
    to_console: bool


@dataclass(frozen=True)
class MonitorConfig:
    poll_interval_seconds: float
    poll_jitter_seconds: float
    request_timeout_seconds: float
    failure_backoff: BackoffConfig
    disabled_time_windows: tuple[TimeWindow, ...]
    logging: LoggingConfig
    cmb: CmbConfig
    thresholds: ThresholdConfig
    feishu: FeishuConfig


@dataclass(frozen=True)
class GoldQuote:
    gold_no: str
    variety: str
    current_price: Decimal
    up_down: Decimal
    quote_time: str
    source_time: str


@dataclass(frozen=True)
class AlertEvent:
    kind: str
    threshold: Decimal
    quote: GoldQuote

    @property
    def title(self) -> str:
        if self.kind == "buy":
            return "买入提醒"
        return "卖出提醒"


class ThresholdState:
    """Tracks threshold crossings so alerts fire once until re-armed."""

    def __init__(self, thresholds: ThresholdConfig) -> None:
        self._thresholds = thresholds
        self._buy_active = False
        self._sell_active = {threshold: False for threshold in thresholds.sell_above}

    def evaluate(self, quote: GoldQuote) -> list[AlertEvent]:
        events: list[AlertEvent] = []

        buy_below = self._thresholds.buy_below
        if buy_below is not None:
            if quote.current_price < buy_below:
                if not self._buy_active:
                    events.append(AlertEvent("buy", buy_below, quote))
                self._buy_active = True
            else:
                self._buy_active = False

        for threshold in self._thresholds.sell_above:
            if quote.current_price > threshold:
                if not self._sell_active[threshold]:
                    events.append(AlertEvent("sell", threshold, quote))
                self._sell_active[threshold] = True
            else:
                self._sell_active[threshold] = False

        return events


def load_config(path: str | Path = DEFAULT_CONFIG_PATH) -> MonitorConfig:
    config_path = Path(path)
    if not config_path.exists():
        raise ConfigError(
            f"Config file not found: {config_path}. Copy config.example.json to "
            "config.json and fill in your Feishu webhook."
        )

    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in {config_path}: {exc}") from exc

    root = _require_object(raw, "root config")
    poll_interval = _parse_positive_float(
        root.get("poll_interval_seconds", DEFAULT_POLL_INTERVAL_SECONDS),
        "poll_interval_seconds",
    )
    poll_jitter = _parse_non_negative_float(
        root.get("poll_jitter_seconds", DEFAULT_POLL_JITTER_SECONDS),
        "poll_jitter_seconds",
    )
    if poll_jitter > poll_interval:
        raise ConfigError("poll_jitter_seconds must be less than or equal to poll_interval_seconds.")

    request_timeout = _parse_positive_float(
        root.get("request_timeout_seconds", DEFAULT_REQUEST_TIMEOUT_SECONDS),
        "request_timeout_seconds",
    )
    failure_backoff = _parse_backoff_config(root.get("failure_backoff", {}))
    disabled_time_windows = _parse_disabled_time_windows(root.get("disabled_time_windows", []))
    logging_config = _parse_logging_config(root.get("logging", {}))

    cmb_raw = _require_object(root.get("cmb", {}), "cmb")
    cmb = CmbConfig(
        gold_no=_parse_non_empty_string(cmb_raw.get("gold_no", DEFAULT_GOLD_NO), "cmb.gold_no"),
        url=_parse_non_empty_string(cmb_raw.get("url", CMB_GOLD_URL), "cmb.url"),
    )

    thresholds_raw = _require_object(root.get("thresholds"), "thresholds")
    thresholds = ThresholdConfig(
        buy_below=_parse_optional_decimal(thresholds_raw.get("buy_below"), "thresholds.buy_below"),
        sell_above=_parse_sell_thresholds(thresholds_raw.get("sell_above", [])),
    )
    if thresholds.buy_below is None and not thresholds.sell_above:
        raise ConfigError("At least one buy_below or sell_above threshold is required.")

    feishu_raw = _require_object(root.get("feishu"), "feishu")
    feishu = FeishuConfig(
        webhook_url=_parse_non_empty_string(feishu_raw.get("webhook_url"), "feishu.webhook_url"),
        secret=_parse_optional_string(feishu_raw.get("secret"), "feishu.secret"),
    )

    return MonitorConfig(
        poll_interval_seconds=poll_interval,
        poll_jitter_seconds=poll_jitter,
        request_timeout_seconds=request_timeout,
        failure_backoff=failure_backoff,
        disabled_time_windows=disabled_time_windows,
        logging=logging_config,
        cmb=cmb,
        thresholds=thresholds,
        feishu=feishu,
    )


def fetch_cmb_gold_response(url: str, timeout_seconds: float) -> Mapping[str, Any]:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "cmb-gold-monitor/1.0",
            "X-B3-BusinessId": CMB_BUSINESS_ID,
        },
        method="GET",
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            payload = response.read().decode(charset)
    except urllib.error.URLError as exc:
        raise QuoteError(f"Failed to fetch CMB gold quote: {exc}") from exc

    try:
        data = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise QuoteError(f"CMB response is not valid JSON: {exc}") from exc

    if not isinstance(data, Mapping):
        raise QuoteError("CMB response JSON root is not an object.")
    return data


def parse_gold_quote(response: Mapping[str, Any], gold_no: str) -> GoldQuote:
    return_code = response.get("returnCode")
    if return_code != "SUC0000":
        raise QuoteError(f"CMB returned {return_code}: {response.get('errorMsg')}")

    body = _require_mapping(response.get("body"), "body", QuoteError)
    rows = body.get("data")
    if not isinstance(rows, list):
        raise QuoteError("CMB response body.data is not a list.")

    expected_no = gold_no.upper()
    matched_row: Mapping[str, Any] | None = None
    for row in rows:
        if isinstance(row, Mapping) and str(row.get("goldNo", "")).upper() == expected_no:
            matched_row = row
            break

    if matched_row is None:
        available = ", ".join(str(row.get("goldNo")) for row in rows if isinstance(row, Mapping))
        raise QuoteError(f"Gold quote {gold_no} was not found. Available goldNo values: {available}")

    return GoldQuote(
        gold_no=str(matched_row.get("goldNo", gold_no)),
        variety=_parse_non_empty_string(matched_row.get("variety"), "variety", QuoteError),
        current_price=_parse_decimal(matched_row.get("curPrice"), "curPrice", QuoteError),
        up_down=_parse_decimal(matched_row.get("upDown", "0"), "upDown", QuoteError),
        quote_time=str(matched_row.get("time", "")),
        source_time=str(body.get("time", "")),
    )


def generate_feishu_sign(secret: str, timestamp: int) -> str:
    string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
    digest = hmac.new(string_to_sign, b"", hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def build_feishu_payload(text: str, secret: str | None = None, timestamp: int | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "msg_type": "text",
        "content": {"text": text},
    }
    if secret:
        signed_at = int(time.time()) if timestamp is None else timestamp
        payload["timestamp"] = str(signed_at)
        payload["sign"] = generate_feishu_sign(secret, signed_at)
    return payload


def send_feishu_message(
    webhook_url: str,
    text: str,
    *,
    secret: str | None = None,
    timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
) -> Mapping[str, Any] | str:
    payload = build_feishu_payload(text, secret=secret)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        webhook_url,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            response_text = response.read().decode(charset)
            status = getattr(response, "status", 200)
    except urllib.error.URLError as exc:
        raise NotificationError(f"Failed to send Feishu message: {exc}") from exc

    if status < 200 or status >= 300:
        raise NotificationError(f"Feishu webhook returned HTTP {status}: {response_text}")

    if not response_text.strip():
        return ""

    try:
        response_json = json.loads(response_text)
    except json.JSONDecodeError:
        return response_text

    if isinstance(response_json, Mapping):
        code = response_json.get("code", response_json.get("StatusCode"))
        if code not in (None, 0, "0"):
            message = response_json.get("msg", response_json.get("StatusMessage", response_json))
            raise NotificationError(f"Feishu webhook rejected message: {message}")
        return response_json
    return response_text


def build_alert_message(event: AlertEvent) -> str:
    quote = event.quote
    direction = "低于" if event.kind == "buy" else "高于"
    return "\n".join(
        [
            f"【招商银行公开行情价】{event.title}",
            f"品种：{quote.variety} ({quote.gold_no})",
            f"最新价：{_format_decimal(quote.current_price)}",
            f"触发条件：最新价 {direction} {_format_decimal(event.threshold)}",
            f"涨跌：{_format_decimal(quote.up_down)}",
            f"行情时间：{quote.source_time or quote.quote_time}",
            "注意：该公开接口为行情价，不是银行实际买入价/卖出价。",
        ]
    )


def get_disabled_until(
    windows: tuple[TimeWindow, ...],
    now: dt.datetime | None = None,
) -> dt.datetime | None:
    checked_at = dt.datetime.now() if now is None else now
    active_window_ends = [
        _window_end_datetime(checked_at, window)
        for window in windows
        if _time_in_window(checked_at.time(), window)
    ]
    if not active_window_ends:
        return None
    return min(active_window_ends)


def run_once(
    config: MonitorConfig,
    state: ThresholdState,
    *,
    dry_run: bool = False,
    fetcher: Callable[[str, float], Mapping[str, Any]] = fetch_cmb_gold_response,
    sender: Callable[..., Mapping[str, Any] | str] = send_feishu_message,
) -> tuple[GoldQuote, list[AlertEvent]]:
    response = fetcher(config.cmb.url, config.request_timeout_seconds)
    quote = parse_gold_quote(response, config.cmb.gold_no)
    events = state.evaluate(quote)

    logging.info(
        "Quote %s %s current=%s up_down=%s source_time=%s",
        quote.gold_no,
        quote.variety,
        _format_decimal(quote.current_price),
        _format_decimal(quote.up_down),
        quote.source_time or quote.quote_time,
    )

    for event in events:
        message = build_alert_message(event)
        if dry_run:
            logging.info("Dry-run alert:\n%s", message)
        else:
            sender(
                config.feishu.webhook_url,
                message,
                secret=config.feishu.secret,
                timeout_seconds=config.request_timeout_seconds,
            )
            logging.info("Sent %s at threshold %s", event.title, _format_decimal(event.threshold))

    return quote, events


def run_monitor(config: MonitorConfig, *, once: bool = False, dry_run: bool = False) -> None:
    state = ThresholdState(config.thresholds)
    logging.info(
        "Starting CMB gold monitor: gold_no=%s interval=%ss jitter=%ss dry_run=%s",
        config.cmb.gold_no,
        _format_seconds(config.poll_interval_seconds),
        _format_seconds(config.poll_jitter_seconds),
        dry_run,
    )

    failure_delay: float | None = None
    while True:
        disabled_until = get_disabled_until(config.disabled_time_windows)
        if disabled_until is not None:
            failure_delay = None
            sleep_seconds = max(1.0, (disabled_until - dt.datetime.now()).total_seconds())
            logging.info(
                "Monitoring disabled by configured time window until %s; sleeping %ss",
                disabled_until.strftime("%Y-%m-%d %H:%M:%S"),
                _format_seconds(sleep_seconds),
            )
            if once:
                return
            time.sleep(sleep_seconds)
            continue

        started_at = time.monotonic()
        try:
            run_once(config, state, dry_run=dry_run)
            failure_delay = None
        except MonitorError as exc:
            logging.error("%s", exc)
            if once:
                raise
            failure_delay = _next_failure_delay(config.failure_backoff, failure_delay)
            logging.info("Next retry after failure in %ss", _format_seconds(failure_delay))

        if once:
            return

        elapsed = time.monotonic() - started_at
        if failure_delay is None:
            next_delay = _normal_poll_delay(config)
        else:
            next_delay = failure_delay
        time.sleep(max(0.0, next_delay - elapsed))


def configure_logging(config: LoggingConfig) -> None:
    """Configure root logging to write to a rotating file and/or the console."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, config.level, logging.INFO))

    # Drop any handlers from a previous configuration so repeated calls
    # (e.g. in tests) don't duplicate log lines.
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()

    formatter = logging.Formatter(LOG_FORMAT)

    if config.file:
        log_path = Path(config.file)
        if log_path.parent and not log_path.parent.exists():
            log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            log_path,
            maxBytes=config.max_bytes,
            backupCount=config.backup_count,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)

    if config.to_console or not config.file:
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        root.addHandler(console_handler)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Monitor CMB public gold quotes and alert via Feishu.")
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH, help="Path to config JSON. Default: config.json")
    parser.add_argument("--once", action="store_true", help="Poll once and exit.")
    parser.add_argument("--dry-run", action="store_true", help="Print alerts instead of sending Feishu messages.")
    parser.add_argument(
        "--log-file",
        help="Override logging.file from config. Path to the log file.",
    )
    parser.add_argument(
        "--log-level",
        choices=VALID_LOG_LEVELS,
        help="Override logging.level from config.",
    )
    parser.add_argument(
        "--no-console-log",
        action="store_true",
        help="Disable console logging (still writes to the log file if configured).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    # Basic console logging until the config (and its logging section) is loaded.
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)

    try:
        config = load_config(args.config)
        log_config = config.logging
        if args.log_file is not None:
            log_config = replace(log_config, file=args.log_file)
        if args.log_level is not None:
            log_config = replace(log_config, level=args.log_level)
        if args.no_console_log:
            log_config = replace(log_config, to_console=False)
        configure_logging(log_config)
        run_monitor(config, once=args.once, dry_run=args.dry_run)
    except KeyboardInterrupt:
        logging.info("Stopped by user.")
        return 130
    except MonitorError as exc:
        logging.error("%s", exc)
        return 2
    return 0


def _require_object(value: Any, name: str) -> Mapping[str, Any]:
    return _require_mapping(value, name, ConfigError)


def _require_mapping(
    value: Any,
    name: str,
    error_cls: type[MonitorError],
) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise error_cls(f"{name} must be an object.")
    return value


def _parse_non_empty_string(
    value: Any,
    name: str,
    error_cls: type[MonitorError] = ConfigError,
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise error_cls(f"{name} must be a non-empty string.")
    return value.strip()


def _parse_optional_string(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"{name} must be a string when provided.")
    value = value.strip()
    return value or None


def _parse_positive_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ConfigError(f"{name} must be a positive number.")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} must be a positive number.") from exc
    if parsed <= 0:
        raise ConfigError(f"{name} must be greater than 0.")
    return parsed


def _parse_non_negative_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ConfigError(f"{name} must be a non-negative number.")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} must be a non-negative number.") from exc
    if parsed < 0:
        raise ConfigError(f"{name} must be greater than or equal to 0.")
    return parsed


def _parse_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"{name} must be a positive integer.")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} must be a positive integer.") from exc
    if parsed <= 0:
        raise ConfigError(f"{name} must be greater than 0.")
    return parsed


def _parse_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"{name} must be a non-negative integer.")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} must be a non-negative integer.") from exc
    if parsed < 0:
        raise ConfigError(f"{name} must be greater than or equal to 0.")
    return parsed


def _parse_backoff_config(value: Any) -> BackoffConfig:
    raw = _require_object(value, "failure_backoff")
    initial_seconds = _parse_positive_float(
        raw.get("initial_seconds", DEFAULT_FAILURE_BACKOFF_INITIAL_SECONDS),
        "failure_backoff.initial_seconds",
    )
    max_seconds = _parse_positive_float(
        raw.get("max_seconds", DEFAULT_FAILURE_BACKOFF_MAX_SECONDS),
        "failure_backoff.max_seconds",
    )
    multiplier = _parse_positive_float(
        raw.get("multiplier", DEFAULT_FAILURE_BACKOFF_MULTIPLIER),
        "failure_backoff.multiplier",
    )
    if max_seconds < initial_seconds:
        raise ConfigError("failure_backoff.max_seconds must be greater than or equal to initial_seconds.")
    if multiplier <= 1:
        raise ConfigError("failure_backoff.multiplier must be greater than 1.")
    return BackoffConfig(
        initial_seconds=initial_seconds,
        max_seconds=max_seconds,
        multiplier=multiplier,
    )


def _parse_logging_config(value: Any) -> LoggingConfig:
    raw = _require_object(value, "logging")

    level = _parse_non_empty_string(
        raw.get("level", DEFAULT_LOG_LEVEL), "logging.level"
    ).upper()
    if level not in VALID_LOG_LEVELS:
        raise ConfigError(
            f"logging.level must be one of {', '.join(VALID_LOG_LEVELS)}."
        )

    file_value = raw.get("file", DEFAULT_LOG_FILE)
    if file_value is None or file_value == "":
        log_file: str | None = None
    else:
        log_file = _parse_non_empty_string(file_value, "logging.file")

    max_bytes = _parse_positive_int(
        raw.get("max_bytes", DEFAULT_LOG_MAX_BYTES), "logging.max_bytes"
    )
    backup_count = _parse_non_negative_int(
        raw.get("backup_count", DEFAULT_LOG_BACKUP_COUNT), "logging.backup_count"
    )

    to_console = raw.get("to_console", DEFAULT_LOG_TO_CONSOLE)
    if not isinstance(to_console, bool):
        raise ConfigError("logging.to_console must be a boolean.")

    return LoggingConfig(
        level=level,
        file=log_file,
        max_bytes=max_bytes,
        backup_count=backup_count,
        to_console=to_console,
    )


def _parse_disabled_time_windows(value: Any) -> tuple[TimeWindow, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ConfigError("disabled_time_windows must be a list.")

    windows: list[TimeWindow] = []
    for index, item in enumerate(value):
        raw = _require_object(item, f"disabled_time_windows[{index}]")
        start = _parse_local_time(raw.get("start"), f"disabled_time_windows[{index}].start")
        end = _parse_local_time(raw.get("end"), f"disabled_time_windows[{index}].end")
        if start == end:
            raise ConfigError(f"disabled_time_windows[{index}] start and end must be different.")
        windows.append(TimeWindow(start=start, end=end))
    return tuple(windows)


def _parse_local_time(value: Any, name: str) -> dt.time:
    raw = _parse_non_empty_string(value, name)
    try:
        parsed = dt.time.fromisoformat(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must use HH:MM or HH:MM:SS format.") from exc
    if parsed.tzinfo is not None:
        raise ConfigError(f"{name} must be a local time without timezone.")
    if parsed.microsecond:
        raise ConfigError(f"{name} must not include fractional seconds.")
    return parsed


def _parse_optional_decimal(value: Any, name: str) -> Decimal | None:
    if value is None or value == "":
        return None
    return _parse_decimal(value, name)


def _parse_sell_thresholds(value: Any) -> tuple[Decimal, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ConfigError("thresholds.sell_above must be a list.")
    thresholds = {_parse_decimal(item, "thresholds.sell_above") for item in value}
    return tuple(sorted(thresholds))


def _parse_decimal(
    value: Any,
    name: str,
    error_cls: type[MonitorError] = ConfigError,
) -> Decimal:
    if isinstance(value, bool):
        raise error_cls(f"{name} must be a number.")
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError) as exc:
        raise error_cls(f"{name} must be a number.") from exc
    if not parsed.is_finite():
        raise error_cls(f"{name} must be a finite number.")
    return parsed


def _format_decimal(value: Decimal) -> str:
    return format(value, "f")


def _format_seconds(value: float) -> str:
    if value.is_integer():
        return str(int(value))
    return str(value)


def _time_in_window(current_time: dt.time, window: TimeWindow) -> bool:
    if window.start < window.end:
        return window.start <= current_time < window.end
    return current_time >= window.start or current_time < window.end


def _window_end_datetime(now: dt.datetime, window: TimeWindow) -> dt.datetime:
    end_today = dt.datetime.combine(now.date(), window.end)
    if window.start < window.end:
        return end_today
    if now.time() < window.end:
        return end_today
    return end_today + dt.timedelta(days=1)


def _next_failure_delay(backoff: BackoffConfig, current_delay: float | None) -> float:
    if current_delay is None:
        return backoff.initial_seconds
    return min(backoff.max_seconds, current_delay * backoff.multiplier)


def _normal_poll_delay(config: MonitorConfig) -> float:
    if config.poll_jitter_seconds <= 0:
        return config.poll_interval_seconds
    jitter = random.uniform(-config.poll_jitter_seconds, config.poll_jitter_seconds)
    return max(0.0, config.poll_interval_seconds + jitter)


if __name__ == "__main__":
    sys.exit(main())
