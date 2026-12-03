# Runtime architecture

Ecobee Unified presents a mapped thermostat through one Home Assistant climate entity and a small set of related entities. It consumes the states and services of installed HomeKit Device (`homekit_controller`) and Ecobee integrations, plus explicitly selected read-only datapoints from compatible existing integrations. It does not acquire thermostat data directly or take over a source integration's connection. The central contract is that **the source selected for a displayed value, the source allowed to write a control, and the source allowed to confirm that write are separate decisions**.

This reference describes those decisions and their limits. The invariants below are enforced within Unified's runtime; they are not guarantees about network delivery, upstream retries, thermostat firmware, or the causal origin of a source report.

## Follow one mapping through the runtime

A config entry contains one or more explicit `MappingConfig` records. Each has an independent generated `mapping_id`, a display name, two required climate references, and any selected optional sources. One `MappingManager` owns all mappings in that entry; every mapping has its own snapshot, command lock, current command revision, deadlines, and temperature-recovery evidence. Entity properties read the snapshot rather than resolving sources or calling services. Entities disable platform polling and publish from the manager's snapshot-update dispatcher; source events and explicit deadlines own refresh timing. This keeps every projection on the same normalization rules without making property reads perform I/O.

Keeping the mappings in one hub entry makes collection-wide duplicate checks
and reconfiguration one transaction. Stable mapping IDs already distinguish the
entities, so the design does not add a separate subentry lifecycle and migration
for each thermostat. The flow saves only if the original entry data and options
are still current.

The manifest declares neither source `dependencies` nor `after_dependencies`.
HomeKit and Ecobee load independently; Unified can retain unresolved saved
references and respond when their states or registry entries return. This keeps
source setup and recovery with their own integrations instead of coupling them
to Unified's entry lifecycle.

```text
Config entry + entity/device registries
                 |
Mapped HA state changes, selected state reports, registry events, deadlines
                 |
       MappingManager: resolve, check association, convert
                 |
       build_snapshot: select fields and record provenance
                 |
       immutable NormalizedSnapshot for this mapping
                 |
       climate / sensor / number / button / notify / problem entity

Entity action -> validate -> mapping command lock -> revalidate current contract
                                                   |
                                      one mapped HA service call
                                                   |
                           operation-owned report -> command revision state
```

The implementation responsibilities are deliberately small:

| Module | Contract it owns |
| --- | --- |
| [`config_flow.py`](../custom_components/ecobee_unified/config_flow.py), its `flow_*.py` form modules and [`source_contracts.py`](../custom_components/ecobee_unified/source_contracts.py) | Admit explicit mappings; validate registry identity, optional roles, and sensor semantics. `config_flow.py` owns the flows; `flow_mappings.py`, `flow_datapoints.py` and `flow_review.py` own thermostat forms, datapoint forms and the changed-only review. |
| [`manager.py`](../custom_components/ecobee_unified/manager.py), [`manager_sources.py`](../custom_components/ecobee_unified/manager_sources.py) and [`manager_commands.py`](../custom_components/ecobee_unified/manager_commands.py) | `MappingManager` subscribes to relevant events, builds snapshots, converts precise temperature and manages deadlines. Its source reader resolves references, builds eligible inputs and raises Repairs; its command runner validates, serializes and tracks services. |
| [`models.py`](../custom_components/ecobee_unified/models.py) | Pure normalization, field selection, provenance, degradation, and confirmation comparison. |
| [`datapoints.py`](../custom_components/ecobee_unified/datapoints.py) and [`datapoint_entity.py`](../custom_components/ecobee_unified/datapoint_entity.py) | Ordered, typed read-only datapoints; source identity and time semantics; state/registry/deadline subscriptions and native projections. |
| [`temperature_quality.py`](../custom_components/ecobee_unified/temperature_quality.py) | Retain rejected temperature evidence for the same source association until recovery, and count rounded climate changes the precise sensor has not answered. |
| [`repairs.py`](../custom_components/ecobee_unified/repairs.py) | Offer the one fix flow: reload the HomeKit entry that owns a silent precise sensor. |
| [`commands.py`](../custom_components/ecobee_unified/commands.py) | Track the latest command revision and bounded result for each mapping. |
| [`entity.py`](../custom_components/ecobee_unified/entity.py) and platform modules | Project the cached snapshot and expose validated action entry points. |
| [`__init__.py`](../custom_components/ecobee_unified/__init__.py) and [`diagnostics.py`](../custom_components/ecobee_unified/diagnostics.py) | Own entry lifecycle and the allow-listed diagnostic export respectively. |
| [`services.py`](../custom_components/ecobee_unified/services.py) | Register the climate actions and their schemas at integration setup, so they exist before any entry loads. |

