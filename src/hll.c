#define PY_SSIZE_T_CLEAN
#define HLL_VERSION "4.0.0"

#include <math.h>
#include <stddef.h>
#include <Python.h>
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include "hll.h"
#include "structmember.h"
#include "../lib/murmur2.h"

/* A sparse entry is a 32 bit hash token: the first bits of the hash, followed
 * by a value as it is stored in the registers. See "Sparse representation". */
typedef uint32_t SparseEntry;

/* Number of bits for the position of the first set bit, called the rank */
#define RANK_BITS 6

/* Number of fingerprint bits per register, if they are used */
#define FINGERPRINT_BITS 6

#if defined(__GNUC__) || defined(__clang__)
#define NOINLINE __attribute__((noinline))
#else
#define NOINLINE
#endif

typedef struct {
    PyObject_HEAD
    uint8_t* registers; /* Densely encoded registers */
    unsigned short p; /* 2^p = number of registers */
    uint64_t * histogram; /* Register histogram, only kept up to date when dense */
    uint64_t seed; /* MurmurHash64A seed */
    uint64_t size; /* Number of registers */
    uint64_t cache; /* Cached cardinality estimate */
    uint64_t added; /* Number of elements added */
    bool isCached; /* If the cache is up to date */
    bool isSparse; /* If sparse encoding is currently in use */

    /* Layout of the registers and tokens, see setLayout() */
    unsigned char fingerprintBits; /* Fingerprint bits per register, 0 if unused */
    unsigned char valueBits; /* Bits per register */
    unsigned char tokenBits; /* Index bits in a token. The largest p that can be
                                sparse, as the register index is part of them */

    /* Fields used by the martingale estimator, only kept up to date when dense */
    double martingale; /* Cardinality estimate */
    double changeSum; /* See getChangeSum() */

    /* Fields used for sparse representation */
    SparseEntry* sparseRegisters; /* Sorted array of hash tokens */
    SparseEntry* sparseBuffer; /* Temporary buffer of entries to be merged */
    uint64_t sparseCount; /* Number of entries in the sorted array */
    uint64_t sparseCapacity; /* Allocated capacity of the sorted array */
    uint64_t bufferSize; /* Number of elements in the temporary buffer */
    uint64_t maxBufferSize; /* Max number of elements for the temporary buffer */
    uint64_t maxListSize; /* Used to derive default maxBufferSize */
} HyperLogLog;

static PyTypeObject HyperLogLogType;


/* ============================ Register values ============================ */
/*
 * The value of a register is the rank, which is the position of the first set
 * bit in the hash bits after the register index. A HyperLogLog can also store
 * a fingerprint with it, the last 6 bits of the hash [HyperMinHash]:
 *
 *     value = rank << fingerprintBits | fingerprint
 *
 * As usual a register keeps the largest value. The rank comes first, so it is
 * the same as without fingerprints. Among the elements with that rank the
 * largest fingerprint is kept. Because this is a maximum too, adding and
 * merging work as before. If two registers have the same value it is likely
 * from the same element, which makes small intersections easier to estimate.
 *
 * A register without elements has the value 0.
 */


/* Sets how registers and tokens are stored. */
static inline void setLayout(HyperLogLog* self, bool fingerprints)
{
    self->fingerprintBits = fingerprints ? FINGERPRINT_BITS : 0;
    self->valueBits = RANK_BITS + self->fingerprintBits;
    self->tokenBits = 32 - self->valueBits;
}


/* Gets the rank part of a value. */
static inline uint64_t valueRank(HyperLogLog* self, uint64_t value)
{
    return value >> self->fingerprintBits;
}


/* Gets the largest rank of a register. */
static inline uint64_t maxRank(HyperLogLog* self)
{
    return 64 - self->p + 1;
}


/* ========================== Dense representation ========================= */
/*
 * Register values are stored using 6 bits each, or 12 with fingerprints. The
 * registers are laid out one after another, highest bit first. Four registers
 * of 6 bits take up three bytes:
 *
 *          b0        b1        b2
 *     +---------+---------+---------+
 *     |0000 0011|1111 0011|0110 1110|
 *     +---------+---------+---------+
 *      |_____||______||______||_____|
 *         m0      m1      m2     m3
 *
 *      b = bytes, m = registers
 *
 * Getting a register
 * ------------------
 *
 * The first bit of register m is bit 6*m, so a register starts in byte
 * 6*m/8 and may continue in the next one. We read both bytes as a 16 bit
 * window. For example, m2 starts at bit 12, which is bit 4 of byte b1:
 *
 *          b1        b2
 *     +---------+---------+
 *     |1111 0011|0110 1110|
 *     +---------+---------+
 *           ^^^^ ^^
 *            m2 = "001101"
 *
 * The register is preceded by offset = (6*m) % 8 bits and followed by
 * shift = 16 - 6 - offset bits. Shifting the window right by shift bits and
 * masking the lowest 6 bits gives the value. Registers of 12 bits start at bit
 * 0 or 4 of a byte, so the window is large enough for them as well.
 *
 * Setting a register
 * ------------------
 *
 * Clear the bits of the register in the window, OR in the new value at the
 * same position and write both bytes back.
 *
 * The last register ends in the last byte, so the window can extend one byte
 * past the registers. The array has a byte of padding for this.
 */


/* Get register m of an array with registers of the given number of bits. */
static inline uint64_t getDenseRegister(uint64_t m, unsigned bits, const uint8_t* regs)
{
    uint64_t bytePos = bits*m/8;
    unsigned shift = 16 - bits - (bits*m) % 8;
    unsigned window = (unsigned)regs[bytePos] << 8 | regs[bytePos + 1];

    return (window >> shift) & ((1u << bits) - 1);
}


/* Set register m to value. */
static inline void setDenseRegister(uint64_t m, uint64_t value, unsigned bits, uint8_t* regs)
{
    uint64_t bytePos = bits*m/8;
    unsigned shift = 16 - bits - (bits*m) % 8;
    unsigned window = (unsigned)regs[bytePos] << 8 | regs[bytePos + 1];

    window = (window & ~(((1u << bits) - 1) << shift)) | (unsigned)value << shift;
    regs[bytePos] = (uint8_t)(window >> 8);
    regs[bytePos + 1] = (uint8_t)window;
}


/* ========================== Sparse representation ======================== */
/*
 * A HyperLogLog that has seen few elements stores a hash token for each one
 * instead of its registers. A token is a 32 bit integer that keeps the first
 * bits of the hash as its index, and the value (see above) that the remaining
 * bits have:
 *
 *                          +-------------------------+----------+
 *     no fingerprints:     | index (26)              | rank (6) |
 *                          +-------------------+-----+----+-----+-----------+
 *     with fingerprints:   | index (20)        | rank (6) | fingerprint (6) |
 *                          +-------------------+----------+-----------------+
 *
 * This is the information a HyperLogLog with p = 26 (or 20) would keep. It has
 * two uses. First, two elements rarely have the same token, so counting tokens
 * gives a far better estimate than 2^p registers can. Second, the registers
 * for any p <= 26 (or 20) can be derived from the tokens. The register index is
 * the first p of the index bits:
 *
 *     token index:  | register index (p bits) | rest |
 *
 * and the rank is the position of the first set bit in the rest, or the number
 * of bits in the rest plus the token's rank if the rest is all zeros. See
 * tokenRegister().
 *
 * Tokens are stored in a sorted dynamic array. Without fingerprints there is
 * one token per index, the one with the highest rank. With fingerprints the
 * index is too short to tell elements apart, so all different tokens are kept.
 * The tokens that share a register are adjacent in both cases.
 *
 * To avoid an O(n) insertion into the sorted array every time add() is
 * called, a temporary buffer collects new entries. When the buffer is full
 * it is sorted and merged into the main array in one pass. Because both
 * the array and buffer are sorted this merge runs in O(n + k) time.
 *
 * A HyperLogLog switches to dense representation when its tokens would take
 * more memory than the dense registers. This depends only on the number of
 * tokens, and every method that reads the sketch empties the buffer first, so
 * the representation (and with it the estimate) depends on which elements
 * were added but not on their order or on how they were merged.
 */


/* Gets the part of a token that must be unique in the token array. */
static inline uint32_t tokenKey(HyperLogLog* self, SparseEntry token)
{
    return self->fingerprintBits ? token : token >> RANK_BITS;
}


/* Compares two tokens. */
static int compareEntries(const void* a, const void* b)
{
    SparseEntry A = *(const SparseEntry*)a;
    SparseEntry B = *(const SparseEntry*)b;

    return (A > B) - (A < B);
}


/* Gets the number of bytes needed for the dense registers, plus one byte of
 * padding. The size is a power of 2 and at least 4. Dividing first keeps the
 * result from overflowing for the largest sizes. */
static inline uint64_t denseSize(HyperLogLog* self)
{
    return (self->size/4)*(self->valueBits/2) + 1;
}


/* Merges a sorted array of count tokens with unique keys into the sorted
 * token array, in a single backwards pass. The tokens must not be part of the
 * token array itself. Returns 0 on success, -1 on allocation failure (sets
 * MemoryError). */
static int mergeTokens(HyperLogLog* self, const SparseEntry* tokens, uint64_t count)
{
    uint64_t needed = self->sparseCount + count;

    if (needed > self->sparseCapacity) {
        uint64_t newCap = self->sparseCapacity ? self->sparseCapacity : 32;
        uint64_t limit = denseSize(self)/sizeof(SparseEntry);

        while (newCap < needed) newCap *= 2;

        /* More tokens than this only fit until the switch to dense */
        if (newCap > limit) newCap = needed > limit ? needed : limit;

        SparseEntry* resized = (SparseEntry*)realloc(
            self->sparseRegisters, newCap * sizeof(SparseEntry));

        if (resized == NULL) {
            PyErr_NoMemory();
            return -1;
        }

        self->sparseRegisters = resized;
        self->sparseCapacity = newCap;
    }

    /* Walk both sorted sequences from the end and write into the tail of the
     * array. This is safe because the write position is always >= the read
     * position in the existing tokens. */
    SparseEntry* array = self->sparseRegisters;
    uint64_t i = self->sparseCount; /* read cursor for existing tokens */
    uint64_t j = count;             /* read cursor for new tokens */
    uint64_t w = needed;            /* write cursor */

    while (i > 0 && j > 0) {
        uint32_t oldKey = tokenKey(self, array[i - 1]);
        uint32_t newKey = tokenKey(self, tokens[j - 1]);

        if (oldKey > newKey) {
            array[--w] = array[--i];
        } else if (oldKey < newKey) {
            array[--w] = tokens[--j];
        } else {
            /* The keys are equal, so the larger token has the higher rank */
            --i; --j;
            array[--w] = array[i] > tokens[j] ? array[i] : tokens[j];
        }
    }

    while (j > 0) array[--w] = tokens[--j];

    /* Close the gap left by duplicates. Untouched tokens sit at 0..i-1,
     * merged tokens sit at w..needed-1. Shift them together. */
    if (w > i) {
        memmove(array + i, array + w, (needed - w) * sizeof(SparseEntry));
    }

    self->sparseCount = needed - (w - i);
    return 0;
}


/* Gets the value of an element after the last restBits bits of its index become
 * part of the hash bits that determine the rank. value must not be 0. */
static inline uint64_t shortenIndex(HyperLogLog* self, uint64_t index,
    uint64_t value, unsigned restBits)
{
    uint64_t rest = index & ((1ULL << restBits) - 1);

    if (rest == 0) return value + ((uint64_t)restBits << self->fingerprintBits);

    uint64_t rank = clz(rest) - (64 - restBits) + 1;

    return rank << self->fingerprintBits |
        (value & ((1UL << self->fingerprintBits) - 1));
}


