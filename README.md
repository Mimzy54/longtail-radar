# LongTail Radar

**Which long-tail Solana tokens are about to matter — and which are traps?**

LongTail Radar is an autonomous agent that scans Solana's long tail and audits every token for rug-shaped risk. It fuses CoinGecko onchain pool data with on-chain facts from Solana itself (mint/freeze authority, holder concentration), cross-checks token names against 198 protocols that have issued **no token** (impostor detection), and writes a plain-language brief where every verdict cites the exact values that produced it. An append-only decision log makes every score re-derivable.

Built for the **CoinGecko × Superteam "Long Tail" hackathon** (AI Agents track), December 2026.

![Radar board](screenshots/1-board.png)

## Quick start (judges: under a minute)

```bash
python3 src/agent.py            # one live scan cycle (stdlib only, no installs)
python3 -m http.server 8000     # then open http://localhost:8000/web/
```

Optional: `python3 src/agent.py --watch 3600` runs hourly cycles. The dashboard also renders from the committed `data/radar.json` snapshot with no network at all.

Check any single token on demand (same audit, any Solana mint):

```bash
python3 src/agent.py --check <mint-address>
```

The verdict prints with every flag's evidence, appends to the decision log, and is saved to `data/checks.json` so the dashboard's paste-a-mint panel can show it.

## What the agent does each cycle

1. Pulls CoinGecko onchain **trending + new pools** for Solana (liquidity, 24h volume, unique traders, pool age, FDV, price change), then enriches each token with CoinGecko **token info** (real name/symbol, GT score, holder count + top-10 distribution), **aggregate liquidity across all its pools**, and **hourly OHLCV** for the board sparklines.
2. For every token, reads **Solana RPC** facts: mint authority, freeze authority, and owner-aware top-10 holder share (below).
3. Runs the **caution audit** (below) and the **impostor cross-check**.
4. Ranks by **opportunity score** (momentum minus risk), writes `reports/brief-<utc>.md`, appends every verdict + evidence to `data/decision-log.jsonl`, and refreshes the dashboard data.

