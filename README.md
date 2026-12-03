# Ecobee Unified

Each thermostat mapping adds a climate with HomeKit controls and Ecobee vendor
features, equipment stage, minimum fan runtime, and source health to the existing
HomeKit device. Combine equivalent room and contextual readings with
[read-only datapoints](docs/user-guide.md#centralize-other-datapoints).

## Is it suitable for my installation?

You need Home Assistant Core **2026.11.3 or later**, plus a working HomeKit Device
climate and Ecobee climate whose registry identities match the same physical
thermostat. Unified accepts no account credentials and cannot replace an
unavailable source integration.

## Start here

- [Operating guide](docs/user-guide.md) for installation, controls, and troubleshooting.
- [Runtime contract](docs/architecture.md) for source selection, commands, and recovery.
- [Contributor guide](docs/development.md) for validation and releases.
- [Upstream reference](docs/upstream-contracts.md) for source API assumptions.
- [Releases and downloads](https://github.com/ItsColby/ecobee-unified/releases).
- [Report a problem](docs/user-guide.md#collect-a-useful-problem-report).

The project uses the [MIT License](LICENSE).
