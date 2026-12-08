import os
import itertools
from datetime import datetime, timezone

import pandas as pd
import requests
import streamlit as st

API_BASE = "https://api.the-odds-api.com/v4"
MARKETS = ["h2h", "spreads", "totals"]
DEFAULT_BANKROLL = 100.0

st.set_page_config(
    page_title="Sports Arbitrage Scanner",
    page_icon="📊",
    layout="wide",
)

st.title("📊 Sports Arbitrage Scanner")
st.caption("Live odds comparison • Arbitrage calculator • Paper trading only")

api_key = os.getenv("ODDS_API_KEY")
if not api_key:
    st.error(
        "Missing API key. Add ODDS_API_KEY in your Streamlit app's Secrets, "
        "then reboot the app."
    )
    st.stop()

session = requests.Session()
session.headers.update({"x-api-key": api_key})


def api_get(path, params=None):
    response = session.get(f"{API_BASE}{path}", params=params or {}, timeout=25)
    if not response.ok:
        try:
            detail = response.json().get("message", response.text)
        except Exception:
            detail = response.text
        raise RuntimeError(f"Odds API error {response.status_code}: {detail}")
    return response.json(), dict(response.headers)


def american_to_decimal(price):
    price = float(price)
    if price > 0:
        return 1 + price / 100
    if price < 0:
        return 1 + 100 / abs(price)
    return None


def decimal_to_american(decimal):
    if decimal <= 1:
        return "—"
    if decimal >= 2:
        return f"+{round((decimal - 1) * 100)}"
    return str(round(-100 / (decimal - 1)))


def market_description(market_key, point):
    if market_key == "h2h":
        return "Moneyline"
    if market_key == "spreads":
        return f"Spread {point:+g}" if point is not None else "Spread"
    if market_key == "totals":
        return f"Total {point:g}" if point is not None else "Total"
    return market_key


def normalized_line(market_key, outcome):
    point = outcome.get("point")
    if market_key == "h2h":
        return "Moneyline"
    if point is None:
        return None
    # A spread's two sides have opposite signed points. Normalize to the
    # absolute line so both sides of the same spread are compared together.
    if market_key == "spreads":
        return f"{abs(float(point)):g}"
    return f"{float(point):g}"


def collect_quotes(events):
    grouped = {}
    for event in events:
        event_name = f"{event.get('away_team', 'Away')} @ {event.get('home_team', 'Home')}"
        commence = event.get("commence_time", "")
        for book in event.get("bookmakers", []):
            book_name = book.get("title", book.get("key", "Unknown"))
            for market in book.get("markets", []):
                market_key = market.get("key")
                if market_key not in MARKETS:
                    continue
                for outcome in market.get("outcomes", []):
                    price = outcome.get("price")
                    if price is None:
                        continue
                    name = outcome.get("name", "")
                    point = outcome.get("point")
                    line_key = normalized_line(market_key, outcome)
                    if line_key is None:
                        continue
                    # Include event ID, market, and line in the comparison key.
                    key = (event.get("id"), market_key, line_key)
                    grouped.setdefault(key, {
                        "event": event_name,
                        "commence": commence,
                        "market": market_key,
                        "line": line_key,
                        "quotes": {},
                    })
                    outcome_key = name
                    decimal = american_to_decimal(price)
                    old = grouped[key]["quotes"].get(outcome_key, {}).get("decimal", 0)
                    if decimal > old:
                        grouped[key]["quotes"][outcome_key] = {
                            "book": book_name,
                            "american": price,
                            "decimal": decimal,
                            "point": point,
                        }
    return grouped


