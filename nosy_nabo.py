"""
nosy-nabo: Look up Danish property records from tinglysning.dk.

Find out who owns a property, what it's worth, what mortgages are on it,
and what type of loans they have -- all from a freeform address string.

Estimates variable-rate loan types (F-kort, F1, F3, F5) by matching
against Nationalbanken rate statistics. Definitively identifies loan types
when an ISIN is provided (via ESMA FIRDS).
"""

import base64
import hashlib
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta

import requests
from cachetools import TTLCache

import dafo

BASE_URL = "https://www.tinglysning.dk/tinglysning/unsecrest"
DST_API_URL = "https://api.statbank.dk/v1/data"
log = logging.getLogger(__name__)
FIRDS_URL = "https://registers.esma.europa.eu/solr/esma_registers_firds/select"

# Maps DST RENTFIX codes to human-readable loan type names
RENTFIX_LOAN_TYPES = {
    "1M3M": "F-kort",
    "1A": "F1",
    "3A": "F3",
    "5A": "F5",
    "S10A": "Fastforrentet",
}
RENTFIX_CODES = list(RENTFIX_LOAN_TYPES.keys())

# Rate delta below which we consider two loan types ambiguous.
_CLOSE_MATCH_THRESHOLD = 0.4
# Rate delta above which we consider the estimation uncertain.
_UNCERTAIN_THRESHOLD = 1.0

# Cache DST rate lookups (monthly data, refreshed rarely) and tingbog results
# to avoid repeating slow upstream calls during loan-type annotation and
# back-to-back property lookups.
_dst_cache: TTLCache = TTLCache(maxsize=256, ttl=86400)     # 24h
_tingbog_cache: TTLCache = TTLCache(maxsize=1024, ttl=600)  # 10min
_andelsbolig_cache: TTLCache = TTLCache(maxsize=1024, ttl=600)  # 10min

# Ticker patterns that identify loan types in ESMA FIRDS data.
# Realkredit Danmark: 1RD...1IT=F1, 1RD...2IT=F3, 1RD...RF=F5
# Nykredit/Totalkredit: 1NYK...IT=F1, F3NYK...=F3, F6NYK...=F5
# Nordea Kredit: ...IT1Y=F1, ...IT2Y=F3, ...RF=F5
_FIRDS_LOAN_TYPE_PATTERNS = [
    # Specific suffixes first (most reliable)
    # 2IT and IT2Y must come before the generic IT pattern
    (re.compile(r"2IT"), "F3"),
    (re.compile(r"IT2Y"), "F3"),
    (re.compile(r"1IT|IT$|DKKIT"), "F1"),
    (re.compile(r"IT1Y"), "F1"),
    # RF must come before F3/F5/F6 prefix patterns to avoid false matches
    # on digits in maturity years (e.g. "F36" in 1RD10F36APRF)
    (re.compile(r"RF"), "F5"),
    # Explicit loan type prefixes (Nykredit/Totalkredit: F3NYK, F6NYK, F5NYK)
    (re.compile(r"F3NYK"), "F3"),
    (re.compile(r"F[56]NYK"), "F5"),
    # Fixed-rate patterns
    (re.compile(r"EA\d|OA\d"), "Fastforrentet"),
]


def _solve_altcha(challenge_data: dict) -> str:
    """Solve the ALTCHA proof-of-work challenge and return a base64 token."""
    algorithm = challenge_data["algorithm"]
    challenge = challenge_data["challenge"]
    salt = challenge_data["salt"]
    signature = challenge_data["signature"]
    max_number = challenge_data["maxnumber"]

    if algorithm != "SHA-256":
        raise ValueError(f"Unsupported algorithm: {algorithm}")

    start = time.time()
    for number in range(max_number + 1):
        computed = hashlib.sha256((salt + str(number)).encode()).hexdigest()
        if computed == challenge:
            took = int((time.time() - start) * 1000)
            solution = {
                "algorithm": algorithm,
                "challenge": challenge,
                "number": number,
                "salt": salt,
                "signature": signature,
                "took": took,
            }
            token_json = json.dumps(solution, separators=(",", ":"))
            return base64.b64encode(token_json.encode()).decode()

    raise RuntimeError("Failed to solve ALTCHA challenge")


def _fetch_dst_rates(months: list[str]) -> dict:
    """Effective rates and bidrag for the given months.

    Served from the local DST store (full DNRNURI history, see
    _refresh_dst_store) when it is loaded; months DST has not published are
    simply absent. Falls back to a live DST query while the store is not yet
    available (first boot, before the background backfill finishes).

    Returns {month: {rentfix_code: {"effective": float, "bidrag": float, "coupon": float}}}
    """
    store = _dst_store
    if store is not None:
        return {m: store[m] for m in months if m in store}
    key = tuple(months)
    hit = _dst_cache.get(key)
    if hit is not None:
        return hit
    result = _query_dst(months)
    _dst_cache[key] = result
    return result


