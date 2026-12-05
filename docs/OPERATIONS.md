# Operations and live commissioning

This release provides a local paper workstation, reproducible research, and an explicitly enabled live runner. **It has not been commissioned against Danny's authenticated KuCoin account, and no live orders were placed during this rebuild.** Passing automated tests establishes specific software behavior. It does not establish a profitable strategy, regional eligibility, permission to use futures, or confirmed behavior under real exchange failures.

The implementation and its official API references are described in [KUCOIN_API.md](KUCOIN_API.md). Installation commands are in the root README. Run the commands below from the installed project directory; the global `--config` option goes before the command.

## 1. Supported account and deployment

Use **KuCoin Classic Futures, USDT-settled linear perpetuals, one-way positions and isolated margin**. The configured contract identifiers are venue identifiers such as `XBTUSDTM`; a spot symbol is not interchangeable. UTA, cross margin, hedge mode, inverse contracts and delivery futures are outside this release. The program queries account modes and blocks incompatible entries. It does not change modes, transfer money, enable automatic margin deposits, or migrate an account.

Confirm that the specific person, account, location and account family are permitted to use the intended service before deployment. The rebuild has not verified those facts. A passing technical preflight checks the responses it receives; it is not an eligibility determination.

Use one dedicated futures account or subaccount and one live journal writer. Do not place unrelated trades, leave unrelated open orders, run another bot, or make discretionary transfers through that account during a live session. The coordinator requires exact attribution of position size to its own entry and exit fills. External changes can make automatic reconciliation unsafe. Equity loss limits use reported account equity without adjusting for deposits or withdrawals; transfers can distort their interpretation.

Use a non-withdrawal API key with only the account/read and futures permissions necessary for the intended operation. Restrict its IP access at the venue where supported and suitable for the deployment. Confirm actual permission and account-mode responses using read-only preflight. Never put credentials in a configuration JSON, screenshot, source archive, journal, browser field or command-line argument.

The workstation binds to `127.0.0.1:8765` by default. Its controls operate on **paper trading only**. Do not expose the workstation through a public IP, public reverse proxy or router port forward. Local origin/host/session-token protections are defense in depth, not an Internet authentication system. The supplied container configuration publishes the port only on loopback and runs the paper workstation; it is not a live trading service.

## 2. Establish the paper baseline

```text
kucoin-bot --config configs/kucoin.json doctor
kucoin-bot --config configs/kucoin.json doctor --public
kucoin-bot --config configs/kucoin.json markets
kucoin-bot --config configs/kucoin.json scan
kucoin-bot --config configs/kucoin.json serve --open-browser
```

`doctor --public`, `markets` and `scan` use public data. A scan calculates hypothetical flat-account sizing; it does not submit paper or live orders. The workstation starts with new entries paused on every restart. It still manages existing paper positions when quotes are available. Start paper admissions explicitly through the workstation after reviewing its account and data status.

| Control | Effect |
|---|---|
| Scan | Refreshes market decisions. A standalone CLI scan does not admit orders. |
| Start paper entries | Allows future eligible plans into the paper account while limits permit. |
| Pause | Cancels unfilled paper plans and continues managing existing paper exposure. |
| Halt | Persists an admission halt, cancels pending entries, and keeps exits active. |
| Acknowledge gap | Records review of an unobserved period; it does not erase affected trade flags or resume entries. |
| Resume | Requires a review reason, resolved gap status and acceptable current account risk. It does not reset the peak or discard history. |

The shipped policy uses a 5-second management poll and 60-second scan interval. Reads and throttling can make actual observations slower; this is not a hard latency guarantee. Entry decisions use completed 15-minute candles with 60-minute and 240-minute context. The default risk budget is 0.25% of current equity per trade, 1% aggregate open stop risk, 2% daily equity loss and 10% peak-to-current equity drawdown. These are configured admission limits; market gaps, costs, liquidation and execution failure can produce larger realized losses. Live operation is further restricted to **one position at a time**, regardless of the paper portfolio limit.

Decision, quote-age, paper management and live permit times use the same venue-corrected UTC clock. Real scans read fresh time again after fetching a quote; a slow request does not freeze the plan timestamp at the scan's start. Paper status reads use the cached correction and make no network request. Paused, flat startup remains network-free until a scan or exposure management needs public data. Clock synchronization failures block affected admissions; correct the machine clock when the adapter rejects excessive skew.

