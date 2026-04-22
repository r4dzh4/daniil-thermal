#!/usr/bin/env python3
"""
capture_pipeline.py — headless pipeline для ДанИИл тепловизора
Guide iLC212R (ctypes/libguideusb2livestream.so) + TOFSense UART + BME280 mock
Флаг --mock для тестирования без железа.
"""

import argparse
import ctypes
import json
import math
import os
import sys
import threading
import time
from datetime import datetime
from typing import Optional

import numpy as np

# UTF-8 stdout для совместимости с Windows-консолью (cp1251/866).
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# --- Константы ---
WIDTH, HEIGHT = 256, 192
SDK_LIB_PATH  = "/usr/local/lib/libguideusb2livestream.so"
TOF_UART_PATH = "/dev/ttyUSB0"
TOF_BAUD      = 921600

# FOV камеры Guide iLC212R (градусы)
HFOV_DEG = 25.0
VFOV_DEG = 19.0


def compute_dist_matrix(center_dist_mm: float,
                        hfov_deg: float = HFOV_DEG,
                        vfov_deg: float = VFOV_DEG) -> np.ndarray:
    """
    Расстояние до каждого пикселя (мм), предполагая плоскую стену,
    перпендикулярную оси камеры.

    dist[y, x] = center_dist / (cos(θx) * cos(θy))

    Геометрический смысл: TOFSense измеряет расстояние до центральной
    точки. Угловые пиксели дальше — их путь длиннее из-за проекции.
    """
    if center_dist_mm <= 0:
        center_dist_mm = 1000.0
    hfov = math.radians(hfov_deg)
    vfov = math.radians(vfov_deg)
    x_ang = np.linspace(-hfov / 2, hfov / 2, WIDTH,  dtype=np.float32)
    y_ang = np.linspace(-vfov / 2, vfov / 2, HEIGHT, dtype=np.float32)
    xx, yy = np.meshgrid(x_ang, y_ang)
    dist = center_dist_mm / (np.cos(xx) * np.cos(yy))
    return dist.astype(np.float32)

# --- ctypes структуры SDK ---
class FrameData(ctypes.Structure):
    _fields_ = [
        ("frame_width",           ctypes.c_int),
        ("frame_height",          ctypes.c_int),
        ("frame_rgb_data",        ctypes.POINTER(ctypes.c_ubyte)),
        ("frame_rgb_data_length", ctypes.c_int),
        ("frame_src_data",        ctypes.POINTER(ctypes.c_short)),
        ("frame_src_data_length", ctypes.c_int),
        ("frame_yuv_data",        ctypes.POINTER(ctypes.c_short)),
        ("frame_yuv_data_length", ctypes.c_int),
        ("paramLine",             ctypes.POINTER(ctypes.c_short)),
        ("paramLine_length",      ctypes.c_int),
    ]

class DebugParam(ctypes.Structure):
    # MUST match guide_measure_debugparam_t from SDK header exactly (24 bytes, 6 fields).
    # The old 9-field struct was wrong — extra exb/distance/transs fields shifted emiss to
    # wrong offset, causing SDK to read emiss=0 which produced nonsensical temperatures.
    _fields_ = [
        ("fEnvironmentIncrement",      ctypes.c_float),
        ("fBackNearLensIncrement",     ctypes.c_float),
        ("fBackNearShutterIncrement",  ctypes.c_float),
        ("exkf",                       ctypes.c_uint),
        ("emiss",                      ctypes.c_float),
        ("reflectTemp",                ctypes.c_float),
    ]

class DeviceInfo(ctypes.Structure):
    _fields_ = [
        ("width",      ctypes.c_int),
        ("height",     ctypes.c_int),
        ("video_mode", ctypes.c_int),  # 7 = Y16_PARAM_YUV
    ]

FRAME_CB   = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(FrameData))
CONNECT_CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int)