/* Gets the register index and value that a token stands for, for 2^p registers. */
static inline void tokenRegister(HyperLogLog* self, SparseEntry token, unsigned p,
    uint64_t* index, uint64_t* value)
{
    unsigned restBits = self->tokenBits - p;
    uint64_t tokenIndex = token >> self->valueBits;

    *index = tokenIndex >> restBits;
    *value = shortenIndex(self, tokenIndex,
        token & ((1UL << self->valueBits) - 1), restBits);
}


/* Iterates over the non-zero registers in order of their index. *pos is the
 * position in the token array and must start at 0. Returns false when there
 * are no more registers. The buffer must be empty. */
static inline bool nextSparseRegister(HyperLogLog* self, uint64_t* pos,
    uint64_t* index, uint64_t* value)
{
    unsigned indexShift = 32 - self->p;

    if (*pos >= self->sparseCount) return false;

    tokenRegister(self, self->sparseRegisters[*pos], self->p, index, value);

    while (++*pos < self->sparseCount &&
           self->sparseRegisters[*pos] >> indexShift == *index) {
        /* The first token has the highest rank, because it has the most leading
         * zeros. But others can have the same rank and a higher fingerprint. */
        if (self->fingerprintBits) {
            uint64_t otherIndex, other;

            tokenRegister(self, self->sparseRegisters[*pos], self->p, &otherIndex, &other);
            if (other > *value) *value = other;
        }
    }

    return true;
}


/* Counts the registers that hold each rank. The buffer must be empty. */
static void getHistogram(HyperLogLog* self, uint64_t* histogram)
{
    if (!self->isSparse) {
        memcpy(histogram, self->histogram, 65 * sizeof(uint64_t));
        return;
    }

    uint64_t pos = 0, index;
    uint64_t value;

    memset(histogram, 0, 65 * sizeof(uint64_t));
    histogram[0] = self->size;

    while (nextSparseRegister(self, &pos, &index, &value)) {
        histogram[0]--;
        histogram[valueRank(self, value)]++;
    }
}


/* ========================= Martingale estimator ========================== */
/*
 * The martingale estimator [Cohen 2015, Ting 2014], also called the historic
 * inverse probability estimator, counts the elements as they are added. An
 * element that was not seen before changes a register with a probability P
 * that follows from the current registers. So when a register changes, that
 * stands for 1/P new elements on average, and we add 1/P to the estimate.
 *
 * It has a standard error of about 0.83/sqrt(m) for m registers, against
 * 1.04/sqrt(m) for an estimate from the final registers. With fingerprints
 * registers change more often, which lowers it to 0.71/sqrt(m). In return it depends
 * on the order in which elements are added, and two estimates can't be merged.
 * There are two cases in which it starts from another estimate:
 *
 *   - when switching to dense representation it starts from the estimate of
 *     the sparse representation, which is nearly exact.
 *   - when a merge changes the registers it starts again from the estimate of
 *     the new registers.
 */


/* The value of an element depends on its hash through a uniform number u from 0
 * to 1: a lower u gives a higher value. So each value stands for an interval
 * [start, start + width) of u, and registers without elements for u >= 1.
 *
 * The rank k stands for [2^-k, 2^-(k - 1)), and the largest one for the rest.
 * Fingerprints divide this into 2^fingerprintBits parts. */


/* Gets the start of the interval for a value, which is the probability that a
 * random hash has a larger one. */
static inline double valueStart(HyperLogLog* self, uint64_t value)
{
    uint64_t rank = valueRank(self, value);

    if (rank == 0) return 1.0;

    bool isMax = rank == maxRank(self);
    double scale = 1.0/(double)(1ULL << (rank - isMax));
    double start = isMax ? 0.0 : scale;

    if (self->fingerprintBits) {
        uint64_t parts = 1UL << self->fingerprintBits;
        start += scale*(double)(parts - 1 - (value & (parts - 1)))/(double)parts;
    }

    return start;
}


/* Gets the width of the interval for a value with the given rank above 0. */
static inline double valueWidth(HyperLogLog* self, uint64_t rank)
{
    return ldexp(1.0, -(int)(rank - (rank == maxRank(self))) - self->fingerprintBits);
}


/* Sums valueStart() over all dense registers. Dividing this by the number of
 * registers gives the probability that a new element changes a register. */
static double getChangeSum(HyperLogLog* self)
{
    double sum = 0.0;

    if (self->fingerprintBits) {
        for (uint64_t i = 0; i < self->size; i++) {
            sum += valueStart(self, getDenseRegister(i, self->valueBits, self->registers));
        }

        return sum;
    }

    /* Add the smallest terms first to limit rounding errors */
    for (int rank = 64 - self->p; rank >= 0; rank--) {
        sum += (double)self->histogram[rank]*valueStart(self, rank);
    }

    return sum;
}


/* Raises a dense register to newValue if it holds a smaller value. Returns true
 * if the register changed, in which case the caller must update changeSum and
 * the martingale estimate.
 *
 * bits is the number of bits per register. This is self->valueBits, but loops
 * pass it as a constant because that is faster. */
static inline bool updateDenseRegister(HyperLogLog* self, uint64_t index,
    uint64_t newValue, unsigned bits)
{
    uint64_t value = getDenseRegister(index, bits, self->registers);

    if (newValue <= value) return false;

    setDenseRegister(index, newValue, bits, self->registers);
    self->histogram[newValue >> (bits - RANK_BITS)] += 1; /* Increment the new count */
    self->isCached = 0;

    /* The histogram counts the register at its old rank */
    assert(self->histogram[value >> (bits - RANK_BITS)] > 0);
    self->histogram[value >> (bits - RANK_BITS)] -= 1;

    return true;
}


/* Adds an element with the given register index and value to a dense
 * HyperLogLog. */
static inline void addDense(HyperLogLog* self, uint64_t index, uint64_t newValue,
    unsigned bits)
{
    uint64_t value = getDenseRegister(index, bits, self->registers);

    if (!updateDenseRegister(self, index, newValue, bits)) return;

    self->martingale += (double)self->size/self->changeSum;
    self->changeSum -= valueStart(self, value) - valueStart(self, newValue);

    /* Terms can be as small as 2^-68. A sum of 1 or more represents them well
     * enough, but once it is smaller the terms lost to rounding could matter.
     * Few elements change a register by then, so this is rarely reached. */
    if (self->changeSum < 1.0) self->changeSum = getChangeSum(self);
}


/* Estimates the cardinality from the dense registers. */
static double estimateFromRegisters(HyperLogLog* self)
{
    double alpha = 0.7213475;
    double m = (double)self->size;
    uint64_t q = 64 - self->p; /* Registers hold values in [0, q + 1] */
    double z = m*tau((m - (double)self->histogram[q + 1])/m);

    for (uint64_t k = q; k >= 1; --k) {
        z += self->histogram[k];
        z *= 0.5;
    }

    z += m*sigma((double)self->histogram[0]/m);

    return alpha*m*(m/z);
}


/* Estimates the cardinality from the number of tokens (linear counting). This
 * corrects for elements that share a token key. */
static double estimateFromTokens(HyperLogLog* self, uint64_t count)
{
    /* Two elements have the same 26 index and fingerprint bits with probability
     * 2^-26. With fingerprints the ranks must be the same too, which has
     * probability 1/4 + 1/16 + ... = 1/3. */
    double keys = (double)(1UL << 26)*(self->fingerprintBits ? 3.0 : 1.0);

    /* Only possible with invented tokens passed to from_bytes() */
    if ((double)count >= keys) return INFINITY;

    return -keys*log1p(-(double)count/keys);
}


/* Estimates the cardinality from the current representation. The buffer must
 * be empty. */
static double estimateSize(HyperLogLog* self)
{
    return self->isSparse ? estimateFromTokens(self, self->sparseCount) : estimateFromRegisters(self);
}


/* Rounds an estimate to an integer. The estimate is infinite if every register
 * holds the largest value. */
static inline uint64_t roundEstimate(double estimate)
{
    if (!(estimate < 18446744073709551616.0)) return UINT64_MAX; /* 2^64 */

    return (uint64_t)round(estimate);
}


/* Transforms a HyperLogLog from sparse to dense representation. The buffer
 * must be empty. Returns 0 on success, -1 on allocation failure (sets
 * MemoryError). */
static int transformToDense(HyperLogLog* self) {
    uint64_t bytes = denseSize(self);
    uint64_t pos = 0, index;
    uint64_t value;
    uint8_t* registers = (uint8_t*)calloc(bytes, sizeof(uint8_t));

    if (registers == NULL) {
        char msg[128];
        snprintf(msg, sizeof(msg), "Failed to allocate %llu bytes.",
                 (unsigned long long)bytes);
        PyErr_SetString(PyExc_MemoryError, msg);
        return -1;
    }

    getHistogram(self, self->histogram);

    while (nextSparseRegister(self, &pos, &index, &value)) {
        setDenseRegister(index, value, self->valueBits, registers);
    }

    self->registers = registers;
    self->martingale = estimateFromTokens(self, self->sparseCount);
    self->changeSum = getChangeSum(self);

    free(self->sparseRegisters);
    self->sparseRegisters = NULL;
    self->sparseCount = 0;
    self->sparseCapacity = 0;

    free(self->sparseBuffer);
    self->sparseBuffer = NULL;

    self->isSparse = 0;
    self->isCached = 0;

    return 0;
}


/* Switches to dense representation if the tokens take more memory than the
 * dense registers would. The buffer must be empty. Returns 0 on success, -1
 * on failure (sets an exception). */
static inline int limitTokens(HyperLogLog* self)
{
    if (self->sparseCount * sizeof(SparseEntry) >= denseSize(self)) {
        return transformToDense(self);
    }

    return 0;
}


/* Checks that __init__() was called. Returns 0 if so, -1 if not (sets an
 * exception). flushBuffer() does this for methods that read the sketch. */
static inline int checkInitialized(HyperLogLog* self)
{
    if (self->histogram != NULL) return 0;

    PyErr_SetString(PyExc_RuntimeError, "HyperLogLog.__init__() was not called");
    return -1;
}


/* Empties the temporary buffer into the token array. Must be called before
 * reading a sketch. This can switch the HyperLogLog to dense representation,
 * so check isSparse afterwards. Does nothing if the HyperLogLog is dense.
 * Returns 0 on success, -1 on failure (sets an exception). */
static int flushBuffer(HyperLogLog* self)
{
    if (checkInitialized(self) < 0) return -1;
    if (!self->isSparse) return 0;

    /* Still checks the limit, in case an earlier switch ran out of memory */
    if (self->bufferSize == 0) return limitTokens(self);

    SparseEntry* buffer = self->sparseBuffer;
    uint64_t count = 1;

    qsort(buffer, self->bufferSize, sizeof(SparseEntry), compareEntries);

    /* Keep only the last token per key, which is the largest */
    for (uint64_t i = 1; i < self->bufferSize; i++) {
        if (tokenKey(self, buffer[i]) != tokenKey(self, buffer[count - 1])) count++;
        buffer[count - 1] = buffer[i];
    }

    self->bufferSize = count;

    if (mergeTokens(self, buffer, count) < 0) return -1;

    self->bufferSize = 0;

    return limitTokens(self);
}


/* Gets the register value at the specified index using binary search. The
 * buffer must be empty. */
static uint64_t getSparseRegister(HyperLogLog* self, uint64_t index)
{
    unsigned indexShift = 32 - self->p;
    uint64_t lo = 0;
    uint64_t hi = self->sparseCount;

    /* Find the first token at or after the start of the register */
    while (lo < hi) {
        uint64_t mid = lo + (hi - lo) / 2;

        if (self->sparseRegisters[mid] >> indexShift < index) {
            lo = mid + 1;
        } else {
            hi = mid;
        }
    }

    uint64_t tokenIndex, value;

    if (nextSparseRegister(self, &lo, &tokenIndex, &value) && tokenIndex == index) {
        return value;
    }

    return 0;
}


