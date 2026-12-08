/*
 * Pure-C ARMv8.0 NEON WakeWord Engine (Zero Framework Dependencies)
 *
 * Implements the 3-stage openWakeWord / XGO Duck wakeword pipeline:
 *   1. Incremental 512-pt rFFT Mel spectrogram (197x32, exact ReduceMax-80dB clip)
 *   2. 20-layer Conv2d embedding_model (NHWC, per-tensor dynamic INT8 + 4x4 NEON tile)
 *   3. Conv1d(x3) + 4-head Self-Attention + Linear + Sigmoid classifier (xiaoya / hey_ducky)
 *
 * Zero external runtime dependencies: links only against libc and libm.
 */

#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(__ARM_NEON) || defined(__aarch64__)
#include <arm_neon.h>
#define WAKE_USE_NEON 1
#else
#define WAKE_USE_NEON 0
#endif

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

#define MEL_FFT 512
#define MEL_HOP 160
#define MEL_BINS 257
#define MEL_BANDS 32
#define MEL_FRAMES 197
#define MEL_TAIL 480
#define CLS_T 16
#define CLS_D 128

#define WAKE_MODE_W8A32 1
#define WAKE_MODE_W8A8 2

typedef struct {
    int oc, ic, kh, kw;
    int k_orig, k_pad, oc_pad;
    const float *bias;
    const float *scale;
    const int8_t *w_i8;
} ConvLayer;

typedef struct {
    int M, K, M_pad, K_pad;
    const float *bias;
    const float *scale;
    const int8_t *w_i8;
} MatLayer;

typedef struct {
    uint8_t *fe_blob;
    size_t fe_size;
    int mode;

    const float *stft_win;
    const float *mel_w_t;
    ConvLayer emb_conv[20];

    uint8_t bitrev256[256];
    float tw256_re[256];
    float tw256_im[256];
    float tw512_re[129];
    float tw512_im[129];

    float raw_log_mel[MEL_FRAMES * MEL_BANDS];
    float audio_tail[MEL_TAIL];
    int mel_ready;

    float buf_a[76 * 32 * 24];
    float buf_b[76 * 32 * 24];
    int8_t qmap[76 * 34 * 24];
    float patch_f32[64 * 384];
    int8_t patch_i8[64 * 384];
    float patch_s[64];
    float w_panel[4 * 384];

    uint8_t *cls_blob;
    size_t cls_size;
    MatLayer cls_c0, cls_c1, cls_c2, cls_qkv, cls_out;
    const float *ln0_w, *ln0_b, *ln1_w, *ln1_b, *ln2_w, *ln2_b;
    const float *aln_w, *aln_b, *head_w, *head_b;
} WakeContext;

static uint8_t *read_file_all(const char *path, size_t *out_size) {
    FILE *f = fopen(path, "rb");
    if (!f) return NULL;
    if (fseek(f, 0, SEEK_END) != 0) { fclose(f); return NULL; }
    long sz = ftell(f);
    if (sz <= 16 || fseek(f, 0, SEEK_SET) != 0) { fclose(f); return NULL; }
    uint8_t *buf = (uint8_t *)malloc((size_t)sz);
    if (!buf) { fclose(f); return NULL; }
    if (fread(buf, 1, (size_t)sz, f) != (size_t)sz) {
        free(buf); fclose(f); return NULL;
    }
    fclose(f);
    *out_size = (size_t)sz;
    return buf;
}

static int read_u32_checked(const uint8_t **p, const uint8_t *end, uint32_t *out) {
    if ((size_t)(end - *p) < 4) return -1;
    memcpy(out, *p, 4);
    *p += 4;
    return 0;
}

static const void *consume_checked(const uint8_t **p, const uint8_t *end, size_t bytes) {
    if ((size_t)(end - *p) < bytes) return NULL;
    const void *cur = *p;
    *p += bytes;
    return cur;
}

/* ==================== 512-pt Real FFT ==================== */

static void fft_init(WakeContext *c) {
    for (int i = 0; i < 256; i++) {
        uint8_t r = 0, x = (uint8_t)i;
        for (int b = 0; b < 8; b++) { r = (uint8_t)((r << 1) | (x & 1)); x >>= 1; }
        c->bitrev256[i] = r;
    }
    for (int i = 0; i < 256; i++) {
        double a = -2.0 * M_PI * i / 256.0;
        c->tw256_re[i] = (float)cos(a);
        c->tw256_im[i] = (float)sin(a);
    }
    for (int i = 0; i <= 128; i++) {
        double a = -2.0 * M_PI * i / 512.0;
        c->tw512_re[i] = (float)cos(a);
        c->tw512_im[i] = (float)sin(a);
    }
}

