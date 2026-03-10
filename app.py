import streamlit as st
import pandas as pd
import requests
import io
import json
import time
import re
from urllib.parse import urlparse, parse_qs, unquote, urlencode, urlunparse, quote

st.set_page_config(page_title="Zillow Property Scraper", layout="wide")

st.markdown("""
<style>
    .result-card { background:#f8f9fa; border-left:4px solid #0d6efd; border-radius:4px;
                   padding:.75rem 1rem; margin-bottom:.75rem; }
    .result-card.error   { border-left-color:#dc3545; }
    .result-card.success { border-left-color:#198754; }
</style>
""", unsafe_allow_html=True)

# ── Market lookup ─────────────────────────────────────────────────────────────

REGION_TYPE_MAP = {
    "city":         6,
    "county":       2,
    "neighborhood": 4,
    "zipcode":      7,
    "state":        1,
}

ZILLOW_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept":          "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer":         "https://www.zillow.com/",
}

# Known public Zillow A/B keys (tried in order)
ZILLOW_AB_KEYS = [
    "d3fd5f76-3fad-11e9-bf0c-2e8bcf91ca74",
    "2d8add00-e1e6-4ed6-b42d-04ffd40f20b1",
]


@st.cache_data(ttl=3600, show_spinner=False)
def lookup_market(market: str) -> dict:
    """
    Resolve a market name to regionId + coordinates using two strategies:
      1. Zillow autocomplete (gives regionId + lat/lng)
      2. Nominatim / OpenStreetMap geocoding (gives lat/lng + bounding box)
    Returns a merged dict; always succeeds if the city exists.
    """
    result = {}

    # ── Strategy 1: Zillow autocomplete ──────────────────────────────────────
    for abKey in ZILLOW_AB_KEYS:
        try:
            r = requests.get(
                "https://www.zillowstatic.com/autocomplete/v3/suggestions",
                params={"q": market.strip(), "abKey": abKey},
                headers=ZILLOW_HEADERS,
                timeout=8,
            )
            if r.status_code != 200:
                continue
            for item in r.json().get("results", []):
                meta = item.get("metaData", {})
                if "regionId" not in meta:
                    continue
                result.update({
                    "region_id":   meta["regionId"],
                    "region_type": REGION_TYPE_MAP.get(meta.get("regionType", "city"), 6),
                    "lat":         float(meta.get("lat", 0) or 0),
                    "lng":         float(meta.get("lng", 0) or 0),
                    "display":     item.get("display", market),
                })
                break  # first valid result wins
            if "region_id" in result:
                break
        except Exception:
            continue

    # ── Strategy 2: Nominatim (OpenStreetMap) ────────────────────────────────
    # Always run this to get an accurate bounding box even if we have regionId
    try:
        r = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": market.strip(), "format": "json", "limit": 1},
            headers={"User-Agent": "ZillowGoalSeekTool/1.0 (research use)"},
            timeout=8,
        )
        if r.status_code == 200 and r.json():
            geo = r.json()[0]
            lat = float(geo["lat"])
            lng = float(geo["lon"])
            bb  = geo.get("boundingbox", [])   # [south, north, west, east]
            if not result.get("lat"):
                result.update({"lat": lat, "lng": lng,
                               "display": result.get("display", market)})
            if len(bb) == 4:
                # Nominatim bounding box is exact — prefer over our estimate
                result["map_bounds"] = {
                    "north": float(bb[1]),
                    "south": float(bb[0]),
                    "east":  float(bb[3]),
                    "west":  float(bb[2]),
                }
    except Exception:
        pass

    if not result:
        return {"error": f"Could not resolve '{market}' — check spelling (e.g. 'Tuscaloosa, AL')"}

    result.setdefault("display", market)
    return result


def map_bounds_from_latlong(lat: float, lng: float) -> dict:
    """Fallback bounding box from center coordinates (city-scale viewport)."""
    return {
        "north": round(lat + 0.35, 8),
        "south": round(lat - 0.35, 8),
        "east":  round(lng + 0.45, 8),
        "west":  round(lng - 0.45, 8),
    }


