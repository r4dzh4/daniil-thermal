#!/usr/bin/env python3
"""
server.py — Flask API для ДанИИл тепловизора.

Эндпоинты:
  GET  /                         — веб-интерфейс
  GET  /measure                  — живое измерение (U/R/q)
  GET  /history?n=100            — история последних измерений
  GET  /status                   — статус железа и серверного времени
  GET|POST /auto                 — вкл/выкл периодической записи
  GET|POST /settings             — выставить t_outdoor_c / construction_type
  POST /snapshot                 — сохранить радиометрический снимок
  GET  /snapshot/<name>/data     — temp_flat + dist_flat для hover
  GET  /snapshots                — список снимков
  GET  /snapshots/<file>         — отдать файл
  POST /snapshots/clear          — удалить все снимки
  GET  /report/<name>            — HTML-отчёт по снимку
"""

import argparse
import base64
import glob
import json
import math
import os
import sys
import threading
import time
from datetime import datetime
from io import BytesIO

# UTF-8 stdout для корректного вывода кириллицы на Windows-консоли (cp1251/866).
# На Linux (Raspberry Pi) уже UTF-8 — вызов безопасно no-op.
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import numpy as np
from flask import Flask, Response, jsonify, request, send_from_directory
from PIL import Image

from capture_pipeline import (
    CapturePipeline, HFOV_DEG, VFOV_DEG, WIDTH, HEIGHT, compute_dist_matrix,
)
import report_generator as rg

app = Flask(__name__, static_folder="static")

pipeline: CapturePipeline = None
_auto_running  = False
_auto_thread   = None
_auto_interval = 10

# ── Настройки (меняются через POST /settings) ────────────────────────
SETTINGS = {
    "t_outdoor_c":       -10.0,        # текущая уличная температура, °C
    "construction_type": rg.DEFAULT_TYPE,  # wall / window / roof / floor_cold
    "hfov_deg":          HFOV_DEG,
    "vfov_deg":          VFOV_DEG,
}

SNAPSHOTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "snapshots")
os.makedirs(SNAPSHOTS_DIR, exist_ok=True)


# ══════════════════════════════════════════════════════════════════════
#  Ironbow LUT — серверный рендер PNG
# ══════════════════════════════════════════════════════════════════════

def _build_ironbow_lut() -> np.ndarray:
    stops = [
        (0.0,  (0,   0,   0)),
        (0.06, (16,  0,   50)),
        (0.14, (48,  0,   100)),
        (0.25, (100, 0,   120)),
        (0.38, (155, 0,   80)),
        (0.50, (195, 30,  0)),
        (0.62, (220, 80,  0)),
        (0.74, (245, 140, 0)),
        (0.86, (255, 210, 30)),
        (0.94, (255, 240, 130)),
        (1.0,  (255, 255, 255)),
    ]
    lut = np.zeros((256, 3), dtype=np.uint8)
    for i in range(256):
        t = i / 255.0
        lo, hi = stops[0], stops[-1]
        for s in range(len(stops) - 1):
            if stops[s][0] <= t <= stops[s + 1][0]:
                lo, hi = stops[s], stops[s + 1]
                break
        span = hi[0] - lo[0]
        f = 0.0 if span < 1e-9 else (t - lo[0]) / span
        lut[i] = [int(lo[1][c] + f * (hi[1][c] - lo[1][c])) for c in range(3)]
    return lut

_IRONBOW_LUT = _build_ironbow_lut()


def _temp_to_png_b64(temp_matrix: np.ndarray, scale: int = 2) -> str:
    mn, mx = temp_matrix.min(), temp_matrix.max()
    norm = ((temp_matrix - mn) / (mx - mn + 1e-6) * 255).astype(np.uint8)
    rgb = _IRONBOW_LUT[norm]
    img = Image.fromarray(rgb, "RGB")
    if scale > 1:
        img = img.resize((WIDTH * scale, HEIGHT * scale), Image.NEAREST)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


# ══════════════════════════════════════════════════════════════════════
#  Геометрия кадра
# ══════════════════════════════════════════════════════════════════════