def find_arbitrage(grouped, minimum_roi):
    opportunities = []
    for item in grouped.values():
        quotes = item["quotes"]
        # Require at least two distinct outcomes and a best quote for each.
        if len(quotes) < 2:
            continue
        outcomes = list(quotes.items())
        # Avoid using the same sportsbook for multiple legs.
        for combo in itertools.product(*[[q] for _, q in outcomes]):
            books = [q["book"] for q in combo]
            if len(set(books)) != len(books):
                continue
            inverse_sum = sum(1 / q["decimal"] for q in combo)
            if inverse_sum <= 0:
                continue
            roi = (1 / inverse_sum - 1) * 100
            if roi >= minimum_roi:
                legs = []
                for (outcome_name, _), quote in zip(outcomes, combo):
                    share = (1 / quote["decimal"]) / inverse_sum
                    legs.append({
                        "outcome": outcome_name,
                        "book": quote["book"],
                        "american": quote["american"],
                        "decimal": quote["decimal"],
                        "stake_share": share,
                    })
                opportunities.append({
                    "event": item["event"],
                    "commence": item["commence"],
                    "market": market_description(item["market"], None if item["market"] == "h2h" else float(item["line"])),
                    "roi": roi,
                    "inverse_sum": inverse_sum,
                    "legs": legs,
                })
    opportunities.sort(key=lambda x: x["roi"], reverse=True)
    return opportunities


@st.cache_data(ttl=300, show_spinner=False)
def load_sports():
    data, headers = api_get("/sports", {"all": "true"})
    active = [s for s in data if s.get("active")]
    return active


@st.cache_data(ttl=45, show_spinner=False)
def load_odds(sport_key, markets_string):
    data, headers = api_get(
        f"/sports/{sport_key}/odds",
        {
            "regions": "us",
            "markets": markets_string,
            "oddsFormat": "american",
            "dateFormat": "iso",
        },
    )
    return data, {
        "remaining": headers.get("x-requests-remaining", "?"),
        "used": headers.get("x-requests-used", "?"),
        "last": headers.get("x-requests-last", "?"),
    }


try:
    sports = load_sports()
except Exception as exc:
    st.error(str(exc))
    st.stop()

sport_options = {s["title"]: s["key"] for s in sports}
default_names = [
    name for name in sport_options
    if any(term in name.lower() for term in ["nfl", "nba", "nhl", "mlb"])
]
if not default_names:
    default_names = list(sport_options)[:4]

with st.sidebar:
    st.header("Scanner settings")
    all_sports = st.checkbox("Select all active sports", value=False)
    selected_names = st.multiselect(
        "Sports",
        options=list(sport_options.keys()),
        default=list(sport_options.keys()) if all_sports else default_names,
    )
    selected_markets = st.multiselect(
        "Markets",
        options=MARKETS,
        default=MARKETS,
        format_func=lambda x: {
            "h2h": "Moneyline",
            "spreads": "Point spread",
            "totals": "Game total",
        }[x],
    )
    min_roi = st.number_input(
        "Minimum arbitrage ROI (%)",
        min_value=0.0,
        max_value=50.0,
        value=0.5,
        step=0.25,
    )
    stake_total = st.number_input(
        "Hypothetical total stake ($)",
        min_value=1.0,
        max_value=100000.0,
        value=20.0,
        step=1.0,
    )
    bankroll_start = st.number_input(
        "Paper bankroll ($)",
        min_value=1.0,
        max_value=1000000.0,
        value=DEFAULT_BANKROLL,
        step=5.0,
    )
    scan = st.button("🔎 Scan odds now", type="primary", use_container_width=True)
    st.caption("Odds are refreshed when you press Scan. API usage depends on sports and markets.")

if "paper_trades" not in st.session_state:
    st.session_state.paper_trades = []
if "last_opportunities" not in st.session_state:
    st.session_state.last_opportunities = []

if scan:
    if not selected_names:
        st.warning("Select at least one sport.")
    elif not selected_markets:
        st.warning("Select at least one market.")
    else:
        all_grouped = {}
        quota_rows = []
        market_string = ",".join(selected_markets)
        progress = st.progress(0)
        status = st.empty()
        failures = []
        for index, sport_name in enumerate(selected_names):
            sport_key = sport_options[sport_name]
            status.write(f"Scanning {sport_name}…")
            try:
                events, quota = load_odds(sport_key, market_string)
                all_grouped.update(collect_quotes(events))
                quota_rows.append({
                    "Sport": sport_name,
                    "API requests remaining": quota["remaining"],
                    "API requests used": quota["used"],
                    "Cost of last request": quota["last"],
                })
            except Exception as exc:
                failures.append(f"{sport_name}: {exc}")
            progress.progress((index + 1) / len(selected_names))
        status.empty()
        progress.empty()
        opportunities = find_arbitrage(all_grouped, min_roi)
        st.session_state.last_opportunities = opportunities
        st.session_state.last_scan_time = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        st.session_state.quota_rows = quota_rows
        st.session_state.scan_failures = failures

