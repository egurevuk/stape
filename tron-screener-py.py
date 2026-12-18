"""
USDT TRC-20 Outgoing Wallet Screener - Streamlit Web App

requirements.txt:
    streamlit
    requests
    pandas

Streamlit secret (App settings -> Secrets):
    TRONGRID_API_KEY = "your-key"
"""

import os
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, time as dtime, timedelta, timezone

import pandas as pd
import requests
import streamlit as st
from requests.adapters import HTTPAdapter

# -- Config --------------------------------------------------------------------
USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
TRONGRID_BASE = "https://api.trongrid.io"
FALLBACK_ENERGY_PRICE_SUN = 100  # used only if the network price cannot be fetched
MAX_TX = 20000          # most outgoing transfers scanned per period
MAX_WALLET_TX = 60000   # most wallet transactions read for fee data
PAGE_SIZE = 200         # TronGrid maximum
LOOKUP_WORKERS = 4      # parallel single-transaction lookups (fallback only)
MIN_INTERVAL = 0.1      # seconds between requests, to stay under TronGrid's rate limit
DAY_MS = 86_400_000

PERIODS = ["Last month", "This month", "Last 7 days", "Last 30 days", "Last 90 days", "Custom range"]


# -- API helpers ---------------------------------------------------------------
KEY_NAMES = {"TRONGRIDAPIKEY", "TRONPROAPIKEY", "TRONAPIKEY", "TRONGRIDKEY", "APIKEY"}


def _normalise(name):
    return "".join(ch for ch in str(name).upper() if ch.isalnum())


def _walk_secrets(node, prefix=""):
    """Yield (name, value) for every secret, including ones nested inside [sections]."""
    try:
        keys = list(node.keys())
    except Exception:
        return
    for k in keys:
        try:
            value = node[k]
        except Exception:
            continue
        if hasattr(value, "keys"):
            yield from _walk_secrets(value, f"{prefix}{k}.")
        else:
            yield f"{prefix}{k}", value


def secret_names():
    """Names (never values) of the secrets the app can see, for troubleshooting."""
    try:
        return [name for name, _ in _walk_secrets(st.secrets)]
    except Exception:
        return []


def api_key():
    """TronGrid key from Streamlit secrets (any capitalisation, any section) or the environment."""
    try:
        for name, value in _walk_secrets(st.secrets):
            if _normalise(name.split(".")[-1]) in KEY_NAMES and str(value).strip():
                return str(value).strip().strip('"').strip("'")
    except Exception:
        pass
    return os.environ.get("TRONGRID_API_KEY", "").strip()


def api_headers():
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    key = api_key()
    if key:
        headers["TRON-PRO-API-KEY"] = key
    return headers


def get(url, params=None):
    r = requests.get(url, params=params, headers=api_headers(), timeout=15)
    r.raise_for_status()
    return r.json()


@st.cache_data(ttl=300, show_spinner=False)
def get_trx_usd():
    """Current TRX price in USD. Returns (price, source) or (None, None)."""
    try:
        r = requests.get(
            "https://api.coingecko.com/api/v3/simple/price",
            params={"ids": "tron", "vs_currencies": "usd"},
            timeout=10,
        )
        r.raise_for_status()
        return float(r.json()["tron"]["usd"]), "CoinGecko"
    except Exception:
        pass
    try:
        r = requests.get(
            "https://api.binance.com/api/v3/ticker/price",
            params={"symbol": "TRXUSDT"},
            timeout=10,
        )
        r.raise_for_status()
        return float(r.json()["price"]), "Binance"
    except Exception:
        return None, None


@st.cache_data(ttl=3600, show_spinner=False)
def get_network_energy_price_sun():
    """Current price of 1 energy unit in SUN when it is paid by burning TRX."""
    try:
        data = get(f"{TRONGRID_BASE}/wallet/getenergyprices")
        last = data["prices"].split(",")[-1]
        return int(last.split(":")[1])
    except Exception:
        return None


