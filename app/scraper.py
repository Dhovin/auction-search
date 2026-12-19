"""Equip-Bid client and normalizers for the unified equip-bid.com Aeritech JSON API."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any, Optional

import httpx
from bs4 import BeautifulSoup

from app import config

logger = logging.getLogger("equipbid.scraper")

DEFAULT_PAGE_LIMIT = 45
_CST_TZ = timezone(timedelta(hours=-6))
_SLABS_TTL_SECONDS = 3600.0
_SHIPPING_CACHE_TTL_SECONDS = 1800.0

DEFAULT_BID_INCREMENT_SLABS: list[tuple[float, float]] = [
    (19.0, 1.0),
    (49.0, 2.0),
    (99.0, 5.0),
    (249.0, 10.0),
    (999.0, 25.0),
    (2499.0, 50.0),
    (4999.0, 100.0),
    (9999.0, 250.0),
    (24999.0, 500.0),
    (float("inf"), 1000.0),
]

_SLABS_CACHE: Optional[tuple[float, list[tuple[float, float]]]] = None
_AUCTION_SHIPPING_CACHE: dict[str, tuple[float, str]] = {}

_ITEM_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:equip-bid|ebauction)\.com/item(?:/closed)?/(?:[^\s/?#]*-)?(\d+)(?=$|[^\w-])"
    r"|(?:https?://)?(?:www\.)?(?:equip-bid|ebauction)\.com/item\?(?:[^\s#]*&)?(?:itemId|id)=(\d+)(?=$|[^\w-])",
    re.IGNORECASE,
)

_SORT_FIELD_TO_ITEM_SORT: dict[str, int] = {
    "close": 2,
    "bidhigh": 6,
    "bidlow": 7,
    "title": 1,
}

_SORT_FIELD_TO_AUCTION_SORT: dict[str, int] = {
    "end": 2,
    "published": 1,
}


class LegacyItemError(ValueError):
    """Raised when attempting to refresh a retired legacy auction/lot-format item."""


def _api_headers() -> dict[str, str]:
    return {
        "User-Agent": config.USER_AGENT,
        "Accept": "application/json",
        "Origin": config.EQUIPBID_BASE_URL,
        "Referer": f"{config.EQUIPBID_BASE_URL}/",
    }


def parse_api_utc(raw: Optional[str]) -> Optional[str]:
    """Parse an Aeritech API timestamp (UTC, typically without trailing Z) into ISO UTC."""
    text = (raw or "").strip()
    if not text:
        return None
    normalized = text
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def format_closing_display(closing_at_iso: Optional[str]) -> str:
    """Format a normalized UTC ISO timestamp into readable Central Time display."""
    if not closing_at_iso:
        return ""
    try:
        dt = datetime.strptime(closing_at_iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return ""
    local_dt = dt.astimezone(_CST_TZ)
    return local_dt.strftime("%m/%d/%Y %I:%M %p CST").replace(" 0", " ", 1)


def format_time_remaining(
    closing_at_iso: Optional[str], now_utc: Optional[datetime] = None
) -> str:
    """Format countdown string (e.g. '2d 4h 15m') from UTC closing timestamp."""
    if not closing_at_iso:
        return ""
    try:
        closing_dt = datetime.strptime(closing_at_iso, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return ""
    now = now_utc or datetime.now(timezone.utc)
    seconds = int((closing_dt - now).total_seconds())
    if seconds <= 0:
        return "Closed"
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours:02d}h {minutes:02d}m"
    if hours > 0:
        return f"{hours}h {minutes:02d}m"
    if minutes > 0:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def calculate_bid_prices(
    bid_amount: Any,
    bid_count: Any,
    slabs: Optional[list[tuple[float, float]]] = None,
) -> tuple[float, Optional[float]]:
    """Compute (current_bid, next_required_bid) from API bidAmount, bidCount, and increment slabs."""
    try:
        amount = float(bid_amount or 0.0)
    except (TypeError, ValueError):
        amount = 0.0
    try:
        count = int(bid_count or 0)
    except (TypeError, ValueError):
        count = 0

    if count <= 0:
        opening = amount if amount > 0 else 1.0
        return 0.0, opening

    active_slabs = slabs or DEFAULT_BID_INCREMENT_SLABS
    increment = active_slabs[-1][1] if active_slabs else 1.0
    for high_price, inc in active_slabs:
        if amount <= high_price:
            increment = inc
            break
    return amount, round(amount + increment, 2)


def classify_shipping_policy(shipping_html: Optional[str]) -> str:
    """Classify freeform auction shipping HTML policy into standard Equip-Bid shipping labels."""
    if not shipping_html:
        return ""
    text = BeautifulSoup(shipping_html, "html.parser").get_text(" ", strip=True)
    text = re.sub(r"\s+", " ", text).strip().lower()
    if not text or text in {"shipping", "n/a", "none"}:
        return ""

    # Conditional phrasing (e.g. "unless", "depends") takes precedence over positive/negative markers.
    conditional_markers = (
        "unless",
        "depends",
        "select items",
        "certain items",
        "varies",
        "by request",
        "upon request",
    )
    if any(marker in text for marker in conditional_markers):
        return "Shipping Depends Upon Item"

    negative_markers = (
        "no shipping",
        "not available",
        "unavailable",
        "do not ship",
        "does not ship",
        "won't ship",
        "will not ship",
        "pickup only",
        "local pickup only",
        "no delivery",
    )
    if any(marker in text for marker in negative_markers):
        return "No Shipping"

    positive_markers = (
        "shipping is available",
        "shipping available",
        "nationwide shipping",
        "will ship",
        "we ship",
        "can ship",
        "willing to ship",
        "shipping request",
        "shipping offered",
        "shipping provided",
    )
    if any(marker in text for marker in positive_markers):
        return "Shipping Available"

    return ""


def has_shipping_available(
    shipping_info: Optional[str], *, allow_depends: bool = False
) -> bool:
    """Return True if an item or auction advertises shipping availability."""
    text = (shipping_info or "").strip().lower()
    if not text or "no shipping" in text:
        return False
    if "shipping available" in text:
        return True
    if allow_depends and "shipping depends" in text:
        return True
    return False


def _split_csv_terms(raw: str) -> list[str]:
    return [term.strip().lower() for term in (raw or "").split(",") if term.strip()]


@lru_cache(maxsize=256)
def _compile_regex(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


def _matches_must_include(searchable: str, raw_filter: str, *, use_regex: bool) -> bool:
    cleaned = (raw_filter or "").strip()
    if not cleaned:
        return True
    if use_regex:
        try:
            return _compile_regex(cleaned).search(searchable) is not None
        except re.error as exc:
            logger.warning("Invalid must_include regex %r: %s", cleaned, exc)
            return False
    terms = _split_csv_terms(cleaned)
    if not terms:
        return True
    searchable_lower = searchable.lower()
    return any(term in searchable_lower for term in terms)


def _matches_exclude(title: str, raw_filter: str, *, use_regex: bool) -> bool:
    cleaned = (raw_filter or "").strip()
    if not cleaned:
        return False
    if use_regex:
        try:
            return _compile_regex(cleaned).search(title) is not None
        except re.error as exc:
            logger.warning("Invalid exclude regex %r: %s", cleaned, exc)
            return False
    terms = _split_csv_terms(cleaned)
    if not terms:
        return False
    title_lower = title.lower()
    return any(term in title_lower for term in terms)


def filter_lot_item(item: dict[str, Any], search_config: dict[str, Any]) -> bool:
    """Apply saved-search local filters (must_include, exclude_words, global_exclude_words, min_bid, max_bid)."""
    title = item.get("title") or ""
    searchable = f"{title} {item.get('category') or ''}"
    use_regex = bool(search_config.get("use_regex", False))

    if not _matches_must_include(
        searchable, search_config.get("must_include", ""), use_regex=use_regex
    ):
        return False

    if _matches_exclude(
        title, search_config.get("exclude_words", ""), use_regex=use_regex
    ):
        return False

    if _matches_exclude(
        title,
        search_config.get("global_exclude_words", ""),
        use_regex=bool(search_config.get("global_exclude_use_regex", False)),
    ):
        return False

    bid = float(item.get("current_bid") or 0.0)
    min_bid = search_config.get("min_bid")
    if min_bid is not None and bid < float(min_bid):
        return False

    max_bid = search_config.get("max_bid")
    if max_bid is not None and bid > float(max_bid):
        return False

    return True


def extract_item_ids_from_url(url_or_text: str) -> list[str]:
    """Extract deduplicated Equip-Bid item IDs from equip-bid.com (or old ebauction.com) item URLs."""
    results: list[str] = []
    seen: set[str] = set()
    for match in _ITEM_URL_RE.finditer(url_or_text or ""):
        item_id = match.group(1) or match.group(2)
        if item_id and item_id not in seen:
            seen.add(item_id)
            results.append(item_id)
    return results


async def get_bid_increment_slabs(client: httpx.AsyncClient) -> list[tuple[float, float]]:
    """Fetch and cache bid increment slabs from Aeritech API, falling back to static defaults."""
    global _SLABS_CACHE
    now = time.monotonic()
    if _SLABS_CACHE is not None and (now - _SLABS_CACHE[0]) < _SLABS_TTL_SECONDS:
        return _SLABS_CACHE[1]

    try:
        resp = await client.get(f"{config.EQUIPBID_API_BASE_URL}/master/getBidIncrementSlabs")
        resp.raise_for_status()
        payload = resp.json()
        raw_slabs = payload.get("data") or []
        parsed: list[tuple[float, float]] = []
        for row in raw_slabs:
            inc = float(row.get("incrementAmount") or 0.0)
            high = row.get("highPrice")
            high_val = float("inf") if high is None else float(high)
            if inc > 0:
                parsed.append((high_val, inc))
        if parsed:
            parsed.sort(key=lambda pair: pair[0])
            _SLABS_CACHE = (now, parsed)
            return parsed
    except Exception as exc:
        logger.debug("Using fallback bid increment slabs after API error: %s", exc)

    return DEFAULT_BID_INCREMENT_SLABS


async def fetch_auction_shipping_map(
    client: httpx.AsyncClient, auction_ids: list[str]
) -> dict[str, str]:
    """Fetch and cache auction shipping classifications for a list of auction IDs."""
    now = time.monotonic()
    result: dict[str, str] = {}
    to_fetch: list[str] = []
    seen: set[str] = set()

    for raw_id in auction_ids:
        aid = str(raw_id or "").strip()
        if not aid or aid in seen:
            continue
        seen.add(aid)
        cached = _AUCTION_SHIPPING_CACHE.get(aid)
        if cached is not None and (now - cached[0]) < _SHIPPING_CACHE_TTL_SECONDS:
            result[aid] = cached[1]
        else:
            to_fetch.append(aid)

    if not to_fetch:
        return result

    sem = asyncio.Semaphore(6)

    async def _fetch_one(aid: str) -> tuple[str, str]:
        async with sem:
            try:
                resp = await client.get(
                    f"{config.EQUIPBID_API_BASE_URL}/auctionPublic/getAuctionDetails",
                    params={"auctionId": aid},
                )
                resp.raise_for_status()
                data = (resp.json() or {}).get("data") or {}
                classified = classify_shipping_policy(data.get("shipping"))
                return aid, classified
            except Exception as exc:
                logger.debug("Failed fetching shipping details for auction %s: %s", aid, exc)
                return aid, ""

    fetched = await asyncio.gather(*(_fetch_one(aid) for aid in to_fetch))
    fetched_at = time.monotonic()
    for aid, policy in fetched:
        _AUCTION_SHIPPING_CACHE[aid] = (fetched_at, policy)
        result[aid] = policy

    return result


def _first_image_url(image_list: Any) -> str:
    if isinstance(image_list, list) and image_list:
        first = image_list[0]
        if isinstance(first, dict):
            return str(first.get("imageThumbnailUrl") or first.get("imageUrl") or "").strip()
    return ""


def normalize_item(
    raw: dict[str, Any],
    *,
    shipping_info: str = "",
    slabs: Optional[list[tuple[float, float]]] = None,
    now_utc: Optional[datetime] = None,
) -> dict[str, Any]:
    """Normalize an Aeritech item object into the application's standard lot schema."""
    item_id = str(raw["id"])
    auction_id = str(raw.get("auctionId") or "")
    item_number = raw.get("itemNumber")
    lot_number = str(item_number) if item_number is not None else item_id
    slug = (raw.get("slug") or "").strip()
    url = (
        f"{config.EQUIPBID_BASE_URL}/item/{slug}"
        if slug
        else f"{config.EQUIPBID_BASE_URL}/item/{item_id}"
    )

    city = (raw.get("auctionLocationSettingCity") or "").strip()
    state = (
        raw.get("auctionLocationSettingStateShortName")
        or raw.get("auctionLocationSettingState")
        or ""
    ).strip()
    location = ", ".join(part for part in (city, state) if part)

    parent_cat = (raw.get("parentName") or "").strip()
    child_cat = (raw.get("categoryName") or "").strip()
    if parent_cat and child_cat and parent_cat.lower() != child_cat.lower():
        category = f"{parent_cat} > {child_cat}"
    else:
        category = child_cat or parent_cat

    closing_at = parse_api_utc(raw.get("closesAt"))
    closing_time_raw = format_closing_display(closing_at)
    time_remaining_raw = format_time_remaining(closing_at, now_utc=now_utc)
    current_bid, next_required_bid = calculate_bid_prices(
        raw.get("bidAmount"), raw.get("bidCount"), slabs=slabs
    )

    return {
        "lot_key": f"eb:{item_id}",
        "source": "equipbid",
        "auction_id": auction_id,
        "lot_number": lot_number,
        "internal_lot_id": item_id,
        "title": (raw.get("title") or "").strip() or f"Item #{lot_number}",
        "url": url,
        "image_url": _first_image_url(raw.get("imageUrlList")),
        "current_bid": current_bid,
        "next_required_bid": next_required_bid,
        "high_bidder": "",
        "auction_title": (raw.get("auctionTitle") or "").strip(),
        "affiliate": (raw.get("sellerCompanyName") or "").strip(),
        "location": location,
        "category": category,
        "shipping_info": shipping_info,
        "closing_time_raw": closing_time_raw,
        "closing_at": closing_at,
        "time_remaining_raw": time_remaining_raw,
    }


