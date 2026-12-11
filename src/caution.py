"""Caution audit v2 — every flag carries its evidence.

Design rules (from our token-radar v2 audit, rebuilt for live onchain data):
- Numbers right, risk visible: a flag is only emitted with the observed
  value, the threshold it crossed, and the source it came from.
- No vibes: severity comes from published thresholds below, applied
  identically to every token.
- The decision log is the product: judges (and users) can re-derive every
  score from the logged inputs.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

# (rule, severity points, description) — thresholds documented in README.
SEVERITY_POINTS = {"critical": 30, "high": 18, "medium": 9, "low": 4}


def _flag(rule: str, severity: str, observed, threshold: str, source: str, note: str) -> dict:
    return {"rule": rule, "severity": severity, "observed": observed,
            "threshold": threshold, "source": source, "note": note}


def _age_hours(created_at: str | None) -> float | None:
    if not created_at:
        return None
    try:
        t = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - t).total_seconds() / 3600
    except ValueError:
        return None


def audit_token(pool: dict, mint: dict, tokenless_names: list[dict]) -> dict:
    flags: list[dict] = []
    src_pool = pool.get("source", "CoinGecko onchain pools")
    src_rpc = mint.get("source", "Solana RPC")

    liq = pool.get("liquidity_usd")
    if liq is not None:
        if liq < 10_000:
            flags.append(_flag("thin_liquidity", "critical", round(liq), "< $10k",
                               src_pool, "Exit slippage can erase a position; rug cost is trivial."))
        elif liq < 50_000:
            flags.append(_flag("thin_liquidity", "high", round(liq), "< $50k",
                               src_pool, "Small trades move price materially."))
        elif liq < 250_000:
            flags.append(_flag("thin_liquidity", "medium", round(liq), "< $250k",
                               src_pool, "Liquidity is workable but fragile."))

    vol, liq2 = pool.get("volume_24h_usd"), pool.get("liquidity_usd")
    if vol and liq2:
        ratio = vol / liq2
        if ratio > 20:
            flags.append(_flag("wash_volume_suspicion", "high", round(ratio, 1), "vol/liq > 20×",
                               src_pool, "24h volume is >20× the pool's liquidity — classic wash-trading shape."))
        elif ratio > 8:
            flags.append(_flag("wash_volume_suspicion", "medium", round(ratio, 1), "vol/liq > 8×",
                               src_pool, "Volume is high relative to depth; verify trader diversity."))

    age = _age_hours(pool.get("pool_created_at"))
    if age is not None:
        if age < 24:
            flags.append(_flag("new_pool", "high", f"{age:.1f}h", "pool age < 24h",
                               src_pool, "Pool created within a day; no track record."))
        elif age < 24 * 7:
            flags.append(_flag("new_pool", "medium", f"{age/24:.1f}d", "pool age < 7d",
                               src_pool, "Pool is under a week old."))

    txns, traders = pool.get("txns_24h"), pool.get("unique_traders_24h")
    if txns and traders:
        per = txns / traders
        if per > 8:
            flags.append(_flag("bot_like_activity", "medium", round(per, 1), "txns/unique-trader > 8",
                               src_pool, "Many trades per wallet suggests bots or a few churners."))

    chg = pool.get("price_change_24h_pct")
    if chg is not None and abs(chg) > 100:
        flags.append(_flag("extreme_volatility", "medium", round(chg, 1), "|24h change| > 100%",
                           src_pool, "Triple-digit daily move; position sizing must assume gap risk."))

    fdv = pool.get("fdv_usd")
    if fdv and liq2 and fdv / liq2 > 100:
        flags.append(_flag("fdv_liquidity_gap", "medium", round(fdv / liq2, 1), "FDV/liquidity > 100×",
                           src_pool, "Paper valuation dwarfs real exit depth."))

    if mint.get("mint_authority"):
        flags.append(_flag("mint_authority_active", "high", mint["mint_authority"][:12] + "…",
                           "mint authority must be null", src_rpc,
                           "Supply can still be inflated by the authority holder."))
    if mint.get("freeze_authority"):
        flags.append(_flag("freeze_authority_active", "high", mint["freeze_authority"][:12] + "…",
                           "freeze authority must be null", src_rpc,
                           "Holder accounts can be frozen by the authority holder."))

    top10 = mint.get("top10_holder_share")
    if top10 is not None:
        raw = mint.get("top10_holder_share_raw")
        excl = mint.get("excluded_pool_vaults") or []
        if mint.get("holder_source") == "coingecko-token-info":
            adj_note = (" CoinGecko holder distribution; Solana RPC was rate-limited this "
                        "cycle so the owner-aware pool-vault adjustment is unavailable — "
                        "this share may include AMM pool vaults.")
            src_rpc = (pool.get("token_info") or {}).get("source", src_rpc)
        else:
            adj_note = (f" Owner-aware adjusted share (raw {raw:.0%}; {len(excl)} AMM pool vault(s) "
                        "excluded where owner matched a pool address)." if raw is not None else "")
        if top10 > 0.5:
            flags.append(_flag("holder_concentration", "high", f"{top10:.0%}", "top-10 share > 50%",
                               src_rpc, "Ten wallets control most of supply; coordinated exit risk." + adj_note))
        elif top10 > 0.3:
            flags.append(_flag("holder_concentration", "medium", f"{top10:.0%}", "top-10 share > 30%",
                               src_rpc, "Holder base is concentrated." + adj_note))

    impostor = impostor_check(pool, tokenless_names)
    if impostor:
        flags.append(impostor)

    risk = min(100, sum(SEVERITY_POINTS[f["severity"]] for f in flags))
    return {"risk_score": risk, "flags": flags}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def impostor_check(pool: dict, tokenless_names: list[dict]) -> dict | None:
    """Flag tokens whose name/symbol impersonates a protocol that has no token.

    tokenless_names comes from our DefiLlama-snapshot board of pre-token
    protocols (token-radar v2): if a Solana token trades under that name,
    the protocol itself has issued no token — a textbook impostor setup.
    """
    name_n, sym_n = _norm(pool.get("token_name") or ""), _norm(pool.get("token_symbol") or "")
    if not name_n and not sym_n:
        return None
    for proto in tokenless_names:
        pname = _norm(proto.get("name") or "")
        if not pname or len(pname) < 4:
            continue
        # Substring matching needs a real name on both sides: a token whose
        # name normalises to "" (e.g. a non-Latin name like パンチ) must
        # never "match" every protocol via the empty string.
        substring_hit = (len(pname) >= 6 and len(name_n) >= 4
                         and (pname in name_n or name_n in pname))
        if pname == name_n or pname == sym_n or substring_hit:
            # Vault/share tokens (e.g. Morpho vault shares named after the
            # curator) are legitimate products, not protocol tokens. Resolve
            # the confusion instead of crying impostor: exact plain-name
            # matches stay critical; vault-shaped names get a verify note.
            vault_shaped = any(w in (pool.get("token_name") or "").lower()
                               for w in ("vault", "usdc", "usdt", "prime", "alpha", "balanced", "morpho"))
            if vault_shaped and pname != name_n:
                return _flag(
                    "name_collision_verify", "low", pool.get("token_symbol"),
                    f"name overlaps tokenless protocol '{proto.get('name')}'",
                    "DefiLlama snapshot board (token-radar v2, Dec 2026) + CoinGecko search",
                    f"This looks like a vault/share token referencing '{proto.get('name')}', a pre-token "
                    "protocol — legitimate vault shares exist, but verify the issuer on CoinGecko "
                    "before treating it as protocol exposure. The protocol itself has issued no token.")
            return _flag(
                "possible_impostor", "critical", pool.get("token_symbol"),
                f"name matches tokenless protocol '{proto.get('name')}'",
                "DefiLlama snapshot board (token-radar v2, Dec 2026)",
                f"'{proto.get('name')}' is a pre-token protocol (implied launch value "
                f"${proto.get('implied_value_usd', 0):,.0f} on our board) — it has issued no token. "
                "A token trading under this name is not issued by the protocol.")
    return None


def opportunity_score(pool: dict, risk: int) -> float:
    """Momentum minus risk: what the radar surfaces first."""
    vol = pool.get("volume_24h_usd") or 0
    traders = pool.get("unique_traders_24h") or 0
    momentum = min(50, vol / 200_000) + min(30, traders / 200)
    chg = pool.get("price_change_24h_pct") or 0
    momentum += 10 if 0 < chg < 100 else 0
    return round(max(0, momentum - risk * 0.6), 1)


def load_tokenless_board(path: Path) -> list[dict]:
    data = json.loads(path.read_text())
    return data.get("rows", [])
