#!/usr/bin/env python3
"""Оркестратор стенда "устойчивость бэкенда под конкурентной нагрузкой".

Режимы:
  smoke       Поднимает backend, проверяет /api/health, /docs, /docs-json,
              создаёт и удаляет одну тестовую доску, отдельно измеряет
              задержку первого GET /api/health после старта контейнера
              (холодный пул: первое TLS-соединение к Aiven) против пяти
              последующих "тёплых" GET /api/health — одна и та же операция.
  aa          A/A-тест: один и тот же конфиг (aa_test в experiment.yaml)
              гоняется repetitions раз подряд, в случайном порядке —
              оценка "шума" стенда перед основным экспериментом.
  experiment  Основной факторный эксперимент: все комбинации factors x
              repetitions из experiment.yaml, порядок рандомизирован.

Каждый прогон: пересоздаёт контейнер backend (чистое состояние пула),
ждёт /api/health, создаёт доску(и) под нужный target, гоняет k6
(прогрев, затем измеряемый прогон с --summary-export), пишет манифест
(git commit, образы, параметры, сид, порядковый номер в серии, время,
характеристики машины) и сам summary в results/raw/ (A/A — в
results/raw_aa/), затем удаляет созданные доски.

Использование (из корня репозитория, после `pip install -r runner/requirements.txt`):
  python runner/run_experiment.py --mode smoke
  python runner/run_experiment.py --mode aa
  python runner/run_experiment.py --mode experiment
"""
from __future__ import annotations

import argparse
import itertools
import json
import os
import platform
import random
import re
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "results"  # смонтирован в контейнер k6 как /results
BASE_URL = "http://localhost:3000/api"


def sh(*args: str, check: bool = True) -> str:
    result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True)
    if check and result.returncode != 0:
        raise RuntimeError(f"command failed: {' '.join(args)}\n--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}")
    return result.stdout.strip()


def docker_compose(*args: str, check: bool = True) -> str:
    return sh("docker", "compose", *args, check=check)


def timed_get(url: str, timeout_s: float = 10.0) -> tuple[int, float]:
    """GET url; returns (status code, latency in ms)."""
    t0 = time.monotonic()
    r = requests.get(url, timeout=timeout_s)
    return r.status_code, (time.monotonic() - t0) * 1000


def wait_healthy(timeout_s: float = 60.0) -> dict:
    """Polls /api/health until the first 200.

    Пул pg подключается лениво (src/database/pool.ts), а /api/health делает
    SELECT 1 — поэтому сразу после пересоздания контейнера первый успешный
    ответ /api/health включает открытие первого TLS-соединения к Aiven.
    Возвращает время от начала опроса до этого ответа, задержку самого этого
    запроса и число попыток. Ответы не-200 до него (например, 503, пока база
    недоступна) означают, что соединение могло открыться раньше, и холодный
    замер тогда не "чистый" — это видно по полю non_200_statuses.
    """
    start = time.monotonic()
    attempts = 0
    non_200: list[int] = []
    while time.monotonic() - start < timeout_s:
        attempts += 1
        try:
            status, latency_ms = timed_get(f"{BASE_URL}/health")
        except requests.RequestException:
            time.sleep(0.5)  # контейнер ещё не слушает порт
            continue
        if status == 200:
            return {
                "elapsed_s": time.monotonic() - start,
                "first_ok_ms": latency_ms,
                "attempts": attempts,
                "non_200_statuses": non_200,
            }
        non_200.append(status)
        time.sleep(0.5)
    raise TimeoutError(f"backend did not become healthy within {timeout_s}s")


def create_board(title: str) -> dict:
    # подготовка данных не входит в замер: допускаем медленный первый запрос
    # к внешней БД (TLS, новые соединения) и несколько повторов
    last_error: Exception | None = None
    for attempt in range(1, 6):
        try:
            r = requests.post(f"{BASE_URL}/boards", json={"title": title, "description": "stand run"}, timeout=30)
            r.raise_for_status()
            return r.json()
        except requests.RequestException as exc:
            last_error = exc
            print(f"create_board attempt {attempt}/5 failed: {exc}")
            time.sleep(3)
    raise RuntimeError(f"create_board failed after 5 attempts: {last_error}")


def todo_list_id(board: dict) -> str:
    lists = sorted(board["lists"], key=lambda item: item["position"])
    return lists[0]["id"]


def delete_board(board_id: str) -> None:
    try:
        requests.delete(f"{BASE_URL}/boards/{board_id}", timeout=10)
    except requests.RequestException:
        pass  # best-effort cleanup — a stray board is harmless for the next run


def setup_boards(target: str, concurrency: int, run_id: str) -> tuple[list[str], list[str]]:
    """Returns (list_ids_for_k6, board_ids_to_clean_up_afterwards)."""
    if target == "same_board":
        board = create_board(f"stand-{run_id}")
        return [todo_list_id(board)], [board["id"]]
    if target == "different_boards":
        boards = [create_board(f"stand-{run_id}-{i}") for i in range(concurrency)]
        return [todo_list_id(b) for b in boards], [b["id"] for b in boards]
    raise ValueError(f"unknown target: {target}")


