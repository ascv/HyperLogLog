Overview
========

The HyperLogLog algorithm [1] is a space efficient method to estimate the
cardinality of extraordinarily large datasets. This module is written in C
for Python >= 3.9. It implements a 64 bit version of
HyperLogLog [2] using a Murmur64A hash.


Quick start
===========

Install Python development libraries. This step will depend on your OS. On
Ubuntu 24.04 LTS:
```
sudo apt install python-dev-is-python3
```

Install HLL:
```
pip install HLL
```

Example usage:
```
from HLL import HyperLogLog

hll = HyperLogLog(10) # use 2^10 registers
hll.add('some data')

estimate = hll.cardinality()
print(estimate)
```

Changelog
=========

4.0 (unreleased)
----------------

**Breaking changes:**

* `add()` now returns `None`. It used to return whether a register was
  updated, but only in dense representation; in sparse representation it
  always returned `False`.
* `merge()` and `intersection_cardinality()` now raise `ValueError` if the two
  HyperLogLogs have different seeds. The result used to be meaningless.
* HyperLogLogs with `p` above 26 always use dense representation, so their
  registers are allocated up front (96 MiB for `p=27`). Sparse HyperLogLogs of
  this size that were pickled in 3.x can't be loaded, because their registers
  were already wrong (see bug fixes).
* The pickle format has changed, it now uses the same bytes as `to_bytes()`.
  Objects pickled in 3.x can be loaded, but objects pickled in 4.0 can't be
  loaded in 3.x. A sparse `HyperLogLog` from 3.x becomes dense when loaded,
  because it lacks the extra hash bits that sparse representation now stores.
  Its registers and estimate are the same.
* HyperLogLogs are now compared by their contents, so two with the same elements
  are equal. As usual for objects that can change, they are no longer hashable and
  can't be in a `set` or be the keys of a `dict`.
* Unpickling now validates the pickled state and raises `ValueError` or
  `TypeError` if it does not describe a valid `HyperLogLog`.
* Estimates of sparse HyperLogLogs differ from 3.x (see below). Merging a dense
  `HyperLogLog` into a sparse one always makes it dense.
* A sparse `HyperLogLog` now becomes dense after a fixed number of elements, 768
  for `p=12`. `max_sparse_list_size` no longer affects this, it only sets the
  default size of the buffer.

**New features:**

* Estimates are nearly exact while a `HyperLogLog` is sparse. Sparse
  representation now stores 26 bits of each hash instead of a register index,
  still using 4 bytes per entry. With `p=12` the typical error for up to 768
  elements is about 0.01%, down from 1.1%.
* The default estimate no longer depends on the order in which elements were
  added or merged, or on when it was queried.
* `intersection_cardinality()` is nearly exact when both HyperLogLogs are
  sparse, even if they have few elements in common.
* `intersection_cardinality()` is more accurate for dense HyperLogLogs. It now
  maximizes the joint likelihood of the registers. Before, it used a closed form
  that was described as this method but only slightly better than
  inclusion-exclusion. For two sets of the same size with 1% of their union in
  common, the typical error is about half of what it was. A query takes
  longer, about 50 us instead of 12 us for `p=12`.
* Added `HyperLogLog(fingerprints=True)`, which stores 6 more bits per register to
  estimate small intersections better. If two sets of the same size have 1% of
  their union in common, the typical error is about 40% of that without them.
* Added `cardinality(method='martingale')`, an estimate with about 20% less
  error than the default for HyperLogLogs that are not merged. It is also
  available for `intersection_cardinality()`, where it helps if the intersection
  is large.
* Added `to_bytes()` and `from_bytes()` for storing a HyperLogLog in a documented
  format that doesn't depend on Python and that is safe to load.
* HyperLogLogs with different `p` can be combined. `merge()` accepts one with a
  larger `p`, `intersection_cardinality()` accepts any, and `reduce(p)` gives a
  copy with a smaller `p`.
* `merge()` and `intersection_cardinality()` accept a `HyperLogLog` when called on
  an object of a subclass.
* Added `A | B` and `union_cardinality()` for unions without changing either
  HyperLogLog.
* Added `HLL.__version__`, type hints, help texts with signatures and a readable
  `repr()`. `sys.getsizeof()` now includes the registers.
* Added `add_many(iterable)` for adding every element of an iterable in one
  call. This is about twice as fast as calling `add()` in a loop on a list.