# ── Zillow URL builder ────────────────────────────────────────────────────────

def city_to_slug(city: str) -> str:
    city = city.strip().lower()
    city = re.sub(r"[,.]", "", city)
    city = re.sub(r"\s+", "-", city)
    return city


def build_zillow_url(city, mode, sf_min, sf_max, price_min, price_max,
                     year_built_max=None, market_info=None):
    """
    Construct a full Zillow search URL including regionId and mapBounds
    (sourced from lookup_market) so Scrapeak can reliably fetch results.
    """
    slug = city_to_slug(city)

    fs = {
        # Houses only
        "tow":  {"value": False},
        "mf":   {"value": False},
        "con":  {"value": False},
        "land": {"value": False},
        "apa":  {"value": False},
        "manu": {"value": False},
        "apco": {"value": False},
        # Listing type exclusions
        "fsba": {"value": False},
        "fsbo": {"value": False},
        "nc":   {"value": False},
        "cmsn": {"value": False},
        "auc":  {"value": False},
        "fore": {"value": False},
        # Size
        "sqft": {"min": int(sf_min), "max": int(sf_max)},
    }

    if year_built_max and year_built_max > 0:
        fs["built"] = {"max": int(year_built_max)}

    if mode == "For Rent":
        fs["fr"] = {"value": True}
        fs["mp"] = {"min": int(price_min), "max": int(price_max)}
        segment  = "rentals"
    else:
        fs["rs"]    = {"value": True}
        fs["price"] = {"min": int(price_min), "max": int(price_max)}
        segment     = "sold"

    state = {
        "isMapVisible":    True,
        "filterState":     fs,
        "isListVisible":   True,
        "curatedCollection": None,
        "usersSearchTerm": city.strip(),
        "pagination":      {},
    }

    # Inject region data when available
    if market_info:
        if "region_id" in market_info and market_info["region_id"]:
            state["regionSelection"] = [
                {
                    "regionId":   market_info["region_id"],
                    "regionType": market_info.get("region_type", 6),
                }
            ]
        # Prefer exact Nominatim bounding box; fall back to lat/lng estimate
        if "map_bounds" in market_info:
            state["mapBounds"] = market_info["map_bounds"]
            state["mapZoom"]   = 11
        elif market_info.get("lat") and market_info.get("lng"):
            state["mapBounds"] = map_bounds_from_latlong(
                market_info["lat"], market_info["lng"]
            )
            state["mapZoom"]   = 11

    encoded = quote(json.dumps(state, separators=(",", ":")))
    return f"https://www.zillow.com/{slug}/{segment}/?searchQueryState={encoded}"


# ── API helpers ───────────────────────────────────────────────────────────────

def get_listings(api_key, url):
    r = requests.get(
        "https://app.scrapeak.com/v1/scrapers/zillow/listing",
        params={"api_key": api_key, "url": url},
        timeout=60,
    )
    r.raise_for_status()
    return r.json()


def parse_results(data):
    for path in [
        ("data", "cat1", "searchResults", "mapResults"),
        ("data", "cat2", "searchResults", "mapResults"),
        ("data", "listResults"),
    ]:
        try:
            node = data
            for k in path:
                node = node[k]
            if node:
                return pd.json_normalize(node)
        except (KeyError, TypeError):
            pass
    return pd.DataFrame()


def extract_city_from_url(url):
    try:
        parts = [p for p in urlparse(url).path.split("/") if p]
        return parts[0].replace("-", " ").title() if parts else url[:40]
    except Exception:
        return url[:40]


def df_to_csv(df):
    buf = io.StringIO()
    df.to_csv(buf, index=False)
    return buf.getvalue().encode()


# ── PSF computation ───────────────────────────────────────────────────────────

