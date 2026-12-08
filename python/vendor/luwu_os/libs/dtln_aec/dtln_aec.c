/*
 * Pure-C DTLN-AEC 128 Inference Engine (Zero Framework Dependencies)
 *
 * Supports:
 *   - mode 0 (FP32):   FP32 packed weights + ARMv8 NEON 4x4 chunked GEMM
 *   - mode 1 (W8A32):  Per-row INT8 weights + FP32 activations (L1 panel dequant)
 *   - mode 2 (W8A8):   Per-row INT8 weights + dynamic INT8 activations (ARMv8.0 vmull/vmlal/vpadalq)
 *   - mode 3 (HYBRID): W8A32 for enc_w/dec_w, W8A8 for LSTMs + Dense
 */

#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(__ARM_NEON) || defined(__aarch64__)
#include <arm_neon.h>
#define DTLN_USE_NEON 1
#else
#define DTLN_USE_NEON 0
#endif

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

#define DTLN_BLOCK 512
#define DTLN_HOP 128
#define DTLN_BINS 257
#define DTLN_HIDDEN 128
#define DTLN_MAX_BATCH 16

#define DTLN_DTYPE_FP32 0
#define DTLN_DTYPE_INT8 1

#define DTLN_MODE_FP32 0
#define DTLN_MODE_W8A32 1
#define DTLN_MODE_W8A8 2
#define DTLN_MODE_HYBRID 3

typedef struct {
    const float *f32;    /* [M/4, K/4, 4, 4] when FP32 */
    const int8_t *i8;    /* [M/4, K/16, 4, 16] when INT8 */
    const float *scale;  /* [M] when INT8 */
    int M;
    int K;
} DtlnMat;

typedef struct {
    uint8_t *blob;
    size_t blob_size;
    int dtype;
    int mode;
    float eps1;
    float eps2;

    /* Vectors */
    const float *ln4_g, *ln4_b, *ln5_g, *ln5_b;
    const float *l4_b, *l5_b, *d1_b;
    const float *ln6_g, *ln6_b, *ln7_g, *ln7_b;
    const float *l6_b, *l7_b, *d2_b;

    /* Matrices */
    DtlnMat l4_wx, l4_wh, l5_wx, l5_wh, d1_w;
    DtlnMat enc_w, l6_wx, l6_wh, l7_wx, l7_wh, d2_w, dec_w;

    /* Precomputed FFT tables (256-pt complex + 512-pt real unpack) */
    uint8_t bitrev256[256];
    float tw256_re[256];
    float tw256_im[256];
    float tw512_re[129];
    float tw512_im[129];

    /* Persistent streaming state */
    float mic_buf[DTLN_BLOCK];
    float ref_buf[DTLN_BLOCK];
    float ola_buf[DTLN_BLOCK];

    float m1_h0[DTLN_HIDDEN], m1_c0[DTLN_HIDDEN];
    float m1_h1[DTLN_HIDDEN], m1_c1[DTLN_HIDDEN];
    float m2_h0[DTLN_HIDDEN], m2_c0[DTLN_HIDDEN];
    float m2_h1[DTLN_HIDDEN], m2_c1[DTLN_HIDDEN];

    /* Streaming arbitrary-chunk staging (for e.g. 960-sample 60ms chunks) */
    float in_mic_rem[DTLN_HOP];
    float in_ref_rem[DTLN_HOP];
    int in_rem_len;
    float out_rem[DTLN_HOP];
    int out_rem_len;

    /* Scratch buffers for batched chunk execution (up to DTLN_MAX_BATCH frames) */
    float spec_re[DTLN_MAX_BATCH][DTLN_BINS];
    float spec_im[DTLN_MAX_BATCH][DTLN_BINS];
    float m1_in[DTLN_MAX_BATCH][528];      /* padded to 528 */
    float m1_gates0[DTLN_MAX_BATCH][512];
    float m1_h0_seq[DTLN_MAX_BATCH][128];
    float m1_gates1[DTLN_MAX_BATCH][512];
    float m1_h1_seq[DTLN_MAX_BATCH][128];
    float m1_mask[DTLN_MAX_BATCH][260];

    /* Model 2 scratch: [0..B-1]=est, [B..2B-1]=ref_time */
    float m2_time_pair[2 * DTLN_MAX_BATCH][512];
    float m2_enc_pair[2 * DTLN_MAX_BATCH][512];
    float m2_in[DTLN_MAX_BATCH][1024];
    float m2_gates0[DTLN_MAX_BATCH][512];
    float m2_h0_seq[DTLN_MAX_BATCH][128];
    float m2_gates1[DTLN_MAX_BATCH][512];
    float m2_h1_seq[DTLN_MAX_BATCH][128];
    float m2_mask[DTLN_MAX_BATCH][512];
    float m2_masked_enc[DTLN_MAX_BATCH][512];
    float m2_out[DTLN_MAX_BATCH][512];

    /* Quantized activation scratch for W8A8 */
    int8_t act_q[2 * DTLN_MAX_BATCH][1024];
    float act_s[2 * DTLN_MAX_BATCH];

    /* L1 panel dequantization scratch for W8A32: 4 rows * max K (1024) */
    float w_panel_f32[4 * 1024];
} DtlnContext;

/* ======================== Radix-2 512-pt Real FFT ======================== */

static void fft_init_tables(DtlnContext *ctx) {
    for (int i = 0; i < 256; i++) {
        int r = 0, x = i;
        for (int b = 0; b < 8; b++) {
            r = (r << 1) | (x & 1);
            x >>= 1;
        }
        ctx->bitrev256[i] = (uint8_t)r;
    }
    /* Stage twiddles for 256-pt FFT: stage size m = 2,4,8,...,256 */
    int idx = 0;
    for (int half = 1; half < 256; half <<= 1) {
        double step = -M_PI / (double)half;
        for (int k = 0; k < half; k++) {
            ctx->tw256_re[idx] = (float)cos(step * k);
            ctx->tw256_im[idx] = (float)sin(step * k);
            idx++;
        }
    }
    for (int k = 0; k <= 128; k++) {
        double ang = -2.0 * M_PI * (double)k / 512.0;
        ctx->tw512_re[k] = (float)cos(ang);
        ctx->tw512_im[k] = (float)sin(ang);
    }
}

static void fft256_inplace(const DtlnContext *ctx, float re[256], float im[256]) {
    for (int i = 0; i < 256; i++) {
        int j = ctx->bitrev256[i];
        if (i < j) {
            float tr = re[i]; re[i] = re[j]; re[j] = tr;
            float ti = im[i]; im[i] = im[j]; im[j] = ti;
        }
    }
    int tw_off = 0;
    for (int half = 1; half < 256; half <<= 1) {
        int step = half << 1;
        const float *wr_tab = ctx->tw256_re + tw_off;
        const float *wi_tab = ctx->tw256_im + tw_off;
        for (int base = 0; base < 256; base += step) {
            for (int k = 0; k < half; k++) {
                int i0 = base + k;
                int i1 = i0 + half;
                float wr = wr_tab[k];
                float wi = wi_tab[k];
                float r1 = re[i1], m1 = im[i1];
                float tr = wr * r1 - wi * m1;
                float ti = wr * m1 + wi * r1;
                float r0 = re[i0], m0 = im[i0];
                re[i0] = r0 + tr;
                im[i0] = m0 + ti;
                re[i1] = r0 - tr;
                im[i1] = m0 - ti;
            }
        }
        tw_off += half;
    }
}

