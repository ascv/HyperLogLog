# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

HLL is a Python C extension implementing a 64-bit HyperLogLog algorithm for cardinality estimation of very large datasets. It uses a Murmur64A hash and supports both sparse and dense register representations for memory efficiency.

## Build and Development Commands

```bash
# Install locally for development
make install

# Run tests
python test.py

# Run benchmarks (--json saves results, --compare shows the change against saved results)
python benchmark.py

# Build distributions
make wheel_manylinux  # Recommended: builds in Docker manylinux container
make wheel_musllinux  # For Alpine/musl
make sdist            # Source distribution only

# Check and upload
make check            # Run twine check on dist artifacts
make upload           # Upload to PyPI
make upload_test      # Upload to TestPyPI

# Cleanup
make clean            # Remove build artifacts
```

CI (GitHub Actions): `.github/workflows/tests.yml` tests every PR and push to `master`.
`.github/workflows/wheels.yml` builds and tests all release files, on `v*` tags, when started
by hand, or when a PR changes the build files. It doesn't upload them to PyPI. When adding a Python version, update both workflows
(including the expected number of wheels), `pyproject.toml`, `setup.py` and the `Makefile`.

## Architecture

### Core Components

- **`src/hll.c`** - Main C implementation (~2500 lines). Contains Python C API bindings, all HyperLogLog methods, and dual register storage logic.
- **`HLL-stubs/__init__.pyi`** - Type hints. Update them with every API change; a test compares them.
- **`src/hll.h`** - Header with forward declarations.
- **`lib/murmur2.c`** - Murmur64A hash function implementation.
- **`lib/murmur2.h`** - Hash function header.

### Register Storage System

The library uses a hybrid sparse/dense approach:

1. **Sparse mode** (default, `p` <= 26): Stores a sorted array of 32-bit hash tokens (26 hash bits + position of the first set bit after them), from which the registers are derived. Estimates are nearly exact.
2. **Dense mode**: Stores all registers using 6 bits each. Automatic switch when the tokens would take more memory than the dense registers.
   With `fingerprints=True` registers have 12 bits and tokens 20 hash bits, a 6 bit position and a 6 bit fingerprint (sparse for `p` <= 20). See `setLayout()`.
3. **Temporary buffer**: Defers register updates in sparse mode for performance. Configurable via `max_sparse_buffer_size`.

### Key API

```python
from HLL import HyperLogLog

hll = HyperLogLog(p=12)  # 2^p registers (default p=12 = 4096 registers)
hll.add('data')          # Add item (returns None)
hll.add_many(['a', 'b']) # Add every item of an iterable
hll.cardinality()        # Get estimate (returns int)
hll.cardinality(method='martingale')  # Less error if not merged, but depends on insertion order
hll.intersection_cardinality(other_hll)  # Better for small overlaps with fingerprints=True
hll.merge(other_hll)     # Merge another HyperLogLog (same or larger p)
hll | other_hll          # Union as a new HyperLogLog, with the smaller p
hll.union_cardinality(other_hll)
hll.reduce(10)           # Copy with a smaller p
hll.to_bytes()           # Serialize; HyperLogLog.from_bytes() loads it. Format: see README
hll.hash('data')         # Get Murmur64A hash value
hll.get_register(i)      # Get register value (0-63)
hll.size()               # Number of registers
```

Constructor parameters: `p`, `seed`, `sparse`, `max_sparse_list_size`, `max_sparse_buffer_size`, `fingerprints`

### Algorithm Reference

Uses the 64-bit HyperLogLog algorithm from Ertl (2017) "New Cardinality Estimation Methods for HyperLogLog Sketches" (arXiv:1706.07290).