/* ====================== HyperLogLog object methods ======================= */


/* Get the rank for a hash: the position of the first set bit in
 * the 64 - p bits that follow the index bits, counting from 1.
 *
 * When all of those bits are zero the value is 64 - p + 1, the largest a
 * register can hold. The sentinel bit placed just below them enforces this.
 * Without it clz() would count on into the p bits vacated by the shift and
 * return up to 65, which does not fit in a 6 bit register. */
static inline uint64_t hashRank(uint64_t hash, uint64_t p)
{
    uint64_t rest = (hash << p) | (1ULL << (p - 1));
    return (uint64_t)clz(rest) + 1;
}


/* Get the value for a hash of which the first bits are used as the index. */
static inline uint64_t hashValue(HyperLogLog* self, uint64_t hash, uint64_t indexBits)
{
    return hashRank(hash, indexBits) << self->fingerprintBits |
        (hash & ((1UL << self->fingerprintBits) - 1));
}


/* Update the sketch with the hash of an element. Returns 0 on success, -1 on
 * failure (sets an exception). */
static inline int addHash(HyperLogLog* self, uint64_t hash)
{
    self->added++; /* Increment method call counter */

    if (self->isSparse && self->bufferSize == self->maxBufferSize) {
        if (flushBuffer(self) < 0) return -1; /* May switch to dense */
    }

    if (self->isSparse) {
        self->sparseBuffer[self->bufferSize++] = (SparseEntry)(
            hash >> (64 - self->tokenBits) << self->valueBits |
            hashValue(self, hash, self->tokenBits));
        self->isCached = 0;
    } else if (self->fingerprintBits) {
        addDense(self, hash >> (64 - self->p), hashValue(self, hash, self->p),
            RANK_BITS + FINGERPRINT_BITS);
    } else {
        addDense(self, hash >> (64 - self->p), hashRank(hash, self->p), RANK_BITS);
    }

    return 0;
}


/* Gets the register value by index, without the fingerprint. */
static PyObject* HyperLogLog_get_register(HyperLogLog* self, PyObject* args)
{
    unsigned long index;
    uint64_t value;

    if (!PyArg_ParseTuple(args, "k", &index)) return NULL;
    if (!isValidIndex(index, self->size)) return NULL;

    if (flushBuffer(self) < 0) return NULL;

    if (self->isSparse) {
        value = getSparseRegister(self, index);
    } else {
        value = getDenseRegister(index, self->valueBits, self->registers);
    }

    return Py_BuildValue("k", valueRank(self, value));
}


/* Reads the ranks of all dense registers, which have the given number of bits. */
static inline void readRanks(HyperLogLog* self, uint8_t* ranks, unsigned bits)
{
    for (uint64_t i = 0; i < self->size; i++) {
        ranks[i] = (uint8_t)(getDenseRegister(i, bits, self->registers) >> (bits - RANK_BITS));
    }
}


/* Returns all register values as a bytes object of length 2^p.
 * Each byte is one register value (0-63), without the fingerprint. */
static PyObject* HyperLogLog_registers(HyperLogLog* self)
{
    if (flushBuffer(self) < 0) return NULL;

    uint64_t size = self->size;
    PyObject* result = PyBytes_FromStringAndSize(NULL, (Py_ssize_t)size);
    if (result == NULL) return NULL;

    uint8_t* buf = (uint8_t*)PyBytes_AS_STRING(result);

    if (self->isSparse) {
        uint64_t pos = 0, index;
        uint64_t value;

        /* Initialize all registers to zero, then fill in the others */
        memset(buf, 0, size);

        while (nextSparseRegister(self, &pos, &index, &value)) {
            buf[index] = (uint8_t)valueRank(self, value);
        }
    } else {
        if (self->fingerprintBits) {
            readRanks(self, buf, RANK_BITS + FINGERPRINT_BITS);
        } else {
            readRanks(self, buf, RANK_BITS);
        }
    }

    return result;
}


/* Gets a dictionary of internal attributes and their values */
static PyObject* HyperLogLog__get_meta(HyperLogLog* self, PyObject* args)
{
    char version[8];
    sprintf(version, "%u.%u.%u", PY_MAJOR_VERSION, PY_MINOR_VERSION, PY_MICRO_VERSION);

    return Py_BuildValue("{s:k,s:k,s:k,s:k,s:k,s:i,s:i,s:i,s:k,s:k,s:s,s:s}",
        "added", self->added,
        "list_size", self->sparseCount,
        "sparse_capacity", self->sparseCapacity,
        "buffer_size", self->bufferSize,
        "cache", self->cache,
        "is_cached", self->isCached,
        "is_sparse", self->isSparse,
        "fingerprints", self->fingerprintBits > 0,
        "max_list_size", self->maxListSize,
        "max_buffer_size", self->maxBufferSize,
        "py_version", version,
        "hll_version", HLL_VERSION
    );
}


/* Gets a histogram of first set bit positions as a list of ints. */
static PyObject* HyperLogLog__histogram(HyperLogLog* self)
{
    uint64_t counts[65];

    if (flushBuffer(self) < 0) return NULL;
    getHistogram(self, counts);

    PyObject* histogram = PyList_New(65);
    if (histogram == NULL) return NULL;

    for (int i = 0; i < 65; i++) {
        PyList_SetItem(histogram, i, PyLong_FromUnsignedLongLong(counts[i]));
    }

    return histogram;
}


/* Frees the memory that a HyperLogLog refers to. */
static void freeContents(HyperLogLog* self)
{
    free(self->histogram);
    free(self->registers);
    free(self->sparseRegisters);
    free(self->sparseBuffer);
}


/* Replaces everything in a HyperLogLog by the fields of another one, which must
 * not be used or freed afterwards. */
static void moveContents(HyperLogLog* self, HyperLogLog* new)
{
    freeContents(self);

    /* Copy all of our fields, but not the header with the reference count */
    memcpy((char*)self + offsetof(HyperLogLog, registers),
        (char*)new + offsetof(HyperLogLog, registers),
        sizeof(HyperLogLog) - offsetof(HyperLogLog, registers));
}


static void HyperLogLog_dealloc(HyperLogLog* self)
{
    freeContents(self);
    Py_TYPE(self)->tp_free((PyObject*) self);
}


/* Get a pointer to, and the length of, the bytes to hash for an element.
 * Accepts bytes, str (hashed as UTF-8) and any other object exporting a
 * contiguous buffer. Returns 0 on success, -1 on failure (sets an exception).
 * `what` names the value in the TypeError message, e.g. "add() argument".
 *
 * On success the caller must call PyBuffer_Release(view) once it is done with
 * the data. This is a no-op unless the buffer protocol path was taken. */
static inline int getHashInput(PyObject* item, const char* what,
    const char** data, Py_ssize_t* dataLen, Py_buffer* view)
{
    view->obj = NULL; /* Only set when the buffer protocol path is taken */

    if (PyBytes_Check(item)) {
        *data = PyBytes_AS_STRING(item);
        *dataLen = PyBytes_GET_SIZE(item);
    } else if (PyUnicode_Check(item)) {
        *data = PyUnicode_AsUTF8AndSize(item, dataLen);
        if (*data == NULL) return -1;
    } else if (PyObject_CheckBuffer(item)) {
        if (PyObject_GetBuffer(item, view, PyBUF_SIMPLE) < 0) return -1;
        *data = (const char*)view->buf;
        *dataLen = view->len;
    } else {
        PyErr_Format(PyExc_TypeError,
            "%s must be str or a bytes-like object, not %.200s",
            what, Py_TYPE(item)->tp_name);
        return -1;
    }

    return 0;
}


/* Hash an element and add it. Returns 0 on success, -1 on failure (sets an
 * exception). */
static inline int addElement(HyperLogLog* self, PyObject* item, const char* what)
{
    const char* data;
    Py_ssize_t dataLen;
    uint64_t hash;
    Py_buffer view;

    if (checkInitialized(self) < 0) return -1;
    if (getHashInput(item, what, &data, &dataLen, &view) < 0) return -1;

    hash = MurmurHash64A((void*)data, dataLen, self->seed);
    PyBuffer_Release(&view);

    return addHash(self, hash);
}


/* Add an element. Registered as METH_O: the element is passed directly
 * rather than in an argument tuple, which avoids the tuple allocation and
 * format string parsing on every call. */
static PyObject* HyperLogLog_add(HyperLogLog* self, PyObject* item)
{
    if (addElement(self, item, "add() argument") < 0) return NULL;

    Py_RETURN_NONE;
}


/* Add every element of an iterable. This avoids a Python method call per
 * element. If an element cannot be added an exception is raised; the elements
 * before it have already been added. */
static PyObject* HyperLogLog_add_many(HyperLogLog* self, PyObject* items)
{
    PyObject* item;
    PyObject* iter;
    int rc;

    /* A str or bytes object is one element, not an iterable of elements.
     * Iterating it would add its characters, which is never what is meant. */
    if (PyUnicode_Check(items) || PyBytes_Check(items) || PyByteArray_Check(items)) {
        PyErr_Format(PyExc_TypeError,
            "add_many() argument must be an iterable of elements, not %.200s; "
            "use add() to add a single element",
            Py_TYPE(items)->tp_name);
        return NULL;
    }

    /* Fast path: index lists and tuples directly. The size is read on every
     * iteration and a reference is held on the element because adding an
     * element can run arbitrary code (e.g. a buffer export), which could
     * resize a list. */
    if (PyList_CheckExact(items) || PyTuple_CheckExact(items)) {
        for (Py_ssize_t i = 0; i < PySequence_Fast_GET_SIZE(items); i++) {
            item = PySequence_Fast_GET_ITEM(items, i);
            Py_INCREF(item);
            rc = addElement(self, item, "add_many() elements");
            Py_DECREF(item);

            if (rc < 0) return NULL;
        }

        Py_RETURN_NONE;
    }

    iter = PyObject_GetIter(items);
    if (iter == NULL) return NULL;

    while ((item = PyIter_Next(iter)) != NULL) {
        rc = addElement(self, item, "add_many() elements");
        Py_DECREF(item);

        if (rc < 0) {
            Py_DECREF(iter);
            return NULL;
        }
    }

    Py_DECREF(iter);

    if (PyErr_Occurred()) return NULL; /* The iterator raised */

    Py_RETURN_NONE;
}


/* Add a range of sequential 8-byte little-endian integers [start, start+count).
 * This avoids Python-to-C overhead for bulk insertions. */
static PyObject* HyperLogLog_add_range(HyperLogLog* self, PyObject* args)
{
    uint64_t start, count;

    if (!PyArg_ParseTuple(args, "KK", &start, &count)) return NULL;
    if (checkInitialized(self) < 0) return NULL;

    for (uint64_t i = 0; i < count; i++) {
        uint64_t val = start + i;
        uint64_t hash = MurmurHash64A((void*)&val, 8, self->seed);
        if (addHash(self, hash) < 0) return NULL;
    }

    Py_RETURN_NONE;
}


/* Reads the name of an estimation method. Returns 1 for the martingale
 * estimator, 0 for the default one and -1 on failure (sets an exception). */
static int parseMethodName(PyObject* name)
{
    if (!PyUnicode_Check(name)) {
        PyErr_Format(PyExc_TypeError, "method must be str, not %.200s",
            Py_TYPE(name)->tp_name);
        return -1;
    }

    if (PyUnicode_CompareWithASCIIString(name, "default") == 0) return 0;
    if (PyUnicode_CompareWithASCIIString(name, "martingale") == 0) return 1;

    PyErr_Format(PyExc_ValueError,
        "method must be 'default' or 'martingale', not %R", name);
    return -1;
}


