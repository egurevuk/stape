"""
USDT TRC-20 Outgoing Wallet Screener - Streamlit Web App

requirements.txt:
    streamlit
    requests
    pandas

Streamlit secret (App settings -> Secrets):
    TRONGRID_API_KEY = "your-key"
"""

import random
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, time as dtime, timedelta, timezone

import pandas as pd
import requests
import streamlit as st
from requests.adapters import HTTPAdapter

# -- Config --------------------------------------------------------------------
USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
TRONSCAN_BASE = "https://apilist.tronscanapi.com/api"
TRONGRID_BASE = "https://api.trongrid.io"
FALLBACK_ENERGY_PRICE_SUN = 100  # used only if the network price cannot be fetched
MAX_TX = 10000          # most transfers scanned per period
PAGE_SIZE = 50
DEFAULT_WORKERS = 8     # parallel requests
DAY_MS = 86_400_000

PERIODS = ["Last month", "This month", "Last 7 days", "Last 30 days", "Last 90 days", "Custom range"]


# -- API helpers ---------------------------------------------------------------
def api_headers():
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    try:
        key = st.secrets["TRONGRID_API_KEY"]
    except Exception:
        key = ""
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


# -- Data fetching -------------------------------------------------------------
def make_session(workers):
    """One shared connection pool for all parallel requests."""
    session = requests.Session()
    session.headers.update(api_headers())
    session.mount("https://", HTTPAdapter(pool_connections=workers, pool_maxsize=workers))
    return session


def get_retry(session, url, params=None, attempts=5):
    """GET with retries, backing off when the API rate-limits or errors."""
    for i in range(attempts):
        try:
            r = session.get(url, params=params, timeout=20)
            r.raise_for_status()
            return r.json()
        except Exception:
            if i == attempts - 1:
                raise
            time.sleep(0.5 * 2 ** i + random.random() * 0.3)


@st.cache_resource
def tx_detail_cache():
    """Fee details already fetched, kept between scans so repeat scans are instant."""
    return {}


def fetch_transfer_page(session, wallet, ts_start, ts_end, start):
    params = {
        "limit": PAGE_SIZE,
        "start": start,
        "relatedAddress": wallet,
        "contract_address": USDT_CONTRACT,
        "start_timestamp": ts_start,
        "end_timestamp": ts_end,
        "db_version": 1,
    }
    data = get_retry(session, f"{TRONSCAN_BASE}/token_trc20/transfers", params)
    items = data.get("token_transfers") or data.get("data") or []
    total = data.get("total") or data.get("rangeTotal") or len(items)
    return items, total


def fetch_outgoing(session, wallet, ts_start, ts_end, workers, progress_bar, status_text):
    """Returns (outgoing transfers, truncated flag). Pages are fetched in parallel."""
    status_text.text("Fetching transfers...")
    first_items, total = fetch_transfer_page(session, wallet, ts_start, ts_end, 0)
    pages = {0: first_items}

    starts = list(range(PAGE_SIZE, min(total, MAX_TX), PAGE_SIZE)) if len(first_items) == PAGE_SIZE else []
    if starts:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(fetch_transfer_page, session, wallet, ts_start, ts_end, st_): st_
                for st_ in starts
            }
            for done, fut in enumerate(as_completed(futures), 1):
                pages[futures[fut]] = fut.result()[0]
                progress_bar.progress(0.2 * done / len(starts))
                status_text.text(f"Fetching transfers... page {done + 1}/{len(starts) + 1}")

    by_hash = {}
    for start in sorted(pages):
        for t in pages[start]:
            from_addr = t.get("from_address") or t.get("transferFromAddress", "")
            if from_addr.lower() != wallet.lower():
                continue
            tx_hash = t.get("transaction_id") or t.get("transactionHash", "")
            usdt = int(t.get("quant") or t.get("amount") or t.get("value") or 0) / 1e6
            if tx_hash in by_hash:
                # several transfers inside one transaction: count the fee once
                by_hash[tx_hash]["usdt"] += usdt
                continue
            by_hash[tx_hash] = {
                "tx_hash": tx_hash,
                "timestamp": t.get("block_ts") or t.get("blockTimestamp") or 0,
                "to_addr": t.get("to_address") or t.get("transferToAddress", ""),
                "usdt": usdt,
            }

    return list(by_hash.values()), total > MAX_TX


