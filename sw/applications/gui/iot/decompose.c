// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0
//
// Tonic/phasic decomposition of one conductance batch, fixed-point port of
// the smoothness-prior solvers from Blanca's tfg_blanca application
// (github.com/Blanca-c-m/x-heep, sw/applications/tfg_blanca): the tonic is
// the solution of
//     (I + lambda^2 * D2^T D2) tonic = conductance,
// with D2 the second-difference operator and phasic = conductance - tonic
// (cvxEDA-style smoothness prior; the same model the GUI's own decomposition
// uses host-side).
//
// The pentadiagonal system is solved in fixed point after scaling the
// equation by 1/lambda^2:
//     (eps*I + M) t = eps*x,   M = D2^T D2,   eps = 1/lambda^2,
// which keeps every stored quantity inside int32:
//   - matrix entries in Q28: the M diagonals are 6/-4/1 scaled by 2^28,
//     eps_q = 2^28 / lambda^2. Seven times this scale still fits int32.
//   - signal vectors in Q16 (conductance << 16), so nS values up to 65535
//     stay exact and products fit in int64.
//   - every product runs in int64 and is stored back into int32, except the
//     inverted main diagonal: inv = 2^56 / U[i][i] is kept in int64.
//     Products with it fit: b * inv = t * 2^28. The endpoint line is removed
//     before solving and restored afterwards to preserve the affine nullspace.
// One decomposition = one forward + one back substitution over the stored
// factorization: no division per batch, because the main diagonal inverse
// (2^56 / U[i][i]) is folded into the factorization. One division computes
// the endpoint-line slope per batch; factorization divisions only run in
// build_band(), i.e. when lambda or the batch size changed (tfg_blanca
// descompv3 approach).

#include "iot_config.h"

#if IOT_PROCESSING_LEVEL >= 1

#include <stdbool.h>
#include <stdint.h>

#include "div64.h"
#include "decompose.h"

#define DC_N IOT_DECOMP_MAX_SAMPLES
#define MATRIX_BITS 28
#define ONE_M (1 << MATRIX_BITS) // 7*ONE_M still fits int32 (lambda >= 1)
#define LAMBDA_MAX 1000  // keeps eps_q >= 268 with usable precision

// Components of the last decomposition; iot_decomposition_samples() says how
// many entries are valid (0 when the batch was skipped). Everything lives in
// SRAM1 next to the DMA buffer (see IOT_SRAM1): SRAM0 only holds code.
static uint16_t tonic_buf[DC_N] IOT_SRAM1;
static int32_t phasic_buf[DC_N] IOT_SRAM1;
static uint32_t last_n;

// Pentadiagonal factorization of B = eps*I + M: the two sub-diagonal
// multipliers L, the two upper diagonals of U, and the inverted main
// diagonal (2^56 / U[i][i], int64: corner pivots shrink with lambda) that
// removes every division from the solve.
static int32_t fac_l1[DC_N] IOT_SRAM1, fac_l2[DC_N] IOT_SRAM1,
    fac_u1[DC_N] IOT_SRAM1, fac_u2[DC_N] IOT_SRAM1;
static int64_t fac_inv[DC_N] IOT_SRAM1;
// Per-batch substitution scratch: b (RHS, Q16) and t (tonic, Q16) as int64.
// build_band() overlays its working diagonals on this array (it needs 3n
// int32 slots, the scratch provides 4n, and both are dead outside their use).
static int64_t solve_scratch[2 * DC_N] IOT_SRAM1;

static uint32_t active_lambda = IOT_LAMBDA;
static uint32_t factored_lambda = 0xFFFFFFFFu; // lambda the factorization was built for
static uint32_t factored_n;                    // batch size it was built for

uint32_t iot_decompose_lambda(void) {
    return active_lambda;
}

void iot_decompose_set_lambda(uint32_t lambda) {
    if (lambda > LAMBDA_MAX) lambda = LAMBDA_MAX;
    active_lambda = lambda; // the rebuild happens lazily on the next batch
}