@st.cache_data(ttl=3600, show_spinner=False)
def get_energy_per_staked_trx(wallet):
    """Energy units one staked TRX produces per day at current network totals."""
    try:
        r = requests.post(
            f"{TRONGRID_BASE}/wallet/getaccountresource",
            json={"address": wallet, "visible": True},
            headers=api_headers(),
            timeout=15,
        )
        r.raise_for_status()
        data = r.json()
        return data["TotalEnergyLimit"] / data["TotalEnergyWeight"]
    except Exception:
        return None


# -- Data fetching (TronGrid) ---------------------------------------------------
_rate_lock = threading.Lock()
_last_request = [0.0]


def throttle():
    """Space requests out so parallel workers never exceed the rate limit together."""
    with _rate_lock:
        wait = MIN_INTERVAL - (time.monotonic() - _last_request[0])
        if wait > 0:
            time.sleep(wait)
        _last_request[0] = time.monotonic()


def make_session():
    session = requests.Session()
    session.headers.update(api_headers())
    session.key_rejected = False
    session.mount("https://", HTTPAdapter(pool_connections=LOOKUP_WORKERS, pool_maxsize=LOOKUP_WORKERS))
    return session


def request_json(session, method, url, params=None, body=None, attempts=6):
    """Request with throttling; waits and retries when TronGrid rate-limits or errors."""
    for i in range(attempts):
        throttle()
        retry_after = None
        try:
            r = session.request(method, url, params=params, json=body, timeout=20)
            if r.status_code == 401 and "TRON-PRO-API-KEY" in session.headers:
                # TronGrid rejected the key: carry on without it instead of failing the scan
                session.headers.pop("TRON-PRO-API-KEY", None)
                session.key_rejected = True
                r = session.request(method, url, params=params, json=body, timeout=20)
            if r.status_code in (403, 429, 500, 502, 503, 504):
                retry_after = r.headers.get("Retry-After")
            r.raise_for_status()
            return r.json()
        except Exception:
            if i == attempts - 1:
                raise
            try:
                delay = float(retry_after)
            except (TypeError, ValueError):
                delay = 2 ** i
            time.sleep(min(delay, 30) + random.random() * 0.3)


@st.cache_resource
def tx_detail_cache():
    """Fee details already fetched, kept between scans so repeat scans are instant."""
    return {}


def fetch_page(session, url, params, fingerprint):
    p = dict(params)
    if fingerprint:
        p["fingerprint"] = fingerprint
    data = request_json(session, "GET", url, params=p)
    if data.get("success") is False:
        raise RuntimeError(data.get("error") or "TronGrid returned an error")
    return data.get("data") or [], (data.get("meta") or {}).get("fingerprint")


def fetch_outgoing(session, wallet, ts_start, ts_end, status_text):
    """Outgoing USDT transfers only, 200 per request. Returns (transfers, truncated)."""
    url = f"{TRONGRID_BASE}/v1/accounts/{wallet}/transactions/trc20"
    params = {
        "only_from": "true",
        "only_confirmed": "true",
        "contract_address": USDT_CONTRACT,
        "min_timestamp": ts_start,
        "max_timestamp": ts_end,
        "limit": PAGE_SIZE,
    }
    by_hash, fingerprint, truncated = {}, None, False
    while True:
        batch, fingerprint = fetch_page(session, url, params, fingerprint)
        for t in batch:
            if t.get("type", "Transfer") != "Transfer" or t.get("from") != wallet:
                continue
            tx_hash = t.get("transaction_id", "")
            usdt = int(t.get("value") or 0) / 1e6
            if tx_hash in by_hash:
                # several transfers inside one transaction: count the fee once
                by_hash[tx_hash]["usdt"] += usdt
                continue
            by_hash[tx_hash] = {
                "tx_hash": tx_hash,
                "timestamp": t.get("block_timestamp") or 0,
                "to_addr": t.get("to", ""),
                "usdt": usdt,
            }
        status_text.text(f"Fetching outgoing USDT transfers... {len(by_hash):,} found")
        if not fingerprint or not batch:
            break
        if len(by_hash) >= MAX_TX:
            truncated = True
            break
    return list(by_hash.values()), truncated


EMPTY_DETAIL = {
    "energy_total": 0, "energy_staked": 0, "energy_burned": 0,
    "trx_burned": 0.0, "trx_saved": 0.0, "energy_price_sun": 0,
}


