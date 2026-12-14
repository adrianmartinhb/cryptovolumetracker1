#!/usr/bin/env python3
"""
Crypto Volume Surge Alerts (standalone): scans Solana, BNB Chain, Ethereum,
and Robinhood Chain trending pools via GeckoTerminal, cross-checks on
DexScreener, sends short alerts to Telegram, and logs alert history to CSV
and (optionally) Google Sheets. No AI involved.

Usage:
    python3 crypto_alerts.py --dry-run          # scan once, print alerts, send/save nothing
    python3 crypto_alerts.py                    # scan once, send Telegram + log CSV/Sheet
    python3 crypto_alerts.py --loop             # scan every 15 minutes, forever
    python3 crypto_alerts.py --config my.json   # override thresholds from a JSON file
    python3 crypto_alerts.py --detect-chat-id   # detect Telegram chat IDs that messaged your bot

Needs: Python 3.8+ (standard library only, no third-party packages required).
Env vars (or local config.json):
    TELEGRAM_BOT_TOKEN
    TELEGRAM_CHAT_IDS (comma-separated; TELEGRAM_CHAT_ID also accepted)
    GOOGLE_SHEET_WEBHOOK_URL (optional, Apps Script Web App URL)
    X_BEARER_TOKEN (optional, enables the X chatter check)
"""
import argparse
import csv
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
LOCAL_CONFIG_FILE = BASE_DIR / "config.json"

NETWORK_INFO = {
    "solana": {"label": "Solana", "dex": "solana"},
    "bsc": {"label": "BNB Chain", "dex": "bsc"},
    "eth": {"label": "Ethereum", "dex": "ethereum"},
    "robinhood": {"label": "Robinhood Chain", "dex": "robinhood"},
}

# ----------------------------------------------------------------------------
# CONFIG: edit here, or put overrides in a JSON file (see --config).
# ----------------------------------------------------------------------------
CONFIG = {
    "networks": ["solana", "bsc", "eth", "robinhood"],  # GeckoTerminal network IDs
    "scan_interval_minutes": 15,      # used by --loop
    "gecko_pages": 1,                 # top 20 trending pools per duration (8 calls across 4 chains)
    "gecko_durations": ["5m", "1h"],  # trending windows to pull
    "request_gap_seconds": 6.5,       # stays safely under GeckoTerminal's ~10 req/min burst limit

    # Volume surge rule
    "min_pool_age_hours": 6,          # pool must be at least this old
    "surge_ratio": 1.5,               # 1h volume vs normal hourly pace
    "min_1h_volume_usd": 25000,       # 1h volume floor
    "strong_liquidity_usd": 50000,    # >= this: strong alert
    "min_liquidity_usd": 20000,       # below this: skip. Between: "watch"
    "min_unique_traders_1h": 15,      # ignore ratio spikes with few traders

    # Red flags
    "buyers_sellers_flag_ratio": 10,  # buyers/sellers >= this: flag
    "near_zero_liquidity_usd": 1000,  # liquidity this low: red flag, no alert

    # X chatter (only runs if X_BEARER_TOKEN is set)
    "x_max_tickers_per_run": 15,      # cap on tickers counted each run
    "x_spike_multiple": 3.0,          # today vs average of previous days
    "x_min_today_count": 50,          # ignore tiny absolute numbers
    "x_baseline_days": 5,             # previous full days to average (3-6)
    "x_flood_multiple": 20.0,         # this big a jump: label as possible flood
    "x_context_terms": "(solana OR memecoin OR pump)",

    "state_file": "state.json",
    "csv_file": "alerts_history.csv",
}

GECKO = "https://api.geckoterminal.com/api/v2"
DEXSCREENER = "https://api.dexscreener.com"
X_API = "https://api.x.com/2"
HEADERS = {"Accept": "application/json", "User-Agent": "solana-volume-alerts/1.0"}

# Tickers that are ordinary words or very short: add context terms on X.
GENERIC_TICKERS = {
    "AI", "GOAT", "PEPE", "DOGE", "CAT", "DOG", "MOON", "SOL", "PUMP", "BOT",
    "FART", "TRUMP", "WIF", "BONK", "COIN", "MEME", "GAME", "GOLD", "FREE",
    "LOVE", "WAR", "KING", "BABY", "APE", "FROG", "BEAR", "BULL", "CASH",
}

