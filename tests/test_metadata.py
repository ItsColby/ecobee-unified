"""Static contracts for public metadata and translations."""

from __future__ import annotations

import ast
import json
import re
import tomllib
import unittest
from pathlib import Path

import yaml

from custom_components.ecobee_unified.sensor import EQUIPMENT_STAGE_OPTIONS

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "ecobee_unified"


def _core_pin(pyproject: Path) -> str:
    """Read the one stable exact Core pin in the ha-current dependency group."""
    group = tomllib.loads(pyproject.read_text(encoding="utf-8"))["dependency-groups"][
        "ha-current"
    ]
    pins = []
    for requirement in group:
        if not re.match(
            r"homeassistant(?=[^A-Za-z0-9_.-]|$)", requirement, re.IGNORECASE
        ):
            continue
        match = re.fullmatch(
            r"homeassistant\s*==\s*([0-9]{4}\.(?:[1-9]|1[0-2])\.(?:0|[1-9][0-9]*))",
            requirement,
            re.IGNORECASE,
        )
        if match is None:
            raise AssertionError(
                "ha-current must use an unconditional stable exact Home Assistant pin"
            )
        pins.append(match.group(1))
    if len(pins) != 1:
        raise AssertionError("ha-current must contain exactly one Home Assistant pin")
    return pins[0]


class MetadataTests(unittest.TestCase):
    def test_every_enum_option_has_a_translation(self) -> None:
        path = COMPONENT / "translations" / "en.json"
        translations = json.loads(path.read_text(encoding="utf-8"))
        states = translations["entity"]["sensor"]["equipment_stage"]["state"]
        self.assertEqual(set(EQUIPMENT_STAGE_OPTIONS), set(states))
        self.assertTrue(all(states.values()))

    def test_declared_minimum_matches_pinned_core(self) -> None:
        pinned = _core_pin(ROOT / "pyproject.toml")
        hacs = json.loads((ROOT / "hacs.json").read_text(encoding="utf-8"))
        self.assertEqual(hacs["homeassistant"], pinned)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn(hacs["homeassistant"], readme)
        core_refs = re.compile(
            r"(?:github\.com/home-assistant/core/(?:tree|blob)"
            r"|raw\.githubusercontent\.com/home-assistant/core)/([0-9][^/\s)\]]*)"
        )
        found = 0
        for doc in [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]:
            for match in core_refs.finditer(doc.read_text(encoding="utf-8")):
                found += 1
                self.assertEqual(match.group(1), pinned, doc)
        self.assertGreater(found, 0)

    def test_reconfigure_menu_has_complete_runtime_translations(self) -> None:
        constants = ast.parse((COMPONENT / "const.py").read_text(encoding="utf-8"))
        menu_options = next(
            ast.literal_eval(node.value)
            for node in constants.body
            if isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "RECONFIGURE_MENU_OPTIONS"
        )
        self.assertFalse((COMPONENT / "strings.json").exists())
        translations = json.loads(
            (COMPONENT / "translations" / "en.json").read_text(encoding="utf-8")
        )
        reconfigure = translations["config"]["step"]["reconfigure"]
        self.assertTrue(reconfigure["title"].strip())
        self.assertTrue(reconfigure["description"].strip())
        labels = reconfigure["menu_options"]
        self.assertEqual(set(menu_options), set(labels))
        self.assertTrue(all(label.strip() for label in labels.values()))

    def test_user_facing_fields_have_nonblank_descriptions(self) -> None:
        path = COMPONENT / "translations" / "en.json"
        translations = json.loads(path.read_text(encoding="utf-8"))
        for owner in ("config", "options"):
            for step_name, step in translations[owner]["step"].items():
                data = step.get("data", {})
                if not data:
                    continue
                descriptions = step.get("data_description", {})
                self.assertEqual(set(data), set(descriptions), (path, step_name))
                self.assertTrue(
                    all(value.strip() for value in descriptions.values()),
                    (path, step_name),
                )

    def test_services_icons_and_translations_agree(self) -> None:
        translations = json.loads(
            (COMPONENT / "translations" / "en.json").read_text(encoding="utf-8")
        )
        icons = json.loads((COMPONENT / "icons.json").read_text(encoding="utf-8"))
        services = yaml.safe_load(
            (COMPONENT / "services.yaml").read_text(encoding="utf-8")
        )
        self.assertTrue(services)
        undescribed = [
            f"{action}.{field}"
            for action, spec in services.items()
            for field, field_spec in spec.get("fields", {}).items()
            if not str(field_spec.get("description", "")).strip()
        ]
        self.assertEqual([], undescribed)

        self.assertNotIn("[%key:", json.dumps(translations))
        self.assertEqual(set(services), set(icons.get("services", {})))
        for platform, keys in icons.get("entity", {}).items():
            self.assertLessEqual(
                set(keys), set(translations["entity"].get(platform, {})), platform
            )