## Establish identity before combining sources

The configuration flow stores entity-registry IDs, resolving them to current entity IDs when reading or dispatching. It rejects an entity from the wrong integration or domain, duplicate source selections, repeated optional sources, and mapping names equal after trimming and case folding. Renaming an entity therefore does not change the mapping or its public entity identity. There is no name-based pairing or automatic substitution.

For a new or changed climate pairing, physical identity must be proved from the HomeKit device's normalized serial number and exactly one normalized identifier in the Ecobee device's `ecobee` domain. The comparison trims whitespace and ignores case. Missing or ambiguous evidence is `unproven`; unequal identities are `mismatch`. A similar label, an entity association alone, or a guessed serial is insufficient. The manager repeats this proof when rebuilding a snapshot. Loss of proof excludes Ecobee fallback, vendor context, cloud sensor fusion, notification eligibility, and vendor writes; usable HomeKit state and local controls can continue.

Optional selections add only the capability they can establish:

| Optional source | Required association and semantics |
| --- | --- |
| HomeKit Current Mode select | Same HomeKit device; an uncategorized, classless `select` with one to three distinct case-insensitive options drawn from `home`, `sleep`, and `away`. Its translation key must be absent or `ecobee_mode`. The advertised options, rather than the current value, establish the role. |
| HomeKit Clear Hold button | Same HomeKit device; an uncategorized, classless `button` whose translation key is `clear_hold`, or absent on a registry entry written before HomeKit added that key. Another translation key, such as Setup or Thread provisioning, is rejected, as is Identify by its device class. A button without a key cannot be positively proven to clear a hold, so correct explicit selection remains necessary. |
| HomeKit precise temperature sensor | Same HomeKit device; temperature device class and a recognized temperature unit. A present readable state must be numeric. Runtime conversion and comparison against the climate add further checks. |
| Ecobee AQI, CO2, VOC sensors | Same Ecobee device. Native sensor classes are `AQI` with no unit, `CO2` with `ppm`, and `VOLATILE_ORGANIC_COMPOUNDS` with `µg/m³`. Readable values must be finite and nonnegative. |
| Ecobee notify entity | An explicitly selected `notify` entity from Ecobee on the mapped Ecobee device. |

For sensor metadata, an explicitly supplied live class or unit wins over registry defaults, including invalid null or empty values. Registry metadata fills absent keys only. Missing, `unknown`, or `unavailable` state can retain a valid metadata contract; it does not become a usable measurement. In particular, a VOC concentration in another quantity or unit is not relabeled as `µg/m³`.

## Determine what a published value means

### Select each field independently

A `RawSource` is usable only when its effective health is `healthy` and it has a state other than `unknown` or `unavailable`. A field can still be invalid inside a usable source. The normalizer selects the first valid value allowed by the field's rule; it does not choose one winning integration for the entire thermostat. Thus a snapshot can contain HomeKit HVAC mode and an Ecobee fallback target, with a separate provenance entry for each. Disagreement between valid ordinary readings does not trigger averaging, voting, or selection by precision.

| Published semantic | Selection rule |
| --- | --- |
| HVAC mode | Configurable HomeKit-first, Ecobee-first, HomeKit-only or Ecobee-only state selection; default HomeKit-first. |
| HVAC action, current humidity, target temperature, low/high targets, fan mode | The same four read policies, independently configured for each field and mapping. Targets map to `temperature`, `target_temp_low`, and `target_temp_high`; no target is reconstructed from mode. |
| Current temperature | Configurable source policy. When HomeKit is selected, an eligible agreeing explicit sensor refines the local climate reading. Cloud preference never changes that local agreement check. |
| HVAC/fan choices and ordinary feature bits | Usable HomeKit climate metadata only. Ecobee read fallback does not supply HomeKit control authority. |
| Temperature unit and setpoint bounds | Valid, ordered HomeKit climate bounds in its serialized unit. Ecobee bounds are retained separately for Ecobee vacation validation. |
| Target-temperature step | Valid positive HomeKit step; only when omitted, the narrowly permitted same-device Ecobee metadata fusion described below. |
| Target humidity and its bounds | HomeKit only, with the target-humidity feature and valid ordered percentage bounds. |
| Unified preset and choices | The explicitly mapped HomeKit select only. Ecobee `preset_mode` remains separate vendor context. |
| Vendor preset, climate mode, active comfort sensors, minimum fan runtime, equipment report | Usable Ecobee climate attributes only. Active sensors use `active_sensors`. |
| AQI, CO2, VOC | Their own selected, eligible Ecobee sensors; one sensor's absence does not remove another sensor's value. |

