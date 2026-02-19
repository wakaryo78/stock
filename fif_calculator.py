#!/usr/bin/env python3
"""
MSCI Japan FIF (Foreign Inclusion Factor) 精密計算エンジン

機能:
  - ShareholderClassifier: MSCIのAppendix IV + 日本特有ルールに基づく株主分類
  - EdinetClient: EDINET API連携（有報・大量保有報告書取得）
  - ShikihoParser: 四季報CSVパーサー
  - FIF計算: 従来5%刻み + 新2.5%刻み（2025年8月QIR〜）
  - バッチ計算: 全候補銘柄の一括FIF計算と日興予想との差分表

使い方:
  python fif_calculator.py --shikiho shikiho.csv
  python fif_calculator.py --edinet 7203       # トヨタの有報取得
  python fif_calculator.py --batch             # 全候補銘柄一括計算
"""

import json
import csv
import os
import sys
import re
import time
import logging
import argparse
import zipfile
import io
from dataclasses import dataclass, field, asdict
from typing import Optional
from datetime import datetime, date

try:
    import requests
except ImportError:
    requests = None
    print("警告: requestsが未インストールです。pip install requests")

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None
    print("警告: beautifulsoup4が未インストールです。pip install beautifulsoup4")

try:
    import pandas as pd
except ImportError:
    pd = None
    print("警告: pandasが未インストールです。pip install pandas")