static void rfft512(const DtlnContext *ctx, const float in[512], float out_re[257], float out_im[257]) {
    float re[256], im[256];
    for (int k = 0; k < 256; k++) {
        re[k] = in[2 * k];
        im[k] = in[2 * k + 1];
    }
    fft256_inplace(ctx, re, im);

    out_re[0] = re[0] + im[0];
    out_im[0] = 0.0f;
    out_re[256] = re[0] - im[0];
    out_im[256] = 0.0f;

    out_re[128] = re[128];
    out_im[128] = -im[128];

    for (int k = 1; k < 128; k++) {
        int nk = 256 - k;
        float r1 = re[k], i1 = im[k];
        float r2 = re[nk], i2 = im[nk];
        float er = 0.5f * (r1 + r2);
        float ei = 0.5f * (i1 - i2);
        float or_ = 0.5f * (i1 + i2);
        float oi = 0.5f * (r2 - r1);
        float wr = ctx->tw512_re[k];
        float wi = ctx->tw512_im[k];
        float tr = wr * or_ - wi * oi;
        float ti = wr * oi + wi * or_;
        out_re[k] = er + tr;
        out_im[k] = ei + ti;
        out_re[nk] = er - tr;
        out_im[nk] = ti - ei;
    }
}

static void irfft512(const DtlnContext *ctx, const float in_re[257], const float in_im[257], float out[512]) {
    float re[256], im[256];
    re[0] = 0.5f * (in_re[0] + in_re[256]);
    im[0] = 0.5f * (in_re[0] - in_re[256]);
    re[128] = in_re[128];
    im[128] = -in_im[128];

    for (int k = 1; k < 128; k++) {
        int nk = 256 - k;
        float r1 = in_re[k], i1 = in_im[k];
        float r2 = in_re[nk], i2 = -in_im[nk];
        float er = 0.5f * (r1 + r2);
        float ei = 0.5f * (i1 + i2);
        float dr = 0.5f * (r1 - r2);
        float di = 0.5f * (i1 - i2);
        /* Multiply D by conj(W_512^k) = (wr, -wi) */
        float wr = ctx->tw512_re[k];
        float wi = -ctx->tw512_im[k];
        float or_ = wr * dr - wi * di;
        float oi = wr * di + wi * dr;
        /* Z[k] = E + j*O = (er - oi) + j*(ei + or_) */
        re[k] = er - oi;
        im[k] = ei + or_;
        /* Z[nk] = conj(E - j*O) = (er + oi) + j*(-ei + or_) */
        re[nk] = er + oi;
        im[nk] = or_ - ei;
    }

    /* IFFT_256(Z) = conj(FFT_256(conj(Z))) / 256 */
    for (int k = 0; k < 256; k++) im[k] = -im[k];
    fft256_inplace(ctx, re, im);
    const float inv = 1.0f / 256.0f;
    for (int k = 0; k < 256; k++) {
        out[2 * k] = re[k] * inv;
        out[2 * k + 1] = -im[k] * inv;
    }
}

/* ======================== GEMM / GEMV Kernels ======================== */

#if DTLN_USE_NEON

static inline float32x4_t hsum4_f32(float32x4_t r0, float32x4_t r1, float32x4_t r2, float32x4_t r3) {
    float32x4_t s01 = vpaddq_f32(r0, r1);
    float32x4_t s23 = vpaddq_f32(r2, r3);
    return vpaddq_f32(s01, s23);
}

static inline int32x4_t hsum4_s32(int32x4_t r0, int32x4_t r1, int32x4_t r2, int32x4_t r3) {
    int32x4_t s01 = vpaddq_s32(r0, r1);
    int32x4_t s23 = vpaddq_s32(r2, r3);
    return vpaddq_s32(s01, s23);
}

static void gemm_fp32_panel(
    const float *wp,
    const float *X, int ldx,
    const float *bias_m,
    float *Y, int ldy,
    int K, int N, int accumulate, int m
) {
    int n = 0;
    float32x4_t vb = bias_m ? vld1q_f32(bias_m) : vdupq_n_f32(0.0f);

    for (; n + 4 <= N; n += 4) {
        const float *x0 = X + (n + 0) * ldx;
        const float *x1 = X + (n + 1) * ldx;
        const float *x2 = X + (n + 2) * ldx;
        const float *x3 = X + (n + 3) * ldx;
        const float *w = wp;

        float32x4_t c00 = vdupq_n_f32(0.0f), c01 = vdupq_n_f32(0.0f), c02 = vdupq_n_f32(0.0f), c03 = vdupq_n_f32(0.0f);
        float32x4_t c10 = vdupq_n_f32(0.0f), c11 = vdupq_n_f32(0.0f), c12 = vdupq_n_f32(0.0f), c13 = vdupq_n_f32(0.0f);
        float32x4_t c20 = vdupq_n_f32(0.0f), c21 = vdupq_n_f32(0.0f), c22 = vdupq_n_f32(0.0f), c23 = vdupq_n_f32(0.0f);
        float32x4_t c30 = vdupq_n_f32(0.0f), c31 = vdupq_n_f32(0.0f), c32 = vdupq_n_f32(0.0f), c33 = vdupq_n_f32(0.0f);

        for (int k = 0; k < K; k += 4) {
            float32x4_t w0 = vld1q_f32(w + 0);
            float32x4_t w1 = vld1q_f32(w + 4);
            float32x4_t w2 = vld1q_f32(w + 8);
            float32x4_t w3 = vld1q_f32(w + 12);
            w += 16;

            float32x4_t vx0 = vld1q_f32(x0 + k);
            float32x4_t vx1 = vld1q_f32(x1 + k);
            float32x4_t vx2 = vld1q_f32(x2 + k);
            float32x4_t vx3 = vld1q_f32(x3 + k);

            c00 = vfmaq_f32(c00, w0, vx0); c01 = vfmaq_f32(c01, w0, vx1);
            c02 = vfmaq_f32(c02, w0, vx2); c03 = vfmaq_f32(c03, w0, vx3);

            c10 = vfmaq_f32(c10, w1, vx0); c11 = vfmaq_f32(c11, w1, vx1);
            c12 = vfmaq_f32(c12, w1, vx2); c13 = vfmaq_f32(c13, w1, vx3);

            c20 = vfmaq_f32(c20, w2, vx0); c21 = vfmaq_f32(c21, w2, vx1);
            c22 = vfmaq_f32(c22, w2, vx2); c23 = vfmaq_f32(c23, w2, vx3);

            c30 = vfmaq_f32(c30, w3, vx0); c31 = vfmaq_f32(c31, w3, vx1);
            c32 = vfmaq_f32(c32, w3, vx2); c33 = vfmaq_f32(c33, w3, vx3);
        }

        float32x4_t o0 = vaddq_f32(hsum4_f32(c00, c10, c20, c30), vb);
        float32x4_t o1 = vaddq_f32(hsum4_f32(c01, c11, c21, c31), vb);
        float32x4_t o2 = vaddq_f32(hsum4_f32(c02, c12, c22, c32), vb);
        float32x4_t o3 = vaddq_f32(hsum4_f32(c03, c13, c23, c33), vb);

        float *y0 = Y + (n + 0) * ldy + m;
        float *y1 = Y + (n + 1) * ldy + m;
        float *y2 = Y + (n + 2) * ldy + m;
        float *y3 = Y + (n + 3) * ldy + m;

        if (accumulate) {
            o0 = vaddq_f32(o0, vld1q_f32(y0));
            o1 = vaddq_f32(o1, vld1q_f32(y1));
            o2 = vaddq_f32(o2, vld1q_f32(y2));
            o3 = vaddq_f32(o3, vld1q_f32(y3));
        }
        vst1q_f32(y0, o0);
        vst1q_f32(y1, o1);
        vst1q_f32(y2, o2);
        vst1q_f32(y3, o3);
    }

    for (; n + 2 <= N; n += 2) {
        const float *x0 = X + (n + 0) * ldx;
        const float *x1 = X + (n + 1) * ldx;
        const float *w = wp;

        float32x4_t c00 = vdupq_n_f32(0.0f), c01 = vdupq_n_f32(0.0f);
        float32x4_t c10 = vdupq_n_f32(0.0f), c11 = vdupq_n_f32(0.0f);
        float32x4_t c20 = vdupq_n_f32(0.0f), c21 = vdupq_n_f32(0.0f);
        float32x4_t c30 = vdupq_n_f32(0.0f), c31 = vdupq_n_f32(0.0f);

        for (int k = 0; k < K; k += 4) {
            float32x4_t w0 = vld1q_f32(w + 0);
            float32x4_t w1 = vld1q_f32(w + 4);
            float32x4_t w2 = vld1q_f32(w + 8);
            float32x4_t w3 = vld1q_f32(w + 12);
            w += 16;

            float32x4_t vx0 = vld1q_f32(x0 + k);
            float32x4_t vx1 = vld1q_f32(x1 + k);

            c00 = vfmaq_f32(c00, w0, vx0); c01 = vfmaq_f32(c01, w0, vx1);
            c10 = vfmaq_f32(c10, w1, vx0); c11 = vfmaq_f32(c11, w1, vx1);
            c20 = vfmaq_f32(c20, w2, vx0); c21 = vfmaq_f32(c21, w2, vx1);
            c30 = vfmaq_f32(c30, w3, vx0); c31 = vfmaq_f32(c31, w3, vx1);
        }

        float32x4_t o0 = vaddq_f32(hsum4_f32(c00, c10, c20, c30), vb);
        float32x4_t o1 = vaddq_f32(hsum4_f32(c01, c11, c21, c31), vb);

        float *y0 = Y + (n + 0) * ldy + m;
        float *y1 = Y + (n + 1) * ldy + m;
        if (accumulate) {
            o0 = vaddq_f32(o0, vld1q_f32(y0));
            o1 = vaddq_f32(o1, vld1q_f32(y1));
        }
        vst1q_f32(y0, o0);
        vst1q_f32(y1, o1);
    }

    if (n < N) {
        const float *x0 = X + n * ldx;
        const float *w = wp;
        float32x4_t c0 = vdupq_n_f32(0.0f), c1 = vdupq_n_f32(0.0f);
        float32x4_t c2 = vdupq_n_f32(0.0f), c3 = vdupq_n_f32(0.0f);
        for (int k = 0; k < K; k += 4) {
            float32x4_t vx = vld1q_f32(x0 + k);
            c0 = vfmaq_f32(c0, vld1q_f32(w + 0), vx);
            c1 = vfmaq_f32(c1, vld1q_f32(w + 4), vx);
            c2 = vfmaq_f32(c2, vld1q_f32(w + 8), vx);
            c3 = vfmaq_f32(c3, vld1q_f32(w + 12), vx);
            w += 16;
        }
        float32x4_t o0 = vaddq_f32(hsum4_f32(c0, c1, c2, c3), vb);
        float *y0 = Y + n * ldy + m;
        if (accumulate) o0 = vaddq_f32(o0, vld1q_f32(y0));
        vst1q_f32(y0, o0);
    }
}