def run_k6(list_ids: list[str], concurrency: int, duration_s: int, timeout_ms: int,
           summary_path: str | None) -> None:
    """Runs k6 in its container; summary_path is relative to results/, e.g. 'raw/<run>_summary.json'."""
    env = {
        "BASE_URL": "http://backend:3000/api",
        "LIST_IDS": json.dumps(list_ids),
        "CONCURRENCY": str(concurrency),
        "DURATION": f"{duration_s}s",
        "REQUEST_TIMEOUT": f"{timeout_ms}ms",
    }
    env_args: list[str] = []
    for key, value in env.items():
        env_args += ["-e", f"{key}={value}"]
    k6_args = ["run"]
    if summary_path is not None:
        k6_args.append(f"--summary-export=/results/{summary_path}")
    k6_args.append("/scripts/scenario.js")
    # Образ grafana/k6 работает от пользователя k6 (uid 12345), а results/ на
    # Linux-хосте принадлежит текущему пользователю — без --user k6 не сможет
    # записать summary в смонтированный каталог.
    user_args = ["--user", f"{os.getuid()}:{os.getgid()}"] if hasattr(os, "getuid") else []
    docker_compose("--profile", "run", "run", "--rm", *user_args, *env_args, "k6", *k6_args)


def tool_version(*args: str) -> str | None:
    """Version string of a host tool, or None if the tool is missing."""
    try:
        return sh(*args, check=False) or None
    except OSError:
        return None


def total_ram_gb() -> float | None:
    """Physical RAM of the host in GiB (Linux/macOS); None where os.sysconf is unavailable."""
    try:
        return round(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30, 1)
    except (AttributeError, ValueError, OSError):
        return None


def manifest(run_id: str, params: dict, rep: int, seed: int, order: int) -> dict:
    return {
        "run_id": run_id,
        "params": params,
        "repetition": rep,
        "order_in_series": order,  # порядковый номер прогона в серии (после рандомизации)
        "seed": seed,
        "git_commit": sh("git", "rev-parse", "HEAD", check=False),
        "git_dirty": bool(sh("git", "status", "--porcelain", check=False)),
        "images": docker_compose("images", "--format", "json", check=False),
        "host": {
            "os": platform.platform(),
            "cpu_count": os.cpu_count(),
            "machine": platform.machine(),
            "ram_gb": total_ram_gb(),
        },
        "versions": {
            "python": platform.python_version(),
            "node": tool_version("node", "--version"),
            "docker": tool_version("docker", "version", "--format", "{{.Server.Version}}"),
            "docker_compose": tool_version("docker", "compose", "version", "--short"),
        },
        "started_at": datetime.now(timezone.utc).isoformat(),
    }