def normalize_auction(
    raw: dict[str, Any],
    *,
    shipping_info: str = "",
    now_utc: Optional[datetime] = None,
) -> dict[str, Any]:
    """Normalize an Aeritech auction object into the application's standard live-auction schema."""
    auction_id = str(raw["id"])
    slug = (raw.get("slug") or "").strip()
    url = (
        f"{config.EQUIPBID_BASE_URL}/auction/{slug}"
        if slug
        else f"{config.EQUIPBID_BASE_URL}/auction/{auction_id}"
    )

    city = (raw.get("city") or "").strip()
    state = (raw.get("state") or "").strip()
    location = ", ".join(part for part in (city, state) if part)

    item_count = raw.get("itemCount")
    item_count_text = f"{item_count} Items" if item_count is not None else ""

    closing_at = parse_api_utc(raw.get("closesAt"))
    closing_time_raw = format_closing_display(closing_at)
    countdown = format_time_remaining(closing_at, now_utc=now_utc)

    sample_images: list[str] = []
    for entry in (raw.get("imageUrlList") or [])[:4]:
        if isinstance(entry, dict):
            src = str(entry.get("imageThumbnailUrl") or entry.get("imageUrl") or "").strip()
            if src:
                sample_images.append(src)

    return {
        "auction_id": auction_id,
        "source": "equipbid",
        "title": (raw.get("title") or "").strip() or f"Auction #{auction_id}",
        "url": url,
        "affiliate": (raw.get("sellerCompanyName") or "").strip(),
        "logo_url": (raw.get("sellerImageUrl") or "").strip(),
        "location": location,
        "shipping_info": shipping_info,
        "item_count_text": item_count_text,
        "closing_time_raw": closing_time_raw,
        "closing_at": closing_at,
        "countdown": countdown,
        "status": (raw.get("statusName") or "Active").strip(),
        "sample_images": sample_images,
    }


