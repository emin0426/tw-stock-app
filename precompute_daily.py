# -*- coding: utf-8 -*-
"""
每日 15:30 自動預抓選股快取腳本 (搭配 GitHub Actions 排程執行)
功能：每天週一至週五台灣時間 15:35 自動掃描「熱門權值股、上市股、上櫃股、興櫃股」並補齊三大法人籌碼成本，
     將結果輸出為 daily_cache/<mode>.json 供手機網頁版 app.py 0.1 秒極速秒載，完全避免多人使用造成卡頓或限流！
"""

import os
import json
import time
import smtplib
from email.message import EmailMessage
from datetime import datetime, timezone, timedelta

# 為了讓此獨立腳本可直接複用 app.py 內的運算邏輯，先建立一個輕量假 streamlit 模組以略過 UI 執行
import sys
import types


class _DummyCtx:
    def __enter__(self): return self
    def __exit__(self, *args): pass


class _DummySt(types.ModuleType):
    secrets = {}
    def __enter__(self): return self
    def __exit__(self, *args): pass
    session_state = {}
    query_params = {}
    sidebar = _DummyCtx()
    def selectbox(self, *a, **k): return a[1][0] if len(a) > 1 and a[1] else ""
    def checkbox(self, *a, **k): return k.get("value", False)
    def file_uploader(self, *a, **k): return None
    def progress(self, *a, **k): return _DummyCtx()
    def dataframe(self, *a, **k): pass
    def toast(self, *a, **k): pass
    def set_page_config(self, *a, **k): pass
    def markdown(self, *a, **k): pass
    def title(self, *a, **k): pass
    def info(self, *a, **k): pass
    def success(self, *a, **k): pass
    def warning(self, *a, **k): pass
    def error(self, *a, **k): pass
    def caption(self, *a, **k): pass
    def subheader(self, *a, **k): pass
    def write(self, *a, **k): pass
    def altair_chart(self, *a, **k): pass
    def rerun(self, *a, **k): pass
    def stop(self): raise SystemExit(0)
    def cache_data(self, *a, **k):
        def _deco(fn): return fn
        return _deco
    def expander(self, *a, **k): return _DummyCtx()
    def form(self, *a, **k): return _DummyCtx()
    def form_submit_button(self, *a, **k): return False
    def columns(self, n):
        cnt = len(n) if isinstance(n, (list, tuple)) else int(n)
        return [self] * cnt
    def number_input(self, *a, **k): return k.get("value", 0)
    def tabs(self, names): return [_DummyCtx() for _ in names]
    def text_input(self, *a, **k): return ""
    def button(self, *a, **k): return False
    def radio(self, *a, **k): return "top"
    def download_button(self, *a, **k): pass
    def spinner(self, *a, **k): return _DummyCtx()
    def metric(self, *a, **k): pass
    def __getattr__(self, name):
        return lambda *a, **k: None


sys.modules["streamlit"] = _DummySt("streamlit")

import yfinance as yf
import pandas as pd
import app as core


