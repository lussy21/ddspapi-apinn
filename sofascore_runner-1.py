import os
import random
import re
import signal
import sys
import time
import unicodedata
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo

import gspread
import requests
try:
    from curl_cffi import requests as curl_requests
except Exception:
    curl_requests = None
from google.oauth2.service_account import Credentials
from pinnodds import fallback_sheet_item

GREECE_TZ = ZoneInfo("Europe/Athens")
UTC_TZ = ZoneInfo("UTC")
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

SHEET_KEY = "1cabkyN1Nl74fIi-IhZ6Xxsbx2MeccjXHM3TSAvy-vzM"
SHEET_NAME = "PINNACLE"
CACHE_SHEET_NAME = "SOFA CACHE"
GOOGLE_CREDS = "/etc/secrets/google-credentials.json"

APINN_BOARD_URL = "https://api.apinn.io/api/board"
# Existing paid fixture fallback for the single daily snapshot and explicit
# manual requests. The daily attempt marker prevents automatic paid retries.
APIFY_FIXTURES_URL = (
    "https://api.apify.com/v2/acts/"
    "incognito_mode~sofascore-live-scores-scraper/"
    "run-sync-get-dataset-items"
)
APIFY_MATCH_RUNS_URL = (
    "https://api.apify.com/v2/actors/"
    "incognito_mode~sofascore-match-analytics-scraper/"
    "runs"
)

SOFA_API_BASES = (
    "https://api.sofascore.com/api/v1",
    "https://www.sofascore.com/api/v1",
)
SOFA_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/140.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.sofascore.com/",
    "Origin": "https://www.sofascore.com",
    "X-Requested-With": "XMLHttpRequest",
}

# Never let SofaScore maintenance block the 10-minute Render cron indefinitely.
RUNNER_HARD_TIMEOUT_SECONDS = 240
SOFA_BLOCK_HOURS = 6
SOFA_DIRECT_BLOCKED = False
RUNNER_DEADLINE = None
APIFY_VOTE_WAIT_SECONDS = 100
APIFY_VOTE_CONCURRENCY = 3


def _runner_timeout_handler(signum, frame):
    raise TimeoutError(
        f"SofaScore runner exceeded {RUNNER_HARD_TIMEOUT_SECONDS}s hard limit"
    )

APINN_TO_SOFA_TOURNAMENT = {
    1980: 17, 1842: 35, 2036: 34, 2081: 185, 2436: 23, 2196: 8,
    1817: 38, 1913: 39, 2333: 20, 1928: 37, 2592: 52, 1834: 325,
    210697: 155, 1728: 40, 2663: 242, 2627: 7,
}

LEAGUE_NAME_TO_SOFA_TOURNAMENT = {
    "england - premier league": 17,
    "germany - bundesliga": 35,
    "germany - bundesliga 2": 44,
    "germany - 2. bundesliga": 44,
    "france - ligue 1": 34,
    "greece - super league": 185,
    "greece - super league 2": 186,
    "italy - serie a": 23,
    "spain - la liga": 8,
    "belgium - pro league": 38,
    "belgium - challenger pro league": 9,
    "denmark - superliga": 39,
    "norway - eliteserien": 20,
    "netherlands - eredivisie": 37,
    "turkey - super league": 52,
    "turkey - super lig": 52,
    "brazil - serie a": 325,
    "argentina - liga profesional": 155,
    "argentina - liga pro": 155,
    "sweden - allsvenskan": 40,
    "usa - mls": 242,
    "usa - major league soccer": 242,
    "mls": 242,
    "uefa - champions league": 7,
    "finland - veikkausliiga": 41,
    "scotland - premiership": 36,
    "uefa - europa league": 679,
    "uefa - conference league": 17015,
}

DROP_TOKENS = {"fc", "cf", "afc", "sc", "fk", "sk", "vfb", "ac"}

ALIASES = {
    "man utd": "manchester united",
    "man united": "manchester united",
    "manchester utd": "manchester united",
    "psg": "paris saint germain",
    "paris sg": "paris saint germain",
    "sporting cp": "sporting lisbon",
    "sporting club de portugal": "sporting lisbon",
    "atletico de madrid": "atletico madrid",
    "club atletico de madrid": "atletico madrid",
    "bayern munchen": "bayern munich",
    "fc bayern munchen": "bayern munich",
    "internazionale": "inter milan",
    "inter": "inter milan",
    "gimnasia la plata": "gimnasia y esgrima",
    "gimnasia y esgrima la plata": "gimnasia y esgrima",
    "k lierse sk": "koninklijke lierse sportkring",
    "k lierse": "koninklijke lierse sportkring",
    "lierse kempenzonen": "koninklijke lierse sportkring",
}


def _ascii_text(value):
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    replacements = {
        "ø": "o", "Ø": "O", "đ": "d", "Đ": "D", "ł": "l", "Ł": "L",
        "ß": "ss", "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE",
    }
    for old, new in replacements.items():
        text = text.replace(old, new)
    return text


def normalize_team(value):
    text = _ascii_text(value).lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if text in ALIASES:
        text = ALIASES[text]
    text = " ".join(token for token in text.split() if token not in DROP_TOKENS)
    if text in ALIASES:
        text = ALIASES[text]
    return text