* `add()` and `hash()` now also accept `bytearray`, `memoryview` and other
  objects that export a contiguous buffer. The `TypeError` for other types is
  clearer.
* `seed` accepts the full 64 bit range, 0 to 2^64 - 1. Seeds above 2^31 - 1
  used to raise `OverflowError`.
* Added support and wheels for Python 3.14 and 3.15.
* Added wheels for ARM Linux and for macOS (Intel and ARM).
* Added `benchmark.py` for timing inserts, cardinality, merge and pickling,
  and for comparing two builds.

**Performance:**

* `add()` and `hash()` take their argument directly instead of parsing an
  argument tuple. Calling `add()` in a loop is 2-3x faster.
* Pickles store registers as bytes instead of a list of integers, which makes
  them smaller and faster to write and load.
* Merging a sparse `HyperLogLog` into a dense one only visits the registers that
  the sparse one uses. For `p=14` and 500 elements this takes about 2 us instead
  of 110 us.

**Bug fixes:**

* Fixed the estimate being undefined when every register holds the largest
  value.
* Fixed very large values of `max_sparse_buffer_size` allocating a buffer that
  was too small, which `add()` then wrote past.
* Fixed `max_sparse_list_size=1` writing past the end of an empty buffer.
* Fixed a register value of 65 being produced when every hashed bit after
  the register index was zero. In dense representation this overwrote the
  neighbouring register and wrote past the end of the register histogram;
  in sparse representation the value was stored as 1. Random input triggers
  this with probability 2^-(64 - p) per element.
* Fixed `cardinality()` using the wrong histogram count for registers that
  hold the largest value. Estimates only change for sketches with such
  registers.
* Fixed a crash when adding or hashing an input of 2 GiB or more, and only a
  prefix being hashed for inputs of 4 GiB or more.
* Fixed register indexes being cut down to 26 bits in sparse representation,
  which stored values in the wrong registers when `p` was above 26.
* Fixed reads and writes of register 0 also accessing the byte before the
  register array in dense representation.
* Fixed a crash when pickling runs out of memory, and a crash and memory leaks
  when `__init__()` is called again on an existing `HyperLogLog`.
* Fixed a crash in `add()` if `__init__()` failed or was never called.
* Fixed `size()` returning a wrong number when `p` was above 30.
* Fixed `p=63` allocating a single byte for the registers in dense
  representation.
* Fixed the constructor accepting some values of `p` that are out of range.
  For example, `p=65548` was treated as `p=12`.
* The register histogram is now rebuilt from the registers when unpickling,
  and the cached cardinality is recomputed, so neither can disagree with the
  registers.

3.0
---

**New features:**

* Added `intersection_cardinality()` for estimating the intersection of two
  HyperLogLogs using Ertl's Joint Maximum Likelihood Estimation (JMLE) method.
* Added `registers()` which returns all register values as a `bytes` object
  of length 2^p.
* Added `add_range(start, count)` for bulk insertion of sequential integers
  without Python-to-C overhead.
* Added type checking to `merge()` — passing non-HyperLogLog objects now
  raises `TypeError`.

**Sparse representation rewrite:**

* Replaced the sparse linked list with a sorted dynamic array of packed
  entries. Each entry is 4 bytes (down from 16+ bytes per linked list node),
  improving cache locality and reducing memory overhead.
* Sparse-to-dense conversion is now based on allocated capacity vs dense
  representation size, instead of a fixed count threshold. The HyperLogLog
  switches to dense when the sparse array allocation would exceed the
  equivalent dense storage.
* Sparse-sparse `merge()` now uses a two-pointer merge in O(n) time instead
  of iterating all 2^p registers.

**Bug fixes:**

* Fixed `transformToDense` not returning an error on allocation failure,
  leading to NULL pointer dereference.
* Fixed memory leaks in error paths where `malloc`'d error messages were
  never freed.
* Fixed double-counting in `add_range()` where `added` was incremented twice
  per element.
* Fixed incorrect `Py_ssize_t` types for `PyArg_ParseTuple` `s#` format in
  `add()` and `hash()`.
* Fixed `_get_meta()` reporting incorrect `max_buffer_size`.

**Cleanup:**

* Removed stale `setMemoryErrorMsg` declaration from header.
* Removed unused `.travis.yml`.
* Synced version strings across `hll.c` and `setup.py`.

2.4
---

* Use compiler built-ins for leading zero counts if using GCC or Clang.