# ロガー設定
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("fif_calculator.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger(__name__)


# =============================================================================
# データクラス
# =============================================================================

@dataclass
class Shareholder:
    """株主情報"""
    name: str           # 株主名
    ratio: float        # 保有比率（%）
    category: str = ""  # 分類結果（A〜H）
    is_free_float: bool = True  # free-float判定
    reason: str = ""    # 分類理由
    source: str = ""    # データソース（四季報/EDINET/手動）


@dataclass
class FIFResult:
    """FIF計算結果"""
    code: str                           # 証券コード
    name: str                           # 銘柄名
    total_non_free_float_pct: float = 0.0   # non-free-float合計（%）
    raw_free_float_pct: float = 100.0       # 生のfree-float（%）
    fif_legacy: float = 1.0                 # 従来5%刻みFIF
    fif_new: float = 1.0                    # 新ルールFIF（2.5%/0.5%/0.1%刻み）
    shareholders: list = field(default_factory=list)  # 株主一覧
    source: str = ""                        # 推定ソース
    nikko_fif: Optional[float] = None       # 日興予想FIF（比較用）
    estimated_fif: Optional[float] = None   # 最終推定FIF
    notes: list = field(default_factory=list)  # 備考


# =============================================================================
# ShareholderClassifier — 株主分類エンジン
# =============================================================================

class ShareholderClassifier:
    """
    MSCIのAppendix IV + 日本特有ルールに基づく株主分類

    分類カテゴリ:
      A. 政府系 → non-free-float
      B. 事業法人（持合い） → non-free-float
      C. 創業家・個人大株主 → non-free-float
      D. 自己株式 → non-free-float
      E. 従業員持株会 → non-free-float
      F. 保険会社 → 日本では2%超でnon-free-float（MSCI日本特有）
      G. 信託銀行 → 年金・投信口はfree / 退職給付信託はnon-free
      H. 地銀・金融機関 → 持合いとしてnon-free-float
    """

    # --- カテゴリA: 政府系キーワード ---
    GOVERNMENT_KEYWORDS = [
        "財務大臣", "財務省", "国土交通大臣", "経済産業大臣",
        "総務大臣", "厚生労働大臣", "農林水産大臣",
        "地方公共団体", "都道府県", "市区町村",
        "日本政府", "政府",
        "預金保険機構", "原子力損害賠償・廃炉等支援機構",
        "産業革新投資機構", "INCJ", "JIC",
    ]

    # --- カテゴリD: 自己株式キーワード ---
    TREASURY_KEYWORDS = [
        "自己株式", "自社株", "自己株口", "自己名義",
    ]

    # --- カテゴリE: 従業員持株会キーワード ---
    ESOP_KEYWORDS = [
        "従業員持株会", "社員持株会", "持株会",
        "従業員持株",
    ]

    # --- カテゴリF: 保険会社キーワード ---
    INSURANCE_KEYWORDS = [
        "日本生命", "第一生命", "明治安田生命", "住友生命",
        "大同生命", "太陽生命", "朝日生命", "富国生命",
        "三井住友海上", "東京海上", "損保ジャパン", "あいおい",
        "生命保険", "損害保険", "保険相互会社",
        "明治安田", "ニッセイ",
        "T&Dホールディングス",
    ]
    INSURANCE_THRESHOLD_PCT = 2.0  # 日本特有: 2%超でnon-free-float

    # --- カテゴリG: 信託銀行キーワード ---
    TRUST_BANK_KEYWORDS = [
        "日本マスタートラスト信託銀行",
        "日本カストディ銀行",
        "みずほ信託銀行",
        "三井住友信託銀行",
        "三菱UFJ信託銀行",
        "りそな銀行",  # 信託も扱う
        "SSBTC",  # State Street
        "STATE STREET",
        "ステート・ストリート",
    ]

    # 信託銀行のうち non-free-float となるサブカテゴリ
    TRUST_NON_FREE_KEYWORDS = [
        "退職給付信託", "退職給付",
        "BIP信託", "株式交付信託", "役員報酬BIP",
        "信託E口", "信託Ｅ口",
    ]

    # --- カテゴリH: 地銀・金融機関（持合い）キーワード ---
    REGIONAL_BANK_KEYWORDS = [
        "銀行", "地方銀行",
        "信用金庫", "信金",
        "農林中央金庫", "農林中金",
        "商工組合中央金庫", "商工中金",
    ]

    # メガバンク（持合いとして扱う場合）
    MEGABANK_KEYWORDS = [
        "三菱UFJ銀行", "三井住友銀行", "みずほ銀行",
        "三菱UFJフィナンシャル", "三井住友フィナンシャル",
        "みずほフィナンシャル",
    ]

    # --- 投資運用機関（free-float）---
    ASSET_MANAGER_KEYWORDS = [
        "アセットマネジメント", "インベストメント", "キャピタル",
        "ブラックロック", "バンガード", "フィデリティ",
        "ノムラ", "野村アセット", "大和アセット",
        "三菱UFJアセット", "三井住友DSアセット",
        "ゴールドマン", "モルガン・スタンレー", "JPモルガン",
        "投資顧問", "投信", "ファンド",
        "GOLDMAN", "MORGAN STANLEY", "JPMORGAN",
        "BLACKROCK", "VANGUARD", "FIDELITY",
    ]

    def classify(self, shareholder: Shareholder) -> Shareholder:
        """
        株主を分類し、free-float/non-free-float を判定

        Args:
            shareholder: 株主情報（name, ratioが必須）

        Returns:
            分類結果が設定されたShareholder
        """
        name = shareholder.name
        ratio = shareholder.ratio

        # カテゴリD: 自己株式（最優先チェック）
        if self._match_keywords(name, self.TREASURY_KEYWORDS):
            return self._set_result(
                shareholder, "D", False, "自己株式 → non-free-float"
            )

        # カテゴリA: 政府系
        if self._match_keywords(name, self.GOVERNMENT_KEYWORDS):
            return self._set_result(
                shareholder, "A", False, "政府系保有 → non-free-float"
            )

        # カテゴリE: 従業員持株会
        if self._match_keywords(name, self.ESOP_KEYWORDS):
            return self._set_result(
                shareholder, "E", False, "従業員持株会 → non-free-float"
            )

        # カテゴリG: 信託銀行（free/non-freeの判定が複雑）
        if self._match_keywords(name, self.TRUST_BANK_KEYWORDS):
            # 退職給付信託等のnon-freeサブカテゴリチェック
            if self._match_keywords(name, self.TRUST_NON_FREE_KEYWORDS):
                return self._set_result(
                    shareholder, "G-nonfree", False,
                    "信託銀行（退職給付信託/BIP信託） → non-free-float"
                )
            # 通常の信託口（年金・投信）はfree
            return self._set_result(
                shareholder, "G-free", True,
                "信託銀行（年金・投信口） → free-float"
            )

        # 投資運用機関チェック（free-float）— 保険会社チェックの前に
        if self._match_keywords(name, self.ASSET_MANAGER_KEYWORDS):
            return self._set_result(
                shareholder, "FUND", True,
                "投資運用機関 → free-float"
            )

        # カテゴリF: 保険会社（日本特有: 2%超でnon-free-float）
        if self._match_keywords(name, self.INSURANCE_KEYWORDS):
            if ratio > self.INSURANCE_THRESHOLD_PCT:
                return self._set_result(
                    shareholder, "F", False,
                    f"保険会社 {ratio:.1f}% > {self.INSURANCE_THRESHOLD_PCT}% → non-free-float（日本特有ルール）"
                )
            else:
                return self._set_result(
                    shareholder, "F-free", True,
                    f"保険会社 {ratio:.1f}% ≤ {self.INSURANCE_THRESHOLD_PCT}% → free-float"
                )

        # カテゴリH: 地銀・金融機関（持合い）
        if self._match_keywords(name, self.REGIONAL_BANK_KEYWORDS):
            return self._set_result(
                shareholder, "H", False,
                "地銀・金融機関（持合い） → non-free-float"
            )

        # メガバンク（持合いとして扱う）
        if self._match_keywords(name, self.MEGABANK_KEYWORDS):
            return self._set_result(
                shareholder, "B", False,
                "メガバンク（持合い） → non-free-float"
            )

        # カテゴリB: 事業法人の判定
        # 法人名パターン: 「○○株式会社」「○○(株)」等
        if self._is_corporation(name) and ratio >= 3.0:
            return self._set_result(
                shareholder, "B", False,
                f"事業法人 {ratio:.1f}% ≥ 3% → non-free-float（持合い推定）"
            )

        # カテゴリC: 個人大株主（5%超）
        if self._is_individual(name) and ratio >= 5.0:
            return self._set_result(
                shareholder, "C", False,
                f"個人大株主 {ratio:.1f}% ≥ 5% → non-free-float"
            )

        # デフォルト: free-float
        return self._set_result(
            shareholder, "OTHER", True,
            "その他 → free-float（デフォルト）"
        )

    def classify_all(self, shareholders: list[Shareholder]) -> list[Shareholder]:
        """全株主を一括分類"""
        return [self.classify(sh) for sh in shareholders]

    @staticmethod
    def _match_keywords(name: str, keywords: list[str]) -> bool:
        """名前にキーワードが含まれるかチェック（大文字小文字無視）"""
        name_upper = name.upper()
        return any(kw.upper() in name_upper for kw in keywords)

    @staticmethod
    def _is_corporation(name: str) -> bool:
        """事業法人名パターンのチェック"""
        corp_patterns = [
            r"株式会社", r"(株)", r"（株）", r"\(株\)",
            r"有限会社", r"合同会社", r"合名会社", r"合資会社",
            r"ホールディングス", r"HD$", r"ＨＤ$",
            r"グループ", r"Corp", r"Inc", r"Ltd",
            r"Co\.", r"CO\.,LTD",
        ]
        return any(re.search(pat, name, re.IGNORECASE) for pat in corp_patterns)

    @staticmethod
    def _is_individual(name: str) -> bool:
        """個人名パターンのチェック"""
        # 法人でなく、2〜4文字の日本語名
        if ShareholderClassifier._is_corporation(name):
            return False
        # 漢字のみ2〜6文字 = 個人名の可能性
        if re.match(r"^[\u4e00-\u9fff]{2,6}$", name.strip()):
            return True
        # 姓 名 パターン
        if re.match(r"^[\u4e00-\u9fff]{1,4}\s+[\u4e00-\u9fff]{1,4}$", name.strip()):
            return True
        return False

    @staticmethod
    def _set_result(sh: Shareholder, category: str, is_free: bool, reason: str) -> Shareholder:
        """分類結果をセット"""
        sh.category = category
        sh.is_free_float = is_free
        sh.reason = reason
        return sh


# =============================================================================
# FIF計算ロジック
# =============================================================================

class FIFCalculator:
    """
    FIF（Foreign Inclusion Factor）の計算

    - 従来ルール: 5%刻みで最近接丸め
    - 新ルール（2025年8月QIR〜）:
        FF > 25%:   2.5%刻み
        5% ≤ FF ≤ 25%: 0.5%刻み
        FF < 5%:    0.1%刻み
    """

    def __init__(self):
        self.classifier = ShareholderClassifier()

    def calculate(
        self,
        code: str,
        name: str,
        shareholders: list[Shareholder],
        nikko_fif: Optional[float] = None,
        source: str = "",
    ) -> FIFResult:
        """
        株主リストからFIFを計算

        Args:
            code: 証券コード
            name: 銘柄名
            shareholders: 株主リスト
            nikko_fif: 日興予想FIF（比較用、あれば）
            source: データソース名

        Returns:
            FIFResult
        """
        # 全株主を分類
        classified = self.classifier.classify_all(shareholders)

        # non-free-float の合計
        non_free_total = sum(
            sh.ratio for sh in classified if not sh.is_free_float
        )

        # free-float（%）
        raw_ff_pct = max(0.0, 100.0 - non_free_total)

        # FIF計算（従来5%刻み）
        fif_legacy = self.round_fif_legacy(raw_ff_pct / 100.0)

        # FIF計算（新ルール）
        fif_new = self.round_fif_new(raw_ff_pct / 100.0)

        # 最終推定FIF（新ルールを採用）
        estimated_fif = fif_new

        # 備考
        notes = []
        if nikko_fif is not None:
            diff = abs(estimated_fif - nikko_fif)
            if diff >= 0.025:
                notes.append(
                    f"日興予想FIF({nikko_fif:.3f})との差: {diff:.3f} — 要確認"
                )

        result = FIFResult(
            code=code,
            name=name,
            total_non_free_float_pct=round(non_free_total, 2),
            raw_free_float_pct=round(raw_ff_pct, 2),
            fif_legacy=fif_legacy,
            fif_new=fif_new,
            shareholders=[asdict(sh) for sh in classified],
            source=source,
            nikko_fif=nikko_fif,
            estimated_fif=estimated_fif,
            notes=notes,
        )

        logger.info(
            f"FIF計算: {code} {name} | "
            f"non-free={non_free_total:.1f}% | "
            f"FF={raw_ff_pct:.1f}% | "
            f"FIF(legacy)={fif_legacy:.3f} | "
            f"FIF(new)={fif_new:.3f}"
        )

        return result

    @staticmethod
    def round_fif_legacy(ff_ratio: float) -> float:
        """従来ルール: 5%刻みで最近接丸め"""
        return round(round(ff_ratio * 20) / 20, 2)

    @staticmethod
    def round_fif_new(ff_ratio: float) -> float:
        """
        新ルール（2025年8月QIR〜）

        FF > 25%:      2.5%刻み（= 0.025刻み）
        5% ≤ FF ≤ 25%: 0.5%刻み（= 0.005刻み）
        FF < 5%:       0.1%刻み（= 0.001刻み）
        """
        if ff_ratio > 0.25:
            step = 0.025
        elif ff_ratio >= 0.05:
            step = 0.005
        else:
            step = 0.001
        return round(round(ff_ratio / step) * step, 4)

    @staticmethod
    def check_fif_change_buffer(current_fif: float, new_fif: float) -> bool:
        """
        FIF変更がバッファを超えているか判定

        Returns:
            True = 変更あり（バッファ超え）、False = 変更なし
        """
        diff = abs(new_fif - current_fif)
        if new_fif > 0.25:
            buffer = 0.025
        elif new_fif >= 0.05:
            buffer = 0.005
        else:
            buffer = 0.001
        return diff > buffer


# =============================================================================
# EdinetClient — EDINET API連携（Task 1）
# =============================================================================

class EdinetClient:
    """
    EDINET API v2 クライアント

    有価証券報告書（有報）と大量保有報告書の取得・解析を行う。

    EDINET API v2 エンドポイント:
      - 書類一覧: GET /api/v2/documents.json
      - 書類取得: GET /api/v2/documents/{docID}

    環境変数:
      EDINET_API_KEY: EDINET APIのサブスクリプションキー
    """

    BASE_URL = "https://api.edinet-fsa.go.jp/api/v2"
    RATE_LIMIT_INTERVAL = 0.5  # APIレートリミット: 0.5秒以上

    # 書類種別コード
    DOC_TYPE_ANNUAL_REPORT = "120"      # 有価証券報告書
    DOC_TYPE_LARGE_HOLDING = "140"      # 大量保有報告書
    DOC_TYPE_LARGE_HOLDING_AMEND = "145"  # 大量保有変更報告書

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or os.environ.get("EDINET_API_KEY", "")
        self._last_request_time = 0.0

        if not self.api_key:
            logger.warning(
                "EDINET_API_KEY が未設定です。環境変数を設定してください。"
            )

    def _rate_limit(self):
        """レートリミット: 前回リクエストから0.5秒以上待機"""
        elapsed = time.time() - self._last_request_time
        if elapsed < self.RATE_LIMIT_INTERVAL:
            time.sleep(self.RATE_LIMIT_INTERVAL - elapsed)
        self._last_request_time = time.time()

    def _get(self, url: str, params: dict = None, stream: bool = False):
        """GETリクエスト（レートリミット付き）"""
        if requests is None:
            raise RuntimeError("requestsライブラリが必要です")

        self._rate_limit()
        if params is None:
            params = {}
        params["Subscription-Key"] = self.api_key

        try:
            resp = requests.get(url, params=params, stream=stream, timeout=30)
            resp.raise_for_status()
            return resp
        except requests.exceptions.RequestException as e:
            logger.error(f"EDINET APIエラー: {e}")
            raise

    def search_documents(
        self,
        filing_date: str,
        doc_type: Optional[str] = None,
        sec_code: Optional[str] = None,
    ) -> list[dict]:
        """
        書類一覧を検索

        Args:
            filing_date: 提出日（YYYY-MM-DD）
            doc_type: 書類種別コード（None=全種別）
            sec_code: 証券コード（None=全銘柄）

        Returns:
            書類メタデータのリスト
        """
        url = f"{self.BASE_URL}/documents.json"
        params = {
            "date": filing_date,
            "type": 2,  # 2=メタデータ+結果一覧
        }

        resp = self._get(url, params=params)
        data = resp.json()

        results = data.get("results", [])

        # フィルタリング
        if doc_type:
            results = [r for r in results if r.get("docTypeCode") == doc_type]
        if sec_code:
            # 証券コード（4桁）でフィルタ。EDINETのsecCodeは5桁（末尾0）
            target_codes = [sec_code, f"{sec_code}0"]
            results = [
                r for r in results
                if r.get("secCode") in target_codes
            ]

        logger.info(
            f"EDINET検索: date={filing_date}, type={doc_type}, "
            f"sec_code={sec_code} → {len(results)}件"
        )
        return results

    def search_annual_reports(
        self,
        sec_code: str,
        start_date: str = "2024-01-01",
        end_date: Optional[str] = None,
    ) -> list[dict]:
        """
        有価証券報告書を証券コードで検索（期間指定）

        日付を1日ずつ走査して該当銘柄の有報を探す。
        ※ EDINET APIは日付ごとの検索しかサポートしないため

        Args:
            sec_code: 証券コード（4桁）
            start_date: 検索開始日（YYYY-MM-DD）
            end_date: 検索終了日（None=今日）

        Returns:
            有報の書類メタデータリスト
        """
        from datetime import timedelta as td

        end = datetime.strptime(end_date, "%Y-%m-%d").date() if end_date else date.today()
        start = datetime.strptime(start_date, "%Y-%m-%d").date()

        results = []
        current = start
        while current <= end:
            try:
                docs = self.search_documents(
                    filing_date=current.strftime("%Y-%m-%d"),
                    doc_type=self.DOC_TYPE_ANNUAL_REPORT,
                    sec_code=sec_code,
                )
                results.extend(docs)
            except Exception as e:
                logger.warning(f"EDINET検索エラー({current}): {e}")
            current += td(days=1)

        logger.info(f"有報検索: {sec_code} → {len(results)}件 ({start}〜{end})")
        return results

    def download_document(self, doc_id: str) -> Optional[bytes]:
        """
        書類パッケージ（ZIP）をダウンロード

        Args:
            doc_id: 書類管理番号（docID）

        Returns:
            ZIPファイルのバイトデータ
        """
        url = f"{self.BASE_URL}/documents/{doc_id}"
        params = {"type": 1}  # 1=提出書類本文

        try:
            resp = self._get(url, params=params, stream=True)
            content = resp.content
            logger.info(f"書類ダウンロード: {doc_id} ({len(content)} bytes)")
            return content
        except Exception as e:
            logger.error(f"書類ダウンロード失敗: {doc_id} — {e}")
            return None

    def parse_major_shareholders_from_xbrl(self, zip_data: bytes) -> list[Shareholder]:
        """
        有報XBRLから「大株主の状況」テーブルを抽出

        ZIPを展開し、XBRL内の jpcrp_cor:MajorShareholdersTextBlock タグから
        HTMLテーブルをパースして株主情報を取得する。

        Args:
            zip_data: ダウンロードしたZIPファイルのバイトデータ

        Returns:
            Shareholderのリスト
        """
        if BeautifulSoup is None:
            raise RuntimeError("beautifulsoup4が必要です")

        shareholders = []

        try:
            with zipfile.ZipFile(io.BytesIO(zip_data)) as zf:
                # XBRLファイルを探す（XBRL/PublicDoc/ 以下の .xbrl）
                xbrl_files = [
                    name for name in zf.namelist()
                    if "PublicDoc" in name and name.endswith(".xbrl")
                ]

                if not xbrl_files:
                    # HTM形式の場合もある
                    xbrl_files = [
                        name for name in zf.namelist()
                        if "PublicDoc" in name and (
                            name.endswith(".htm") or name.endswith(".html")
                        )
                    ]

                for xbrl_file in xbrl_files:
                    content = zf.read(xbrl_file).decode("utf-8", errors="replace")
                    soup = BeautifulSoup(content, "lxml")

                    # MajorShareholdersTextBlock タグを探す
                    major_sh_tags = soup.find_all(
                        re.compile(r"majorshareholders", re.IGNORECASE)
                    )

                    if not major_sh_tags:
                        # ix:nonNumeric等の中にある場合
                        major_sh_tags = soup.find_all(
                            attrs={"name": re.compile(
                                r"MajorShareholdersTextBlock", re.IGNORECASE
                            )}
                        )

                    for tag in major_sh_tags:
                        # HTMLテーブルを解析
                        tables = tag.find_all("table")
                        for table in tables:
                            shareholders.extend(
                                self._parse_shareholder_table(table)
                            )

                    if not major_sh_tags:
                        # テーブル直接検索（フォールバック）
                        # 「大株主」を含むセクションのテーブルを探す
                        for text_node in soup.find_all(
                            string=re.compile(r"大株主の状況|大株主")
                        ):
                            parent = text_node.find_parent()
                            if parent:
                                next_table = parent.find_next("table")
                                if next_table:
                                    shareholders.extend(
                                        self._parse_shareholder_table(next_table)
                                    )

        except zipfile.BadZipFile:
            logger.error("ZIPファイルの解析に失敗しました")
        except Exception as e:
            logger.error(f"XBRL解析エラー: {e}")

        logger.info(f"大株主抽出: {len(shareholders)}名")
        return shareholders

    def _parse_shareholder_table(self, table) -> list[Shareholder]:
        """
        HTMLテーブルから株主名と保有比率を抽出

        想定テーブル構造:
          | 氏名又は名称 | 住所 | 所有株式数 | 発行済株式の総数に対する所有株式数の割合(%) |

        Args:
            table: BeautifulSoupのtableタグ

        Returns:
            Shareholderのリスト
        """
        shareholders = []
        rows = table.find_all("tr")

        # ヘッダー行を特定して、株主名と比率のカラムインデックスを探す
        name_col = None
        ratio_col = None

        for i, row in enumerate(rows):
            cells = row.find_all(["th", "td"])
            cell_texts = [c.get_text(strip=True) for c in cells]

            # ヘッダー行の検出
            for j, text in enumerate(cell_texts):
                if any(kw in text for kw in ["氏名", "名称", "株主名"]):
                    name_col = j
                if any(kw in text for kw in ["割合", "比率", "％", "%"]):
                    ratio_col = j

            if name_col is not None and ratio_col is not None:
                break

        # ヘッダーが見つからない場合のデフォルト
        if name_col is None:
            name_col = 0
        if ratio_col is None:
            ratio_col = -1  # 最後のカラム

        # データ行を解析
        for row in rows:
            cells = row.find_all("td")
            if len(cells) < 2:
                continue

            try:
                name_text = cells[name_col].get_text(strip=True)
                ratio_idx = ratio_col if ratio_col >= 0 else len(cells) + ratio_col
                ratio_text = cells[ratio_idx].get_text(strip=True)

                # 比率のパース（数値を抽出）
                ratio_match = re.search(r"([\d.]+)", ratio_text)
                if not ratio_match:
                    continue

                ratio = float(ratio_match.group(1))

                # 名前が空や「計」の行はスキップ
                if not name_text or name_text in ["計", "合計", "－", "—"]:
                    continue

                shareholders.append(
                    Shareholder(
                        name=name_text,
                        ratio=ratio,
                        source="EDINET有報",
                    )
                )
            except (IndexError, ValueError):
                continue

        return shareholders

    def search_large_holdings(
        self,
        sec_code: str,
        start_date: str = "2024-01-01",
        end_date: Optional[str] = None,
    ) -> list[dict]:
        """
        大量保有報告書を証券コードで検索

        Args:
            sec_code: 対象銘柄の証券コード
            start_date: 検索開始日
            end_date: 検索終了日

        Returns:
            大量保有報告書の書類メタデータリスト
        """
        from datetime import timedelta as td

        end = datetime.strptime(end_date, "%Y-%m-%d").date() if end_date else date.today()
        start = datetime.strptime(start_date, "%Y-%m-%d").date()

        results = []
        current = start
        while current <= end:
            try:
                # 大量保有報告書
                docs_140 = self.search_documents(
                    filing_date=current.strftime("%Y-%m-%d"),
                    doc_type=self.DOC_TYPE_LARGE_HOLDING,
                    sec_code=sec_code,
                )
                results.extend(docs_140)

                # 大量保有変更報告書
                docs_145 = self.search_documents(
                    filing_date=current.strftime("%Y-%m-%d"),
                    doc_type=self.DOC_TYPE_LARGE_HOLDING_AMEND,
                    sec_code=sec_code,
                )
                results.extend(docs_145)
            except Exception as e:
                logger.warning(f"大量保有検索エラー({current}): {e}")
            current += td(days=1)

        logger.info(f"大量保有報告書検索: {sec_code} → {len(results)}件")
        return results

    def parse_large_holding_report(self, zip_data: bytes) -> dict:
        """
        大量保有報告書から保有者情報を抽出

        抽出項目:
          - filerName: 提出者（大量保有者）
          - holdingRatio: 株券等保有割合（%）
          - purpose: 保有目的

        Args:
            zip_data: ダウンロードしたZIPファイルのバイトデータ

        Returns:
            dict: {filer_name, holding_ratio, purpose, filing_date}
        """
        if BeautifulSoup is None:
            raise RuntimeError("beautifulsoup4が必要です")

        result = {
            "filer_name": "",
            "holding_ratio": 0.0,
            "purpose": "",
            "filing_date": "",
        }

        try:
            with zipfile.ZipFile(io.BytesIO(zip_data)) as zf:
                # XBRL/HTMLファイルを探す
                target_files = [
                    name for name in zf.namelist()
                    if "PublicDoc" in name and (
                        name.endswith(".xbrl") or
                        name.endswith(".htm") or
                        name.endswith(".html")
                    )
                ]

                for target_file in target_files:
                    content = zf.read(target_file).decode("utf-8", errors="replace")
                    soup = BeautifulSoup(content, "lxml")

                    # 提出者名（filerName）
                    filer_tag = soup.find(
                        attrs={"name": re.compile(r"filerName|FilerName", re.IGNORECASE)}
                    )
                    if filer_tag:
                        result["filer_name"] = filer_tag.get_text(strip=True)

                    # 株券等保有割合
                    ratio_tag = soup.find(
                        attrs={"name": re.compile(
                            r"holdingRatio|HoldingRatioOfShareCertificate",
                            re.IGNORECASE,
                        )}
                    )
                    if ratio_tag:
                        ratio_text = ratio_tag.get_text(strip=True)
                        ratio_match = re.search(r"([\d.]+)", ratio_text)
                        if ratio_match:
                            result["holding_ratio"] = float(ratio_match.group(1))

                    # 保有目的
                    purpose_tag = soup.find(
                        attrs={"name": re.compile(
                            r"purposeOfHolding|PurposeOfHolding", re.IGNORECASE
                        )}
                    )
                    if purpose_tag:
                        result["purpose"] = purpose_tag.get_text(strip=True)

                    # テキストベースのフォールバック
                    if not result["filer_name"]:
                        for text_node in soup.find_all(
                            string=re.compile(r"提出者|報告者")
                        ):
                            parent = text_node.find_parent()
                            if parent:
                                next_td = parent.find_next("td")
                                if next_td:
                                    result["filer_name"] = next_td.get_text(strip=True)
                                    break

                    if result["filer_name"]:
                        break  # 情報が取れたらループ終了

        except Exception as e:
            logger.error(f"大量保有報告書解析エラー: {e}")

        return result

    def get_major_shareholders(self, sec_code: str) -> list[Shareholder]:
        """
        証券コードから最新の大株主情報を取得する統合メソッド

        1. 最新の有報を検索
        2. ダウンロード・解析
        3. 大量保有報告書も補完的にチェック

        Args:
            sec_code: 証券コード（4桁）

        Returns:
            Shareholderのリスト
        """
        if not self.api_key:
            logger.warning("EDINET_API_KEY未設定のためスキップ")
            return []

        shareholders = []

        # 有報から大株主を取得（過去1年を検索）
        annual_reports = self.search_annual_reports(sec_code)
        if annual_reports:
            # 最新の有報を使用
            latest = annual_reports[-1]
            doc_id = latest.get("docID")
            if doc_id:
                zip_data = self.download_document(doc_id)
                if zip_data:
                    shareholders = self.parse_major_shareholders_from_xbrl(zip_data)

        # 大量保有報告書で補完（直近6ヶ月）
        six_months_ago = (date.today() - __import__("datetime").timedelta(days=180)).strftime("%Y-%m-%d")
        large_holdings = self.search_large_holdings(sec_code, start_date=six_months_ago)
        for doc_meta in large_holdings:
            doc_id = doc_meta.get("docID")
            if doc_id:
                zip_data = self.download_document(doc_id)
                if zip_data:
                    lh_data = self.parse_large_holding_report(zip_data)
                    if lh_data["filer_name"] and lh_data["holding_ratio"] > 0:
                        # 既存株主リストに反映
                        existing = next(
                            (sh for sh in shareholders
                             if lh_data["filer_name"] in sh.name or sh.name in lh_data["filer_name"]),
                            None,
                        )
                        if existing:
                            existing.ratio = lh_data["holding_ratio"]
                            existing.source = "EDINET大量保有"
                        else:
                            shareholders.append(Shareholder(
                                name=lh_data["filer_name"],
                                ratio=lh_data["holding_ratio"],
                                source="EDINET大量保有",
                            ))

        return shareholders


# =============================================================================
# ShikihoParser — 四季報CSVパーサー（Task 2）
# =============================================================================

class ShikihoParser:
    """
    四季報CSVの読込と解析

    想定CSVフォーマット:
      証券コード, 銘柄名, 株主名1, 保有比率1, 株主名2, 保有比率2, ...

    エンコーディング: UTF-8-sig または Shift-JIS（自動判定）
    """

    def __init__(self):
        self.classifier = ShareholderClassifier()

    def detect_encoding(self, filepath: str) -> str:
        """ファイルのエンコーディングを自動判定"""
        # BOM付きUTF-8チェック
        with open(filepath, "rb") as f:
            raw = f.read(4)
            if raw[:3] == b"\xef\xbb\xbf":
                return "utf-8-sig"

        # UTF-8で読めるか試す
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                f.read()
            return "utf-8"
        except UnicodeDecodeError:
            pass

        # Shift-JIS
        try:
            with open(filepath, "r", encoding="shift_jis") as f:
                f.read()
            return "shift_jis"
        except UnicodeDecodeError:
            pass

        # CP932（Shift-JIS拡張）
        return "cp932"

    def parse_csv(self, filepath: str) -> dict[str, list[Shareholder]]:
        """
        四季報CSVを読み込んで銘柄ごとの株主リストを返す

        Args:
            filepath: CSVファイルパス

        Returns:
            dict: {証券コード: [Shareholder, ...]}
        """
        encoding = self.detect_encoding(filepath)
        logger.info(f"四季報CSV読込: {filepath} (encoding={encoding})")

        result = {}

        with open(filepath, "r", encoding=encoding) as f:
            reader = csv.reader(f)

            # ヘッダー行を読む（あれば）
            header = next(reader, None)
            if header is None:
                logger.error("CSVが空です")
                return result

            # ヘッダー判定: 最初のセルが「証券コード」等ならヘッダーとみなす
            is_header = any(
                kw in str(header[0])
                for kw in ["証券コード", "コード", "code", "Code", "銘柄"]
            )

            rows = list(reader)
            if not is_header:
                # ヘッダーなし → 最初の行もデータ
                rows.insert(0, header)

            for row in rows:
                if len(row) < 4:
                    continue

                code = str(row[0]).strip()
                name = str(row[1]).strip()

                # 証券コードの正規化（4桁数字）
                code = re.sub(r"[^\d]", "", code)
                if len(code) < 4:
                    continue

                shareholders = []
                # 株主名と保有比率のペアを読み取り
                i = 2
                while i + 1 < len(row):
                    sh_name = str(row[i]).strip()
                    ratio_str = str(row[i + 1]).strip()
                    i += 2

                    if not sh_name or not ratio_str:
                        continue

                    # 比率をパース
                    try:
                        ratio = float(re.sub(r"[%％]", "", ratio_str))
                    except ValueError:
                        continue

                    shareholders.append(Shareholder(
                        name=sh_name,
                        ratio=ratio,
                        source="四季報CSV",
                    ))

                if shareholders:
                    result[code] = shareholders
                    logger.debug(f"  {code} {name}: {len(shareholders)}名の株主")

        logger.info(f"四季報CSV: {len(result)}銘柄の株主データを読込")
        return result

    def parse_and_calculate(
        self,
        filepath: str,
        watchlist: Optional[list[dict]] = None,
        nikko_estimates: Optional[dict[str, float]] = None,
    ) -> list[FIFResult]:
        """
        四季報CSVを読み込み、全銘柄のFIFを一括計算

        Args:
            filepath: CSVファイルパス
            watchlist: 対象銘柄リスト [{"code": "7203", "name": "トヨタ"}, ...]
                       None=CSV内の全銘柄
            nikko_estimates: 日興予想FIF {"7203": 0.75, ...}

        Returns:
            FIFResultのリスト
        """
        calculator = FIFCalculator()
        shareholders_by_code = self.parse_csv(filepath)

        if not shareholders_by_code:
            logger.warning("四季報CSVからデータを取得できませんでした")
            return []

        # ウォッチリストでフィルタ
        if watchlist:
            target_codes = {item["code"] for item in watchlist}
            names_by_code = {item["code"]: item["name"] for item in watchlist}
        else:
            target_codes = set(shareholders_by_code.keys())
            names_by_code = {}

        results = []
        for code, shareholders in shareholders_by_code.items():
            if code not in target_codes:
                continue

            name = names_by_code.get(code, "")
            nikko_fif = nikko_estimates.get(code) if nikko_estimates else None

            fif_result = calculator.calculate(
                code=code,
                name=name,
                shareholders=shareholders,
                nikko_fif=nikko_fif,
                source="四季報CSV",
            )
            results.append(fif_result)

        # コード順でソート
        results.sort(key=lambda r: r.code)

        logger.info(f"FIF一括計算完了: {len(results)}銘柄")
        return results


# =============================================================================
# バッチ処理 & 統合
# =============================================================================

def get_watchlist() -> list[dict]:
    """追加候補 + 除外候補のウォッチリスト"""
    # msci_fetcher.pyの定義と同じ
    additions = [
        {"code": "1803", "name": "清水建設", "type": "addition"},
        {"code": "4062", "name": "イビデン", "type": "addition"},
        {"code": "5831", "name": "しずおかFG", "type": "addition"},
        {"code": "1944", "name": "きんでん", "type": "addition"},
        {"code": "6525", "name": "コクサイエレ", "type": "addition"},
        {"code": "5334", "name": "特殊陶業", "type": "addition"},
        {"code": "6506", "name": "安川電機", "type": "addition"},
        {"code": "4004", "name": "レゾナック", "type": "addition"},
        {"code": "2875", "name": "東洋水産", "type": "addition"},
        {"code": "5838", "name": "楽天銀行", "type": "addition"},
        {"code": "9501", "name": "東京電力HD", "type": "addition"},
        {"code": "5706", "name": "三井金属", "type": "addition"},
        {"code": "3288", "name": "オープンハウスG", "type": "addition"},
        {"code": "1942", "name": "関電工", "type": "addition"},
    ]
    removals = [
        {"code": "4704", "name": "トレンドマイクロ", "type": "removal"},
        {"code": "9023", "name": "東京メトロ", "type": "removal"},
        {"code": "9143", "name": "SGHD", "type": "removal"},
        {"code": "4911", "name": "資生堂", "type": "removal"},
        {"code": "6869", "name": "シスメックス", "type": "removal"},
        {"code": "9042", "name": "阪急阪神HD", "type": "removal"},
        {"code": "1878", "name": "大東建託", "type": "removal"},
        {"code": "3038", "name": "神戸物産", "type": "removal"},
        {"code": "3088", "name": "マツキヨココ", "type": "removal"},
        {"code": "9005", "name": "東急", "type": "removal"},
        {"code": "3092", "name": "ZOZO", "type": "removal"},
        {"code": "5201", "name": "AGC", "type": "removal"},
        {"code": "3064", "name": "モノタロウ", "type": "removal"},
        {"code": "4204", "name": "積水化学", "type": "removal"},
        {"code": "3626", "name": "TIS", "type": "removal"},
        {"code": "4768", "name": "大塚商会", "type": "removal"},
        {"code": "3391", "name": "ツルハHD", "type": "removal"},
        {"code": "8951", "name": "日本ビルファンド", "type": "removal"},
        {"code": "8729", "name": "ソニーFG", "type": "removal"},
        {"code": "7272", "name": "ヤマハ発動機", "type": "removal"},
    ]
    return additions + removals


def batch_calculate(
    shikiho_path: Optional[str] = None,
    use_edinet: bool = False,
    output_path: str = "fif_results.json",
) -> dict:
    """
    全候補銘柄のFIFを一括計算

    Args:
        shikiho_path: 四季報CSVファイルパス
        use_edinet: EDINET APIも使用するか
        output_path: 結果JSON出力パス

    Returns:
        計算結果dict
    """
    watchlist = get_watchlist()
    calculator = FIFCalculator()
    results = []

    # 四季報CSVがあれば優先使用
    shikiho_data = {}
    if shikiho_path and os.path.exists(shikiho_path):
        parser = ShikihoParser()
        shikiho_data = parser.parse_csv(shikiho_path)
        logger.info(f"四季報データ: {len(shikiho_data)}銘柄")

    # EDINETクライアント
    edinet = None
    if use_edinet:
        edinet = EdinetClient()

    for stock in watchlist:
        code = stock["code"]
        name = stock["name"]
        shareholders = []
        source = ""

        # 四季報データがあればそれを使用
        if code in shikiho_data:
            shareholders = shikiho_data[code]
            source = "四季報CSV"
        elif edinet and edinet.api_key:
            # EDINETから取得
            try:
                shareholders = edinet.get_major_shareholders(code)
                source = "EDINET"
            except Exception as e:
                logger.warning(f"EDINET取得失敗: {code} {name} — {e}")

        if shareholders:
            fif_result = calculator.calculate(
                code=code,
                name=name,
                shareholders=shareholders,
                source=source,
            )
            results.append(asdict(fif_result))
        else:
            logger.warning(f"株主データなし: {code} {name}")
            results.append({
                "code": code,
                "name": name,
                "source": "N/A",
                "estimated_fif": None,
                "notes": ["株主データが取得できませんでした"],
            })

    # JSON出力（msci_fetcher.pyが読む形式）
    output = {
        "meta": {
            "generated_at": datetime.now().isoformat(),
            "source": "fif_calculator.py",
            "shikiho_file": shikiho_path,
            "edinet_used": use_edinet,
            "total_stocks": len(results),
        },
        "results": results,
    }

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    logger.info(f"FIF一括計算結果を出力: {output_path}")
    return output


def generate_comparison_table(fif_results: list, nikko_estimates: dict = None) -> str:
    """
    FIF推定値と日興予想の比較表を生成（テキスト出力）

    Args:
        fif_results: FIFResult（またはdict）のリスト
        nikko_estimates: 日興予想FIF {code: fif, ...}

    Returns:
        比較表テキスト
    """
    lines = []
    lines.append("=" * 90)
    lines.append("  FIF推定 vs 日興予想 比較表")
    lines.append("=" * 90)
    lines.append(
        f"  {'コード':<8} {'銘柄名':<16} {'non-FF%':<10} {'FF%':<10} "
        f"{'FIF(旧)':<10} {'FIF(新)':<10} {'日興FIF':<10} {'差分':<8}"
    )
    lines.append("  " + "-" * 82)

    for r in fif_results:
        if isinstance(r, FIFResult):
            d = asdict(r)
        else:
            d = r

        code = d.get("code", "")
        name = d.get("name", "")
        nff = d.get("total_non_free_float_pct", 0)
        ff = d.get("raw_free_float_pct", 0)
        fif_l = d.get("fif_legacy", 0)
        fif_n = d.get("fif_new") or d.get("estimated_fif", 0)
        nikko = d.get("nikko_fif")

        if nikko is None and nikko_estimates:
            nikko = nikko_estimates.get(code)

        nikko_str = f"{nikko:.3f}" if nikko else "-"
        diff_str = ""
        if nikko and fif_n:
            diff = fif_n - nikko
            diff_str = f"{diff:+.3f}"

        lines.append(
            f"  {code:<8} {name:<16} {nff:<10.1f} {ff:<10.1f} "
            f"{fif_l:<10.3f} {fif_n:<10.3f} {nikko_str:<10} {diff_str:<8}"
        )

    lines.append("")
    return "\n".join(lines)


# =============================================================================
# CLI
# =============================================================================

def main():
    parser = argparse.ArgumentParser(
        description="MSCI Japan FIF精密計算エンジン"
    )
    parser.add_argument(
        "--shikiho", default=None,
        help="四季報CSVファイルパス"
    )
    parser.add_argument(
        "--edinet", default=None,
        help="EDINET API で取得する証券コード（単体テスト用）"
    )
    parser.add_argument(
        "--batch", action="store_true",
        help="全候補銘柄の一括FIF計算"
    )
    parser.add_argument(
        "--use-edinet", action="store_true",
        help="バッチ計算でEDINET APIも使用"
    )
    parser.add_argument(
        "--output", default="fif_results.json",
        help="出力JSONファイルパス（デフォルト: fif_results.json）"
    )
    parser.add_argument(
        "--demo", action="store_true",
        help="デモモード（サンプルデータで動作確認）"
    )
    args = parser.parse_args()

    if args.demo:
        run_demo()
        return

    if args.edinet:
        # 単体テスト: 指定銘柄のEDINETデータ取得
        client = EdinetClient()
        shareholders = client.get_major_shareholders(args.edinet)
        if shareholders:
            calc = FIFCalculator()
            result = calc.calculate(
                code=args.edinet,
                name="",
                shareholders=shareholders,
                source="EDINET",
            )
            print(json.dumps(asdict(result), ensure_ascii=False, indent=2))
        else:
            print(f"証券コード {args.edinet} の株主データを取得できませんでした")
        return

    if args.shikiho:
        # 四季報CSVから一括計算
        parser_sh = ShikihoParser()
        watchlist = get_watchlist()
        results = parser_sh.parse_and_calculate(
            filepath=args.shikiho,
            watchlist=watchlist,
        )

        # 結果出力
        output = {
            "meta": {
                "generated_at": datetime.now().isoformat(),
                "source": "fif_calculator.py (四季報CSV)",
                "shikiho_file": args.shikiho,
                "total_stocks": len(results),
            },
            "results": [asdict(r) for r in results],
        }
        with open(args.output, "w", encoding="utf-8") as f:
            json.dump(output, f, ensure_ascii=False, indent=2)

        # 比較表表示
        print(generate_comparison_table(results))
        print(f"\n結果を {args.output} に出力しました")
        return

    if args.batch:
        result = batch_calculate(
            shikiho_path=args.shikiho,
            use_edinet=args.use_edinet,
            output_path=args.output,
        )
        print(generate_comparison_table(result["results"]))
        print(f"\n結果を {args.output} に出力しました")
        return

    # 引数なし → ヘルプ
    parser.print_help()


def run_demo():
    """デモモード: サンプルデータで動作確認"""
    print("=" * 60)
    print("  FIF計算エンジン デモモード")
    print("=" * 60)

    # サンプル株主データ（トヨタ風）
    shareholders = [
        Shareholder(name="日本マスタートラスト信託銀行（信託口）", ratio=12.5, source="demo"),
        Shareholder(name="日本カストディ銀行（信託口）", ratio=7.2, source="demo"),
        Shareholder(name="トヨタ自動車自己株口", ratio=3.8, source="demo"),
        Shareholder(name="豊田自動織機株式会社", ratio=8.5, source="demo"),
        Shareholder(name="日本生命保険相互会社", ratio=3.2, source="demo"),
        Shareholder(name="豊田章男", ratio=1.0, source="demo"),
        Shareholder(name="株式会社デンソー", ratio=4.2, source="demo"),
        Shareholder(name="三井住友海上火災保険", ratio=2.5, source="demo"),
        Shareholder(name="ブラックロック・ジャパン", ratio=3.0, source="demo"),
        Shareholder(name="従業員持株会", ratio=1.5, source="demo"),
    ]

    calc = FIFCalculator()
    result = calc.calculate(
        code="7203",
        name="トヨタ自動車",
        shareholders=shareholders,
        nikko_fif=0.80,
        source="demo",
    )

    print(f"\n銘柄: {result.code} {result.name}")
    print(f"Non-Free-Float合計: {result.total_non_free_float_pct:.1f}%")
    print(f"Free Float: {result.raw_free_float_pct:.1f}%")
    print(f"FIF（従来5%刻み）: {result.fif_legacy:.3f}")
    print(f"FIF（新2.5%刻み）: {result.fif_new:.3f}")
    print(f"日興予想FIF: {result.nikko_fif}")

    print(f"\n--- 株主分類結果 ---")
    for sh in result.shareholders:
        ff_str = "FREE" if sh["is_free_float"] else "NON-FREE"
        print(f"  [{ff_str:8}] {sh['category']:<12} {sh['name']:<30} {sh['ratio']:>5.1f}% — {sh['reason']}")

    if result.notes:
        print(f"\n--- 備考 ---")
        for note in result.notes:
            print(f"  ※ {note}")

    print()


if __name__ == "__main__":
    main()