static void dequant_panel_i8_to_f32_4x4(
    const int8_t *wi8, const float *scale4, float *dst_4x4, int K
) {
    float32x4_t s0 = vdupq_n_f32(scale4[0]);
    float32x4_t s1 = vdupq_n_f32(scale4[1]);
    float32x4_t s2 = vdupq_n_f32(scale4[2]);
    float32x4_t s3 = vdupq_n_f32(scale4[3]);

    for (int k = 0; k < K; k += 16) {
        /* wi8 has 4 rows x 16 int8 contiguous */
        int8x16_t r0 = vld1q_s8(wi8 + 0);
        int8x16_t r1 = vld1q_s8(wi8 + 16);
        int8x16_t r2 = vld1q_s8(wi8 + 32);
        int8x16_t r3 = vld1q_s8(wi8 + 48);
        wi8 += 64;

        int16x8_t r0_lo = vmovl_s8(vget_low_s8(r0)),  r0_hi = vmovl_s8(vget_high_s8(r0));
        int16x8_t r1_lo = vmovl_s8(vget_low_s8(r1)),  r1_hi = vmovl_s8(vget_high_s8(r1));
        int16x8_t r2_lo = vmovl_s8(vget_low_s8(r2)),  r2_hi = vmovl_s8(vget_high_s8(r2));
        int16x8_t r3_lo = vmovl_s8(vget_low_s8(r3)),  r3_hi = vmovl_s8(vget_high_s8(r3));

        /* Block k+0..3 */
        vst1q_f32(dst_4x4 +  0, vmulq_f32(vcvtq_f32_s32(vmovl_s16(vget_low_s16(r0_lo))), s0));
        vst1q_f32(dst_4x4 +  4, vmulq_f32(vcvtq_f32_s32(vmovl_s16(vget_low_s16(r1_lo))), s1));
        vst1q_f32(dst_4x4 +  8, vmulq_f32(vcvtq_f32_s32(vmovl_s16(vget_low_s16(r2_lo))), s2));
        vst1q_f32(dst_4x4 + 12, vmulq_f32(vcvtq_f32_s32(vmovl_s16(vget_low_s16(r3_lo))), s3));
        /* Block k+4..7 */
        vst1q_f32(dst_4x4 + 16, vmulq_f32(vcvtq_f32_s32(vmovl_s16(vget_high_s16(r0_lo))), s0));
        vst1q_f32(dst_4x4 + 20, vmulq_f32(vcvtq_f32_s32(vmovl_s16(vget_high_s16(r1_lo))), s1));
        vst1q_f32(dst_4x4 + 24, vmulq_f32(vcvtq_f32_s32(vmovl_s16(vget_high_s16(r2_lo))), s2));
        vst1q_f32(dst_4x4 + 28, vmulq_f32(vcvtq_f32_s32(vmovl_s16(vget_high_s16(r3_lo))), s3));
        /* Block k+8..11 */
        vst1q_f32(dst_4x4 + 32, vmulq_f32(vcvtq_f32_s32(vmovl_s16(vget_low_s16(r0_hi))), s0));
        vst1q_f32(dst_4x4 + 36, vmulq_f32(vcvtq_f32_s32(vmovl_s16(vget_low_s16(r1_hi))), s1));
        vst1q_f32(dst_4x4 + 40, vmulq_f32(vcvtq_f32_s32(vmovl_s16(vget_low_s16(r2_hi))), s2));
        vst1q_f32(dst_4x4 + 44, vmulq_f32(vcvtq_f32_s32(vmovl_s16(vget_low_s16(r3_hi))), s3));
        /* Block k+12..15 */
        vst1q_f32(dst_4x4 + 48, vmulq_f32(vcvtq_f32_s32(vmovl_s16(vget_high_s16(r0_hi))), s0));
        vst1q_f32(dst_4x4 + 52, vmulq_f32(vcvtq_f32_s32(vmovl_s16(vget_high_s16(r1_hi))), s1));
        vst1q_f32(dst_4x4 + 56, vmulq_f32(vcvtq_f32_s32(vmovl_s16(vget_high_s16(r2_hi))), s2));
        vst1q_f32(dst_4x4 + 60, vmulq_f32(vcvtq_f32_s32(vmovl_s16(vget_high_s16(r3_hi))), s3));

        dst_4x4 += 64;
    }
}

