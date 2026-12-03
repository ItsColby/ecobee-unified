# Operating Ecobee Unified

Verify local control and vendor readings before configuring Unified. Set up
and repair authentication in [HomeKit Device](https://www.home-assistant.io/integrations/homekit_controller/)
and [ecobee](https://www.home-assistant.io/integrations/ecobee/).

## Bring a thermostat into the shared view

Install on the Home Assistant Core version the [README](../README.md) requires. In
**Settings > Marketplace**, select **Add from link**, enter
`https://github.com/ItsColby/ecobee-unified`, select **Add**, then open the
repository and install it. Adding a custom repository asks you to connect GitHub
through device sign-in. The [Marketplace documentation](https://www.home-assistant.io/integrations/marketplace/)
explains custom repositories. Alternatively, copy `custom_components/ecobee_unified`
from a [release](https://github.com/ItsColby/ecobee-unified/releases) into your
Home Assistant configuration, preserving that directory structure. Load the
installed code with a Home Assistant restart before creating the entry.

1. Under **Settings > Devices & services**, choose **Add integration**, then
   **Ecobee Unified**. There is one entry for the entire set of thermostats.
2. Select the HomeKit Device (`homekit_controller`) and Ecobee climates. Use
   each climate once across all mappings. Give each mapping a case-insensitively
   unique name of 1–64 characters after trimming.
3. Select optional sources where useful, using the table below. Enable **Add
   another thermostat** if you need another mapping; otherwise finish setup.

Use each optional source in only one field across all mappings. Follow the
[identity and source rules](architecture.md#establish-identity-before-combining-sources)
to match the climates and verify each optional source's device and role.

| To add | Choose this optional source |
|---|---|
| Home/Sleep/Away preset choices | HomeKit Current Mode select |
| Resume program | HomeKit Clear Hold button. Verify its purpose before mapping it, without pressing an unfamiliar control. |
| Finer current-temperature detail | HomeKit temperature sensor |
| Thermostat display messages | Ecobee notification entity |
| Air quality | Ecobee AQI, CO2 or VOC sensor in its corresponding field |

## Use the thermostat

[Verify the installation](#verify-an-installation-before-moving-its-consumers)
before switching dashboards or automations to the **Unified climate** entity ID.
HomeKit's capabilities determine which standard controls appear, even during
read fallback. See the [writer assignments](architecture.md#route-by-operation-then-observe-the-designated-source).

Use `temperature` for a single target or `target_temp_low` and
`target_temp_high` for a heat/cool range with low at or below high. Use the
displayed temperature unit and bounds, advertised fan modes and presets, and
whole-number humidity targets within the reported bounds.

If the range disappears, check for
[`target_temperature_range_conflict`](architecture.md#select-each-field-independently).

To select cooling, use a Unified climate that advertises `cool` and substitute
its entity ID.

```yaml
action: climate.set_hvac_mode
target:
  entity_id: climate.example_thermostat
data:
  hvac_mode: cool
```

Alongside the climate, **Minimum fan runtime** sets Ecobee's minimum fan minutes
per hour, from 0 to 60 in five-minute increments.

Ecobee’s periodic cloud refresh can leave stage detail a few minutes behind
HomeKit’s local action. If **Equipment stage** shows only **Cooling** or
**Heating**, check `reported_equipment_stage` for cloud detail and
`detail_status` for why it differs. If the sensor is unavailable, check
`reported_equipment_stage` and `equipment_detail_status` on the Unified climate.
See the [stage selection and timestamp rules](architecture.md#keep-current-action-and-reported-stage-coherent).

New AQI, CO2, and VOC entities start disabled because they mirror existing
Ecobee readings. Enable or disable each output in its entity settings.
Existing registry entries keep their setting. Clear the source under **Reconfigure >
Edit thermostat mapping** and save to stop reading it and remove its output.

## Make a deliberate vendor or schedule change

Target a **Unified climate**. Household schedules and automations stay in Home Assistant.

| Task | Action | Required decisions |
|---|---|---|
| Clear a hold | `ecobee_unified.resume_program` | Mapped HomeKit Clear Hold button. The Resume program button makes the same request. |
| Define a vacation | `ecobee_unified.create_vacation` | `vacation_name`, `heat_temp`, and `cool_temp`; optional date/time endpoints and fan settings |
| Remove a vacation | `ecobee_unified.delete_vacation` | `vacation_name` |
| Change occupancy features | `ecobee_unified.set_occupancy_modes` | Boolean `auto_away`, `follow_me`, or both. Omitted policies stay untouched. |
| Change comfort-profile participation | `ecobee_unified.set_sensors_used_in_climate` | `device_ids`, plus `preset_mode` when the current Ecobee climate mode is not the intended profile or cannot be read |

A vacation name must have 1–12 characters after trimming. Unified leaves
duplicate handling to Ecobee. Use the Ecobee writer's temperature unit and
bounds, with heat at or below cool. Pair each `YYYY-MM-DD` date with an `HH:MM:SS`
time. Place the end after the start when supplying both. Ecobee handles omitted
endpoints and interprets times as sent. Fan mode is `auto` (default) or `on`.
Minimum fan time accepts whole minutes from 0 to 60 (default 0).

Choose 1–32 distinct device IDs from the mapped climate's Ecobee config entry.
Verify their thermostat association yourself. A supplied `preset_mode` must have
1–64 characters after trimming. Unified normalizes `Home`, `Away`, and `Sleep`
and forwards other names.

For display messages, target the **Unified notification entity** with
`notify.send_message`. Send nonblank text. Titles are ignored, and success
means the source call returned.

```yaml
action: notify.send_message
target:
  entity_id: notify.example_thermostat_notification
data:
  message: "Please review the vacation settings."
```

### Decide whether an action needs follow-up

Read [`command_confirmation`](architecture.md#distinguish-dispatch-from-confirmation)
on the Unified climate. Reload clears it.

| Readout | What the integration knows |
|---|---|
| `none` | No command has been tracked by this running manager |
| `pending` | The source call or its qualifying observation remains outstanding |
| `confirmed` | The source call succeeded and the designated observer matched the requested state |
| `submitted` | The source call succeeded, but this action has no supported state confirmation |
| `failed` | The source call raised an error; a physical effect is not ruled out |
| `unconfirmed` | The observation deadline expired, the writer await was cancelled, or the manager stopped while the command was pending. The effect is uncertain |

Inspect the source or thermostat before repeating an uncertain action. The
[writer table](architecture.md#route-by-operation-then-observe-the-designated-source)
lists which effects can be confirmed.

## Adjust the composition or its waiting periods

Open **Reconfigure** on the existing entry to add, edit, or remove thermostat
mappings and [multi-source datapoints](#centralize-other-datapoints). Choose
**Save changes** to review only the staged additions, removals, and edits.
Submit the review to save and reload the entry without a Home Assistant restart.
Changing either climate, Current Mode, Clear Hold, or the notification writer
requires confirmation, as does removing a mapping. At least one mapping must
remain.

Restore or replace missing selections explicitly, even when a recreated source
has the same entity ID. If another session saves first, reopen the flow.

In **Configure**, use **Configure per-thermostat read sources** to change a
thermostat's [read policies](architecture.md#select-each-field-independently).
The two timing settings default to 1800 seconds.

| Setting | Allowed whole seconds | What changes |
|---|---|---|
| Ecobee stale after | 300–7200 in steps of 60 | The report age after which Ecobee climate and mapped air-quality readings become unusable to Unified |
| Command confirmation window | 300–1800 in steps of 30 | The wait for matching evidence after a confirmable source call succeeds |

Set these waits according to observed reporting behavior. They govern source
selection and confirmation, leaving refresh cadence and hold duration alone.

**Reload a silent precise temperature source** is off by default. Enable it to
[reload the owning HomeKit Device entry automatically](architecture.md#a-silent-precise-sensor-is-stale-and-its-source-can-be-reloaded).
All entities of that HomeKit pairing are briefly unavailable during the reload.
Wait for pending actions and confirmations before retrying a blocked Repair, or
for the reload to finish before retrying an action rejected during recovery.

## Centralize other datapoints

Under **Reconfigure**, choose **Add multi-source datapoint**. Enter a name and
select the quantity, output unit if applicable, and two or three sources in
priority order. Select an attribute to read a public field. Confirm that the
sources represent the same quantity on the same physical Ecobee thermostat or
remote sensor and use the same time basis. Apply the datapoint through the
[staged review](#adjust-the-composition-or-its-waiting-periods).

Keep measured humidity (`current_humidity`) and humidity targets (`humidity`)
in separate datapoints. See the [observation-role rules](architecture.md#compose-other-equivalent-datapoints).

Keep room temperature separate from thermostat display temperature, which can
incorporate participating rooms. Keep fast motion separate from held occupancy
and `in_use` or Follow Me weighting separate from configured profile membership.
Battery Notes mirrors a battery measurement on the same device. For current
profile identity, use HomeKit Current Mode, Ecobee `climate_mode`, or Beestat
`profile_ref` where their meanings match. Ecobee `preset_mode` can describe a
hold or event.

Fallback follows the configured order and can be disabled. Missing, unknown,
unavailable, invalid or expired observations remain visibly qualified. A
source-age cutoff needs a reporting cadence or a deliberate silent-source guard;
leave it zero for healthy quiet event sources. A source-specific cutoff can
override the datapoint default. Neither setting refreshes an upstream source.

For **current physical temperature**, set **Minimum accepted temperature** or
**Maximum accepted temperature** in the datapoint's output unit. The limits
default to blank, include their endpoints, and require minimum below maximum
when both are set. A converted value outside the range reports `out_of_range`.
With fallback enabled, Unified publishes the next eligible converted reading.
If selection yields no eligible reading, the datapoint is unavailable. You can
configure proven sources while they report outside the range.

Choose limits with real extremes in mind. Keep raw diagnostic or safety
consumers. The policy leaves raw history, control/display temperatures and
interval readings alone.

Clear both fields to disable the policy. Change units and limits in separate
edits so Unified can convert the saved bounds when you change units.

For [interval readings](architecture.md#compose-other-equivalent-datapoints),
select a timestamp attribute and interval length. Use the minimum fan runtime
quantity for the setting in minutes per hour. For configured membership, read
`members` for source labels and `source_context` for the profile and timing basis.

Use **Edit multi-source datapoint** to retain the output identity. Equivalence
confirmation is required for every new datapoint and for edits to source
bindings (entities or value attributes), source order, compatible source or
output units, or timestamp attributes. A typed replacement needs proof of the
same physical item and native observation role. If you cannot prove that role,
keep the existing binding or add a datapoint.

| Change | Required action |
|---|---|
| Quantity, physical item, observation role, or time basis (including fixed interval length) | Use **Add multi-source datapoint** to create a new identity |
| Temperature output between °C, °F, and K, or duration output between s, min, h, and d | Edit the existing datapoint only when its meaning and time basis stay the same |
| Any other output-unit change, including **Other numeric quantity** | Use **Add multi-source datapoint** to create a new identity |
| Source entity or value attribute for **Other numeric quantity** or **Text status** | Keep the same complete set of entity-and-attribute pairs when editing; pairs may be reordered. Adding, removing, or replacing a pair requires a new datapoint because these generic types do not establish a narrower meaning |

Choose **Reconfigure → Remove multi-source datapoint**, select the datapoint,
confirm the removal, and [save the changes](#adjust-the-composition-or-its-waiting-periods).
Datapoint changes leave existing statistics with their current owner. Before
adopting a new output, review explicit references and dynamic labels so each
aggregate includes each physical probe once.

## Verify an installation before moving its consumers

Compare Unified with the mapped sources through their normal update cycles.
Check temperature and humidity, held and scheduled modes, equipment state,
provenance, loss/recovery, and unexpected Recorder or logbook churn. Exercise
only the intended, authorized controls. Record what the source or thermostat
did, including submission, confirmation, uncertainty, and paths you could
not observe. There is no fixed waiting period that substitutes for this coverage.

Move dashboard, automation, script, and voice consumers in bounded batches.
Inventory the references and preserve their previous configuration, update a
selected batch, then read back its references and observe each meaningful path.
Keep mapped sources enabled and available for recovery. Change routine exposure
only after consumer checks; removal or rollback must have a known consumer
target. Reusing an existing climate entity ID is a separate decision because it
can join histories with different semantics and affect rollback. Do not rewrite
Recorder history as a side effect of adopting the Unified surface.

Keep evidence with the installation's version and configuration. Share only
what the [diagnostic-sharing guidance](#collect-a-useful-problem-report) covers.

## Locate a problem before changing anything

Compare the mapped source against the Unified climate's `selected_sources`,
`source_health`, `problem_reasons`, and `advisories`. Check Clear Hold and notify
availability on their own entities or in diagnostics. See the
[Source degraded and Repair rules](architecture.md#separate-loss-of-data-from-loss-of-a-capability).

| Observation | Next check |
|---|---|
| Pairing rejected or a mapping Repair appears | Verify backend, device association, identity, and optional role. Restore the intended source or use Reconfigure. Never edit `.storage` to repair a mapping. |
| Standard controls vanish but readings remain | Inspect the HomeKit climate and its advertised capabilities |
| Only preset or Resume program fails | Check the mapped Current Mode select or Clear Hold button respectively |
| Current Mode is `unknown` | A select with valid options can remain writable; its unreadable current option is an advisory |
| Vendor data becomes stale | Check Ecobee reporting or authentication. See [how unchanged reports affect freshness](architecture.md#separate-loss-of-data-from-loss-of-a-capability). |
| All Ecobee contributions are blocked | Recheck [physical identity](architecture.md#establish-identity-before-combining-sources) |
| An optional sensor is rejected after working | Inspect [live class, unit and device association](architecture.md#establish-identity-before-combining-sources) |
| Temperature loses decimal detail | Inspect the two HomeKit temperature projections and the recovery explanation below |

### When a precise temperature stops being selected

For `homekit_temperature_recovery_pending`, compare the HomeKit climate and
precise readings against the [recovery criteria](architecture.md#precise-temperature-needs-local-evidence-to-recover).

Agreement checks consistency only. A faulty climate reading can exclude a good
sensor, and two wrong readings can agree. Reloading Unified or restarting Home
Assistant clears remembered rejections and therefore cannot prove a repair.

For [`homekit_temperature_silent`](architecture.md#a-silent-precise-sensor-is-stale-and-its-source-can-be-reloaded),
confirm the reload if the Repair offers it or follow its manual instructions.
See also [automatic recovery](#adjust-the-composition-or-its-waiting-periods).

### Collect a useful problem report

Download diagnostics from the integration entry. Check the
[export allow list](architecture.md#expose-a-small-inspectable-footprint).
Live entity attributes and screenshots may show comfort-sensor names.

Include the Core and Unified versions, relevant capability/reason codes, exact
reproduction steps, and what you observed at the source or thermostat. State
whether a write was tested; a read-only comparison cannot establish delivery.
Review attachments before posting to the [issue tracker](https://github.com/ItsColby/ecobee-unified/issues).

## Stop using Unified

Repoint consumers to the entities you intend to keep. Remove a mapping through
Reconfigure while other mappings remain; to remove the last one, remove the
integration entry. Source integrations stay configured. Removing Unified does
not undo thermostat settings changed through previous actions, uninstall
Beestat, or rewrite Recorder history.
