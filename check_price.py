#!/usr/bin/env python3
"""
HU7909 航班价格监控脚本。

功能：
1. 调用 AI4MSE/FlyClaw 查询指定日期、航线和航班号的价格。
2. 自动重试，并完整输出 FlyClaw stdout / stderr。
3. 兼容共享航班号、segments 和 codeshare_variants。
4. 价格变化时更新 price_history.json。
5. 价格下降时通过 SMTP 发送邮件。
"""

from __future__ import annotations

import json
import os
import re
import shlex
import smtplib
import ssl
import subprocess
import sys
import time
from datetime import datetime
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


# ============================================================
# 基础配置
# ============================================================

BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "price_history.json"

FLIGHT_NUMBER = os.getenv("FLIGHT_NUMBER", "HU7909").strip()
FROM_CITY = os.getenv("FROM_CITY", "YIH").strip()
TO_CITY = os.getenv("TO_CITY", "HAK").strip()
TARGET_DATE = os.getenv("TARGET_DATE", "2026-08-29").strip()

FLYCLAW_DIR = Path(
    os.getenv("FLYCLAW_DIR", "/tmp/FlyClaw")
).expanduser()

PYTHON_EXE = os.getenv("PYTHON_EXE", sys.executable).strip()

QUERY_TIMEOUT = int(os.getenv("QUERY_TIMEOUT", "60"))
RETURN_TIME = int(os.getenv("RETURN_TIME", "45"))
PROCESS_TIMEOUT = int(os.getenv("PROCESS_TIMEOUT", "135"))

# 总查询次数。默认首次查询失败后再重试一次。
QUERY_ATTEMPTS = max(1, int(os.getenv("QUERY_ATTEMPTS", "2")))
RETRY_DELAY_SECONDS = max(
    0,
    int(os.getenv("RETRY_DELAY_SECONDS", "15")),
)

# false：价格没有变化时不修改历史文件，避免每两小时产生一次 Git 提交。
# true：每一次成功查询都写入历史。
RECORD_UNCHANGED = (
    os.getenv("RECORD_UNCHANGED", "false").strip().lower()
    in {"1", "true", "yes", "on"}
)

TIMEZONE_NAME = os.getenv("TIMEZONE", "Asia/Shanghai").strip()

TO_EMAIL = os.getenv("TO_EMAIL", "3464580577@qq.com").strip()
SMTP_SERVER = os.getenv("SMTP_SERVER", "smtp.qq.com").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv(
    "SMTP_USER",
    "3464580577@qq.com",
).strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "").strip()


# ============================================================
# 通用工具
# ============================================================

def now_local() -> datetime:
    """获取带时区的当前时间。"""
    try:
        return datetime.now(ZoneInfo(TIMEZONE_NAME))
    except Exception:
        return datetime.now()


def normalize_flight_number(value: Any) -> str:
    """
    规范化航班号。

    示例：
    HU7909 -> HU7909
    HU 7909 -> HU7909
    HU07909 -> HU7909
    """
    if value is None:
        return ""

    text = re.sub(
        r"[\s_-]+",
        "",
        str(value).upper().strip(),
    )

    if not text:
        return ""

    # 找到末尾连续数字部分，去掉数字部分的前导零。
    index = len(text)

    while index > 0 and text[index - 1].isdigit():
        index -= 1

    prefix = text[:index]
    number = text[index:]

    if not prefix or not number:
        return text

    return prefix + (number.lstrip("0") or "0")


def parse_price(value: Any) -> float | None:
    """将价格转换为 float，兼容 ¥1,790.75 等字符串。"""
    if value is None:
        return None

    if isinstance(value, bool):
        return None

    if isinstance(value, (int, float)):
        price = float(value)
        return price if price > 0 else None

    text = str(value).strip().replace(",", "")
    match = re.search(r"-?\d+(?:\.\d+)?", text)

    if not match:
        return None

    try:
        price = float(match.group())
        return price if price > 0 else None
    except ValueError:
        return None


def format_price(price: float) -> str:
    """格式化价格，整数不显示小数。"""
    if float(price).is_integer():
        return f"{price:.0f}"

    return f"{price:.2f}"


def print_json_preview(data: Any, limit: int = 8000) -> None:
    """在日志中输出 JSON 预览。"""
    try:
        text = json.dumps(
            data,
            ensure_ascii=False,
            indent=2,
            default=str,
        )
    except Exception:
        text = repr(data)

    if len(text) > limit:
        text = text[:limit] + "\n... <输出已截断>"

    print(text)


# ============================================================
# 历史记录
# ============================================================

