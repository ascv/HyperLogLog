"""Measures the error of intersection_cardinality() by overlap and plots it.

    python docs/intersection_error.py         # simulate, then plot (about 1 minute)
    python docs/intersection_error.py --plot  # plot the saved results

Writes intersection_error.csv and intersection_error.png next to this file.
Needs HLL, NumPy and Matplotlib.
"""
import argparse
import csv
import multiprocessing
import os
from pathlib import Path

import numpy as np

CSV = Path(__file__).with_suffix('.csv')
PNG = Path(__file__).with_suffix('.png')

UNION = 1000000
OVERLAPS = [0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 0.8, 1.0]
CONFIGS = [(p, fingerprints) for p in (12, 14, 16) for fingerprints in (False, True)]
CHUNKS = 40
PAIRS_PER_CHUNK = 25


def simulate(task):
    """Returns the relative errors for pairs of sets of the same size. Every pair
    uses its own hash seed, which is equivalent to using different elements."""
    from HLL import HyperLogLog

    p, fingerprints, overlap, chunk = task
    common = round(overlap*UNION)
    n = (UNION + common)//2
    rng = np.random.default_rng([chunk, p, fingerprints, common])
    errors = []

    for _ in range(PAIRS_PER_CHUNK):
        seed = int(rng.integers(2**63))
        a, b = (HyperLogLog(p=p, seed=seed, sparse=False, fingerprints=fingerprints)
                for _ in range(2))
        a.add_range(0, n)
        b.add_range(n - common, UNION - n + common)
        errors.append(a.intersection_cardinality(b)/common - 1)

    return task[:3], errors


def measure():
    errors = {}
    tasks = [(p, f, overlap, chunk) for overlap in OVERLAPS for p, f in CONFIGS
             for chunk in range(CHUNKS)]
    with multiprocessing.Pool(max(1, os.cpu_count()*3//4)) as pool:
        for key, chunk in pool.imap_unordered(simulate, tasks):
            errors.setdefault(key, []).extend(chunk)

    rng = np.random.default_rng(1)
    with open(CSV, 'w', newline='') as f:
        writer = csv.writer(f, lineterminator='\n')
        writer.writerow(['p', 'fingerprints', 'overlap_percent', 'pairs',
                         'rms_error_percent', 'ci95_low', 'ci95_high'])
        for (p, fingerprints, overlap), values in sorted(errors.items()):
            squares = np.sort(np.square(values))  # sorted: independent of scheduling
            samples = rng.choice(squares, (2000, len(squares))).mean(axis=1)
            low, high = np.sqrt(np.percentile(samples, [2.5, 97.5]))
            row = [100*x for x in (np.sqrt(squares.mean()), low, high)]
            writer.writerow([p, int(fingerprints), f'{100*overlap:g}', len(squares)]
                            + [f'{x:.3f}' for x in row])


def plot():
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt

    with open(CSV) as f:
        rows = [{k: float(v) for k, v in row.items()} for row in csv.DictReader(f)]

    plt.rcParams.update({
        'font.family': 'serif', 'font.serif': ['STIXGeneral'],
        'mathtext.fontset': 'stix', 'font.size': 11, 'axes.linewidth': 0.8,
        'xtick.direction': 'in', 'ytick.direction': 'in',
        'xtick.top': True, 'ytick.right': True})
    fig, ax = plt.subplots(figsize=(6.6, 4.6))

    colors = {12: '#84b9f3', 14: '#257de0', 16: '#0f4a96'}
    markers = {12: 'o', 14: 's', 16: '^'}
    for fingerprints in (False, True):
        for p in colors:
            points = [r for r in rows if r['p'] == p and r['fingerprints'] == fingerprints]
            y = np.array([r['rms_error_percent'] for r in points])
            low = np.array([r['ci95_low'] for r in points])
            high = np.array([r['ci95_high'] for r in points])
            kb = 2**p*(12 if fingerprints else 6)//8//1024
            name = 'fingerprints' if fingerprints else 'default'
            ax.errorbar([r['overlap_percent'] for r in points], y, yerr=[y - low, high - y],
                        color=colors[p], marker=markers[p], markersize=5.5,
                        markerfacecolor=colors[p] if fingerprints else 'white',
                        linestyle='-' if fingerprints else (0, (4, 2)),
                        linewidth=1.5, elinewidth=0.9, capsize=2,
                        label=f'$p={p}$, {name} ({kb} KB)')

    ax.set_xscale('log')
    ax.set_yscale('log')
    ax.set_xlim(0.085, 118)
    ax.set_ylim(0.25, 400)
    ax.set_xticks([0.1, 1, 10, 100], ['0.1', '1', '10', '100'])
    ax.set_yticks([1, 10, 100], ['1', '10', '100'])
    ax.set_xlabel(r'Overlap $|A \cap B|\,/\,|A \cup B|$ (%)')
    ax.set_ylabel(r'RMS error of the estimate (% of $|A \cap B|$)')
    ax.grid(which='major', color='#d9d9d9', linewidth=0.6)
    ax.set_axisbelow(True)
    ax.legend(frameon=True, framealpha=1, edgecolor='#bbbbbb', fancybox=False,
              fontsize=9.5, handlelength=3)
    fig.savefig(PNG, dpi=200, bbox_inches='tight', metadata={'Software': None})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--plot', action='store_true', help='only plot the saved results')
    if not parser.parse_args().plot:
        measure()
    plot()
