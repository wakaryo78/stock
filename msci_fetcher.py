#!/usr/bin/env python3
"""
MSCI Japan Standard Index リバランスモニター — データ取得スクリプト

yfinanceを使用して追加候補・除外候補銘柄の株価・時価総額・ADTVを取得し、
FIF調整時価総額の計算とパッシブフローインパクトを推定する。

Task 3統合: fif_calculator.pyの分析結果をマージし、
yfinance FIF vs 推定FIF を並列表示する。

出力:
  - msci_data.json（dashboard.htmlが読込）
  - msci_data.csv（Excel用）
  - メール送信（SendGrid、オプション）

パッシブフロー前提（SMBC日興方式）:
  Standard連動 約10%、Small Cap連動 約3%
  Standard採用時: 純買い +7%（= +10% - 3%）
  Standard除外時: 純売り -7%（= -10% + 3%）
"""

import json
import csv
import os
import sys
import logging
import argparse
from datetime import datetime, timedelta
from typing import Optional

try:
    import yfinance as yf
except ImportError:
    yf = None
    print("警告: yfinanceが未インストールです。pip install yfinance を実行してください。")

# ロガー設定
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("msci_monitor.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger(__name__)

# =============================================================================
# 銘柄リスト（2026年2月QIR時点、SMBC日興予想ベース）
# =============================================================================

# 追加候補
ADDITION_CANDIDATES = [
    {"code": "1803", "name": "清水建設"},
    {"code": "4062", "name": "イビデン"},
    {"code": "5831", "name": "しずおかFG"},
    {"code": "1944", "name": "きんでん"},
    {"code": "6525", "name": "コクサイエレ"},
    {"code": "5334", "name": "特殊陶業"},
    {"code": "6506", "name": "安川電機"},
    {"code": "4004", "name": "レゾナック"},
    {"code": "2875", "name": "東洋水産"},
    {"code": "5838", "name": "楽天銀行"},
    {"code": "9501", "name": "東京電力HD"},
    {"code": "5706", "name": "三井金属"},
    {"code": "3288", "name": "オープンハウスG"},
    {"code": "1942", "name": "関電工"},
]

# 除外候補
REMOVAL_CANDIDATES = [
    {"code": "4704", "name": "トレンドマイクロ"},
    {"code": "9023", "name": "東京メトロ"},
    {"code": "9143", "name": "SGHD"},
    {"code": "4911", "name": "資生堂"},
    {"code": "6869", "name": "シスメックス"},
    {"code": "9042", "name": "阪急阪神HD"},
    {"code": "1878", "name": "大東建託"},
    {"code": "3038", "name": "神戸物産"},
    {"code": "3088", "name": "マツキヨココ"},
    {"code": "9005", "name": "東急"},
    {"code": "3092", "name": "ZOZO"},
    {"code": "5201", "name": "AGC"},
    {"code": "3064", "name": "モノタロウ"},
    {"code": "4204", "name": "積水化学"},
    {"code": "3626", "name": "TIS"},
    {"code": "4768", "name": "大塚商会"},
    {"code": "3391", "name": "ツルハHD"},
    {"code": "8951", "name": "日本ビルファンド"},
    {"code": "8729", "name": "ソニーFG"},
    {"code": "7272", "name": "ヤマハ発動機"},
]

# QIRスケジュール（2026年）
QIR_SCHEDULE = [
    {"name": "2026年2月QIR", "announce": "2026-02-12", "effective": "2026-02-27"},
    {"name": "2026年5月QIR", "announce": "2026-05-13", "effective": "2026-05-29"},
    {"name": "2026年8月QIR", "announce": "2026-08-12", "effective": "2026-08-31"},
    {"name": "2026年11月QIR", "announce": "2026-11-11", "effective": "2026-11-30"},
]

# パッシブフロー前提
PASSIVE_STANDARD_PCT = 0.10  # Standard連動パッシブ 10%
PASSIVE_SMALL_PCT = 0.03     # Small Cap連動パッシブ 3%
NET_FLOW_PCT = PASSIVE_STANDARD_PCT - PASSIVE_SMALL_PCT  # 純額 7%

# ADTV計算期間（営業日数）
ADTV_PERIOD_DAYS = 20


def to_yahoo_ticker(code: str) -> str:
    """証券コードをYahoo Financeティッカーに変換"""
    return f"{code}.T"


def fetch_stock_data(ticker_code: str, name: str) -> Optional[dict]:
    """
    yfinanceで個別銘柄のデータを取得

    Returns:
        dict: 株価、時価総額、ADTV、FIF関連データ
        None: 取得失敗時
    """
    if yf is None:
        logger.error("yfinanceが利用できません")
        return None

    yahoo_ticker = to_yahoo_ticker(ticker_code)
    try:
        ticker = yf.Ticker(yahoo_ticker)
        info = ticker.info

        # 株価
        price = info.get("currentPrice") or info.get("regularMarketPrice")
        if price is None:
            hist = ticker.history(period="5d")
            if not hist.empty:
                price = float(hist["Close"].iloc[-1])

        # 時価総額
        market_cap = info.get("marketCap")

        # 発行済株式数
        shares_outstanding = info.get("sharesOutstanding")

        # 浮動株比率（yfinanceベース）
        float_shares = info.get("floatShares")
        if float_shares and shares_outstanding:
            yf_fif = round(float_shares / shares_outstanding, 4)
        else:
            yf_fif = None

        # ADTV（20日平均出来高 × 株価）
        hist_vol = ticker.history(period="1mo")
        if not hist_vol.empty and len(hist_vol) >= ADTV_PERIOD_DAYS:
            adtv_shares = float(hist_vol["Volume"].tail(ADTV_PERIOD_DAYS).mean())
        elif not hist_vol.empty:
            adtv_shares = float(hist_vol["Volume"].mean())
        else:
            adtv_shares = 0

        adtv_value = adtv_shares * price if price else 0

        # FIF調整時価総額（yfinanceベース）
        fif_adj_market_cap = None
        if market_cap and yf_fif:
            fif_adj_market_cap = market_cap * yf_fif

        result = {
            "code": ticker_code,
            "name": name,
            "yahoo_ticker": yahoo_ticker,
            "price": price,
            "market_cap": market_cap,
            "shares_outstanding": shares_outstanding,
            "float_shares": float_shares,
            "yf_fif": yf_fif,
            "fif_adj_market_cap": fif_adj_market_cap,
            "adtv_shares": round(adtv_shares),
            "adtv_value": round(adtv_value),
            "fetch_time": datetime.now().isoformat(),
        }

        logger.info(f"取得成功: {ticker_code} {name} 株価={price} 時価総額={market_cap}")
        return result

    except Exception as e:
        logger.error(f"取得失敗: {ticker_code} {name} エラー={e}")
        return None


def calculate_flow_impact(stock_data: dict, is_addition: bool) -> dict:
    """
    パッシブフローインパクトを計算

    Args:
        stock_data: 銘柄データ
        is_addition: True=追加候補, False=除外候補

    Returns:
        フローインパクト情報を追加したdict
    """
    fif_adj_mcap = stock_data.get("fif_adj_market_cap")
    adtv_value = stock_data.get("adtv_value", 0)

    if fif_adj_mcap:
        if is_addition:
            flow_amount = fif_adj_mcap * NET_FLOW_PCT  # +7%（買い）
        else:
            flow_amount = -fif_adj_mcap * NET_FLOW_PCT  # -7%（売り）

        flow_days = abs(flow_amount) / adtv_value if adtv_value > 0 else None
        price_impact_pct = flow_days * 0.5 if flow_days else None
    else:
        flow_amount = None
        flow_days = None
        price_impact_pct = None

    stock_data["is_addition"] = is_addition
    stock_data["flow_direction"] = "買い" if is_addition else "売り"
    stock_data["net_flow_pct"] = NET_FLOW_PCT
    stock_data["estimated_flow_amount"] = round(flow_amount) if flow_amount else None
    stock_data["estimated_flow_days"] = round(flow_days, 1) if flow_days else None
    stock_data["estimated_price_impact_pct"] = (
        round(price_impact_pct, 2) if price_impact_pct else None
    )

    return stock_data


def get_next_qir() -> dict:
    """次回QIRスケジュールを取得"""
    today = datetime.now().date()
    for qir in QIR_SCHEDULE:
        effective_date = datetime.strptime(qir["effective"], "%Y-%m-%d").date()
        if effective_date >= today:
            announce_date = datetime.strptime(qir["announce"], "%Y-%m-%d").date()
            days_to_announce = (announce_date - today).days
            days_to_effective = (effective_date - today).days
            return {
                **qir,
                "days_to_announce": max(0, days_to_announce),
                "days_to_effective": max(0, days_to_effective),
            }
    return {**QIR_SCHEDULE[-1], "days_to_announce": 0, "days_to_effective": 0}


def fetch_all_candidates() -> dict:
    """全候補銘柄のデータを取得"""
    additions = []
    removals = []

    logger.info("=== 追加候補銘柄の取得開始 ===")
    for stock in ADDITION_CANDIDATES:
        data = fetch_stock_data(stock["code"], stock["name"])
        if data:
            data = calculate_flow_impact(data, is_addition=True)
            additions.append(data)

    logger.info("=== 除外候補銘柄の取得開始 ===")
    for stock in REMOVAL_CANDIDATES:
        data = fetch_stock_data(stock["code"], stock["name"])
        if data:
            data = calculate_flow_impact(data, is_addition=False)
            removals.append(data)

    # FIF調整時価総額でソート
    additions.sort(key=lambda x: x.get("fif_adj_market_cap") or 0, reverse=True)
    removals.sort(key=lambda x: x.get("fif_adj_market_cap") or float("inf"))

    next_qir = get_next_qir()

    return {
        "meta": {
            "generated_at": datetime.now().isoformat(),
            "data_source": "yfinance",
            "passive_assumption": {
                "standard_pct": PASSIVE_STANDARD_PCT,
                "small_pct": PASSIVE_SMALL_PCT,
                "net_flow_pct": NET_FLOW_PCT,
            },
            "next_qir": next_qir,
        },
        "additions": additions,
        "removals": removals,
    }


def merge_fif_analysis(data: dict, fif_results: Optional[dict] = None) -> dict:
    """
    fif_calculator.pyの分析結果をマージする（Task 3: 統合）

    fif_resultsが提供された場合、各銘柄に以下を追加:
      - estimated_fif: 四季報/EDINET分析ベースのFIF
      - fif_source: FIF推定ソース
      - shareholder_details: 株主分類の詳細
      - nikko_fif: 日興予想FIF（あれば）
      - estimated_fif_adj_market_cap: 推定FIFベースのFF時価
      - estimated_flow_amount_fif: 推定FIFベースのフロー金額
    """
    if not fif_results:
        return data

    fif_by_code = {}
    for item in fif_results.get("results", []):
        fif_by_code[item["code"]] = item

    for category_key in ["additions", "removals"]:
        is_addition = (category_key == "additions")
        for stock in data.get(category_key, []):
            code = stock["code"]
            if code not in fif_by_code:
                continue

            fif_data = fif_by_code[code]
            stock["estimated_fif"] = fif_data.get("estimated_fif")
            stock["fif_source"] = fif_data.get("source", "四季報/EDINET")
            stock["shareholder_details"] = fif_data.get("shareholders", [])
            stock["nikko_fif"] = fif_data.get("nikko_fif")
            stock["fif_legacy"] = fif_data.get("fif_legacy")
            stock["fif_new"] = fif_data.get("fif_new")
            stock["non_free_float_pct"] = fif_data.get("total_non_free_float_pct")
            stock["raw_free_float_pct"] = fif_data.get("raw_free_float_pct")
            stock["fif_notes"] = fif_data.get("notes", [])

            # 推定FIFベースのFF時価・フローを再計算
            if stock.get("market_cap") and stock.get("estimated_fif"):
                est_fif_adj = stock["market_cap"] * stock["estimated_fif"]
                stock["estimated_fif_adj_market_cap"] = est_fif_adj

                if is_addition:
                    stock["estimated_flow_amount_fif"] = round(est_fif_adj * NET_FLOW_PCT)
                else:
                    stock["estimated_flow_amount_fif"] = round(-est_fif_adj * NET_FLOW_PCT)

    return data


def save_json(data: dict, filepath: str = "msci_data.json") -> None:
    """JSON出力（dashboard.htmlが読込む形式）"""
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    logger.info(f"JSON出力完了: {filepath}")


def save_csv(data: dict, filepath: str = "msci_data.csv") -> None:
    """CSV出力（Excel用、UTF-8 BOM付き）"""
    all_stocks = []
    for stock in data.get("additions", []):
        all_stocks.append({**stock, "category": "追加候補"})
    for stock in data.get("removals", []):
        all_stocks.append({**stock, "category": "除外候補"})

    if not all_stocks:
        logger.warning("CSV出力: データなし")
        return

    columns = [
        "category", "code", "name", "price", "market_cap",
        "yf_fif", "estimated_fif", "nikko_fif",
        "fif_adj_market_cap", "estimated_fif_adj_market_cap",
        "adtv_value", "estimated_flow_amount", "estimated_flow_amount_fif",
        "estimated_flow_days", "estimated_price_impact_pct",
        "flow_direction", "fetch_time",
    ]

    with open(filepath, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for stock in all_stocks:
            writer.writerow(stock)

    logger.info(f"CSV出力完了: {filepath}")


def send_email_alert(data: dict) -> bool:
    """
    SendGridでメールアラート送信（オプション）

    環境変数:
      SENDGRID_API_KEY: APIキー
      ALERT_EMAIL_TO: 送信先
      ALERT_EMAIL_FROM: 送信元
    """
    api_key = os.environ.get("SENDGRID_API_KEY")
    email_to = os.environ.get("ALERT_EMAIL_TO")
    email_from = os.environ.get("ALERT_EMAIL_FROM")

    if not all([api_key, email_to, email_from]):
        logger.info("メール送信: 環境変数未設定のためスキップ")
        return False

    try:
        from sendgrid import SendGridAPIClient
        from sendgrid.helpers.mail import Mail, Content

        next_qir = data["meta"]["next_qir"]
        body_lines = [
            "MSCI Japan リバランスモニター レポート",
            f"生成日時: {data['meta']['generated_at']}",
            f"次回QIR: {next_qir['name']}",
            f"  発表まで: {next_qir['days_to_announce']}日",
            f"  実施まで: {next_qir['days_to_effective']}日",
            "",
            "=== 追加候補（フロー上位5銘柄） ===",
        ]

        for stock in data.get("additions", [])[:5]:
            flow = stock.get("estimated_flow_amount")
            flow_str = f"{flow:,.0f}円" if flow else "N/A"
            body_lines.append(f"  {stock['code']} {stock['name']} フロー: {flow_str}")

        body_lines.append("")
        body_lines.append("=== 除外候補（フロー上位5銘柄） ===")

        for stock in data.get("removals", [])[:5]:
            flow = stock.get("estimated_flow_amount")
            flow_str = f"{flow:,.0f}円" if flow else "N/A"
            body_lines.append(f"  {stock['code']} {stock['name']} フロー: {flow_str}")

        message = Mail(
            from_email=email_from,
            to_emails=email_to,
            subject=f"[MSCI Monitor] {next_qir['name']} レポート",
            plain_text_content=Content("text/plain", "\n".join(body_lines)),
        )

        sg = SendGridAPIClient(api_key)
        response = sg.send(message)
        logger.info(f"メール送信成功: status={response.status_code}")
        return True

    except Exception as e:
        logger.error(f"メール送信失敗: {e}")
        return False


def generate_demo_data() -> dict:
    """テスト用デモデータ"""
    additions = []
    for i, stock in enumerate(ADDITION_CANDIDATES):
        base_mcap = (20 - i) * 100_000_000_000
        yf_fif = round(0.70 + (i % 5) * 0.05, 2)
        est_fif = round(yf_fif + (-0.03 + (i % 3) * 0.02), 3)
        fif_adj = base_mcap * yf_fif
        est_fif_adj = base_mcap * est_fif
        adtv_val = base_mcap * 0.003
        flow = fif_adj * NET_FLOW_PCT
        est_flow = est_fif_adj * NET_FLOW_PCT
        price_val = round(1000 + i * 200, 0)

        additions.append({
            "code": stock["code"],
            "name": stock["name"],
            "yahoo_ticker": to_yahoo_ticker(stock["code"]),
            "price": price_val,
            "market_cap": base_mcap,
            "shares_outstanding": base_mcap // max(int(price_val), 1),
            "float_shares": int(base_mcap * yf_fif // max(int(price_val), 1)),
            "yf_fif": yf_fif,
            "estimated_fif": est_fif,
            "nikko_fif": round(yf_fif - 0.01, 3),
            "fif_source": "demo",
            "fif_adj_market_cap": fif_adj,
            "estimated_fif_adj_market_cap": est_fif_adj,
            "adtv_shares": round(adtv_val / max(int(price_val), 1)),
            "adtv_value": round(adtv_val),
            "fetch_time": datetime.now().isoformat(),
            "is_addition": True,
            "flow_direction": "買い",
            "net_flow_pct": NET_FLOW_PCT,
            "estimated_flow_amount": round(flow),
            "estimated_flow_amount_fif": round(est_flow),
            "estimated_flow_days": round(abs(flow) / adtv_val, 1) if adtv_val else None,
            "estimated_price_impact_pct": round(abs(flow) / adtv_val * 0.5, 2) if adtv_val else None,
            "shareholder_details": [
                {"name": "日本マスタートラスト信託銀行（信託口）", "ratio": 10.5, "category": "G-free", "is_free_float": True, "reason": "信託銀行（年金・投信口） → free-float"},
                {"name": "自己株式", "ratio": 3.2, "category": "D", "is_free_float": False, "reason": "自己株式 → non-free-float"},
                {"name": "日本生命保険相互会社", "ratio": 2.8 + i * 0.1, "category": "F", "is_free_float": False, "reason": "保険会社 > 2% → non-free-float（日本特有ルール）"},
            ],
        })

    removals = []
    for i, stock in enumerate(REMOVAL_CANDIDATES):
        base_mcap = (15 - i % 10) * 80_000_000_000
        yf_fif = round(0.60 + (i % 6) * 0.05, 2)
        est_fif = round(yf_fif + (-0.02 + (i % 4) * 0.015), 3)
        fif_adj = base_mcap * yf_fif
        est_fif_adj = base_mcap * est_fif
        adtv_val = base_mcap * 0.002
        flow = -fif_adj * NET_FLOW_PCT
        est_flow = -est_fif_adj * NET_FLOW_PCT
        price_val = round(2000 + i * 150, 0)

        removals.append({
            "code": stock["code"],
            "name": stock["name"],
            "yahoo_ticker": to_yahoo_ticker(stock["code"]),
            "price": price_val,
            "market_cap": base_mcap,
            "shares_outstanding": base_mcap // max(int(price_val), 1),
            "float_shares": int(base_mcap * yf_fif // max(int(price_val), 1)),
            "yf_fif": yf_fif,
            "estimated_fif": est_fif,
            "nikko_fif": round(yf_fif + 0.01, 3),
            "fif_source": "demo",
            "fif_adj_market_cap": fif_adj,
            "estimated_fif_adj_market_cap": est_fif_adj,
            "adtv_shares": round(adtv_val / max(int(price_val), 1)),
            "adtv_value": round(adtv_val),
            "fetch_time": datetime.now().isoformat(),
            "is_addition": False,
            "flow_direction": "売り",
            "net_flow_pct": NET_FLOW_PCT,
            "estimated_flow_amount": round(flow),
            "estimated_flow_amount_fif": round(est_flow),
            "estimated_flow_days": round(abs(flow) / adtv_val, 1) if adtv_val else None,
            "estimated_price_impact_pct": round(abs(flow) / adtv_val * 0.5, 2) if adtv_val else None,
            "shareholder_details": [
                {"name": "日本カストディ銀行（信託口）", "ratio": 8.2, "category": "G-free", "is_free_float": True, "reason": "信託銀行（年金・投信口） → free-float"},
                {"name": "自己株式", "ratio": 5.0, "category": "D", "is_free_float": False, "reason": "自己株式 → non-free-float"},
            ],
        })

    return {
        "meta": {
            "generated_at": datetime.now().isoformat(),
            "data_source": "demo",
            "passive_assumption": {
                "standard_pct": PASSIVE_STANDARD_PCT,
                "small_pct": PASSIVE_SMALL_PCT,
                "net_flow_pct": NET_FLOW_PCT,
            },
            "next_qir": get_next_qir(),
        },
        "additions": additions,
        "removals": removals,
    }


def print_summary(data: dict) -> None:
    """結果サマリを表示"""
    next_qir = data["meta"]["next_qir"]
    print("\n" + "=" * 80)
    print("  MSCI Japan リバランスモニター サマリ")
    print(f"  生成: {data['meta']['generated_at']}")
    print(f"  次回QIR: {next_qir['name']}")
    print(f"  発表まで: {next_qir['days_to_announce']}日 / 実施まで: {next_qir['days_to_effective']}日")
    print("=" * 80)

    print(f"\n  【追加候補】 {len(data['additions'])}銘柄")
    print(f"  {'コード':<8} {'銘柄名':<14} {'時価総額(億)':<14} {'yf_FIF':<8} {'推定FIF':<8} {'日興FIF':<8} {'フロー(億)':<10}")
    print("  " + "-" * 72)
    for s in data["additions"][:10]:
        mcap = s.get("market_cap")
        mcap_str = f"{mcap / 1e8:>10,.0f}" if mcap else "N/A"
        yf_str = f"{s['yf_fif']:.2f}" if s.get("yf_fif") else "N/A"
        est_str = f"{s['estimated_fif']:.3f}" if s.get("estimated_fif") else "-"
        nk_str = f"{s['nikko_fif']:.3f}" if s.get("nikko_fif") else "-"
        flow = s.get("estimated_flow_amount")
        flow_str = f"{flow / 1e8:>8,.1f}" if flow else "N/A"
        print(f"  {s['code']:<8} {s['name']:<14} {mcap_str:<14} {yf_str:<8} {est_str:<8} {nk_str:<8} {flow_str:<10}")

    print(f"\n  【除外候補】 {len(data['removals'])}銘柄")
    print(f"  {'コード':<8} {'銘柄名':<14} {'時価総額(億)':<14} {'yf_FIF':<8} {'推定FIF':<8} {'日興FIF':<8} {'フロー(億)':<10}")
    print("  " + "-" * 72)
    for s in data["removals"][:10]:
        mcap = s.get("market_cap")
        mcap_str = f"{mcap / 1e8:>10,.0f}" if mcap else "N/A"
        yf_str = f"{s['yf_fif']:.2f}" if s.get("yf_fif") else "N/A"
        est_str = f"{s['estimated_fif']:.3f}" if s.get("estimated_fif") else "-"
        nk_str = f"{s['nikko_fif']:.3f}" if s.get("nikko_fif") else "-"
        flow = s.get("estimated_flow_amount")
        flow_str = f"{flow / 1e8:>8,.1f}" if flow else "N/A"
        print(f"  {s['code']:<8} {s['name']:<14} {mcap_str:<14} {yf_str:<8} {est_str:<8} {nk_str:<8} {flow_str:<10}")

    print()


def main():
    """メイン実行"""
    parser = argparse.ArgumentParser(
        description="MSCI Japan リバランスモニター データ取得"
    )
    parser.add_argument(
        "--output-json", default="msci_data.json",
        help="JSON出力ファイルパス（デフォルト: msci_data.json）"
    )
    parser.add_argument(
        "--output-csv", default="msci_data.csv",
        help="CSV出力ファイルパス（デフォルト: msci_data.csv）"
    )
    parser.add_argument(
        "--fif-results", default=None,
        help="FIF分析結果JSONファイルパス（fif_calculator.py出力）"
    )
    parser.add_argument(
        "--send-email", action="store_true",
        help="メールアラートを送信"
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="データ取得せずデモデータで出力（テスト用）"
    )
    args = parser.parse_args()

    logger.info("MSCI Japan リバランスモニター 開始")
    logger.info(f"次回QIR: {get_next_qir()['name']}")

    if args.dry_run:
        data = generate_demo_data()
    else:
        if yf is None:
            logger.error("yfinanceが必要です。pip install yfinance")
            sys.exit(1)
        data = fetch_all_candidates()

    # FIF分析結果のマージ（Task 3）
    if args.fif_results and os.path.exists(args.fif_results):
        with open(args.fif_results, "r", encoding="utf-8") as f:
            fif_data = json.load(f)
        data = merge_fif_analysis(data, fif_data)
        logger.info(f"FIF分析結果をマージ: {args.fif_results}")

    # 出力
    save_json(data, args.output_json)
    save_csv(data, args.output_csv)

    # メール送信
    if args.send_email:
        send_email_alert(data)

    # サマリ表示
    print_summary(data)

    logger.info("MSCI Japan リバランスモニター 完了")


if __name__ == "__main__":
    main()
