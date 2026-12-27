import os
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

os.environ["FAILOVARR_NO_AUTOSTART"] = "1"

from failovarr.domains import (
    DomainSpec,
    _json_compatible,
    _prepare_desired_records,
    _validate_records,
    _with_optional_fields,
    apply_local_overrides,
)
from failovarr.planner import plan_records


class OverrideTests(unittest.TestCase):
    def test_output_profile_override_keeps_id(self):
        result = apply_local_overrides(
            "output_profiles",
            [{"id": 3, "name": "HQ", "parameters": "cuda"}],
            {"output_profiles": {"3": {"parameters": "qsv"}}},
            "name",
            ("id", "name", "parameters"),
        )
        self.assertEqual(result, [{"id": 3, "name": "HQ", "parameters": "qsv"}])

    def test_override_cannot_change_id(self):
        with self.assertRaisesRegex(ValueError, "may not change id"):
            apply_local_overrides(
                "output_profiles",
                [{"id": 3, "name": "HQ"}],
                {"output_profiles": {"3": {"id": 99}}},
                "name",
                ("id", "name"),
            )

    def test_override_rejects_unknown_fields(self):
        with self.assertRaisesRegex(ValueError, "unknown fields"):
            apply_local_overrides(
                "output_profiles",
                [{"id": 3, "name": "HQ"}],
                {"output_profiles": {"3": {"password": "do-not-copy"}}},
                "name",
                ("id", "name"),
            )

    def test_protected_profile_preserves_complete_local_record(self):
        spec = DomainSpec("output_profiles", None, ("id", "name", "command", "parameters", "locked", "is_active"), "name")
        source = [{"id": 3, "name": "Source", "command": "ffmpeg", "parameters": "source", "locked": False, "is_active": True}]
        local = [{"id": 3, "name": "Local QSV", "command": "ffmpeg", "parameters": "local", "locked": False, "is_active": False}]
        config = SimpleNamespace(local_overrides={}, protected_output_profile_ids=(3,), new_output_profile_policy="disabled")
        desired, blocked = _prepare_desired_records(spec, source, local, config)
        self.assertEqual(desired, local)
        self.assertEqual(blocked, [])

    def test_new_profile_is_disabled_by_default(self):
        spec = DomainSpec("output_profiles", None, ("id", "name", "is_active"), "name")
        config = SimpleNamespace(local_overrides={}, protected_output_profile_ids=(), new_output_profile_policy="disabled")
        desired, _ = _prepare_desired_records(spec, [{"id": 5, "name": "New", "is_active": True}], [], config)
        self.assertFalse(desired[0]["is_active"])

    def test_new_record_policy_applies_to_every_protectable_domain(self):
        fields = {
            "output_profiles": "new_output_profile_policy",
            "stream_profiles": "new_stream_profile_policy",
            "epg_sources": "new_epg_source_policy",
            "m3u_accounts": "new_m3u_account_policy",
        }
        for domain, field in fields.items():
            spec = DomainSpec(domain, None, ("id", "name", "is_active"), "name")
            for policy in ("disabled", "source", "block"):
                with self.subTest(domain=domain, policy=policy):
                    config = SimpleNamespace(
                        local_overrides={}, protected_records={},
                        protected_output_profile_ids=(), **{field: policy},
                    )
                    desired, blocked = _prepare_desired_records(
                        spec, [{"id": 7, "name": "New", "is_active": True}], [], config,
                    )
                    self.assertEqual(desired[0]["is_active"], policy != "disabled")
                    self.assertEqual(blocked, [7] if policy == "block" else [])


