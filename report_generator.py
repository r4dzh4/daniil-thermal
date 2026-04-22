"""
report_generator.py — генератор отчёта энергоаудита ДанИИл.

Методика: СНиП 23-02-2003 + СП 50.13330.2020 (через ГСОП).

Основной тезис после разбора CTO (апрель 2026):
  * Из тепловой картинки физически НЕЛЬЗЯ узнать состав стены.
  * Поэтому не считаем R0 через δ/λ и не считаем излучение σε(T⁴-T⁴):
    это инструмент проектировщика, а не полевого тепловизора.
  * Остаются ТОЛЬКО величины, которые реально даёт прибор:
      T_wall из кадра | T_out с BME280 | T_in с оператора |
      F из FOV+расст. | R0_ref/R_req из справочника по типу конструкции.
  * Q = n · (T_in - T_out) · F / R0, далее годовые через ГСОП-часы.
"""

import base64
import math
import sys
from datetime import datetime
from io import BytesIO

from PIL import Image


def _log(msg: str) -> None:
    """
    print(), устойчивый к узкой консольной кодировке Windows (cp1251).
    На Raspberry Pi (UTF-8 локаль) ведёт себя как обычный print.
    """
    try:
        print(msg)
    except UnicodeEncodeError:
        enc = sys.stdout.encoding or "utf-8"
        sys.stdout.write(msg.encode(enc, errors="replace").decode(enc, errors="replace") + "\n")

# ══════════════════════════════════════════════════════════════════════
#  НОРМАТИВНЫЕ КОНСТАНТЫ (Москва, СНиП 23-01-99* / СП 131.13330.2020)
# ══════════════════════════════════════════════════════════════════════

T_INT_DESIGN = 20.0    # расчётная t° внутр. воздуха жилых, °C (ГОСТ 30494)
T_HT         = -3.1    # ср. t° отопительного периода (≤8°C), °C
Z_HT         = 214     # продолжительность отопительного периода, сут

# ГСОП — градусо-сутки отопительного периода.  GSOP = (T_in − T_ht) · Z_ht
GSOP          = (T_INT_DESIGN - T_HT) * Z_HT   # = 4943.4 °С·сут
GSOP_C_HOURS  = GSOP * 24                      # = 118 642 °С·ч/год

# ── Теплотехнические ──────────────────────────────────────────────────
RSI     = 0.13    # сопр. теплоотдаче внутр. поверхности, ISO 6946
N_COEFF = 1.0     # коэф. n для наружных стен (Табл. 6 СНиП)

# ── Экономические ─────────────────────────────────────────────────────
PRICE_GCAL    = 2800.0       # руб/Гкал (тепло, Москва 2024–2026)
WH_PER_GCAL   = 1_162_778    # 1 Гкал ≈ 1 162 778 Вт·ч

# ══════════════════════════════════════════════════════════════════════
#  СПРАВОЧНИК ПО ТИПУ ОГРАЖДАЮЩЕЙ КОНСТРУКЦИИ
# ══════════════════════════════════════════════════════════════════════
# R0_ref — типовое сопротивление теплопередаче для Москвы (по справочникам),
# R_req  — нормируемое (СНиП 23-02-2003 / СП 50.13330.2020, Москва).
# n      — коэффициент положения (Табл. 6 СНиП 23-02-2003).

CONSTRUCTION_TYPES = {
    "wall": {
        "label":  "Наружная стена (жилое, Москва)",
        "R0_ref": 3.28,
        "R_req":  3.13,
        "n":      1.0,
    },
    "window": {
        "label":  "Окно (2-камерный стеклопакет)",
        "R0_ref": 0.54,
        "R_req":  0.52,
        "n":      1.0,
    },
    "roof": {
        "label":  "Покрытие / плоская кровля",
        "R0_ref": 4.71,
        "R_req":  4.71,
        "n":      1.0,
    },
    "floor_cold": {
        "label":  "Перекрытие над проездом/подвалом",
        "R0_ref": 4.60,
        "R_req":  4.17,
        "n":      0.9,
    },
}

DEFAULT_TYPE = "wall"


def get_type(type_key: str) -> dict:
    return CONSTRUCTION_TYPES.get(type_key, CONSTRUCTION_TYPES[DEFAULT_TYPE])


