from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    db_path: str = os.getenv("DAFUWENG_DB_PATH", "./data/dafuweng.sqlite3")
    admin_token: str = os.getenv("DAFUWENG_ADMIN_TOKEN", "change-me")
    host: str = os.getenv("DAFUWENG_HOST", "0.0.0.0")
    port: int = int(os.getenv("DAFUWENG_PORT", "8000"))
    tushare_token: str = os.getenv("TUSHARE_TOKEN", "")
    tushare_fetch_minutes: bool = os.getenv("TUSHARE_FETCH_MINUTES", "0") == "1"
    tushare_timeout_seconds: int = int(os.getenv("TUSHARE_TIMEOUT_SECONDS", "30"))
    # B1 模拟账户从这一天开始按策略规则交易（这天收盘后第一次选股，下一交易日开盘第一次买入）。
    b1_live_start: str = os.getenv("B1_LIVE_START", "2026-12-11")
    # B1_v1（对比版，只改缩量判断）的模拟账户起点。
    b1_v1_live_start: str = os.getenv("B1_V1_LIVE_START", "2026-12-11")
    # B1 系列模拟账户人工跳过的买入，逗号分隔的 "买入日:代码"，例如 "2026-12-14:600408"。
    b1_skip_buys: str = os.getenv("B1_SKIP_BUYS", "")


settings = Settings()
