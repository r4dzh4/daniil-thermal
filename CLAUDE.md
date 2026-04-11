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

## Energy audit calculation (СНиП 23-02-2003)

See `report_generator.py` for full implementation:
- R₀ from surface temperature: `q = (t_air_in - t_surface) / Rsi`, `R₀ = (t_surface - t_outdoor) / q`
- Annual losses via ГСОП: `Q = n * (F/R₀) * ГСОП * 24` [Wh/year], ГСОП=4943.4 for Moscow
- R_req = 3.13 м²К/Вт for Moscow residential walls
- Q_conv = α_ext * F * (T_outer - T_outdoor), Q_rad = σ*ε*F*(T_outer⁴ - T_outdoor⁴)

T_OUTDOOR_C must be set to **actual current outdoor temperature** via POST /settings before measurements.

## API endpoints

- `GET /` — web UI
- `GET /measure` — live measurement (U/R/q, YUV frame)
- `POST /snapshot` — save snapshot (NPZ + PNG + meta JSON), returns temp_flat
- `GET /snapshot/<name>/data` — returns temp_flat + dist_flat for saved snapshot
- `GET /snapshots` — list saved snapshots
- `GET /report/<snap_name>` — generate HTML energy audit report
- `POST /settings {"t_outdoor_c": X}` — set outdoor temperature