static void rfft512_power(const WakeContext *c, const float *x, float *power_out) {
    float re[256], im[256];
    for (int i = 0; i < 256; i++) {
        int r = c->bitrev256[i];
        re[r] = x[2 * i] * c->stft_win[2 * i];
        im[r] = x[2 * i + 1] * c->stft_win[2 * i + 1];
    }
    for (int len = 2; len <= 256; len <<= 1) {
        int half = len >> 1;
        int step = 256 / len;
        for (int i = 0; i < 256; i += len) {
            for (int j = 0; j < half; j++) {
                float wr = c->tw256_re[j * step], wi = c->tw256_im[j * step];
                int u = i + j, v = u + half;
                float tr = wr * re[v] - wi * im[v];
                float ti = wr * im[v] + wi * re[v];
                re[v] = re[u] - tr;
                im[v] = im[u] - ti;
                re[u] += tr;
                im[u] += ti;
            }
        }
    }
    float dc = re[0] + im[0], nyq = re[0] - im[0];
    power_out[0] = dc * dc;
    power_out[256] = nyq * nyq;
    for (int k = 1; k < 128; k++) {
        int mk = 256 - k;
        float xr = 0.5f * (re[k] + re[mk]);
        float xi = 0.5f * (im[k] - im[mk]);
        float yr = 0.5f * (im[k] + im[mk]);
        float yi = -0.5f * (re[k] - re[mk]);
        float wr = c->tw512_re[k], wi = c->tw512_im[k];
        float tr = wr * yr - wi * yi;
        float ti = wr * yi + wi * yr;
        float rk = xr + tr, ik = xi + ti;
        float rmk = xr - tr, imk = -xi + ti;
        power_out[k] = rk * rk + ik * ik;
        power_out[256 - k] = rmk * rmk + imk * imk;
    }
    power_out[128] = re[128] * re[128] + im[128] * im[128];
}

static void compute_mel_frame(const WakeContext *c, const float *frame512, float *out32) {
    float pwr[MEL_BINS];
    rfft512_power(c, frame512, pwr);
    const float inv_ln10_10 = 10.0f / 2.3025851249694824f;
    for (int m = 0; m < MEL_BANDS; m++) {
        const float *mw = c->mel_w_t + m * MEL_BINS;
        float sum = 0.0f;
#if WAKE_USE_NEON
        float32x4_t acc0 = vdupq_n_f32(0.0f), acc1 = vdupq_n_f32(0.0f);
        int k = 0;
        for (; k <= MEL_BINS - 8; k += 8) {
            acc0 = vmlaq_f32(acc0, vld1q_f32(pwr + k), vld1q_f32(mw + k));
            acc1 = vmlaq_f32(acc1, vld1q_f32(pwr + k + 4), vld1q_f32(mw + k + 4));
        }
        sum = vaddvq_f32(vaddq_f32(acc0, acc1));
        for (; k < MEL_BINS; k++) sum += pwr[k] * mw[k];
#else
        for (int k = 0; k < MEL_BINS; k++) sum += pwr[k] * mw[k];
#endif
        if (sum < 1e-10f) sum = 1e-10f;
        out32[m] = logf(sum) * inv_ln10_10;
    }
}

static void finalize_mel_clip(const float *raw, float *out, int n_frames) {
    int total = n_frames * MEL_BANDS;
    float mx = raw[0];
    for (int i = 1; i < total; i++) {
        if (raw[i] > mx) mx = raw[i];
    }
    float floor_v = mx - 80.0f;
    for (int i = 0; i < total; i++) {
        float v = raw[i] < floor_v ? floor_v : raw[i];
        out[i] = v * 0.1f + 2.0f;
    }
}

void wake_reset_mel(WakeContext *c) {
    if (!c) return;
    memset(c->raw_log_mel, 0, sizeof(c->raw_log_mel));
    memset(c->audio_tail, 0, sizeof(c->audio_tail));
    c->mel_ready = 0;
}

void wake_mel_full(WakeContext *c, const float *audio32000, float *out_mel) {
    if (!c || !audio32000 || !out_mel) return;
    for (int t = 0; t < MEL_FRAMES; t++) {
        compute_mel_frame(c, audio32000 + t * MEL_HOP, c->raw_log_mel + t * MEL_BANDS);
    }
    memcpy(c->audio_tail, audio32000 + 32000 - MEL_TAIL, MEL_TAIL * sizeof(float));
    c->mel_ready = 1;
    finalize_mel_clip(c->raw_log_mel, out_mel, MEL_FRAMES);
}

int wake_mel_step80(WakeContext *c, const float *audio1280, float *out_mel) {
    if (!c || !audio1280 || !out_mel || !c->mel_ready) return -1;
    memmove(c->raw_log_mel, c->raw_log_mel + 8 * MEL_BANDS, (MEL_FRAMES - 8) * MEL_BANDS * sizeof(float));
    float tmp[MEL_TAIL + 1280];
    memcpy(tmp, c->audio_tail, MEL_TAIL * sizeof(float));
    memcpy(tmp + MEL_TAIL, audio1280, 1280 * sizeof(float));
    for (int i = 0; i < 8; i++) {
        compute_mel_frame(c, tmp + i * MEL_HOP, c->raw_log_mel + (MEL_FRAMES - 8 + i) * MEL_BANDS);
    }
    memcpy(c->audio_tail, tmp + (MEL_TAIL + 1280) - MEL_TAIL, MEL_TAIL * sizeof(float));
    finalize_mel_clip(c->raw_log_mel, out_mel, MEL_FRAMES);
    return 0;
}

/* ==================== Quantization & GEMM Kernels ==================== */

static inline float apply_act(float v, int act_type) {
    if (act_type == 1 && v < 0.0f) {
        v *= 0.20000000298023224f;
        if (v < -0.4000000059604645f) v = -0.4000000059604645f;
    }
    return v;
}