EMPTY_DETAIL = {
    "energy_total": 0, "energy_staked": 0, "energy_burned": 0,
    "trx_burned": 0.0, "trx_saved": 0.0, "energy_price_sun": 0,
}


def fetch_tx_detail(session, tx_hash):
    """Energy and fee figures for one transaction. Raises if the API call fails."""
    data = get_retry(session, f"{TRONSCAN_BASE}/transaction-info", {"hash": tx_hash})
    cost = data.get("cost")
    if not cost:
        raise ValueError("no cost data returned")

    energy_total = cost.get("energy_usage_total", 0)
    energy_staked = cost.get("energy_usage", 0)
    energy_burned = max(energy_total - energy_staked, 0)
    energy_fee = cost.get("energy_fee", 0)
    net_fee = cost.get("net_fee", 0)
    total_fee_sun = cost.get("fee", 0)
    trx_burned = total_fee_sun / 1e6 if total_fee_sun else (energy_fee + net_fee) / 1e6

    energy_fee_cost = cost.get("energy_fee_cost", 0) or FALLBACK_ENERGY_PRICE_SUN
    price_sun = (energy_fee / energy_burned) if energy_burned > 0 else energy_fee_cost
    trx_saved = energy_staked * price_sun / 1e6

    return {
        "energy_total": energy_total,
        "energy_staked": energy_staked,
        "energy_burned": energy_burned,
        "trx_burned": trx_burned,
        "trx_saved": trx_saved,
        "energy_price_sun": energy_fee_cost,
    }


def enrich(session, txs, workers, progress_bar, status_text):
    """Adds fee details to every transaction, in parallel. Returns the number that failed."""
    cache = tx_detail_cache()
    if len(cache) > 100_000:
        cache.clear()

    todo = []
    for tx in txs:
        if tx["tx_hash"] in cache:
            tx.update(cache[tx["tx_hash"]])
        else:
            todo.append(tx)

    failed, total = 0, len(txs)
    done = total - len(todo)
    if todo:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(fetch_tx_detail, session, tx["tx_hash"]): tx for tx in todo}
            for fut in as_completed(futures):
                tx = futures[fut]
                try:
                    detail = fut.result()
                    cache[tx["tx_hash"]] = detail
                    tx.update(detail)
                except Exception:
                    tx.update(EMPTY_DETAIL)
                    failed += 1
                done += 1
                if done % 10 == 0 or done == total:
                    progress_bar.progress(0.2 + 0.8 * done / total)
                    status_text.text(f"Fetching energy & fee details... {done}/{total}")
    return failed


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

        workers = st.slider(
            "Parallel requests", 1, 16, DEFAULT_WORKERS,
            help="Higher is faster. Lower it if a scan reports transactions whose fee details could not be fetched.",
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
                session = make_session(workers)
                txs, truncated = fetch_outgoing(
                    session, wallet, int(start_dt.timestamp() * 1000), int(end_dt.timestamp() * 1000),
                    workers, progress, status,
                )
                failed = enrich(session, txs, workers, progress, status) if txs else 0
                progress.empty()
                status.empty()
                st.session_state["scan"] = {
                    "wallet": wallet,
                    "start": start_dt,
                    "end": end_dt,
                    "txs": txs,
                    "failed": failed,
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
    st.caption(f"Scanned in {scan.get('seconds', 0):.0f} seconds.")
    if scan.get("truncated"):
        st.warning(
            f"This wallet has more than {MAX_TX:,} USDT transfers in the period, so only the most recent "
            f"{MAX_TX:,} were scanned. Choose a shorter period for complete totals."
        )
    if scan.get("failed"):
        st.warning(
            f"Fee details could not be fetched for {scan['failed']} transactions, so they count as zero "
            "in the totals. Lower 'Parallel requests' and scan again; transactions already fetched are reused."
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
