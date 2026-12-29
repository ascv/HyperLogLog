import ast
import copy
import inspect
import math
import os
import pickle
import random
import struct
import subprocess
import sys
import unittest

import HLL

from HLL import HyperLogLog
from random import randint


def legacy_state(hll, sparse):
    """The state that versions before 4.0 pickled for a sketch with these
    registers."""
    registers = list(hll.registers())
    entries = [[i, value] for i, value in enumerate(registers) if value]
    state = [int(sparse), 0, len(entries) if sparse else 0, 0, 0, 0, 0]
    state += [registers.count(value) for value in range(65)]
    return state + (entries if sparse else registers)


def serialize(p, data=b'', seed=314, sparse=True, fingerprints=0, added=0, martingale=0.0):
    """The format of to_bytes(), written according to its documentation."""
    return struct.pack('<3sBBBBBQQdQ', b'HLL', 1, 0, p, sparse, fingerprints, seed, added,
                       martingale, len(data)) + data


def martingale_estimate(hll):
    """The martingale estimate of a dense sketch before it is rounded."""
    return struct.unpack_from('<d', hll.to_bytes(), 24)[0]


class TestAdd(unittest.TestCase):

    def setUp(self):
        self.hll = HyperLogLog(5)

    def test_add_string(self):
        try:
            self.hll.add('my string')
        except Exception as ex:
            self.fail('failed to add string: %s' % ex)

    def test_add_bytes(self):
        try:
            self.hll.add(b'some other characters')
        except Exception as ex:
            self.fail('failed to add bytes: %s' % ex)

    def test_add_str_and_bytes_are_equivalent(self):
        a = HyperLogLog(5, sparse=False)
        b = HyperLogLog(5, sparse=False)

        for i in range(200):
            s = 'item-\u00e9-%d' % i
            a.add(s)
            b.add(s.encode('utf-8'))

        self.assertEqual(a.registers(), b.registers())

    def test_add_embedded_null(self):
        a = HyperLogLog(5, sparse=False)
        b = HyperLogLog(5, sparse=False)
        a.add('a\0b')
        b.add('a')
        self.assertNotEqual(a.registers(), b.registers())

    def test_add_bytes_like(self):
        expected = HyperLogLog(5, sparse=False)
        expected.add(b'some bytes')

        for item in (bytearray(b'some bytes'), memoryview(b'some bytes')):
            hll = HyperLogLog(5, sparse=False)
            hll.add(item)
            self.assertEqual(hll.registers(), expected.registers())

    def test_add_releases_buffer(self):
        item = bytearray(b'some bytes')
        self.hll.add(item)
        item.append(1)  # raises BufferError if the export was not released

    def test_add_type_check(self):
        for item in (123, 1.5, None, ['a'], object()):
            with self.assertRaises(TypeError):
                self.hll.add(item)

    def test_add_non_contiguous_buffer(self):
        with self.assertRaises(BufferError):
            self.hll.add(memoryview(b'abcdef')[::2])

    def test_add_invalid_unicode(self):
        with self.assertRaises(UnicodeEncodeError):
            self.hll.add('\ud800')

    def test_add_argument_count(self):
        with self.assertRaises(TypeError):
            self.hll.add()

        with self.assertRaises(TypeError):
            self.hll.add('a', 'b')

        with self.assertRaises(TypeError):
            self.hll.add(data='a')

    def test_returns_none(self):
        for sparse in (True, False):
            hll = HyperLogLog(5, sparse=sparse)
            self.assertIsNone(hll.add('asdf'))
            self.assertIsNone(hll.add('asdf'))
            self.assertIsNone(hll.add('otherdata'))


class TestHyperLogLogConstructor(unittest.TestCase):

    def test_size_lower_bound(self):
        for i in range(-1, 2):
            with self.assertRaises(ValueError):
                HyperLogLog(i)

    def test_size_upper_bound(self):
        with self.assertRaises(ValueError):
            HyperLogLog(64)

    def test_registers_initialized_to_zero(self):
        hll = HyperLogLog(randint(2, 16))
        for i in range(hll.size()):
            self.assertEqual(hll.get_register(i), 0)

    def test_histogram_initialized_with_correct_counts(self):
        k = randint(2, 10)
        hll = HyperLogLog(k)
        hist = hll._histogram()
        self.assertEqual(sum(hist), 2**k)

    def test_p_sets_size(self):
        for i in range(2, 6):
            hll = HyperLogLog(i)
            self.assertEqual(hll.size(), 2**i)

    def test_setting_a_seed(self):
        hll = HyperLogLog(5, seed=4)
        self.assertEqual(hll.seed(), 4)

        hll2 = HyperLogLog(5, seed=20000)
        self.assertNotEqual(hll.hash('test'), hll2.hash('test'))


class TestPrecisionRange(unittest.TestCase):

    def test_out_of_range(self):
        # The large values equal 12 when truncated to 16 bits
        for p in (-1, 0, 1, 64, 2**16 + 12, 2**17 + 12, 12 - 2**16):
            for sparse in (True, False):
                with self.subTest(p=p, sparse=sparse):
                    with self.assertRaisesRegex(ValueError, 'p is out of range'):
                        HyperLogLog(p=p, sparse=sparse)

    def test_in_range(self):
        for p in (2, 12, 16):
            with self.subTest(p=p):
                self.assertEqual(HyperLogLog(p=p).size(), 2**p)


class TestLargePrecision(unittest.TestCase):

    def test_sparse_up_to_26(self):
        self.assertTrue(HyperLogLog(p=26)._get_meta()['is_sparse'])

    def test_registers_are_kept_around_the_sparse_limit(self):
        # Dense registers for p=27 take 96 MiB, but only touched pages are used
        for p in (26, 27):
            with self.subTest(p=p):
                hll = HyperLogLog(p=p)
                expected = {}
                for i in range(1000):
                    value = hll.hash(str(i))
                    index = value >> (64 - p)
                    rest = value & (2**(64 - p) - 1)
                    fsb = 64 - p - rest.bit_length() + 1
                    expected[index] = max(fsb, expected.get(index, 0))
                    hll.add(str(i))
                actual = {i: hll.get_register(i) for i in expected}
                self.assertEqual(actual, expected)

    def test_dense_above_26(self):
        for sparse in (True, False):
            hll = HyperLogLog(p=27, sparse=sparse)
            self.assertFalse(hll._get_meta()['is_sparse'])

    def test_sparse_state_above_26_is_rejected(self):
        hll = HyperLogLog(p=12)
        hll.add('data')
        state = legacy_state(hll, sparse=True)
        with self.assertRaisesRegex(ValueError, 'not supported for p > 26'):
            HyperLogLog(p=27).__setstate__(state)

    def test_counts_above_32_bits(self):
        # calloc() reserves the registers (1.5 and 3 GiB) without touching them
        for p in (31, 32):
            with self.subTest(p=p):
                try:
                    hll = HyperLogLog(p=p)
                except MemoryError:
                    self.skipTest('not enough memory')
                self.assertEqual(hll.size(), 2**p)
                self.assertEqual(hll._histogram()[0], 2**p)

    @unittest.skipUnless(sys.platform == 'linux', 'needs RLIMIT_AS')
    @unittest.skipIf('asan' in os.environ.get('LD_PRELOAD', ''),
                     'AddressSanitizer needs more memory than the limit')
    def test_pickle_out_of_memory(self):
        # The registers for p=29 take 384 MiB, so a copy is over the limit
        code = (
            'import resource\n'
            'from HLL import HyperLogLog\n'
            'resource.setrlimit(resource.RLIMIT_AS, (600 * 2**20,) * 2)\n'
            'hll = HyperLogLog(p=29)\n'
            'try:\n'
            '    hll.__reduce__()\n'
            'except MemoryError:\n'
            '    print("MemoryError")\n')
        result = subprocess.run([sys.executable, '-c', code],
                                capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout.strip()),
                         (0, 'MemoryError'), result.stderr)

    def test_size_calculation_does_not_overflow(self):
        # 6 * 2^63 is zero modulo 2^64
        for p in (61, 62, 63):
            for sparse in (True, False):
                with self.subTest(p=p, sparse=sparse):
                    with self.assertRaises(MemoryError):
                        HyperLogLog(p=p, sparse=sparse)


class TestReinitialize(unittest.TestCase):

    def test_init_replaces_the_previous_state(self):
        configs = [dict(p=8, sparse=True), dict(p=10, sparse=False), dict(p=27)]
        for first in configs:
            for second in configs:
                with self.subTest(first=first, second=second):
                    hll = HyperLogLog(**first)
                    hll.add_many(['a', 'b', 'c'])
                    hll.__init__(**second)
                    fresh = HyperLogLog(**second)
                    self.assertEqual(hll._get_meta(), fresh._get_meta())
                    self.assertEqual(hll._histogram(), fresh._histogram())
                    hll.add('d')
                    fresh.add('d')
                    # cardinality() also flushes the sparse buffer
                    self.assertEqual(hll.cardinality(), 1)
                    self.assertEqual(fresh.cardinality(), 1)
                    self.assertEqual(hll._histogram(), fresh._histogram())

    def test_rejected_arguments_leave_the_object_unchanged(self):
        hll = HyperLogLog(p=8)
        hll.add_many(['a', 'b', 'c'])
        with self.assertRaises(ValueError):
            hll.__init__(p=64)
        self.assertEqual(hll.size(), 2**8)
        self.assertEqual(hll.cardinality(), 3)


class TestInitialization(unittest.TestCase):

    def test_failed_reinitialization_keeps_the_object(self):
        for kwargs, error in ((dict(p=99), ValueError),
                              (dict(p=8, seed=-2**40), OverflowError),
                              (dict(p=8, max_sparse_buffer_size=2**60), MemoryError),
                              (dict(p=60), MemoryError)):
            for sparse in (True, False):
                hll = HyperLogLog(p=10, seed=5, sparse=sparse)
                hll.add_range(0, 100)
                before = hll.__reduce__()
                with self.subTest(kwargs=kwargs, sparse=sparse):
                    with self.assertRaises(error):
                        hll.__init__(**kwargs)
                    self.assertEqual(hll.__reduce__(), before)
                    hll.add_range(100, 100)
                    self.assertAlmostEqual(hll.cardinality(), 200, delta=30)

    def test_use_without_initialization(self):
        other = HyperLogLog(p=4)
        for call in (lambda h: h.add('x'), lambda h: h.add_many(['x']),
                     lambda h: h.add_range(0, 1), lambda h: h.cardinality(),
                     lambda h: h.registers(), lambda h: h.get_register(0),
                     lambda h: h._histogram(), lambda h: h.__reduce__(),
                     lambda h: h.__setstate__(other.__reduce__()[2]),
                     lambda h: h.to_bytes(), lambda h: h.reduce(2),
                     lambda h: h.hash('x'), lambda h: h.seed(), lambda h: h.size(),
                     lambda h: h == h, lambda h: other != h, lambda h: other | h,
                     lambda h: h | other, lambda h: h.union_cardinality(other),
                     lambda h: h.merge(HyperLogLog.__new__(HyperLogLog)),
                     lambda h: h.intersection_cardinality(h)):
            hll = HyperLogLog.__new__(HyperLogLog)
            with self.assertRaises(RuntimeError):
                call(hll)
        for method in (other.merge, other.intersection_cardinality):
            with self.assertRaises(RuntimeError):
                method(HyperLogLog.__new__(HyperLogLog))


class TestSeed(unittest.TestCase):

    def test_full_64_bit_range(self):
        for seed in (0, 2**31 - 1, 2**31, 2**32, 2**63 - 1, 2**63, 2**64 - 1):
            with self.subTest(seed=seed):
                self.assertEqual(HyperLogLog(5, seed=seed).seed(), seed)

    def test_high_bits_change_the_hash(self):
        low = HyperLogLog(5, seed=7)
        high = HyperLogLog(5, seed=7 + 2**32)
        self.assertNotEqual(low.hash('data'), high.hash('data'))

    def test_hash_matches_murmur64a(self):
        target = 0x0123456789abcdef
        for seed in (314, 2**31, 2**64 - 1):
            with self.subTest(seed=seed):
                key = murmur64a_preimage(target, seed)
                self.assertEqual(HyperLogLog(5, seed=seed).hash(key), target)

    def test_pickle_preserves_large_seeds(self):
        for seed in (2**31, 2**32 + 1, 2**64 - 1):
            for sparse in (True, False):
                with self.subTest(seed=seed, sparse=sparse):
                    hll = HyperLogLog(5, seed=seed, sparse=sparse)
                    hll.add('data')
                    restored = pickle.loads(pickle.dumps(hll))
                    self.assertEqual(restored.seed(), seed)
                    self.assertEqual(restored.hash('data'), hll.hash('data'))
                    self.assertEqual(restored.registers(), hll.registers())

    def test_negative_32_bit_seeds_keep_their_3x_meaning(self):
        # 3.x pickles hold these seeds as negative numbers
        self.assertEqual(HyperLogLog(5, seed=-1).seed(), 2**32 - 1)
        self.assertEqual(HyperLogLog(5, seed=-2**31).seed(), 2**31)

    def test_out_of_range(self):
        for seed in (2**64, 2**100, -2**31 - 1, -2**63, -2**100):
            with self.subTest(seed=seed):
                with self.assertRaisesRegex(OverflowError, 'seed must be'):
                    HyperLogLog(5, seed=seed)

    def test_type_check(self):
        for seed in (1.5, '1', None):
            with self.subTest(seed=seed):
                with self.assertRaises(TypeError):
                    HyperLogLog(5, seed=seed)