def _clean_auction_id(auction_id: str) -> Optional[str]:
    cleaned = (auction_id or "").strip()
    if not cleaned:
        return ""
    if cleaned.lower().startswith("eb:"):
        cleaned = cleaned[3:].strip()
    elif cleaned.lower().startswith(("equipbid:", "legacy:")):
        return None
    if cleaned and not cleaned.isdigit():
        return None
    return cleaned


def _build_item_query_params(
    *,
    keywords: str,
    page: int,
    zip_code: str,
    distance_radius: int,
    min_bid: Optional[float],
    max_bid: Optional[float],
    auction_id: str,
    sort_field: str,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "type": 1,
        "page": page,
        "pageLimit": DEFAULT_PAGE_LIMIT,
    }
    if (keywords or "").strip():
        params["searchText"] = keywords.strip()
    if auction_id:
        params["auctionId"] = auction_id
    if distance_radius > 0 and (zip_code or "").strip():
        params["distance.zipCode"] = zip_code.strip()
        params["distance.radius"] = int(distance_radius)
    if min_bid is not None and float(min_bid) > 0:
        params["bidPrice.min"] = float(min_bid)
    if max_bid is not None:
        params["bidPrice.max"] = float(max_bid)
    sort_code = _SORT_FIELD_TO_ITEM_SORT.get(sort_field)
    if sort_code is not None:
        params["sorting"] = sort_code
    return params