/* Reads the arguments of cardinality(). Returns the same as
 * parseMethodName(). */
static int parseMethod(PyObject* const* args, Py_ssize_t nargs, PyObject* names)
{
    Py_ssize_t nkw = names == NULL ? 0 : PyTuple_GET_SIZE(names);

    if (nargs + nkw == 0) return 0;

    if (nargs + nkw > 1) {
        PyErr_Format(PyExc_TypeError,
            "cardinality() takes at most 1 argument (%zd given)", nargs + nkw);
        return -1;
    }

    if (nkw == 1 && PyUnicode_CompareWithASCIIString(PyTuple_GET_ITEM(names, 0), "method") != 0) {
        PyErr_Format(PyExc_TypeError,
            "cardinality() got an unexpected keyword argument '%U'",
            PyTuple_GET_ITEM(names, 0));
        return -1;
    }

    return parseMethodName(args[0]);
}


/* Get a cardinality estimate. Registered as METH_FASTCALL to keep the call
 * without arguments cheap. */
static PyObject* HyperLogLog_cardinality(HyperLogLog* self,
    PyObject* const* args, Py_ssize_t nargs, PyObject* names)
{
    int useMartingale = parseMethod(args, nargs, names);

    if (useMartingale < 0) return NULL;
    if (flushBuffer(self) < 0) return NULL;

    if (useMartingale && !self->isSparse) {
        return Py_BuildValue("K", roundEstimate(self->martingale));
    }

    if (!self->isCached) {
        self->cache = roundEstimate(estimateSize(self));
        self->isCached = 1;
    }

    return Py_BuildValue("K", self->cache);
}


/* Get a Murmur64A hash of a string, buffer or bytes object. */
static PyObject* HyperLogLog_hash(HyperLogLog* self, PyObject* item)
{
    const char* data;
    Py_ssize_t dataLen;
    Py_buffer view;

    if (checkInitialized(self) < 0) return NULL;
    if (getHashInput(item, "hash() argument", &data, &dataLen, &view) < 0) return NULL;

    uint64_t hash = MurmurHash64A((void*) data, dataLen, self->seed);
    PyBuffer_Release(&view);

    return Py_BuildValue("K", hash);
}


/* Converts the seed argument to a 64 bit seed (an "O&" converter).
 *
 * Seeds are 0 to 2^64 - 1. Versions before 4.0 parsed the seed as a C int, so
 * a negative seed was stored as its unsigned 32 bit equivalent but pickled as
 * the negative number. Those values keep their meaning so that existing
 * pickles hash the same way. Returns 1 on success, 0 on failure (sets an
 * exception). */
static int convertSeed(PyObject* arg, void* seed)
{
    int overflow;
    long long value;
    PyObject* number = PyNumber_Index(arg);

    if (number == NULL) return 0;

    value = PyLong_AsLongLongAndOverflow(number, &overflow);

    if (overflow > 0) { /* 2^63 or more */
        unsigned long long large = PyLong_AsUnsignedLongLong(number);

        if (large != (unsigned long long)-1 || !PyErr_Occurred()) {
            *(uint64_t*)seed = (uint64_t)large;
            Py_DECREF(number);
            return 1;
        }

        PyErr_Clear(); /* Replaced by the message below */
    } else if (overflow == 0 && value >= INT32_MIN) {
        *(uint64_t*)seed = value < 0 ? (uint64_t)(uint32_t)value : (uint64_t)value;
        Py_DECREF(number);
        return 1;
    }

    Py_DECREF(number);
    PyErr_SetString(PyExc_OverflowError, "seed must be between 0 and 2**64 - 1");
    return 0;
}


/* Sets up a HyperLogLog without elements. maxListSize and maxBufferSize can be 0
 * for the default sizes. The object can already be initialized, and stays as it
 * was if this fails. Returns 0 on success, -1 on failure (sets an exception). */
static int initSketch(HyperLogLog* self, unsigned p, uint64_t seed, bool sparse,
    bool fingerprints, uint64_t maxListSize, uint64_t maxBufferSize)
{
    HyperLogLog new = *self;

    setLayout(&new, fingerprints);
    new.p = (unsigned short)p;
    new.seed = seed;
    new.isSparse = 0;
    new.bufferSize = 0;
    new.maxListSize = 0;
    new.maxBufferSize = 0;
    new.added = 0;
    new.cache = 0;
    new.isCached = 0;
    new.sparseCount = 0;
    new.sparseCapacity = 0;
    new.size = 1UL << p;
    new.histogram = (uint64_t*)calloc(65, sizeof(uint64_t)); /* Keep a count of register values */
    new.registers = NULL;
    new.sparseRegisters = NULL;
    new.sparseBuffer = NULL;

    if (new.histogram == NULL) {
        PyErr_NoMemory();
        return -1;
    }

    new.histogram[0] = new.size; /* Set the zeroes count */
    new.martingale = 0.0;
    new.changeSum = (double)new.size;

    if (sparse && p <= new.tokenBits) {
        new.isSparse = 1;

        if (maxListSize == 0) {
            uint64_t maxDefaultSize = 1 << 20;

            maxListSize = new.size/4;
            if (maxListSize <= 4) maxListSize = 2;
            if (maxListSize > maxDefaultSize) maxListSize = maxDefaultSize;
        }

        if (maxBufferSize == 0) {
            uint64_t maxDefaultSize = 200000;

            maxBufferSize = maxListSize/2;
            if (maxBufferSize == 0) maxBufferSize = 1;
            if (maxBufferSize > maxDefaultSize) maxBufferSize = maxDefaultSize;
        }

        new.maxListSize = maxListSize;
        new.maxBufferSize = maxBufferSize;

        /* The size in bytes must not overflow */
        if (maxBufferSize <= SIZE_MAX/sizeof(SparseEntry)) {
            new.sparseBuffer = (SparseEntry*)malloc(sizeof(SparseEntry) * maxBufferSize);
        }

        if (new.sparseBuffer == NULL) {
            free(new.histogram);
            PyErr_NoMemory();
            return -1;
        }
    } else {
        uint64_t bytes = denseSize(&new);
        new.registers = (uint8_t*)calloc(bytes, sizeof(uint8_t));

        if (new.registers == NULL) {
            char msg[128];
            snprintf(msg, sizeof(msg), "Failed to allocate %llu bytes. Use a smaller p.",
                     (unsigned long long)bytes);
            free(new.histogram);
            PyErr_SetString(PyExc_MemoryError, msg);
            return -1;
        }
    }

    moveContents(self, &new);
    return 0;
}


static int HyperLogLog_init(HyperLogLog* self, PyObject* args, PyObject* kwds)
{
    static char* kwlist[] = {"p", "seed", "sparse", "max_sparse_list_size", "max_sparse_buffer_size", "fingerprints", NULL};
    uint64_t maxListSize = 0;
    uint64_t maxBufferSize = 0;
    uint64_t seed = 314; /* Chosen arbitrarily */
    int p = 12;
    int sparse = 1;
    int fingerprints = 0;

    if (!PyArg_ParseTupleAndKeywords(args, kwds, "|iO&ikkp", kwlist, &p, convertSeed, &seed, &sparse,
        &maxListSize, &maxBufferSize, &fingerprints)) {
        return -1;
    }

    if (p < 2 || p > 63) {
        PyErr_SetString(PyExc_ValueError, "p is out of range");
        return -1;
    }

    return initSketch(self, (unsigned)p, seed, sparse, fingerprints, maxListSize, maxBufferSize);
}


/* Checks that another object is a sketch that can be combined with this one,
 * which needs both to hash elements the same way, and empties both buffers.
 * They can have different sizes. Returns 0 on success, -1 on failure (sets an
 * exception). */
static int prepareOther(HyperLogLog* self, PyObject* object)
{
    HyperLogLog* other = (HyperLogLog*)object;

    if (!PyObject_TypeCheck(object, &HyperLogLogType)) {
        PyErr_SetString(PyExc_TypeError, "Argument must be a HyperLogLog instance");
        return -1;
    }

    if (checkInitialized(self) < 0 || checkInitialized(other) < 0) return -1;

    if (other->seed != self->seed) {
        PyErr_SetString(PyExc_ValueError, "Unequal seeds");
        return -1;
    }

    if (other->fingerprintBits != self->fingerprintBits) {
        PyErr_SetString(PyExc_ValueError, "Only one HyperLogLog has fingerprints");
        return -1;
    }

    return flushBuffer(self) < 0 || flushBuffer(other) < 0 ? -1 : 0;
}


/* Merges the registers of another dense HyperLogLog of the same size. See
 * updateDenseRegister() for the arguments and return value. */
static inline bool mergeDense(HyperLogLog* self, HyperLogLog* other, unsigned bits)
{
    bool changed = false;

    for (uint64_t index = 0; index < self->size; index++) {
        changed |= updateDenseRegister(self, index,
            getDenseRegister(index, bits, other->registers), bits);
    }

    return changed;
}


/* Like mergeDense(), for one that has more registers. Each register here covers
 * several of the other one. They give the same ranks as if the elements had been
 * added here. The fingerprints can be different: each of the other registers only
 * has the fingerprint of the element with the highest rank, but if the additional
 * index bits aren't all zero they determine the rank here, and then the largest
 * fingerprint of all elements counts. This is rare once every register of the
 * other one has seen a few elements.
 *
 * This is a separate function because mergeDense() is slower if it does both. */
static bool NOINLINE mergeLargerDense(HyperLogLog* self, HyperLogLog* other)
{
    unsigned shift = other->p - self->p;
    unsigned bits = self->valueBits;
    bool changed = false;

    for (uint64_t index = 0; index < other->size; index++) {
        uint64_t value = getDenseRegister(index, bits, other->registers);

        if (value != 0) {
            changed |= updateDenseRegister(self, index >> shift,
                shortenIndex(other, index, value, shift), bits);
        }
    }

    return changed;
}


/* Merges another HyperLogLog that has at least as many registers. The buffers of
 * both must be empty. Returns 0 on success, -1 on failure (sets an exception). */
static int mergeSketch(HyperLogLog* self, HyperLogLog* other)
{
    if (self == other) return 0; /* Already contains itself */

    if (self->isSparse && other->isSparse) {
        self->isCached = 0;

        /* Tokens don't depend on p */
        if (mergeTokens(self, other->sparseRegisters, other->sparseCount) < 0) return -1;

        return limitTokens(self);
    }

    /* Tokens can't be derived from dense registers */
    if (self->isSparse && transformToDense(self) < 0) return -1;

    bool changed = false;

    if (other->isSparse) {
        for (uint64_t i = 0; i < other->sparseCount; i++) {
            uint64_t index, value;

            tokenRegister(other, other->sparseRegisters[i], self->p, &index, &value);
            changed |= updateDenseRegister(self, index, value, self->valueBits);
        }
    } else if (other->p > self->p) {
        changed = mergeLargerDense(self, other);
    } else {
        changed = self->fingerprintBits ?
            mergeDense(self, other, RANK_BITS + FINGERPRINT_BITS) :
            mergeDense(self, other, RANK_BITS);
    }

    if (changed) {
        self->martingale = estimateFromRegisters(self);
        self->changeSum = getChangeSum(self);
    }

    return 0;
}


/* Merges another HyperLogLog into the current HyperLogLog. The registers of
 * the other HyperLogLog are unaffected. */
