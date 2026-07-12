#!/usr/bin/env python3
"""
HU7909 宜昌→海口 航班价格监控脚本
每天运行，查 2026-08-29 的价格，降价时发邮件通知

本地 Windows：通过 agently-cli 发邮件
GitHub Actions：通过 SMTP 发邮件
"""

import json
import os
import smtplib
import subprocess
import sys
from datetime import datetime
from email.mime.text import MIMEText
from pathlib import Path

# 修复 Windows GBK 编码问题
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# ============ 配置 ============
FLIGHT_NUMBER = os.getenv("FLIGHT_NUMBER", "HU7909")
FROM_CITY = os.getenv("FROM_CITY", "宜昌")
TO_CITY = os.getenv("TO_CITY", "海口")
TARGET_DATE = os.getenv("TARGET_DATE", "2026-08-29")
TO_EMAIL = os.getenv("TO_EMAIL", "3197046615@qq.com")
DATA_FILE = Path(__file__).parent / "price_history.json"

# 本地 Windows 专用路径（设置环境变量后使用本地 FlyClaw + agently-cli）
FLYCLAW_DIR = os.getenv("FLYCLAW_DIR")
PYTHON_EXE = os.getenv("PYTHON_EXE")
AGENTLY_CLI = os.getenv("AGENTLY_CLI")
AGENTLY_CLI_SCRIPT = os.getenv("AGENTLY_CLI_SCRIPT")

# CI 用 SMTP 配置
SMTP_SERVER = os.getenv("SMTP_SERVER", "smtp.qq.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD")
# ============ 配置结束 ============


def load_history():
    """加载历史价格记录"""
    if DATA_FILE.exists():
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {
        "flight": FLIGHT_NUMBER,
        "route": f"{FROM_CITY}→{TO_CITY}",
        "target_date": TARGET_DATE,
        "records": []
    }


def save_history(history):
    """保存价格记录"""
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)


def query_price():
    """用 FlyClaw 查询航班价格（本地或 CI 模式自动切换）"""
    print(f"[查询] {FLIGHT_NUMBER} {FROM_CITY}→{TO_CITY} {TARGET_DATE}...")

    common_args = [
        "search",
        "--from", FROM_CITY,
        "--to", TO_CITY,
        "--date", TARGET_DATE,
        "-o", "json",
        "--timeout", "60",
        "--return-time", "45",
    ]

    if FLYCLAW_DIR and PYTHON_EXE:
        # 本地 Windows 模式：直接调用本地 FlyClaw 脚本
        cmd = [PYTHON_EXE, "flyclaw.py"] + common_args
        result = subprocess.run(
            cmd,
            cwd=FLYCLAW_DIR,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120
        )
    else:
        # CI 模式：调用 pip 安装后的 flyclaw 命令
        cmd = ["flyclaw"] + common_args
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120
        )

    if result.returncode != 0:
        print(f"[错误] FlyClaw 退出码: {result.returncode}")
        print(f"[stderr] {result.stderr[:500]}")
        return None

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        print(f"[错误] JSON 解析失败: {e}")
        print(f"[输出前500字符] {result.stdout[:500]}")
        return None

    return data


def extract_price(data, flight_number):
    """从 FlyClaw 输出中提取目标航班最低价格"""
    if not data:
        return None, None
    
    candidates = []
    
    # FlyClaw 返回的数据结构中，结果可能在 data.flights 或 data.results 等位置
    flights = None
    
    # 尝试多种可能的 key
    for key in ["flights", "results", "data"]:
        if isinstance(data, dict):
            flights = data.get(key)
            if flights:
                break
    
    # 如果 data 本身就是列表
    if not flights and isinstance(data, list):
        flights = data
    
    if not flights:
        print(f"[警告] 未找到航班数据，输出: {json.dumps(data, ensure_ascii=False)[:500]}")
        return None, None
    
    for item in flights:
        if not isinstance(item, dict):
            continue
        
        flight_id = item.get("flight_number") or item.get("flight") or ""
        if flight_number in str(flight_id):
            price = item.get("price")
            if price is not None:
                try:
                    price_val = float(price)
                    source = item.get("source", "unknown")
                    candidates.append({"price": price_val, "source": source, "raw": item})
                except (ValueError, TypeError):
                    pass
    
    if not candidates:
        print(f"[信息] 找到 {len(flights)} 个航班但没匹配 {flight_number}")
        return None, None
    
    # 取最低价
    cheapest = min(candidates, key=lambda x: x["price"])
    return cheapest["price"], cheapest["source"]


