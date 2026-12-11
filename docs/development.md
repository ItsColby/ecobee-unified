# Development

## Validation lanes

The [Validate workflow](../.github/workflows/validate.yaml) owns the
**Release gate**. [Upcoming Core](../.github/workflows/upcoming-core.yaml) is
advisory and omits Hassfest and HACS because neither takes a Core version.

## Work on one change

Run from the repository root.

```bash
python -m pip install --group dev
pre-commit install
pre-commit run --all-files
```

The Home Assistant tests need Linux (or WSL) and Python 3.14. The `ha-current`
[dependency group](../pyproject.toml) pins Core, the test harness and mypy
together; installing only the harness does not establish the intended Core
version.

```bash
python3.14 -m venv .venv
source .venv/bin/activate
python -m pip install --group ha-current
python -m pip check
python -m mypy
python -m pytest tests
```

Use pytest for the complete suite: unittest discovery alone does not collect the
module-level async Home Assistant tests.

Fixtures exercise real Core registries, state machines, and dispatch with
simulated sources and writers. Add a regression as a named row in the table
of the test that owns the behavior, using a named subtest or a pytest
parameter ID. Add a test or module only when no existing test owns the
behavior. For timing and lifecycle changes, cover success and interruption or
late events.
For climate temperature changes, assert both the published state and entity properties.

### Maintain the native help alongside behavior

[`translations/en.json`](../custom_components/ecobee_unified/translations/en.json)
owns the English forms, entity labels, Repairs, and translated action errors.
[`services.yaml`](../custom_components/ecobee_unified/services.yaml) owns action
editor names, descriptions, and selectors.
[`services.py`](../custom_components/ecobee_unified/services.py) defines native
action schemas. Translate integration-defined action errors, except the schemas'
direct date/time format messages. Preserve stable keys and placeholders when
changing explanations. The [metadata tests](../tests/test_metadata.py) check the
native help and Core links.

## Keep public content safe

Keep private fixtures and deployment evidence out of distributable source.
Review new public material and use the [Gitleaks hook](../.pre-commit-config.yaml)
to scan Git history with [the configured rules](../.gitleaks.toml).

## Maintain the support contract

Before adopting a new Core and harness pair, review the affected implementation
at the proposed Core tag and any library a writer relies on. Accessory model,
firmware, and account behavior require
[installation-specific evidence](user-guide.md#verify-an-installation-before-moving-its-consumers).
Manually update the Python pins together, then [validate](#work-on-one-change).
The [auto-merge workflow](../.github/workflows/dependabot-auto-merge.yaml) handles
Dependabot's Actions and pre-commit changes.
Record upstream findings and validation results with the exact commit in its
pull request or release.

## Prepare a release

Releases are immutable [GitHub Releases](https://github.com/ItsColby/ecobee-unified/releases)
whose tag matches the manifest version.