static PyObject* HyperLogLog_merge(HyperLogLog* self, PyObject* args)
{
    PyObject* object;

    if (!PyArg_ParseTuple(args, "O", &object)) return NULL;
    if (prepareOther(self, object) < 0) return NULL;

    HyperLogLog* other = (HyperLogLog*)object;

    /* This would need fewer registers from now on, which can't be undone. So
     * don't do it without being asked to. */
    if (other->p < self->p) {
        PyErr_Format(PyExc_ValueError,
            "Can't merge a HyperLogLog with p=%d into one with p=%d. "
            "Use reduce(%d) on the latter first", (int)other->p, (int)self->p, (int)other->p);
        return NULL;
    }

    if (mergeSketch(self, other) < 0) return NULL;

    Py_RETURN_NONE;
}


/* Copies a HyperLogLog, with 2^p registers. p can't be larger than that of the
 * original. The buffer must be empty. Returns a new reference, or NULL on failure
 * (sets an exception). */
static HyperLogLog* copySketch(HyperLogLog* self, unsigned p)
{
    HyperLogLog* copy = (HyperLogLog*)HyperLogLogType.tp_alloc(&HyperLogLogType, 0);
    bool sameSize = p == self->p;

    if (copy == NULL) return NULL;

    if (initSketch(copy, p, self->seed, self->isSparse, self->fingerprintBits > 0,
        sameSize ? self->maxListSize : 0, sameSize ? self->maxBufferSize : 0) < 0) {
        goto error;
    }

    if (self->isSparse || !sameSize) {
        if (mergeSketch(copy, self) < 0) goto error;
    } else {
        memcpy(copy->registers, self->registers, denseSize(self));
        memcpy(copy->histogram, self->histogram, 65 * sizeof(uint64_t));
        copy->changeSum = self->changeSum;
    }

    copy->added = self->added;

    /* This estimate is still valid, and better than one from fewer registers */
    if (!self->isSparse) copy->martingale = self->martingale;

    return copy;

error:
    Py_DECREF(copy);
    return NULL;
}


/* Gets a copy with fewer registers. */
static PyObject* HyperLogLog_reduce_p(HyperLogLog* self, PyObject* args, PyObject* kwds)
{
    static char* kwlist[] = {"p", NULL};
    int p;

    if (!PyArg_ParseTupleAndKeywords(args, kwds, "i:reduce", kwlist, &p)) return NULL;
    if (flushBuffer(self) < 0) return NULL;

    if (p < 2 || p > self->p) {
        PyErr_Format(PyExc_ValueError, "p must be between 2 and %d", (int)self->p);
        return NULL;
    }

    return (PyObject*)copySketch(self, (unsigned)p);
}


/* Gets the union of two HyperLogLogs, with the smaller number of registers of the
 * two. The buffers must be empty. Returns a new reference, or NULL on failure
 * (sets an exception). */
static HyperLogLog* uniteSketches(HyperLogLog* a, HyperLogLog* b)
{
    HyperLogLog* result = copySketch(a, a->p < b->p ? a->p : b->p);

    if (result != NULL && mergeSketch(result, b) < 0) Py_CLEAR(result);

    return result;
}


/* The | operator. Like for the built-in sets the result is not of a subclass. */
static PyObject* HyperLogLog_or(PyObject* a, PyObject* b)
{
    if (!PyObject_TypeCheck(a, &HyperLogLogType) || !PyObject_TypeCheck(b, &HyperLogLogType)) {
        Py_RETURN_NOTIMPLEMENTED;
    }

    if (prepareOther((HyperLogLog*)a, b) < 0) return NULL;

    return (PyObject*)uniteSketches((HyperLogLog*)a, (HyperLogLog*)b);
}


static uint64_t countCommonTokens(HyperLogLog* a, HyperLogLog* b);

/* Estimates the cardinality of the union with another HyperLogLog. Uses the tokens
 * if both are sparse, even if there are too many for a sparse union. */
static PyObject* HyperLogLog_union_cardinality(HyperLogLog* self, PyObject* object)
{
    if (prepareOther(self, object) < 0) return NULL;

    HyperLogLog* other = (HyperLogLog*)object;

    if (self->isSparse && other->isSparse) {
        return PyLong_FromUnsignedLongLong(roundEstimate(estimateFromTokens(self,
            self->sparseCount + other->sparseCount - countCommonTokens(self, other))));
    }

    HyperLogLog* both = uniteSketches(self, other);
    if (both == NULL) return NULL;

    PyObject* result = PyLong_FromUnsignedLongLong(roundEstimate(estimateSize(both)));
    Py_DECREF(both);

    return result;
}


/* The == and != operators. Two HyperLogLogs are equal if they were created with
 * the same p, seed and fingerprints, and hold the same tokens or the same dense
 * registers. The martingale estimates are not compared, as these depend on the
 * order in which elements were added. */
static PyObject* HyperLogLog_richcompare(PyObject* a, PyObject* b, int op)
{
    if ((op != Py_EQ && op != Py_NE) || !PyObject_TypeCheck(a, &HyperLogLogType) ||
        !PyObject_TypeCheck(b, &HyperLogLogType)) {
        Py_RETURN_NOTIMPLEMENTED;
    }

    HyperLogLog* x = (HyperLogLog*)a;
    HyperLogLog* y = (HyperLogLog*)b;

    if (flushBuffer(x) < 0 || flushBuffer(y) < 0) return NULL;

    bool equal = x->p == y->p && x->seed == y->seed && x->isSparse == y->isSparse &&
        x->fingerprintBits == y->fingerprintBits;

    if (equal && x->isSparse) {
        equal = x->sparseCount == y->sparseCount && (x->sparseCount == 0 ||
            memcmp(x->sparseRegisters, y->sparseRegisters,
                x->sparseCount*sizeof(SparseEntry)) == 0);
    } else if (equal) {
        equal = memcmp(x->registers, y->registers, denseSize(x) - 1) == 0;
    }

    return PyBool_FromLong(equal == (op == Py_EQ));
}


static PyObject* HyperLogLog_repr(HyperLogLog* self)
{
    const char* name = strrchr(Py_TYPE(self)->tp_name, '.');
    name = name == NULL ? Py_TYPE(self)->tp_name : name + 1;

    if (self->histogram == NULL) return PyUnicode_FromFormat("<%s, not initialized>", name);
    if (flushBuffer(self) < 0) return NULL;

    return PyUnicode_FromFormat("<%s p=%d seed=%llu%s %s cardinality=%llu>", name,
        (int)self->p, (unsigned long long)self->seed,
        self->fingerprintBits ? " fingerprints" : "", self->isSparse ? "sparse" : "dense",
        (unsigned long long)roundEstimate(estimateSize(self)));
}


/* Gets the allocated memory in bytes, for sys.getsizeof(). */
static PyObject* HyperLogLog_sizeof(HyperLogLog* self)
{
    uint64_t size = (uint64_t)Py_TYPE(self)->tp_basicsize;

    if (self->histogram != NULL) size += 65*sizeof(uint64_t);
    if (self->registers != NULL) size += denseSize(self);
    if (self->sparseRegisters != NULL) size += self->sparseCapacity*sizeof(SparseEntry);
    if (self->sparseBuffer != NULL) size += self->maxBufferSize*sizeof(SparseEntry);

    return PyLong_FromUnsignedLongLong(size);
}


static double intersectRegisters(HyperLogLog* a, HyperLogLog* b, double sizeA, double sizeB);

/* Counts the token keys that two sparse HyperLogLogs have in common. The buffers
 * must be empty. */
static uint64_t countCommonTokens(HyperLogLog* a, HyperLogLog* b)
{
    uint64_t i = 0, j = 0, common = 0;

    while (i < a->sparseCount && j < b->sparseCount) {
        uint32_t keyA = tokenKey(a, a->sparseRegisters[i]);
        uint32_t keyB = tokenKey(b, b->sparseRegisters[j]);

        common += keyA == keyB;
        i += keyA <= keyB;
        j += keyB <= keyA;
    }

    return common;
}


/* Estimates the intersection cardinality of two sparse HyperLogLogs. Uses
 * |A| + |B| - |A or B|, where every term is estimated from a number of tokens
 * and so nearly exact. This also corrects for different elements of A and B
 * that share a token key. The buffers must be empty. */
static double intersectTokens(HyperLogLog* a, HyperLogLog* b)
{
    uint64_t common = countCommonTokens(a, b);
    double estimate = estimateFromTokens(a, a->sparseCount) +
        estimateFromTokens(b, b->sparseCount) -
        estimateFromTokens(a, a->sparseCount + b->sparseCount - common);

    return estimate > 0.0 ? estimate : 0.0;
}


/* Estimate the intersection cardinality with another HyperLogLog. Uses the
 * tokens if both are sparse, otherwise the joint likelihood of the registers.
 * The method determines how the sizes of the two are estimated. */
static PyObject* HyperLogLog_intersection_cardinality(HyperLogLog* self,
    PyObject* args, PyObject* kwds)
{
    static char* kwlist[] = {"other", "method", NULL};
    PyObject* object;
    PyObject* method = NULL;
    int useMartingale = 0;

    if (!PyArg_ParseTupleAndKeywords(args, kwds, "O|O:intersection_cardinality",
        kwlist, &object, &method)) {
        return NULL;
    }

    if (method != NULL && (useMartingale = parseMethodName(method)) < 0) return NULL;

    if (prepareOther(self, object) < 0) return NULL;

    HyperLogLog* other = (HyperLogLog*)object;

    if (self->isSparse && other->isSparse) {
        return Py_BuildValue("K", roundEstimate(intersectTokens(self, other)));
    }

    /* The registers must have the same p, but use the better size estimates */
    double sizeA = useMartingale && !self->isSparse ? self->martingale : estimateSize(self);
    double sizeB = useMartingale && !other->isSparse ? other->martingale : estimateSize(other);
    unsigned p = self->p < other->p ? self->p : other->p;
    HyperLogLog* a = self->p > p ? copySketch(self, p) : (Py_INCREF(self), self);
    HyperLogLog* b = other->p > p ? copySketch(other, p) : (Py_INCREF(other), other);
    PyObject* result = NULL;

    if (a != NULL && b != NULL) {
        result = Py_BuildValue("K", roundEstimate(intersectRegisters(a, b, sizeA, sizeB)));
    }

    Py_XDECREF(a);
    Py_XDECREF(b);

    return result;
}


static PyObject* HyperLogLog_new(PyTypeObject* type, PyObject*args, PyObject* kwds)
{
    HyperLogLog* self;
    self = (HyperLogLog*)type->tp_alloc(type, 0);
    return (PyObject*)self;
}


/* ============================= Serialization ============================= */
/*
 * to_bytes() writes a header of 40 bytes, followed by the data. Pickles contain
 * the same bytes. All numbers are little-endian:
 *
 *     Offset  Size  Description
 *     ------  ----  -----------
 *     0       3     "HLL"
 *     3       1     version of the format, 1
 *     4       1     hash function, 0 for MurmurHash64A
 *     5       1     p
 *     6       1     1 if the data are tokens (sparse), 0 if registers (dense)
 *     7       1     number of fingerprint bits per register, 0 or 6
 *     8       8     seed
 *     16      8     number of elements added
 *     24      8     martingale estimate as an IEEE 754 double, 0 if sparse
 *     32      8     length of the data in bytes
 *     40            data
 *
 * Tokens are stored as 32 bit integers in increasing order. Registers are
 * stored in the 6 or 12 bit encoding described above, without the padding byte.
 *
 * The format is documented in the README, so that other programs can use it. A
 * change that those can't read needs a new version, and from_bytes() must keep
 * reading the old ones. Versions before 4.0 pickled a list, see setLegacyState().
 */
#define FORMAT_VERSION 1
#define HEADER_SIZE 40


