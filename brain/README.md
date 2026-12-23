# GOD brain — LLM-мозг чата на бесплатном Kaggle

Назначение: живой режим чата на https://vasiliad.github.io/GOD/ работает через
LLM-сервер, который крутится в Kaggle TPU VM в CPU-режиме (аккаунт vasiliadi911,
`enable_gpu: false, enable_tpu: true`, 96 vCPU / ~370 ГБ RAM, ~20 ч/неделю,
сессия ≤9 ч, тег `tpu-vm-cpu`; старые TPU-задачи `LMLM` и `malysh` остановлены).
Миграция с Kaggle GPU T4x2 выполнена 2026-12-22 из-за зависания batch-очереди GPU
на стороне Kaggle. HF-пути (Space/router) закрыты без PRO/кредитов — проверено
2026-10-19: Space-creation отдаёт 402 даже на cpu-basic.

## Архитектура

    страница (retrieval в браузере, 2050 эпизодов)
        ↓ POST /v1/chat/completions (OpenAI-формат, ключ-константа из brain.json)
    cloudflared quick tunnel (https://xxx.trycloudflare.com, без аккаунта)
        ↓
    llama-server (llama.cpp Ubuntu x64 CPU AVX-512/AMX, DictaLM-3.0-Nemotron-12B-Instruct Q5_K_M, --api-key, CORS *)
        ↓ heartbeat каждые 15 мин (ts)
    HF-датасет arabyan/god-brain-status → brain.json {url,key,model,ts,ok}

Страница сама читает brain.json (CORS на HF resolve подтверждён), берёт url и
ключ; если ts старше часа или ok:false — мозг офлайн, живой режим честно
фолбэкится на корпусный ответ.

## Файлы

- `kernel.py` — ядро (скачивает свежую дневную сборку llama.cpp + GGUF, поднимает
  сервер, туннель, самопроверку, публикует пульс). В git токен НЕ хранится —
  плейсхолдер `__HF_TOKEN__`, подставляется при пуше в Kaggle.
- `kernel-metadata.json` — метаданные kaggle kernels push.
- `test_page.js` — Node-тесты JS страницы (10 проверок: офлайн/онлайн/ошибка).
- `_localtest/` — временный каталог локальной отладки (не коммитить).

## Запуск / перезапуск мозга

1. Раз в ~9 ч сессия Kaggle TPU VM закрывается по лимиту — мозг засыпает,
   brain.json протухает, страница это видит (🔴) и честно сообщает, что мозг спит.
2. Перезапуск: GitHub Actions → «Restart GOD brain» → Run workflow
   (или `python brain/restart_brain.py` локально).
3. Первый ответ после старта ~2-5 мин (скачивание и загрузка GGUF в RAM).

## Локальная самопроверка ядра (Windows, крошечная модель)

    cd brain && mkdir -p _localtest
    HF_TOKEN=$(cat ../.agent/hf_token) GOD_LOCAL_TEST=1 \
      GOD_STATUS_FILE=brain_localtest.json GOD_WORK="$(pwd)/_localtest" python kernel.py

Пишет статус в тестовый файл того же датасета, туннель настоящий.

## Режим TPU VM (основной с 2026-12-22)

Нативный инференс на TPU-чипах через `torch_xla` забракован (нет KV-cache →
генерация минутная), поэтому TPU VM используется как мощный CPU-хост (96 vCPU,
~370 ГБ RAM): `llama.cpp` (`bin-ubuntu-x64`, 48 физических потоков) крутит
`DictaLM-3.0-Nemotron-12B-Instruct-Q5_K_M.gguf` со скоростью ~10-20 ток/с в
отдельной от T4x2 очереди планировщика Kaggle.

## Резервный мозг на раннере GitHub Actions (маркер `brain/RUNNER_BRAIN`)

Пока в репо лежит маркер `brain/RUNNER_BRAIN`, workflow «Auto-heal GOD brain»
(расписание каждые 6 ч или ручной Run workflow: Actions → Auto-heal GOD brain →
Run workflow) вместо перезапуска Kaggle-ядра поднимает мозг прямо на раннере
(ubuntu-latest: 4 vCPU / 16 ГБ RAM / ~14 ГБ диска; публичное репо — бесплатно):

- `brain/runner_brain.py` переиспользует функции `kernel.py`: llama.cpp CPU-сборка
  ubuntu-x64, тот же GGUF DictaLM 12B Q5_K_M, llama-server на `GOD_THREADS`,
  cloudflared-туннель, самопроверка через туннель, пульс в HF с `accel: github-cpu`;
- бюджет сессии — до следующего слота расписания (00/06/12/18 UTC) минус 5 мин,
  максимум 340 мин (лимит job'а 6 ч): в конце пульс переводится в
  `phase:"starting"` (жёлтый «стартую» на странице), следующий запуск расписания
  подхватывает эстафету;
- если пульс перехватил другой мозг (ожил Kaggle TPU VM) — раннер уступает и
  выходит, не трогая чужой пульс;
- ручная кнопка «Restart GOD brain» и локальный `restart_brain.bat` работают как
  раньше (перезапуск Kaggle-ядра).

Удалить `brain/RUNNER_BRAIN` — вернуть единственный мозг на Kaggle TPU.