class TestSeedMismatch(unittest.TestCase):

    def pairs(self, seed_a, seed_b):
        """Every sparse/dense pairing of two sketches that share 100 of 300 elements."""
        pairs = []
        for sparse_a in (True, False):
            for sparse_b in (True, False):
                a = HyperLogLog(12, seed=seed_a, sparse=sparse_a)
                b = HyperLogLog(12, seed=seed_b, sparse=sparse_b)
                a.add_many([str(i) for i in range(200)])
                b.add_many([str(i) for i in range(100, 300)])
                pairs.append((a, b))
        return pairs

    def test_merge_rejects_different_seeds(self):
        for a, b in self.pairs(1, 2):
            before = a.registers(), b.registers(), a.cardinality()
            with self.assertRaisesRegex(ValueError, 'Unequal seeds'):
                a.merge(b)
            self.assertEqual((a.registers(), b.registers(), a.cardinality()), before)

    def test_intersection_rejects_different_seeds(self):
        for a, b in self.pairs(1, 2):
            with self.assertRaisesRegex(ValueError, 'Unequal seeds'):
                a.intersection_cardinality(b)

    def test_seeds_differing_only_in_high_bits(self):
        for a, b in self.pairs(1, 1 + 2**32):
            with self.assertRaisesRegex(ValueError, 'Unequal seeds'):
                a.merge(b)
            with self.assertRaisesRegex(ValueError, 'Unequal seeds'):
                a.intersection_cardinality(b)

    def test_equal_seeds(self):
        for a, b in self.pairs(2**40, 2**40):
            self.assertAlmostEqual(a.intersection_cardinality(b), 100, delta=20)
            a.merge(b)
            self.assertAlmostEqual(a.cardinality(), 300, delta=15)


def murmur64a_preimage(target, seed):
    """Returns the 8 byte key whose MurmurHash64A hash is `target`."""
    m = 0xc6a4a7935bd1e995
    mask = (1 << 64) - 1
    m_inv = pow(m, -1, 1 << 64)

    def unshift(x):
        return x ^ (x >> 47)

    h = unshift(target)
    h = (h * m_inv) & mask
    h = unshift(h)
    h = (h * m_inv) & mask
    k = h ^ seed ^ ((8 * m) & mask)
    k = (k * m_inv) & mask
    k = unshift(k)
    k = (k * m_inv) & mask

    return k.to_bytes(8, 'little')


@unittest.skipUnless(os.environ.get('HLL_TEST_LARGE'),
                     'set HLL_TEST_LARGE=1 to run tests that allocate over 4 GiB')
