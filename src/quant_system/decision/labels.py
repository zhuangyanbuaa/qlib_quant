"""Chinese display labels for the dashboard and digest. Display only: no rule reads these."""

# ruff: noqa: E501, RUF001

from __future__ import annotations

from quant_system.decision.daily_summary import _ACTION_LABELS

COLUMNS = {
    # candidates / calibration / research
    "rank": "排名", "calibration_rank": "校准排名", "research_rank": "研究排名",
    "signal_id": "信号 ID", "decision_id": "决策 ID", "symbol": "代码",
    "universe_role": "标的池角色", "benchmark_etf": "基准 ETF",
    "signal_session": "信号日", "earliest_order_session": "最早可下单日",
    "earliest_order_time_utc": "最早可下单时间 (UTC)", "news_cutoff_utc": "新闻截止 (UTC)",
    "score": "分数", "signal_close": "信号日收盘", "atr20": "ATR20", "limit_price": "限价",
    "max_gap_up_price": "跳空上限价", "gap_down_cancel_below": "低开取消价",
    "stop_price": "止损价", "target_price": "目标价", "market_regime": "市场状态",
    "news_risk": "新闻风险", "recommended_action": "规则建议", "calibration_action": "校准后建议",
    "execution_eligible": "新闻风控未拦截", "manual_review_allowed": "可人工复核",
    "calibration_tier": "校准档位", "context_tier": "环境档位", "passed_tiers": "通过档位",
    "baseline_candidate": "标准档候选", "reasons": "理由", "reason_count": "理由数",
    "sector_confirmation_pass": "板块确认通过", "sector_confirmation_reasons": "板块确认理由",
    "relaxed_quality_pass": "宽松档质量通过", "relaxed_quality_reasons": "宽松档质量理由",
    "defensive_overlay_quality_pass": "防御覆盖质量通过",
    "defensive_overlay_quality_reasons": "防御覆盖质量理由",
    "reversal_phase": "反转阶段", "reversal_score": "反转分", "reversal_reasons": "反转理由",
    "model_rank": "模型排名", "model_score": "模型分", "model_rank_status": "模型排名状态",
    "technical_score": "技术分", "technical_score_components": "技术分构成",
    "research_bucket": "研究分组", "research_reason": "研究理由",
    # 2x
    "attention_status": "关注状态", "action": "2x 结论", "max_score": "满分", "tier": "层级",
    "underlying_symbol": "正股代码", "leveraged_etf_symbol": "2x ETF 代码",
    "product_type": "产品类型", "sector_etf": "板块 ETF", "setup_type": "形态",
    "stop_pct": "止损幅度（小数）", "risk_reward_estimate": "盈亏比估计", "notes": "备注",
    # news
    "published_at_utc": "发布时间 (UTC)", "matched_symbols": "相关代码", "severity": "严重度",
    "sentiment_label": "情绪", "sentiment_score": "情绪分", "event_type": "事件类型",
    "title": "标题", "source_domain": "来源网站", "url": "链接",
    "accepted_at_utc": "受理时间 (UTC)", "form_type": "表单类型", "filing_url": "文件链接",
    # positions / risk
    "as_of": "截至", "entry_time_utc": "入场时间 (UTC)", "last_fill_time_utc": "最后成交时间 (UTC)",
    "first_recorded_at_utc": "首次录入时间 (UTC)", "last_recorded_at_utc": "最后录入时间 (UTC)",
    "cost_basis": "持仓成本", "buy_commission": "买入佣金",
    "realized_sell_commission": "已实现卖出佣金", "strategy": "策略", "stops": "录入止损",
    "signal_ids": "各笔买入信号",
    "quantity": "股数", "average_entry_price": "平均成本", "current_close": "收盘价",
    "market_value": "市值", "sessions_held": "持有交易日", "estimated_exit_price": "预估卖价",
    "unrealized_pnl": "未实现盈亏", "unrealized_return_pct": "浮动盈亏 %", "primary_reason": "原因",
    "exit_rule": "出场规则", "stop_line": "当前止损线", "stop_distance_pct": "距止损线 %",
    "max_sessions": "最长持有天数", "stop_symbol": "止损看的代码", "price_missing": "缺价格",
    "rule": "规则", "subject": "对象", "limit": "限额（小数）", "actual": "实际（小数）",
    "shock": "冲击（小数）", "loss_by_underlying": "按正股的亏损", "total_loss": "总亏损",
    "total_loss_pct_of_equity": "总亏损占权益（小数）",
    # sentiment / options
    "kind": "类别", "name": "名称", "value": "数值", "percentile": "百分位", "extreme": "极端",
    "source": "来源/抓取时间", "flags": "标记", "quote_session": "报价日", "atm_iv": "平值 IV（小数）",
    "iv_rank": "IV Rank", "iv_percentile": "IV 百分位", "earnings_date": "财报日",
    "post_earnings_expiry": "财报后到期日", "implied_move_pct": "隐含波动幅度（小数）",
    "fetched_at_utc": "抓取时间 (UTC)",
    # report metadata
    "run_id": "run_id", "generated_at_utc": "生成时间 (UTC)", "data_cutoff_utc": "数据截止 (UTC)",
    "price_cutoff_utc": "价格截止 (UTC)", "news_mode": "新闻模式", "news_risk_enabled": "新闻风控已启用",
    "calibration_enabled": "校准已启用", "model_status": "模型状态", "symbol_count": "代码数",
    "report_stem": "报告文件名", "report_title": "报告标题",
}

