# kraken-portfolio-rebalancer

A bot that rebalances my kraken crypto portfolio based on a google sheet and executes when a telegram bot receives a message from me.

app.py -> FastAPI backend (API server)
bot.py -> Telegram bot (triggers the rebalance via /rebalance and /cancel_rebalance)
rebalancer.py -> Core logic (generate plan + execute trades with sequential sell/buy ordering, timeouts, and market fallback)
sheets.py -> Reads target allocations from Google Sheet
kraken.py -> Kraken exchange wrapper (via ccxt)

In the Signals sheet, set Column B by hand to `Long` or `Short`; Column C is a
positive percentage of capital. Telegram signal updates still write `Long`.
Signal updates rewrite `WTI`, `WTI OIL`, and `WTIOIL` to Kraken spot `WTIC`.
Shorts use 2x spot margin (Kraken's minimum leverage): a 25% short reserves 25%
of capital and opens twice that amount in notional. The Kraken API key must have
margin trading permission. Shorts incur Kraken's opening fee plus the 4-hour
rollover fee.

The Signals sheet splits account equity between RSPS (N2) and SDCA (N3).
N2 remains available for display and current-split comparison. RSPS investable
sizing matches Signals!B2 exactly: E2 − I3 − Q6, with no N2 multiplier. Q6 is
SDCA's manually tracked Kraken cash. Q3 (SDCA USD Left) is a manual planning
balance, not a Kraken balance; the bot does not change Q3 or Q6. SDCA buy
sizing uses Q3 and BTC tracked in Q7 (Kraken) and Q8 (cold storage).
Set `TREZOR_BTC_ADDRESS` in `.env` to a single Bitcoin address (`bc1`, `3`, or
`1` prefix). The bot reads its confirmed plus unconfirmed balance from
mempool.space. Always withdraw BTC to this same address so the tracked cold
balance remains accurate. An unset or empty address is treated as a zero
cold-wallet balance.
For live execution progress, make the bot token available to the API service as
`TELEGRAM_KRAKEN_PORTFOLIO_REBALANCER_BOT_HTTP_TOKEN`.

SDCA trades are manual and require Telegram confirmation:

- `/sdca` reads the signed decimal in Signals!Q4. Positive values buy that
  fraction of Q3 (USD Left); negative values sell that fraction of total SDCA
  BTC (Q7 + Q8). The bot sells only free BTC on Kraken and reports how much
  more BTC must be moved from cold storage when the target exceeds the Kraken
  balance.
- SDCA buy plans check Kraken's available USD before confirmation. If funds
  are short, the bot reports the amount to convert or fund and asks you to run
  `/sdca` again after the balance is updated; it does not convert automatically.
- `/sdcaSet <value>` manually overrides Q4. Values greater than 1 (or with a
  `%` suffix) are treated as percentages; values between -1 and 1 are treated
  as decimal fractions. For example, `/sdcaSet 8.05` and `/sdcaSet 0.0805`
  both store `0.0805`; `/sdcaSet 0` clears the change.

After an SDCA buy, the bot reports the filled BTC amount for manual withdrawal
to cold storage. `/updateCurrentAllocations` refreshes the SDCA balance cells
and records RSPS BTC quantity in E5. A successful real SDCA fill clears Q4;
dry-runs, no-ops, and trades that fail before a fill leave it unchanged.