The climate is available exactly when a valid HVAC mode and current temperature can be projected. Other fields can be missing while it remains available. Conversely, a readable climate can expose no ordinary controls because its current values came from fallback.

After independent endpoint selection, an inverted target range (low greater than
high) withholds both canonical endpoints and adds the problem reason
`target_temperature_range_conflict`. This applies to both same-source and mixed
source pairs. Provenance, unrelated readings, writer authority, and the separate
command-confirmation observations remain intact. Equal endpoints and
single available endpoints are retained. The range recovers on the next snapshot
with ordered selected values; normalization does not reselect a source to repair
the pair.

### Keep current action and reported stage coherent

The operational projection uses the selected `hvac_action` as its current
coarse state. An Ecobee equipment report adds a precise stage only when its
interpreted action agrees. If HomeKit reports idle while Ecobee reports cooling
stage 1, the canonical stage is idle and the cloud report remains separately
available as `reported_equipment_stage`, with `detail_status=disagreement`.
If HomeKit reports cooling while cloud detail is absent, ambiguous or conflicts,
the stage is `cooling`, explicitly without an inferred stage number. No action
means no canonical stage. Source disagreement is advisory evidence, not a
diagnosis of HVAC failure. A cloud-first action policy can instead select the
cloud report coherently, subject to cloud availability and report timing. A
disagreement alone does not identify which source reflects physical operation.

The climate and equipment sensor consume the same normalized snapshot. Both
expose report provenance; the sensor exposes `action_source`, `selected_source`,
`detail_status`, `action_reported_at`, and `equipment_reported_at`. These times
are HA receipt times, not physical transition timestamps. They are excluded from
Recorder attributes to avoid recording heartbeat-only changes. Recorder retains
actual canonical state changes; earlier history is not rewritten. Stage and
runtime remain reported thermostat evidence, not measured electrical operation.

### Compose other equivalent datapoints

The same config entry stores explicit `DatapointConfig` records with stable IDs,
ordered registry-backed source bindings, quantity, output unit, time basis and
fallback policy. An independent read-only `DatapointManager` normalizes these
into sensor or binary-sensor entities. It has no command writer. Sources may be
HomeKit, Ecobee, Beestat Statistics or Battery Notes entities proven to refer to
the same Ecobee hardware. A common device or matching native serial can prove
hardware association; the user still confirms that the chosen fields describe
the same quantity. Unified outputs cannot be inputs, preventing composition loops.

Physical temperature and thermostat control/display temperature are separate
semantics. Occupancy is not motion. Profile identity is not a hold/event preset;
configured membership is not `in_use` or Follow Me weighting. Minimum fan minutes
per hour is not elapsed runtime. Native units and device classes constrain
selection; missing and malformed observations do not become zero or a retained
last-known value. Compatible temperature and duration units may be converted;
unrelated concentration units cannot be relabeled.

Current physical-temperature datapoints may define optional inclusive accepted
minimum and maximum values in their output unit. These are explicit selection
policy, not a classifier proving that a source measurement is faulty. The
runtime converts and validates each observation before checking this range and
choosing a source. A rejected source reports `out_of_range`; the next eligible
source can supply the reading when fallback is enabled. No eligible source
means unavailable, without clamping, averaging or retaining an old value.
Admission still accepts an identity- and unit-valid source whose present value
is outside the selected range, so configuration can address that condition.
Bounds default to absent and do not change raw source entities or their history.

Range-only edits preserve the output identity and existing recorded data; they
change future source eligibility. An output-unit-only edit converts active saved
bounds to the new unit atomically. Changing or removing bounds at the same time
as an output-unit change is rejected; edit the range separately. Other quantity,
semantic and time-basis contracts do not admit these physical-temperature bounds.

