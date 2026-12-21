#!/usr/bin/env python3
"""무신사 유즈드(MUSINSA USED) 상품 수 모니터링, 관심 브랜드 신상 감지 및 텔레그램 알림 스크립트.

외부 라이브러리 없이 Python 3.10+ 표준 라이브러리만으로 동작합니다.
로컬 상시 실행(--loop), 1회 실행(--once, GitHub Actions/작업 스케줄러용),
관심 브랜드 수동 스캔(--scan-brands), 텔레그램 연동 테스트(--test-notify)를 지원합니다.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

KST = timezone(timedelta(hours=9))

API_URL = "https://api.musinsa.com/api2/dp/v2/plp/goods"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
THUMB_DATE_RE = re.compile(r"/goods_img/(\d{8})/")


@dataclass
class Config:
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    category_code: str = "109"
    gender_filter: str = "A"  # A: 전체, M: 남성, F: 여성
    increase_threshold: int = 50
    window_minutes: int = 60
    cooldown_minutes: int = 30
    check_interval_minutes: int = 10
    preview_items: int = 3
    data_dir: Path = Path("data")
    site_dir: Path = Path("site")
    dashboard_max_points: int = 2000
    brands_file: Path = Path("brands.json")
    brand_monitor_all_groups: bool = True
    brand_scan_lookback_days: int = 14
    brand_scan_max_pages: int = 10
    brand_chunk_size: int = 20
    brand_dashboard_max_drops: int = 2000
    dashboard_url: str = ""


@dataclass
class MonitorState:
    last_count: int | None = None
    last_checked_at: str | None = None
    baseline_count: int | None = None
    baseline_at: str | None = None
    last_alert_at: str | None = None
    last_alert_count: int | None = None


@dataclass
class BrandEntry:
    code: str
    name: str
    group_name: str
    group_id: str


@dataclass
class BrandSeenState:
    initialized: bool = False
    last_scan_at: str | None = None
    seen_goods_nos: list[int] = field(default_factory=list)
    recent_drops: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class FetchResult:
    total_count: int
    latest_items: list[dict[str, Any]]
    checked_at: datetime


@dataclass
class CheckOutcome:
    current_count: int
    previous_count: int | None
    instant_delta: int
    window_delta: int
    should_alert: bool
    reason: str
    new_state: MonitorState


@dataclass
class BrandScanResult:
    scanned_count: int
    new_items: list[dict[str, Any]]
    initialized_now: bool
    pages_fetched: int


def load_dotenv(env_path: Path = Path(".env")) -> None:
    """간단한 .env 파일 로더 (이미 설정된 환경변수는 덮어쓰지 않음)."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        print(f"[경고] 환경변수 {name}={raw!r} 는 정수가 아니므로 기본값 {default}를 사용합니다.", file=sys.stderr)
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "y", "on"}


def _default_dashboard_url() -> str:
    explicit = os.environ.get("DASHBOARD_URL", "").strip()
    if explicit:
        return explicit.rstrip("/") + "/"
    gh_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if "/" in gh_repo:
        owner, repo = gh_repo.split("/", 1)
        return f"https://{owner}.github.io/{repo}/"
    return ""


def load_config(args: argparse.Namespace) -> Config:
    load_dotenv()
    return Config(
        telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
        category_code=os.environ.get("CATEGORY_CODE", "109").strip() or "109",
        gender_filter=os.environ.get("GENDER_FILTER", "A").strip().upper() or "A",
        increase_threshold=(
            args.threshold
            if args.threshold is not None
            else _env_int("INCREASE_THRESHOLD", 50)
        ),
        window_minutes=_env_int("WINDOW_MINUTES", 60),
        cooldown_minutes=_env_int("COOLDOWN_MINUTES", 30),
        check_interval_minutes=(
            args.interval
            if args.interval is not None
            else _env_int("CHECK_INTERVAL_MINUTES", 10)
        ),
        preview_items=_env_int("PREVIEW_ITEMS", 3),
        data_dir=Path(os.environ.get("DATA_DIR", "data")),
        site_dir=Path(os.environ.get("SITE_DIR", "site")),
        dashboard_max_points=_env_int("DASHBOARD_MAX_POINTS", 2000),
        brands_file=Path(os.environ.get("BRANDS_FILE", "brands.json")),
        brand_monitor_all_groups=_env_bool("BRAND_MONITOR_ALL_GROUPS", True),
        brand_scan_lookback_days=_env_int("BRAND_SCAN_LOOKBACK_DAYS", 14),
        brand_scan_max_pages=_env_int("BRAND_SCAN_MAX_PAGES", 10),
        brand_chunk_size=_env_int("BRAND_CHUNK_SIZE", 20),
        brand_dashboard_max_drops=_env_int("BRAND_DASHBOARD_MAX_DROPS", 2000),
        dashboard_url=_default_dashboard_url(),
    )


def _http_get_json(url: str, referer: str, timeout: int = 15, retries: int = 3) -> dict[str, Any]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Referer": referer,
    }
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, ValueError, json.JSONDecodeError) as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(2 * attempt)
    raise RuntimeError(f"무신사 API 조회 실패 ({retries}회 시도): {last_error}")