class TestLargeInput(unittest.TestCase):
    """Inputs of 2 GiB or more must be hashed in full."""

    @staticmethod
    def murmur64a_of_zeros(length, seed):
        """MurmurHash64A of `length` zero bytes, length a multiple of 8."""
        m = 0xc6a4a7935bd1e995
        mask = (1 << 64) - 1

        # Each zero block leaves h unchanged by the xor and multiplies it by m.
        h = seed ^ ((length * m) & mask)
        h = (h * pow(m, length // 8, 1 << 64)) & mask
        h ^= h >> 47
        h = (h * m) & mask
        h ^= h >> 47

        return h

    def test_hash_of_large_input(self):
        hll = HyperLogLog(5)

        for length in (2**10, 2**31, 2**32 + 8):
            data = bytes(length)
            expected = self.murmur64a_of_zeros(length, hll.seed())
            self.assertEqual(hll.hash(data), expected)
            del data

    def test_add_large_input(self):
        hll = HyperLogLog(5, sparse=False)
        other = HyperLogLog(5, sparse=False)
        hll.add(bytes(2**32 + 8))
        other.add(bytes(8))
        self.assertNotEqual(hll.registers(), other.registers())


class TestMaxRegisterValue(unittest.TestCase):
    """A hash whose bits after the index are all zero must produce the
    largest register value, 64 - p + 1, and must not disturb anything else."""

    def check(self, p, sparse, use_add_range=False):
        hll = HyperLogLog(p=p, sparse=sparse)
        index = 5 % hll.size()
        target = index << (64 - p)
        key = murmur64a_preimage(target, hll.seed())
        self.assertEqual(hll.hash(key), target)

        if use_add_range:
            hll.add_range(int.from_bytes(key, 'little'), 1)
        else:
            hll.add(key)

        expected = [0] * hll.size()
        expected[index] = 64 - p + 1
        self.assertEqual(list(hll.registers()), expected)

        histogram = hll._histogram()
        self.assertEqual(sum(histogram), hll.size())
        self.assertEqual(histogram[64 - p + 1], 1)
        self.assertEqual(histogram[0], hll.size() - 1)

    def test_dense(self):
        for p in (2, 3, 4, 8, 12, 16):
            self.check(p, sparse=False)

    def test_sparse(self):
        for p in (2, 3, 4, 8, 12, 16):
            self.check(p, sparse=True)

    def test_add_range(self):
        for sparse in (True, False):
            self.check(12, sparse=sparse, use_add_range=True)

    def test_survives_pickle_merge_and_dense_conversion(self):
        p = 8
        hll = HyperLogLog(p=p, sparse=True)
        key = murmur64a_preimage(5 << (64 - p), hll.seed())
        hll.add(key)

        restored = pickle.loads(pickle.dumps(hll))
        self.assertEqual(restored.get_register(5), 64 - p + 1)

        dense = HyperLogLog(p=p, sparse=False)
        dense.merge(hll)
        self.assertEqual(dense.get_register(5), 64 - p + 1)
        self.assertEqual(sum(dense._histogram()), dense.size())

        for i in range(5000):
            hll.add(str(i))

        self.assertEqual(hll.get_register(5), 64 - p + 1)
        self.assertEqual(sum(hll._histogram()), hll.size())


class TestSaturatedRegisterEstimate(unittest.TestCase):
    """The estimator's tau term uses the count of registers holding the
    largest value, 64 - p + 1."""

    @staticmethod
    def tau(x):
        if x == 0.0 or x == 1.0:
            return 0.0

        y = 1.0
        z = 1 - x

        while True:
            x = x ** 0.5
            z_prime = z
            y *= 0.5
            z -= (1 - x) ** 2 * y

            if z_prime == z:
                return z / 3

    def test_cardinality_with_saturated_register(self):
        for sparse in (True, False):
            hll = HyperLogLog(p=2, sparse=sparse)
            seed = hll.seed()

            # One register at the largest value, 63, and three at 62.
            hll.add(murmur64a_preimage(0 << 62, seed))

            for index in (1, 2, 3):
                hll.add(murmur64a_preimage((index << 62) | 1, seed))

            self.assertEqual(list(hll.registers()), [63, 62, 62, 62])

            m = 4.0
            z = m * self.tau((m - 1) / m)

            for k in range(62, 0, -1):
                z = 0.5 * (z + (3 if k == 62 else 0))

            expected = 0.7213475 * m * m / z
            estimate = hll.cardinality()
            self.assertLess(abs(estimate - expected) / expected, 1e-9)


class TestSetStateRebuildsHistogram(unittest.TestCase):
    """The histogram is derived from the registers when unpickling, so a
    serialized histogram that disagrees with the registers is ignored."""

    def check(self, sparse):
        hll = HyperLogLog(p=12, sparse=sparse)

        for i in range(100 if sparse else 5000):
            hll.add(str(i))

        cls, args, _ = hll.__reduce__()
        dump = legacy_state(hll, sparse)
        dump[7:72] = [0] * 65  # wipe the serialized histogram

        restored = cls(*args)
        restored.__setstate__(dump)
        self.assertEqual(restored._histogram(), hll._histogram())
        self.assertEqual(restored.registers(), hll.registers())

        for i in range(5000, 20000):
            hll.add(str(i))
            restored.add(str(i))

        self.assertEqual(restored._histogram(), hll._histogram())
        self.assertEqual(sum(restored._histogram()), restored.size())
        self.assertFalse(hll._get_meta()['is_sparse'])
        self.assertEqual(restored.cardinality(), hll.cardinality())

    def test_dense(self):
        self.check(sparse=False)

    def test_sparse(self):
        self.check(sparse=True)


class TestAddMany(unittest.TestCase):

    ITEMS = ['item-%d' % i for i in range(3000)]

    def expected(self, items, **kwargs):
        hll = HyperLogLog(**kwargs)

        for item in items:
            hll.add(item)

        return hll

    def check(self, iterable, items=None, **kwargs):
        expected = self.expected(self.ITEMS if items is None else items, **kwargs)
        hll = HyperLogLog(**kwargs)
        self.assertIsNone(hll.add_many(iterable))
        self.assertEqual(hll.registers(), expected.registers())
        self.assertEqual(hll._histogram(), expected._histogram())
        self.assertEqual(hll.cardinality(), expected.cardinality())

    def test_list(self):
        for sparse in (True, False):
            self.check(list(self.ITEMS), p=8, sparse=sparse)

    def test_tuple(self):
        for sparse in (True, False):
            self.check(tuple(self.ITEMS), p=8, sparse=sparse)

    def test_generator(self):
        for sparse in (True, False):
            self.check((item for item in self.ITEMS), p=8, sparse=sparse)

    def test_other_iterables(self):
        self.check(set(self.ITEMS), p=8)
        self.check(dict.fromkeys(self.ITEMS), p=8)
        self.check(iter(self.ITEMS), p=8)

        class MyList(list):
            pass

        self.check(MyList(self.ITEMS), p=8)

    def test_stays_sparse(self):
        items = self.ITEMS[:20]
        hll = HyperLogLog(p=14, sparse=True)
        hll.add_many(items)
        self.assertTrue(hll._get_meta()['is_sparse'])
        self.check(items, items=items, p=14, sparse=True)

    def test_mixed_element_types(self):
        items = ['a', b'b', bytearray(b'c'), memoryview(b'd'), 't\u00e9st']
        equivalent = [b'a', b'b', b'c', b'd', 't\u00e9st'.encode('utf-8')]
        self.check(items, items=equivalent, p=8, sparse=False)

    def test_empty(self):
        for iterable in ([], (), iter([])):
            hll = HyperLogLog(p=8)
            self.assertIsNone(hll.add_many(iterable))
            self.assertEqual(hll.cardinality(), 0)

    def test_invalidates_cached_cardinality(self):
        for sparse in (True, False):
            hll = HyperLogLog(p=8, sparse=sparse)
            hll.add_many(self.ITEMS[:10])
            before = hll.cardinality()
            hll.add_many(self.ITEMS[10:])
            self.assertGreater(hll.cardinality(), before)

    def test_single_element_argument_is_rejected(self):
        hll = HyperLogLog(p=8)

        for arg in ('abc', b'abc', bytearray(b'abc')):
            with self.assertRaises(TypeError):
                hll.add_many(arg)

        self.assertEqual(hll.cardinality(), 0)

    def test_non_iterable(self):
        hll = HyperLogLog(p=8)

        for arg in (123, None, 1.5):
            with self.assertRaises(TypeError):
                hll.add_many(arg)

    def test_argument_count(self):
        hll = HyperLogLog(p=8)

        with self.assertRaises(TypeError):
            hll.add_many()

        with self.assertRaises(TypeError):
            hll.add_many(['a'], ['b'])

    def test_bad_element_keeps_earlier_elements(self):
        for make in (list, tuple, iter):
            hll = HyperLogLog(p=8, sparse=False)

            with self.assertRaises(TypeError):
                hll.add_many(make(['a', 'b', 123, 'c']))

            expected = self.expected(['a', 'b'], p=8, sparse=False)
            self.assertEqual(hll.registers(), expected.registers())

    def test_iterator_exception_propagates(self):
        def items():
            yield 'a'
            yield 'b'
            raise KeyError('boom')

        hll = HyperLogLog(p=8, sparse=False)

        with self.assertRaises(KeyError):
            hll.add_many(items())

        expected = self.expected(['a', 'b'], p=8, sparse=False)
        self.assertEqual(hll.registers(), expected.registers())

    def test_list_mutated_while_adding(self):
        # Requires Python-level buffer exports (PEP 688).
        if sys.version_info < (3, 12):
            self.skipTest('requires Python 3.12')

        items = []

        class Shrinker:
            def __buffer__(self, flags):
                del items[1:]
                return memoryview(b'shrinker')

        items.extend([Shrinker()] + ['x%d' % i for i in range(1000)])
        hll = HyperLogLog(p=8, sparse=False)
        hll.add_many(items)

        expected = self.expected([b'shrinker'], p=8, sparse=False)
        self.assertEqual(hll.registers(), expected.registers())


class TestLegacyStateValidation(unittest.TestCase):
    """A 3.x state that does not describe a valid sketch is rejected and leaves
    the object unchanged."""

    def make(self, sparse):
        hll = HyperLogLog(p=12, sparse=sparse)
        hll.add_many(str(i) for i in range(100 if sparse else 5000))
        cls, args, _ = hll.__reduce__()

        # The estimate to expect is the one of the registers
        dense = HyperLogLog(p=12, sparse=False)
        dense.merge(hll)
        return dense, cls, args, legacy_state(hll, sparse)

    def assert_rejected(self, sparse, mutate, error=ValueError):
        hll, cls, args, dump = self.make(sparse)
        mutated = mutate(dump)
        dump = dump if mutated is None else mutated

        target = cls(*args)
        target.add('already here')
        registers = target.registers()
        histogram = target._histogram()

        with self.assertRaises(error):
            target.__setstate__(dump)

        self.assertEqual(target.registers(), registers)
        self.assertEqual(target._histogram(), histogram)
        target.add_many(str(i) for i in range(1000))
        self.assertEqual(sum(target._histogram()), target.size())

    def test_valid_state_round_trips(self):
        for sparse in (True, False):
            hll, cls, args, dump = self.make(sparse)
            target = cls(*args)
            target.__setstate__(dump)
            self.assertEqual(target.registers(), hll.registers())
            self.assertEqual(target._histogram(), hll._histogram())
            self.assertEqual(target.cardinality(), hll.cardinality())

    def test_setstate_twice(self):
        for sparse in (True, False):
            hll, cls, args, dump = self.make(sparse)
            target = cls(*args)
            target.__setstate__(dump)
            target.__setstate__(dump)
            self.assertEqual(target.registers(), hll.registers())

    def test_stale_cached_cardinality_is_not_restored(self):
        for sparse in (True, False):
            hll, cls, args, dump = self.make(sparse)
            dump[3] = 1       # is cached
            dump[4] = 123456  # a cached estimate that is wrong
            target = cls(*args)
            target.__setstate__(dump)
            self.assertEqual(target.cardinality(), hll.cardinality())

    def test_not_a_list(self):
        self.assert_rejected(False, lambda d: tuple(d), TypeError)
        self.assert_rejected(False, lambda d: 5, TypeError)

    def test_too_short(self):
        self.assert_rejected(False, lambda d: d[:10])
        self.assert_rejected(True, lambda d: d[:10])
        self.assert_rejected(False, lambda d: [])

    def test_wrong_number_of_registers(self):
        self.assert_rejected(False, lambda d: d[:-1])
        self.assert_rejected(False, lambda d: d + [0])
        self.assert_rejected(True, lambda d: d[:-1])
        self.assert_rejected(True, lambda d: d + [[4095, 1]])

    def test_representation_mismatch(self):
        def flip(d):
            d[0] = 1 - d[0]

        self.assert_rejected(False, flip)
        self.assert_rejected(True, flip)

    def test_dense_register_out_of_range(self):
        def setter(value):
            def mutate(d):
                d[72 + 1] = value
            return mutate

        self.assert_rejected(False, setter(54))  # largest valid value is 53
        self.assert_rejected(False, setter(64))
        self.assert_rejected(False, setter(2**40))
        self.assert_rejected(False, setter(-1), OverflowError)
        self.assert_rejected(False, setter('1'), TypeError)

    def test_sparse_register_invalid(self):
        def setter(pair, position=72):
            def mutate(d):
                d[position] = pair
            return mutate

        self.assert_rejected(True, setter([0, 0]))        # zero value
        self.assert_rejected(True, setter([0, 54]))       # value too large
        self.assert_rejected(True, setter([4096, 1], -1))  # index too large
        self.assert_rejected(True, setter((0, 1)))        # not a list
        self.assert_rejected(True, setter([0]))
        self.assert_rejected(True, setter(['a', 1]), TypeError)

    def test_sparse_registers_out_of_order(self):
        def swap(d):
            d[72], d[73] = d[73], d[72]

        def duplicate(d):
            d[73] = list(d[72])

        self.assert_rejected(True, swap)
        self.assert_rejected(True, duplicate)

    def test_sparse_count_too_large(self):
        def mutate(d):
            d[2] = 2**12 + 1
            return d[:72] + [[i, 1] for i in range(2**12)] + [[0, 1]]

        self.assert_rejected(True, mutate)

    def test_empty_sparse_state_stays_sparse(self):
        hll = HyperLogLog(p=12)
        hll.__setstate__(legacy_state(HyperLogLog(p=12), sparse=True))
        self.assertTrue(hll._get_meta()['is_sparse'])
        hll.add_many(['a', 'b'])
        self.assertEqual(hll.cardinality(), 2)

    def test_loads_a_pickle_written_by_3_0(self):
        # HyperLogLog(p=4, seed=-1) with 'a', 'b' and 'c' added
        data = (
            '800495d9000000000000008c03484c4c948c0b48797065724c6f674c6f679493944b'
            '044affffffff4b00879452945d94284b004b034b004b004b004b004b004b0d4b004b'
            '024b004b004b004b014b004b004b004b004b004b004b004b004b004b004b004b004b'
            '004b004b004b004b004b004b004b004b004b004b004b004b004b004b004b004b004b'
            '004b004b004b004b004b004b004b004b004b004b004b004b004b004b004b004b004b'
            '004b004b004b004b004b004b004b004b004b004b004b004b004b004b004b004b004b'
            '064b004b024b004b024b004b004b004b004b004b0065622e')
        hll = pickle.loads(bytes.fromhex(data))
        expected = HyperLogLog(p=4, seed=2**32 - 1)
        expected.add_many(['a', 'b', 'c'])
        self.assertEqual(hll.seed(), 2**32 - 1)
        self.assertEqual(hll.registers(), expected.registers())
        self.assertFalse(hll._get_meta()['is_sparse'])
        hll.merge(expected)
        self.assertEqual(hll.registers(), expected.registers())

    def test_empty_sparse_round_trip(self):
        hll = HyperLogLog(p=12, sparse=True)
        restored = pickle.loads(pickle.dumps(hll))
        self.assertEqual(restored.cardinality(), 0)
        restored.add_many(str(i) for i in range(5000))
        hll.add_many(str(i) for i in range(5000))
        self.assertEqual(restored.registers(), hll.registers())


class TestState(unittest.TestCase):
    """The format of to_bytes(), which is also used for pickles."""

    def make(self, sparse):
        hll = HyperLogLog(p=12, sparse=sparse)
        hll.add_many(str(i) for i in range(100 if sparse else 5000))
        return hll, hll.__reduce__()

    def test_round_trip(self):
        for sparse in (True, False):
            for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
                with self.subTest(sparse=sparse, protocol=protocol):
                    hll, _ = self.make(sparse)
                    restored = pickle.loads(pickle.dumps(hll, protocol))
                    self.assertEqual(restored._get_meta()['is_sparse'], sparse)
                    self.assertEqual(restored._get_meta()['added'], hll._get_meta()['added'])
                    self.assertEqual(restored.registers(), hll.registers())
                    self.assertEqual(restored.cardinality(), hll.cardinality())

                    hll.add_many(str(i) for i in range(5000, 9000))
                    restored.add_many(str(i) for i in range(5000, 9000))
                    self.assertEqual(restored._histogram(), hll._histogram())
                    self.assertEqual(restored.cardinality(), hll.cardinality())

    def test_layout(self):
        hll = HyperLogLog(p=8, seed=5)
        # First 26 bits 1 and 0x2000003, first set bits after them 2 and 38
        for target in (1 << 38 | 1 << 36, 0x2000003 << 38 | 1):
            hll.add(murmur64a_preimage(target, 5))
        tokens = (1 << 6 | 2).to_bytes(4, 'little') + (0x2000003 << 6 | 38).to_bytes(4, 'little')
        self.assertEqual(hll.to_bytes(), serialize(8, tokens, seed=5, added=2))
        self.assertEqual(hll.__reduce__(), (HyperLogLog, (8, 5), hll.to_bytes()))

        hll = HyperLogLog(p=2, sparse=False)
        self.assertEqual(hll.to_bytes(), serialize(2, bytes(3), sparse=False))

    def test_format_does_not_change(self):
        # Stored sketches must stay readable. If this fails, FORMAT_VERSION must
        # change and from_bytes() must still read these.
        for kwargs, count, expected in (
                (dict(p=12), 2,
                 '484c4c01000c01003a0100000000000002000000000000000000000000000000'
                 '0800000000000000423d798681acd7f9'),
                (dict(p=2, seed=2**64 - 1, sparse=False), 100,
                 '484c4c0100020000ffffffffffffffff6400000000000000493dc649f3055a40'
                 '0300000000000000186246'),
                (dict(p=12, fingerprints=True), 2,
                 '484c4c01000c01063a0100000000000002000000000000000000000000000000'
                 '0800000000000000403079865aa0d7f9'),
                (dict(p=2, sparse=False, fingerprints=True), 100,
                 '484c4c01000200063a0100000000000064000000000000000cc7c38896775e40'
                 '060000000000000017015d14f1a5')):
            with self.subTest(**kwargs):
                hll = HyperLogLog(**kwargs)
                hll.add_many(str(i) for i in range(count))
                self.assertEqual(hll.to_bytes().hex(), expected)
                restored = HyperLogLog.from_bytes(bytes.fromhex(expected))
                self.assertEqual(restored.registers(), hll.registers())
                self.assertEqual(restored.cardinality(), hll.cardinality())
                self.assertEqual(restored.to_bytes(), hll.to_bytes())

    def test_invalid_states_are_rejected(self):
        def token(index, fsb):
            return (index << 6 | fsb).to_bytes(4, 'little')

        tokens = token(1, 1) + token(2, 39)
        good = serialize(12, tokens)
        dense = serialize(12, bytes(3072), sparse=False)

        def patch(data, offset, value):
            return data[:offset] + bytes([value]) + data[offset + 1:]

        self.assertEqual(HyperLogLog.from_bytes(good).cardinality(), 2)
        self.assertEqual(HyperLogLog.from_bytes(dense).cardinality(), 0)

        cases = [good[:n] for n in range(len(good))]
        cases += [good + b'\0', good + tokens, dense[:-1], dense + b'\0', b'x'*100]
        cases += [patch(good, 0, 0), patch(good, 3, 0), patch(good, 3, 2)]
        for data in (good, dense):
            cases += [patch(data, 4, 1), patch(data, 5, 1), patch(data, 5, 0),
                      patch(data, 5, 64), patch(data, 5, 255), patch(data, 6, 2),
                      patch(data, 7, 1), patch(data, 7, 5), patch(data, 7, 7),
                      patch(data, 7, 255), patch(data, 39, 255)]
        cases += [patch(good, 5, 27), patch(good, 6, 0), patch(dense, 6, 1),
                  patch(dense, 7, 6), patch(dense, 5, 11), patch(dense, 5, 13),
                  patch(dense, 5, 63),
                  serialize(12, token(2, 1) + token(1, 1)),
                  serialize(12, token(1, 1) + token(1, 2)),
                  serialize(12, token(1, 0)),
                  serialize(12, token(1, 40)),
                  serialize(12, tokens, martingale=1.0),
                  serialize(12, b'\xff'*3072, sparse=False),
                  serialize(12, bytes(3072), sparse=False, martingale=-1.0),
                  serialize(12, bytes(3072), sparse=False, martingale=float('nan'))]

        for data in cases:
            for sparse in (True, False):
                with self.subTest(sparse=sparse, data=data[:60], length=len(data)):
                    hll = HyperLogLog(p=11, seed=7, sparse=sparse)
                    hll.add_many(['a', 'b'])
                    before = hll.to_bytes()
                    with self.assertRaises(ValueError):
                        hll.__setstate__(data)
                    with self.assertRaises(ValueError):
                        HyperLogLog.from_bytes(data)
                    self.assertEqual(hll.to_bytes(), before)
                    hll.add('c')
                    self.assertEqual(hll.cardinality(), 3)

    def test_random_bytes(self):
        # Must either be rejected or give a sketch that works
        rnd = random.Random(1)
        accepted = 0
        for i in range(20000):
            source = HyperLogLog(p=rnd.randint(2, 6), sparse=rnd.random() < 0.5,
                                 fingerprints=rnd.random() < 0.5)
            source.add_range(0, rnd.randint(0, 30))
            data = bytearray(source.to_bytes())
            for _ in range(rnd.randint(1, 3)):
                data[rnd.randrange(3, len(data))] = rnd.randrange(256)
            try:
                hll = HyperLogLog.from_bytes(data)
            except ValueError:
                continue
            accepted += 1
            hll.add_range(100, 30)
            hll.cardinality()
            hll.merge(HyperLogLog.from_bytes(hll.to_bytes()))
            self.assertEqual(sum(hll._histogram()), hll.size())
            self.assertEqual([hll.registers().count(i) for i in range(65)], hll._histogram())
        self.assertGreater(accepted, 1000)

    def test_from_bytes_arguments(self):
        hll = HyperLogLog(p=4, seed=9)
        hll.add('x')
        data = hll.to_bytes()
        for view in (bytearray(data), memoryview(data)):
            self.assertEqual(HyperLogLog.from_bytes(view).to_bytes(), data)
        for value in ('x', None, 5, [1]):
            with self.assertRaises(TypeError):
                HyperLogLog.from_bytes(value)

    def test_subclass(self):
        class Named(HyperLogLog):
            def __init__(self, *args):
                super().__init__(*args)
                self.name = 'x'

        class Other(HyperLogLog):
            def __new__(cls, *args):
                return 5

        hll = Named(5, 6)
        hll.add('a')
        for restored in (Named.from_bytes(hll.to_bytes()), hll.from_bytes(hll.to_bytes())):
            self.assertIs(type(restored), Named)
            self.assertEqual((restored.name, restored.to_bytes()), ('x', hll.to_bytes()))
        with self.assertRaises(TypeError):
            Other.from_bytes(hll.to_bytes())

    def test_state_replaces_everything(self):
        source = HyperLogLog(p=9, seed=77, fingerprints=True)
        for n in (10, 5000):
            source.add_range(0, n)
            for kwargs in (dict(p=4), dict(p=14, sparse=False)):
                hll = HyperLogLog(**kwargs)
                hll.add_range(0, 1000)
                hll.__setstate__(source.to_bytes())
                self.assertEqual(hll.to_bytes(), source.to_bytes())
                self.assertEqual((hll.size(), hll.seed()), (512, 77))
                hll.add_range(5000, 5000)
                self.assertAlmostEqual(hll.cardinality(), 5000 + n, delta=1500)

    @unittest.skipUnless(sys.platform == 'linux', 'needs /proc and RLIMIT_AS')
    def test_out_of_memory_keeps_the_object(self):
        # The switch to 6 MiB of dense registers fails for some of these limits
        code = (
            'import array, resource, struct, sys\n'
            'from HLL import HyperLogLog\n'
            '# 2^21 tokens, i << 6 | 1. Leaves no freed memory that could be used again\n'
            'data = array.array("I", range(1, 2**27, 64))\n'
            'if sys.byteorder == "big":\n'
            '    data.byteswap()\n'
            'data = data.tobytes()\n'
            'data = struct.pack("<3sBBBBBQQdQ", b"HLL", 1, 0, 23, 1, 0, 9, 0, 0.0,\n'
            '                   len(data)) + data\n'
            'hll = HyperLogLog(p=4)\n'
            'hll.add("x")\n'
            'before = hll.to_bytes()\n'
            'failed = 0\n'
            'for extra in range(24):\n'
            '    with open("/proc/self/statm") as f:\n'
            '        used = int(f.read().split()[0]) * resource.getpagesize()\n'
            '    resource.setrlimit(resource.RLIMIT_AS, (used + extra * 2**20, -1))\n'
            '    try:\n'
            '        hll.__setstate__(data)\n'
            '        loaded = True\n'
            '    except MemoryError:\n'
            '        loaded = False\n'
            '    # Python needs memory too, for example to read the file above\n'
            '    resource.setrlimit(resource.RLIMIT_AS, (-1, -1))\n'
            '    if loaded:\n'
            '        break\n'
            '    failed += 1\n'
            '    assert hll.to_bytes() == before\n'
            'assert failed > 2 and hll.size() == 2**23, failed\n'
        )
        subprocess.run([sys.executable, '-c', code], check=True,
                       cwd=os.path.dirname(os.path.abspath(HLL.__file__)))

    @unittest.skipUnless(sys.platform == 'linux', 'needs /proc and RLIMIT_AS')
    def test_out_of_memory_in_switch_to_dense_is_retried(self):
        # Reading the sketch merges the buffered tokens and then allocates 3 MiB
        # of dense registers, which fails for some of these limits. Each limit
        # gets a new process, because freed memory would be used again.
        code = (
            'import resource, sys\n'
            'from HLL import HyperLogLog\n'
            'expected = HyperLogLog(p=22)\n'
            'expected.add_range(0, 800000)\n'
            'expected = expected.to_bytes()\n'
            'hll = HyperLogLog(p=22, max_sparse_buffer_size=900000)\n'
            'hll.add_range(0, 800000)\n'
            'with open("/proc/self/statm") as f:\n'
            '    used = int(f.read().split()[0]) * resource.getpagesize()\n'
            'limit = used + int(sys.argv[1]) * 2**20\n'
            'resource.setrlimit(resource.RLIMIT_AS, (limit, -1))\n'
            'try:\n'
            '    hll.cardinality()\n'
            '    result = "read"\n'
            'except MemoryError:\n'
            '    result = "failed"\n'
            'resource.setrlimit(resource.RLIMIT_AS, (-1, -1))\n'
            'assert hll.to_bytes() == expected\n'
            'print(result)\n'
        )
        results = []
        for extra in range(16):
            result = subprocess.run([sys.executable, '-c', code, str(extra)],
                                    capture_output=True, text=True,
                                    cwd=os.path.dirname(os.path.abspath(HLL.__file__)))
            self.assertEqual(result.returncode, 0, (extra, result.stderr))
            results.append(result.stdout.strip())
        self.assertIn('failed', results)
        self.assertEqual(results[-1], 'read')

    def test_too_many_tokens_become_dense(self):
        tokens = b''.join((i << 6 | 1).to_bytes(4, 'little') for i in range(5000))
        hll = HyperLogLog.from_bytes(serialize(12, tokens))
        self.assertFalse(hll._get_meta()['is_sparse'])
        self.assertEqual(sum(hll._histogram()), hll.size())


class TestTokens(unittest.TestCase):
    """While a sketch is sparse it stores hash tokens instead of registers."""

    def test_small_counts_are_nearly_exact(self):
        for p, counts in ((12, (1, 10, 100, 768)), (14, (1000, 3072)), (18, (40000,))):
            for n in counts:
                for seed in range(5):
                    with self.subTest(p=p, n=n, seed=seed):
                        hll = HyperLogLog(p=p, seed=seed)
                        hll.add_range(0, n)
                        # About n^2/2^27 pairs of elements share a token index
                        self.assertAlmostEqual(
                            hll.cardinality(), n, delta=1 + 5*n**2/2**27)
                        self.assertTrue(hll._get_meta()['is_sparse'])

    def test_registers_match_dense(self):
        for p in list(range(2, 17)) + [20]:
            for n in (1, 5, 50, 700, 5000):
                with self.subTest(p=p, n=n):
                    sparse = HyperLogLog(p=p)
                    dense = HyperLogLog(p=p, sparse=False)
                    sparse.add_range(0, n)
                    dense.add_range(0, n)
                    self.assertEqual(sparse.registers(), dense.registers())
                    self.assertEqual(sparse._histogram(), dense._histogram())
                    for i in range(0, dense.size(), 1 + dense.size() // 500):
                        self.assertEqual(sparse.get_register(i), dense.get_register(i))

    def test_register_derived_from_token(self):
        # Hashes chosen so the first set bit after the register index falls
        # inside, at the end of, or after the 26 bits, or does not exist
        for p in (2, 12, 25, 26):
            for position in (1, 26 - p, 27 - p, 28 - p, 64 - p, 65 - p):
                if position < 1:
                    continue
                with self.subTest(p=p, position=position):
                    index = 2**p - 2
                    target = index << (64 - p)
                    if position <= 64 - p:
                        target |= 1 << (64 - p - position)
                    hll = HyperLogLog(p=p, sparse=True)
                    hll.add(murmur64a_preimage(target, hll.seed()))
                    self.assertEqual(hll.get_register(index), position)
                    self.assertEqual(hll.get_register(index - 1), 0)
                    self.assertEqual(hll.get_register(index + 1), 0)
                    self.assertEqual(hll._histogram()[position], 1)

    def test_same_index_keeps_the_highest_value(self):
        for order in ((3, 7), (7, 3)):
            for flush in (True, False):
                hll = HyperLogLog(p=26)
                for position in order:
                    target = 9 << 38 | 1 << (38 - position)
                    hll.add(murmur64a_preimage(target, hll.seed()))
                    if flush:
                        hll.cardinality()
                self.assertEqual(hll.get_register(9), 7)
                self.assertEqual(hll.cardinality(), 1)

    def test_estimate_depends_only_on_the_elements(self):
        for p in (4, 8, 12):
            limit = 3 * 2**p // 16
            for n in (limit - 1, limit, limit + 1, limit + 2):
                items = [str(i) for i in range(n)]
                reference = HyperLogLog(p=p)
                reference.add_many(items)
                expected = reference.cardinality()
                sparse = reference._get_meta()['is_sparse']
                self.assertEqual(sparse, n <= limit)

                shuffled = random.sample(items, n)
                queried = HyperLogLog(p=p)
                for item in shuffled + shuffled:
                    queried.add(item)
                    queried.cardinality()

                small_buffer = HyperLogLog(p=p, max_sparse_buffer_size=1)
                small_buffer.add_many(shuffled)

                merged = HyperLogLog(p=p)
                for start in range(3):
                    part = HyperLogLog(p=p)
                    part.add_many(items[start::3] + items[:n // 2])
                    merged.merge(pickle.loads(pickle.dumps(part)))

                for hll in (queried, small_buffer, merged):
                    with self.subTest(p=p, n=n):
                        self.assertEqual(hll.cardinality(), expected)
                        self.assertEqual(hll._get_meta()['is_sparse'], sparse)

    def test_merging_overlapping_sketches_stays_sparse(self):
        a = HyperLogLog(p=12)
        a.add_range(0, 700)
        for _ in range(3):
            b = HyperLogLog(p=12)
            b.add_range(0, 700)
            a.merge(b)
        a.merge(a)
        self.assertTrue(a._get_meta()['is_sparse'])
        self.assertAlmostEqual(a.cardinality(), 700, delta=1)

    def test_merge_mixed_representations(self):
        expected = HyperLogLog(p=10, sparse=False)
        expected.add_range(0, 150)
        for sparse_a in (True, False):
            for sparse_b in (True, False):
                with self.subTest(sparse_a=sparse_a, sparse_b=sparse_b):
                    a = HyperLogLog(p=10, sparse=sparse_a)
                    b = HyperLogLog(p=10, sparse=sparse_b)
                    a.add_range(0, 100)
                    b.add_range(50, 100)
                    before = b.registers()
                    a.merge(b)
                    self.assertEqual(a.registers(), expected.registers())
                    self.assertEqual(a._histogram(), expected._histogram())
                    self.assertEqual(b.registers(), before)
                    self.assertEqual(a._get_meta()['is_sparse'], sparse_a and sparse_b)

    def test_array_does_not_outgrow_dense(self):
        hll = HyperLogLog(p=12, max_sparse_buffer_size=10)
        for i in range(768):
            hll.add(str(i))
            self.assertLessEqual(4 * hll._get_meta()['sparse_capacity'], 3073)

    def test_buffer_size_does_not_overflow(self):
        # 4 * 2^62 is zero modulo 2^64
        for size in (2**62, 2**62 + 1, 2**64 - 1):
            with self.subTest(size=size):
                with self.assertRaises(MemoryError):
                    HyperLogLog(p=12, max_sparse_buffer_size=size)

    def test_smallest_list_size(self):
        hll = HyperLogLog(p=12, max_sparse_list_size=1)
        self.assertEqual(hll._get_meta()['max_buffer_size'], 1)
        hll.add_many(['a', 'b', 'c'])
        self.assertEqual(hll.cardinality(), 3)


class TestSparseIntersection(unittest.TestCase):

    def pair(self, p, n, m, overlap, sparse=(True, True), seed=314):
        """Sketches of n and m elements with the given number in common."""
        a = HyperLogLog(p=p, seed=seed, sparse=sparse[0])
        b = HyperLogLog(p=p, seed=seed, sparse=sparse[1])
        a.add_range(0, n)
        b.add_range(n - overlap, m)
        return a, b

    def test_nearly_exact(self):
        for n, m, overlap in ((700, 700, 0), (700, 700, 1), (700, 700, 350),
                              (700, 700, 700), (700, 5, 3), (1, 1, 1), (768, 768, 10)):
            for seed in range(10):
                with self.subTest(n=n, m=m, overlap=overlap, seed=seed):
                    a, b = self.pair(12, n, m, overlap, seed=seed)
                    self.assertAlmostEqual(a.intersection_cardinality(b), overlap, delta=1)
                    self.assertEqual(a.intersection_cardinality(b),
                                     b.intersection_cardinality(a))
                    self.assertTrue(a._get_meta()['is_sparse'] and b._get_meta()['is_sparse'])

    def test_corrects_for_shared_indexes(self):
        # Without a correction about 150000^2 / 2^26 = 335 elements would
        # appear to be in common
        a, b = self.pair(20, 150000, 150000, 0)
        self.assertTrue(a._get_meta()['is_sparse'])
        self.assertLess(a.intersection_cardinality(b), 100)
        a, b = self.pair(20, 150000, 150000, 5000)
        self.assertAlmostEqual(a.intersection_cardinality(b), 5000, delta=100)

    def test_empty(self):
        a, b = self.pair(12, 100, 0, 0)
        self.assertEqual(a.intersection_cardinality(b), 0)
        self.assertEqual(b.intersection_cardinality(a), 0)
        self.assertEqual(b.intersection_cardinality(b), 0)

    def test_with_itself_equals_cardinality(self):
        for p, n in ((12, 700), (20, 150000)):
            a = HyperLogLog(p=p)
            a.add_range(0, n)
            self.assertEqual(a.intersection_cardinality(a), a.cardinality())

    def test_buffered_elements_are_included(self):
        a, b = self.pair(12, 20, 20, 10)
        self.assertGreater(a._get_meta()['buffer_size'], 0)
        self.assertEqual(a.intersection_cardinality(b), 10)

    def test_does_not_modify_the_sketches(self):
        a, b = self.pair(12, 700, 700, 100)
        before = a.registers(), b.registers(), a.cardinality(), b.cardinality()
        a.intersection_cardinality(b)
        self.assertEqual(
            (a.registers(), b.registers(), a.cardinality(), b.cardinality()), before)

    def test_mixed_representations(self):
        # The registers are the same as if both were dense, only the size of
        # the sparse sketch is known better
        both_dense = self.pair(12, 700, 700, 350, (False, False))
        expected = both_dense[0].intersection_cardinality(both_dense[1])
        for sparse in ((True, False), (False, True)):
            a, b = self.pair(12, 700, 700, 350, sparse)
            self.assertAlmostEqual(a.intersection_cardinality(b), expected, delta=10)

    def test_sparse_contained_in_dense_is_nearly_exact(self):
        for seed in range(20):
            a, b = self.pair(12, 700, 100000, 700, (True, False), seed)
            self.assertAlmostEqual(a.intersection_cardinality(b), 700, delta=2)
            self.assertAlmostEqual(b.intersection_cardinality(a), 700, delta=2)


class TestJointLikelihood(unittest.TestCase):

    def typical_miss(self, p, n, m, overlap, trials=100):
        total = 0
        for seed in range(trials):
            a = HyperLogLog(p=p, seed=seed, sparse=False)
            b = HyperLogLog(p=p, seed=seed, sparse=False)
            a.add_range(0, n)
            b.add_range(n - overlap, m)
            total += (a.intersection_cardinality(b) - overlap)**2
        return math.sqrt(total/trials)

    def from_registers(self, p, values):
        """A dense sketch with the given register values."""
        bits = ''.join(format(value, '06b') for value in values)
        data = int(bits, 2) << (-len(bits) % 8)
        hll = HyperLogLog.from_bytes(serialize(
            p, data.to_bytes((len(bits) + 7)//8, 'big'), sparse=False))
        self.assertEqual(list(hll.registers()), list(values))
        return hll

    def test_error(self):
        # The limits lie between the errors of this estimator and those of the
        # closed form used before
        for p, n, m, overlap, limit in ((12, 100000, 100000, 0, 900),
                                        (12, 100000, 100000, 2000, 1300),
                                        (12, 100000, 100000, 20000, 1500),
                                        (12, 4000, 200000, 2000, 330),
                                        (10, 50000, 50000, 1000, 1200)):
            with self.subTest(p=p, n=n, m=m, overlap=overlap):
                self.assertLess(self.typical_miss(p, n, m, overlap), limit)

    def test_unusual_registers(self):
        rnd = random.Random(1)
        for _ in range(3000):
            p = rnd.randint(2, 6)
            size, top = 2**p, 65 - p
            sketches = []
            for _ in range(2):
                low = rnd.choice((0, 0, rnd.randint(0, top), top))
                high = rnd.choice((low, top, min(top, low + 3)))
                sketches.append(self.from_registers(
                    p, [rnd.randint(low, high) for _ in range(size)]))
            a, b = sketches
            result = a.intersection_cardinality(b)
            self.assertEqual(result, b.intersection_cardinality(a))
            smaller = min(a.cardinality(), b.cardinality())
            self.assertLessEqual(result, smaller + 1 + smaller//10**9)

    def test_saturated_registers(self):
        full = self.from_registers(4, [61]*16)
        self.assertEqual(full.intersection_cardinality(full), 2**64 - 1)
        empty = HyperLogLog(p=4, sparse=False)
        self.assertEqual(full.intersection_cardinality(empty), 0)

    def test_with_itself_equals_cardinality(self):
        for p in (2, 4, 12, 14):
            hll = HyperLogLog(p=p, sparse=False)
            hll.add_range(0, 100000)
            self.assertAlmostEqual(hll.intersection_cardinality(hll), hll.cardinality(), delta=1)


class TestMartingaleIntersection(unittest.TestCase):

    def pair(self, p, n, m, overlap, seed=314, **kwargs):
        a = HyperLogLog(p=p, seed=seed, **kwargs)
        b = HyperLogLog(p=p, seed=seed, **kwargs)
        a.add_range(0, n)
        b.add_range(n - overlap, m)
        return a, b

    def test_less_error_for_large_intersections(self):
        for fingerprints, limit in ((False, 0.9), (True, 0.85)):
            default = martingale = 0
            for seed in range(400):
                a, b = self.pair(10, 20000, 20000, 18000, seed, sparse=False,
                                 fingerprints=fingerprints)
                default += (a.intersection_cardinality(b) - 18000)**2
                result = a.intersection_cardinality(b, method='martingale')
                self.assertEqual(result, b.intersection_cardinality(a, 'martingale'))
                martingale += (result - 18000)**2
            with self.subTest(fingerprints=fingerprints):
                self.assertLess(math.sqrt(martingale/default), limit)

    def test_with_itself_equals_cardinality(self):
        hll = HyperLogLog(p=12, sparse=False)
        hll.add_range(0, 100000)
        self.assertAlmostEqual(hll.intersection_cardinality(hll, method='martingale'),
                               hll.cardinality(method='martingale'), delta=1)

    def test_same_as_default_if_sparse(self):
        a, b = self.pair(12, 700, 700, 70)
        self.assertEqual(a.intersection_cardinality(b, method='martingale'),
                         a.intersection_cardinality(b))

    def test_same_as_default_after_merge(self):
        # A merge resets the martingale estimate to the default one
        a, b = self.pair(12, 50000, 50000, 30000, sparse=False)
        c, d = (HyperLogLog(p=12, sparse=False) for _ in range(2))
        c.merge(a)
        d.merge(b)
        self.assertNotEqual(a.intersection_cardinality(b, 'martingale'),
                            a.intersection_cardinality(b))
        self.assertEqual(c.intersection_cardinality(d, 'martingale'),
                         a.intersection_cardinality(b))

    def test_arguments(self):
        a, b = self.pair(4, 1000, 1000, 500)
        expected = a.intersection_cardinality(b)
        self.assertEqual(a.intersection_cardinality(b, 'default'), expected)
        self.assertEqual(a.intersection_cardinality(other=b, method='default'), expected)
        for args, kwargs, error in (((), {}, TypeError), ((b, 'x'), {}, ValueError),
                                    ((b, None), {}, TypeError), ((b, 1), {}, TypeError),
                                    ((b, 'default', 1), {}, TypeError),
                                    ((b,), {'methods': 'default'}, TypeError)):
            with self.subTest(args=args, kwargs=kwargs):
                with self.assertRaises(error):
                    a.intersection_cardinality(*args, **kwargs)

    def test_unusual_estimates(self):
        # The state is only checked for negative numbers and NaN
        for x in (0.0, 5e-324, 1e-300, 1e300, float('inf')):
            for y in (0.0, 5e-324, 1000.0, float('inf')):
                a, b = self.pair(4, 1000, 1000, 500, sparse=False)
                a, b = (HyperLogLog.from_bytes(
                    hll.to_bytes()[:24] + struct.pack('<d', z) + hll.to_bytes()[32:])
                    for hll, z in ((a, x), (b, y)))
                result = a.intersection_cardinality(b, 'martingale')
                self.assertEqual(result, b.intersection_cardinality(a, 'martingale'))
                self.assertLessEqual(result, min(x, y) + 1)


class TestDifferentPrecision(unittest.TestCase):
    """Combining sketches with different p, by reducing the larger one."""

    def make(self, p, start, count, **kwargs):
        hll = HyperLogLog(p=p, **kwargs)
        hll.add_range(start, count)
        return hll

    def test_reduce_gives_the_registers_of_a_smaller_sketch(self):
        for p, small in ((4, 2), (10, 9), (10, 4), (14, 10), (12, 12), (16, 2)):
            for count in (0, 1, 50, 3000, 40000):
                for sparse in (True, False):
                    with self.subTest(p=p, small=small, count=count, sparse=sparse):
                        hll = self.make(p, 0, count, sparse=sparse)
                        before = hll.to_bytes()
                        reduced = hll.reduce(small)
                        expected = self.make(small, 0, count, sparse=sparse)
                        self.assertEqual(reduced.size(), 2**small)
                        self.assertEqual(reduced.registers(), expected.registers())
                        self.assertEqual(reduced._histogram(), expected._histogram())
                        self.assertEqual(hll.to_bytes(), before)
                        if sparse == hll._get_meta()['is_sparse']:
                            self.assertEqual(reduced.cardinality(), expected.cardinality())
                        # It must keep working
                        for x in (reduced, expected):
                            x.add_range(10**6, 5000)
                        self.assertEqual(reduced.registers(), expected.registers())
                        self.assertEqual(reduced._histogram(), expected._histogram())

    def test_reduce_the_largest_ranks(self):
        # All bits after the index are zero, or only the last one is set
        for p, small in ((4, 2), (8, 3), (18, 6), (26, 5)):
            for index in (0, 1, 2**(p - small) - 1, 2**(p - small), 2**p - 1):
                for rest in (0, 1):
                    element = murmur64a_preimage(index << (64 - p) | rest, 314)
                    for sparse in (True, False) if p < 20 else (True,):
                        for fingerprints in (True, False) if p < 20 else (False,):
                            hll, expected = (HyperLogLog(p=x, sparse=sparse, fingerprints=fingerprints)
                                             for x in (p, small))
                            hll.add(element)
                            expected.add(element)
                            reduced = hll.reduce(small)
                            self.assertEqual(reduced.registers(), expected.registers())
                            if reduced._get_meta()['is_sparse'] == expected._get_meta()['is_sparse']:
                                self.assertEqual(reduced.to_bytes()[40:], expected.to_bytes()[40:])

    def test_reduce_sparse_keeps_the_tokens(self):
        for fingerprints in (True, False):
            hll = self.make(16, 0, 500, fingerprints=fingerprints)
            expected = self.make(12, 0, 500, fingerprints=fingerprints)
            self.assertEqual(hll.reduce(12).to_bytes(), expected.to_bytes())
            # Becomes dense if there are too many tokens for the new size
            reduced, expected = hll.reduce(5), self.make(5, 0, 500, fingerprints=fingerprints)
            self.assertFalse(reduced._get_meta()['is_sparse'])
            self.assertEqual(reduced.registers(), expected.registers())
            self.assertAlmostEqual(reduced.cardinality('martingale'), 500, delta=1)

    def test_reduce_keeps_the_martingale_estimate(self):
        hll = self.make(14, 0, 200000)
        estimate = hll.cardinality('martingale')
        reduced = hll.reduce(8)
        self.assertEqual(reduced.cardinality('martingale'), estimate)
        self.assertEqual(reduced._get_meta()['added'], 200000)
        reduced.add_range(200000, 10000)
        self.assertAlmostEqual(reduced.cardinality('martingale'), 210000, delta=4000)

    def test_reduce_to_the_same_size_copies(self):
        for count in (100, 100000):
            for fingerprints in (True, False):
                hll = self.make(12, 0, count, seed=9, fingerprints=fingerprints)
                copy = hll.reduce(p=12)
                self.assertEqual(copy.to_bytes(), hll.to_bytes())
                hll.add_range(count, 1000)
                self.assertNotEqual(copy.to_bytes(), hll.to_bytes())
        hll = HyperLogLog(p=12, max_sparse_buffer_size=7)
        self.assertEqual(hll.reduce(12)._get_meta()['max_buffer_size'], 7)

    def test_reduce_arguments(self):
        hll = HyperLogLog(p=8)
        for p in (9, 1, 0, -1, 64, 2**16 + 4):
            with self.assertRaises(ValueError):
                hll.reduce(p)
        for args in ((), ('8',), (8, 9), (None,)):
            with self.assertRaises(TypeError):
                hll.reduce(*args)

    def test_reduced_fingerprints(self):
        # Exact from tokens, and nearly always from registers
        for p, small, count, limit in ((16, 12, 10000, 0), (14, 12, 10**6, 0),
                                       (14, 12, 16000, 0.08), (12, 8, 5000, 0.12)):
            hll = self.make(p, 0, count, fingerprints=True)
            expected = self.make(small, 0, count, fingerprints=True, sparse=False)
            reduced = hll.reduce(small)
            self.assertEqual(reduced.registers(), expected.registers())
            a, b = (int.from_bytes(x.to_bytes()[40:], 'big') for x in (reduced, expected))
            different = sum((a ^ b) >> 12*i & 4095 != 0 for i in range(2**small))
            self.assertLessEqual(different/2**small, limit)

    def test_merge(self):
        for fingerprints in (True, False):
            for n, m in ((100, 100), (100, 20000), (20000, 100), (50000, 60000)):
                for p in (13, 16):
                    with self.subTest(n=n, m=m, p=p, fingerprints=fingerprints):
                        a = self.make(10, 0, n, fingerprints=fingerprints)
                        b = self.make(p, n//2, m, fingerprints=fingerprints)
                        before = b.to_bytes()
                        a.merge(b)
                        expected = self.make(10, 0, n//2 + m, fingerprints=fingerprints)
                        expected.add_range(0, n)
                        self.assertEqual(a.size(), 1024)
                        self.assertEqual(a.registers(), expected.registers())
                        self.assertEqual(a._histogram(), expected._histogram())
                        self.assertEqual(b.to_bytes(), before)

    def test_merge_of_a_smaller_sketch_is_rejected(self):
        for count in (100, 100000):
            a = self.make(12, 0, count)
            before = a.to_bytes()
            with self.assertRaisesRegex(ValueError, r'p=10 into one with p=12.*reduce\(10\)'):
                a.merge(self.make(10, 0, 5))
            self.assertEqual(a.to_bytes(), before)

    def test_intersection(self):
        for fingerprints in (True, False):
            for p, q in ((16, 12), (12, 16), (13, 12)):
                for n, m, common, delta in ((600, 600, 5, 1), (600, 50000, 300, 150),
                                            (50000, 600, 300, 150),
                                            (200000, 200000, 100000, 9000)):
                    with self.subTest(p=p, q=q, n=n, m=m, fingerprints=fingerprints):
                        a = self.make(p, 0, n, fingerprints=fingerprints)
                        b = self.make(q, n - common, m, fingerprints=fingerprints)
                        before = a.to_bytes(), b.to_bytes()
                        for method in ('default', 'martingale'):
                            result = a.intersection_cardinality(b, method)
                            self.assertAlmostEqual(result, common, delta=delta)
                            self.assertEqual(b.intersection_cardinality(a, method), result)
                        self.assertEqual((a.to_bytes(), b.to_bytes()), before)

    def test_intersection_of_sparse_sketches_is_the_same_for_any_p(self):
        a, b = self.make(12, 0, 700), self.make(12, 650, 700)
        c = self.make(20, 0, 700)
        self.assertEqual(c.intersection_cardinality(b), a.intersection_cardinality(b))

    def test_other_differences_are_still_rejected(self):
        a = HyperLogLog(p=12)
        for b in (HyperLogLog(p=14, seed=1), HyperLogLog(p=14, fingerprints=True)):
            for method in (a.merge, a.intersection_cardinality):
                with self.assertRaises(ValueError):
                    method(b)

    def test_subclass_with_base_class(self):
        class Sub(HyperLogLog):
            pass

        a, b = Sub(p=10), self.make(10, 0, 100)
        a.merge(b)
        self.assertEqual(a.cardinality(), 100)
        self.assertEqual(a.intersection_cardinality(b), 100)
        self.assertIs(type(a.reduce(8)), HyperLogLog)


class TestUnion(unittest.TestCase):

    def make(self, p, start, count, **kwargs):
        hll = HyperLogLog(p=p, **kwargs)
        hll.add_range(start, count)
        return hll

    def test_same_as_merge(self):
        for fingerprints in (True, False):
            for n, m in ((0, 0), (0, 100), (300, 300), (300, 20000), (20000, 300), (9000, 9000)):
                for p, q in ((10, 10), (12, 10), (10, 12)):
                    with self.subTest(n=n, m=m, p=p, q=q, fingerprints=fingerprints):
                        a = self.make(p, 0, n, fingerprints=fingerprints)
                        b = self.make(q, n//2, m, fingerprints=fingerprints)
                        before = a.to_bytes(), b.to_bytes()
                        expected = a.reduce(10)
                        expected.merge(b)
                        for x, y in ((a, b), (b, a)):
                            union = x | y
                            self.assertEqual(union, expected)
                            self.assertEqual(union.cardinality(), expected.cardinality())
                            if x._get_meta()['is_sparse'] and y._get_meta()['is_sparse']:
                                self.assertAlmostEqual(x.union_cardinality(y),
                                                       max(n, n//2 + m), delta=1)
                            else:
                                self.assertEqual(x.union_cardinality(y), expected.cardinality())
                        self.assertEqual((a.to_bytes(), b.to_bytes()), before)

    def test_sparse_unions_are_nearly_exact(self):
        for p, q, n, m in ((20, 12, 100000, 100), (12, 12, 700, 700)):
            a, b = self.make(p, 0, n), self.make(q, n, m)
            self.assertFalse((a | b)._get_meta()['is_sparse'])
            for x, y in ((a, b), (b, a)):
                self.assertAlmostEqual(x.union_cardinality(y), n + m, delta=10 if n > 1000 else 1)

    def test_with_itself(self):
        for n in (100, 50000):
            hll = self.make(12, 0, n)
            union = hll | hll
            self.assertEqual(union, hll)
            self.assertIsNot(union, hll)
            self.assertEqual(hll.union_cardinality(hll), hll.cardinality())

    def test_in_place_operator_makes_a_new_object(self):
        a, b = self.make(12, 0, 100), self.make(12, 100, 100)
        original = a
        a |= b
        self.assertEqual((a.cardinality(), original.cardinality()), (200, 100))

    def test_arguments(self):
        hll = HyperLogLog()
        for other in (5, 'x', None, {1}):
            with self.assertRaises(TypeError):
                hll | other
            with self.assertRaises(TypeError):
                other | hll
            with self.assertRaises(TypeError):
                hll.union_cardinality(other)
        for other in (HyperLogLog(seed=1), HyperLogLog(fingerprints=True)):
            with self.assertRaises(ValueError):
                hll | other
            with self.assertRaises(ValueError):
                hll.union_cardinality(other)


class TestEquality(unittest.TestCase):

    def test_same_elements(self):
        for count in (0, 1, 100, 5000):
            for kwargs in ({}, {'sparse': False}, {'fingerprints': True}):
                with self.subTest(count=count, **kwargs):
                    items = [str(i) for i in range(count)]
                    a, b, c = (HyperLogLog(p=10, **kwargs) for _ in range(3))
                    a.add_many(items)
                    b.add_many(reversed(items + items))
                    c.add_many(items[::2])
                    rest = HyperLogLog(p=10, **kwargs)
                    rest.add_many(items[1::2])
                    c.merge(rest)
                    for other in (a, b, c, copy.copy(a), HyperLogLog.from_bytes(a.to_bytes())):
                        self.assertTrue(a == other)
                        self.assertFalse(a != other)
                    b.add_many(['x%d' % i for i in range(100)])
                    self.assertFalse(a == b)
                    self.assertTrue(a != b)

    def test_different_parameters(self):
        hll = HyperLogLog(p=10)
        for kwargs in ({'p': 11}, {'p': 10, 'seed': 1}, {'p': 10, 'fingerprints': True},
                       {'p': 10, 'sparse': False}):
            self.assertNotEqual(hll, HyperLogLog(**kwargs))

    def test_one_register_or_fingerprint_differs(self):
        for fingerprints in (0, 6):
            for index in range(8):
                size = 12 if fingerprints else 6
                values = [[1 << fingerprints]*8 for _ in range(2)]
                values[1][index] += 1
                a, b = (HyperLogLog.from_bytes(serialize(
                    3, int(''.join(format(x, '0%db' % (6 + fingerprints)) for x in v), 2)
                    .to_bytes(size, 'big'), sparse=False, fingerprints=fingerprints))
                    for v in values)
                self.assertNotEqual(a, b)
                self.assertEqual(a, a.reduce(3))

    def test_other_types(self):
        hll = HyperLogLog()
        self.assertFalse(hll == 5)
        self.assertTrue(hll != None)  # noqa: E711
        with self.assertRaises(TypeError):
            hll < hll

        class Sub(HyperLogLog):
            pass

        self.assertEqual(Sub(), hll)

    def test_not_hashable(self):
        with self.assertRaises(TypeError):
            hash(HyperLogLog())


class TestInspection(unittest.TestCase):

    def test_repr(self):
        class Sub(HyperLogLog):
            pass

        hll = Sub(p=10, seed=5)
        hll.add_range(0, 100)
        self.assertEqual(repr(hll), '<Sub p=10 seed=5 sparse cardinality=100>')
        hll = HyperLogLog(p=4, seed=2**64 - 1, sparse=False, fingerprints=True)
        self.assertEqual(repr(hll), '<HyperLogLog p=4 seed=18446744073709551615 '
                                    'fingerprints dense cardinality=0>')
        self.assertEqual(repr(HyperLogLog.__new__(HyperLogLog)),
                         '<HyperLogLog, not initialized>')

    def test_getsizeof(self):
        def size(**kwargs):
            return sys.getsizeof(HyperLogLog(**kwargs))

        base = size(p=2, sparse=False) - 4
        self.assertEqual(size(p=16, sparse=False), base + 49153)
        self.assertEqual(size(p=16, sparse=False, fingerprints=True), base + 98305)
        self.assertEqual(size(max_sparse_buffer_size=1000), base + 4000)

        hll = HyperLogLog(p=16, max_sparse_buffer_size=1000)
        hll.add_range(0, 2000)
        hll.cardinality()
        self.assertEqual(sys.getsizeof(hll),
                         base + 4000 + 4*hll._get_meta()['sparse_capacity'])
        self.assertGreater(sys.getsizeof(HyperLogLog.__new__(HyperLogLog)), 0)

    def test_version(self):
        self.assertEqual(HLL.__name__, 'HLL')
        self.assertEqual(HLL.__version__, HyperLogLog()._get_meta()['hll_version'])

    def test_every_method_has_help(self):
        for name, method in vars(HyperLogLog).items():
            if not name.startswith('_'):
                self.assertTrue(getattr(HyperLogLog, name).__doc__, name)

    def test_type_hints_match(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'HLL-stubs', '__init__.pyi')
        if not os.path.exists(path):
            self.skipTest('the type hints are not next to the tests')
        with open(path) as f:
            tree = ast.parse(f.read())
        cls, = [node for node in tree.body if isinstance(node, ast.ClassDef)]
        hints = {node.name: node for node in cls.body if isinstance(node, ast.FunctionDef)}
        public = {name for name in vars(HyperLogLog) if not name.startswith('_')}
        self.assertEqual({name for name in hints if not name.startswith('_')}, public)
        for name in public | {'__init__'}:
            method = HyperLogLog if name == '__init__' else getattr(HyperLogLog, name)
            args = hints[name].args
            expected = [a.arg for a in args.posonlyargs + args.args]
            if name in ('__init__', 'from_bytes'):
                del expected[0]
            self.assertEqual(list(inspect.signature(method).parameters), expected, name)


class TestFingerprints(unittest.TestCase):

    def pair(self, p, n, m, overlap, seed=314, **kwargs):
        a = HyperLogLog(p=p, seed=seed, fingerprints=True, **kwargs)
        b = HyperLogLog(p=p, seed=seed, fingerprints=True, **kwargs)
        a.add_range(0, n)
        b.add_range(n - overlap, m)
        return a, b

    def values(self, hll):
        """The rank and fingerprint of each register."""
        dense = HyperLogLog(p=hll.size().bit_length() - 1, seed=hll.seed(),
                            sparse=False, fingerprints=True)
        dense.merge(hll)
        data = dense.to_bytes()[40:]
        bits = int.from_bytes(data, 'big')
        size = hll.size()
        values = [bits >> 12*(size - 1 - i) & 4095 for i in range(size)]
        return [(value >> 6, value & 63) for value in values]

    def expected_values(self, hll, p, elements):
        values = [(0, 0)]*2**p
        for element in elements:
            h = hll.hash(element)
            rest = h & (2**(64 - p) - 1)
            index = h >> (64 - p)
            values[index] = max(values[index], (65 - p - rest.bit_length(), h & 63))
        return values

    def test_registers_hold_the_largest_rank_and_fingerprint(self):
        for p, n in ((2, 5), (4, 100), (10, 200), (10, 5000), (12, 1000)):
            elements = [str(i) for i in range(n)]
            for sparse in (True, False):
                with self.subTest(p=p, n=n, sparse=sparse):
                    hll = HyperLogLog(p=p, sparse=sparse, fingerprints=True)
                    hll.add_many(elements)
                    self.assertEqual(self.values(hll),
                                     self.expected_values(hll, p, elements))

    def test_registers_and_estimate_are_the_same_as_without(self):
        for n in (0, 1, 100, 100000):
            plain = HyperLogLog(p=10, sparse=False)
            hll = HyperLogLog(p=10, sparse=False, fingerprints=True)
            plain.add_range(0, n)
            hll.add_range(0, n)
            self.assertEqual(hll.registers(), plain.registers())
            self.assertEqual(hll._histogram(), plain._histogram())
            self.assertEqual(hll.cardinality(), plain.cardinality())
            self.assertEqual(hll.get_register(7), plain.get_register(7))
            self.assertFalse(plain._get_meta()['fingerprints'])
            self.assertTrue(hll._get_meta()['fingerprints'])

    def test_result_does_not_depend_on_how_it_was_built(self):
        for n in (300, 1500, 1600, 20000):
            whole = HyperLogLog(p=12, fingerprints=True)
            whole.add_range(0, n)
            parts = []
            for i in range(4):
                part = HyperLogLog(p=12, fingerprints=True, sparse=i != 2 or n < 1537,
                                   max_sparse_buffer_size=i*10 + 1)
                part.add_range(i*n//5, 2*n//5 + 1)
                parts.append(pickle.loads(pickle.dumps(part)))
            merged = parts.pop()
            while parts:
                merged.merge(parts.pop())
            whole.add_range(n, n//5 + 1)
            merged.add_range(0, n + n//5 + 1)
            with self.subTest(n=n):
                self.assertEqual(merged.to_bytes()[40:], whole.to_bytes()[40:])
                self.assertEqual(merged.cardinality(), whole.cardinality())

    def test_switches_to_dense_after_twice_as_many_elements(self):
        hll = HyperLogLog(p=12, fingerprints=True)
        hll.add_range(0, 1536)
        self.assertEqual(hll.cardinality(), 1536)
        self.assertTrue(hll._get_meta()['is_sparse'])
        hll.add_range(1536, 1)
        hll.cardinality()
        self.assertFalse(hll._get_meta()['is_sparse'])

    def test_sparse_up_to_p_20(self):
        self.assertTrue(HyperLogLog(p=20, fingerprints=True)._get_meta()['is_sparse'])
        self.assertFalse(HyperLogLog(p=21, fingerprints=True)._get_meta()['is_sparse'])
        a, b = self.pair(20, 300000, 300000, 1000)
        self.assertTrue(a._get_meta()['is_sparse'])
        self.assertAlmostEqual(a.cardinality(), 300000, delta=100)
        self.assertAlmostEqual(a.intersection_cardinality(b), 1000, delta=100)

    def test_sparse_intersection_is_nearly_exact(self):
        for seed in range(10):
            for n, overlap in ((700, 7), (1500, 0), (1500, 15), (1500, 1500)):
                a, b = self.pair(12, n, n, overlap, seed)
                self.assertAlmostEqual(a.intersection_cardinality(b), overlap, delta=1)

    def test_intersection_error(self):
        # The limits lie between the errors with and without fingerprints
        for n, m, overlap, limit in ((100000, 100000, 0, 200),
                                     (100000, 100000, 2000, 550),
                                     (100000, 1000000, 1000, 900)):
            total = 0
            for seed in range(60):
                a, b = self.pair(12, n, m, overlap, seed)
                result = a.intersection_cardinality(b)
                self.assertEqual(result, b.intersection_cardinality(a))
                total += (result - overlap)**2
            with self.subTest(n=n, m=m, overlap=overlap):
                self.assertLess(math.sqrt(total/60), limit)

    def test_martingale_error(self):
        # 0.71/sqrt(m) is 1.1% and 0.83/sqrt(m) is 1.3%. The mean of 1000
        # squares varies by about 4%.
        total = 0
        for seed in range(1000):
            hll = HyperLogLog(p=12, seed=seed, sparse=False, fingerprints=True)
            hll.add_range(0, 20000)
            total += (hll.cardinality(method='martingale')/20000 - 1)**2
        self.assertLess(math.sqrt(total/1000), 0.012)

    def test_needs_fingerprints_in_both(self):
        for sparse in (True, False):
            a = HyperLogLog(p=8, sparse=sparse, fingerprints=True)
            b = HyperLogLog(p=8, sparse=sparse)
            for method in (a.merge, a.intersection_cardinality):
                with self.assertRaisesRegex(ValueError, 'fingerprints'):
                    method(b)
            with self.assertRaisesRegex(ValueError, 'fingerprints'):
                b.merge(a)

    def test_pickle(self):
        for n in (0, 100, 100000):
            hll = HyperLogLog(p=10, seed=2**63, fingerprints=True)
            hll.add_range(0, n)
            copy = pickle.loads(pickle.dumps(hll))
            self.assertEqual(copy.__reduce__(), hll.__reduce__())
            self.assertEqual(copy._get_meta()['fingerprints'], 1)
            self.assertEqual(copy.cardinality('martingale'), hll.cardinality('martingale'))
            copy.merge(hll)
            self.assertEqual(copy.intersection_cardinality(hll), hll.cardinality())

    def test_state_has_the_number_of_fingerprint_bits(self):
        for sparse in (True, False):
            hll = HyperLogLog(p=4, sparse=sparse, fingerprints=True)
            hll.add('x')
            data = hll.to_bytes()
            self.assertEqual(data[7], 6)
            for bits in (0, 1, 5, 7, 10):
                if bits or not sparse:  # The tokens could be of either kind
                    with self.assertRaises(ValueError):
                        hll.__setstate__(data[:7] + bytes([bits]) + data[8:])

    def test_rejects_invalid_states(self):
        def token(index, rank, fingerprint):
            return (index << 12 | rank << 6 | fingerprint).to_bytes(4, 'little')

        hll = HyperLogLog(p=4, fingerprints=True)
        hll.__setstate__(serialize(4, token(5, 1, 0) + token(5, 1, 1), fingerprints=6))
        self.assertEqual(hll.cardinality(), 2)
        for data in (token(5, 0, 1), token(5, 46, 0), token(5, 1, 1)*2,
                     token(5, 1, 1) + token(5, 1, 0), b'123'):
            with self.assertRaises(ValueError):
                hll.__setstate__(serialize(4, data, fingerprints=6))

        dense = HyperLogLog(p=2, sparse=False, fingerprints=True)
        for value in (1, 63, 64 << 6 | 1):  # A fingerprint without a rank
            data = (value & 4095).to_bytes(6, 'big')
            with self.assertRaises(ValueError):
                dense.__setstate__(serialize(2, data, sparse=False, fingerprints=6))
        with self.assertRaises(ValueError):
            dense.__setstate__(serialize(2, bytes(3), sparse=False, fingerprints=6))  # 6 bit registers
        with self.assertRaises(ValueError):
            dense.__setstate__([0, 0, 0] + [0]*69 + [0]*4)  # From 3.x


class TestMartingale(unittest.TestCase):

    def reference(self, p, values, seed=314):
        """The estimate computed from its definition for dense sketches."""
        q = 64 - p
        hll = HyperLogLog(p=p, seed=seed, sparse=False)
        registers = [0] * 2**p
        estimate = 0.0
        for value in values:
            h = hll.hash(value)
            index = h >> q
            fsb = q - (h & (2**q - 1)).bit_length() + 1
            if fsb > registers[index]:
                estimate += 2**p / sum(2.0**-r for r in registers if r <= q)
                registers[index] = fsb
        return estimate

    def test_matches_definition(self):
        for p, n in ((2, 5000), (4, 5000), (7, 3000)):
            with self.subTest(p=p):
                values = [str(i) for i in range(n)]
                hll = HyperLogLog(p=p, sparse=False)
                hll.add_many(values + values)  # duplicates do not count
                estimate = martingale_estimate(hll)
                self.assertAlmostEqual(estimate / self.reference(p, values), 1, places=12)
                self.assertEqual(hll.cardinality(method='martingale'), round(estimate))

    def test_saturated_registers(self):
        # The change probability gets as small as 2^-62 / 4 here
        values = [murmur64a_preimage(index << 62 | rest, 314)
                  for rest in (2, 1, 0) for index in range(4)]
        hll = HyperLogLog(p=2, sparse=False)
        for i, value in enumerate(values, 1):
            hll.add(value)
            self.assertAlmostEqual(
                martingale_estimate(hll) / self.reference(2, values[:i]), 1, places=12)
        hll.cardinality()
        hll.cardinality('martingale')
        self.assertEqual(pickle.loads(pickle.dumps(hll)).registers(), hll.registers())

    def errors(self, sketches, n):
        def rms(method):
            return (sum((h.cardinality(method) / n - 1)**2 for h in sketches)
                    / len(sketches))**0.5
        return rms('martingale'), rms('default')

    def test_more_accurate_than_default(self):
        # The seeds are fixed, so this can't fail at random. The expected
        # errors at p=10 are 2.6% and 3.25%.
        for sparse in (True, False):
            sketches = []
            for seed in range(400):
                hll = HyperLogLog(p=10, seed=seed, sparse=sparse)
                hll.add_range(0, 20000)
                sketches.append(hll)
            martingale, default = self.errors(sketches, 20000)
            self.assertLess(martingale, 0.9 * default)
            self.assertAlmostEqual(martingale, 0.026, delta=0.004)

    def test_equals_default_while_sparse(self):
        hll = HyperLogLog(p=12)
        self.assertEqual(hll.cardinality('martingale'), 0)
        hll.add_range(0, 700)
        self.assertTrue(hll._get_meta()['is_sparse'])
        self.assertEqual(hll.cardinality('martingale'), hll.cardinality())

    def test_starts_from_the_sparse_estimate(self):
        hll = HyperLogLog(p=12)
        hll.add_range(0, 769)
        self.assertAlmostEqual(hll.cardinality('martingale'), 769, delta=1)
        self.assertFalse(hll._get_meta()['is_sparse'])

    def test_default_is_unaffected(self):
        a = HyperLogLog(p=10)
        b = HyperLogLog(p=10)
        values = [str(i) for i in range(5000)]
        a.add_many(values)
        b.add_many(values[::-1])
        a.cardinality('martingale')
        self.assertEqual(a.cardinality(), b.cardinality())
        self.assertEqual(a.cardinality(), a.cardinality(method='default'))

    def test_merge_restarts_from_the_registers(self):
        for sparse in (True, False):
            with self.subTest(sparse=sparse):
                a = HyperLogLog(p=10, sparse=sparse)
                b = HyperLogLog(p=10, sparse=sparse)
                a.add_range(0, 5000)
                b.add_range(3000, 5000)
                a.merge(b)
                self.assertEqual(a.cardinality('martingale'), a.cardinality())
                a.add_range(8000, 5000)
                self.assertAlmostEqual(a.cardinality('martingale'), 13000, delta=1500)

    def test_merge_without_changes_keeps_the_estimate(self):
        a = HyperLogLog(p=10)
        b = HyperLogLog(p=10)
        a.add_range(0, 5000)
        b.add_range(0, 1000)
        before = a.cardinality('martingale')
        for other in (HyperLogLog(p=10), b, a):
            a.merge(other)
            self.assertEqual(a.cardinality('martingale'), before)

    def test_sparse_merge_that_becomes_dense(self):
        a = HyperLogLog(p=12)
        b = HyperLogLog(p=12)
        a.add_range(0, 700)
        b.add_range(300, 700)
        a.merge(b)
        self.assertFalse(a._get_meta()['is_sparse'])
        self.assertAlmostEqual(a.cardinality('martingale'), 1000, delta=1)

    def test_pickle(self):
        for n in (100, 5000):
            hll = HyperLogLog(p=10)
            hll.add_range(0, n)
            restored = pickle.loads(pickle.dumps(hll))
            for start in (n, 2 * n):
                self.assertEqual(restored.cardinality('martingale'),
                                 hll.cardinality('martingale'))
                hll.add_range(start, n)
                restored.add_range(start, n)

    def test_legacy_pickle_starts_from_the_registers(self):
        hll = HyperLogLog(p=10, sparse=False)
        hll.add_range(0, 5000)
        restored = HyperLogLog(p=10, sparse=False)
        restored.__setstate__(legacy_state(hll, sparse=False))
        self.assertEqual(restored.cardinality('martingale'), hll.cardinality())

    def test_arguments(self):
        hll = HyperLogLog(p=10)
        for method in ('', 'Martingale', 'martingale '):
            with self.assertRaises(ValueError):
                hll.cardinality(method)
        for args, kwargs in (((None,), {}), ((b'martingale',), {}), ((), {'x': 'default'}),
                             (('default', 'default'), {}), (('default',), {'method': 'default'})):
            with self.assertRaises(TypeError):
                hll.cardinality(*args, **kwargs)


class TestHash(unittest.TestCase):

    def test_hash_str_and_bytes_are_equivalent(self):
        hll = HyperLogLog(5)
        self.assertEqual(hll.hash('t\u00e9st'), hll.hash('t\u00e9st'.encode('utf-8')))

    def test_hash_bytes_like(self):
        hll = HyperLogLog(5)
        expected = hll.hash(b'some bytes')
        self.assertEqual(hll.hash(bytearray(b'some bytes')), expected)
        self.assertEqual(hll.hash(memoryview(b'some bytes')), expected)

    def test_hash_releases_buffer(self):
        item = bytearray(b'some bytes')
        HyperLogLog(5).hash(item)
        item.append(1)  # raises BufferError if the export was not released

    def test_hash_type_check(self):
        hll = HyperLogLog(5)

        for item in (123, 1.5, None, ['a'], object()):
            with self.assertRaises(TypeError):
                hll.hash(item)

    def test_hash_argument_count(self):
        hll = HyperLogLog(5)

        with self.assertRaises(TypeError):
            hll.hash()

        with self.assertRaises(TypeError):
            hll.hash('a', 'b')


class TestMerging(unittest.TestCase):


    def test_merge_type_check(self):
        hll = HyperLogLog(4)

        with self.assertRaises(TypeError):
            hll.merge("hello")

        with self.assertRaises(TypeError):
            hll.merge(123)

        with self.assertRaises(TypeError):
            hll.merge(None)

    def test_sparse_x_dense_merge(self):
        k = 8
        hll_a = HyperLogLog(k, max_sparse_list_size=128)
        hll_b = HyperLogLog(k, sparse=False)
        hll_c = HyperLogLog(k)

        for i in range(32):
            hll_a.add(str(randint(1, 1024)))

        for i in range(1024):
            hll_b.add(str(randint(1, 1024)))

        hll_c.merge(hll_a)
        hll_c.merge(hll_b)
        self.assertFalse(hll_c._get_meta()['is_sparse'])

        for i in range(2**k):
            max_fsb = max(hll_a.get_register(i), hll_b.get_register(i))
            self.assertEqual(max_fsb, hll_c.get_register(i))

    def test_sparse_x_sparse_merge(self):
        k = 12
        hll_a = HyperLogLog(k)
        hll_b = HyperLogLog(k)
        hll_c = HyperLogLog(k)

        for i in range(32):
            hll_a.add(str(randint(1, 1024)))
            hll_b.add(str(randint(1, 1024)))

        hll_c.merge(hll_a)
        hll_c.merge(hll_b)

        self.assertTrue(hll_a._get_meta()['is_sparse'])
        self.assertTrue(hll_b._get_meta()['is_sparse'])
        self.assertTrue(hll_c._get_meta()['is_sparse'])

        for i in range(2**k):
            max_fsb = max(hll_a.get_register(i), hll_b.get_register(i))
            self.assertEqual(max_fsb, hll_c.get_register(i))

    def test_dense_x_dense_merge(self):
        k = randint(3, 8)

        hll_a = HyperLogLog(k, sparse=False)
        hll_b = HyperLogLog(k, sparse=False)
        hll_c = HyperLogLog(k, sparse=False)

        for i in range(randint(100, 1000)):
            hll_a.add(str(randint(0, 1024)))
            hll_b.add(str(randint(0, 1024)))

        hll_c.merge(hll_a)
        hll_c.merge(hll_b)

        for i in range(2**k):
            max_fsb = max(hll_a.get_register(i), hll_b.get_register(i))
            self.assertEqual(max_fsb, hll_c.get_register(i))


class TestGetMeta(unittest.TestCase):

    def test_max_buffer_size_reports_correctly(self):
        hll = HyperLogLog(8, max_sparse_list_size=1000, max_sparse_buffer_size=500)
        meta = hll._get_meta()
        self.assertEqual(meta['max_list_size'], 1000)
        self.assertEqual(meta['max_buffer_size'], 500)

    def test_max_buffer_size_default(self):
        hll = HyperLogLog(8, max_sparse_list_size=100)
        meta = hll._get_meta()
        self.assertEqual(meta['max_list_size'], 100)
        # Default buffer size is max_list_size / 2
        self.assertEqual(meta['max_buffer_size'], 50)


class TestPickling(unittest.TestCase):

    def setUp(self):
        hlls = [HyperLogLog(x, randint(1, 10**6), sparse=False) for x in range(4, 16)]
        cardinalities = [x**5 for x in range(1, 16)]

        for hll, n in zip(hlls, cardinalities):
            for i in range(1, n):
                hll.add(str(i))
        self.dense_hlls = hlls

        hlls = [HyperLogLog(x, randint(1, 10**6), sparse=True) for x in range(4, 16)]
        cardinalities = [x**5 for x in range(1, 16)]

        for hll, n in zip(hlls, cardinalities):
            for i in range(1, n):
                hll.add(str(i))

        self.sparse_hlls = hlls

    def test_dense_pickled_cardinality(self):
        for hll in self.dense_hlls:
            hll2 = pickle.loads(pickle.dumps(hll))
            self.assertEqual(hll.cardinality(), hll2.cardinality())

    def test_dense_pickle_merge_workflow(self):
        """
        Test repeated pickle dumps, pickle loads, and merging for dense HyperLogLogs.

        See:
            https://github.com/ascv/HyperLogLog/issues/46
        """
        random.seed(0)
        p = 8
        seed = 0

        merge_hll = HyperLogLog(p=p, seed=seed, sparse=False)
        control_hll = HyperLogLog(p=p, seed=seed, sparse=False)
        merge_count = 1024
        possible_values = [str(i) for i in range(2**16)]
        chosen_values = set()

        for _ in range(merge_count):
            tmp_hll = HyperLogLog(p=p, seed=seed, sparse=False)
            random_values = random.sample(possible_values, k=random.randint(0, 2**8))
            chosen_values.update(random_values)

            for val in random_values:
                tmp_hll.add(val)
                control_hll.add(val)

            tmp_hll = pickle.loads(pickle.dumps(tmp_hll))
            merge_hll.merge(tmp_hll)

        random.seed(None)
        self.assertEqual(merge_hll.cardinality(), control_hll.cardinality())

    def test_dense_pickled_seed(self):
        for hll in self.dense_hlls:
            hll2 = pickle.loads(pickle.dumps(hll))
            self.assertEqual(hll.seed(), hll2.seed())

    def test_dense_pickled_register_histogram(self):
        for hll in self.dense_hlls:
            hll2 = pickle.loads(pickle.dumps(hll))
            self.assertEqual(hll._histogram(), hll2._histogram())

    def test_dense_pickled_registers(self):
        for hll in self.dense_hlls:
            hll2 = pickle.loads(pickle.dumps(hll))
            for i in range(hll.size()):
                self.assertEqual(hll.get_register(i), hll2.get_register(i))

    def test_dense_pickled_size(self):
         for hll in self.dense_hlls:
            hll2 = pickle.loads(pickle.dumps(hll))
            self.assertEqual(hll.size(), hll2.size())

    def test_sparse_pickled_cardinality(self):
        for hll in self.sparse_hlls:
            hll2 = pickle.loads(pickle.dumps(hll))
            self.assertEqual(hll.cardinality(), hll2.cardinality())

    def test_sparse_pickle_merge_workflow(self):
        """
        Test repeated pickle dumps, pickle loads, and merging for sparse HyperLogLogs.

        See:
            https://github.com/ascv/HyperLogLog/issues/46
        """
        random.seed(0)
        p = 8
        seed = 0

        merge_hll = HyperLogLog(p=p, seed=seed, sparse=True)
        control_hll = HyperLogLog(p=p, seed=seed, sparse=True)
        merge_count = 1024
        possible_values = [str(i) for i in range(2**16)]
        chosen_values = set()

        for _ in range(merge_count):
            tmp_hll = HyperLogLog(p=p, seed=seed, sparse=True)
            random_values = random.sample(possible_values, k=random.randint(0, 2**8))
            chosen_values.update(random_values)

            for val in random_values:
                tmp_hll.add(val)
                control_hll.add(val)

            tmp_hll = pickle.loads(pickle.dumps(tmp_hll))
            merge_hll.merge(tmp_hll)

        random.seed(None)
        self.assertEqual(merge_hll.cardinality(), control_hll.cardinality())

    def test_sparse_pickled_seed(self):
        for hll in self.sparse_hlls:
            hll2 = pickle.loads(pickle.dumps(hll))
            self.assertEqual(hll.seed(), hll2.seed())

    def test_sparse_pickled_register_histogram(self):
        for hll in self.sparse_hlls:
            hll2 = pickle.loads(pickle.dumps(hll))
            self.assertEqual(hll._histogram(), hll2._histogram())

    def test_sparse_pickled_registers(self):
        for hll in self.sparse_hlls:
            hll2 = pickle.loads(pickle.dumps(hll))
            for i in range(hll.size()):
                self.assertEqual(hll.get_register(i), hll2.get_register(i))

    def test_sparse_pickled_size(self):
         for hll in self.sparse_hlls:
            hll2 = pickle.loads(pickle.dumps(hll))
            self.assertEqual(hll.size(), hll2.size())

class TestIntersectionCardinality(unittest.TestCase):

    def test_wrong_type_raises_type_error(self):
        hll = HyperLogLog(8)
        with self.assertRaises(TypeError):
            hll.intersection_cardinality("hello")
        with self.assertRaises(TypeError):
            hll.intersection_cardinality(123)
        with self.assertRaises(TypeError):
            hll.intersection_cardinality(None)


    def test_empty_hlls(self):
        a = HyperLogLog(12)
        b = HyperLogLog(12)
        self.assertEqual(a.intersection_cardinality(b), 0)

    def test_one_empty(self):
        a = HyperLogLog(12)
        b = HyperLogLog(12)
        for i in range(1000):
            a.add(str(i))
        self.assertEqual(a.intersection_cardinality(b), 0)

    def test_disjoint_sets(self):
        a = HyperLogLog(12)
        b = HyperLogLog(12)
        for i in range(10000):
            a.add(str(i))
        for i in range(10000, 20000):
            b.add(str(i))
        result = a.intersection_cardinality(b)
        # Disjoint: expect near zero (may not be exactly zero due to estimation)
        self.assertLess(result, 2000)

    def test_identical_sets(self):
        a = HyperLogLog(12)
        b = HyperLogLog(12)
        for i in range(50000):
            a.add(str(i))
            b.add(str(i))
        card = a.cardinality()
        result = a.intersection_cardinality(b)
        # Should be close to the cardinality of the set
        self.assertAlmostEqual(result, card, delta=card * 0.15)

    def test_subset(self):
        a = HyperLogLog(12)
        b = HyperLogLog(12)
        # A is a subset of B
        for i in range(10000):
            a.add(str(i))
            b.add(str(i))
        for i in range(10000, 50000):
            b.add(str(i))
        result = a.intersection_cardinality(b)
        expected = a.cardinality()
        self.assertAlmostEqual(result, expected, delta=expected * 0.20)

    def test_partial_overlap(self):
        a = HyperLogLog(12)
        b = HyperLogLog(12)
        n_shared = 50000
        n_unique = 50000

        for i in range(n_shared):
            a.add(str(i))
            b.add(str(i))
        for i in range(n_shared, n_shared + n_unique):
            a.add(str(i))
        for i in range(n_shared + n_unique, n_shared + 2 * n_unique):
            b.add(str(i))

        result = a.intersection_cardinality(b)
        self.assertAlmostEqual(result, n_shared, delta=n_shared * 0.15)

    def test_symmetry(self):
        a = HyperLogLog(12)
        b = HyperLogLog(12)
        for i in range(30000):
            a.add(str(i))
            b.add(str(i))
        for i in range(30000, 60000):
            a.add(str(i))
        for i in range(60000, 90000):
            b.add(str(i))
        self.assertEqual(a.intersection_cardinality(b),
                         b.intersection_cardinality(a))

    def test_sparse_x_sparse(self):
        a = HyperLogLog(12, sparse=True)
        b = HyperLogLog(12, sparse=True)
        for i in range(200):
            a.add(str(i))
            b.add(str(i))
        for i in range(200, 400):
            a.add(str(i))
        result = a.intersection_cardinality(b)
        self.assertAlmostEqual(result, 200, delta=100)

    def test_dense_x_dense(self):
        a = HyperLogLog(12, sparse=False)
        b = HyperLogLog(12, sparse=False)
        for i in range(20000):
            a.add(str(i))
            b.add(str(i))
        for i in range(20000, 40000):
            a.add(str(i))
        result = a.intersection_cardinality(b)
        self.assertAlmostEqual(result, 20000, delta=20000 * 0.15)

    def test_sparse_x_dense(self):
        a = HyperLogLog(12, sparse=True)
        b = HyperLogLog(12, sparse=False)
        for i in range(200):
            a.add(str(i))
            b.add(str(i))
        for i in range(200, 400):
            b.add(str(i))
        result = a.intersection_cardinality(b)
        self.assertAlmostEqual(result, 200, delta=100)

    def test_single_element(self):
        a = HyperLogLog(12)
        b = HyperLogLog(12)
        a.add('x')
        b.add('x')
        result = a.intersection_cardinality(b)
        # Should be 1 or close to it
        self.assertLessEqual(result, 5)
        self.assertGreaterEqual(result, 0)


if __name__ == '__main__':
    unittest.main()