# ── Local DST store ───────────────────────────────────────────────────────────
# DST answers historical months slowly (~10 s per query regardless of size), so
# we keep the full DNRNURI history on disk and in memory. Nationalbanken
# revises the last 2 months on every monthly release and may revise all history
# in May/September, so instead of tracking revision windows we re-download the
# whole table whenever DST's `updated` timestamp for it changes.
DST_TABLEINFO_URL = "https://api.statbank.dk/v1/tableinfo"
DST_STORE_PATH = os.environ.get(
    "NOSYNABO_DST_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "dst_rates.json"),
)
_DST_CHECK_INTERVAL_S = 86400
_dst_store: dict | None = None
_dst_store_updated: str | None = None
_dst_refresher_started = False
_dst_lock = threading.Lock()


def _dst_tableinfo() -> tuple[str, list[str]]:
    """Return (updated timestamp, all published month codes) for DNRNURI."""
    resp = requests.post(DST_TABLEINFO_URL, json={
        "table": "DNRNURI", "format": "JSON", "lang": "da",
    }, timeout=15)
    resp.raise_for_status()
    info = resp.json()
    tid = next(v for v in info["variables"] if v["id"] == "Tid")
    return info["updated"], [v["id"] for v in tid["values"]]


def _load_dst_file() -> bool:
    """Load the store from disk. Missing or unreadable file -> False."""
    global _dst_store, _dst_store_updated
    try:
        with open(DST_STORE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        months, updated = data["months"], data["updated"]
        if not isinstance(months, dict) or not months:
            raise ValueError("empty store")
    except FileNotFoundError:
        return False
    except (OSError, ValueError, KeyError, TypeError) as e:
        log.warning("DST store %s unreadable (%s) - will re-download", DST_STORE_PATH, e)
        return False
    _dst_store, _dst_store_updated = months, updated
    return True


def _refresh_dst_store() -> None:
    """Download the full table if the file is missing or DST has published since."""
    global _dst_store, _dst_store_updated
    with _dst_lock:
        if _dst_store is None:
            _load_dst_file()
        updated, months = _dst_tableinfo()
        if _dst_store is not None and updated == _dst_store_updated:
            return
        t0 = time.perf_counter()
        store = _query_dst(months)
        os.makedirs(os.path.dirname(DST_STORE_PATH), exist_ok=True)
        tmp = DST_STORE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"updated": updated, "months": store}, f, separators=(",", ":"))
        os.replace(tmp, DST_STORE_PATH)
        _dst_store, _dst_store_updated = store, updated  # atomic reference swap
        log.info("DST store refreshed: %d months, updated=%s, %.1fs",
                 len(store), updated, time.perf_counter() - t0)


def start_dst_refresher() -> None:
    """Load the store from disk now; refresh in a daemon thread, then daily."""
    global _dst_refresher_started
    if _dst_refresher_started:
        return
    _dst_refresher_started = True
    _load_dst_file()

    def loop():
        while True:
            try:
                _refresh_dst_store()
            except Exception as e:  # keep serving old data; retry next cycle
                log.warning("DST store refresh failed: %s", e)
            time.sleep(_DST_CHECK_INTERVAL_S)

    threading.Thread(target=loop, name="dst-refresher", daemon=True).start()