def fetch_musinsa_used(config: Config, timeout: int = 15, retries: int = 3) -> FetchResult:
    """무신사 유즈드 API에서 총 상품 수와 최신 상품 목록을 조회합니다."""
    size = max(1, config.preview_items)
    params = urllib.parse.urlencode(
        {
            "gf": config.gender_filter,
            "category": config.category_code,
            "caller": "CATEGORY",
            "sortCode": "NEW",
            "size": str(size),
        }
    )
    url = f"{API_URL}?{params}"
    referer = f"https://www.musinsa.com/category/{config.category_code}/goods?gf={config.gender_filter}"
    payload = _http_get_json(url, referer=referer, timeout=timeout, retries=retries)
    data = payload.get("data") or {}
    pagination = data.get("pagination") or {}
    total_count = int(pagination["totalCount"])
    items = data.get("list") or []
    return FetchResult(
        total_count=total_count,
        latest_items=items[: config.preview_items],
        checked_at=datetime.now(KST),
    )


def load_brand_groups(
    brands_file: Path,
    include_disabled_groups: bool = True,
) -> tuple[list[BrandEntry], list[dict[str, Any]]]:
    """brands.json(groups 구조)에서 모니터링할 브랜드 목록과 그룹 요약 정보를 로드합니다."""
    if not brands_file.is_file():
        return [], []
    try:
        raw = json.loads(brands_file.read_text(encoding="utf-8"))
    except (ValueError, json.JSONDecodeError, OSError) as exc:
        print(f"[경고] {brands_file} 파싱 실패: {exc}", file=sys.stderr)
        return [], []

    entries: list[BrandEntry] = []
    group_summaries: list[dict[str, Any]] = []
    seen_codes: set[str] = set()

    for grp in raw.get("groups") or []:
        if not include_disabled_groups and not grp.get("enabled", True):
            continue
        grp_name = str(grp.get("name") or "기타")
        grp_id = str(grp.get("id") or grp_name)
        grp_count = 0
        for b in grp.get("brands") or []:
            if not b.get("enabled", True):
                continue
            code = str(b.get("code") or "").strip()
            if not code or code in seen_codes:
                continue
            seen_codes.add(code)
            name = str(b.get("name") or b.get("nameEn") or code)
            entries.append(BrandEntry(code=code, name=name, group_name=grp_name, group_id=grp_id))
            grp_count += 1
        if grp_count > 0:
            group_summaries.append({"id": grp_id, "name": grp_name, "count": grp_count})

    return entries, group_summaries


def extract_thumbnail_date(thumbnail_url: str) -> str | None:
    """썸네일 URL에서 입고/촬영 날짜(YYYYMMDD)를 추출합니다."""
    match = THUMB_DATE_RE.search(thumbnail_url or "")
    return match.group(1) if match else None


def normalize_brand_item(
    raw_item: dict[str, Any],
    brand_map: dict[str, BrandEntry],
    found_at_iso: str,
) -> dict[str, Any]:
    brand_code = str(raw_item.get("brand") or "").strip()
    entry = brand_map.get(brand_code)
    price = raw_item.get("price")
    normal_price = raw_item.get("normalPrice")
    sale_rate = raw_item.get("saleRate")
    thumb = str(raw_item.get("thumbnail") or "")
    return {
        "goodsNo": int(raw_item["goodsNo"]),
        "group": entry.group_name if entry else "기타",
        "brand": brand_code,
        "brandName": str(raw_item.get("brandName") or (entry.name if entry else brand_code)),
        "name": str(raw_item.get("goodsName") or ""),
        "price": int(price) if isinstance(price, (int, float)) else None,
        "normalPrice": int(normal_price) if isinstance(normal_price, (int, float)) else None,
        "saleRate": int(sale_rate) if isinstance(sale_rate, (int, float)) else 0,
        "grade": str(raw_item.get("usedConditionGrade") or ""),
        "category": str(raw_item.get("displayCategoryDepth2Name") or ""),
        "gender": str(raw_item.get("displayGenderText") or ""),
        "url": str(raw_item.get("goodsLinkUrl") or f"https://www.musinsa.com/products/{raw_item['goodsNo']}"),
        "thumbnail": thumb,
        "imageDate": extract_thumbnail_date(thumb),
        "foundAt": found_at_iso,
    }


def load_brand_seen_state(path: Path) -> BrandSeenState:
    if not path.is_file():
        return BrandSeenState()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return BrandSeenState(
            initialized=bool(raw.get("initialized", False)),
            last_scan_at=raw.get("last_scan_at"),
            seen_goods_nos=[int(x) for x in (raw.get("seen_goods_nos") or [])],
            recent_drops=list(raw.get("recent_drops") or []),
        )
    except (ValueError, json.JSONDecodeError, OSError):
        return BrandSeenState()