static inline int32x4_t dot16_s8_acc(int32x4_t acc, int8x16_t a, int8x16_t b) {
    int16x8_t p = vmull_s8(vget_low_s8(a), vget_low_s8(b));
    p = vmlal_s8(p, vget_high_s8(a), vget_high_s8(b));
    return vpadalq_s16(acc, p);
}

static void quantize_f32_to_i8(const float *src, int8_t *dst, float *out_scale, int K) {
    float32x4_t vmax = vdupq_n_f32(0.0f);
    for (int k = 0; k < K; k += 4) {
        vmax = vmaxq_f32(vmax, vabsq_f32(vld1q_f32(src + k)));
    }
    float amax = vmaxvq_f32(vmax);
    if (amax <= 1e-12f) {
        *out_scale = 0.0f;
        memset(dst, 0, (size_t)K);
        return;
    }
    float s = amax / 127.0f;
    float inv = 127.0f / amax;
    *out_scale = s;
    float32x4_t vinv = vdupq_n_f32(inv);
    int32x4_t vmin_i = vdupq_n_s32(-127);
    int32x4_t vmax_i = vdupq_n_s32(127);
    for (int k = 0; k < K; k += 16) {
        int32x4_t q0 = vminq_s32(vmaxq_s32(vcvtnq_s32_f32(vmulq_f32(vld1q_f32(src + k +  0), vinv)), vmin_i), vmax_i);
        int32x4_t q1 = vminq_s32(vmaxq_s32(vcvtnq_s32_f32(vmulq_f32(vld1q_f32(src + k +  4), vinv)), vmin_i), vmax_i);
        int32x4_t q2 = vminq_s32(vmaxq_s32(vcvtnq_s32_f32(vmulq_f32(vld1q_f32(src + k +  8), vinv)), vmin_i), vmax_i);
        int32x4_t q3 = vminq_s32(vmaxq_s32(vcvtnq_s32_f32(vmulq_f32(vld1q_f32(src + k + 12), vinv)), vmin_i), vmax_i);
        int16x8_t p01 = vcombine_s16(vqmovn_s32(q0), vqmovn_s32(q1));
        int16x8_t p23 = vcombine_s16(vqmovn_s32(q2), vqmovn_s32(q3));
        vst1q_s8(dst + k, vcombine_s8(vqmovn_s16(p01), vqmovn_s16(p23)));
    }
}

static void gemm_w8a8_neon(
    DtlnContext *ctx, const DtlnMat *W,
    const float *X, int ldx,
    const float *bias,
    float *Y, int ldy,
    int N, int accumulate
) {
    const int M = W->M;
    const int K = W->K;
    for (int n = 0; n < N; n++) {
        quantize_f32_to_i8(X + n * ldx, ctx->act_q[n], &ctx->act_s[n], K);
    }

    for (int m = 0; m < M; m += 4) {
        const int8_t *wp = W->i8 + (size_t)m * (size_t)K;
        float32x4_t ws = vld1q_f32(W->scale + m);
        float32x4_t vb = bias ? vld1q_f32(bias + m) : vdupq_n_f32(0.0f);
        int n = 0;

        for (; n + 4 <= N; n += 4) {
            const int8_t *x0 = ctx->act_q[n + 0];
            const int8_t *x1 = ctx->act_q[n + 1];
            const int8_t *x2 = ctx->act_q[n + 2];
            const int8_t *x3 = ctx->act_q[n + 3];
            const int8_t *w = wp;

            int32x4_t c00 = vdupq_n_s32(0), c01 = vdupq_n_s32(0), c02 = vdupq_n_s32(0), c03 = vdupq_n_s32(0);
            int32x4_t c10 = vdupq_n_s32(0), c11 = vdupq_n_s32(0), c12 = vdupq_n_s32(0), c13 = vdupq_n_s32(0);
            int32x4_t c20 = vdupq_n_s32(0), c21 = vdupq_n_s32(0), c22 = vdupq_n_s32(0), c23 = vdupq_n_s32(0);
            int32x4_t c30 = vdupq_n_s32(0), c31 = vdupq_n_s32(0), c32 = vdupq_n_s32(0), c33 = vdupq_n_s32(0);

            for (int k = 0; k < K; k += 16) {
                int8x16_t w0 = vld1q_s8(w +  0);
                int8x16_t w1 = vld1q_s8(w + 16);
                int8x16_t w2 = vld1q_s8(w + 32);
                int8x16_t w3 = vld1q_s8(w + 48);
                w += 64;

                int8x16_t vx0 = vld1q_s8(x0 + k);
                int8x16_t vx1 = vld1q_s8(x1 + k);
                int8x16_t vx2 = vld1q_s8(x2 + k);
                int8x16_t vx3 = vld1q_s8(x3 + k);

                c00 = dot16_s8_acc(c00, w0, vx0); c01 = dot16_s8_acc(c01, w0, vx1);
                c02 = dot16_s8_acc(c02, w0, vx2); c03 = dot16_s8_acc(c03, w0, vx3);

                c10 = dot16_s8_acc(c10, w1, vx0); c11 = dot16_s8_acc(c11, w1, vx1);
                c12 = dot16_s8_acc(c12, w1, vx2); c13 = dot16_s8_acc(c13, w1, vx3);

                c20 = dot16_s8_acc(c20, w2, vx0); c21 = dot16_s8_acc(c21, w2, vx1);
                c22 = dot16_s8_acc(c22, w2, vx2); c23 = dot16_s8_acc(c23, w2, vx3);

                c30 = dot16_s8_acc(c30, w3, vx0); c31 = dot16_s8_acc(c31, w3, vx1);
                c32 = dot16_s8_acc(c32, w3, vx2); c33 = dot16_s8_acc(c33, w3, vx3);
            }

            float32x4_t o0 = vfmaq_f32(vb, vcvtq_f32_s32(hsum4_s32(c00, c10, c20, c30)), vmulq_n_f32(ws, ctx->act_s[n + 0]));
            float32x4_t o1 = vfmaq_f32(vb, vcvtq_f32_s32(hsum4_s32(c01, c11, c21, c31)), vmulq_n_f32(ws, ctx->act_s[n + 1]));
            float32x4_t o2 = vfmaq_f32(vb, vcvtq_f32_s32(hsum4_s32(c02, c12, c22, c32)), vmulq_n_f32(ws, ctx->act_s[n + 2]));
            float32x4_t o3 = vfmaq_f32(vb, vcvtq_f32_s32(hsum4_s32(c03, c13, c23, c33)), vmulq_n_f32(ws, ctx->act_s[n + 3]));

            float *y0 = Y + (n + 0) * ldy + m;
            float *y1 = Y + (n + 1) * ldy + m;
            float *y2 = Y + (n + 2) * ldy + m;
            float *y3 = Y + (n + 3) * ldy + m;
            if (accumulate) {
                o0 = vaddq_f32(o0, vld1q_f32(y0));
                o1 = vaddq_f32(o1, vld1q_f32(y1));
                o2 = vaddq_f32(o2, vld1q_f32(y2));
                o3 = vaddq_f32(o3, vld1q_f32(y3));
            }
            vst1q_f32(y0, o0); vst1q_f32(y1, o1); vst1q_f32(y2, o2); vst1q_f32(y3, o3);
        }

        for (; n < N; n++) {
            const int8_t *x0 = ctx->act_q[n];
            const int8_t *w = wp;
            int32x4_t c0 = vdupq_n_s32(0), c1 = vdupq_n_s32(0);
            int32x4_t c2 = vdupq_n_s32(0), c3 = vdupq_n_s32(0);
            for (int k = 0; k < K; k += 16) {
                int8x16_t vx = vld1q_s8(x0 + k);
                c0 = dot16_s8_acc(c0, vld1q_s8(w +  0), vx);
                c1 = dot16_s8_acc(c1, vld1q_s8(w + 16), vx);
                c2 = dot16_s8_acc(c2, vld1q_s8(w + 32), vx);
                c3 = dot16_s8_acc(c3, vld1q_s8(w + 48), vx);
                w += 64;
            }
            float32x4_t o0 = vfmaq_f32(vb, vcvtq_f32_s32(hsum4_s32(c0, c1, c2, c3)), vmulq_n_f32(ws, ctx->act_s[n]));
            float *y0 = Y + n * ldy + m;
            if (accumulate) o0 = vaddq_f32(o0, vld1q_f32(y0));
            vst1q_f32(y0, o0);
        }
    }
}