def _pixel_metric_size(distance_m: float) -> tuple:
    """
    Угловой размер одного пикселя в метрах при расстоянии distance_m,
    используя FOV ТЕПЛОВИЗОРА (не дальномера!).

    Возвращает (px_w_m, px_h_m).
    """
    px_w_angular = 2.0 * math.tan(math.radians(SETTINGS["hfov_deg"]) / 2.0) / WIDTH
    px_h_angular = 2.0 * math.tan(math.radians(SETTINGS["vfov_deg"]) / 2.0) / HEIGHT
    return distance_m * px_w_angular, distance_m * px_h_angular


def _apply_yuv_calibration(snap: dict) -> None:
    """
    Заменяет frame_flat SDK-температурами, посчитанными из YUV Y-канала:
    T_pix = T_min + max(0, Y-16) · (T_max - T_min) / 219
    SDK-значения после прогрева дрейфуют до ~55°C, YUV нормируется к
    воздуху каждую минуту.
    """
    yuv_flat = snap.get("yuv_flat")
    if not yuv_flat or len(yuv_flat) != WIDTH * HEIGHT:
        return
    air_temp = float(snap.get("air_temp_c") or 20.0)
    if not math.isfinite(air_temp):
        air_temp = 20.0
    T_min = air_temp - 8.0
    T_max = air_temp + 16.0
    scale = (T_max - T_min) / 219.0
    calibrated = [T_min + max(0, y - 16) * scale for y in yuv_flat]
    snap["frame_flat"]  = calibrated
    snap["min_temp"]    = round(min(calibrated), 2)
    snap["max_temp"]    = round(max(calibrated), 2)
    snap["mean_temp"]   = round(sum(calibrated) / len(calibrated), 2)
    cy, cx              = HEIGHT // 2, WIDTH // 2
    snap["center_temp"] = round(calibrated[cy * WIDTH + cx], 2)


def enrich_snap(snap: dict) -> dict:
    """Дополняет снимок U/R/q и общей оценкой теплопотерь кадра."""
    if not snap:
        return snap
    _apply_yuv_calibration(snap)

    t_out    = SETTINGS["t_outdoor_c"]
    t_air_in = float(snap.get("air_temp_c") or rg.T_INT_DESIGN)
    mean     = float(snap.get("mean_temp", t_air_in))

    r_meas = rg.calc_r_measured(mean, t_out, t_air_in=t_air_in)
    snap["r_value"]       = round(r_meas, 3) if r_meas else None
    snap["u_value"]       = round(rg.calc_u(r_meas or 0), 3) if r_meas else None
    snap["heat_flux_wm2"] = round((t_air_in - mean) / rg.RSI, 2)

    flat = snap.get("frame_flat")
    dist_mm = int(snap.get("distance_mm") or 1000)
    if flat and len(flat) == WIDTH * HEIGHT:
        temp_matrix = np.array(flat, dtype=np.float32).reshape((HEIGHT, WIDTH))
        dist_matrix = compute_dist_matrix(
            float(dist_mm),
            hfov_deg=SETTINGS["hfov_deg"], vfov_deg=SETTINGS["vfov_deg"],
        )
        px_w, px_h = _pixel_metric_size(1.0)  # на 1 м, ниже умножим на фактич.
        d_m = dist_matrix / 1000.0
        area_px = (d_m * px_w) * (d_m * px_h)
        flux_px = (t_air_in - temp_matrix) / rg.RSI
        snap["heat_loss_w"] = round(float((flux_px * area_px).sum()), 2)
        snap["area_m2"]     = round(float(area_px.sum()), 4)
    return snap


# ══════════════════════════════════════════════════════════════════════
#  Сегментация стены — пиксели холоднее 70-го перцентиля (без тёплых тел).
# ══════════════════════════════════════════════════════════════════════

def _segment_wall(temp_matrix: np.ndarray) -> tuple:
    flat_temps = temp_matrix.flatten()
    wall_threshold = float(np.percentile(flat_temps, 70))
    wall_mask = temp_matrix <= wall_threshold
    return wall_mask, wall_threshold


