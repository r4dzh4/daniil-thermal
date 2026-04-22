"""
Тесты методики расчёта теплопотерь (calc_losses, calc_r_measured).

После разбора CTO упростили до одной формулы:
    Q = n · (T_in - T_out) · F / R₀
Тесты проверяют её в предельных случаях.
"""

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import report_generator as rg


class TestConstructionTypes(unittest.TestCase):
    def test_all_types_have_required_keys(self):
        for key, ct in rg.CONSTRUCTION_TYPES.items():
            for required in ("label", "R0_ref", "R_req", "n"):
                self.assertIn(required, ct, f"{key} missing {required}")
            self.assertGreater(ct["R0_ref"], 0, key)
            self.assertGreater(ct["R_req"], 0, key)

    def test_wall_defaults_match_cto_spec(self):
        wall = rg.get_type("wall")
        self.assertAlmostEqual(wall["R0_ref"], 3.28, places=2)
        self.assertAlmostEqual(wall["n"], 1.0, places=2)

    def test_unknown_type_falls_back_to_default(self):
        got = rg.get_type("nonexistent_type_123")
        self.assertEqual(got, rg.get_type(rg.DEFAULT_TYPE))


class TestRMeasured(unittest.TestCase):
    def test_ideal_wall_gives_positive_r(self):
        # T_внутр.пов = 18, T_внутр.возд = 20, T_нар = -10 → R ≈ 1.95
        r = rg.calc_r_measured(t_surface_in=18.0, t_outdoor=-10.0, t_air_in=20.0)
        self.assertIsNotNone(r)
        self.assertGreater(r, 1.5)

    def test_no_delta_returns_none(self):
        r = rg.calc_r_measured(t_surface_in=20.0, t_outdoor=20.0, t_air_in=20.0)
        # дельта =0, формула невалидна
        self.assertIsNone(r)

    def test_cold_wall_low_r(self):
        # Очень холодная внутр. поверхность = проблемная стена, низкое R
        r_cold = rg.calc_r_measured(t_surface_in=10.0, t_outdoor=-10.0, t_air_in=20.0)
        r_norm = rg.calc_r_measured(t_surface_in=18.0, t_outdoor=-10.0, t_air_in=20.0)
        self.assertLess(r_cold, r_norm)


class TestCalcLosses(unittest.TestCase):
    def test_basic_wall_moscow(self):
        # 15 м² стены, T_in=20, T_out=-10, R₀=3.28 (норма Москва)
        losses = rg.calc_losses(
            t_in=20.0, t_out=-10.0, area_m2=15.0,
            r0=3.28, r_req=3.13, n=1.0, verbose=False,
        )
        # Q = 1 · 30 · 15 / 3.28 = 137 Вт
        self.assertAlmostEqual(losses["q_meas_w"], 137.2, places=0)
        # Q_req = 1 · 30 · 15 / 3.13 = 143.8 Вт
        self.assertAlmostEqual(losses["q_req_w"], 143.8, places=0)
        # R0 лучше нормы → ΔQ = 0
        self.assertEqual(losses["delta_q_w"], 0.0)

    def test_bad_wall_produces_overshoot(self):
        # R₀ = 1.5 (плохая стена), норма 3.13
        losses = rg.calc_losses(
            t_in=20.0, t_out=-10.0, area_m2=10.0,
            r0=1.5, r_req=3.13, n=1.0, verbose=False,
        )
        self.assertGreater(losses["delta_q_w"], 0)
        self.assertGreater(losses["overshoot_pct"], 50)
        self.assertGreater(losses["rub_loss_year"], 0)

    def test_area_scales_linearly(self):
        common = dict(t_in=20.0, t_out=-10.0, r0=3.0, r_req=3.13, n=1.0, verbose=False)
        l1 = rg.calc_losses(area_m2=1.0, **common)
        l10 = rg.calc_losses(area_m2=10.0, **common)
        self.assertAlmostEqual(l10["q_meas_w"] / l1["q_meas_w"], 10.0, places=3)
        self.assertAlmostEqual(l10["rub_year"] / l1["rub_year"], 10.0, delta=1)

    def test_degrade_r0_doubles_losses(self):
        common = dict(t_in=20.0, t_out=-10.0, area_m2=10.0, r_req=3.13, n=1.0, verbose=False)
        good = rg.calc_losses(r0=3.0, **common)
        half = rg.calc_losses(r0=1.5, **common)
        self.assertAlmostEqual(half["q_meas_w"] / good["q_meas_w"], 2.0, places=3)

    def test_zero_delta_t_gives_zero_flux(self):
        losses = rg.calc_losses(
            t_in=20.0, t_out=20.0, area_m2=10.0,
            r0=3.28, r_req=3.13, n=1.0, verbose=False,
        )
        self.assertEqual(losses["q_meas_w"], 0.0)
        self.assertEqual(losses["delta_q_w"], 0.0)

    def test_r0_zero_fallback(self):
        # Защита от /0: если R0 невалиден, используется R_req
        losses = rg.calc_losses(
            t_in=20.0, t_out=-10.0, area_m2=10.0,
            r0=0.0, r_req=3.0, n=1.0, verbose=False,
        )
        # Не должно быть inf/NaN
        self.assertGreater(losses["q_meas_w"], 0)
        self.assertLess(losses["q_meas_w"], 1e6)


class TestEnergyClass(unittest.TestCase):
    def test_norm_gives_c(self):
        cls, _ = rg.energy_class(3.13, 3.13)
        self.assertEqual(cls, "C")

    def test_excellent_wall_gives_a_plus(self):
        cls, _ = rg.energy_class(7.0, 3.13)  # R₀ в 2+ раза выше нормы
        self.assertIn(cls, ("A", "A+", "A++"))

    def test_bad_wall_gives_low_class(self):
        cls, _ = rg.energy_class(1.0, 3.13)
        self.assertIn(cls, ("E", "F", "G"))


class TestGSOPConstants(unittest.TestCase):
    def test_gsop_moscow(self):
        # GSOP для Москвы ~ 4943 °С·сут
        self.assertAlmostEqual(rg.GSOP, 4943.4, delta=1.0)

    def test_gsop_hours(self):
        self.assertAlmostEqual(rg.GSOP_C_HOURS, 4943.4 * 24, places=0)


if __name__ == "__main__":
    unittest.main()