PRICE_COLS = [
    "unformattedPrice",
    "hdpData.homeInfo.price",
    "hdpData.homeInfo.rentZestimate",
    "hdpData.homeInfo.zestimate",
    "price",
]
AREA_COLS = [
    "area",
    "hdpData.homeInfo.livingArea",
    "hdpData.homeInfo.sqft",
]


def find_col(df, candidates):
    return next((c for c in candidates if c in df.columns), None)


def compute_psf(df):
    pc = find_col(df, PRICE_COLS)
    ac = find_col(df, AREA_COLS)
    if pc is None or ac is None:
        return None, pc, ac
    prices = pd.to_numeric(df[pc], errors="coerce")
    areas  = pd.to_numeric(df[ac], errors="coerce")
    valid  = (prices > 0) & (areas > 100)
    if valid.sum() == 0:
        return None, pc, ac
    return (prices[valid] / areas[valid]).mean(), pc, ac


# ── Goal-seek ─────────────────────────────────────────────────────────────────

def run_goal_seek(api_key, city, mode, target_psf, target_sf, year_built_max,
                  market_info, result_min=10, result_max=50, max_iter=10):
    """
    Generator — each iteration yields a result dict.
    Adjusts SF and price ranges to hit result_min–result_max listings
    whose average $/SF is within 0–10% above target_psf.
    """
    sf_half  = float(min(target_sf * 0.5, 1000))
    p_center = float(target_psf * target_sf)
    p_half   = float(target_psf * sf_half)

    best = {"df": pd.DataFrame(), "url": "", "n": 0}

    for it in range(1, max_iter + 1):
        sf_min = max(100, int(target_sf - sf_half))
        sf_max =          int(target_sf + sf_half)
        p_min  = max(1,   int(p_center  - p_half))
        p_max  =          int(p_center  + p_half)

        url = build_zillow_url(
            city, mode, sf_min, sf_max, p_min, p_max, year_built_max, market_info
        )

        try:
            data = get_listings(api_key, url)
        except Exception as exc:
            yield {"it": it, "error": f"Network error: {exc}", "url": url}
            return

        if not data.get("is_success"):
            yield {"it": it, "error": data.get("message", "API error"), "url": url}
            return

        df      = parse_results(data)
        n       = len(df)
        avg_psf, pcol, acol = compute_psf(df) if n > 0 else (None, None, None)

        count_ok = result_min <= n <= result_max
        psf_ok   = avg_psf is not None and target_psf <= avg_psf <= target_psf * 1.10

        yield {
            "it":       it,
            "n":        n,
            "sf_min":   sf_min,
            "sf_max":   sf_max,
            "p_min":    p_min,
            "p_max":    p_max,
            "avg_psf":  avg_psf,
            "count_ok": count_ok,
            "psf_ok":   psf_ok,
            "pcol":     pcol,
            "acol":     acol,
            "df":       df,
            "url":      url,
            "converged": count_ok and psf_ok,
        }

        if count_ok and psf_ok:
            return

        # Track best (count in range, closest PSF)
        if n >= result_min and avg_psf is not None:
            prev_psf, _, _ = compute_psf(best["df"]) if not best["df"].empty else (None, None, None)
            if prev_psf is None or abs(avg_psf / target_psf - 1.05) < abs(prev_psf / target_psf - 1.05):
                best.update({"df": df.copy(), "url": url, "n": n})

        # Adjust ranges
        if n == 0:
            sf_half = min(sf_half * 2.5, target_sf * 4)
            p_half  = min(p_half  * 2.5, p_center  * 4)
        elif n < result_min:
            sf_half = min(sf_half * 1.5, target_sf * 4)
            p_half  = min(p_half  * 1.5, p_center  * 4)
        elif n > result_max:
            sf_half = max(sf_half * 0.7, 100)
            p_half  = max(p_half  * 0.7, 50)

        # Shift price center toward target PSF
        if n >= result_min and avg_psf and avg_psf > 0:
            p_center = p_center * (target_psf * 1.05) / avg_psf

        if it < max_iter:
            time.sleep(0.4)


