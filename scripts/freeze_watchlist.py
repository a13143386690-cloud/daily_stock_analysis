# -*- coding: utf-8 -*-
"""自动选股冻结（AUTO-WATCHLIST v1.0）—— Muse「盘面风声」专用。

在 GitHub Actions 工作流中位于个股深报（main.py）之前执行，顺序为：
全市场筛选 → 冻结本轮自选名单 → main.py 按冻结名单逐只生成深报。
空间「自选」页的自动选股与 DSA 深报必须使用同一份名单快照，即本脚本
写出的 reports/auto_watchlist_YYYYMMDD.md（随报告回存步骤一并提交）。

选股规则（固定版本 AUTO-WATCHLIST v1.0）：
- 引擎与策略：src.services.screening.pipeline 的 momentum_quality v1.1，
  固定规则排名（use_llm=False，不做 LLM 二次排序），与 scripts/run_screening.py 同一调用。
- 硬过滤（引擎内置，事实口径）：非 ST、成交额 ≥2 亿元、总市值 ≥80 亿元、
  PE(TTM) 在 0–60、PB ≤8、当日涨跌幅在 −3.5%～+7.5%、股价 4–220 元等。
- 排序依据：引擎最终分（final_score＝规则因子分＋本地后置评分调整）降序。
- 取舍：只取前 MAX_PICKS（4）只，不足照实；不做人工干预、不做行业分散修正
  （因子偏向大市值/高流动性/低估值，银行等权重行业可能扎堆，属规则结果，照实呈现）。
- 每只记录：入选理由（引擎 ranking_reason，缺失时由规则因子拼）、主要风险
  （risk_summary/risk_flags/risk_level/后置评分风险标记）、数据日期
  （trading_calendar.get_effective_trading_date('cn')，即数据所属的最近已收盘交易日）。

状态口径：
- ok：筛选成功且有入选 → 写 config/watchlist.json 冻结名单 + 快照文件，
  main.py 随后按冻结名单分析。
- no_candidates：筛选成功、无股票通过 → 写快照文件（空间显示「今日无入选」），
  不改 watchlist.json，并通过 $GITHUB_ENV 置 DSA_SKIP_ANALYSIS=1 跳过深报。
- data_insufficient / error：筛选没跑成 → 写快照文件（空间保留上一批并显示实际日期），
  不改 watchlist.json，同样置 DSA_SKIP_ANALYSIS=1 跳过深报。
- 非交易日（未启用 --force-run）：什么都不写、直接退出（与 main.py 的交易日检查同源，
  用 src.core.trading_calendar.is_market_open 判定）；main.py 自行按其检查退出。
本脚本任何情况下都以 0 退出：失败是数据（写进快照状态），不是工作流失败，
以保证回存步骤能把快照文件提交回仓库。
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

STRATEGY = "momentum_quality"
RULE_VERSION = "AUTO-WATCHLIST v1.0"
MAX_PICKS = 4

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))


def _bj_now() -> datetime:
    return datetime.now(ZoneInfo("Asia/Shanghai"))


def _risk_text(pick: dict) -> str:
    """主要风险：只写引擎给出的事实字段，全部为空时如实标注。"""
    parts: list[str] = []
    if pick.get("risk_summary"):
        parts.append(str(pick["risk_summary"]))
    flags = pick.get("risk_flags") or []
    if flags:
        parts.append("风险标记：" + "、".join(str(f) for f in flags))
    post = (pick.get("post_analysis_results") or {}).get("scorecard") or {}
    post_flags = post.get("risk_flags") or []
    if post_flags:
        parts.append("后置评分风险：" + "、".join(str(f) for f in post_flags))
    if pick.get("risk_level"):
        parts.append(f"引擎风险等级：{pick['risk_level']}")
    if not parts:
        return "引擎未标记显著风险"
    return "；".join(parts)


def _set_skip_flag() -> None:
    env_file = os.environ.get("GITHUB_ENV")
    if env_file:
        try:
            with open(env_file, "a", encoding="utf-8") as fh:
                fh.write("DSA_SKIP_ANALYSIS=1\n")
            print("DSA_SKIP_ANALYSIS=1 written to GITHUB_ENV")
        except Exception as e:  # noqa: BLE001
            print(f"warning: failed to write GITHUB_ENV: {e}")
    else:
        print("DSA_SKIP_ANALYSIS=1 (no GITHUB_ENV, local run only)")


def _render_snapshot(snap: dict) -> str:
    lines: list[str] = []
    lines.append(f"# 自动选股名单 · {RULE_VERSION}")
    lines.append("")
    lines.append(f"- 状态: {snap['status']}")
    lines.append(f"- 交易日期: {snap['tradeDate']}")
    lines.append(f"- 数据日期: {snap['dataDate']}")
    lines.append(f"- 策略: {snap['strategy']}")
    lines.append(f"- 策略版本: {snap['strategyVersion']}")
    lines.append(f"- 规则版本: {RULE_VERSION}")
    lines.append(f"- 运行编号: run #{snap['runNumber']} (run_id {snap['runId']})")
    lines.append(f"- 生成时间(UTC): {snap['generatedAtUtc']}")
    if snap.get("snapshotCount") is not None:
        lines.append(f"- 全市场快照数: {snap['snapshotCount']}")
        lines.append(f"- 硬过滤后剩余: {snap['afterFilterCount']}")
        lines.append(f"- 快照来源: {snap['snapshotSource']}")
    if snap.get("error"):
        lines.append(f"- 异常: {snap['error']}")
    lines.append("")
    if snap["status"] == "ok":
        lines.append(f"## 入选（按最终分排序，共 {len(snap['candidates'])} 只，上限 {MAX_PICKS}）")
        for c in snap["candidates"]:
            lines.append("")
            lines.append(f"### #{c['rank']} {c['name']} ({c['code']})")
            lines.append(f"- 最终分: {c['finalScore']}（规则分 {c['screenScore']}）")
            lines.append(f"- 现价: {c['price']}  涨跌幅: {c['changePct']}%  成交额: {c['amount']}")
            lines.append(f"- 入选理由: {c['reason']}")
            lines.append(f"- 主要风险: {c['risks']}")
            lines.append(f"- 数据日期: {c['dataDate']}")
    elif snap["status"] == "no_candidates":
        lines.append("本轮筛选成功但无股票通过全部条件，今日无入选。")
    lines.append("")
    lines.append("```json")
    lines.append(json.dumps(snap, ensure_ascii=False, default=str))
    lines.append("```")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="自动选股冻结（AUTO-WATCHLIST v1.0）")
    parser.add_argument("--force-run", action="store_true", help="跳过交易日检查")
    parser.add_argument("--mode", default="full", help="工作流运行模式（market-only 时跳过）")
    args = parser.parse_args()

    if args.mode == "market-only":
        print("freeze skipped: market-only mode")
        return 0

    today = _bj_now().date()

    # 交易日闸门：与 main.py 同源（src.core.trading_calendar），未强制运行时非交易日直接退出。
    if not args.force_run:
        try:
            from src.core.trading_calendar import is_market_open

            if not is_market_open("cn", today):
                print(f"freeze skipped: {today.isoformat()} 非 A 股交易日（未启用 --force-run）")
                return 0
        except Exception as e:  # noqa: BLE001
            print(f"warning: trading-day check unavailable, proceeding (fail-open): {e}")

    # 数据日期：最近一个已收盘的交易日（收盘后运行即当日；周末强制运行则为上周五）。
    data_date = today
    try:
        from src.core.trading_calendar import get_effective_trading_date

        data_date = get_effective_trading_date("cn")
    except Exception as e:  # noqa: BLE001
        print(f"warning: effective trading date unavailable, using today: {e}")

    reports = ROOT / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    day = today.strftime("%Y%m%d")
    screening_out = reports / f"screening_{day}.md"
    snapshot_out = reports / f"auto_watchlist_{day}.md"

    # 全市场筛选：与 scripts/run_screening.py 完全相同的引擎调用。
    status = "ok"
    result_dict: dict | None = None
    error_text = ""
    try:
        from src.services.screening.pipeline import screen

        result = screen(STRATEGY, market="cn", use_llm=False, explain_filters=True)
        result_dict = dataclasses.asdict(result)
        picks_all = result_dict.get("picks") or []
        if (result_dict.get("snapshot_count") or 0) == 0:
            status = "data_insufficient"
        elif not picks_all:
            status = "no_candidates"
    except Exception:
        status = "error"
        error_text = traceback.format_exc(limit=5)

    # 筛选明细文件：复用 run_screening 的渲染，保证「今日候选」导入路径不变。
    try:
        from run_screening import _render, _reason_from_rules

        screening_out.write_text(
            _render(result_dict, status, error_text[-800:] if error_text else ""),
            encoding="utf-8",
        )
    except Exception:
        try:
            screening_out.write_text(
                f"# 全市场选股 · 趋势质量（{STRATEGY}）\n\n- 状态: error\n- 异常: 渲染失败\n",
                encoding="utf-8",
            )
        except Exception:
            pass

    # 组装快照。
    candidates: list[dict] = []
    if status == "ok" and result_dict:
        from run_screening import _reason_from_rules

        for p in (result_dict.get("picks") or [])[:MAX_PICKS]:
            candidates.append(
                {
                    "rank": p.get("rank"),
                    "code": p.get("code"),
                    "name": p.get("name"),
                    "finalScore": p.get("final_score"),
                    "screenScore": p.get("screen_score"),
                    "price": p.get("price"),
                    "changePct": p.get("change_pct"),
                    "amount": p.get("amount"),
                    "peRatio": p.get("pe_ratio"),
                    "pbRatio": p.get("pb_ratio"),
                    "totalMv": p.get("total_mv"),
                    "reason": p.get("ranking_reason") or _reason_from_rules(p),
                    "risks": _risk_text(p),
                    "riskFlags": p.get("risk_flags") or [],
                    "dataGaps": p.get("daily_quality_flags") or "",
                    "factors": p.get("factor_scores") or {},
                    "dataDate": data_date.isoformat(),
                }
            )

    snap = {
        "ruleVersion": RULE_VERSION,
        "strategy": STRATEGY,
        "strategyVersion": (result_dict or {}).get("strategy_version", "1.1"),
        "status": status,
        "tradeDate": today.isoformat(),
        "dataDate": data_date.isoformat(),
        "runNumber": os.environ.get("GITHUB_RUN_NUMBER", ""),
        "runId": os.environ.get("GITHUB_RUN_ID", ""),
        "generatedAtUtc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "snapshotCount": (result_dict or {}).get("snapshot_count"),
        "afterFilterCount": (result_dict or {}).get("after_filter_count"),
        "snapshotSource": (result_dict or {}).get("snapshot_source", ""),
        "candidates": candidates,
        "error": error_text[-800:] if error_text else "",
    }
    snapshot_out.write_text(_render_snapshot(snap), encoding="utf-8")
    print(f"snapshot written: status={status} picks={len(candidates)} -> {snapshot_out}")

    if status == "ok":
        # 冻结名单：main.py 随后读取 config/watchlist.json 作为唯一分析名单。
        watchlist = {
            "codes": [c["code"] for c in candidates],
            "source": f"auto-screening {STRATEGY} v{snap['strategyVersion']} / {RULE_VERSION}",
            "updated_at": _bj_now().strftime("%Y-%m-%d %H:%M CST"),
            "run_number": snap["runNumber"],
            "data_date": snap["dataDate"],
        }
        (ROOT / "config" / "watchlist.json").write_text(
            json.dumps(watchlist, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"watchlist frozen: {watchlist['codes']}")
    else:
        # 无入选或筛选失败：不改名单，通知工作流跳过深报步骤。
        _set_skip_flag()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
