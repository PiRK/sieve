/* The slow part of the search: hashing all our scripts for each block.
 * This does the same thing as match_any in src/sieve/gcs.py, which is used when this
 * library is missing. */

#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#define P 19
#define M 784931

#ifdef _WIN32
#define EXPORT __declspec(dllexport)
#else
#define EXPORT __attribute__((visibility("default")))
#endif

#define ROTL(x, b) (((x) << (b)) | ((x) >> (64 - (b))))
#define SIPROUND                                                               \
    do {                                                                       \
        v0 += v1; v1 = ROTL(v1, 13); v1 ^= v0; v0 = ROTL(v0, 32);              \
        v2 += v3; v3 = ROTL(v3, 16); v3 ^= v2;                                 \
        v0 += v3; v3 = ROTL(v3, 21); v3 ^= v0;                                 \
        v2 += v1; v1 = ROTL(v1, 17); v1 ^= v2; v2 = ROTL(v2, 32);              \
    } while (0)

static uint64_t read_le64(const uint8_t *data, size_t size) {
    uint64_t result = 0;
    for (size_t i = 0; i < size; i++) {
        result |= (uint64_t)data[i] << (8 * i);
    }
    return result;
}

/* SipHash-2-4 */
static uint64_t siphash(uint64_t k0, uint64_t k1, const uint8_t *data, size_t size) {
    uint64_t v0 = 0x736f6d6570736575ULL ^ k0, v1 = 0x646f72616e646f6dULL ^ k1;
    uint64_t v2 = 0x6c7967656e657261ULL ^ k0, v3 = 0x7465646279746573ULL ^ k1;
    for (size_t left = size;; left -= 8, data += 8) {
        uint64_t word = left >= 8 ? read_le64(data, 8)
                                  : read_le64(data, left) | (uint64_t)size << 56;
        v3 ^= word;
        SIPROUND;
        SIPROUND;
        v0 ^= word;
        if (left < 8) {
            break;
        }
    }
    v2 ^= 0xff;
    SIPROUND;
    SIPROUND;
    SIPROUND;
    SIPROUND;
    return v0 ^ v1 ^ v2 ^ v3;
}

/* The upper half of a 128-bit product */
static uint64_t multiply_high(uint64_t a, uint64_t b) {
    uint64_t a0 = (uint32_t)a, a1 = a >> 32, b0 = (uint32_t)b, b1 = b >> 32;
    uint64_t middle = a1 * b0 + (a0 * b0 >> 32);
    uint64_t other = a0 * b1 + (uint32_t)middle;
    return a1 * b1 + (middle >> 32) + (other >> 32);
}

static int compare(const void *a, const void *b) {
    uint64_t x = *(const uint64_t *)a, y = *(const uint64_t *)b;
    return (x > y) - (x < y);
}

/* Search scripts in the elements of a filter, without their count.
 *
 * The scripts are concatenated, and ends has the position of the end of each one.
 * Return 1 if one is found, 0 if none is, -1 if the filter is truncated and -2 if there
 * is not enough memory. */
EXPORT int sieve_match_any(const uint8_t *filter, size_t filter_size, uint64_t count,
                           const uint8_t *block_hash, const uint8_t *scripts,
                           const uint32_t *ends, size_t script_count) {
    if (count == 0 || script_count == 0) {
        return 0;
    }
    uint64_t *wanted = malloc(script_count * sizeof(*wanted));
    if (wanted == NULL) {
        return -2;
    }
    uint64_t k0 = read_le64(block_hash, 8), k1 = read_le64(block_hash + 8, 8);
    uint32_t start = 0;
    for (size_t i = 0; i < script_count; i++) {
        uint64_t hash = siphash(k0, k1, scripts + start, ends[i] - start);
        wanted[i] = multiply_high(hash, count * M);
        start = ends[i];
    }
    qsort(wanted, script_count, sizeof(*wanted), compare);

    int result = 0;
    uint64_t value = 0, bits = (uint64_t)filter_size * 8, position = 0;
    size_t next = 0;
    for (uint64_t i = 0; i < count; i++) {
        /* The quotient is in unary (as many 1s, then a 0), the remainder in binary. */
        uint64_t quotient = 0, remainder = 0;
        while (position < bits && filter[position / 8] >> (7 - position % 8) & 1) {
            quotient++;
            position++;
        }
        position++;
        if (position + P > bits) {
            result = -1;
            break;
        }
        for (int j = 0; j < P; j++, position++) {
            remainder = remainder << 1 | (filter[position / 8] >> (7 - position % 8) & 1);
        }
        value += (quotient << P) + remainder;
        while (next < script_count && wanted[next] < value) {
            next++;
        }
        if (next == script_count) {
            break;
        }
        if (wanted[next] == value) {
            result = 1;
            break;
        }
    }
    free(wanted);
    return result;
}