# Upper-case codes are shown with the code kept in brackets; everything else is replaced.
TEXT = {
    **_ACTION_LABELS,
    "GREEN": "绿灯", "YELLOW": "黄灯", "RED": "红灯", "UNKNOWN": "未知",
    "LOW": "低", "MEDIUM": "中", "HIGH": "高",
    # posture
    "RESEARCH_ONLY_NEWS_UNAVAILABLE": "仅研究（新闻缺失）", "DEFENSIVE_REVIEW": "防守复核",
    "DEFENSIVE_OVERLAY_AVAILABLE": "有防御覆盖可选", "CASH_FIRST": "现金优先",
    "RISK_ON_SELECTIVE": "择优进攻",
    # research buckets
    "ACTIONABLE_CANDIDATE": "优先研究（非买入许可）", "RESEARCH_WATCHLIST": "研究观察",
    "BLOCKED_BUT_INTERESTING": "受限但值得关注", "DEFENSIVE_RESEARCH": "防御研究",
    # rule / calibration actions
    "PREPARE_MANUAL_CONDITIONAL_ORDER": "准备人工条件单（仍需盘前检查）",
    "WATCH_ONLY_NEWS_COVERAGE": "仅观察（新闻覆盖不足）",
    "DEFER_FOR_MANUAL_NEWS_REVIEW": "暂缓，先人工核新闻",
    "REVIEW_AS_DEFENSIVE_OVERLAY": "按防御覆盖复核", "REVIEW_AS_AI_SATELLITE": "按 AI 卫星复核",
    "DEFER_AI_ALPHA_DEFENSIVE_CONTEXT": "防守环境，暂缓 AI 主线",
    "WATCH_ONLY_DEFENSIVE_OVERLAY_QUALITY_GATE": "仅观察（防御覆盖质量未过）",
    "WATCH_ONLY_DEFENSIVE_QUALITY_GATE": "仅观察（防御质量未过）",
    "WATCH_ONLY_DEFENSIVE_OVERLAY_CONTEXT": "仅观察（环境不需防御覆盖）",
    "WATCH_ONLY_SECTOR_CONFIRMATION_GATE": "仅观察（板块未确认）",
    "WATCH_ONLY_STRICT_CONTEXT": "仅观察（当前只收严格档）",
    "WATCH_ONLY_RELAXED_QUALITY_GATE": "仅观察（宽松档质量未过）",
    "WATCH_ONLY_RELAXED_CALIBRATION": "仅观察（仅过宽松档）",
    "RELAXED_WATCHLIST_REVIEW_ONLY": "宽松观察，仅供复核",
    # tiers
    "STRICT": "严格", "BASELINE": "标准", "RELAXED": "宽松", "DEFENSIVE": "防守",
    "RELAXED_WATCHLIST": "宽松观察",
    # trend / reversal / rotation
    "INSUFFICIENT_DATA": "数据不足", "WASHOUT": "急跌洗盘", "DRIFT_DOWN": "阴跌",
    "CONFIRMED_REVERSAL": "反转确认", "REVERSAL_ATTEMPT": "尝试反转", "UPTREND": "上升趋势",
    "WEAKENING": "转弱", "LAGGING": "落后", "LEADING": "领先", "IMPROVING": "改善",
    "CAPITULATION_WASHOUT": "恐慌抛售", "DRIFTING_LOWER": "持续走低", "CONFIRMED_REPAIR": "修复确认",
    "REPAIR_ATTEMPT": "尝试修复", "NEUTRAL": "中性",
    # model
    "DISABLED": "未启用", "SCORED": "已打分", "NOT_SCORED": "未打分",
    "INSUFFICIENT_TRAINING_ROWS": "训练样本不足", "SKIPPED_NO_CANDIDATES": "跳过（无候选）",
    "SKIPPED_NO_SCORABLE_ROWS": "跳过（无可打分行）", "UNAVAILABLE": "不可用",
    "UNAVAILABLE_MODEL_SETTINGS_MISSING": "不可用（缺模型配置）",
    "UNAVAILABLE_INFERENCE": "不可用（推理失败）",
    "UNAVAILABLE_LIGHTGBM_NOT_INSTALLED": "不可用（未装 LightGBM）",
    "RANK_CONTEXT_ONLY_DOES_NOT_CHANGE_ACTIONS": "仅排序参考，不改变建议",
    "RANK_CONTEXT_ONLY": "仅排序参考",
    "MANUAL_RESEARCH": "人工研究", "FORWARD_REFRESH": "事后刷新", "HISTORICAL_CUTOFF": "按历史截止",
    # run status
    "SUCCESS": "成功", "COMPLETED": "完成", "DEGRADED": "降级", "BLOCKED": "阻断", "FAILED": "失败",
    # 2x
    "NO_2X_TRADE": "不做 2x", "ALLOW_MANUAL_REVIEW": "可进入人工复核",
    "NEED_CATALYST_REVIEW": "需先核实催化剂", "COMMON_STOCK_PREFERRED": "仅适合观察正股",
    "FORMAL_2X_REVIEW": "2x 正式复核项", "GENERIC_2X_RISKON_WATCH": "通用 2x 观察（非信号）",
    "UNDERLYING_RISKON_WATCH": "正股走强观察", "NO_LEVERAGE_ATTENTION": "无 2x 关注",
    "BREAKOUT": "突破", "FIRST_PULLBACK": "首次回调",
    "UPTREND_NO_ENTRY_STRUCTURE": "上升但无入场结构", "NO_TREND_STRUCTURE": "无趋势结构",
    "primary": "主要", "satellite": "卫星", "index": "指数", "watch_only": "只观察",
    "generic_watch": "通用观察", "single_stock_2x": "个股 2x", "sector_2x": "板块 2x",
    "index_2x": "指数 2x", "generic_2x_watch": "通用 2x 观察",
    # universe roles
    "ai_alpha": "AI 主线", "ai_satellite": "AI 卫星", "hedge_overlay": "防御对冲",
    "benchmark": "基准", "unclassified": "未分类", "internet_platform_satellite": "互联网平台卫星",
    "crypto_compute_satellite": "加密算力卫星", "space_satellite": "太空卫星",
    "semiconductor_sector": "半导体板块",
    # news
    "positive": "正面", "negative": "负面", "neutral": "中性",
    "ANALYST_RATING": "分析师评级", "EARNINGS": "财报", "GUIDANCE": "业绩指引", "M_AND_A": "并购",
    "LEGAL_REGULATORY": "法律监管", "MANAGEMENT_CHANGE": "管理层变动", "FINANCING": "融资",
    "PRODUCT": "产品", "MACRO": "宏观", "SEC_FILING": "SEC 文件", "OTHER": "其他",
    # sentiment board
    # flags
    "SKIPPED": "跳过", "manual_transcription": "人工录入",
    "manual": "手工", "unknown": "未知", "trend_pullback": "趋势回调", "buy_the_dip": "抄底",
    "panic_reentry": "恐慌再入场",
    "RULES_AND_MANUAL_JOURNAL_ONLY": "仅规则和人工日志",
    "RULES_ONLY_NO_MODEL_ATTACHED": "仅规则，未接模型",
    "RULES_ONLY_WITH_CALIBRATION_CONTEXT": "仅规则，带校准",
    "missing": "缺失", "stale": "过期", "insufficient_history": "历史不足", "flat_history": "历史无波动",
    "no_usable_atm": "无可用平值报价", "post_earnings_no_usable_atm": "财报后无可用平值报价",
    "quote_time_unverified": "报价时间未核实", "intraday": "盘中", "stale_quote": "报价过期",
    "run_blocked": "抓取阻断", "run_failed": "抓取失败", "run_unavailable": "抓取不可用",
    # reason words
    "dip_yesterday": "昨日回调", "daily_confirmation": "日线确认", "market_regime_open": "市场状态允许",
    "news": "新闻", "reversal": "反转阶段", "sector_not_confirmed": "板块未确认",
    "model_rank": "模型排名", "action": "建议", "manual_review_allowed": "可人工复核",
    "not_ai_alpha": "非 AI 主线", "benchmark_etf_not_configured": "未配置基准 ETF",
    "benchmark_etf_missing": "缺基准 ETF 数据", "benchmark_etf": "基准 ETF",
    "benchmark_trend": "基准趋势", "benchmark_relative_20d": "基准 20 日相对强度",
    "benchmark_relative_60d": "基准 60 日相对强度", "not_relaxed_tier": "非宽松档",
    "not_hedge_overlay": "非防御对冲", "theme_not_reviewable": "主题不在复核范围",
    "theme_reviewable": "主题可复核", "symbol_not_leader_reversal": "非龙头反转",
    "theme_rotation_not_positive": "主题轮动不强",
    "ai_vs_hedge_spread_20d_positive": "AI 对防御 20 日价差为正",
    "positive_5d": "5 日上涨", "positive_20d": "20 日上涨", "beating_benchmark_20d": "20 日跑赢基准",
    "above_ma20": "站上 MA20", "above_ma50": "站上 MA50", "ma20_slope_turning_up": "MA20 拐头向上",
    "reclaimed_previous_high": "收复前高", "rsi_recovered": "RSI 回升",
    "deep_20d_drawdown": "20 日深回撤", "deep_60d_drawdown": "60 日深回撤",
    "persistent_down_days": "下跌日偏多",
    # position / block reasons
    "exit_rules_not_triggered": "未触发离场规则", "stop_touched_daily_bar": "日线触及止损",
    "target_touched_daily_bar": "日线触及目标", "holding_period_reached": "持有期已满",
    "benchmark_regime_red": "基准红灯", "missing_stop_or_target": "缺止损或目标",
    "missing_price_bar": "缺价格数据", "split_since_recorded": "记录后发生拆股",
    "stop_touched_on_entry_day_unverified": "入场日触及止损（未核实）", "missed_stop": "漏掉的止损",
    "stop_broken": "收盘跌破止损", "trail_broken": "收盘跌破移动止损线",
    "max_sessions_reached": "持有期已满", "missing_stop": "缺录入止损",
    "missing_signal_stop": "缺信号止损记录", "missing_underlying_bar": "缺标的价格数据",
    "cash_no_exit_check": "现金类，不检查出场",
    "core_no_exit_check": "指数底仓，不检查出场", "core": "指数底仓",
    "trail": "移动止盈", "leveraged": "杠杆产品", "cash": "现金类",
    "failure_fraction_exceeded": "抓取失败比例超限", "critical_price_not_current": "关键价格不是最新",
    "critical_price_unreliable": "关键价格不可靠", "position_price_unreliable": "持仓价格不可靠",
    "split_basis_mismatch": "拆股口径不一致", "price_break": "价格断层", "portfolio_cash_not_configured": "未配置现金",
    "portfolio_cash_not_finite": "现金数值无效",
    "future_fill": "成交时间晚于现在", "cash_as_of_stale": "现金日期超过 7 天没更新",
    "split_since_fill": "成交后发生过拆股，请核对录入的是拆股后股数", "non_positive_equity": "权益不为正",
    "max_underlying_exposure_pct": "单一正股敞口上限", "max_leveraged_product_pct": "杠杆产品占比上限",
    "max_single_position_pct": "单一持仓占比上限", "min_cash_pct": "最低现金占比",
    "stock_cap": "个股合计上限", "loose_total_cap": "放宽买点合计上限",
    # digest entry reasons
    "canonical_rules_not_passed": "规则未通过", "high_news_risk": "新闻风险高",
    "order_session_expired": "订单日已过期", "critical_prices_blocked": "关键价格被阻断",
    "plan_order_session_mismatch": "计划订单日不一致", "news_review_required": "待新闻审核",
    "plan_requires_manual_review": "计划需人工核验", "current_gate_passed": "本次门禁通过",
    "current_price_missing_or_unreliable": "当日价格缺失或不可靠",
    "insufficient_price_history": "价格历史不足", "membership_not_started": "尚未纳入名单",
    "membership_ended": "已移出名单", "MERGER": "已被并购",
    "identifier_listing_or_data_review_required": "代码、上市状态或数据待核验",
    # degraded reasons and report titles
    "no_observation_before_cutoff": "截止时间前没有观测", "not_observed": "未观测到",
    "observation_stale": "观测过期", "Premarket Plan": "盘前计划",
    "Research Source Premarket Plan": "研究来源盘前计划", "AI Satellite Scan": "AI 卫星扫描",
    # watchlist group
    "daily": "每日首屏",
    # fixed sentences: posture.message
    "News coverage is unverified; candidates require research before any order draft.":
        "新闻覆盖未核实；下任何订单草稿前，候选必须先做研究。",
    "Benchmark regime is RED. Do not add new Buy-the-Dip alpha exposure; review cash, stops, and hedge overlay manually.":
        "基准处于红灯。不要新增抄底策略敞口；请人工复核现金、止损和防御对冲。",
    "No AI alpha candidates passed rules, but hedge overlay candidates exist. If portfolio risk is elevated, review defensive rotation manually.":
        "没有 AI 主线候选通过规则，但有防御对冲候选。若组合风险偏高，请人工复核防御轮换。",
    "No rules-approved AI alpha candidates. Keep reserve cash discipline and avoid forcing trades.":
        "没有通过规则的 AI 主线候选。守住备用现金纪律，不要硬做交易。",
    "Rules-approved candidates exist. Prepare manual conditional-order drafts, then let pre-open/open gates cancel abnormal setups.":
        "有通过规则的候选。先准备人工条件单草稿，再由盘前/开盘检查取消异常情况。",
    # next_steps
    "Review position actions before considering new exposure.": "先处理持仓事项，再考虑新增敞口。",
    "Review rules-approved premarket candidates and broker-order drafts.": "复核通过规则的盘前候选和券商订单草稿。",
    "Copy news_research_prompt.md into a browsing Codex session.": "把 news_research_prompt.md 复制到可联网的 Codex 会话里。",
    "Review leverage_overlay_universe_prompt.md for 2x/generic risk-on ideas.": "查看 leverage_overlay_universe_prompt.md 里的 2x/通用偏多思路。",
    "No immediate action. Preserve cash discipline and re-check after new data.": "暂无要做的事。守住现金纪律，有新数据后再看。",
    "Run the manual research prompt with live web search.": "用实时联网搜索运行人工研究提示词。",
    # 2x notes (configs/universe/leverage_overlay_universe.yaml)
    "NVIDIA is the primary AI accelerator leader; use 2x only when QQQ, SOXX, and NVDA all confirm.":
        "NVIDIA 是主要的 AI 加速器龙头；仅当 QQQ、SOXX、NVDA 全部确认时才用 2x。",
    "AMD AI accelerator and CPU exposure; keep below NVDA conviction unless relative strength improves.":
        "AMD 有 AI 加速器与 CPU 敞口；除非相对强度改善，信心应低于 NVDA。",
    "Broadcom custom silicon/networking exposure; suitable only as a tactical expression after semiconductor sector confirmation.":
        "博通的定制芯片/网络敞口；只适合在半导体板块确认后作战术性表达。",
    "Memory-cycle 2x expression; requires especially strong catalyst review because memory names can gap violently.":
        "存储周期的 2x 表达；存储股可能剧烈跳空，催化剂审查要特别严格。",
    "AI software/platform momentum product; not part of hardware core.":
        "AI 软件/平台动量产品；不属于硬件核心。",
    "Server and data-center infrastructure beta; require extra accounting and headline-risk review.":
        "服务器与数据中心基建的高贝塔标的；需额外审查会计和新闻标题风险。",
    "AI server infrastructure expression; use only after data-center hardware breadth confirms.":
        "AI 服务器基建表达；仅在数据中心硬件广度确认后使用。",
    "Networking/custom-silicon satellite; demand catalyst review before leverage.":
        "网络/定制芯片卫星标的；上杠杆前必须做催化剂审查。",
    "Data-center power/cooling leader; 2x overlay only when DTCR and QQQ are risk-on.":
        "数据中心供电/散热龙头；仅当 DTCR 与 QQQ 偏多时使用 2x。",
    "Very high-beta AI infrastructure satellite; keep as watch-only unless liquidity and catalyst are unusually clean.":
        "极高贝塔的 AI 基建卫星标的；除非流动性和催化剂异常干净，否则只观察。",
    "Mega-cap platform/consumer hardware beta; lower AI-hardware priority.":
        "超大盘平台/消费硬件贝塔；AI 硬件优先级较低。",
    "AWS/platform beta; treat as platform satellite rather than hardware core.":
        "AWS/平台贝塔；视为平台卫星而非硬件核心。",
    "Search/cloud/AI platform beta; use only when platform rotation is risk-on.":
        "搜索/云/AI 平台贝塔；仅在平台轮动偏多时使用。",
    "Cloud/software AI platform beta; confirm IGV and QQQ first.":
        "云/软件 AI 平台贝塔；先确认 IGV 和 QQQ。",
    "Mega-cap internet/AI capex beta; not an AI hardware core signal.":
        "超大盘互联网/AI 资本开支贝塔；不是 AI 硬件核心信号。",
    "High-beta consumer/robotics/EV name; keep watch-only due to event and headline volatility.":
        "高贝塔的消费/机器人/电动车标的；事件和新闻波动大，只观察。",
    "Crypto beta dominates; require BTC/regulatory catalyst review.":
        "加密贝塔占主导；需审查 BTC/监管催化剂。",
    "Bitcoin treasury beta; treat as speculative overlay only.":
        "比特币财库贝塔；仅视为投机性覆盖。",
    "2x Nasdaq-100 expression for broad risk-on tape; not stock-specific.":
        "纳斯达克 100 的 2x 表达，用于整体偏多行情；不针对个股。",
    "2x semiconductor sector expression; useful when single-stock idiosyncratic risk is too high.":
        "半导体板块的 2x 表达；单只个股特有风险过高时有用。",
    "Generic 2x watch only. ARM is a high-beta AI silicon architecture name; if ARM, SOXX, and QQQ all confirm, research available 2x expressions manually.":
        "仅通用 2x 观察。ARM 是高贝塔的 AI 芯片架构标的；若 ARM、SOXX、QQQ 全部确认，人工研究可用的 2x 表达。",
    "Generic 2x watch only. EUV monopoly and semiconductor capex bellwether; use leverage only after SOXX confirms and event risk is clean.":
        "仅通用 2x 观察。EUV 垄断者、半导体资本开支风向标；仅在 SOXX 确认且事件风险干净时用杠杆。",
    "Generic 2x watch only. Foundry leader for AI accelerators; manual 2x research requires geopolitical and earnings-event checks.":
        "仅通用 2x 观察。AI 加速器的代工龙头；人工研究 2x 需检查地缘政治和财报事件。",
    "Generic 2x watch only. Edge-AI/mobile semiconductor exposure; only consider leverage when relative strength is clearly positive.":
        "仅通用 2x 观察。端侧 AI/移动半导体敞口；仅在相对强度明确为正时考虑杠杆。",
    "Generic 2x watch only. AI data-center connectivity high-beta leader; use only with clean catalyst and tight stop.":
        "仅通用 2x 观察。AI 数据中心连接的高贝塔龙头；仅在催化剂干净、止损收紧时使用。",
    "Generic 2x watch only. Semiconductor equipment leader; suitable for 2x research only when capex cycle and SOXX trend align.":
        "仅通用 2x 观察。半导体设备龙头；仅当资本开支周期与 SOXX 趋势一致时适合研究 2x。",
    "Generic 2x watch only. Process-control equipment leader; use as a high-quality semiconductor capex risk-on proxy.":
        "仅通用 2x 观察。过程控制设备龙头；作为高质量的半导体资本开支偏多指标使用。",
    "Generic 2x watch only. Wafer-fab equipment beta; leverage only when memory/equipment breadth confirms.":
        "仅通用 2x 观察。晶圆厂设备贝塔；仅当存储/设备广度确认时用杠杆。",
    "Generic 2x watch only. Turnaround/high-news-risk semiconductor name; require exceptional catalyst confirmation before leverage.":
        "仅通用 2x 观察。困境反转/新闻风险高的半导体标的；上杠杆前需要格外充分的催化剂确认。",
    "Generic 2x watch only. AI networking leader; strong DTCR/QQQ alignment can justify manual 2x-expression research.":
        "仅通用 2x 观察。AI 网络龙头；DTCR/QQQ 走势强力一致时可人工研究 2x 表达。",
    "Generic 2x watch only. High-beta data-center connectivity name; demand clean catalyst and avoid chasing after vertical moves.":
        "仅通用 2x 观察。高贝塔数据中心连接标的；要求催化剂干净，避免垂直拉升后追高。",
    "Generic 2x watch only. Optical/datacom cyclical beta; only research 2x when sector confirmation is broad.":
        "仅通用 2x 观察。光通信/数通的周期性贝塔；仅在板块确认面广时研究 2x。",
    "Generic 2x watch only. AI server/network infrastructure exposure; use leverage only when hardware breadth is improving.":
        "仅通用 2x 观察。AI 服务器/网络基建敞口；仅在硬件广度改善时用杠杆。",
    "Generic 2x watch only. Nuclear/data-center power leader; review utility and power-contract headlines before leverage.":
        "仅通用 2x 观察。核电/数据中心供电龙头；上杠杆前审查公用事业和购电合同新闻。",
    "Generic 2x watch only. Power-generation AI demand beta; avoid leverage when energy/utilities rotation weakens.":
        "仅通用 2x 观察。AI 发电需求贝塔；能源/公用事业轮动转弱时避免杠杆。",
    "Generic 2x watch only. Speculative nuclear/data-center power story; only suitable for tiny tactical review after catalyst confirmation.":
        "仅通用 2x 观察。投机性的核电/数据中心供电题材；催化剂确认后也只适合极小仓位的战术审查。",
    "Generic 2x watch only. Cloud/AI infrastructure software exposure; confirm IGV and QQQ before considering leverage.":
        "仅通用 2x 观察。云/AI 基建软件敞口；考虑杠杆前先确认 IGV 和 QQQ。",
    "Generic 2x watch only. Cybersecurity high-beta software; event/news risk must be checked before any leveraged expression.":
        "仅通用 2x 观察。网络安全高贝塔软件；任何杠杆表达前必须检查事件/新闻风险。",
    "Generic 2x watch only. Edge/cloud network software beta; leverage only when software rotation is clearly risk-on.":
        "仅通用 2x 观察。边缘/云网络软件贝塔；仅当软件轮动明确偏多时用杠杆。",
    "Generic 2x watch only. Enterprise software quality leader; useful for software rotation risk-on context.":
        "仅通用 2x 观察。优质企业软件龙头；可作软件轮动偏多的参照。",
    "Generic 2x watch only. Data/cloud high-beta software; use leverage only with strong catalyst and clean setup.":
        "仅通用 2x 观察。数据/云高贝塔软件；仅在强催化剂且结构干净时用杠杆。",
    "Generic 2x watch only. AI/data-licensing and internet-platform beta; high-volatility manual research candidate only.":
        "仅通用 2x 观察。AI/数据授权与互联网平台贝塔；仅作高波动的人工研究候选。",
    "Generic 2x watch only. Smaller semiconductor infrastructure name from the satellite list; use only with strong liquidity and catalyst checks.":
        "仅通用 2x 观察。卫星名单中较小的半导体基建标的；仅在流动性和催化剂检查充分时使用。",
    "Generic 2x watch only. Power-semiconductor satellite; very high beta and liquidity/event risk require extra caution.":
        "仅通用 2x 观察。功率半导体卫星标的；贝塔极高，流动性/事件风险需格外谨慎。",
    "Generic 2x watch only. Brokerage/crypto high-beta fintech; 2x expression only when market risk appetite is very strong.":
        "仅通用 2x 观察。券商/加密高贝塔金融科技；仅当市场风险偏好很强时做 2x。",
    "Generic 2x watch only. Bitcoin mining/HPC power adjacency; BTC and financing risk must be part of manual catalyst review.":
        "仅通用 2x 观察。比特币挖矿/高性能计算用电相关；人工催化剂审查须包含 BTC 和融资风险。",
    "Generic 2x watch only. Space/launch high-beta satellite; only consider leverage after strong trend and event-risk review.":
        "仅通用 2x 观察。太空/发射高贝塔卫星标的；仅在强趋势且审查过事件风险后考虑杠杆。",
    "Generic 2x watch only. Satellite communications high-beta name; leverage requires unusually clean catalyst and stop discipline.":
        "仅通用 2x 观察。卫星通信高贝塔标的；用杠杆要求催化剂异常干净并严守止损。",
}


