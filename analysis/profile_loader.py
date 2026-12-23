import argparse
import hashlib
import json
import os
import sys
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml

from constants import AUTHORITY_NAMES


CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"
BASE_PROFILE = CONFIG_DIR / "monitoring_profile.yaml"
LOCAL_PROFILE = CONFIG_DIR / "monitoring_profile.local.yaml"
SCHEMA_VERSION = 1
STRATEGIES = ("full_classification", "presumptive_include")

_PROFILE_FIELDS = {
    "schema_version": int,
    "profile_id": str,
    "profile_version": int,
    "language": str,
    "jurisdiction": str,
    "purpose": str,
    "selection_policy": {
        "priority": str, "include_uncertain": bool, "allow_multiple_topics": bool,
        "title_stage_labels": [str], "content_stage_labels": [str], "rules": [str],
        "ambiguous_titles": {"action": str, "examples": [str], "rule": str},
    },
    "authorities": dict,
    "strategy_definitions": dict.fromkeys(STRATEGIES, str),
    "topics": dict,
    "exclusions": {
        "mode": str, "override_if_any_enabled_topic_applies": bool, "rules": [str],
        "standalone_out_of_scope": [str], "clarification": str,
    },
    "analysis_requirements": {
        "source_grounded_only": bool, "require_source_references": bool,
        "summary_language": str, "summary_paragraphs": int, "target_words": [int],
        "required_summary_fields": [str], "effective_date_policy": str,
        "evidence_policy": str, "incomplete_source_action": str, "coverage_policy": str,
    },
    "reporting": {
        "attach_full_report": bool, "include_manual_review_section": bool,
        "report_unprocessed_documents": bool, "empty_result_only_when_analysis_complete": bool,
        "on_ai_failure": str, "include_ai_disclaimer": bool,
    },
}
_TYPE_NAMES = {str: "непустая строка", int: "целое число", bool: "true или false",
               dict: "словарь", list: "список"}


class ProfileError(ValueError):
    """The monitoring profile could not be read, validated, or updated."""


def _require_type(value, expected, path):
    if type(value) is not expected or (expected is str and not value.strip()):
        raise ProfileError(f"{path}: требуется {_TYPE_NAMES[expected]}.")


def _validate(value, schema, path):
    if isinstance(schema, dict):
        _require_type(value, dict, path)
        for key, field_type in schema.items():
            if key not in value:
                raise ProfileError(f"{path}.{key}: обязательное поле отсутствует.")
            _validate(value[key], field_type, f"{path}.{key}")
        for key in value.keys() - schema.keys():
            raise ProfileError(f"{path}.{key}: неизвестное поле.")
    elif isinstance(schema, list):
        _require_type(value, list, path)
        for index, item in enumerate(value):
            _validate(item, schema[0], f"{path}[{index}]")
    else:
        _require_type(value, schema, path)


def _iter_topics(profile):
    for group_id, group in profile["topics"].items():
        for topic_id, topic in group["directions"].items():
            yield group_id, topic_id, topic


def _validate_profile(profile):
    _require_type(profile, dict, "профиль")
    version = profile.get("schema_version")
    if type(version) is int and version != SCHEMA_VERSION:
        raise ProfileError(f"Неподдерживаемая версия схемы: {version}. Поддерживается {SCHEMA_VERSION}.")
    _validate(profile, _PROFILE_FIELDS, "профиль")
    if profile["profile_version"] < 1:
        raise ProfileError("profile_version: требуется положительное число.")

    authorities = profile["authorities"]
    if "default_strategy" not in authorities:
        raise ProfileError("authorities.default_strategy: обязательное поле отсутствует.")
    for authority_id, setting in authorities.items():
        path = f"authorities.{authority_id}"
        if authority_id == "default_strategy":
            strategy = setting
            _require_type(strategy, str, path)
        else:
            _check_authority(authority_id)
            _validate(setting, {"name": str, "strategy": str}, path)
            strategy = setting["strategy"]
        if strategy not in STRATEGIES:
            raise ProfileError(f"{path}: неизвестная стратегия {strategy!r}.")

    topics = profile["topics"]
    if not topics:
        raise ProfileError("topics: требуется хотя бы одна группа направлений.")
    for group_id, group in topics.items():
        _require_type(group_id, str, "ID группы")
        _validate(group, {"label": str, "directions": dict}, f"topics.{group_id}")
    seen = set()
    for group_id, topic_id, topic in _iter_topics(profile):
        path = f"topics.{group_id}.directions.{topic_id}"
        _require_type(topic_id, str, "ID направления")
        if topic_id in seen:
            raise ProfileError(f"{path}: повторяющийся ID направления.")
        seen.add(topic_id)
        _validate(topic, {"enabled": bool, "label": str, "scope": str}, path)
    if not seen:
        raise ProfileError("topics: требуется хотя бы одно направление.")

    selection = profile["selection_policy"]
    requirements = profile["analysis_requirements"]
    if selection["ambiguous_titles"]["action"] not in selection["title_stage_labels"]:
        raise ProfileError("ambiguous_titles.action: значение отсутствует в title_stage_labels.")
    if requirements["incomplete_source_action"] not in selection["content_stage_labels"]:
        raise ProfileError("incomplete_source_action: значение отсутствует в content_stage_labels.")
    limits = requirements["target_words"]
    if len(limits) != 2 or not 0 < limits[0] <= limits[1]:
        raise ProfileError("target_words: требуются две положительные границы в порядке возрастания.")
    if requirements["summary_paragraphs"] < 1:
        raise ProfileError("summary_paragraphs: требуется положительное число.")


