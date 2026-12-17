"""一次性数据修复/回补脚本归档目录。

这里的脚本不在 EOD 管道与调度器链路里，仅供需要时手动执行：
    cd backend && python -m jobs.oneoff.<脚本名> --help
仍被常驻代码引用的回补模块（如 jobs.backfill_turnover、jobs.backfill_tracking）
保留在 jobs/ 原位，不在此列。
"""