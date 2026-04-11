#!/usr/bin/env python3
"""
server.py — Flask API для ДанИИл тепловизора
Эндпоинты: /measure /history /status /auto /snapshot /snapshots
"""

import argparse
import base64
import glob
import json
import math
import os
import signal
import threading
import time
from datetime import datetime
from io import BytesIO

try:
    import report_generator as rg
    _RG_AVAILABLE = True
except ImportError:
    _RG_AVAILABLE = False

import numpy as np
from flask import Flask, jsonify, request, send_from_directory
from PIL import Image

from capture_pipeline import CapturePipeline, WIDTH, HEIGHT, compute_dist_matrix

app = Flask(__name__, static_folder="static")

pipeline: CapturePipeline = None
_auto_running  = False
_auto_thread   = None
_auto_interval = 10
T_OUTDOOR_C    = -10.0   # расчётная уличная температура (°C), задаётся через POST /settings

SNAPSHOTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "snapshots")
os.makedirs(SNAPSHOTS_DIR, exist_ok=True)

# --- Ironbow LUT (server-side PNG generation) ---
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
    """Render temperature matrix as ironbow PNG, return base64 string."""
    mn, mx = temp_matrix.min(), temp_matrix.max()
    norm = ((temp_matrix - mn) / (mx - mn + 1e-6) * 255).astype(np.uint8)
    rgb = _IRONBOW_LUT[norm]  # (H, W, 3)
    img = Image.fromarray(rgb, "RGB")
    if scale > 1:
        img = img.resize((WIDTH * scale, HEIGHT * scale), Image.NEAREST)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


# --- Утилиты: U/R ---

def calc_u_value(t_surface: float, t_air_in: float = 20.0,
                 t_air_out: float = -10.0, Rsi: float = 0.13) -> float:
    delta = t_air_in - t_air_out
    if abs(delta) < 1.0:
        return None
    q = (t_air_in - t_surface) / Rsi
    return round(max(0.0, q / delta), 3)


def calc_r_value(t_inner: float, t_outer: float,
                 t_air_in: float = 20.0, Rsi: float = 0.13) -> float:
    q = (t_air_in - t_inner) / Rsi
    if abs(q) < 0.1:
        return None
    return round(max(0.0, (t_inner - t_outer) / q), 3)


def enrich_snap(snap: dict) -> dict:
    """Add U/R/q and per-pixel heat loss to a snapshot dict."""
    if not snap:
        return snap

    # Replace drifting SDK temperatures with YUV-derived calibration
    yuv_flat = snap.get("yuv_flat")
    if yuv_flat and len(yuv_flat) == WIDTH * HEIGHT:
        air_temp = float(snap.get("air_temp_c") or 20.0)
        T_min = air_temp - 8.0    # coldest expected (cold wall ~14°C when air=22°C)
        T_max = air_temp + 16.0   # warmest expected (human body surface ~36°C)
        scale = (T_max - T_min) / 219.0
        calibrated = [T_min + max(0, y - 16) * scale for y in yuv_flat]
        snap["frame_flat"]   = calibrated
        snap["min_temp"]     = round(min(calibrated), 2)
        snap["max_temp"]     = round(max(calibrated), 2)
        snap["mean_temp"]    = round(sum(calibrated) / len(calibrated), 2)
        cy, cx               = HEIGHT // 2, WIDTH // 2
        snap["center_temp"]  = round(calibrated[cy * WIDTH + cx], 2)

    mean     = snap.get("mean_temp", 20.0)
    t_air_in = float(snap.get("air_temp_c") or 20.0)
    snap["u_value"]       = calc_u_value(mean, t_air_in=t_air_in, t_air_out=T_OUTDOOR_C)
    snap["r_value"]       = calc_r_value(mean, T_OUTDOOR_C, t_air_in=t_air_in)
    snap["heat_flux_wm2"] = round((t_air_in - mean) / 0.13, 2)

    # Per-pixel heat loss using frame_flat + distance
    flat = snap.get("frame_flat")
    dist_mm = int(snap.get("distance_mm") or 1000)
    if flat and len(flat) == WIDTH * HEIGHT:
        temp_matrix = np.array(flat, dtype=np.float32).reshape((HEIGHT, WIDTH))
        dist_matrix = compute_dist_matrix(float(dist_mm))
        px_w = 2 * math.tan(math.radians(25.0) / 2) / WIDTH
        px_h = 2 * math.tan(math.radians(19.0) / 2) / HEIGHT
        d_m = dist_matrix / 1000.0
        area_px = (d_m * px_w) * (d_m * px_h)
        flux_px = (t_air_in - temp_matrix) / 0.13
        snap["heat_loss_w"] = round(float((flux_px * area_px).sum()), 2)
        snap["area_m2"]     = round(float(area_px.sum()), 4)
    return snap