def new_history() -> dict[str, Any]:
    """创建新的历史记录结构。"""
    return {
        "flight": FLIGHT_NUMBER,
        "route": f"{FROM_CITY}→{TO_CITY}",
        "from": FROM_CITY,
        "to": TO_CITY,
        "target_date": TARGET_DATE,
        "currency": "CNY",
        "records": [],
    }


def load_history() -> dict[str, Any]:
    """加载历史记录，并检查是否属于当前监控任务。"""
    if not DATA_FILE.exists():
        return new_history()

    try:
        with DATA_FILE.open("r", encoding="utf-8") as file:
            history = json.load(file)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[历史] price_history.json 读取失败: {exc}")
        print("[历史] 将使用新的历史记录")
        return new_history()

    if not isinstance(history, dict):
        print("[历史] 历史文件格式不正确，将重新创建")
        return new_history()

    history_flight = normalize_flight_number(
        history.get("flight")
    )
    current_flight = normalize_flight_number(
        FLIGHT_NUMBER
    )

    history_date = str(
        history.get("target_date", "")
    ).strip()

    # 防止修改环境变量后，用旧航班价格进行比较。
    if (
        history_flight
        and history_flight != current_flight
    ):
        print(
            "[历史] 历史文件中的航班号与当前配置不同，"
            "将重新建立历史记录"
        )
        return new_history()

    if history_date and history_date != TARGET_DATE:
        print(
            "[历史] 历史文件中的目标日期与当前配置不同，"
            "将重新建立历史记录"
        )
        return new_history()

    records = history.get("records")

    if not isinstance(records, list):
        history["records"] = []

    history["flight"] = FLIGHT_NUMBER
    history["route"] = f"{FROM_CITY}→{TO_CITY}"
    history["from"] = FROM_CITY
    history["to"] = TO_CITY
    history["target_date"] = TARGET_DATE
    history["currency"] = "CNY"

    return history


def save_history(history: dict[str, Any]) -> None:
    """原子写入历史文件，避免中途退出造成 JSON 损坏。"""
    temp_file = DATA_FILE.with_suffix(".json.tmp")

    with temp_file.open("w", encoding="utf-8") as file:
        json.dump(
            history,
            file,
            ensure_ascii=False,
            indent=2,
        )
        file.write("\n")

    temp_file.replace(DATA_FILE)


def get_previous_price(
    history: dict[str, Any],
) -> float | None:
    """读取最近一次有效价格。"""
    records = history.get("records", [])

    if not isinstance(records, list):
        return None

    for record in reversed(records):
        if not isinstance(record, dict):
            continue

        price = parse_price(record.get("price"))

        if price is not None:
            return price

    return None


# ============================================================
# FlyClaw 查询
# ============================================================

def extract_json_from_output(text: str) -> Any | None:
    """
    从 stdout 中解析 JSON。

    正常情况下 FlyClaw stdout 只有 JSON。
    此处额外兼容 stdout 前面出现少量日志的情况。
    """
    text = text.strip()

    if not text:
        return None

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()

    for index, char in enumerate(text):
        if char not in "[{":
            continue

        try:
            value, _ = decoder.raw_decode(text[index:])
            return value
        except json.JSONDecodeError:
            continue

    return None


def unwrap_flight_list(data: Any) -> list[dict[str, Any]]:
    """兼容 FlyClaw 顶层列表以及其他常见包装结构。"""
    if isinstance(data, list):
        return [
            item
            for item in data
            if isinstance(item, dict)
        ]

    if not isinstance(data, dict):
        return []

    for key in (
        "flights",
        "results",
        "items",
        "records",
    ):
        value = data.get(key)

        if isinstance(value, list):
            return [
                item
                for item in value
                if isinstance(item, dict)
            ]

    nested_data = data.get("data")

    if isinstance(nested_data, list):
        return [
            item
            for item in nested_data
            if isinstance(item, dict)
        ]

    if isinstance(nested_data, dict):
        for key in (
            "flights",
            "results",
            "items",
            "itemList",
            "records",
        ):
            value = nested_data.get(key)

            if isinstance(value, list):
                return [
                    item
                    for item in value
                    if isinstance(item, dict)
                ]

    return []


