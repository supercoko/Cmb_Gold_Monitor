#!/usr/bin/env python3
"""Analyze CMB gold monitor logs and plot price trend charts.

Reads the log file produced by ``cmb_gold_monitor.py`` (lines such as
``2026-06-21 13:13:14,078 INFO Quote AU9999 Au99.99 current=936.00 up_down=-3.18 source_time=2026-06-21 13:13``),
optionally filters by a date / time range and gold variety, prints summary
statistics, and draws a price trend chart.
"""

from __future__ import annotations

import argparse
import datetime as dt
import re
import sys
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from cmb_gold_monitor import DEFAULT_LOG_FILE, _format_decimal

# Fallback log produced by shell redirection in older runs.
LEGACY_LOG_FILE = "log.txt"
DEFAULT_CHART_OUTPUT = ".log/gold_trend.png"

# Matches the "Quote ..." INFO lines emitted by run_once().
_QUOTE_LINE_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:,(?P<ms>\d{3}))?\s+"
    r"(?:INFO\s+)?Quote\s+"
    r"(?P<gold_no>\S+)\s+"
    r"(?P<variety>\S+)\s+"
    r"current=(?P<current>-?\d+(?:\.\d+)?)\s+"
    r"up_down=(?P<up_down>-?\d+(?:\.\d+)?)\s+"
    r"source_time=(?P<source_time>.*?)\s*$"
)


class AnalysisError(Exception):
    """Raised when the log cannot be analyzed."""


@dataclass(frozen=True)
class QuoteRecord:
    timestamp: dt.datetime
    gold_no: str
    variety: str
    current_price: Decimal
    up_down: Decimal
    source_time: str


def parse_log_line(line: str) -> QuoteRecord | None:
    """Parse a single log line into a QuoteRecord, or None if it is not a quote line."""
    match = _QUOTE_LINE_RE.match(line.strip())
    if match is None:
        return None

    timestamp = dt.datetime.strptime(match.group("ts"), "%Y-%m-%d %H:%M:%S")
    if match.group("ms"):
        timestamp = timestamp.replace(microsecond=int(match.group("ms")) * 1000)

    try:
        current_price = Decimal(match.group("current"))
        up_down = Decimal(match.group("up_down"))
    except InvalidOperation:
        return None

    return QuoteRecord(
        timestamp=timestamp,
        gold_no=match.group("gold_no"),
        variety=match.group("variety"),
        current_price=current_price,
        up_down=up_down,
        source_time=match.group("source_time"),
    )


def parse_log(path: str | Path) -> list[QuoteRecord]:
    log_path = Path(path)
    if not log_path.exists():
        raise AnalysisError(f"Log file not found: {log_path}")

    records: list[QuoteRecord] = []
    with log_path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            record = parse_log_line(line)
            if record is not None:
                records.append(record)
    return records


def filter_records(
    records: list[QuoteRecord],
    *,
    start: dt.datetime | None = None,
    end: dt.datetime | None = None,
    gold_no: str | None = None,
    include_zero: bool = False,
) -> list[QuoteRecord]:
    expected_no = gold_no.upper() if gold_no else None
    filtered = []
    for record in records:
        if not include_zero and record.current_price <= 0:
            continue
        if start is not None and record.timestamp < start:
            continue
        if end is not None and record.timestamp > end:
            continue
        if expected_no is not None and record.gold_no.upper() != expected_no:
            continue
        filtered.append(record)
    return filtered


@dataclass(frozen=True)
class QuoteStats:
    count: int
    first: QuoteRecord
    last: QuoteRecord
    min_record: QuoteRecord
    max_record: QuoteRecord
    average_price: Decimal

    @property
    def change(self) -> Decimal:
        return self.last.current_price - self.first.current_price


