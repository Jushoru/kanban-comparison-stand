#!/usr/bin/env python3
"""Анализ результатов стенда "устойчивость бэкенда под конкурентной нагрузкой".

Читает results/raw/*.json (манифесты) + results/raw/*_summary.json (k6),
строит results/processed/runs.csv, печатает сводную статистику по
(target, concurrency), сравнивает same_board vs different_boards на каждом
уровне concurrency (Mann-Whitney + δ Клиффа по p95 и по частоте ошибок) и
рисует графики в results/processed/.

Единица анализа — один прогон (run): p95 и доля ошибок ОДНОГО прогона —
одно наблюдение, n равно числу повторений, а не числу HTTP-запросов.

Использование:
  python analysis/analyze.py            # основной эксперимент (results/raw)
  python analysis/analyze.py --aa        # A/A-тест (results/raw_aa)
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from scipy import stats

ROOT = Path(__file__).resolve().parents[1]


def counter(metrics: dict, name: str) -> int:
    return int(metrics.get(name, {}).get("values", {}).get("count", 0))


def trend(metrics: dict, name: str, stat: str) -> float:
    return float(metrics.get(name, {}).get("values", {}).get(stat, float("nan")))


def load_runs(raw_dir: Path) -> pd.DataFrame:
    rows = []
    for manifest_path in sorted(raw_dir.glob("*.json")):
        if manifest_path.name.endswith("_summary.json"):
            continue
        meta = json.loads(manifest_path.read_text(encoding="utf-8"))
        summary_path = raw_dir / f"{meta['run_id']}_summary.json"
        if not summary_path.exists():
            print(f"WARN: нет summary для {meta['run_id']}, пропускаю")
            continue
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        metrics = summary.get("metrics", {})

        total = sum(counter(metrics, f"status_{s}") for s in ("2xx", "4xx", "5xx", "other"))
        err_5xx = counter(metrics, "status_5xx")
        err_4xx = counter(metrics, "status_4xx")

        rows.append({
            **meta["params"],
            "rep": meta["repetition"],
            "run_id": meta["run_id"],
            "p50_ms": trend(metrics, "http_req_duration", "med"),
            "p95_ms": trend(metrics, "http_req_duration", "p(95)"),
            "total_requests": total,
            "status_2xx": counter(metrics, "status_2xx"),
            "status_4xx": err_4xx,
            "status_5xx": err_5xx,
            "error_rate_5xx": err_5xx / total if total else float("nan"),
            "error_rate_any": (err_4xx + err_5xx) / total if total else float("nan"),
        })
    return pd.DataFrame(rows)


def cliffs_delta(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.sign(np.subtract.outer(a, b)).mean())


def bootstrap_ci(values: np.ndarray, stat_fn=np.median, confidence: float = 0.95) -> tuple[float, float]:
    if len(values) < 2 or np.all(values == values[0]):
        return (float("nan"), float("nan"))
    res = stats.bootstrap((values,), stat_fn, confidence_level=confidence, random_state=0)
    return float(res.confidence_interval.low), float(res.confidence_interval.high)


def summarize(df: pd.DataFrame) -> pd.DataFrame:
    def agg(group: pd.DataFrame) -> pd.Series:
        p95 = group["p95_ms"].to_numpy()
        lo, hi = bootstrap_ci(p95)
        return pd.Series({
            "n": len(group),
            "p95_median_ms": float(np.median(p95)),
            "p95_iqr_ms": float(np.quantile(p95, 0.75) - np.quantile(p95, 0.25)),
            "p95_ci_low": lo,
            "p95_ci_high": hi,
            "error_rate_5xx_mean": float(group["error_rate_5xx"].mean()),
            "error_rate_any_mean": float(group["error_rate_any"].mean()),
        })
    return df.groupby(["target", "concurrency"]).apply(agg, include_groups=False)


def compare_targets(df: pd.DataFrame) -> None:
    print("\n--- same_board vs different_boards по уровням concurrency ---")
    for concurrency, g in df.groupby("concurrency"):
        a = g.query("target == 'same_board'")["p95_ms"].to_numpy()
        b = g.query("target == 'different_boards'")["p95_ms"].to_numpy()
        if len(a) < 2 or len(b) < 2:
            print(f"concurrency={concurrency}: недостаточно повторений для сравнения")
            continue
        _, p_lat = stats.mannwhitneyu(a, b, alternative="two-sided")
        delta_lat = cliffs_delta(a, b)

        ea = g.query("target == 'same_board'")["error_rate_any"].to_numpy()
        eb = g.query("target == 'different_boards'")["error_rate_any"].to_numpy()
        _, p_err = stats.mannwhitneyu(ea, eb, alternative="two-sided")
        delta_err = cliffs_delta(ea, eb)

        print(f"concurrency={concurrency}: "
              f"p95 Mann-Whitney p={p_lat:.4f}, δ={delta_lat:+.2f}  |  "
              f"error_rate Mann-Whitney p={p_err:.4f}, δ={delta_err:+.2f}")


def plot(df: pd.DataFrame, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    df = df.copy()
    df["config"] = df["target"] + " / c=" + df["concurrency"].astype(str)

    targets = sorted(df["target"].unique())
    concurrencies = sorted(df["concurrency"].unique())
    order = [f"{t} / c={c}" for t in targets for c in concurrencies if f"{t} / c={c}" in set(df["config"])]

    def boxplot(column: str, ylabel: str, title: str, filename: str, scale: float = 1.0) -> None:
        fig, ax = plt.subplots(figsize=(10, 5))
        data = [df.loc[df["config"] == cfg, column].to_numpy() * scale for cfg in order]
        ax.boxplot(data, labels=order, showmeans=True)
        for i, d in enumerate(data, start=1):
            ax.scatter(np.full(len(d), i), d, alpha=0.5, s=12, color="black")
        ax.set_ylabel(ylabel)
        ax.set_title(title)
        plt.xticks(rotation=45, ha="right")
        fig.tight_layout()
        fig.savefig(out_dir / filename, dpi=150)
        plt.close(fig)

    boxplot("p95_ms", "p95 задержки, мс (1 точка = 1 прогон)", "p95 задержки по конфигурациям", "p95_boxplot.png")
    boxplot("error_rate_any", "доля ошибок 4xx+5xx, % за прогон", "Частота ошибок по конфигурациям",
            "error_rate_boxplot.png", scale=100.0)


def analyze_aa(raw_dir: Path) -> None:
    df = load_runs(raw_dir)
    if df.empty:
        print(f"A/A: нет данных в {raw_dir}")
        return
    df = df.sample(frac=1, random_state=0).reset_index(drop=True)
    half = len(df) // 2
    group_a, group_b = df.iloc[:half], df.iloc[half:]

    _, p_lat = stats.mannwhitneyu(group_a["p95_ms"], group_b["p95_ms"], alternative="two-sided")
    delta_lat = cliffs_delta(group_a["p95_ms"].to_numpy(), group_b["p95_ms"].to_numpy())

    print(f"A/A-тест (n={len(df)}, случайное разбиение на 2 группы по {half}):")
    print(f"  p95: Mann-Whitney p={p_lat:.4f}, δ={delta_lat:+.2f} "
          "(ожидаем p не значимо и |δ| малый — это и есть 'шум стенда')")
    print(f"  error_rate_any: группа A mean={group_a['error_rate_any'].mean():.4f}, "
          f"группа B mean={group_b['error_rate_any'].mean():.4f}")
    print(f"  p95 по всем {len(df)} прогонам: медиана={df['p95_ms'].median():.1f} мс, "
          f"IQR={df['p95_ms'].quantile(.75) - df['p95_ms'].quantile(.25):.1f} мс — это и есть шум стенда "
          "в абсолютных числах: эффект меньше него статистически не обнаружить.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw-dir", default="results/raw")
    parser.add_argument("--aa", action="store_true", help="анализировать results/raw_aa вместо основного эксперимента")
    args = parser.parse_args()

    if args.aa:
        analyze_aa(ROOT / "results" / "raw_aa")
        return

    raw_dir = ROOT / args.raw_dir
    df = load_runs(raw_dir)
    if df.empty:
        print(f"Нет данных в {raw_dir}")
        return

    processed_dir = ROOT / "results" / "processed"
    processed_dir.mkdir(parents=True, exist_ok=True)
    df.to_csv(processed_dir / "runs.csv", index=False)

    print(summarize(df).to_string())
    compare_targets(df)
    plot(df, processed_dir)
    print(f"\nCSV: {processed_dir / 'runs.csv'}")
    print(f"Графики: {processed_dir / 'p95_boxplot.png'}, {processed_dir / 'error_rate_boxplot.png'}")


if __name__ == "__main__":
    main()
