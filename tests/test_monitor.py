import unittest
from datetime import datetime, timedelta

from monitor import (
    KST,
    Config,
    FetchResult,
    MonitorState,
    evaluate_count,
    format_alert_message,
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


if __name__ == "__main__":
    unittest.main()