# Rule checks worded as failures, for "why nothing passed" in the digest.
RULE_FAILURES = {
    "market_regime_open": "市场状态不允许",
    "dip_yesterday": "昨日没有回调",
    "confirmation": "没有确认",
    "feature_ready": "指标数据不足",
    "price_quality": "价格质量不合格",
}


# Entry scan (trend_pullback) codes.
TEXT.update({
    "filtered:price_quality": "价格质量不合格", "filtered:critical": "关键价格不可用",
    "filtered:signal_etf_missing": "板块 ETF 缺当日数据", "filtered:liquidity": "成交额不够",
    "filtered:ma200": "不在 200 日均线上方", "filtered:ma50_slope": "50 日均线走弱",
    "filtered:relative_strength": "相对板块偏弱", "filtered:regime_red": "大盘红灯",
    "regime_red": "大盘红灯", "chased": "追高", "corporate_action": "公司行动回避",
    "no_stop": "算不出止损", "gap_skip": "跳空过高，不买", "stop_void": "开盘不高于止损，作废",
    "entry_invalid": "入场价格无效", "not_latest_completed_session": "不是最近一个交易日的信号",
    "price_unavailable": "价格缺失",
    "no_stock_checked": "扫描名单里的股票全部缺数据", "critical_price_unavailable": "关键价格缺失或不可靠",
})  # fmt: skip
TRIGGERS = {"breakout": "突破", "higher_low": "更高低点"}
INDEX_PRODUCTS = {"QQQ": "TQQQ", "SOXX": "SOXL"}  # index -> the product bought on its entry
TRIGGER_NOTE = "触发不等于建议买入；买之前先跑 `quant trade check --symbol X`。"