Paper fills require a later observed quote after the plan was submitted. They use the executable bid/ask with configured adverse slippage, contract multipliers, reserved margin and both transaction fees. Stops trigger on observed mark prices. The simulator does not recreate price paths between observations, liquidation, exchange queues or latency. A missing or substantially delayed observation with open exposure latches reconciliation and marks affected results uncertain. Paper funding coverage remains explicitly `UNVERIFIED`; an advertised next funding rate or a current mark is not an actual historical settlement.

Changing the paper strategy or risk policy requires a new data directory/account experiment. Existing account results must retain the policy that created them. The workstation permits universe edits only while paused and flat. Keep the exact configuration alongside each research or account run.

### Diagnose a scan before changing entry rules

A completed scan does not guarantee an entry. `WATCH` and `NO_TRADE` can be valid outcomes after data passes validation. `BLOCKED` with an unknown regime means analysis stopped before establishing a trend; it must not be interpreted as 25 independently rejected trading setups.

The market table displays the exact reason in each row and summarizes repeated data failures. **Inspect** includes received/required candle counts and time boundaries for all three frames. Counts of 300 alone are insufficient: timestamps, closed status, continuity, OHLC and freshness must also pass. **Export scan diagnostics** downloads these observations, the scan, public-universe settings and clock state; it excludes account balances and trading credentials.

If the reason says `Need 300 15m candles; received 200`, ensure the checkout contains the conservative 200-slot pagination repair and run a fresh scan. The required warmup remains 300 for every timeframe. Do not lower warmup, fabricate missing candles, or relax risk rules to turn a data error into an entry. New contracts may legitimately lack the approximately 50 days required by 300 four-hour candles.

If a candle closes during a live-data download, the scanner makes one bounded catch-up pass for the affected frames and then validates against fresh time. Another boundary crossing or a genuine gap still blocks the decision. More markets and pagination mean more reads; actual scan completion time depends on network latency and rate limiting.

Universe form edits take effect only after **Save universe** succeeds. The worker restarts paused and retains the previous scan for inspection; the interface labels a configuration mismatch. Select **Scan markets** for new results and check its completion timestamp.

## 3. Supply credentials without putting secrets in shell history

The native client reads these process environment variables:

```text
KUCOIN_API_KEY
KUCOIN_API_SECRET
KUCOIN_API_PASSPHRASE
```

The following PowerShell example prompts for each value without displaying it or embedding it in command history. Enter the actual values only at the prompts. They exist in the process environment while the private client uses them; this is not an operating-system secret vault.

```powershell
function Set-KucoinProcessSecret([string]$VariableName) {
    $secretValue = Read-Host $VariableName -AsSecureString
    $secretPointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secretValue)
    try {
        [Environment]::SetEnvironmentVariable(
            $VariableName,
            [Runtime.InteropServices.Marshal]::PtrToStringBSTR($secretPointer),
            "Process"
        )
    }
    finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($secretPointer)
        $secretValue.Dispose()
    }
}

Set-KucoinProcessSecret "KUCOIN_API_KEY"
Set-KucoinProcessSecret "KUCOIN_API_SECRET"
Set-KucoinProcessSecret "KUCOIN_API_PASSPHRASE"
```

After private operations finish, remove the variables or close that terminal:

```powershell
Remove-Item Env:KUCOIN_API_KEY, Env:KUCOIN_API_SECRET, Env:KUCOIN_API_PASSPHRASE -ErrorAction SilentlyContinue
```

The application does not automatically load a `.env` file. Do not assume placing credentials in a file activates private access. Keep process permissions narrow and use the deployment platform's secret manager for an unattended installation. Review sanitized output before sharing any account report; trading balances and order records can still be sensitive without containing credentials.

## 4. Read-only live checks

```text
kucoin-bot --config configs/kucoin.json live preflight
kucoin-bot --config configs/kucoin.json live status
kucoin-bot --config configs/kucoin.json live watch --once
```

`live preflight` authenticates and inspects compatibility, positions, open orders and available USDT margin without sending an order. It requires a globally flat account with no active orders for admission. Fix the reported cause before attempting a live run. Do not clear a database to get around a failed preflight.

`live status` reads saved local observations. It does not fetch fresh exchange state, and a missing journal is reported rather than created by this command. The observed live account-equity checkpoint is the balance evidence; a journal initialization value is not a fetched venue balance.

The saved execution includes its complete `config` snapshot. Preserve it when changing source or settings; it allows the exact original policy to be restored for recovery, including its data directory, rather than trying to infer settings from a hash.

