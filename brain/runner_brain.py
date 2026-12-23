#!/usr/bin/env python3
"""Резервный мозг GOD на раннере GitHub Actions (CPU, 4 vCPU / 16 ГБ RAM).

Включается маркером brain/RUNNER_BRAIN: пока маркер лежит в репо, workflow
«Auto-heal GOD brain» (расписание каждые 6 ч или ручной Run workflow) вместо
перезапуска Kaggle-ядра поднимает мозг прямо на раннере:

  - llama.cpp CPU-сборка (ubuntu-x64) + тот же GGUF DictaLM 12B Q5_K_M;
  - llama-server на всех vCPU раннера (GOD_THREADS), контекст как на Kaggle;
  - cloudflared quick tunnel + пульс в HF (accel: github-cpu);
  - бюджет сессии — до следующего слота расписания (00/06/12/18 UTC) минус
    5 мин, но не больше 340 мин (лимит job'а 6 ч); под конец публикует
    phase:"starting" (жёлтый «стартую» на странице) и выходит — следующий
    запуск расписания подхватывает эстафету;
  - если пульс перехватил другой мозг (ожил Kaggle TPU VM) — молча уступает,
    не трогая чужой пульс.

Удалить brain/RUNNER_BRAIN — вернуть единственный мозг на Kaggle TPU.
"""
import json, os, re, shutil, subprocess, sys, tarfile, time, urllib.parse, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kernel as k

ACCEL = "github-cpu"
BUDGET_MAX_MIN = 340      # 5 ч 40 мин: запас 20 мин до жёсткого лимита job'а (6 ч)
HEARTBEAT_S = 300         # пульс каждые 5 мин (страница считает мозг живым < 60 мин)
CRON_HOURS_UTC = (0, 6, 12, 18)   # .github/workflows/auto-heal.yml: cron '0 */6 * * *'
STATUS_URL = "https://huggingface.co/datasets/arabyan/god-brain-status/resolve/main/brain.json"


def log(*a):
    print(*a, flush=True)


def current_pulse():
    try:
        req = urllib.request.Request(STATUS_URL, headers={"User-Agent": "god-brain-runner"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    except Exception as e:
        log("пульс не прочитан:", repr(e))
        return None


def budget_minutes():
    """Минут работы до следующего слота расписания (минус 5 мин запаса), не больше 340.
    Так эстафета ложится ровно в cron: сессия заканчивается прямо перед следующим запуском."""
    now = time.time()
    g = time.gmtime(now)
    minutes = None
    for h in CRON_HOURS_UTC:
        if (h, 0) > (g.tm_hour, g.tm_min):
            minutes = (h - g.tm_hour) * 60 - g.tm_min - g.tm_sec / 60.0
            break
    if minutes is None:
        minutes = (24 - g.tm_hour) * 60 - g.tm_min - g.tm_sec / 60.0
    if minutes <= 25:            # слот почти наступил — работаем полный цикл, а тот запуск пропустит живой пульс
        return BUDGET_MAX_MIN
    return min(BUDGET_MAX_MIN, int(minutes - 5))


def ensure_hf():
    try:
        import huggingface_hub  # noqa: F401
    except ImportError:
        log("нет huggingface_hub — ставлю (pip, ~10 с)...")
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "huggingface_hub"], check=True)


def free_disk():
    """На ubuntu-раннере всего ~14 ГБ диска — сносим ненужные SDK образа (приёмы из доков Actions)."""
    try:
        os.system("sudo rm -rf /usr/share/dotnet /opt/ghc /usr/local/lib/android /usr/local/share/boost "
                  "/opt/hostedtoolcache/CodeQL >/dev/null 2>&1")
        base = k.DL_BASE if os.path.isdir(k.DL_BASE) else "/"
        st = shutil.disk_usage(base)
        log("диск: свободно %.1f ГБ" % (st.free / 1e9))
    except Exception as e:
        log("очистка диска не удалась:", repr(e))


