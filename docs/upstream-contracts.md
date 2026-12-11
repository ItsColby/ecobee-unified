# Upstream contracts

The sources below match the [supported Core pin](development.md#maintain-the-support-contract).

## Source assumptions and their limits

| Boundary | Upstream contract | Local enforcement or interpretation |
| --- | --- | --- |
| Physical thermostat identity | HomeKit supplies the accessory serial as device `serial_number`. Ecobee identifies its thermostat device with `("ecobee", thermostat["identifier"])`. See [HomeKit connection][hk-connection] and [Ecobee climate][ec-climate]. | [Identity proof](architecture.md#establish-identity-before-combining-sources). |
| Entity references and device linking | Core resolves entity registry references and exposes the source device through [`async_entity_id_to_device`][device-helper]. | [Registry behavior](architecture.md#keep-configuration-and-entity-identity-stable). |
| HomeKit temperature sensor role | A [HomeKit characteristic entity][hk-entity] builds its unique ID as `{accessory}_{aid}_{service iid}_{characteristic iid}`, and the device model is the accessory's reported model. The ecobee thermostat's `EBERS41` model and the `_1_16_19` characteristic suffix are accessory-specific values, not a documented interface. | [Datapoint temperature roles](../custom_components/ecobee_unified/datapoints.py) read a HomeKit sensor ending in `_1_16_19` as the control temperature and one on an `EBERS41` device as the physical temperature. If upstream or the firmware changes either value, those sensors get no role and a datapoint that requires one fails with `temperature_semantic_mismatch`. |
| Climate temperature semantics | [HomeKit climate][hk-climate] reads the local current-temperature characteristic in Celsius. [Ecobee climate][ec-climate] reads `runtime.actualTemperature / 10.0` in Fahrenheit. Ecobee defines `actualTemperature` as its displayed temperature, which can reflect feels-like processing. `rawTemperature` is a separate dry-bulb field. See the [Runtime object][ec-runtime]. | Cloud fallback preserves the cloud climate's meaning. An upstream characteristic name alone cannot establish [local sensor equivalence](architecture.md#precise-temperature-needs-local-evidence-to-recover). |
| Climate serialization and setpoints | The [Core climate base][climate-base] supplies `temperature_unit` and rounds serialized temperatures in the configured unit using the entity's precision (by default tenths in Celsius and whole degrees in Fahrenheit). | [Local units and precision](architecture.md#preserve-units-reject-impossible-shapes-and-bound-derived-meaning), [target fields](architecture.md#select-each-field-independently), and [published-state validation](development.md#work-on-one-change). |
| HomeKit write granularity | The thermostat adapter omits `target_temp_step`. Its writer normalizes writes to the characteristic's advertised bounds and native step through [aiohomekit 4.0.1][hk-current-manifest]. See [the conversion][hk-current-conversion]. | This evidence supports the [step fallback](architecture.md#preserve-units-reject-impossible-shapes-and-bound-derived-meaning). Normalization may change the requested increment and cannot confirm that the accessory applied it. |
| HomeKit Current Mode | The [select implementation][hk-select] exposes `home`, `sleep`, and `away`, with translation key `ecobee_mode`. Selecting an option writes the hold-schedule characteristic. Observing Current Mode uses a different characteristic. | [Source role](architecture.md#establish-identity-before-combining-sources) and [confirming observation](architecture.md#route-by-operation-then-observe-the-designated-source). |
| HomeKit Clear Hold | The [button implementation][hk-button] marks Clear Hold with translation key `clear_hold`. Pressing toggles the characteristic. HomeKit monitors no characteristic that confirms the effect. | [Legacy exception](architecture.md#establish-identity-before-combining-sources) and [submission status](architecture.md#route-by-operation-then-observe-the-designated-source). |
| Air-quality quantity and unit | [Ecobee sensors][ec-sensor] expose `actualAQScore` as AQI without a unit, `actualCO2` as CO₂ in ppm, and `actualVOC` as VOC in µg/m³. The [Runtime object][ec-runtime] omits those three keys. The capability name `vocPPM` does not define the HA sensor's unit. Ecobee describes its [displayed VOC and CO₂ values as estimates][ec-air-quality]. | [Air-quality source contracts](architecture.md#establish-identity-before-combining-sources). These estimates have no established equivalence to regulatory outdoor AQI. |
| Observation timestamps | [`State.last_reported`][state-reported] tracks reports even when a value does not change. The pinned [event helper][event-helper] provides entity-filtered state-report subscriptions alongside state-change events. | [Freshness and unchanged reports](architecture.md#separate-loss-of-data-from-loss-of-a-capability). |
| Cloud actions and notifications | [Ecobee services][ec-services] own vendor schemas for `ecobee` actions targeting climates. [Ecobee notify][ec-notify] is a `NotifyEntity` that sends messages to its thermostat without a title via [`notify.send_message`][notify-base]. | [Writer eligibility and confirmation](architecture.md#route-by-operation-then-observe-the-designated-source). |

## Cancellation during global setup

In [pinned Core][core-setup], `async_setup_component` caches a failed or
cancelled global setup future. Entry cancellation during global initialization
can therefore block a retry in the same Home Assistant instance. Unified
leaves that cache alone and performs
[entry cleanup](architecture.md#keep-configuration-and-entity-identity-stable).
After global setup completes, cancellation must still allow a clean entry
reload.

[hk-connection]: https://raw.githubusercontent.com/home-assistant/core/2026.12.2/homeassistant/components/homekit_controller/connection.py
[hk-climate]: https://raw.githubusercontent.com/home-assistant/core/2026.12.2/homeassistant/components/homekit_controller/climate.py
[hk-select]: https://raw.githubusercontent.com/home-assistant/core/2026.12.2/homeassistant/components/homekit_controller/select.py
[hk-button]: https://raw.githubusercontent.com/home-assistant/core/2026.12.2/homeassistant/components/homekit_controller/button.py
[hk-current-manifest]: https://raw.githubusercontent.com/home-assistant/core/2026.12.2/homeassistant/components/homekit_controller/manifest.json
[hk-current-conversion]: https://raw.githubusercontent.com/Jc2k/aiohomekit/4.0.1/aiohomekit/model/characteristics/characteristic.py
[hk-entity]: https://raw.githubusercontent.com/home-assistant/core/2026.12.2/homeassistant/components/homekit_controller/entity.py
[ec-climate]: https://raw.githubusercontent.com/home-assistant/core/2026.12.2/homeassistant/components/ecobee/climate.py
[ec-services]: https://raw.githubusercontent.com/home-assistant/core/2026.12.2/homeassistant/components/ecobee/services.py
[ec-sensor]: https://raw.githubusercontent.com/home-assistant/core/2026.12.2/homeassistant/components/ecobee/sensor.py
[ec-notify]: https://raw.githubusercontent.com/home-assistant/core/2026.12.2/homeassistant/components/ecobee/notify.py
[ec-runtime]: https://www.ecobee.com/home/developer/api/documentation/v1/objects/Runtime.shtml
[ec-air-quality]: https://www.ecobee.com/en-us/citizen/five-ways-to-improve-air-quality-in-your-home/
[climate-base]: https://raw.githubusercontent.com/home-assistant/core/2026.12.2/homeassistant/components/climate/entity.py
[notify-base]: https://raw.githubusercontent.com/home-assistant/core/2026.12.2/homeassistant/components/notify/__init__.py
[device-helper]: https://raw.githubusercontent.com/home-assistant/core/2026.12.2/homeassistant/helpers/device.py
[event-helper]: https://raw.githubusercontent.com/home-assistant/core/2026.12.2/homeassistant/helpers/event.py
[state-reported]: https://developers.home-assistant.io/blog/2024/03/20/state_reported_timestamp/

[core-setup]: https://raw.githubusercontent.com/home-assistant/core/2026.12.2/homeassistant/setup.py