# --- Общее состояние пайплайна ---
class PipelineState:
    """Thread-safe shared state."""

    def __init__(self):
        self._lock         = threading.Lock()
        self.thermal_matrix: Optional[np.ndarray] = None
        self.yuv_y: Optional[np.ndarray] = None   # Y-channel from YUV422 (uint8, camera-processed)
        self.distance_mm   = -1
        self.air_temp_c    = float("nan")   # BME280
        self.humidity_pct: Optional[float] = None
        self.pressure_hpa: Optional[float] = None
        self.timestamp     = 0.0
        self.frame_count   = 0
        self.camera_ready  = False
        self.history       = []
        self.MAX_HISTORY   = 500

    def update_frame(self, matrix: np.ndarray, ts: float, yuv_y: Optional[np.ndarray] = None):
        with self._lock:
            self.thermal_matrix = matrix.copy()
            if yuv_y is not None:
                self.yuv_y = yuv_y.copy()
            self.timestamp      = ts
            self.frame_count   += 1
            self.camera_ready   = True

    def update_sensors(self, dist_mm: int, air_temp: float,
                       humidity_pct: Optional[float] = None,
                       pressure_hpa: Optional[float] = None):
        with self._lock:
            self.distance_mm  = dist_mm
            self.air_temp_c   = air_temp
            self.humidity_pct = humidity_pct
            self.pressure_hpa = pressure_hpa

    def snapshot(self) -> dict:
        """JSON-serializable snapshot including flat frame for heatmap."""
        with self._lock:
            m = self.thermal_matrix
            if m is None:
                return {}
            cy, cx = HEIGHT // 2, WIDTH // 2
            snap = {
                "timestamp":    datetime.fromtimestamp(self.timestamp).isoformat(),
                "frame":        self.frame_count,
                "min_temp":     float(m.min()),
                "max_temp":     float(m.max()),
                "mean_temp":    float(m.mean()),
                "center_temp":  float(m[cy, cx]),
                "distance_mm":  int(self.distance_mm),
                "air_temp_c":   round(float(self.air_temp_c), 2),
                "humidity_pct": self.humidity_pct,
                "pressure_hpa": self.pressure_hpa,
                "frame_flat":   m.flatten().tolist(),
            }
            # YUV Y-channel: camera-processed thermal image (uint8, 0=cold, 255=hot)
            # Far better visual quality than temperature conversion for display purposes
            if self.yuv_y is not None:
                snap["yuv_flat"] = self.yuv_y.flatten().tolist()
            return snap

    def save_snapshot(self) -> dict:
        snap = self.snapshot()
        if not snap:
            return snap
        entry = {k: v for k, v in snap.items() if k != "frame_flat"}
        with self._lock:
            self.history.append(entry)
            if len(self.history) > self.MAX_HISTORY:
                self.history.pop(0)
        return snap

    def get_history(self) -> list:
        with self._lock:
            return list(self.history)


# --- BME280 ---
class BME280Mock:
    """Realistic slowly-drifting fake sensor values."""

    def read(self) -> float:
        """Returns air_temp_c (mock drift ±1.5°C around 22°C)."""
        t = time.time()
        return round(22.0 + 1.5 * math.sin(t / 300.0), 2)


class BME280Real:
    """
    Реальный датчик BME280 по I2C (адрес 0x76 или 0x77).
    Требует: pip install smbus2 bme280
    Подключение: SDA→GPIO2, SCL→GPIO3, VCC→3.3V, GND→GND
    """

    def __init__(self, i2c_address: int = 0x76, i2c_bus: int = 1):
        self._addr    = i2c_address
        self._bus_num = i2c_bus
        self._bme     = None
        self._params  = None
        self._lock    = threading.Lock()
        self._last    = 22.0
        self._ready   = False
        self._init()

    def _init(self):
        try:
            import smbus2
            import bme280 as _bme280
            bus = smbus2.SMBus(self._bus_num)
            self._params = _bme280.load_calibration_params(bus, self._addr)
            self._bme    = (_bme280, bus)
            self._ready  = True
            print(f"[BME280] Инициализирован на I2C {self._bus_num}:0x{self._addr:02x}")
        except Exception as e:
            print(f"[BME280] Недоступен ({e}), используем mock")
            self._ready = False

    def read(self) -> float:
        """Returns air_temp_c. Falls back to last value on error."""
        if not self._ready:
            return self._last
        try:
            _bme280, bus = self._bme
            data = _bme280.sample(bus, self._addr, self._params)
            with self._lock:
                self._last = round(data.temperature, 2)
            return self._last
        except Exception:
            return self._last

    def read_full(self) -> dict:
        """Returns dict with temperature, humidity, pressure."""
        if not self._ready:
            return {"air_temp_c": self._last, "humidity_pct": None, "pressure_hpa": None}
        try:
            _bme280, bus = self._bme
            data = _bme280.sample(bus, self._addr, self._params)
            return {
                "air_temp_c":   round(data.temperature, 2),
                "humidity_pct": round(data.humidity, 1),
                "pressure_hpa": round(data.pressure, 1),
            }
        except Exception:
            return {"air_temp_c": self._last, "humidity_pct": None, "pressure_hpa": None}