def trend_problem(trend: dict) -> str | None:
    """Why entries cannot be judged; None when the scan completed."""
    if not trend:
        return "买点扫描：本次没有结果，不能判断"
    if trend["status"] == "COMPLETED":
        return None
    reasons = "、".join(str(label(r)) for r in trend.get("blocked_reasons") or ["原因未记录"])
    return f"买点扫描不可用，不能判断：{reasons}"


def dropped_text(trend: dict, limit: int | None = None) -> str | None:
    """Stocks the scan could not check; None when nothing was dropped."""
    symbols = [row["symbol"] for row in trend.get("dropped") or []]
    if not symbols:
        return None
    text = f"{len(symbols)} 只缺数据，没有检查：" + "、".join(symbols[:limit])
    return text + (f" 等 {len(symbols)} 只" if limit and len(symbols) > limit else "")


def no_result_texts(trend: dict) -> tuple[str, str]:
    """Empty entry and research lines; "none today" only when every stock was checked."""
    if trend.get("dropped"):
        return "已检查的股票里没有买点", "已检查的股票里没有通过全部过滤的"
    return "今天没有个股买点", "今天没有股票通过全部过滤"


def strength_text(row: dict) -> str:
    """Sector name, ETF and 60-session strength against SPY in percentage points."""
    if row["sector_etf"] is None:
        return row["sector_name"]
    strength = "未知" if row["strength"] is None else f"{row['strength']:+.1f}"
    return f"{row['sector_name']} {row['sector_etf']} {strength}"