def _query_dst(months: list[str]) -> dict:
    """Live DNRNURI query for the given months (no caching)."""
    resp = requests.post(DST_API_URL, json={
        "table": "DNRNURI",
        "format": "JSONSTAT",
        "lang": "da",
        "variables": [
            {"code": "DATA", "values": ["AL51EFFR", "AL51BIDS"]},
            {"code": "INDSEK", "values": ["1430"]},
            {"code": "VALUTA", "values": ["DKK"]},
            {"code": "LØBETID1", "values": ["ALLE"]},
            {"code": "RENTFIX", "values": RENTFIX_CODES},
            {"code": "LAANSTR", "values": ["ALLE"]},
            {"code": "Tid", "values": months},
        ],
    }, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    values = data["dataset"]["value"]

    n_rent = len(RENTFIX_CODES)
    n_tid = len(months)

    result = {}
    for t_idx, month in enumerate(months):
        result[month] = {}
        for r_idx, rcode in enumerate(RENTFIX_CODES):
            eff_idx = r_idx * n_tid + t_idx
            bid_idx = n_rent * n_tid + r_idx * n_tid + t_idx
            eff = values[eff_idx]
            bid = values[bid_idx]
            if eff is not None and bid is not None:
                result[month][rcode] = {
                    "effective": eff,
                    "bidrag": bid,
                    "coupon": round(eff - bid, 4),
                }
    return result


def _recent_months(n: int = 6) -> list[str]:
    """Return the last n months as DST time codes (e.g. '2025M03').

    Starts from 2 months ago to avoid requesting unpublished data.
    """
    # Start 2 months back so we never request unpublished data
    now = datetime.now()
    year, month = now.year, now.month - 2
    if month <= 0:
        year -= 1
        month += 12
    months = []
    for _ in range(n):
        months.append(f"{year}M{month:02d}")
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    return list(reversed(months))


def _months_for_alias(alias: str, n: int = 6) -> list[str]:
    """Return n months centred on the registration date in an alias (DD.MM.YYYY-...).

    Falls back to _recent_months() if the date cannot be parsed.
    """
    try:
        date = datetime.strptime(alias.split("-")[0], "%d.%m.%Y")
    except (ValueError, IndexError):
        return _recent_months(n)
    year, month = date.year, date.month - n // 2
    while month <= 0:
        month += 12
        year -= 1
    months = []
    for _ in range(n):
        months.append(f"{year}M{month:02d}")
        month += 1
        if month > 12:
            month = 1
            year += 1
    return months


def estimate_loan_type(rate: float, rates_by_month: dict) -> list[tuple[str, float]]:
    """Find the loan types whose coupon rates best match the given rate.

    Returns a list of (loan_type_name, best_distance) sorted by distance,
    with one entry per loan type (keeping only the best month match per type).
    """
    best_per_type: dict[str, float] = {}

    for month, rates in rates_by_month.items():
        for rcode, rate_data in rates.items():
            distance = abs(rate_data["coupon"] - rate)
            name = RENTFIX_LOAN_TYPES[rcode]
            if name not in best_per_type or distance < best_per_type[name]:
                best_per_type[name] = distance

    return sorted(
        [(name, round(dist, 4)) for name, dist in best_per_type.items()],
        key=lambda x: x[1],
    )


def lookup_isin(isin: str) -> dict | None:
    """Look up a bond ISIN in ESMA FIRDS and return its details.

    Returns a dict with keys: isin, ticker, short_name, loan_type, maturity,
    coupon, trading_start, trading_end. Returns None if not found.
    """
    resp = requests.get(FIRDS_URL, params={
        "q": f"isin:{isin}",
        "wt": "json",
        "rows": 1,
    }, timeout=10)
    resp.raise_for_status()
    data = resp.json()

    if data["response"]["numFound"] == 0:
        return None

    doc = data["response"]["docs"][0]
    ticker = doc.get("gnr_full_name", "")
    short_name = doc.get("gnr_short_name", "")

    # Determine loan type from ticker
    loan_type = _classify_ticker(ticker)

    return {
        "isin": doc.get("isin"),
        "ticker": ticker,
        "short_name": short_name,
        "loan_type": loan_type,
        "maturity": doc.get("bnd_maturity_date", "")[:10],
        "coupon": doc.get("bnd_fixed_rate"),
        "trading_start": doc.get("mrkt_trdng_start_date", "")[:10],
        "trading_end": doc.get("mrkt_trdng_trmination_date", "")[:10],
    }


def _classify_ticker(ticker: str) -> str | None:
    """Extract loan type from a FIRDS bond ticker.

    Known patterns:
      Realkredit Danmark: 1RD...1IT → F1, 1RD...2IT → F3, 1RD...RF → F5
      Nykredit/Totalkredit: 1NYK...IT → F1, F3NYK... → F3, F6NYK... → F5
      Nordea Kredit: ...IT1Y → F1, ...IT2Y → F3, ...RF → F5
    """
    for pattern, loan_type in _FIRDS_LOAN_TYPE_PATTERNS:
        if pattern.search(ticker):
            return loan_type
    return None


def get_loan_type_info(rate: float, isin: str | None = None, alias: str | None = None, num_months: int = 6) -> dict:
    """Return structured loan type info for a variable-rate mortgage.

    Uses ISIN lookup via ESMA FIRDS when available (definitive), otherwise
    estimates by matching rate against DST Nationalbanken statistics.

    Return dict keys:
      source: "isin" | "estimated" | "unknown"
      loan_type: str | None
      (isin source) ticker, short_name, maturity, coupon
      (estimated source) uncertain: bool, close_to: list[str],
                         candidates: list[{name, delta}]
    """
    if isin:
        try:
            info = lookup_isin(isin)
        except requests.RequestException:
            info = None
        if info and info["loan_type"]:
            return {
                "source": "isin",
                "loan_type": info["loan_type"],
                "isin": isin,
                "ticker": info["ticker"],
                "short_name": info["short_name"],
                "maturity": info["maturity"],
                "coupon": info["coupon"],
            }

    try:
        months = _months_for_alias(alias, num_months) if alias else _recent_months(num_months)
        dst_rates = _fetch_dst_rates(months)
    except Exception:
        return {"source": "unknown"}

    candidates = estimate_loan_type(rate, dst_rates)
    if not candidates:
        return {"source": "unknown"}

    best_name, best_delta = candidates[0]
    close = [n for n, d in candidates[1:] if d - best_delta < _CLOSE_MATCH_THRESHOLD and d < _UNCERTAIN_THRESHOLD]
    return {
        "source": "estimated",
        "loan_type": None if best_delta > _UNCERTAIN_THRESHOLD else best_name,
        "uncertain": best_delta > _UNCERTAIN_THRESHOLD,
        "close_to": close,
        "candidates": [{"name": n, "delta": d} for n, d in candidates],
    }


def _unit_of(adresse: str) -> list[str]:
    """Etage/dør tokens of a tinglysning address, e.g. "Vej 29, ST. 4, 6700 By"
    -> ["st", "4"]; [] for the main property "Vej 29, 6700 By"."""
    parts = [p.strip() for p in (adresse or "").split(",")]
    if len(parts) < 3:
        return []
    return parts[1].lower().replace(".", " ").split()


def _pick_item(items: list[dict], etage: str | None, door: str | None) -> dict:
    """Choose the ejendomsoeg hit for the requested unit.

    A building split into ejerlejligheder returns one tingbog per flat plus
    one for the main property, in no useful order. Pick the flat matching
    etage/dør; without a unit (or if the flat has no own tingbog, e.g. a
    rental flat) pick the main property.
    """
    want = [u.lower() for u in (etage, door) if u]
    if want:
        for it in items:
            if _unit_of(it.get("adresse")) == want:
                return it
    for it in items:
        if not _unit_of(it.get("adresse")):
            return it
    return items[0]


def _reraise_if_outage(e: Exception) -> None:
    """tinglysning.dk returns 503 for every request during an outage, so
    trying the next candidate is pointless and would mask the outage as a
    misleading 'no tingbog' 404."""
    if (isinstance(e, requests.exceptions.HTTPError)
            and e.response is not None and e.response.status_code == 503):
        raise e


class TinglysningClient:
    # Upstream tinglysning.dk has been observed to hang for minutes on
    # individual requests. Cap every call so one slow property doesn't tie
    # up a worker forever, but keep the read budget generous (45 s) so we
    # don't falsely give up on a property that's just slow.
    _TIMEOUT = (10, 45)  # (connect, read) seconds

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://www.tinglysning.dk/tmv/forespoergul",
        })
        self._token: str | None = None

    def _get_token(self) -> str:
        """Fetch and solve an ALTCHA challenge; reuse within the same session."""
        if self._token is None:
            resp = self.session.get(f"{BASE_URL}/altcha/fetchChallenge", timeout=self._TIMEOUT)
            resp.raise_for_status()
            self._token = _solve_altcha(resp.json())
        return self._token

    def resolve_address(self, query: str) -> tuple[str, str, str]:
        """Resolve a freeform address string into (postnummer, vejnavn, husnummer)."""
        from resolver import resolve, ResolveError
        try:
            r = resolve(query)
        except ResolveError as e:
            raise RuntimeError(str(e)) from e
        return r.postnr, r.vejnavn, r.husnr

    def _get_json(self, url: str, params: dict) -> dict:
        """GET a tinglysning endpoint, retrying once on stale connection or expired token.

        Two failure modes are handled:
        - RemoteDisconnected: keep-alive connection was closed by the server; retry opens a fresh one.
        - Empty/non-JSON body: ALTCHA token expired; discard cached token and retry.
        """
        params = dict(params)
        last_status: int = 0
        last_text: str = ""
        for attempt in range(2):
            params["token"] = self._get_token()
            try:
                resp = self.session.get(url, params=params, timeout=self._TIMEOUT)
            except requests.exceptions.ConnectionError:
                # Connection reset / stale keep-alive. The server may also
                # have invalidated our ALTCHA session along with the socket,
                # so drop the cached token before retrying - otherwise the
                # second attempt reuses a dead token and we end up raising
                # to the caller, which previously surfaced as a flaky 502
                # on the first click that disappeared on a fresh session.
                self._token = None
                if attempt == 1:
                    raise
                continue
            except requests.exceptions.Timeout:
                # Read/connect timeout - retry once with a fresh connection
                if attempt == 1:
                    raise
                continue
            resp.raise_for_status()
            last_status = resp.status_code
            last_text = resp.text
            if resp.content and resp.text.strip():
                try:
                    return resp.json()
                except ValueError:
                    pass
            # Empty or non-JSON body - token is stale, discard and retry once
            self._token = None
        # Both attempts exhausted without a JSON payload.
        raise RuntimeError(
            f"Invalid response from tinglysning.dk after token refresh "
            f"(status {last_status}): {last_text[:200] or '(empty)'}"
        )

    def search_property(self, postnummer: str, vejnavn: str, husnummer: str) -> list[dict]:
        """Search for a property by address components.

        Returns a list of matching properties with 'uuid', 'adresse', and 'bog'
        fields. Returns an empty list when tinglysning.dk reports success but
        has no match (items can be null in that case).
        """
        data = self._get_json(f"{BASE_URL}/ejendomsoeg/soeg", {
            "postnummer": postnummer,
            "vejnavn": vejnavn,
            "husnummer": husnummer,
        })
        if data.get("statuskode") != 0:
            raise RuntimeError(f"Search failed: {data.get('statustekst')}")
        return data.get("items") or []

    def get_tingbog(self, uuid: str) -> dict:
        """Fetch the full tingbog (property register) for a property UUID.

        Returns property details including owners, mortgages, easements, and valuation.
        """
        hit = _tingbog_cache.get(uuid)
        if hit is not None:
            return hit
        data = self._get_json(f"{BASE_URL}/ejendomsoeg/henttingbog/{uuid}", {})
        if data.get("statuskode") != 0:
            raise RuntimeError(f"Lookup failed: {data.get('statustekst')}")
        _tingbog_cache[uuid] = data
        return data

    def search_andelsbolig(self, postnummer: str, vejnavn: str, husnummer: str) -> list[dict]:
        """Search for an andelsbolig (cooperative dwelling) in Andelsboligbogen.

        Andelsboligbogen is a parallel register for cooperative-housing shares
        (andelsandele). It covers liens registered against the individual
        member's share, distinct from the cooperative association's underlying
        property registered in the normal ejendomsbog.

        Returns a list with 'uuid', 'adresse', and 'bog' fields. Empty list
        when the address is not a cooperative dwelling.
        """
        data = self._get_json(f"{BASE_URL}/andelsoeg/soeg", {
            "postnummer": postnummer,
            "vejnavn": vejnavn,
            "husnummer": husnummer,
        })
        if data.get("statuskode") not in (0, 1):
            # 0 = ok, 1 = "no results" - any other code is a real error
            raise RuntimeError(f"Andelsoeg failed: {data.get('statustekst')}")
        return data.get("items") or []

    def get_andelsboligbog(self, uuid: str) -> dict:
        """Fetch andelsboligbog data (liens on the cooperative share) for a UUID.

        Returns the share-holder's individual mortgages and related info.
        Unlike tingbog, andelsboligbog has no ejere/servitutter/vurdering -
        the cooperative as an entity holds the property, not the member.
        """
        hit = _andelsbolig_cache.get(uuid)
        if hit is not None:
            return hit
        data = self._get_json(
            f"{BASE_URL}/andelsoeg/hentandelsboligbog/{uuid}", {},
        )
        if data.get("statuskode") != 0:
            raise RuntimeError(f"Andelsbolig lookup failed: {data.get('statustekst')}")
        _andelsbolig_cache[uuid] = data
        return data

    def lookup_address(
        self,
        postnummer: str,
        vejnavn: str,
        husnummer: str,
        *,
        matrikelnr: str | None = None,
        ejerlavskode: str | None = None,
        etage: str | None = None,
        door: str | None = None,
    ) -> dict:
        """Full lookup: search for a property and return its tingbog data.

        An address can independently appear in ejendomsoeg (physical
        property / tingbog) and andelsoeg (cooperative-share /
        andelsboligbog). We've confirmed empirically that the cooperative
        association's main address is in BOTH registers (e.g. "Ryttervænget
        101A" has a tingbog for the association AND an andelsboligbog
        entry), while individual member addresses (e.g. "107A") are ONLY in
        andelsoeg. There's no marker in DAR to distinguish these cases up
        front, so we use a two-step strategy:

          1. ejendomsoeg first - cheap and fast.
          2. andelsoeg conditionally - only when the ejendomsoeg result
             indicates a cooperative (ejd=0, ejd>1, or owner name matches
             an andel keyword). Skipped for obvious non-cooperatives
             (private owners, public bodies, companies).

        Lookup flow:
          1. ejendomsoeg direct hit → inspect owner → conditional andelsoeg.
          2. miss + matrikel info → matrikel-fallback for the umbrella
             property (hospital, farm, cooperative association) +
             conditional andelsoeg.
          3. if ejendomsoeg returns nothing → always call andelsoeg
             (individual cooperative member or unregistered address).

        Returns the tingbog dict enriched with:
          * `_matrikel_fallback`: dict with details when matrikel fallback
            was used, None otherwise.
          * `andelsbolig`: dict with cooperative-share data when the address
            is in Andelsboligbogen, None otherwise.
        """
        items = self.search_property(postnummer, vejnavn, husnummer)
        if items:
            tingbog = self.get_tingbog(_pick_item(items, etage, door)["uuid"])
            ejernavn = (tingbog.get("ejere") or [{}])[0].get("navn") or ""
            andelsbolig = None
            if self._skal_spørge_andel(items, ejernavn):
                andelsbolig = self._try_lookup_andelsbolig(
                    postnummer, vejnavn, husnummer
                )
            tingbog["_matrikel_fallback"] = None
            tingbog["andelsbolig"] = andelsbolig
            return tingbog

        # No exact match - try to find the owning tingbog via matrikel.
        # This covers cooperative members, hospitals, large farms, and any
        # other umbrella property where individual addresses don't have
        # their own tingbog but the matrikel does.
        # For ejd=0 we always call andelsoeg (individual cooperative member
        # or genuinely unregistered address).
        andelsbolig = self._try_lookup_andelsbolig(postnummer, vejnavn, husnummer)

        if matrikelnr and ejerlavskode:
            fallback = self._find_tingbog_by_matrikel(
                matrikelnr, ejerlavskode,
            )
            if fallback is not None:
                tingbog, parent_adresse = fallback
                tingbog["_matrikel_fallback"] = {
                    "matrikelnr": matrikelnr,
                    "ejerlavskode": ejerlavskode,
                    "parent_adresse": parent_adresse,
                }
                tingbog["andelsbolig"] = andelsbolig
                return tingbog

        # Neither direct ejendomsoeg nor matrikel fallback found anything.
        # If andelsoeg succeeded, return a minimal result with just that.
        if andelsbolig is not None:
            return {
                "statuskode": 0,
                "statustekst": None,
                "uuid": None,
                "adresse": andelsbolig.get("adresse"),
                "ejendomstype": None,
                "matrikler": [],
                "vurdering": None,
                "ejere": [],
                "haeftelser": [],
                "servitutter": [],
                "_matrikel_fallback": None,
                "andelsbolig": andelsbolig,
            }

        raise RuntimeError("No property found for the given address")

    _ANDEL_KEYWORDS: frozenset[str] = frozenset(
        ["andel", "a/b", "forening", "boligselskab", "boligforening"]
    )

    def _skal_spørge_andel(self, ejd_hits: list, ejernavn: str) -> bool:
        """Return True if andelsoeg should be queried for this address.

        Decision rules (validated against 28 test cases, 0 false negatives):
          ejd=0  → always ask (individual cooperative member - no owner to check)
          ejd>1  → never ask  (split property / ejerlejlighed complex)
          ejd=1, owner name matches andel keyword → ask
          ejd=1, owner is private person / company / public body → skip
          ejd=1, owner name missing → ask (fail-safe)
        """
        if len(ejd_hits) == 0:
            return True
        if len(ejd_hits) > 1:
            return False
        if not ejernavn:
            return True  # fail-safe
        return any(kw in ejernavn.lower() for kw in self._ANDEL_KEYWORDS)

    def _try_lookup_andelsbolig(
        self,
        postnummer: str,
        vejnavn: str,
        husnummer: str,
    ) -> dict | None:
        """Best-effort lookup in Andelsboligbogen - never raises.

        The andelsoeg call is additive enrichment; if it times out, fails
        with an HTTP error, or hits a transient upstream hiccup, we just
        log it and return None rather than blowing up the whole lookup.
        """
        try:
            items = self.search_andelsbolig(postnummer, vejnavn, husnummer)
        except (RuntimeError, requests.exceptions.RequestException):
            return None
        if not items:
            return None
        try:
            return self.get_andelsboligbog(items[0]["uuid"])
        except (RuntimeError, requests.exceptions.RequestException):
            return None

    def _enrich_with_click_andelsbolig(
        self,
        tingbog: dict,
        candidates: list[dict],
        click_lat: float | None,
        click_lng: float | None,
    ) -> None:
        """Mutate `tingbog` to add `andelsbolig` for the clicked dwelling.

        Only fires when:
          1. Click coordinates were provided (matrikel-click flow, not the
             address-flow internal fallback).
          2. The tingbog's owner name matches an andel-keyword - i.e. this
             matrikel is a cooperative-housing umbrella, so the per-flat
             andelsboligbog is worth checking.
          3. We can pick a nearest adgangsadresse on the matrikel from the
             click point.

        Picks the closest adgangsadresse to the click via simple planar
        distance on lat/lng (good enough at city scale where matrikler
        rarely span more than a few hundred metres) and calls
        `_try_lookup_andelsbolig` on it. The result is attached to the
        tingbog as `andelsbolig` so the existing UI card renders it.

        If anything fails (no coords, no matching owner, no candidates,
        andelsoeg miss), `andelsbolig` stays absent - caller decides the
        default. Never raises.
        """
        if tingbog.get("andelsbolig"):
            return  # already populated by some other path
        if click_lat is None or click_lng is None:
            return
        if not candidates:
            return

        ejernavn = ""
        ejere = tingbog.get("ejere") or []
        if ejere:
            ejernavn = (ejere[0].get("navn") or "").lower()
        # Reuse the address-flow heuristic. ejd_hits=[tingbog] models the
        # single-property umbrella case (ejd=1), which is exactly what a
        # matrikel-click resolves to.
        if not self._skal_spørge_andel([tingbog], ejernavn):
            return

        # Pick nearest candidate by squared planar distance (no sqrt needed
        # for argmin). Skip candidates missing coords.
        def dist2(c: dict) -> float:
            try:
                return (
                    (float(c["x"]) - click_lng) ** 2
                    + (float(c["y"]) - click_lat) ** 2
                )
            except (KeyError, TypeError, ValueError):
                return float("inf")

        nearest = min(candidates, key=dist2)
        if dist2(nearest) == float("inf"):
            return
        postnr = nearest.get("postnr")
        vejnavn = nearest.get("vejnavn")
        husnr = nearest.get("husnr")
        if not (postnr and vejnavn and husnr):
            return

        andelsbolig = self._try_lookup_andelsbolig(postnr, vejnavn, husnr)
        if andelsbolig is not None:
            tingbog["andelsbolig"] = andelsbolig

    def _find_tingbog_by_matrikel(
        self,
        matrikelnr: str,
        ejerlavskode: str,
        click_lat: float | None = None,
        click_lng: float | None = None,
        prefer_adgang: str | None = None,
    ) -> tuple[dict, str] | None:
        """Find the tingbog for a matrikel by asking DAR for its addresses.

        DAR knows every adgangsadresse (husnummer) tied to a given jordstykke. We iterate those addresses, ask tinglysning.dk for each, and
        return the first hit whose tingbog actually covers our matrikel.
        Far more targeted than scanning every tingbog on the street.

        When called with click coordinates and the resolved tingbog looks
        like a cooperative-housing umbrella (single hit with owner matching
        an andel keyword), additionally reverse-geocode the click point to
        the nearest adgangsadresse on the matrikel and probe andelsoeg for
        the specific dwelling. This restores the per-flat lookup behaviour
        the old address-flow had for andelsbolig clicks.

        `prefer_adgang` (DAR husnummer id, chosen by /api/click) is tried
        first, so the address shown and sent to Boligsiden is the one whose
        tingbog we return whenever that address has one.

        Returns (tingbog_data, parent_address_label) or None.
        """
        jord = dafo.jordstykke(matrikelnr, ejerlavskode)
        candidates = dafo.husnumre_on_jordstykke(jord["id_lokalId"]) if jord else []
        # Stable sort: preferred address first, rest keep DAR order.
        candidates = sorted(candidates, key=lambda c: c.get("id") != prefer_adgang)
        upstream_errors = 0
        candidates_tried = 0
        for c in candidates:
            postnr = c.get("postnr")
            vejnavn = c.get("vejnavn")
            husnr = c.get("husnr")
            if not (postnr and vejnavn and husnr):
                continue
            candidates_tried += 1
            try:
                items = self.search_property(postnr, vejnavn, husnr)
            except (RuntimeError, requests.exceptions.RequestException) as e:
                _reraise_if_outage(e)
                # Treat upstream flakiness (connection reset, timeout, 5xx)
                # the same as a "no result" miss - try the next candidate
                # rather than aborting the whole matrikel resolution. The
                # original code only caught RuntimeError, which meant a
                # single ConnectionResetError on the first candidate killed
                # the entire lookup and surfaced as a spurious 404 to the
                # user (observed on 21a Gauerslund - second click 6 min
                # later returned 200 OK with the same matrikel).
                upstream_errors += 1
                continue
            if not items:
                continue
            try:
                tingbog = self.get_tingbog(_pick_item(items, None, None)["uuid"])
            except (RuntimeError, requests.exceptions.RequestException) as e:
                _reraise_if_outage(e)
                upstream_errors += 1
                continue
            for mat in tingbog.get("matrikler") or []:
                if (mat.get("matrikelnummer") == matrikelnr
                        and str(mat.get("landsejerlavkode")) == ejerlavskode):
                    self._enrich_with_click_andelsbolig(
                        tingbog, candidates, click_lat, click_lng,
                    )
                    return tingbog, c.get("betegnelse", "")

        # If every candidate we tried errored out upstream, this is a
        # transient network/tinglysning failure - not a "matrikel has no
        # tingbog" situation. Surface it as an exception so server.py
        # returns 502/504 instead of a misleading 404 that suggests the
        # parcel is genuinely unregistered.
        if candidates_tried > 0 and upstream_errors == candidates_tried:
            raise requests.exceptions.ConnectionError(
                f"All {candidates_tried} address candidates for matrikel "
                f"{matrikelnr}/{ejerlavskode} failed upstream"
            )

        # SFE fallback: a matrikel without its own adgangsadresse (typical
        # for marker/enge/skove that share a samlet fast ejendom with a
        # bebygget naboparcel) cannot be resolved by the loop above. Ask
        # Matriklen for the matrikel's SFE-nummer, then iterate
        # adgangsadresser on every sibling jordstykke sharing that SFE. Example: 4e Lintrup By (mark, 0 adresser) shares SFE 5035243
        # with 9u Klelund By (Grindstedvej 21) - same tingbog, BFE 5035243.
        sfe = (jord or {}).get("samletFastEjendomLokalId")
        if not sfe:
            return None

        try:
            siblings = dafo.jordstykker_by_sfe(sfe)
        except requests.RequestException:
            return None

        for sib in siblings:
            if sib["id_lokalId"] == jord["id_lokalId"]:
                continue  # already tried above
            try:
                sib_addrs = dafo.husnumre_on_jordstykke(sib["id_lokalId"])
            except requests.RequestException:
                continue
            sib_addrs = sorted(sib_addrs, key=lambda c: c.get("id") != prefer_adgang)
            for c in sib_addrs:
                postnr = c.get("postnr")
                vejnavn = c.get("vejnavn")
                husnr = c.get("husnr")
                if not (postnr and vejnavn and husnr):
                    continue
                try:
                    items = self.search_property(postnr, vejnavn, husnr)
                except (RuntimeError, requests.exceptions.RequestException) as e:
                    _reraise_if_outage(e)
                    continue
                if not items:
                    continue
                try:
                    tingbog = self.get_tingbog(_pick_item(items, None, None)["uuid"])
                except (RuntimeError, requests.exceptions.RequestException) as e:
                    _reraise_if_outage(e)
                    continue
                for mat in tingbog.get("matrikler") or []:
                    if (mat.get("matrikelnummer") == matrikelnr
                            and str(mat.get("landsejerlavkode")) == ejerlavskode):
                        # Use the *clicked* matrikel's own adresser (not the
                        # sibling's) for andelsbolig reverse-geocoding - the
                        # user clicked on our parcel, not the sibling's.
                        self._enrich_with_click_andelsbolig(
                            tingbog, candidates, click_lat, click_lng,
                        )
                        return tingbog, c.get("betegnelse", "")
        return None

    def lookup(self, query: str) -> dict:
        """Look up a property by freeform address string.

        Resolves the address via resolver.py, then fetches the tingbog.
        """
        postnummer, vejnavn, husnummer = self.resolve_address(query)
        return self.lookup_address(postnummer, vejnavn, husnummer)


