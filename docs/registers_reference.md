# Sprsun Select CGK-025V3L (Carel FW 2325) — Modbus Register Reference

Canonical human-readable reference for the Carel FW 2325 (`Code 1 3 2`, `FW 2325 00`) Modbus TCP register map defined in [`config/registers.yaml`](../config/registers.yaml).

- **Gateway:** Elfin-EW11/EW11A (`192.168.0.207:502`, Unit ID `1`, `19200 8N2 Half-Duplex`)
- **Addressing:** 0-based (`address_base: 0`)
- **Read-only scope:** `FC01` (Coils), `FC02` (Discrete Inputs), `FC03` (Holding Registers). `FC04` (Input Registers) is completely unused (all zeros).
- **Verified convention:**
  - `A/B-verified` (`verified: true` in `config/registers.yaml`): physically modified or toggled on the Carel panel and observed transitioning in a live Modbus capture.
  - `panel-matched` (`verified: false`): exact value match against a physical Carel panel screen snapshot (`C101`–`C108`, `U00`–`U14`), not yet individually A/B-edited.
  - `stride-inferred` (`verified: false`): address inferred from a verified sibling stride (e.g., `TIMER2` or `Timezone 3–4`).
  - `telemetry-correlated` (`verified: false`): correlated against multi-day live operation, pending direct wall-panel confirmation.

---

## 1. Carel FW 2325 Protocol & Panel Quirks

1. **Numeric edits require `ENTER` (`↵`) to commit to Modbus:** On Carel pGD1 screens, pressing `▲`/`▼` on a numeric field buffers the draft locally in the display editor; the Modbus `FC03` register does not change until `ENTER` is pressed to move off the field. Boolean `FC01` switches commit immediately.
2. **RTC buffer (`FC03@182..187`) refreshes on UI/clock events:** Unlike a continuously ticking clock, `FC03@185..186` only refreshes its Modbus registers when the controller clock UI (`C101`) or similar UI events occur. Always treat host UTC timestamps as authoritative for telemetry.
3. **Mixed 32-bit float encoding:** Most temperature setpoints are `int16 × 0.1 °C`, **except** `U14 AntiLegionella Temp.Setp.` (`FC03@471..472`), which is an **IEEE-754 big-endian (`ABCD`) `float32`** (e.g., `65.0 °C = (17026, 0) = 0x42820000`, `65.2 °C = (17026, 26214)`, `65.5 °C = (17027, 0)`).
4. **Empty / zero address regions observed in baseline scans (`0..1000`):**
   - `FC01 55..250`: all `False` in baseline (only `FC01@109` is mapped above `54`).
   - `FC03 346..431`: all `0`.
   - `FC03 491..1000`: all `0` (verified via full `501:1000` scan with 0 errors).
   - `FC04`: all `0` (unused).

---

## 2. `FC01` — Control Coils (Read-Only Mapped, `poll_tier: slow`)

| Addr | Key | Panel Screen / Parameter | Baseline | Status | Notes |
| ---: | :--- | :--- | :---: | :---: | :--- |
| `1` | `chassis_crank_heater_enable` | `U06` Enable chassis/crankcase heater | `ON` | `A/B-verified` | `Enable=True`, `Disable=False` |
| `2` | `auto_start_enable` | `U09` Auto Start | `OFF` | `A/B-verified` | `Disable=False`, `Enable=True` |
| `38` | `timezone_onoff_enable` | `C102` Timezone onoff | `ON` | `A/B-verified` | `Enable=True`, `Disable=False` |
| `39` | `timezone_setpoint_enable` | `C102` Timezone setpoint | `ON` | `A/B-verified` | `Enable=True`, `Disable=False` |
| `40` | `unit_power_on` | Main Unit ON/OFF | `ON` | `A/B-verified` | Turning `OFF` transitions `FC03@217` `1 -> 6` |
| `47` | `pump_auto_enable` | `U05` Pump auto | `OFF` | `A/B-verified` | `DISABLE=False`, `ENABLE=True` |
| `52` | `amb_temp_switch_enable` | `U10` AmbTemp Switch — Enable Switch | `OFF` | `A/B-verified` | Enabling switched `FC03@0` `1 -> 4` |
| `109` | `antilegionella_enable` | `U14` Enable antileg. | `OFF` | `A/B-verified` | `NO=False`, `YES=True` |