def run_flyclaw(
    arguments: list[str],
    label: str,
) -> list[dict[str, Any]] | None:
    """执行一次 FlyClaw 命令。"""
    flyclaw_script = FLYCLAW_DIR / "flyclaw.py"

    if not FLYCLAW_DIR.exists():
        print(
            f"[配置错误] FlyClaw 目录不存在: "
            f"{FLYCLAW_DIR}"
        )
        return None

    if not flyclaw_script.exists():
        print(
            f"[配置错误] 找不到 FlyClaw 脚本: "
            f"{flyclaw_script}"
        )
        return None

    command = [
        PYTHON_EXE,
        str(flyclaw_script),
        *arguments,
    ]

    print(f"[FlyClaw] 查询模式: {label}")
    print(f"[FlyClaw] 命令: {shlex.join(command)}")

    try:
        result = subprocess.run(
            command,
            cwd=str(FLYCLAW_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=PROCESS_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        print(
            f"[FlyClaw] 执行超时，超过 "
            f"{PROCESS_TIMEOUT} 秒"
        )

        if exc.stdout:
            print("[FlyClaw stdout]")
            print(str(exc.stdout)[-8000:])

        if exc.stderr:
            print("[FlyClaw stderr]")
            print(str(exc.stderr)[-8000:])

        return None
    except OSError as exc:
        print(f"[FlyClaw] 无法启动进程: {exc}")
        return None

    stdout = result.stdout.strip()
    stderr = result.stderr.strip()

    print(f"[FlyClaw] 退出码: {result.returncode}")

    # FlyClaw 的数据源降级信息通常写入 stderr，
    # 即使退出码是 0，也必须打印。
    if stderr:
        print("[FlyClaw stderr]")
        print(stderr[-8000:])
    else:
        print("[FlyClaw stderr] <empty>")

    if stdout:
        print("[FlyClaw stdout]")
        print(stdout[:8000])

        if len(stdout) > 8000:
            print("... <stdout 已截断>")
    else:
        print("[FlyClaw stdout] <empty>")

    if result.returncode != 0:
        print("[FlyClaw] 命令执行失败")
        return None

    data = extract_json_from_output(stdout)

    if data is None:
        print("[FlyClaw] 无法从 stdout 解析 JSON")
        return None

    flights = unwrap_flight_list(data)

    if not flights:
        print("[FlyClaw] 返回了空航班列表")
        return []

    print(f"[FlyClaw] 共返回 {len(flights)} 条航班记录")
    return flights


def collect_flight_numbers(
    item: dict[str, Any],
) -> set[str]:
    """收集主航班号、共享航班号和分段航班号。"""
    numbers: set[str] = set()

    direct_keys = (
        "flight_number",
        "flight",
        "flight_no",
        "flightNo",
        "flightNumber",
    )

    for key in direct_keys:
        value = item.get(key)

        if value:
            normalized = normalize_flight_number(value)

            if normalized:
                numbers.add(normalized)

    codeshare_variants = item.get(
        "codeshare_variants",
        [],
    )

    if isinstance(codeshare_variants, list):
        for value in codeshare_variants:
            normalized = normalize_flight_number(value)

            if normalized:
                numbers.add(normalized)

    segments = item.get("segments", [])

    if isinstance(segments, list):
        for segment in segments:
            if not isinstance(segment, dict):
                continue

            for key in direct_keys:
                value = segment.get(key)

                if value:
                    normalized = normalize_flight_number(
                        value
                    )

                    if normalized:
                        numbers.add(normalized)

    return numbers


def extract_price_from_item(
    item: dict[str, Any],
) -> float | None:
    """从航班记录中提取价格。"""
    for key in (
        "price",
        "lowest_price",
        "lowestPrice",
        "ticket_price",
        "ticketPrice",
        "amount",
    ):
        price = parse_price(item.get(key))

        if price is not None:
            return price

    fare = item.get("fare")

    if isinstance(fare, dict):
        for key in (
            "price",
            "amount",
            "total",
        ):
            price = parse_price(fare.get(key))

            if price is not None:
                return price

    return None


def extract_target_price(
    flights: list[dict[str, Any]],
) -> tuple[float | None, str | None, dict[str, Any] | None]:
    """查找目标航班并返回最低价格。"""
    target = normalize_flight_number(FLIGHT_NUMBER)
    candidates: list[tuple[float, str, dict[str, Any]]] = []

    returned_flights: list[str] = []

    for item in flights:
        flight_numbers = collect_flight_numbers(item)

        if flight_numbers:
            returned_flights.extend(sorted(flight_numbers))

        if target not in flight_numbers:
            continue

        price = extract_price_from_item(item)

        if price is None:
            print(
                f"[匹配] 找到 {FLIGHT_NUMBER}，"
                "但该记录没有价格"
            )
            print_json_preview(item, limit=3000)
            continue

        source = str(
            item.get("source")
            or item.get("provider")
            or "unknown"
        )

        candidates.append((price, source, item))

    if not candidates:
        unique_flights = sorted(set(returned_flights))

        if unique_flights:
            preview = ", ".join(unique_flights[:30])

            if len(unique_flights) > 30:
                preview += ", ..."

            print(
                f"[匹配] 返回的航班号: {preview}"
            )
        else:
            print("[匹配] 返回数据中没有可识别的航班号")

        return None, None, None

    cheapest = min(
        candidates,
        key=lambda candidate: candidate[0],
    )

    return cheapest


def query_price() -> tuple[
    float | None,
    str | None,
    dict[str, Any] | None,
]:
    """查询目标航班价格，失败时自动重试。"""
    print(
        f"[查询] {FLIGHT_NUMBER} "
        f"{FROM_CITY}→{TO_CITY} "
        f"{TARGET_DATE}"
    )

    search_arguments = [
        "search",
        "--from",
        FROM_CITY,
        "--to",
        TO_CITY,
        "--date",
        TARGET_DATE,
        "--stops",
        "0",
        "--currency",
        "cny",
        "-o",
        "json",
        "--timeout",
        str(QUERY_TIMEOUT),
        "--return-time",
        str(RETURN_TIME),
    ]

    last_flights: list[dict[str, Any]] = []

    for attempt in range(1, QUERY_ATTEMPTS + 1):
        print(
            f"[查询] 航线搜索，第 "
            f"{attempt}/{QUERY_ATTEMPTS} 次"
        )

        flights = run_flyclaw(
            search_arguments,
            label="route-search",
        )

        if flights:
            last_flights = flights

            price, source, item = extract_target_price(
                flights
            )

            if price is not None:
                return price, source, item

        if attempt < QUERY_ATTEMPTS:
            print(
                f"[重试] {RETRY_DELAY_SECONDS} 秒后重试"
            )
            time.sleep(RETRY_DELAY_SECONDS)

    # 航线搜索没有匹配目标航班时，再用航班号模式兜底。
    print("[查询] 航线搜索未获得目标价格，尝试航班号查询")

    query_arguments = [
        "query",
        "--flight",
        FLIGHT_NUMBER,
        "--date",
        TARGET_DATE,
        "--currency",
        "cny",
        "-o",
        "json",
        "--timeout",
        str(QUERY_TIMEOUT),
        "--return-time",
        str(RETURN_TIME),
    ]

    fallback_flights = run_flyclaw(
        query_arguments,
        label="flight-number-query",
    )

    if fallback_flights:
        price, source, item = extract_target_price(
            fallback_flights
        )

        if price is not None:
            return price, source, item

    if last_flights:
        print("[调试] 最后一次航线查询返回内容:")
        print_json_preview(last_flights)

    return None, None, None


# ============================================================
# 邮件通知
# ============================================================

def build_email_content(
    previous_price: float,
    current_price: float,
    source: str,
) -> tuple[str, str]:
    """构造降价邮件。"""
    difference = previous_price - current_price
    checked_at = now_local().strftime(
        "%Y-%m-%d %H:%M:%S"
    )

    subject = (
        f"{FLIGHT_NUMBER} 降价提醒："
        f"¥{format_price(previous_price)}"
        f" → ¥{format_price(current_price)}"
    )

    body = f"""
航班价格下降提醒

航班号：{FLIGHT_NUMBER}
航线：{FROM_CITY} → {TO_CITY}
出行日期：{TARGET_DATE}

上次价格：¥{format_price(previous_price)}
当前价格：¥{format_price(current_price)}
降价金额：¥{format_price(difference)}

数据来源：{source}
检测时间：{checked_at}
""".strip()

    return subject, body


def send_email_notification(
    previous_price: float,
    current_price: float,
    source: str,
) -> bool:
    """通过 SMTP 发送降价邮件。"""
    if not SMTP_PASSWORD:
        print(
            "[SMTP] 未设置 SMTP_PASSWORD，"
            "无法发送降价邮件"
        )
        return False

    if not SMTP_USER or not TO_EMAIL:
        print("[SMTP] SMTP_USER 或 TO_EMAIL 未设置")
        return False

    subject, body = build_email_content(
        previous_price,
        current_price,
        source,
    )

    message = MIMEText(body, "plain", "utf-8")
    message["Subject"] = subject
    message["From"] = SMTP_USER
    message["To"] = TO_EMAIL

    context = ssl.create_default_context()

    try:
        if SMTP_PORT == 465:
            with smtplib.SMTP_SSL(
                SMTP_SERVER,
                SMTP_PORT,
                timeout=30,
                context=context,
            ) as server:
                server.login(
                    SMTP_USER,
                    SMTP_PASSWORD,
                )
                server.sendmail(
                    SMTP_USER,
                    [TO_EMAIL],
                    message.as_string(),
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
                server.login(
                    SMTP_USER,
                    SMTP_PASSWORD,
                )
                server.sendmail(
                    SMTP_USER,
                    [TO_EMAIL],
                    message.as_string(),
                )

        print(f"[SMTP] 邮件发送成功: {subject}")
        return True

    except Exception as exc:
        print(f"[SMTP] 邮件发送失败: {exc}")
        return False


# ============================================================
# 主流程
# ============================================================

def main() -> int:
    current_time = now_local()

    print("=" * 60)
    print(
        f"[开始] "
        f"{current_time.strftime('%Y-%m-%d %H:%M:%S %Z')}"
    )
    print(f"[配置] 航班号: {FLIGHT_NUMBER}")
    print(f"[配置] 航线: {FROM_CITY} → {TO_CITY}")
    print(f"[配置] 日期: {TARGET_DATE}")
    print(f"[配置] FlyClaw: {FLYCLAW_DIR}")
    print("=" * 60)

    history = load_history()
    previous_price = get_previous_price(history)

    if previous_price is None:
        print("[历史] 当前没有有效历史价格")
    else:
        print(
            f"[历史] 上次价格: "
            f"¥{format_price(previous_price)}"
        )

    current_price, source, raw_item = query_price()

    if current_price is None:
        print(
            f"[结果] 未找到 {FLIGHT_NUMBER} "
            "的有效价格"
        )
        print(
            "[结果] 本次执行失败，"
            "不会修改 price_history.json"
        )
        return 1

    source = source or "unknown"

    print(
        f"[结果] {FLIGHT_NUMBER}: "
        f"¥{format_price(current_price)} "
        f"(来源: {source})"
    )

    if raw_item:
        currency = raw_item.get("currency", "CNY")
        print(f"[结果] 货币: {currency}")

    price_changed = (
        previous_price is None
        or abs(previous_price - current_price) >= 0.01
    )

    price_dropped = (
        previous_price is not None
        and current_price < previous_price - 0.01
    )

    notification_sent: bool | None = None

    if previous_price is None:
        print("[通知] 首次记录价格，不发送邮件")

    elif price_dropped:
        difference = previous_price - current_price

        print(
            f"[通知] 价格下降 "
            f"¥{format_price(difference)}，"
            "开始发送邮件"
        )

        notification_sent = send_email_notification(
            previous_price,
            current_price,
            source,
        )

        if not notification_sent:
            print(
                "[警告] 邮件发送失败，"
                "但仍会保存本次价格变化"
            )

    elif current_price > previous_price + 0.01:
        difference = current_price - previous_price

        print(
            f"[通知] 价格上涨 "
            f"¥{format_price(difference)}，"
            "不发送邮件"
        )

    else:
        print("[通知] 价格没有变化，不发送邮件")

    should_record = price_changed or RECORD_UNCHANGED

    if not should_record:
        print(
            "[历史] 价格未变化，"
            "不修改 price_history.json"
        )
        print("[完成] 本次检查成功")
        return 0

    records = history.setdefault("records", [])

    checked_at = now_local()

    record: dict[str, Any] = {
        "checked_at": checked_at.isoformat(
            timespec="seconds"
        ),
        "date": checked_at.strftime("%Y-%m-%d"),
        "time": checked_at.strftime("%H:%M:%S"),
        "price": current_price,
        "currency": "CNY",
        "source": source,
    }

    if previous_price is not None:
        record["previous_price"] = previous_price
        record["price_change"] = round(
            current_price - previous_price,
            2,
        )

    if notification_sent is not None:
        record["notification_sent"] = notification_sent

    records.append(record)

    history["flight"] = FLIGHT_NUMBER
    history["route"] = f"{FROM_CITY}→{TO_CITY}"
    history["from"] = FROM_CITY
    history["to"] = TO_CITY
    history["target_date"] = TARGET_DATE
    history["currency"] = "CNY"
    history["updated_at"] = checked_at.isoformat(
        timespec="seconds"
    )

    try:
        save_history(history)
    except OSError as exc:
        print(f"[错误] 保存价格历史失败: {exc}")
        return 1

    print("[历史] price_history.json 已更新")
    print("[完成] 本次检查成功")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n[中断] 用户终止运行")
        sys.exit(130)
    except Exception as exc:
        print(f"[未处理异常] {type(exc).__name__}: {exc}")
        raise