`kucoin-bot live history --limit 100 --output data/live-history.json` exports archived completed executions without credentials or network access. Each archive retains the original plan, instrument, native order identifiers and observed cumulative fill counts. It is written atomically with the terminal transition and retained when a later plan becomes active. Pagination returns `next_cursor`; save that object as a JSON file and pass it through `--cursor PATH` for the next page. This is an execution audit, not a fee/funding-complete statement of live net profit. Reconcile financial results with the venue's fill and account statements.

`live watch` reconciles persisted order IDs and account observations. Without `--safety-writes`, it makes no remote trading mutations. It still owns the local live writer lease and can persist a halt if state is unsafe. Stop a watch before starting another writer for the same live account. Omitting `--once` keeps watching until interrupted.

Confirm the first pilot independently: actual fee tier, contract tick/lot rules, exchange clock, account mode, API permissions, minimum executable size, native stop trigger semantics, position-read timing and own-order cleanup. A software test or a green technical preflight is not evidence of positive expected returns. Use realistic-cost out-of-sample research and sustained paper observation before deciding whether to risk capital.

## 5. Explicit live operation

Only an intentional command containing the exact acknowledgement enables a new live trading session:

```text
kucoin-bot --config configs/kucoin.json live run --ack "I UNDERSTAND LIVE FUTURES ORDERS"
```

This command can place real orders. It is not a dry run. During that explicitly enabled session the runner scans one candidate at a time, stages each exact plan, issues a short-lived one-use permit and consumes it at execution. The session authorizes future qualifying plans until stopped; it is not a per-trade confirmation prompt.

Every cycle reconciles owned protection before scanning. A new entry requires a resolved local lifecycle, no persistent halt, a globally flat venue account, current contract/fee/quote checks, and available risk and margin. The entry is a limit IOC, so no fill or a partial fill is a valid outcome. Exit size is based on the confirmed terminal entry fill. Protection uses separate venue-native, reduce-only, mark-triggered stop and target orders. It is sequential protection, not an atomic exchange OCO bracket.

The journal records each mutation intent before transmission. A timeout does not cause a new client ID or repeated entry. The runner immediately attempts reconciliation of the original intent and keeps admissions halted after uncertainty. A stop that cannot be verified may trigger one attributable reduce-only emergency close. Unexplained position changes or incomplete exit history prevent automatic flattening of an account the bot cannot safely attribute to itself.

The default maximum holding time is 96 entry bars, or 24 hours with 15-minute entries. The live runner persists the deadline from plan creation as a conservative clock anchor; it does not claim that timestamp is the exchange fill time. Native price exits survive a stopped process. Time exits and subsequent reconciliation require the process and network to be running.

## 6. Stop, investigate and recover

Press **Ctrl+C** in the live process to stop new admissions. The runner attempts a final reconciliation. It retains verified native exits for a remaining position; it does not silently liquidate the account or cancel all orders on shutdown. Read the final lifecycle. `STOPPED_REVIEW_REQUIRED` means final protection or cleanup was not confirmed. Inspect the venue account promptly. Killing the process, losing power or losing network connectivity cannot guarantee a successful final reconciliation.

| Condition | Operating response |
|---|---|
| `PROTECTED` | A position remains with both native exits verified at the last observation. Keep monitoring. |
| `PROTECTED_STOP_ONLY` | The stop was verified but target protection was not complete. New admissions remain halted when the failure latched the account. |
| `UNKNOWN` / `HALTED` | Investigate original IDs and account state. Never create a replacement entry to resolve a timeout. |
| `FLAT_PENDING_CLEANUP` | Position is flat but owned exit cancellation/terminal status remains unresolved. Do not open another position. |
| Unexplained position/order | Investigate manual or other-process activity. The bot must not close foreign exposure by guesswork. |
| Daily loss / drawdown halt | Stop new risk. Recovery cannot override a still-breached limit or erase its peak. |

For a previously submitted lifecycle, safety monitoring can explicitly allow narrowly scoped protection, attributable closing and cleanup without admitting new positions:

```text
kucoin-bot --config configs/kucoin.json live watch --safety-writes --ack "I UNDERSTAND LIVE FUTURES ORDERS"
```

This mode can send real reduce-only protective/closing orders and cancel owned orders. It never creates a new entry. Default `live watch` remains remotely read-only.

Once the lifecycle is flat and all venue orders are absent, explicitly review the halt:

```text
kucoin-bot --config configs/kucoin.json live recover --reason "Verified account flat and all original order outcomes resolved"
```