def team_score(a, b):
    a, b = normalize_team(a), normalize_team(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a in b or b in a:
        return 0.96
    seq = SequenceMatcher(None, a, b).ratio()
    ta, tb = set(a.split()), set(b.split())
    jaccard = len(ta & tb) / max(1, len(ta | tb))
    return max(seq, jaccard)


def sofa_tournament_id(apinn_league_id, league_name):
    try:
        league_id = int(apinn_league_id)
    except (TypeError, ValueError):
        league_id = None
    if league_id in APINN_TO_SOFA_TOURNAMENT:
        return APINN_TO_SOFA_TOURNAMENT[league_id]
    return LEAGUE_NAME_TO_SOFA_TOURNAMENT.get(str(league_name or "").strip().lower())


def sheet_league_tournament_id(league_name):
    name = str(league_name or "").strip().lower()
    if not name:
        return None
    if name in LEAGUE_NAME_TO_SOFA_TOURNAMENT:
        return LEAGUE_NAME_TO_SOFA_TOURNAMENT[name]
    checks = [
        ("bundesliga 2", 44), ("2. bundesliga", 44),
        ("challenger pro league", 9),
        ("premier league", 17), ("bundesliga", 35), ("ligue 1", 34),
        ("super league 2", 186), ("greece", 185), ("serie a", 23), ("la liga", 8),
        ("pro league", 38), ("superliga", 39), ("eliteserien", 20),
        ("eredivisie", 37), ("super lig", 52), ("allsvenskan", 40),
        ("mls", 242), ("champions league", 7), ("veikkausliiga", 41),
        ("scotland", 36), ("europa league", 679), ("conference league", 17015),
    ]
    for keyword, tournament_id in checks:
        if keyword in name:
            return tournament_id
    return None


def safe_error(exc):
    """Never include provider URLs or credentials from exception messages."""
    code = getattr(getattr(exc, "response", None), "status_code", None)
    return f"{type(exc).__name__} HTTP {code}" if code else type(exc).__name__


def apify_post(url, token, payload, timeout=180, attempts=3):
    """Call an Apify actor with bounded retries and useful diagnostics."""
    last_error = None
    for attempt in range(1, attempts + 1):
        response = requests.post(
            url, json=payload,
            headers={"Accept": "application/json", "Authorization": f"Bearer {token}"}, timeout=timeout,
        )
        if response.ok:
            data = response.json()
            if not isinstance(data, list):
                raise RuntimeError("Unexpected Apify dataset response")
            return data

        body = (response.text or "")[:1500].replace(token, "***")
        print(
            "APIFY POST ERROR:",
            response.status_code,
            "| attempt:", f"{attempt}/{attempts}",
            "| actor:", url.rsplit("/", 2)[-2],
            "| response:", body,
        )
        try:
            response.raise_for_status()
        except requests.RequestException as exc:
            last_error = exc

        # Actor runs can fail transiently even with valid input. Retry 400/429/5xx.
        if attempt < attempts and (
            response.status_code == 400
            or response.status_code == 429
            or response.status_code >= 500
        ):
            time.sleep(2 * attempt)
            continue
        if last_error is not None:
            raise last_error

    if last_error is not None:
        raise last_error
    raise RuntimeError("Apify request failed")


def apify_vote_batches(token, batches, wait_seconds=APIFY_VOTE_WAIT_SECONDS):
    """Start each paid batch once, then only read those exact runs/datasets.

    A synchronous HTTP read timeout does not stop an Actor. Keeping its run ID
    lets slow batches finish past the old 45s limit without paying for a rerun.
    Bound both Actor runtime and total waiting, leaving time for Sheet writes.
    """
    deadline = time.monotonic() + wait_seconds
    if RUNNER_DEADLINE is not None:
        deadline = min(deadline, RUNNER_DEADLINE - 20)
    headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
    pending, rows = [], []
    queue = list(batches)
    terminal = {"SUCCEEDED", "FAILED", "TIMED-OUT", "ABORTED"}

    def remaining():
        return max(0.0, deadline - time.monotonic())

    def dataset(run, ids):
        dataset_id = run.get("defaultDatasetId")
        if not dataset_id or remaining() < 2:
            return False
        try:
            reply = requests.get(
                f"https://api.apify.com/v2/datasets/{dataset_id}/items",
                params={"clean": "true", "limit": len(ids)}, headers=headers,
                timeout=min(10, remaining()),
            )
            reply.raise_for_status()
            data = reply.json()
            if not isinstance(data, list):
                raise ValueError("Unexpected Apify dataset response")
            wanted = {str(i) for i in ids}
            rows.extend(item for item in data if isinstance(item, dict)
                        and str(item.get("eventId")) in wanted)
            print("SOFASCORE VOTES RUN READ:", run.get("id"),
                  "| status:", run.get("status"), "| events:", ids, flush=True)
            return True
        except Exception as exc:
            print("SOFASCORE VOTES DATASET ERROR:", run.get("id"), safe_error(exc))
            return False

    while (queue or pending) and remaining() >= 2:
        while queue and len(pending) < APIFY_VOTE_CONCURRENCY and remaining() >= 15:
            payload = queue.pop(0)
            ids = payload["eventIds"]
            try:
                # This POST is never retried, even if its response is lost.
                reply = requests.post(
                    APIFY_MATCH_RUNS_URL,
                    params={"waitForFinish": 0, "timeout": max(1, int(remaining()) - 5),
                            "restartOnError": "false", "maxItems": len(ids)},
                    headers=headers, json=payload, timeout=min(15, remaining() - 2),
                )
                reply.raise_for_status()
                run = reply.json().get("data")
                if not isinstance(run, dict) or not run.get("id"):
                    raise ValueError("Apify start did not return a run ID")
                print("SOFASCORE VOTES RUN STARTED:", run["id"], "| events:", ids, flush=True)
                if run.get("status") not in terminal or not dataset(run, ids):
                    pending.append((run, ids))
            except Exception as exc:
                print("SOFASCORE VOTES START FAILED (NO RETRY):", ids, safe_error(exc))

        if not pending:
            break
        for run, ids in list(pending):
            if remaining() < 2:
                break
            try:
                if run.get("status") not in terminal:
                    reply = requests.get(
                        f"https://api.apify.com/v2/actor-runs/{run['id']}",
                        params={"waitForFinish": min(5, max(0, int(remaining()) - 2))},
                        headers=headers, timeout=min(10, remaining()),
                    )
                    reply.raise_for_status()
                    current = reply.json().get("data")
                    if not isinstance(current, dict) or current.get("id") != run["id"]:
                        raise ValueError("Unexpected Apify run identity")
                    run.update(current)
                if run.get("status") in terminal and dataset(run, ids):
                    pending.remove((run, ids))
            except Exception as exc:
                # A read can be retried within the deadline; no new Actor starts.
                print("SOFASCORE VOTES RUN POLL ERROR:", run["id"], safe_error(exc))
        if pending and remaining() >= 2:
            time.sleep(min(1, remaining()))

    if pending or queue:
        print("SOFASCORE VOTES WAIT LIMIT: unfinished=", len(pending),
              "| not started=", len(queue), "| no paid retries", flush=True)
    return rows


def sofa_get(path, attempts=3, timeout=20):
    """Use a browser-like TLS client first, then fail fast on anti-bot blocks."""
    global SOFA_DIRECT_BLOCKED

    last_error = None
    saw_403 = False
    for base in SOFA_API_BASES:
        url = f"{base}{path}"
        for attempt in range(1, attempts + 1):
            try:
                if curl_requests is not None:
                    response = curl_requests.get(
                        url,
                        headers=SOFA_HEADERS,
                        impersonate="chrome",
                        timeout=timeout,
                    )
                    transport = "curl_cffi"
                else:
                    response = requests.get(
                        url,
                        headers=SOFA_HEADERS,
                        timeout=timeout,
                    )
                    transport = "requests"

                status_code = int(response.status_code)
                if status_code == 404:
                    break
                if status_code == 403:
                    saw_403 = True
                    print(
                        "SOFASCORE DIRECT 403:",
                        transport, base, path,
                    )
                    break
                response.raise_for_status()
                payload = response.json()
                print(
                    "SOFASCORE DIRECT GET OK:",
                    transport, base, path,
                )
                return payload
            except Exception as exc:
                last_error = exc
                status_code = getattr(
                    getattr(exc, "response", None), "status_code", None
                )
                if status_code == 403:
                    saw_403 = True
                print(
                    "SOFASCORE DIRECT GET ERROR:",
                    base,
                    path,
                    "| attempt:", attempt,
                    "|", safe_error(exc),
                )
                if status_code in (403, 404):
                    break
                if attempt < attempts:
                    time.sleep(2 * attempt)

    if saw_403:
        SOFA_DIRECT_BLOCKED = True
        raise RuntimeError("SofaScore direct access blocked with HTTP 403")
    if last_error is not None:
        raise last_error
    return None


def fetch_sofa_schedule(date_str):
    payload = sofa_get(f"/sport/football/scheduled-events/{date_str}")
    if not isinstance(payload, dict):
        return []
    events = payload.get("events") or []
    return events if isinstance(events, list) else []


def fetch_sofa_event(event_id):
    payload = sofa_get(f"/event/{int(event_id)}")
    if not isinstance(payload, dict):
        return None
    event = payload.get("event")
    return event if isinstance(event, dict) else None


def fetch_sofa_votes_direct(event_id):
    payload = sofa_get(f"/event/{int(event_id)}/votes", attempts=2)
    if not isinstance(payload, dict):
        return None
    vote = payload.get("vote") or payload.get("votes")
    if not isinstance(vote, dict):
        return None
    return {
        "eventId": int(event_id),
        "votes": {"vote": vote},
    }


def _normalize_apify_fixture(item):
    """Normalize the backup Actor's flat match row to SofaScore-like shape."""
    if not isinstance(item, dict):
        return None

    event_id = item.get("eventId") or item.get("id")
    home_raw = item.get("homeTeam")
    away_raw = item.get("awayTeam")
    if isinstance(home_raw, dict) and isinstance(away_raw, dict):
        return item

    home_name = item.get("homeTeamName") or home_raw or ""
    away_name = item.get("awayTeamName") or away_raw or ""
    status_type = str(item.get("statusType") or "").strip().lower()
    status_code = 100 if status_type == "finished" else 0

    return {
        "id": event_id,
        "eventId": event_id,
        "homeTeam": {"name": home_name},
        "awayTeam": {"name": away_name},
        "homeScore": item.get("homeScore"),
        "awayScore": item.get("awayScore"),
        "status": {
            "type": status_type,
            "code": status_code,
            "description": item.get("statusDescription") or "",
        },
        "startTimestamp": item.get("startTimestamp"),
        "startTimeIso": item.get("startTime") or item.get("startTimeIso"),
    }


def _backup_schedule_payload(date_str, max_items=200, tournament_ids=None):
    """Bounded daily fixture discovery using the verified new Actor schema.

    Sending tournamentIds skips the endpoint blocked on the old Actor.
    No proxyConfiguration means the Actor handles inexpensive proxy rotation.
    """
    payload = {
        "sports": ["football"],
        "liveOnly": False,
        "dateFrom": date_str,
        "dateTo": date_str,
        "maxItems": max_items,
        "maxDiscoveryPages": 2,
        "maxTournamentsPerDate": 30,
    }
    ids = sorted({int(x) for x in (tournament_ids or []) if x})
    if ids:
        payload["tournamentIds"] = ids[:25]
    return payload


def fetch_fixtures(token, date_str, tournament_ids, timeout=120, attempts=1):
    payload = _backup_schedule_payload(date_str, tournament_ids=tournament_ids)
    print("SOFASCORE BACKUP ACTOR: incognito_mode",
          "| day:", date_str,
          "| tournamentIds:", payload.get("tournamentIds", "discovery"),
          "| maxItems:", payload["maxItems"], flush=True)
    rows = apify_post(
        APIFY_FIXTURES_URL, token, payload,
        timeout=timeout, attempts=attempts,
    )
    valid = [
        normalized for normalized in
        (_normalize_apify_fixture(item) for item in rows)
        if normalized is not None and
        (normalized.get("id") or normalized.get("eventId")) and
        isinstance(normalized.get("homeTeam"), dict) and
        isinstance(normalized.get("awayTeam"), dict)
    ]
    print("SOFASCORE BACKUP FIXTURES RECEIVED:", len(valid),
          "| raw:", len(rows), flush=True)
    return valid


def fetch_all_fixtures(token, date_str, timeout=75, attempts=1):
    """Fallback for national-team competitions and result backfills."""
    return fetch_fixtures(
        token, date_str, tournament_ids=[],
        timeout=timeout, attempts=attempts,
    )


def fetch_recent_fixture_run(token, date_str, now):
    """Read an existing successful fixture run for a manual catch-up only."""
    headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
    try:
        reply = requests.get(
            "https://api.apify.com/v2/actors/incognito_mode~sofascore-live-scores-scraper/runs/last",
            params={"status": "SUCCEEDED", "origin": "API"}, headers=headers, timeout=8,
        )
        reply.raise_for_status()
        run = reply.json().get("data") or {}
        started = datetime.fromisoformat(str(run.get("startedAt", "")).replace("Z", "+00:00"))
        age = (now.astimezone(UTC_TZ) - started.astimezone(UTC_TZ)).total_seconds()
        if run.get("status") != "SUCCEEDED" or not (0 <= age <= 15 * 60) or not run.get("defaultDatasetId"):
            return []
        reply = requests.get(
            f"https://api.apify.com/v2/datasets/{run['defaultDatasetId']}/items",
            params={"clean": "true", "limit": 200}, headers=headers, timeout=8,
        )
        reply.raise_for_status()
        data = reply.json()
        if not isinstance(data, list):
            return []
        valid = []
        for row in data:
            item = _normalize_apify_fixture(row)
            if not item or not (item.get("id") or item.get("eventId")):
                continue
            start = parse_sofa_start(item)
            if start is not None and start.tzinfo is not None and start.astimezone(UTC_TZ).date().isoformat() == date_str:
                valid.append(item)
        print("SOFASCORE EXISTING FIXTURE RUN READ:", run.get("id"),
              "| age seconds:", int(age), "| fixtures:", len(valid), flush=True)
        return valid
    except Exception as exc:
        print("SOFASCORE EXISTING FIXTURE RUN UNAVAILABLE:", safe_error(exc))
        return []


def is_national_sheet_league(value):
    text = str(value or "").strip().lower()
    return (
        text.startswith("εθνικ")
        and "friendly" not in text
        and "friendlies" not in text
    )


def fetch_votes(token, event_ids, allow_paid_fallback=False):
    ids = sorted({int(value) for value in event_ids if value})
    if not ids:
        return []

    # Prefer SofaScore's own lightweight votes endpoint. Apify stays as a
    # fallback for transient direct-access blocks or endpoint changes.
    rows = []
    fallback_ids = []
    for event_id in ids:
        # Render's outbound IP was blocked with HTTP 403. Stop retrying
        # the same blocked API for every match in this one run.
        if SOFA_DIRECT_BLOCKED:
            fallback_ids.append(event_id)
            continue
        try:
            item = fetch_sofa_votes_direct(event_id)
        except Exception as exc:
            print("SOFASCORE DIRECT VOTES ERROR:", event_id, safe_error(exc))
            item = None
        if item is not None:
            rows.append(item)
        else:
            fallback_ids.append(event_id)

    if not fallback_ids:
        return rows

    if not allow_paid_fallback:
        print(
            "SOFASCORE VOTES APIFY FALLBACK: DISABLED FOR AUTOMATIC RUN",
            len(fallback_ids), "events",
        )
        return rows

    print("SOFASCORE VOTES APIFY FALLBACK:", len(fallback_ids), "events")
    batch_size = 5
    batches = []
    for start in range(0, len(fallback_ids), batch_size):
        batch = fallback_ids[start:start + batch_size]
        payload = {
            "eventIds": batch,
            "includeStatistics": False,
            "includeLineups": False,
            "includeIncidents": False,
            "includeShotmap": False,
            "includeGraph": False,
            "includeAveragePositions": False,
            "includeBestPlayers": False,
            "includeTeamStreaks": False,
            "includeVotes": True,
            "includeWinProbability": False,
            "includeManagers": False,
            "includeH2H": False,
            "includeOdds": False,
            "includeComments": False,
            "includeHeatmaps": False,
            "maxItems": len(batch),
        }
        batches.append(payload)
    rows.extend(apify_vote_batches(token, batches))
    return rows

def read_sofa_rows(sheet):
    """Read only the columns used by the SofaScore runner, in one Sheets request.

    The PINNACLE worksheet is wide; repeated get_all_values() reads previously
    exhausted the runner's 240s deadline before Apify vote batches could start.
    Preserve original 0-based column positions for the existing matching guards.
    """
    last = sheet.row_count
    ranges = [
        f"A1:D{last}", f"N1:N{last}", f"P1:P{last}",
        f"R1:R{last}", f"BY1:BY{last}",
    ]
    blocks = sheet.batch_get(ranges, value_render_option="FORMATTED_VALUE")
    starts_and_widths = [(0, 4), (13, 1), (15, 1), (17, 1), (76, 1)]
    height = max((len(block) for block in blocks), default=0)
    rows = [[""] * 77 for _ in range(height)]
    for block, (start, width) in zip(blocks, starts_and_widths):
        for row_index, values in enumerate(block):
            for offset, value in enumerate(values[:width]):
                rows[row_index][start + offset] = value
    print("SOFASCORE SLIM SHEET READ:", height, "rows", flush=True)
    return rows


def load_sofa_cache(book):
    try:
        cache_sheet = book.worksheet(CACHE_SHEET_NAME)
    except gspread.WorksheetNotFound:
        cache_sheet = book.add_worksheet(
            title=CACHE_SHEET_NAME, rows=2000, cols=7
        )
        cache_sheet.update(
            "A1:G1",
            [[
                "APINN EVENT ID", "SOFA EVENT ID", "HOME", "AWAY", "DATE",
                "FINAL 90 DONE", "FINAL 90 AT",
            ]],
            value_input_option="USER_ENTERED",
        )
        try:
            cache_sheet.hide()
        except Exception:
            pass

    cache = {}
    final_done = set()
    cache_rows = {}
    for row_number, row in enumerate(cache_sheet.get_all_values()[1:], start=2):
        if len(row) < 2:
            continue
        apinn_event_id = str(row[0] or "").strip()
        sofa_event_id = str(row[1] or "").strip()
        if not apinn_event_id or not sofa_event_id:
            continue
        try:
            cache[apinn_event_id] = int(float(sofa_event_id))
            cache_rows[apinn_event_id] = row_number
        except (TypeError, ValueError):
            continue
        final_flag = str(row[5] if len(row) > 5 else "").strip().upper()
        if final_flag == "DONE":
            final_done.add(apinn_event_id)
    return cache_sheet, cache, final_done, cache_rows


def append_sofa_cache(cache_sheet, rows):
    if not rows:
        return
    cache_sheet.append_rows(
        [
            [
                item["apinn_event_id"],
                item["sofa_event_id"],
                item["home"],
                item["away"],
                item.get("result_date") or item["kickoff"].date().isoformat(),
                "",
                "",
            ]
            for item in rows
        ],
        value_input_option="USER_ENTERED",
    )


def mark_final_done(cache_sheet, cache_rows, event_ids, now):
    updates = []
    stamp = now.strftime("%Y-%m-%d %H:%M")
    for event_id in event_ids:
        row_number = cache_rows.get(event_id)
        if not row_number:
            continue
        updates.append({
            "range": f"F{row_number}:G{row_number}",
            "values": [["DONE", stamp]],
        })
    if updates:
        cache_sheet.batch_update(updates, value_input_option="USER_ENTERED")


def run_one_off_result_catchup(book, sheet, rows, apify_token, now):
    cache_sheet = book.worksheet(CACHE_SHEET_NAME)

    # Keep historical repair markers separate so a new repair does not erase
    # the fact that the previous one completed.
    repairs = [
        ("H2", "RESULT CATCHUP 2026-09-24 DONE", "2026-09-24"),
        # 2026-09-25 entered manually; do not retry this historical catch-up.
    ]
    for cell, target_marker, date_str in repairs:
        marker = str(cache_sheet.acell(cell).value or "").strip()
        if marker == target_marker:
            continue

        print("SOFASCORE ONE-OFF RESULT CATCHUP:", date_str)
        try:
            update_results(
                book,
                sheet,
                rows,
                apify_token,
                now,
                result_dates=[date_str],
            )
        except Exception as exc:
            # Historical repair must never prevent today's SofaScore votes.
            # Leave the marker pending so it can be repaired on a later run.
            print(
                "SOFASCORE ONE-OFF RESULT CATCHUP ERROR:",
                date_str, safe_error(exc),
            )
            return False
        cache_sheet.update(
            f"{cell}:{cell}",
            [[target_marker]],
            value_input_option="USER_ENTERED",
        )
        if cell == "H2":
            cache_sheet.update(
                "H1",
                [["ONE-OFF STATUS"]],
                value_input_option="USER_ENTERED",
            )
        print("SOFASCORE ONE-OFF RESULT CATCHUP SAVED:", date_str)
        return True

    return False


def parse_sofa_start(item):
    raw = item.get("startTimeIso")
    if raw:
        try:
            return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            pass
    ts = item.get("startTimestamp")
    if ts:
        try:
            return datetime.fromtimestamp(float(ts), UTC_TZ)
        except (TypeError, ValueError, OSError):
            pass
    return None


def find_sofa_match(home, away, kickoff, fixtures):
    best, best_score = None, 0.0
    for item in fixtures:
        sofa_home = (item.get("homeTeam") or {}).get("name") or ""
        sofa_away = (item.get("awayTeam") or {}).get("name") or ""
        hs, aws = team_score(home, sofa_home), team_score(away, sofa_away)
        combined = (hs + aws) / 2
        if hs < 0.68 or aws < 0.68:
            continue
        sofa_start = parse_sofa_start(item)
        if sofa_start is not None:
            if sofa_start.tzinfo is None:
                sofa_start = sofa_start.replace(tzinfo=UTC_TZ)
            diff_minutes = abs(
                (sofa_start.astimezone(GREECE_TZ) - kickoff).total_seconds()
            ) / 60
            if diff_minutes > 120:
                continue
            combined += max(0.0, 0.05 - (diff_minutes / 2400))
        if combined > best_score:
            best_score, best = combined, item
    return best if best is not None and best_score >= 0.76 else None


def favorite_vote_metric(item, favorite_side):
    votes_root = item.get("votes") or item.get("fanVotes") or {}
    poll = votes_root.get("vote") or votes_root.get("votes") or votes_root

    def number(*keys):
        for key in keys:
            try:
                value = poll.get(key)
            except AttributeError:
                return 0
            if value is None:
                continue
            try:
                return int(float(value))
            except (TypeError, ValueError):
                continue
        return 0

    vote1 = number("vote1", "home", "homeVotes", "voteHome")
    votex = number("voteX", "draw", "drawVotes", "voteDraw")
    vote2 = number("vote2", "away", "awayVotes", "voteAway")
    total = vote1 + votex + vote2
    if total <= 0:
        return None
    favorite_votes = vote1 if favorite_side == "H" else vote2
    return {
        "favorite_pct": int((favorite_votes * 100 / total) + 0.5),
        "total_votes": total, "vote1": vote1, "voteX": votex, "vote2": vote2,
    }


def is_finished(item):
    status = item.get("status") or {}
    if isinstance(status, dict):
        status_type = str(status.get("type") or "").strip().lower()
        try:
            status_code = int(status.get("code") or 0)
        except (TypeError, ValueError):
            status_code = 0
        return status_type == "finished" or status_code == 100
    return str(status).strip().lower() == "finished"


def extract_score(value):
    if value is None:
        return None
    if isinstance(value, dict):
        for key in ("current", "display", "normaltime", "normalTime"):
            if value.get(key) is not None:
                try:
                    return int(float(value.get(key)))
                except (TypeError, ValueError):
                    pass
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def find_finished_match(home, away, fixtures):
    best, best_score = None, 0.0
    for item in fixtures:
        if not is_finished(item):
            continue
        sofa_home = (item.get("homeTeam") or {}).get("name") or ""
        sofa_away = (item.get("awayTeam") or {}).get("name") or ""
        hs, aws = team_score(home, sofa_home), team_score(away, sofa_away)
        if hs < 0.72 or aws < 0.72:
            continue
        combined = (hs + aws) / 2
        if combined > best_score:
            best_score, best = combined, item
    return best if best is not None and best_score >= 0.80 else None


def update_results(book, sheet, rows, apify_token, now, result_dates=None):
    print("SOFASCORE RESULTS: starting")
    pending = []
    for row_number, row in enumerate(rows, start=1):
        if row_number < 3:
            continue
        league = row[0] if len(row) > 0 else ""
        home = row[1] if len(row) > 1 else ""
        away = row[2] if len(row) > 2 else ""
        result = row[15] if len(row) > 15 else ""
        if not home or not away or str(result).strip():
            continue
        pending.append({
            "row": row_number,
            "league": league,
            "home": home,
            "away": away,
            "tournament_id": sheet_league_tournament_id(league),
            "national_match": is_national_sheet_league(league),
            "apinn_event_id": str(row[17] if len(row) > 17 else "").strip(),
        })

    if not pending:
        print("SOFASCORE RESULTS: no blank results to check")
        return

    if result_dates is None:
        if now.hour == 7:
            result_dates = [
                (now.date() - timedelta(days=1)).isoformat(),
                now.date().isoformat(),
            ]
        else:
            result_dates = [now.date().isoformat()]

    # Primary result source: SofaScore's own daily schedule JSON.
    # Render can occasionally receive 403s from SofaScore. In that case use
    # the existing Apify fixture actor as a bounded fallback instead of
    # leaving results permanently blank.
    fixture_pool = []
    direct_schedule_failed = False
    for date_str in result_dates:
        fixtures = []
        try:
            fixtures = fetch_sofa_schedule(date_str)
            print(
                "SOFASCORE DIRECT SCHEDULE:",
                date_str,
                "| events:", len(fixtures),
            )
        except Exception as exc:
            direct_schedule_failed = True
            print(
                "SOFASCORE DIRECT SCHEDULE ERROR:",
                date_str,
                safe_error(exc),
            )

        if not fixtures:
            # Cost guard: never launch a paid Apify Actor for result lookup.
            # Results can be filled manually while direct SofaScore is blocked.
            print(
                "SOFASCORE APIFY RESULT FALLBACK: DISABLED BY COST GUARD",
                date_str,
            )

        fixture_pool.extend(fixtures)

    # If direct SofaScore is blocked and the bounded Apify fallback also
    # returned nothing, stop this repair immediately. Do not spend minutes
    # retrying every cached event ID against the same blocked Render IP.
    if direct_schedule_failed and not fixture_pool:
        raise RuntimeError(
            "SofaScore schedule blocked and Apify result fallback returned no fixtures"
        )

    # Exact cached Sofa event IDs are a second independent matching path.
    # Restrict exact-event checks to the requested result date(s) so future
    # matches are not queried unnecessarily.
    cache_sheet, sofa_cache, _, _ = load_sofa_cache(book)
    target_dates = set(result_dates)
    cache_dates = {}
    for cache_row in cache_sheet.get_all_values()[1:]:
        if len(cache_row) < 5:
            continue
        apinn_id = str(cache_row[0] or "").strip()
        date_value = str(cache_row[4] or "").strip()
        if apinn_id and date_value:
            cache_dates[apinn_id] = date_value
    exact_cache = {}

    updates = []
    for item in pending:
        match = find_finished_match(
            item["home"], item["away"], fixture_pool
        )

        if match is None and not direct_schedule_failed:
            sofa_id = sofa_cache.get(item["apinn_event_id"])
            cache_date = cache_dates.get(item["apinn_event_id"])
            if sofa_id and cache_date in target_dates:
                key = str(sofa_id)
                if key not in exact_cache:
                    try:
                        exact_cache[key] = fetch_sofa_event(sofa_id)
                    except Exception as exc:
                        exact_cache[key] = None
                        print(
                            "SOFASCORE DIRECT EVENT ERROR:",
                            sofa_id,
                            safe_error(exc),
                        )
                direct_match = exact_cache.get(key)
                if direct_match and is_finished(direct_match):
                    match = direct_match

        if not match:
            print(
                "SOFASCORE RESULT NOT FINISHED/FOUND:",
                item["home"], "vs", item["away"],
            )
            continue

        home_score = extract_score(match.get("homeScore"))
        away_score = extract_score(match.get("awayScore"))
        if home_score is None or away_score is None:
            print(
                "SOFASCORE RESULT SCORE MISSING:",
                item["home"], "vs", item["away"],
            )
            continue

        result_text = f"{home_score}-{away_score}"
        updates.append({
            "range": f'P{item["row"]}',
            "values": [[result_text]],
        })
        print(
            "SOFASCORE RESULT WRITE:",
            item["home"], "vs", item["away"],
            "|", result_text,
        )

    if updates:
        sheet.batch_update(
            updates,
            value_input_option="USER_ENTERED",
        )
        print("SOFASCORE RESULTS UPDATED:", len(updates), "matches")
    else:
        print("SOFASCORE RESULTS: nothing to write")

def update_votes(
    sheet, rows, book, apify_token, apinn_key, now,
    only_blank=False, allow_fixture_lookup=True,
    minutes_window=None, mark_final=False,
    allow_paid_fallback=False, include_next_morning=False, report=None,
    reuse_recent_fixtures=False, retry_missing_only=False,
    snapshot_window_end=None,
):
    stats = report if report is not None else {}
    stats.update(eligible=0, matched=0, unmapped=0, unmatched=0,
                 missing_votes=0, preserved=0, wrote=0)
    snapshot_label = f"{now.hour:02d}:00"
    print("SOFASCORE SNAPSHOT:", snapshot_label)

    sheet_by_event = {}
    for row_number, row in enumerate(rows, start=1):
        if row_number < 3 or len(row) < 18:
            continue
        event_id = str(row[17]).strip()
        if not event_id:
            continue
        sofa_value = row[13] if len(row) > 13 else ""
        sheet_by_event[event_id] = {
            "row": row_number,
            "apinn_event_id": event_id,
            "home": row[1] if len(row) > 1 else "",
            "away": row[2] if len(row) > 2 else "",
            "favorite_side": row[3] if len(row) > 3 else "",
            "league": row[0] if len(row) > 0 else "",
            "sofa_value": sofa_value,
            "kickoff_iso": row[76] if len(row) > 76 else "",
        }

    if not sheet_by_event:
        print("SOFASCORE: no sheet events")
        return True

    # The odds collector has already saved teams, league and kickoff in BY.
    # Prefer those identities, especially when APINN is down. A blocking board
    # request previously wasted the small daily vote-collection window.
    board = []
    for item in sheet_by_event.values():
        if not item.get("kickoff_iso") or item.get("favorite_side") not in ("H", "A"):
            continue
        board.append({
            "event_id": item["apinn_event_id"],
            "runner_home": item["home"], "runner_away": item["away"],
            "league_name": item["league"], "starts": item["kickoff_iso"],
        })

    if not board:
        try:
            response = requests.get(
                APINN_BOARD_URL,
                headers={"X-API-Key": apinn_key},
                params={"sport_id": 29, "live": 0, "limit": 500},
                timeout=15,
            )
            response.raise_for_status()
            payload = response.json()
            if isinstance(payload, list):
                board = [m for m in payload if isinstance(m, dict)]
        except (requests.RequestException, ValueError, TypeError) as exc:
            print("SOFASCORE APINN BOARD UNAVAILABLE:", type(exc).__name__)

    candidates = []
    seen_candidate_rows = set()
    for match in board:
        event_id = str(match.get("event_id") or "").strip()
        sheet_item = sheet_by_event.get(event_id)
        if sheet_item is None:
            sheet_item = fallback_sheet_item(match, sheet_by_event.values())
        if not sheet_item:
            continue
        if sheet_item["row"] in seen_candidate_rows:
            continue
        starts = match.get("starts")
        if not starts:
            continue
        try:
            kickoff = datetime.fromisoformat(
                str(starts).replace("Z", "+00:00")
            ).astimezone(GREECE_TZ)
        except ValueError:
            continue
        if retry_missing_only:
            if str(sheet_item.get("sofa_value", "")).strip():
                continue
            if not (now + timedelta(minutes=5) < kickoff <= snapshot_window_end):
                continue
        elif include_next_morning:
            # The 12:30 Athens snapshot must also capture overnight fixtures
            # that start before the next day's snapshot, e.g. MLS/Argentina.
            if not (now < kickoff <= now + timedelta(hours=24)):
                continue
        elif kickoff.date() != now.date() or kickoff <= now:
            continue
        minutes_to_kickoff = (kickoff - now).total_seconds() / 60
        if minutes_window is not None:
            low, high = minutes_window
            if not (low <= minutes_to_kickoff <= high):
                continue
        seen_candidate_rows.add(sheet_item["row"])
        stats["eligible"] += 1
        tournament_id = sofa_tournament_id(
            match.get("league_id"), match.get("league_name")
        ) or sheet_league_tournament_id(sheet_item.get("league"))
        national_match = is_national_sheet_league(sheet_item.get("league"))
        if not tournament_id and not national_match:
            stats["unmapped"] += 1
            print(
                "SOFASCORE TOURNAMENT NOT MAPPED:",
                match.get("league_name"), match.get("league_id"),
            )
            continue
        candidates.append({
            **sheet_item,
            "kickoff": kickoff,
            "tournament_id": tournament_id,
            "national_match": national_match,
            "sofa_date": kickoff.astimezone(UTC_TZ).date().isoformat(),
            # GAS's 08:00 result worker selects yesterday's snapshot date.
            # Overnight fixtures belong to this daily batch, just as they do
            # when GAS creates the cache itself, rather than a day later.
            "result_date": now.date().isoformat() if include_next_morning else kickoff.date().isoformat(),
        })

    if not candidates:
        print("SOFASCORE: no upcoming matches for this snapshot")
        return stats["unmapped"] == 0

    cache_sheet, sofa_cache, final_done, cache_rows = load_sofa_cache(book)

    if mark_final:
        candidates = [
            item for item in candidates
            if item["apinn_event_id"] not in final_done
        ]
        if not candidates:
            print("SOFASCORE FINAL 90: no matches due")
            return True

    matched = []
    needs_lookup = []
    for item in candidates:
        cached_id = sofa_cache.get(item["apinn_event_id"])
        if cached_id:
            matched.append({**item, "sofa_event_id": cached_id})
            print(
                "SOFASCORE CACHE HIT:", item["home"], "vs", item["away"],
                "| sofa event:", cached_id,
            )
        else:
            needs_lookup.append(item)

    newly_cached = []
    if needs_lookup and allow_fixture_lookup:
        fixture_pool = []
        dates = sorted({item["sofa_date"] for item in needs_lookup})
        for date_str in dates:
            fixtures = []
            try:
                fixtures = fetch_sofa_schedule(date_str)
                print(
                    "SOFASCORE DIRECT FIXTURES:",
                    date_str,
                    "| events:", len(fixtures),
                )
            except Exception as exc:
                print(
                    "SOFASCORE DIRECT FIXTURES ERROR:",
                    date_str, safe_error(exc),
                )

            if not fixtures and allow_paid_fallback:
                date_items = [
                    item for item in needs_lookup
                    if item["sofa_date"] == date_str
                ]
                tournament_ids = {
                    item["tournament_id"]
                    for item in date_items
                    if item.get("tournament_id")
                }
                has_national = any(
                    item.get("national_match") for item in date_items
                )
                try:
                    if reuse_recent_fixtures:
                        fixtures = fetch_recent_fixture_run(apify_token, date_str, now)
                        # Reuse only a pool that contains every required identity.
                        # A recent unrelated Actor run cannot suppress discovery.
                        if not all(find_sofa_match(item["home"], item["away"], item["kickoff"], fixtures)
                                   for item in date_items):
                            fixtures = []
                    if fixtures:
                        print("SOFASCORE MANUAL FIXTURES: reused existing dataset, no new Actor")
                    elif has_national:
                        fixtures = fetch_all_fixtures(
                            apify_token, date_str,
                            timeout=75, attempts=1,
                        )
                    else:
                        fixtures = fetch_fixtures(
                            apify_token, date_str, tournament_ids,
                            timeout=75, attempts=1,
                        )
                    print(
                        "SOFASCORE APIFY FIXTURES FALLBACK:",
                        date_str,
                        "| events:", len(fixtures),
                    )
                except Exception as exc:
                    fixtures = []
                    print(
                        "SOFASCORE APIFY FIXTURES FALLBACK ERROR:",
                        date_str, safe_error(exc),
                    )
            elif not fixtures:
                print(
                    "SOFASCORE APIFY FIXTURES FALLBACK: DISABLED FOR AUTOMATIC RUN",
                    date_str,
                )

            fixture_pool.extend(fixtures)

        for item in needs_lookup:
            fixture = find_sofa_match(
                item["home"], item["away"], item["kickoff"], fixture_pool
            )
            if not fixture:
                print(
                    "SOFASCORE MATCH NOT FOUND:",
                    item["home"], "vs", item["away"],
                )
                continue
            sofa_event_id = fixture.get("id") or fixture.get("eventId")
            if not sofa_event_id:
                continue
            cached_item = {**item, "sofa_event_id": int(sofa_event_id)}
            matched.append(cached_item)
            newly_cached.append(cached_item)
            sofa_cache[item["apinn_event_id"]] = int(sofa_event_id)
            print(
                "SOFASCORE MATCH:",
                item["home"], "vs", item["away"],
                "| sofa event:", sofa_event_id,
            )

        append_sofa_cache(cache_sheet, newly_cached)
        if newly_cached:
            print("SOFASCORE CACHE SAVED:", len(newly_cached), "matches")
            # Normal vote snapshots only need the IDs already held in memory.
            # Re-reading the cache here used to consume another ~minute.
            if mark_final:
                cache_sheet, sofa_cache, final_done, cache_rows = load_sofa_cache(book)
    elif needs_lookup:
        print(
            "SOFASCORE CACHE MISS:",
            len(needs_lookup),
            "matches skipped until a full fixture lookup",
        )

    if not matched:
        stats["unmatched"] = len(candidates)
        print("SOFASCORE: no matched events")
        return False

    stats["matched"] = len(matched)
    stats["unmatched"] = len(candidates) - len(matched)

    # A manually filled N still needs a SofaScore identity for the independent
    # result worker. Keep it in the fixture/cache phase, but never request or
    # overwrite its vote snapshot when this run only fills blanks.
    vote_matches = [
        item for item in matched
        if not only_blank or not str(item.get("sofa_value", "")).strip()
    ]
    stats["preserved"] = len(matched) - len(vote_matches)
    if not vote_matches:
        print("SOFASCORE: result cache ready; existing votes preserved")
        return not (stats["unmapped"] or stats["unmatched"])

    vote_rows = fetch_votes(
        apify_token,
        [item["sofa_event_id"] for item in vote_matches],
        allow_paid_fallback=allow_paid_fallback,
    )
    votes_by_event = {
        str(item.get("eventId")): item
        for item in vote_rows if item.get("eventId") is not None
    }

    # A person may fill N while the Actor is running. Recheck both the stable
    # identity and blank-cell guard immediately before constructing writes.
    write_rows = read_sofa_rows(sheet)
    updates = []
    final_completed = []
    newly_preserved = 0
    for item in vote_matches:
        index = item["row"] - 1
        current = write_rows[index] if index < len(write_rows) else []
        if (len(current) < 18 or str(current[17]).strip() != item["apinn_event_id"]
                or current[1:4] != [item["home"], item["away"], item["favorite_side"]]):
            print("SOFASCORE WRITE TARGET CHANGED:", item["apinn_event_id"])
            continue
        if only_blank and str(current[13] or "").strip():
            newly_preserved += 1
            continue
        if retry_missing_only and item["kickoff"] <= datetime.now(GREECE_TZ) + timedelta(minutes=5):
            print("SOFASCORE RETRY SKIPPED NEAR KICKOFF:", item["home"], "vs", item["away"])
            continue
        vote_item = votes_by_event.get(str(item["sofa_event_id"]))
        if not vote_item:
            print("SOFASCORE VOTES NOT RETURNED:", item["home"], "vs", item["away"])
            continue
        metric = favorite_vote_metric(vote_item, item["favorite_side"])
        if not metric:
            print("SOFASCORE NO 1X2 VOTES:", item["home"], "vs", item["away"])
            continue
        updates.append({
            "range": f'N{item["row"]}',
            "values": [[metric["favorite_pct"]]],
        })
        if mark_final:
            final_completed.append(item["apinn_event_id"])
        print(
            f"SOFASCORE WRITE {snapshot_label}:",
            item["home"], "vs", item["away"],
            "| fav side:", item["favorite_side"],
            "| vote 1/X/2:", metric["vote1"], metric["voteX"], metric["vote2"],
            "| total:", metric["total_votes"],
            "| favorite %:", metric["favorite_pct"],
        )

    if updates:
        sheet.batch_update(updates, value_input_option="USER_ENTERED")
        print("SOFASCORE SHEET UPDATED:", len(updates), "matches")
        if mark_final and final_completed:
            mark_final_done(
                cache_sheet, cache_rows, final_completed, now
            )
            print(
                "SOFASCORE FINAL 90 SAVED:",
                len(final_completed),
                "matches",
            )
    else:
        print("SOFASCORE: nothing to write")

    stats["wrote"] = len(updates)
    stats["preserved"] += newly_preserved
    stats["missing_votes"] = len(vote_matches) - len(updates) - newly_preserved
    print("SOFASCORE SNAPSHOT COVERAGE:", sofa_snapshot_summary(stats), flush=True)
    return not (stats["unmapped"] or stats["unmatched"] or stats["missing_votes"])


def sofa_snapshot_summary(stats):
    missing = stats["unmapped"] + stats["unmatched"] + stats["missing_votes"]
    if not stats["eligible"]:
        status = "NO MATCHES"
    elif missing:
        status = "PARTIAL" if stats["wrote"] or stats["preserved"] else "NO DATA"
    else:
        status = "DONE"
    return (f"{status} | wrote={stats['wrote']} | matched={stats['matched']}/{stats['eligible']}"
            f" | unmapped={stats['unmapped']} | unmatched={stats['unmatched']}"
            f" | votes_missing={stats['missing_votes']} | preserved={stats['preserved']}")


def manual_full_sofa_run():
    """One-shot full SofaScore refresh, ignoring normal snapshot time gates."""
    try:
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    except Exception:
        pass
    print("SOFASCORE MANUAL FULL RUN START", flush=True)
    global RUNNER_DEADLINE
    RUNNER_DEADLINE = time.monotonic() + RUNNER_HARD_TIMEOUT_SECONDS
    if hasattr(signal, "SIGALRM"):
        signal.signal(signal.SIGALRM, _runner_timeout_handler)
        signal.alarm(RUNNER_HARD_TIMEOUT_SECONDS)

    apify_token = os.environ.get("APIFY_TOKEN", "").strip()
    apinn_key = os.environ.get("APINN_API_KEY", "").strip()
    if not apify_token or not apinn_key:
        print("SOFASCORE MANUAL FULL RUN: required token missing")
        return

    now = datetime.now(GREECE_TZ)
    creds = Credentials.from_service_account_file(GOOGLE_CREDS, scopes=SCOPES)
    gc = gspread.authorize(creds)
    book = gc.open_by_key(SHEET_KEY)
    sheet = book.worksheet(SHEET_NAME)
    rows = read_sofa_rows(sheet)

    report = {}
    update_votes(
        sheet, rows, book, apify_token, apinn_key, now,
        only_blank=True,
        allow_fixture_lookup=True,
        allow_paid_fallback=True,
        include_next_morning=True,
        report=report,
        reuse_recent_fixtures=True,
    )
    print("SOFASCORE MANUAL FULL RUN COMPLETE |", sofa_snapshot_summary(report), flush=True)


def consume_manual_full_request(control, sheet, rows, book, apify_token, apinn_key, now):
    """Run one full SofaScore refresh when ALERT STATS!M2 is armed.

    The request is consumed BEFORE any paid/provider work starts so a failed
    run cannot repeat automatically on the next 10-minute cron.
    """
    raw = str(control.acell("M2").value or "").strip().upper()
    if raw not in {"TRUE", "RUN", "1", "YES"}:
        return False

    stamp = now.strftime("%Y-%m-%d %H:%M")
    # Disarm first: this makes the manual run strictly one-shot.
    control.update(
        "M2:M3",
        [["FALSE"], [f"RUNNING {stamp}"]],
        value_input_option="USER_ENTERED",
    )
    print("SOFASCORE MANUAL FULL REQUEST: CONSUMED", stamp, flush=True)

    if not apinn_key:
        control.update(
            "M3",
            [[f"FAILED {stamp} - APINN_API_KEY missing"]],
            value_input_option="USER_ENTERED",
        )
        print("SOFASCORE MANUAL FULL RUN: APINN_API_KEY missing", flush=True)
        return True

    try:
        report = {}
        update_votes(
            sheet, rows, book, apify_token, apinn_key, now,
            only_blank=True,
            allow_fixture_lookup=True,
            allow_paid_fallback=True,
            include_next_morning=True,
            report=report,
            reuse_recent_fixtures=True,
        )
        end_stamp = datetime.now(GREECE_TZ).strftime("%Y-%m-%d %H:%M")
        control.update(
            "M3",
            [[f"{end_stamp} | {sofa_snapshot_summary(report)}"]],
            value_input_option="USER_ENTERED",
        )
        print("SOFASCORE MANUAL FULL RUN COMPLETE |", sofa_snapshot_summary(report), flush=True)
    except Exception as exc:
        end_stamp = datetime.now(GREECE_TZ).strftime("%Y-%m-%d %H:%M")
        control.update(
            "M3",
            [[f"FAILED {end_stamp}"]],
            value_input_option="USER_ENTERED",
        )
        print("SOFASCORE MANUAL FULL RUN ERROR:", safe_error(exc), flush=True)
    return True


def sofa_block_until(control):
    raw = str(control.acell("N2").value or "").strip()
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(raw)
        if value.tzinfo is None:
            value = value.replace(tzinfo=GREECE_TZ)
        return value.astimezone(GREECE_TZ)
    except ValueError:
        return None


def save_sofa_block(control, now):
    until = now + timedelta(hours=SOFA_BLOCK_HOURS)
    control.update(
        "N1:N2",
        [["SOFA BLOCK UNTIL"], [until.isoformat(timespec="minutes")]],
        value_input_option="USER_ENTERED",
    )
    print("SOFASCORE CIRCUIT BREAKER SET UNTIL:", until.isoformat(timespec="minutes"))
    return until


def run_daily_paid_sofa_snapshot(control, sheet, rows, book, apify_token, apinn_key, now):
    """Daily SofaScore 12:30 Athens snapshot through existing paid Apify account.

    The existing Render job runs every ten minutes and reaches this runner after
    main.py. Execute only once each calendar day, use a small bounded random
    delay in the 12:25-12:35 window, and allow a 12:40 catch-up if earlier cron
    processing ran late. P3 is an independent owner/status marker; GAS owns P2.
    A partial/failed daily run permits one bounded catch-up for blank votes.
    RETRY is recorded before any paid work and never repeated that day.
    """
    initial_window = now.hour == 12 and 25 <= now.minute <= 45
    retry_window = now.replace(hour=12, minute=45, second=0, microsecond=0) <= now <= now.replace(hour=15, minute=45, second=0, microsecond=0)
    if not (initial_window or retry_window):
        return False

    day = now.date().isoformat()
    marker_prefix = f"RENDER SOFA {day} |"
    marker = str(control.acell("P3").value or "").strip()
    retry = False
    if marker.startswith(marker_prefix):
        previous_status = marker[len(marker_prefix):].strip().split(" |", 1)[0].strip()
        if retry_window and previous_status in {"PARTIAL", "NO DATA", "ERROR"}:
            retry = True
        else:
            print("SOFASCORE DAILY RENDER ALREADY ATTEMPTED:", marker, flush=True)
            return True
    elif not initial_window:
        return False

    if retry:
        marker_prefix += " RETRY |"
        print("SOFASCORE DAILY RETRY: missing votes only, one attempt", flush=True)

    if not apinn_key or not apify_token:
        reason = "APINN_API_KEY missing" if not apinn_key else "APIFY_TOKEN missing"
        control.update(
            range_name="P3", values=[[f"{marker_prefix} ERROR | {reason}"]],
            value_input_option="RAW",
        )
        print("SOFASCORE DAILY RENDER ERROR:", reason, flush=True)
        return True

    # Mark first, so the following ten-minute crons cannot make paid retries.
    control.update(
        range_name="P3",
        values=[[f"{marker_prefix} RUNNING | {now.strftime('%H:%M:%S')}"]],
        value_input_option="RAW",
    )
    print("SOFASCORE DAILY RENDER START:", day, flush=True)
    try:
        # A small genuine random delay, always bounded to preserve the runner's
        # 240-second hard timeout. This is not an anti-block guarantee.
        cutoff = now.replace(hour=12, minute=34, second=30, microsecond=0)
        seconds_left = max(0, int((cutoff - now).total_seconds()))
        max_delay = min(65, seconds_left)
        delay = random.SystemRandom().randint(0, max_delay)
        print("SOFASCORE DAILY RENDER RANDOM DELAY:", delay, "seconds", flush=True)
        if delay:
            time.sleep(delay)

        # Refresh after the delay; never replace already filled/manual N values.
        fresh_rows = rows if retry else read_sofa_rows(sheet)
        before = {
            str(row[17]).strip(): str(row[13] if len(row) > 13 else "").strip()
            for row in fresh_rows[2:]
            if len(row) > 17 and str(row[17]).strip()
        }
        report = {}
        update_votes(
            sheet, fresh_rows, book, apify_token, apinn_key,
            datetime.now(GREECE_TZ),
            only_blank=True,
            allow_fixture_lookup=True,
            allow_paid_fallback=True,
            include_next_morning=True,
            report=report,
            reuse_recent_fixtures=retry,
            retry_missing_only=retry,
            snapshot_window_end=now.replace(hour=12, minute=30, second=0, microsecond=0) + timedelta(days=1),
        )
        after_rows = read_sofa_rows(sheet)
        new_count = sum(
            1 for row in after_rows[2:]
            if len(row) > 17
            and str(row[17]).strip() in before
            and not before[str(row[17]).strip()]
            and len(row) > 13 and str(row[13]).strip()
        )
        summary = sofa_snapshot_summary(report)
        stamp = datetime.now(GREECE_TZ).strftime("%H:%M")
        control.update(
            range_name="P3",
            values=[[f"{marker_prefix} {summary} | {stamp} | verified_new={new_count}"]],
            value_input_option="RAW",
        )
        print("SOFASCORE DAILY RENDER COMPLETE:",
              summary, "| verified_new:", new_count, flush=True)
    except Exception as exc:
        stamp = datetime.now(GREECE_TZ).strftime("%H:%M")
        control.update(
            range_name="P3",
            values=[[f"{marker_prefix} ERROR | {stamp} | {safe_error(exc)}"]],
            value_input_option="RAW",
        )
        print("SOFASCORE DAILY RENDER EXCEPTION:", safe_error(exc), flush=True)
    return True


def main():
    try:
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    except Exception:
        pass

    print("SOFASCORE RUNNER START", flush=True)
    global RUNNER_DEADLINE
    RUNNER_DEADLINE = time.monotonic() + RUNNER_HARD_TIMEOUT_SECONDS
    if hasattr(signal, "SIGALRM"):
        signal.signal(signal.SIGALRM, _runner_timeout_handler)
        signal.alarm(RUNNER_HARD_TIMEOUT_SECONDS)

    apify_token = os.environ.get("APIFY_TOKEN", "").strip()
    if not apify_token:
        print("SOFASCORE: APIFY_TOKEN missing - skipped")
        return

    now = datetime.now(GREECE_TZ)

    creds = Credentials.from_service_account_file(GOOGLE_CREDS, scopes=SCOPES)
    gc = gspread.authorize(creds)
    book = gc.open_by_key(SHEET_KEY)
    sheet = book.worksheet(SHEET_NAME)
    rows = read_sofa_rows(sheet)
    control = book.worksheet("ALERT STATS")

    apinn_key = os.environ.get("APINN_API_KEY", "").strip()

    # Manual one-shot FULL SOFA request from ALERT STATS!M2.
    # It takes priority over normal time windows and auto-disarms immediately.
    if consume_manual_full_request(
        control, sheet, rows, book, apify_token, apinn_key, now
    ):
        return

    blocked_until = sofa_block_until(control)
    if blocked_until and now < blocked_until:
        print(
            "SOFASCORE CIRCUIT BREAKER ACTIVE UNTIL:",
            blocked_until.isoformat(timespec="minutes"),
        )
        return

    # Google Apps Script retains result updates (column P); do not touch them.
    print("SOFASCORE AUTO RESULTS: DISABLED ON RENDER | owner=GOOGLE_APPS_SCRIPT")

    # The proven Apify fallback now owns the 12:30 daily N snapshots.
    # It only fills blanks and records its own attempt in ALERT STATS!P3,
    # leaving the older Google Apps Script worker's P2 untouched.
    if run_daily_paid_sofa_snapshot(
        control, sheet, rows, book, apify_token, apinn_key, now
    ):
        return

    if not apinn_key:
        print("SOFASCORE: APINN_API_KEY missing - vote snapshot skipped")
        return

    print("SOFASCORE DAILY VOTES: 12:30 | ONE BOUNDED MISSING-VOTES RETRY | PAID APIFY BACKUP")

    # Automatic 90-minute SofaScore refresh remains disabled.

    # Historical repair is deliberately last so it can never delay today's
    # 12:30 snapshot.
    run_one_off_result_catchup(
        book, sheet, rows, apify_token, now
    )


if __name__ == "__main__":
    try:
        if "--full" in sys.argv:
            manual_full_sofa_run()
        else:
            main()
    except Exception as exc:
        print("SOFASCORE ERROR:", safe_error(exc), flush=True)
    finally:
        if hasattr(signal, "SIGALRM"):
            signal.alarm(0)