static void gemm_w8a32_neon(
    DtlnContext *ctx, const DtlnMat *W,
    const float *X, int ldx,
    const float *bias,
    float *Y, int ldy,
    int N, int accumulate
) {
    const int M = W->M;
    const int K = W->K;
    if (N == 1) {
        /* Inline W8A32 GEMV without temp panel write */
        const float *x0 = X;
        for (int m = 0; m < M; m += 4) {
            const int8_t *w = W->i8 + (size_t)m * (size_t)K;
            float32x4_t ws = vld1q_f32(W->scale + m);
            float32x4_t vb = bias ? vld1q_f32(bias + m) : vdupq_n_f32(0.0f);
            float32x4_t c0 = vdupq_n_f32(0.0f), c1 = vdupq_n_f32(0.0f);
            float32x4_t c2 = vdupq_n_f32(0.0f), c3 = vdupq_n_f32(0.0f);
            for (int k = 0; k < K; k += 16) {
                float32x4_t vx0 = vld1q_f32(x0 + k +  0);
                float32x4_t vx1 = vld1q_f32(x0 + k +  4);
                float32x4_t vx2 = vld1q_f32(x0 + k +  8);
                float32x4_t vx3 = vld1q_f32(x0 + k + 12);

                int8x16_t r0 = vld1q_s8(w +  0);
                int16x8_t r0l = vmovl_s8(vget_low_s8(r0)), r0h = vmovl_s8(vget_high_s8(r0));
                c0 = vfmaq_f32(c0, vcvtq_f32_s32(vmovl_s16(vget_low_s16(r0l))), vx0);
                c0 = vfmaq_f32(c0, vcvtq_f32_s32(vmovl_s16(vget_high_s16(r0l))), vx1);
                c0 = vfmaq_f32(c0, vcvtq_f32_s32(vmovl_s16(vget_low_s16(r0h))), vx2);
                c0 = vfmaq_f32(c0, vcvtq_f32_s32(vmovl_s16(vget_high_s16(r0h))), vx3);

                int8x16_t r1 = vld1q_s8(w + 16);
                int16x8_t r1l = vmovl_s8(vget_low_s8(r1)), r1h = vmovl_s8(vget_high_s8(r1));
                c1 = vfmaq_f32(c1, vcvtq_f32_s32(vmovl_s16(vget_low_s16(r1l))), vx0);
                c1 = vfmaq_f32(c1, vcvtq_f32_s32(vmovl_s16(vget_high_s16(r1l))), vx1);
                c1 = vfmaq_f32(c1, vcvtq_f32_s32(vmovl_s16(vget_low_s16(r1h))), vx2);
                c1 = vfmaq_f32(c1, vcvtq_f32_s32(vmovl_s16(vget_high_s16(r1h))), vx3);

                int8x16_t r2 = vld1q_s8(w + 32);
                int16x8_t r2l = vmovl_s8(vget_low_s8(r2)), r2h = vmovl_s8(vget_high_s8(r2));
                c2 = vfmaq_f32(c2, vcvtq_f32_s32(vmovl_s16(vget_low_s16(r2l))), vx0);
                c2 = vfmaq_f32(c2, vcvtq_f32_s32(vmovl_s16(vget_high_s16(r2l))), vx1);
                c2 = vfmaq_f32(c2, vcvtq_f32_s32(vmovl_s16(vget_low_s16(r2h))), vx2);
                c2 = vfmaq_f32(c2, vcvtq_f32_s32(vmovl_s16(vget_high_s16(r2h))), vx3);

                int8x16_t r3 = vld1q_s8(w + 48);
                int16x8_t r3l = vmovl_s8(vget_low_s8(r3)), r3h = vmovl_s8(vget_high_s8(r3));
                c3 = vfmaq_f32(c3, vcvtq_f32_s32(vmovl_s16(vget_low_s16(r3l))), vx0);
                c3 = vfmaq_f32(c3, vcvtq_f32_s32(vmovl_s16(vget_high_s16(r3l))), vx1);
                c3 = vfmaq_f32(c3, vcvtq_f32_s32(vmovl_s16(vget_low_s16(r3h))), vx2);
                c3 = vfmaq_f32(c3, vcvtq_f32_s32(vmovl_s16(vget_high_s16(r3h))), vx3);

                w += 64;
            }
            float32x4_t o = vfmaq_f32(vb, hsum4_f32(c0, c1, c2, c3), ws);
            float *y0 = Y + m;
            if (accumulate) o = vaddq_f32(o, vld1q_f32(y0));
            vst1q_f32(y0, o);
        }
        return;
    }

    for (int m = 0; m < M; m += 4) {
        dequant_panel_i8_to_f32_4x4(W->i8 + (size_t)m * (size_t)K, W->scale + m, ctx->w_panel_f32, K);
        gemm_fp32_panel(ctx->w_panel_f32, X, ldx, bias ? (bias + m) : NULL, Y, ldy, K, N, accumulate, m);
    }
}

static void gemm_fp32_neon(
    const DtlnMat *W,
    const float *X, int ldx,
    const float *bias,
    float *Y, int ldy,
    int N, int accumulate
) {
    const int M = W->M;
    const int K = W->K;
    for (int m = 0; m < M; m += 4) {
        const float *wp = W->f32 + (size_t)m * (size_t)K;
        gemm_fp32_panel(wp, X, ldx, bias ? (bias + m) : NULL, Y, ldy, K, N, accumulate, m);
    }
}

#else /* Scalar portable fallback */