static float quantize_tensor_i8(const float *x, int H, int W, int C, int pad_w, int8_t *qmap) {
    int total = H * W * C;
    float mx = 0.0f;
#if WAKE_USE_NEON
    float32x4_t vmax = vdupq_n_f32(0.0f);
    int i = 0;
    for (; i <= total - 4; i += 4) vmax = vmaxq_f32(vmax, vabsq_f32(vld1q_f32(x + i)));
    mx = vmaxvq_f32(vmax);
    for (; i < total; i++) { float a = fabsf(x[i]); if (a > mx) mx = a; }
#else
    for (int i = 0; i < total; i++) { float a = fabsf(x[i]); if (a > mx) mx = a; }
#endif
    float sc = mx > 1e-12f ? (mx / 127.0f) : 1.0f;
    float inv = mx > 1e-12f ? (127.0f / mx) : 0.0f;
    int row_stride = (W + 2 * pad_w) * C;
#if WAKE_USE_NEON
    float32x4_t vinv = vdupq_n_f32(inv);
#endif
    for (int y = 0; y < H; y++) {
        int8_t *dst_row = qmap + y * row_stride;
        if (pad_w) memset(dst_row, 0, (size_t)C);
        int8_t *dst = dst_row + pad_w * C;
        const float *src = x + y * W * C;
        int n = W * C;
        int k = 0;
#if WAKE_USE_NEON
        for (; k <= n - 16; k += 16) {
            int32x4_t i0 = vcvtnq_s32_f32(vmulq_f32(vld1q_f32(src + k), vinv));
            int32x4_t i1 = vcvtnq_s32_f32(vmulq_f32(vld1q_f32(src + k + 4), vinv));
            int32x4_t i2 = vcvtnq_s32_f32(vmulq_f32(vld1q_f32(src + k + 8), vinv));
            int32x4_t i3 = vcvtnq_s32_f32(vmulq_f32(vld1q_f32(src + k + 12), vinv));
            int16x8_t s01 = vcombine_s16(vqmovn_s32(i0), vqmovn_s32(i1));
            int16x8_t s23 = vcombine_s16(vqmovn_s32(i2), vqmovn_s32(i3));
            vst1q_s8(dst + k, vcombine_s8(vqmovn_s16(s01), vqmovn_s16(s23)));
        }
#endif
        for (; k < n; k++) {
            int v = (int)lrintf(src[k] * inv);
            if (v > 127) v = 127; else if (v < -127) v = -127;
            dst[k] = (int8_t)v;
        }
        if (pad_w) memset(dst + n, 0, (size_t)C);
    }
    return sc;
}

static void quantize_rows_i8(const float *x, int rows, int K, int K_pad, int8_t *q_out, float *s_out) {
    for (int r = 0; r < rows; r++) {
        const float *xr = x + r * K;
        int8_t *qr = q_out + r * K_pad;
        float mx = 0.0f;
        for (int k = 0; k < K; k++) { float a = fabsf(xr[k]); if (a > mx) mx = a; }
        float sc = mx > 1e-12f ? (mx / 127.0f) : 1.0f;
        float inv = mx > 1e-12f ? (127.0f / mx) : 0.0f;
        s_out[r] = sc;
        for (int k = 0; k < K; k++) {
            int v = (int)lrintf(xr[k] * inv);
            if (v > 127) v = 127; else if (v < -127) v = -127;
            qr[k] = (int8_t)v;
        }
        for (int k = K; k < K_pad; k++) qr[k] = 0;
    }
}

static void gemm_w8a32(const float *X, int B, int K, int K_pad,
                       const int8_t *W_i8, const float *scale, const float *bias,
                       int M, float *w_panel, float *Y, int act_type) {
    int kb = K_pad / 16;
    for (int m0 = 0; m0 < M; m0 += 4) {
        const int8_t *wp = W_i8 + (m0 / 4) * kb * 64;
        for (int r = 0; r < 4; r++) {
            float sc = scale[m0 + r];
            float *dst = w_panel + r * K_pad;
            for (int k = 0; k < kb; k++) {
                const int8_t *src = wp + k * 64 + r * 16;
                for (int j = 0; j < 16; j++) dst[k * 16 + j] = (float)src[j] * sc;
            }
        }
        int rows = (m0 + 4 <= M) ? 4 : (M - m0);
        for (int b = 0; b < B; b++) {
            const float *xb = X + b * K;
            float *yb = Y + b * M + m0;
            for (int r = 0; r < rows; r++) {
                const float *wr = w_panel + r * K_pad;
                float sum = bias ? bias[m0 + r] : 0.0f;
#if WAKE_USE_NEON
                float32x4_t a0 = vdupq_n_f32(0.0f), a1 = vdupq_n_f32(0.0f);
                int k = 0;
                for (; k <= K - 8; k += 8) {
                    a0 = vmlaq_f32(a0, vld1q_f32(xb + k), vld1q_f32(wr + k));
                    a1 = vmlaq_f32(a1, vld1q_f32(xb + k + 4), vld1q_f32(wr + k + 4));
                }
                sum += vaddvq_f32(vaddq_f32(a0, a1));
                for (; k < K; k++) sum += xb[k] * wr[k];
#else
                for (int k = 0; k < K; k++) sum += xb[k] * wr[k];
#endif
                yb[r] = apply_act(sum, act_type);
            }
        }
    }
}