Recovery uses remote reads only. It requires a meaningful reason, a terminal flat lifecycle, no account positions/open orders/stop orders, compatible account settings, the original durable plan configuration where applicable, and current equity within the retained daily and drawdown limits. It refreshes the UTC risk checkpoint and records the review. It does not reset the peak, consume or erase old signal IDs, submit an order, or restart live admissions. A new `live run` with acknowledgement is required afterward.

If configuration changed while a live position existed, the runner continues reconciling the original native triggers and its original persisted holding deadline, while latching new admissions. Restore the recorded configuration before recovery. Do not delete the live journal or select a fresh data directory to bypass an unresolved live position or loss limit.

Daily loss accounting uses **UTC date boundaries**. Display time can be local. Crossing midnight refreshes the daily baseline, but does not automatically clear an existing halt, erase a drawdown peak, or make an unresolved position safe.

## 7. Backups, restore and code rollback

The active account database is `<data_dir>/accounts.sqlite3`. Paper and live are separate namespaces in this database. Each namespace has its own OS writer lease. Use a local filesystem with working file locks; do not run the journal from a network share or a synchronized folder that may replace files underneath SQLite.

Create a consistent online backup through the CLI:

```text
kucoin-bot --config configs/kucoin.json backup --account paper --output backups/accounts-paper-review.sqlite3
kucoin-bot --config configs/kucoin.json backup --account live --output backups/accounts-live-review.sqlite3
```

Each destination must be new. The backup includes the **whole database**, including committed WAL data and both account namespaces if present. `--account` selects an existing namespace for opening/verification; it does not filter the snapshot. The returned receipt includes an integrity result, schema version and SHA-256 checksum. Keep the matching configuration, code release and receipt with the backup. The journal contains trading data and deserves protected storage even though credential fields are rejected.

Never copy only the main SQLite file while its writer is active: recent commits may be in the WAL. The backup command uses SQLite's backup mechanism and verifies the resulting snapshot before publishing it.

For an offline paper restore:

1. Stop every writer/watch using this database. Preserve the latest complete data directory, including any WAL/SHM files, and the current configuration before changing anything.
2. Compare the snapshot's SHA-256 with its receipt and check its integrity using a read-only SQLite connection. For example, `Get-FileHash backups/accounts-paper-review.sqlite3 -Algorithm SHA256` prints the hash in PowerShell.
3. Read the snapshot through `Journal(..., account="paper", read_only=True)` or a SQLite inspection tool before activation. Check the schema, account, position state and policy provenance.
4. Move the old data directory aside. Recreate the **same configured data-directory path**, then copy the selected snapshot there as `accounts.sqlite3`. Preserve the exact matching saved configuration. Do not leave the old database's WAL/SHM next to the restored main file.
5. Start in management-only mode and inspect status. Open paper exposure can require an explicit gap review; restoring a snapshot does not invent the missing price history. New admissions remain paused until deliberately enabled.

Live restore requires additional reconciliation. **A snapshot predating a real order does not contain that order's durable identity.** Restoring it and allowing new entries can misattribute venue exposure. Preserve the newest journal and WAL, inspect the venue's actual orders/fills, and reconcile the missing lifecycle before any new run. An older snapshot is useful for investigation; a successful file integrity check does not authorize live continuation from stale trading state.

For code rollback, retain the installed release and its supported schema/configuration. Stop writers, take a verified snapshot, then use a code version that understands that same journal schema. Never overwrite a live ledger with a legacy application database. The previous v3 spot-oriented/paper database is not imported by this release and must remain separate. Rolling back code is distinct from rolling back trading history.

Transient scans, quote/heartbeat messages and recurring data-failure diagnostics are bounded. Financial transitions, closed trades and consumed signal identities are retained for reconciliation and audit. Monitor available disk space and take backups; do not prune financial identities to reduce file size.

## 8. Current validation boundary

Automated tests exercise contract/margin arithmetic, both fees, funding idempotence, pending reservations, persistent halts, writer exclusivity, crash-safe transitions, uncertain order outcomes, partial fills, exact position attribution, native-stop failure, shutdown, original-policy recovery, read-only recovery and backup verification. Adapter tests use mock transport; execution and runner tests use a fake venue with the real journal.

The Linux cross-process writer lock has been exercised. Windows uses an implemented `msvcrt` lock branch, but this rebuild did not run the packaged application on a Windows machine. Authenticated venue commissioning, real native-protection behavior, account eligibility, end-to-end latency and profitable live performance remain unverified. Research outputs must continue to disclose missing funding/mark history and other modeling limitations.
