import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import yaml

from analysis import profile_loader as loader


class MonitoringProfileTests(unittest.TestCase):
    government = "8005d8c9-4b6d-48d3-861a-2a37e69fccb3"
    president = "225698f1-cfbc-4e42-9caa-32f9f7403211"
    digital = "1ac1ee36-2621-4c4f-917f-9bffc35d4671"
    regulator = "bc7a65a3-80ef-4c88-8214-3ec5b29f9997"
    competition = "392535cd-eadc-4475-a986-a38f2f10d9fa"
    security = "8fff7a3b-ed5f-490d-aa68-f90efab6e0e5"
    unknown = "00000000-0000-0000-0000-000000000000"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name) / "monitoring_profile.yaml"
        self.local = self.base.with_name("monitoring_profile.local.yaml")
        self.base.write_bytes(loader.BASE_PROFILE.read_bytes())
        for patcher in (
            patch.object(loader, "BASE_PROFILE", self.base),
            patch.object(loader, "LOCAL_PROFILE", self.local),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def write_local(self, profile):
        self.local.write_text(yaml.safe_dump(profile, allow_unicode=True), encoding="utf-8")

    def cli(self, *args):
        output, errors = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            try:
                status = loader.main(args)
            except SystemExit as error:
                status = error.code
        return status, output.getvalue(), errors.getvalue()

    def test_loads_the_agreed_profile_with_25_directions(self):
        profile = loader.load_profile()
        self.assertEqual(profile["schema_version"], 1)
        self.assertEqual(profile["profile_id"], "telecom_legal_monitoring")
        topics = loader.enabled_topics(profile)
        self.assertEqual(len(topics), 25)
        self.assertEqual(len({topic["id"] for topic in topics}), 25)
        self.assertTrue(all(topic["label"] and topic["scope"] for topic in topics))
        self.assertEqual(loader.load_profile(), yaml.safe_load(self.base.read_text(encoding="utf-8-sig")))

    def test_local_profile_replaces_base_even_from_another_directory(self):
        profile = loader.load_profile()
        profile["purpose"] = "Локальная цель"
        self.write_local(profile)
        original_directory = Path.cwd()
        try:
            os.chdir(self.base.parent)
            self.assertEqual(loader.load_profile(), profile)
        finally:
            os.chdir(original_directory)

    def test_corrupt_yaml_never_falls_back_to_base(self):
        for text, message in (
            ("schema_version: [", "некорректный YAML"),
            ("schema_version: 1\nschema_version: 1\n", "повторяющийся ключ"),
            ("topics:\n  group:\n    enabled: true\n    enabled: false\n", "повторяющийся ключ"),
            ('!!python/object/apply:builtins.len [example]', "некорректный YAML"),
            ("topics: &topics {recursive: *topics}\n", "Циклическая ссылка"),
        ):
            with self.subTest(text=text):
                self.local.write_text(text, encoding="utf-8")
                with self.assertRaisesRegex(loader.ProfileError, message):
                    loader.load_profile()
                status, _, error = self.cli("enable", "civil_law")
                self.assertEqual(status, 1)
                self.assertIn(self.local.name, error)
                self.assertEqual(self.local.read_text(encoding="utf-8"), text)

    def test_validates_required_fields_types_schema_and_strategy(self):
        base = loader.load_profile()
        for location, field, value, message in (
            ((), "purpose", None, "обязательное поле"),
            ((), "schema_version", 2, "Неподдерживаемая версия"),
            ((), "schema_version", True, "целое число"),
            (("selection_policy",), "rules", "одно правило", "список"),
            (("selection_policy",), "include_uncertain", "true", "true или false"),
            (("analysis_requirements",), "target_words", [100, 50], "границы"),
            (("authorities",), "default_strategy", "unrecognized", "неизвестная стратегия"),
            (("authorities", self.digital), "strategy", "unrecognized", "неизвестная стратегия"),
            (("topics", "general_legal", "directions", "civil_law"), "scope", None, "обязательное поле"),
        ):
            with self.subTest(location=location, field=field):
                profile = deepcopy(base)
                section = profile
                for key in location:
                    section = section[key]
                if value is None:
                    del section[field]
                else:
                    section[field] = value
                self.write_local(profile)
                with self.assertRaisesRegex(loader.ProfileError, message):
                    loader.load_profile()

    def test_rejects_duplicate_topic_ids_and_unknown_authorities(self):
        profile = loader.load_profile()
        profile["topics"]["telecom"]["directions"]["civil_law"] = (
            profile["topics"]["general_legal"]["directions"]["civil_law"]
        )
        self.write_local(profile)
        with self.assertRaisesRegex(loader.ProfileError, "повторяющийся ID"):
            loader.load_profile()
        del profile["topics"]["telecom"]["directions"]["civil_law"]
        profile["authorities"][self.unknown] = {"name": "Неизвестный орган", "strategy": "full_classification"}
        self.write_local(profile)
        with self.assertRaisesRegex(loader.ProfileError, "Неизвестный GUID"):
            loader.load_profile()

    def test_toggle_creates_local_profile_and_changes_only_requested_flag(self):
        checksum = hashlib.sha256(self.base.read_bytes()).hexdigest()
        expected = loader.load_profile()
        self.assertEqual(self.cli("disable", "civil_law")[0], 0)
        expected["topics"]["general_legal"]["directions"]["civil_law"]["enabled"] = False
        self.assertEqual(loader.load_profile(), expected)
        self.assertEqual(len(loader.enabled_topics(expected)), 24)
        self.assertEqual(self.cli("enable", "civil_law")[0], 0)
        expected["topics"]["general_legal"]["directions"]["civil_law"]["enabled"] = True
        self.assertEqual(loader.load_profile(), expected)
        self.assertEqual(hashlib.sha256(self.base.read_bytes()).hexdigest(), checksum)

    def test_unknown_topic_does_not_create_a_local_profile(self):
        status, _, error = self.cli("disable", "unknown_topic")
        self.assertEqual(status, 1)
        self.assertIn("Неизвестный ID направления", error)
        self.assertFalse(self.local.exists())

    def test_replace_failure_keeps_files_and_removes_temporary_output(self):
        self.cli("disable", "civil_law")
        original = self.local.read_bytes()
        base = self.base.read_bytes()
        with patch("analysis.profile_loader.os.replace", side_effect=PermissionError("denied")):
            status, _, error = self.cli("enable", "civil_law")
        self.assertEqual(status, 1)
        self.assertIn("Не удалось записать локальный профиль", error)
        self.assertEqual(self.local.read_bytes(), original)
        self.assertEqual(self.base.read_bytes(), base)
        self.assertEqual(list(self.base.parent.glob(".monitoring_profile.local.yaml.*.tmp")), [])

    def test_hash_depends_on_values_instead_of_mapping_order_or_yaml_comments(self):
        profile = loader.load_profile()
        baseline = loader.profile_hash(profile)
        reordered = dict(reversed(list(profile.items())))
        self.local.write_text("# Комментарий\n" + yaml.safe_dump(reordered, allow_unicode=True), encoding="utf-8")
        self.assertEqual(loader.profile_hash(loader.load_profile()), baseline)
        profile["selection_policy"]["rules"].append("Локальное дополнение.")
        self.assertNotEqual(loader.profile_hash(profile), baseline)
        self.assertEqual(len(baseline), 64)

    def test_builds_criteria_for_each_tracked_authority(self):
        profile = loader.load_profile()
        expected = {
            self.president: "full_classification", self.government: "full_classification",
            self.digital: "presumptive_include", self.regulator: "presumptive_include",
            self.competition: "full_classification", self.security: "full_classification",
        }
        for authority_id, strategy in expected.items():
            with self.subTest(authority=authority_id):
                criteria = loader.build_monitoring_criteria(profile, authority_id)
                self.assertEqual(criteria["strategy"], strategy)
                self.assertEqual(criteria["purpose"], profile["purpose"])
                self.assertEqual(len(criteria["enabled_topics"]), 25)
                self.assertEqual(criteria["selection_policy"], profile["selection_policy"])
                self.assertEqual(criteria["exclusions"], profile["exclusions"])
                self.assertEqual(criteria["analysis_requirements"], profile["analysis_requirements"])
                self.assertEqual(criteria["reporting"], profile["reporting"])

        with self.assertRaisesRegex(loader.ProfileError, "Неизвестный GUID"):
            loader.authority_strategy(profile, self.unknown)
        del profile["authorities"][self.regulator]
        self.assertEqual(loader.authority_strategy(profile, self.regulator), profile["authorities"]["default_strategy"])

    def test_uses_most_conservative_of_matched_authorities_only_and_keeps_other_topics(self):
        loader.set_topic_enabled("civil_law", False)
        profile = loader.load_profile()
        for ids in ([self.government, self.digital], [self.digital, self.government, self.digital]):
            criteria = loader.criteria_for_document(profile, {
                "signatoryAuthorityId": self.president, "matchedAuthorityIds": ids,
            })
            self.assertEqual(criteria["strategy"], "presumptive_include")
            self.assertEqual(criteria["authority_ids"], list(dict.fromkeys(ids)))
            active = {topic["id"] for topic in criteria["enabled_topics"]}
            self.assertNotIn("civil_law", active)
            self.assertIn("contract_law", active)
            self.assertTrue(criteria["exclusions"]["override_if_any_enabled_topic_applies"])

        fallback = loader.criteria_for_document(profile, {"signatoryAuthorityId": self.security})
        self.assertEqual(fallback["strategy"], "full_classification")
        with self.assertRaisesRegex(loader.ProfileError, "Неизвестный GUID"):
            loader.criteria_for_document(profile, {"matchedAuthorityIds": [self.digital, self.unknown]})

    def test_cli_validate_list_show_and_help(self):
        expected = loader.load_profile()
        status, output, _ = self.cli("validate")
        self.assertEqual(status, 0)
        self.assertIn("25", output)
        self.assertIn(loader.profile_hash(expected), output)
        self.assertIn("civil_law [включено]", self.cli("list")[1])
        self.assertEqual(yaml.safe_load(self.cli("show")[1]), expected)
        self.assertIn("Использование:", self.cli("--help")[1])
        self.assertIn("Ошибка:", self.cli("enable")[2])

    def test_parallel_processes_keep_both_changes(self):
        worker = """
import sys
from pathlib import Path
from analysis import profile_loader as loader
loader.BASE_PROFILE = Path(sys.argv[1])
loader.LOCAL_PROFILE = Path(sys.argv[2])
raise SystemExit(loader.main(['disable', sys.argv[3]]))
"""

        def disable(topic):
            return subprocess.run(
                [sys.executable, "-B", "-X", "utf8", "-c", worker, str(self.base), str(self.local), topic],
                cwd=Path(loader.__file__).resolve().parents[1],
                capture_output=True, encoding="utf-8", timeout=20,
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(disable, ("civil_law", "contract_law")))
        for result in results:
            self.assertEqual(result.returncode, 0, result.stderr)
        active = {topic["id"] for topic in loader.enabled_topics(loader.load_profile())}
        self.assertEqual(len(active), 23)
        self.assertTrue({"civil_law", "contract_law"}.isdisjoint(active))
