# guide_sdk.py
import ctypes
import numpy as np

lib = ctypes.CDLL("/usr/local/lib/libguideusb2livestream.so")

WIDTH, HEIGHT = 256, 192

# Структуры (должны точно совпадать с .h файлом)
class FrameData(ctypes.Structure):
    _fields_ = [
        ("frame_width", ctypes.c_int),
        ("frame_height", ctypes.c_int),
        ("frame_rgb_data", ctypes.POINTER(ctypes.c_ubyte)),
        ("frame_rgb_data_length", ctypes.c_int),
        ("frame_src_data", ctypes.POINTER(ctypes.c_short)),
        ("frame_src_data_length", ctypes.c_int),
        ("frame_yuv_data", ctypes.POINTER(ctypes.c_short)),
        ("frame_yuv_data_length", ctypes.c_int),
        ("paramLine", ctypes.POINTER(ctypes.c_short)),
        ("paramLine_length", ctypes.c_int),
    ]

class DebugParam(ctypes.Structure):
    _fields_ = [
        ("fEnvironmentIncrement", ctypes.c_float),
        ("fBackNearLensIncrement", ctypes.c_float),
        ("fBackNearShutterIncrement", ctypes.c_float),
        ("exkf", ctypes.c_uint),
        ("exb", ctypes.c_short),
        ("distance", ctypes.c_float),
        ("emiss", ctypes.c_float),
        ("transs", ctypes.c_float),
        ("reflectTemp", ctypes.c_float),
    ]

class DeviceInfo(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("video_mode", ctypes.c_int),
    ]

# Типы callback-функций
FRAME_CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(FrameData))
CONNECT_CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int)
SERIAL_CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p)