# ══════════════════════════════════════════════════════════════════════
#  FLASK
# ══════════════════════════════════════════════════════════════════════

@app.route("/")
def index():
    return send_from_directory("static", "index.html")


@app.route("/measure", methods=["GET"])
def measure():
    snap = pipeline.state.save_snapshot()
    if not snap:
        return jsonify({"error": "Камера ещё не готова"}), 503
    resp = jsonify(enrich_snap(snap))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/history", methods=["GET"])
def history():
    n    = request.args.get("n", 100, type=int)
    hist = pipeline.state.get_history()[-n:]
    return jsonify({
        "count": len(hist),
        "measurements": [enrich_snap(dict(e)) for e in hist],
    })


@app.route("/status", methods=["GET"])
def status():
    st = pipeline.state
    with st._lock:
        has_frame = st.thermal_matrix is not None
        frame_age = round(time.time() - st.timestamp, 2) if has_frame else None

    return jsonify({
        "camera_ready":    has_frame,
        "frame_age_s":     frame_age,
        "frame_count":     st.frame_count,
        "mock_mode":       pipeline.mock,
        "tof_available":   pipeline._tof is not None,
        "sensors": {
            "distance_mm": st.distance_mm,
            "air_temp_c":  st.air_temp_c,
            "humidity_pct": st.humidity_pct,
            "pressure_hpa": st.pressure_hpa,
        },
        "auto_running":    _auto_running,
        "auto_interval_s": _auto_interval,
        "history_count":   len(st.get_history()),
        "server_time":     datetime.now().isoformat(),
        "settings":        dict(SETTINGS),
    })


@app.route("/auto", methods=["GET", "POST"])
def auto():
    global _auto_running, _auto_thread, _auto_interval

    if request.method == "GET":
        return jsonify({"auto_running": _auto_running, "interval_s": _auto_interval})

    data   = request.get_json(silent=True) or {}
    action = data.get("action", "start")
    iv     = data.get("interval", _auto_interval)
    if isinstance(iv, (int, float)) and iv >= 1:
        _auto_interval = int(iv)

    if action == "start" and not _auto_running:
        _auto_running = True

        def _loop():
            global _auto_running
            while _auto_running:
                pipeline.state.save_snapshot()
                time.sleep(_auto_interval)

        _auto_thread = threading.Thread(target=_loop, daemon=True, name="auto-snap")
        _auto_thread.start()
        return jsonify({"status": "started", "interval_s": _auto_interval})

    if action == "stop":
        _auto_running = False
        return jsonify({"status": "stopped"})

    return jsonify({"status": "ok", "auto_running": _auto_running})


@app.route("/settings", methods=["GET", "POST"])
def settings():
    if request.method == "GET":
        return jsonify({
            **SETTINGS,
            "construction_types": {k: v["label"] for k, v in rg.CONSTRUCTION_TYPES.items()},
        })
    data = request.get_json(silent=True) or {}

    if "t_outdoor_c" in data:
        try:
            SETTINGS["t_outdoor_c"] = float(data["t_outdoor_c"])
        except (TypeError, ValueError):
            return jsonify({"error": "t_outdoor_c должен быть числом"}), 400

    if "construction_type" in data:
        key = str(data["construction_type"])
        if key not in rg.CONSTRUCTION_TYPES:
            return jsonify({"error": f"Неизвестный тип конструкции: {key}"}), 400
        SETTINGS["construction_type"] = key

    if "hfov_deg" in data:
        try:
            v = float(data["hfov_deg"])
            if not 1.0 <= v <= 180.0:
                raise ValueError
            SETTINGS["hfov_deg"] = v
        except (TypeError, ValueError):
            return jsonify({"error": "hfov_deg должен быть в [1, 180]"}), 400

    if "vfov_deg" in data:
        try:
            v = float(data["vfov_deg"])
            if not 1.0 <= v <= 180.0:
                raise ValueError
            SETTINGS["vfov_deg"] = v
        except (TypeError, ValueError):
            return jsonify({"error": "vfov_deg должен быть в [1, 180]"}), 400

    return jsonify(SETTINGS)