static void writeInt(uint8_t* out, uint64_t value, unsigned bytes)
{
    for (unsigned i = 0; i < bytes; i++) out[i] = (uint8_t)(value >> 8*i);
}


static uint64_t readInt(const uint8_t* in, unsigned bytes)
{
    uint64_t value = 0;

    for (unsigned i = 0; i < bytes; i++) value |= (uint64_t)in[i] << 8*i;

    return value;
}


/* Serializes a HyperLogLog. */
static PyObject* HyperLogLog_to_bytes(HyperLogLog* self)
{
    if (flushBuffer(self) < 0) return NULL;

    uint64_t length = self->isSparse ? self->sparseCount*4 : denseSize(self) - 1;
    double martingale = self->isSparse ? 0.0 : self->martingale;
    uint64_t martingaleBits;
    PyObject* result = PyBytes_FromStringAndSize(NULL, (Py_ssize_t)(HEADER_SIZE + length));

    if (result == NULL) return NULL;

    uint8_t* out = (uint8_t*)PyBytes_AS_STRING(result);

    memcpy(&martingaleBits, &martingale, sizeof(martingaleBits));
    memcpy(out, "HLL", 3);
    out[3] = FORMAT_VERSION;
    out[4] = 0;
    out[5] = (uint8_t)self->p;
    out[6] = self->isSparse;
    out[7] = self->fingerprintBits;
    writeInt(out + 8, self->seed, 8);
    writeInt(out + 16, self->added, 8);
    writeInt(out + 24, martingaleBits, 8);
    writeInt(out + 32, length, 8);
    out += HEADER_SIZE;

    if (self->isSparse) {
        for (uint64_t i = 0; i < self->sparseCount; i++) {
            writeInt(out + 4*i, self->sparseRegisters[i], 4);
        }
    } else {
        memcpy(out, self->registers, length);
    }

    return result;
}


/* Pickles a HyperLogLog. The state holds everything, but passing p and the seed
 * to the constructor lets subclasses that need them be unpickled. */
static PyObject* HyperLogLog_reduce(HyperLogLog* self)
{
    PyObject* state = HyperLogLog_to_bytes(self);

    if (state == NULL) return NULL;

    return Py_BuildValue("(O(iK)N)", Py_TYPE(self), (int)self->p,
        (unsigned long long)self->seed, state);
}


/* Gets the seed value used in the Murmur hash. */
static PyObject* HyperLogLog_seed(HyperLogLog* self)
{
    if (checkInitialized(self) < 0) return NULL;

    return PyLong_FromUnsignedLongLong(self->seed);
}


/* Reads an unsigned integer. Returns 0 on success, -1 on failure (sets an
 * exception). */
static int getStateValue(PyObject* item, uint64_t* value)
{
    unsigned long long v = PyLong_AsUnsignedLongLong(item);

    if (v == (unsigned long long)-1 && PyErr_Occurred()) return -1;

    *value = (uint64_t)v;
    return 0;
}


/* Replaces the contents of a HyperLogLog with tokens or dense registers. Takes
 * ownership of the array; pass NULL for the other one. The HyperLogLog must
 * have a buffer if tokens are passed. histogram is only used with registers.
 * The martingale estimate starts from the estimate of the registers. */
static void replaceContents(HyperLogLog* self, SparseEntry* tokens, uint64_t count,
    uint8_t* registers, const uint64_t* histogram, uint64_t added)
{
    free(self->sparseRegisters);
    free(self->registers);

    self->sparseRegisters = tokens;
    self->sparseCount = count;
    self->sparseCapacity = count;
    self->bufferSize = 0;
    self->registers = registers;

    if (registers != NULL) {
        free(self->sparseBuffer);
        self->sparseBuffer = NULL;
        self->isSparse = 0;
        memcpy(self->histogram, histogram, 65 * sizeof(uint64_t));
        self->martingale = estimateFromRegisters(self);
        self->changeSum = getChangeSum(self);
    }

    self->added = added;
    self->isCached = 0;
    self->cache = 0;
}


/* Checks a header and the length of the data after it. Sets the fields that the
 * header describes in *header, which is not otherwise usable as a HyperLogLog.
 * Returns 0 on success, -1 on failure (sets an exception). */
static int readHeader(HyperLogLog* header, const uint8_t* bytes, uint64_t length)
{
    const char* error = NULL;
    uint64_t martingaleBits;

    memset(header, 0, sizeof(*header));

    if (length < 4 || memcmp(bytes, "HLL", 3) != 0) {
        PyErr_SetString(PyExc_ValueError, "data is not a serialized HyperLogLog");
        return -1;
    }

    if (bytes[3] != FORMAT_VERSION) {
        PyErr_Format(PyExc_ValueError, "unsupported format version %d", (int)bytes[3]);
        return -1;
    }

    if (length < HEADER_SIZE) {
        PyErr_SetString(PyExc_ValueError, "data is too short");
        return -1;
    }

    setLayout(header, bytes[7] != 0);
    header->p = bytes[5];
    header->isSparse = bytes[6] != 0;
    header->seed = readInt(bytes + 8, 8);
    header->added = readInt(bytes + 16, 8);
    martingaleBits = readInt(bytes + 24, 8);
    memcpy(&header->martingale, &martingaleBits, sizeof(martingaleBits));

    if (bytes[4] != 0) {
        error = "data uses an unknown hash function";
    } else if (header->p < 2 || header->p > 63) {
        error = "data has an invalid p";
    } else if (bytes[6] > 1 || (header->isSparse && header->p > header->tokenBits)) {
        error = "data has an invalid representation";
    } else if (bytes[7] != header->fingerprintBits) {
        error = "data has an unsupported number of fingerprint bits";
    } else if (!(header->martingale >= 0.0) || /* Also true for NaN */
               (header->isSparse && header->martingale != 0.0)) {
        error = "data has an invalid martingale estimate";
    } else {
        uint64_t dataLength = readInt(bytes + 32, 8);

        header->size = 1ULL << header->p;

        if (dataLength != length - HEADER_SIZE ||
            (header->isSparse ? dataLength % 4 != 0 : dataLength != denseSize(header) - 1)) {
            error = "data has the wrong length";
        }
    }

    if (error != NULL) {
        PyErr_SetString(PyExc_ValueError, error);
        return -1;
    }

    return 0;
}


/* Reads count tokens. Returns an array, or NULL on failure (sets an exception). */
static SparseEntry* readTokens(HyperLogLog* header, const uint8_t* bytes, uint64_t count)
{
    SparseEntry* tokens = (SparseEntry*)malloc(count ? count*sizeof(SparseEntry) : 1);

    if (tokens == NULL) {
        PyErr_NoMemory();
        return NULL;
    }

    for (uint64_t i = 0; i < count; i++) {
        tokens[i] = (SparseEntry)readInt(bytes + 4*i, 4);

        uint64_t rank = valueRank(header, tokens[i]) & ((1UL << RANK_BITS) - 1);

        if (rank == 0 || rank > 64UL - header->tokenBits + 1 ||
            (i > 0 && tokenKey(header, tokens[i]) <= tokenKey(header, tokens[i - 1]))) {
            PyErr_SetString(PyExc_ValueError, "data has an invalid token");
            free(tokens);
            return NULL;
        }
    }

    return tokens;
}


/* Reads dense registers and counts their ranks in histogram, which must be
 * zero. Returns an array, or NULL on failure (sets an exception). */
static uint8_t* readRegisters(HyperLogLog* header, const uint8_t* bytes, uint64_t* histogram)
{
    uint64_t length = denseSize(header) - 1;
    uint8_t* registers = (uint8_t*)malloc(length + 1);

    if (registers == NULL) {
        PyErr_NoMemory();
        return NULL;
    }

    memcpy(registers, bytes, length);
    registers[length] = 0; /* Padding */

    for (uint64_t i = 0; i < header->size; i++) {
        uint64_t value = getDenseRegister(i, header->valueBits, registers);
        uint64_t rank = valueRank(header, value);

        /* A register without elements has no fingerprint */
        if (rank > maxRank(header) || (rank == 0 && value != 0)) {
            PyErr_SetString(PyExc_ValueError, "data has an invalid register");
            free(registers);
            return NULL;
        }

        histogram[rank]++;
    }

    return registers;
}


/* Replaces a HyperLogLog, including p and the seed, with a serialized one. The
 * object stays as it was if this fails, for example because the bytes are not
 * valid. Returns 0 on success, -1 on failure (sets an exception). */
static int loadBytes(HyperLogLog* self, const uint8_t* bytes, uint64_t length)
{
    HyperLogLog header, new;
    SparseEntry* tokens = NULL;
    uint8_t* registers = NULL;
    uint64_t histogram[65] = {0};
    uint64_t count = 0;

    if (readHeader(&header, bytes, length) < 0) return -1;

    if (header.isSparse) {
        count = (length - HEADER_SIZE)/4;
        tokens = readTokens(&header, bytes + HEADER_SIZE, count);
        if (tokens == NULL) return -1;
    } else {
        registers = readRegisters(&header, bytes + HEADER_SIZE, histogram);
        if (registers == NULL) return -1;
    }

    memset(&new, 0, sizeof(new));

    if (initSketch(&new, header.p, header.seed, header.isSparse,
        header.fingerprintBits > 0, 0, 0) < 0) {
        free(tokens);
        free(registers);
        return -1;
    }

    replaceContents(&new, tokens, count, registers, histogram, header.added);

    if (!new.isSparse) {
        new.martingale = header.martingale;
    } else if (limitTokens(&new) < 0) {
        freeContents(&new);
        return -1;
    }

    moveContents(self, &new);
    return 0;
}


/* Creates a HyperLogLog from the result of to_bytes(). */
static PyObject* HyperLogLog_from_bytes(PyObject* cls, PyObject* data)
{
    PyObject* result = NULL;
    HyperLogLog header;
    Py_buffer view;

    if (PyObject_GetBuffer(data, &view, PyBUF_SIMPLE) < 0) return NULL;

    /* Check the header first, so that the constructor only allocates registers
     * that are part of the data */
    if (readHeader(&header, (const uint8_t*)view.buf, (uint64_t)view.len) == 0) {
        result = PyObject_CallFunction(cls, "iK", (int)header.p,
            (unsigned long long)header.seed);
    }

    if (result != NULL && !PyObject_TypeCheck(result, &HyperLogLogType)) {
        PyErr_Format(PyExc_TypeError, "%R did not return a HyperLogLog", cls);
        Py_CLEAR(result);
    }

    if (result != NULL && loadBytes((HyperLogLog*)result, (const uint8_t*)view.buf,
        (uint64_t)view.len) < 0) {
        Py_CLEAR(result);
    }

    PyBuffer_Release(&view);

    return result;
}


/* Restores a state written by a version before 4.0. The state is a list:
 *
 *     Index  Description
 *     -----  -----------
 *     0      isSparse field
 *     1      added field
 *     2      number of sparse registers
 *     3-71   cached estimate and register histogram (ignored)
 *     72-N   register values, if sparse then lists of the form [register
 *            index, register value] otherwise integers
 *
 * Tokens can't be derived from registers, so the HyperLogLog becomes dense
 * unless the state is sparse and empty. Returns 0 on success, -1 on failure
 * (sets an exception). */