# ── Sidebar ───────────────────────────────────────────────────────────────────
with st.sidebar:
    st.header("Settings")
    api_key = st.text_input(
        "Scrapeak API Key",
        value="260bb885-c8b7-4523-a6ad-040056114c4c",
        type="password",
    )
    st.caption("Key is stored for this session only.")


# ── Helpers ───────────────────────────────────────────────────────────────────
def run_market(api_key, market, mode, target_psf, target_sf, year_built, max_iter,
               log_container):
    """
    Resolve one market and run goal-seek.
    Writes iteration logs into log_container (an st.expander).
    Returns (show_df, show_url, converged, last_it, avg_psf_final, error_msg).
    """
    with st.spinner(f"Resolving {market}…"):
        minfo = lookup_market(market)

    if "error" in minfo:
        return pd.DataFrame(), "", False, 0, None, minfo["error"]

    final_df = best_df = pd.DataFrame()
    final_url = best_url = ""
    converged = False
    last_it   = 0

    for res in run_goal_seek(
        api_key, market, mode,
        target_psf, int(target_sf), int(year_built),
        market_info=minfo,
        result_min=10, result_max=50, max_iter=max_iter,
    ):
        last_it = res.get("it", last_it)
        unit    = "/mo" if mode == "For Rent" else ""

        if "error" in res:
            with log_container:
                st.error(f"It {res['it']}: {res['error']}")
            break

        n, avg_psf, ok = res["n"], res["avg_psf"], res["converged"]
        psf_str  = f"${avg_psf:.2f}/SF" if avg_psf else "n/a"
        cnt_flag = "✅" if res["count_ok"] else ("⬇ too few" if n < 10 else "⬆ too many")
        psf_flag = (
            "✅" if res["psf_ok"]
            else ("—" if avg_psf is None
                  else ("🔼 high" if avg_psf and avg_psf > target_psf * 1.10 else "🔽 low"))
        )
        log_msg = (
            f"**It {last_it}** | SF {res['sf_min']:,}–{res['sf_max']:,} | "
            f"Price ${res['p_min']:,}–${res['p_max']:,}{unit} | "
            f"**{n}** results {cnt_flag} | Avg **{psf_str}** {psf_flag}"
        )
        with log_container:
            (st.success if ok else st.info)(log_msg)

        df = res["df"]
        if not df.empty and n >= 10:
            prev_psf, _, _ = compute_psf(best_df) if not best_df.empty else (None, None, None)
            if avg_psf is not None and (
                prev_psf is None or abs(avg_psf/target_psf - 1.05) < abs(prev_psf/target_psf - 1.05)
            ):
                best_df, best_url = df.copy(), res["url"]

        if ok:
            converged  = True
            final_df   = df.copy()
            final_url  = res["url"]
            break

    show_df  = final_df  if converged else best_df
    show_url = final_url if converged else best_url
    avg_final, _, _ = compute_psf(show_df) if not show_df.empty else (None, None, None)
    return show_df, show_url, converged, last_it, avg_final, None


# ── App ───────────────────────────────────────────────────────────────────────
st.title("Zillow Property Scraper")

tab_builder, tab_manual = st.tabs(["URL Builder", "Manual URLs"])