static void gemm_w8a8_4x4(const int8_t *Xq, int x_stride, const float *Xs, int per_row_scale,
                          int B, int K_pad, const int8_t *W_i8, const float *scale,
                          const float *bias, int M, float *Y, int act_type) {
    int kb = K_pad / 16;
    const float s_const = per_row_scale ? 0.0f : Xs[0];
    for (int m0 = 0; m0 < M; m0 += 4) {
        const int8_t *wp0 = W_i8 + (m0 / 4) * kb * 64;
        float sc0 = scale[m0], sc1 = scale[m0 + 1], sc2 = scale[m0 + 2], sc3 = scale[m0 + 3];
        float b0 = bias ? bias[m0] : 0.0f, b1 = bias ? bias[m0 + 1] : 0.0f;
        float b2 = bias ? bias[m0 + 2] : 0.0f, b3 = bias ? bias[m0 + 3] : 0.0f;
#if WAKE_USE_NEON
        float32x4_t vsc = {sc0, sc1, sc2, sc3};
        float32x4_t vb = {b0, b1, b2, b3};
        float32x4_t valpha = vdupq_n_f32(0.20000000298023224f);
        float32x4_t vfloor = vdupq_n_f32(-0.4000000059604645f);
        int b = 0;
        for (; b <= B - 4; b += 4) {
            const int8_t *x0 = Xq + b * x_stride;
            const int8_t *x1 = Xq + (b + 1) * x_stride;
            const int8_t *x2 = Xq + (b + 2) * x_stride;
            const int8_t *x3 = Xq + (b + 3) * x_stride;
            int32x4_t a00 = vdupq_n_s32(0), a01 = vdupq_n_s32(0), a02 = vdupq_n_s32(0), a03 = vdupq_n_s32(0);
            int32x4_t a10 = vdupq_n_s32(0), a11 = vdupq_n_s32(0), a12 = vdupq_n_s32(0), a13 = vdupq_n_s32(0);
            int32x4_t a20 = vdupq_n_s32(0), a21 = vdupq_n_s32(0), a22 = vdupq_n_s32(0), a23 = vdupq_n_s32(0);
            int32x4_t a30 = vdupq_n_s32(0), a31 = vdupq_n_s32(0), a32 = vdupq_n_s32(0), a33 = vdupq_n_s32(0);
            const int8_t *wp = wp0;
            for (int k = 0; k < kb; k++, wp += 64, x0 += 16, x1 += 16, x2 += 16, x3 += 16) {
                int8x16_t w0 = vld1q_s8(wp);
                int8x16_t w1 = vld1q_s8(wp + 16);
                int8x16_t w2 = vld1q_s8(wp + 32);
                int8x16_t w3 = vld1q_s8(wp + 48);
                int8x8_t w0l = vget_low_s8(w0), w0h = vget_high_s8(w0);
                int8x8_t w1l = vget_low_s8(w1), w1h = vget_high_s8(w1);
                int8x8_t w2l = vget_low_s8(w2), w2h = vget_high_s8(w2);
                int8x8_t w3l = vget_low_s8(w3), w3h = vget_high_s8(w3);

                int8x16_t vx; int8x8_t xl, xh; int16x8_t p;
                vx = vld1q_s8(x0); xl = vget_low_s8(vx); xh = vget_high_s8(vx);
                p = vmull_s8(xl, w0l); p = vmlal_s8(p, xh, w0h); a00 = vpadalq_s16(a00, p);
                p = vmull_s8(xl, w1l); p = vmlal_s8(p, xh, w1h); a01 = vpadalq_s16(a01, p);
                p = vmull_s8(xl, w2l); p = vmlal_s8(p, xh, w2h); a02 = vpadalq_s16(a02, p);
                p = vmull_s8(xl, w3l); p = vmlal_s8(p, xh, w3h); a03 = vpadalq_s16(a03, p);

                vx = vld1q_s8(x1); xl = vget_low_s8(vx); xh = vget_high_s8(vx);
                p = vmull_s8(xl, w0l); p = vmlal_s8(p, xh, w0h); a10 = vpadalq_s16(a10, p);
                p = vmull_s8(xl, w1l); p = vmlal_s8(p, xh, w1h); a11 = vpadalq_s16(a11, p);
                p = vmull_s8(xl, w2l); p = vmlal_s8(p, xh, w2h); a12 = vpadalq_s16(a12, p);
                p = vmull_s8(xl, w3l); p = vmlal_s8(p, xh, w3h); a13 = vpadalq_s16(a13, p);

                vx = vld1q_s8(x2); xl = vget_low_s8(vx); xh = vget_high_s8(vx);
                p = vmull_s8(xl, w0l); p = vmlal_s8(p, xh, w0h); a20 = vpadalq_s16(a20, p);
                p = vmull_s8(xl, w1l); p = vmlal_s8(p, xh, w1h); a21 = vpadalq_s16(a21, p);
                p = vmull_s8(xl, w2l); p = vmlal_s8(p, xh, w2h); a22 = vpadalq_s16(a22, p);
                p = vmull_s8(xl, w3l); p = vmlal_s8(p, xh, w3h); a23 = vpadalq_s16(a23, p);

                vx = vld1q_s8(x3); xl = vget_low_s8(vx); xh = vget_high_s8(vx);
                p = vmull_s8(xl, w0l); p = vmlal_s8(p, xh, w0h); a30 = vpadalq_s16(a30, p);
                p = vmull_s8(xl, w1l); p = vmlal_s8(p, xh, w1h); a31 = vpadalq_s16(a31, p);
                p = vmull_s8(xl, w2l); p = vmlal_s8(p, xh, w2h); a32 = vpadalq_s16(a32, p);
                p = vmull_s8(xl, w3l); p = vmlal_s8(p, xh, w3h); a33 = vpadalq_s16(a33, p);
            }
            int32x4_t r0 = vpaddq_s32(vpaddq_s32(a00, a01), vpaddq_s32(a02, a03));
            int32x4_t r1 = vpaddq_s32(vpaddq_s32(a10, a11), vpaddq_s32(a12, a13));
            int32x4_t r2 = vpaddq_s32(vpaddq_s32(a20, a21), vpaddq_s32(a22, a23));
            int32x4_t r3 = vpaddq_s32(vpaddq_s32(a30, a31), vpaddq_s32(a32, a33));

            float32x4_t f0 = vmlaq_f32(vb, vcvtq_f32_s32(r0), vmulq_n_f32(vsc, per_row_scale ? Xs[b] : s_const));
            float32x4_t f1 = vmlaq_f32(vb, vcvtq_f32_s32(r1), vmulq_n_f32(vsc, per_row_scale ? Xs[b + 1] : s_const));
            float32x4_t f2 = vmlaq_f32(vb, vcvtq_f32_s32(r2), vmulq_n_f32(vsc, per_row_scale ? Xs[b + 2] : s_const));
            float32x4_t f3 = vmlaq_f32(vb, vcvtq_f32_s32(r3), vmulq_n_f32(vsc, per_row_scale ? Xs[b + 3] : s_const));
            if (act_type == 1) {
                f0 = vmaxq_f32(vmaxq_f32(f0, vmulq_f32(f0, valpha)), vfloor);
                f1 = vmaxq_f32(vmaxq_f32(f1, vmulq_f32(f1, valpha)), vfloor);
                f2 = vmaxq_f32(vmaxq_f32(f2, vmulq_f32(f2, valpha)), vfloor);
                f3 = vmaxq_f32(vmaxq_f32(f3, vmulq_f32(f3, valpha)), vfloor);
            }
            vst1q_f32(Y + b * M + m0, f0);
            vst1q_f32(Y + (b + 1) * M + m0, f1);
            vst1q_f32(Y + (b + 2) * M + m0, f2);
            vst1q_f32(Y + (b + 3) * M + m0, f3);
        }
        for (; b < B; b++) {
            const int8_t *x0 = Xq + b * x_stride;
            int32x4_t a00 = vdupq_n_s32(0), a01 = vdupq_n_s32(0), a02 = vdupq_n_s32(0), a03 = vdupq_n_s32(0);
            const int8_t *wp = wp0;
            for (int k = 0; k < kb; k++, wp += 64, x0 += 16) {
                int8x16_t vx = vld1q_s8(x0);
                int8x8_t xl = vget_low_s8(vx), xh = vget_high_s8(vx);
                int8x16_t w0 = vld1q_s8(wp), w1 = vld1q_s8(wp + 16), w2 = vld1q_s8(wp + 32), w3 = vld1q_s8(wp + 48);
                int16x8_t p;
                p = vmull_s8(xl, vget_low_s8(w0)); p = vmlal_s8(p, xh, vget_high_s8(w0)); a00 = vpadalq_s16(a00, p);
                p = vmull_s8(xl, vget_low_s8(w1)); p = vmlal_s8(p, xh, vget_high_s8(w1)); a01 = vpadalq_s16(a01, p);
                p = vmull_s8(xl, vget_low_s8(w2)); p = vmlal_s8(p, xh, vget_high_s8(w2)); a02 = vpadalq_s16(a02, p);
                p = vmull_s8(xl, vget_low_s8(w3)); p = vmlal_s8(p, xh, vget_high_s8(w3)); a03 = vpadalq_s16(a03, p);
            }
            int32x4_t r0 = vpaddq_s32(vpaddq_s32(a00, a01), vpaddq_s32(a02, a03));
            float32x4_t f0 = vmlaq_f32(vb, vcvtq_f32_s32(r0), vmulq_n_f32(vsc, per_row_scale ? Xs[b] : s_const));
            if (act_type == 1) f0 = vmaxq_f32(vmaxq_f32(f0, vmulq_f32(f0, valpha)), vfloor);
            vst1q_f32(Y + b * M + m0, f0);
        }
#else
        int rows = (m0 + 4 <= M) ? 4 : (M - m0);
        for (int b = 0; b < B; b++) {
            const int8_t *xb = Xq + b * x_stride;
            float s0 = per_row_scale ? Xs[b] : s_const;
            float *yb = Y + b * M + m0;
            for (int r = 0; r < rows; r++) {
                int32_t acc = 0;
                for (int k = 0; k < kb; k++) {
                    const int8_t *w = wp0 + k * 64 + r * 16;
                    for (int j = 0; j < 16; j++) acc += (int32_t)xb[k * 16 + j] * (int32_t)w[j];
                }
                float val = (float)acc * (s0 * scale[m0 + r]) + (bias ? bias[m0 + r] : 0.0f);
                yb[r] = apply_act(val, act_type);
            }
        }
#endif
    }
}