TIER_NAMES = {"low": "低", "mid": "中", "high": "高"}
GATE_NAMES = {"strict": "现行", "loose": "放宽，未见改善"}


def tier_lines(tier: dict) -> list[str]:
    """The risk report's `tier` block as text; display only."""

    def money(value: float, pct: float) -> str:
        return f"{value:,.2f}（{pct:.2%}）"

    def cap(over: bool, stop: str = "新买") -> str:
        return f"｜超过上限：停止{stop}，不要求卖出" if over else ""

    lines = [f"档位：{TIER_NAMES.get(tier['active_tier'], tier['active_tier'])}（只显示，不下单）"]
    for row in tier["base"]:
        name = "现金和现金类" if row["symbol"] == "cash" else f"{row['symbol']} 底仓"
        lines.append(
            f"{name}：目标 {money(row['target'], row['target_pct'])}"
            f"｜实际 {money(row['actual'], row['actual_pct'])}"
            f"｜实际−目标 {row['difference']:+,.2f}"
        )
    stocks, names = tier["stocks"], tier["names"]
    lines.append(
        f"个股合计：{money(stocks['used'], stocks['used_pct'])} / 上限 {stocks['cap_pct']:.0%}"
        + cap(stocks["over"])
    )
    lines.append(
        f"个股只数（不含杠杆产品）：{names['used']} / {names['max']}" + cap(names["over"])
    )
    if loose := tier.get("loose"):
        lines.append(
            f"放宽买点：{money(loose['used'], loose['used_pct'])} / 上限 {loose['cap_pct']:.0%}"
            + cap(loose["over"], "新的放宽买入")
        )
    return lines