async def _fetch_item_pages(
    client: httpx.AsyncClient,
    *,
    keywords: str,
    max_pages: int,
    zip_code: str,
    distance_radius: int,
    min_bid: Optional[float],
    max_bid: Optional[float],
    auction_id: str,
    sort_field: str,
) -> list[dict[str, Any]]:
    raw_items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    page_limit = max(1, max_pages)

    for page in range(1, page_limit + 1):
        params = _build_item_query_params(
            keywords=keywords,
            page=page,
            zip_code=zip_code,
            distance_radius=distance_radius,
            min_bid=min_bid,
            max_bid=max_bid,
            auction_id=auction_id,
            sort_field=sort_field,
        )
        resp = await client.get(
            f"{config.EQUIPBID_API_BASE_URL}/itemPublic/getItems", params=params
        )
        resp.raise_for_status()
        payload = resp.json() or {}
        page_rows = payload.get("data") or []
        if not page_rows:
            break

        new_on_page = 0
        for row in page_rows:
            rid = str(row.get("id") or "")
            if rid and rid not in seen_ids:
                seen_ids.add(rid)
                raw_items.append(row)
                new_on_page += 1

        total_rows = payload.get("totalRowsCount")
        if (
            new_on_page == 0
            or len(page_rows) < DEFAULT_PAGE_LIMIT
            or (total_rows is not None and len(seen_ids) >= int(total_rows))
        ):
            break

    return raw_items