/* ==================== Embedding Model (20 Conv2d + 5 MaxPool) ==================== */

static void run_conv2d(WakeContext *c, const ConvLayer *L,
                       const float *in, int H, int W,
                       float *out, int *outH, int *outW,
                       int pad_w, int act_type, int force_w8a32) {
    int ic = L->ic, oc = L->oc, kh = L->kh, kw = L->kw;
    int oh = H - kh + 1, ow = W + 2 * pad_w - kw + 1;
    *outH = oh; *outW = ow;
    int K = kh * kw * ic;

    if (force_w8a32 || c->mode == WAKE_MODE_W8A32 || ic == 1) {
        int total = oh * ow;
        for (int idx0 = 0; idx0 < total; idx0 += 64) {
            int B = (idx0 + 64 <= total) ? 64 : (total - idx0);
            for (int b = 0; b < B; b++) {
                int idx = idx0 + b, y = idx / ow, x = idx % ow, p = 0;
                float *dst = c->patch_f32 + b * K;
                for (int ky = 0; ky < kh; ky++) {
                    for (int kx = 0; kx < kw; kx++) {
                        int ix = x + kx - pad_w;
                        if (ix >= 0 && ix < W) memcpy(dst + p, in + ((y + ky) * W + ix) * ic, (size_t)ic * 4);
                        else memset(dst + p, 0, (size_t)ic * 4);
                        p += ic;
                    }
                }
            }
            gemm_w8a32(c->patch_f32, B, K, L->k_pad, L->w_i8, L->scale, L->bias, oc, c->w_panel, out + idx0 * oc, act_type);
        }
        return;
    }

    float sc = quantize_tensor_i8(in, H, W, ic, pad_w, c->qmap);
    int row_stride = (W + 2 * pad_w) * ic;

    if (kh == 1 && kw == 3 && pad_w == 1 && K == L->k_pad) {
        for (int y = 0; y < oh; y++) {
            const int8_t *qrow = c->qmap + y * row_stride;
            gemm_w8a8_4x4(qrow, ic, &sc, 0, ow, L->k_pad, L->w_i8, L->scale, L->bias, oc, out + y * ow * oc, act_type);
        }
    } else if (kh == 1 && kw == 3 && pad_w == 1) {
        for (int y = 0; y < oh; y++) {
            const int8_t *qrow = c->qmap + y * row_stride;
            for (int x = 0; x < ow; x++) {
                int8_t *dst = c->patch_i8 + x * L->k_pad;
                memcpy(dst, qrow + x * ic, (size_t)K);
                memset(dst + K, 0, (size_t)(L->k_pad - K));
            }
            gemm_w8a8_4x4(c->patch_i8, L->k_pad, &sc, 0, ow, L->k_pad, L->w_i8, L->scale, L->bias, oc, out + y * ow * oc, act_type);
        }
    } else {
        int total = oh * ow;
        for (int idx0 = 0; idx0 < total; idx0 += 64) {
            int B = (idx0 + 64 <= total) ? 64 : (total - idx0);
            for (int b = 0; b < B; b++) {
                int idx = idx0 + b, y = idx / ow, x = idx % ow;
                int8_t *dst = c->patch_i8 + b * L->k_pad;
                memcpy(dst, c->qmap + y * row_stride + x * ic, (size_t)ic);
                memcpy(dst + ic, c->qmap + (y + 1) * row_stride + x * ic, (size_t)ic);
                memcpy(dst + 2 * ic, c->qmap + (y + 2) * row_stride + x * ic, (size_t)ic);
                if (L->k_pad > K) memset(dst + K, 0, (size_t)(L->k_pad - K));
            }
            gemm_w8a8_4x4(c->patch_i8, L->k_pad, &sc, 0, B, L->k_pad, L->w_i8, L->scale, L->bias, oc, out + idx0 * oc, act_type);
        }
    }
}

