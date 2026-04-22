"""
Тесты Flask-API: /settings, /measure, /snapshot, /report/... — через test-client.

Сервер поднимаем в --mock режиме (без реального железа).
"""

import json
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

# До импорта server.py выставим snapshots/ в temp dir тестов
TEST_SNAP_DIR = os.path.join(HERE, "_snap_tmp")
os.makedirs(TEST_SNAP_DIR, exist_ok=True)

import server
import report_generator as rg
from capture_pipeline import CapturePipeline

# Переопределяем путь для снимков (изоляция)
server.SNAPSHOTS_DIR = TEST_SNAP_DIR


class _ApiBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Очистим снимки прошлых прогонов
        for f in os.listdir(TEST_SNAP_DIR):
            os.remove(os.path.join(TEST_SNAP_DIR, f))
        server.pipeline = CapturePipeline(mock=True)
        server.pipeline.start()
        cls.wait_for_frame()
        cls.client = server.app.test_client()

    @classmethod
    def wait_for_frame(cls, timeout=8.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if server.pipeline.state.thermal_matrix is not None:
                return
            time.sleep(0.1)
        raise RuntimeError("Mock-камера не выдала кадр за отведённое время")

    @classmethod
    def tearDownClass(cls):
        server.pipeline.stop()
        # Сохраним снапшоты для инспекции на случай падения
        # (не удаляем, чтобы разработчик мог глянуть результат)


class TestSettings(_ApiBase):
    def test_settings_roundtrip(self):
        r = self.client.get("/settings").get_json()
        self.assertIn("construction_types", r)
        self.assertIn("wall", r["construction_types"])
        self.assertIn("hfov_deg", r)

    def test_set_outdoor(self):
        r = self.client.post("/settings", json={"t_outdoor_c": -20.0}).get_json()
        self.assertEqual(r["t_outdoor_c"], -20.0)

    def test_set_construction_type(self):
        for ct in ("wall", "window", "roof", "floor_cold"):
            r = self.client.post("/settings", json={"construction_type": ct}).get_json()
            self.assertEqual(r["construction_type"], ct)

    def test_reject_bad_construction_type(self):
        r = self.client.post("/settings", json={"construction_type": "bogus"})
        self.assertEqual(r.status_code, 400)

    def test_fov_validation(self):
        # отрицательный FOV отклоняется
        r = self.client.post("/settings", json={"hfov_deg": -1})
        self.assertEqual(r.status_code, 400)
        # 200° FOV отклоняется
        r = self.client.post("/settings", json={"vfov_deg": 200})
        self.assertEqual(r.status_code, 400)
        # валидный устанавливается
        r = self.client.post("/settings", json={"hfov_deg": 56, "vfov_deg": 42})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["hfov_deg"], 56.0)


class TestMeasure(_ApiBase):
    def test_measure_returns_frame(self):
        r = self.client.get("/measure").get_json()
        self.assertIn("frame_flat", r)
        self.assertEqual(len(r["frame_flat"]), 256 * 192)
        self.assertIn("mean_temp", r)
        self.assertIn("heat_flux_wm2", r)

    def test_status_has_sensors(self):
        r = self.client.get("/status").get_json()
        self.assertTrue(r["camera_ready"])
        self.assertIn("sensors", r)


class TestSnapshotAndReport(_ApiBase):
    def test_full_flow(self):
        # Настройка
        self.client.post("/settings", json={
            "t_outdoor_c": -10.0,
            "construction_type": "wall",
            "hfov_deg": 25.0,
            "vfov_deg": 19.0,
        })
        # Снимок
        snap = self.client.post("/snapshot").get_json()
        self.assertIn("name", snap)
        self.assertIn("meta", snap)
        m = snap["meta"]
        # Площадь посчитана через FOV тепловизора (не микро-угол дальномера!)
        self.assertGreater(m["wall_area_m2"], 0.01,
                           "площадь зоны должна быть > 0.01 м² "
                           "(если меньше — вернулся старый баг с FOV дальномера)")
        self.assertIn("rub_year", m)
        self.assertIn("construction_type", m)

        # Отчёт
        r = self.client.get(f"/report/{snap['name']}")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"class", r.data)  # HTML отрендерился

        # Данные пикселей снимка
        pix = self.client.get(f"/snapshot/{snap['name']}/data").get_json()
        self.assertEqual(len(pix["temp_flat"]), 256 * 192)
        self.assertEqual(len(pix["dist_flat"]), 256 * 192)

    def test_report_404_on_missing(self):
        r = self.client.get("/report/snapshot_19000101_000000")
        self.assertEqual(r.status_code, 404)


class TestArea(_ApiBase):
    """Проверка что /snapshot площадь согласуется с геометрией."""

    def test_area_reflects_fov_setting(self):
        # узкий FOV 25° vs широкий 56° — площадь должна различаться ~в 5.7 раз
        # при тех же пикселях (т.к. (tan28°/tan12.5°)² ≈ 5.7)
        # Сначала настроим расстояние — mock выдаёт ~800±200мм
        self.client.post("/settings", json={"hfov_deg": 25.0, "vfov_deg": 19.0})
        narrow = self.client.post("/snapshot").get_json()["meta"]["wall_area_m2"]

        self.client.post("/settings", json={"hfov_deg": 56.0, "vfov_deg": 42.0})
        time.sleep(1.1)  # ждём обновления дистанции (sensor_loop 1с)
        wide = self.client.post("/snapshot").get_json()["meta"]["wall_area_m2"]

        ratio = wide / narrow if narrow > 0 else 0
        self.assertGreater(ratio, 3.0,
                           f"смена FOV должна менять площадь значительно; "
                           f"narrow={narrow} wide={wide} ratio={ratio}")


if __name__ == "__main__":
    unittest.main()
