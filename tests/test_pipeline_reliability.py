import datetime as dt
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

import cache
import main


class PipelineReliabilityTests(unittest.TestCase):
    def test_incremental_merge_updates_blocks_and_quality_growth(self):
        before = {
            "sleep": {"sleepTimeSeconds": 25000.0},
            "data_completeness": 0.29,
            "confidence": 0.52,
        }
        after = {
            "sleep": {"sleepTimeSeconds": 25000.0},
            "stress": {"avgStressLevel": 32.0},
            "body_battery": {"mostRecentValue": 61.0},
            "data_completeness": 0.57,
            "confidence": 0.69,
        }
        diff = cache.build_snapshot_merge_diff(before, after)
        self.assertIn("stress", diff["updated_blocks"])
        self.assertIn("body_battery", diff["updated_blocks"])
        self.assertGreater(diff["new_completeness"], diff["old_completeness"])
        self.assertGreater(diff["new_confidence"], diff["old_confidence"])

    def test_noop_refresh_message_when_no_updates(self):
        message = main.build_refresh_result_message(
            {
                "updated_blocks": [],
                "after": {"missing_flags": {}},
            }
        )
        self.assertIn("Данные уже актуальны", message)

    def test_partial_update_message_when_one_block_changed(self):
        message = main.build_refresh_result_message(
            {
                "updated_blocks": ["sleep"],
                "after": {"missing_flags": {"hrv": True, "stress": True}},
            }
        )
        self.assertIn("частично", message)
        self.assertIn("сон", message)

    def test_cache_source_fallback_to_local_on_gist_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = os.path.join(tmp, "cache.json")
            with open(cache_path, "w", encoding="utf-8") as f:
                f.write('{"2026-01-14":{"sleep":{"sleepTimeSeconds":24000}}}')
            with patch.object(cache, "CACHE_FILE", cache_path):
                with patch.dict(os.environ, {"CACHE_GIST_ID": "x"}, clear=False):
                    mock_resp = Mock()
                    mock_resp.status_code = 404
                    with patch("cache.requests.get", return_value=mock_resp) as get:
                        data, meta = cache.load_cache_with_meta()
                    self.assertEqual(get.call_count, 1)
        self.assertTrue(meta["available"])
        self.assertEqual(meta["source"], "local_fallback")
        self.assertIn("2026-01-14", data)

    def test_cache_gist_retries_transient_metadata_error(self):
        error = Mock(status_code=500)
        ok = Mock(status_code=200)
        ok.json.return_value = {"files": {"cache.json": {"content": '{"_auth_state":{"tokenstore":"test"}}'}}}
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(cache, "CACHE_FILE", os.path.join(tmp, "cache.json")):
                with patch.dict(os.environ, {"CACHE_GIST_ID": "x"}, clear=False):
                    with patch("cache.requests.get", side_effect=[error, ok]) as get, patch("cache.time.sleep"):
                        data, meta = cache.load_cache_with_meta()
        self.assertTrue(meta["available"])
        self.assertEqual(data["_auth_state"]["tokenstore"], "test")
        self.assertEqual(get.call_count, 2)

    def test_cache_gist_persistent_server_error_stops_after_three_attempts(self):
        error = Mock(status_code=503)
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(cache, "CACHE_FILE", os.path.join(tmp, "cache.json")):
                with patch.dict(os.environ, {"CACHE_GIST_ID": "x"}, clear=False):
                    with patch("cache.requests.get", return_value=error) as get, patch("cache.time.sleep"):
                        data, meta = cache.load_cache_with_meta()
        self.assertFalse(meta["available"])
        self.assertEqual(meta["error"], "gist_http_503")
        self.assertEqual(get.call_count, 3)

    def test_truncated_gist_content_fetches_raw_url(self):
        api_resp = Mock()
        api_resp.status_code = 200
        api_resp.json.return_value = {
            "files": {
                "cache.json": {
                    "content": '{"2026-01-14":',
                    "truncated": True,
                    "raw_url": "https://gist.githubusercontent.com/raw/cache.json",
                }
            }
        }
        raw_resp = Mock()
        raw_resp.status_code = 200
        raw_resp.text = '{"2026-01-14":{"sleep":{"sleepTimeSeconds":24000}}}'
        raw_resp.raise_for_status.return_value = None

        with tempfile.TemporaryDirectory() as tmp:
            cache_path = os.path.join(tmp, "cache.json")
            with patch.object(cache, "CACHE_FILE", cache_path):
                with patch.dict(os.environ, {"CACHE_GIST_ID": "x", "GIST_TOKEN": "t"}, clear=False):
                    with patch("cache.requests.get", side_effect=[api_resp, Mock(status_code=502), raw_resp]) as get, patch("cache.time.sleep"):
                        data, meta = cache.load_cache_with_meta()
                    self.assertEqual(get.call_count, 3)

        self.assertEqual(meta["source"], "gist")
        self.assertTrue(meta["available"])
        self.assertIn("2026-01-14", data)

    def test_push_timing_and_manual_not_breaking_scheduled(self):
        tz = dt.timezone(dt.timedelta(hours=3))
        now = dt.datetime(2026, 1, 14, 9, 20, tzinfo=tz)
        self.assertEqual(main._resolve_scheduled_push_kind(now), "morning")
        # /refresh command path does not mark push slot sent; verify with cache state
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = os.path.join(tmp, "cache.json")
            with patch.object(cache, "CACHE_FILE", cache_path):
                self.assertFalse(cache.was_slot_sent("chat", "2026-01-14", "morning"))

    def test_delayed_github_morning_schedule_keeps_morning_before_midday_window(self):
        tz = dt.timezone(dt.timedelta(hours=3))
        delayed_now = dt.datetime(2026, 5, 24, 13, 15, tzinfo=tz)
        with patch.dict(os.environ, {"PUSH_SCHEDULE_CRON": "30 9 * * *"}, clear=False):
            decision = main._build_schedule_decision(delayed_now, "chat")

        self.assertEqual(decision["window_matched"], "none")
        self.assertEqual(decision["slot_id"], "morning")
        self.assertFalse(decision["stale_schedule"])
        self.assertEqual(decision["schedule_cron"], "30 9 * * *")

    def test_delayed_github_morning_schedule_is_stale_not_reinterpreted_as_midday(self):
        tz = dt.timezone(dt.timedelta(hours=3))
        delayed_now = dt.datetime(2026, 5, 24, 13, 41, tzinfo=tz)
        with patch.dict(os.environ, {"PUSH_SCHEDULE_CRON": "30 9 * * *"}, clear=False):
            decision = main._build_schedule_decision(delayed_now, "chat")

        self.assertEqual(decision["window_matched"], "midday")
        self.assertEqual(decision["slot_id"], "morning")
        self.assertTrue(decision["stale_schedule"])
        self.assertEqual(decision["schedule_cron"], "30 9 * * *")

    def test_delayed_data_catchup_without_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = os.path.join(tmp, "cache.json")
            with patch.object(cache, "CACHE_FILE", cache_path):
                with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c"}, clear=False):
                    with patch.object(main, "env", side_effect=lambda n: os.environ[n]):
                        with patch.object(main, "prune_cache", return_value={}):
                            with patch.object(main, "get_or_create_weekly_color_state", return_value={"week_id": "2026-W03", "hex": "#112233", "name_ru": "Тест", "rarity_level": "common", "hsl": {"h": 1, "s": 2, "l": 3}, "is_rare_name": False}):
                                with patch.object(main, "build_color_story", return_value="x\nline"):
                                    with patch.object(main, "generate_today_card_image", return_value="tests/fake.png"):
                                        with patch.object(main, "generate_color_card_image", return_value="tests/fake.png"):
                                            with patch.object(main, "telegram_send"):
                                                with patch.object(main, "telegram_send_with_markup"):
                                                    with patch.object(main, "telegram_send_photo_with_markup"):
                                                        # morning partial -> mark morning_deferred
                                                        with patch.object(main, "_now_msk", return_value=dt.datetime(2026, 1, 14, 9, 20, tzinfo=dt.timezone(dt.timedelta(hours=3)))):
                                                            with patch.object(main, "load_cache_with_meta", return_value=({"2026-01-14": {"sleep": {}, "stress": {}, "body_battery": {}, "rhr": {}, "missing_flags": {"sleep": True}}}, {"source": "local", "available": True, "error": ""})):
                                                                main.run_push("scheduled")
                                                        self.assertTrue(cache.was_slot_sent("c", "2026-01-14", "morning_deferred"))
                                                        self.assertFalse(cache.was_slot_sent("c", "2026-01-14", "morning"))
                                                        # midday with full data -> catch-up morning
                                                        with patch.object(main, "_now_msk", return_value=dt.datetime(2026, 1, 14, 14, 0, tzinfo=dt.timezone(dt.timedelta(hours=3)))):
                                                            with patch.object(main, "load_cache_with_meta", return_value=({"2026-01-14": {"sleep": {"sleepTimeSeconds": 24000}, "stress": {"avgStressLevel": 31}, "body_battery": {"mostRecentValue": 64}, "rhr": {"restingHeartRate": 55}, "missing_flags": {"sleep": False, "stress": False, "body_battery": False, "rhr": False}}}, {"source": "local", "available": True, "error": ""})):
                                                                main.run_push("scheduled")
                                                        self.assertTrue(cache.was_slot_sent("c", "2026-01-14", "morning"))


    def test_gist_and_local_history_are_merged_by_day_keys(self):
        gist_cache = {
            "2026-02-28": {"sleep": {"sleepTimeSeconds": 26000}, "last_sync_time": "2026-02-28T08:00:00Z"},
            "_weekly_state": {"x": 1},
        }
        local_cache = {
            "2026-02-27": {"sleep": {"sleepTimeSeconds": 25000}, "last_sync_time": "2026-02-27T08:00:00Z"},
            "_today_votes": {"a": 1},
        }
        merged = cache._merge_runtime_cache(gist_cache, local_cache)
        self.assertIn("2026-02-27", merged)
        self.assertIn("2026-02-28", merged)
        self.assertIn("_today_votes", merged)
        self.assertIn("_weekly_state", merged)
        self.assertEqual(merged["_today_votes"], {"a": 1})
        self.assertEqual(merged["_weekly_state"], {"x": 1})

    def test_gist_and_local_service_state_are_merged_with_local_precedence(self):
        gist_cache = {
            "_push_state": {
                "2026-02-28|chat|morning|verdict": {"run_id": "old"},
                "weekly|2026-W09|chat": {"ts": "old"},
            },
            "_weekly_state": {"2026-W09": {"week_id": "2026-W09"}},
        }
        local_cache = {
            "_push_state": {
                "2026-02-28|chat|morning|verdict": {"run_id": "new"},
                "2026-02-28|chat|midday|verdict": {"run_id": "new"},
            }
        }
        merged = cache._merge_runtime_cache(gist_cache, local_cache)
        self.assertEqual(merged["_push_state"]["2026-02-28|chat|morning|verdict"]["run_id"], "new")
        self.assertIn("weekly|2026-W09|chat", merged["_push_state"])
        self.assertIn("2026-02-28|chat|midday|verdict", merged["_push_state"])
        self.assertEqual(merged["_weekly_state"], {"2026-W09": {"week_id": "2026-W09"}})
    def test_weekly_stability_fingerprint_same_without_new_source(self):
        now = dt.datetime(2026, 1, 18, 20, 0)
        history = {
            (now.date() - dt.timedelta(days=1)).isoformat(): {
                "sleep": {"sleepTimeSeconds": 25000},
                "stress": {"avgStressLevel": 35},
                "body_battery": {"mostRecentValue": 60},
                "rhr": {"restingHeartRate": 56},
                "last_sync_time": "2026-01-17T20:00:00Z",
                "fetched_at_utc": "2026-01-17T20:01:00Z",
            }
        }
        p1 = main.build_weekly_payload(history, now, "c")
        p2 = main.build_weekly_payload(history, now, "c")
        self.assertEqual(p1["source_fingerprint"], p2["source_fingerprint"])


if __name__ == "__main__":
    unittest.main()
