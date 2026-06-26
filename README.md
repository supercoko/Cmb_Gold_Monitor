# 招商银行金价监控 CmbGoldMonitor

监控招商银行公开金价行情，触发买入/卖出阈值时通过**飞书自定义机器人 Webhook** 推送提醒；内置请求抖动、失败退避、免打扰时间段等风控处理。附带日志分析工具，可按日期/时间筛选并绘制价格趋势图。

> ⚠️ 该公开接口返回的是**行情价**，并非银行实际买入价/卖出价，仅供参考。

## 功能特性

- **金价监控**：定时轮询招行公开行情接口，解析指定金种（默认 `AU9999` Au99.99）。
- **飞书提醒**：价格低于买入阈值或高于卖出阈值时推送消息，支持加签密钥。
- **阈值去抖**：同一阈值只在跨越时提醒一次，价格回到阈值另一侧后重新“armed”，避免反复刷屏。
- **风控处理**：
  - 轮询间隔抖动（`poll_jitter_seconds`），避免固定频率请求。
  - 失败指数退避（`failure_backoff`），接口异常时自动拉长重试间隔。
  - 免打扰时间段（`disabled_time_windows`），支持跨午夜。
- **文件日志**：可配置的滚动日志（大小切割 + 保留份数），同时可输出到控制台。
- **日志分析与绘图**：`analyze_log.py` 解析日志、统计区间涨跌/极值/均价，并绘制价格趋势图。

## 环境要求

- Python 3.10+（开发环境 3.12）。
- 监控脚本仅依赖标准库，**无需安装第三方包**。
- 仅日志绘图需要 [matplotlib](https://matplotlib.org/)：

  ```bash
  pip install matplotlib
  ```

  仅查看统计（`--no-plot`）时不需要 matplotlib。

## 快速开始

1. 复制配置模板并填写飞书 Webhook：

   ```bash
   cp config.example.json config.json
   ```

2. 编辑 `config.json`，至少填入 `feishu.webhook_url`，并设置 `thresholds`。

3. 试运行（只拉取一次、不真正发消息）：

   ```bash
   python cmb_gold_monitor.py --once --dry-run
   ```

4. 正式启动监控：

   ```bash
   python cmb_gold_monitor.py
   ```

> `config.json` 含有你的 Webhook 与密钥，已被 `.gitignore` 忽略，不会提交。

## 配置说明（config.json）

```jsonc
{
  "poll_interval_seconds": 30,        // 轮询间隔（秒）
  "poll_jitter_seconds": 5,           // 间隔随机抖动（秒），需 ≤ 轮询间隔
  "request_timeout_seconds": 10,      // 单次请求超时（秒）
  "failure_backoff": {                // 失败退避
    "initial_seconds": 60,            //   首次失败后等待
    "max_seconds": 300,               //   退避上限
    "multiplier": 2                   //   每次失败乘数（需 > 1）
  },
  "disabled_time_windows": [          // 免打扰时间段（本地时间，支持跨午夜）
    { "start": "02:30", "end": "09:00" },
    { "start": "15:30", "end": "20:00" }
  ],
  "logging": {                        // 日志配置
    "level": "INFO",                  //   DEBUG/INFO/WARNING/ERROR/CRITICAL
    "file": ".log/cmb_gold_monitor.log", //  日志文件路径，置空则只输出控制台
    "max_bytes": 5242880,             //   单文件大小上限（字节），超过即切割
    "backup_count": 5,                //   保留的历史日志份数
    "to_console": true                //   是否同时输出到控制台
  },
  "cmb": {
    "gold_no": "AU9999",              // 金种代码
    "url": "https://m.cmbchina.com/api/rate/gold"
  },
  "thresholds": {                     // 至少配置 buy_below 或 sell_above 其一
    "buy_below": 950,                 //   最新价低于该值 → 买入提醒
    "sell_above": [1010, 1200]        //   最新价高于任一值 → 卖出提醒
  },
  "feishu": {
    "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/xxxx",
    "secret": ""                      //   开启“签名校验”时填写，否则留空
  }
}
```

## 命令行参数

### 监控脚本 `cmb_gold_monitor.py`

| 参数 | 说明 |
| --- | --- |
| `--config PATH` | 配置文件路径，默认 `config.json` |
| `--once` | 只轮询一次后退出 |
| `--dry-run` | 打印提醒内容而不真正发送飞书消息 |
| `--log-file PATH` | 覆盖配置中的日志文件路径 |
| `--log-level LEVEL` | 覆盖日志级别（`DEBUG`/`INFO`/`WARNING`/`ERROR`/`CRITICAL`） |
| `--no-console-log` | 关闭控制台日志（仍写入日志文件） |

### 日志分析 `analyze_log.py`

解析监控日志，输出统计信息并绘制价格趋势图。

```bash
# 分析全部日志：统计 + 趋势图（默认自动探测 .log/cmb_gold_monitor.log，回退 log.txt）
python analyze_log.py

# 指定日期（仅给日期时 --end 默认包含当天 23:59:59）
python analyze_log.py --start 2026-06-24 --end 2026-06-24

# 指定时间段
python analyze_log.py --start "2026-06-24 09:00" --end "2026-06-24 15:30"

# 只看统计，不绘图（无需 matplotlib）
python analyze_log.py --no-plot

# 弹窗显示 / 自定义保存路径
python analyze_log.py --show
python analyze_log.py --output reports/jun.png
```

| 参数 | 说明 |
| --- | --- |
| `--log-file PATH` | 日志文件路径，默认自动探测 `.log/cmb_gold_monitor.log` 或 `log.txt` |
| `--start DT` | 起始时间，`YYYY-MM-DD` 或 `YYYY-MM-DD HH:MM[:SS]` |
| `--end DT` | 结束时间，格式同上；仅给日期时默认包含当天 23:59:59 |
| `--gold-no NO` | 只分析指定金种，例如 `AU9999` |
| `--include-zero` | 保留价格为 0 的记录（接口休市时段返回的 `0.00` 默认会被剔除） |
| `--output PATH` | 趋势图保存路径，默认 `.log/gold_trend.png` |
| `--show` | 弹窗显示趋势图而不保存文件 |
| `--no-plot` | 只输出统计信息，不绘图 |

输出统计包含：样本数、时间范围、起始价/最新价、区间涨跌（含百分比）、最低价/最高价（含时间点）、平均价。

## 提醒触发逻辑

- `buy_below`：最新价**首次**跌破阈值时提醒一次；价格回到阈值之上后才会重新触发。
- `sell_above`：可配置多个阈值，各自独立，最新价**首次**升破某阈值时提醒一次；回落后重新触发。

## 测试

```bash
python -m unittest discover -s tests
```

## 后台运行

Linux（systemd / nohup）示例：

```bash
nohup python cmb_gold_monitor.py >/dev/null 2>&1 &
```

日志会写入配置中的 `logging.file`，无需依赖 shell 重定向。

## 免责声明

本项目仅用于个人学习与价格提醒，所用接口为招行公开行情接口，返回的是行情价而非实际成交价。请勿用于任何商业用途或高频请求，使用风险自负。