static int setLegacyState(HyperLogLog* self, PyObject* state)
{
    uint64_t isSparse, added, count;
    uint64_t histogram[65] = {0};
    uint8_t* registers;

    if (self->fingerprintBits) {
        PyErr_SetString(PyExc_ValueError, "state has no fingerprints");
        return -1;
    }

    if (PyList_GET_SIZE(state) < 72) {
        PyErr_SetString(PyExc_ValueError, "state is too short");
        return -1;
    }

    if (getStateValue(PyList_GET_ITEM(state, 0), &isSparse) < 0) return -1;
    if (getStateValue(PyList_GET_ITEM(state, 1), &added) < 0) return -1;
    if (getStateValue(PyList_GET_ITEM(state, 2), &count) < 0) return -1;

    if (!isSparse) count = self->size;

    if (count > self->size || (uint64_t)PyList_GET_SIZE(state) != count + 72) {
        PyErr_SetString(PyExc_ValueError, "state has the wrong number of registers");
        return -1;
    }

    if (count == 0 && self->isSparse) {
        replaceContents(self, NULL, 0, NULL, NULL, added);
        return 0;
    }

    /* Register indexes were cut down to 26 bits */
    if (isSparse && count > 0 && self->p > self->tokenBits) {
        PyErr_Format(PyExc_ValueError,
            "sparse state is not supported for p > %d", (int)self->tokenBits);
        return -1;
    }

    registers = (uint8_t*)calloc(denseSize(self), sizeof(uint8_t));

    if (registers == NULL) {
        PyErr_NoMemory();
        return -1;
    }

    histogram[0] = self->size;

    for (uint64_t i = 0, next = 0; i < count; i++) {
        PyObject* item = PyList_GET_ITEM(state, 72 + i);
        uint64_t index = i;
        uint64_t fsb;

        if (isSparse) {
            if (!PyList_Check(item) || PyList_GET_SIZE(item) != 2) {
                PyErr_SetString(PyExc_ValueError,
                    "sparse registers must be [index, value] lists");
                goto error;
            }

            if (getStateValue(PyList_GET_ITEM(item, 0), &index) < 0) goto error;
            item = PyList_GET_ITEM(item, 1);
        }

        if (getStateValue(item, &fsb) < 0) goto error;

        /* Sparse registers are sorted by index and not zero */
        if (fsb > maxRank(self) || index < next || index >= self->size ||
            (isSparse && fsb == 0)) {
            PyErr_SetString(PyExc_ValueError, "state has an invalid register");
            goto error;
        }

        setDenseRegister(index, fsb, self->valueBits, registers);
        histogram[0]--;
        histogram[fsb]++;
        next = index + 1;
    }

    replaceContents(self, NULL, 0, registers, histogram, added);
    return 0;

error:
    free(registers);
    return -1;
}


/* De-serialization method used to restore pickled objects. The state is
 * validated in full before the object is modified, so a state that is
 * rejected leaves the object as it was. */
static PyObject* HyperLogLog_set_state(HyperLogLog* self, PyObject* args)
{
    PyObject* state;
    int rc;

    if (!PyArg_ParseTuple(args, "O:setstate", &state)) return NULL;
    if (checkInitialized(self) < 0) return NULL;

    if (PyBytes_Check(state)) {
        rc = loadBytes(self, (const uint8_t*)PyBytes_AS_STRING(state),
            (uint64_t)PyBytes_GET_SIZE(state));
    } else if (PyList_Check(state)) {
        rc = setLegacyState(self, state);
    } else {
        PyErr_SetString(PyExc_TypeError, "state must be bytes or a list");
        return NULL;
    }

    if (rc < 0) return NULL;

    Py_RETURN_NONE;
}


/* Gets the number of registers. */
static PyObject* HyperLogLog_size(HyperLogLog* self)
{
    if (checkInitialized(self) < 0) return NULL;

    return PyLong_FromUnsignedLongLong(self->size);
}


PyDoc_STRVAR(HyperLogLog_doc,
"HyperLogLog(p=12, seed=314, sparse=True, max_sparse_list_size=0,\n"
"            max_sparse_buffer_size=0, fingerprints=False)\n--\n\n"
"Estimates the number of different elements using 2^p registers.\n\n"
"The error is about 1.04/sqrt(2^p), 1.6% for the default. The memory is 6 bits per\n"
"register.\n\n"
"p: 2 to 63\n"
"seed: seed of the hash function, 0 to 2^64 - 1\n"
"sparse: use a representation for few elements that is smaller and nearly exact\n"
"max_sparse_list_size: only used to choose max_sparse_buffer_size if that is 0\n"
"max_sparse_buffer_size: number of elements to buffer in sparse representation, or\n"
"    0 to choose it from p\n"
"fingerprints: store 6 more bits per register, for better estimates of small\n"
"    intersections");


static PyMemberDef HyperLogLog_members[] = {
    {NULL} /* Sentinel */
};


static PyMethodDef HyperLogLog_methods[] = {
    {"add", (PyCFunction)HyperLogLog_add, METH_O,
     PyDoc_STR("add($self, element, /)\n--\n\n"
     "Add an element, which is a str or a bytes-like object.")
    },
    {"add_many", (PyCFunction)HyperLogLog_add_many, METH_O,
     PyDoc_STR("add_many($self, elements, /)\n--\n\n"
     "Add every element of an iterable. This is faster than add() in a loop.")
    },
    {"add_range", (PyCFunction)HyperLogLog_add_range, METH_VARARGS,
     PyDoc_STR("add_range($self, start, count, /)\n--\n\n"
     "Add the integers from start to start + count - 1. Each is hashed as 8 bytes\n"
     "in little-endian order.")
    },
    {"cardinality", (PyCFunction)(void(*)(void))HyperLogLog_cardinality, METH_FASTCALL | METH_KEYWORDS,
     PyDoc_STR("cardinality($self, method='default')\n--\n\n"
     "Estimate the number of different elements.\n\n"
     "'martingale' has about 20% less error than 'default' if nothing was merged,\n"
     "but depends on the order in which elements were added.")
    },
    {"merge", (PyCFunction)HyperLogLog_merge, METH_VARARGS,
     PyDoc_STR("merge($self, other, /)\n--\n\n"
     "Add all elements of another HyperLogLog. It must have the same seed, the\n"
     "same or a larger p, and the same setting for fingerprints.")
    },
    {"reduce", (PyCFunction)(void(*)(void))HyperLogLog_reduce_p, METH_VARARGS | METH_KEYWORDS,
     PyDoc_STR("reduce($self, p)\n--\n\n"
     "Get a copy with 2^p registers. p can't be larger than it is now.")
    },
    {"union_cardinality", (PyCFunction)HyperLogLog_union_cardinality, METH_O,
     PyDoc_STR("union_cardinality($self, other, /)\n--\n\n"
     "Estimate the number of elements in at least one of both HyperLogLogs. This is\n"
     "nearly exact if both are sparse, otherwise it is (self | other).cardinality().")
    },
    {"intersection_cardinality", (PyCFunction)(void(*)(void))HyperLogLog_intersection_cardinality, METH_VARARGS | METH_KEYWORDS,
     PyDoc_STR("intersection_cardinality($self, other, method='default')\n--\n\n"
     "Estimate the number of elements in both HyperLogLogs.\n\n"
     "This is nearly exact if both are sparse. method is how their sizes are\n"
     "estimated, see cardinality(). 'martingale' helps if they have most elements\n"
     "in common. If they have few, use fingerprints=True in the constructor.")
    },
    {"hash", (PyCFunction)HyperLogLog_hash, METH_O,
     PyDoc_STR("hash($self, element, /)\n--\n\n"
     "Get the 64 bit MurmurHash64A hash of an element.")
    },
    {"seed", (PyCFunction)HyperLogLog_seed, METH_NOARGS,
     PyDoc_STR("seed($self, /)\n--\n\nGet the seed of the hash function.")
    },
    {"size", (PyCFunction)HyperLogLog_size, METH_NOARGS,
     PyDoc_STR("size($self, /)\n--\n\nGet the number of registers, which is 2^p.")
    },
    {"get_register", (PyCFunction)HyperLogLog_get_register, METH_VARARGS,
     PyDoc_STR("get_register($self, index, /)\n--\n\nGet the value of a register.")
    },
    {"registers", (PyCFunction)HyperLogLog_registers, METH_NOARGS,
     PyDoc_STR("registers($self, /)\n--\n\n"
     "Get the values of all registers as a bytes object with one byte for each.")
    },
    {"_histogram", (PyCFunction)HyperLogLog__histogram, METH_NOARGS,
     "Get a histogram of the register values."
    },
    {"_get_meta", (PyCFunction)HyperLogLog__get_meta, METH_NOARGS,
     "Get the values of internal attributes."
    },
    {"to_bytes", (PyCFunction)HyperLogLog_to_bytes, METH_NOARGS,
     PyDoc_STR("to_bytes($self, /)\n--\n\n"
     "Serialize to bytes, which from_bytes() can load. The README describes the\n"
     "format.")
    },
    {"from_bytes", (PyCFunction)HyperLogLog_from_bytes, METH_O | METH_CLASS,
     PyDoc_STR("from_bytes($type, data, /)\n--\n\n"
     "Create a HyperLogLog from the result of to_bytes(). Raises ValueError if it\n"
     "is not valid.")
    },
    {"__sizeof__", (PyCFunction)HyperLogLog_sizeof, METH_NOARGS,
     PyDoc_STR("__sizeof__($self, /)\n--\n\nGet the allocated memory in bytes.")
    },
    {"__reduce__", (PyCFunction)HyperLogLog_reduce, METH_NOARGS,
     "Serialization helper function for pickling."
    },
    {"__setstate__", (PyCFunction)HyperLogLog_set_state, METH_VARARGS,
    "De-serialization helper function for pickling."
    },
    {NULL}  /* Sentinel */
};


static PyNumberMethods HyperLogLog_number = {
    .nb_or = HyperLogLog_or,
};


static PyTypeObject HyperLogLogType = {
    PyVarObject_HEAD_INIT(NULL, 0)
    "HLL.HyperLogLog",                        /* tp_name */
    sizeof(HyperLogLog),                      /* tp_basicsize */
    0,                                        /* tp_itemsize */
    (destructor)HyperLogLog_dealloc,          /* tp_dealloc */
    0,                                        /* tp_print */
    0,                                        /* tp_getattr */
    0,                                        /* tp_setattr */
    0,                                        /* tp_compare */
    (reprfunc)HyperLogLog_repr,               /* tp_repr */
    &HyperLogLog_number,                      /* tp_as_number */
    0,                                        /* tp_as_sequence */
    0,                                        /* tp_as_mapping */
    PyObject_HashNotImplemented,              /* tp_hash */
    0,                                        /* tp_call */
    0,                                        /* tp_str */
    0,                                        /* tp_getattro */
    0,                                        /* tp_setattro */
    0,                                        /* tp_as_buffer */
    Py_TPFLAGS_DEFAULT | Py_TPFLAGS_BASETYPE, /* tp_flags */
    HyperLogLog_doc,                          /* tp_doc */
    0,                                        /* tp_traverse */
    0,                                        /* tp_clear */
    HyperLogLog_richcompare,                  /* tp_richcompare */
    0,                                        /* tp_weaklistoffset */
    0,                                        /* tp_iter */
    0,                                        /* tp_iternext */
    HyperLogLog_methods,                      /* tp_methods */
    HyperLogLog_members,                      /* tp_members */
    0,                                        /* tp_getset */
    0,                                        /* tp_base */
    0,                                        /* tp_dict */
    0,                                        /* tp_descr_get */
    0,                                        /* tp_descr_set */
    0,                                        /* tp_dictoffset */
    (initproc)HyperLogLog_init,               /* tp_init */
    0,                                        /* tp_alloc */
    HyperLogLog_new,                          /* tp_new */
};


static PyModuleDef HyperLogLogmodule = {
    PyModuleDef_HEAD_INIT,
    "HLL",
    "A space efficient cardinality estimator.",
    -1,
    NULL, NULL, NULL, NULL, NULL
};