# ── Радиометрический снимок ──────────────────────────────────────────

@app.route("/snapshot", methods=["POST"])
def take_snapshot():
    state = pipeline.state
    snap  = state.snapshot()
    if not snap or not snap.get("frame_flat"):
        return jsonify({"error": "Нет данных кадра"}), 503

    _apply_yuv_calibration(snap)

    temp_matrix = np.array(snap["frame_flat"], dtype=np.float32).reshape((HEIGHT, WIDTH))
    center_dist = snap["distance_mm"] if snap["distance_mm"] > 0 else 1000
    dist_matrix = compute_dist_matrix(
        float(center_dist),
        hfov_deg=SETTINGS["hfov_deg"], vfov_deg=SETTINGS["vfov_deg"],
    )

    ts        = datetime.now().strftime("%Y%m%d_%H%M%S")
    base_name = f"snapshot_{ts}"

    npz_path = os.path.join(SNAPSHOTS_DIR, f"{base_name}.npz")
    np.savez_compressed(npz_path, temp=temp_matrix, dist=dist_matrix)

    t_out    = SETTINGS["t_outdoor_c"]
    t_air_in = float(snap.get("air_temp_c") or rg.T_INT_DESIGN)
    if t_air_in < 5:
        t_air_in = rg.T_INT_DESIGN

    wall_mask, wall_threshold = _segment_wall(temp_matrix)
    wall_temps = temp_matrix[wall_mask]
    wall_mean  = float(wall_temps.mean()) if wall_mask.any() else float(temp_matrix.mean())

    # Площадь через FOV камеры (а не дальномера!)
    px_w, px_h = _pixel_metric_size(1.0)
    d_m      = dist_matrix / 1000.0
    area_px  = (d_m * px_w) * (d_m * px_h)
    wall_area = float(area_px[wall_mask].sum())

    wall_px_count = int(wall_mask.sum())
    print(f"\n[SNAPSHOT] {base_name}")
    # debug-лог площади (единый формат согласно разбору CTO)
    rg.compute_zone_area(
        center_dist / 1000.0, wall_px_count,
        SETTINGS["hfov_deg"], SETTINGS["vfov_deg"], WIDTH, HEIGHT,
    )

    r_meas = rg.calc_r_measured(wall_mean, t_out, t_air_in=t_air_in)
    ctype  = rg.get_type(SETTINGS["construction_type"])
    r0     = r_meas if (r_meas and abs(t_air_in - t_out) >= 10) else ctype["R0_ref"]

    losses = rg.calc_losses(
        t_in=t_air_in, t_out=t_out, area_m2=wall_area,
        r0=r0, r_req=ctype["R_req"], n=ctype["n"],
    )

    meta = {
        "timestamp":       snap["timestamp"],
        "center_dist_mm":  int(center_dist),
        "air_temp_c":      snap.get("air_temp_c"),
        "humidity_pct":    snap.get("humidity_pct"),
        "pressure_hpa":    snap.get("pressure_hpa"),
        "temp_min":        round(float(temp_matrix.min()), 2),
        "temp_max":        round(float(temp_matrix.max()), 2),
        "temp_mean":       round(float(temp_matrix.mean()), 2),
        "temp_center":     round(float(temp_matrix[HEIGHT//2, WIDTH//2]), 2),
        "wall_temp_mean":  round(wall_mean, 2),
        "wall_threshold":  round(wall_threshold, 2),
        "wall_area_m2":    round(wall_area, 4),
        "wall_px_count":   wall_px_count,
        "dist_min_mm":     round(float(dist_matrix.min()), 1),
        "dist_max_mm":     round(float(dist_matrix.max()), 1),
        "t_outdoor_c":         t_out,
        "construction_type":   SETTINGS["construction_type"],
        "construction_label":  ctype["label"],
        "hfov_deg":            SETTINGS["hfov_deg"],
        "vfov_deg":            SETTINGS["vfov_deg"],
        "r0_used":             round(r0, 3),
        "r0_ref":              ctype["R0_ref"],
        "r_req":               ctype["R_req"],
        "r_measured":          round(r_meas, 3) if r_meas else None,
        "u_value":             round(rg.calc_u(r0), 3),
        "heat_loss_w":         losses["q_meas_w"],
        "heat_loss_req_w":     losses["q_req_w"],
        "delta_q_w":           losses["delta_q_w"],
        "gcal_year":           losses["gcal_year"],
        "rub_year":            losses["rub_year"],
        "rub_loss_year":       losses["rub_loss_year"],
        "width":               WIDTH,
        "height":              HEIGHT,
    }
    with open(os.path.join(SNAPSHOTS_DIR, f"{base_name}_meta.json"), "w") as mf:
        json.dump(meta, mf, indent=2)

    # PNG preview: YUV Y-channel если есть, иначе серверный ironbow
    yuv_flat = snap.get("yuv_flat")
    if yuv_flat and len(yuv_flat) == WIDTH * HEIGHT:
        yuv_arr = np.array(yuv_flat, dtype=np.uint8).reshape((HEIGHT, WIDTH))
        ymin, ymax = int(yuv_arr.min()), int(yuv_arr.max())
        norm = ((yuv_arr.astype(np.float32) - ymin) / max(ymax - ymin, 1) * 255).astype(np.uint8)
        rgb  = _IRONBOW_LUT[norm]
        img  = Image.fromarray(rgb, "RGB").resize((WIDTH * 4, HEIGHT * 4), Image.NEAREST)
        buf  = BytesIO(); img.save(buf, format="PNG")
        png_b64 = base64.b64encode(buf.getvalue()).decode()
    else:
        png_b64 = _temp_to_png_b64(temp_matrix, scale=4)
    png_path = os.path.join(SNAPSHOTS_DIR, f"{base_name}_preview.png")
    with open(png_path, "wb") as pf:
        pf.write(base64.b64decode(png_b64))

    return jsonify({
        "name":        base_name,
        "timestamp":   snap["timestamp"],
        "npz_url":     f"/snapshots/{base_name}.npz",
        "png_url":     f"/snapshots/{base_name}_preview.png",
        "preview_b64": png_b64,
        "temp_flat":   temp_matrix.flatten().tolist(),
        "dist_flat":   dist_matrix.flatten().tolist(),
        "meta":        meta,
    })


@app.route("/report/<snap_name>", methods=["GET"])
def get_report(snap_name):
    meta_path = os.path.join(SNAPSHOTS_DIR, f"{snap_name}_meta.json")
    npz_path  = os.path.join(SNAPSHOTS_DIR, f"{snap_name}.npz")

    if not os.path.exists(meta_path) or not os.path.exists(npz_path):
        return f"Снимок {snap_name} не найден", 404

    with open(meta_path) as mf:
        meta = json.load(mf)

    data   = np.load(npz_path)
    temp_m = data["temp"]
    dist_m = data["dist"]

    t_out     = meta.get("t_outdoor_c", SETTINGS["t_outdoor_c"])
    ctype_key = meta.get("construction_type", SETTINGS["construction_type"])

    hfov = meta.get("hfov_deg", SETTINGS["hfov_deg"])
    vfov = meta.get("vfov_deg", SETTINGS["vfov_deg"])

    wall_mask, _ = _segment_wall(temp_m)
    wall_mean = float(temp_m[wall_mask].mean()) if wall_mask.any() else float(temp_m.mean())

    # Пересчёт площади на актуальных FOV / расстоянии
    px_w_angular = 2.0 * math.tan(math.radians(hfov) / 2.0) / WIDTH
    px_h_angular = 2.0 * math.tan(math.radians(vfov) / 2.0) / HEIGHT
    d_m       = dist_m / 1000.0
    area_px   = (d_m * px_w_angular) * (d_m * px_h_angular)
    wall_area = float(area_px[wall_mask].sum())

    png_path = os.path.join(SNAPSHOTS_DIR, f"{snap_name}_preview.png")
    if os.path.exists(png_path):
        ann_img = Image.open(png_path).convert("RGB")
    else:
        yuv_norm = ((temp_m - temp_m.min()) / (temp_m.max() - temp_m.min() + 1e-6) * 255).astype(np.uint8)
        rgb = _IRONBOW_LUT[yuv_norm]
        ann_img = Image.fromarray(rgb, "RGB").resize((WIDTH * 2, HEIGHT * 2), Image.NEAREST)

    snap_meta_for_report = {
        "timestamp":      meta.get("timestamp", datetime.now().isoformat()),
        "air_temp_c":     meta.get("air_temp_c") or rg.T_INT_DESIGN,
        "wall_temp_mean": round(wall_mean, 2),
        "mean_temp":      meta.get("temp_mean", 0),
    }

    temp_flat = [round(float(v), 2) for v in temp_m.flatten()]

    html = rg.generate_html_report(
        snap              = snap_meta_for_report,
        annotated_img     = ann_img,
        wall_mean         = wall_mean,
        wall_area_m2      = wall_area,
        t_out             = t_out,
        construction_type = ctype_key,
        temp_flat         = temp_flat,
    )
    return Response(html, mimetype="text/html; charset=utf-8")


@app.route("/snapshots/clear", methods=["POST"])
def clear_snapshots():
    files = glob.glob(os.path.join(SNAPSHOTS_DIR, "snapshot_*"))
    for f in files:
        try:
            os.remove(f)
        except OSError:
            pass
    return jsonify({"deleted": len(files)})


@app.route("/snapshots", methods=["GET"])
def list_snapshots():
    files = sorted(
        glob.glob(os.path.join(SNAPSHOTS_DIR, "snapshot_*_meta.json")),
        reverse=True,
    )[:20]
    result = []
    for mf_path in files:
        base = os.path.basename(mf_path).replace("_meta.json", "")
        try:
            with open(mf_path) as mf:
                meta = json.load(mf)
        except (OSError, json.JSONDecodeError):
            meta = {}
        result.append({
            "name":     base,
            "npz_url":  f"/snapshots/{base}.npz",
            "png_url":  f"/snapshots/{base}_preview.png",
            "meta":     meta,
        })
    return jsonify(result)


@app.route("/snapshot/<snap_name>/data", methods=["GET"])
def snapshot_data(snap_name):
    npz_path = os.path.join(SNAPSHOTS_DIR, f"{snap_name}.npz")
    if not os.path.exists(npz_path):
        return jsonify({"error": "not found"}), 404
    data = np.load(npz_path)
    return jsonify({
        "temp_flat": [round(float(v), 2) for v in data["temp"].flatten()],
        "dist_flat": [round(float(v), 1) for v in data["dist"].flatten()],
    })


@app.route("/snapshots/<path:filename>")
def serve_snapshot_file(filename):
    return send_from_directory(SNAPSHOTS_DIR, filename)


# ══════════════════════════════════════════════════════════════════════
#  Запуск
# ══════════════════════════════════════════════════════════════════════

def main():
    global pipeline

    parser = argparse.ArgumentParser(description="ДанИИл Flask API")
    parser.add_argument("--mock", action="store_true")
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument("--host", type=str, default="0.0.0.0")
    args = parser.parse_args()

    pipeline = CapturePipeline(mock=args.mock)
    pipeline.start()

    timeout = 5.0 if args.mock else 35.0
    print(f"[Server] Ожидаем первый кадр (до {timeout:.0f} с)...")
    if pipeline.wait_ready(timeout=timeout):
        print("[Server] Камера готова")
    else:
        print("[Server] Предупреждение: камера ещё не готова")

    print(f"[Server] http://{args.host}:{args.port}/")
    print(f"[Server] FOV тепловизора: {SETTINGS['hfov_deg']}°×{SETTINGS['vfov_deg']}°")
    print(f"[Server] Тип конструкции по умолчанию: {SETTINGS['construction_type']}")
    app.run(host=args.host, port=args.port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
