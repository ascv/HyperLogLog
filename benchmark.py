"""Benchmarks for the HLL extension.

Usage:

    python benchmark.py                      # run everything
    python benchmark.py --cpu 3              # pin to one core for steadier numbers
    python benchmark.py -k add -k merge      # only benchmarks whose name contains a term
    python benchmark.py --json after.json    # save the results
    python benchmark.py --compare before.json  # show the change against saved results
    python benchmark.py --path /some/build   # benchmark the HLL module found in a directory

Each benchmark is run `--repeats` times on freshly built sketches. The best
time is the headline figure because timing noise only ever adds to it; the
median is shown as a check on how noisy the run was.

Per-element figures for add() include the cost of the Python loop that calls
it, which is the cost a caller actually pays.
"""

import argparse
import gc
import json
import os
import pickle
import platform
import random
import statistics
import sys
import time


def parse_args():
    parser = argparse.ArgumentParser(
        description='Benchmarks for the HLL extension.')
    parser.add_argument('-n', '--elements', type=int, default=1000000,
                        help='elements per insert benchmark (default: 1000000)')
    parser.add_argument('-p', '--precision', type=int, default=14,
                        help='sketch precision p (default: 14)')
    parser.add_argument('-r', '--repeats', type=int, default=5,
                        help='timed runs per benchmark (default: 5)')
    parser.add_argument('-k', '--filter', action='append', default=[],
                        metavar='TERM',
                        help='only run benchmarks whose name contains TERM; '
                             'may be given more than once')
    parser.add_argument('--cpu', type=int, default=None,
                        help='pin the process to this CPU (Linux only)')
    parser.add_argument('--path', default=None,
                        help='directory to import the HLL module from')
    parser.add_argument('--json', default=None, metavar='FILE',
                        help='write the results to FILE')
    parser.add_argument('--compare', default=None, metavar='FILE',
                        help='compare against results saved with --json')
    parser.add_argument('--list', action='store_true',
                        help='list the benchmark names and exit')
    return parser.parse_args()


class Skip(Exception):
    """Raised by a benchmark's setup when it cannot run on this build."""