def summarize(records: list[QuoteRecord]) -> QuoteStats:
    if not records:
        raise AnalysisError("No quote records to summarize.")

    ordered = sorted(records, key=lambda record: record.timestamp)
    total = sum((record.current_price for record in ordered), Decimal("0"))
    average = (total / len(ordered)).quantize(Decimal("0.01"))

    return QuoteStats(
        count=len(ordered),
        first=ordered[0],
        last=ordered[-1],
        min_record=min(ordered, key=lambda record: record.current_price),
        max_record=max(ordered, key=lambda record: record.current_price),
        average_price=average,
    )


def format_stats(stats: QuoteStats) -> str:
    change = stats.change
    sign = "+" if change >= 0 else ""
    pct = Decimal("0")
    if stats.first.current_price != 0:
        pct = (change / stats.first.current_price * Decimal("100")).quantize(Decimal("0.01"))
    return "\n".join(
        [
            f"品种：{stats.first.variety} ({stats.first.gold_no})",
            f"样本数：{stats.count}",
            f"时间范围：{stats.first.timestamp:%Y-%m-%d %H:%M:%S} ~ {stats.last.timestamp:%Y-%m-%d %H:%M:%S}",
            f"起始价：{_format_decimal(stats.first.current_price)}",
            f"最新价：{_format_decimal(stats.last.current_price)}",
            f"区间涨跌：{sign}{_format_decimal(change)} ({sign}{pct}%)",
            f"最低价：{_format_decimal(stats.min_record.current_price)} "
            f"@ {stats.min_record.timestamp:%Y-%m-%d %H:%M:%S}",
            f"最高价：{_format_decimal(stats.max_record.current_price)} "
            f"@ {stats.max_record.timestamp:%Y-%m-%d %H:%M:%S}",
            f"平均价：{_format_decimal(stats.average_price)}",
        ]
    )


def plot_trend(
    records: list[QuoteRecord],
    *,
    output: str | Path | None = None,
    show: bool = False,
    title: str | None = None,
) -> str | None:
    """Plot the price trend. Returns the saved file path, or None when only shown."""
    if not records:
        raise AnalysisError("No quote records to plot.")

    # Import matplotlib lazily so parsing / stats work without it installed.
    import matplotlib

    if not show:
        matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt

    _configure_cjk_font(matplotlib)

    ordered = sorted(records, key=lambda record: record.timestamp)
    times = [record.timestamp for record in ordered]
    prices = [float(record.current_price) for record in ordered]

    fig, ax = plt.subplots(figsize=(12, 6))
    ax.plot(times, prices, color="#d4af37", linewidth=1.4, marker=".", markersize=3)

    min_record = min(ordered, key=lambda record: record.current_price)
    max_record = max(ordered, key=lambda record: record.current_price)
    ax.scatter([max_record.timestamp], [float(max_record.current_price)], color="#c0392b", zorder=5)
    ax.scatter([min_record.timestamp], [float(min_record.current_price)], color="#27ae60", zorder=5)
    ax.annotate(
        f"最高 {_format_decimal(max_record.current_price)}",
        (max_record.timestamp, float(max_record.current_price)),
        textcoords="offset points",
        xytext=(0, 10),
        ha="center",
        color="#c0392b",
    )
    ax.annotate(
        f"最低 {_format_decimal(min_record.current_price)}",
        (min_record.timestamp, float(min_record.current_price)),
        textcoords="offset points",
        xytext=(0, -16),
        ha="center",
        color="#27ae60",
    )

    variety = ordered[0].variety
    gold_no = ordered[0].gold_no
    ax.set_title(title or f"招商银行金价趋势 {variety} ({gold_no})")
    ax.set_xlabel("时间")
    ax.set_ylabel("价格 (元/克)")
    ax.grid(True, linestyle="--", alpha=0.4)

    locator = mdates.AutoDateLocator()
    ax.xaxis.set_major_locator(locator)
    ax.xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator))
    fig.autofmt_xdate()
    fig.tight_layout()

    if show:
        plt.show()
        plt.close(fig)
        return None

    out_path = Path(output or DEFAULT_CHART_OUTPUT)
    if out_path.parent and not out_path.parent.exists():
        out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=120)
    plt.close(fig)
    return str(out_path)