static void run_maxpool(const float *in, int H, int W, int C, int kh, int kw, float *out, int *outH, int *outW) {
    int oh = H / kh, ow = W / kw;
    *outH = oh; *outW = ow;
    for (int y = 0; y < oh; y++) {
        for (int x = 0; x < ow; x++) {
            float *dst = out + (y * ow + x) * C;
            memcpy(dst, in + ((y * kh) * W + (x * kw)) * C, (size_t)C * 4);
            for (int dy = 0; dy < kh; dy++) {
                for (int dx = 0; dx < kw; dx++) {
                    if (dy == 0 && dx == 0) continue;
                    const float *p = in + ((y * kh + dy) * W + (x * kw + dx)) * C;
                    for (int ch = 0; ch < C; ch++) {
                        if (p[ch] > dst[ch]) dst[ch] = p[ch];
                    }
                }
            }
        }
    }
}

void wake_embed_window(WakeContext *c, const float *win_76x32, float *out96) {
    if (!c || !win_76x32 || !out96) return;
    int H = 76, W = 32, nH, nW;
    float *cur = c->buf_a, *nxt = c->buf_b, *tmp;
    memcpy(cur, win_76x32, 76 * 32 * sizeof(float));
    static const int pad_w_tbl[20] = {1, 1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 0};
    static const int pool_kh[20]   = {0, 0, 2, 0, 0, 0, 1, 0, 0, 0, 2, 0, 0, 0, 1, 0, 0, 0, 2, 0};
    static const int pool_kw[20]   = {0, 0, 2, 0, 0, 0, 2, 0, 0, 0, 2, 0, 0, 0, 2, 0, 0, 0, 2, 0};
    for (int i = 0; i < 20; i++) {
        int act = (i < 19) ? 1 : 0;
        run_conv2d(c, &c->emb_conv[i], cur, H, W, nxt, &nH, &nW, pad_w_tbl[i], act, i == 0 || i == 19);
        H = nH; W = nW; tmp = cur; cur = nxt; nxt = tmp;
        if (pool_kh[i] > 0) {
            run_maxpool(cur, H, W, c->emb_conv[i].oc, pool_kh[i], pool_kw[i], nxt, &nH, &nW);
            H = nH; W = nW; tmp = cur; cur = nxt; nxt = tmp;
        }
    }
    memcpy(out96, cur, 96 * sizeof(float));
}

/* ==================== Classifier (xiaoya / hey_ducky) ==================== */

