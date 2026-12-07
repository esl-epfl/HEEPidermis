// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0

#ifndef DIV64_H_
#define DIV64_H_

// Division helpers that keep 64-bit division out of libgcc: the generic
// __udivdi3/__divdi3/__umoddi3 routines cost ~2.5 KB of SRAM0 (which only
// holds code on this platform), more than the whole deficit that kept the
// level-1 firmware from linking. RV32IMC divides 32-bit values in hardware,
// so the binary long division below trades a few hundred cycles per call
// (it runs once per sample in the conversion and per factorization pivot at
// build time) for that code space.

#include <stdint.h>

// Unsigned 64 / 32 -> full 64-bit quotient, remainder through *rem (may be
// NULL). The divisor must be non-zero: every caller either bounds the
// divisor or checks it first.
// noinline: with only ~a dozen call sites, one shared copy of the 64-step
// loop costs far less SRAM0 than an inlined expansion per site (this was
// measured at several hundred bytes, enough to break the level-1 link).
__attribute__((noinline)) static uint64_t
udiv64_32(uint64_t num, uint32_t den, uint32_t *rem) {
    uint64_t r = 0;
    uint64_t q = 0;
    for (int i = 63; i >= 0; --i) {
        r = (r << 1) | ((num >> i) & 1U);
        // 1ULL: the quotient bit index spans the whole 64 bits.
        if (r >= den) {
            r -= den;
            q |= 1ULL << i;
        }
    }
    if (rem != 0) *rem = (uint32_t)r;
    return q;
}

// Signed 64 / 32 -> full 64-bit quotient. Truncation toward zero, like
// C's '/'.
__attribute__((noinline)) static int64_t sdiv64_32(int64_t num, int32_t den) {
    uint64_t q = udiv64_32(num < 0 ? (uint64_t)(-num) : (uint64_t)num,
                           den < 0 ? (uint32_t)(-den) : (uint32_t)den, 0);
    return (num < 0) == (den < 0) ? (int64_t)q : -(int64_t)q;
}

#endif // DIV64_H_