def dispatch_next():
    """Self-relay (эстафета без cron): дёргаем workflow_dispatch keeper-workflow через
    GitHub API. Новый запуск встаёт в concurrency-группу god-brain-runner как pending и
    стартует сразу после конца текущего job'а — cron GitHub на этом репо опаздывает на
    часы, на него не полагаемся (он остаётся подстраховкой на случай краха джоба).
    Нужен GH_TOKEN = github.token с правом actions: write (см. brain-keeper.yml/auto-heal.yml)."""
    tok = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY", "vasiliad/GOD")
    if not tok:
        log("GH_TOKEN нет — self-relay пропущен (подстрахует cron keeper)")
        return
    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/actions/workflows/brain-keeper.yml/dispatches",
            data=json.dumps({"ref": "master"}).encode(),
            headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json",
                     "Content-Type": "application/json", "User-Agent": "god-brain-runner"})
        with urllib.request.urlopen(req, timeout=30) as r:
            log("self-relay: следующий keeper-запуск поставлен (HTTP %d)" % r.status)
    except Exception as e:
        log("self-relay не удался (подстрахует cron keeper):", repr(e))


def doh_resolve(host):
    """IPv4 хоста через DNS-over-HTTPS: системный резолвер раннера ловит отрицательный кэш
    свежего trycloudflare-хоста и минутами отдаёт gaierror (Name or service not known)."""
    for base in ("https://cloudflare-dns.com/dns-query", "https://dns.google/resolve"):
        try:
            req = urllib.request.Request(base + "?name=" + urllib.parse.quote(str(host)) + "&type=A",
                                         headers={"Accept": "application/dns-json",
                                                  "User-Agent": "god-brain-runner"})
            j = json.loads(urllib.request.urlopen(req, timeout=15).read())
            ips = [a["data"] for a in j.get("Answer", []) if a.get("type") == 1]
            if ips:
                return ips[0]
        except Exception as e:
            log("DoH %s: %r" % (base, e))
    return None


def tunnel_healthy(url):
    try:
        with urllib.request.urlopen(url + "/health", timeout=20) as r:
            return r.status == 200
    except Exception as e:
        if "gaierror" in repr(e) or "Name or service" in repr(e) or "Temporary failure" in repr(e):
            try:
                host = urllib.parse.urlparse(url).hostname
                ip = doh_resolve(host)
                if ip:
                    out = subprocess.run(["curl", "-s", "--max-time", "20", "--resolve", "%s:443:%s" % (host, ip),
                                          url + "/health"], capture_output=True, text=True, timeout=25)
                    return out.returncode == 0 and '"ok"' in out.stdout.replace(" ", "")
            except Exception:
                pass
        return False


def setup_model_patient():
    """k.setup_model + ретраи и защита от полуфайла: HF отдал 504 Gateway Time-out на середине
    8.76 ГБ (запуск 12:14 UTC), а kernel.download пишет прямо в целевой путь — повтор после
    обрыва увидел бы «файл уже есть». Качаем в *.part, 4 попытки, переименование после успеха."""
    os.makedirs(k.MDL_DIR, exist_ok=True)
    paths = []
    for fn in k.MODEL_FILES:
        url = f"https://huggingface.co/{k.MODEL_REPO}/resolve/main/{urllib.parse.quote(fn)}"
        p = os.path.join(k.MDL_DIR, fn)
        if not (os.path.exists(p) and os.path.getsize(p) > 0):
            part = p + ".part"
            last = None
            for attempt in range(4):
                try:
                    if os.path.exists(part):
                        os.remove(part)
                    k.download(url, part)
                    os.replace(part, p)
                    last = None
                    break
                except Exception as e:
                    last = e
                    log("модель: попытка %d/4 не удалась: %r" % (attempt + 1, e))
                    time.sleep(10)
            if last is not None:
                raise last
        paths.append(p)
    return paths[0]