First live scan (10 Dec 2026, 20:57 UTC, keyless): 25 tokens, 4 rated TRAP, 50 evidence flags. Keyed scans followed (CoinGecko Pro Analyst endpoints, OHLCV sparklines + paste-a-mint checks added). Final scan (11 Dec 2026, 07:27 UTC): **30 tokens, 4 TRAP, 71 evidence flags**, with real token names, GT scores, holder distributions, aggregate pool liquidity and 24h sparklines attached to every record. Example catch — **NEURABOOK**: $15,993 liquidity, 24h volume 83.3× its liquidity, pool 22.9 hours old, +133.3% on the day, top-10 holders 35%; even across all 19 of its pools, aggregate liquidity is only $27,495. Rated TRAP (risk 72) with each value logged and sourced to the exact CoinGecko endpoint. (Solana RPC holder calls were rate-limited this cycle, so holder concentration uses CoinGecko's distribution with the owner-aware pool-vault adjustment marked unavailable — stated on every affected flag, not hidden.)

![Decision log](screenshots/2-decision-log-crop.png)

![Paste-a-mint check](screenshots/3-paste-check.png)

## The caution audit (published thresholds)

Every flag is emitted with its observed value, threshold, and source. Severity points: critical 30, high 18, medium 9, low 4; risk caps at 100.

| Rule | Threshold | Why it matters |
|---|---|---|
| Thin liquidity | < $10k critical · < $50k high · < $250k medium | Exit slippage; cheap rugs |
| Wash-volume suspicion | vol/liq > 20× high · > 8× medium | Volume manufactured against shallow depth |
| New pool | < 24h high · < 7d medium | No track record |
| Bot-like activity | txns/unique-trader > 8 | Few wallets churning |
| Extreme volatility | \|24h\| > 100% | Gap risk |
| FDV/liquidity gap | > 100× | Paper value vs real exit depth |
| Mint authority active | authority ≠ null | Supply can be inflated |
| Freeze authority active | authority ≠ null | Holders can be frozen |
| Holder concentration | top-10 > 50% high · > 30% medium | Coordinated exit risk |
| Possible impostor | name matches a tokenless protocol | Protocol issued no token — this isn't theirs |

**Impostor detection, with the confusion resolved:** our board of 198 pre-token protocols (from a DefiLlama snapshot analysis) lists projects that have *not* issued tokens. A Solana token trading under such a name is flagged critical — unless it is shaped like a legitimate vault/share token (e.g. Morpho vault shares named after a curator), which gets a "verify the issuer" note instead of an accusation. CoinGecko `/search` supports the resolution.

**Owner-aware holder concentration:** the 20 largest token accounts are resolved to their owners via Solana RPC (`getTokenLargestAccounts` + `getMultipleAccounts`, jsonParsed). A largest account is excluded as an AMM pool vault only where that is determinable — its owner equals one of the token's CoinGecko pool addresses, or the account itself is a pool address. The adjusted top-10 share is computed over the largest non-vault accounts; raw and adjusted shares are both logged, with per-account evidence. The exclusion math is unit-tested (fixture: raw 85% → adjusted 35% with two vaults excluded).

**Honest limitations:** vaults held by program-derived authorities that do not equal a pool address cannot be proven to be vaults from public RPC data alone, so they stay counted in the adjusted share. Public RPC endpoints also rate-limit `getTokenLargestAccounts`; when throttled, concentration falls back to CoinGecko token-info's holder distribution (top_10, capped at 100%) with the adjustment marked unavailable in the flag note — stated, never silent. Authority flags on bridged assets (e.g. wrapped ETH) correctly identify bridge mint rights — a real trust assumption, shown rather than hidden. This is a risk screen, not financial advice.

## How Coingecko API is used

Verified live on 10 Dec 2026 against the hackathon Analyst key (ping returns "(V3) To the Moon!"; keyed onchain calls return via `pro-api.coingecko.com`). The key itself is kept private in secure storage — it never appears in this repo, in code, in logs, or in `.env` files committed anywhere; our runs reach it only through a local helper CLI, and public-repo users can supply their own key via the `COINGECKO_API_KEY` environment variable. Analyst access runs to **31 Dec 2026**.

Endpoints actually called (all on the Solana network):

- **`GET /onchain/networks/solana/trending_pools`** and **`GET /onchain/networks/solana/new_pools`** — the scan universe: liquidity (`reserve_in_usd`), 24h/1h volume, unique traders, transactions, pool creation time, FDV, price change. These drive the caution audit and opportunity score.
- **`GET /onchain/networks/solana/tokens/{address}/info`** — real token name/symbol (materially improves impostor detection), CoinGecko GT score, holder count, categories. Recorded as evidence context; published caution thresholds are unchanged by it.
- **`GET /onchain/networks/solana/tokens/{address}/pools`** — aggregate liquidity and pool count across all of a token's pools, so a single deep pool can't hide shallow total depth.
- **`GET /onchain/networks/solana/pools/{address}/ohlcv/hour`** — 24 hourly candles per token, rendered as the board's 24h-trend sparklines (verified live: 24 rows returned).
- **`GET /onchain/networks/solana/pools/{address}`** — single-pool refresh to re-verify a flagged pool's stats.
- **`GET /search`** — resolving name collisions in the impostor check (vault tokens vs impostors); top listed-coin matches are attached to the flag as evidence.

Every record is attributed per source (`data_source: coingecko-pro` vs `geckoterminal-public`, endpoint, UTC timestamp) in `data/radar.json` and the decision log. With no key available, the data layer falls back to the GeckoTerminal public mirror of the same CoinGecko onchain dataset (identical schemas) so judges can run it with zero setup. CoinGecko data is attributed in the dashboard and briefs.

## How Solana is used

- **Solana RPC** (`getAccountInfo` parsed mint, `getTokenLargestAccounts`, `getMultipleAccounts`): mint/freeze authority status and owner-aware holder concentration for every scanned token — on-chain facts that decide three high-severity rules. Pool addresses from CoinGecko token-pools are the reference set for vault exclusion.
- All pool/DEX data is Solana-native (network id `solana`): Raydium/Orca/Meteora pools, SPL token mints, Solana trader counts.
- **Paste-any-mint check mode** (`--check <mint>` + dashboard panel): the identical audit for any Solana mint on demand.

## What was built from 1 Dec (existing-project disclosure)

LongTail Radar is a new project built during the hackathon window (10–15 Dec 2026). It reuses one prior asset as *input data*: a board of 198 tokenless protocols with implied launch values, produced by our earlier token-radar analysis of a DefiLlama snapshot (make.fun entry, judge-rated). Everything else — the CoinGecko onchain data layer, caution audit v2, impostor detection, the agent, briefs, decision log, and dashboard — is new code written for this hackathon. The tokenless board is used solely as the impostor cross-check reference.

## Repository layout

```
src/fetch.py     data layer (CoinGecko onchain + Solana RPC)
src/caution.py   caution audit v2 + impostor check (published thresholds)
src/agent.py     the agent: scan → audit → brief → decision log
web/index.html   dashboard (static, reads data/radar.json)
data/            radar.json snapshot, checks.json (paste-checks), decision-log.jsonl, tokenless-board.json
reports/         dated agent briefs
screenshots/     board + decision-log + paste-check captures
```

## Setup

Python 3.10+ (standard library only). Copy `.env.example` to `.env` and add your CoinGecko API key if you have one — the agent runs without it. Never commit real keys (`.env` is gitignored).

MIT licensed. CoinGecko data © CoinGecko, attributed per their guide.