def build_detail(energy_total, energy_staked, origin_energy, energy_fee, net_fee, total_fee, network_price_sun):
    """Turn raw receipt numbers (energy units and SUN) into the figures the report shows."""
    energy_burned = max(energy_total - energy_staked - origin_energy, 0)
    price_sun = (energy_fee / energy_burned) if energy_burned > 0 and energy_fee > 0 else network_price_sun
    return {
        "energy_total": energy_total,
        "energy_staked": energy_staked,
        "energy_burned": energy_burned,
        "trx_burned": max(total_fee, energy_fee + net_fee) / 1e6,
        "trx_saved": energy_staked * price_sun / 1e6,
        "energy_price_sun": price_sun,
    }


def fetch_fee_map(session, wallet, ts_start, ts_end, needed, network_price_sun, status_text):
    """
    Fee details for many transactions at once: reads the wallet's own transaction list,
    200 per request, and keeps the ones in `needed` (a set of hashes).
    """
    url = f"{TRONGRID_BASE}/v1/accounts/{wallet}/transactions"
    params = {
        "only_from": "true",
        "only_confirmed": "true",
        "min_timestamp": ts_start,
        "max_timestamp": ts_end,
        "limit": PAGE_SIZE,
    }
    found, fingerprint, read = {}, None, 0
    while len(found) < len(needed):
        batch, fingerprint = fetch_page(session, url, params, fingerprint)
        if read == 0 and batch and not any("energy_usage_total" in tx for tx in batch):
            break  # this list carries no fee data; fall back to single lookups
        read += len(batch)
        for tx in batch:
            tx_hash = tx.get("txID")
            if tx_hash not in needed or "energy_usage_total" not in tx:
                continue
            ret = (tx.get("ret") or [{}])[0]
            found[tx_hash] = build_detail(
                tx.get("energy_usage_total", 0), tx.get("energy_usage", 0), 0,
                tx.get("energy_fee", 0), tx.get("net_fee", 0), ret.get("fee", 0), network_price_sun,
            )
        status_text.text(f"Fetching energy & fee details... {len(found):,}/{len(needed):,}")
        if not fingerprint or not batch or read >= MAX_WALLET_TX:
            break
    return found


def fetch_tx_detail(session, tx_hash, network_price_sun):
    """Fee details for one transaction. Raises if the lookup fails."""
    data = request_json(session, "POST", f"{TRONGRID_BASE}/wallet/gettransactioninfobyid", body={"value": tx_hash})
    if not data or "receipt" not in data:
        raise ValueError("no receipt returned")
    receipt = data["receipt"]
    return build_detail(
        receipt.get("energy_usage_total", 0), receipt.get("energy_usage", 0), receipt.get("origin_energy_usage", 0),
        receipt.get("energy_fee", 0), receipt.get("net_fee", 0), data.get("fee", 0), network_price_sun,
    )


def enrich(session, wallet, ts_start, ts_end, txs, network_price_sun, progress_bar, status_text):
    """Adds fee details to every transfer. Returns counts: cached, bulk, single, failed."""
    cache = tx_detail_cache()
    if len(cache) > 200_000:
        cache.clear()

    counts = {"cached": 0, "bulk": 0, "single": 0, "failed": 0}
    todo = {}
    for tx in txs:
        if tx["tx_hash"] in cache:
            tx.update(cache[tx["tx_hash"]])
            counts["cached"] += 1
        else:
            todo[tx["tx_hash"]] = tx

    if todo:
        bulk = fetch_fee_map(session, wallet, ts_start, ts_end, set(todo), network_price_sun, status_text)
        for tx_hash, detail in bulk.items():
            cache[tx_hash] = detail
            todo.pop(tx_hash).update(detail)
            counts["bulk"] += 1

    if todo:
        total, done = len(todo), 0
        with ThreadPoolExecutor(max_workers=LOOKUP_WORKERS) as pool:
            futures = {pool.submit(fetch_tx_detail, session, h, network_price_sun): tx for h, tx in todo.items()}
            for fut in as_completed(futures):
                tx = futures[fut]
                try:
                    detail = fut.result()
                    cache[tx["tx_hash"]] = detail
                    tx.update(detail)
                    counts["single"] += 1
                except Exception:
                    tx.update(EMPTY_DETAIL)
                    counts["failed"] += 1
                done += 1
                if done % 10 == 0 or done == total:
                    progress_bar.progress(done / total)
                    status_text.text(f"Looking up remaining transactions one by one... {done:,}/{total:,}")
    return counts


