"""每日消息（news）与市场小作文早报（rumors）API。

传闻与事实严格隔离：rumors 只读 rumor_digest 产出的早报文件，不碰 news 事实层。
"""
from __future__ import annotations

import json
import os
import re

from fastapi import APIRouter, HTTPException, Response

from data_paths import safe_slug
from api._common import SNAP, _meta

router = APIRouter(prefix="/api", tags=["news"])


# ---------------------------------------------------------------- 每日消息
@router.get("/news/index")
def news_index(limit: int = 30):
    """可用日期清单 + 每日条数与摘要，供消息页切换日期。"""
    import news
    return {"code": 0, "data": news.index(limit), "meta": _meta()}


@router.get("/news")
def news_daily(date: str | None = None):
    """某日的重要资讯与影响分析简报；不传 date 返回最新一期。"""
    import news
    d = news.load(date)
    if not d:
        raise HTTPException(404, f"暂无 {date or '任何日期'} 的资讯简报（每日自动化任务尚未产出）")
    return {"code": 0, "data": d, "meta": _meta()}


# ---------------------------------------------------------------- 市场小作文早报
# 传闻与事实严格隔离：这里只读 rumor_digest 产出的早报，不碰 news 事实层。
RUMOR_DIR = os.path.join(SNAP, "rumors")


@router.get("/rumors/index")
def rumors_index(limit: int = 30):
    """可用早报日期清单（倒序），供小作文页签切换日期。"""
    try:
        names = os.listdir(RUMOR_DIR)
    except OSError:
        names = []
    dates = []
    for n in names:
        m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.json", n)
        if not m:
            continue
        day = m.group(1)
        # md 不存在时早报仍可读（json 自带全文所需字段），不因此隐藏该日期
        dates.append(day)
    dates.sort(reverse=True)
    return {"code": 0,
            "data": {"dates": dates[:max(1, min(int(limit), 365))],
                     "latest": dates[0] if dates else None},
            "meta": _meta()}


def _rumor_paths(date: str | None) -> tuple[str, str, str]:
    day = safe_slug(date, "日期") if date else (rumors_index(limit=1)["data"]["latest"] or "")
    if not day:
        raise HTTPException(404, "暂无小作文早报（每日 8:30 整理任务尚未产出）")
    day = safe_slug(day, "日期")
    return day, os.path.join(RUMOR_DIR, day + ".json"), os.path.join(RUMOR_DIR, day + ".md")


@router.get("/rumors/digest")
def rumors_digest(date: str | None = None):
    """某日小作文早报：结构化字段 + markdown 原文；不传 date 读最新一期。"""
    day, jp, mp = _rumor_paths(date)
    if not os.path.exists(jp):
        raise HTTPException(404, f"暂无 {day} 的小作文早报")
    try:
        with open(jp, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError) as e:
        raise HTTPException(500, f"{day} 早报读取失败：{type(e).__name__}")
    try:
        with open(mp, encoding="utf-8") as f:
            markdown = f.read()
    except OSError:
        markdown = ""
    d["markdown"] = markdown
    return {"code": 0, "data": d, "meta": _meta()}


@router.get("/rumors/raw")
def rumors_raw(date: str | None = None):
    """早报 markdown 原文，供浏览器直接打开与复制转发。"""
    day, jp, mp = _rumor_paths(date)
    if not os.path.exists(mp):
        raise HTTPException(404, f"暂无 {day} 的早报原文")
    try:
        with open(mp, encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        raise HTTPException(500, f"{day} 早报原文读取失败：{type(e).__name__}")
    return Response(content=text, media_type="text/markdown; charset=utf-8")
