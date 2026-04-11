"""
report_generator.py — генератор отчёта энергоаудита
Методика: СНиП 23-02-2003, СП 50.13330.2017, СНиП 23-01-99*, ISO 6946
"""

import base64
import math
from collections import deque
from datetime import datetime
from io import BytesIO

import numpy as np
from PIL import Image, ImageDraw, ImageFont

# ══════════════════════════════════════════════════════════════════════
#  НОРМАТИВНЫЕ КОНСТАНТЫ
# ══════════════════════════════════════════════════════════════════════

# ── Климатические параметры Москвы (СНиП 23-01-99*, Табл. 1) ─────────
T_INT_DESIGN = 20.0    # расчётная t° внутреннего воздуха, °C (ГОСТ 30494)
T_HT         = -3.1    # средняя t° отопительного периода (порог ≤8°C), °C
Z_HT         = 214     # продолжительность отопительного периода, сут
T_EXT_DESIGN = -26.0   # расчётная t° наружного воздуха (холодная пятидневка 0.92), °C

# ГСОП — градусо-сутки отопительного периода (формула 1 из методики)
GSOP = (T_INT_DESIGN - T_HT) * Z_HT   # = 4943.4 °С·сут

# ── Нормируемое R ограждающих конструкций (СНиП 23-02-2003, Табл. 4) ─
# Для стен жилых зданий: R_req = a × ГСОП + b
_A_WALL = 0.00035
_B_WALL = 1.4
R_REQ = _A_WALL * GSOP + _B_WALL      # ≈ 3.13 м²·К/Вт для Москвы

# ── Теплотехнические коэффициенты ─────────────────────────────────────
RSI     = 0.13    # сопротивление теплоотдаче внутр. поверхности (ISO 6946, горизонт. поток)
RSE     = 0.04    # сопротивление теплоотдаче нар. поверхности (ISO 6946)
ALPHA_I = 1/RSI   # ≈ 7.7 Вт/(м²·К) — коэф. теплоотдачи внутр. поверхности (Табл. 7 СНиП)
ALPHA_E = 23.0    # Вт/(м²·К) — коэф. теплоотдачи нар. поверхности при v=4 м/с (Табл. 6)
N_COEFF = 1.0     # коэф. n для наружных стен (Табл. 6 СНиП 23-02-2003)

# ── Лучистый теплообмен (Стефан-Больцман) ─────────────────────────────
SIGMA   = 5.67e-8  # постоянная Стефана-Больцмана, Вт/(м²·К⁴)
EPSILON = 0.9      # степень черноты: бетон/кирпич/штукатурка (ГОСТ 26602.5)

# ── Экономические параметры ───────────────────────────────────────────
PRICE_GCAL   = 2800.0   # руб/Гкал (тепловая энергия, Москва 2024)
_GCAL_PER_WH = 1.0 / 1_162_778   # 1 Гкал = 1 162 778 Вт·ч

# ── Шкала классов энергоэффективности (Приказ Минстроя №399/пр, 17.11.2017) ──
# Класс определяется по q_des/q_base = R_req/R₀ (отклонение от нормы).
# A++ ≤ -60%, A+ ≤ -50%, A ≤ -40%, B ≤ -30%, C ≤ 0% (норма),
# D ≤ +25%, E ≤ +50%, F ≤ +75%, G > +75%
ENERGY_CLASSES = [
    (2.50, "A++", "#00c853"),
    (2.00, "A+",  "#64dd17"),
    (1.67, "A",   "#aeea00"),
    (1.43, "B",   "#ffd600"),
    (1.00, "C",   "#ff9500"),
    (0.80, "D",   "#ff6d00"),
    (0.67, "E",   "#ef4444"),
    (0.57, "F",   "#dd2c00"),
    (0.00, "G",   "#b71c1c"),
]


# ══════════════════════════════════════════════════════════════════════
#  РАСЧЁТНЫЕ ФУНКЦИИ (строго по методике)
# ══════════════════════════════════════════════════════════════════════

