"""Radar Agent — the AI-agent layer of LongTail Radar.

The agent runs a scan cycle: pull live Solana pools (CoinGecko onchain),
run the caution audit + impostor check, rank by opportunity score, then
write a plain-language brief where every claim cites the logged evidence.
It keeps an append-only decision log (data/decision-log.jsonl) so any
past verdict can be re-derived from its inputs.

Run:  python3 src/agent.py            # one scan cycle
      python3 src/agent.py --watch 3600   # repeat hourly
      python3 src/agent.py --check <mint> # full caution audit on any Solana mint
Outputs: data/radar.json (dashboard), reports/brief-<utc>.md,
         data/decision-log.jsonl (appended)
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from caution import audit_token, load_tokenless_board, opportunity_score  # noqa: E402
from fetch import (cg_search, data_mode, fetch_mint_facts, fetch_ohlcv,  # noqa: E402
                   fetch_pools, fetch_token_info, fetch_token_pools,
                   fetch_token_pools_detail)

ROOT = Path(__file__).parent.parent
DATA = ROOT / "data"
REPORTS = ROOT / "reports"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def scan(max_tokens: int = 30) -> dict:
    tokenless = load_tokenless_board(DATA / "tokenless-board.json")
    pools = fetch_pools("trending_pools", pages=2) + fetch_pools("new_pools", pages=1)
    # dedupe by token, keep deepest pool
    by_token: dict[str, dict] = {}
    for p in pools:
        addr = p.get("token_address")
        if not addr:
            continue
        if addr not in by_token or (p.get("liquidity_usd") or 0) > (by_token[addr].get("liquidity_usd") or 0):
            by_token[addr] = p
    ranked = sorted(by_token.values(), key=lambda p: p.get("volume_24h_usd") or 0, reverse=True)[:max_tokens]

    rows = []
    for p in ranked:
        # Keyed enrichment: real token name/symbol + GT score + holder count
        # (token-info), aggregate liquidity across all pools (token-pools).
        # Real names materially improve the impostor cross-check.
        try:
            info = fetch_token_info(p["token_address"])
            if info.get("token_name"):
                p["token_name"] = info["token_name"]
            if info.get("token_symbol"):
                p["token_symbol"] = info["token_symbol"]
            p["token_info"] = info
        except Exception as e:
            p["token_info"] = {"error": str(e)[:160]}
        try:
            p["token_pools"] = fetch_token_pools(p["token_address"])
        except Exception as e:
            p["token_pools"] = {"error": str(e)[:160]}
        mint = fetch_mint_facts(p["token_address"],
                                (p.get("token_pools") or {}).get("pool_addresses"),
                                (p.get("token_info") or {}).get("holders_top10_pct"))
        try:
            p["ohlcv"] = fetch_ohlcv(p["pool_address"]) if p.get("pool_address") else {"closes": []}
        except Exception as e:
            p["ohlcv"] = {"closes": [], "error": str(e)[:160]}
        audit = audit_token(p, mint, tokenless)
        # Impostor/collision flags get a live CoinGecko listed-coin
        # cross-check attached as evidence (search endpoint).
        if any(f["rule"] in ("possible_impostor", "name_collision_verify") for f in audit["flags"]):
            hits = cg_search(p.get("token_name") or p.get("token_symbol") or "")
            p["cg_crosscheck"] = [{"id": h.get("id"), "name": h.get("name"),
                                   "symbol": h.get("symbol"),
                                   "market_cap_rank": h.get("market_cap_rank")} for h in hits]
        opp = opportunity_score(p, audit["risk_score"])
        verdict = ("TRAP — do not touch" if audit["risk_score"] >= 55 else
                   "CAUTION — size small, verify first" if audit["risk_score"] >= 30 else
                   "WATCH — cleaner than most long-tail" if audit["risk_score"] >= 12 else
                   "CLEANEST TIER — still verify before acting")
        rows.append({**p, "mint": mint, "risk_score": audit["risk_score"],
                     "flags": audit["flags"], "opportunity_score": opp, "verdict": verdict})
        print(f"  {p.get('token_symbol') or '?':>10}  risk {audit['risk_score']:>3}  opp {opp:>5}  "
              f"{len(audit['flags'])} flags  {verdict.split(' —')[0]}")
    rows.sort(key=lambda r: r["opportunity_score"], reverse=True)
    mode = data_mode()
    return {"generated_at": _now(), "network": "solana",
            "data_source": mode,
            "method": ("CoinGecko Pro onchain pools + token info/pools (Analyst key via secure helper) "
                       "+ Solana RPC mint/holder facts + tokenless-protocol impostor cross-check"
                       if mode == "coingecko-pro" else
                       "GeckoTerminal public onchain pools + Solana RPC mint/holder facts "
                       "+ tokenless-protocol impostor cross-check"),
            "tokens": rows}


def write_outputs(radar: dict) -> Path:
    DATA.mkdir(exist_ok=True); REPORTS.mkdir(exist_ok=True)
    (DATA / "radar.json").write_text(json.dumps(radar, indent=1))
    with (DATA / "decision-log.jsonl").open("a") as f:
        for r in radar["tokens"]:
            f.write(json.dumps({"at": radar["generated_at"], "token": r.get("token_symbol"),
                                "address": r.get("token_address"), "risk": r["risk_score"],
                                "opportunity": r["opportunity_score"], "verdict": r["verdict"],
                                "data_source": r.get("data_source"),
                                "flags": r["flags"]}) + "\n")
    brief = render_brief(radar)
    stamp = radar["generated_at"].replace(":", "").replace("-", "")
    path = REPORTS / f"brief-{stamp}.md"
    path.write_text(brief)
    return path


def render_brief(radar: dict) -> str:
    toks = radar["tokens"]
    traps = [t for t in toks if t["risk_score"] >= 55]
    clean = [t for t in toks if t["risk_score"] < 30]
    src_line = ("CoinGecko Pro onchain data via the hackathon Analyst key (secure helper; key never in repo)"
                if radar.get("data_source") == "coingecko-pro"
                else "GeckoTerminal public mirror of CoinGecko onchain data (keyless fallback)")
    lines = [f"# LongTail Radar brief — {radar['generated_at']}", "",
             f"Scanned **{len(toks)}** Solana long-tail tokens ({src_line}: trending + new pools). "
             f"**{len(traps)}** rated TRAP, **{len(clean)}** in the cleaner tiers. "
             "Every verdict below cites the exact values that produced it; full evidence in the decision log.", ""]
    impostors = [t for t in toks if any(f["rule"] == "possible_impostor" for f in t["flags"])]
    if impostors:
        lines += ["## ⚠️ Possible impostor tokens", ""]
        for t in impostors:
            f = next(f for f in t["flags"] if f["rule"] == "possible_impostor")
            lines.append(f"- **{t.get('token_symbol')}** ({t.get('token_name')}): {f['note']}")
        lines.append("")
    lines += ["## Top opportunities (momentum minus risk)", ""]
    for t in toks[:5]:
        top_flags = "; ".join(f"{f['rule']} ({f['observed']})" for f in t["flags"][:3]) or "no flags triggered"
        gt = (t.get("token_info") or {}).get("gt_score")
        gt_txt = f", CoinGecko GT score {gt:.0f}/100" if isinstance(gt, (int, float)) else ""
        lines.append(f"- **{t.get('token_symbol')}** — opportunity {t['opportunity_score']}, risk {t['risk_score']}. "
                     f"Liquidity ${t.get('liquidity_usd') or 0:,.0f}, 24h volume ${t.get('volume_24h_usd') or 0:,.0f}, "
                     f"{t.get('unique_traders_24h') or 0:,} unique traders{gt_txt}. Flags: {top_flags}.")
    lines += ["", "## Traps to avoid", ""]
    for t in traps[:8]:
        worst = "; ".join(f"{f['rule']} ({f['observed']} vs {f['threshold']})" for f in t["flags"][:4])
        lines.append(f"- **{t.get('token_symbol')}** — risk {t['risk_score']}. {worst}.")
    lines += ["", "---",
              "Method: CoinGecko Pro onchain data (trending/new pools, token info incl. GT score and "
              "holder distribution, aggregate pool liquidity, OHLCV sparklines) + Solana RPC "
              "(mint/freeze authority; owner-aware top-10 holder share with AMM pool-vault "
              "exclusion where determinable, falling back to CoinGecko's holder distribution "
              "when public RPC rate-limits the holder call) + impostor cross-check against a "
              "198-protocol tokenless board, with CoinGecko /search evidence on name collisions. Thresholds are published in the "
              "README; the decision log records every input. "
              "Not financial advice — a risk screen, not a recommendation to buy anything."]
    return "\n".join(lines) + "\n"


def _verdict(risk: int) -> str:
    return ("TRAP — do not touch" if risk >= 55 else
            "CAUTION — size small, verify first" if risk >= 30 else
            "WATCH — cleaner than most long-tail" if risk >= 12 else
            "CLEANEST TIER — still verify before acting")


def check_mint(mint_address: str) -> dict:
    """Paste-any-mint mode: full caution audit on any Solana mint."""
    tokenless = load_tokenless_board(DATA / "tokenless-board.json")
    pools = fetch_token_pools_detail(mint_address)
    if not pools:
        return {"mint": mint_address, "error": "No CoinGecko pools found for this mint."}
    p = pools[0]
    try:
        info = fetch_token_info(mint_address)
        if info.get("token_name"):
            p["token_name"] = info["token_name"]
        if info.get("token_symbol"):
            p["token_symbol"] = info["token_symbol"]
        p["token_info"] = info
    except Exception as e:
        p["token_info"] = {"error": str(e)[:160]}
    p["token_pools"] = {"pool_count": len(pools),
                        "aggregate_liquidity_usd": round(sum(x.get("liquidity_usd") or 0 for x in pools), 2),
                        "pool_addresses": [x.get("pool_address") for x in pools]}
    mint = fetch_mint_facts(mint_address, p["token_pools"]["pool_addresses"],
                            (p.get("token_info") or {}).get("holders_top10_pct"))
    try:
        p["ohlcv"] = fetch_ohlcv(p["pool_address"])
    except Exception as e:
        p["ohlcv"] = {"closes": [], "error": str(e)[:160]}
    audit = audit_token(p, mint, tokenless)
    if any(f["rule"] in ("possible_impostor", "name_collision_verify") for f in audit["flags"]):
        hits = cg_search(p.get("token_name") or p.get("token_symbol") or "")
        p["cg_crosscheck"] = [{"id": h.get("id"), "name": h.get("name"), "symbol": h.get("symbol"),
                               "market_cap_rank": h.get("market_cap_rank")} for h in hits]
    result = {**p, "mint": mint, "risk_score": audit["risk_score"], "flags": audit["flags"],
              "opportunity_score": opportunity_score(p, audit["risk_score"]),
              "verdict": _verdict(audit["risk_score"]), "checked_at": _now(), "mode": "paste-check"}
    DATA.mkdir(exist_ok=True)
    checks_path = DATA / "checks.json"
    checks = json.loads(checks_path.read_text()) if checks_path.exists() else []
    checks = [c for c in checks if c.get("token_address") != mint_address] + [result]
    checks_path.write_text(json.dumps(checks, indent=1))
    with (DATA / "decision-log.jsonl").open("a") as f:
        f.write(json.dumps({"at": result["checked_at"], "token": result.get("token_symbol"),
                            "address": mint_address, "risk": result["risk_score"],
                            "opportunity": result["opportunity_score"], "verdict": result["verdict"],
                            "data_source": result.get("data_source"), "mode": "paste-check",
                            "flags": result["flags"]}) + "\n")
    return result


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--watch", type=int, default=0, help="repeat every N seconds")
    ap.add_argument("--max-tokens", type=int, default=30)
    ap.add_argument("--check", metavar="MINT", help="run the full caution audit on one Solana mint")
    args = ap.parse_args()
    if args.check:
        r = check_mint(args.check)
        if r.get("error"):
            print(r["error"]); return
        print(f"{r.get('token_symbol')} ({r.get('token_name')}) — {r['verdict']}")
        print(f"Risk {r['risk_score']}/100 · Opportunity {r['opportunity_score']} · "
              f"Liquidity ${r.get('liquidity_usd') or 0:,.0f} · Vol24h ${r.get('volume_24h_usd') or 0:,.0f}")
        for f in r["flags"]:
            print(f"  [{f['severity']}] {f['rule']}: observed {f['observed']} vs {f['threshold']} — {f['note']}")
        print(f"Saved to data/checks.json · decision log appended · checked {r['checked_at']}")
        return
    while True:
        print(f"[{_now()}] scan cycle…")
        radar = scan(args.max_tokens)
        path = write_outputs(radar)
        traps = sum(1 for t in radar["tokens"] if t["risk_score"] >= 55)
        print(f"[{_now()}] done: {len(radar['tokens'])} tokens, {traps} traps → {path}")
        if not args.watch:
            break
        time.sleep(args.watch)


if __name__ == "__main__":
    main()
