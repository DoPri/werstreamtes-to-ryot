import argparse
import csv
import datetime
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import requests
from bs4 import BeautifulSoup

TMDB_API_URL = os.getenv("TMDB_API_URL", "https://api.themoviedb.org/3")


def _now_iso_utc() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


def _err(msg: str) -> None:
    print(msg, file=sys.stderr)


def _get_env_or_exit(name: str) -> str:
    v = os.getenv(name)
    if not v:
        _err(f"Error: missing required environment variable: {name}")
        sys.exit(1)
    return v


def get_imdb_id_from_page(url: str) -> str | None:
    try:
        r = requests.get(url, timeout=15)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        a = soup.find("a", href=lambda h: h and "imdb.com/title/" in h)  # pyright: ignore
        if not a:
            return None
        href = a.get("href", "")  # pyright: ignore
        if not href or "/title/" not in href:  # pyright: ignore
            return None
        tid = href.split("/title/")[1].split("/")[0].strip()  # pyright: ignore
        return tid or None
    except requests.RequestException as e:
        _err(f"Warning: could not fetch {url}: {e}")
        return None


def tmdb_find_by_imdb(imdb_id: str, tmdb_token: str) -> dict[str, Any] | None:
    url = f"{TMDB_API_URL}/find/{imdb_id}"
    params = {"external_source": "imdb_id"}
    headers = {"accept": "application/json", "Authorization": f"Bearer {tmdb_token}"}
    try:
        r = requests.get(url, params=params, headers=headers, timeout=20)
        r.raise_for_status()
        data = r.json()
        if data.get("movie_results"):
            return {"lot": "movie", "tmdb_id": int(data["movie_results"][0]["id"])}
        if data.get("tv_results"):
            return {"lot": "show", "tmdb_id": int(data["tv_results"][0]["id"])}
        return None
    except requests.RequestException as e:
        _err(f"Warning: TMDB find failed for {imdb_id}: {e}")
        return None


def tmdb_get_show_details(tmdb_id: int, tmdb_token: str) -> dict[str, Any] | None:
    url = f"{TMDB_API_URL}/tv/{tmdb_id}"
    headers = {"accept": "application/json", "Authorization": f"Bearer {tmdb_token}"}
    try:
        r = requests.get(url, headers=headers, timeout=25)
        r.raise_for_status()
        return r.json()
    except requests.RequestException as e:
        _err(f"Warning: TMDB show details failed for {tmdb_id}: {e}")
        return None


def gql_request(endpoint: str, token: str, query: str, variables: dict[str, Any]) -> dict[str, Any]:
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    try:
        r = requests.post(endpoint, headers=headers, json={"query": query, "variables": variables}, timeout=40)
        r.raise_for_status()
        data = r.json()
        if isinstance(data, dict) and data.get("errors"):
            _err(f"GraphQL errors: {json.dumps(data['errors'])}")
        return data
    except requests.RequestException as e:
        _err(f"Error: GraphQL request failed: {e}")
        return {}


def gql_get_collections(endpoint: str, token: str) -> dict[str, dict[str, Any]]:
    query = """
    query GetUserCollections {
      userCollectionsList {
        response {
          id
          name
        }
        cacheId
      }
    }
    """
    data = gql_request(endpoint, token, query, {})
    resp = ((data.get("data") or {}).get("userCollectionsList") or {}).get("response") or []
    by_name: dict[str, dict[str, Any]] = {}
    for item in resp:
        cid = item.get("id")
        name = item.get("name")
        if isinstance(cid, str) and isinstance(name, str):
            by_name[name] = {"id": cid, "name": name}
    return by_name


def build_seen_entry_movie(ts: str) -> dict[str, Any]:
    return {
        "ended_on": ts,
    }


def build_seen_entry_episode(season: int, episode: int, ts: str) -> dict[str, Any]:
    return {
        "ended_on": ts,
        "show_episode_number": episode,
        "show_season_number": season,
    }


def to_media_lot(lot: str) -> str:
    return "movie" if lot.lower() == "movie" else "show"