# -- Period selection ----------------------------------------------------------
def period_dates(choice, today):
    """Return (start_date, end_date), both inclusive."""
    if choice == "Last month":
        end = today.replace(day=1) - timedelta(days=1)
        return end.replace(day=1), end
    if choice == "This month":
        return today.replace(day=1), today
    if choice == "Last 7 days":
        return today - timedelta(days=6), today
    if choice == "Last 30 days":
        return today - timedelta(days=29), today
    if choice == "Last 90 days":
        return today - timedelta(days=89), today
    return None


# -- Staking model -------------------------------------------------------------
def simulate_covered(events, capacity):
    """
    Replay the burned energy of each transaction against an extra energy pool.
    The pool holds at most `capacity` units and refills linearly over 24 hours.
    events: list of (timestamp_ms, burned_energy) sorted by time.
    Returns the energy the pool would have covered.
    """
    if capacity <= 0:
        return 0.0
    avail, prev, covered = capacity, None, 0.0
    for ts, burned in events:
        if prev is not None:
            avail = min(capacity, avail + capacity * (ts - prev) / DAY_MS)
        prev = ts
        used = min(avail, burned)
        avail -= used
        covered += used
    return covered


def stake_outcome(stake, events, energy_per_trx, price_sun, days, vote_apr):
    """Annualised result of staking `stake` extra TRX."""
    covered = simulate_covered(events, stake * energy_per_trx)
    saved_year = covered * price_sun / 1e6 * 365 / days
    rewards_year = stake * vote_apr
    roi = (saved_year + rewards_year) / stake if stake > 0 else 0.0
    return {"stake": stake, "covered": covered, "saved_year": saved_year,
            "rewards_year": rewards_year, "roi": roi}


def max_stake_for_roi(events, energy_per_trx, price_sun, days, vote_apr, target):
    """Largest extra stake whose annual ROI still meets the target (None if unreachable)."""
    total_burned = sum(b for _, b in events)
    if total_burned <= 0 or target <= vote_apr:
        return None
    lo = 1.0
    if stake_outcome(lo, events, energy_per_trx, price_sun, days, vote_apr)["roi"] < target:
        return None
    # no stake above this can reach the target even with every unit of energy covered
    hi = total_burned * price_sun / 1e6 * 365 / days / (target - vote_apr)
    hi = max(hi, lo)
    for _ in range(60):
        mid = (lo + hi) / 2
        if stake_outcome(mid, events, energy_per_trx, price_sun, days, vote_apr)["roi"] >= target:
            lo = mid
        else:
            hi = mid
    return lo


def stake_for_full_cover(events, energy_per_trx):
    """Smallest extra stake that would have covered every burned energy unit."""
    total_burned = sum(b for _, b in events)
    if total_burned <= 0:
        return 0.0
    lo, hi = 0.0, total_burned / energy_per_trx  # a pool as large as the whole period's burn
    for _ in range(60):
        mid = (lo + hi) / 2
        if simulate_covered(events, mid * energy_per_trx) >= total_burned * 0.999:
            hi = mid
        else:
            lo = mid
    return hi


# -- UI ------------------------------------------------------------------------
def usd(x):
    return f"${x:,.2f}"