def energy_class(r0: float):
    """Класс энергоэффективности по отношению R₀ / R_req."""
    ratio = r0 / R_REQ if r0 else 0
    for threshold, cls, color in ENERGY_CLASSES:
        if ratio >= threshold:
            return cls, color
    return "E", "#b71c1c"


def calc_r0(t_surface_in: float, t_outdoor: float, t_air_in: float) -> float:
    """
    Приведённое сопротивление теплопередаче R₀, м²·К/Вт.
    Формула 5 из методики: R₀ = n·(t_вн − t_нар)·F / Q,
    что при удельном расчёте (F=1 м²) равно:
        q = (t_air_in − t_surface_in) / R_si   — тепловой поток через внутр. поверхность
        R₀ = (t_surface_in − t_outdoor) / q
    """
    q = (t_air_in - t_surface_in) / RSI
    if abs(q) < 0.1:
        return None
    return max(0.0, (t_surface_in - t_outdoor) / q)


def calc_t_outer_surface(t_surface_in: float, t_air_in: float, t_outdoor: float) -> float:
    """
    Температура наружной поверхности ограждения, °C.
    T_нар_пов = T_нар + q · R_se, где q — тепловой поток.
    """
    q = (t_air_in - t_surface_in) / RSI
    return t_outdoor + q * RSE


def calc_q_conv(t_outer_surface: float, t_outdoor: float, area_m2: float = 1.0) -> float:
    """
    Конвективный тепловой поток с наружной поверхности, Вт.
    Q_к = α_ext · F · (T_ст_нар − T_нар)   (формула из методики)
    """
    return ALPHA_E * area_m2 * (t_outer_surface - t_outdoor)


def calc_q_rad(t_outer_surface: float, t_outdoor: float, area_m2: float = 1.0) -> float:
    """
    Лучистый тепловой поток с наружной поверхности, Вт.
    Q_л = σ · ε · F · (T_ст⁴ − T_нар⁴)   (формула из методики, Т в Кельвинах)
    """
    T_s = t_outer_surface + 273.15
    T_n = t_outdoor + 273.15
    return SIGMA * EPSILON * area_m2 * (T_s**4 - T_n**4)


def calc_q_total_surface(t_surface_in: float, t_air_in: float,
                          t_outdoor: float, area_m2: float = 1.0) -> dict:
    """
    Суммарный тепловой поток через конструкцию, Вт.
    Q_sum = Q_к + Q_л  (формула из методики)
    Возвращает словарь с компонентами.
    """
    t_os = calc_t_outer_surface(t_surface_in, t_air_in, t_outdoor)
    q_k  = calc_q_conv(t_os, t_outdoor, area_m2)
    q_l  = calc_q_rad(t_os, t_outdoor, area_m2)
    return {
        "q_conv_w":         round(q_k, 3),
        "q_rad_w":          round(q_l, 3),
        "q_total_w":        round(q_k + q_l, 3),
        "t_outer_surface":  round(t_os, 2),
        "rad_fraction_pct": round(q_l / (q_k + q_l) * 100, 1) if (q_k + q_l) != 0 else 0,
    }


def gsop_annual_gcal(r0: float, area_m2: float) -> float:
    """
    Годовые теплопотери через конструкцию (Гкал/год), метод ГСОП.
    Формула: Q = n · (F / R₀) · ГСОП · 24  [Вт·ч/год]
    ГСОП учитывает реальное распределение температур за сезон,
    без дополнительных поправочных коэффициентов.
    """
    if not r0 or r0 < 0.01:
        return 0.0
    wh = N_COEFF * (area_m2 / r0) * GSOP * 24
    return wh * _GCAL_PER_WH


def gsop_annual_rubles(r0: float, area_m2: float) -> float:
    return gsop_annual_gcal(r0, area_m2) * PRICE_GCAL


def calc_delta_q(r0: float, area_m2: float) -> dict:
    """
    Сравнение фактических потерь с нормативными (ΔQ = Q_изм − Q_расч).
    Формула 7 из методики.
    """
    q_actual   = gsop_annual_gcal(r0, area_m2)
    q_norm     = gsop_annual_gcal(R_REQ, area_m2)
    delta_gcal = max(0.0, q_actual - q_norm)
    return {
        "q_actual_gcal":  round(q_actual, 4),
        "q_norm_gcal":    round(q_norm, 4),
        "delta_gcal":     round(delta_gcal, 4),
        "delta_rubles":   round(delta_gcal * PRICE_GCAL),
        "overshoot_pct":  round((q_actual / q_norm - 1) * 100) if q_norm > 0 else 0,
    }


