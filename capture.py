#!/usr/bin/env python3
# capture.py - сбор тепловых данных с Guide USB-камеры на Raspberry Pi
import ctypes
import os
import time
import csv
import threading
from datetime import datetime
import numpy as np
from PIL import Image
import cv2

# Импорт из guide_sdk (должен находиться в той же папке)
from guide_sdk import lib, FrameData, DebugParam, DeviceInfo
from guide_sdk import FRAME_CB, CONNECT_CB, WIDTH, HEIGHT

# ----------------------------------------------------------------------
# Параметры измерения (настройте под свою сцену)
# ----------------------------------------------------------------------
params = DebugParam()
params.exkf = 100                # коэффициент усиления
params.exb = 0                   # смещение
params.emiss = 98.0              # излучательная способность (кожа)
params.transs = 0.0
params.reflectTemp = 230.0       # отражённая темп. x10 => 23.0°C
params.distance = 30.0           # расстояние до объекта, см
params.fEnvironmentIncrement = 2500.0  # температура среды x100 => 25°C

# ----------------------------------------------------------------------
# Буфер кадров (потокобезопасный)
# ----------------------------------------------------------------------
frame_lock = threading.Lock()
frame_buffer = []                # список (timestamp, матрица температур)
MAX_BUFFER = 30

def on_frame(pData):
    """Колбэк, вызываемый SDK на каждый новый тепловой кадр."""
    data = pData.contents
    if not data.paramLine or not data.frame_src_data:
        return 0
    if data.paramLine[28] != 0:          # камера не готова (NUC)
        return 0
    # Выделяем временный массив для температур
    temp_flat = np.zeros(WIDTH * HEIGHT, dtype=np.float32)
    lib.guide_measure_convertgray2temper(
        WIDTH, HEIGHT,
        temp_flat.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        data.frame_src_data,
        data.paramLine,
        ctypes.byref(params),
        0                                # isManual=0 (автоматическая калибровка)
    )
    matrix = temp_flat.reshape((HEIGHT, WIDTH))
    with frame_lock:
        if len(frame_buffer) < MAX_BUFFER:
            frame_buffer.append((time.time(), matrix.copy()))
    return 0

frame_callback = FRAME_CB(on_frame)

def on_connect(status):
    msg = "Камера подключена" if status == 1 else "Камера отключена"
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")
    return 0

connect_callback = CONNECT_CB(on_connect)

# ----------------------------------------------------------------------
# Инициализация SDK и запуск потока
# ----------------------------------------------------------------------
lib.guide_usb_setloglevel(15)          # LOG_INFO
ret = lib.guide_usb_initial()
if ret < 0:
    raise RuntimeError(f"guide_usb_initial() вернул {ret}. Проверьте USB и права доступа.")
lib.guide_measure_loadcurve()          # загрузка калибровочных кривых

device_info = DeviceInfo(width=WIDTH, height=HEIGHT, video_mode=7)   # 7 = Y16_YUV_PARAM
ret = lib.guide_usb_openstream(
    ctypes.byref(device_info),
    frame_callback,
    connect_callback
)
if ret < 0:
    lib.guide_usb_exit()
    raise RuntimeError(f"guide_usb_openstream() вернул {ret}.")

print("Поток открыт. Ожидаем прогрева камеры (30 сек)...")
time.sleep(30)                         # время на NUC-калибровку

# ----------------------------------------------------------------------
# Подготовка к записи
# ----------------------------------------------------------------------
OUTPUT_DIR = f"capture_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
os.makedirs(OUTPUT_DIR, exist_ok=True)
csv_path = os.path.join(OUTPUT_DIR, "temperatures.csv")
frame_idx = 0
start_time = time.time()
DURATION = 0                           # 0 = бесконечно

with open(csv_path, "w", newline="") as csvfile:
    writer = csv.writer(csvfile)
    writer.writerow(["timestamp", "frame", "min_temp", "max_temp", "mean_temp", "center_temp"])
    print(f"Запись в {OUTPUT_DIR}/ (S - сохранить радиометрический кадр, Q - выход)")

    try:
        while DURATION == 0 or (time.time() - start_time) < DURATION:
            # Получить кадр из буфера
            with frame_lock:
                if not frame_buffer:
                    time.sleep(0.005)
                    continue
                ts, matrix = frame_buffer.pop(0)

            # ---------- Отображение через OpenCV ----------
            min_temp = matrix.min()
            max_temp = matrix.max()
            if max_temp - min_temp > 1e-6:
                norm = (matrix - min_temp) / (max_temp - min_temp) * 255
            else:
                norm = np.zeros_like(matrix)
            img = norm.astype(np.uint8)
            img_color = cv2.applyColorMap(img, cv2.COLORMAP_JET)
            cv2.imshow("Thermal Camera", img_color)

            # ---------- Обработка клавиш ----------
            key = cv2.waitKey(1) & 0xFF
            if key == ord('s'):
                rad_filename = os.path.join(OUTPUT_DIR, f"rad_{frame_idx:06d}.npy")
                np.save(rad_filename, matrix)
                print(f"Сохранён радиометрический кадр {frame_idx} -> {rad_filename}")
            elif key == ord('q'):
                print("Завершение по запросу пользователя")
                break

            # ---------- Запись статистики в CSV ----------
            cx, cy = WIDTH // 2, HEIGHT // 2
            center_temp = matrix[cy, cx]
            writer.writerow([
                datetime.fromtimestamp(ts).isoformat(),
                frame_idx,
                f"{matrix.min():.2f}",
                f"{matrix.max():.2f}",
                f"{matrix.mean():.2f}",
                f"{center_temp:.2f}"
            ])

            # ---------- Сохранение PNG каждые 25 кадров ----------
            if frame_idx % 25 == 0:
                mn, mx = matrix.min(), matrix.max()
                norm_png = ((matrix - mn) / (mx - mn + 1e-6) * 255).astype(np.uint8)
                png_path = os.path.join(OUTPUT_DIR, f"frame_{frame_idx:06d}.png")
                Image.fromarray(norm_png).save(png_path)
                print(f" кадр {frame_idx:6d} | центр={center_temp:.1f}°C мин={matrix.min():.1f} макс={matrix.max():.1f}")

            frame_idx += 1

    except KeyboardInterrupt:
        print("\nОстановлено пользователем")
    finally:
        cv2.destroyAllWindows()
        lib.guide_usb_closestream()
        lib.guide_usb_exit()
        print(f"Записано {frame_idx} кадров → {OUTPUT_DIR}/")

