"""
Тесты расчёта площади зоны теплопотерь (compute_zone_area).

Суть разбора CTO: площадь ДОЛЖНА считаться через FOV ТЕПЛОВИЗОРА,
а не через угол расхождения луча дальномера.  Тесты это проверяют.
"""

import math
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from report_generator import compute_zone_area


class TestFrameDimensions(unittest.TestCase):
    """Кадр в натуральных размерах должен соответствовать тригонометрии."""

    def test_frame_at_2m_fov_25_19(self):
        # D=2м, FOV=25°×19° (стандартный объектив Guide iLC212R):
        # real_w = 2·2·tan(12.5°) ≈ 0.886 м
        # real_h = 2·2·tan(9.5°)  ≈ 0.669 м
        D = 2.0
        expected_w = 2 * D * math.tan(math.radians(12.5))
        expected_h = 2 * D * math.tan(math.radians(9.5))
        area_full = compute_zone_area(
            D, pixel_count=256 * 192,
            hfov_deg=25.0, vfov_deg=19.0,
            img_w=256, img_h=192, verbose=False,
        )
        self.assertAlmostEqual(area_full, expected_w * expected_h, places=4)

    def test_frame_at_2m_fov_56_42(self):
        # D=2м, FOV=56°×42° (широкоугольный 2.3мм):
        # real_w ≈ 2.128 м,  real_h ≈ 1.535 м
        D = 2.0
        expected_w = 2 * D * math.tan(math.radians(28.0))
        expected_h = 2 * D * math.tan(math.radians(21.0))
        area_full = compute_zone_area(
            D, pixel_count=256 * 192,
            hfov_deg=56.0, vfov_deg=42.0,
            img_w=256, img_h=192, verbose=False,
        )
        self.assertAlmostEqual(area_full, expected_w * expected_h, places=4)


class TestA3PaperRulerTest(unittest.TestCase):
    """
    Эмуляция «теста с рулеткой» из разбора CTO §4.1:
    лист A3 (297×420 мм = 0.12474 м²) на расстоянии 2 м, FOV 25°×19°.
    """

    def test_a3_pixel_count_matches_physical_area(self):
        D         = 2.0
        A3_AREA   = 0.297 * 0.420  # 0.12474 м²

        # Сколько пикселей должен занимать A3 в кадре 256×192 при FOV 25°×19°?
        real_w = 2 * D * math.tan(math.radians(12.5))
        real_h = 2 * D * math.tan(math.radians(9.5))
        area_per_pixel = (real_w / 256) * (real_h / 192)
        expected_px = round(A3_AREA / area_per_pixel)

        # Обратный путь: зная N пикселей, получаем площадь
        reconstructed_area = compute_zone_area(
            D, pixel_count=expected_px,
            hfov_deg=25.0, vfov_deg=19.0,
            img_w=256, img_h=192, verbose=False,
        )
        # Погрешность квантования пикселей — меньше 0.2%
        self.assertAlmostEqual(reconstructed_area, A3_AREA, delta=0.0003)

    def test_area_scales_quadratically_with_distance(self):
        # При удвоении расстояния площадь должна вырасти в 4 раза
        N_PX = 5000
        area_at_1m = compute_zone_area(
            1.0, N_PX, hfov_deg=25, vfov_deg=19,
            img_w=256, img_h=192, verbose=False,
        )
        area_at_2m = compute_zone_area(
            2.0, N_PX, hfov_deg=25, vfov_deg=19,
            img_w=256, img_h=192, verbose=False,
        )
        self.assertAlmostEqual(area_at_2m / area_at_1m, 4.0, places=3)


class TestWrongRangefinderFovProducesTinyArea(unittest.TestCase):
    """
    Регрессия: если бы кто-то подставил FOV дальномера (1–2°), площадь
    вышла бы в ~600 раз меньше реальной.  Этот тест фиксирует масштаб
    исходной ошибки.
    """

    def test_rangefinder_fov_gives_tiny_area(self):
        D = 2.0
        N = 256 * 192
        # Правильный FOV тепловизора
        correct_area = compute_zone_area(
            D, N, hfov_deg=25, vfov_deg=19,
            img_w=256, img_h=192, verbose=False,
        )
        # Ошибочный FOV дальномера TOFSense (~1.5° полного угла)
        wrong_area = compute_zone_area(
            D, N, hfov_deg=1.5, vfov_deg=1.5,
            img_w=256, img_h=192, verbose=False,
        )
        ratio = correct_area / wrong_area
        self.assertGreater(ratio, 100, "ошибка FOV должна давать >100× недооценку")


class TestDegenerateInput(unittest.TestCase):
    def test_zero_distance_returns_zero(self):
        self.assertEqual(
            compute_zone_area(0.0, 1000, 25, 19, 256, 192, verbose=False),
            0.0,
        )

    def test_zero_pixels_returns_zero(self):
        self.assertEqual(
            compute_zone_area(2.0, 0, 25, 19, 256, 192, verbose=False),
            0.0,
        )


if __name__ == "__main__":
    unittest.main()
