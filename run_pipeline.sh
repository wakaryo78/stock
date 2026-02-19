#!/usr/bin/env bash
# =============================================================================
# MSCI Japan リバランスモニター — 自動化パイプライン（Task 5）
#
# 使い方:
#   chmod +x run_pipeline.sh
#   ./run_pipeline.sh [--with-edinet] [--send-email] [--shikiho <path>]
#
# cron設定例（毎営業日 18:00 JST に実行）:
#   0 18 * * 1-5 /path/to/run_pipeline.sh >> /path/to/cron.log 2>&1
#
# 実行フロー:
#   1. yfinanceで株価・ADTV更新
#   2. (オプション) EDINET APIで大量保有報告書の新着チェック
#   3. (オプション) 四季報CSVからFIF再計算
#   4. FIF分析結果をmsci_fetcher.pyにマージしてJSON更新
#   5. 閾値ブリーチ時にメール送信
# =============================================================================

set -euo pipefail

# --- 設定 ---
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHON="${PYTHON:-python3}"
LOG_DIR="${SCRIPT_DIR}/logs"
TIMESTAMP="$(date +%Y%m%d_%H%M%S)"
LOG_FILE="${LOG_DIR}/pipeline_${TIMESTAMP}.log"

# 出力ファイル
FIF_RESULTS="${SCRIPT_DIR}/fif_results.json"
MSCI_JSON="${SCRIPT_DIR}/msci_data.json"
MSCI_CSV="${SCRIPT_DIR}/msci_data.csv"

# デフォルトオプション
USE_EDINET=false
SEND_EMAIL=false
SHIKIHO_PATH=""

# --- 引数パース ---
while [[ $# -gt 0 ]]; do
    case "$1" in
        --with-edinet)
            USE_EDINET=true
            shift
            ;;
        --send-email)
            SEND_EMAIL=true
            shift
            ;;
        --shikiho)
            SHIKIHO_PATH="$2"
            shift 2
            ;;
        --help)
            echo "使い方: $0 [--with-edinet] [--send-email] [--shikiho <path>]"
            echo ""
            echo "オプション:"
            echo "  --with-edinet    EDINET APIで大量保有報告書もチェック"
            echo "  --send-email     閾値ブリーチ時にメール送信"
            echo "  --shikiho <path> 四季報CSVファイルパス"
            exit 0
            ;;
        *)
            echo "不明なオプション: $1"
            exit 1
            ;;
    esac
done

# --- ログディレクトリ作成 ---
mkdir -p "${LOG_DIR}"

# --- ロギング関数 ---
log() {
    local msg="[$(date '+%Y-%m-%d %H:%M:%S')] $1"
    echo "$msg" | tee -a "$LOG_FILE"
}

log_error() {
    local msg="[$(date '+%Y-%m-%d %H:%M:%S')] [ERROR] $1"
    echo "$msg" | tee -a "$LOG_FILE" >&2
}

# --- 開始 ---
log "=========================================="
log "MSCI Japan リバランスモニター パイプライン開始"
log "=========================================="
log "スクリプトディレクトリ: ${SCRIPT_DIR}"
log "Python: ${PYTHON}"
log "EDINET使用: ${USE_EDINET}"
log "メール送信: ${SEND_EMAIL}"
log "四季報CSV: ${SHIKIHO_PATH:-なし}"

# --- Step 1: FIF計算（四季報CSV / EDINET） ---
FIF_ARGS=""
if [[ -n "$SHIKIHO_PATH" ]]; then
    if [[ -f "$SHIKIHO_PATH" ]]; then
        FIF_ARGS="--shikiho ${SHIKIHO_PATH}"
        log "Step 1: 四季報CSVからFIF計算 (${SHIKIHO_PATH})"
    else
        log_error "四季報CSVが見つかりません: ${SHIKIHO_PATH}"
    fi
fi

if [[ "$USE_EDINET" == "true" ]]; then
    FIF_ARGS="${FIF_ARGS} --use-edinet"
fi

if [[ -n "$FIF_ARGS" ]]; then
    log "Step 1: FIF計算実行中..."
    if ${PYTHON} "${SCRIPT_DIR}/fif_calculator.py" --batch ${FIF_ARGS} --output "${FIF_RESULTS}" >> "$LOG_FILE" 2>&1; then
        log "Step 1: FIF計算完了 → ${FIF_RESULTS}"
    else
        log_error "Step 1: FIF計算に失敗しました（フォールバック: 既存FIF結果を使用）"
    fi
else
    log "Step 1: FIF計算スキップ（四季報CSV/EDINETオプションなし）"
fi

# --- Step 2: yfinanceでデータ取得 + FIF結果マージ ---
log "Step 2: yfinanceでデータ取得中..."

FETCH_ARGS="--output-json ${MSCI_JSON} --output-csv ${MSCI_CSV}"

# FIF結果があればマージ
if [[ -f "$FIF_RESULTS" ]]; then
    FETCH_ARGS="${FETCH_ARGS} --fif-results ${FIF_RESULTS}"
    log "Step 2: FIF分析結果をマージ"
fi

# メール送信
if [[ "$SEND_EMAIL" == "true" ]]; then
    FETCH_ARGS="${FETCH_ARGS} --send-email"
fi

if ${PYTHON} "${SCRIPT_DIR}/msci_fetcher.py" ${FETCH_ARGS} >> "$LOG_FILE" 2>&1; then
    log "Step 2: データ取得・JSON更新完了"
else
    log_error "Step 2: データ取得に失敗しました"
    log "Step 2: フォールバック — デモデータで出力"
    ${PYTHON} "${SCRIPT_DIR}/msci_fetcher.py" --dry-run ${FETCH_ARGS} >> "$LOG_FILE" 2>&1 || true
fi

# --- Step 3: 結果確認 ---
if [[ -f "$MSCI_JSON" ]]; then
    FILE_SIZE=$(wc -c < "$MSCI_JSON")
    log "Step 3: msci_data.json 生成完了 (${FILE_SIZE} bytes)"
else
    log_error "Step 3: msci_data.json が生成されませんでした"
fi

if [[ -f "$MSCI_CSV" ]]; then
    LINE_COUNT=$(wc -l < "$MSCI_CSV")
    log "Step 3: msci_data.csv 生成完了 (${LINE_COUNT} 行)"
fi

# --- Step 4: 古いログのクリーンアップ（30日以上前） ---
find "${LOG_DIR}" -name "pipeline_*.log" -mtime +30 -delete 2>/dev/null || true
log "Step 4: 古いログをクリーンアップ"

# --- 完了 ---
log "=========================================="
log "パイプライン完了"
log "  JSON: ${MSCI_JSON}"
log "  CSV:  ${MSCI_CSV}"
log "  ログ: ${LOG_FILE}"
log "=========================================="
