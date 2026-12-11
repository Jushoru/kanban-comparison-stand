#!/usr/bin/env python3
"""Анализ результатов стенда "устойчивость бэкенда под конкурентной нагрузкой".

Читает results/raw/*.json (манифесты) + results/raw/*_summary.json (k6),
строит results/processed/runs.csv, печатает сводную статистику по
(target, concurrency), сравнивает same_board vs different_boards на каждом
уровне concurrency (Mann-Whitney + δ Клиффа по p95 и по частоте ошибок),
проверяет дрейф p95 по порядку прогонов (Спирмен, п. 5.5 ПР3) и рисует
графики в results/processed/.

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


def metric_values(metrics: dict, name: str) -> dict:
    """Values of one k6 metric.

    `k6 run --summary-export` (его использует раннер) пишет значения метрики
    плоско: {"count": 10, "rate": 0.3} или {"med": ..., "p(95)": ...}. Формат
    handleSummary() вкладывает их в "values" — поддерживаются оба.
    Метрика, в которую за прогон не было ни одной записи (например, status_5xx
    без ошибок), в summary отсутствует — это ноль, а не пропуск.
    """
    metric = metrics.get(name, {})
    return metric.get("values", metric)


def counter(metrics: dict, name: str) -> int:
    return int(metric_values(metrics, name).get("count", 0))


def trend(metrics: dict, name: str, stat: str) -> float:
    return float(metric_values(metrics, name).get(stat, float("nan")))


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
            "started_at": meta.get("started_at"),
            "order_in_series": meta.get("order_in_series"),
            "p50_ms": trend(metrics, "http_req_duration", "med"),
            "p95_ms": trend(metrics, "http_req_duration", "p(95)"),
            "min_ms": trend(metrics, "http_req_duration", "min"),
            "rps": trend(metrics, "http_reqs", "rate"),
            "total_requests": total,
            "status_2xx": counter(metrics, "status_2xx"),
            "status_4xx": err_4xx,
            "status_5xx": err_5xx,
            "status_other": counter(metrics, "status_other"),
            "error_rate_5xx": err_5xx / total if total else float("nan"),
            "error_rate_any": (err_4xx + err_5xx) / total if total else float("nan"),
        })
    df = pd.DataFrame(rows)
    if not df.empty:
        # Ось времени для проверки дрейфа: номер прогона по фактическому
        # времени запуска. Если серия перезапускалась, прогоны обеих попыток
        # выстраиваются в один общий порядок.
        # format="ISO8601": isoformat() опускает микросекунды, когда они равны нулю
        df["run_order"] = (pd.to_datetime(df["started_at"], utc=True, format="ISO8601")
                           .rank(method="first").astype(int))
    return df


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
            "rps_median": float(group["rps"].median()),
            "requests": int(group["total_requests"].sum()),
            "n_5xx": int(group["status_5xx"].sum()),
            "n_timeout": int(group["status_other"].sum()),
            "runs_with_5xx": int((group["status_5xx"] > 0).sum()),
        })
    return df.groupby(["target", "concurrency"]).apply(agg, include_groups=False)


def compare_targets(df: pd.DataFrame) -> None:
    print("\n--- same_board vs different_boards по уровням concurrency ---")
    rows = []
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
        if np.all(ea == ea[0]) and np.all(eb == ea[0]):
            # Тест не определён (нулевая дисперсия) — например, ошибок нет ни в одном прогоне.
            err_text = f"error_rate одинакова во всех прогонах обеих групп ({ea[0]:.4f}) — различий нет"
        else:
            _, p_err = stats.mannwhitneyu(ea, eb, alternative="two-sided")
            err_text = f"error_rate Mann-Whitney p={p_err:.4f}, δ={cliffs_delta(ea, eb):+.2f}"
        rows.append((concurrency, p_lat, delta_lat, err_text))

    # Поправка Холма по четырём сравнениям p95 (по одному на уровень concurrency).
    adjusted = holm([r[1] for r in rows])
    for (concurrency, p_lat, delta_lat, err_text), p_holm in zip(rows, adjusted):
        print(f"concurrency={concurrency}: "
              f"p95 Mann-Whitney p={p_lat:.4f} (Холм: {p_holm:.4f}), δ={delta_lat:+.2f}  |  {err_text}")


def spearman(x, y) -> tuple[float, float]:
    """Spearman ρ and two-sided p; NaN when undefined (n < 3 or a constant series)."""
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    if len(x) < 3 or np.all(x == x[0]) or np.all(y == y[0]):
        return float("nan"), float("nan")
    res = stats.spearmanr(x, y)
    return float(res.statistic), float(res.pvalue)


def holm(pvalues: list[float]) -> list[float]:
    """Holm–Bonferroni adjusted p-values; NaN entries stay NaN and are not counted."""
    idx = sorted((i for i, p in enumerate(pvalues) if not np.isnan(p)), key=lambda i: pvalues[i])
    adjusted = [float("nan")] * len(pvalues)
    running = 0.0
    for rank, i in enumerate(idx):
        running = max(running, min(1.0, (len(idx) - rank) * pvalues[i]))
        adjusted[i] = running
    return adjusted


def plot_order(order, values, ylabel: str, title: str, path: Path, ref: float | None = None) -> None:
    """Scatter of a per-run value against the run's position in the series, with a rolling median."""
    series = pd.Series(np.asarray(values, dtype=float), index=np.asarray(order)).sort_index()
    window = max(3, len(series) // 10)
    fig, ax = plt.subplots(figsize=(10, 4))
    ax.scatter(series.index, series.to_numpy(), s=14, alpha=0.7, color="black", label="прогон")
    ax.plot(series.index, series.rolling(window, center=True, min_periods=1).median().to_numpy(),
            color="tab:red", label=f"скользящая медиана ({window} прогонов)")
    if ref is not None:
        ax.axhline(ref, color="grey", linestyle="--", linewidth=1)
    ax.set_xlabel("порядковый номер прогона в серии")
    ax.set_ylabel(ylabel)
    ax.set_title(title)
    ax.legend()
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


def drift(df: pd.DataFrame, out_dir: Path) -> None:
    """Стабильность во времени (п. 5.5 ПР3): нет ли систематического дрейфа p95 по ходу серии.

    1) Внутри каждой конфигурации — корреляция Спирмена между порядковым
       номером прогона и p95, с поправкой Холма на число конфигураций.
    2) По всей серии — p95, делённый на медиану своей конфигурации, против
       порядкового номера: так прогоны разных конфигураций сравнимы между
       собой, и наблюдений больше (80 вместо 10).
    ρ > 0 — p95 растёт к концу серии (например, деградация сети или Aiven),
    ρ < 0 — задержка падает (стенд "разогревается").
    """
    print("\n--- дрейф p95 по порядку прогонов (Спирмен) ---")
    rows = []
    for (target, concurrency), g in df.groupby(["target", "concurrency"]):
        rho, p = spearman(g["run_order"], g["p95_ms"])
        rows.append({"config": f"{target} / c={concurrency}", "n": len(g), "rho": rho, "p": p})
    table = pd.DataFrame(rows)
    table["p_holm"] = holm(table["p"].tolist())

    relative = df["p95_ms"] / df.groupby(["target", "concurrency"])["p95_ms"].transform("median")
    rho_all, p_all = spearman(df["run_order"], relative)
    table.loc[len(table)] = {"config": "вся серия (p95 / медиана конфигурации)", "n": len(df),
                             "rho": rho_all, "p": p_all, "p_holm": p_all}
    print(table.to_string(index=False, float_format=lambda v: f"{v:.3f}"))
    flagged = table[table["p_holm"] < 0.05]
    if flagged.empty:
        print("Систематического дрейфа не обнаружено: во всех строках p_holm >= 0.05.")
    else:
        print(f"ВНИМАНИЕ: значимый дрейф в строках: {', '.join(flagged['config'])} — см. p95_vs_order.png")
    table.to_csv(out_dir / "drift.csv", index=False)

    plot_order(df["run_order"], relative, "p95 / медиана p95 своей конфигурации",
               f"Дрейф p95 по ходу серии (Спирмен ρ={rho_all:+.2f}, p={p_all:.3f})",
               out_dir / "p95_vs_order.png", ref=1.0)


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
        ax.boxplot(data, tick_labels=order, showmeans=True)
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


def analyze_aa(raw_dir: Path, out_dir: Path) -> None:
    df = load_runs(raw_dir)
    if df.empty:
        print(f"A/A: нет данных в {raw_dir}")
        return
    df = df.sample(frac=1, random_state=0).reset_index(drop=True)
    half = len(df) // 2
    group_a, group_b = df.iloc[:half], df.iloc[half:]

    _, p_lat = stats.mannwhitneyu(group_a["p95_ms"], group_b["p95_ms"], alternative="two-sided")
    delta_lat = cliffs_delta(group_a["p95_ms"].to_numpy(), group_b["p95_ms"].to_numpy())

    # Таблица прогонов: объективный признак «сбойного» прогона — хотя бы один
    # ответ 5xx или запрос без ответа (таймаут k6).
    runs = df.sort_values("order_in_series")[
        ["order_in_series", "p95_ms", "min_ms", "total_requests", "status_5xx", "status_other"]].copy()
    runs["сбой"] = (runs["status_5xx"] > 0) | (runs["status_other"] > 0)
    print(f"Прогоны A/A по порядку (сбой = есть 5xx или таймаут): сбойных {int(runs['сбой'].sum())} из {len(runs)}")
    print(runs.round(0).to_string(index=False))
    out_dir.mkdir(parents=True, exist_ok=True)
    runs.to_csv(out_dir / "aa_runs.csv", index=False)

    print(f"\nA/A-тест (n={len(df)}, случайное разбиение (seed=0) на 2 группы по {half}):")
    print(f"  p95: Mann-Whitney p={p_lat:.4f}, δ={delta_lat:+.2f} "
          "(ожидаем p не значимо и |δ| малый — это и есть 'шум стенда')")
    print(f"  error_rate_any: группа A mean={group_a['error_rate_any'].mean():.4f}, "
          f"группа B mean={group_b['error_rate_any'].mean():.4f}")
    print(f"  p95 по всем {len(df)} прогонам: медиана={df['p95_ms'].median():.1f} мс, "
          f"IQR={df['p95_ms'].quantile(.75) - df['p95_ms'].quantile(.25):.1f} мс — это и есть шум стенда "
          "в абсолютных числах: эффект меньше него статистически не обнаружить.")

    rho, p = spearman(df["run_order"], df["p95_ms"])
    print(f"  дрейф p95 по порядку прогонов: Спирмен ρ={rho:+.2f}, p={p:.4f} "
          "(ожидаем p не значимо — нет тренда внутри одной конфигурации)")
    plot_order(df["run_order"], df["p95_ms"], "p95 задержки, мс",
               f"A/A: p95 по ходу серии (Спирмен ρ={rho:+.2f}, p={p:.3f})",
               out_dir / "aa_p95_vs_order.png")
    print(f"  график: {out_dir / 'aa_p95_vs_order.png'}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw-dir", default=None,
                        help="каталог с сырыми данными (по умолчанию results/raw или results/raw_aa для --aa)")
    parser.add_argument("--out-dir", default="results/processed",
                        help="куда писать CSV и графики (для анализа архивных серий укажите отдельный каталог)")
    parser.add_argument("--aa", action="store_true", help="анализировать results/raw_aa вместо основного эксперимента")
    parser.add_argument("--exclude", action="append", default=[], metavar="RUN_ID",
                        help="исключить прогон (повторяемый ключ); только для анализа чувствительности, "
                             "ничего не пишет в results/processed")
    args = parser.parse_args()

    if args.aa:
        analyze_aa(ROOT / (args.raw_dir or "results/raw_aa"), ROOT / args.out_dir)
        return

    raw_dir = ROOT / (args.raw_dir or "results/raw")
    df = load_runs(raw_dir)
    if df.empty:
        print(f"Нет данных в {raw_dir}")
        return

    if args.exclude:
        df = df[~df["run_id"].isin(args.exclude)]
        print(f"Анализ чувствительности: исключены прогоны {args.exclude}, осталось {len(df)}")
        print(summarize(df).to_string())
        compare_targets(df)
        return

    processed_dir = ROOT / args.out_dir
    processed_dir.mkdir(parents=True, exist_ok=True)
    df.to_csv(processed_dir / "runs.csv", index=False)

    print(summarize(df).to_string())
    compare_targets(df)
    drift(df, processed_dir)
    plot(df, processed_dir)
    print(f"\nCSV: {processed_dir / 'runs.csv'}, {processed_dir / 'drift.csv'}")
    print("Графики: " + ", ".join(str(processed_dir / name) for name in
                                  ("p95_boxplot.png", "error_rate_boxplot.png", "p95_vs_order.png")))


if __name__ == "__main__":
    main()