---

## 3. `FC03` — Usermask Configuration (`U00`–`U10`, `poll_tier: slow`)

| Addr | Key | Screen | Panel Label | Type / Scale | Baseline | Status | Notes |
| ---: | :--- | :---: | :--- | :--- | :---: | :---: | :--- |
| `0` | `work_mode` | `U00` | Work mode select | `enum` | `Heating (1)` | `A/B-verified` | `1=Heating`, `4` observed on `U10` switch; other modes unconfirmed |
| `1` | `heating_setpoint` | `U01` | Heating setp. | `int16 × 0.1 °C` | `28.5 °C` | `A/B-verified` | Tested `28.5 -> 28.6 -> 28.5 °C` |
| `2` | `cooling_setpoint` | `U01` | Cooling setp. | `int16 × 0.1 °C` | `25.0 °C` | `panel-matched` | Pending individual A/B test |
| `3` | `hot_water_setpoint` | `U01` | Hotwater setp. | `int16 × 0.1 °C` | `41.0 °C` | `panel-matched` | Pending individual A/B test |
| `4` | `hot_water_temp_diff` | `U02` | Hot water Temp.diff. | `int16 × 0.1 °C` | `2.4 °C` | `panel-matched` | Pending individual A/B test |
| `6` | `cool_heat_temp_diff` | `U03` | Cool & heat Temp.diff. | `int16 × 0.1 °C` | `4.0 °C` | `panel-matched` | Pending individual A/B test |
| `7` | `cool_heat_stop_temp_diff` | `U03` | Cool & heat Stop temp.diff. | `int16 × 0.1 °C` | `2.5 °C` | `panel-matched` | Pending individual A/B test |
| `8` | `pid_kp` | `U04` | PID Kp | `int16 × 0.1 °C` | `5.0 °C` | `panel-matched` | Pending individual A/B test |
| `9` | `pid_integral_s` | `U04` | PID Integral | `uint16` (`s`) | `200 s` | `panel-matched` | Pending individual A/B test |
| `10` | `pid_differential_s` | `U04` | PID Differential | `uint16` (`s`) | `0 s` | `panel-matched` | Pending individual A/B test |
| `11` | `pump_work_mode` | `U05` | Pump work | `enum` | `Normal (0)` | `A/B-verified` | Tested `0 -> 1 -> 0`; exact label for `1` (`Interval` vs `Demand`) unconfirmed |
| `12` | `fan_mode` | `U06` | Fan mode | `enum` | `EcoMode (2)` | `panel-matched` | Other mode integers unconfirmed |
| `13` | `aux_heater_comp_delay_min` | `U07` | Comp.delay | `uint16` (`min`) | `5 min` | `panel-matched` | Pending individual A/B test |
| `14` | `aux_heater_ext_temp_setpoint` | `U07` | Ext.temp.setp. | `int16 × 0.1 °C` | `-15.0 °C` | `panel-matched` | Pending individual A/B test |
| `15` | `pump_delta_temp_setpoint` | `U08` | Delta temp.set | `int16 × 0.1 °C` | `20.0 °C` | `panel-matched` | Pending individual A/B test |
| `28` | `amb_temp_switch_setpoint` | `U10` | AmbTemp Switch Setp. | `int16 × 0.1 °C` | `15.0 °C` | `panel-matched` | Pending individual A/B test |
| `29` | `amb_temp_switch_diff` | `U10` | Amb Temp.diff | `int16 × 0.1 °C` | `4.0 °C` | `panel-matched` | Pending individual A/B test |
| `488` | `active_target_temp_candidate` | — | Active calculated target | `int16 × 0.1 °C` | `30.2 °C` | `telemetry-correlated` | Jumped `30.2 -> 35.7 -> 30.2 °C` on `U10` switch toggle |

---

## 4. `FC03` — Eco Mode Heating / Cooling / DHW Curves (`U11`–`U13`, `poll_tier: slow`)

All 24 curve points are `int16 × 0.1 °C`. Note the non-contiguous upper tail block `336..338` holding `Cool Y1`, `Heat Y4`, and `Hot Water Y4`:

| Curve / Screen | Point | AmbTemp `X` Addr (Key) | Panel `X` | Setpoint `Y` Addr (Key) | Panel `Y` | `Y` Status |
| :--- | :-: | :--- | ---: | :--- | ---: | :---: |
| **Cool (`U11`)** | 1 | `276` (`eco_cool_x1_temp`) | `19.7 °C` | **`336`** (`eco_cool_y1_temp`) | `40.5 °C` | `panel-matched` |
| **Cool (`U11`)** | 2 | `277` (`eco_cool_x2_temp`) | `25.0 °C` | `288` (`eco_cool_y2_temp`) | `15.0 °C` | `panel-matched` |
| **Cool (`U11`)** | 3 | `278` (`eco_cool_x3_temp`) | `30.0 °C` | `289` (`eco_cool_y3_temp`) | `12.0 °C` | `panel-matched` |
| **Cool (`U11`)** | 4 | `279` (`eco_cool_x4_temp`) | `35.0 °C` | `290` (`eco_cool_y4_temp`) | `12.0 °C` | `panel-matched` |
| **Heat (`U12`)** | 1 | `280` (`eco_heat_x1_temp`) | `-9.6 °C` | `291` (`eco_heat_y1_temp`) | `32.1 °C` | **`A/B-verified`** |
| **Heat (`U12`)** | 2 | `281` (`eco_heat_x2_temp`) | `-2.5 °C` | `292` (`eco_heat_y2_temp`) | `31.3 °C` | `panel-matched` |
| **Heat (`U12`)** | 3 | `282` (`eco_heat_x3_temp`) | `2.7 °C` | `293` (`eco_heat_y3_temp`) | `30.6 °C` | `panel-matched` |
| **Heat (`U12`)** | 4 | `283` (`eco_heat_x4_temp`) | `9.6 °C` | **`337`** (`eco_heat_y4_temp`) | `29.9 °C` | `panel-matched` |
| **Hot Water (`U13`)** | 1 | `284` (`eco_hot_water_x1_temp`) | `0.0 °C` | `294` (`eco_hot_water_y1_temp`) | `36.9 °C` | `panel-matched` |
| **Hot Water (`U13`)** | 2 | `285` (`eco_hot_water_x2_temp`) | `10.0 °C` | `295` (`eco_hot_water_y2_temp`) | `35.1 °C` | `panel-matched` |
| **Hot Water (`U13`)** | 3 | `286` (`eco_hot_water_x3_temp`) | `19.8 °C` | `296` (`eco_hot_water_y3_temp`) | `32.0 °C` | `panel-matched` |
| **Hot Water (`U13`)** | 4 | `287` (`eco_hot_water_x4_temp`) | `29.9 °C` | **`338`** (`eco_hot_water_y4_temp`) | `40.6 °C` | **`A/B-verified`** |

---

## 5. `FC03` — Clock, Timers, Timezone Setpoints & AntiLegionella (`C101`–`C108`, `U14`)

### 5.1 Controller RTC (`C101`, `FC03@182..187`)
- `182` `rtc_year` (`uint16`, `panel-matched`), `183` `rtc_month` (`uint16`, `panel-matched`), `184` `rtc_day` (`uint16`, `panel-matched`), `185` `rtc_hour` (`uint16`, `A/B-verified`), `186` `rtc_minute` (`uint16`, `A/B-verified`), `187` `rtc_weekday` (`uint16`, `1=Monday`, `panel-matched`).

### 5.2 Weekly ON/OFF Schedules — `TIMER1` (`C103`/`C103-1`) & `TIMER2` (`C104`/`C104-1`)
Both timers share an identical **28-register** `uint16` layout (14 ON hour/min pairs followed by 14 OFF hour/min pairs):

| Day | `TIMER1` ON (`h, min`) | `TIMER1` OFF (`h, min`) | `TIMER2` ON (`h, min`) | `TIMER2` OFF (`h, min`) |
| :--- | :---: | :---: | :---: | :---: |
| Monday | `218, 219` | `232, 233` | **`432`**, `433` | **`446`**, `447` |
| Tuesday | **`220`**, `221` | `234, 235` | `434, 435` | `448, 449` |
| Wednesday | `222, 223` | `236, 237` | `436, 437` | `450, 451` |
| Thursday | `224, 225` | `238, 239` | `438, 439` | `452, 453` |
| Friday | `226, 227` | `240, 241` | **`440`**, `441` | `454, 455` |
| Saturday | `228, 229` | `242, 243` | `442, 443` | `456, 457` |
| Sunday | `230, 231` | `244, 245` | `444, 445` | `458, 459` |