def _configure_cjk_font(matplotlib: object) -> None:
    """Best-effort: pick an installed CJK font so Chinese labels render."""
    from matplotlib import font_manager

    candidates = ["Microsoft YaHei", "SimHei", "PingFang SC", "Noto Sans CJK SC", "WenQuanYi Zen Hei"]
    available = {font.name for font in font_manager.fontManager.ttflist}
    chosen = [name for name in candidates if name in available]
    if chosen:
        matplotlib.rcParams["font.sans-serif"] = chosen + matplotlib.rcParams.get("font.sans-serif", [])
    matplotlib.rcParams["axes.unicode_minus"] = False


def _default_log_file() -> str:
    if Path(DEFAULT_LOG_FILE).exists():
        return DEFAULT_LOG_FILE
    if Path(LEGACY_LOG_FILE).exists():
        return LEGACY_LOG_FILE
    return DEFAULT_LOG_FILE


def parse_time_arg(value: str, *, is_end: bool) -> dt.datetime:
    """Parse a --start/--end value.

    Accepts ``YYYY-MM-DD`` (date only) or ``YYYY-MM-DD HH:MM[:SS]``. A date-only
    --end is treated as the end of that day so the whole day is included.
    """
    raw = value.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return dt.datetime.strptime(raw, fmt)
        except ValueError:
            continue
    try:
        date_only = dt.datetime.strptime(raw, "%Y-%m-%d")
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"无法解析时间 {value!r}，请使用 YYYY-MM-DD 或 'YYYY-MM-DD HH:MM[:SS]'。"
        ) from exc
    if is_end:
        return date_only.replace(hour=23, minute=59, second=59, microsecond=999999)
    return date_only


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="分析招商银行金价监控日志并绘制价格趋势图。",
    )
    parser.add_argument(
        "--log-file",
        help=f"日志文件路径。默认自动探测 {DEFAULT_LOG_FILE} 或 {LEGACY_LOG_FILE}。",
    )
    parser.add_argument(
        "--start",
        type=lambda v: parse_time_arg(v, is_end=False),
        help="起始时间，格式 YYYY-MM-DD 或 'YYYY-MM-DD HH:MM[:SS]'。",
    )
    parser.add_argument(
        "--end",
        type=lambda v: parse_time_arg(v, is_end=True),
        help="结束时间，格式同 --start；仅给日期时默认包含当天 23:59:59。",
    )
    parser.add_argument("--gold-no", help="只分析指定金种代码，例如 AU9999。")
    parser.add_argument(
        "--include-zero",
        action="store_true",
        help="包含价格为 0 的记录（接口在休市时段返回的 0.00 默认会被剔除）。",
    )
    parser.add_argument(
        "--output",
        help=f"趋势图保存路径。默认 {DEFAULT_CHART_OUTPUT}。",
    )
    parser.add_argument("--show", action="store_true", help="弹窗显示趋势图而不是保存文件。")
    parser.add_argument("--no-plot", action="store_true", help="只输出统计信息，不绘图。")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.start and args.end and args.start > args.end:
        print("错误：--start 不能晚于 --end。", file=sys.stderr)
        return 2

    log_file = args.log_file or _default_log_file()
    try:
        records = parse_log(log_file)
        selected = filter_records(
            records,
            start=args.start,
            end=args.end,
            gold_no=args.gold_no,
            include_zero=args.include_zero,
        )
        if not selected:
            scope = "指定范围内" if (args.start or args.end or args.gold_no) else "日志中"
            print(f"{scope}没有可用的金价记录（共解析到 {len(records)} 条记录）。", file=sys.stderr)
            return 1

        stats = summarize(selected)
        print(format_stats(stats))

        if not args.no_plot:
            saved = plot_trend(selected, output=args.output, show=args.show)
            if saved:
                print(f"\n趋势图已保存：{saved}")
    except AnalysisError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
