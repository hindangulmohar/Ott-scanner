name: OTT scan

on:
  schedule:
    - cron: "7,22,37,52 * * * *"  # every 15 minutes, off the busy :00/:15/:30/:45 marks where GitHub delays runs most
  workflow_dispatch:          # manual run from the Actions tab
    inputs:
      coins:
        description: "Optional: coins to check now, e.g. BTC ETH 4h (leave empty for the full scan)"
        required: false
        default: ""

concurrency:
  group: ott-scan
  cancel-in-progress: false

jobs:
  scan:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - name: Restore alert memory
        if: ${{ inputs.coins == '' }}
        uses: actions/cache@v4
        with:
          path: state.json
          key: ott-state-${{ github.run_id }}
          restore-keys: ott-state-
      - name: Run scanner
        run: python ott_scanner.py
        env:
          TG_TOKEN: ${{ secrets.TG_TOKEN }}
          TG_CHAT_ID: ${{ secrets.TG_CHAT_ID }}
          SCAN_COINS: ${{ inputs.coins }}
          INTERVAL: "15m"        # candle size to scan: 15m, 30m, 1h, 2h, 4h ...
          MAX_AGE_MIN: "30"      # ignore flips older than this (also sets how many recent candles are checked)
