import os
import itertools
import time
from datetime import datetime, timezone, timedelta

import pandas as pd
import requests
import streamlit as st

API_BASE = "https://therundown.io/api/v2"
FREE_BOOKS = {
    "19": "DraftKings",
    "22": "BetMGM",
    "23": "FanDuel",
}
MARKETS = {
    1: "Moneyline",
    2: "Spread",
    3: "Game total",
}
SPORTS = {
    "NFL": 2,
    "NBA": 4,
    "MLB": 3,
    "NHL": 6,
    "College football (NCAAF)": 1,
    "College basketball (NCAAB)": 5,
    "WNBA": 8,
    "UFC": 7,
    "MLS": 10,
    "Premier League": 11,
    "Ligue 1": 12,
    "Bundesliga": 13,
    "La Liga": 14,
    "Serie A": 15,
    "UEFA Champions League": 16,
    "ATP tennis": 38,
    "WTA tennis": 39,
}

st.set_page_config(page_title="Sports Arbitrage Scanner", page_icon="📊", layout="wide")
st.title("📊 Sports Arbitrage Scanner")
st.caption("TheRundown odds feed • Cross-book comparison • Paper trading only")

api_key = os.getenv("THERUNDOWN_API_KEY")
if not api_key:
    st.error("Missing THERUNDOWN_API_KEY. Add it in Streamlit → Manage app → Settings → Secrets.")
    st.stop()

http = requests.Session()
http.headers.update({"X-TheRundown-Key": api_key})


def api_get(path, params=None):
    response = http.get(f"{API_BASE}{path}", params=params or {}, timeout=25)
    if not response.ok:
        try:
            detail = response.json()
        except Exception:
            detail = response.text
        raise RuntimeError(f"TheRundown API {response.status_code}: {detail}")
    return response.json(), dict(response.headers)


def american_to_decimal(price):
    price = float(price)
    if price > 0:
        return 1 + price / 100
    if price < 0:
        return 1 + 100 / abs(price)
    return None


def line_key(market_id, line):
    value = line.get("value")
    if market_id == 1:
        return "Moneyline"
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if market_id == 2:
        number = abs(number)
    return f"{number:g}"


def event_label(event):
    teams = event.get("teams") or []
    names = [team.get("name", "") for team in teams if isinstance(team, dict)]
    if len(names) >= 2:
        return f"{names[0]} vs {names[1]}"
    return event.get("event_name") or str(event.get("event_id", "Unknown event"))


def collect_quotes(events):
    grouped = {}
    for event in events:
        event_id = str(event.get("event_id", ""))
        label = event_label(event)
        event_date = event.get("event_date", "")
        for market in event.get("markets") or []:
            raw_market_id = market.get("market_id")
            try:
                market_id = int(raw_market_id)
            except (TypeError, ValueError):
                continue
            if market_id not in MARKETS:
                continue
            # Only compare full-game markets; period-specific markets need
            # separate treatment to avoid mixing settlement periods.
            period_id = market.get("period_id", 0)
            if period_id not in (0, "0", None):
                continue
            for participant in market.get("participants") or []:
                participant_name = participant.get("name", "Unknown")
                for line in participant.get("lines") or []:
                    lk = line_key(market_id, line)
                    if lk is None:
                        continue
                    prices = line.get("prices") or {}
                    for book_id, quote in prices.items():
                        if str(book_id) not in FREE_BOOKS or not isinstance(quote, dict):
                            continue
                        if quote.get("closed_at"):
                            continue
                        raw_price = quote.get("price")
                        if raw_price is None or isinstance(raw_price, bool):
                            continue
                        try:
                            american = float(raw_price)
                        except (TypeError, ValueError):
                            continue
                        # The provider uses 0.0001 to mean an off-board line.
                        if american in (0, 0.0001):
                            continue
                        try:
                            decimal = american_to_decimal(american)
                        except (TypeError, ValueError, ZeroDivisionError):
                            continue
                        key = (event_id, market_id, str(period_id), lk)
                        grouped.setdefault(key, {
                            "event": label,
                            "event_date": event_date,
                            "market": MARKETS[market_id],
                            "line": lk,
                            "quotes": {},
                        })
                        old = grouped[key]["quotes"].get((participant_name, str(book_id)), {}).get("decimal", 0)
                        if decimal > old:
                            grouped[key]["quotes"][participant_name, str(book_id)] = {
                                "book": FREE_BOOKS[str(book_id)],
                                "book_id": str(book_id),
                                "american": american,
                                "decimal": decimal,
                            }
    return grouped