# ── Шкала классов энергоэффективности ────────────────────────────────
# Приказ Минстроя №399/пр: класс = отношение R0_факт / R_req.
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


def energy_class(r0: float, r_req: float):
    ratio = r0 / r_req if r_req else 0
    for threshold, cls, color in ENERGY_CLASSES:
        if ratio >= threshold:
            return cls, color
    return "G", "#b71c1c"


# ══════════════════════════════════════════════════════════════════════
#  РАСЧЁТНЫЕ ФУНКЦИИ
# ══════════════════════════════════════════════════════════════════════

def compute_zone_area(distance_m: float, pixel_count: int,
                       hfov_deg: float, vfov_deg: float,
                       img_w: int, img_h: int, verbose: bool = True) -> float:
    """
    Площадь зоны теплопотерь в м² по FOV тепловизора и числу пикселей зоны.

    ВНИМАНИЕ: это FOV ТЕПЛОВИЗОРА, не дальномера (см. разбор CTO).
    Дальномер (TOFSense F) отдаёт только расстояние D до центральной точки.

        real_w = 2 · D · tan(HFOV/2)        — реальная ширина кадра, м
        real_h = 2 · D · tan(VFOV/2)        — реальная высота кадра, м
        area_per_pixel = (real_w / W) · (real_h / H)
        zone_area      = pixel_count · area_per_pixel
    """
    if distance_m <= 0 or pixel_count <= 0:
        return 0.0
    real_w = 2.0 * distance_m * math.tan(math.radians(hfov_deg / 2.0))
    real_h = 2.0 * distance_m * math.tan(math.radians(vfov_deg / 2.0))
    area_per_pixel = (real_w / img_w) * (real_h / img_h)
    zone_area = pixel_count * area_per_pixel
    if verbose:
        _log(f"[AREA] D={distance_m:.2f}m | frame={real_w:.2f}x{real_h:.2f}m "
             f"| px={area_per_pixel:.6f}m2/px | px_cnt={pixel_count} "
             f"| zone={zone_area:.4f}m2")
    return zone_area


def calc_r_measured(t_surface_in: float, t_outdoor: float,
                    t_air_in: float = T_INT_DESIGN) -> float:
    """
    Оценка R₀ по тепловому потоку через внутреннюю поверхность.

        q  = (T_in - T_surface) / R_si
        R₀ = (T_surface - T_out) / q

    Достоверна только при |T_in − T_out| ≥ 10°C.  При малой разнице
    температур (летний режим) возвращает None — тепловизионное
    обследование в таких условиях не информативно.
    """
    delta = t_air_in - t_outdoor
    if abs(delta) < 1.0:
        return None
    q = (t_air_in - t_surface_in) / RSI
    if abs(q) < 0.1:
        return None
    return max(0.0, (t_surface_in - t_outdoor) / q)


def calc_u(r0: float) -> float:
    if not r0 or r0 < 0.01:
        return 0.0
    return 1.0 / r0


