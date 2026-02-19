# MSCI Japan Rebalancing Monitor

## Project Context
日本株ヘッジファンドPM向けのMSCI Japan Standard Index リバランス予測ツール。
FIF（Foreign Inclusion Factor）の精密推定が最重要課題。

## Tech Stack
- Python 3.10+, yfinance, pandas, requests, beautifulsoup4
- Frontend: Vanilla HTML/CSS/JS
- Data: EDINET API, 四季報CSV, yfinance

## Coding Conventions
- Comments in Japanese
- Error handling: graceful degradation (API failure → fallback to cached data)
- File encoding: UTF-8 (BOM for CSV output)
- JSON output must maintain backward compatibility with dashboard.html

## Key Files
- msci_fetcher.py: Data fetcher (yfinance → JSON)
- fif_calculator.py: FIF precision engine (shareholder classification)
- dashboard.html: Browser dashboard (reads JSON)
- FIF_METHODOLOGY_NOTE.md: Methodology reference

## Environment Variables
- EDINET_API_KEY: EDINET API subscription key
- SENDGRID_API_KEY: For email alerts (optional)

## Important Domain Knowledge
- MSCI FIF for Japan: Insurance companies >2% = non-free-float
- Trust bank custodian accounts = free-float (pension/investment trust)
- Trust bank retirement benefit trust = non-free-float
- Cross-shareholdings (持合い) with banks = non-free-float
- FIF rounding: NEW rule from Aug 2025 QIR (2.5%/0.5%/0.1% steps)