static void run_mat(WakeContext *c, const MatLayer *L, const float *X, int B, float *Y) {
    if (c->mode == WAKE_MODE_W8A32) {
        gemm_w8a32(X, B, L->K, L->K_pad, L->w_i8, L->scale, L->bias, L->M, c->w_panel, Y, 0);
    } else {
        quantize_rows_i8(X, B, L->K, L->K_pad, c->patch_i8, c->patch_s);
        gemm_w8a8_4x4(c->patch_i8, L->K_pad, c->patch_s, 1, B, L->K_pad, L->w_i8, L->scale, L->bias, L->M, Y, 0);
    }
}

static void ln_ct_relu(float *x_nlc, const float *w_ncl, const float *b_ncl) {
    const int N = CLS_T * CLS_D;
    double sum = 0.0, sq = 0.0;
    for (int i = 0; i < N; i++) { sum += x_nlc[i]; sq += (double)x_nlc[i] * x_nlc[i]; }
    float mean = (float)(sum / N);
    float inv_std = 1.0f / sqrtf((float)(sq / N - (double)mean * mean) + 1e-5f);
    for (int t = 0; t < CLS_T; t++) {
        for (int ch = 0; ch < CLS_D; ch++) {
            float v = (x_nlc[t * CLS_D + ch] - mean) * inv_std * w_ncl[ch * CLS_T + t] + b_ncl[ch * CLS_T + t];
            x_nlc[t * CLS_D + ch] = v > 0.0f ? v : 0.0f;
        }
    }
}

static void conv1d_pad1(WakeContext *c, const MatLayer *L, const float *in_nlc, int ic, float *out_nlc) {
    float patches[CLS_T * 3 * CLS_D];
    int K = 3 * ic;
    for (int t = 0; t < CLS_T; t++) {
        float *dst = patches + t * K;
        if (t > 0) memcpy(dst, in_nlc + (t - 1) * ic, (size_t)ic * 4); else memset(dst, 0, (size_t)ic * 4);
        memcpy(dst + ic, in_nlc + t * ic, (size_t)ic * 4);
        if (t + 1 < CLS_T) memcpy(dst + 2 * ic, in_nlc + (t + 1) * ic, (size_t)ic * 4); else memset(dst + 2 * ic, 0, (size_t)ic * 4);
    }
    run_mat(c, L, patches, CLS_T, out_nlc);
}

float wake_classify(WakeContext *c, const float *emb_16x96) {
    if (!c || !emb_16x96) return 0.0f;
    float h0[CLS_T * CLS_D], h1[CLS_T * CLS_D];
    conv1d_pad1(c, &c->cls_c0, emb_16x96, 96, h0); ln_ct_relu(h0, c->ln0_w, c->ln0_b);
    conv1d_pad1(c, &c->cls_c1, h0, 128, h1);       ln_ct_relu(h1, c->ln1_w, c->ln1_b);
    conv1d_pad1(c, &c->cls_c2, h1, 128, h0);       ln_ct_relu(h0, c->ln2_w, c->ln2_b);

    float qkv[CLS_T * 3 * CLS_D];
    run_mat(c, &c->cls_qkv, h0, CLS_T, qkv);
    float attn_cat[CLS_T * CLS_D];
    const float inv_sqrt_d = 1.0f / sqrtf(32.0f);
    for (int hd = 0; hd < 4; hd++) {
        int off = hd * 32;
        for (int i = 0; i < CLS_T; i++) {
            const float *qi = qkv + i * 384 + off;
            float scores[CLS_T], mx = -1e30f;
            for (int j = 0; j < CLS_T; j++) {
                const float *kj = qkv + j * 384 + 128 + off;
                float s = 0.0f;
                for (int d = 0; d < 32; d++) s += qi[d] * kj[d];
                s *= inv_sqrt_d; scores[j] = s; if (s > mx) mx = s;
            }
            float denom = 0.0f;
            for (int j = 0; j < CLS_T; j++) { scores[j] = expf(scores[j] - mx); denom += scores[j]; }
            float inv_den = 1.0f / denom, *out_i = attn_cat + i * CLS_D + off;
            memset(out_i, 0, 32 * 4);
            for (int j = 0; j < CLS_T; j++) {
                float w = scores[j] * inv_den;
                const float *vj = qkv + j * 384 + 256 + off;
                for (int d = 0; d < 32; d++) out_i[d] += w * vj[d];
            }
        }
    }
    run_mat(c, &c->cls_out, attn_cat, CLS_T, h1);
    float mean_vec[CLS_D];
    memset(mean_vec, 0, sizeof(mean_vec));
    for (int t = 0; t < CLS_T; t++) {
        float *r0 = h0 + t * CLS_D, *r1 = h1 + t * CLS_D, sum = 0.0f, sq = 0.0f;
        for (int d = 0; d < CLS_D; d++) { float v = r0[d] + r1[d]; r1[d] = v; sum += v; sq += v * v; }
        float m = sum / CLS_D, inv_s = 1.0f / sqrtf(sq / CLS_D - m * m + 1e-5f);
        for (int d = 0; d < CLS_D; d++) mean_vec[d] += ((r1[d] - m) * inv_s * c->aln_w[d] + c->aln_b[d]);
    }
    float logit = c->head_b[0];
    for (int d = 0; d < CLS_D; d++) logit += (mean_vec[d] / (float)CLS_T) * c->head_w[d];
    return 1.0f / (1.0f + expf(-logit));
}

/* ==================== Lifecycle ==================== */