def find_arbitrage(grouped, min_roi):
    results = []
    for item in grouped.values():
        # Consolidate best price per participant, retaining book identity.
        participant_quotes = {}
        for (participant, book_id), quote in item["quotes"].items():
            participant_quotes.setdefault(participant, []).append(quote)
        if len(participant_quotes) < 2:
            continue
        participants = list(participant_quotes.items())
        # Each outcome must be covered by a different sportsbook.
        for combo in itertools.product(*(quotes for _, quotes in participants)):
            book_ids = [q["book_id"] for q in combo]
            if len(set(book_ids)) != len(book_ids):
                continue
            inverse_sum = sum(1 / q["decimal"] for q in combo)
            if inverse_sum <= 0:
                continue
            roi = (1 / inverse_sum - 1) * 100
            if roi < min_roi:
                continue
            legs = []
            for (participant, _), quote in zip(participants, combo):
                share = (1 / quote["decimal"]) / inverse_sum
                legs.append({
                    "outcome": participant,
                    "book": quote["book"],
                    "american": quote["american"],
                    "decimal": quote["decimal"],
                    "share": share,
                })
            results.append({
                "event": item["event"],
                "event_date": item["event_date"],
                "market": item["market"],
                "line": item["line"],
                "roi": roi,
                "inverse_sum": inverse_sum,
                "legs": legs,
            })
    results.sort(key=lambda row: row["roi"], reverse=True)
    return results


def fetch_sport(sport_id, event_date):
    params = {
        "affiliate_ids": "19,22,23",
        "market_ids": "1,2,3",
        "main_line": "true",
        "hide_closed": "true",
        "offset": "360",
    }
    body, headers = api_get(f"/sports/{sport_id}/events/{event_date}", params)
    return body.get("events") or [], headers


with st.sidebar:
    st.header("Scanner settings")
    chosen_sports = st.multiselect(
        "Sports",
        options=list(SPORTS.keys()),
        default=["NFL", "NBA", "MLB", "NHL"],
    )
    min_roi = st.number_input("Minimum theoretical ROI (%)", 0.0, 50.0, 0.5, 0.25)
    paper_stake = st.number_input("Hypothetical total stake ($)", 1.0, 100000.0, 20.0, 1.0)
    starting_bankroll = st.number_input("Starting paper bankroll ($)", 1.0, 1000000.0, 100.0, 5.0)
    scan_button = st.button("🔎 Scan odds now", type="primary", use_container_width=True)
    st.caption("Free plan: DraftKings, BetMGM and FanDuel; pre-match main lines delayed by five minutes. 1 request/second.")

if "paper_trades" not in st.session_state:
    st.session_state.paper_trades = []
if "opportunities" not in st.session_state:
    st.session_state.opportunities = []

if scan_button:
    if not chosen_sports:
        st.warning("Select at least one sport.")
    else:
        collected = {}
        failures = []
        quota_info = []
        progress = st.progress(0)
        status = st.empty()
        event_date = datetime.now(timezone.utc).date().isoformat()
        for index, sport_name in enumerate(chosen_sports):
            status.write(f"Scanning {sport_name}…")
            try:
                events, headers = fetch_sport(SPORTS[sport_name], event_date)
                collected.update(collect_quotes(events))
                quota_info.append({
                    "Sport": sport_name,
                    "Data points used": headers.get("X-Datapoints-Used", "?"),
                    "Data points remaining": headers.get("X-Datapoints-Remaining", "?"),
                    "Data delay (seconds)": headers.get("X-Data-Delay-Seconds", "?"),
                })
            except Exception as exc:
                failures.append(f"{sport_name}: {exc}")
            progress.progress((index + 1) / len(chosen_sports))
            if index < len(chosen_sports) - 1:
                time.sleep(1.1)
        progress.empty()
        status.empty()
        st.session_state.opportunities = find_arbitrage(collected, min_roi)
        st.session_state.scan_time = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        st.session_state.failures = failures
        st.session_state.quota_info = quota_info