class Benchmarks:
    """The benchmarks. Each `bench_*` method prepares its inputs and returns
    (function to time, number of operations the function performs)."""

    QUERY_SKETCHES = 1000   # sketches queried per cardinality benchmark
    MERGE_SKETCHES = 50     # sketches merged into per merge benchmark

    def __init__(self, HyperLogLog, elements, precision):
        self.HyperLogLog = HyperLogLog
        self.n = elements
        self.p = precision

        # Few enough elements that two sparse sketches merged together are
        # still sparse: the sorted array then takes at most a third of the
        # dense size. Setups check this, since it cannot hold for small p.
        self.sparse_elements = max(1, 2**precision // 32)

        rnd = random.Random(1)
        self.bytes_keys = [rnd.getrandbits(128).to_bytes(16, 'little')
                           for _ in range(elements)]
        self.str_keys = [key.hex() for key in self.bytes_keys]

    # -- helpers ----------------------------------------------------------

    def new(self, **kwargs):
        return self.HyperLogLog(p=self.p, **kwargs)

    def require(self, method):
        if not hasattr(self.HyperLogLog, method):
            raise Skip('this build has no %s()' % method)

    def dense(self, offset=0):
        hll = self.new(sparse=False)
        self.fill(hll, offset, self.n)
        return hll

    def sparse(self, offset=0, flush=True):
        """A sparse sketch. Additions to a sparse sketch wait in a buffer
        until it fills or the sketch is queried, merged or pickled. With
        `flush` the buffer is emptied here, so that a benchmark does not
        time that as well."""
        hll = self.new(sparse=True)
        self.fill(hll, offset, self.sparse_elements)

        if flush:
            hll.cardinality()

        self.require_sparse(hll)
        return hll

    def require_sparse(self, hll):
        if not hll._get_meta()['is_sparse']:
            raise Skip('sketches do not stay sparse at p=%d' % self.p)

    @staticmethod
    def fill(hll, offset, count):
        """Adds the integers [offset, offset + count) as 8 byte keys."""
        if hasattr(hll, 'add_range'):
            hll.add_range(offset, count)  # same keys, without the Python loop
        else:
            for i in range(offset, offset + count):
                hll.add(i.to_bytes(8, 'little'))

    def distinct(self, make, count, first=1):
        """Sketches that each hold different elements. Merging into copies
        of one sketch would repeat the same sequence of branches every time,
        which the branch predictor learns, and the timings stop being
        representative."""
        step = max(self.n, self.sparse_elements)
        return [make(offset=(first + i) * step) for i in range(count)]

    # -- inserts ----------------------------------------------------------

    def insert_loop(self, keys):
        def run():
            add = self.new().add
            for key in keys:
                add(key)
        return run, len(keys)

    def insert_many(self, make_iterable):
        self.require('add_many')

        def run():
            self.new().add_many(make_iterable())
        return run, self.n

    def bench_add_bytes_loop(self):
        return self.insert_loop(self.bytes_keys)

    def bench_add_str_loop(self):
        return self.insert_loop(self.str_keys)

    def bench_add_many_list_of_bytes(self):
        return self.insert_many(lambda: self.bytes_keys)

    def bench_add_many_list_of_str(self):
        return self.insert_many(lambda: self.str_keys)

    def bench_add_many_generator(self):
        return self.insert_many(lambda: (key for key in self.bytes_keys))

    def bench_add_range(self):
        self.require('add_range')

        def run():
            self.new().add_range(0, self.n)
        return run, self.n

    # -- cardinality ------------------------------------------------------

    @staticmethod
    def query_each(sketches):
        def run():
            for sketch in sketches:
                sketch.cardinality()
        return run, len(sketches)

    def bench_cardinality_dense_uncached(self):
        # Copies made by unpickling a sketch that has never been queried, so
        # that none of them holds a cached estimate.
        blob = pickle.dumps(self.dense())
        return self.query_each(
            [pickle.loads(blob) for _ in range(self.QUERY_SKETCHES)])

    def bench_cardinality_sparse_with_flush(self):
        # The first query of a sparse sketch also has to sort and merge its
        # buffer of pending additions. Unpickled copies would not do, since
        # pickling empties the buffer.
        sketches = self.distinct(
            lambda offset: self.sparse(offset, flush=False),
            self.QUERY_SKETCHES)

        if sketches[0]._get_meta()['buffer_size'] == 0:
            raise Skip('sparse sketches have nothing buffered at p=%d' % self.p)

        return self.query_each(sketches)

    def bench_cardinality_cached(self):
        hll = self.dense()
        hll.cardinality()
        calls = 100000

        def run():
            cardinality = hll.cardinality
            for _ in range(calls):
                cardinality()
        return run, calls

    # -- merge ------------------------------------------------------------

    def merge(self, make_target, source, stays_sparse=False):
        targets = self.distinct(make_target, self.MERGE_SKETCHES)

        if stays_sparse:
            # Otherwise the benchmark would time a conversion to dense.
            probe = self.distinct(make_target, 1, first=len(targets) + 1)[0]
            probe.merge(source)
            self.require_sparse(probe)

        def run():
            for sketch in targets:
                sketch.merge(source)
        return run, len(targets)

    def bench_merge_dense_into_dense(self):
        return self.merge(self.dense, self.dense())

    def bench_merge_sparse_into_sparse(self):
        return self.merge(self.sparse, self.sparse(), stays_sparse=True)

    def bench_merge_sparse_into_dense(self):
        return self.merge(self.dense, self.sparse())

    # -- pickle -----------------------------------------------------------

    def bench_pickle_dumps_dense(self):
        hll = self.dense()
        calls = 50

        def run():
            for _ in range(calls):
                pickle.dumps(hll)
        return run, calls

    def bench_pickle_loads_dense(self):
        blob = pickle.dumps(self.dense())
        calls = 50

        def run():
            for _ in range(calls):
                pickle.loads(blob)
        return run, calls

    # -- running ----------------------------------------------------------

    @classmethod
    def names(cls):
        # Definition order, which groups related benchmarks together.
        return [name[len('bench_'):] for name in vars(cls)
                if name.startswith('bench_')]

    def run(self, name, repeats):
        """Returns the seconds per operation of each timed run."""
        setup = getattr(self, 'bench_' + name)
        timings = []

        for _ in range(repeats):
            function, operations = setup()  # fresh inputs for every run
            gc.collect()
            gc.disable()

            try:
                start = time.perf_counter()
                function()
                elapsed = time.perf_counter() - start
            finally:
                gc.enable()

            timings.append(elapsed / operations)

        return timings


def format_time(seconds):
    if seconds < 1e-6:
        return '%.1f ns' % (seconds * 1e9)
    if seconds < 1e-3:
        return '%.2f us' % (seconds * 1e6)
    return '%.2f ms' % (seconds * 1e3)


def format_rate(seconds):
    rate = 1.0 / seconds

    if rate >= 1e6:
        return '%.1f M/s' % (rate / 1e6)
    if rate >= 1e3:
        return '%.1f k/s' % (rate / 1e3)
    return '%.1f /s' % rate


def environment(module, HyperLogLog, args):
    return {
        'hll_version': HyperLogLog(p=4)._get_meta().get('hll_version'),
        'hll_module': module.__file__,
        'python': platform.python_version(),
        'implementation': platform.python_implementation(),
        'machine': platform.machine(),
        'system': platform.system(),
        'elements': args.elements,
        'precision': args.precision,
        'repeats': args.repeats,
        'cpu': args.cpu,
    }


def main():
    args = parse_args()

    if args.list:
        print('\n'.join(Benchmarks.names()))
        return 0

    if args.elements < 1 or args.repeats < 1:
        sys.exit('--elements and --repeats must be at least 1')

    if args.cpu is not None:
        if not hasattr(os, 'sched_setaffinity'):
            sys.exit('--cpu is not supported on this platform')
        os.sched_setaffinity(0, {args.cpu})

    if args.path is not None:
        sys.path.insert(0, os.path.abspath(args.path))

    import HLL

    if args.path is not None:
        found = os.path.dirname(os.path.abspath(HLL.__file__))
        if found != os.path.abspath(args.path):
            sys.exit('HLL was imported from %s, not from --path' % found)

    baseline = None
    if args.compare is not None:
        with open(args.compare) as f:
            baseline = json.load(f)

    names = [name for name in Benchmarks.names()
             if not args.filter or any(term in name for term in args.filter)]

    if not names:
        sys.exit('no benchmark matches %s' % ', '.join(args.filter))

    env = environment(HLL, HLL.HyperLogLog, args)
    print('HLL %s (%s)' % (env['hll_version'], env['hll_module']))
    print('%s %s on %s %s' % (env['implementation'], env['python'],
                              env['system'], env['machine']))
    print('p=%d, %d elements, best of %d runs%s' % (
        args.precision, args.elements, args.repeats,
        '' if args.cpu is None else ', pinned to CPU %d' % args.cpu))

    if baseline is not None:
        theirs = baseline.get('environment', {})
        print('comparing against HLL %s from %s'
              % (theirs.get('hll_version'), args.compare))

        for key in ('elements', 'precision'):
            if theirs.get(key) != env[key]:
                print('warning: the saved results used %s=%s'
                      % (key, theirs.get(key)))

    print()

    benchmarks = Benchmarks(HLL.HyperLogLog, args.elements, args.precision)
    width = max(len(name) for name in names)
    header = '%-*s  %12s  %12s  %12s' % (width, 'benchmark', 'best', 'median', 'rate')

    if baseline is not None:
        header += '  %10s' % 'vs saved'

    print(header)
    print('-' * len(header))

    results = {}

    for name in names:
        try:
            timings = benchmarks.run(name, args.repeats)
        except Skip as skip:
            print('%-*s  skipped: %s' % (width, name, skip))
            continue

        best = min(timings)
        median = statistics.median(timings)
        results[name] = {'best': best, 'median': median, 'runs': timings}
        line = '%-*s  %12s  %12s  %12s' % (
            width, name, format_time(best), format_time(median), format_rate(best))

        if baseline is not None:
            saved = baseline.get('results', {}).get(name)
            line += '  %10s' % ('-' if saved is None
                                else '%.2fx' % (saved['best'] / best))

        print(line)

    if baseline is not None:
        print()
        print('vs saved: above 1.00x is faster than the saved results')

    if args.json is not None:
        with open(args.json, 'w') as f:
            json.dump({'environment': env, 'results': results}, f, indent=2)
            f.write('\n')

        print()
        print('results written to %s' % args.json)

    return 0


if __name__ == '__main__':
    sys.exit(main())