def render_staking_advice(df, wallet, days, trx_usd, target, vote_apr):
    st.subheader("Staking advice")

    energy_per_trx = get_energy_per_staked_trx(wallet)
    price_sun = get_network_energy_price_sun()
    if not price_sun:
        prices = df.loc[df["energy_price_sun"] > 0, "energy_price_sun"]
        price_sun = float(prices.median()) if len(prices) else FALLBACK_ENERGY_PRICE_SUN

    if not energy_per_trx:
        st.warning(
            "Could not read the network staking totals from TronGrid, so the staking "
            "advice cannot be calculated. Check the TRONGRID_API_KEY secret and rescan."
        )
        return

    events = [
        (int(ts), float(b))
        for ts, b in df.sort_values("timestamp")[["timestamp", "energy_burned"]].values
        if b > 0
    ]
    total_burned = sum(b for _, b in events)

    st.caption(
        f"Network today: 1 staked TRX gives {energy_per_trx:,.2f} energy per day, and burning "
        f"costs {price_sun:,.0f} SUN per energy unit. Period analysed: {days:.0f} days."
    )

    if total_burned <= 0:
        st.success("No energy was paid for by burning TRX in this period, so extra staking would not save anything.")
        return

    full_stake = stake_for_full_cover(events, energy_per_trx)
    best = max_stake_for_roi(events, energy_per_trx, price_sun, days, vote_apr, target)
    # staking beyond full coverage saves nothing more, so never recommend more than that
    covers_everything = best is not None and best >= full_stake
    if covers_everything:
        best = full_stake

    if best is None:
        small = stake_outcome(1.0, events, energy_per_trx, price_sun, days, vote_apr)
        full = stake_outcome(full_stake, events, energy_per_trx, price_sun, days, vote_apr)
        st.error(
            f"A {target:.0%} annual ROI is not reachable for this wallet. The best case is "
            f"{small['roi']:.1%} on a very small stake, and {full['roi']:.1%} if you stake "
            f"{full_stake:,.0f} TRX ({usd(full_stake * trx_usd)}) to cover all burned energy."
        )
        levels = [full_stake * f for f in (0.25, 0.5, 1.0)]
    else:
        out = stake_outcome(best, events, energy_per_trx, price_sun, days, vote_apr)
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Stake up to", f"{best:,.0f} TRX", usd(best * trx_usd), delta_color="off")
        c2.metric("Annual saving", f"{out['saved_year']:,.0f} TRX", usd(out["saved_year"] * trx_usd), delta_color="off")
        c3.metric("Annual ROI", f"{out['roi']:.1%}")
        c4.metric("Burned energy covered", f"{out['covered'] / total_burned:.0%}")
        if covers_everything:
            st.write(
                f"Staking **{best:,.0f} TRX** would have covered all the energy this wallet burned, "
                f"at a return above the {target:.0%} target. Staking more than that saves nothing extra."
            )
        else:
            st.write(
                f"Any extra stake up to **{best:,.0f} TRX** keeps the return at or above {target:.0%} a year. "
                f"Staking more than that still saves fees, but pulls the overall return below the target."
            )
        levels = sorted({best * 0.25, best * 0.5, best, full_stake})

    rows = []
    for s in levels:
        o = stake_outcome(s, events, energy_per_trx, price_sun, days, vote_apr)
        rows.append({
            "Extra stake (TRX)": round(s),
            "Extra stake (USD)": round(s * trx_usd, 2),
            "Energy per day": round(s * energy_per_trx),
            "Burn covered": f"{o['covered'] / total_burned:.0%}",
            "Saving per year (TRX)": round(o["saved_year"], 2),
            "Saving per year (USD)": round(o["saved_year"] * trx_usd, 2),
            "Voting rewards per year (USD)": round(o["rewards_year"] * trx_usd, 2),
            "Annual ROI": f"{o['roi']:.1%}",
        })
    st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

    st.caption(
        "How this is calculated: the burned energy of every transaction in the period is replayed "
        "against an extra energy pool that refills over 24 hours, then scaled to a year. "
        "ROI = (fee saving + voting rewards) / TRX staked. Because the saving and the stake are both "
        "in TRX, the percentage is the same in USD at a constant TRX price; the staked TRX itself "
        "still moves with the market. Unstaking takes 14 days, and energy per staked TRX changes "
        "as the network's total stake changes."
    )