def run_precompute():
    now_tw = datetime.now(timezone(timedelta(hours=8)))
    print(f"🚀 開始執行每日 15:30 主動預抓選股快取（台灣時間：{now_tw.strftime('%Y-%m-%d %H:%M')}）")

    _, _, period_key, _ = core.get_market_data_cutoff_info()
    effective_date = core.get_effective_trading_date_str(period_key)
    print(f"📅 偵測到最新有效收盤資料日期：{effective_date}")

    cache_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "daily_cache")
    os.makedirs(cache_dir, exist_ok=True)

    for mode in ("top", "twse", "tpex", "emerging"):
        t0 = time.time()
        min_amt = 500.0 if mode == "emerging" else 2000.0
        scan_params = {
            "fast_len": 12, "slow_len": 26, "sig_len": 9, "macd_tolerance": 3,
            "bb_len": 20, "bb_k": 2.0, "max_pre_bw": 15.0,
            "ma_len": 20, "ma_up_bars": 1, "max_bias20": 8.0,
            "min_amount_wan": min_amt, "vol_ratio": 1.5, "upper_shadow_ratio": 0.5,
        }

        print(f"\n--- 正在預抓【{core.MODE_LABELS[mode]}】(最低成交額 {min_amt} 萬元) ---")
        pkg = core.run_shared_market_scan_cached(mode, period_key, tuple(sorted(scan_params.items())))

        # 清理不可序列化或過大的內部欄位，保留所有畫面與 Excel 所需欄位
        def _clean_rows(rows):
            cleaned = []
            for r in rows:
                c = {k: v for k, v in r.items() if k not in ("_recent_20_prices", "_exchange")}
                cleaned.append(c)
            return cleaned

        out_payload = {
            "mode": mode,
            "data_date": pkg.get("data_date") or effective_date,
            "generated_at": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M"),
            "valid_cnt": pkg["valid_cnt"],
            "total": pkg["total"],
            "full_sorted": _clean_rows(pkg["full_sorted"]),
            "near_top": _clean_rows(pkg["near_top"]),
            "source": "daily_precomputed",
        }

        out_path = os.path.join(cache_dir, f"{mode}.json")
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(out_payload, f, ensure_ascii=False, indent=2)

        print(
            f"✅ 【{core.MODE_LABELS[mode]}】預抓完成（耗時 {time.time()-t0:.1f} 秒）："
            f"完全符合 {len(out_payload['full_sorted'])} 檔，準突破 {len(out_payload['near_top'])} 檔 -> 已存至 daily_cache/{mode}.json"
        )

    # 同步維護近 30 天曾上榜股票之連續價量歷史檔 (daily_cache/watchlist_history.json)
    # 讓深色 PWA 自選股即使幾天後不在當日選股榜上，也能天天看到最新股價與成交量變化！
    hist_path = os.path.join(cache_dir, "watchlist_history.json")
    hist_map = {}
    if os.path.exists(hist_path):
        try:
            with open(hist_path, "r", encoding="utf-8") as f:
                hist_map = json.load(f)
        except Exception:
            hist_map = {}

    # 收集今日所有上榜標的（含既有的歷史追蹤代號，保留最多 120 檔避免檔案過大）
    def _strip_internal(row_dict):
        return {k: v for k, v in row_dict.items() if k not in ("_recent_20_prices", "_exchange", "_chart_30d")}

    tracked_syms = {}
    for m_key in ("top", "twse", "tpex", "emerging"):
        mp = os.path.join(cache_dir, f"{m_key}.json")
        if os.path.exists(mp):
            with open(mp, "r", encoding="utf-8") as f:
                m_pkg = json.load(f)
            for row in m_pkg.get("full_sorted", []) + m_pkg.get("near_top", []):
                code = row["股票代碼"]
                m_lbl = row.get("市場別", "上市股")
                suf = ".TW" if "上市" in m_lbl else ".TWO"
                tracked_syms[code] = (f"{code}{suf}", row["股票名稱"], m_lbl, row.get("_chart_30d"), _strip_internal(row))

    # 自動修復先前上櫃股代號尾端誤留 "O" (如 5478O -> 5478) 的舊追蹤紀錄
    cleaned_hist = {}
    for old_code, old_entry in list(hist_map.items()):
        fixed_code = old_code[:-1] if (len(old_code) == 5 and old_code.endswith("O") and old_code[:-1].isdigit()) else old_code
        old_sym = old_entry.get("yf_sym", f"{fixed_code}.TWO" if fixed_code != old_code else f"{fixed_code}.TW")
        if old_sym.startswith(old_code) and fixed_code != old_code:
            old_sym = f"{fixed_code}.TWO"
        old_entry["yf_sym"] = old_sym
        if fixed_code not in cleaned_hist:
            cleaned_hist[fixed_code] = old_entry
    hist_map = cleaned_hist

    for old_code, old_entry in list(hist_map.items()):
        if old_code not in tracked_syms and len(tracked_syms) < 120:
            sym = old_entry.get("yf_sym", f"{old_code}.TW")
            m_lbl = old_entry.get("market") or ("上市股" if sym.endswith(".TW") else "上櫃股")
            tracked_syms[old_code] = (sym, old_entry.get("name", ""), m_lbl, None, None)

    need_fetch = [(code, info[0], info[1], info[2]) for code, info in tracked_syms.items() if info[3] is None]
    for code, (sym, nm, m_lbl, chart_d, latest_r) in tracked_syms.items():
        if chart_d:
            hist_map[code] = {
                "yf_sym": sym,
                "name": nm,
                "market": m_lbl,
                "updated": effective_date,
                "chart": chart_d,
                "latest_row": latest_r,
            }

    if need_fetch:
        print(f"\n📈 正在更新 {len(need_fetch)} 檔歷史自選追蹤股之最新價量走勢＋完整當日籌碼健檢報告...")
        syms_to_dl = [x[1] for x in need_fetch]
        eval_params = {
            "fast_len": 12, "slow_len": 26, "sig_len": 9, "macd_tolerance": 3,
            "bb_len": 20, "bb_k": 2.0, "max_pre_bw": 15.0,
            "ma_len": 20, "ma_up_bars": 1, "max_bias20": 8.0,
            "min_amount_wan": 2000.0, "vol_ratio": 1.5, "upper_shadow_ratio": 0.5,
        }
        reeval_rows = []
        try:
            dl_data = yf.download(tickers=syms_to_dl, period="5mo", interval="1d", group_by="ticker", auto_adjust=False, threads=True, progress=False)
            for code, sym, nm, m_lbl in need_fetch:
                try:
                    sub = dl_data if len(syms_to_dl) == 1 else dl_data[sym]
                    if sub is None or sub.dropna(how="all").empty:
                        continue
                    sub = sub.dropna(subset=["Open", "High", "Low", "Close", "Volume"]).copy()
                    sub = sub[sub["Volume"] > 0]
                    if len(sub) < 5:
                        continue
                    c_s = pd.Series(sub["Close"].squeeze()).astype(float)
                    o_s = pd.Series(sub["Open"].squeeze()).astype(float)
                    v_s = pd.Series(sub["Volume"].squeeze()).astype(float) / 1000.0
                    ma20_s = c_s.rolling(20).mean()
                    vma5_s = v_s.rolling(5).mean()
                    n_p = min(30, len(sub))
                    chart_obj = {
                        "dates": [dt.strftime("%Y-%m-%d") if hasattr(dt, "strftime") else str(dt)[:10] for dt in sub.index[-n_p:]],
                        "close": [round(float(x), 2) for x in c_s.iloc[-n_p:]],
                        "ma20": [round(float(x), 2) if not pd.isna(x) else None for x in ma20_s.iloc[-n_p:]],
                        "vol": [int(round(float(x))) for x in v_s.iloc[-n_p:]],
                        "vol_ma5": [int(round(float(x))) if not pd.isna(x) else None for x in vma5_s.iloc[-n_p:]],
                        "up": [bool(float(c) >= float(o)) for c, o in zip(c_s.iloc[-n_p:], o_s.iloc[-n_p:])],
                    }
                    hist_map[code] = {
                        "yf_sym": sym,
                        "name": nm,
                        "market": m_lbl,
                        "updated": effective_date,
                        "chart": chart_obj,
                    }

                    # 同步重算今日完整四條件、VWAP、POC 與深度文字拆解（達標指標優勢、關鍵缺口、實戰策略）
                    p_use = dict(eval_params)
                    if "興櫃" in m_lbl:
                        p_use["min_amount_wan"] = 500.0
                    _, res = core.evaluate_single_stock(sub, p_use, force_report=True)
                    if res:
                        row_obj = {"股票代碼": code, "股票名稱": nm, "市場別": m_lbl}
                        row_obj.update(res)
                        reeval_rows.append(row_obj)
                except Exception:
                    continue

            # 一次補齊最新三大法人買賣超、法人20日成本、個股資券變化與日週轉率
            if reeval_rows:
                core.enrich_rows_with_insti(reeval_rows)
                for r_obj in reeval_rows:
                    c_code = r_obj["股票代碼"]
                    if c_code in hist_map:
                        hist_map[c_code]["latest_row"] = _strip_internal(r_obj)
                print(f"✅ 已為 {len(reeval_rows)} 檔歷史自選追蹤股重算最新當日健檢報告與法人／資券成本！")
        except Exception as ex:
            print(f"⚠️ 更新歷史追蹤檔時發生異常：{ex}")

    with open(hist_path, "w", encoding="utf-8") as f:
        json.dump(hist_map, f, ensure_ascii=False)
    print(f"✅ 已同步更新 daily_cache/watchlist_history.json（共追蹤 {len(hist_map)} 檔）！")
    # 同步抓取大盤資券變化並輸出 daily_cache/market_margin.json 供手機深色 PWA 讀取
    mkt_margin = None
    try:
        mkt_margin = core.get_market_margin_analysis_cached(period_key)
        mkt_margin["generated_at"] = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
        mm_path = os.path.join(cache_dir, "market_margin.json")
        with open(mm_path, "w", encoding="utf-8") as f:
            json.dump(mkt_margin, f, ensure_ascii=False, indent=2)
        print(f"✅ 已同步更新 daily_cache/market_margin.json（{mkt_margin.get('signal_badge', '')}）！")
    except Exception as ex:
        print(f"⚠️ 產生 market_margin.json 發生異常：{ex}")

    # 自動寄送精簡選股快取摘要至 Gmail（供 Gemini @tw-stock-analyst 技能直接讀取）
    send_daily_cache_email(effective_date, cache_dir, mkt_margin)

    print("\n🎉 所有市場每日預抓快取已完成！")


