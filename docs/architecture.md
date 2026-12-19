# Runtime architecture

Ecobee Unified uses installed Home Assistant integrations for acquisition and
transport. **Displayed values, command writers, and confirming observations
have independent source contracts.**

## Follow one mapping through the runtime

The [config flow](../custom_components/ecobee_unified/config_flow.py) uses one
hub entry without subentries so duplicate checks and reconfiguration share a
transaction. The [manager](../custom_components/ecobee_unified/manager.py) owns
each mapping's immutable snapshot, subscriptions and source deadlines. Its
[command service](../custom_components/ecobee_unified/command_service.py) owns
admission, command locks and confirmation. A mapping-local
[temperature guard](../custom_components/ecobee_unified/temperature_quality.py)
owns the evidence for precise-temperature trust. Both managers watch their
sources through one [source watch](../custom_components/ecobee_unified/source_watch.py).
Entities read the snapshot
without I/O and update through the dispatcher on source changes, reports,
registry events and deadlines, with platform polling disabled.

The manifest omits source `dependencies` and `after_dependencies` so HomeKit
and Ecobee can load independently. Both managers retain unresolved references
and retry resolution by registry ID when source states or entries return.

## Establish identity before combining sources

The configuration flow stores entity-registry IDs and resolves them to current
entity IDs at read or dispatch. It rejects wrong integrations or domains and
applies the [setup uniqueness rules](user-guide.md#bring-a-thermostat-into-the-shared-view).
Renaming a source preserves its registry reference and the Unified entity's identity.

For a new or changed climate pairing, physical identity must be proved from the HomeKit device's normalized serial number and exactly one normalized identifier in the Ecobee device's `ecobee` domain. The comparison trims whitespace and ignores case. Missing or ambiguous evidence is `unproven`; unequal identities are `mismatch`. A child device cannot establish the physical thermostat's identity. Similar labels, shared areas, entity associations alone, and guessed serials are insufficient. The manager repeats this proof when rebuilding a snapshot. Loss of proof excludes Ecobee fallback, vendor context, cloud sensor fusion, notification eligibility, and vendor writes; usable HomeKit state and local controls can continue.

| Optional source | Required association and semantics |
| --- | --- |
| HomeKit Current Mode select | Same HomeKit device; an uncategorized, classless `select` with one to three distinct case-insensitive options drawn from `home`, `sleep`, and `away`. Its translation key must be absent or `ecobee_mode`. The advertised options, rather than the current value, establish the role. |
| HomeKit Clear Hold button | Same HomeKit device; an uncategorized, classless `button` with translation key `clear_hold` or no key. Older entries may lack the key until HomeKit registers them again. A keyless button needs explicit selection after [verifying its purpose](user-guide.md#bring-a-thermostat-into-the-shared-view). Another key, such as Setup or Thread provisioning, is rejected, as is Identify by its device class. |
| HomeKit precise temperature sensor | Same HomeKit device; temperature device class and a recognized temperature unit. A present readable state must be numeric. Runtime conversion and comparison against the climate add further checks. |
| Ecobee AQI, CO2, VOC sensors | Same Ecobee device. Native sensor classes are `AQI` with no unit, `CO2` with `ppm`, and `VOLATILE_ORGANIC_COMPOUNDS` with `µg/m³`. Readable values must be finite and nonnegative. |
| Ecobee notify entity | An explicitly selected `notify` entity from Ecobee on the mapped Ecobee device. |

For sensor metadata, explicitly supplied live class or unit attributes take precedence, even when invalid. Registry metadata fills absent keys only. AQI treats a null or empty unit as unitless. Missing, `unknown`, or `unavailable` state can retain a valid metadata contract; it does not become a usable measurement. In particular, a VOC concentration in another quantity or unit is not relabeled as `µg/m³`.

## Determine what a published value means

### Select each field independently

A `RawSource` is usable only when its effective health is `healthy` and it has a state other than `unknown` or `unavailable`. The [normalizer](../custom_components/ecobee_unified/models.py) selects the first valid value per field under its policy and records its provenance. Configurable fields use HomeKit-first, Ecobee-first, HomeKit-only or Ecobee-only, defaulting to HomeKit-first independently for each field and mapping. An only-source policy withholds the field when that source has no valid value. Disagreement between valid ordinary readings does not trigger averaging, voting, or selection by precision. Read policies leave [command writers](#route-by-operation-then-observe-the-designated-source) fixed.

| Published semantic | Selection rule |
| --- | --- |
| HVAC mode | Selected source state. |
| HVAC action, current humidity, target temperature, low/high targets, fan mode | Selected source attributes. Targets map to `temperature`, `target_temp_low`, and `target_temp_high`; no target is reconstructed from mode. |
| Current temperature | Selected climate attribute, with [optional refinement](#precise-temperature-needs-local-evidence-to-recover) for HomeKit. |
| HVAC/fan choices and ordinary feature bits | Usable HomeKit climate metadata only. |
| Temperature unit and setpoint bounds | Valid, ordered HomeKit climate bounds in its serialized unit. Ecobee bounds are retained separately for Ecobee vacation validation. |
| Target-temperature step | HomeKit step or the same-device Ecobee fallback described below. |
| Target humidity and its bounds | HomeKit only, with the target-humidity feature and valid ordered percentage bounds. |
| Unified preset and choices | The explicitly mapped HomeKit select only. |
| Vendor preset, climate mode, active comfort sensors, minimum fan runtime, equipment report | Usable Ecobee climate attributes only. Active sensors use `active_sensors`. |
| AQI, CO2, VOC | Their own selected, eligible Ecobee sensors; one sensor's absence does not remove another sensor's value. |

Climate availability requires only a valid HVAC mode and current temperature.

After independent endpoint selection, an inverted target range (low greater than
high) withholds both canonical endpoints and adds the problem reason
`target_temperature_range_conflict`. This applies to both same-source and mixed
source pairs. Provenance, unrelated readings, writer authority, and the separate
command-confirmation observations remain intact. Equal endpoints and
single available endpoints are retained. The range recovers on the next snapshot
with ordered selected values; normalization does not reselect a source to repair
the pair.

### Keep current action and reported stage coherent

The selected `hvac_action` supplies the coarse stage, with `off` represented as
`idle`. A usable Ecobee equipment report can supply more specific detail when
it agrees with that action. Missing, ambiguous or conflicting detail leaves
the coarse stage. When the selected action is unavailable, the canonical stage
is unavailable and `detail_status` is `action_unavailable`. Any usable Ecobee
equipment report remains available separately as `reported_equipment_stage`.
A conflict sets `detail_status` to `disagreement` and adds an advisory. The
advisory cannot establish the physical stage or diagnose HVAC failure.

The normalizer trims and lowercases comma-separated tokens for cooling stages 1–2, heat-pump or auxiliary stages 1–3, fan, humidifying, dehumidifying, and ventilating. A fan is subordinate to another recognized stage. Multiple remaining stages or a mix of recognized and unknown tokens produce `multiple`. All unknown tokens produce `unknown`. An empty report means reported `idle`. A missing report means unavailable detail.

The climate and equipment sensor share `action_reported_at` and `equipment_reported_at`.
Recorder excludes these HA receipt times from stored attributes, so they add no attribute data. A state change of a mapped source still refreshes the mapping, and Recorder writes a row for every resulting `state_changed` event, even when no published value changed.
Electrical output, power, and efficiency require separate measurements.

### Compose other equivalent datapoints

The entry's read-only datapoint manager projects `DatapointConfig` records as
sensors or binary sensors. Source bindings use registry IDs. HomeKit, Ecobee,
Beestat Statistics, and Battery Notes sources must pass the
[datapoint identity check](../custom_components/ecobee_unified/datapoints.py)
for common Ecobee hardware. Unified outputs cannot be inputs, preventing
composition loops.

Native units and device classes constrain selection. Compatible temperature and
duration units can be converted. Other datapoints require matching source and
output units. The runtime validates and converts observations before applying
the [accepted range](user-guide.md#centralize-other-datapoints).

Admission, edit validation and runtime share the observation-role check.
Confirmation, source order and fallback cannot override a known contradiction.
The group stays unavailable with its configuration and history intact even when
an unavailable source's role is known only from its registry entry. A deleted
binding supplies no role evidence.

The [datapoint editing rules](user-guide.md#centralize-other-datapoints) describe
what can change with the same datapoint ID. Proof of continuity uses current
registry evidence from both old and new bindings. It cannot recover an earlier
association after a binding has been reassigned to another device.

Configured membership publishes the selected list's count and exact bounded
labels, which are source-specific and unsuitable as stable probe IDs. Empty
lists are valid and missing lists are unavailable. Profile labels in membership
context describe the selected list. Profile datapoints retain the
[native source representation](../custom_components/ecobee_unified/datapoints.py)
of the current profile. The [operating guide](user-guide.md#centralize-other-datapoints)
explains which sources report it.

`reported_at` records when Home Assistant received the report. `observed_at`
records source observation time and stays unset when only receipt time is known.
Ordinary datapoints use the configured observation timestamp for freshness, or
HA report time when none is configured. Configured membership uses HA report
time for Ecobee and `metadata_synced_at` for Beestat. Beestat membership without
metadata time cannot meet a positive age cutoff. Interval inputs require a
source observation timestamp and interval length.

One lifecycle-owned deadline handles age transitions and unchanged-report
recovery. A registry change to a source rechecks identity, resubscribes, refreshes and
relinks the projection. The identity lookup and value normalization come from
[source contracts](../custom_components/ecobee_unified/source_contracts.py); the
datapoint proof policy stays separate from the mapping's physical-identity
proof.

Beestat retains historical acquisition, external statistics, imports, forecasts,
and gaps. Recorder retains storage.

### Preserve units, reject impossible shapes, and bound derived meaning

Thermostat snapshots and temperature datapoints that read a climate attribute
both use a valid `temperature_unit` from the climate state. This serialized
unit can differ from the configured unit until the source next reports. When
`temperature_unit` is absent or invalid, snapshots use Home Assistant's
configured temperature unit. Datapoints use `unit_of_measurement` if the key
is present, including an explicit null, which fails temperature-unit
validation. They use the configured unit only when that key is absent.

The manager validates the precise reading before and after conversion with
Home Assistant's `TemperatureConverter`. The climate uses tenths for selected
precise-sensor and Ecobee current temperatures to preserve fractions.

Numbers must be finite; booleans, overflow, and unsupported shapes do not count as numbers. Text parsing is allowed for sensor state strings, not ordinary climate numeric attributes. Humidity is bounded to 0–100 percent. Observed fan minimum must be an integer from 0–60 minutes. Temperatures are checked against absolute zero in a known unit, with climate serialization allowances: approximately 0.05 °C or 0.5 °F for HomeKit, and 0.05 degrees in either climate unit for Ecobee. Precise measurements receive only floating-point tolerance. These are physical and representation checks, not comfort limits: an extreme but possible current temperature remains an observation, even outside the thermostat's writable setpoint range.

The sole cross-integration capability fusion fills an absent or null HomeKit target step. It requires proven physical identity, the manager's explicit [HomeKit writer-granularity compatibility assumption](upstream-contracts.md#source-assumptions-and-their-limits), matching units, and a positive Ecobee step within the HomeKit bound span. A healthy or stale Ecobee source with a readable state can supply this metadata. A non-null HomeKit step must be positive and within that span. A missing step alone preserves the advertised temperature feature bits. Missing or invalid writer bounds or unit remove those bits.

Vendor text is truncated to 64 characters, and text lists retain at most eight distinct nonempty items. `active_comfort_sensors` on the climate currently exposes a bounded source list; it does not prove present occupancy, actual participation, an average-temperature calculation, or a configured-versus-active distinction.

## Separate loss of data from loss of a capability

Source health has five states: `healthy`, `stale`, `unknown`, `unavailable`, and `missing`. A missing registry reference or required association is `missing`; a disabled entry or absent live state is unavailable. Literal `unknown` remains distinct. Contract failures can exclude an input as unavailable even when a raw state exists. Malformed numeric fields instead retain their source health and receive field-specific invalidity reasons.

Ecobee climate and air-quality inputs become stale when `last_reported` age exceeds the [configured threshold](user-guide.md#adjust-the-composition-or-its-waiting-periods). This measures Home Assistant receipt time. A deadline checks the next transition. Unchanged cloud reports can recover stale inputs or confirm pending commands. Other unchanged reports need not republish the thermostat. HomeKit climate, preset, and precise temperature have no age-based expiry. The [relative silence check](#a-silent-precise-sensor-is-stale-and-its-source-can-be-reloaded) can detect a frozen precise sensor when its climate changes.

An unavailable HomeKit climate removes ordinary HomeKit-backed controls. A stale or unavailable Ecobee climate removes usable fallback and vendor context. Local preset and Clear Hold availability are evaluated independently from the climate's live value; a mapped action can remain writable when its state is `unknown`, provided the registry role, association, and non-unavailable state remain valid. A valid preset select with advertised choices and an unknown current selection produces the advisory `homekit_preset_unknown`; it becomes a problem if those conditions no longer hold.

The source-degraded binary sensor reports whether any nonadvisory degradation reason exists. It describes the mapping's data and capability condition, not command success. Clear Hold and thermostat notification can be unavailable while Source degraded is off. The [source reader](../custom_components/ecobee_unified/manager_sources.py) creates a nonpersistent mapping Repair for structural defects such as removed or disabled references, lost device links, identity mismatch, or invalid optional roles. Temporary unreadability and semantic degradation also remain visible in snapshots; Repairs are not a duplicate of every runtime reason. State and relevant registry events re-evaluate the affected contracts and remove the Repair once those structural checks pass.

### Precise temperature needs local evidence to recover

The optional precise sensor refines the HomeKit climate reading only when both are usable and their temperatures agree within the climate serialization envelope: `0.050001` °C or `0.500001` °F. A valid precise number without a usable local climate comparison is `unverifiable`; disagreement is `diverged`. Either condition selects the normal climate fallback chain. A cloud reading never votes the precise sensor back into use.

A thermostat can deliver its rounded climate reading and precise characteristic as separate events. A fixed, internal 0.25-second window coalesces routine healthy updates for each mapping before publication. Availability changes, relevant command observations, and registry changes are handled immediately. A mismatch first encountered through another refresh receives its own bounded confirmation deadline. A new pair cancels the older candidate; repeated unrelated refreshes do not convert a transient mismatch into confirmed evidence.

Once disagreement is confirmed after settling, recovery retains the rejected precise value and the actual climate/sensor registry-device association. It records the temperature in canonical Celsius and ignores only conversion noise within `1e-9`. That same source must report a **different** precise value that agrees with the local climate before precision can return. The old rejected value remains excluded even if the rounded climate later moves close enough to it. Unavailability, unknown comparison, rename, elapsed time, and repeated refreshes do not erase the evidence. Another confirmed divergent value replaces it. A real source-association replacement starts fresh; the evidence is mapping-local and in memory, so stopping the manager clears it.

An otherwise healthy precise source remains excluded with `homekit_temperature_recovery_pending`.

### A silent precise sensor is stale, and its source can be reloaded

The HomeKit adapter serializes the climate's rounded reading and the precise sensor from one characteristic, so every change in the rounded value implies a new precise value. When the climate's `current_temperature` changes twice after the precise sensor's last `last_changed`, and the oldest unanswered change is at least 60 seconds old, the manager marks the precise input `stale` with `homekit_temperature_silent`. Further unanswered changes do not postpone that boundary. Two changes tolerate one reordered or dropped pair. The minimum age filters bursts and reordering of transport events. Silence replaces `diverged` and `recovery_pending` while it lasts. Only a changed precise value answers a rounded change: a frozen entity can keep re-reporting its old value, which refreshes `last_reported` without clearing silence. Silence does not erase rejected evidence: a re-report of a rejected value remains excluded. A new precise value clears silence, and a real source-association replacement starts a new count.

The projection deadline checks silence without another source event. Silence
raises a nonpersistent warning Repair even when automatic recovery is
queued. If one `homekit_controller` entry owns both entities, the Repair offers
a [fix flow](../custom_components/ecobee_unified/repairs.py) that revalidates the
loaded entry and mapping after confirmation. Otherwise, the Repair gives
instructions for reloading the sensor's source integration manually.

Reloading the HomeKit Device entry can restore updates when refreshing the
entity cannot. The [reload owner](../custom_components/ecobee_unified/silent_source_reload.py)
shares one task per HomeKit entry between the opt-in
`reload_silent_temperature_source` setting and the fix flow. The task rechecks
silence and requires the same owning entry.
Queued or running actions, including notifications, and pending confirmations
block either reload across all mappings sharing that entry. Automatic recovery
rechecks when those blockers finish. During a reload, new actions for the
entry receive a retry-after-recovery error before dispatch. Automatic attempts
are at least six hours apart per entry. Success resets silence evidence and
retains any rejected value for the same source association.

Stopping Unified cancels undispatched recovery and drains dispatched Core reloads. Cancelling the Repair flow also leaves a dispatched reload running. Completion cannot publish through a stopped manager. Core controls tracked-task cancellation at Home Assistant shutdown. Reload is Unified's sole intervention in a source entry's lifecycle and leaves source configuration and credentials intact.

## Interpret a command as a bounded attempt

### Route by operation, then observe the designated source

Integration setup [registers climate actions](../custom_components/ecobee_unified/services.py) before any entry loads. The [command service](../custom_components/ecobee_unified/command_service.py) validates [climate inputs and writer capabilities](user-guide.md#use-the-thermostat), including finite setpoints. It applies the resolved target last so the caller cannot redirect a mapped write.

| Unified operation | Single writer call | Eligible confirming observation |
| --- | --- | --- |
| HVAC mode, turn on/off, temperature or range, fan mode | Corresponding `climate` service on the mapped HomeKit climate | Mapped Ecobee climate report: requested mode, target fields, or fan mode. Turn on requires a valid non-off mode; turn off requires `off`. |
| Target humidity | `climate.set_humidity` on the mapped HomeKit climate | HomeKit climate target `humidity`. |
| Preset | `select.select_option` on the mapped HomeKit Current Mode select | That same select's reported option. |
| Resume program, including the Unified button | `button.press` on the mapped HomeKit Clear Hold button | None (`submitted` on success). |
| Minimum fan runtime | `ecobee.set_fan_min_on_time` targeting the mapped Ecobee climate | Ecobee climate `fan_min_on_time`. |
| Create/delete vacation, occupancy modes, sensors used in climate | Corresponding `ecobee` service targeting the mapped Ecobee climate | None (`submitted` on success). |
| Thermostat notification | `notify.send_message` targeting the mapped Ecobee notify entity | None; notification is outside the command tracker and leaves its previous summary unchanged. |

For [vendor actions](user-guide.md#make-a-deliberate-vendor-or-schedule-change),
dispatch rechecks physical identity, live source eligibility and native service
availability. Sensor participation also requires Ecobee identifiers for the
selected devices. Notifications require an eligible notify mapping and native
service and share command admission, locking and stop behavior.

### Distinguish dispatch from confirmation

A per-mapping FIFO lock serializes service calls and live eligibility checks
through writer return. A new tracked command supersedes any pending confirmation
on that mapping and cancels its timeout.

Every platform disables Core's platform-wide update semaphore
(`PARALLEL_UPDATES = 0`) so that one mapping's writer cannot block other
mappings.

The climate's `command_confirmation` contains the latest tracked command's
`revision`, `operation`, and `status`.
The [operating guide](user-guide.md#decide-whether-an-action-needs-follow-up)
defines the status values.

Only an event from the designated observer can confirm an operation. A matching report arriving during the awaited writer call is remembered but cannot confirm until that call succeeds. A cached value that already matches when the command begins is not itself a new confirmation event. The comparison requires all expected fields; numeric comparisons use absolute tolerance `0.11`, except temperature targets with a validated target step use half that step plus `1e-9`. Invalid or nonfinite values cannot confirm. Revision guards prevent an old callback from changing a newer tracked result. These checks establish a matching observation in the command interval, not proof that the command caused it or that the thermostat will retain it.

The [confirmation window](user-guide.md#adjust-the-composition-or-its-waiting-periods) starts after successful writer return if the command remains pending. Command age uses a monotonic clock starting at revision creation. Expiry produces `unconfirmed` without retrying, switching writers, or rolling back.

“One call” means one Unified invocation of one mapped Home Assistant source service for an admitted action; validation or stopped admission can result in zero calls. It is not a device-level exactly-once guarantee, a global lock across integrations, deduplication of repeated user calls, or a restriction on work the source integration performs internally. Cancellation while queued causes no dispatch. Cancellation during a tracked writer await preserves uncertainty and releases the lock without retry. Stop closes admission, rejects queued callers, cancels subscriptions and deadlines, and prevents late publication. It deliberately does not wait for or cancel an already-dispatched source effect; the caller may still receive that source call's eventual success or error.

## Keep configuration and entity identity stable

[Reconfigure](user-guide.md#adjust-the-composition-or-its-waiting-periods) saves
only if entry data and options still match their original snapshots. An
unchanged save exits without a review or reload. Observation-only edits and
renames retain the mapping ID. Options have their own stale-edit guard. Entry
reload uses native config-entry APIs.

Editing can preserve an unchanged saved reference that is temporarily missing, and can retain an unchanged climate pairing whose identity is temporarily unproven. That allowance preserves intent; it does not validate a new source or restore runtime eligibility. An absent parent cannot establish the association of a newly selected optional source, and an explicit identity mismatch remains invalid. Accepted unknown data is preserved rather than silently erased.

The config entry schema is version 1.5. Core runs no migration for entries already at that version. For older major versions and differing minor versions, `async_migrate_entry` raises a translated `ConfigEntryError` with a remove-and-re-add message. Core rejects a future major version before calling that callback and reports its own migration error. None of these unsupported-version paths rewrites the entry. Datapoints and read preferences are optional. Minor version 5 prevents older code that ignores range fields from silently losing a configured selection policy: version 2026.9.17 rejects this newer schema. Code-only downgrade therefore requires a separately reviewed compatible configuration or recovery plan.

[Entry setup](../custom_components/ecobee_unified/__init__.py) rejects
duplicate mapping IDs before creating the runtime or changing the entity
registry. It then installs the typed runtime, removes obsolete Unified entities
owned by the entry, starts the mapping manager and any datapoint manager, and
forwards enabled platforms. Setup failure or cancellation stops any managers
it started. See [Core's cached setup failures](upstream-contracts.md#cancellation-during-global-setup).

Unload stops the managers only after successful platform unload. Both paths
stop datapoint listeners before draining a dispatched source reload and close
command admission even if datapoint cleanup fails or is cancelled. A new
manager starts with no command or temperature-recovery history. A source
or source-device registry change rechecks identity, rebuilds subscriptions and
relinks entities. An event for the integration's own entities only relinks,
because a refresh there would publish an unsettled HomeKit pair.

## Expose a small, inspectable footprint

Each mapping declares a climate, a minimum fan runtime number, an equipment-stage
sensor, and a Source degraded binary sensor. Explicit source selections add the
corresponding AQI, CO2, or VOC sensor, Resume program button, or notify entity.
Equipment-stage and air-quality sensors are available when their projected values
exist. The number, button, and notify entity require eligible writers for
availability. The number also requires a projected value.

The climate uses the stable mapping ID as its unique ID. Siblings append fixed
suffixes. All attach to the HomeKit device and use native translated names.

The climate publishes bounded source health, selected-source names, vendor context, and comfort-sensor lists. It omits elapsed ages from entity attributes, so the passage of time alone triggers no state write; source state changes can still produce Recorder rows. Equipment stage is an enum. AQI, CO2, and VOC are native measurement sensors with declared quantities and units. Source integrations retain their data, and live Unified state can contain source names.

The [diagnostics exporter](../custom_components/ecobee_unified/diagnostics.py)
defines the allow list for each entry's health and configuration summary.
It omits mapping names and IDs, sensor names, source entity/device identifiers,
raw states and attributes, measurements, command payloads, notification text,
credentials, and raw backend errors. Source and command ages are recomputed
when diagnostics are requested without publishing a new entity state.
Source-service exceptions are translated without propagating arbitrary upstream
error text.