def self_test_doh(url):
    """Самопроверка через туннель в обход системного DNS раннера: IP из DoH, curl --resolve
    сохраняет SNI и проверку сертификата. Возвращает ответ модели."""
    host = urllib.parse.urlparse(url).hostname
    ip = doh_resolve(host)
    if not ip:
        raise RuntimeError("DoH не зарезолвил " + str(host))
    body = json.dumps({"messages": [{"role": "user", "content": "Say OK"}],
                       "max_tokens": 20, "temperature": 0.1})
    cmd = ["curl", "-s", "--max-time", "300", "--resolve", "%s:443:%s" % (host, ip),
           "-H", "Content-Type: application/json",
           "-H", "Authorization: Bearer " + k.API_KEY,
           "-H", "Origin: https://vasiliad.github.io",
           "-d", body, url + "/v1/chat/completions"]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=320)
    if out.returncode != 0:
        raise RuntimeError("curl self-test rc=%d: %s" % (out.returncode, (out.stderr or out.stdout)[:200]))
    j = json.loads(out.stdout)
    content = j["choices"][0]["message"]["content"]
    if not content:
        raise RuntimeError("пустой ответ модели")
    log("DoH self-test ответ:", str(content)[:80], "| через", ip)
    return content


def self_test_patient(url):
    """kernel.self_test (8 попыток ≈ 75 с) до 4 кругов; при DNS-ошибке (gaierror —
    отрицательный кэш резолвера раннера на свежий trycloudflare-хост) — сразу
    самопроверка в обход DNS через DoH + curl --resolve (self_test_doh)."""
    last = None
    for n in range(4):
        try:
            return k.self_test(url)
        except Exception as e:
            last = e
            log("самопроверка: круг %d/4 не прошёл: %r" % (n + 1, e))
            if "gaierror" in repr(e) or "Name or service" in repr(e):
                try:
                    return self_test_doh(url)
                except Exception as e2:
                    last = e2
                    log("самопроверка через DoH не прошла: %r" % (e2,))
            time.sleep(15)
    raise RuntimeError("самопроверка не прошла за 4 круга: " + repr(last))


def latest_llamacpp_no_api():
    """Тег дневной сборки llama.cpp без api.github.com: на раннере общий IP и анонимный
    лимит API исчерпан (403 rate limit exceeded — проверено на первом запуске).
    Теги bNNNNN берём из Atom-ленты релизов GitHub; у самых свежих ассеты могут ещё
    не собраться — проверяем HEAD'ом и берём первый готовый."""
    req = urllib.request.Request("https://github.com/ggml-org/llama.cpp/releases.atom",
                                 headers={"User-Agent": "god-brain-runner"})
    feed = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")
    for tag in re.findall(r"releases/tag/(b\d+)", feed):
        url = f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/llama-{tag}-bin-ubuntu-x64.tar.gz"
        try:
            h = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "god-brain-runner"})
            with urllib.request.urlopen(h, timeout=30) as r:
                if r.status == 200:
                    return tag, url
        except Exception:
            continue
    raise RuntimeError("не нашли ассет llama.cpp ubuntu-x64 в ленте релизов")


def setup_llamacpp():
    tag, url = latest_llamacpp_no_api()
    log("llama.cpp build:", tag, "| ускоритель: CPU-раннер (без NVIDIA)")
    os.makedirs(k.BIN_DIR, exist_ok=True)
    dest = os.path.join(k.BIN_DIR, "llama_dist")
    k.download(url, dest + ".tar.gz")
    with tarfile.open(dest + ".tar.gz") as t:
        t.extractall(dest)
    for root, _, files in os.walk(dest):
        if "llama-server" in files:
            p = os.path.join(root, "llama-server")
            os.chmod(p, 0o755)
            return p
    raise RuntimeError("llama-server не найден в сборке")


