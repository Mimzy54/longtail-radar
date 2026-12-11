"""Data layer for LongTail Radar.

Sources (all read-only; no API key is ever stored in this repo):

1. **CoinGecko Pro (keyed, preferred)** — the hackathon Analyst key lives in
   secure storage and reaches requests only through a local helper CLI
   (`coingecko.py`, path overridable via COINGECKO_HELPER). This module calls
   the helper as a subprocess and parses its JSON; the key itself never
   enters this process, the code, logs, or the repo. Endpoints used:
   `/onchain/networks/solana/trending_pools`, `.../new_pools`,
   `.../tokens/{address}/pools`, `.../pools/{address}`,
   `.../tokens/{address}/info`, and `/search`.
   Public-repo users with their own key can instead set COINGECKO_API_KEY
   in the environment and the same endpoints are called directly.
2. **GeckoTerminal public mirror (keyless fallback)** — CoinGecko's DEX data
   product; the onchain endpoints share schemas, so the radar still runs
   with no key at all.
3. **Solana mainnet RPC (public)** — mint/freeze authority and holder
   concentration: on-chain facts CoinGecko does not expose directly.

Every record carries `data_source` ("coingecko-pro" or
"geckoterminal-public"), its source endpoint, and a UTC timestamp, so
flags in the decision log are reproducible and attributable.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

GT_BASE = "https://api.geckoterminal.com/api/v2"
CG_ONCHAIN_BASE = "https://pro-api.coingecko.com/api/v3/onchain"
CG_BASE = "https://api.coingecko.com/api/v3"
SOLANA_RPC = os.environ.get("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
NETWORK = "solana"

_DEFAULT_HELPER = Path.home() / "workspace/custom-connectors/custom.coingecko/bin/coingecko.py"
_HELPER_OK: bool | None = None  # cached availability probe


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get(url: str, headers: dict | None = None) -> dict:
    h = {"accept": "application/json", "User-Agent": "longtail-radar/0.2 (hackathon build)"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


# ---------------------------------------------------------------------------
# Keyed CoinGecko via secure helper (our runs) / env key (repo users)
# ---------------------------------------------------------------------------

def _helper_path() -> Path | None:
    env = os.environ.get("COINGECKO_HELPER")
    p = Path(env) if env else _DEFAULT_HELPER
    return p if p.is_file() else None


def _helper(*args: str) -> dict:
    """Call the CoinGecko helper CLI; the key stays inside secure storage."""
    p = _helper_path()
    if p is None:
        raise RuntimeError("CoinGecko helper not found")
    out = subprocess.run([sys.executable, str(p), *args],
                         capture_output=True, text=True, timeout=90)
    if out.returncode != 0:  # one retry: transient upstream failures happen
        time.sleep(2)
        out = subprocess.run([sys.executable, str(p), *args],
                             capture_output=True, text=True, timeout=90)
    if out.returncode != 0:
        raise RuntimeError(f"helper {' '.join(args)} failed: {out.stderr.strip()[:200]}")
    return json.loads(out.stdout)


def helper_available() -> bool:
    """Probe once per process: helper present and key verified by /ping."""
    global _HELPER_OK
    if _HELPER_OK is None:
        try:
            _HELPER_OK = "Moon" in str(_helper("ping").get("gecko_says", ""))
        except Exception:
            _HELPER_OK = False
    return _HELPER_OK


def data_mode() -> str:
    if helper_available():
        return "coingecko-pro"
    if os.environ.get("COINGECKO_API_KEY"):
        return "coingecko-pro"
    return "geckoterminal-public"


def onchain_base() -> tuple[str, dict]:
    """Direct-HTTP base for env-key / keyless runs (helper bypasses this)."""
    key = os.environ.get("COINGECKO_API_KEY")
    if key:
        return CG_ONCHAIN_BASE, {"x-cg-pro-api-key": key}
    return GT_BASE, {}


# ---------------------------------------------------------------------------
# Pool normalisation (shared by helper + direct paths)
# ---------------------------------------------------------------------------

def _normalise_pool(p: dict, inc: dict, source: str, mode: str) -> dict:
    a = p.get("attributes", {})
    bt_id = p.get("relationships", {}).get("base_token", {}).get("data", {}).get("id", "")
    bt = inc.get(bt_id, {})
    # Helper responses carry no `included` block: the token address is the
    # relationship id ("solana_<address>") and the symbol leads the pool
    # name ("TWO / SOL"). Real name/symbol are enriched via token-info.
    token_address = bt.get("address") or (bt_id.split("_", 1)[1] if "_" in bt_id else None)
    symbol = bt.get("symbol") or (a.get("name") or "").split(" / ")[0] or None
    tx = (a.get("transactions") or {}).get("h24") or {}
    return {
        "pool_address": a.get("address"),
        "pool_name": a.get("name"),
        "dex_id": (p.get("relationships", {}).get("dex", {}).get("data", {}) or {}).get("id"),
        "token_address": token_address,
        "token_symbol": symbol,
        "token_name": bt.get("name") or symbol,
        "price_usd": _f(a.get("base_token_price_usd")),
        "liquidity_usd": _f(a.get("reserve_in_usd")),
        "fdv_usd": _f(a.get("fdv_usd")),
        "market_cap_usd": _f(a.get("market_cap_usd")),
        "volume_24h_usd": _f((a.get("volume_usd") or {}).get("h24")),
        "price_change_24h_pct": _f((a.get("price_change_percentage") or {}).get("h24")),
        "price_change_1h_pct": _f((a.get("price_change_percentage") or {}).get("h1")),
        "txns_24h": (tx.get("buys") or 0) + (tx.get("sells") or 0),
        "unique_traders_24h": tx.get("unique_traders"),
        "pool_created_at": a.get("pool_created_at"),
        "data_source": mode,
        "source": source,
        "fetched_at": _now(),
    }


_KIND_CMD = {"trending_pools": "trending-pools", "new_pools": "new-pools"}


def fetch_pools(kind: str = "trending_pools", pages: int = 2) -> list[dict]:
    """kind: trending_pools | new_pools. Returns normalised pool dicts."""
    mode = data_mode()
    out: list[dict] = []
    for page in range(1, pages + 1):
        if mode == "coingecko-pro" and helper_available():
            d = _helper(_KIND_CMD[kind], NETWORK, str(page))
            source = (f"CoinGecko Pro GET /onchain/networks/{NETWORK}/{kind}?page={page} "
                      "(Analyst key via secure helper)")
            inc: dict = {}
        else:
            base, headers = onchain_base()
            url = f"{base}/networks/{NETWORK}/{kind}?include=base_token,quote_token&page={page}"
            d = _get(url, headers)
            source = url
            inc = {i["id"]: i.get("attributes", {}) for i in d.get("included", [])}
        for p in d.get("data", []):
            out.append(_normalise_pool(p, inc, source, mode))
        time.sleep(0.6 if mode == "coingecko-pro" else 1.2)
    return out


def fetch_token_info(token_address: str) -> dict:
    """CoinGecko token info: real name/symbol, GT score, holder count.

    Keyed-only richness (gt_score, holders) is recorded as evidence
    context; it does not change the published caution thresholds.
    """
    mode = data_mode()
    if mode == "coingecko-pro" and helper_available():
        d = _helper("token-info", NETWORK, token_address)
        source = (f"CoinGecko Pro GET /onchain/networks/{NETWORK}/tokens/{token_address}/info "
                  "(Analyst key via secure helper)")
    else:
        base, headers = onchain_base()
        source = f"{base}/networks/{NETWORK}/tokens/{token_address}/info"
        d = _get(source, headers)
    a = (d.get("data") or {}).get("attributes", {})
    holders = a.get("holders") or {}
    dist = holders.get("distribution_percentage") or {}
    return {
        "token_name": a.get("name"),
        "token_symbol": a.get("symbol"),
        "coingecko_coin_id": a.get("coingecko_coin_id"),
        "gt_score": a.get("gt_score"),
        "gt_verified": a.get("gt_verified"),
        "holders_count": holders.get("count"),
        "holders_top10_pct": _f(dist.get("top_10")),
        "categories": a.get("categories"),
        "data_source": mode,
        "source": source,
        "fetched_at": _now(),
    }


def fetch_token_pools(token_address: str) -> dict:
    """All pools for a token: aggregate liquidity + pool count context."""
    mode = data_mode()
    if mode == "coingecko-pro" and helper_available():
        d = _helper("token-pools", NETWORK, token_address)
        source = (f"CoinGecko Pro GET /onchain/networks/{NETWORK}/tokens/{token_address}/pools "
                  "(Analyst key via secure helper)")
    else:
        base, headers = onchain_base()
        source = f"{base}/networks/{NETWORK}/tokens/{token_address}/pools"
        d = _get(source, headers)
    pools = d.get("data", [])
    agg = sum(_f((p.get("attributes") or {}).get("reserve_in_usd")) or 0 for p in pools)
    return {
        "pool_count": len(pools),
        "aggregate_liquidity_usd": round(agg, 2),
        "pool_addresses": [(p.get("attributes") or {}).get("address") for p in pools
                           if (p.get("attributes") or {}).get("address")],
        "data_source": mode,
        "source": source,
        "fetched_at": _now(),
    }


def fetch_token_pools_detail(token_address: str) -> list[dict]:
    """Normalised pools for one token (deepest first) — paste-a-mint mode."""
    mode = data_mode()
    if mode == "coingecko-pro" and helper_available():
        d = _helper("token-pools", NETWORK, token_address)
        source = (f"CoinGecko Pro GET /onchain/networks/{NETWORK}/tokens/{token_address}/pools "
                  "(Analyst key via secure helper)")
        inc: dict = {}
    else:
        base, headers = onchain_base()
        source = f"{base}/networks/{NETWORK}/tokens/{token_address}/pools?include=base_token,quote_token"
        d = _get(source, headers)
        inc = {i["id"]: i.get("attributes", {}) for i in d.get("included", [])}
    pools = [_normalise_pool(p, inc, source, mode) for p in d.get("data", [])]
    for p in pools:
        p["token_address"] = token_address
    pools.sort(key=lambda p: p.get("liquidity_usd") or 0, reverse=True)
    return pools


def fetch_ohlcv(pool_address: str, limit: int = 24) -> dict:
    """Hourly OHLCV closes for sparkline rendering (CoinGecko onchain)."""
    mode = data_mode()
    if mode == "coingecko-pro" and helper_available():
        d = _helper("ohlcv", NETWORK, pool_address, "hour", str(limit))
        source = (f"CoinGecko Pro GET /onchain/networks/{NETWORK}/pools/{pool_address}"
                  f"/ohlcv/hour?limit={limit} (Analyst key via secure helper)")
    else:
        base, headers = onchain_base()
        source = f"{base}/networks/{NETWORK}/pools/{pool_address}/ohlcv/hour?limit={limit}"
        d = _get(source, headers)
    rows = ((d.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
    # rows: [ts, open, high, low, close, volume], newest first upstream
    closes = [float(r[4]) for r in reversed(rows) if len(r) >= 5]
    return {"closes": closes, "points": len(closes), "timeframe": "hour",
            "data_source": mode, "source": source, "fetched_at": _now()}


def fetch_pool(pool_address: str) -> dict:
    """Single-pool refresh (used to re-verify a flagged pool's stats)."""
    mode = data_mode()
    if mode == "coingecko-pro" and helper_available():
        d = _helper("pool", NETWORK, pool_address)
        source = (f"CoinGecko Pro GET /onchain/networks/{NETWORK}/pools/{pool_address} "
                  "(Analyst key via secure helper)")
    else:
        base, headers = onchain_base()
        source = f"{base}/networks/{NETWORK}/pools/{pool_address}"
        d = _get(source, headers)
    data = d.get("data") or {}
    inc = {i["id"]: i.get("attributes", {}) for i in d.get("included", [])}
    return _normalise_pool(data, inc, source, mode)


def fetch_token_onchain(token_address: str) -> dict:
    base, headers = onchain_base()
    url = f"{base}/networks/{NETWORK}/tokens/{token_address}"
    d = _get(url, headers)
    a = (d.get("data") or {}).get("attributes", {})
    return {
        "total_supply": a.get("total_supply"),
        "fdv_usd": _f(a.get("fdv_usd")),
        "market_cap_usd": _f(a.get("market_cap_usd")),
        "total_reserve_in_usd": _f(a.get("total_reserve_in_usd")),
        "data_source": data_mode(),
        "source": url,
        "fetched_at": _now(),
    }


# ---------------------------------------------------------------------------
# Solana RPC facts + CoinGecko listed-coin search
# ---------------------------------------------------------------------------

_RPC_ENDPOINTS = [SOLANA_RPC,
                  "https://solana-rpc.publicnode.com",
                  "https://api.mainnet-beta.solana.com"]


def _rpc(method: str, params: list) -> dict:
    """Solana RPC with paced retries + public-endpoint fallback.

    getTokenLargestAccounts is rate-limited hard on the default public
    endpoint (HTTP 429); a single paced retry and an alternate public
    endpoint keep holder evidence available instead of silently absent.
    """
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    last_err: Exception | None = None
    seen = []
    for ep in _RPC_ENDPOINTS:
        if ep in seen:
            continue
        seen.append(ep)
        for attempt in range(2):
            try:
                req = urllib.request.Request(ep, data=body, headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    return json.loads(r.read())
            except Exception as e:
                last_err = e
                if "429" in str(e) or "503" in str(e):
                    time.sleep(3 + attempt * 3)
                    continue
                break
    raise last_err if last_err else RuntimeError("RPC failed")


def compute_holder_shares(accounts: list[dict], owners: dict, pool_addresses, supply: int) -> dict:
    """Pure owner-aware holder math (unit-testable).

    accounts: getTokenLargestAccounts value [{address, amount}].
    owners: {token_account: owner} from getMultipleAccounts jsonParsed.
    A largest account is excluded as an AMM pool vault only where
    determinable: its owner equals a CoinGecko pool address for the
    token, or the account itself is a pool address.
    """
    pool_set = set(pool_addresses or [])
    top10_raw = sum(int(a.get("amount") or 0) for a in accounts[:10])
    evidence, non_vault = [], []
    for a in accounts:
        addr, amt = a.get("address"), int(a.get("amount") or 0)
        owner = owners.get(addr)
        excluded = bool(addr in pool_set or (owner and owner in pool_set))
        evidence.append({
            "account": addr, "owner": owner,
            "share": round(amt / supply, 4) if supply else None,
            "excluded_as_pool_vault": excluded,
            "reason": ("owner matches a CoinGecko pool address for this token"
                       if owner and owner in pool_set else
                       "account is a CoinGecko pool address" if addr in pool_set else None),
        })
        if not excluded:
            non_vault.append(amt)
    return {
        "top10_holder_share_raw": round(top10_raw / supply, 4) if supply else None,
        "top10_holder_share_adjusted": round(sum(non_vault[:10]) / supply, 4) if supply else None,
        "largest_account_share": (round(int(accounts[0].get("amount") or 0) / supply, 4)
                                  if accounts and supply else None),
        "excluded_pool_vaults": [e for e in evidence if e["excluded_as_pool_vault"]],
        "holder_evidence": evidence[:10],
    }


def fetch_mint_facts(token_address: str, pool_addresses: list[str] | None = None,
                     cg_top10_pct: float | None = None) -> dict:
    """Mint/freeze authority + owner-aware top-holder concentration.

    Owner-aware method: the 20 largest token accounts are resolved to
    their owners via getMultipleAccounts (jsonParsed). A largest account
    is excluded as an AMM pool vault only where that is determinable —
    its owner equals one of the token's CoinGecko pool addresses, or the
    account itself is a pool address. The adjusted top-10 share is then
    computed over the largest non-vault accounts. Residual limitations:
    vaults held by program-derived authorities that do not equal a pool
    address cannot be proven to be vaults from public RPC data alone, so
    they stay counted; and public RPC endpoints rate-limit
    getTokenLargestAccounts — when throttled, the concentration falls
    back to CoinGecko token-info's holder distribution (top_10) with the
    adjustment marked unavailable rather than silently skipped. Both raw
    and adjusted shares are logged whenever RPC data is available.
    """
    facts: dict = {"source": f"Solana RPC {SOLANA_RPC} getAccountInfo/getTokenLargestAccounts",
                   "fetched_at": _now()}
    try:
        info = _rpc("getAccountInfo", [token_address, {"encoding": "jsonParsed"}])
        parsed = (((info.get("result") or {}).get("value") or {}).get("data") or {}).get("parsed") or {}
        mint = parsed.get("info") or {}
        facts["mint_authority"] = mint.get("mintAuthority")
        facts["freeze_authority"] = mint.get("freezeAuthority")
        facts["decimals"] = mint.get("decimals")
        supply = int(mint.get("supply") or 0)
        facts["supply_raw"] = supply
    except Exception as e:  # keep the scan alive; flag as unknown downstream
        facts["mint_error"] = str(e)
        return facts
    try:
        time.sleep(1.2)  # pace: public RPC throttles holder calls in bursts
        largest = _rpc("getTokenLargestAccounts", [token_address])
        accounts = (largest.get("result") or {}).get("value") or []
        supply = facts.get("supply_raw") or 0
        addrs = [a.get("address") for a in accounts if a.get("address")]
        owners: dict[str, str | None] = {}
        if addrs:
            multi = _rpc("getMultipleAccounts", [addrs, {"encoding": "jsonParsed"}])
            for addr, val in zip(addrs, (multi.get("result") or {}).get("value") or []):
                parsed = ((val or {}).get("data") or {}).get("parsed") or {}
                owners[addr] = (parsed.get("info") or {}).get("owner")
        facts.update(compute_holder_shares(accounts, owners, pool_addresses, supply))
        facts["top10_holder_share"] = facts["top10_holder_share_adjusted"]
        facts["holder_source"] = "solana-rpc-owner-aware"
        facts["holder_method"] = (
            "top-10 share over largest non-vault accounts; a largest account is excluded "
            "only where its owner (getMultipleAccounts jsonParsed) equals one of the token's "
            "CoinGecko pool addresses or the account is itself a pool address. Vaults under "
            "program-derived authorities not equal to a pool address remain counted (residual "
            "limitation); raw share logged alongside.")
    except Exception as e:
        facts["holders_error"] = str(e)
        if cg_top10_pct is not None:
            # CoinGecko's distribution can report slightly over 100% (supply
            # snapshot skew); cap the share at 100% and keep the raw value.
            share = round(min(cg_top10_pct, 100.0) / 100, 4)
            facts["cg_top10_pct_raw"] = cg_top10_pct
            facts["top10_holder_share"] = share
            facts["top10_holder_share_raw"] = share
            facts["top10_holder_share_adjusted"] = None
            facts["excluded_pool_vaults"] = []
            facts["holder_source"] = "coingecko-token-info"
            facts["holder_method"] = (
                "CoinGecko token-info holder distribution (top_10) — Solana RPC "
                "getTokenLargestAccounts was rate-limited this cycle, so the owner-aware "
                "pool-vault adjustment is unavailable and the raw CoinGecko share is used; "
                "it may include AMM pool vaults.")
    return facts


def cg_search(query: str) -> list[dict]:
    """CoinGecko listed-coin search (impostor cross-check support)."""
    try:
        if helper_available():
            d = _helper("search", query)
        else:
            d = _get(f"{CG_BASE}/search?query={urllib.parse.quote(query)}")
        return d.get("coins", [])[:5]
    except Exception:
        return []


def _f(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None