# --- TOFSense UART reader ---
class TOFSenseReader:
    """
    NOOPLOOP TOFSense-F UART distance reader.
    Frame format (16 bytes):
      [0]=0x57 [1]=0x00 [2]=0xFF [3]=0x00
      [4..7] = system time ms (uint32 LE)
      [8..9] = distance mm (uint16 LE)
      [10..15] = signal strength, confidence, checksum
    """
    HEADER     = (0x57, 0x00)
    HEADER3    = 0xFF   # byte[2] for extra validation
    PACKET_LEN = 16

    def __init__(self, path: str = TOF_UART_PATH, baud: int = TOF_BAUD):
        self.path       = path
        self.baud       = baud
        self._fd        = None
        self._buf       = bytearray()
        self._lock      = threading.Lock()
        self._last_dist = -1
        self._dist_buf  = []   # rolling buffer for median filtering
        self._thread: Optional[threading.Thread] = None
        self._running   = False

    def start(self) -> bool:
        try:
            import termios
            self._fd = os.open(self.path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            attrs = termios.tcgetattr(self._fd)
            baud_const = getattr(termios, f"B{self.baud}", None)
            if baud_const is None:
                os.close(self._fd)
                return False
            attrs[4] = baud_const  # ispeed (termios.cfsetispeed removed in Python 3.13)
            attrs[5] = baud_const  # ospeed
            attrs[2] = (attrs[2] & ~termios.CSIZE) | termios.CS8
            attrs[2] |= (termios.CREAD | termios.CLOCAL)
            attrs[2] &= ~(termios.PARENB | termios.CSTOPB | termios.CRTSCTS)
            attrs[0] &= ~(termios.IXON | termios.IXOFF | termios.IXANY | termios.IGNBRK)
            attrs[3] = 0
            attrs[1] = 0
            attrs[6][termios.VMIN]  = 0
            attrs[6][termios.VTIME] = 1
            termios.tcsetattr(self._fd, termios.TCSANOW, attrs)
            self._running = True
            self._thread = threading.Thread(
                target=self._loop, daemon=True, name="tof-reader"
            )
            self._thread.start()
            return True
        except Exception as e:
            print(f"[TOF] UART open failed ({self.path}): {e}")
            if self._fd is not None:
                try:
                    os.close(self._fd)
                except Exception:
                    pass
            return False

    def _loop(self):
        import select
        while self._running:
            try:
                r, _, _ = select.select([self._fd], [], [], 0.1)
                if r:
                    chunk = os.read(self._fd, 64)
                    if chunk:
                        self._buf.extend(chunk)
                        self._parse()
            except Exception:
                break

    def _parse(self):
        buf = self._buf
        while len(buf) >= self.PACKET_LEN:
            idx = -1
            for i in range(len(buf) - 2):
                if buf[i] == 0x57 and buf[i + 1] == 0x00 and buf[i + 2] == 0xFF:
                    idx = i
                    break
            if idx == -1:
                self._buf = bytearray(buf[-2:])
                return
            if idx > 0:
                buf = buf[idx:]
            if len(buf) < self.PACKET_LEN:
                self._buf = buf
                return
            # Distance at bytes [8..9] (uint16 LE)
            dist = buf[8] | (buf[9] << 8)
            if 50 <= dist <= 8000:
                with self._lock:
                    self._dist_buf.append(dist)
                    if len(self._dist_buf) > 7:
                        self._dist_buf.pop(0)
                    buf5 = sorted(self._dist_buf)
                    self._last_dist = buf5[len(buf5) // 2]  # median
            buf = buf[self.PACKET_LEN:]
        self._buf = buf

    def read_distance(self) -> int:
        with self._lock:
            return self._last_dist

    def stop(self):
        self._running = False
        if self._fd is not None:
            try:
                os.close(self._fd)
            except Exception:
                pass


# --- Mock camera ---
class MockCamera:
    """Synthetic building thermal scene for --mock testing."""

    def __init__(self):
        self._running  = False
        self._thread: Optional[threading.Thread] = None
        self._callback = None

    def set_callback(self, cb):
        self._callback = cb

    def start(self):
        self._running = True
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="mock-cam"
        )
        self._thread.start()

    def _loop(self):
        x  = np.linspace(0, 1, WIDTH,  dtype=np.float32)
        y  = np.linspace(0, 1, HEIGHT, dtype=np.float32)
        xx, yy = np.meshgrid(x, y)

        while self._running:
            t = time.time()

            m = np.full((HEIGHT, WIDTH), 15.0, dtype=np.float32)

            # Cold thermal bridges at corners
            for cx_, cy_ in [(0.05, 0.05), (0.95, 0.05), (0.05, 0.95), (0.95, 0.95)]:
                m -= 3.5 * np.exp(-((xx - cx_)**2 + (yy - cy_)**2) / 0.015)

            # Cold window — oscillates ±4°C with 8-second period (very visible)
            win = (xx > 0.25) & (xx < 0.55) & (yy > 0.15) & (yy < 0.70)
            m[win] -= 4.0 + 4.0 * math.sin(t / 8.0)

            # Warm heating pipe at bottom — pulses
            pipe = (yy > 0.87) & (yy < 0.95)
            m[pipe] += (10.0 + 5.0 * math.sin(t / 5.0)) * np.exp(-((xx[pipe] - 0.5)**2) / 0.08)

            # Moving hot spot (simulates scanning or person walking)
            spot_x = 0.5 + 0.4 * math.sin(t / 6.0)
            spot_y = 0.5 + 0.3 * math.cos(t / 4.0)
            m += 6.0 * np.exp(-((xx - spot_x)**2 + (yy - spot_y)**2) / 0.01)

            # Global drift ±2°C (slow breath of the wall)
            m += 2.0 * math.sin(t / 7.0)
            m += np.random.normal(0, 0.3, (HEIGHT, WIDTH)).astype(np.float32)

            if self._callback:
                # Synthetic YUV Y-channel: normalize temperature to 0-255 for mock display
                mn, mx = m.min(), m.max()
                yuv_y = ((m - mn) / max(mx - mn, 0.01) * 255).astype(np.uint8)
                self._callback(m, time.time(), yuv_y)
            time.sleep(1.0 / 25.0)

    def stop(self):
        self._running = False


# --- Real camera (Guide iLC212R) ---
class RealCamera:
    """ctypes bridge to libguideusb2livestream.so (headless)."""

    def __init__(self):
        self._lib            = None
        self._params         = None
        self._frame_cb_ref   = None
        self._connect_cb_ref = None
        self._running        = False
        self._callback       = None
        self._temp_buf       = (ctypes.c_float * (WIDTH * HEIGHT))()

    def set_callback(self, cb):
        self._callback = cb

    def start(self) -> bool:
        try:
            lib = ctypes.CDLL(SDK_LIB_PATH)
        except OSError as e:
            print(f"[SDK] Cannot load {SDK_LIB_PATH}: {e}")
            return False

        lib.guide_measure_convertgray2temper.restype  = ctypes.c_int
        lib.guide_measure_convertgray2temper.argtypes = [
            ctypes.c_int, ctypes.c_int,
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_short),
            ctypes.POINTER(ctypes.c_short),
            ctypes.POINTER(DebugParam),
            ctypes.c_int,
        ]
        lib.guide_usb_setloglevel.restype         = ctypes.c_int
        lib.guide_usb_initial.restype             = ctypes.c_int
        lib.guide_usb_opencommandcontrol.restype  = ctypes.c_int
        lib.guide_usb_openstream.restype          = ctypes.c_int
        lib.guide_usb_closestream.restype         = ctypes.c_int
        lib.guide_usb_exit.restype                = ctypes.c_int
        lib.guide_measure_loadcurve.restype       = ctypes.c_int

        lib.guide_usb_setloglevel(3)  # ERROR only — не заспамить лог
        ret = lib.guide_usb_initial()
        if ret < 0:
            print(f"[SDK] guide_usb_initial() = {ret}. Проверьте USB и права /dev/bus/usb")
            return False

        # ВАЖНО: opencommandcontrol нужен ДО loadcurve —
        # он открывает канал команд, по которому loadcurve получает
        # калибровочные данные с самой камеры.
        SERIAL_CB_T = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p)
        @SERIAL_CB_T
        def _noop_serial(_): return 0
        lib.guide_usb_opencommandcontrol.argtypes = [SERIAL_CB_T]
        lib.guide_usb_opencommandcontrol(_noop_serial)
        time.sleep(2.0)  # дать время установить канал

        lib.guide_measure_loadcurve()
        # Сохраняем ссылку на callback чтобы GC не убил
        self._serial_cb_ref = _noop_serial

        params = DebugParam()
        params.exkf                      = 100
        params.emiss                     = 0.98   # emissivity (0-1), typical wall ~0.95
        params.reflectTemp               = 23.0   # reflected temp in °C (indoor ambient)
        params.fEnvironmentIncrement     = 0.0
        params.fBackNearLensIncrement    = 0.0
        params.fBackNearShutterIncrement = 0.0

        temp_buf = self._temp_buf
        callback = self._callback

        @FRAME_CB
        def on_frame(pData):
            data = pData.contents
            if not data.paramLine or not data.frame_src_data:
                return 0
            if data.paramLine[28] != 0:
                return 0
            rc = lib.guide_measure_convertgray2temper(
                WIDTH, HEIGHT,
                temp_buf,
                data.frame_src_data,
                data.paramLine,
                ctypes.byref(params),
                0,  # isManual=0 — use loaded calibration curves (same as official Demo.c)
            )
            if rc == 0 and callback:
                matrix = np.frombuffer(temp_buf, dtype=np.float32).reshape(
                    (HEIGHT, WIDTH)
                ).copy()
                # Extract YUV Y-channel for high-quality visual display.
                # UYVY422: 2 bytes per pixel, Y at odd byte positions (1,3,5,...).
                # The camera's built-in DSP produces full-contrast thermal video here.
                yuv_y = None
                yuv_ptr = data.frame_yuv_data
                yuv_len = data.frame_yuv_data_length
                if yuv_ptr and yuv_len == WIDTH * HEIGHT:
                    raw = ctypes.cast(
                        yuv_ptr,
                        ctypes.POINTER(ctypes.c_uint8 * (yuv_len * 2))
                    ).contents
                    yuv_y = np.array(raw, dtype=np.uint8)[1::2].reshape((HEIGHT, WIDTH))
                callback(matrix, time.time(), yuv_y)
            return 0

        @CONNECT_CB
        def on_connect(status):
            msg = "подключена" if status == 1 else "отключена"
            print(f"[SDK] Камера {msg}")
            return 0

        device_info = DeviceInfo(width=WIDTH, height=HEIGHT, video_mode=7)
        ret = lib.guide_usb_openstream(ctypes.byref(device_info), on_frame, on_connect)
        if ret < 0:
            lib.guide_usb_exit()
            print(f"[SDK] guide_usb_openstream() = {ret}")
            return False

        self._lib            = lib
        self._params         = params
        self._frame_cb_ref   = on_frame
        self._connect_cb_ref = on_connect
        self._running        = True
        print("[SDK] Поток открыт. Ожидаем NUC-калибровки (~30 с)...")
        return True

    def stop(self):
        if self._lib and self._running:
            self._running = False
            try:
                self._lib.guide_usb_closestream()
            except Exception:
                pass
            # guide_usb_exit() может вызвать SIGSEGV в некоторых версиях SDK —
            # игнорируем, OS сама освободит USB при завершении процесса.
            import signal as _sig
            old = _sig.signal(_sig.SIGSEGV, _sig.SIG_IGN)
            try:
                self._lib.guide_usb_exit()
            except Exception:
                pass
            finally:
                try:
                    _sig.signal(_sig.SIGSEGV, old)
                except Exception:
                    pass