if "last_scan_time" in st.session_state:
    st.caption(f"Last scan: {st.session_state.last_scan_time}")
    if st.session_state.get("scan_failures"):
        with st.expander("Some sports could not be scanned"):
            for failure in st.session_state.scan_failures:
                st.warning(failure)
    if st.session_state.get("quota_rows"):
        with st.expander("API usage"):
            st.dataframe(pd.DataFrame(st.session_state.quota_rows), use_container_width=True, hide_index=True)

opportunities = st.session_state.last_opportunities
if opportunities:
    st.success(f"Found {len(opportunities)} potential arbitrage opportunities.")
    rows = []
    for index, opp in enumerate(opportunities):
        rows.append({
            "ID": index + 1,
            "Event": opp["event"],
            "Market": opp["market"],
            "ROI": f'{opp["roi"]:.2f}%',
            "Start (UTC)": opp["commence"],
            "Sportsbooks": " / ".join(leg["book"] for leg in opp["legs"]),
        })
    st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

    st.subheader("Opportunity details and stake calculator")
    selected_index = st.selectbox(
        "Choose an opportunity",
        options=list(range(len(opportunities))),
        format_func=lambda i: f'{i + 1}. {opportunities[i]["event"]} — {opportunities[i]["market"]} ({opportunities[i]["roi"]:.2f}%)',
    )
    chosen = opportunities[selected_index]
    detail_rows = []
    for leg in chosen["legs"]:
        stake = stake_total * leg["stake_share"]
        detail_rows.append({
            "Outcome": leg["outcome"],
            "Sportsbook": leg["book"],
            "American odds": leg["american"],
            "Suggested paper stake": round(stake, 2),
            "Estimated return": round(stake * leg["decimal"], 2),
        })
    st.dataframe(pd.DataFrame(detail_rows), use_container_width=True, hide_index=True)
    expected_return = stake_total / chosen["inverse_sum"]
    st.metric("Estimated guaranteed gross return (before fees/voids)", f"${expected_return:.2f}")
    st.metric("Theoretical profit", f"${expected_return - stake_total:.2f}", f'{chosen["roi"]:.2f}% ROI')

    st.subheader("Paper-trade log")
    st.caption("Logging is simulated only. Entries are stored in this browser session and may reset when the app restarts.")
    if st.button("Log this opportunity as a paper trade"):
        st.session_state.paper_trades.append({
            "Logged at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "Event": chosen["event"],
            "Market": chosen["market"],
            "ROI at scan": round(chosen["roi"], 2),
            "Total simulated stake": float(stake_total),
            "Theoretical profit": round(expected_return - stake_total, 2),
            "Status": "Unsettled (simulation)",
        })
        st.toast("Paper trade logged.")
else:
    st.info("Choose sports and markets in the sidebar, then tap Scan odds now. No scan has been run yet, or no opportunities met your ROI threshold.")

st.divider()
st.subheader("Paper bankroll")
trades = st.session_state.paper_trades
simulated_profit = sum(t["Theoretical profit"] for t in trades)
col1, col2, col3 = st.columns(3)
col1.metric("Starting bankroll", f"${bankroll_start:,.2f}")
col2.metric("Logged theoretical profit", f"${simulated_profit:,.2f}")
col3.metric("Simulated bankroll", f"${bankroll_start + simulated_profit:,.2f}")

if trades:
    st.dataframe(pd.DataFrame(trades), use_container_width=True, hide_index=True)
    csv = pd.DataFrame(trades).to_csv(index=False).encode("utf-8")
    st.download_button("Download paper-trade history (CSV)", csv, "paper_trades.csv", "text/csv")
    if st.button("Clear paper-trade history"):
        st.session_state.paper_trades = []
        st.rerun()

with st.expander("Important limitations and checks"):
    st.write(
        "This starter version scans the standard moneyline, spread, and game-total "
        "markets. It does not yet scan player props, alternate lines, or futures. "
        "The Odds API's US feed is not state-specific, so a listed sportsbook is "
        "not proof that it is available to you in Iowa. Verify every market's line, "
        "rules, timing, and sportsbook availability. Displayed arbitrage is "
        "theoretical and can disappear before execution. This app never places bets."
    )
