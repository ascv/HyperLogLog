import os
import pickle
import random
import subprocess
import sys
import unittest

from HLL import HyperLogLog
from random import randint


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
        state = HyperLogLog(p=12).__reduce__()[2]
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
    def test_pickle_out_of_memory(self):
        # The state list for p=28 needs 2 GiB, which is over the limit
        code = (
            'import resource\n'
            'from HLL import HyperLogLog\n'
            'resource.setrlimit(resource.RLIMIT_AS, (2**30, 2**30))\n'
            'hll = HyperLogLog(p=28)\n'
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

        cls, args, state = hll.__reduce__()
        dump = list(state)
        self.assertEqual(dump[0], int(sparse))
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


class TestSetStateValidation(unittest.TestCase):
    """A state that does not describe a valid sketch is rejected and leaves
    the object unchanged."""

    def make(self, sparse):
        hll = HyperLogLog(p=12, sparse=sparse)
        hll.add_many(str(i) for i in range(100 if sparse else 5000))
        cls, args, state = hll.__reduce__()
        self.assertEqual(state[0], int(sparse))
        return hll, cls, args, list(state)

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

    def test_empty_sparse_round_trip(self):
        hll = HyperLogLog(p=12, sparse=True)
        restored = pickle.loads(pickle.dumps(hll))
        self.assertEqual(restored.cardinality(), 0)
        restored.add_many(str(i) for i in range(5000))
        hll.add_many(str(i) for i in range(5000))
        self.assertEqual(restored.registers(), hll.registers())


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

    def test_only_same_size_can_be_merged(self):
        with self.assertRaises(Exception):
            hll = HyperLogLog(4)
            hll.merge(HyperLogLog(5))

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

    def test_mismatched_p_raises_value_error(self):
        a = HyperLogLog(8)
        b = HyperLogLog(10)
        with self.assertRaises(ValueError):
            a.intersection_cardinality(b)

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