2.3
---

* Fix bug causing cardinalities on the order of $2^{45}$ to be
  under-estimated.

2.2
---

* Remove support for Python 2.7.

2.1
---

**Deprecation notice**: this is the last supported version for Python 2.7.x.

* Fixed bug where HyperLogLogs of unequal sizes could be merged.
* Fixed bug causing cardinality estimates to be off when repeatedly merging
  sparse HyperLogLogs loaded from a pickle dump.

2.0
---

* Algorithm has been updated to a 64 bit version [2]. This fixes the
  spike in relative error when switching from linear counting in the
  original HyperLogLog algorithm.
* Hash function has been updated to the 64 bit Murmur64A function.
* More efficiently store registers using a combination of sparse and dense
  representations.
* Improved method for counting the number of leading zeroes.
* Changed the return type of `cardinality()` from float to integer.
* Changed the return logic of `add()`. This method no longer always indicates
  if a register was updated using its return value. This behavior is only
  preserved in dense representation. In sparse representation, `add()` always
  returns `False`.
* `HyperLogLog` objects pickled in 1.x and 2.x are not compatible.
* Added `get_register()`
* Added `hash()`
* Added `_get_meta()`
* Deprecated `murmur2_hash()`
* Deprecated `registers()`
* Deprecated `set_register()`

Documentation
=============

HyperLogLog objects
-------------------

`HyperLogLog` objects implement a 64 bit HyperLogLog algorithm [2]. They can
be used to estimate the cardinality of very large datasets. The estimation
accuracy is proportional to the number of registers. Using more registers
increases the accuracy and using less registers decreases the accuracy. The
number of registers is set in powers of 2 using the parameter `p` and defaults
to `p=12` or $2^{12}$ registers.
```
>>> from HLL import HyperLogLog
>>> hll = HyperLogLog() # Default to 2^12 registers
>>> hll.size()
4096
>>> hll = HyperLogLog(3) # Use 2^3 registers
>>> hll.size()
8
>>> for data in ['one', 'two', 'three', 'four',]:
...     hll.add(data)
>>> hll.cardinality()
4
```

Elements can be `str`, `bytes` or any other object that exports a contiguous
buffer. A `str` is hashed as its UTF-8 encoding, so `'data'` and `b'data'` are
the same element.

Every element of an iterable can be added in one call using `add_many()`. This
is faster than calling `add()` in a loop because the loop runs in C:
```
>>> hll = HyperLogLog(3)
>>> hll.add_many(['one', 'two', 'three', 'four'])
>>> hll.cardinality()
4
```

HyperLogLogs use a Murmur64A hash. This function is fast and has a good
uniform distribution of bits which is necessary for accurate estimations. The
seed to this hash function can be set in the `HyperLogLog` constructor:
```
>>> hll = HyperLogLog(p=2, seed=123456789)
>>> hll.seed()
123456789
```

A seed is an integer from 0 to 2^64 - 1. HyperLogLogs can only be merged or
intersected if they have the same seed, and if both or neither have fingerprints
(see below). They can have different values of `p`, also see below.

The hash function can also be called directly:
```
>>> hll.hash('something')
13088778269192222087
```

Individual registers can be printed:
```
>>> hll = HyperLogLog(p=2)
>>> hll.add_many(['one', 'two', 'three', 'four'])
>>> for i in range(2**2):
...     print(hll.get_register(i))
0
1
1
1
```

`HyperLogLog` objects can be merged. This is done by taking the maximum value
of their respective registers:
```
>>> A = HyperLogLog(p=4)
>>> A.add('hello')
>>> B = HyperLogLog(p=4)
>>> B.add('world')
>>> A.merge(B)
>>> A.cardinality()
2
```

To get the union without changing either one, use `A | B` for a new `HyperLogLog`
or `union_cardinality()` for just the estimate:
```
>>> A = HyperLogLog(p=12)
>>> B = HyperLogLog(p=12)
>>> A.add_many(['one', 'two'])
>>> B.add_many(['two', 'three'])
>>> A | B
<HyperLogLog p=12 seed=314 sparse cardinality=3>
>>> A.union_cardinality(B)
3
```

If both are in sparse representation (see below), `union_cardinality()` and
`intersection_cardinality()` are nearly exact, also for a different `p`. `A | B` is
only as accurate if the result is still sparse.

