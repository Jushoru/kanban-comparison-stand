"""Сводка загрузки CPU по docker_stats.csv серии (проверка «генератор не узкое место»).

Использование: python analysis/docker_stats_summary.py results/logs/<серия>/docker_stats.csv
CPU в `docker stats` — в процентах одного ядра (100 % = одно ядро).
Контейнеры k6 одноразовые (по одному на запуск), поэтому они объединяются в группу k6.
"""
import sys

import pandas as pd


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    df = pd.read_csv(sys.argv[1])
    df["cpu"] = df["cpu_percent"].str.rstrip("%").astype(float)
    df["role"] = df["container"].map(lambda name: "k6" if "k6" in name else "backend" if "backend" in name else name)
    out = df.groupby("role")["cpu"].agg(снимков="count", среднее="mean", p95=lambda s: s.quantile(.95), максимум="max")
    print(out.round(1).to_string())


if __name__ == "__main__":
    main()