# --- Flask маршруты ---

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
    return jsonify({"count": len(hist), "measurements": [enrich_snap(dict(e)) for e in hist]})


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
        },
        "auto_running":    _auto_running,
        "auto_interval_s": _auto_interval,
        "history_count":   len(st.get_history()),
        "server_time":     datetime.now().isoformat(),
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


# --- Настройки ---

@app.route("/settings", methods=["GET", "POST"])
def settings():
    global T_OUTDOOR_C
    if request.method == "GET":
        return jsonify({"t_outdoor_c": T_OUTDOOR_C})
    data = request.get_json(silent=True) or {}
    if "t_outdoor_c" in data:
        T_OUTDOOR_C = float(data["t_outdoor_c"])
    return jsonify({"t_outdoor_c": T_OUTDOOR_C})


# --- Радиометрический снимок ---

@app.route("/snapshot", methods=["POST"])
def take_snapshot():
    """
    Сохраняет радиометрический снимок:
      - .npz: temp[192,256] float32 (°C) + dist[192,256] float32 (мм)
      - _meta.json: метаданные (сенсоры, статистика)
      - _preview.png: ironbow PNG 512×384

    Возвращает JSON с preview_b64 для немедленного отображения
    и URL для скачивания NPZ.
    """
    state = pipeline.state
    snap  = state.snapshot()
    if not snap or not snap.get("frame_flat"):
        return jsonify({"error": "Нет данных кадра"}), 503

    # Apply YUV calibration (same as enrich_snap) to get real temperatures
    yuv_flat = snap.get("yuv_flat")
    if yuv_flat and len(yuv_flat) == WIDTH * HEIGHT:
        air_temp = float(snap.get("air_temp_c") or 20.0)
        T_min = air_temp - 8.0
        T_max = air_temp + 16.0
        scale = (T_max - T_min) / 219.0
        calibrated = [T_min + max(0, y - 16) * scale for y in yuv_flat]
        snap["frame_flat"] = calibrated

    temp_matrix = np.array(snap["frame_flat"], dtype=np.float32).reshape((HEIGHT, WIDTH))

    # Расстояние до каждого пикселя через геометрическую проекцию
    center_dist = snap["distance_mm"] if snap["distance_mm"] > 0 else 1000
    dist_matrix = compute_dist_matrix(float(center_dist))

    ts        = datetime.now().strftime("%Y%m%d_%H%M%S")
    base_name = f"snapshot_{ts}"

    # --- Сохранить NPZ ---
    npz_path = os.path.join(SNAPSHOTS_DIR, f"{base_name}.npz")
    np.savez_compressed(npz_path, temp=temp_matrix, dist=dist_matrix)

    # --- Метаданные ---
    t_in  = 20.0
    t_out = float(snap.get("air_temp_c", 0.0))
    px_w  = 2 * math.tan(math.radians(25.0) / 2) / WIDTH
    px_h  = 2 * math.tan(math.radians(19.0) / 2) / HEIGHT

    # Отделяем стену от тёплых объектов (тело, отопление).
    # "Стена" = пиксели холоднее 70-го перцентиля.
    flat_temps = temp_matrix.flatten()
    wall_threshold = float(np.percentile(flat_temps, 70))
    wall_mask = temp_matrix <= wall_threshold

    d_m      = dist_matrix / 1000.0
    area_px  = (d_m * px_w) * (d_m * px_h)
    flux_px  = (t_in - temp_matrix) / 0.13
    loss_px  = flux_px * area_px

    total_loss_w = float(loss_px.sum())
    total_area   = float(area_px.sum())
    wall_loss_w  = float(loss_px[wall_mask].sum())
    wall_area    = float(area_px[wall_mask].sum())

    wall_temps = temp_matrix[wall_mask]
    wall_mean  = float(wall_temps.mean()) if wall_mask.any() else float(temp_matrix.mean())

    meta = {
        "timestamp":      snap["timestamp"],
        "center_dist_mm": int(center_dist),
        "air_temp_c":     snap.get("air_temp_c"),
        "temp_min":       round(float(temp_matrix.min()), 2),
        "temp_max":       round(float(temp_matrix.max()), 2),
        "temp_mean":      round(float(temp_matrix.mean()), 2),
        "temp_center":    round(float(temp_matrix[HEIGHT//2, WIDTH//2]), 2),
        "wall_temp_mean": round(wall_mean, 2),
        "wall_threshold": round(wall_threshold, 2),
        "dist_min_mm":    round(float(dist_matrix.min()), 1),
        "dist_max_mm":    round(float(dist_matrix.max()), 1),
        "heat_loss_w":    round(wall_loss_w, 2),
        "area_m2":        round(wall_area, 4),
        "t_outdoor_c":    T_OUTDOOR_C,
        "u_value":        round(calc_u_value(wall_mean,
                              t_air_in=float(snap.get("air_temp_c") or 20.0),
                              t_air_out=T_OUTDOOR_C) or 0, 3),
        "r_value":        round(calc_r_value(wall_mean, T_OUTDOOR_C,
                              t_air_in=float(snap.get("air_temp_c") or 20.0)) or 0, 3),
        "hfov_deg":       25.0,
        "vfov_deg":       19.0,
        "width":          WIDTH,
        "height":         HEIGHT,
    }
    with open(os.path.join(SNAPSHOTS_DIR, f"{base_name}_meta.json"), "w") as mf:
        json.dump(meta, mf, indent=2)

    # --- PNG preview: YUV-based (same as live view) or fallback to temp ---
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

    # Плоские массивы для отображения в UI (temp + dist для hover)
    return jsonify({
        "name":         base_name,
        "timestamp":    snap["timestamp"],
        "npz_url":      f"/snapshots/{base_name}.npz",
        "png_url":      f"/snapshots/{base_name}_preview.png",
        "preview_b64":  png_b64,
        "temp_flat":    temp_matrix.flatten().tolist(),
        "dist_flat":    dist_matrix.flatten().tolist(),
        "meta":         meta,
    })


@app.route("/report/<snap_name>", methods=["GET"])
def get_report(snap_name):
    """Generate and return HTML energy audit report for a snapshot."""
    if not _RG_AVAILABLE:
        return "report_generator.py не найден", 500

    meta_path = os.path.join(SNAPSHOTS_DIR, f"{snap_name}_meta.json")
    npz_path  = os.path.join(SNAPSHOTS_DIR, f"{snap_name}.npz")

    if not os.path.exists(meta_path) or not os.path.exists(npz_path):
        return f"Снимок {snap_name} не найден", 404

    with open(meta_path) as mf:
        meta = json.load(mf)

    data   = np.load(npz_path)
    temp_m = data["temp"]   # (192, 256) float32 °C
    dist_m = data["dist"]   # (192, 256) float32 мм

    t_out      = meta.get("t_outdoor_c", T_OUTDOOR_C)
    air_temp_c = meta.get("air_temp_c") or 20.0

    # Wall separation: pixels below 70th percentile
    wall_threshold = float(np.percentile(temp_m.flatten(), 70))
    wall_mask = temp_m <= wall_threshold
    wall_mean = float(temp_m[wall_mask].mean()) if wall_mask.any() else float(temp_m.mean())

    # Area / heat-loss (using actual indoor air temp from sensor)
    t_air_in = float(air_temp_c)
    px_w = 2 * math.tan(math.radians(25.0) / 2) / WIDTH
    px_h = 2 * math.tan(math.radians(19.0) / 2) / HEIGHT
    d_m  = dist_m / 1000.0
    area_px  = (d_m * px_w) * (d_m * px_h)
    flux_px  = (t_air_in - temp_m) / 0.13
    wall_loss_w = float((flux_px * area_px)[wall_mask].sum())
    wall_area   = float(area_px[wall_mask].sum())

    # Recalculate R/U with actual temperatures (meta may have been saved with wrong t_air_in)
    r_val = calc_r_value(wall_mean, t_out, t_air_in=t_air_in) or 0.0
    u_val = calc_u_value(wall_mean, t_air_in=t_air_in, t_air_out=t_out) or 0.0

    # Load thermal image (no zone annotations)
    png_path = os.path.join(SNAPSHOTS_DIR, f"{snap_name}_preview.png")
    if os.path.exists(png_path):
        ann_img = Image.open(png_path).convert("RGB")
    else:
        yuv_norm = ((temp_m - temp_m.min()) / (temp_m.max() - temp_m.min() + 1e-6) * 255).astype(np.uint8)
        rgb = _IRONBOW_LUT[yuv_norm]
        ann_img = Image.fromarray(rgb, "RGB").resize((WIDTH * 2, HEIGHT * 2), Image.NEAREST)

    snap_meta_for_report = {
        "timestamp":      meta.get("timestamp", datetime.now().isoformat()),
        "air_temp_c":     air_temp_c,
        "wall_temp_mean": round(wall_mean, 2),
        "mean_temp":      meta.get("temp_mean", 0),
    }

    # Round to 2 decimals to keep JSON small
    temp_flat = [round(float(v), 2) for v in temp_m.flatten()]

    html = rg.generate_html_report(
        snap          = snap_meta_for_report,
        zones         = [],
        annotated_img = ann_img,
        wall_mean     = wall_mean,
        wall_area_m2  = wall_area,
        total_loss_w  = wall_loss_w,
        r_value       = r_val,
        u_value       = u_val,
        t_out         = t_out,
        temp_flat     = temp_flat,
    )
    from flask import Response
    return Response(html, mimetype="text/html; charset=utf-8")


@app.route("/snapshots/clear", methods=["POST"])
def clear_snapshots():
    files = glob.glob(os.path.join(SNAPSHOTS_DIR, "snapshot_*"))
    for f in files:
        try:
            os.remove(f)
        except Exception:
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
        except Exception:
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
    """Return temp_flat and dist_flat arrays for an existing snapshot (for hover)."""
    npz_path = os.path.join(SNAPSHOTS_DIR, f"{snap_name}.npz")
    if not os.path.exists(npz_path):
        return jsonify({"error": "not found"}), 404
    data = np.load(npz_path)
    temp_m = data["temp"]
    dist_m = data["dist"]
    return jsonify({
        "temp_flat": [round(float(v), 2) for v in temp_m.flatten()],
        "dist_flat": [round(float(v), 1) for v in dist_m.flatten()],
    })


@app.route("/snapshots/<path:filename>")
def serve_snapshot_file(filename):
    return send_from_directory(SNAPSHOTS_DIR, filename)


# --- Запуск ---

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
    app.run(host=args.host, port=args.port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
