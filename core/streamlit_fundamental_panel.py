# -*- coding: utf-8 -*-
"""
台股選股雷達 — 個股深度基本面、動態集保籌碼與 AI 訂單能見度整合面板 (Streamlit 共用模組)
直接串接 core/ 共用核心（SQLite 分層快取、三模型 EPS、動態門檻集保、Gemini Header 安全呼叫）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import altair as alt
import pandas as pd
import streamlit as st

from core.ai_analyst import DEFAULT_GEMINI_MODEL, GeminiStockAnalyst
from core.analyzer import analyze_stock_bundle
from core.cache import TieredCache
from core.data_fetcher import TDCC_QRY_URL, TaiwanStockDataFetcher
from core.tdcc_analyzer import (
    MANUAL_WHALE_OPTIONS,
    analyze_tdcc_dispersion,
    parse_manual_whale_option,
)


def _load_secret_or_config(key: str, default: str = "") -> str:
    """僅從後台 st.secrets 或本機 config.json 讀取金鑰，嚴禁預填到前端密碼框"""
    try:
        if key in st.secrets:
            val = str(st.secrets[key]).strip()
            if val:
                return val
    except Exception:
        pass
    cfg_path = Path(__file__).resolve().parent.parent / "config.json"
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            lower_map = {k.lower(): v for k, v in cfg.items()}
            if key.lower() in lower_map and str(lower_map[key.lower()]).strip():
                return str(lower_map[key.lower()]).strip()
        except Exception:
            pass
    return default


def render_fundamental_sidebar() -> Dict[str, Any]:
    """在側欄安全顯示 API 金鑰後台載入狀態（嚴禁把 secrets 預填進任何密碼輸入框）"""
    server_fm = _load_secret_or_config("FINMIND_TOKEN", "")
    server_gm = _load_secret_or_config("GEMINI_API_KEY", "")
    server_model = _load_secret_or_config("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)

    custom_fm = ""
    custom_gm = ""

    with st.sidebar:
        st.header("🔬 深度基本面與 AI 設定")
        if server_fm:
            st.success("🔒 FinMind 資料源：已由後台安全載入")
        if server_gm:
            st.success("🔒 Gemini AI：已由後台安全載入")

        if not server_fm or not server_gm:
            with st.expander("🔑 本機自訂 API 金鑰（選填，絕不回顯後台金鑰）", expanded=False):
                if not server_fm:
                    custom_fm = st.text_input(
                        "FinMind Token",
                        value="",
                        type="password",
                        placeholder="未設定時仍可使用免費額度，或貼上 Token",
                        key="fund_custom_fm",
                    )
                if not server_gm:
                    custom_gm = st.text_input(
                        "Gemini API Key",
                        value="",
                        type="password",
                        placeholder="貼上 Gemini API Key 以啟用 AI 診斷",
                        key="fund_custom_gm",
                    )

        gemini_model = st.text_input("Gemini 模型", value=server_model, key="fund_gemini_model")
        force_refresh = st.checkbox("略過 SQLite 分層快取強制重抓", value=False, key="fund_force_refresh")

    return {
        "finmind_token": custom_fm.strip() or server_fm,
        "gemini_api_key": custom_gm.strip() or server_gm,
        "gemini_model": gemini_model.strip() or DEFAULT_GEMINI_MODEL,
        "force_refresh": bool(force_refresh),
    }


def _format_statement_df(df: pd.DataFrame, pct_cols: set | None = None) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    pct_cols = pct_cols or set()
    out = df.copy()
    cols = list(out.columns)
    for idx, c in enumerate(cols):
        if idx == 0:
            continue
        formatted = []
        for row_i, val in enumerate(out[c]):
            row_label = str(out.iloc[row_i, 0])
            is_eps = "EPS" in row_label or "每股" in row_label
            if pd.isna(val):
                formatted.append("-")
            elif c in pct_cols:
                formatted.append(f"{float(val):+.2f}%")
            elif is_eps:
                formatted.append(f"{float(val):,.2f}")
            else:
                formatted.append(f"{float(val):,.0f}")
        out[c] = formatted
    return out


def render_fundamental_analysis_tab(
    cfg: Dict[str, Any],
    quick_candidates: Optional[List[tuple]] = None,
) -> None:
    """渲染『🔬 個股深度基本面與籌碼分析』主分頁與 3 個子分頁"""
    # 支援網址深連結 ?fundamental=2330（供深色 PWA 一鍵跳轉）
    try:
        qp_fund = str(st.query_params.get("fundamental", "") or "").strip()
    except Exception:
        qp_fund = ""

    if qp_fund and st.session_state.get("_last_qp_fund") != qp_fund:
        st.session_state["_last_qp_fund"] = qp_fund
        st.session_state["fund_query"] = qp_fund
        st.session_state["fund_autorun"] = True

    st.caption(
        "整合近 4 年月營收、三表跨報表領先診斷、全年 EPS 三模型合理價、集保動態門檻籌碼流向，以及 Gemini AI 訂單能見度分析（內建 SQLite 分層快取）。"
    )

    col_in, col_btn = st.columns([3, 1])
    with col_in:
        default_q = st.session_state.get("fund_query", "2330")
        query = st.text_input(
            "輸入股票代號或中文名稱",
            value=default_q,
            placeholder="例如：2330、台積電、2207、和泰車",
            label_visibility="collapsed",
            key="fund_query_input",
        )
    with col_btn:
        run_search = st.button("🔍 深度分析", use_container_width=True, type="primary", key="btn_fund_search")

    # 快速切換列（優先顯示剛剛選股篩出的個股，不足補權值範例）
    presets = list(quick_candidates or [])
    for fallback_pair in [("2330", "台積電"), ("2317", "鴻海"), ("2454", "聯發科"), ("2881", "富邦金")]:
        if len(presets) >= 4:
            break
        if all(p[0] != fallback_pair[0] for p in presets):
            presets.append(fallback_pair)
    q_cols = st.columns(min(4, len(presets)))
    for idx, (code, name) in enumerate(presets[:4]):
        if q_cols[idx].button(f"{code} {name}", use_container_width=True, key=f"fund_quick_{code}_{idx}"):
            st.session_state["fund_query"] = code
            query = code
            run_search = True

    auto_run = bool(st.session_state.pop("fund_autorun", False))
    cache = TieredCache()
    fetcher = TaiwanStockDataFetcher(finmind_token=cfg["finmind_token"], cache=cache)
    force_refresh = cfg["force_refresh"]

    if run_search or auto_run:
        target_q = (query or "").strip()
        if not target_q:
            st.warning("請先輸入股票代號或名稱！")
            return
        st.session_state["fund_query"] = target_q
        with st.spinner(f"正在載入「{target_q}」的月營收、近 4 年財報與全市場同業本益比（已啟用 SQLite 快取）..."):
            try:
                meta = fetcher.resolve_stock(target_q)
                if not meta:
                    st.error(f"找不到符合「{target_q}」的上市櫃股票，請確認代號或名稱。")
                    return
                sid = meta["stock_id"]
                price_info = fetcher.get_latest_price(sid, force_refresh=force_refresh)
                raw_rev = fetcher.get_monthly_revenue(sid, years=4, force_refresh=force_refresh)
                raw_fin = fetcher.get_financial_statements(sid, years=4, force_refresh=force_refresh)
                market_snap = fetcher.get_market_valuation_snapshot(force_refresh=force_refresh)
                peers = fetcher.get_peers(sid, meta["industry_category"])
                hist_pe = fetcher.get_historical_pe_series(sid, years=4, force_refresh=force_refresh)

                st.session_state["fund_bundle"] = analyze_stock_bundle(
                    stock_meta=meta,
                    latest_price_info=price_info,
                    raw_monthly_rev=raw_rev,
                    raw_financials=raw_fin,
                    peers=peers,
                    market_val=market_snap.get(sid),
                    hist_pe_rows=hist_pe,
                )
                st.session_state.pop("fund_ai_report", None)
                st.session_state.pop("fund_news_bundle", None)
                st.session_state.pop("fund_tdcc_raw", None)
            except Exception as exc:
                st.error(f"深度基本面資料抓取失敗：{exc}")
                return

    bundle: Optional[Dict[str, Any]] = st.session_state.get("fund_bundle")
    if not bundle:
        st.info("👆 請輸入股票代號或名稱點選「🔍 深度分析」，或在「全市場選股／個股即時健檢」卡片中點擊「🔬 深度基本面與集保」即可查看。")
        return

    meta = bundle["meta"]
    val = bundle["valuation"]
    price = bundle["price"]

    st.markdown(
        f"#### 📌 {meta['stock_id']} {meta['stock_name']}　"
        f"`{meta['industry_category']}` ｜ 最新收盤：**{price.get('close')} 元**（{price.get('date')}）"
    )

    # 3 個核心子分頁
    sub1, sub2, sub3 = st.tabs([
        "📊 總覽與估值",
        "🎯 集保籌碼（動態門檻）",
        "✨ AI 診斷與訂單能見度",
    ])

    # ==========================================================
    # 子分頁一：📊 總覽與估值
    # ==========================================================
    with sub1:
        st.info(f"**系統自動推薦估值模型：{val['recommended_model']}**\n\n{val['model_reason']}")

        m1, m2, m3, m4 = st.columns(4)
        m1.metric("最新股價", f"{val['latest_price']} 元" if val["latest_price"] else "-")
        m2.metric(
            f"{val['current_year']} 推估全年 EPS (基準)",
            f"{val['base_eps']} 元" if val["base_eps"] else "-",
            delta=f"{val['eps_yoy_growth_pct']:+.1f}% YoY" if val["eps_yoy_growth_pct"] is not None else None,
        )
        m3.metric(
            "預估本益比 (Forward P/E)",
            f"{val['forward_pe']}x" if val["forward_pe"] else "-",
            delta=f"同業中位 {val['peer_median_pe']}x" if val["peer_median_pe"] else None,
            delta_color="off",
        )
        m4.metric(
            "PEG / P/B",
            f"{val['peg'] or '-'} / {val['current_pb'] or '-'}x",
            delta=f"殖利率 {val['current_yield']}%" if val["current_yield"] else None,
            delta_color="off",
        )

        with st.expander("📐 全年 EPS 三模型推估明細與合理價區間", expanded=True):
            st.markdown(
                f"- **全年 EPS 區間**：保守 `{val['conservative_eps']}` 元 ／ 基準 `{val['base_eps']}` 元 ／ 樂觀 `{val['optimistic_eps']}` 元"
                f"（已公布前 {val['reported_quarters']} 季累計 `{val['cum_eps_now']}` 元）\n"
                f"- **三模型對照**：① 歷史季節性權重法 `{val['seasonal_eps']}` 元（同期平均佔比 {val['seasonal_weight']}%）｜"
                f"② 最新月營收即時推估 `{val['nowcast_eps']}` 元｜③ 近四季滾動 TTM `{val['ttm_eps']}` 元\n"
                + (f"- **月營收即時備註**：{val['nowcast_note']}\n" if val.get("nowcast_note") else "")
                + (
                    f"- **同業中位數本益比合理價（{val['peer_count']} 家同業）**：`{val['peer_price_band'][0]}` ～ **`{val['peer_price_band'][1]}`（合理）** ～ `{val['peer_price_band'][2]}` 元\n"
                    if val.get("peer_price_band")
                    else ""
                )
                + (
                    f"- **個股近 4 年歷史本益比合理價（{val['hist_pe_band']}x）**：`{val['hist_price_band'][0]}` ～ **`{val['hist_price_band'][1]}`（中位）** ～ `{val['hist_price_band'][2]}` 元"
                    if val.get("hist_price_band")
                    else ""
                )
            )

        st.subheader("第一層：Python 客觀跨報表領先指標診斷")
        badge_map = {"green": "🟢", "yellow": "🟡", "red": "🔴", "info": "🔵"}
        for d in bundle.get("diagnostics", []):
            icon = badge_map.get(d["status"], "⚪")
            st.markdown(f"**{icon} {d['category']}**　`{d['metric']}`  \n{d['explanation']}")

        with st.expander("📑 展開月營收與近 3 年財務報表明細（損益／資產負債／現金流量）", expanded=False):
            stmt_choice = st.radio(
                "選擇報表",
                ["月營收", "損益表(季)", "損益表(年)", "資產負債表", "現金流量表"],
                horizontal=True,
                key="fund_stmt_radio",
            )
            if stmt_choice == "月營收":
                rev_df = bundle.get("monthly_revenue")
                if rev_df is not None and not rev_df.empty:
                    disp_cols = [c for c in ["月份", "營收(千元)", "月增率(%)", "年增率(%)", "累計營收(千元)", "累計年增率(%)"] if c in rev_df.columns]
                    st.dataframe(_format_statement_df(rev_df[disp_cols], pct_cols={"月增率(%)", "年增率(%)", "累計年增率(%)"}), use_container_width=True, hide_index=True)
                else:
                    st.caption("查無月營收資料。")
            elif stmt_choice == "損益表(季)":
                st.dataframe(_format_statement_df(bundle.get("income_q_compact")), use_container_width=True, hide_index=True)
            elif stmt_choice == "損益表(年)":
                st.dataframe(_format_statement_df(bundle.get("income_y_compact")), use_container_width=True, hide_index=True)
            elif stmt_choice == "資產負債表":
                st.dataframe(_format_statement_df(bundle.get("balance_q_compact")), use_container_width=True, hide_index=True)
            else:
                st.dataframe(_format_statement_df(bundle.get("cashflow_q_compact")), use_container_width=True, hide_index=True)

    # ==========================================================
    # 子分頁二：🎯 集保籌碼（動態門檻）
    # ==========================================================
    with sub2:
        st.caption("資料來源：臺灣集中保管結算所（直連官網＋90 天週快取；切換大戶門檻直接以記憶體 0 秒重繪）。")
        c_wk, c_th, c_go = st.columns([1.3, 1.5, 1.8])
        with c_wk:
            tdcc_weeks = st.radio(
                "歷史週數",
                [12, 24],
                index=0,
                horizontal=True,
                format_func=lambda w: f"近 {w} 週",
                key="fund_tdcc_weeks",
            )
        with c_th:
            whale_opt = st.selectbox("大戶門檻（可手動覆寫）", MANUAL_WHALE_OPTIONS, index=0, key="fund_whale_opt")
        with c_go:
            st.write("")
            load_tdcc = st.button("📥 載入集保籌碼流向圖", type="primary", use_container_width=True, key="btn_fund_tdcc")

        cached_tdcc = cache.get(f"tdcc_bundle:{meta['stock_id']}:{tdcc_weeks}")
        if load_tdcc:
            prog = st.progress(0.0, text=f"正在抓取 {meta['stock_id']} 近 {tdcc_weeks} 週集保資料...")

            def _on_prog(done: int, total: int) -> None:
                prog.progress(done / max(total, 1), text=f"正在抓取集保歷史週資料 ({done}/{total} 週)...")

            raw_tdcc = fetcher.get_tdcc_dispersion(
                meta["stock_id"], weeks=tdcc_weeks, force_refresh=force_refresh, progress_cb=_on_prog
            )
            prog.empty()
            st.session_state["fund_tdcc_raw"] = raw_tdcc
        elif "fund_tdcc_raw" not in st.session_state and cached_tdcc:
            st.session_state["fund_tdcc_raw"] = cached_tdcc

        raw_tdcc_mem = st.session_state.get("fund_tdcc_raw")
        tdcc_res = (
            analyze_tdcc_dispersion(
                raw_tdcc_mem,
                price=price.get("close"),
                manual_whale_level=parse_manual_whale_option(whale_opt),
            )
            if raw_tdcc_mem
            else None
        )

        if tdcc_res and tdcc_res.get("has_data"):
            s = tdcc_res["summary"]
            sig_icon = {"green": "🟢", "yellow": "🟡", "red": "🔴", "info": "🔵"}.get(s["signal_status"], "⚪")
            st.info(
                f"**{sig_icon} {s['signal_title']}**（基準日 `{s['latest_date']}`｜{s['weeks_count']} 週）\n\n"
                f"**【{s['mode_tag']}】** 股價 `{s['price_used']}` 元、總發行 `{s['total_lots_wan']:.1f}` 萬張 → "
                f"**{s['whale_label']}**（門檻約 `{s['whale_value_m']:.0f}` 百萬）／ **{s['mid_label']}** ／ **{s['retail_label']}**\n\n"
                f"{s['signal_desc']}"
            )

            # 封閉三結構 KPI（大戶 + 中實戶 + 散戶 = 100%）
            k1, k2, k3 = st.columns(3)
            k1.metric(f"🔴 {s['whale_label']}", f"{s['whale_pct']:.2f}%", delta=f"{s['d_whale_1w']:+.2f}% ({s['whale_people']:,}人)")
            k2.metric(f"🟠 {s['mid_label']}", f"{s['mid_pct']:.2f}%", delta=f"{s['d_mid_1w']:+.2f}% ({s['mid_people']:,}人)", delta_color="off")
            k3.metric(f"🔵 {s['retail_label']}", f"{s['retail_pct']:.2f}%", delta=f"{s['d_retail_1w']:+.2f}% ({s['retail_people']:,}人)", delta_color="inverse")

            # 防假訊號 KPI
            v1, v2 = st.columns(2)
            v1.metric("👥 總股東人數（驗證指標）", f"{s['total_people']:,} 人", delta=f"{s['d_people_1w']:+,} 人 (週)", delta_color="inverse")
            v2.metric("📦 平均每戶持股張數（消除跨級距假訊號）", f"{s['avg_lots']:.2f} 張/戶", delta=f"{s['d_avg_lots_1w']:+.2f} 張 (週)")

            trend_df = tdcc_res["trend_df"].copy()
            if len(trend_df) >= 2:
                full_tooltips = [
                    alt.Tooltip("日期:N", title="基準日"),
                    alt.Tooltip("大戶比例(%):Q", title=f"{s['whale_label']} %", format=".2f"),
                    alt.Tooltip("大戶週增減(%):Q", title="大戶週增減(%)", format="+.2f"),
                    alt.Tooltip("大戶人數:Q", title="大戶人數", format=","),
                    alt.Tooltip("中實戶比例(%):Q", title=f"{s['mid_label']} %", format=".2f"),
                    alt.Tooltip("散戶比例(%):Q", title=f"{s['retail_label']} %", format=".2f"),
                    alt.Tooltip("散戶人數:Q", title="散戶人數", format=","),
                    alt.Tooltip("總股東人數:Q", title="總股東人數", format=","),
                    alt.Tooltip("平均每戶持股(張):Q", title="平均每戶(張)", format=".2f"),
                ]

                # 圖 ① 大戶 vs. 散戶雙軸折線圖（圖例置頂、獨立縮放）
                st.subheader(f"① {s['whale_label']} vs. {s['retail_label']} 雙軸走勢（紅升藍降＝籌碼集中）")
                base1 = alt.Chart(trend_df).encode(x=alt.X("日期:N", sort=None, title="集保基準日"))
                line_w = base1.mark_line(point=alt.OverlayMarkDef(size=55), strokeWidth=2.5).encode(
                    y=alt.Y("大戶比例(%):Q", scale=alt.Scale(zero=False), axis=alt.Axis(title=f"{s['whale_label']} (%)", titleColor="#E53935")),
                    color=alt.datum(s["whale_label"]),
                    tooltip=full_tooltips,
                )
                line_r = base1.mark_line(point=alt.OverlayMarkDef(size=55), strokeWidth=2.2, strokeDash=[5, 3]).encode(
                    y=alt.Y("散戶比例(%):Q", scale=alt.Scale(zero=False), axis=alt.Axis(title=f"{s['retail_label']} (%)", titleColor="#1E88E5")),
                    color=alt.datum(s["retail_label"]),
                    tooltip=full_tooltips,
                )
                chart1 = (
                    alt.layer(line_w, line_r)
                    .resolve_scale(y="independent")
                    .encode(
                        color=alt.Color(
                            scale=alt.Scale(domain=[s["whale_label"], s["retail_label"]], range=["#E53935", "#1E88E5"]),
                            legend=alt.Legend(orient="top", title=None),
                        )
                    )
                    .properties(height=275)
                )
                st.altair_chart(chart1, use_container_width=True)

                # 圖 ② 大戶每週增減柱狀圖
                st.subheader(f"② {s['whale_label']}「每週增減」柱狀圖（紅柱加碼｜綠柱減碼）")
                bar_chart = (
                    alt.Chart(trend_df)
                    .mark_bar()
                    .encode(
                        x=alt.X("日期:N", sort=None, title="集保基準日"),
                        y=alt.Y("大戶週增減(%):Q", title="每週增減 (%)"),
                        color=alt.condition(alt.datum["大戶週增減(%)"] >= 0, alt.value("#E53935"), alt.value("#2E7D32")),
                        tooltip=full_tooltips,
                    )
                    .properties(height=205)
                )
                st.altair_chart(bar_chart, use_container_width=True)

                # 圖 ③ 消除跨級距假訊號驗證圖
                st.subheader("③ 消除跨級距假訊號：平均每戶持股張數 vs. 總股東人數")
                base3 = alt.Chart(trend_df).encode(x=alt.X("日期:N", sort=None, title="集保基準日"))
                line_avg = base3.mark_line(point=alt.OverlayMarkDef(size=55), strokeWidth=2.5).encode(
                    y=alt.Y("平均每戶持股(張):Q", scale=alt.Scale(zero=False), axis=alt.Axis(title="平均每戶持股 (張/戶)", titleColor="#FB8C00")),
                    color=alt.datum("平均每戶持股(張)"),
                    tooltip=full_tooltips,
                )
                line_tot = base3.mark_line(point=alt.OverlayMarkDef(size=55), strokeWidth=2.2).encode(
                    y=alt.Y("總股東人數:Q", scale=alt.Scale(zero=False), axis=alt.Axis(title="總股東人數 (人)", titleColor="#26A69A")),
                    color=alt.datum("總股東人數"),
                    tooltip=full_tooltips,
                )
                chart3 = (
                    alt.layer(line_avg, line_tot)
                    .resolve_scale(y="independent")
                    .encode(
                        color=alt.Color(
                            scale=alt.Scale(domain=["平均每戶持股(張)", "總股東人數"], range=["#FB8C00", "#26A69A"]),
                            legend=alt.Legend(orient="top", title=None),
                        )
                    )
                    .properties(height=255)
                )
                st.altair_chart(chart3, use_container_width=True)

                # 封閉三結構 100% 堆疊長條圖
                with st.expander("📊 籌碼封閉三結構（大戶＋中實戶＋散戶 = 100%）堆疊長條圖", expanded=True):
                    melt_3 = trend_df.melt(
                        id_vars=["日期"],
                        value_vars=["大戶比例(%)", "中實戶比例(%)", "散戶比例(%)"],
                        var_name="族群",
                        value_name="比例(%)",
                    )
                    stack_chart = (
                        alt.Chart(melt_3)
                        .mark_bar()
                        .encode(
                            x=alt.X("日期:N", sort=None, title="集保基準日"),
                            y=alt.Y("比例(%):Q", stack="normalize", title="籌碼結構比例 (100%)"),
                            color=alt.Color(
                                "族群:N",
                                scale=alt.Scale(
                                    domain=["大戶比例(%)", "中實戶比例(%)", "散戶比例(%)"],
                                    range=["#E53935", "#FB8C00", "#1E88E5"],
                                ),
                                legend=alt.Legend(orient="top", title=None),
                            ),
                            tooltip=["日期", "族群", alt.Tooltip("比例(%):Q", format=".2f")],
                        )
                        .properties(height=220)
                    )
                    st.altair_chart(stack_chart, use_container_width=True)
        elif load_tdcc:
            st.warning(f"暫時無法取得 {meta['stock_id']} 的集保資料，請稍後再試或前往 [集保結算所官網]({TDCC_QRY_URL}) 查詢。")
        else:
            st.markdown(
                "點擊上方 **「📥 載入集保籌碼流向圖」** 即可依股價與總發行張數動態計算專屬大戶／散戶門檻並繪製籌碼流向圖。"
            )

    # ==========================================================
    # 子分頁三：✨ AI 診斷與訂單能見度
    # ==========================================================
    with sub3:
        st.caption("採手動按鈕觸發（平常查股 0 Token 消耗）；自動整合第一層燈號＋TWSE/TPEx 重訊＋Google News RSS，遇尖峰自動切換免費備援模型。")
        pdf_file = st.file_uploader("選填：上傳最新法說會簡報 PDF（上限擷取 6,000 字）", type=["pdf"], key="fund_pdf_uploader")
        pdf_text = ""
        if pdf_file is not None:
            pdf_text = TaiwanStockDataFetcher.extract_pdf_text(pdf_file.read())
            if pdf_text:
                st.success(f"已擷取法說會 PDF 文字（{len(pdf_text)} 字）")
            else:
                st.warning("無法從此 PDF 擷取文字（可能為純圖片掃描檔），將改以公開重訊與新聞分析。")

        if st.button("✨ 啟動 AI 跨報表解讀與訂單能見度分析", type="primary", use_container_width=True, key="btn_fund_ai"):
            with st.spinner("正在抓取最新重訊、法說新聞並呼叫 Gemini AI 撰寫深度解讀..."):
                news = fetcher.get_news_and_announcements(meta["stock_id"], meta["stock_name"], force_refresh=force_refresh)
                st.session_state["fund_news_bundle"] = news
                analyst = GeminiStockAnalyst(
                    api_key=cfg["gemini_api_key"],
                    model=cfg["gemini_model"],
                    cache=cache,
                )
                st.session_state["fund_ai_report"] = analyst.generate_report(
                    bundle, news, extra_conference_text=pdf_text, force_refresh=force_refresh
                )

        if "fund_ai_report" in st.session_state:
            st.markdown(st.session_state["fund_ai_report"])

        news_bundle = st.session_state.get("fund_news_bundle")
        if news_bundle:
            with st.expander("📰 近期法說／訂單相關新聞與官方查證連結（可點擊開啟）", expanded=True):
                for lbl, url in news_bundle.get("official_links", {}).items():
                    st.markdown(f"- 🔗 [{lbl}]({url})")
                st.markdown("**近期新聞（Google News RSS）**")
                for n in news_bundle.get("news", [])[:10]:
                    st.markdown(f"- [{n['title']}]({n['link']})（{n['source']}）")
        else:
            sid = meta["stock_id"]
            st.markdown(
                f"**官方免費查證連結**："
                f"[集保戶股權分散表]({TDCC_QRY_URL}) ｜ "
                f"[產業價值鏈資訊平台](https://ic.tpex.org.tw/company_chain.php?stk_code={sid}) ｜ "
                f"[IR 法說會查詢](https://irengage.taiwanindex.com.tw/conferenceList) ｜ "
                f"[TWSE WebPro 法說影音](https://webpro.twse.com.tw/WebPortal/vod/101/?categoryId=148)"
            )