def main():
    os.environ.setdefault("GOD_THREADS", str(os.cpu_count() or 4))
    log("=== GOD brain: резервный мозг на раннере GitHub Actions ===")
    log("vCPU:", os.cpu_count(), "| GOD_THREADS:", os.environ["GOD_THREADS"],
        "| HF_TOKEN:", "есть" if k.HF_TOKEN and not str(k.HF_TOKEN).startswith("__") else "НЕТ")

    p = current_pulse() or {}
    # Свежесть 10 мин (heartbeat каждые 5 мин, порог одинаков с Check brain health в
    # brain-keeper.yml): живой пульс → выходим; протухший (мозг упал) → поднимаем заново.
    if p.get("ok") and time.time() - (p.get("ts") or 0) < 600:
        log("мозг уже жив по пульсу (accel=%s) — резервный раннер не нужен" % p.get("accel"))
        return 0

    t0 = time.time()
    budget = budget_minutes()
    log("бюджет сессии: %d мин" % budget)
    ensure_hf()
    free_disk()
    try:
        k.publish({"ok": False, "phase": "starting", "url": None, "key": k.API_KEY,
                   "model": k.MODEL_REPO, "accel": ACCEL, "error": None})
    except Exception as e:
        log("пульс starting не опубликован:", repr(e))
        return 1
    last_pub = time.time()
    try:
        exe = setup_llamacpp()
        model_path = setup_model_patient()
        srv = k.start_server(exe, model_path)
        url = k.start_tunnel()
        self_test_patient(url)
    except Exception as e:
        log("ОШИБКА запуска:", repr(e))
        try:
            k.publish({"ok": False, "phase": "error", "url": None, "key": k.API_KEY,
                       "model": k.MODEL_REPO, "accel": ACCEL, "error": repr(e)})
        except Exception:
            pass
        dispatch_next()   # быстрый повтор: следующий keeper-запуск встанет pending и стартует сразу
        return 1

    status = {"ok": True, "url": url, "key": k.API_KEY, "model": k.MODEL_REPO,
              "accel": ACCEL, "model_files": k.MODEL_FILES, "error": None}
    k.publish(status)
    last_pub = time.time()
    log("ГОТОВО: мозг онлайн на раннере -> %s | старт за %.0f с" % (url, last_pub - t0))

    while time.time() - t0 < budget * 60:
        time.sleep(60)
        # 1) эстафету перехватил другой мозг (ожил Kaggle TPU) — уходим, чужой пульс не трогаем
        p = current_pulse()
        if p and p.get("url") != url and (p.get("ts") or 0) > last_pub + 1 \
                and (p.get("ok") or p.get("phase") == "starting"):
            log("пульс перехватил другой мозг (accel=%s) — уступаю, пульс не трогаю" % p.get("accel"))
            return 0
        # 2) плановый пульс + самолечение сервера/туннеля
        if time.time() - last_pub < HEARTBEAT_S:
            continue
        alive = k.server_alive()
        if alive and not tunnel_healthy(url):
            log("туннель мёртв снаружи — перезапускаю cloudflared")
            try:
                url = k.start_tunnel()
                self_test_patient(url)
                status = dict(status, url=url)
            except Exception as e:
                log("переподнять туннель не удалось:", repr(e))
        try:
            k.publish(dict(status, ok=alive))
            last_pub = time.time()
        except Exception as e:
            log("пульс не опубликован:", repr(e))
        if not alive:
            log("llama-server не отвечает — перезапускаю")
            try:
                srv.kill()
            except Exception:
                pass
            try:
                srv = k.start_server(exe, model_path)
                k.publish(dict(status, ok=True))
                last_pub = time.time()
            except Exception as e:
                log("llama-server не поднялся заново:", repr(e))

    try:
        k.publish({"ok": False, "phase": "starting", "url": None, "key": k.API_KEY,
                   "model": k.MODEL_REPO, "accel": ACCEL, "error": None})
    except Exception as e:
        log("финальный starting не опубликован:", repr(e))
    log("бюджет исчерпан — сессия завершена, передаю эстафету через self-relay")
    dispatch_next()
    return 0


if __name__ == "__main__":
    sys.exit(main())