Admission, edit validation and runtime selection share the native observation-role
check. A recognized contradiction such as measured and target humidity rejects
the whole source group, regardless of ordering, fallback or individual source
availability. Retained contradictory groups become unavailable without rewriting
their configuration or recorded history. Opaque roles still require explicit
equivalence confirmation; they are not inferred from values. Intentional
configured-membership bases retain their separate context. A deleted registry
binding cannot supply role evidence that no longer exists.

Edits retaining a datapoint ID preserve its quantity, time basis, physical
subject and normalized observation role. Changed typed bindings must prove the
same native physical identity across the old and new source groups. Native role
contracts distinguish measured from target humidity and retain known temperature,
profile, membership and fan-setting semantics. An opaque role keeps its exact
registry UUID and value attribute; equal units or values do not prove a replacement.
Generic number/text
edits retain their complete binding set. Names, ordering, fallback/freshness and
compatible temperature/duration output units can change without a new ID.
These checks use current native identity evidence; they cannot reconstruct an
earlier device association after an existing registry binding has been reassigned.

Configured membership preserves the selected source's exact bounded member
labels in an attribute and publishes its count. It neither merges lists nor
infers that differently named members share an identity. Empty reported lists
are valid; missing lists are unavailable. Changes of source retain provenance,
so consumers must not compare source-specific names as stable probe identifiers.
The same limit applies to profile values: native options, display labels and
profile references retain their selected representation. Composition does not
prove a temporary hold matches the reported program profile or its member set.
The selected membership context retains that distinction: native Ecobee preset
and program labels remain separate, while Beestat supplies its program-profile
reference and label. Beestat room-spread membership freshness uses
`metadata_synced_at`; the current-profile sensor's unchanged state cannot
establish member-list freshness. A list without metadata timing is explicitly
qualified and cannot satisfy a positive metadata-age limit.

Current observations and interval observations remain distinct. Interval inputs
require a source observation timestamp and explicit interval length; HA receipt
time never substitutes for interval end. Report timestamps remain separate from
observation timestamps. A configurable age cutoff evaluates its source timestamp
without acquiring data; zero preserves quiet event sources. Per-source cutoffs
allow a cadence-backed cloud input to expire while a quiet local input remains
eligible. One lifecycle-owned deadline handles elapsed-time transitions and
unchanged-report recovery. Registry changes recheck identity and relink the
owned projection; source loss never substitutes another entity with the same name.

This composes existing HA observations. Beestat retains historical acquisition,
external statistics, imports, forecasts and gaps; Recorder retains storage.
Long-term statistics are not silently converted into current sensor inputs.
Current datapoints do not backfill or reconcile separately stored statistics.
Each optional output is adopted by consumers explicitly, avoiding duplicate
physical probes in label-based aggregates.

### Preserve units, reject impossible shapes, and bound derived meaning

Home Assistant serializes climate temperatures in the unit named by the state's `temperature_unit` attribute, which can differ from the configured unit system until the source next reports. The manager and datapoints read that unit, falling back to the configured unit only when the attribute is missing or invalid, and supply it to both climate inputs; it does not interpret their numbers as accessory-native temperatures. An explicit precise sensor is converted from its validated sensor unit with Home Assistant's `TemperatureConverter`, then validated again in the climate unit. Conversion does not mutate the source state. Climate display precision is tenths when the selected current-temperature provenance is the precise sensor or Ecobee, preserving fractional readings through climate serialization.

Numbers must be finite; booleans, overflow, and unsupported shapes do not count as numbers. Text parsing is allowed for sensor state strings, not ordinary climate numeric attributes. Humidity is bounded to 0–100 percent. Observed fan minimum must be an integer from 0–60 minutes. Temperatures are checked against absolute zero in a known unit, with climate serialization allowances: approximately 0.05 °C or 0.5 °F for HomeKit, and 0.05 degrees in either climate unit for Ecobee. Precise measurements receive only floating-point tolerance. These are physical and representation checks, not comfort limits: an extreme but possible current temperature remains an observation, even outside the thermostat's writable setpoint range.

The only cross-integration capability fusion is the omitted target step. It requires proven physical identity, the manager's explicit HomeKit writer-granularity compatibility assumption, matching units, and a positive Ecobee step no greater than the HomeKit bound span. Stable step metadata may come from a stale Ecobee input, but not an unavailable one. A present invalid HomeKit step is rejected rather than replaced. Missing step does not itself remove temperature control; missing or invalid writer bounds/unit removes the affected temperature feature bits. This exception fills a known adapter metadata gap without importing cloud write capability.