*(Bold addresses `220`, `432`, `440`, `446` are `A/B-verified`; remaining `TIMER1` entries are `panel-matched` and remaining `TIMER2` entries are `stride-inferred`.)*

### 5.3 Timezone 1–4 Setpoints (`C105`–`C108`, `FC03@246..261`, stride 4)
All temperature offsets/setpoints are `int16 × 0.1 °C`. Slot `+1` in each 4-register block (`247, 251, 255, 259`) is unused/reserved.

| Screen | Cooling Temp (`+0`) | Unused (`+1`) | Heating Temp (`+2`) | Tank Temp (`+3`) | Status |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `C105` Timezone 1 | `246` (`tz1_cooling_temp`) | `247` | `248` (`tz1_heating_temp`) | `249` (`tz1_tank_temp`) | **`A/B-verified`** |
| `C106` Timezone 2 | `250` (`tz2_cooling_temp`) | `251` | `252` (`tz2_heating_temp`) | `253` (`tz2_tank_temp`) | **`A/B-verified`** |
| `C107` Timezone 3 | `254` (`tz3_cooling_temp`) | `255` | `256` (`tz3_heating_temp`) | `257` (`tz3_tank_temp`) | `stride-inferred` |
| `C108` Timezone 4 | `258` (`tz4_cooling_temp`) | `259` | `260` (`tz4_heating_temp`) | `261` (`tz4_tank_temp`) | `stride-inferred` |

### 5.4 AntiLegionella (`U14`, `FC03@471..476`)

| Addr | Key | Panel Label | Type | Baseline | Status | Notes |
| :--- | :--- | :--- | :--- | :---: | :---: | :--- |
| `471..472` | `antilegionella_temp_setpoint` | Temp.Setp. | `float32` (big-endian) | `65.0 °C` | **`A/B-verified`** | Tested `65.0 -> 65.2 -> 65.5 -> 65.0 °C` |
| `473` | `antilegionella_weekday` | TIMER day | `uint16` | `1` (`MON`) | `panel-matched` | Sunday encoding (`0` vs `7`) unconfirmed |
| `474` | `antilegionella_start_hour` | TIMER start | `uint16` (`h`) | `8 h` (`08:00`) | `panel-matched` | `FC03@475 = 0` (start min or unused) |
| `476` | `antilegionella_end_hour` | TIMER end | `uint16` (`h`) | `11 h` (`11:00`) | `panel-matched` | Pending individual A/B test |

---

## 6. Active Telemetry, Firmware & Discrete I/O (`FC02` & `FC03`)

- **Verified `FC03` fast telemetry (`188..206, 211`):** Probes `B1`–`B9` (`188..196`), `Y1` fan (`197`), `Y3` pump (`198`), `Sm11`/`Sm12` DC fans (`199..202`), BLDC compressor req/act/speed (`203..205`), evaporation temp (`206`), suction superheat (`211`).
- **Verified `FC03` Power+ inverter (`333..335`):** `motor_power_kw` (`0.1 kW`), `motor_voltage_v` (`V`), `motor_current_a` (`0.1 A`, ~0.2 A idle offset).
- **Verified `FC03` firmware (`325..329`, slow):** `1, 3, 2, 2325, 0`.
- **Unverified `FC03` fast candidates:** `207` (Main EEV steps), `208` (`drive_temp_candidate`, `0.1 K` discharge superheat `B4 - T_sat(B6)`), `217` (`unit_status_candidate`: `1=ON/Active`, `6=OFF/Standby`), `309` (Secondary / EVI EEV steps).
- **`FC02` Discrete I/O (`fast`):**
  - Verified: `6` (`D02` fan low speed), `10` (`D06` crankcase heater).
  - Telemetry-correlated (`verified: false`): `0` (Unit Power-ON), `1` (Flow Switch NC / Pump-OFF inverse), `2..4` (`Id3..Id5` candidates), `7` (`D03` 4-way reversing valve / defrost), `8` (`D04` pump relay), `9` (`D05` chassis/basepan heater), `11` (`D07` 3-way valve), `178` (pump mirror), `179` (compressor run / inverse of `D06`), `180` (outdoor fan / heating run), `183` (unit Power-ON mirror).