def process_row(row: dict[str, str], tmdb_token: str, seen_mode: bool) -> dict[str, Any] | None:
    link = row.get("Link") or ""
    title = row.get("Title") or "N/A"

    _err(f"Processing '{title}'")

    imdb_id = get_imdb_id_from_page(link)
    if not imdb_id:
        _err(f"Skipping '{title}': no IMDb ID found")
        return None

    tmdb = tmdb_find_by_imdb(imdb_id, tmdb_token)
    if not tmdb:
        _err(f"Skipping '{title}': no TMDB mapping for {imdb_id}")
        return None

    lot = to_media_lot(tmdb["lot"])
    tmdb_id = str(tmdb["tmdb_id"])
    item: dict[str, Any] = {
        "identifier": tmdb_id,
        "lot": lot,
        "seen_history": [],
        "source": "tmdb",
        "source_id": tmdb_id,
        "collections": [],
        "reviews": [],
    }

    if seen_mode:
        ts = _now_iso_utc()
        if lot == "movie":
            item["seen_history"].append(build_seen_entry_movie(ts))
        else:
            details = tmdb_get_show_details(int(tmdb_id), tmdb_token)
            episodes_added = 0
            if details and "seasons" in details:
                for s in details["seasons"]:
                    sn = s.get("season_number")
                    ec = s.get("episode_count", 0)
                    if isinstance(sn, int) and sn != 0 and ec > 0:
                        for ep in range(1, ec + 1):
                            item["seen_history"].append(build_seen_entry_episode(sn, ep, ts))
                            episodes_added += 1
            if episodes_added == 0:
                _err(f"Warning: no episodes enumerated for '{title}'")
    return item


def main() -> None:
    parser = argparse.ArgumentParser(description="werstreamt.es 2 Ryot")
    parser.add_argument("csv_file", help="Path to the werstreamt.es CSV file")
    parser.add_argument("--seen", action=argparse.BooleanOptionalAction, help="Mark items as seen and add to 'Completed' (default: Watchlist only)")
    parser.add_argument("--threads", type=int, default=1, help="Concurrent workers (default: 1)")
    args = parser.parse_args()

    if args.threads < 1:
        _err("Error: --threads must be >= 1")
        sys.exit(1)

    tmdb_token = _get_env_or_exit("TMDB_API_KEY")
    gql_endpoint = _get_env_or_exit("RYOT_API_URL")
    ryot_token = _get_env_or_exit("RYOT_API_TOKEN")

    try:
        with open(args.csv_file, "r", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
    except FileNotFoundError:
        _err(f"Error: file not found: {args.csv_file}")
        sys.exit(1)

    # Only read collections via GraphQL
    collections = gql_get_collections(gql_endpoint, ryot_token)
    if "Watchlist" not in collections or "Completed" not in collections:
        _err("Error: required collections 'Watchlist' and 'Completed' not found.")
        sys.exit(1)

    seen_mode = bool(args.seen)
    target_collection_name = "Completed" if seen_mode else "Watchlist"

    processed: list[dict[str, Any]] = []
    if args.threads == 1:
        for row in rows:
            res = process_row(row, tmdb_token, seen_mode)
            if res:
                processed.append(res)
    else:
        with ThreadPoolExecutor(max_workers=args.threads) as ex:
            futs = {ex.submit(process_row, row, tmdb_token, seen_mode): row for row in rows}
            for fut in as_completed(futs):
                try:
                    res = fut.result()
                    if res:
                        processed.append(res)
                except Exception as e:
                    _err(f"Warning: worker error on '{(futs[fut] or {}).get('Title', 'N/A')}': {e}")

    if not processed:
        _err("Nothing to import.")
        sys.exit(0)

    # ImportOrExportMetadataItem array
    export_json: dict[str, Any] = {
        "metadata": [],
    }

    now = _now_iso_utc()
    for it in processed:
        collection_ref = {
            "collection_id": collections[target_collection_name]["id"],
            "collection_name": target_collection_name,
            "created_on": now,
            "creator_user_id": "",
            "information": None,
            "last_updated_on": now,
        }
        it["collections"].append(collection_ref)
        export_json["metadata"].append(it)

    print(json.dumps(export_json, indent=2))


if __name__ == "__main__":
    main()