The separate reported equipment stage is a bounded interpretation of the Ecobee equipment report, not a measurement of output, power, or efficiency. The normalizer splits comma-separated tokens, trims and lowercases them, and maps recognized tokens to cooling stages 1–2, heat-pump or auxiliary stages 1–3, fan, humidifying, dehumidifying, or ventilating. A fan accompanying another recognized stage is subordinate. Multiple remaining stages, or a mixture of recognized and unknown tokens, produce `multiple`; only unknown tokens produce `unknown`. An empty report means reported `idle`; a missing report means unavailable. The canonical stage then qualifies that detail against the selected current action as described above.

Vendor text is truncated to 64 characters, and text lists retain at most eight distinct nonempty items. `active_comfort_sensors` on the climate currently exposes a bounded source list; it does not prove present occupancy, actual participation, an average-temperature calculation, or a configured-versus-active distinction.

## Separate loss of data from loss of a capability

Source health has five states: `healthy`, `stale`, `unknown`, `unavailable`, and `missing`. A missing registry reference or required association is `missing`; a disabled entry or absent live state is unavailable. Literal `unknown` remains distinct. Contract failures can exclude an input as unavailable even when a raw state exists. Malformed numeric fields instead retain their source health and receive field-specific invalidity reasons. This distinction prevents an impossible reading from being published without inventing a transport outage.