static int parse_mat(const uint8_t **p, const uint8_t *end, MatLayer *L) {
    uint32_t M = 0, K = 0;
    if (read_u32_checked(p, end, &M) || read_u32_checked(p, end, &K)) return -1;
    if (M == 0 || M > 512 || K == 0 || K > 384) return -1;
    L->M = (int)M; L->K = (int)K;
    L->M_pad = (L->M + 3) & ~3; L->K_pad = (L->K + 15) & ~15;
    L->bias = (const float *)consume_checked(p, end, (size_t)L->M * 4);
    L->scale = (const float *)consume_checked(p, end, (size_t)L->M_pad * 4);
    L->w_i8 = (const int8_t *)consume_checked(p, end, (size_t)L->M_pad * L->K_pad);
    return (L->bias && L->scale && L->w_i8) ? 0 : -1;
}

WakeContext *wake_create(const char *fe_path, const char *cls_path, int mode) {
    if (!fe_path || !cls_path) return NULL;
    WakeContext *c = (WakeContext *)calloc(1, sizeof(WakeContext));
    if (!c) return NULL;
    c->mode = (mode == WAKE_MODE_W8A32) ? WAKE_MODE_W8A32 : WAKE_MODE_W8A8;
    fft_init(c);

    c->fe_blob = read_file_all(fe_path, &c->fe_size);
    c->cls_blob = read_file_all(cls_path, &c->cls_size);
    if (!c->fe_blob || !c->cls_blob) goto fail;

    const uint8_t *p = c->fe_blob, *end = c->fe_blob + c->fe_size;
    if (memcmp(p, "WKFE", 4) != 0) goto fail;
    p += 4;
    uint32_t ver = 0, dtype = 0, n_convs = 0;
    if (read_u32_checked(&p, end, &ver) || read_u32_checked(&p, end, &dtype) || read_u32_checked(&p, end, &n_convs)) goto fail;
    if (ver != 1 || dtype != 1 || n_convs != 20) goto fail;
    c->stft_win = (const float *)consume_checked(&p, end, 512 * 4);
    c->mel_w_t = (const float *)consume_checked(&p, end, 32 * 257 * 4);
    if (!c->stft_win || !c->mel_w_t) goto fail;
    for (int i = 0; i < 20; i++) {
        ConvLayer *L = &c->emb_conv[i];
        uint32_t oc = 0, ic = 0, kh = 0, kw = 0;
        if (read_u32_checked(&p, end, &oc) || read_u32_checked(&p, end, &ic) ||
            read_u32_checked(&p, end, &kh) || read_u32_checked(&p, end, &kw)) goto fail;
        L->oc = (int)oc; L->ic = (int)ic; L->kh = (int)kh; L->kw = (int)kw;
        L->k_orig = L->kh * L->kw * L->ic;
        L->k_pad = (L->k_orig + 15) & ~15;
        L->oc_pad = (L->oc + 3) & ~3;
        if (L->k_pad > 384 || L->oc <= 0 || L->oc > 128) goto fail;
        L->bias = (const float *)consume_checked(&p, end, (size_t)L->oc * 4);
        L->scale = (const float *)consume_checked(&p, end, (size_t)L->oc_pad * 4);
        L->w_i8 = (const int8_t *)consume_checked(&p, end, (size_t)L->oc_pad * L->k_pad);
        if (!L->bias || !L->scale || !L->w_i8) goto fail;
    }

    p = c->cls_blob; end = c->cls_blob + c->cls_size;
    if (memcmp(p, "WKCL", 4) != 0) goto fail;
    p += 4;
    uint32_t cver = 0, cdtype = 0, ct = 0, cd = 0;
    if (read_u32_checked(&p, end, &cver) || read_u32_checked(&p, end, &cdtype) ||
        read_u32_checked(&p, end, &ct) || read_u32_checked(&p, end, &cd)) goto fail;
    if (cver != 1 || cdtype != 1 || ct != CLS_T || cd != CLS_D) goto fail;
    if (parse_mat(&p, end, &c->cls_c0) || parse_mat(&p, end, &c->cls_c1) ||
        parse_mat(&p, end, &c->cls_c2) || parse_mat(&p, end, &c->cls_qkv) ||
        parse_mat(&p, end, &c->cls_out)) goto fail;
    c->ln0_w = (const float *)consume_checked(&p, end, CLS_D * CLS_T * 4);
    c->ln0_b = (const float *)consume_checked(&p, end, CLS_D * CLS_T * 4);
    c->ln1_w = (const float *)consume_checked(&p, end, CLS_D * CLS_T * 4);
    c->ln1_b = (const float *)consume_checked(&p, end, CLS_D * CLS_T * 4);
    c->ln2_w = (const float *)consume_checked(&p, end, CLS_D * CLS_T * 4);
    c->ln2_b = (const float *)consume_checked(&p, end, CLS_D * CLS_T * 4);
    c->aln_w = (const float *)consume_checked(&p, end, CLS_D * 4);
    c->aln_b = (const float *)consume_checked(&p, end, CLS_D * 4);
    c->head_w = (const float *)consume_checked(&p, end, CLS_D * 4);
    c->head_b = (const float *)consume_checked(&p, end, 4);
    if (!c->head_b) goto fail;
    return c;

fail:
    free(c->fe_blob);
    free(c->cls_blob);
    free(c);
    return NULL;
}

void wake_destroy(WakeContext *c) {
    if (!c) return;
    free(c->fe_blob);
    free(c->cls_blob);
    free(c);
}

int wake_has_neon(void) { return WAKE_USE_NEON; }