# ════════════════════════════════════════════════════════════════════════════════
# TAB 1 — URL Builder
# ════════════════════════════════════════════════════════════════════════════════
with tab_builder:

    # ── Mode toggle ───────────────────────────────────────────────────────────
    mode_b = st.segmented_control(
        "Mode", options=["For Rent", "Sold"], default="For Rent", key="mode_b"
    )
    unit = "/mo" if mode_b == "For Rent" else ""

    st.markdown("---")

    # ── Markets & per-market parameters ───────────────────────────────────────
    _mkt_defaults = pd.DataFrame({
        "Market":          pd.Series(["", "", ""], dtype=str),
        "Target $/SF":     [1.00, 1.00, 1.00],
        "Target SF":       [1200, 1200, 1200],
        "Year Built Max":  [0, 0, 0],
        "Max Iterations":  [10, 10, 10],
    })

    markets_df = st.data_editor(
        _mkt_defaults,
        num_rows="dynamic",
        use_container_width=True,
        column_config={
            "Market": st.column_config.TextColumn("Market", width="large"),
            "Target $/SF": st.column_config.NumberColumn(
                "Target $/SF", min_value=0.01, format="%.2f"
            ),
            "Target SF": st.column_config.NumberColumn(
                "Target SF", min_value=100, format="%d"
            ),
            "Year Built Max": st.column_config.NumberColumn(
                "Year Built Max", min_value=0, max_value=2030, format="%d",
                help="0 = no filter"
            ),
            "Max Iterations": st.column_config.NumberColumn(
                "Max Iters", min_value=1, max_value=20, format="%d"
            ),
        },
        key="markets_df",
    )

    run_b = st.button("Run Goal Seek", type="primary", key="run_b")

    if run_b:
        _rows = markets_df.dropna(subset=["Market"])
        _rows = _rows[_rows["Market"].astype(str).str.strip() != ""]
        if _rows.empty:
            st.error("Enter at least one market.")
        elif not api_key:
            st.error("Add your Scrapeak API key in the sidebar.")
        else:
            st.markdown("---")
            overall_bar = st.progress(0, text=f"0 / {len(_rows)} markets")
            all_dfs: list[pd.DataFrame] = []

            for mkt_idx, (_idx, row) in enumerate(_rows.iterrows()):
                market     = str(row["Market"]).strip()
                target_psf = float(row["Target $/SF"])
                target_sf  = int(row["Target SF"])
                year_built = int(row["Year Built Max"])
                max_iter   = int(row["Max Iterations"])

                st.markdown(f"### {market}")
                log_exp = st.expander("Goal-seek log", expanded=False)

                show_df, show_url, converged, last_it, avg_final, err = run_market(
                    api_key, market, mode_b,
                    target_psf, int(target_sf), int(year_built), int(max_iter),
                    log_container=log_exp,
                )

                if err:
                    st.error(f"Failed: {err}")
                elif show_df.empty:
                    st.warning(
                        "No results found. Try adjusting $/SF, SF, or max iterations."
                    )
                else:
                    # Tag metadata
                    out = show_df.copy()
                    for col, val in reversed([
                        ("market",         market),
                        ("mode",           mode_b),
                        ("target_psf",     target_psf),
                        ("target_sf",      int(target_sf)),
                        ("year_built_max", int(year_built) if year_built > 0 else ""),
                    ]):
                        out.insert(0, col, val)
                    all_dfs.append(out)

                    status = (
                        f"**{len(show_df)} properties** | "
                        f"avg **${avg_final:.2f}/SF**{unit}" if avg_final
                        else f"**{len(show_df)} properties**"
                    )
                    badge = "✅ Converged" if converged else f"⚠ Best effort ({last_it} iters)"
                    (st.success if converged else st.warning)(f"{badge} — {status}")

                    col_prev, col_dl, col_link = st.columns([3, 1, 1])
                    with col_prev:
                        with st.expander("Preview data"):
                            st.dataframe(out.head(10), use_container_width=True)
                    with col_dl:
                        st.download_button(
                            "Download CSV",
                            data=df_to_csv(out),
                            file_name=f"{city_to_slug(market)}_{mode_b.lower().replace(' ','_')}.csv",
                            mime="text/csv",
                            key=f"dl_b_{mkt_idx}",
                        )
                    with col_link:
                        if show_url:
                            st.link_button("View on Zillow ↗", show_url)

                overall_bar.progress(
                    (mkt_idx + 1) / len(_rows),
                    text=f"{mkt_idx + 1} / {len(_rows)} markets",
                )

            # ── Combined download ─────────────────────────────────────────────
            if len(all_dfs) > 1:
                combined = pd.concat(all_dfs, ignore_index=True)
                st.markdown("---")
                st.success(
                    f"All done — **{len(combined)} total properties** "
                    f"across **{len(all_dfs)} markets**"
                )
                st.download_button(
                    "Download All Markets (Combined CSV)",
                    data=df_to_csv(combined),
                    file_name=f"zillow_{mode_b.lower().replace(' ','_')}_all_markets.csv",
                    mime="text/csv",
                    key="dl_b_all",
                )