static void gemm_scalar(
    const DtlnMat *W, int is_int8,
    const float *X, int ldx,
    const float *bias,
    float *Y, int ldy,
    int N, int accumulate
) {
    const int M = W->M, K = W->K;
    for (int m = 0; m < M; m += 4) {
        for (int n = 0; n < N; n++) {
            const float *xn = X + n * ldx;
            float acc[4] = {0, 0, 0, 0};
            if (!is_int8) {
                const float *w = W->f32 + (size_t)m * (size_t)K;
                for (int k = 0; k < K; k += 4) {
                    for (int r = 0; r < 4; r++)
                        for (int j = 0; j < 4; j++)
                            acc[r] += w[r * 4 + j] * xn[k + j];
                    w += 16;
                }
            } else {
                const int8_t *w = W->i8 + (size_t)m * (size_t)K;
                for (int k = 0; k < K; k += 16) {
                    for (int r = 0; r < 4; r++)
                        for (int j = 0; j < 16; j++)
                            acc[r] += (float)w[r * 16 + j] * xn[k + j];
                    w += 64;
                }
                for (int r = 0; r < 4; r++) acc[r] *= W->scale[m + r];
            }
            float *yn = Y + n * ldy + m;
            for (int r = 0; r < 4; r++) {
                float v = acc[r] + (bias ? bias[m + r] : 0.0f);
                yn[r] = accumulate ? (yn[r] + v) : v;
            }
        }
    }
}

#endif

static inline void run_linear(
    DtlnContext *ctx, const DtlnMat *W,
    const float *X, int ldx,
    const float *bias,
    float *Y, int ldy,
    int N, int accumulate, int is_enc_or_dec
) {
#if DTLN_USE_NEON
    if (ctx->dtype == DTLN_DTYPE_FP32) {
        gemm_fp32_neon(W, X, ldx, bias, Y, ldy, N, accumulate);
    } else if (ctx->mode == DTLN_MODE_W8A32 || (ctx->mode == DTLN_MODE_HYBRID && is_enc_or_dec)) {
        gemm_w8a32_neon(ctx, W, X, ldx, bias, Y, ldy, N, accumulate);
    } else {
        gemm_w8a8_neon(ctx, W, X, ldx, bias, Y, ldy, N, accumulate);
    }
#else
    (void)is_enc_or_dec;
    gemm_scalar(W, ctx->dtype == DTLN_DTYPE_INT8, X, ldx, bias, Y, ldy, N, accumulate);
#endif
}

/* ======================== Elementwise Ops ======================== */

static inline float fast_sigmoid(float x) {
    return 1.0f / (1.0f + expf(-x));
}

static void instant_ln(const float *x, const float *gamma, const float *beta, float *out, int n, float eps) {
    float sum = 0.0f;
    for (int i = 0; i < n; i++) sum += x[i];
    float mean = sum / (float)n;
    float var = 0.0f;
    for (int i = 0; i < n; i++) {
        float d = x[i] - mean;
        var += d * d;
    }
    float inv_std = 1.0f / sqrtf(var / (float)n + eps);
    for (int i = 0; i < n; i++) {
        out[i] = (x[i] - mean) * inv_std * gamma[i] + beta[i];
    }
}

static void lstm_step_gates(const float gates[512], float h[128], float c[128]) {
    const float *gi = gates + 0;
    const float *gf = gates + 128;
    const float *gg = gates + 256;
    const float *go = gates + 384;
    for (int j = 0; j < 128; j++) {
        float i_val = fast_sigmoid(gi[j]);
        float f_val = fast_sigmoid(gf[j]);
        float g_val = tanhf(gg[j]);
        float o_val = fast_sigmoid(go[j]);
        float cn = f_val * c[j] + i_val * g_val;
        c[j] = cn;
        h[j] = o_val * tanhf(cn);
    }
}

/* ======================== Core Batched Inference ======================== */

static void dtln_run_batch(DtlnContext *ctx, const float *mic_in, const float *ref_in, float *out, int B) {
    /* 1. Sliding window + rFFT + log-power InstantLayerNorm for B frames */
    for (int b = 0; b < B; b++) {
        memmove(ctx->mic_buf, ctx->mic_buf + DTLN_HOP, (DTLN_BLOCK - DTLN_HOP) * sizeof(float));
        memcpy(ctx->mic_buf + (DTLN_BLOCK - DTLN_HOP), mic_in + b * DTLN_HOP, DTLN_HOP * sizeof(float));

        memmove(ctx->ref_buf, ctx->ref_buf + DTLN_HOP, (DTLN_BLOCK - DTLN_HOP) * sizeof(float));
        memcpy(ctx->ref_buf + (DTLN_BLOCK - DTLN_HOP), ref_in + b * DTLN_HOP, DTLN_HOP * sizeof(float));

        /* Save ref time frame for Model 2 at slot B + b */
        memcpy(ctx->m2_time_pair[B + b], ctx->ref_buf, DTLN_BLOCK * sizeof(float));

        float ref_re[DTLN_BINS], ref_im[DTLN_BINS];
        rfft512(ctx, ctx->mic_buf, ctx->spec_re[b], ctx->spec_im[b]);
        rfft512(ctx, ctx->ref_buf, ref_re, ref_im);

        float mic_lp[DTLN_BINS], ref_lp[DTLN_BINS];
        const float eps1 = ctx->eps1;
        for (int k = 0; k < DTLN_BINS; k++) {
            float mr = ctx->spec_re[b][k], mi = ctx->spec_im[b][k];
            float rr = ref_re[k], ri = ref_im[k];
            mic_lp[k] = logf(mr * mr + mi * mi + eps1);
            ref_lp[k] = logf(rr * rr + ri * ri + eps1);
        }

        instant_ln(mic_lp, ctx->ln4_g, ctx->ln4_b, ctx->m1_in[b], DTLN_BINS, eps1);
        instant_ln(ref_lp, ctx->ln5_g, ctx->ln5_b, ctx->m1_in[b] + DTLN_BINS, DTLN_BINS, eps1);
        /* Zero-pad 514..527 */
        memset(ctx->m1_in[b] + 514, 0, (528 - 514) * sizeof(float));
    }

    /* 2. Model 1 LSTM layer 0: batch W_x across B frames, recurrent W_h per frame */
    run_linear(ctx, &ctx->l4_wx, &ctx->m1_in[0][0], 528, ctx->l4_b, &ctx->m1_gates0[0][0], 512, B, 0, 0);
    for (int b = 0; b < B; b++) {
        run_linear(ctx, &ctx->l4_wh, ctx->m1_h0, 128, NULL, ctx->m1_gates0[b], 512, 1, 1, 0);
        lstm_step_gates(ctx->m1_gates0[b], ctx->m1_h0, ctx->m1_c0);
        memcpy(ctx->m1_h0_seq[b], ctx->m1_h0, 128 * sizeof(float));
    }

    /* 3. Model 1 LSTM layer 1 */
    run_linear(ctx, &ctx->l5_wx, &ctx->m1_h0_seq[0][0], 128, ctx->l5_b, &ctx->m1_gates1[0][0], 512, B, 0, 0);
    for (int b = 0; b < B; b++) {
        run_linear(ctx, &ctx->l5_wh, ctx->m1_h1, 128, NULL, ctx->m1_gates1[b], 512, 1, 1, 0);
        lstm_step_gates(ctx->m1_gates1[b], ctx->m1_h1, ctx->m1_c1);
        memcpy(ctx->m1_h1_seq[b], ctx->m1_h1, 128 * sizeof(float));
    }

    /* 4. Model 1 Dense -> sigmoid mask -> irFFT -> est time frames [0..B-1] */
    run_linear(ctx, &ctx->d1_w, &ctx->m1_h1_seq[0][0], 128, ctx->d1_b, &ctx->m1_mask[0][0], 260, B, 0, 0);
    for (int b = 0; b < B; b++) {
        float mre[DTLN_BINS], mim[DTLN_BINS];
        for (int k = 0; k < DTLN_BINS; k++) {
            float m = fast_sigmoid(ctx->m1_mask[b][k]);
            mre[k] = ctx->spec_re[b][k] * m;
            mim[k] = ctx->spec_im[b][k] * m;
        }
        irfft512(ctx, mre, mim, ctx->m2_time_pair[b]);
    }

    /* 5. Model 2 Encoder: ONE GEMM over 2*B vectors ([est_0..B-1, ref_0..B-1]) */
    run_linear(ctx, &ctx->enc_w, &ctx->m2_time_pair[0][0], 512, NULL, &ctx->m2_enc_pair[0][0], 512, 2 * B, 0, 1);

    for (int b = 0; b < B; b++) {
        instant_ln(ctx->m2_enc_pair[b],     ctx->ln6_g, ctx->ln6_b, ctx->m2_in[b],       512, ctx->eps2);
        instant_ln(ctx->m2_enc_pair[B + b], ctx->ln7_g, ctx->ln7_b, ctx->m2_in[b] + 512, 512, ctx->eps2);
    }

    /* 6. Model 2 LSTM layer 0 */
    run_linear(ctx, &ctx->l6_wx, &ctx->m2_in[0][0], 1024, ctx->l6_b, &ctx->m2_gates0[0][0], 512, B, 0, 0);
    for (int b = 0; b < B; b++) {
        run_linear(ctx, &ctx->l6_wh, ctx->m2_h0, 128, NULL, ctx->m2_gates0[b], 512, 1, 1, 0);
        lstm_step_gates(ctx->m2_gates0[b], ctx->m2_h0, ctx->m2_c0);
        memcpy(ctx->m2_h0_seq[b], ctx->m2_h0, 128 * sizeof(float));
    }

    /* 7. Model 2 LSTM layer 1 */
    run_linear(ctx, &ctx->l7_wx, &ctx->m2_h0_seq[0][0], 128, ctx->l7_b, &ctx->m2_gates1[0][0], 512, B, 0, 0);
    for (int b = 0; b < B; b++) {
        run_linear(ctx, &ctx->l7_wh, ctx->m2_h1, 128, NULL, ctx->m2_gates1[b], 512, 1, 1, 0);
        lstm_step_gates(ctx->m2_gates1[b], ctx->m2_h1, ctx->m2_c1);
        memcpy(ctx->m2_h1_seq[b], ctx->m2_h1, 128 * sizeof(float));
    }

    /* 8. Model 2 Dense -> sigmoid mask * enc_est -> Decoder GEMM -> Overlap-Add */
    run_linear(ctx, &ctx->d2_w, &ctx->m2_h1_seq[0][0], 128, ctx->d2_b, &ctx->m2_mask[0][0], 512, B, 0, 0);
    for (int b = 0; b < B; b++) {
        for (int k = 0; k < 512; k++) {
            ctx->m2_masked_enc[b][k] = ctx->m2_enc_pair[b][k] * fast_sigmoid(ctx->m2_mask[b][k]);
        }
    }

    run_linear(ctx, &ctx->dec_w, &ctx->m2_masked_enc[0][0], 512, NULL, &ctx->m2_out[0][0], 512, B, 0, 1);

    for (int b = 0; b < B; b++) {
        memmove(ctx->ola_buf, ctx->ola_buf + DTLN_HOP, (DTLN_BLOCK - DTLN_HOP) * sizeof(float));
        memset(ctx->ola_buf + (DTLN_BLOCK - DTLN_HOP), 0, DTLN_HOP * sizeof(float));
        for (int k = 0; k < DTLN_BLOCK; k++) {
            ctx->ola_buf[k] += ctx->m2_out[b][k];
        }
        memcpy(out + b * DTLN_HOP, ctx->ola_buf, DTLN_HOP * sizeof(float));
    }
}

