import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import collector as USAGE


class DialgaQuotaWindowsTests(unittest.TestCase):
    start = 1_700_000_000

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patches = patch.multiple(USAGE, HOME=str(self.root), _LEDGER_FILE=str(self.root / "ledger.json"),
                                 _LEDGER_CACHE={"data": None, "dirty": False})
        patches.start()
        self.addCleanup(patches.stop)
        self.auth = self.root / "auth.json"
        self.auth.write_text(json.dumps({"tokens": {"access_token": "fixture", "account_id": "one"}}))
        self.config = self.root / "config.toml"
        self.config.write_text('model_provider = "desktop"\n[model_providers.desktop]\n'
                               'base_url = "https://chatgpt.com/backend-api/codex"\n')
        for key, path in (("CODEX_DIR", self.root), ("CODEX_ARCHIVED_DIR", self.root / "archive"),
                          ("_SCAN_CACHE_FILE", self.root / "cache.json"),
                          ("CODEX_CONFIG", self.config), ("CODEX_AUTH", self.auth),
                          ("CODEX_QUOTA_CACHE", self.root / "api.json")):
            p = patch.object(USAGE, key, str(path))
            p.start()
            self.addCleanup(p.stop)
        paths = patch.object(USAGE, "_state_path", lambda *parts: str(self.root.joinpath(*parts)))
        paths.start()
        self.addCleanup(paths.stop)
        self.cache = {"v": USAGE._SCAN_CACHE_VERSION}
        self.session("a")

    def session(self, sid, account="one", provider="desktop"):
        self.path = self.root / f"rollout-{sid}.jsonl"
        self.write(-10, "session_meta", {"id": sid, "cwd": "/project", "model_provider": provider,
                                         "creator_account_id": account})

    def write(self, offset, kind, payload):
        stamp = datetime.fromtimestamp(self.start + offset, timezone.utc).isoformat()
        with self.path.open("a") as handle:
            handle.write(json.dumps({"timestamp": stamp, "type": kind, "payload": payload}) + "\n")

    def event(self, offset, tokens=0, limits=None):
        info = {"last_token_usage": {"input_tokens": tokens, "cached_input_tokens": tokens // 2}}
        self.write(offset, "event_msg", {"type": "token_count", "info": info, "rate_limits": limits})

    def limit(self, minutes, used, reset, slot="primary"):
        return {"limit_id": "codex", slot: {"used_percent": used, "window_minutes": minutes,
                                            "resets_at": self.start + reset}}

    def scan(self, now=100):
        USAGE.scan_codex(self.cache)
        return USAGE.quota_windows(self.cache, now_epoch=self.start + now)

    def history(self, now):
        USAGE.scan_codex(self.cache)
        return USAGE.build_quota_history(self.cache, now_epoch=self.start + now)

    def paired(self, used, short_reset=18000, plan=None):
        return dict(self.limit(10080, used, 604800, "secondary"),
                    primary=self.limit(300, 20, short_reset)["primary"], plan_type=plan)

    def test_weekly_inference_rebuilds_pair_evidence_and_preserves_original_samples(self):
        self.write(0, "turn_context", {"model": "m", "turn_id": "t", "service_tier": "default"})
        for stamp, plan in enumerate(["plus", None, "unknown", None, "Plus", "plus"], 1):
            self.event(stamp, 10, self.paired(stamp, plan=plan))
        with patch.object(USAGE, "_CODEX_PARSER_VERSION", USAGE._CODEX_PARSER_VERSION - 1), \
                patch.object(USAGE, "_remember_weekly_pair"):
            old = next(r for r in self.history(10) if r["window"] == "week")
        self.assertNotIn("plus_evidence", old)
        before = self.scan()
        week = next(r for r in self.history(10) if r["window"] == "week")
        self.assertEqual(before, self.scan())
        self.assertEqual(week["plus_evidence"], {"latest": False, "complete": True})
        self.assertEqual(week["plans"], ["", "plus"])
        self.assertEqual(week["plan_key"], old["plan_key"])
        self.assertEqual([s.get("inferred_plus") for s in week["efficiency"]], [True, True, None])
        self.assertEqual([{k: v for k, v in s.items() if k != "inferred_plus"} for s in week["efficiency"]],
                         old["efficiency"])
        self.path.unlink()
        retained = next(r for r in self.history(12) if r["window"] == "week")
        self.assertEqual(retained["efficiency"], week["efficiency"])
        self.assertEqual(retained["plus_evidence"], week["plus_evidence"])
        self.session("supplement")
        for stamp in (2, 3, 4):
            self.event(stamp, 0, self.paired(stamp, plan="prolite"))
        official = next(r for r in self.history(13) if r["window"] == "week")
        self.assertEqual([s["plan"] for s in official["efficiency"]], ["prolite", "prolite", "plus"])
        self.assertNotIn("plus_evidence", official)
        self.assertNotIn("plan_key", official)

    def test_weekly_inference_requires_matching_personal_history_and_one_payload(self):
        self.event(1, 1, self.paired(1, plan="plus"))
        self.event(2, 2, self.paired(2))
        self.event(3, 3, self.paired(3))
        self.session("other", account="two")
        self.event(4, 1, self.paired(4, plan="plus"))
        self.session("reserve")
        self.event(4, 1, dict(self.paired(4, plan="plus"), limit_id="base_model_inference"))
        self.session("unverified", account=None)
        self.event(4, 0, self.paired(4, plan="plus"))
        self.assertTrue(all("plus_evidence" not in r for r in self.history(5)))
        self.session("official")
        self.event(6, 1, self.paired(6, plan="prolite"))
        self.assertTrue(all("plus_evidence" not in r for r in self.history(7)))
        self.event(5, 1, self.paired(5, plan="plus"))
        week = next(r for r in self.history(8) if r["window"] == "week")
        self.assertTrue(week["plus_evidence"]["complete"])
        self.event(9, 1, self.paired(7, plan="business"))
        self.assertTrue(all("plus_evidence" not in r for r in self.history(10)))

    def test_no_pair_from_independent_cache_slots_estimates_invalid_ranges_or_foreign_sources(self):
        self.event(1, 1, self.paired(1, plan="plus"))
        self.event(2, 1, self.limit(10080, 2, 604800))
        self.event(2, 1, self.limit(300, 4, 18000))
        for i, changes in enumerate([{"resets_at": self.start + 3}, {"window_minutes": None},
                                     {"window_minutes": 299}, {"estimated_reset": True},
                                     {"resets_at": self.start + 20000}, {"used_percent": -1},
                                     {"used_percent": 101}, {"used_percent": True}, {"resets_at": None}], 3):
            limits = self.paired(i)
            limits["primary"].update(changes)
            self.event(i, 1, limits)
        missing = self.paired(12)
        del missing["secondary"]["window_minutes"]
        self.event(12, 1, missing)
        self.event(13, 1, self.paired(13, plan="plus"))
        self.session("other", account="two")
        self.event(2, 1, self.paired(2))
        self.session("proxy", provider="other")
        self.event(2, 1, self.paired(2))
        self.session("reserve")
        self.event(2, 1, dict(self.paired(2), limit_id="base_model_inference"))
        rows = self.history(20)
        self.assertTrue(all("plus_evidence" not in r for r in rows))
        self.assertEqual(next(r for r in rows if r["window"] == "week")["plans"], ["", "plus"])

    def test_short_reset_needs_nearby_valid_reports_in_the_same_source(self):
        self.write(0, "turn_context", {"model": "m", "turn_id": "t", "service_tier": "default"})
        self.event(1, 1, self.paired(1, plan="plus"))
        self.event(17970, 10, self.paired(2))
        self.event(18010, 10, self.paired(3))
        self.event(18100, 10, self.paired(4, 36000))
        self.event(18200, 10, self.paired(5, 36000, "plus"))
        self.session("other")
        self.event(18025, 0, self.paired(3, 36000))
        week = next(r for r in self.history(18201) if r["window"] == "week")
        self.assertFalse(week["plus_evidence"]["complete"])
        self.assertFalse(any(s.get("inferred_plus") for s in week["efficiency"]))
        self.path = self.root / "rollout-a.jsonl"
        self.event(18025, 0, self.paired(3, 36000))
        week = next(r for r in self.history(18202) if r["window"] == "week")
        self.assertTrue(week["plus_evidence"]["complete"])
        self.assertEqual([s.get("inferred_plus") for s in week["efficiency"]], [True, True])
        self.assertTrue(all(s["plan"] is None for s in week["efficiency"]))
        self.event(18025, 1, self.paired(8, 36000))
        conflict = next(r for r in self.history(18203) if r["window"] == "week")
        self.assertTrue(conflict["conflict"])
        self.assertNotIn("plus_evidence", conflict)

    def test_short_reset_rejects_gaps_wrong_percentage_wrong_week_and_future_reports(self):
        first, stale, last = (100, 2, 120, 6), (130, 3, 120, 7), (145, 3, 18130, 0)
        for before, after in [((-1, 2, 120, 6), last), (first, (260, 3, 18130, 0)),
                              (first, (145, 4, 18130, 0)), (first, (145, 3, 14000, 0)),
                              (first, (145, 3, 140, 0)), ((100, 2, 160, 6), last)]:
            points = USAGE._weekly_pair_evidence({"week:1": [before, stale, after]}, ["week:1"], 300)
            self.assertNotIn(stale, points)
        source = {"week:1": [first, stale], "week:2": [last]}
        self.assertNotIn(stale, USAGE._weekly_pair_evidence(source, ["week:1"], 300))
        self.assertNotIn(stale, USAGE._weekly_pair_evidence(source, list(source), 140))

    def test_reserve_inference_across_weeks_accepts_swapped_slots_and_rejects_conflicts_without_usage(self):
        def reserve(offset, reset, plan):
            limits = self.limit(10080, 10, reset)
            limits.update(self.limit(300, 0, offset + 18000, "secondary"))
            self.event(offset, 0, dict(limits, limit_id="base_model_inference", plan_type=plan))

        reserve(1, 604800, "plus")
        reserve(604810, 1209600, None)
        reserve(1209610, 1814400, "plus")
        rows = self.history(1209620)
        week = next(r for r in rows if r.get("plan_key"))
        self.assertEqual(week["window"], "reserve_week")
        self.assertEqual(week["plus_evidence"], {"latest": True, "complete": True})
        self.assertFalse(week["efficiency"])
        self.event(604810, 0, dict(self.limit(300, 8, 622810), limit_id="base_model_inference"))
        self.assertTrue(all("plus_evidence" not in r for r in self.history(1209630)))

    def test_weekly_deltas_keep_plan_boundaries_and_survive_cleanup(self):
        self.write(0, "turn_context", {"model": "m", "turn_id": "one", "service_tier": "default"})
        for stamp, plan, used in [(1, "plus", 1), (2, "PLUS", 3), (3, "prolite", 0),
                                  (4, " ProLite ", 1), (5, "pro", 1), (6, "pro", 4),
                                  (7, "prolite", 0), (8, "prolite", 1), (9, "prolite", 2),
                                  (10, None, 4), (11, None, 5)]:
            self.event(stamp, stamp * 10, dict(self.limit(10080, used, 604800), plan_type=plan))
        self.event(12, 0, dict(self.limit(300, 38, 18000), plan_type="prolite"))
        self.session("reserve")
        self.write(0, "turn_context", {"model": "gpt-reserve", "turn_id": "r", "service_tier": "priority"})
        for stamp in (1, 2):
            self.event(stamp, 200, dict(self.limit(10080, stamp, 604800),
                                        limit_id="base_model_inference", plan_type="plus"))
        self.session("foreign", account="two")
        self.event(4, 800, dict(self.limit(10080, 82, 604800), plan_type="promax"))
        rows = {r["window"]: r for r in self.history(15)}
        week = rows["week"]
        self.assertEqual(week["plans"], ["", "plus", "pro", "prolite"])
        self.assertEqual([(s["plan"], s["start_at"] - self.start, s["end_at"] - self.start,
                           s["points"], s["by_mode"]["标准"]["tokens"]) for s in week["efficiency"]],
                         [("plus", 1, 2, 2, 20), ("prolite", 3, 4, 1, 40), ("pro", 5, 6, 3, 60),
                          ("prolite", 8, 9, 1, 90), (None, 10, 11, 1, 110)])
        reserve, = rows["reserve_week"]["efficiency"]
        self.assertEqual((reserve["points"], reserve["by_mode"]["Fast"]["tokens"]), (1, 200))
        self.assertEqual(rows["5h"]["used_percent"], 38)
        for file in self.root.glob("rollout-*.jsonl"):
            file.unlink()
        archived = {r["window"]: r for r in self.history(604900)}
        self.assertEqual(archived["week"]["efficiency"], week["efficiency"])
        self.assertEqual(archived["week"]["plans"], week["plans"])
        self.assertEqual(archived["reserve_week"]["efficiency"], [reserve])

    def test_weekly_plan_key_tracks_verified_account_pool_and_archived_cycle(self):
        self.event(1, 1, self.limit(10080, 1, 604800))
        self.event(2, 1, self.limit(300, 2, 18000))
        self.event(3, 1, dict(self.limit(10080, 3, 604800), limit_id="base_model_inference"))
        rows = {r["window"]: r for r in self.history(5)}
        key = rows["week"]["plan_key"]
        self.assertRegex(key, r"^[a-f0-9]{64}$")
        self.assertNotEqual(key, rows["reserve_week"]["plan_key"])
        self.assertNotIn("plan_key", rows["5h"])
        self.event(28, 2, self.limit(10080, 5, 604820))
        self.event(604830, 3, self.limit(10080, 1, 1209620))
        newer, old = [r for r in self.history(604900) if r["window"] == "week"]
        self.assertEqual(old["plan_key"], key)
        self.assertNotEqual(newer["plan_key"], key)
        self.assertNotEqual(rows["week"]["resets_at"], old["resets_at"])
        self.path.unlink()
        self.assertEqual([r["plan_key"] for r in self.history(604900) if r["window"] == "week"],
                         [newer["plan_key"], key])
        self.session("b", account="two")
        self.event(1, 1, self.limit(10080, 1, 604800))
        self.auth.write_text(json.dumps({"tokens": {"access_token": "fixture", "account_id": "two"}}))
        other, = self.history(10)
        self.assertEqual(other["id"], old["id"])
        self.assertNotEqual(other["plan_key"], key)
        self.session("unknown", account="")
        self.event(604830, 3, self.limit(10080, 1, 1209620))
        unverified, _ = self.history(604900)
        self.assertFalse(unverified["account_verified"])
        self.assertNotIn("plan_key", unverified)

    def test_official_weekly_plan_completes_matching_readings_without_rewriting_them(self):
        self.write(0, "turn_context", {"model": "m", "turn_id": "one", "service_tier": "default"})
        for stamp in (1, 2):
            self.event(stamp, 10, self.limit(10080, stamp, 604800))
        original, = self.history(5)
        self.assertIsNone(original["efficiency"][0]["plan"])
        self.session("supplement")
        for stamp in (1, 2):
            self.event(stamp, 0, dict(self.limit(10080, stamp, 604800), plan_type="plus"))
        completed, = self.history(6)
        self.assertEqual(completed["plans"], ["plus"])
        self.assertNotIn("plan_key", completed)
        self.assertEqual(completed["efficiency"], [dict(original["efficiency"][0], plan="plus")])
        archive = json.loads((self.root / "codex_quota_history.json").read_text())
        records, = archive["cycles"].values()
        self.assertEqual(len(records[original["id"]]["points"]), 4)
        self.assertNotIn("plan_key", records[original["id"]])
        self.event(2, 0, dict(self.limit(10080, 2, 604800), plan_type="pro"))
        conflict, = self.history(7)
        self.assertTrue(conflict["conflict"])
        self.assertFalse(conflict["efficiency"])

    def test_weekly_conflict_resets_the_baseline_without_losing_disjoint_pairs(self):
        self.write(0, "turn_context", {"model": "m", "turn_id": "one", "service_tier": "default"})
        for stamp, used in [(1, 1), (2, 2), (3, 3), (3, 8), (4, 7), (5, 9)]:
            self.event(stamp, stamp * 10, dict(self.limit(10080, used, 604800), plan_type="plus"))
        week, = self.history(6)
        self.assertTrue(week["conflict"])
        self.assertEqual([(s["points"], s["by_mode"]["标准"]["tokens"]) for s in week["efficiency"]],
                         [(1, 20), (2, 50)])

    def test_weekly_overlap_only_counts_disjoint_pairs(self):
        self.write(0, "turn_context", {"model": "m", "turn_id": "one", "service_tier": "default"})
        for stamp, reset, used in [(1, 604800, 0), (20, 604800, 1), (1000, 605800, 0),
                                   (1002, 604800, 2), (1003, 605800, 3), (1005, 605800, 4)]:
            self.event(stamp, stamp, dict(self.limit(10080, used, reset), plan_type="plus"))
        newer, older = self.history(1010)
        self.assertTrue(newer["overlap"] and older["overlap"])
        first, = older["efficiency"]
        last, = newer["efficiency"]
        self.assertEqual([(s["points"], s["by_mode"]["标准"]["tokens"]) for s in [first, last]],
                         [(1, 20), (1, 1005)])

    def test_efficiency_accumulates_flat_readings_merges_tiers_and_survives_cleanup(self):
        def turn(offset, effort, tier):
            self.write(offset, "turn_context", {"model": "m", "turn_id": str(offset),
                                                "effort": effort, "service_tier": tier})

        def reading(offset, tokens, used):
            self.event(offset, tokens, dict(self.limit(300, used, 18000), plan_type="plus"))

        turn(0, "high", "default")
        reading(1, 500, 7)
        reading(2, 100, 7)
        reading(3, 200, 9)
        reading(4, 300, 9)
        first, = self.history(4)
        sample, = first["efficiency"]
        self.assertNotIn("samples", sample)
        standard = sample["by_mode"]["标准"]
        self.assertEqual((standard["tokens"], standard["read"], standard["cache_input"], sample["points"]),
                         (300, 150, 300, 2))
        turn(5, "high", "priority")
        reading(6, 400, 10)
        reading(7, 120, 11)
        turn(8, "low", "fast")
        reading(9, 60, 12)
        reading(10, 80, 13)
        self.session("different", account="two")
        reading(6.5, 888, 95)
        updated, = self.history(11)
        merged, = updated["efficiency"]
        self.assertEqual((merged["model"], merged["points"]), ("m", 6))
        self.assertEqual({mode: usage["tokens"] for mode, usage in merged["by_mode"].items()},
                         {"标准": 600, "Fast": 660})
        (self.root / "rollout-a.jsonl").unlink()
        archived, = self.history(19000)
        self.assertEqual(archived["efficiency"], updated["efficiency"])

    def test_auto_review_is_raw_usage_but_never_a_quota_sample(self):
        def reading(used):
            return dict(self.limit(10080, used, 604800), plan_type="plus")

        self.write(0, "turn_context", {"model": "m", "turn_id": "one", "service_tier": "default"})
        self.event(1, 10, reading(1))
        self.write(2, "token_usage_record", {"model": "codex-auto-review", "response_id": "review",
                                             "turn_id": "one", "usage": {"input_tokens": 70}})
        self.event(3, 20, reading(2))
        self.write(4, "turn_context", {"model": " OPENAI/CODEX-AUTO-REVIEW ", "turn_id": "two"})
        self.event(5, 80, reading(4))
        self.write(6, "turn_context", {"model": "codex-auto-review-preview", "turn_id": "three",
                                       "service_tier": "priority"})
        self.event(7, 30, reading(5))
        self.session("review", account=None)
        self.write(0, "turn_context", {"model": "codex-auto-review", "turn_id": "review"})
        self.event(2, 90)
        original, = self.history(10)
        self.assertEqual((original["tokens"], original["window_tokens"], original["used_percent"]), (300, 300, 5))
        self.assertEqual(sum(r["tokens"] for r in original["models"]), 300)
        self.assertEqual([(s["model"], s["points"], s["start_at"] - self.start, mode, usage["tokens"])
                          for s in original["efficiency"] for mode, usage in s["by_mode"].items()],
                         [("m", 1, 1, "标准", 20), ("codex-auto-review-preview", 1, 5, "Fast", 30)])
        self.assertEqual(self.history(12), [original])
        for file in self.root.glob("rollout-*.jsonl"):
            file.unlink()
        archived, = self.history(14)
        self.assertTrue(archived["retained"])
        self.assertEqual(archived["efficiency"], original["efficiency"])
        self.assertEqual(archived["models"], original["models"])
        self.session("unknown", account=None)
        self.write(0, "turn_context", {"model": "m", "turn_id": "m", "service_tier": "default"})
        self.event(2, 11)
        self.assertFalse(self.history(15)[0]["efficiency"])

    def test_efficiency_rejects_ambiguous_deltas(self):
        midnight = datetime(2025, 1, 2).timestamp()
        row = dict(start_at=midnight - 10, observed_at=midnight + 10, account_verified=True,
                   plan="plus", overlap=False, partial=False, unverified_tokens=0, tokens=80)
        sources = {"a": {"usage": [[midnight + i, "m", "high", "Fast", 8, 2, None]
                                    for i in range(-1, 7)]}}
        points = [[midnight + i, n, "plus"] for i, n in
                  [(-2, 0), (0, 2), (1, 3), (2, 2), (3, 3), (4, 4), (5, 4), (6, 5)]]
        result, = USAGE._quota_efficiency(row, points, sources)
        fast = result["by_mode"]["Fast"]
        self.assertEqual((result["points"], fast["tokens"], fast["cache_input"]), (3, 40, 0))
        pro_points = [[stamp, used, "PrO-5x"] for stamp, used, _ in points]
        self.assertEqual(USAGE._quota_efficiency(dict(row, plan="prolite"), pro_points, sources), [result])
        for changes in (dict(overlap=True), dict(partial=True), dict(account_verified=False),
                        dict(unverified_tokens=1), dict(tokens=90), dict(plan="pro")):
            self.assertFalse(USAGE._quota_efficiency(dict(row, **changes), points, sources))
        self.assertFalse(USAGE._quota_efficiency(row, points + [[midnight, 8, "plus"]], sources))

        sources["a"]["usage"][0][1:4] = ["codex-auto-review", None, None]
        mixed, = USAGE._quota_efficiency(row, points, sources)
        self.assertEqual((mixed["points"], mixed["by_mode"]["Fast"]["tokens"]), (5, 50))

    def test_efficiency_accepts_mixed_effort_but_not_mixed_models_or_missing_speed(self):
        row = dict(start_at=0, observed_at=8, account_verified=True, plan="plus", overlap=False,
                   partial=False, unverified_tokens=0, tokens=60)
        points = [[t, t // 2, "plus"] for t in (0, 2, 4, 6)]
        sources = {"a": {"usage": [
            [1, "m", "high", "标准", 10, 0, 5], [2, "m", "low", "标准", 10, 0, 5],
            [3, "m", "high", "Fast", 10, 0, 5], [4, "other", "high", "Fast", 10, 0, 5],
            [5, "m", "high", "Fast", 10, 0, 5], [6, "m", "high", None, 10, 0, 5],
        ]}}
        result, = USAGE._quota_efficiency(row, points, sources)
        self.assertEqual(result["points"], 1)
        self.assertEqual(result["by_mode"]["标准"]["tokens"], 20)

    def test_each_window_keeps_its_reading_and_cutoff_across_incremental_scan(self):
        self.event(-1, 2)
        self.event(0, 3)
        self.event(5, 5, self.limit(300, 31.5, 18000))
        short, week = self.scan()
        self.assertEqual((short["tokens"], week["status"]), (8, "missing"))
        self.event(6, 7)
        self.event(10, 11, self.limit(10080, 9.5, 3 * 86400))
        self.event(10.1, 13)
        self.session("other-account", "two")
        self.event(3, 100)
        self.event(20, 200, self.limit(300, 99, 18000))
        self.session("other-provider", provider="proxy")
        self.event(3, 400)
        self.session("reserve")
        self.event(3, 800, {"limit_id": "base_model_inference", "limit_name": "gpt-reserve"})
        short, week = self.scan()
        self.assertEqual((short["observed_at"], short["used_percent"], short["tokens"]),
                         (self.start + 5, 31.5, 8))
        self.assertEqual((week["observed_at"], week["used_percent"], week["tokens"]),
                         (self.start + 10, 9.5, 28))
        self.assertFalse(short["estimated"])
        self.assertEqual((short["start_at"], short["resets_at"]), (self.start, self.start + 18000))
        owner = USAGE._codex_auth_context(json.loads(self.auth.read_text()))["account_key"]
        (self.root / "api.json").write_text(json.dumps({
            "account_key": owner, "fetched_at": self.start + 7,
            "limits": self.limit(300, 38, 18000),
        }))
        short, week = self.scan()
        self.assertEqual((short["source"], short["tokens"], week["source"], week["tokens"]),
                         ("api", 15, "rollout", 28))

    def test_upgrade_week_only_then_short_window_and_downgrade(self):
        self.event(5, 1, dict(self.limit(300, 90, 18000), plan_type="plus"))
        self.assertEqual(self.scan()[0]["used_percent"], 90)
        self.event(20, 2, dict(self.limit(10080, 8, 604800), plan_type="prolite"))
        self.event(10, 3, dict(self.limit(300, 91, 18000), plan_type="PLUS"))
        owner = USAGE._codex_auth_context(json.loads(self.auth.read_text()))["account_key"]
        (self.root / "api.json").write_text(json.dumps({
            "account_key": owner, "fetched_at": self.start + 15, "plan": "plus",
            "limits": self.limit(300, 99, 18000),
        }))
        for cache in (self.cache, {"v": USAGE._SCAN_CACHE_VERSION}):
            self.cache = cache
            short, week = self.scan()
            self.assertEqual((short["status"], week["plan"], week["used_percent"]), ("missing", "prolite", 8))
        history = self.history(100)
        self.assertEqual({(r["plan"], r["used_percent"]) for r in history}, {("plus", 99), ("prolite", 8)})
        self.path.unlink()
        short, week = self.scan()
        self.assertEqual((short["status"], week["plan"]), ("missing", "prolite"))
        self.session("new")
        self.event(30, 4, dict(self.limit(300, 7, 18030, "secondary"), plan_type="PrO-20x"))
        short, week = self.scan()
        self.assertEqual((short["used_percent"], short["plan"], week["used_percent"]), (7, "PrO-20x", 8))
        self.event(40, 5, dict(self.limit(10080, 6, 604840), plan_type="PRO"))
        short, week = self.scan()
        self.assertEqual((short["used_percent"], week["used_percent"]), (7, 6))
        self.event(50, 6, dict(self.limit(10080, 5, 604850), plan_type="plus"))
        short, week = self.scan()
        self.assertEqual((short["status"], week["plan"]), ("missing", "plus"))
        self.history(100)
        archive = json.loads((self.root / "codex_quota_history.json").read_text())
        # Resets 30 seconds apart share a display cycle, but keep both original readings.
        self.assertEqual({(r["plan"], r["used_percent"]) for r in archive["readings"][owner].values()},
                         {("plus", 99), ("prolite", 8), ("PrO-20x", 7), ("PRO", 6), ("plus", 5)})

    def test_newer_api_short_window_supersedes_week_even_after_expiry(self):
        self.event(1, 1, dict(self.limit(10080, 60, 604800), plan_type="plus"))
        owner = USAGE._codex_auth_context(json.loads(self.auth.read_text()))["account_key"]
        (self.root / "api.json").write_text(json.dumps({
            "account_key": owner, "fetched_at": self.start + 5, "plan": "pro",
            "limits": self.limit(300, 4, 18000, "secondary"),
        }))
        short, week = self.scan()
        self.assertEqual((short["source"], short["plan"], week["status"]), ("api", "pro", "missing"))
        short, week = self.scan(18001)
        self.assertEqual((short["status"], week["status"]), ("expired", "missing"))

    def test_switch_back_same_reset_uses_intermediate_plan_even_after_cleanup(self):
        self.event(1, 1, dict(self.limit(300, 80, 18000), plan_type="plus"))
        self.event(30, 1, dict(self.limit(10080, 20, 604800), plan_type="plus"))
        self.event(20, 1, dict(self.limit(10080, 1, 604800), plan_type="pro"))
        self.assertEqual(self.scan()[0]["status"], "missing")
        self.history(100)
        self.path.unlink()
        self.assertEqual(self.scan()[0]["status"], "missing")

    def test_verified_plan_is_local_to_account_and_pool_and_survives_short_expiry(self):
        self.event(1, 1, dict(self.limit(10080, 48, 604800), plan_type="plus"))
        self.event(2, 1, dict(self.limit(300, 0, 18000), plan_type="PROlite"))
        self.event(3, 1, dict(self.limit(10080, 23, 604800), plan_type="plus",
                              limit_id="base_model_inference"))
        self.event(4, 1, dict(self.limit(10080, 32, 604800), plan_type="unknown"))
        self.session("other", account="two")
        self.event(6, 1, dict(self.limit(10080, 33, 604800), plan_type="plus"))
        self.session("legacy", account=None)
        self.event(7, 1, dict(self.limit(10080, 34, 604800), plan_type="plus"))
        self.session("invalid")
        self.event(8, 1, dict(self.limit(10080, 101, 604800), plan_type="plus"))
        self.event(20000, 1, dict(self.limit(10080, 88, 604800), plan_type="plus"))
        short, week, reserve = self.scan()
        self.assertEqual((short["used_percent"], week["status"], reserve["plan"]), (0, "missing", "plus"))
        self.history(100)
        for path in self.root.glob("rollout-*.jsonl"):
            path.unlink()
        short, week, reserve = self.scan(18001)
        self.assertEqual((short["status"], week["status"], reserve["used_percent"]), ("expired", "missing", 23))

    def test_expired_reading_excludes_reset_instant_without_fabricating_zero(self):
        self.event(0, 7)
        self.event(17999.75, 3)
        self.event(18000, 30)
        self.event(18001, 100, self.limit(300, 67, 18000))
        short, week = self.scan(now=18002)
        self.assertEqual((short["status"], short["tokens"], short["used_percent"]),
                         ("expired", 10, 67))
        self.assertEqual((week["status"], week["tokens"], week["resets_at"]), ("missing", None, None))

    def test_missing_reset_and_estimated_legacy_duration_or_account_are_visible(self):
        self.session("legacy", account=None)
        self.event(5, 12, {"primary": {"used_percent": 7, "resets_at": self.start + 18000},
                           "secondary": {"window_minutes": 10080, "used_percent": 22}})
        short, week = self.scan()
        self.assertTrue(short["estimated"])
        self.assertIn("窗口时长", short["estimate_reason"])
        self.assertIn("账号标识", short["estimate_reason"])
        self.assertEqual((short["tokens"], week["status"], week["tokens"], week["used_percent"]),
                         (12, "missing", None, 22))

    def test_only_official_endpoint_alias_is_accepted(self):
        self.assertIn("desktop", USAGE._codex_config()["official_providers"])
        self.config.write_text(self.config.read_text().replace("chatgpt.com", "chatgpt.com.example"))
        self.assertNotIn("desktop", USAGE._codex_config()["official_providers"])
        self.assertTrue(all(row["status"] == "missing" for row in USAGE.quota_windows({})))

    def test_history_recovers_multiple_resets_from_one_session_and_pairs_exactly(self):
        self.write(0, "turn_context", {"model": "gpt-6.2-sol"})
        self.event(0, 10)
        self.event(40, 50, self.limit(10080, 11, 604800))
        self.event(100, 3, self.limit(300, 31, 18000))
        self.event(200, 5, self.limit(300, 29, 18003))
        self.event(17999, 7)
        self.event(18003, 11)
        self.event(18004, 13, self.limit(300, 2, 36003))
        self.event(604799, 17, self.limit(10080, 83, 604800))
        self.event(604800, 19)
        self.event(605800, 29, self.limit(10080, 12, 1209600))
        self.session("unrelated", account="two")
        self.event(190, 900, self.limit(300, 100, 18003))
        rows = self.history(605900)
        weeks = sorted((r for r in rows if r["window"] == "week"), key=lambda r: r["start_at"])
        short = sorted((r for r in rows if r["window"] == "5h"), key=lambda r: r["start_at"])
        self.assertEqual([(r["used_percent"], r["tokens"], r["window_tokens"]) for r in weeks],
                         [(83, 116, 116), (12, 48, 48)])
        self.assertEqual([(r["used_percent"], r["tokens"], r["window_tokens"]) for r in short],
                         [(29, 58, 65), (2, 24, 24)])
        self.assertEqual(short[0]["reset_drift"], 3)
        self.assertEqual(short[0]["models"], [{"model": "gpt-6.2-sol", "tokens": 58}])
        self.assertEqual(short[0]["window_models"], [{"model": "gpt-6.2-sol", "tokens": 65}])

    def test_saved_sources_survive_log_cleanup_and_pair_with_new_api_read(self):
        self.event(5, 15, self.limit(300, 12, 18000))
        self.event(8, 9)
        initial, = self.history(9)
        self.assertEqual((initial["tokens"], initial["window_tokens"]), (15, 24))
        self.path.unlink()
        self.session("b")
        self.event(10, 6)
        owner = USAGE._codex_auth_context(json.loads(self.auth.read_text()))["account_key"]
        (self.root / "api.json").write_text(json.dumps({
            "account_key": owner, "fetched_at": self.start + 12,
            "limits": self.limit(300, 20, 18000),
        }))
        latest, = self.history(20)
        self.assertEqual((latest["id"], latest["source"], latest["used_percent"], latest["tokens"]),
                         (initial["id"], "api", 20, 30))
        self.assertTrue(latest["retained"])
        self.assertFalse(latest["partial"])
        self.path.unlink()
        expired, = self.history(19000)
        self.assertEqual((expired["tokens"], expired["window_tokens"]), (30, 30))
        self.assertEqual(self.history(20000), [expired])

    def test_uncertain_reset_anchors_and_early_rollover_are_reported(self):
        self.event(400, 5, self.limit(300, 2, 18300))
        self.event(470, 5, self.limit(300, 3, 18000))
        self.event(500, 5, self.limit(300, 4, 18300))
        self.event(520, 5, self.limit(300, 5, 18000))
        self.event(1000, 5, self.limit(10080, 50, 604800))
        self.event(99999, 7)
        self.event(100000, 9)
        self.event(100005, 11, self.limit(10080, 10, 704800))
        rows = self.history(110000)
        short, = [r for r in rows if r["window"] == "5h"]
        self.assertEqual((short["used_percent"], short["tokens"], short["reset_drift"]), (5, 20, 300))
        new, old = [r for r in rows if r["window"] == "week"]
        self.assertTrue(old["reanchored"])
        self.assertEqual((old["end_at"], old["resets_at"], old["tokens"], old["window_tokens"]),
                         (self.start + 100000, self.start + 604800, 25, 32))
        self.assertEqual((new["tokens"], new["window_tokens"]), (20, 20))

    def test_reserve_does_not_spend_main_quota_or_create_rolling_zero_cycles(self):
        def reserve(used, reset):
            return dict(self.limit(10080, used, reset), limit_id="base_model_inference")

        self.event(1, 20, self.limit(10080, 12, 604800))
        for offset in (10, 100, 190, 280):
            self.event(offset, 6, reserve(0, 604800 + offset))
        main, = self.history(300)
        self.assertEqual((main["window"], main["tokens"], main["window_tokens"]), ("week", 20, 20))
        self.event(400, 10, reserve(5, 604800 + 280))
        history = {r["window"]: r for r in self.history(500)}
        self.assertEqual(history["reserve_week"]["tokens"], 16)
        self.assertEqual(history["week"]["window_tokens"], 20)
        short, week, extra = self.scan(500)
        self.assertEqual((week["tokens"], extra["tokens"], extra["used_percent"]), (20, 16, 5))

    def test_active_reading_survives_log_cleanup_without_leaking_to_another_account(self):
        self.event(1.25, 200, self.limit(300, 17, 18000))
        self.history(30)
        self.path.unlink()
        short, _ = self.scan(40)
        self.assertEqual((short["used_percent"], short["observed_at"]), (17, self.start + 1.25))
        self.auth.write_text(json.dumps({"tokens": {"access_token": "fixture", "account_id": "two"}}))
        self.assertTrue(all(w["status"] == "missing" for w in self.scan(50)))

    def test_missing_usage_and_idle_api_do_not_become_zero_usage_cycles(self):
        self.event(5, 0, self.limit(300, 25, 18000))
        owner = USAGE._codex_auth_context(json.loads(self.auth.read_text()))["account_key"]
        (self.root / "api.json").write_text(json.dumps({
            "account_key": owner, "fetched_at": self.start + 18010,
            "limits": self.limit(300, 0, 36010),
        }))
        row, = self.history(18011)
        self.assertEqual(row["used_percent"], 25)
        self.assertIsNone(row["tokens"])
        self.assertIsNone(row["window_tokens"])


if __name__ == "__main__":
    unittest.main()
