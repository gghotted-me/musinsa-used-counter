import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from monitor import (
    KST,
    BrandSeenState,
    Config,
    FetchResult,
    MonitorState,
    append_history,
    diff_brand_items,
    evaluate_count,
    export_dashboard_data,
    format_alert_message,
    format_brand_drops_message,
    load_brand_groups,
)


class EvaluateCountTests(unittest.TestCase):
    def setUp(self) -> None:
        self.t0 = datetime(2026, 12, 13, 10, 0, 0, tzinfo=KST)

    def test_first_run_stores_baseline_without_alert(self) -> None:
        outcome = evaluate_count(
            state=MonitorState(),
            current_count=383600,
            now=self.t0,
            threshold=50,
            window_minutes=60,
            cooldown_minutes=30,
        )
        self.assertFalse(outcome.should_alert)
        self.assertEqual(outcome.new_state.last_count, 383600)
        self.assertEqual(outcome.new_state.baseline_count, 383600)

    def test_instant_spike_triggers_alert_and_resets_baseline(self) -> None:
        state = MonitorState(
            last_count=383600,
            last_checked_at=self.t0.isoformat(),
            baseline_count=383600,
            baseline_at=self.t0.isoformat(),
        )
        outcome = evaluate_count(
            state=state,
            current_count=383680,
            now=self.t0 + timedelta(minutes=10),
            threshold=50,
            window_minutes=60,
            cooldown_minutes=30,
        )
        self.assertTrue(outcome.should_alert)
        self.assertEqual(outcome.instant_delta, 80)
        self.assertEqual(outcome.new_state.baseline_count, 383680)
        self.assertIsNotNone(outcome.new_state.last_alert_at)

    def test_gradual_window_accumulation_triggers_alert(self) -> None:
        state = MonitorState(
            last_count=383600,
            last_checked_at=self.t0.isoformat(),
            baseline_count=383600,
            baseline_at=self.t0.isoformat(),
        )
        # 10분 뒤 +25개 (임계값 50 미만 -> 알림 안 보냄)
        o1 = evaluate_count(state, 383625, self.t0 + timedelta(minutes=10), 50, 60, 30)
        self.assertFalse(o1.should_alert)
        self.assertEqual(o1.window_delta, 25)

        # 20분 뒤 +30개 추가 -> 누적 +55개 -> 알림 발송!
        o2 = evaluate_count(o1.new_state, 383655, self.t0 + timedelta(minutes=20), 50, 60, 30)
        self.assertTrue(o2.should_alert)
        self.assertEqual(o2.instant_delta, 30)
        self.assertEqual(o2.window_delta, 55)

    def test_cooldown_suppresses_duplicate_alert(self) -> None:
        alert_time = self.t0
        state = MonitorState(
            last_count=383680,
            last_checked_at=alert_time.isoformat(),
            baseline_count=383680,
            baseline_at=alert_time.isoformat(),
            last_alert_at=alert_time.isoformat(),
            last_alert_count=383680,
        )
        # 10분 뒤 다시 +60개 증가했지만 쿨다운(30분) 중이므로 억제
        o1 = evaluate_count(state, 383740, alert_time + timedelta(minutes=10), 50, 60, 30)
        self.assertFalse(o1.should_alert)
        self.assertIn("쿨다운", o1.reason)

        # 35분 뒤에는 쿨다운 해제되어 누적(+60개)으로 알림 발송
        o2 = evaluate_count(o1.new_state, 383740, alert_time + timedelta(minutes=35), 50, 60, 30)
        self.assertTrue(o2.should_alert)

    def test_drop_resets_baseline_downward(self) -> None:
        state = MonitorState(
            last_count=383600,
            last_checked_at=self.t0.isoformat(),
            baseline_count=383600,
            baseline_at=self.t0.isoformat(),
        )
        # 품절 등으로 -40개 감소 -> 기준점이 383560으로 내려감
        o1 = evaluate_count(state, 383560, self.t0 + timedelta(minutes=10), 50, 60, 30)
        self.assertFalse(o1.should_alert)
        self.assertEqual(o1.new_state.baseline_count, 383560)

        # 그 뒤 +55개 증가 -> 383615 -> 즉시 급증으로 감지
        o2 = evaluate_count(o1.new_state, 383615, self.t0 + timedelta(minutes=20), 50, 60, 30)
        self.assertTrue(o2.should_alert)

    def test_format_alert_message_escapes_html(self) -> None:
        config = Config(increase_threshold=50)
        result = FetchResult(
            total_count=383700,
            latest_items=[
                {
                    "brandName": "A&B",
                    "goodsName": "<신상> 코트",
                    "price": 59000,
                    "goodsLinkUrl": "https://www.musinsa.com/products/1",
                }
            ],
            checked_at=self.t0,
        )
        outcome = evaluate_count(
            MonitorState(
                last_count=383600,
                last_checked_at=(self.t0 - timedelta(minutes=10)).isoformat(),
                baseline_count=383600,
                baseline_at=(self.t0 - timedelta(minutes=10)).isoformat(),
            ),
            383700,
            self.t0,
            50,
            60,
            30,
        )
        msg = format_alert_message(config, result, outcome)
        self.assertIn("383,700개", msg)
        self.assertIn("A&amp;B", msg)
        self.assertIn("&lt;신상&gt; 코트", msg)
        self.assertIn("sortCode=NEW", msg)

    def test_export_dashboard_data_writes_valid_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            history_path = tmp_dir / "history.csv"
            out_path = tmp_dir / "site" / "data.json"
            config = Config(increase_threshold=50, dashboard_max_points=10)
            result = FetchResult(
                total_count=383700,
                latest_items=[
                    {
                        "brandName": "유니클로",
                        "goodsName": "패딩",
                        "price": 30000,
                        "goodsLinkUrl": "https://www.musinsa.com/products/1",
                        "thumbnail": "https://example.com/1.jpg",
                    }
                ],
                checked_at=self.t0,
            )
            outcome = evaluate_count(MonitorState(), 383700, self.t0, 50, 60, 30)
            append_history(history_path, self.t0, outcome)
            export_dashboard_data(history_path, result, outcome, config, out_path)

            exported = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(exported["current_count"], 383700)
            self.assertEqual(len(exported["history"]), 1)
            self.assertEqual(exported["latest_items"][0]["brand"], "유니클로")

    def test_zero_count_maintenance_is_ignored(self) -> None:
        state = MonitorState(
            last_count=382000,
            last_checked_at=self.t0.isoformat(),
            baseline_count=382000,
            baseline_at=self.t0.isoformat(),
        )
        o_zero = evaluate_count(state, 0, self.t0 + timedelta(minutes=10), 50, 60, 30)
        self.assertFalse(o_zero.should_alert)
        self.assertEqual(o_zero.new_state.last_count, 382000)

        # 다음 실행에서 정상 복구되어도 +382,000 오탐이 발생하지 않아야 함
        o_recover = evaluate_count(
            o_zero.new_state, 382010, self.t0 + timedelta(minutes=20), 50, 60, 30
        )
        self.assertFalse(o_recover.should_alert)
        self.assertEqual(o_recover.instant_delta, 10)

    def test_load_brand_groups_reads_project_brands_json(self) -> None:
        all_brands, all_groups = load_brand_groups(Path("brands.json"), include_disabled_groups=True)
        enabled_only, enabled_groups = load_brand_groups(Path("brands.json"), include_disabled_groups=False)
        self.assertGreaterEqual(len(all_brands), 50)
        self.assertEqual(len(all_groups), 11)
        self.assertLess(len(enabled_only), len(all_brands))
        self.assertGreater(len(enabled_groups), 0)

    def test_diff_brand_items_catches_inserted_middle_goods_no(self) -> None:
        t1 = self.t0.isoformat(timespec="seconds")
        t2 = (self.t0 + timedelta(hours=1)).isoformat(timespec="seconds")
        initial_scan = [
            {"goodsNo": 8050000, "group": "아메카지", "brandName": "아웃스탠딩", "name": "자켓", "foundAt": t1},
            {"goodsNo": 8030000, "group": "아메카지", "brandName": "유니폼브릿지", "name": "셔츠", "foundAt": t1},
        ]
        # 최초 실행은 기준선 저장만 하고 신상 알림 0건
        new1, state1, init1 = diff_brand_items(initial_scan, BrandSeenState(), t1)
        self.assertTrue(init1)
        self.assertEqual(new1, [])
        self.assertTrue(state1.initialized)

        # 다음 실행: 맨 위 신규(8060000)는 일반 신상(inserted=False),
        # 기존 두 상품 사이에 끼어든 8040000은 중간 끼어듦(inserted=True)으로 태깅되어야 함
        second_scan = [
            {"goodsNo": 8060000, "group": "아메카지", "brandName": "아웃스탠딩", "name": "신상", "foundAt": t2},
            {"goodsNo": 8050000, "group": "아메카지", "brandName": "아웃스탠딩", "name": "자켓", "foundAt": t2},
            {"goodsNo": 8040000, "group": "아메카지", "brandName": "아웃스탠딩", "name": "끼어듦", "foundAt": t2},
            {"goodsNo": 8030000, "group": "아메카지", "brandName": "유니폼브릿지", "name": "셔츠", "foundAt": t2},
        ]
        new2, state2, init2 = diff_brand_items(
            second_scan, state1, t2, coming_soon_ids={8060000}
        )
        self.assertFalse(init2)
        by_no = {x["goodsNo"]: x for x in new2}
        self.assertEqual(set(by_no.keys()), {8060000, 8040000})
        self.assertFalse(by_no[8060000]["inserted"])
        self.assertTrue(by_no[8060000]["comingSoon"])
        self.assertTrue(by_no[8040000]["inserted"])
        self.assertFalse(by_no[8040000]["comingSoon"])
        self.assertEqual(len(state2.recent_drops), 2)

        # 다음 스캔에서 8060000이 실제 판매 개시되면 comingSoon=False로 자동 갱신되어야 함
        _, state3, _ = diff_brand_items(second_scan, state2, t2, coming_soon_ids=set())
        drop_806 = next(d for d in state3.recent_drops if d["goodsNo"] == 8060000)
        self.assertFalse(drop_806["comingSoon"])

    def test_format_brand_drops_message_groups_and_links_dashboard(self) -> None:
        config = Config(dashboard_url="https://gghotted-me.github.io/musinsa-used-counter/")
        items = [
            {
                "goodsNo": 8050001,
                "group": "아메카지",
                "brandName": "아웃스탠딩",
                "name": "데님 자켓 L",
                "grade": "A+등급",
                "price": 75000,
                "url": "https://www.musinsa.com/products/8050001",
            },
            {
                "goodsNo": 8050002,
                "group": "도메스틱",
                "brandName": "블랭크룸",
                "name": "울 코트 M",
                "grade": "S등급",
                "price": 120000,
                "url": "https://www.musinsa.com/products/8050002",
            },
        ]
        msg = format_brand_drops_message(config, items, self.t0)
        self.assertIn("관심 브랜드 신상 2개 입고", msg)
        self.assertIn("[아메카지]", msg)
        self.assertIn("[도메스틱]", msg)
        self.assertIn("https://gghotted-me.github.io/musinsa-used-counter/#brands", msg)


if __name__ == "__main__":
    unittest.main()