def _format_stock_line(r):
    code = r.get("股票代碼", "")
    name = r.get("股票名稱", "")
    close_p = r.get("收盤價", "-")
    chg = r.get("單日漲幅(%)", 0)
    bias = r.get("距20MA乖離(%)", "-")
    v_ratio = r.get("量能倍數", "-")
    vwap = r.get("20日VWAP資金成本", "-")
    insti_cost = r.get("法人20日買超成本", "-")
    insti_5d = r.get("近5日法人合計(張)", "-")
    margin_sig = r.get("資券籌碼訊號", "待同步")
    dr = r.get("_deep_report") or {}
    badge = dr.get("rating_badge", "")
    try:
        chg_s = f"{float(chg):+.2f}%"
    except Exception:
        chg_s = str(chg)
    return (
        f"- {code} {name}｜收盤 {close_p} ({chg_s})｜20MA乖離 {bias}%｜量倍 {v_ratio}x｜"
        f"20日VWAP {vwap}｜法人20日成本 {insti_cost} (5日 {insti_5d}張)｜資券：{margin_sig}"
        + (f"｜{badge}" if badge else "")
    )


def send_daily_cache_email(effective_date: str, cache_dir: str, mkt_margin=None):
    gmail_user = (os.environ.get("GMAIL_USER") or "").strip()
    gmail_pw = (os.environ.get("GMAIL_APP_PASSWORD") or "").replace(" ", "").strip()
    if not gmail_user or not gmail_pw:
        print("ℹ️ 未設定 GMAIL_USER / GMAIL_APP_PASSWORD，略過 Gmail 選股快取寄信。")
        return False

    now_str = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    lines = [
        f"資料日期：{effective_date}",
        f"產出時間：{now_str} (台灣時間)",
        "",
    ]
    if isinstance(mkt_margin, dict) and mkt_margin.get("available"):
        lines.extend([
            "【大盤資券體質】",
            f"- 燈號：{mkt_margin.get('signal_badge', '')}",
            f"- 加權指數 ({mkt_margin.get('taiex_date', '')})：{mkt_margin.get('taiex_close', '-')} (單日 {mkt_margin.get('taiex_chg_1d', 0):+.2f}% / 近5日 {mkt_margin.get('taiex_chg_5d', 0):+.2f}% / 距20MA {mkt_margin.get('taiex_bias_20ma', 0):+.2f}%)",
            f"- 上市融資 ({mkt_margin.get('margin_date', '')})：{mkt_margin.get('curr_amt_yi', '-')} 億 (單日 {mkt_margin.get('chg_1d_yi', 0):+.2f} 億 / 近5日 {mkt_margin.get('chg_5d_yi', 0):+.2f} 億)",
            f"- 解讀：{mkt_margin.get('summary_text', '')}",
            "",
        ])

    for mode in ("top", "twse", "tpex", "emerging"):
        mp = os.path.join(cache_dir, f"{mode}.json")
        if not os.path.exists(mp):
            continue
        try:
            with open(mp, "r", encoding="utf-8") as f:
                pkg = json.load(f)
        except Exception:
            continue
        title = core.MODE_LABELS.get(mode, mode)
        full_rows = pkg.get("full_sorted", [])
        near_rows = pkg.get("near_top", [])
        lines.append(f"=== 【{title}】資料日 {pkg.get('data_date', effective_date)}｜完全符合 {len(full_rows)} 檔｜準突破 {len(near_rows)} 檔 ===")
        lines.append("▶ 4 項條件完全符合：")
        if full_rows:
            for r in full_rows:
                lines.append(_format_stock_line(r))
        else:
            lines.append("- （無）")
        lines.append("▶ 準突破觀察名單（前 15 檔）：")
        if near_rows:
            for r in near_rows[:15]:
                lines.append(_format_stock_line(r))
        else:
            lines.append("- （無）")
        lines.append("")

    msg = EmailMessage()
    msg["Subject"] = f"[台股選股快取] {effective_date} 每日選股名單"
    msg["From"] = gmail_user
    msg["To"] = gmail_user
    msg.set_content("\n".join(lines), charset="utf-8")

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as smtp:
            smtp.login(gmail_user, gmail_pw)
            smtp.send_message(msg)
        print(f"📧 已成功寄送 Gmail 選股快取摘要：{msg['Subject']}")
        return True
    except Exception as ex:
        print(f"⚠️ Gmail 選股快取寄信失敗（不影響快取存檔）：{ex}")
        return False


if __name__ == "__main__":
    run_precompute()