Ecobee climate and air-quality inputs use `last_reported` age, with a configurable stale threshold (see [the settings table](user-guide.md#adjust-the-composition-or-its-waiting-periods)). Age must exceed the threshold to become stale. A deadline checks the next possible transition; ordinary unchanged reports need not republish the thermostat. Cloud report subscriptions allow unchanged reports to recover stale inputs and confirm pending commands. HomeKit climate, preset, and precise temperature have no age-based expiry: a quiet event-driven source is not declared stale solely because it has not changed. This does not establish that an undetected frozen device is healthy. The one exception is relative, not age-based: a precise sensor that fails to answer its own climate's changes becomes `stale`, as described below.

An unavailable HomeKit climate removes ordinary HomeKit-backed controls. A stale or unavailable Ecobee climate removes usable fallback and vendor context. Local preset and Clear Hold availability are evaluated independently from the climate's live value; a mapped action can remain writable when its state is `unknown`, provided the registry role, association, and non-unavailable state remain valid. A valid preset select with advertised choices and an unknown current selection produces the advisory `homekit_preset_unknown`; it becomes a problem if those conditions no longer hold.

The source-degraded binary sensor reports whether any nonadvisory degradation reason exists. It describes the mapping's data and capability condition, not command success. Structural defects such as removed or disabled references, lost device links, identity mismatch, or invalid optional roles create a nonpersistent mapping Repair. Temporary unreadability and semantic degradation also remain visible in snapshots; Repairs are not a duplicate of every runtime reason. State and relevant registry events re-evaluate the affected contracts and remove the Repair once those structural checks pass.

### Precise temperature needs local evidence to recover

The optional precise sensor refines the HomeKit climate reading only when both are usable and their temperatures agree within the climate serialization envelope: `0.050001` °C or `0.500001` °F. A valid precise number without a usable local climate comparison is `unverifiable`; disagreement is `diverged`. Either condition selects the normal climate fallback chain. A cloud reading never votes the precise sensor back into use.

A thermostat can deliver its rounded climate reading and precise characteristic as separate events. Routine healthy updates in this pair settle for 0.25 seconds before publication, coalescing the pair for that mapping. Availability changes, relevant command observations, and registry changes are handled immediately. A mismatch first encountered through another refresh receives its own bounded confirmation deadline. A new pair cancels the older candidate; repeated unrelated refreshes do not convert a transient mismatch into confirmed evidence. This is transport settling, not a freshness policy.

Once disagreement is confirmed after settling, recovery retains the rejected precise value and the actual climate/sensor registry-device association. It records the temperature in canonical Celsius and ignores only conversion noise within `1e-9`. That same source must report a **different** precise value that agrees with the local climate before precision can return. The old rejected value remains excluded even if the rounded climate later moves close enough to it. Unavailability, unknown comparison, rename, elapsed time, and repeated refreshes do not erase the evidence. Another confirmed divergent value replaces it. A real source-association replacement starts fresh; the evidence is mapping-local and in memory, so stopping the manager clears it.

During this exclusion, `homekit_temperature_recovery_pending` explains why an otherwise healthy precise source is not selected. The climate can continue using HomeKit's rounded reading or valid Ecobee fallback. The rule prevents previously demonstrated contrary evidence from disappearing merely because a value becomes plausible again; it does not detect every possible sensor freeze.

### A silent precise sensor is stale, and its source can be reloaded

The HomeKit adapter serializes the climate's rounded reading and the precise sensor from one characteristic, so every change in the rounded value implies a new precise value. When the climate's `current_temperature` changes twice after the precise sensor's last `last_changed`, and the oldest unanswered change is at least 60 seconds old, the manager marks the precise input `stale` with `homekit_temperature_silent`. Further unanswered changes do not postpone that boundary. The minimum age keeps a burst or reordering of transport events from qualifying. This replaces `diverged` and `recovery_pending` while silence lasts. Only a changed precise value answers a rounded change: a frozen entity can keep re-reporting its old value, which refreshes `last_reported` without clearing silence. Silence does not erase rejected evidence: a re-report of a rejected value remains excluded. A new precise value clears silence, and a real source-association replacement starts a new count.

The existing projection deadline also evaluates the 60-second silence boundary,
so detection does not require another source event. Answered changes cancel that
boundary; a quiet climate without contrary evidence never becomes silent.

Silence usually means Home Assistant's HomeKit entity stopped updating while the accessory still reports. Refreshing the entity does not restore it, but reloading the HomeKit Device entry does. The optional `reload_silent_temperature_source` setting, off by default, requests that reload through Core when one `homekit_controller` entry owns both the climate and the precise sensor. A lifecycle-owned task rechecks current evidence and command admission before starting recovery. Queued and running actions, including notifications, and pending confirmations block automatic recovery across every mapping sharing the HomeKit entry, including mappings without a precise sensor. Recovery is reconsidered when those blockers finish. While the reload is running, new actions for that entry are rejected before dispatch with a retry-after-recovery error. Stopping Unified closes command admission and releases its callbacks, timers and Repairs immediately. It cancels recovery that has not dispatched, but drains an already dispatched Core reload without cancelling the source's unload or setup. Completion cannot republish through the stopped manager. Core retains control of tracked-task cancellation during whole-Home-Assistant shutdown. Automatic recovery waits at least six hours between reload attempts of the same entry. A successful reload clears the collected evidence, so a sensor that stays silent must be detected again. When the setting is off, the cooldown blocks a reload, a reload fails, or a command is pending, a nonpersistent warning Repair appears. Its fix flow revalidates the loaded Unified entry and current mapping after confirmation, then joins the same lifecycle-owned recovery task. Queued or running actions and pending confirmations block a Repair reload too; the flow asks the user to retry after they finish. Cancelling the flow does not cancel a dispatched source reload. Without a single owning entry, the Repair only explains the manual step. Reloading restarts the source pairing, not Unified. This is the only case where Unified acts on a source entry's lifecycle; it never changes source configuration or credentials.

## Interpret a command as a bounded attempt

### Route by operation, then observe the designated source

All writes enter through the manager. Ordinary climate methods validate HomeKit-advertised capabilities and choices; setpoints must be finite and within HomeKit bounds, a supplied low/high pair must be ordered, and target humidity must be an integer within the writer's valid bounds. They do not synthesize unsupported controls. Service data cannot override the mapped writer: the manager inserts the resolved target after the caller's data.

| Unified operation | Single writer call | Eligible confirming observation |
| --- | --- | --- |
| HVAC mode, turn on/off, temperature or range, fan mode | Corresponding `climate` service on the mapped HomeKit climate | Mapped Ecobee climate report: requested mode, target fields, or fan mode. Turn on requires a valid non-off mode; turn off requires `off`. |
| Target humidity | `climate.set_humidity` on the mapped HomeKit climate | HomeKit climate target `humidity`. |
| Preset | `select.select_option` on the mapped HomeKit Current Mode select | That same select's reported option. |
| Resume program, including the Unified button | `button.press` on the mapped HomeKit Clear Hold button | None; successful service return is `submitted`. |
| Minimum fan runtime | `ecobee.set_fan_min_on_time` targeting the mapped Ecobee climate | Ecobee climate `fan_min_on_time`. |
| Create/delete vacation, occupancy modes, sensors used in climate | Corresponding `ecobee` service targeting the mapped Ecobee climate | None; these effects have no adequate confirmation field in the supported projection. Successful service return is `submitted`. |
| Thermostat notification | `notify.send_message` targeting the mapped Ecobee notify entity | None; notification is outside the command tracker and leaves its previous summary unchanged. |

The observer selection and normalized comparison are explicit; a HomeKit read projection cannot stand in for an Ecobee observation, and cloud preset context cannot confirm the local select. Source events from the wrong observer cannot confirm the current operation.

The vendor facade preserves narrow input contracts. Minimum fan runtime writes accept 0–60 minutes in steps of five, although observed values may be any integer in that range. Vacation names are trimmed and limited to 12 characters; heat/cool values use Ecobee writer bounds and must be ordered. Dates use `YYYY-MM-DD`, times `HH:MM:SS`, each endpoint requires both, and a fully specified end must follow its start. Vacation fan minimum permits integer minutes from 0–60. Occupancy updates require at least one boolean. Sensor participation requires 1–32 distinct device IDs owned by the mapped Ecobee config entry, with Ecobee identifiers; the profile is explicit or taken from usable Ecobee climate mode, with built-in names normalized to `Home`, `Away`, or `Sleep`. Vendor dispatch rechecks physical identity, live source eligibility, and registered service availability.

Notifications require a nonblank message, eligible explicit notify mapping, and the native notify service. They forward the message only; the platform accepts but does not forward a title. Their shared command lock gives them the same admission and stop behavior as other writes, without pretending the thermostat display provides a confirmable state.

### Distinguish dispatch from confirmation

A per-mapping FIFO lock serializes service dispatch in admitted order. It is released after the source call finishes; it does not wait for state confirmation. The next tracked command can therefore supersede a still-pending confirmation. Different mappings have independent locks. The push-driven climate, button, number and notify platforms disable Core's platform-wide update semaphore (`PARALLEL_UPDATES = 0`), so a waiting writer for one thermostat does not block another mapping. A new revision replaces the previous tracked command and its timeout; this is a latest-command summary, not a durable command history.

| Status | Evidence represented |
| --- | --- |
| `none` | No tracked command exists in this manager for the mapping. |
| `pending` | A revision has begun. Its writer may still be running, or may have returned successfully while an eligible matching observation is still awaited. |
| `confirmed` | The writer returned successfully and the current revision received an eligible matching observation. |
| `submitted` | An operation without a supported confirmation predicate returned successfully from its writer. |
| `unconfirmed` | The observation deadline expired, a tracked writer await was cancelled, or the manager stopped while that revision was pending. The effect remains uncertain. |
| `failed` | The tracked source call raised an exception. Unified reports a bounded translated error; the label does not prove that no partial external effect occurred. |

A matching report arriving during the awaited writer call is remembered but cannot confirm until that call succeeds. A cached value that already matches when the command begins is not itself a new confirmation event. The comparison requires all expected fields; numeric comparisons use absolute tolerance `0.11`, except temperature targets with a validated target step use half that step plus `1e-9`. Invalid or nonfinite values cannot confirm. Revision guards prevent an old callback from changing a newer tracked result. These checks establish a matching observation in the command interval, not proof that the command caused it or that the thermostat will retain it.

The confirmation timer starts after successful writer return when the command is still pending. Its length is a setting (see [the settings table](user-guide.md#adjust-the-composition-or-its-waiting-periods)) and is not a timeout around the source service call. Command age instead starts at revision creation and uses a monotonic clock. Timing out confirmation produces `unconfirmed`; it never retries, switches writers, or sends a rollback.

“One call” means one Unified invocation of one mapped Home Assistant source service for an admitted action; validation or stopped admission can result in zero calls. It is not a device-level exactly-once guarantee, a global lock across integrations, deduplication of repeated user calls, or a restriction on work the source integration performs internally. Cancellation while queued causes no dispatch. Cancellation during a tracked writer await preserves uncertainty and releases the lock without retry. Stop closes admission, rejects queued callers, cancels subscriptions and deadlines, and prevents late publication. It deliberately does not wait for or cancel an already-dispatched source effect; the caller may still receive that source call's eventual success or error.

## Keep configuration and entity identity stable

The native flow owns one config entry with a nonempty mapping collection.
Reconfigure stages adds, edits, and removals across thermostat mappings,
and datapoints. Save opens a changed-only native review with
source labels, order, and material selection policy; submitting that review
saves only if both entry data and options still match their original snapshots.
An unchanged save exits without a review or reload. Writer-reference changes
and mapping removals require explicit confirmation; observation-only edits and
name changes do not change the mapping ID. The last mapping cannot be removed
through this flow. Options independently update read preferences, cloud
staleness, and confirmation timing, with their own stale-edit guard; the
[settings table](user-guide.md#adjust-the-composition-or-its-waiting-periods)
owns their ranges and defaults. Changed accepted configuration reloads through native
config-entry APIs.

Editing can preserve an unchanged saved reference that is temporarily missing, and can retain an unchanged climate pairing whose identity is temporarily unproven. That allowance preserves intent; it does not validate a new source or restore runtime eligibility. An absent parent cannot establish the association of a newly selected optional source, and an explicit identity mismatch remains invalid. Accepted unknown data is preserved rather than silently erased.

The config entry schema is version 1.5. Core runs no migration for entries already at that version. For older major versions and differing minor versions, `async_migrate_entry` raises a translated `ConfigEntryError` with a remove-and-re-add message. Core rejects a future major version before calling that callback and reports its own migration error. None of these unsupported-version paths rewrites the entry. Datapoints and read preferences are optional. Minor version 5 prevents older code that ignores range fields from silently losing a configured selection policy: version 2026.9.17 rejects this newer schema. Code-only downgrade therefore requires a separately reviewed compatible configuration or recovery plan.

Setup rejects repeated mapping identities before creating a runtime or changing the entity registry; ambiguous identities must never select a command destination. Otherwise it installs the typed runtime, removes only this entry's Unified registry entities no longer declared by the mapping collection, starts subscriptions and snapshots, then forwards enabled platforms. A setup exception or cancellation stops both managers. Unload first asks Home Assistant to unload platforms; only success stops the managers. Both paths stop datapoint listeners before draining a dispatched source reload, and close command admission even if datapoint cleanup fails or is cancelled. Each subsequent setup creates a new manager, so command history and temperature-recovery evidence do not persist across reload. Registry listeners rebuild relevant subscriptions, recheck identity, and relink Unified entities when the HomeKit source device association changes. They do not create a replacement physical device.

## Expose a small, inspectable footprint

Each mapping declares a climate, minimum-fan-runtime number, equipment-stage sensor, and source-degraded problem sensor. AQI, CO2, VOC, Resume program button, and thermostat notify entities exist only when their sources are explicitly mapped. AQI, CO2, and VOC mirror vendor estimates that remain available on the source device, so Home Assistant creates their registry entries disabled; a user enables each one that has a consumer. A registry entry that already exists keeps its enabled or disabled state, and clearing the source removes the output. Preset support lives on the climate rather than adding another Unified select. The climate unique ID is the stable mapping ID; siblings append fixed suffixes. All link to the existing HomeKit-owned thermostat device and use native translated entity names. Cloud sensors are available when their own projected value exists; the number additionally requires usable Ecobee writer state, and action entities expose their own writer eligibility.

The climate publishes bounded source health, selected-source names, degradation, vendor context, comfort-sensor lists, and a command summary containing only revision, operation, and status. It omits elapsed ages from entity attributes so the passage of time alone need not churn recorded state. Comfort-sensor lists, command confirmation, problem reasons, and advisories are marked unrecorded on the climate; the problem entity also marks its detail attributes unrecorded. Equipment stage is an enum, while AQI, CO2, and VOC are native measurement sensors with declared quantities and units. These choices bound state shape and preserve useful native history without exporting every raw attribute. They do not remove data held by the source integrations or make all Unified state private.

Diagnostic export has a separate allow list. It labels mappings as `mapping_1`, `mapping_2`, and so on and includes schema versions, availability, capability predicates, source health and current ages, field provenance, degradation, and bounded command metadata. It omits mapping names and IDs, source entity/device identifiers, raw states and attributes, command payloads, and notification text. Source and command ages are recomputed when diagnostics are requested without publishing a new entity state. Source-service exceptions are translated without propagating arbitrary upstream error text.