PyMODINIT_FUNC
PyInit_HLL(void)
{
    PyObject* m;
    if (PyType_Ready(&HyperLogLogType) < 0) return NULL;
    m = PyModule_Create(&HyperLogLogmodule);
    if (m == NULL) return NULL;

    Py_INCREF(&HyperLogLogType);
    PyModule_AddObject(m, "HyperLogLog", (PyObject*)&HyperLogLogType);
    PyModule_AddStringConstant(m, "__version__", HLL_VERSION);

    return m;
}


/* ========================== Helper functions ============================= */

/* Counts leading zeros (number of consecutive of zero bits from the left) in
 * an unsigned 64bit integer. */
static inline uint8_t clz(uint64_t x) {
#if defined(__GNUC__) || defined(__clang__)
    return x ? __builtin_clzll(x) : 64;
#else
    static const uint8_t zeroes[] = {
        64, 63, 62, 62, 61, 61, 61, 61,
        60, 60, 60, 60, 60, 60, 60, 60,
        59, 59, 59, 59, 59, 59, 59, 59,
        59, 59, 59, 59, 59, 59, 59, 59,
        58, 58, 58, 58, 58, 58, 58, 58,
        58, 58, 58, 58, 58, 58, 58, 58,
        58, 58, 58, 58, 58, 58, 58, 58,
        58, 58, 58, 58, 58, 58, 58, 58,
        57, 57, 57, 57, 57, 57, 57, 57,
        57, 57, 57, 57, 57, 57, 57, 57,
        57, 57, 57, 57, 57, 57, 57, 57,
        57, 57, 57, 57, 57, 57, 57, 57,
        57, 57, 57, 57, 57, 57, 57, 57,
        57, 57, 57, 57, 57, 57, 57, 57,
        57, 57, 57, 57, 57, 57, 57, 57,
        57, 57, 57, 57, 57, 57, 57, 57,
        56, 56, 56, 56, 56, 56, 56, 56,
        56, 56, 56, 56, 56, 56, 56, 56,
        56, 56, 56, 56, 56, 56, 56, 56,
        56, 56, 56, 56, 56, 56, 56, 56,
        56, 56, 56, 56, 56, 56, 56, 56,
        56, 56, 56, 56, 56, 56, 56, 56,
        56, 56, 56, 56, 56, 56, 56, 56,
        56, 56, 56, 56, 56, 56, 56, 56,
        56, 56, 56, 56, 56, 56, 56, 56,
        56, 56, 56, 56, 56, 56, 56, 56,
        56, 56, 56, 56, 56, 56, 56, 56,
        56, 56, 56, 56, 56, 56, 56, 56,
        56, 56, 56, 56, 56, 56, 56, 56,
        56, 56, 56, 56, 56, 56, 56, 56,
        56, 56, 56, 56, 56, 56, 56, 56
    };

    uint8_t shift;

    if (x >= (1ULL << 32)) {
        if (x >= (1ULL << 48)) {
            shift = (x >= (1ULL << 56)) ? 56 : 48;
        } else {
            shift = (x >= (1ULL << 40)) ? 40 : 32;
        }
    } else {
        if (x >= (1U << 16)) {
            shift = (x >= (1U << 24)) ? 24 : 16;
        } else {
            shift = (x >= (1U << 8)) ? 8 : 0;
        }
    }

    uint8_t fsbByte = (uint8_t)(x >> shift);
    return zeroes[fsbByte] - shift;
#endif
}


static inline double sigma(double x) {
    if (x == 1.0) {
        return INFINITY;
    }

    double zPrime;
    double y = 1.0;
    double z = x;

    do {
        x *= x;
        zPrime = z;
        z += x*y;
        y += y;
    } while(z != zPrime);

    return z;
}


static inline double tau(double x) {
    if (x == 0.0 || x == 1.0) {
        return 0.0;
    }

    double zPrime;
    double y = 1.0;
    double z = 1 - x;

    do {
        x = sqrt(x);
        zPrime = z;
        y *= 0.5;
        z -= pow(1 - x, 2)*y;
    } while(zPrime != z);

    return z/3;
}


/* ============= Intersection cardinality (joint likelihood) ============== */

/*
 * The registers of two sketches A and B are modelled as in Ertl (2017),
 * section 4. The elements only in A, only in B and in both reach a register at
 * Poisson rates a, b and x. A pair of register values (i, j) then has the
 * probability
 *
 *     i > j:  P(i; a) P(j; b + x)
 *     i < j:  P(i; a + x) P(j; b)
 *     i = j:  either a common element had this value, or none did but an
 *             element only in A and another only in B did. No element had a
 *             larger value.
 *
 * where P(i; r) is the probability of value i at rate r. With the interval
 * [s, s + w) that a value stands for (see valueStart())
 *
 *     P(i; r) = exp(-r s) (1 - exp(-r w))
 *
 * and P(0; r) = exp(-r). When a + x and b + x are fixed, the probability of the
 * lower register of a pair doesn't depend on x. What is left depends on s only
 * through exp(-r s), and w only depends on the rank. So the sum of s and the
 * number of registers per rank are all we need. This also holds with
 * fingerprints, where there are many more values.
 */
typedef struct {
    double higherStart[2]; /* sum of s over registers of A (0) and B (1) that */
    uint64_t higher[2][65]; /* are the higher one of a pair, and their ranks */
    double equalStart; /* the same for pairs of equal registers */
    uint64_t equal[65];
} JointHistogram;


/* Reads the registers of a sketch in order of their index. */
typedef struct {
    HyperLogLog* hll;
    uint64_t pos; /* These are only used if sparse: the position in the tokens */
    uint64_t index; /* and the next register that isn't zero */
    uint64_t value;
    bool hasNext;
} RegisterReader;


static void startReader(RegisterReader* reader, HyperLogLog* hll)
{
    reader->hll = hll;
    reader->pos = 0;
    reader->index = 0;
    reader->value = 0;
    reader->hasNext = hll->isSparse &&
        nextSparseRegister(hll, &reader->pos, &reader->index, &reader->value);
}


/* Gets the value of register i. Must be called with i = 0, 1, 2, ... */
static inline uint64_t readRegister(RegisterReader* reader, uint64_t i)
{
    HyperLogLog* hll = reader->hll;

    if (!hll->isSparse) return getDenseRegister(i, hll->valueBits, hll->registers);
    if (!reader->hasNext || reader->index != i) return 0;

    uint64_t value = reader->value;
    reader->hasNext = nextSparseRegister(hll, &reader->pos, &reader->index, &reader->value);

    return value;
}


/* Summarizes the register pairs. The buffers must be empty. */
static void buildJointHistogram(HyperLogLog* a, HyperLogLog* b, JointHistogram* joint)
{
    RegisterReader readerA, readerB;

    memset(joint, 0, sizeof(*joint));
    startReader(&readerA, a);
    startReader(&readerB, b);

    for (uint64_t i = 0; i < a->size; i++) {
        uint64_t va = readRegister(&readerA, i);
        uint64_t vb = readRegister(&readerB, i);

        if (va == vb) {
            joint->equal[valueRank(a, va)]++;
            joint->equalStart += valueStart(a, va);
        } else {
            int side = va < vb;
            uint64_t value = side ? vb : va;

            joint->higher[side][valueRank(a, value)]++;
            joint->higherStart[side] += valueStart(a, value);
        }
    }
}


/* Log likelihood that x common elements reach each register, given the rates
 * of all elements of A and B and up to a constant. Every sum treats A and B
 * alike, so that swapping them gives exactly the same result. This needs
 * -ffp-contract=off (see setup.py), as fused operations round differently. */
static double jointLogLikelihood(const JointHistogram* joint, const double* widths,
    unsigned ranks, double rateA, double rateB, double x)
{
    double a = rateA - x;
    double b = rateB - x;
    double sum = -(a*joint->higherStart[0] + b*joint->higherStart[1]) -
        (rateA + rateB - x)*joint->equalStart;

    for (unsigned k = 1; k <= ranks; k++) {
        double w = widths[k];
        double higherA = 0.0, higherB = 0.0;

        if (joint->higher[0][k] > 0) {
            higherA = (double)joint->higher[0][k]*log(-expm1(-a*w));
        }
        if (joint->higher[1][k] > 0) {
            higherB = (double)joint->higher[1][k]*log(-expm1(-b*w));
        }

        sum += higherA + higherB;

        if (joint->equal[k] > 0) {
            sum += (double)joint->equal[k]*log(
                exp(-x*w)*(expm1(-a*w)*expm1(-b*w)) - expm1(-x*w));
        }
    }

    return sum;
}


/* Estimates the intersection cardinality from the registers. The sizes of A
 * and B are kept at their own estimates and only the size of the intersection
 * is varied to maximize the joint likelihood. Varying all three has the same
 * error. Better estimates of the sizes help if the intersection is large. A and B
 * must have the same number of registers and empty buffers. */
static double intersectRegisters(HyperLogLog* a, HyperLogLog* b, double sizeA, double sizeB)
{
    enum { STEPS = 24 };
    const double golden = 0.6180339887498949;
    const double maxSize = 18446744073709551616.0; /* Saturated registers give infinity */
    JointHistogram joint;
    unsigned ranks = (unsigned)maxRank(a);
    double widths[65];
    double m = (double)a->size;
    double rateA = fmin(sizeA, maxSize)/m;
    double rateB = fmin(sizeB, maxSize)/m;
    double smaller = fmin(rateA, rateB);

    if (smaller <= 0.0) return 0.0;

    buildJointHistogram(a, b, &joint);

    for (unsigned k = 1; k <= ranks; k++) widths[k] = valueWidth(a, k);

    /* Search over log(x), first on a coarse grid. The rates of the elements in
     * only one of the sketches must stay above zero. */
    double max = log(smaller*(1.0 - 1e-9));
    double step = log(1e7)/STEPS;
    double best = -INFINITY;
    int bestStep = 0;

    for (int i = 0; i <= STEPS; i++) {
        double value = jointLogLikelihood(&joint, widths, ranks, rateA, rateB, exp(max - i*step));

        if (value > best) {
            best = value;
            bestStep = i;
        }
    }

    if (bestStep == STEPS) return 0.0; /* The likelihood is largest without common elements */

    /* Then by golden section search around the best grid point */
    double low = max - (bestStep + 1)*step;
    double high = bestStep > 0 ? max - (bestStep - 1)*step : max;
    double x1 = high - golden*(high - low);
    double x2 = low + golden*(high - low);
    double f1 = jointLogLikelihood(&joint, widths, ranks, rateA, rateB, exp(x1));
    double f2 = jointLogLikelihood(&joint, widths, ranks, rateA, rateB, exp(x2));

    while (high - low > 1e-4) {
        if (f1 > f2) {
            high = x2;
            x2 = x1;
            f2 = f1;
            x1 = high - golden*(high - low);
            f1 = jointLogLikelihood(&joint, widths, ranks, rateA, rateB, exp(x1));
        } else {
            low = x1;
            x1 = x2;
            f1 = f2;
            x2 = low + golden*(high - low);
            f2 = jointLogLikelihood(&joint, widths, ranks, rateA, rateB, exp(x2));
        }
    }

    /* The end of the range is only reached if one sketch contains the other */
    if (bestStep == 0 && best >= fmax(f1, f2)) return smaller*m;

    return exp(0.5*(low + high))*m;
}


/* Print the bits in a byte. */
void printByte(uint8_t b)
{
    for (int i = 0; i < 8; i++) {
        printf("%d", !!((b << i) & 0x80));
    }
}


/* Check if a register index is valid, if not then set an error message. */
uint8_t isValidIndex(uint64_t index, uint64_t size)
{
    uint8_t valid = 1;

    if (index > size - 1) {
        char* msg = "Index exceeds the number of registers.";
        PyErr_SetString(PyExc_IndexError, msg);
        valid = 0;
    }

    return valid;
}