/* ======================== Public C API ======================== */

static const float *read_vec(const uint8_t **p, int n) {
    const float *v = (const float *)(*p);
    *p += (size_t)n * sizeof(float);
    return v;
}

static void read_mat(const uint8_t **p, DtlnMat *mat, int M, int K, int dtype) {
    mat->M = M;
    mat->K = K;
    if (dtype == DTLN_DTYPE_FP32) {
        mat->f32 = (const float *)(*p);
        mat->i8 = NULL;
        mat->scale = NULL;
        *p += (size_t)M * (size_t)K * sizeof(float);
    } else {
        mat->f32 = NULL;
        mat->i8 = (const int8_t *)(*p);
        *p += (size_t)M * (size_t)K;
        mat->scale = (const float *)(*p);
        *p += (size_t)M * sizeof(float);
    }
}

void dtln_reset(DtlnContext *ctx) {
    if (!ctx) return;
    memset(ctx->mic_buf, 0, sizeof(ctx->mic_buf));
    memset(ctx->ref_buf, 0, sizeof(ctx->ref_buf));
    memset(ctx->ola_buf, 0, sizeof(ctx->ola_buf));
    memset(ctx->m1_h0, 0, sizeof(ctx->m1_h0));
    memset(ctx->m1_c0, 0, sizeof(ctx->m1_c0));
    memset(ctx->m1_h1, 0, sizeof(ctx->m1_h1));
    memset(ctx->m1_c1, 0, sizeof(ctx->m1_c1));
    memset(ctx->m2_h0, 0, sizeof(ctx->m2_h0));
    memset(ctx->m2_c0, 0, sizeof(ctx->m2_c0));
    memset(ctx->m2_h1, 0, sizeof(ctx->m2_h1));
    memset(ctx->m2_c1, 0, sizeof(ctx->m2_c1));
    ctx->in_rem_len = 0;
    ctx->out_rem_len = 0;
}