# ══════════════════════════════════════════════════════════════════════
#  ПОИСК СВЯЗНЫХ ЗОН (BFS) — оставлено для возможного будущего использования
# ══════════════════════════════════════════════════════════════════════

def _connected_components(mask: np.ndarray):
    labeled = np.zeros(mask.shape, dtype=np.int32)
    current = 0
    for i in range(mask.shape[0]):
        for j in range(mask.shape[1]):
            if mask[i, j] and labeled[i, j] == 0:
                current += 1
                q = deque([(i, j)])
                labeled[i, j] = current
                while q:
                    r, c = q.popleft()
                    for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                        nr, nc = r + dr, c + dc
                        if (0 <= nr < mask.shape[0] and 0 <= nc < mask.shape[1]
                                and mask[nr, nc] and labeled[nr, nc] == 0):
                            labeled[nr, nc] = current
                            q.append((nr, nc))
    return labeled, current


# ══════════════════════════════════════════════════════════════════════
#  ГЕНЕРАЦИЯ HTML-ОТЧЁТА
# ══════════════════════════════════════════════════════════════════════

def generate_html_report(snap: dict,
                         zones: list,
                         annotated_img: Image.Image,
                         wall_mean: float,
                         wall_area_m2: float,
                         total_loss_w: float,
                         r_value: float,
                         u_value: float,
                         t_out: float,
                         temp_flat: list = None) -> str:

    # ── Классификация ────────────────────────────────────────────────
    energy_cls, cls_color = energy_class(r_value)
    t_air_in = float(snap.get("air_temp_c") or T_INT_DESIGN)

    # ── Тепловой поток (конвекция + излучение, формулы методики) ─────
    flux = calc_q_total_surface(wall_mean, t_air_in, t_out, area_m2=wall_area_m2)
    t_outer_surf = flux["t_outer_surface"]
    q_conv_w     = flux["q_conv_w"]
    q_rad_w      = flux["q_rad_w"]
    q_total_w    = flux["q_total_w"]
    rad_pct      = flux["rad_fraction_pct"]

    # ── Годовые потери по ГСОП (формула из методики) ─────────────────
    annual_gcal   = gsop_annual_gcal(r_value, wall_area_m2)
    annual_rubles = gsop_annual_rubles(r_value, wall_area_m2)

    # ── ΔQ: избыток потерь сверх нормы (формула 7 из методики) ──────
    dq = calc_delta_q(r_value, wall_area_m2)
    excess_rubles = dq["delta_rubles"]
    overshoot_pct = dq["overshoot_pct"]

    # ── Удельные потери на м² (не зависят от расстояния съёмки) ──────
    rubles_per_m2     = round(gsop_annual_rubles(r_value, 1.0))
    rubles_norm_per_m2 = round(gsop_annual_rubles(R_REQ, 1.0))

    # ── Проекция на типовую площадь наружных стен ─────────────────────
    PROJ_AREA = 15.0
    proj_actual_rubles = round(gsop_annual_rubles(r_value, PROJ_AREA))
    proj_norm_rubles   = round(gsop_annual_rubles(R_REQ, PROJ_AREA))
    proj_savings       = max(0, proj_actual_rubles - proj_norm_rubles)

    # ── Форматирование чисел ──────────────────────────────────────────
    def fmt(n): return f"{round(n):,}".replace(",", "\u00a0")

    annual_rubles_str   = fmt(annual_rubles)
    excess_str          = fmt(excess_rubles)
    rubles_m2_str       = fmt(rubles_per_m2)
    rubles_norm_m2_str  = fmt(rubles_norm_per_m2)
    proj_actual_str     = fmt(proj_actual_rubles)
    proj_savings_str    = fmt(proj_savings)

    # ── Изображение в base64 ─────────────────────────────────────────
    buf = BytesIO()
    annotated_img.save(buf, format="PNG")
    img_b64 = base64.b64encode(buf.getvalue()).decode()

    ts = snap.get("timestamp", datetime.now().isoformat())[:19].replace("T", " ")

    import json as _json
    temp_json = _json.dumps(temp_flat) if temp_flat else 'null'

    # ── Цвет ΔQ блока ────────────────────────────────────────────────
    dq_color   = "#ef4444" if overshoot_pct > 0 else "#22c55e"
    dq_label   = f"+{overshoot_pct}% сверх нормы" if overshoot_pct > 0 else "соответствует норме"

    html = f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Отчёт энергоаудита — ДанИИл</title>