def calc_losses(t_in: float, t_out: float, area_m2: float,
                r0: float, r_req: float, n: float = N_COEFF,
                verbose: bool = True) -> dict:
    """
    Полный расчёт теплопотерь для зоны.

    Мгновенный поток (Вт):
        Q_meas = n · (T_in − T_out) · F / R0
        Q_req  = n · (T_in − T_out) · F / R_req
        ΔQ     = max(0, Q_meas − Q_req)

    Годовые потери через ГСОП (Вт·ч/год):
        Q_year = n · F · GSOP_Ch / R0

    """
    if r0 is None or r0 < 0.01:
        r0 = r_req  # защита от деления на ноль / нефиз. значений
    if r_req is None or r_req < 0.01:
        r_req = r0

    delta_t = t_in - t_out

    # Мгновенный поток при текущих условиях
    q_meas = n * delta_t * area_m2 / r0
    q_req  = n * delta_t * area_m2 / r_req
    dq     = max(0.0, q_meas - q_req)

    # Годовой поток через ГСОП
    wh_year      = n * area_m2 * GSOP_C_HOURS / r0
    wh_req_year  = n * area_m2 * GSOP_C_HOURS / r_req
    wh_loss_year = max(0.0, wh_year - wh_req_year)

    gcal_year       = wh_year      / WH_PER_GCAL
    gcal_req_year   = wh_req_year  / WH_PER_GCAL
    gcal_loss_year  = wh_loss_year / WH_PER_GCAL

    rub_year       = gcal_year      * PRICE_GCAL
    rub_req_year   = gcal_req_year  * PRICE_GCAL
    rub_loss_year  = gcal_loss_year * PRICE_GCAL

    overshoot_pct = round((q_meas / q_req - 1) * 100) if q_req > 0 else 0

    if verbose:
        _log(f"[Q]     T_in={t_in:.1f} T_out={t_out:.1f} F={area_m2:.3f}m2 "
             f"R0={r0:.2f} R_req={r_req:.2f}")
        _log(f"[Q]     Q_meas={q_meas:.1f}W  Q_req={q_req:.1f}W  "
             f"dQ={dq:.1f}W  ({overshoot_pct:+d}%)")
        _log(f"[MONEY] {gcal_year:.3f} Gcal/year | "
             f"{rub_year:,.0f} rub/year | "
             f"overshoot {rub_loss_year:,.0f} rub/year".replace(",", " "))

    return {
        "q_meas_w":       round(q_meas, 2),
        "q_req_w":        round(q_req, 2),
        "delta_q_w":      round(dq, 2),
        "overshoot_pct":  overshoot_pct,
        "gcal_year":      round(gcal_year, 4),
        "gcal_req_year":  round(gcal_req_year, 4),
        "gcal_loss_year": round(gcal_loss_year, 4),
        "rub_year":       round(rub_year),
        "rub_req_year":   round(rub_req_year),
        "rub_loss_year":  round(rub_loss_year),
    }


# ══════════════════════════════════════════════════════════════════════
#  HTML-ОТЧЁТ
# ══════════════════════════════════════════════════════════════════════

def generate_html_report(snap: dict,
                         annotated_img: Image.Image,
                         wall_mean: float,
                         wall_area_m2: float,
                         t_out: float,
                         construction_type: str = DEFAULT_TYPE,
                         temp_flat: list = None) -> str:
    """
    Строит HTML-отчёт по одному снимку.  Все тяжёлые расчёты — в calc_losses.
    """

    ctype   = get_type(construction_type)
    r0_ref  = ctype["R0_ref"]
    r_req   = ctype["R_req"]
    n_coef  = ctype["n"]

    t_air_in = float(snap.get("air_temp_c") or T_INT_DESIGN)
    if t_air_in < 5:  # датчик скорее всего вынесли на улицу / ошибка
        t_air_in = T_INT_DESIGN

    # Оценка R по поверхности (информационно) — защитная логика
    r_meas = calc_r_measured(wall_mean, t_out, t_air_in)
    if r_meas is None or abs(t_air_in - t_out) < 10:
        r_for_report = r0_ref   # недостаточный ΔT — используем справочник
        r_source = "справочник (ΔT<10°C)"
    else:
        r_for_report = r_meas
        r_source = "оценка по T°стены"

    u_val = calc_u(r_for_report)

    losses = calc_losses(
        t_in=t_air_in, t_out=t_out, area_m2=wall_area_m2,
        r0=r_for_report, r_req=r_req, n=n_coef,
    )

    energy_cls, cls_color = energy_class(r_for_report, r_req)

    # Проекция на типовую площадь наружной стены (15 м²) для сравнения
    PROJ_AREA = 15.0
    proj = calc_losses(
        t_in=t_air_in, t_out=t_out, area_m2=PROJ_AREA,
        r0=r_for_report, r_req=r_req, n=n_coef, verbose=False,
    )

    # ₽/м² = n · GSOP_Ch / R / WH_PER_GCAL · PRICE_GCAL — от площади не зависит,
    # считаем из R напрямую, чтобы не двоить округление уже округлённых rub_year/rub_req_year.
    per_m2_factor      = n_coef * GSOP_C_HOURS / WH_PER_GCAL * PRICE_GCAL
    rubles_per_m2      = round(per_m2_factor / r_for_report) if r_for_report > 0 else 0
    rubles_norm_per_m2 = round(per_m2_factor / r_req)        if r_req        > 0 else 0

    # Предупреждения о репрезентативности замера — влияют на доверие к проекции
    # на большую площадь и, как следствие, ко всем годовым цифрам.
    SMALL_AREA_M2        = 0.5   # менее — фрагмент в кадре, не поле стены
    THERMAL_BRIDGE_RATIO = 0.6   # R_изм / R0_спр ниже этого — вероятно дефект/мостик холода

    warnings = []
    if wall_area_m2 < SMALL_AREA_M2:
        warnings.append(
            f"Малая площадь зоны <b>{wall_area_m2:.3f} м²</b> (&lt; {SMALL_AREA_M2} м²): "
            f"это фрагмент в кадре, не репрезентативный участок стены. "
            f"Проекция на {PROJ_AREA:.0f} м² предполагает одинаковое R₀ по всей стене — "
            f"убедитесь, что точка замера типичная (не угол, откос, батарея)."
        )
    if r_source == "оценка по T°стены" and r_for_report < r0_ref * THERMAL_BRIDGE_RATIO:
        ratio_pct = round(r_for_report / r0_ref * 100)
        warnings.append(
            f"Измеренное R₀=<b>{r_for_report:.2f}</b> м²·К/Вт — всего <b>{ratio_pct}%</b> "
            f"от справочного {r0_ref:.2f} для «{ctype['label'].lower()}». "
            f"В кадре, вероятно, мостик холода или дефект утепления, а не рядовое поле стены. "
            f"Проекция на большую площадь даёт пессимистичную оценку."
        )

    if warnings:
        _items = "".join(f"<li>{w}</li>" for w in warnings)
        warnings_html = (
            '<div>'
            '<div class="sec" style="color:#f59e0b">⚠ Ограничения расчёта</div>'
            f'<div class="block-warn"><ul>{_items}</ul></div>'
            '</div>'
        )
    else:
        warnings_html = ""

    # Форматирование больших чисел с неразрывными пробелами
    def fmt(n: float) -> str:
        return f"{round(n):,}".replace(",", " ")

    # Изображение в base64
    buf = BytesIO()
    annotated_img.save(buf, format="PNG")
    img_b64 = base64.b64encode(buf.getvalue()).decode()

    ts = snap.get("timestamp", datetime.now().isoformat())[:19].replace("T", " ")

    import json as _json
    temp_json = _json.dumps(temp_flat) if temp_flat else "null"

    dq_color  = "#ef4444" if losses["overshoot_pct"] > 0 else "#22c55e"
    dq_label  = (f"+{losses['overshoot_pct']}% сверх нормы"
                 if losses["overshoot_pct"] > 0 else "соответствует норме")

    html = f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Отчёт энергоаудита — ДанИИл</title>
