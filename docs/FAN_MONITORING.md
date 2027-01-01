# Read-only fan monitoring

The dashboard's Fans section displays exposed Linux hwmon RPM readings alongside
GPU telemetry. It uses the existing authenticated `/api/system` response and
shared SSE sampler. The monitoring collector adds no route, credential,
background service, dependency, driver installation or Compose permission.
Production remains entirely on Ubuntu; Windows mock mode supplies clearly
labelled simulated readings.

The optional [fan controls](FAN_CONTROLS.md) overlay adds a separate root broker,
control API and dashboard sliders; the [fan-to-GPU matching tool](FAN_GPU_MATCHING.md)
re-measures the physical fan/GPU mapping after wiring changes. Monitoring itself
remains read-only and works without either optional deployment.

The collector opens controller `name` and matching `fanN_input` attributes for
reading. For the three identity-matched controlled channels only (IT8620
`it87.2624` fan2 and IT8792 `it87.2656` fan2/fan3) it also reads `pwmN` and
`pwmN_enable` read-only so the dashboard can show observed output and automatic
mode. It never writes any attribute, never opens PWM for IT8792 fan1 (the CPU
fan) or IT8620 fan1, never opens minimum-RPM or alarm attributes, never executes
commands, and never loads drivers or changes host configuration. The hardware
driver's own initialization is outside this application's read-only boundary.
Do not load a driver merely to populate this UI.

Discovery uses `/sys/class/hwmon` visible to the API process. Standard controller
symlinks are supported. Enumeration and text reads are bounded, with at most 32
controllers, 16 inputs per controller and 64 total readings per sample. Partial
or truncated results are labelled. Device identity derives from the controller's
device path basename rather than relying solely on volatile hwmon numbers.

When the driver is absent, sysfs is hidden, or readings are unreadable, the panel
reports unavailable. It does not retain a disappeared channel as fresh data.
Missing or invalid RPM is null, distinct from a measured zero. Zero means no
rotation was reported; it can also indicate an unused input or missing tachometer
signal, so the UI does not declare a fan failure.

Zero-RPM inputs are hidden by default to reduce unused-header clutter. A
“Show zero-RPM inputs” toggle reveals them without changing sensor collection or
hardware settings. Filtering uses each latest reading, so a newly connected fan
appears automatically once it reports positive RPM, and an input reporting zero
is hidden again unless the toggle is on. Unreadable inputs remain visible as
unavailable. The display preference lasts for the mounted panel only; it does not
change API data, hide inputs permanently or persist browser credentials. When
the optional broker exposes controls, controlled cards remain visible at zero RPM
so their controls do not disappear; all other zero-RPM inputs use this toggle.

Fan data inherits the existing stream cadence and stale warnings. Some monitoring
chips refresh more slowly than the UI; a new stream frame is not proof of a new
hardware conversion. A stale sample explicitly says current speeds are unknown.
Older API versions without a fans field remain supported by the frontend.

## Current P100 server boundary

On the operator's X99-SLI-CF, the packaged `it87` driver is loaded through
`/etc/modules-load.d` with default options; monitoring does not load it. Two
controllers are exposed: IT8620 at `it87.2624` and IT8792 at `it87.2656`.

- **IT8792 `it87.2656` fan1** is the CPU fan running below 1,000 RPM. The
  telemetry collector marks it with `role: "cpu"`; the dashboard labels it
  **CPU**, it has no controls and it is never written by the broker or matching
  tool.
- **IT8620 `it87.2624` fan1** is unpopulated (0 RPM). It is not in the broker
  allowlist and is hidden by the zero-RPM filter.
- The three GPU cooling fans are controlled as `fan1` = IT8792 `it87.2656` fan3,
  `fan2` = IT8620 `it87.2624` fan2 and `fan3` = IT8792 `it87.2656` fan2. The
  measured GPU mapping is recorded in [FAN_GPU_MATCHING.md](FAN_GPU_MATCHING.md).

An earlier external mapping experiment was followed by sudden power-off during
an IT8620 PWM4 write; those scripts are retired and are not called here. No
control path probes or writes IT8620 PWM1 or PWM3–6, or IT8792 PWM1. The
SpeedFan developer's historical warning for IT8620E PWM4 on some Gigabyte boards
reinforces that monitoring support is not permission to write arbitrary exposed
control channels:
https://almico.com/sfarticle.php?id=6

Sensor-channel names do not prove physical motherboard header identities. The
optional matching tool provides the measured fan-to-GPU evidence instead of
inferring it from labels.

## Validation

Backend tests cover read-only RPM and controlled-channel PWM reads,
malformed/denied/missing data, sensor removal, bounds, live sample integration,
CPU role labelling, controlled-channel exclusions and mock isolation. Browser
tests cover numeric/zero/unavailable readings, stale and disappeared data, stream
updates, the CPU badge and absence of CPU controls, disabled controls without a
broker, mock labelling and mobile layout. Container acceptance checks fan fields
in both authenticated REST and real HTTP SSE. Synthetic files and mocks are
software evidence, not new physical fan readings. Merge and production
deployment remain separate operator actions.
