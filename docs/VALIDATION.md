# Verification record

This record separates executed checks from commissioning work. It is not a claim of profitable trading or certified production readiness.

## Scanner repair validated on December 5, 2026

The complete local suite now passes **250 tests**, with Ruff and JavaScript syntax checks passing. The upstream Starlette test-client deprecation warning remains non-failing.

Controlled responses capped at 200 candles reproduced the reported `BLOCKED / UNKNOWN` pattern: the old 500-slot request window returned only 200 of the required 300 candles. Conservative 200-slot pagination retrieves all 300 without reducing the strategy's warmup requirement. Regression coverage includes oldest/newest truncation, reversed response order, 300/501-bar ranges, real gaps at page boundaries, and real-adapter/scanner/evaluator integration over 1 and 25 synthetic markets. Restoring the old 500-slot behavior in-process causes the successful-scan integration cases to fail with `Need 300 15m candles; received 200`.

A separate reproduced boundary race is also corrected: one bounded catch-up fetch refreshes only the frames that closed during retrieval. A further boundary crossing still blocks, and explicit historical decision times remain deterministic. Per-timeframe download observations expose requested boundaries and received/required counts; they never bypass continuity, freshness or indicator checks.

The browser integration now also checks inline failure reasons, the unavailable-contract summary, history-count details, diagnostic JSON export and recovery after complete data returns. The CI run for the exact repair commit provides the browser/Windows/container execution result. Local synthetic tests are not a live KuCoin compatibility result.

The user's screenshot alone did not expose its exact reason. The truncated-response defect is proven under the controlled fixture; confirming it as the cause on the user's machine requires the actual scan reason or a successful post-update scan. Public exchange sampling from this environment was denied, and no access restriction was bypassed. No strategy threshold was relaxed and no real order was placed.

## Executed locally during the rebuild

Environment: Linux, Python 3.12.16, using the installed runtime libraries and the development test tools. The complete application tests passed **231 cases** before publishing the review branch.

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -q
python -m ruff check .
node --check src/kucoin_bot/web/app.js
```

The full test suite passed, Ruff passed, and the browser JavaScript parsed successfully. The test run emitted one upstream Starlette TestClient deprecation warning about future `httpx2` support; it did not affect the completed assertions.

The suite uses synthetic histories, mocked HTTP transport/fake venue behavior, and actual local SQLite storage. It tests long/short entry gates, data gaps and look-ahead independence, costs and contract sizing, funding accounting boundaries, paired exit diagnostics, journal durability/locking/backups, paper restart/exit management, API host/origin/session guards, command/research concurrency, private signing, rate limits, partial fills, uncertain mutations, native protection ownership, recovery and venue-corrected clocks. The live order tests do not contact KuCoin.

Additional executed checks:

- Editable package construction and installation into the test environment using `--no-deps --no-build-isolation`.
- Installed CLI entry point, help, version and offline `doctor` report.
- Standalone wheel construction and packaged web assets.
- Configuration/Compose/CI YAML parsing and documentation-link checks.
- A marker-aware installed-runtime dependency comparison; the newly declared `socksio` proxy dependency was not installed in the local environment.

Using existing dependencies is not evidence of a successful clean dependency resolution. The CI install and package jobs provide that separate check.

## Local checks blocked by the execution environment

**Public KuCoin connectivity:** `doctor --public` stopped during HTTP client construction because the environment's SOCKS proxy requires `socksio`, which was absent. A normal package install now includes `httpx[socks]` and the pinned proxy dependency. The local package source could not supply that wheel. No proxy was bypassed, and no real public exchange response was obtained in this check. Official API documentation was used to verify contracts and endpoint semantics.

**Browser execution:** the local `/usr/bin/chromium` was a launcher without its browser binary. The Playwright test could not start a browser. The committed CI job installs Chromium and runs `tests/browser_smoke.py`; its outcome must be read from the PR's actual checks. The test exercises desktop/mobile layout, signals, the real worker's paper lifecycle, pause with continued exits, journal download, configuration restart, backup and research failures, using a synthetic venue.

**Windows and Docker:** these were not executable locally. The CI matrix covers Windows/Linux on Python 3.12/3.13; the container job builds and starts the installed image, checks its healthy paused paper state and retains logs on failure. A workflow definition alone is not proof that these checks passed; inspect the specific commit's check results.

## Explicitly unverified

- Private API credentials, real account family/permissions, margin modes and eligibility.
- Actual exchange matching, native protection activation, partial fills, server-side cancellation races and live outage recovery on this account.
- Real historical or forward net profitability, complete funding attribution, historical mark-trigger paths and liquidation behavior.
- A complete live financial statement separating per-trade fees/funding from unrelated cash flows. The live archive is order-lifecycle evidence; venue statements remain the financial source of truth.
- Continuous availability, private WebSocket/event delivery, external alerts and unattended operational response.

The default application remains a paused paper workstation. Use the [operations guide](OPERATIONS.md) for the separate, explicit account-commissioning process. Read [research limitations](RESEARCH.md) before interpreting any return or expectancy estimate.