---

## 7. Unconfirmed, Unknown & Missing Registers (Open Items)

### 7.1 Unconfirmed Enum Mappings
- **`FC03@11` (`pump_work_mode`, `U05 Pump work`):** `0 = Normal` is confirmed and `0 -> 1 -> 0` was A/B-verified, but **which exact panel option corresponds to `1` (`Interval` vs `Demand`) and whether a `2` option exists** is unconfirmed.
- **`FC03@0` (`work_mode`, `U00 Work mode select`):** `1 = Heating` and `4` (observed when `U10 AmbTemp Switch` was enabled) are confirmed; enum values for `Cooling`, `Hot Water`, `Heating + Hot Water`, and `Cooling + Hot Water` are unconfirmed.
- **`FC03@12` (`fan_mode`, `U06 Fan mode`):** `2 = EcoMode` is panel-matched; enum values for `Normal`, `Night`, or other fan modes are unconfirmed.
- **`FC03@217` (`unit_status_candidate`):** `1 = ON/Active` and `6 = OFF/Standby` are confirmed; other status codes (e.g., defrost, cooling, DHW, alarm/fault) are unconfirmed.
- **`FC03@187` (`rtc_weekday`) & `FC03@473` (`antilegionella_weekday`):** `1 = Monday` is observed on both; Sunday encoding (`0` vs `7`) is unconfirmed.

### 7.2 Panel Parameters Not Yet Located in `FC01/FC03 0..500`
- **`U06 Enable heater` (`Disable` on panel):** Initially suspected to be `FC01@47`, which was later A/B-proven to be `U05 Pump auto`. `U06 Enable heater` may live at `FC03@5` (currently `0`, between `U02` at `4` and `U03` at `6`) or another coil/register.
- **`C105`–`C108` Timezone 1–4 start times (`H:M`):** Editing `Timezone 1` and `Timezone 2` from `0:0 -> 0:1` produced no change anywhere in `FC01 0..500` or `FC03 0..500`. Possible causes: unmapped on Modbus, located above `1000`, or only written when the hour component is non-zero.
- **`FC03@247, 251, 255, 259`:** Unused `+1` slots inside the `Timezone 1–4` blocks (`246..261`) — stayed `0` across all `C105`/`C106` edits.
- **`FC03@475`:** Zero slot between `antilegionella_start_hour` (`474`) and `antilegionella_end_hour` (`476`) — possibly start minute or unused.
- **`D08` (terminal pump) & `D09` (backup electric heater):** Not yet observed flipping in `raw_fc02_0_14_mask` / `raw_fc02_178_186_mask`.

### 7.3 Observed Moving / Non-Zero Registers Without Confirmed Panel Labels
- **Mode-switch reaction registers (moved simultaneously on `U10 AmbTemp Switch` toggle, Dec 28):**
  - `FC03@18`: `500 -> 400 -> 500`
  - `FC03@212`: `1 -> 4 -> 1` (tracks `FC03@0` work mode)
  - `FC03@215`: `1 -> 2 -> 1`
- **`FC03@216`:** Tracks `B1 / inlet_temp` (`FC03@188`) 1:1 in every recording (likely control-loop return water temperature input).
- **Unmapped `FC01` coils observed `True` in baseline (`0..250`):** `19, 22, 29, 30, 31, 32, 36, 37, 42, 53, 54`.
- **Unmapped non-zero `FC03` service/factory blocks:** `16..27`, `30..181`, `263..275`, `297..308`, `310..324`, `330..332`, `339..345`, `460..470`, `478..487`, `489..490` (likely defrost, factory limits, inverter/EEV tables — not exposed on Usermask `U00`–`U14`).

### 7.4 Pre-Phase 4b Write-Safety Checklist
Before any register is added to the Phase 4b write `allowlist`:
- Individually A/B-verify (`ENTER`-committed) any `panel-matched` (`verified: false`) setpoint, differential, Eco curve point, or schedule register slated for write control.
- Resolve the `FC03@11` (`pump_work_mode`) and `FC03@0` (`work_mode`) enum labels directly from the panel.
- Verify `U06 Enable heater` and `C105`–`C108` start times if needed for UI display or control.