def build_email_content(prev_price, new_price, source):
    """构造邮件主题和正文"""
    subject = f"HU7909 降价提醒！{prev_price}→{new_price}"
    body = f"""HU7909 宜昌→海口 价格变动通知

目标日期: {TARGET_DATE}
价格变化: ¥{prev_price} → ¥{new_price} (降了 ¥{prev_price - new_price:.0f})
数据来源: {source}
检测时间: {datetime.now().strftime('%Y-%m-%d %H:%M')}

别等了，可以考虑入手了！
""".strip()
    return subject, body


def send_email_via_agently(subject, body):
    """通过本地 agently-cli 发送邮件"""
    cmd_step1 = [
        AGENTLY_CLI, AGENTLY_CLI_SCRIPT, "message", "+send",
        "--to", TO_EMAIL,
        "--subject", subject,
        "--body", body,
    ]

    result1 = subprocess.run(cmd_step1, capture_output=True, text=True, timeout=30, encoding="utf-8", errors="replace")

    # 解析响应获取 confirmation_token
    ctk = None
    try:
        resp = json.loads(result1.stdout)
        if resp.get("data", {}).get("confirmation_required"):
            ctk = resp["data"].get("confirmation_token")
    except (json.JSONDecodeError, TypeError):
        pass

    if ctk:
        cmd_step2 = cmd_step1 + ["--confirmation-token", ctk]
        result2 = subprocess.run(cmd_step2, capture_output=True, text=True, timeout=30, encoding="utf-8", errors="replace")
        if result2.returncode == 0:
            print(f"[发送] 降价邮件已发送: {subject}")
            return True
        else:
            print(f"[发送] 带token发送失败 (code={result2.returncode}): {result2.stderr[:300]}")
            return False
    elif result1.returncode == 0:
        print(f"[发送] 邮件已发送 (无需确认): {subject}")
        return True
    else:
        print(f"[发送] 失败 (code={result1.returncode}): {result1.stderr[:300]}")
        return False


def send_email_via_smtp(subject, body):
    """通过 SMTP 发送邮件（CI 环境使用）"""
    if not all([SMTP_SERVER, SMTP_USER, SMTP_PASSWORD, TO_EMAIL]):
        print("[SMTP] 缺少必要的 SMTP 配置，跳过发送")
        return False

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = SMTP_USER
    msg["To"] = TO_EMAIL

    try:
        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=30) as server:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.sendmail(SMTP_USER, [TO_EMAIL], msg.as_string())
        print(f"[SMTP] 邮件已发送: {subject}")
        return True
    except Exception as e:
        print(f"[SMTP] 发送失败: {e}")
        return False


def send_email_notification(prev_price, new_price, source):
    """发送降价邮件（本地用 agently-cli，CI 用 SMTP）"""
    subject, body = build_email_content(prev_price, new_price, source)

    if AGENTLY_CLI and AGENTLY_CLI_SCRIPT and os.path.exists(AGENTLY_CLI):
        return send_email_via_agently(subject, body)
    else:
        return send_email_via_smtp(subject, body)


def main():
    print(f"{'='*50}")
    print(f"[开始] {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    
    # 1. 加载历史
    history = load_history()
    records = history.get("records", [])
    prev_price = records[-1]["price"] if records else None
    
    if prev_price:
        print(f"[历史] 上次价格: ¥{prev_price}")
    else:
        print(f"[历史] 首次查询，无历史记录")
    
    # 2. 查询当前价格
    data = query_price()
    if data is None:
        print("[结果] 查询失败，跳过本次")
        return 1
    
    current_price, source = extract_price(data, FLIGHT_NUMBER)
    
    if current_price is None:
        print(f"[结果] 未找到 {FLIGHT_NUMBER} 的价格")
        return 1
    
    print(f"[结果] {FLIGHT_NUMBER}: ¥{current_price} (来源: {source})")
    
    # 3. 记录本次结果
    new_record = {
        "date": datetime.now().strftime("%Y-%m-%d"),
        "time": datetime.now().strftime("%H:%M:%S"),
        "price": current_price,
        "source": source,
    }
    records.append(new_record)
    history["records"] = records
    history["updated_at"] = datetime.now().isoformat()
    
    # 4. 判断是否降价
    if prev_price is None:
        print("[通知] 首次记录价格，不发送通知")
        save_history(history)
        return 0
    
    price_diff = prev_price - current_price
    
    if price_diff <= 0:
        print(f"[通知] 价格未降低（{prev_price}→{current_price}，差值 {price_diff}），不发送")
    else:
        print(f"[通知] 🎉 降价 ¥{price_diff:.0f}！发送通知...")
        success = send_email_notification(prev_price, current_price, source)
        if not success:
            print("[警告] 邮件发送失败，但价格已记录")
    
    # 5. 保存
    save_history(history)
    print(f"[完成] 价格已记录")
    return 0


if __name__ == "__main__":
    sys.exit(main())