class OptionalFieldTests(unittest.TestCase):
    """Main and Follower may run Dispatcharr versions with different columns."""

    CONFIG = SimpleNamespace(
        local_overrides={}, protected_records={}, protected_output_profile_ids=(),
    )
    CURRENT_SPEC = DomainSpec("channel_groups", None, ("id", "name", "sort_order"), "name")
    LEGACY_SPEC = DomainSpec("channel_groups", None, ("id", "name"), "name")

    def test_column_is_used_only_when_the_local_model_defines_it(self):
        def model(*names):
            return SimpleNamespace(_meta=SimpleNamespace(
                concrete_fields=[SimpleNamespace(name=name) for name in names],
            ))

        legacy = DomainSpec("channel_groups", model("id", "name"), ("id", "name"), "name")
        current = DomainSpec(
            "channel_groups", model("id", "name", "sort_order"), ("id", "name"), "name",
        )
        self.assertEqual(_with_optional_fields(legacy).fields, ("id", "name"))
        self.assertEqual(
            _with_optional_fields(current).fields, ("id", "name", "sort_order"),
        )

    def test_main_order_replaces_follower_order(self):
        local = [{"id": 1, "name": "News", "sort_order": 5}]
        for order in (2, None):
            with self.subTest(order=order):
                source = [{"id": 1, "name": "News", "sort_order": order}]
                _validate_records(self.CURRENT_SPEC, source)
                desired, _ = _prepare_desired_records(
                    self.CURRENT_SPEC, source, local, self.CONFIG,
                )
                plan = plan_records(local, desired, natural_key="name", allow_deletes=False)
                self.assertEqual(plan["update"][0]["changes"]["sort_order"]["to"], order)

    def test_older_main_keeps_follower_value_and_defaults_new_rows(self):
        source = [{"id": 1, "name": "News"}, {"id": 2, "name": "Sport"}]
        # Initialization may give an existing group another ID.
        local = [{"id": 9, "name": "News", "sort_order": 5}]
        _validate_records(self.CURRENT_SPEC, source)
        desired, _ = _prepare_desired_records(
            self.CURRENT_SPEC, source, local, self.CONFIG,
        )
        self.assertEqual(desired, [
            {"id": 1, "name": "News", "sort_order": 5},
            {"id": 2, "name": "Sport", "sort_order": None},
        ])

    def test_older_follower_ignores_a_column_its_model_lacks(self):
        source = [{"id": 1, "name": "News", "sort_order": 2}]
        _validate_records(self.LEGACY_SPEC, source)
        desired, _ = _prepare_desired_records(
            self.LEGACY_SPEC, source, [{"id": 1, "name": "News"}], self.CONFIG,
        )
        self.assertEqual(desired, [{"id": 1, "name": "News"}])

    def test_other_schema_differences_are_still_rejected(self):
        for record in ({"id": 1}, {"id": 1, "name": "News", "surprise": 1}):
            with self.subTest(record=record), self.assertRaisesRegex(
                ValueError, "invalid schema",
            ):
                _validate_records(self.CURRENT_SPEC, [record])


class LifecycleSchemaTests(unittest.TestCase):
    def setUp(self):
        self.spec = DomainSpec(
            "streams", None, ("id", "is_stale", "last_seen"), "id",
        )
        self.record = {
            "id": 7,
            "is_stale": False,
            "last_seen": "2026-08-31T12:00:00+00:00",
        }

    def test_lifecycle_record_accepts_boolean_and_aware_iso_timestamp(self):
        _validate_records(self.spec, [self.record])

    def test_datetime_export_uses_canonical_iso_timestamp(self):
        value = datetime(2026, 8, 31, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(_json_compatible(value), "2026-08-31T12:00:00+00:00")

    def test_lifecycle_record_rejects_non_boolean_stale_flag(self):
        with self.assertRaisesRegex(ValueError, "invalid is_stale"):
            _validate_records(self.spec, [{**self.record, "is_stale": 0}])

    def test_lifecycle_record_rejects_invalid_or_naive_timestamp(self):
        for value in ("not-a-date", "2026-08-31T12:00:00", "2026-08-31 12:00:00+00:00", ""):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "invalid last_seen"):
                _validate_records(self.spec, [{**self.record, "last_seen": value}])