TIER_FORWARD_NAMES = {
    "low": "低", "mid": "中", "high": "高", "high_no_loose": "高（不用放宽买点）",
    "low_base": "低：只持底仓", "mid_base": "中：只持底仓", "high_base": "高：只持底仓",
}  # fmt: skip
TIER_FORWARD_DIFFERENCES = {
    "high_minus_high_no_loose": "高 − 高（不用放宽）", "high_minus_high_base": "高 − 底仓",
    "mid_minus_mid_base": "中 − 底仓", "low_minus_low_base": "低 − 底仓",
}  # fmt: skip


# Panic section codes, kept apart from TEXT: words like "stop" or "trend" mean other things there.
PANIC_TEXT = {
    "COMPLETED": "完成", "BLOCKED": "阻断", "UNAVAILABLE": "不可用",
    "IDLE": "平静", "ALERT": "警戒", "ARMED": "待触发", "NA": "无数据",
    "flat": "空仓", "watch": "观察", "holding": "模拟持有",
    "panic_reentry": "恐慌再入场", "buy_the_dip": "抄底", "none": "不开新仓",
    "breakout": "突破", "higher_low": "更高低点", "hold": "支撑企稳", "trend": "趋势确认",
    "accepted": "已接受", "pending": "待下一根 K 线", "chased": "追高放弃",
    "earnings": "财报回避", "invalid_bar": "K 线无效",
    "structure_fail": "结构失败", "stop": "止损", "trail": "移动止损",
    "take_profit": "部分止盈", "stall": "停滞离场", "max_hold": "持有到期",
}