def execute_run(cfg: dict, params: dict, rep: int, out_dir: Path, order: int) -> None:
    run_id = f"{params['target']}_c{params['concurrency']}_r{rep}_{uuid.uuid4().hex[:6]}"
    print(f"=== {run_id} ===")

    docker_compose("up", "-d", "--force-recreate", "backend")
    wait_healthy()

    list_ids, board_ids = setup_boards(params["target"], params["concurrency"], run_id)
    try:
        # Прогрев: отдельный прогон k6, результат не анализируется —
        # поглощает "холодный старт" пула/TLS-соединения к Aiven.
        run_k6(list_ids, params["concurrency"], cfg["warmup_seconds"], cfg["request_timeout_ms"], None)

        # summary кладётся в тот же каталог, что и манифест (raw/ или raw_aa/)
        summary_path = f"{out_dir.relative_to(RESULTS).as_posix()}/{run_id}_summary.json"
        run_k6(list_ids, params["concurrency"], cfg["duration_seconds"], cfg["request_timeout_ms"], summary_path)

        meta = manifest(run_id, params, rep, cfg["seed"], order)
        (out_dir / f"{run_id}.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    finally:
        save_backend_log(out_dir, run_id)
        for board_id in board_ids:
            delete_board(board_id)


def save_backend_log(out_dir: Path, run_id: str) -> None:
    """Лог бэкенда за прогон (контейнер пересоздаётся перед каждым прогоном).

    Нужен, чтобы разбирать сбои соединения с БД (503/таймауты) постфактум.
    Строки URI подключения на всякий случай маскируются.
    """
    try:
        log = docker_compose("logs", "--no-color", "--no-log-prefix", "backend", check=False)
        log = re.sub(r"postgres(?:ql)?://\S+", "postgres://<hidden>", log)
        (out_dir / f"{run_id}_backend.log").write_text(log + "\n", encoding="utf-8")
    except Exception as exc:  # лог вспомогателен, прогон из-за него не падает
        print(f"backend log not saved: {exc}")


def progress_line(prefix: str, i: int, n: int, t0: float) -> str:
    """[A/A 5/20] 12:34:56, прошло 05:10, осталось ~15:30 (оценка по среднему прогону)."""
    elapsed = time.monotonic() - t0
    eta = elapsed / (i - 1) * (n - i + 1) if i > 1 else 0
    fmt = lambda sec: f"{int(sec // 60):02d}:{int(sec % 60):02d}"
    eta_part = f", осталось ~{fmt(eta)}" if i > 1 else ""
    return f"[{prefix}{i}/{n}] {datetime.now().strftime('%H:%M:%S')}, прошло {fmt(elapsed)}{eta_part}"


def build_plan(cfg: dict) -> list[dict]:
    factors = cfg["factors"]
    keys = list(factors.keys())
    plan = [
        {**dict(zip(keys, combo)), "rep": rep}
        for combo in itertools.product(*factors.values())
        for rep in range(cfg["repetitions"])
    ]
    if cfg["randomize_order"]:
        random.Random(cfg["seed"]).shuffle(plan)
    return plan


def mode_experiment(cfg: dict) -> None:
    docker_compose("build", "backend")
    out_dir = RESULTS / "raw"
    out_dir.mkdir(parents=True, exist_ok=True)
    plan = build_plan(cfg)
    t0 = time.monotonic()
    for i, p in enumerate(plan, 1):
        rep = p.pop("rep")
        print(progress_line("", i, len(plan), t0))
        execute_run(cfg, p, rep, out_dir, i)


def mode_aa(cfg: dict) -> None:
    docker_compose("build", "backend")
    aa = cfg["aa_test"]
    out_dir = RESULTS / "raw_aa"
    out_dir.mkdir(parents=True, exist_ok=True)
    params = {"target": aa["target"], "concurrency": aa["concurrency"]}
    order = list(range(aa["repetitions"]))
    random.Random(cfg["seed"]).shuffle(order)
    t0 = time.monotonic()
    for i, rep in enumerate(order, 1):
        print(progress_line("A/A ", i, len(order), t0))
        execute_run(cfg, params, rep, out_dir, i)


def mode_smoke(cfg: dict) -> None:
    docker_compose("build", "backend")
    docker_compose("up", "-d", "--force-recreate", "backend")

    # Холодный vs тёплый запрос — одна и та же операция (GET /api/health,
    # внутри SELECT 1). Холодный — первый успешный ответ после пересоздания
    # контейнера: в него входит открытие TLS-соединения пула к Aiven.
    # Тёплые — пять следующих подряд, через уже открытое соединение.
    # Побочное наблюдение для угроз валидности (п. 5.6): Aiven free/trial
    # может ощутимо медленнее отвечать на первое соединение.
    health = wait_healthy()
    cold_ms = health["first_ok_ms"]
    warm_ms = [timed_get(f"{BASE_URL}/health")[1] for _ in range(5)]
    clean = not health["non_200_statuses"]
    print(f"backend healthy {health['elapsed_s']:.2f}s after container start "
          f"({health['attempts']} attempts)")
    print(f"cold GET /api/health: {cold_ms:.0f} ms" + ("" if clean else
          f"  [не чистый замер: до него были ответы {health['non_200_statuses']}]"))
    print(f"warm GET /api/health (5x): {[round(t) for t in warm_ms]} ms, "
          f"cold/median(warm) = {cold_ms / sorted(warm_ms)[2]:.1f}x")

    checks = [
        ("docs", "http://localhost:3000/docs"),
        ("docs-json", "http://localhost:3000/docs-json"),
    ]
    for name, url in checks:
        status, _ = timed_get(url)
        print(f"{name}: {status}")
        assert status == 200, f"{name} did not return 200"

    # Функциональная проверка пути записи (без замера времени): доска
    # создаётся и удаляется — значит, миграции применены и запись в Aiven работает.
    board = create_board("smoke-test")
    r = requests.delete(f"{BASE_URL}/boards/{board['id']}", timeout=10)
    print(f"create board: OK, delete board: {r.status_code}")
    assert r.status_code == 204, "DELETE /boards/:id did not return 204"

    out_path = RESULTS / "smoke.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps({
        "container_start_to_healthy_s": health["elapsed_s"],
        "health_attempts": health["attempts"],
        "non_200_before_healthy": health["non_200_statuses"],
        "cold_health_ms": cold_ms,
        "warm_health_ms": warm_ms,
        "cold_measurement_clean": clean,
    }, indent=2), encoding="utf-8")
    print(f"smoke OK, written to {out_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["smoke", "aa", "experiment"], default="experiment")
    args = parser.parse_args()

    cfg = yaml.safe_load((ROOT / "configs" / "experiment.yaml").read_text(encoding="utf-8"))

    {"smoke": mode_smoke, "aa": mode_aa, "experiment": mode_experiment}[args.mode](cfg)


if __name__ == "__main__":
    main()
