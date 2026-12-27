"""Compares the mean error of intersection_cardinality() for p=16 with and without
fingerprints, by overlap.

    python docs/fingerprint_error.py         # simulate, then plot (1-2 minutes)
    python docs/fingerprint_error.py --plot  # plot the saved results
    python docs/fingerprint_error.py --plot --band  # a band instead of dots

Writes fingerprint_error.csv (summary), .npz (the error of every pair) and .png
next to this file.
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
NPZ = Path(__file__).with_suffix('.npz')

P = 16
UNION = 1000000
OVERLAPS = [0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 0.8, 1.0]
CHUNKS = 100
PAIRS_PER_CHUNK = 50


def simulate(task):
    """Returns the relative errors without and with fingerprints for pairs of sets
    of the same size. Both use the same sets. Every pair has its own hash seed,
    which is equivalent to using different elements."""
    from HLL import HyperLogLog

    overlap, chunk = task
    common = round(overlap*UNION)
    n = (UNION + common)//2
    rng = np.random.default_rng([chunk, common])
    errors = []

    for _ in range(PAIRS_PER_CHUNK):
        seed = int(rng.integers(2**63))
        row = []
        for fingerprints in (False, True):
            a, b = (HyperLogLog(p=P, seed=seed, sparse=False, fingerprints=fingerprints)
                    for _ in range(2))
            a.add_range(0, n)
            b.add_range(n - common, UNION - n + common)
            row.append(a.intersection_cardinality(b)/common - 1)
        errors.append(row)

    return overlap, chunk, errors


def measure():
    results = {}
    tasks = [(overlap, chunk) for chunk in range(CHUNKS) for overlap in OVERLAPS]
    with multiprocessing.Pool(max(1, os.cpu_count()*3//4)) as pool:
        for overlap, chunk, errors in pool.imap_unordered(simulate, tasks):
            results[overlap, chunk] = errors

    # Percent, indexed by overlap, pair and fingerprints
    errors = 100*np.array([np.concatenate([results[overlap, c] for c in range(CHUNKS)])
                           for overlap in OVERLAPS])
    np.savez_compressed(NPZ, errors=errors.astype(np.float32))

    with open(CSV, 'w', newline='') as f:
        writer = csv.writer(f, lineterminator='\n')
        writer.writerow(['fingerprints', 'overlap_percent', 'pairs',
                         'mean_absolute_error_percent', 'standard_error',
                         'mean_signed_error_percent'])
        for fingerprints in (0, 1):
            for overlap, x in zip(OVERLAPS, errors[:, :, fingerprints]):
                writer.writerow([fingerprints, f'{100*overlap:g}', len(x)] + [
                    f'{v:.4f}' for v in (np.abs(x).mean(),
                                         np.abs(x).std(ddof=1)/np.sqrt(len(x)), x.mean())])


def plot(band, path):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib import patheffects

    errors = np.abs(np.load(NPZ)['errors'])
    overlaps = 100*np.array(OVERLAPS)
    rng = np.random.default_rng(1)
    if not band:  # the dots for 80% would cover those for 100%
        keep = overlaps != 80
        errors, overlaps = errors[keep], overlaps[keep]

    plt.rcParams.update({
        'font.family': 'serif', 'font.serif': ['STIXGeneral'],
        'mathtext.fontset': 'stix', 'font.size': 11, 'axes.linewidth': 0.8,
        'xtick.direction': 'in', 'ytick.direction': 'in',
        'xtick.top': True, 'ytick.right': True})
    fig, ax = plt.subplots(figsize=(6.6, 4.4))

    for fingerprints, color, marker, style, label in (
            (0, '#f47230', 'o', (0, (4, 2)), 'Without fingerprints (48 KB)'),
            (1, '#257de0', 's', '-', 'With fingerprints (96 KB)')):
        x = errors[:, :, fingerprints]
        if band:
            ax.fill_between(overlaps, *np.percentile(x, [5, 95], axis=1), color=color,
                            alpha=0.2, linewidth=0)
        else:
            # Side by side, and spread out randomly so that the density is visible
            shift = rng.uniform(0.01, 0.105, x.shape)*(1 if fingerprints else -1)
            ax.scatter(overlaps[:, None]*10**shift, x, s=1.2, color=color, alpha=0.16,
                       linewidths=0, rasterized=True)
        ax.plot(overlaps, x.mean(axis=1), color=color, marker=marker, linestyle=style,
                linewidth=1.8, markersize=6, label=label, zorder=3,
                markerfacecolor=color if fingerprints else 'white',
                path_effects=[] if band else [
                    patheffects.Stroke(linewidth=3.6, foreground='white'),
                    patheffects.Normal()])

    ax.set_xscale('log')
    ax.set_yscale('log')
    ax.set_xlim(0.072, 139)
    ax.set_ylim(0.01, 400)
    ax.set_xticks([0.1, 1, 10, 100], ['0.1', '1', '10', '100'])
    ax.set_yticks([0.01, 0.1, 1, 10, 100], ['0.01', '0.1', '1', '10', '100'])
    ax.set_xlabel(r'Overlap $|A \cap B|\,/\,|A \cup B|$ (%)')
    ax.set_ylabel(r'Absolute error (% of $|A \cap B|$)')
    ax.set_title(f'$p={P}$, {errors.shape[1]:,} simulated pairs per point; '
                 + ('lines: mean, bands: 5th to 95th percentile' if band else
                    'lines: mean, dots: single pairs'), fontsize=11)
    ax.grid(which='major', color='#d9d9d9', linewidth=0.6)
    ax.set_axisbelow(True)
    ax.legend(frameon=True, framealpha=1, edgecolor='#bbbbbb', fancybox=False,
              fontsize=10, handlelength=3)
    fig.savefig(path, dpi=200, bbox_inches='tight', metadata={'Software': None})


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--plot', action='store_true', help='only plot the saved results')
    parser.add_argument('--band', action='store_true', help='draw bands instead of dots')
    args = parser.parse_args()
    if not args.plot:
        measure()
    plot(args.band, PNG)