def panic_label(code: object) -> object:
    return f"{PANIC_TEXT[code]}（{code}）" if code in PANIC_TEXT else code


def label(value: object) -> object:
    """Translate a code, a fixed sentence or a ;/, separated reason string; unknown stays as is."""
    if isinstance(value, list):
        return [label(item) for item in value]
    if not isinstance(value, str):
        return value
    if value not in TEXT:
        for separator in (";", ","):
            if separator in value:
                return separator.join(label(part) for part in value.split(separator))
    head, colon, tail = (value, "", "") if value in TEXT else value.partition(":")
    if head not in TEXT:
        return value
    text = f"{TEXT[head]}（{head}）" if head.isupper() else TEXT[head]
    if head in ("action", "reversal"):  # other tails hold tickers (LOW) and dates
        tail = label(tail)
    return text + colon + tail


# Trend and rotation words embedded in reason codes such as leader_stock_UPTREND.
for _state in ("UPTREND", "CONFIRMED_REVERSAL", "REVERSAL_ATTEMPT", "WASHOUT", "DRIFT_DOWN", "WEAKENING"):
    TEXT[f"trend_{_state.lower()}"] = f"趋势{TEXT[_state]}"
    TEXT[f"leader_stock_{_state}"] = f"龙头{TEXT[_state]}"