// Banded LU factorization without pivoting of B = eps*I + M for one batch
// length n (4 <= n <= DC_N). tmp provides 3n int32 slots of build-only
// working space. M = D2^T D2: diagonal 1/5/6, first off-diagonal -2 at the
// edges and -4 inside, second off-diagonal 1 (tfg_blanca desprueba.c
// build_diagonales, with the lambda^2 factor replaced by eps = 1/lambda^2).
static void build_band(uint32_t n, int32_t eps_q, int32_t *l1, int32_t *l2,
                       int32_t *u1, int32_t *u2, int64_t *inv, int32_t *tmp) {
    int32_t *u0 = tmp;         // working main diagonal
    int32_t *w1 = tmp + n;     // working sub-diagonal B[i+1][i]
    int32_t *w2 = tmp + 2 * n; // working sub-sub-diagonal B[i+2][i]
    for (uint32_t i = 0; i < n; ++i) {
        int32_t m = (i == 0 || i == n - 1) ? 1 : (i == 1 || i == n - 2) ? 5 : 6;
        u0[i] = eps_q + m * ONE_M;
    }
    for (uint32_t i = 0; i + 1 < n; ++i) {
        u1[i] = (i == 0 || i == n - 2) ? -2 * ONE_M : -4 * ONE_M;
        w1[i + 1] = u1[i]; // symmetry
    }
    for (uint32_t i = 0; i + 2 < n; ++i) {
        u2[i] = ONE_M;
        w2[i + 2] = ONE_M; // never modified: outside the band width
    }
    for (uint32_t i = 0; i + 2 < n; ++i) {
        l1[i] = sdiv64_32((int64_t)w1[i + 1] * ONE_M, u0[i]);
        u0[i + 1] -= (int32_t)(((int64_t)l1[i] * u1[i]) >> MATRIX_BITS);
        u1[i + 1] -= (int32_t)(((int64_t)l1[i] * u2[i]) >> MATRIX_BITS);
        l2[i] = sdiv64_32((int64_t)w2[i + 2] * ONE_M, u0[i]);
        w1[i + 2] -= (int32_t)(((int64_t)l2[i] * u1[i]) >> MATRIX_BITS);
        u0[i + 2] -= (int32_t)(((int64_t)l2[i] * u2[i]) >> MATRIX_BITS);
    }
    l1[n - 2] = sdiv64_32((int64_t)w1[n - 1] * ONE_M, u0[n - 2]);
    u0[n - 1] -= (int32_t)(((int64_t)l1[n - 2] * u1[n - 2]) >> MATRIX_BITS);
    for (uint32_t i = 0; i < n; ++i) {
        inv[i] = sdiv64_32((int64_t)1 << (2 * MATRIX_BITS), u0[i]);
    }
}

// Forward + back substitution for one batch; see the Q16/Q28 conventions.
static void solve_band(uint32_t n, int32_t eps_q, const int32_t *l1,
                       const int32_t *l2, const int32_t *u1,
                       const int32_t *u2, const int64_t *inv, const uint16_t *x) {
    int64_t *b = solve_scratch;        // RHS: eps*x in Q16
    int64_t *t = solve_scratch + DC_N; // tonic solution in Q16
    // D2 annihilates affine signals. Remove the endpoint line before the
    // fixed-point solve, then add it back: DC/ramp must not acquire a false
    // phasic component or slope from small pivot quantization errors.
    int64_t origin = (int64_t)x[0] * 65536;
    int64_t step = sdiv64_32(((int64_t)x[n - 1] - x[0]) * 65536, n - 1);
    for (uint32_t i = 0; i < n; ++i) {
        b[i] = ((int64_t)eps_q * ((int64_t)x[i] * 65536 - origin - step * i)) >> MATRIX_BITS;
    }
    for (uint32_t i = 0; i + 2 < n; ++i) {
        b[i + 1] -= ((int64_t)l1[i] * b[i]) >> MATRIX_BITS;
        b[i + 2] -= ((int64_t)l2[i] * b[i]) >> MATRIX_BITS;
    }
    b[n - 1] -= ((int64_t)l1[n - 2] * b[n - 2]) >> MATRIX_BITS;
    t[n - 1] = (b[n - 1] * inv[n - 1]) >> MATRIX_BITS;
    t[n - 2] = ((b[n - 2] - (((int64_t)u1[n - 2] * t[n - 1]) >> MATRIX_BITS)) * inv[n - 2]) >> MATRIX_BITS;
    for (uint32_t i = n - 2; i-- > 0;) {
        int64_t rhs = b[i] - (((int64_t)u1[i] * t[i + 1]) >> MATRIX_BITS)
                          - (((int64_t)u2[i] * t[i + 2]) >> MATRIX_BITS);
        t[i] = (rhs * inv[i]) >> MATRIX_BITS;
    }
    for (uint32_t i = 0; i < n; ++i) {
        int64_t tonic = (t[i] + origin + step * i) >> 16;
        if (tonic < 0) tonic = 0;
        if (tonic > UINT16_MAX) tonic = UINT16_MAX;
        tonic_buf[i] = (uint16_t)tonic;
        phasic_buf[i] = (int32_t)x[i] - (int32_t)tonic;
    }
}

void iot_decompose(uint16_t *conductance_nS, uint32_t samples) {
    // D2 needs three points and the edge pattern below needs four; batches
    // outside [4, DC_N] skip decomposition (features see last_n == 0).
    if (samples < 4 || samples > DC_N) {
        last_n = 0;
        return;
    }
    if (active_lambda == 0) { // no smoothing: the tonic is the signal itself
        for (uint32_t i = 0; i < samples; ++i) {
            tonic_buf[i] = conductance_nS[i];
            phasic_buf[i] = 0;
        }
        last_n = samples;
        return;
    }
    int32_t eps_q = (int32_t)(ONE_M / (active_lambda * active_lambda));
    if (factored_lambda != active_lambda || factored_n != samples) {
        build_band(samples, eps_q, fac_l1, fac_l2, fac_u1, fac_u2, fac_inv,
                   (int32_t *)solve_scratch);
        factored_lambda = active_lambda;
        factored_n = samples;
    }
    solve_band(samples, eps_q, fac_l1, fac_l2, fac_u1, fac_u2, fac_inv,
               conductance_nS);
    last_n = samples;
}

const uint16_t *iot_decomposition_tonic(void) {
    return tonic_buf;
}

const int32_t *iot_decomposition_phasic(void) {
    return phasic_buf;
}

uint32_t iot_decomposition_samples(void) {
    return last_n;
}

#endif // IOT_PROCESSING_LEVEL >= 1