if "scan_time" in st.session_state:
    st.caption(f"Last scan: {st.session_state.scan_time}")
    if st.session_state.get("failures"):
        with st.expander("Sports with scan errors"):
            for error in st.session_state.failures:
                st.warning(error)
    if st.session_state.get("quota_info"):
        with st.expander("TheRundown usage and feed status"):
            st.dataframe(pd.DataFrame(st.session_state.quota_info), use_container_width=True, hide_index=True)

opportunities = st.session_state.opportunities
if opportunities:
    st.success(f"Found {len(opportunities)} potential arbitrage opportunities.")
    summary = []
    for i, opp in enumerate(opportunities):
        summary.append({
            "#": i + 1,
            "Event": opp["event"],
            "Market": opp["market"],
            "Line": opp["line"],
            "Theoretical ROI": f'{opp["roi"]:.2f}%',
            "Sportsbooks": " / ".join(leg["book"] for leg in opp["legs"]),
            "Event date": opp["event_date"],
        })
    st.dataframe(pd.DataFrame(summary), use_container_width=True, hide_index=True)

    st.subheader("Stake calculator")
    idx = st.selectbox(
        "Select opportunity",
        range(len(opportunities)),
        format_func=lambda i: f'{i + 1}. {opportunities[i]["event"]} — {opportunities[i]["market"]} — {opportunities[i]["roi"]:.2f}%',
    )
    selected = opportunities[idx]
    stake_rows = []
    for leg in selected["legs"]:
        amount = paper_stake * leg["share"]
        stake_rows.append({
            "Outcome": leg["outcome"],
            "Sportsbook": leg["book"],
            "American odds": f'{leg["american"]:+g}',
            "Paper stake": round(amount, 2),
            "Estimated return": round(amount * leg["decimal"], 2),
        })
    st.dataframe(pd.DataFrame(stake_rows), use_container_width=True, hide_index=True)
    gross_return = paper_stake / selected["inverse_sum"]
    theoretical_profit = gross_return - paper_stake
    c1, c2 = st.columns(2)
    c1.metric("Theoretical gross return", f"${gross_return:.2f}")
    c2.metric("Theoretical profit", f"${theoretical_profit:.2f}", f'{selected["roi"]:.2f}%')

    if st.button("Log as paper trade"):
        st.session_state.paper_trades.append({
            "Logged UTC": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            "Event": selected["event"],
            "Market": selected["market"],
            "ROI at scan (%)": round(selected["roi"], 2),
            "Total stake ($)": float(paper_stake),
            "Theoretical profit ($)": round(theoretical_profit, 2),
            "Status": "Unsettled — simulation only",
        })
        st.success("Paper trade logged in this session.")
else:
    st.info("Select sports and tap Scan odds now. No qualifying arbitrage has been found yet, or no scan has been run.")

st.divider()
st.subheader("Paper bankroll")
trades = st.session_state.paper_trades
paper_profit = sum(t["Theoretical profit ($)"] for t in trades)
a, b, c = st.columns(3)
a.metric("Starting bankroll", f"${starting_bankroll:,.2f}")
b.metric("Logged theoretical profit", f"${paper_profit:,.2f}")
c.metric("Simulated bankroll", f"${starting_bankroll + paper_profit:,.2f}")

if trades:
    st.dataframe(pd.DataFrame(trades), use_container_width=True, hide_index=True)
    st.download_button(
        "Download paper-trade history (CSV)",
        pd.DataFrame(trades).to_csv(index=False).encode("utf-8"),
        "paper_trades.csv",
        "text/csv",
    )
    if st.button("Clear paper-trade history"):
        st.session_state.paper_trades = []
        st.rerun()

with st.expander("Coverage and limitations"):
    st.write(
        "This version uses TheRundown V2 API and its free-tier three-book scope: "
        "DraftKings, BetMGM and FanDuel. It requests pre-match full-game main "
        "moneyline, spread and total markets for the selected leagues. Free odds "
        "are delayed by five minutes and limited to one request per second. "
        "Player props, alternate lines, live odds and additional books are not "
        "included in the free tier. TheRundown's feed is not state-specific; "
        "verify actual Iowa availability and identical market rules separately. "
        "An apparent arbitrage is theoretical and can disappear or be affected "
        "by limits, voids, delays, and settlement differences. This app never "
        "places bets. Paper-trade records are stored only in the current session."
    )