_last_gecko_call = 0.0


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def to_float(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def resolve_path(path_str):
    p = Path(path_str).expanduser()
    if not p.is_absolute():
        p = BASE_DIR / p
    return str(p)


def load_local_secrets():
    """Load optional local config.json (gitignored) for local runs."""
    if LOCAL_CONFIG_FILE.exists():
        try:
            with open(LOCAL_CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception as exc:
            log(f"Warning: could not read {LOCAL_CONFIG_FILE}: {exc}")
    return {}


def get_secret(env_names, local_keys, local_cfg):
    for name in env_names:
        val = os.environ.get(name, "").strip()
        if val:
            return val
    for key in local_keys:
        val = str(local_cfg.get(key, "") or "").strip()
        if val:
            return val
    return ""


# ----------------------------------------------------------------------------
# Standard-library HTTP helper (no external dependencies)
# ----------------------------------------------------------------------------
def http_request(method, url, params=None, headers=None, form_data=None, json_body=None, timeout=25):
    """Perform an HTTP request and return (status_code, body_bytes)."""
    if params:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}{urllib.parse.urlencode(params)}"

    req_headers = dict(HEADERS)
    if headers:
        req_headers.update(headers)

    body = None
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    elif form_data is not None:
        body = urllib.parse.urlencode(form_data).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")

    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        try:
            err_body = err.read()
        except Exception:
            err_body = b""
        return err.code, err_body


# ----------------------------------------------------------------------------
# GeckoTerminal
# ----------------------------------------------------------------------------
def network_label(network):
    info = NETWORK_INFO.get(network)
    return info["label"] if info else network.upper()


def dex_chain_slug(network):
    info = NETWORK_INFO.get(network)
    return info["dex"] if info else network


def norm_addr(addr):
    s = str(addr or "")
    return s.lower() if s.startswith("0x") or s.startswith("0X") else s


def is_already_alerted(state_tokens, network, token):
    tok = norm_addr(token)
    if f"{network}:{tok}" in state_tokens:
        return True
    # Backwards-compatible check for legacy bare Solana keys in state.json
    if network == "solana" and token in state_tokens:
        return True
    return False


def make_state_key(network, token):
    tok = norm_addr(token)
    return token if network == "solana" else f"{network}:{tok}"


def gecko_get(path, cfg):
    """GET with a polite gap between calls and retries on rate limit."""
    global _last_gecko_call
    for attempt in range(3):
        wait = cfg["request_gap_seconds"] - (time.time() - _last_gecko_call)
        if wait > 0:
            time.sleep(wait)
        _last_gecko_call = time.time()
        status, raw = http_request("GET", GECKO + path, timeout=25)
        if status == 429 and attempt < 2:
            backoff = 25 * (attempt + 1)
            log(f"GeckoTerminal rate limit hit, waiting {backoff}s")
            time.sleep(backoff)
            continue
        if status < 200 or status >= 300:
            raise RuntimeError(f"HTTP {status} from GeckoTerminal")
        return json.loads(raw.decode("utf-8"))
    raise RuntimeError("GeckoTerminal request failed after retries")


def fetch_pools(network, cfg):
    """Return {pool_address: pool_dict} from the trending lists for one network."""
    pools = {}
    errors = 0
    for duration in cfg["gecko_durations"]:
        for page in range(1, cfg["gecko_pages"] + 1):
            path = (
                f"/networks/{network}/trending_pools"
                f"?duration={duration}&include=base_token&page={page}"
            )
            try:
                data = gecko_get(path, cfg)
            except Exception as exc:  # keep going with whatever else works
                errors += 1
                log(f"GeckoTerminal [{network}] {duration} page {page} failed: {exc}")
                continue
            tokens = {}
            for inc in data.get("included", []) or []:
                if inc.get("type") == "token":
                    tokens[inc["id"]] = inc.get("attributes", {})
            for p in data.get("data", []) or []:
                a = p.get("attributes", {})
                rel = (p.get("relationships", {}).get("base_token", {}) or {}).get("data") or {}
                tok_id = rel.get("id", "")
                token_addr = tok_id.split("_", 1)[1] if "_" in tok_id else tok_id
                tinfo = tokens.get(tok_id, {})
                symbol = tinfo.get("symbol") or (a.get("name") or "?").split(" / ")[0]
                pools[a.get("address")] = {
                    "chain": network,
                    "pool": a.get("address"),
                    "token": token_addr,
                    "symbol": symbol.strip(),
                    "name": a.get("name") or "",
                    "created": a.get("pool_created_at"),
                    "liq": to_float(a.get("reserve_in_usd")),
                    "vol1h": to_float((a.get("volume_usd") or {}).get("h1")),
                    "vol24h": to_float((a.get("volume_usd") or {}).get("h24")),
                    "tx1h": (a.get("transactions") or {}).get("h1") or {},
                    "chg1h": (a.get("price_change_percentage") or {}).get("h1"),
                    "fdv": a.get("fdv_usd"),
                }
    if errors and not pools:
        log(f"GeckoTerminal [{network}] returned no data")
    return pools


def pool_age_hours(pool):
    if not pool["created"]:
        return 0.0
    created = datetime.fromisoformat(pool["created"].replace("Z", "+00:00"))
    return (datetime.now(timezone.utc) - created).total_seconds() / 3600


# ----------------------------------------------------------------------------
# DexScreener cross-check
# ----------------------------------------------------------------------------
def dex_lookup(network, token_addrs):
    """Return {normalized_token_address: best_pair_dict} (highest liquidity pair)."""
    out = {}
    dex_chain = dex_chain_slug(network)
    addrs = list(token_addrs)
    for i in range(0, len(addrs), 30):
        chunk = addrs[i:i + 30]
        url = f"{DEXSCREENER}/tokens/v1/{dex_chain}/{','.join(chunk)}"
        try:
            status, raw = http_request("GET", url, timeout=25)
            if status < 200 or status >= 300:
                raise RuntimeError(f"HTTP {status}")
            pairs = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            log(f"DexScreener [{network}] lookup failed: {exc}")
            continue
        if not isinstance(pairs, list):
            continue
        for pair in pairs:
            addr = (pair.get("baseToken") or {}).get("address")
            if not addr:
                continue
            key = norm_addr(addr)
            liq = to_float((pair.get("liquidity") or {}).get("usd"))
            if key not in out or liq > to_float((out[key].get("liquidity") or {}).get("usd")):
                out[key] = pair
        time.sleep(0.5)
    return out


# ----------------------------------------------------------------------------
# Volume surge rule
# ----------------------------------------------------------------------------
def evaluate_surges(pools, cfg):
    """Return a list of candidate dicts, one per token (deduped across pools)."""
    by_symbol = {}
    for p in pools.values():
        by_symbol.setdefault(p["symbol"].upper(), set()).add(p["token"])

    best = {}  # token address -> candidate (keep the highest 1h volume pool)
    for p in pools.values():
        age = pool_age_hours(p)
        if age < cfg["min_pool_age_hours"]:
            continue
        hours = 24.0 if age >= 24 else max(age, 0.25)
        normal_hourly = p["vol24h"] / hours if hours else 0
        ratio = p["vol1h"] / normal_hourly if normal_hourly > 0 else 0
        if p["vol1h"] < cfg["min_1h_volume_usd"] or ratio < cfg["surge_ratio"]:
            continue
        if p["liq"] < cfg["min_liquidity_usd"]:
            continue
        tx = p["tx1h"]
        unique = to_float(tx.get("unique_traders"), to_float(tx.get("buyers")) + to_float(tx.get("sellers")))
        if unique < cfg["min_unique_traders_1h"]:
            continue

        flags = []
        buyers, sellers = to_float(tx.get("buyers")), to_float(tx.get("sellers"))
        if sellers == 0 and buyers >= cfg["buyers_sellers_flag_ratio"]:
            flags.append("no sellers at all")
        elif sellers > 0 and buyers / sellers >= cfg["buyers_sellers_flag_ratio"]:
            flags.append(f"buyers/sellers {buyers / sellers:.0f}x")
        if len(by_symbol.get(p["symbol"].upper(), ())) > 1:
            flags.append("several contracts share this ticker, check the CA")
        if p["liq"] < cfg["near_zero_liquidity_usd"]:
            flags.append("liquidity near zero")

        cand = {
            "kind": "surge", "chain": p["chain"], "token": p["token"], "pool": p["pool"], "symbol": p["symbol"],
            "age": age, "ratio": ratio, "vol1h": p["vol1h"], "vol24h": p["vol24h"],
            "liq": p["liq"], "unique": unique, "buyers": buyers, "sellers": sellers,
            "chg1h": p["chg1h"], "flags": flags,
            "strength": "STRONG" if p["liq"] >= cfg["strong_liquidity_usd"] else "WATCH",
        }
        tok_key = norm_addr(p["token"])
        if tok_key not in best or cand["vol1h"] > best[tok_key]["vol1h"]:
            best[tok_key] = cand
    return list(best.values())


# ----------------------------------------------------------------------------
# X chatter (optional; skipped automatically when X_BEARER_TOKEN is not set)
# ----------------------------------------------------------------------------
def x_query_for(symbol, cfg):
    sym = "".join(ch for ch in symbol if ch.isalnum())
    if not sym:
        return None
    base = f"{sym} -is:retweet"
    if len(sym) <= 4 or sym.upper() in GENERIC_TICKERS:
        return f"{sym} {cfg['x_context_terms']} -is:retweet"
    return base


def x_daily_counts(query, bearer):
    status, raw = http_request(
        "GET",
        f"{X_API}/tweets/counts/recent",
        params={"query": query, "granularity": "day"},
        headers={"Authorization": f"Bearer {bearer}"},
        timeout=25,
    )
    if status == 429:
        raise RuntimeError("X rate limit")
    if status < 200 or status >= 300:
        raise RuntimeError(f"HTTP {status} from X API")
    return [d["tweet_count"] for d in json.loads(raw.decode("utf-8")).get("data", [])]


def evaluate_chatter(pools, already, cfg, bearer):
    symbol_tokens = {}
    for p in pools.values():
        symbol_tokens.setdefault(p["symbol"].upper(), set()).add(p["token"])
    seen_symbols = set()
    cands = []
    for p in sorted(pools.values(), key=lambda x: -x["liq"]):
        sym = p["symbol"].upper()
        if sym in seen_symbols or p["token"] in already:
            continue
        if len(symbol_tokens[sym]) > 1:
            continue
        if p["liq"] < cfg["min_liquidity_usd"] or pool_age_hours(p) < cfg["min_pool_age_hours"]:
            continue
        seen_symbols.add(sym)
        cands.append(p)
    cands = cands[: cfg["x_max_tickers_per_run"]]

    found = []
    for p in cands:
        query = x_query_for(p["symbol"], cfg)
        if not query:
            continue
        try:
            counts = x_daily_counts(query, bearer)
        except Exception as exc:
            log(f"X counts failed for {p['symbol']}: {exc}")
            if "rate limit" in str(exc):
                break
            continue
        need = cfg["x_baseline_days"] + 1
        if len(counts) < 4:
            continue
        today = counts[-1]
        prev = counts[-need:-1] if len(counts) >= need else counts[:-1]
        avg = sum(prev) / len(prev)
        multiple = today / avg if avg > 0 else float("inf")
        if today >= cfg["x_min_today_count"] and multiple >= cfg["x_spike_multiple"]:
            flood = multiple >= cfg["x_flood_multiple"]
            found.append({
                "kind": "chatter", "chain": p["chain"], "token": p["token"], "pool": p["pool"], "symbol": p["symbol"],
                "today": today, "avg": avg, "multiple": multiple, "liq": p["liq"],
                "vol1h": p["vol1h"], "vol24h": p["vol24h"], "age": pool_age_hours(p),
                "flags": ["huge jump, may be a call-group flood"] if flood else [],
                "flood": flood, "strength": "STRONG" if p["liq"] >= cfg["strong_liquidity_usd"] else "WATCH",
            })
        time.sleep(1.0)
    return found


# ----------------------------------------------------------------------------
# Messages, Telegram, CSV / Google Sheets logging, state
# ----------------------------------------------------------------------------
def money(v):
    v = float(v)
    if v >= 1e6:
        return f"${v / 1e6:.2f}M"
    if v >= 1e3:
        return f"${v / 1e3:.1f}k"
    return f"${v:.0f}"


def age_text(h):
    return f"{h:.0f}h" if h < 48 else f"{h / 24:.0f}d"


def dex_url_for(c):
    dex_chain = dex_chain_slug(c.get("chain", "solana"))
    return ((c.get("pair") or {}).get("url")) or f"https://dexscreener.com/{dex_chain}/{c['pool']}"


def build_message(c, pair):
    chain_name = network_label(c.get("chain", "solana"))
    link = (pair or {}).get("url") or dex_url_for(c)
    tag = "" if c["strength"] == "STRONG" else " (watch only, thin liquidity)"
    if c["kind"] == "surge":
        head = f"{c['symbol']}, {chain_name}: volume surge{tag}"
        why = (
            f"1h vol {money(c['vol1h'])} = {c['ratio']:.1f}x normal pace. "
            f"Liq {money(c['liq'])}, pool age {age_text(c['age'])}, "
            f"{c['unique']:.0f} traders (1h), buyers/sellers {c['buyers']:.0f}/{c['sellers']:.0f}"
        )
        if c.get("chg1h") not in (None, ""):
            why += f", price 1h {to_float(c['chg1h']):+.0f}%"
    else:
        label = "chatter up (possible call-group flood)" if c.get("flood") else "X chatter spike"
        head = f"{c['symbol']}, {chain_name}: {label}{tag}"
        why = (
            f"X posts today {c['today']} vs {c['avg']:.0f}/day average ({c['multiple']:.1f}x). "
            f"Liq {money(c['liq'])}, 1h vol {money(c['vol1h'])}"
        )
    lines = [head, why]
    if c.get("dex_note"):
        lines.append(c["dex_note"])
    if c["flags"]:
        lines.append("Red flags: " + "; ".join(c["flags"]))
    lines += [f"CA: {c['token']}", link]
    return "\n".join(lines)


def detect_telegram_chat_ids(token):
    """Fetch chat IDs that have recently messaged the bot."""
    if not token:
        log("TELEGRAM_BOT_TOKEN not set")
        return []
    try:
        status, raw = http_request("GET", f"https://api.telegram.org/bot{token}/getUpdates", timeout=20)
        if status < 200 or status >= 300:
            log(f"Telegram getUpdates failed: HTTP {status}")
            return []
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        log(f"Telegram getUpdates failed: {type(exc).__name__}")
        return []
    found = []
    for upd in data.get("result", []) or []:
        msg = upd.get("message") or upd.get("channel_post") or {}
        chat = msg.get("chat") or {}
        if "id" in chat:
            cid = str(chat["id"])
            if cid not in found:
                found.append(cid)
    return found


def send_telegram(text, token, chat_ids_str):
    """Send to every chat id. Retry once per chat. True if at least one worked."""
    chats = [c.strip() for c in str(chat_ids_str or "").split(",") if c.strip()]
    if not token or not chats:
        log("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_IDS/TELEGRAM_CHAT_ID not set, cannot send")
        return False
    ok_any = False
    for chat in chats:
        for attempt in range(2):
            try:
                status, raw = http_request(
                    "POST",
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    form_data={"chat_id": chat, "text": text, "disable_web_page_preview": "true"},
                    timeout=25,
                )
                if 200 <= status < 300 and json.loads(raw.decode("utf-8")).get("ok"):
                    ok_any = True
                    break
                log(f"Telegram chat {chat} attempt {attempt + 1} failed: HTTP {status}")
            except Exception as exc:
                # Don't print the exception message: it could contain the bot token in the URL.
                log(f"Telegram chat {chat} attempt {attempt + 1} failed: {type(exc).__name__}")
            time.sleep(2)
    return ok_any


def log_alerts_to_spreadsheet(alerts, csv_path, sheet_webhook_url=""):
    """
    Append newly alerted tokens to alerts_history.csv (for Excel / Google Sheets IMPORTDATA)
    and optionally push them directly to a Google Sheets Apps Script Web App URL.
    """
    if not alerts:
        return

    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    headers = [
        "Date / Time (UTC)",
        "Strength",
        "Symbol",
        "Trigger",
        "1h Volume (USD)",
        "Surge Ratio (x)",
        "24h Volume (USD)",
        "Liquidity (USD)",
        "Pool Age (h)",
        "1h Traders",
        "Buyers / Sellers (1h)",
        "1h Price Change (%)",
        "Red Flags",
        "DexScreener Note",
        "Token CA",
        "DexScreener URL",
    ]

    rows = []
    for c in alerts:
        chg = f"{to_float(c['chg1h']):+.1f}%" if c.get("chg1h") not in (None, "") else "N/A"
        ratio_val = f"{c['ratio']:.2f}x" if "ratio" in c else (f"{c['multiple']:.1f}x" if "multiple" in c else "N/A")
        bs = f"{c['buyers']:.0f}/{c['sellers']:.0f}" if "buyers" in c else "N/A"
        traders = int(round(c["unique"])) if "unique" in c else ""
        chain_name = network_label(c.get("chain", "solana"))
        rows.append([
            now_str,
            c["strength"],
            c["symbol"],
            f"{chain_name} - {c['kind']}",
            round(to_float(c.get("vol1h")), 2),
            ratio_val,
            round(to_float(c.get("vol24h")), 2),
            round(to_float(c.get("liq")), 2),
            round(to_float(c.get("age")), 1),
            traders,
            bs,
            chg,
            "; ".join(c.get("flags") or []),
            c.get("dex_note", ""),
            c["token"],
            dex_url_for(c),
        ])

    file_exists = os.path.exists(csv_path) and os.path.getsize(csv_path) > 0
    try:
        with open(csv_path, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            if not file_exists:
                writer.writerow(headers)
            writer.writerows(rows)
        log(f"Logged {len(rows)} alert(s) to {csv_path}")
    except Exception as exc:
        log(f"Failed to write to {csv_path}: {exc}")

    if sheet_webhook_url:
        try:
            status, _ = http_request(
                "POST",
                sheet_webhook_url,
                json_body={"headers": headers, "rows": rows},
                timeout=20,
            )
            if 200 <= status < 400:
                log(f"Appended {len(rows)} row(s) to Google Sheet via webhook")
            else:
                log(f"Google Sheet webhook returned HTTP {status}")
        except Exception as exc:
            log(f"Failed to append to Google Sheet webhook: {exc}")


def load_state(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            st = json.load(f)
        st.setdefault("tokens", {})
        return st
    except FileNotFoundError:
        return {"tokens": {}}


def save_state(path, st):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=2)
    os.replace(tmp, path)


# ----------------------------------------------------------------------------
# One scan
# ----------------------------------------------------------------------------
def scan_once(cfg, dry_run):
    local_cfg = load_local_secrets()
    tg_token = get_secret(["TELEGRAM_BOT_TOKEN"], ["telegram_token", "telegram_bot_token"], local_cfg)
    tg_chats = get_secret(["TELEGRAM_CHAT_IDS", "TELEGRAM_CHAT_ID"], ["telegram_chat_ids", "telegram_chat_id"], local_cfg)
    sheet_url = get_secret(["GOOGLE_SHEET_WEBHOOK_URL"], ["google_sheet_webhook_url"], local_cfg)
    bearer = get_secret(["X_BEARER_TOKEN"], ["x_bearer_token"], local_cfg)

    networks = cfg.get("networks") or ([cfg["network"]] if cfg.get("network") else ["solana"])
    state_path = resolve_path(cfg["state_file"])
    csv_path = resolve_path(cfg["csv_file"])
    state = load_state(state_path)
    log(f"Scan started across {', '.join(networks)} ({len(state['tokens'])} tokens already alerted)")

    if not bearer:
        log("X_BEARER_TOKEN not set: skipping X chatter check (volume surges only)")

    total_pools = 0
    final = []
    for network in networks:
        pools = fetch_pools(network, cfg)
        total_pools += len(pools)
        log(f"GeckoTerminal [{network}]: {len(pools)} trending pools")
        if not pools:
            continue

        candidates = evaluate_surges(pools, cfg)
        log(f"[{network}] Volume surge candidates: {len(candidates)}")

        surge_tokens = {norm_addr(c["token"]) for c in candidates}
        if bearer:
            already = {
                norm_addr(p["token"]) for p in pools.values()
                if is_already_alerted(state["tokens"], network, p["token"])
            } | surge_tokens
            chatter = evaluate_chatter(pools, already, cfg, bearer)
            log(f"[{network}] X chatter candidates: {len(chatter)}")
            candidates += chatter

        # Never re-alert a token already in state; skip dead-liquidity tokens.
        fresh = [
            c for c in candidates
            if not is_already_alerted(state["tokens"], network, c["token"])
            and c["liq"] >= cfg["near_zero_liquidity_usd"]
        ]
        log(f"[{network}] New (not yet alerted) candidates: {len(fresh)}")
        if not fresh:
            continue

        # DexScreener cross-check + chart link
        dex = dex_lookup(network, [c["token"] for c in fresh])
        for c in fresh:
            pair = dex.get(norm_addr(c["token"]))
            c["pair"] = pair
            if pair:
                dliq = to_float((pair.get("liquidity") or {}).get("usd"))
                dvol = to_float((pair.get("volume") or {}).get("h1"))
                if dliq < cfg["min_liquidity_usd"]:
                    log(f"Dropped {c['symbol']} [{network}]: DexScreener liquidity {money(dliq)} is below the minimum")
                    continue
                if c["kind"] == "surge" and dvol and dvol < 0.5 * c["vol1h"]:
                    c["dex_note"] = f"Note: DexScreener shows lower 1h vol ({money(dvol)}), double-check"
            else:
                c["dex_note"] = "Note: not found on DexScreener, double-check"
            final.append(c)

    if total_pools == 0:
        raise RuntimeError("GeckoTerminal returned no data across any network")
    if not final:
        log("Scan finished: 0 alert(s) to send")
        return 0

    sent_alerts = []
    for c in final:
        msg = build_message(c, c.get("pair"))
        if dry_run:
            print("-" * 60)
            print("[DRY RUN] would send:")
            print(msg)
            sent_alerts.append(c)
            continue
        if send_telegram(msg, tg_token, tg_chats):
            skey = make_state_key(c["chain"], c["token"])
            state["tokens"][skey] = {
                "t": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
                "symbol": c["symbol"],
                "chain": c["chain"],
                "trigger": c["kind"],
                "pool": c["pool"],
            }
            save_state(state_path, state)  # save after each so a crash can't re-alert
            sent_alerts.append(c)
            log(f"Alert sent: {c['symbol']} [{c['chain']}] ({c['token']})")
        else:
            log(f"Alert NOT sent for {c['symbol']} [{c['chain']}]; will retry next scan")

    if dry_run:
        print("-" * 60)
    elif sent_alerts:
        log_alerts_to_spreadsheet(sent_alerts, csv_path, sheet_url)

    log(f"Scan finished: {len(sent_alerts)} alert(s) {'printed' if dry_run else 'sent'}")
    return len(sent_alerts)


def main():
    ap = argparse.ArgumentParser(description="Multi-chain volume surge alerts to Telegram + CSV/Google Sheets")
    ap.add_argument("--loop", action="store_true", help="scan every scan_interval_minutes, forever")
    ap.add_argument("--dry-run", action="store_true", help="print alerts instead of sending; state/CSV unchanged")
    ap.add_argument("--config", help="path to a JSON file overriding CONFIG values")
    ap.add_argument("--detect-chat-id", action="store_true", help="detect Telegram chat IDs that messaged the bot")
    args = ap.parse_args()

    if args.detect_chat_id:
        local_cfg = load_local_secrets()
        tg_token = get_secret(["TELEGRAM_BOT_TOKEN"], ["telegram_token", "telegram_bot_token"], local_cfg)
        ids = detect_telegram_chat_ids(tg_token)
        if ids:
            print("Detected chat ID(s):", ",".join(ids))
        else:
            print("No chat IDs found yet. Send a message (e.g. 'hi') to your bot in Telegram and retry.")
        return

    cfg = dict(CONFIG)
    if args.config:
        with open(args.config, "r", encoding="utf-8") as f:
            cfg.update(json.load(f))

    if args.dry_run:
        log("DRY RUN: nothing will be sent and state.json / CSV will not be changed")

    if not args.loop:
        try:
            scan_once(cfg, args.dry_run)
        except Exception as exc:
            log(f"Scan failed: {exc}")
            sys.exit(1)
        return

    while True:
        try:
            scan_once(cfg, args.dry_run)
        except Exception as exc:
            log(f"Scan failed (will try again next round): {exc}")
        time.sleep(cfg["scan_interval_minutes"] * 60)


if __name__ == "__main__":
    main()
