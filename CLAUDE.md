# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

ДанИИл — portable thermal camera for building energy auditing.
Hardware: Guide iLC212R (USB 04b4:f7f7) + TOFSense-F UART + Raspberry Pi (aarch64).
Web interface on Flask at port 5000.

## Raspberry Pi access

```bash
ssh -i ~/.ssh/daniil_key radzha_gil@172.20.10.5
sudo systemctl restart daniil.service
sudo journalctl -u daniil.service -f
```

IP 172.20.10.5 is valid when Pi is connected to iPhone hotspot. Run `hostname -I` on Pi to check current IP.

## Key files

- `server.py` — Flask API, all endpoints
- `capture_pipeline.py` — camera + TOFSense thread, CapturePipeline class
- `report_generator.py` — HTML energy audit report (СНиП 23-02-2003 methodology)
- `static/index.html` — web UI (vanilla JS, no build step)
- `guide_sdk.py` — ctypes wrapper for libguideusb2livestream.so

## Deploy / run

```bash
cd /home/radzha_gil/guide_thermal
venv/bin/python server.py --port 5000   # direct run
sudo systemctl restart daniil.service  # via systemd (production)
```

SDK library must be at `/usr/local/lib/libguideusb2livestream.so` (aarch64 only).
Venv: `venv/bin/python`. Do NOT run with system Python.

## Systemd service

File: `/etc/systemd/system/daniil.service`
ExecStartPre does `chmod a+rw` on all USB devices to fix permission issues.
If camera returns -2 on init: `sudo fuser -k 5000/tcp && sudo systemctl restart daniil.service`

## udev rule

`/etc/udev/rules.d/99-guide-thermal.rules`:
`SUBSYSTEM=="usb", ATTR{idVendor}=="04b4", ATTR{idProduct}=="f7f7", MODE="0666", GROUP="plugdev"`

## SDK call order (critical)

`guide_usb_initial()` → `guide_usb_opencommandcontrol()` → sleep 2s → `guide_measure_loadcurve()` → `guide_usb_openstream()`

## Temperature calibration (YUV-based)

SDK temperatures drift to ~55°C after warmup — unusable. Use YUV Y-channel (UYVY422, Y at odd bytes):
- `T_min = air_temp - 8.0`, `T_max = air_temp + 16.0`, `scale = (T_max-T_min)/219.0`
- `T_pixel = T_min + max(0, Y - 16) * scale`

## TOFSense protocol

UART `/dev/ttyUSB0` at 921600 baud. Header `0x57 0x00 0xFF`, 16-byte packets, distance at bytes [8..9] uint16 LE. Use median of 7 readings.

## Energy audit calculation (СНиП 23-02-2003 / СП 50.13330.2020)

After CTO review (April 2026) методика упрощена, детали в `report_generator.py`:

**Используемые формулы:**
- R₀_оценка от T стены: `q = (T_in - T_surface)/Rsi`, `R₀ = (T_surface - T_out)/q`
- Если `|T_in − T_out| < 10°C` — R₀ из справочника по типу конструкции (`CONSTRUCTION_TYPES`)
- Мгновенный поток: `Q = n · (T_in − T_out) · F / R₀` [Вт]
- Годовой через ГСОП: `Q_year = n · F · GSOP_Ch / R₀` [Вт·ч/год], GSOP=4943.4 °С·сут

**Удалены (нельзя определить из термокартинки):**
- Qл = σ·ε·F·(T⁴−T⁴) — излучение, не относится к теплопотерям через конструкцию
- R₀ через Σ(δ/λ) — нет способа узнать состав стены
- Коэф. теплотехнической однородности r — справочный параметр проектировщика

**CONSTRUCTION_TYPES** (`report_generator.py`): wall / window / roof / floor_cold.
Каждый задаёт `R0_ref`, `R_req`, `n`. Выбирается в UI и через POST /settings.

**FOV тепловизора** (не дальномера!): по умолчанию `25°×19°` (объектив 6.8мм
у Guide iLC212R). Настраивается через POST /settings `hfov_deg`/`vfov_deg`.
Если в компании объектив 2.3мм — выставить `56°×42°`.

T_OUTDOOR_C и construction_type задаются через POST /settings ДО снимков.

## API endpoints

- `GET /` — web UI
- `GET /measure` — live measurement (U/R/q, YUV frame)
- `POST /snapshot` — save snapshot (NPZ + PNG + meta JSON), returns temp_flat
- `GET /snapshot/<name>/data` — returns temp_flat + dist_flat for saved snapshot
- `GET /snapshots` — list saved snapshots
- `GET /report/<snap_name>` — generate HTML energy audit report
- `GET|POST /settings` — `{t_outdoor_c, construction_type, hfov_deg, vfov_deg}`
- `POST /snapshots/clear` — delete all snapshots
- `GET|POST /auto` — periodic capture on/off

## Tests

`python -m unittest discover -s tests` — 34 tests (area geometry, methodology, API).
A3 ruler test (`test_area.py::TestA3PaperRulerTest`) — регрессия «FOV дальномера».

## Principle
- Think Before Coding. Wrong assumptions, hidden confusion, missing tradeoffs
- Simplicity First. Overcomplication, bloated abstractions
- Surgical Changes. Orthogonal edits, touching code you shouldn't
- Goal-Driven Execution. Leverage through tests-first, verifiable success criteria
- "Add validation" → "Write tests for invalid inputs, then make them pass"
- "Fix the bug" → "Write a test that reproduces it, then make it pass"
- "Refactor X" → "Ensure tests pass before and after"
- Don't use embedded imports or functions
- USE SOLID principle
- Use TDD principle of developing
- Clean unused code