# ════════════════════════════════════════════════════════════════════════════════
# TAB 2 — Manual URL input
# ════════════════════════════════════════════════════════════════════════════════
with tab_manual:

    mode_m = st.segmented_control(
        "Mode", options=["For Rent", "Sold"], default="For Rent", key="mode_m"
    )
    st.markdown("---")

    c1, c2, c3 = st.columns(3)
    with c1:
        tgt_price_m = st.number_input(
            "Target Price ($)", min_value=0, value=150_000, step=5_000,
            format="%d", key="tgt_price_m"
        )
    with c2:
        sqft_min_m = st.number_input(
            "Sqft Min", min_value=0, value=1_000, step=50, format="%d", key="sqft_min_m"
        )
        sqft_max_m = st.number_input(
            "Sqft Max", min_value=0, value=2_000, step=50, format="%d", key="sqft_max_m"
        )
    with c3:
        year_m = st.number_input(
            "Year Built Max", min_value=1800, max_value=2030,
            value=2000, step=1, format="%d", key="year_m"
        )

    st.markdown("---")
    urls_raw = st.text_area(
        "Zillow URLs — one per line", height=160,
        placeholder="https://www.zillow.com/jackson-ms/rentals/?searchQueryState=...",
        key="manual_urls",
    )
    run_m = st.button("Fetch Listings", type="primary", key="run_m")

    if run_m:
        urls = [u.strip() for u in urls_raw.strip().splitlines() if u.strip()]
        if not api_key:
            st.error("Add your Scrapeak API key in the sidebar.")
        elif not urls:
            st.error("Paste at least one URL.")
        else:
            all_dfs  = []
            bar_m    = st.progress(0, text=f"0 / {len(urls)} URLs")

            for i, url in enumerate(urls):
                label = extract_city_from_url(url)
                with st.spinner(f"Fetching {label}…"):
                    try:
                        data = get_listings(api_key, url)
                        if not data.get("is_success"):
                            st.error(f"{label}: {data.get('message', 'API error')}")
                        else:
                            df = parse_results(data)
                            if df.empty:
                                st.warning(f"{label}: no results.")
                            else:
                                df = df.copy()
                                for col, val in reversed([
                                    ("source_city",    label),
                                    ("source_mode",    mode_m),
                                    ("target_price",   tgt_price_m),
                                    ("sqft_min",       sqft_min_m),
                                    ("sqft_max",       sqft_max_m),
                                    ("year_built_max", year_m),
                                ]):
                                    df.insert(0, col, val)
                                all_dfs.append(df)
                                st.success(f"**{label}** — {len(df)} properties")
                                col_p, col_d = st.columns([3, 1])
                                with col_p:
                                    with st.expander("Preview"):
                                        st.dataframe(df.head(10), use_container_width=True)
                                with col_d:
                                    st.download_button(
                                        "Download CSV",
                                        data=df_to_csv(df),
                                        file_name=f"{label.replace(' ','_').lower()}.csv",
                                        mime="text/csv",
                                        key=f"dl_m_{i}",
                                    )
                    except Exception as exc:
                        st.error(f"{label}: {exc}")

                bar_m.progress((i + 1) / len(urls), text=f"{i+1} / {len(urls)} URLs")

            if len(all_dfs) > 1:
                combined = pd.concat(all_dfs, ignore_index=True)
                st.markdown("---")
                st.success(f"**{len(combined)} total properties** across **{len(all_dfs)} URLs**")
                st.download_button(
                    "Download All (Combined CSV)",
                    data=df_to_csv(combined),
                    file_name="zillow_manual_combined.csv",
                    mime="text/csv",
                    key="dl_m_all",
                )