DtlnContext *dtln_create(const char *weights_path, int mode) {
    FILE *f = fopen(weights_path, "rb");
    if (!f) return NULL;
    fseek(f, 0, SEEK_END);
    long sz = ftell(f);
    fseek(f, 0, SEEK_SET);
    if (sz < 32) {
        fclose(f);
        return NULL;
    }

    uint8_t *blob = NULL;
    if (posix_memalign((void **)&blob, 64, (size_t)sz) != 0) {
        fclose(f);
        return NULL;
    }
    if (fread(blob, 1, (size_t)sz, f) != (size_t)sz) {
        free(blob);
        fclose(f);
        return NULL;
    }
    fclose(f);

    if (memcmp(blob, "DTLN128\0", 8) != 0) {
        free(blob);
        return NULL;
    }
    uint32_t version = 0, dtype = 0;
    float eps1 = 1e-7f, eps2 = 1e-7f;
    memcpy(&version, blob + 8, 4);
    memcpy(&dtype, blob + 12, 4);
    memcpy(&eps1, blob + 16, 4);
    memcpy(&eps2, blob + 20, 4);
    if (version != 1 || (dtype != DTLN_DTYPE_FP32 && dtype != DTLN_DTYPE_INT8)) {
        free(blob);
        return NULL;
    }

    DtlnContext *ctx = NULL;
    if (posix_memalign((void **)&ctx, 64, sizeof(DtlnContext)) != 0) {
        free(blob);
        return NULL;
    }
    memset(ctx, 0, sizeof(DtlnContext));
    ctx->blob = blob;
    ctx->blob_size = (size_t)sz;
    ctx->dtype = (int)dtype;
    ctx->mode = (dtype == DTLN_DTYPE_FP32) ? DTLN_MODE_FP32 : mode;
    ctx->eps1 = eps1;
    ctx->eps2 = eps2;

    const uint8_t *p = blob + 32;
    ctx->ln4_g = read_vec(&p, 257);
    ctx->ln4_b = read_vec(&p, 257);
    ctx->ln5_g = read_vec(&p, 257);
    ctx->ln5_b = read_vec(&p, 257);
    ctx->l4_b  = read_vec(&p, 512);
    ctx->l5_b  = read_vec(&p, 512);
    ctx->d1_b  = read_vec(&p, 260);
    ctx->ln6_g = read_vec(&p, 512);
    ctx->ln6_b = read_vec(&p, 512);
    ctx->ln7_g = read_vec(&p, 512);
    ctx->ln7_b = read_vec(&p, 512);
    ctx->l6_b  = read_vec(&p, 512);
    ctx->l7_b  = read_vec(&p, 512);
    ctx->d2_b  = read_vec(&p, 512);

    size_t off = (size_t)(p - blob);
    if (off % 16 != 0) p += (16 - (off % 16));

    read_mat(&p, &ctx->l4_wx, 512, 528, ctx->dtype);
    read_mat(&p, &ctx->l4_wh, 512, 128, ctx->dtype);
    read_mat(&p, &ctx->l5_wx, 512, 128, ctx->dtype);
    read_mat(&p, &ctx->l5_wh, 512, 128, ctx->dtype);
    read_mat(&p, &ctx->d1_w,  260, 128, ctx->dtype);
    read_mat(&p, &ctx->enc_w, 512, 512, ctx->dtype);
    read_mat(&p, &ctx->l6_wx, 512, 1024, ctx->dtype);
    read_mat(&p, &ctx->l6_wh, 512, 128, ctx->dtype);
    read_mat(&p, &ctx->l7_wx, 512, 128, ctx->dtype);
    read_mat(&p, &ctx->l7_wh, 512, 128, ctx->dtype);
    read_mat(&p, &ctx->d2_w,  512, 128, ctx->dtype);
    read_mat(&p, &ctx->dec_w, 512, 512, ctx->dtype);

    if ((size_t)(p - blob) != ctx->blob_size) {
        free(ctx->blob);
        free(ctx);
        return NULL;
    }

    fft_init_tables(ctx);
    return ctx;
}

void dtln_destroy(DtlnContext *ctx) {
    if (!ctx) return;
    free(ctx->blob);
    free(ctx);
}

int dtln_has_neon(void) {
    return DTLN_USE_NEON;
}

void dtln_process_frames(
    DtlnContext *ctx,
    const float *mic_frames,
    const float *ref_frames,
    float *out_frames,
    int n_frames,
    int max_batch
) {
    if (max_batch < 1) max_batch = 1;
    if (max_batch > DTLN_MAX_BATCH) max_batch = DTLN_MAX_BATCH;
    int done = 0;
    while (done < n_frames) {
        int b = n_frames - done;
        if (b > max_batch) b = max_batch;
        dtln_run_batch(
            ctx,
            mic_frames + done * DTLN_HOP,
            ref_frames + done * DTLN_HOP,
            out_frames + done * DTLN_HOP,
            b
        );
        done += b;
    }
}

/* Streaming arbitrary-length API (e.g. 960 samples = 60 ms chunks) */
void dtln_process_samples(
    DtlnContext *ctx,
    const float *mic_in,
    const float *ref_in,
    float *out,
    int n_samples
) {
    /*
     * Maintain exact n_samples in -> n_samples out using at most 1 hop (8 ms)
     * staging buffer. On first non-multiple call (e.g. 960 = 7*128 + 64),
     * prepend 64 zeros once so chunk 0 runs 7 frames and chunk 1 runs 8 frames.
     */
    int total_in = ctx->in_rem_len + n_samples;
    int n_frames = total_in / DTLN_HOP;
    int new_in_rem = total_in % DTLN_HOP;

    int produced = n_frames * DTLN_HOP;
    int needed_from_rem = n_samples - produced;
    if (needed_from_rem > ctx->out_rem_len) {
        int pad = needed_from_rem - ctx->out_rem_len;
        memmove(ctx->out_rem + pad, ctx->out_rem, (size_t)ctx->out_rem_len * sizeof(float));
        memset(ctx->out_rem, 0, (size_t)pad * sizeof(float));
        ctx->out_rem_len += pad;
    }

    int out_pos = 0;
    if (ctx->out_rem_len > 0) {
        int take = ctx->out_rem_len < n_samples ? ctx->out_rem_len : n_samples;
        memcpy(out, ctx->out_rem, (size_t)take * sizeof(float));
        ctx->out_rem_len -= take;
        if (ctx->out_rem_len > 0) {
            memmove(ctx->out_rem, ctx->out_rem + take, (size_t)ctx->out_rem_len * sizeof(float));
        }
        out_pos += take;
    }

    /* Assemble contiguous frames into small stack buffer if n_frames <= 16 */
    float tmp_mic[DTLN_MAX_BATCH * DTLN_HOP];
    float tmp_ref[DTLN_MAX_BATCH * DTLN_HOP];
    float tmp_out[DTLN_MAX_BATCH * DTLN_HOP];

    int in_pos = 0;
    int frames_left = n_frames;
    while (frames_left > 0) {
        int b = frames_left > DTLN_MAX_BATCH ? DTLN_MAX_BATCH : frames_left;
        int need_samples = b * DTLN_HOP;
        int filled = 0;
        if (ctx->in_rem_len > 0) {
            int copy_rem = ctx->in_rem_len < need_samples ? ctx->in_rem_len : need_samples;
            memcpy(tmp_mic, ctx->in_mic_rem, (size_t)copy_rem * sizeof(float));
            memcpy(tmp_ref, ctx->in_ref_rem, (size_t)copy_rem * sizeof(float));
            ctx->in_rem_len -= copy_rem;
            if (ctx->in_rem_len > 0) {
                memmove(ctx->in_mic_rem, ctx->in_mic_rem + copy_rem, (size_t)ctx->in_rem_len * sizeof(float));
                memmove(ctx->in_ref_rem, ctx->in_ref_rem + copy_rem, (size_t)ctx->in_rem_len * sizeof(float));
            }
            filled += copy_rem;
        }
        int from_in = need_samples - filled;
        memcpy(tmp_mic + filled, mic_in + in_pos, (size_t)from_in * sizeof(float));
        memcpy(tmp_ref + filled, ref_in + in_pos, (size_t)from_in * sizeof(float));
        in_pos += from_in;

        dtln_run_batch(ctx, tmp_mic, tmp_ref, tmp_out, b);

        int to_out = n_samples - out_pos;
        if (to_out > need_samples) to_out = need_samples;
        if (to_out > 0) {
            memcpy(out + out_pos, tmp_out, (size_t)to_out * sizeof(float));
            out_pos += to_out;
        }
        int leftover_out = need_samples - to_out;
        if (leftover_out > 0) {
            memcpy(ctx->out_rem + ctx->out_rem_len, tmp_out + to_out, (size_t)leftover_out * sizeof(float));
            ctx->out_rem_len += leftover_out;
        }
        frames_left -= b;
    }

    if (new_in_rem > 0) {
        int rem_src = n_samples - in_pos;
        memcpy(ctx->in_mic_rem + ctx->in_rem_len, mic_in + in_pos, (size_t)rem_src * sizeof(float));
        memcpy(ctx->in_ref_rem + ctx->in_rem_len, ref_in + in_pos, (size_t)rem_src * sizeof(float));
        ctx->in_rem_len += rem_src;
    }
}