def save_brand_seen_state(path: Path, state: BrandSeenState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(asdict(state), ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )


def diff_brand_items(
    scanned_items: list[dict[str, Any]],
    brand_state: BrandSeenState,
    now_iso: str,
    max_seen: int = 50000,
    max_recent_drops: int = 2000,
    coming_soon_ids: set[int] | None = None,
) -> tuple[list[dict[str, Any]], BrandSeenState, bool]:
    """스캔된 관심 브랜드 상품 목록과 기존 seen 집합을 비교해 새 상품만 추출합니다.

    - goodsNo 차집합 비교를 사용하므로, 최신순 중간에 뒤늦게 끼어든 상품도 빠짐없이 잡아냅니다.
    - 같은 그룹의 최신순 목록에서 이미 본 상품보다 아래에 등장한 새 상품은 `inserted=True`(중간 끼어듦)로 표시합니다.
    - `coming_soon_ids`가 주어지면 신규 및 기존 recent_drops의 `comingSoon` 상태를 최신으로 반영합니다.
    """
    seen_set = set(brand_state.seen_goods_nos)
    initialized_now = not brand_state.initialized

    deduped: dict[int, dict[str, Any]] = {}
    passed_seen_by_group: dict[str, bool] = {}

    for item in scanned_items:
        gno = int(item["goodsNo"])
        grp = str(item.get("group") or "기타")
        if gno in seen_set:
            passed_seen_by_group[grp] = True
            if gno not in deduped:
                deduped[gno] = item
            continue

        if gno not in deduped:
            tagged = dict(item)
            tagged["inserted"] = (not initialized_now) and passed_seen_by_group.get(grp, False)
            if coming_soon_ids is not None:
                tagged["comingSoon"] = gno in coming_soon_ids
            deduped[gno] = tagged

    if initialized_now:
        new_items: list[dict[str, Any]] = []
    else:
        new_items = [item for gno, item in deduped.items() if gno not in seen_set]
        new_items.sort(key=lambda x: x["goodsNo"], reverse=True)

    merged_seen = sorted(seen_set | set(deduped.keys()), reverse=True)[:max_seen]

    existing_by_no: dict[int, dict[str, Any]] = {}
    for d in brand_state.recent_drops:
        if "goodsNo" not in d:
            continue
        gno = int(d["goodsNo"])
        copied = dict(d)
        if coming_soon_ids is not None:
            copied["comingSoon"] = gno in coming_soon_ids
        existing_by_no[gno] = copied

    for item in reversed(new_items):
        existing_by_no[int(item["goodsNo"])] = item
    # 새로 발견된 상품을 맨 위로 유지 (foundAt 내림차순, 같으면 goodsNo 내림차순)
    merged_drops = sorted(
        existing_by_no.values(),
        key=lambda x: (str(x.get("foundAt") or ""), int(x.get("goodsNo") or 0)),
        reverse=True,
    )[:max_recent_drops]

    new_state = BrandSeenState(
        initialized=True,
        last_scan_at=now_iso,
        seen_goods_nos=merged_seen,
        recent_drops=merged_drops,
    )
    return new_items, new_state, initialized_now


def fetch_coming_soon_ids(
    config: Config,
    chunks: list[list[BrandEntry]],
    referer: str,
) -> tuple[set[int], int]:
    """관심 브랜드 청크에서 현재 판매예정(isComingSoon=true)인 상품 번호 집합을 조회합니다."""
    coming_ids: set[int] = set()
    pages_fetched = 0

    for chunk in chunks:
        codes_param = ",".join(b.code for b in chunk)
        params = urllib.parse.urlencode(
            {
                "gf": config.gender_filter,
                "category": config.category_code,
                "caller": "CATEGORY",
                "sortCode": "NEW",
                "isComingSoon": "true",
                "size": "100",
                "brand": codes_param,
                "page": "1",
            }
        )
        page_url = f"{API_URL}?{params}"

        for page in range(1, max(1, config.brand_scan_max_pages) + 1):
            payload = _http_get_json(page_url, referer=referer)
            pages_fetched += 1
            data = payload.get("data") or {}
            items = data.get("list") or []
            pagination = data.get("pagination") or {}

            if not items:
                break

            for raw_item in items:
                if "goodsNo" in raw_item:
                    coming_ids.add(int(raw_item["goodsNo"]))

            has_next = bool(pagination.get("hasNext"))
            next_base = pagination.get("nextPageUrl")
            if not has_next or not next_base or page >= config.brand_scan_max_pages:
                break

            sep = "&" if "?" in next_base else "?"
            page_url = f"{next_base}{sep}page={page + 1}"
            time.sleep(0.2)

    return coming_ids, pages_fetched


def scan_brands(
    config: Config,
    brands: list[BrandEntry],
    brand_state: BrandSeenState,
    now: datetime,
) -> tuple[BrandScanResult, BrandSeenState]:
    """관심 브랜드들을 그룹 단위로 나눠 최근 N일치 구간을 빠짐없이 스캔합니다."""
    now_iso = now.isoformat(timespec="seconds")
    cutoff_date = (now - timedelta(days=max(1, config.brand_scan_lookback_days))).strftime("%Y%m%d")
    brand_map = {b.code: b for b in brands}
    referer = f"https://www.musinsa.com/category/{config.category_code}/goods?gf={config.gender_filter}"

    # 대형 브랜드 그룹(유니클로, 무신사 등)이 소규모 그룹을 밀어내지 않도록 그룹별로 분리 후 청킹
    by_group: dict[str, list[BrandEntry]] = defaultdict(list)
    for b in brands:
        by_group[b.group_id].append(b)

    chunk_size = max(1, config.brand_chunk_size)
    chunks: list[list[BrandEntry]] = []
    for grp_brands in by_group.values():
        for i in range(0, len(grp_brands), chunk_size):
            chunks.append(grp_brands[i : i + chunk_size])

    scanned_items: list[dict[str, Any]] = []
    pages_fetched = 0

    for chunk in chunks:
        codes_param = ",".join(b.code for b in chunk)
        params = urllib.parse.urlencode(
            {
                "gf": config.gender_filter,
                "category": config.category_code,
                "caller": "CATEGORY",
                "sortCode": "NEW",
                "size": "100",
                "brand": codes_param,
                "page": "1",
            }
        )
        page_url = f"{API_URL}?{params}"

        for page in range(1, max(1, config.brand_scan_max_pages) + 1):
            payload = _http_get_json(page_url, referer=referer)
            pages_fetched += 1
            data = payload.get("data") or {}
            items = data.get("list") or []
            pagination = data.get("pagination") or {}

            if not items:
                break

            page_dates: list[str] = []
            for raw_item in items:
                if raw_item.get("isSoldOut"):
                    continue
                norm = normalize_brand_item(raw_item, brand_map, now_iso)
                scanned_items.append(norm)
                if norm["imageDate"]:
                    page_dates.append(norm["imageDate"])

            # 이 페이지의 모든 상품 이미지 날짜가 lookback 기준일보다 오래되면 중단
            if page_dates and max(page_dates) < cutoff_date:
                break

            has_next = bool(pagination.get("hasNext"))
            next_base = pagination.get("nextPageUrl")
            if not has_next or not next_base or page >= config.brand_scan_max_pages:
                break

            sep = "&" if "?" in next_base else "?"
            page_url = f"{next_base}{sep}page={page + 1}"
            time.sleep(0.25)

    coming_soon_ids, coming_pages = fetch_coming_soon_ids(config, chunks, referer)
    pages_fetched += coming_pages

    new_items, new_brand_state, initialized_now = diff_brand_items(
        scanned_items=scanned_items,
        brand_state=brand_state,
        now_iso=now_iso,
        max_recent_drops=config.brand_dashboard_max_drops,
        coming_soon_ids=coming_soon_ids,
    )
    return (
        BrandScanResult(
            scanned_count=len(scanned_items),
            new_items=new_items,
            initialized_now=initialized_now,
            pages_fetched=pages_fetched,
        ),
        new_brand_state,
    )


def load_state(state_path: Path) -> MonitorState:
    if not state_path.is_file():
        return MonitorState()
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        return MonitorState(
            last_count=raw.get("last_count"),
            last_checked_at=raw.get("last_checked_at"),
            baseline_count=raw.get("baseline_count"),
            baseline_at=raw.get("baseline_at"),
            last_alert_at=raw.get("last_alert_at"),
            last_alert_count=raw.get("last_alert_count"),
        )
    except (ValueError, json.JSONDecodeError, OSError):
        return MonitorState()


def save_state(state_path: Path, state: MonitorState) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(asdict(state), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def append_history(history_path: Path, checked_at: datetime, outcome: CheckOutcome) -> None:
    history_path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not history_path.is_file()
    with history_path.open("a", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        if write_header:
            writer.writerow(
                [
                    "timestamp_kst",
                    "total_count",
                    "instant_delta",
                    "window_delta",
                    "alert_sent",
                    "reason",
                ]
            )
        writer.writerow(
            [
                checked_at.isoformat(timespec="seconds"),
                outcome.current_count,
                outcome.instant_delta,
                outcome.window_delta,
                "true" if outcome.should_alert else "false",
                outcome.reason,
            ]
        )


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
        return dt if dt.tzinfo else dt.replace(tzinfo=KST)
    except ValueError:
        return None


def evaluate_count(
    state: MonitorState,
    current_count: int,
    now: datetime,
    threshold: int,
    window_minutes: int,
    cooldown_minutes: int,
) -> CheckOutcome:
    """현재 상품 수와 이전 상태를 비교해 알림 발송 여부를 판단합니다.

    감지 방식:
    1. 점검 등으로 일시적 0건 응답이 오면 이전 기준값을 유지하며 무시 (오탐 방지)
    2. 직전 체크 대비 `threshold` 이상 즉시 증가한 경우
    3. 최근 `window_minutes` 이내 기준점(baseline) 대비 누적 증가량이 `threshold` 이상인 경우
    """
    now_iso = now.isoformat(timespec="seconds")

    # 점검 등으로 totalCount가 0으로 내려온 경우 기존 상태 보호
    if current_count <= 0 and state.last_count is not None and state.last_count > 0:
        return CheckOutcome(
            current_count=current_count,
            previous_count=state.last_count,
            instant_delta=0,
            window_delta=0,
            should_alert=False,
            reason="API 점검/비정상 0건 응답 무시",
            new_state=state,
        )

    # 최초 실행: 기준점만 저장하고 알림은 보내지 않음
    if state.last_count is None:
        new_state = MonitorState(
            last_count=current_count,
            last_checked_at=now_iso,
            baseline_count=current_count,
            baseline_at=now_iso,
            last_alert_at=state.last_alert_at,
            last_alert_count=state.last_alert_count,
        )
        return CheckOutcome(
            current_count=current_count,
            previous_count=None,
            instant_delta=0,
            window_delta=0,
            should_alert=False,
            reason="초기 기준값 저장",
            new_state=new_state,
        )

    instant_delta = current_count - state.last_count

    baseline_count = state.baseline_count if state.baseline_count is not None else state.last_count
    baseline_dt = _parse_iso(state.baseline_at) or _parse_iso(state.last_checked_at) or now

    # 기준점이 너무 오래되었거나, 상품 수가 기준점보다 줄어들면 기준점을 현재값으로 갱신
    window_expired = (now - baseline_dt) > timedelta(minutes=window_minutes)
    if window_expired or current_count < baseline_count:
        baseline_count = current_count
        baseline_dt = now

    window_delta = current_count - baseline_count

    # 쿨다운 확인
    last_alert_dt = _parse_iso(state.last_alert_at)
    in_cooldown = (
        last_alert_dt is not None
        and (now - last_alert_dt) < timedelta(minutes=cooldown_minutes)
    )

    should_alert = False
    reason = "변동 없음/임계값 미만"

    if instant_delta >= threshold:
        if in_cooldown:
            reason = f"직전 대비 +{instant_delta}개 증가 (쿨다운 중)"
        else:
            should_alert = True
            reason = f"직전 대비 +{instant_delta:,}개 급증"
    elif window_delta >= threshold:
        if in_cooldown:
            reason = f"누적 +{window_delta}개 증가 (쿨다운 중)"
        else:
            should_alert = True
            elapsed_min = max(1, int((now - baseline_dt).total_seconds() // 60))
            reason = f"최근 {elapsed_min}분간 누적 +{window_delta:,}개 증가"

    if should_alert:
        # 알림 발송 후에는 현재값을 새 기준점으로 리셋해 중복 알림 방지
        new_state = MonitorState(
            last_count=current_count,
            last_checked_at=now_iso,
            baseline_count=current_count,
            baseline_at=now_iso,
            last_alert_at=now_iso,
            last_alert_count=current_count,
        )
    else:
        new_state = MonitorState(
            last_count=current_count,
            last_checked_at=now_iso,
            baseline_count=baseline_count,
            baseline_at=baseline_dt.isoformat(timespec="seconds"),
            last_alert_at=state.last_alert_at,
            last_alert_count=state.last_alert_count,
        )

    return CheckOutcome(
        current_count=current_count,
        previous_count=state.last_count,
        instant_delta=instant_delta,
        window_delta=window_delta,
        should_alert=should_alert,
        reason=reason,
        new_state=new_state,
    )


def format_alert_message(
    config: Config,
    result: FetchResult,
    outcome: CheckOutcome,
    is_test: bool = False,
) -> str:
    """텔레그램 HTML 형식 전체 급증 알림 메시지를 생성합니다."""
    checked_str = result.checked_at.strftime("%Y-%m-%d %H:%M:%S KST")
    gender_label = {"A": "전체", "M": "남성", "F": "여성"}.get(config.gender_filter, config.gender_filter)
    page_url = (
        f"https://www.musinsa.com/category/{config.category_code}/goods"
        f"?gf={config.gender_filter}&sortCode=NEW"
    )

    if is_test:
        lines = [
            "<b>✅ 무신사 유즈드 모니터 테스트 알림</b>",
            "",
            f"• 현재 상품 수({gender_label}): <b>{result.total_count:,}개</b>",
            f"• 알림 기준: +{config.increase_threshold:,}개 이상 (누적 {config.window_minutes}분 / 쿨다운 {config.cooldown_minutes}분)",
            f"• 확인 시각: {checked_str}",
        ]
    else:
        sign_instant = "+" if outcome.instant_delta >= 0 else ""
        sign_window = "+" if outcome.window_delta >= 0 else ""
        lines = [
            "<b>🔔 무신사 유즈드 상품 급증 감지!</b>",
            "",
            f"• 사유: <b>{html.escape(outcome.reason)}</b>",
            f"• 현재 상품 수({gender_label}): <b>{outcome.current_count:,}개</b>",
            f"• 직전 대비: {sign_instant}{outcome.instant_delta:,}개 (누적: {sign_window}{outcome.window_delta:,}개)",
            f"• 확인 시각: {checked_str}",
        ]

    if result.latest_items:
        lines.append("")
        lines.append("<b>🆕 최신 등록 상품 미리보기</b>")
        for item in result.latest_items:
            brand = html.escape(str(item.get("brandName") or ""))
            name = html.escape(str(item.get("goodsName") or ""))
            price = item.get("price")
            price_str = f"{int(price):,}원" if isinstance(price, (int, float)) else ""
            item_url = item.get("goodsLinkUrl") or ""
            label = f"[{brand}] {name}" if brand else name
            if item_url:
                lines.append(f'• <a href="{html.escape(str(item_url))}">{label}</a> ({price_str})')
            else:
                lines.append(f"• {label} ({price_str})")

    lines.append("")
    lines.append(f'👉 <a href="{page_url}">무신사 유즈드 신상품순 바로가기</a>')
    return "\n".join(lines)


def format_brand_drops_message(
    config: Config,
    new_items: list[dict[str, Any]],
    checked_at: datetime,
    max_lines: int = 20,
) -> str:
    """관심 브랜드 신상품 묶음 요약 텔레그램 HTML 메시지를 생성합니다."""
    checked_str = checked_at.strftime("%Y-%m-%d %H:%M KST")
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in new_items:
        grouped[str(item.get("group") or "기타")].append(item)

    inserted_count = sum(1 for it in new_items if it.get("inserted"))
    coming_count = sum(1 for it in new_items if it.get("comingSoon"))
    group_summary = ", ".join(f"{html.escape(g)}({len(items)})" for g, items in grouped.items())
    extras = []
    if coming_count:
        extras.append(f"🕒판매예정 {coming_count}개")
    if inserted_count:
        extras.append(f"⚡끼어듦 {inserted_count}개")
    title_extra = f" ({', '.join(extras)})" if extras else ""
    lines = [
        f"<b>🏷️ 관심 브랜드 신상 {len(new_items):,}개 입고!{title_extra}</b>",
        f"• 그룹별: {group_summary}",
        f"• 확인 시각: {checked_str}",
        "",
    ]

    shown = 0
    for grp_name, items in grouped.items():
        if shown >= max_lines:
            break
        lines.append(f"<b>[{html.escape(grp_name)}]</b>")
        for item in items:
            if shown >= max_lines:
                break
            brand = html.escape(str(item.get("brandName") or ""))
            name = html.escape(str(item.get("goodsName") or item.get("name") or ""))
            grade = html.escape(str(item.get("grade") or ""))
            price = item.get("price")
            price_str = f"{int(price):,}원" if isinstance(price, (int, float)) else ""
            meta = " · ".join(part for part in [grade, price_str] if part)
            item_url = html.escape(str(item.get("url") or ""))
            tags = ""
            if item.get("comingSoon"):
                tags += "🕒"
            if item.get("inserted"):
                tags += "⚡"
            prefix = f"{tags} " if tags else ""
            lines.append(f'• {prefix}<a href="{item_url}">[{brand}] {name}</a> ({meta})')
            shown += 1

    remaining = len(new_items) - shown
    if remaining > 0:
        lines.append("")
        lines.append(f"… 외 <b>{remaining:,}개</b> 더 있음")

    if config.dashboard_url:
        lines.append("")
        lines.append(f'👉 <a href="{html.escape(config.dashboard_url)}#brands">웹 대시보드에서 전체 신상 보기</a>')

    return "\n".join(lines)


def send_telegram_message(bot_token: str, chat_id: str, text: str, timeout: int = 15) -> None:
    if not bot_token or not chat_id:
        raise ValueError("TELEGRAM_BOT_TOKEN 또는 TELEGRAM_CHAT_ID가 설정되지 않았습니다.")

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    body = json.dumps(
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        if not res.get("ok"):
            raise RuntimeError(f"텔레그램 API 오류: {res}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"텔레그램 전송 실패 (HTTP {exc.code}): {detail}") from exc


def write_github_summary(
    result: FetchResult,
    outcome: CheckOutcome,
    alert_status: str,
    brand_summary: str = "",
) -> None:
    """GitHub Actions 실행 요약($GITHUB_STEP_SUMMARY)에 결과를 기록합니다."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    checked_str = result.checked_at.strftime("%Y-%m-%d %H:%M:%S KST")
    sign_instant = "+" if outcome.instant_delta >= 0 else ""
    sign_window = "+" if outcome.window_delta >= 0 else ""
    rows = [
        "### 무신사 유즈드 모니터링 결과\n",
        "| 항목 | 값 |",
        "| --- | --- |",
        f"| 확인 시각 | `{checked_str}` |",
        f"| 현재 상품 수 | **{outcome.current_count:,}개** |",
        f"| 직전 대비 | `{sign_instant}{outcome.instant_delta:,}개` |",
        f"| 누적 변동 | `{sign_window}{outcome.window_delta:,}개` |",
        f"| 판단 결과 | {outcome.reason} |",
        f"| 알림 상태 | {alert_status} |",
    ]
    if brand_summary:
        rows.append(f"| 관심 브랜드 스캔 | {brand_summary} |")
    with Path(summary_path).open("a", encoding="utf-8") as f:
        f.write("\n".join(rows) + "\n")


def export_dashboard_data(
    history_path: Path,
    result: FetchResult,
    outcome: CheckOutcome,
    config: Config,
    out_path: Path,
    brand_groups: list[dict[str, Any]] | None = None,
    total_brands: int = 0,
    brand_state: BrandSeenState | None = None,
) -> None:
    """웹 대시보드(GitHub Pages)용 JSON 데이터 파일을 생성합니다."""
    history: list[dict[str, Any]] = []
    if history_path.is_file():
        with history_path.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                try:
                    history.append(
                        {
                            "t": row["timestamp_kst"],
                            "count": int(row["total_count"]),
                            "delta": int(row["instant_delta"]),
                            "window_delta": int(row["window_delta"]),
                            "alert": row.get("alert_sent", "").lower() == "true",
                            "reason": row.get("reason", ""),
                        }
                    )
                except (KeyError, ValueError):
                    continue

    if config.dashboard_max_points > 0 and len(history) > config.dashboard_max_points:
        history = history[-config.dashboard_max_points :]

    latest_items = [
        {
            "brand": str(item.get("brandName") or ""),
            "name": str(item.get("goodsName") or ""),
            "price": int(item["price"]) if isinstance(item.get("price"), (int, float)) else None,
            "url": str(item.get("goodsLinkUrl") or ""),
            "thumbnail": str(item.get("thumbnail") or ""),
        }
        for item in result.latest_items
    ]

    brand_monitor = {
        "enabled": total_brands > 0,
        "total_brands": total_brands,
        "groups": brand_groups or [],
        "lookback_days": config.brand_scan_lookback_days,
        "initialized": bool(brand_state.initialized) if brand_state else False,
        "last_scan_at": brand_state.last_scan_at if brand_state else None,
        "recent_drops": brand_state.recent_drops if brand_state else [],
    }

    payload = {
        "updated_at": result.checked_at.isoformat(timespec="seconds"),
        "current_count": outcome.current_count,
        "instant_delta": outcome.instant_delta,
        "window_delta": outcome.window_delta,
        "threshold": config.increase_threshold,
        "window_minutes": config.window_minutes,
        "cooldown_minutes": config.cooldown_minutes,
        "category_code": config.category_code,
        "gender_filter": config.gender_filter,
        "latest_items": latest_items,
        "history": history,
        "brand_monitor": brand_monitor,
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )


def run_once(
    config: Config,
    dry_run: bool = False,
    test_notify: bool = False,
    force_scan_brands: bool = False,
) -> CheckOutcome:
    state_path = config.data_dir / "state.json"
    history_path = config.data_dir / "history.csv"
    brand_seen_path = config.data_dir / "brand_seen.json"

    result = fetch_musinsa_used(config)
    state = load_state(state_path)
    outcome = evaluate_count(
        state=state,
        current_count=result.total_count,
        now=result.checked_at,
        threshold=config.increase_threshold,
        window_minutes=config.window_minutes,
        cooldown_minutes=config.cooldown_minutes,
    )

    checked_str = result.checked_at.strftime("%Y-%m-%d %H:%M:%S KST")
    sign_i = "+" if outcome.instant_delta >= 0 else ""
    sign_w = "+" if outcome.window_delta >= 0 else ""
    print(
        f"[{checked_str}] 상품 수: {outcome.current_count:,}개 | "
        f"직전 대비: {sign_i}{outcome.instant_delta:,} | "
        f"누적: {sign_w}{outcome.window_delta:,} | {outcome.reason}"
    )

    alert_status = "발송 안 함"

    if test_notify:
        msg = format_alert_message(config, result, outcome, is_test=True)
        if dry_run:
            print("\n--- [DRY-RUN 테스트 메시지] ---\n" + msg + "\n-------------------------------")
            alert_status = "테스트 (Dry-run)"
        else:
            send_telegram_message(config.telegram_bot_token, config.telegram_chat_id, msg)
            print("[완료] 텔레그램 테스트 알림을 전송했습니다.")
            alert_status = "테스트 발송 완료"
    elif outcome.should_alert:
        msg = format_alert_message(config, result, outcome, is_test=False)
        if dry_run:
            print("\n--- [DRY-RUN 알림 메시지] ---\n" + msg + "\n-----------------------------")
            alert_status = "감지됨 (Dry-run)"
        elif not config.telegram_bot_token or not config.telegram_chat_id:
            print("[경고] 급증이 감지되었지만 텔레그램 토큰/채팅 ID가 없어 알림을 보내지 못했습니다.", file=sys.stderr)
            alert_status = "설정 누락으로 미발송"
        else:
            send_telegram_message(config.telegram_bot_token, config.telegram_chat_id, msg)
            print("[완료] 텔레그램 급증 알림을 전송했습니다.")
            alert_status = "발송 완료"

    # 관심 브랜드 스캔 (초기 기준선 생성 1회, 급증 감지 시, 또는 --scan-brands 수동 실행 시)
    brands, brand_groups = load_brand_groups(
        config.brands_file,
        include_disabled_groups=config.brand_monitor_all_groups,
    )
    brand_state = load_brand_seen_state(brand_seen_path)
    brand_summary = ""

    should_scan_brands = bool(brands) and (
        force_scan_brands or outcome.should_alert or not brand_state.initialized
    )
    if should_scan_brands:
        try:
            scan_res, brand_state = scan_brands(config, brands, brand_state, result.checked_at)
            if scan_res.initialized_now:
                brand_summary = (
                    f"초기 기준선 저장 완료 ({len(brands)}개 브랜드 / "
                    f"{scan_res.scanned_count:,}개 상품 / {scan_res.pages_fetched}페이지)"
                )
                print(f"[브랜드] {brand_summary}")
            elif scan_res.new_items:
                brand_summary = (
                    f"신상 {len(scan_res.new_items):,}개 발견 "
                    f"(스캔 {scan_res.scanned_count:,}개 / {scan_res.pages_fetched}페이지)"
                )
                print(f"[브랜드] {brand_summary}")
                b_msg = format_brand_drops_message(config, scan_res.new_items, result.checked_at)
                if dry_run:
                    print("\n--- [DRY-RUN 관심 브랜드 신상 알림] ---\n" + b_msg + "\n---------------------------------------")
                elif config.telegram_bot_token and config.telegram_chat_id:
                    send_telegram_message(config.telegram_bot_token, config.telegram_chat_id, b_msg)
                    print("[완료] 텔레그램 관심 브랜드 신상 알림을 전송했습니다.")
            else:
                brand_summary = (
                    f"신상 없음 (스캔 {scan_res.scanned_count:,}개 / {scan_res.pages_fetched}페이지)"
                )
                print(f"[브랜드] {brand_summary}")
        except Exception as exc:  # noqa: BLE001
            brand_summary = f"스캔 오류: {exc}"
            print(f"[경고] 관심 브랜드 스캔 중 오류: {exc}", file=sys.stderr)

    if not dry_run:
        save_state(state_path, outcome.new_state)
        if outcome.current_count > 0:
            append_history(history_path, result.checked_at, outcome)
        if should_scan_brands:
            save_brand_seen_state(brand_seen_path, brand_state)
        export_dashboard_data(
            history_path=history_path,
            result=result,
            outcome=outcome,
            config=config,
            out_path=config.site_dir / "data.json",
            brand_groups=brand_groups,
            total_brands=len(brands),
            brand_state=brand_state,
        )

    write_github_summary(result, outcome, alert_status, brand_summary=brand_summary)
    return outcome


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="무신사 유즈드 상품 수 모니터링 & 관심 브랜드 신상 알림 툴"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--once",
        action="store_true",
        help="1회만 조회하고 종료합니다 (기본값, GitHub Actions/작업 스케줄러용).",
    )
    mode.add_argument(
        "--loop",
        action="store_true",
        help="지정한 간격(분)마다 계속 모니터링합니다 (로컬 상시 실행용).",
    )
    parser.add_argument(
        "--test-notify",
        action="store_true",
        help="현재 상품 수로 텔레그램 테스트 알림을 즉시 1회 전송합니다.",
    )
    parser.add_argument(
        "--scan-brands",
        action="store_true",
        help="급증 여부와 관계없이 관심 브랜드 신상 스캔을 즉시 실행합니다.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="상태 파일을 저장하거나 실제 텔레그램을 보내지 않고 콘솔에만 출력합니다.",
    )
    parser.add_argument(
        "--threshold",
        type=int,
        default=None,
        help="알림 기준 증가 개수 (환경변수 INCREASE_THRESHOLD 덮어쓰기).",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=None,
        help="--loop 모드 실행 간격(분) (환경변수 CHECK_INTERVAL_MINUTES 덮어쓰기).",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    config = load_config(args)

    if args.loop:
        print(
            f"무신사 유즈드 모니터링 시작 "
            f"(간격: {config.check_interval_minutes}분, "
            f"임계값: +{config.increase_threshold}개, "
            f"누적창: {config.window_minutes}분, "
            f"쿨다운: {config.cooldown_minutes}분)"
        )
        try:
            while True:
                try:
                    run_once(
                        config,
                        dry_run=args.dry_run,
                        test_notify=args.test_notify,
                        force_scan_brands=args.scan_brands,
                    )
                    args.test_notify = False
                    args.scan_brands = False
                except Exception as exc:  # noqa: BLE001
                    now_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")
                    print(f"[{now_str}] [오류] {exc}", file=sys.stderr)
                time.sleep(max(1, config.check_interval_minutes) * 60)
        except KeyboardInterrupt:
            print("\n모니터링을 종료합니다.")
            return 0

    run_once(
        config,
        dry_run=args.dry_run,
        test_notify=args.test_notify,
        force_scan_brands=args.scan_brands,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
