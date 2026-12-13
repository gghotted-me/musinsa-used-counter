#!/usr/bin/env python3
"""무신사 유즈드(MUSINSA USED) 상품 수 모니터링 및 텔레그램 알림 스크립트.

외부 라이브러리 없이 Python 3.10+ 표준 라이브러리만으로 동작합니다.
로컬 상시 실행(--loop), 1회 실행(--once, GitHub Actions/작업 스케줄러용),
텔레그램 연동 테스트(--test-notify)를 지원합니다.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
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


@dataclass
class MonitorState:
    last_count: int | None = None
    last_checked_at: str | None = None
    baseline_count: int | None = None
    baseline_at: str | None = None
    last_alert_at: str | None = None
    last_alert_count: int | None = None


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
    )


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
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Referer": f"https://www.musinsa.com/category/{config.category_code}/goods?gf={config.gender_filter}",
    }

    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            data = payload.get("data") or {}
            pagination = data.get("pagination") or {}
            total_count = int(pagination["totalCount"])
            items = data.get("list") or []
            return FetchResult(
                total_count=total_count,
                latest_items=items[: config.preview_items],
                checked_at=datetime.now(KST),
            )
        except (urllib.error.URLError, KeyError, ValueError, json.JSONDecodeError) as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(2 * attempt)

    raise RuntimeError(f"무신사 API 조회 실패 ({retries}회 시도): {last_error}")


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
    1. 직전 체크 대비 `threshold` 이상 즉시 증가한 경우
    2. 최근 `window_minutes` 이내 기준점(baseline) 대비 누적 증가량이 `threshold` 이상인 경우
       (예: 10분마다 +25개씩 30분 동안 업데이트되어 총 +75개가 된 경우에도 감지)
    """
    now_iso = now.isoformat(timespec="seconds")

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
    """텔레그램 HTML 형식 알림 메시지를 생성합니다."""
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


def write_github_summary(result: FetchResult, outcome: CheckOutcome, alert_status: str) -> None:
    """GitHub Actions 실행 요약($GITHUB_STEP_SUMMARY)에 결과를 기록합니다."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    checked_str = result.checked_at.strftime("%Y-%m-%d %H:%M:%S KST")
    sign_instant = "+" if outcome.instant_delta >= 0 else ""
    sign_window = "+" if outcome.window_delta >= 0 else ""
    content = (
        "### 무신사 유즈드 모니터링 결과\n\n"
        "| 항목 | 값 |\n"
        "| --- | --- |\n"
        f"| 확인 시각 | `{checked_str}` |\n"
        f"| 현재 상품 수 | **{outcome.current_count:,}개** |\n"
        f"| 직전 대비 | `{sign_instant}{outcome.instant_delta:,}개` |\n"
        f"| 누적 변동 | `{sign_window}{outcome.window_delta:,}개` |\n"
        f"| 판단 결과 | {outcome.reason} |\n"
        f"| 알림 상태 | {alert_status} |\n"
    )
    with Path(summary_path).open("a", encoding="utf-8") as f:
        f.write(content)


def export_dashboard_data(
    history_path: Path,
    result: FetchResult,
    outcome: CheckOutcome,
    config: Config,
    out_path: Path,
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
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )


def run_once(config: Config, dry_run: bool = False, test_notify: bool = False) -> CheckOutcome:
    state_path = config.data_dir / "state.json"
    history_path = config.data_dir / "history.csv"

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

    if not dry_run:
        save_state(state_path, outcome.new_state)
        append_history(history_path, result.checked_at, outcome)
        export_dashboard_data(
            history_path=history_path,
            result=result,
            outcome=outcome,
            config=config,
            out_path=config.site_dir / "data.json",
        )

    write_github_summary(result, outcome, alert_status)
    return outcome


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="무신사 유즈드 상품 수 모니터링 & 텔레그램 알림 툴"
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
                    run_once(config, dry_run=args.dry_run, test_notify=args.test_notify)
                    args.test_notify = False
                except Exception as exc:  # noqa: BLE001
                    now_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")
                    print(f"[{now_str}] [오류] {exc}", file=sys.stderr)
                time.sleep(max(1, config.check_interval_minutes) * 60)
        except KeyboardInterrupt:
            print("\n모니터링을 종료합니다.")
            return 0

    run_once(config, dry_run=args.dry_run, test_notify=args.test_notify)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