def main():
    st.set_page_config(page_title="TRON USDT Screener", page_icon="🔍", layout="wide")
    st.title("USDT TRC-20 Wallet Screener")
    st.caption("Outgoing USDT transfers: energy consumed, TRX burned and saved, costs in USD, staking advice")

    today = datetime.now(timezone.utc).date()

    with st.sidebar:
        st.header("Settings")
        wallet = st.text_input("Wallet address", placeholder="Enter TRON address (T...)").strip()

        choice = st.selectbox("Period", PERIODS, index=0)
        if choice == "Custom range":
            default_start, default_end = period_dates("Last month", today)
            picked = st.date_input("Date range (UTC)", value=(default_start, default_end), max_value=today)
            if isinstance(picked, (list, tuple)) and len(picked) == 2:
                start_date, end_date = picked
            else:
                start_date = end_date = None
        else:
            start_date, end_date = period_dates(choice, today)
            st.caption(f"{start_date:%d %b %Y} to {end_date:%d %b %Y} (UTC)")

        st.divider()
        target_pct = st.number_input("Target staking ROI (% per year)", 1.0, 500.0, 20.0, 1.0)
        vote_pct = st.number_input(
            "Voting rewards on staked TRX (% per year)", 0.0, 20.0, 0.0, 0.5,
            help="Staked TRX can also earn voting rewards. Leave at 0 to judge the stake on fee savings alone.",
        )

        auto_price, source = get_trx_usd()
        if auto_price:
            trx_usd = auto_price
            st.caption(f"TRX price: ${trx_usd:.4f} ({source})")
        else:
            trx_usd = st.number_input("TRX price in USD (live rate unavailable)", 0.0001, 100.0, 0.25, 0.01, format="%.4f")

        key = api_key()
        if key and not re.fullmatch(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", key):
            st.warning(
                f"The stored API key is {len(key)} characters and does not look like a TronGrid key, "
                "which is 36 characters in the form xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx. "
                "Check the value in Secrets."
            )
        elif key:
            st.caption("TronGrid API key: loaded")
        else:
            names = secret_names()
            seen = ", ".join(names) if names else "none"
            st.warning(
                "No TronGrid API key found, so scans run slowly. "
                f"Secret names this app can see: {seen}. "
                'Expected a line like TRONGRID_API_KEY = "your-key".'
            )

        run_btn = st.button("Scan wallet", use_container_width=True, type="primary")

    if run_btn:
        if not wallet.startswith("T") or len(wallet) != 34:
            st.error("Please enter a valid TRON wallet address (34 characters, starting with T).")
        elif not start_date or not end_date:
            st.error("Please pick both a start and an end date.")
        else:
            start_dt = datetime.combine(start_date, dtime.min, tzinfo=timezone.utc)
            end_dt = min(
                datetime.combine(end_date, dtime.max, tzinfo=timezone.utc),
                datetime.now(timezone.utc),
            )
            progress, status = st.progress(0.0), st.empty()
            try:
                t0 = time.time()
                session = make_session()
                ts_start, ts_end = int(start_dt.timestamp() * 1000), int(end_dt.timestamp() * 1000)
                network_price = get_network_energy_price_sun() or FALLBACK_ENERGY_PRICE_SUN
                txs, truncated = fetch_outgoing(session, wallet, ts_start, ts_end, status)
                counts = {"failed": 0}
                if txs:
                    counts = enrich(session, wallet, ts_start, ts_end, txs, network_price, progress, status)
                progress.empty()
                status.empty()
                st.session_state["scan"] = {
                    "wallet": wallet,
                    "start": start_dt,
                    "end": end_dt,
                    "txs": txs,
                    "failed": counts["failed"],
                    "single": counts.get("single", 0),
                    "key_rejected": session.key_rejected,
                    "truncated": truncated,
                    "seconds": time.time() - t0,
                }
            except Exception as e:
                progress.empty()
                status.empty()
                st.error(f"Error: {e}")

    scan = st.session_state.get("scan")
    if not scan:
        st.info("Enter a wallet address, choose a period and press Scan wallet.")
        return

    st.markdown(f"**{scan['wallet']}** · {scan['start']:%d %b %Y} to {scan['end']:%d %b %Y} (UTC)")
    note = f"Scanned in {scan.get('seconds', 0):.0f} seconds."
    if scan.get("single"):
        note += f" {scan['single']:,} transactions needed an individual lookup."
    st.caption(note)
    if scan.get("key_rejected"):
        st.warning(
            "TronGrid rejected the API key (401 Unauthorized), so this scan ran without it and was slower. "
            "Copy the key again from your TronGrid dashboard into Secrets, and check the key is still "
            "active and has no access restrictions switched on."
        )
    if scan.get("truncated"):
        st.warning(
            f"This wallet has more than {MAX_TX:,} outgoing USDT transfers in the period, so only the most "
            f"recent {MAX_TX:,} were scanned. Choose a shorter period for complete totals."
        )
    if scan.get("failed"):
        st.warning(
            f"Fee details could not be fetched for {scan['failed']:,} transactions, so they count as zero "
            "in the totals. Scan again in a minute; transactions already fetched are reused."
        )
    if not scan["txs"]:
        st.warning("No outgoing USDT transactions found in this period.")
        return

    df = pd.DataFrame(scan["txs"])
    df["datetime"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
    df["burned_usd"] = df["trx_burned"] * trx_usd
    df["saved_usd"] = df["trx_saved"] * trx_usd
    days = max((scan["end"] - scan["start"]).total_seconds() / 86400, 1.0)

    # -- Summary ---------------------------------------------------------------
    trx_burned, trx_saved = df["trx_burned"].sum(), df["trx_saved"].sum()
    no_stake = trx_burned + trx_saved
    saved_share = trx_saved / no_stake if no_stake > 0 else 0

    st.subheader("Summary")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Transactions", f"{len(df):,}")
    c2.metric("USDT sent", f"{df['usdt'].sum():,.2f}")
    c3.metric("TRX burned", f"{trx_burned:,.2f} TRX", usd(trx_burned * trx_usd), delta_color="off")
    c4.metric("TRX saved by staked energy", f"{trx_saved:,.2f} TRX", usd(trx_saved * trx_usd), delta_color="off")

    c5, c6, c7, c8 = st.columns(4)
    c5.metric("Total energy", f"{int(df['energy_total'].sum()):,}")
    c6.metric("Energy from stake", f"{int(df['energy_staked'].sum()):,}")
    c7.metric("Energy burned", f"{int(df['energy_burned'].sum()):,}")
    c8.metric("Cost without any stake", f"{no_stake:,.2f} TRX", f"{usd(no_stake * trx_usd)} · {saved_share:.0%} saved", delta_color="off")

    st.caption(f"USD values use the current rate of ${trx_usd:.4f} per TRX, not the rate on each transaction date.")

    # -- Staking advice --------------------------------------------------------
    render_staking_advice(df, scan["wallet"], days, trx_usd, target_pct / 100, vote_pct / 100)

    # -- Transactions ----------------------------------------------------------
    st.subheader("Transactions")
    display = df[[
        "datetime", "usdt", "energy_total", "energy_staked", "energy_burned",
        "trx_burned", "burned_usd", "trx_saved", "saved_usd", "to_addr", "tx_hash",
    ]].sort_values("datetime", ascending=False).copy()
    display.columns = [
        "Date (UTC)", "USDT", "Energy total", "Energy staked", "Energy burned",
        "TRX burned", "Burned (USD)", "TRX saved", "Saved (USD)", "To address", "TX hash",
    ]
    st.dataframe(
        display,
        use_container_width=True,
        hide_index=True,
        column_config={
            "USDT": st.column_config.NumberColumn(format="%.2f"),
            "TRX burned": st.column_config.NumberColumn(format="%.4f"),
            "Burned (USD)": st.column_config.NumberColumn(format="$%.4f"),
            "TRX saved": st.column_config.NumberColumn(format="%.4f"),
            "Saved (USD)": st.column_config.NumberColumn(format="$%.4f"),
        },
    )

    st.download_button(
        "Download CSV",
        display.to_csv(index=False).encode("utf-8"),
        file_name=f"usdt_outgoing_{scan['wallet'][:10]}_{scan['start']:%Y%m%d}_{scan['end']:%Y%m%d}.csv",
        mime="text/csv",
    )


if __name__ == "__main__":
    main()