async def scrape_search_lots(
    keywords: str,
    zip_code: str = "",
    distance_radius: int = -1,
    min_bid: Optional[float] = None,
    max_bid: Optional[float] = None,
    auction_id: str = "",
    sort_field: str = "close",
    max_pages: int = 2,
    include_shippable_out_of_range: bool = True,
) -> list[dict[str, Any]]:
    """Search active lots on equip-bid.com via Aeritech's public getItems endpoint."""
    cleaned_auc_id = _clean_auction_id(auction_id)
    if cleaned_auc_id is None:
        return []

    async with httpx.AsyncClient(
        headers=_api_headers(),
        timeout=config.REQUEST_TIMEOUT_SECONDS,
        follow_redirects=True,
    ) as client:
        slabs = await get_bid_increment_slabs(client)
        primary_raw = await _fetch_item_pages(
            client,
            keywords=keywords,
            max_pages=max_pages,
            zip_code=zip_code,
            distance_radius=distance_radius,
            min_bid=min_bid,
            max_bid=max_bid,
            auction_id=cleaned_auc_id,
            sort_field=sort_field,
        )

        has_radius_filter = (
            distance_radius > 0
            and bool((zip_code or "").strip())
            and not cleaned_auc_id
        )
        all_distance_raw: list[dict[str, Any]] = []
        if include_shippable_out_of_range and has_radius_filter:
            all_distance_raw = await _fetch_item_pages(
                client,
                keywords=keywords,
                max_pages=max_pages,
                zip_code="",
                distance_radius=-1,
                min_bid=min_bid,
                max_bid=max_bid,
                auction_id=cleaned_auc_id,
                sort_field=sort_field,
            )

        auction_ids = [
            str(r.get("auctionId") or "")
            for r in (*primary_raw, *all_distance_raw)
            if r.get("auctionId")
        ]
        shipping_map = await fetch_auction_shipping_map(client, auction_ids)

        results: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        now_utc = datetime.now(timezone.utc)

        for row in primary_raw:
            aid = str(row.get("auctionId") or "")
            item = normalize_item(
                row,
                shipping_info=shipping_map.get(aid, ""),
                slabs=slabs,
                now_utc=now_utc,
            )
            if item["lot_key"] not in seen_keys:
                seen_keys.add(item["lot_key"])
                results.append(item)

        if all_distance_raw:
            for row in all_distance_raw:
                aid = str(row.get("auctionId") or "")
                ship_info = shipping_map.get(aid, "")
                if not has_shipping_available(ship_info):
                    continue
                item = normalize_item(
                    row,
                    shipping_info=ship_info,
                    slabs=slabs,
                    now_utc=now_utc,
                )
                if item["lot_key"] not in seen_keys:
                    seen_keys.add(item["lot_key"])
                    item["out_of_range_shippable"] = True
                    results.append(item)

        return results


