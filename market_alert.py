#!/usr/bin/env python3
"""
美股指数回撤监控：用于场外 QDII 分批建仓提醒。

设计原则：
- 不自动交易，只发“检查/考虑买入”邮件。
- 每隔约 3 小时读取一次 SPY / QQQ 行情。
- 以近 60 个交易日高点的回撤幅度作为触发条件。
- 邮件会同时显示近 60 日低点，方便判断是否接近近期低位。
- 复用本仓库 check_price.py 的 SMTP 配置。
"""

from __future__ import annotations

import json
import os
import smtplib
import ssl
from dataclasses import dataclass
from datetime import datetime
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yfinance as yf

from check_price import (
    SMTP_PASSWORD,
    SMTP_PORT,
    SMTP_SERVER,
    SMTP_USER,
    TO_EMAIL,
)

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "market_state.json"
TIMEZONE = ZoneInfo("Asia/Shanghai")
LOOKBACK_DAYS = 60
RESET_DRAWDOWN = 0.01


def env_float(name: str, default: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class Rule:
    ticker: str
    label: str
    fund_code: str
    fund_name: str
    budget_cny: float
    thresholds: tuple[tuple[float, float], ...]


RULES = (
    Rule(
        ticker="SPY",
        label="标普500",
        fund_code="022523",
        fund_name="天弘标普500发起(QDII-FOF)D",
        budget_cny=env_float("SP500_BUDGET_CNY", 1600.0),
        thresholds=(
            (0.03, 0.25),
            (0.05, 0.45),
            (0.08, 0.70),
            (0.12, 1.00),
        ),
    ),
    Rule(
        ticker="QQQ",
        label="纳斯达克100",
        fund_code="022525",
        fund_name="天弘纳斯达克100指数发起(QDII)D",
        budget_cny=env_float("NDX_BUDGET_CNY", 400.0),
        thresholds=(
            (0.05, 0.20),
            (0.08, 0.45),
            (0.12, 0.70),
            (0.18, 1.00),
        ),
    ),
)


def now_local() -> datetime:
    return datetime.now(TIMEZONE)


def load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {}
    try:
        value = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def fetch_snapshot(ticker: str) -> dict[str, Any]:
    asset = yf.Ticker(ticker)

    daily = asset.history(
        period="6mo",
        interval="1d",
        auto_adjust=True,
        actions=False,
    ).dropna(subset=["Close"])

    if len(daily) < LOOKBACK_DAYS:
        raise RuntimeError(
            f"{ticker}: 日线不足 {LOOKBACK_DAYS} 个交易日，实际 {len(daily)}"
        )

    intraday = asset.history(
        period="5d",
        interval="30m",
        auto_adjust=True,
        actions=False,
        prepost=False,
    ).dropna(subset=["Close"])

    recent = daily.tail(LOOKBACK_DAYS)
    high_60 = float(recent["High"].max())
    low_60 = float(recent["Low"].min())

    if not intraday.empty:
        latest_price = float(intraday["Close"].iloc[-1])
        latest_ts = intraday.index[-1]
    else:
        latest_price = float(daily["Close"].iloc[-1])
        latest_ts = daily.index[-1]

    high_60 = max(high_60, latest_price)
    low_60 = min(low_60, latest_price)

    drawdown = max(0.0, 1.0 - latest_price / high_60)
    from_low = latest_price / low_60 - 1.0

    return {
        "ticker": ticker,
        "price": latest_price,
        "high_60": high_60,
        "low_60": low_60,
        "drawdown": drawdown,
        "from_low": from_low,
        "market_timestamp": str(latest_ts),
    }


def current_stage(rule: Rule, drawdown: float) -> tuple[int, float, float]:
    stage = 0
    threshold = 0.0
    cumulative_ratio = 0.0
    for idx, (dd, ratio) in enumerate(rule.thresholds, start=1):
        if drawdown >= dd:
            stage = idx
            threshold = dd
            cumulative_ratio = ratio
    return stage, threshold, cumulative_ratio


def fetch_usdcny() -> str:
    try:
        asset = yf.Ticker("CNY=X")
        data = asset.history(
            period="5d",
            interval="1h",
            auto_adjust=False,
            actions=False,
        ).dropna(subset=["Close"])
        if data.empty:
            return "未获取"
        return f"{float(data['Close'].iloc[-1]):.4f}"
    except Exception:
        return "未获取"


def send_mail(subject: str, body: str) -> bool:
    if not SMTP_PASSWORD:
        print("[SMTP] 未检测到 SMTP_PASSWORD，无法发邮件")
        return False

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = SMTP_USER
    msg["To"] = TO_EMAIL

    context = ssl.create_default_context()

    try:
        if SMTP_PORT == 465:
            with smtplib.SMTP_SSL(
                SMTP_SERVER,
                SMTP_PORT,
                timeout=30,
                context=context,
            ) as server:
                server.login(SMTP_USER, SMTP_PASSWORD)
                server.sendmail(
                    SMTP_USER,
                    [TO_EMAIL],
                    msg.as_string(),
                )
        else:
            with smtplib.SMTP(
                SMTP_SERVER,
                SMTP_PORT,
                timeout=30,
            ) as server:
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
                server.login(SMTP_USER, SMTP_PASSWORD)
                server.sendmail(
                    SMTP_USER,
                    [TO_EMAIL],
                    msg.as_string(),
                )

        print(f"[SMTP] 邮件发送成功: {subject}")
        return True
    except Exception as exc:
        print(f"[SMTP] 邮件发送失败: {exc}")
        return False


def main() -> int:
    state = load_state()
    changed = False
    alerts: list[dict[str, Any]] = []
    snapshots: list[tuple[Rule, dict[str, Any], int]] = []

    for rule in RULES:
        snap = fetch_snapshot(rule.ticker)
        stage, threshold, cumulative_ratio = current_stage(
            rule,
            snap["drawdown"],
        )

        asset_state = state.setdefault(
            rule.ticker,
            {"last_alerted_stage": 0},
        )
        last_alerted_stage = int(
            asset_state.get("last_alerted_stage", 0)
        )

        # 只有重新回到距 60 日高点 1% 以内，才重置一轮提醒。
        if (
            stage == 0
            and snap["drawdown"] <= RESET_DRAWDOWN
            and last_alerted_stage != 0
        ):
            asset_state["last_alerted_stage"] = 0
            asset_state["reset_at"] = now_local().isoformat(
                timespec="seconds"
            )
            last_alerted_stage = 0
            changed = True

        if stage > last_alerted_stage:
            cumulative_cny = round(
                rule.budget_cny * cumulative_ratio
            )
            alerts.append(
                {
                    "rule": rule,
                    "snap": snap,
                    "stage": stage,
                    "threshold": threshold,
                    "cumulative_ratio": cumulative_ratio,
                    "cumulative_cny": cumulative_cny,
                }
            )

        snapshots.append((rule, snap, stage))

    print("=" * 72)
    print(
        f"[市场监控] {now_local().strftime('%Y-%m-%d %H:%M:%S %Z')}"
    )
    for rule, snap, stage in snapshots:
        print(
            f"{rule.label}({rule.ticker}) "
            f"price={snap['price']:.2f} "
            f"60d_high={snap['high_60']:.2f} "
            f"60d_low={snap['low_60']:.2f} "
            f"drawdown={snap['drawdown']*100:.2f}% "
            f"from_low=+{snap['from_low']*100:.2f}% "
            f"stage={stage}"
        )

    if not alerts:
        if changed:
            save_state(state)
        print("[提醒] 没有进入新的回撤档位，不发邮件")
        return 0

    usdcny = fetch_usdcny()
    lines = [
        "指数进入新的回撤档位。以下是“检查/考虑分批买入”提醒，不是自动交易指令。",
        "",
        "资金前提：2万元中大部分仍是生活费池；当前默认仅拿2000元作为新增指数投资预算。",
        "如果近期生活费、学费或其他支出增加，应优先降低投资额度。",
        "",
    ]

    subject_parts: list[str] = []

    for item in alerts:
        rule: Rule = item["rule"]
        snap = item["snap"]
        stage = item["stage"]
        cumulative = item["cumulative_cny"]

        subject_parts.append(
            f"{rule.label}回撤{snap['drawdown']*100:.1f}%"
        )

        lines.extend(
            [
                f"【{rule.label}】",
                f"观察代理：{rule.ticker}",
                f"最新价格：{snap['price']:.2f}",
                f"近60日高点：{snap['high_60']:.2f}",
                f"近60日低点：{snap['low_60']:.2f}",
                f"距60日高点：-{snap['drawdown']*100:.2f}%",
                f"高于60日低点：+{snap['from_low']*100:.2f}%",
                f"当前档位：第 {stage} 档",
                f"对应场外基金：{rule.fund_code} {rule.fund_name}",
                f"该指数预算：¥{rule.budget_cny:.0f}",
                f"当前档位的累计投入上限：约 ¥{cumulative}",
                "本次实际可买金额 = 累计投入上限 - 你已经投入该指数的金额。",
                "",
            ]
        )

    lines.extend(
        [
            f"USD/CNY 参考：{usdcny}",
            "",
            "执行前检查：",
            "1. 先确认未来数月生活费仍然充足。",
            "2. 场外 QDII 的申购状态、单日限额以支付宝/基金公司当天页面为准。",
            "3. 如果只能买场内 ETF，先检查溢价；高溢价不追。",
            "4. 回撤规则只是分批纪律，不代表已经触底。",
            "",
            f"行情数据时间：{alerts[0]['snap']['market_timestamp']}",
        ]
    )

    subject = "【指数买入观察】" + " / ".join(subject_parts)
    body = "\n".join(lines)

    if send_mail(subject, body):
        for item in alerts:
            rule: Rule = item["rule"]
            asset_state = state.setdefault(rule.ticker, {})
            asset_state["last_alerted_stage"] = item["stage"]
            asset_state["last_alert_at"] = now_local().isoformat(
                timespec="seconds"
            )
            asset_state["last_drawdown"] = round(
                item["snap"]["drawdown"],
                6,
            )
            changed = True

    if changed:
        save_state(state)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