<style>
  *{{box-sizing:border-box;margin:0;padding:0}}
  html,body{{height:100%;overflow:hidden;background:#0d0f14;color:#e0e6f0;font-family:'Segoe UI',system-ui,sans-serif}}
  .page{{display:grid;grid-template-columns:1fr 320px;height:100vh;overflow:hidden}}
  @media(max-width:900px){{html,body{{overflow:auto}}.page{{grid-template-columns:1fr;height:auto}}}}

  .img-col{{background:#000;display:flex;flex-direction:column;overflow:hidden}}
  .img-header{{flex-shrink:0;padding:10px 16px;background:rgba(0,0,0,.75);display:flex;align-items:center;justify-content:space-between}}
  .logo{{font-size:17px;font-weight:800;letter-spacing:2px;color:#00bfff}}
  .logo span{{color:#e0e6f0;font-weight:300;font-size:11px;margin-left:8px}}
  .img-wrap{{flex:1;min-height:0;overflow:hidden;position:relative}}
  .img-wrap img{{width:100%;height:100%;object-fit:contain;display:block;image-rendering:pixelated;cursor:crosshair}}
  .img-footer{{flex-shrink:0;padding:7px 16px;background:rgba(0,0,0,.65);display:flex;gap:18px;font-size:10px;color:#6b7280}}
  .badge{{display:flex;align-items:center;gap:4px}}

  .side-col{{background:#161920;border-left:1px solid #252830;padding:12px 12px;display:flex;flex-direction:column;gap:10px;overflow-y:auto}}
  .sec{{font-size:9px;font-weight:700;letter-spacing:1.5px;text-transform:uppercase;color:#6b7280;margin-bottom:6px}}

  .energy-block{{padding:9px 10px;background:#0d0f14;border-radius:7px;border:1px solid #252830;display:flex;align-items:center;gap:10px}}
  .energy-cls{{font-size:48px;font-weight:900;line-height:1;color:{cls_color};flex-shrink:0}}
  .energy-text .e-label{{font-size:9px;color:#6b7280}}
  .energy-text .e-sub{{font-size:10px;color:#9ca3af;margin-top:3px;line-height:1.5}}

  .grid2{{display:grid;grid-template-columns:1fr 1fr;gap:5px}}
  .card{{background:#0d0f14;border:1px solid #252830;border-radius:5px;padding:6px 9px}}
  .card .v{{font-size:14px;font-weight:700;color:#00bfff;line-height:1.2}}
  .card .l{{font-size:8px;color:#6b7280;margin-top:1px}}

  .block-red{{background:#1a0808;border:1px solid #3d1010;border-radius:7px;padding:9px 10px}}
  .block-red .main{{font-size:20px;font-weight:800;color:#ef4444;line-height:1.1}}
  .block-red .sub{{font-size:9px;color:#9ca3af;margin-top:2px}}

  .block-orange{{background:#1a1008;border:1px solid #3d2510;border-radius:7px;padding:9px 10px}}
  .block-orange .main{{font-size:16px;font-weight:700;color:#f97316;line-height:1.1}}
  .block-orange .sub{{font-size:9px;color:#9ca3af;margin-top:2px}}

  .block-green{{background:#081a08;border:1px solid #103d10;border-radius:7px;padding:9px 10px}}
  .block-green .main{{font-size:16px;font-weight:700;color:#22c55e;line-height:1.1}}
  .block-green .sub{{font-size:9px;color:#9ca3af;margin-top:2px}}

  .proj-grid{{display:grid;grid-template-columns:1fr 1fr;gap:5px;margin-top:5px}}
  .proj-card{{border-radius:5px;padding:6px 8px}}

  .tip-box{{display:none;position:fixed;pointer-events:none;z-index:99;
    background:rgba(0,0,0,.88);border:1px solid #00bfff;border-radius:5px;
    padding:5px 10px;font-size:12px;line-height:1.7;white-space:nowrap;color:#e0e6f0}}

  @media print{{
    body{{background:#fff;color:#000;overflow:auto}}
    html{{overflow:auto}}
    .page{{height:auto;grid-template-columns:58% 42%}}
    .side-col{{overflow:visible;background:#f5f5f5;border:none}}
  }}
</style>
</head>
<body>
<div class="page">

  <div class="img-col">
    <div class="img-header">
      <div class="logo">ДанИИл <span>Тепловизионное обследование ограждающих конструкций</span></div>
      <div style="font-size:11px;color:#6b7280">{ts}</div>
    </div>
    <div class="img-wrap">
      <img id="thermal-img" src="data:image/png;base64,{img_b64}" alt="Тепловая карта">
      <div id="tip" class="tip-box">
        <span id="tip-xy" style="color:#6b7280;font-size:10px"></span><br>
        T: <span id="tip-t" style="color:#ff6b35;font-weight:700"></span> °C
      </div>
    </div>
    <div class="img-footer">
      <div class="badge">
        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>
        30–40 мин на объект
      </div>
      <div class="badge">
        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>
        Без инженера
      </div>
      <div class="badge">
        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="12" y1="1" x2="12" y2="23"/><path d="M17 5H9.5a3.5 3.5 0 0 0 0 7h5a3.5 3.5 0 0 1 0 7H6"/></svg>
        Расчёт в рублях · СНиП 23-02-2003
      </div>
      <div class="badge" style="margin-left:auto">
        <button onclick="window.print()" style="background:rgba(255,255,255,.08);border:1px solid #374151;color:#9ca3af;border-radius:4px;padding:3px 10px;cursor:pointer;font-size:10px">
          ⎙ Печать / PDF
        </button>
      </div>
    </div>
  </div>

  <div class="side-col">

    <!-- Класс энергоэффективности -->
    <div>
      <div class="sec">Класс энергоэффективности</div>
      <div class="energy-block">
        <div class="energy-cls">{energy_cls}</div>
        <div class="energy-text">
          <div class="e-label">СП 50.13330.2017 / СНиП 23-02-2003</div>
          <div class="e-sub">
            R₀ = {r_value:.2f} м²·К/Вт<br>
            R_req = {R_REQ:.2f} м²·К/Вт<br>
            U = {u_value:.3f} Вт/(м²·К)
          </div>
        </div>
      </div>
    </div>

    <!-- Параметры конструкции -->
    <div>
      <div class="sec">Параметры ограждения</div>
      <div class="grid2">
        <div class="card">
          <div class="v">{wall_mean:.1f}°C</div>
          <div class="l">T° внутр. поверхности</div>
        </div>
        <div class="card">
          <div class="v">{t_outer_surf:.1f}°C</div>
          <div class="l">T° нар. поверхности (расч.)</div>
        </div>
        <div class="card">
          <div class="v">{t_air_in:.1f}°C</div>
          <div class="l">T° воздуха (внутри)</div>
        </div>
        <div class="card">
          <div class="v">{t_out:.1f}°C</div>
          <div class="l">T° воздуха (снаружи)</div>
        </div>
      </div>
    </div>

    <!-- Тепловой поток: конвекция + излучение -->
    <div>
      <div class="sec">Тепловой поток · Q_к + Q_л (методика)</div>
      <div class="grid2">
        <div class="card">
          <div class="v" style="color:#f97316">{q_conv_w:.1f} Вт</div>
          <div class="l">Q_к конвекция · α={ALPHA_E:.0f}</div>
        </div>
        <div class="card">
          <div class="v" style="color:#a78bfa">{q_rad_w:.1f} Вт</div>
          <div class="l">Q_л излучение · ε={EPSILON}</div>
        </div>
        <div class="card" style="grid-column:span 2">
          <div class="v" style="color:#00bfff">{q_total_w:.1f} Вт · {wall_area_m2:.3f} м² · {rad_pct:.0f}% лучистые</div>
          <div class="l">Q_sum = Q_к + Q_л (наружная поверхность)</div>
        </div>
      </div>
    </div>

    <!-- Годовые потери (ГСОП) -->
    <div>
      <div class="sec">Годовые теплопотери · ГСОП={GSOP:.0f} °С·сут</div>
      <div class="block-red">
        <div class="main">-{annual_rubles_str} ₽/год</div>
        <div class="sub">Участок {wall_area_m2:.3f} м² · {annual_gcal:.4f} Гкал/год · Q_изм</div>
      </div>
    </div>

    <!-- ΔQ: сравнение с нормой -->
    <div>
      <div class="sec">ΔQ = Q_изм − Q_расч (формула 7)</div>
      <div class="grid2">
        <div class="card">
          <div class="v" style="color:{dq_color}">{rubles_m2_str} ₽/м²</div>
          <div class="l">Факт · Q_изм / м²</div>
        </div>
        <div class="card">
          <div class="v" style="color:#22c55e">{rubles_norm_m2_str} ₽/м²</div>
          <div class="l">Норма · Q_расч (R_req)</div>
        </div>
      </div>
      <div class="block-orange" style="margin-top:5px">
        <div class="main">+{excess_str} ₽/год · {dq_label}</div>
        <div class="sub">Перерасход сверх нормы на данном участке</div>
      </div>
    </div>

    <!-- Проекция на 15 м² -->
    <div>
      <div class="sec">Проекция на {PROJ_AREA:.0f} м² наружных стен</div>
      <div class="proj-grid">
        <div class="proj-card" style="background:#1a0808;border:1px solid #3d1010">
          <div style="font-size:14px;font-weight:700;color:#ef4444">-{proj_actual_str} ₽/год</div>
          <div style="font-size:8px;color:#6b7280;margin-top:1px">Фактические потери</div>
        </div>
        <div class="proj-card" style="background:#081a08;border:1px solid #103d10">
          <div style="font-size:14px;font-weight:700;color:#22c55e">+{proj_savings_str} ₽/год</div>
          <div style="font-size:8px;color:#6b7280;margin-top:1px">Экономия до уровня нормы</div>
        </div>
      </div>
    </div>

    <!-- Footer -->
    <div style="margin-top:auto;padding-top:6px;border-top:1px solid #1e2028;font-size:8px;color:#374151;line-height:1.6">
      Методика: СНиП 23-02-2003 · СП 50.13330.2017 · СНиП 23-01-99* · ISO 6946<br>
      ГСОП={GSOP:.0f} °С·сут · R_req={R_REQ:.2f} м²К/Вт · t_н={t_out}°C · {PRICE_GCAL:.0f} руб/Гкал
    </div>

  </div>
</div>

<script>
(function(){{
  const TEMP = {temp_json};
  const W = 256, H = 192;
  const img = document.getElementById('thermal-img');
  const tip = document.getElementById('tip');
  const tipXY = document.getElementById('tip-xy');
  const tipT  = document.getElementById('tip-t');
  if (!TEMP || !img) return;
  img.addEventListener('mousemove', function(e) {{
    const r  = img.getBoundingClientRect();
    const px = Math.floor((e.clientX - r.left) / r.width  * W);
    const py = Math.floor((e.clientY - r.top)  / r.height * H);
    if (px < 0 || px >= W || py < 0 || py >= H) return;
    const t = TEMP[py * W + px];
    tipXY.textContent = 'px (' + px + ', ' + py + ')';
    tipT.textContent  = t.toFixed(1);
    tip.style.display = 'block';
    tip.style.left    = (e.clientX + 14) + 'px';
    tip.style.top     = (e.clientY - 10) + 'px';
  }});
  img.addEventListener('mouseleave', function() {{ tip.style.display = 'none'; }});
}})();
</script>
</body>
</html>"""

    return html
