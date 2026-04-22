# ДанИИл — инструкция по запуску

Портативный тепловизор для энергоаудита зданий.
Hardware: Guide iLC212R (USB) + TOFSense-F (UART) + BME280 (I²C) + Raspberry Pi 4.

---

## 1. Быстрый старт (dev-машина, без железа)

Если нужно просто посмотреть UI и отчёт на ноутбуке — запускай mock-режим.
Камера, дальномер и датчик эмулируются, UI выглядит ровно как на Pi.

### Windows (PowerShell/Git Bash)

```bash
cd daniil-thermal
python -m venv venv
venv\Scripts\activate        # PowerShell:  venv\Scripts\Activate.ps1
pip install -r requirements.txt
python server.py --mock --port 5000
```

### macOS / Linux

```bash
cd daniil-thermal
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
python server.py --mock --port 5000
```

Открыть: <http://127.0.0.1:5000/>

Остановить: `Ctrl+C`.

---

## 2. Прод: Raspberry Pi (реальное железо)

### 2.1 Предустановки (один раз)

```bash
ssh radzha_gil@172.20.10.5                        # IP при iPhone-хотспоте
sudo apt update
sudo apt install -y python3-venv python3-pip i2c-tools
sudo raspi-config                                  # включить I2C для BME280
```

SDK Guide USB камеры должен быть по пути `/usr/local/lib/libguideusb2livestream.so`
(только aarch64). Если SDK ещё не залит — залить архив от вендора
`iLC212R_LinuxSDK_*` и скопировать `.so` в `/usr/local/lib/`, затем
`sudo ldconfig`.

udev-правило для доступа к USB без sudo
(`/etc/udev/rules.d/99-guide-thermal.rules`):

```
SUBSYSTEM=="usb", ATTR{idVendor}=="04b4", ATTR{idProduct}=="f7f7", MODE="0666", GROUP="plugdev"
```

Применить: `sudo udevadm control --reload && sudo udevadm trigger`.

### 2.2 Установка проекта

```bash
cd /home/radzha_gil
git clone <url> guide_thermal     # или scp проекта
cd guide_thermal
python3 -m venv venv
venv/bin/pip install -r requirements.txt
# (опционально) BME280 по I²C:
venv/bin/pip install smbus2 bme280
```

### 2.3 Прямой запуск (для отладки)

```bash
cd /home/radzha_gil/guide_thermal
venv/bin/python server.py --port 5000
```

Открыть: `http://<Pi-IP>:5000/`.  IP узнать на Pi: `hostname -I`.

### 2.4 systemd (прод)

Файл `/etc/systemd/system/daniil.service`:

```ini
[Unit]
Description=ДанИИл thermal camera
After=network.target

[Service]
Type=simple
User=radzha_gil
WorkingDirectory=/home/radzha_gil/guide_thermal
ExecStartPre=/bin/sh -c 'chmod a+rw /dev/bus/usb/*/* || true'
ExecStart=/home/radzha_gil/guide_thermal/venv/bin/python server.py --port 5000
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Команды:

```bash
sudo systemctl daemon-reload
sudo systemctl enable daniil.service
sudo systemctl start  daniil.service
sudo systemctl status daniil.service
sudo journalctl -u daniil.service -f                # логи live
```

Если камера выдала `guide_usb_initial() = -2`:

```bash
sudo fuser -k 5000/tcp && sudo systemctl restart daniil.service
```

---

## 3. Порядок работы на объекте

1. Открыть UI, убедиться что индикаторы «камера», «TOF», «BME280» зелёные.
2. В поле **«Уличная температура сейчас»** ввести реальную T° улицы
   (с датчика на смартфоне/погодном сайте), нажать «Применить».
3. В выпадающем списке **«Тип конструкции»** выбрать что снимаем:
   наружная стена / окно / кровля / перекрытие.  Это задаёт `R₀_ref` и `R_req`
   из справочника.
4. Подойти к стене на 1–3 м, навести центр кадра на участок для замера.
   Дистанция на TOF должна обновляться (поле «Расстояние»).
5. Нажать **«Снимок»** — появится карточка с результатами и кнопкой «Отчёт».

### Калибровочный тест (обязательно перед первым использованием)

Методика из разбора CTO §4.1:

1. Взять лист A3 (**297 × 420 мм = 0.12474 м²**), прикрепить к ровной стене.
2. Установить тепловизор ровно в 2.0 м (рулеткой). Навести на центр листа.
3. Нажать «Снимок». В консоли сервера смотреть строку:
   ```
   [AREA] D=2.00m | frame=0.88x0.67m | px=0.00001m2/px | px_cnt=N | zone=0.xxxx m2
   ```
4. `frame` при 25°×19° должен быть ≈ **0.886 × 0.669 м**,
   при 56°×42° — **2.13 × 1.53 м**. Если не совпадает — FOV неверно
   выставлен (поле «FOV тепловизора» в UI или `/settings`).
5. Вырезать маску листа по контрасту (лист теплее/холоднее стены),
   посчитать `zone_area`. Должно быть **0.12 ± 0.02 м²** (±15% ок на
   прототипе).

---

## 4. Тесты

```bash
cd daniil-thermal
python -m unittest discover -s tests -v
```

Набор:

| Файл                   | Что проверяет                                            |
|------------------------|----------------------------------------------------------|
| `test_area.py`         | Геометрия кадра, тест листа A3, регрессия «FOV дальномера» |
| `test_methodology.py`  | Формула Q = n·ΔT·F/R₀, справочник конструкций, класс энергоэффективности |
| `test_server_api.py`   | Flask endpoints (mock-режим)                             |

Все 34 теста должны пройти за ~2 с.

---

## 5. API (шпаргалка)

| Метод / URL                       | Назначение                                  |
|-----------------------------------|---------------------------------------------|
| `GET  /`                          | Web UI                                      |
| `GET  /measure`                   | Живое измерение + кадр (U/R/q)              |
| `GET  /status`                    | Статус железа, серверное время              |
| `GET\|POST /settings`             | t_outdoor / construction_type / hfov / vfov |
| `POST /snapshot`                  | Сохранить радиометрический снимок           |
| `GET  /snapshots`                 | Список последних снимков (до 20)            |
| `GET  /snapshot/<name>/data`      | temp_flat + dist_flat для hover             |
| `GET  /report/<name>`             | HTML-отчёт энергоаудита                     |
| `POST /snapshots/clear`           | Удалить все снимки                          |
| `GET\|POST /auto`                 | Периодическая запись кадров в историю       |

Пример POST `/settings`:

```bash
curl -X POST http://127.0.0.1:5000/settings \
  -H 'Content-Type: application/json' \
  -d '{"t_outdoor_c":-12, "construction_type":"wall", "hfov_deg":25, "vfov_deg":19}'
```

---

## 6. Диагностика

| Симптом                                          | Что смотреть                                                   |
|--------------------------------------------------|----------------------------------------------------------------|
| `guide_usb_initial() = -2`                       | USB занят другим процессом. `sudo fuser -k 5000/tcp`           |
| Индикатор TOF красный, distance = -1             | Нет UART /dev/ttyUSB0. `ls -l /dev/ttyUSB*`, проверить питание |
| Температуры на карте «слиплись» (узкий диапазон) | SDK-дрейф. В коде применяется YUV-калибровка на воздух         |
| `wall_area_m2` ~10⁻⁴ м²                          | FOV выставлен в градусах дальномера. Открыть `/settings` и проверить `hfov_deg`/`vfov_deg` |
| Класс энергоэффективности всегда G               | `|T_in − T_out| < 10°C` — съёмка в тёплый день не информативна |
| UnicodeEncodeError в консоли Windows             | Устаревшая cp1251. Код сам переключает stdout в UTF-8 при запуске |

---

## 7. Файлы и архитектура

```
daniil-thermal/
├── server.py               # Flask API, /measure, /snapshot, /report, /settings
├── capture_pipeline.py     # CapturePipeline: камера + TOF + BME280 + mock
├── report_generator.py     # Формула Q = n·ΔT·F/R₀, ГСОП, справочник конструкций
├── guide_sdk.py            # ctypes-обёртка над libguideusb2livestream.so (legacy)
├── capture.py              # standalone-скрипт сбора CSV-кадров (legacy)
├── requirements.txt        # Flask, numpy, Pillow, pyserial
├── static/
│   └── index.html          # UI (vanilla JS, без сборки)
├── tests/
│   ├── test_area.py
│   ├── test_methodology.py
│   └── test_server_api.py
├── snapshots/              # NPZ + meta.json + preview.png (создаётся при 1-м снимке)
└── docs/                   # Разбор CTO и протокол мозгового штурма
```