async def _fetch_auction_pages(
    client: httpx.AsyncClient,
    *,
    zip_code: str,
    distance_radius: int,
    sort_field: str,
    max_pages: int = 5,
) -> list[dict[str, Any]]:
    raw_auctions: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    sort_code = _SORT_FIELD_TO_AUCTION_SORT.get(sort_field, 2)

    for page in range(1, max_pages + 1):
        params: dict[str, Any] = {
            "type": 1,
            "page": page,
            "pageLimit": DEFAULT_PAGE_LIMIT,
            "sorting": sort_code,
        }
        if distance_radius > 0 and (zip_code or "").strip():
            params["distance.zipCode"] = zip_code.strip()
            params["distance.radius"] = int(distance_radius)

        resp = await client.get(
            f"{config.EQUIPBID_API_BASE_URL}/auctionPublic/getAuctions", params=params
        )
        resp.raise_for_status()
        payload = resp.json() or {}
        page_rows = payload.get("data") or []
        if not page_rows:
            break

        new_on_page = 0
        for row in page_rows:
            aid = str(row.get("id") or "")
            if aid and aid not in seen_ids:
                seen_ids.add(aid)
                raw_auctions.append(row)
                new_on_page += 1

        total_rows = payload.get("totalRowsCount")
        if (
            new_on_page == 0
            or len(page_rows) < DEFAULT_PAGE_LIMIT
            or (total_rows is not None and len(seen_ids) >= int(total_rows))
        ):
            break

    return raw_auctions