# --- Главный пайплайн ---
class CapturePipeline:

    def __init__(self, mock: bool = False):
        self.mock           = mock
        self.state          = PipelineState()
        # Пробуем реальный BME280, при отсутствии — mock
        self._bme           = BME280Real() if not mock else BME280Mock()
        if not mock and not self._bme._ready:
            self._bme = BME280Mock()
        self._camera        = None
        self._tof: Optional[TOFSenseReader] = None
        self._sensor_thread: Optional[threading.Thread] = None
        self._running       = False

    def _on_frame(self, matrix: np.ndarray, ts: float, yuv_y=None):
        self.state.update_frame(matrix, ts, yuv_y)

    def start(self):
        self._running = True

        if self.mock:
            print("[Pipeline] MOCK-режим — реальное железо не используется")
            self._camera = MockCamera()
        else:
            self._camera = RealCamera()
            self._tof    = TOFSenseReader()
            if not self._tof.start():
                print("[Pipeline] TOFSense недоступен, дистанция = -1")
                self._tof = None

        self._camera.set_callback(self._on_frame)

        if self.mock:
            self._camera.start()
        else:
            if not self._camera.start():
                raise RuntimeError(
                    "Не удалось запустить камеру. "
                    "Используйте --mock для тестирования без железа."
                )

        self._sensor_thread = threading.Thread(
            target=self._sensor_loop, daemon=True, name="sensor-loop"
        )
        self._sensor_thread.start()
        print("[Pipeline] Запущен")

    def _sensor_loop(self):
        while self._running:
            if hasattr(self._bme, 'read_full'):
                bme_data = self._bme.read_full()
            else:
                bme_data = {"air_temp_c": self._bme.read(), "humidity_pct": None, "pressure_hpa": None}
            if self._tof:
                dist = self._tof.read_distance()
            elif self.mock:
                dist = int(800 + 200 * math.sin(time.time() / 5.0))
            else:
                dist = -1
            self.state.update_sensors(dist, bme_data["air_temp_c"],
                                      bme_data.get("humidity_pct"),
                                      bme_data.get("pressure_hpa"))
            time.sleep(1.0)

    def stop(self):
        self._running = False
        if self._camera:
            self._camera.stop()
        if self._tof:
            self._tof.stop()

    def wait_ready(self, timeout: float = 10.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.state.thermal_matrix is not None:
                return True
            time.sleep(0.1)
        return False


# --- CLI ---
def main() -> int:
    parser = argparse.ArgumentParser(description="ДанИИл capture pipeline")
    parser.add_argument("--mock",   action="store_true", help="Тест без реального железа")
    parser.add_argument("--frames", type=int, default=5, help="Количество тестовых снапшотов")
    parser.add_argument("--output", type=str, default=None, help="Путь для JSON-снапшота")
    args = parser.parse_args()

    pipeline = CapturePipeline(mock=args.mock)
    pipeline.start()

    timeout = 5.0 if args.mock else 35.0
    print(f"[Pipeline] Ожидаем первый кадр (до {timeout:.0f} с)...")
    if not pipeline.wait_ready(timeout=timeout):
        print("[Pipeline] Таймаут ожидания кадра!")
        pipeline.stop()
        return 1

    print(f"[Pipeline] Первый кадр получен. Снапшоты: {args.frames}")
    for i in range(args.frames):
        snap = pipeline.state.save_snapshot()
        print(
            f"  [{i+1}/{args.frames}] "
            f"кадр={snap['frame']:5d}  "
            f"центр={snap['center_temp']:5.1f}C  "
            f"мин={snap['min_temp']:5.1f}  макс={snap['max_temp']:5.1f}  "
            f"dist={snap['distance_mm']:4d}mm  "
            f"T={snap['air_temp_c']}C"
        )
        time.sleep(0.5)

    if args.output:
        snap = pipeline.state.snapshot()
        flat = snap.pop("frame_flat", [])
        snap["frame_matrix"] = [flat[i * WIDTH:(i + 1) * WIDTH] for i in range(HEIGHT)]
        with open(args.output, "w") as f:
            json.dump(snap, f, indent=2)
        print(f"[Pipeline] Снапшот -> {args.output}")

    pipeline.stop()
    print("[Pipeline] Завершено OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