for _state in ("LEADING", "IMPROVING", "LAGGING", "WEAKENING", "INSUFFICIENT_DATA"):
    TEXT[f"theme_{_state}"] = f"主题{TEXT[_state]}"
    TEXT[f"sector_{_state}"] = f"板块{TEXT[_state]}"

# model_status is assembled in premarket._metadata_model_status.
for _calibration, _zh in (("WITH", "带校准"), ("NO", "无校准")):
    _head = f"RULES_ONLY_{_calibration}_CALIBRATION_CONTEXT"
    TEXT[f"{_head}_NO_MODEL_ATTACHED"] = f"仅规则，{_zh}，未接模型"
    TEXT[f"{_head}_LIGHTGBM_RANK_CONTEXT"] = f"仅规则，{_zh}，LightGBM 排序参考"
    for _status in (
        "NOT_SCORED", "INSUFFICIENT_TRAINING_ROWS", "SKIPPED_NO_CANDIDATES",
        "SKIPPED_NO_SCORABLE_ROWS", "UNAVAILABLE", "UNAVAILABLE_MODEL_SETTINGS_MISSING",
        "UNAVAILABLE_INFERENCE", "UNAVAILABLE_LIGHTGBM_NOT_INSTALLED",
    ):  # fmt: skip
        TEXT[f"{_head}_LIGHTGBM_RANK_{_status}"] = f"仅规则，{_zh}，LightGBM 排序{TEXT[_status]}"