async def scrape_live_auctions(
    zip_code: str = "",
    distance_radius: int = -1,
    sort_field: str = "end",
    include_shippable_out_of_range: bool = True,
) -> list[dict[str, Any]]:
    """Fetch active auctions from equip-bid.com with shipping classification."""
    async with httpx.AsyncClient(
        headers=_api_headers(),
        timeout=config.REQUEST_TIMEOUT_SECONDS,
        follow_redirects=True,
    ) as client:
        primary_raw = await _fetch_auction_pages(
            client,
            zip_code=zip_code,
            distance_radius=distance_radius,
            sort_field=sort_field,
        )
        all_distance_raw: list[dict[str, Any]] = []
        has_radius_filter = distance_radius > 0 and bool((zip_code or "").strip())
        if include_shippable_out_of_range and has_radius_filter:
            all_distance_raw = await _fetch_auction_pages(
                client,
                zip_code="",
                distance_radius=-1,
                sort_field=sort_field,
            )

        auction_ids = [
            str(r.get("id") or "") for r in (*primary_raw, *all_distance_raw) if r.get("id")
        ]
        shipping_map = await fetch_auction_shipping_map(client, auction_ids)

        auctions: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        now_utc = datetime.now(timezone.utc)

        for row in primary_raw:
            aid = str(row.get("id") or "")
            if aid in seen_ids:
                continue
            seen_ids.add(aid)
            auctions.append(
                normalize_auction(
                    row,
                    shipping_info=shipping_map.get(aid, ""),
                    now_utc=now_utc,
                )
            )

        if all_distance_raw:
            for row in all_distance_raw:
                aid = str(row.get("id") or "")
                if not aid or aid in seen_ids:
                    continue
                ship_info = shipping_map.get(aid, "")
                if has_shipping_available(ship_info, allow_depends=True):
                    seen_ids.add(aid)
                    auc = normalize_auction(
                        row,
                        shipping_info=ship_info,
                        now_utc=now_utc,
                    )
                    auc["out_of_range_shippable"] = True
                    auctions.append(auc)

        return auctions


async def scrape_single_lot(item_id: str) -> dict[str, Any]:
    """Fetch and normalize a single equip-bid.com item (active type=1, fallback closed type=2)."""
    cleaned_id = str(item_id or "").strip()
    if cleaned_id.lower().startswith("eb:"):
        cleaned_id = cleaned_id[3:].strip()

    async with httpx.AsyncClient(
        headers=_api_headers(),
        timeout=config.REQUEST_TIMEOUT_SECONDS,
        follow_redirects=True,
    ) as client:
        slabs = await get_bid_increment_slabs(client)
        item_data: Optional[dict[str, Any]] = None
        for item_type in (1, 2):
            resp = await client.get(
                f"{config.EQUIPBID_API_BASE_URL}/itemPublic/getItemDetails",
                params={"itemId": cleaned_id, "type": item_type},
            )
            resp.raise_for_status()
            payload = resp.json() or {}
            if payload.get("succeeded") and payload.get("data"):
                item_data = payload["data"]
                break

        if not item_data:
            raise ValueError(f"Could not locate Equip-Bid item {cleaned_id}")

        aid = str(item_data.get("auctionId") or "")
        shipping_map = await fetch_auction_shipping_map(client, [aid] if aid else [])
        return normalize_item(
            item_data,
            shipping_info=shipping_map.get(aid, ""),
            slabs=slabs,
        )


def extract_tracked_item_id(item: dict[str, Any]) -> Optional[str]:
    """Resolve an Aeritech item ID from a stored lot, returning None for retired legacy lots."""
    lot_key = str(item.get("lot_key") or "").strip()
    if lot_key.lower().startswith("eb:"):
        candidate = lot_key[3:].strip()
        if candidate.isdigit():
            return candidate
    extracted = extract_item_ids_from_url(str(item.get("url") or ""))
    if extracted:
        return extracted[0]
    return None


async def scrape_tracked_lot(item: dict[str, Any]) -> dict[str, Any]:
    """Refresh a tracked item via the Aeritech API, rejecting retired legacy-format lots."""
    item_id = extract_tracked_item_id(item)
    if not item_id:
        raise LegacyItemError(
            f"Legacy Equip-Bid item {item.get('lot_key')} is no longer supported on equip-bid.com"
        )
    return await scrape_single_lot(item_id)