def _check_yaml_keys(node, active, visited):
    if node in active:
        raise ProfileError("Циклическая ссылка YAML.")
    if node in visited:
        return
    active.add(node)
    if isinstance(node, yaml.MappingNode):
        keys = set()
        for key, child in node.value:
            line = key.start_mark.line + 1
            if not isinstance(key, yaml.ScalarNode) or key.tag != "tag:yaml.org,2002:str":
                raise ProfileError(f"Строка {line}: ключ YAML должен быть строкой.")
            if key.value in keys:
                raise ProfileError(f"Строка {line}: повторяющийся ключ YAML {key.value!r}.")
            keys.add(key.value)
            _check_yaml_keys(child, active, visited)
    elif isinstance(node, yaml.SequenceNode):
        for child in node.value:
            _check_yaml_keys(child, active, visited)
    active.remove(node)
    visited.add(node)


def _effective_path():
    try:
        LOCAL_PROFILE.lstat()
    except FileNotFoundError:
        return BASE_PROFILE
    except OSError as error:
        raise ProfileError(f"Не удалось проверить локальный профиль {LOCAL_PROFILE}: {error}") from error
    return LOCAL_PROFILE


def _load(path):
    try:
        source = path.read_text(encoding="utf-8-sig")
        _check_yaml_keys(yaml.compose(source, Loader=yaml.SafeLoader), set(), set())
        profile = yaml.safe_load(source)
        _validate_profile(profile)
    except (yaml.YAMLError, RecursionError) as error:
        mark = getattr(error, "problem_mark", None)
        location = f", строка {mark.line + 1}, столбец {mark.column + 1}" if mark else ""
        raise ProfileError(f"{path}{location}: некорректный YAML.") from error
    except (OSError, UnicodeError, ProfileError) as error:
        raise ProfileError(f"{path}: {error}") from error
    return profile


def load_profile():
    """Read the local profile when it exists, otherwise the base profile."""
    return _load(_effective_path())