<style>
  *{{box-sizing:border-box;margin:0;padding:0}}
  html,body{{height:100%;overflow:hidden;background:#0d0f14;color:#e0e6f0;font-family:'Segoe UI',system-ui,sans-serif}}
  .page{{display:grid;grid-template-columns:1fr 340px;height:100vh;overflow:hidden}}
  @media(max-width:900px){{html,body{{overflow:auto}}.page{{grid-template-columns:1fr;height:auto}}}}

  .img-col{{background:#000;display:flex;flex-direction:column;overflow:hidden}}
  .img-header{{flex-shrink:0;padding:10px 16px;background:rgba(0,0,0,.75);display:flex;align-items:center;justify-content:space-between}}
  .logo{{font-size:17px;font-weight:800;letter-spacing:2px;color:#00bfff}}
  .logo span{{color:#e0e6f0;font-weight:300;font-size:11px;margin-left:8px}}
  .img-wrap{{flex:1;min-height:0;overflow:hidden;position:relative}}
  .img-wrap img{{width:100%;height:100%;object-fit:contain;display:block;image-rendering:pixelated;cursor:crosshair}}
  .img-footer{{flex-shrink:0;padding:7px 16px;background:rgba(0,0,0,.65);display:flex;gap:18px;font-size:10px;color:#6b7280}}
  .badge{{display:flex;align-items:center;gap:4px}}

  .side-col{{background:#161920;border-left:1px solid #252830;padding:12px;display:flex;flex-direction:column;gap:10px;overflow-y:auto}}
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

  .block-warn{{background:#1a1408;border:1px solid #3d2e10;border-radius:7px;padding:8px 10px;font-size:10px;color:#fbbf24;line-height:1.5}}
  .block-warn ul{{list-style:none;padding:0;margin:0}}
  .block-warn li{{position:relative;padding-left:14px;margin-bottom:5px}}
  .block-warn li:last-child{{margin-bottom:0}}
  .block-warn li::before{{content:"⚠";position:absolute;left:0;top:0;color:#f59e0b}}
  .block-warn b{{color:#fde68a}}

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

    {warnings_html}

    <!-- Класс энергоэффективности -->
    <div>
      <div class="sec">Класс энергоэффективности</div>
      <div class="energy-block">
        <div class="energy-cls">{energy_cls}</div>
        <div class="energy-text">
          <div class="e-label">{ctype['label']} · СП 50.13330.2020</div>
          <div class="e-sub">
            R₀ = {r_for_report:.2f} м²·К/Вт <span style="color:#6b7280">({r_source})</span><br>
            R_req = {r_req:.2f} м²·К/Вт · R₀_спр = {r0_ref:.2f}<br>
            U = {u_val:.3f} Вт/(м²·К)
          </div>
        </div>
      </div>
    </div>

    <!-- Параметры ограждения -->
    <div>
      <div class="sec">Параметры ограждения</div>
      <div class="grid2">
        <div class="card">
          <div class="v">{wall_mean:.1f}°C</div>
          <div class="l">T° внутр. поверхности (ср.)</div>
        </div>
        <div class="card">
          <div class="v">{wall_area_m2:.3f} м²</div>
          <div class="l">Площадь зоны (FOV тепл.)</div>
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

    <!-- Мгновенный тепловой поток -->
    <div>
      <div class="sec">Тепловой поток (Вт) при текущих T</div>
      <div class="grid2">
        <div class="card">
          <div class="v" style="color:#f97316">{losses['q_meas_w']:.1f} Вт</div>
          <div class="l">Q_изм = n·ΔT·F/R₀</div>
        </div>
        <div class="card">
          <div class="v" style="color:#22c55e">{losses['q_req_w']:.1f} Вт</div>
          <div class="l">Q_норм = n·ΔT·F/R_req</div>
        </div>
        <div class="card" style="grid-column:span 2">
          <div class="v" style="color:{dq_color}">ΔQ = {losses['delta_q_w']:.1f} Вт · {dq_label}</div>
          <div class="l">Избыток потока над нормой (сейчас)</div>
        </div>
      </div>
    </div>

    <!-- Годовые потери по ГСОП -->
    <div>
      <div class="sec">Годовые теплопотери · ГСОП={GSOP:.0f} °С·сут</div>
      <div class="block-red">
        <div class="main">-{fmt(losses['rub_year'])} ₽/год</div>
        <div class="sub">{wall_area_m2:.3f} м² · {losses['gcal_year']:.4f} Гкал/год · факт</div>
      </div>
      <div class="block-orange" style="margin-top:5px">
        <div class="main">+{fmt(losses['rub_loss_year'])} ₽/год перерасход</div>
        <div class="sub">{fmt(rubles_per_m2)} ₽/м² факт vs {fmt(rubles_norm_per_m2)} ₽/м² норма</div>
      </div>
    </div>

    <!-- Проекция на 15 м² -->
    <div>
      <div class="sec">Проекция на {PROJ_AREA:.0f} м² такой же конструкции</div>
      <div class="proj-grid">
        <div class="proj-card" style="background:#1a0808;border:1px solid #3d1010">
          <div style="font-size:14px;font-weight:700;color:#ef4444">-{fmt(proj['rub_year'])} ₽/год</div>
          <div style="font-size:8px;color:#6b7280;margin-top:1px">Фактические потери</div>
        </div>
        <div class="proj-card" style="background:#081a08;border:1px solid #103d10">
          <div style="font-size:14px;font-weight:700;color:#22c55e">+{fmt(proj['rub_loss_year'])} ₽/год</div>
          <div style="font-size:8px;color:#6b7280;margin-top:1px">Экономия до нормы</div>
        </div>
      </div>
    </div>

    <!-- Footer -->
    <div style="margin-top:auto;padding-top:6px;border-top:1px solid #1e2028;font-size:8px;color:#374151;line-height:1.6">
      Методика: СНиП 23-02-2003 · СП 50.13330.2020 · ISO 6946<br>
      ГСОП={GSOP:.0f} °С·сут · {PRICE_GCAL:.0f} руб/Гкал · t_н={t_out}°C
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