Two `HyperLogLog` objects are equal if they have the same `p`, seed and
fingerprint setting, the same representation (see below) and the same contents.
This is the case if the same elements were added with the same settings, in any
order. Different elements can also give equal objects, though that is unlikely.
Because they can change they are not hashable, so they can't be in a `set` or be
the keys of a `dict`.

`sys.getsizeof()` returns the memory that a `HyperLogLog` uses. Type hints are
included in the package.

Different values of p
---------------------

A `HyperLogLog` can be reduced to a smaller `p`. This gives the same registers as
if the elements had been added to a smaller one:
```
>>> A = HyperLogLog(p=14)
>>> A.add_range(0, 100000)
>>> B = A.reduce(12)
>>> B.size()
4096
```

So HyperLogLogs with a different `p` can be combined, with the accuracy of the
smaller one. A larger one can be merged into a smaller one:
```
>>> B.merge(A)
```

The other way around raises `ValueError`, because `A` would lose accuracy for good.
Reduce it first if that is intended. `A | B`, `union_cardinality()` and
`intersection_cardinality()` don't change either one and accept them in any order.
`A |= B` replaces `A` by `A | B`, so it can reduce `p` too.

With fingerprints (see below), up to about 7% of the fingerprints can differ from
those of a smaller `HyperLogLog`. This only happens if the larger one is dense, and
mostly if it has about 0.4 to 4 elements per register. If the sets are nearly the
same, the intersection is then estimated up to about 3% too low. The effect on
small intersections is negligible.

Intersection cardinality
------------------------

The intersection cardinality of two `HyperLogLog` objects can be estimated.
This finds the intersection size for which the registers of both are most
likely (joint maximum likelihood estimation [2]):
```
>>> A = HyperLogLog(p=12)
>>> B = HyperLogLog(p=12)
>>> for i in range(50000):
...     A.add(str(i))
...     B.add(str(i))
>>> for i in range(50000, 100000):
...     A.add(str(i))
>>> A.intersection_cardinality(B)
49668
```

If both are in sparse representation the estimate is nearly exact, see below.
Otherwise the error of a small intersection depends on the sizes of A and B
rather than the size of the intersection. It is roughly
`0.5 * sqrt(|A| * |B| / 2^p)`, about 800 elements for two HyperLogLogs of
100,000 elements with `p=12`. Smaller intersections can't be told apart from an
empty one. The error grows to about 2 times that for larger intersections, and
is much smaller if a small set is contained in a large one.

Fingerprints
------------

Small intersections can be estimated much better with `fingerprints=True`:
```
>>> A = HyperLogLog(p=12, fingerprints=True)
>>> B = HyperLogLog(p=12, fingerprints=True)
>>> A.add_range(0, 100000)
>>> B.add_range(98000, 100000)
>>> A.intersection_cardinality(B) # 2000 in common
1920
```

Each register then also stores 6 more bits of the hash that set it, as in
HyperMinHash [7]. If a register is equal in both HyperLogLogs, these bits tell
whether that is likely due to a common element or a coincidence. This doubles the
memory of the registers, so compare it with using twice as many registers. These
are typical errors for a union of 400,000 elements, as a percentage of the
intersection:

| Jaccard index, size ratio | `p=12` (3 KB) | `p=13` (6 KB) | `p=12`, fingerprints (6 KB) |
|---|---|---|---|
| 10%, 1:1 | 6.2% | 4.6% | 4.6% |
| 1%, 1:1 | 44% | 31% | 17% |
| 0.1%, 1:1 | 253% | 185% | 73% |
| 1%, 1:50 | 15% | 9.7% | 11% |
| 0.1%, 1:50 | 107% | 79% | 52% |
| Cardinality | 1.5% | 1.0% | 1.5% |

This is the error with and without fingerprints for `p=16` and two sets of the same
size, where the overlap is the intersection as a percentage of the union:

![Error with and without fingerprints by overlap](https://raw.githubusercontent.com/ascv/HyperLogLog/master/docs/fingerprint_error.png)

*Absolute error of `intersection_cardinality()` for 5,000 simulated pairs per point,
for a union of 1,000,000 elements in dense representation. Every dot is one pair and
the lines are the means. Up to 2% of the dots in a column are below the axis. The
edge at 100% is from estimates of zero. Made with `docs/fingerprint_error.py`.*

So fingerprints are for small intersections, and more registers are better for
everything else. `cardinality()`, `registers()` and `get_register()` return the
same as without fingerprints for a dense `HyperLogLog`.

Choosing p for intersections
----------------------------

The smaller the overlap, the more registers are needed. This is the measured error
for two sets of the same size, where the overlap is the intersection as a
percentage of the union:

![Error of the intersection estimate by overlap](https://raw.githubusercontent.com/ascv/HyperLogLog/master/docs/intersection_error.png)

*Root mean square error of `intersection_cardinality()` over 1,000 simulated pairs
per point, for a union of 1,000,000 elements in dense representation. Bars are 95%
bootstrap confidence intervals, mostly smaller than the markers. Made with
`docs/intersection_error.py`.*

To choose `p`, take the smallest overlap that matters and find a row that reaches
it. These are the smallest overlaps with a typical error of at most 20% or 10%,
interpolated from the figure:

| | Memory | 20% error | 10% error |
|---|---|---|---|
| `p=12` | 3 KB | 2.4% overlap | 5.8% overlap |
| `p=12`, fingerprints | 6 KB | 0.8% | 2.5% |
| `p=14` | 12 KB | 1.0% | 2.4% |
| `p=14`, fingerprints | 24 KB | 0.3% | 0.8% |
| `p=16` | 48 KB | 0.45% | 1.0% |
| `p=16`, fingerprints | 96 KB | 0.1% | 0.25% |

* Increasing `p` by 2 takes 4 times the memory and about halves the error.
* Below an overlap of about 10%, use fingerprints before increasing `p`. From about
  50% they make no difference, but `method='martingale'` helps.
* An estimate for an overlap far below these can't be told apart from no overlap.
* Sets of different sizes have different errors, see the table above.
* While both HyperLogLogs are sparse the estimate is nearly exact for any overlap. A
  higher `p` stays sparse for longer.

Register representation
-----------------------

A `HyperLogLog` uses either sparse or dense representation. Originally all
registers are initialized to zero. However storing all these zeroes
individually is wasteful. Inspired by [3] and [4], a sparse `HyperLogLog`
stores a sorted array of 4-byte hash tokens, one for each element, which hold
the first 26 bits of the hash and the position of the first set bit after them.

Two elements rarely have the same 26 bits, so counting tokens gives a nearly
exact estimate. The registers can be derived from the tokens, so methods such
as `get_register()` and `merge()` work the same in both representations.

When the tokens would take more memory than dense storage, the `HyperLogLog`
switches to dense representation where registers are stored individually using 6
bits. This happens after `3 * 2^p / 16` elements, for example 768 elements for
`p=12` and 3072 for `p=14`. From then on the estimate has the usual error of
about `1.04 / sqrt(2^p)`.

Sparse representation is only used when `p` is 26 or less.

With fingerprints a token stores the first 20 bits of the hash, the position of
the first set bit after them and the 6 bits of the fingerprint. It is still 4
bytes, but the dense registers are twice as large, so the switch happens after
twice as many elements: 1536 for `p=12`. Sparse representation is then only used
when `p` is 20 or less.

Sparse representation can be disabled using the `sparse` flag:
```
>>> hll = HyperLogLog(p=2, sparse=False)
```

Adding an element to the `HyperLogLog` does not immediately update the
sorted array. A temporary buffer is used to defer this operation. When the
buffer is full the items are sorted and merged into the array in one pass.

The buffer size can be set using `max_sparse_buffer_size`:
```
>>> hll = HyperLogLog(p=15, max_sparse_buffer_size=10**5)
```

Saving and loading
------------------

`to_bytes()` and `from_bytes()` store a `HyperLogLog` in a file, a database or a
cache:
```
>>> hll = HyperLogLog(p=12)
>>> hll.add_many(['one', 'two', 'three'])
>>> data = hll.to_bytes()
>>> len(data)
52
>>> HyperLogLog.from_bytes(data).cardinality()
3
```

Nothing is lost except the buffer sizes. `from_bytes()` checks the data and raises
`ValueError` if it is not valid, so unlike a pickle it can't run code. `pickle` and
`copy` work too, and use the same bytes.

The format starts with a header of 40 bytes. All numbers are unsigned and
little-endian unless noted otherwise:

| Offset | Size | Description |
|---|---|---|
| 0 | 3 | `HLL` in ASCII |
| 3 | 1 | Version of the format, 1 |
| 4 | 1 | Hash function, 0 for MurmurHash64A |
| 5 | 1 | `p` |
| 6 | 1 | 1 for sparse representation, 0 for dense |
| 7 | 1 | Fingerprint bits per register: 6, or 0 without fingerprints |
| 8 | 8 | Seed |
| 16 | 8 | Number of times an element was added |
| 24 | 8 | Martingale estimate (see below) as an IEEE 754 double, 0 if sparse |
| 32 | 8 | Length of the data in bytes |
| 40 | | Data |

The register of an element is given by the first (highest) `p` bits of its hash.
The rank is the position of the first set bit after them, counting from 1, or
`65 - p` if there is none. The fingerprint is the last 6 bits of the hash.

* **Dense:** the value of every register in order, packed without gaps and starting
  at the highest bit of the first byte. A value has 6 bits, the rank. With
  fingerprints it has 12 bits, `rank << 6 | fingerprint`. A register without
  elements is 0. Each register holds the largest value of its elements.
* **Sparse:** a 4 byte integer for each token, in increasing order. Without
  fingerprints it is `index << 6 | rank`, where the index is the first 26 bits of
  the hash and the rank is counted from there, up to 39. If tokens have the same
  index only the largest is kept. With fingerprints it is
  `index << 12 | rank << 6 | fingerprint`, where the index is the first 20 bits and
  the rank is up to 45. All different tokens are kept.

`p` is from 2 to 63, and at most 26 for sparse data or 20 with fingerprints. Any
number of tokens can be stored: `from_bytes()` switches to dense representation if
they take as much memory as the registers. A program that writes dense data without
updating a martingale estimate should store its cardinality estimate instead.

Martingale estimator
--------------------

By default the estimate is computed from the current registers. The martingale
estimator [5, 6] instead updates a running estimate each time an element changes
a register:
```
>>> hll = HyperLogLog(p=14)
>>> hll.add_range(0, 10**6)
>>> hll.cardinality(method='martingale')
996320
```

Its error is about `0.83 / sqrt(2^p)` instead of `1.04 / sqrt(2^p)`. For `p=12`
that is 1.3% instead of 1.6%, and 1.1% with fingerprints. Unlike the default, the
estimate also depends on the order in which elements were added:

* Two HyperLogLogs with the same elements can give different estimates.
* When a merge with a dense `HyperLogLog` changes any registers, the running
  estimate is replaced by the default estimate. Elements added after that
  benefit from the martingale estimator again.

Intersections can use it for the sizes of the two HyperLogLogs:
```
>>> A = HyperLogLog(p=12)
>>> B = HyperLogLog(p=12)
>>> A.add_range(0, 100000)
>>> B.add_range(10000, 100000)
>>> A.intersection_cardinality(B, method='martingale') # 90000 in common
91713
```

This helps if the intersection is a large part of both. If it is 80% of the union,
the typical error for `p=12` is 1.3% instead of 1.6%, but for 10% or less it makes
no real difference.

Both methods give the same, nearly exact estimate in sparse representation. The
running estimate is always maintained, so either method can be used at any time.

License
=======

This software is released under the [MIT License](LICENSE).

References
==========

[1] P. Flajolet, E. Fusy, O. Gandouet, F. Meunier. "HyperLogLog: the analysis
    of a near-optimal cardinality estimation algorithm," Conference on the
    Analysis of Algorithms 2007.

[2] O. Ertl, "New Cardinality Estimation Methods for HyperLogLog Sketches,"
    arXiv:1706.07290 [cs], June 2017.

[3] S. Heule, M. Nunkesser, A. Hall. "HyperLogLog in Practice: Algorithmic
    Engineering of a State of the Art Cardinality Estimation Algorithm,"
    Proceedings of the EDBT 2013 Conference, ACM, Genoa March 2013.

[4] O. Ertl, "ExaLogLog: Space-Efficient and Practical Approximate Distinct
    Counting up to the Exa-Scale," arXiv:2402.13726 [cs], 2024.

[5] E. Cohen, "All-Distances Sketches, Revisited: HIP Estimators for Massive
    Graphs Analysis," IEEE Transactions on Knowledge and Data Engineering 27(9),
    2015.

[6] D. Ting, "Streamed Approximate Counting of Distinct Elements: Beating
    Optimal Batch Methods," KDD 2014.

[7] Y. W. Yu, G. M. Weber, "HyperMinHash: MinHash in LogLog Space,"
    arXiv:1710.08436 [cs], 2017.