def profile_hash(profile):
    """Hash effective values without depending on YAML comments or mapping order."""
    canonical = json.dumps(profile, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def profile_matches(profile, digest):
    """Accept value hashes and older exports that hashed the original YAML bytes."""
    if digest == profile_hash(profile):
        return True
    path = _effective_path()
    return hashlib.sha256(path.read_bytes()).hexdigest() == digest and _load(path) == profile


def enabled_topics(profile):
    return [
        {"id": topic_id, "group_id": group_id, "label": topic["label"], "scope": topic["scope"]}
        for group_id, topic_id, topic in _iter_topics(profile) if topic["enabled"]
    ]


def _check_authority(authority_id):
    if not isinstance(authority_id, str) or authority_id not in AUTHORITY_NAMES:
        raise ProfileError(f"Неизвестный GUID органа власти: {authority_id!r}.")


def authority_strategy(profile, authority_id):
    _check_authority(authority_id)
    authorities = profile["authorities"]
    setting = authorities.get(authority_id)
    return setting["strategy"] if setting else authorities["default_strategy"]


def build_monitoring_criteria(profile, authority_ids):
    """Build criteria for one authority or a list of matched authorities."""
    if isinstance(authority_ids, str):
        ids = [authority_ids]
    elif isinstance(authority_ids, (list, tuple)):
        ids = authority_ids
    else:
        raise ProfileError("Ожидается GUID органа власти или список GUID.")
    if not ids:
        raise ProfileError("Для критериев требуется хотя бы один GUID органа власти.")
    strategies = [authority_strategy(profile, authority_id) for authority_id in ids]
    strategy = max(strategies, key=STRATEGIES.index)
    return {
        "purpose": profile["purpose"],
        "enabled_topics": enabled_topics(profile),
        "authority_ids": list(dict.fromkeys(ids)),
        "strategy": strategy,
        "strategy_description": profile["strategy_definitions"][strategy],
        "selection_policy": deepcopy(profile["selection_policy"]),
        "exclusions": deepcopy(profile["exclusions"]),
        "analysis_requirements": deepcopy(profile["analysis_requirements"]),
        "reporting": deepcopy(profile["reporting"]),
    }


def criteria_for_document(profile, document):
    matched = document.get("matchedAuthorityIds")
    if matched is not None and not isinstance(matched, list):
        raise ProfileError("matchedAuthorityIds: требуется список GUID органов власти.")
    authority_ids = matched or [document.get("signatoryAuthorityId")]
    return build_monitoring_criteria(profile, authority_ids)


@contextmanager
def _profile_lock():
    with LOCAL_PROFILE.with_suffix(".yaml.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def _save_local(profile):
    _validate_profile(profile)
    temporary_path = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=LOCAL_PROFILE.parent,
            prefix=f".{LOCAL_PROFILE.name}.", suffix=".tmp", delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            yaml.safe_dump(profile, temporary, allow_unicode=True, sort_keys=False)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, LOCAL_PROFILE)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def set_topic_enabled(topic_id, enabled):
    try:
        with _profile_lock():
            profile = load_profile()
            for group_id, current_id, topic in _iter_topics(profile):
                if current_id == topic_id:
                    group = profile["topics"][group_id]
                    # Replace mappings on this path so YAML aliases cannot change another direction.
                    directions = {**group["directions"], topic_id: {**topic, "enabled": enabled}}
                    profile["topics"] = {**profile["topics"], group_id: {**group, "directions": directions}}
                    _save_local(profile)
                    return
            raise ProfileError(f"Неизвестный ID направления: {topic_id}.")
    except (OSError, yaml.YAMLError) as error:
        raise ProfileError(f"Не удалось записать локальный профиль {LOCAL_PROFILE}: {error}") from error


class _RussianHelp(argparse.HelpFormatter):
    def add_usage(self, usage, actions, groups, prefix=None):
        super().add_usage(usage, actions, groups, prefix="Использование: ")


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, add_help=False, formatter_class=_RussianHelp, **kwargs)
        self.add_argument_group("Параметры").add_argument(
            "-h", "--help", action="help", help="Показать справку.",
        )

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, "Ошибка: неверная команда или аргументы. Используйте --help.\n")


def main(argv=None):
    parser = _Parser(prog="python -m analysis.profile_loader", description="Профиль юридического мониторинга.")
    commands = parser.add_subparsers(dest="command", title="Команды", metavar="КОМАНДА", required=True)
    commands.add_parser("validate", help="Проверить действующий профиль и вывести его хеш.")
    commands.add_parser("list", help="Показать направления, описания и их состояние.")
    commands.add_parser("show", help="Показать действующий профиль.")
    for action, description in (("enable", "Включить направление."), ("disable", "Отключить направление.")):
        command = commands.add_parser(action, help=description, description=description)
        command.add_argument_group("Аргументы").add_argument("topic_id", metavar="TOPIC_ID", help="ID направления.")
    args = parser.parse_args(argv)

    try:
        if args.command in ("enable", "disable"):
            enabled = args.command == "enable"
            set_topic_enabled(args.topic_id, enabled)
            state = "включено" if enabled else "отключено"
            print(f"Направление {args.topic_id} {state} в локальном профиле.")
            return 0

        path = _effective_path()
        profile = _load(path)
        if args.command == "validate":
            print(f"Профиль корректен: {path}")
            print(f"Включено направлений: {len(enabled_topics(profile))}. SHA-256: {profile_hash(profile)}")
        elif args.command == "list":
            for _, topic_id, topic in _iter_topics(profile):
                state = "включено" if topic["enabled"] else "отключено"
                print(f"{topic_id} [{state}] {topic['label']} — {topic['scope']}")
        else:
            print(yaml.safe_dump(profile, allow_unicode=True, sort_keys=False), end="")
    except ProfileError as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