def _print_loan_type_estimate(rate: float, isin: str | None, alias: str | None = None):
    """Print loan type info: definitive if ISIN is available, estimated otherwise."""
    if isin:
        info = lookup_isin(isin)
        if info and info["loan_type"]:
            print(f"      Loan type: {info['loan_type']} (via ISIN {isin})")
            print(f"        Bond:     {info['short_name']}")
            print(f"        Ticker:   {info['ticker']}")
            print(f"        Maturity: {info['maturity']}")
            if info['coupon'] is not None:
                print(f"        Coupon:   {info['coupon']}%")
            return
        elif info:
            print(f"      ISIN {isin} found but loan type could not be determined from ticker: {info['ticker']}")
        else:
            print(f"      ISIN {isin} not found in ESMA FIRDS")

    try:
        months = _months_for_alias(alias, 6) if alias else _recent_months(6)
        dst_rates = _fetch_dst_rates(months)
    except Exception as e:
        print(f"      (Could not fetch DST rate data: {e})")
        return

    candidates = estimate_loan_type(rate, dst_rates)
    if not candidates:
        return

    best_name, best_delta = candidates[0]
    close = [(n, d) for n, d in candidates[1:] if d - best_delta < _CLOSE_MATCH_THRESHOLD and d < _UNCERTAIN_THRESHOLD]
    if best_delta > _UNCERTAIN_THRESHOLD:
        print(f"      Estimated loan type: uncertain (rate doesn't match data around registration date)")
    elif not close:
        print(f"      Estimated loan type: {best_name}")
    else:
        print(f"      Estimated loan type: {best_name} (but close to {', '.join(n for n, _ in close)})")
    for rank, (name, delta) in enumerate(candidates):
        marker = " <-- best match" if rank == 0 else ""
        print(f"        {name:14s} rate delta: {delta:.4f}%{marker}")


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Look up Danish property records on tinglysning.dk")
    parser.add_argument("address", nargs="+",
                        help="Address to look up. Can be a freeform string like "
                             "'Stålhøjen 24, 8240 Risskov' or separate parts: postnummer vejnavn husnummer")
    parser.add_argument("--isin", action="append", default=[],
                        metavar="PRIORITY:ISIN",
                        help="ISIN for a specific mortgage, as priority:ISIN (e.g. 2:DK0004632486). "
                             "Can be specified multiple times.")
    args = parser.parse_args()

    # Parse --isin args into {priority: isin}
    isin_map: dict[str, str] = {}
    for entry in args.isin:
        if ":" in entry:
            prio, isin = entry.split(":", 1)
            isin_map[prio] = isin
        else:
            print(f"Warning: ignoring --isin {entry} (expected format priority:ISIN)")

    client = TinglysningClient()
    query = " ".join(args.address)
    postnummer, vejnavn, husnummer = client.resolve_address(query)
    print(f"Resolved: {vejnavn} {husnummer}, {postnummer}")
    result = client.lookup_address(postnummer, vejnavn, husnummer)

    print(f"\nAddress: {result['adresse']}")
    print(f"Property type: {result['ejendomstype']}")

    if result.get("matrikler"):
        print("\nMatrikler:")
        for m in result["matrikler"]:
            print(f"  {m['matrikelnummer']} - {m['landsejerlavnavn']}")

    if result.get("vurdering"):
        v = result["vurdering"]
        print(f"\nValuation ({v['vurderingsdato']}):")
        print(f"  Property value: {v['ejendomsvaerdi']:,} DKK")
        print(f"  Land value:     {v['grundvaerdi']:,} DKK")
        print(f"  Municipality:   {v['kommune']}")

    if result.get("ejere"):
        print("\nOwners:")
        for e in result["ejere"]:
            print(f"  {e['navn']} ({e['andel']})")

    variable_aliases = {
        h["alias"]
        for h in result.get("haeftelser", [])
        if h.get("fastvariabel") == "variabel"
        and h.get("haeftelsestype") in ("Realkreditpantebrev", "Afgiftspantebrev")
        and float(h.get("rente") or 0) > 0
    }

    if result.get("haeftelser"):
        print("\nMortgages/Liens:")
        for h in result["haeftelser"]:
            rate_str = h['rente']
            fixed_var = 'fast' if h['fastvariabel'] == 'fast' else 'variable'
            print(f"  [{h['prioritet']}] {h['haeftelsestype']}: {h['hovedstol']}"
                  f" @ {rate_str}% ({fixed_var})")

            if h["alias"] in variable_aliases:
                isin = isin_map.get(h["prioritet"])
                _print_loan_type_estimate(float(rate_str), isin, alias=h.get("alias"))

            if h.get("kreditorer"):
                print(f"      Creditor(s): {', '.join(h['kreditorer'])}")

    if result.get("servitutter"):
        print("\nEasements:")
        for s in result["servitutter"]:
            print(f"  [{s['prioritet']}] {s['tekst']}")


if __name__ == "__main__":
    main()
