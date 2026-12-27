/*
 * Pure-C, zero-GIL low-latency ALSA audio I/O pump for ARM64 Linux (UNO Q).
 *
 * Eliminates PortAudio Python callback GIL contention, nice=19 jitter, ALSA
 * plug black-box buffering, and output-stream abort/start phase jumps:
 *   - Dedicated C playback thread drives ALSA hw: at 20 ms period / 60-80 ms
 *     buffer, applies scalar gain + saturation, pushes sample-locked AEC far
 *     reference, upsamples 16k/24k -> 48k, and flushes via zero-restart soft
 *     mute on barge-in.
 *   - Dedicated C capture thread drives ALSA hw: at 20 ms period / 80 ms
 *     buffer, runs continuous 15-tap anti-aliasing 3:1 FIR decimation
 *     (48k -> 16k), snapshots exact playback far_seq, and wakes Python via
 *     pthread_cond without polling delay.
 *   - Uses dlopen("libasound.so.2") on Linux so compilation requires zero
 *     libasound2-dev headers and respects DUCK_NATIVE_LIB_DIR at runtime.
 *   - DSP helpers (gain, 3:1 decimation, 1:3 upsampling) are exported on both
 *     Linux and macOS for direct unit testing.
 */

#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif

#include <errno.h>
#include <math.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#ifdef __linux__
#include <dlfcn.h>
#include <unistd.h>
#endif

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

/* -------------------------------------------------------------------------
 * Utility & DSP Core (platform-independent, exported for unit tests)
 * ------------------------------------------------------------------------- */

static inline int16_t clamp_i16_f32(float v) {
    if (v >= 32767.0f) return 32767;
    if (v <= -32768.0f) return -32768;
    return (int16_t)lrintf(v);
}

void audio_io_apply_gain_i16(const int16_t *in, int16_t *out, int n, float gain) {
    if (!in || !out || n <= 0) return;
    if (gain <= 0.0f) {
        memset(out, 0, (size_t)n * sizeof(int16_t));
        return;
    }
    if (fabsf(gain - 1.0f) < 1e-6f) {
        if (in != out) memcpy(out, in, (size_t)n * sizeof(int16_t));
        return;
    }
    for (int i = 0; i < n; ++i) {
        float scaled = (float)in[i] * gain;
        out[i] = clamp_i16_f32(scaled);
    }
}

/* 15-tap symmetric Hamming-windowed sinc low-pass FIR for 3:1 decimation
 * (fc = 6.8 kHz @ 48 kHz -> stopband > 50 dB above 8 kHz, passband flat to 6 kHz). */
#define DECIM3_TAPS 15
#define DECIM3_HIST (DECIM3_TAPS - 1)

typedef struct {
    int channels;
    float coeffs[DECIM3_TAPS];
    int16_t hist[2][DECIM3_HIST];
    int rem_frames;
    int16_t rem[2 * 2]; /* up to 2 carry-over interleaved frames for non-multiple-of-3 periods */
} decim3_state_t;

static void decim3_init(decim3_state_t *st, int channels) {
    memset(st, 0, sizeof(*st));
    st->channels = (channels == 2) ? 2 : 1;
    const int half = DECIM3_TAPS / 2; /* 7 */
    const double fc = 6800.0 / 48000.0;
    double sum = 0.0;
    for (int i = 0; i < DECIM3_TAPS; ++i) {
        int k = i - half;
        double sinc = (k == 0) ? (2.0 * fc) : (sin(2.0 * M_PI * fc * k) / (M_PI * k));
        double win = 0.54 - 0.46 * cos(2.0 * M_PI * i / (DECIM3_TAPS - 1));
        double w = sinc * win;
        st->coeffs[i] = (float)w;
        sum += w;
    }
    for (int i = 0; i < DECIM3_TAPS; ++i) {
        st->coeffs[i] = (float)((double)st->coeffs[i] / sum);
    }
}

/* Decimate interleaved 48 kHz (ch=1 or 2) -> 16 kHz (same ch).
 * Handles arbitrary in_frames via 0..2 frame carry-over; writes floor((rem+in)/3) frames. */
static int decim3_process(decim3_state_t *st, const int16_t *in, int in_frames, int16_t *out, int max_out_frames) {
    const int ch = st->channels;
    if (in_frames <= 0 || max_out_frames <= 0) return 0;
    const int total_in = st->rem_frames + in_frames;
    int out_frames = total_in / 3;
    if (out_frames > max_out_frames) out_frames = max_out_frames;
    const int used_total = out_frames * 3;
    const int rem_n = st->rem_frames;

    for (int c = 0; c < ch; ++c) {
        const float *h = st->coeffs;
        int16_t *hist = st->hist[c];
        for (int o = 0; o < out_frames; ++o) {
            int center_end = DECIM3_HIST + o * 3 + 2;
            float acc = 0.0f;
            for (int t = 0; t < DECIM3_TAPS; ++t) {
                int idx = center_end - t;
                float s;
                if (idx < DECIM3_HIST) {
                    s = (float)hist[idx];
                } else {
                    int stream_idx = idx - DECIM3_HIST;
                    if (stream_idx < rem_n) {
                        s = (float)st->rem[stream_idx * ch + c];
                    } else {
                        s = (float)in[(stream_idx - rem_n) * ch + c];
                    }
                }
                acc += s * h[t];
            }
            out[o * ch + c] = clamp_i16_f32(acc);
        }
        if (used_total > 0) {
            int16_t new_hist[DECIM3_HIST];
            for (int i = 0; i < DECIM3_HIST; ++i) {
                int v_idx = used_total - DECIM3_HIST + i;
                if (v_idx < 0) {
                    new_hist[i] = hist[DECIM3_HIST + v_idx];
                } else if (v_idx < rem_n) {
                    new_hist[i] = st->rem[v_idx * ch + c];
                } else {
                    new_hist[i] = in[(v_idx - rem_n) * ch + c];
                }
            }
            memcpy(hist, new_hist, sizeof(new_hist));
        }
    }

    int left = total_in - used_total;
    if (left > 2) left = 2;
    int16_t new_rem[4];
    for (int i = 0; i < left; ++i) {
        int src = used_total + i;
        for (int c = 0; c < ch; ++c) {
            new_rem[i * ch + c] = (src < rem_n) ? st->rem[src * ch + c] : in[(src - rem_n) * ch + c];
        }
    }
    memcpy(st->rem, new_rem, (size_t)(left * ch) * sizeof(int16_t));
    st->rem_frames = left;
    return out_frames;
}

/* 3-phase x 4-tap polyphase FIR upsampler (16 kHz mono -> 48 kHz mono/stereo).
 * 12-tap Blackman-windowed sinc at fc = 7.0 kHz / 48 kHz, each phase normalized
 * to exact unity DC gain (1.0). */
#define UPSAMP3_TAPS_PER_PHASE 4

typedef struct {
    float phase_coeffs[3][UPSAMP3_TAPS_PER_PHASE];
    int16_t hist[UPSAMP3_TAPS_PER_PHASE]; /* sliding window of last 4 mono samples */
    int16_t prev_sample;                  /* used for 2:1 / generic linear */
    double frac_pos;                      /* used for non-integer ratios */
} upsamp_state_t;

static void upsamp_init(upsamp_state_t *st) {
    memset(st, 0, sizeof(*st));
    /* Build 12-tap low-pass prototype at 48 kHz and split into 3 polyphase branches. */
    const int total = 3 * UPSAMP3_TAPS_PER_PHASE; /* 12 */
    const double mid = 0.5 * (total - 1);         /* 5.5 */
    const double fc = 7000.0 / 48000.0;
    double proto[12];
    for (int n = 0; n < total; ++n) {
        double x = (double)n - mid;
        double sinc = (fabs(x) < 1e-12) ? (2.0 * fc) : (sin(2.0 * M_PI * fc * x) / (M_PI * x));
        double win = 0.42 - 0.50 * cos(2.0 * M_PI * n / (total - 1))
                          + 0.08 * cos(4.0 * M_PI * n / (total - 1));
        proto[n] = sinc * win;
    }
    for (int p = 0; p < 3; ++p) {
        double sum = 0.0;
        for (int k = 0; k < UPSAMP3_TAPS_PER_PHASE; ++k) {
            sum += proto[k * 3 + p];
        }
        for (int k = 0; k < UPSAMP3_TAPS_PER_PHASE; ++k) {
            st->phase_coeffs[p][k] = (float)(proto[k * 3 + p] / sum);
        }
    }
}

/* Upsample mono in[in_frames] at app_rate -> out at hw_rate, hw_ch (1 or 2).
 * Returns number of output frames written. */
static int upsamp_process(
    upsamp_state_t *st,
    const int16_t *in,
    int in_frames,
    int app_rate,
    int16_t *out,
    int max_out_frames,
    int hw_rate,
    int hw_ch
) {
    if (in_frames <= 0 || max_out_frames <= 0) return 0;

    if (hw_rate == app_rate) {
        int n = (in_frames < max_out_frames) ? in_frames : max_out_frames;
        if (hw_ch == 1) {
            memcpy(out, in, (size_t)n * sizeof(int16_t));
        } else {
            for (int i = 0; i < n; ++i) {
                int16_t s = in[i];
                out[i * 2] = s;
                out[i * 2 + 1] = s;
            }
        }
        st->prev_sample = in[n - 1];
        return n;
    }

    if (hw_rate == app_rate * 3) {
        int out_n = 0;
        for (int i = 0; i < in_frames && out_n + 3 <= max_out_frames; ++i) {
            /* Shift 4-sample history window: hist[0] newest, hist[3] oldest */
            st->hist[3] = st->hist[2];
            st->hist[2] = st->hist[1];
            st->hist[1] = st->hist[0];
            st->hist[0] = in[i];
            for (int p = 0; p < 3; ++p) {
                const float *c = st->phase_coeffs[p];
                float acc = c[0] * (float)st->hist[0]
                          + c[1] * (float)st->hist[1]
                          + c[2] * (float)st->hist[2]
                          + c[3] * (float)st->hist[3];
                int16_t s = clamp_i16_f32(acc);
                if (hw_ch == 2) {
                    out[out_n * 2] = s;
                    out[out_n * 2 + 1] = s;
                } else {
                    out[out_n] = s;
                }
                ++out_n;
            }
        }
        st->prev_sample = in[in_frames - 1];
        return out_n;
    }

    if (hw_rate == app_rate * 2) {
        int out_n = 0;
        int16_t prev = st->prev_sample;
        for (int i = 0; i < in_frames && out_n + 2 <= max_out_frames; ++i) {
            int16_t cur = in[i];
            int16_t mid = (int16_t)(((int32_t)prev + (int32_t)cur) >> 1);
            if (hw_ch == 2) {
                out[out_n * 2] = mid;
                out[out_n * 2 + 1] = mid;
                out[(out_n + 1) * 2] = cur;
                out[(out_n + 1) * 2 + 1] = cur;
            } else {
                out[out_n] = mid;
                out[out_n + 1] = cur;
            }
            prev = cur;
            out_n += 2;
        }
        st->prev_sample = prev;
        return out_n;
    }

    /* Generic linear fallback (e.g., 16000 -> 44100). */
    const double step = (double)app_rate / (double)hw_rate;
    int out_n = 0;
    double pos = st->frac_pos;
    int16_t prev = st->prev_sample;
    while (pos < (double)in_frames && out_n < max_out_frames) {
        int idx = (int)floor(pos);
        double frac = pos - (double)idx;
        float s0 = (idx <= 0) ? (float)prev : (float)in[idx - 1];
        float s1 = (idx < in_frames) ? (float)in[idx] : (float)in[in_frames - 1];
        int16_t s = clamp_i16_f32(s0 + (s1 - s0) * (float)frac);
        if (hw_ch == 2) {
            out[out_n * 2] = s;
            out[out_n * 2 + 1] = s;
        } else {
            out[out_n] = s;
        }
        pos += step;
        ++out_n;
    }
    st->frac_pos = pos - (double)in_frames;
    st->prev_sample = in[in_frames - 1];
    return out_n;
}

/* Exported DSP wrappers for cross-platform unit tests. */
int audio_io_dsp_decim3_test(const int16_t *in, int in_frames, int channels, int16_t *out) {
    decim3_state_t st;
    decim3_init(&st, channels);
    return decim3_process(&st, in, in_frames, out, in_frames / 3 + 1);
}

int audio_io_dsp_upsamp3_test(const int16_t *in, int in_frames, int hw_ch, int16_t *out) {
    upsamp_state_t st;
    upsamp_init(&st);
    return upsamp_process(&st, in, in_frames, 16000, out, in_frames * 3, 48000, hw_ch);
}

/* -------------------------------------------------------------------------
 * Shared Diagnostics Structs (C ABI <-> Python ctypes)
 * ------------------------------------------------------------------------- */

typedef struct {
    int32_t hw_rate;
    int32_t hw_channels;
    int32_t period_frames;
    int32_t buffer_frames;
    int32_t hw_delay_frames;
    int32_t queued_samples;
    uint64_t callbacks;
    uint64_t underruns;
    uint64_t pcm_starvations;
    uint64_t far_drops;
    uint64_t last_cb_ns;
    uint64_t audible_until_ns;
    uint64_t far_seq;
    double max_gap_ms;
    double last_starvation_ms;
    int32_t active;
    int32_t has_data;
} audio_io_out_stats_t;

typedef struct {
    int32_t hw_rate;
    int32_t hw_channels;
    int32_t period_frames;
    int32_t buffer_frames;
    int32_t hw_delay_frames;
    int32_t queued_frames;
    uint64_t callbacks;
    uint64_t overruns;
    uint64_t ring_drops;
    uint64_t last_cb_ns;
    double max_gap_ms;
    double max_work_ms;
    int32_t active;
} audio_io_in_stats_t;

typedef struct {
    uint64_t far_seq;
    uint64_t adc_start_ns;
    uint64_t captured_ns;
    uint64_t overruns;
    uint64_t seq;
} audio_io_in_meta_t;

#ifdef __linux__

static uint64_t monotonic_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

/* -------------------------------------------------------------------------
 * Dynamic ALSA Loader (libasound.so.2, standard ABI, zero dev headers)
 * ------------------------------------------------------------------------- */

typedef unsigned long snd_pcm_uframes_t;
typedef long snd_pcm_sframes_t;

enum {
    SND_PCM_STREAM_PLAYBACK = 0,
    SND_PCM_STREAM_CAPTURE  = 1,
};

enum {
    SND_PCM_ACCESS_RW_INTERLEAVED = 3,
};

enum {
    SND_PCM_FORMAT_S16_LE = 2,
};

enum {
    SND_PCM_STATE_OPEN      = 0,
    SND_PCM_STATE_SETUP     = 1,
    SND_PCM_STATE_PREPARED  = 2,
    SND_PCM_STATE_RUNNING   = 3,
    SND_PCM_STATE_XRUN      = 4,
    SND_PCM_STATE_DRAINING  = 5,
    SND_PCM_STATE_PAUSED    = 6,
    SND_PCM_STATE_SUSPENDED = 7,
    SND_PCM_STATE_DISCONNECTED = 8,
};

typedef struct {
    void *dl;
    int (*pcm_open)(void **pcmp, const char *name, int stream, int mode);
    int (*pcm_close)(void *pcm);
    int (*pcm_prepare)(void *pcm);
    int (*pcm_start)(void *pcm);
    int (*pcm_drop)(void *pcm);
    int (*pcm_recover)(void *pcm, int err, int silent);
    int (*pcm_delay)(void *pcm, snd_pcm_sframes_t *delayp);
    snd_pcm_sframes_t (*pcm_readi)(void *pcm, void *buffer, snd_pcm_uframes_t size);
    snd_pcm_sframes_t (*pcm_writei)(void *pcm, const void *buffer, snd_pcm_uframes_t size);
    int (*pcm_wait)(void *pcm, int timeout);
    int (*pcm_state)(void *pcm);
    const char *(*strerror)(int errnum);

    int (*hw_malloc)(void **ptr);
    void (*hw_free)(void *obj);
    int (*hw_any)(void *pcm, void *params);
    int (*hw_set_access)(void *pcm, void *params, int access);
    int (*hw_set_format)(void *pcm, void *params, int format);
    int (*hw_set_channels)(void *pcm, void *params, unsigned int val);
    int (*hw_set_channels_near)(void *pcm, void *params, unsigned int *val);
    int (*hw_set_rate_near)(void *pcm, void *params, unsigned int *val, int *dir);
    int (*hw_set_period_size_near)(void *pcm, void *params, snd_pcm_uframes_t *val, int *dir);
    int (*hw_set_buffer_size_near)(void *pcm, void *params, snd_pcm_uframes_t *val);
    int (*hw_get_period_size)(const void *params, snd_pcm_uframes_t *val, int *dir);
    int (*hw_get_buffer_size)(const void *params, snd_pcm_uframes_t *val);
    int (*hw_apply)(void *pcm, void *params);

    int (*sw_malloc)(void **ptr);
    void (*sw_free)(void *obj);
    int (*sw_current)(void *pcm, void *params);
    int (*sw_set_start_threshold)(void *pcm, void *params, snd_pcm_uframes_t val);
    int (*sw_set_avail_min)(void *pcm, void *params, snd_pcm_uframes_t val);
    int (*sw_apply)(void *pcm, void *params);
} alsa_api_t;

static pthread_mutex_t g_alsa_lock = PTHREAD_MUTEX_INITIALIZER;
static alsa_api_t g_alsa;
static int g_alsa_loaded = 0;

static int load_alsa(char *err_buf, int err_len) {
    pthread_mutex_lock(&g_alsa_lock);
    if (g_alsa_loaded) {
        pthread_mutex_unlock(&g_alsa_lock);
        return 0;
    }

    void *dl = NULL;
    const char *native_dir = getenv("DUCK_NATIVE_LIB_DIR");
    if (native_dir && native_dir[0]) {
        char path[512];
        snprintf(path, sizeof(path), "%s/libasound.so.2", native_dir);
        dl = dlopen(path, RTLD_NOW | RTLD_LOCAL);
    }
    if (!dl) dl = dlopen("libasound.so.2", RTLD_NOW | RTLD_LOCAL);
    if (!dl) dl = dlopen("/lib/aarch64-linux-gnu/libasound.so.2", RTLD_NOW | RTLD_LOCAL);
    if (!dl) dl = dlopen("libasound.so", RTLD_NOW | RTLD_LOCAL);
    if (!dl) {
        if (err_buf && err_len > 0) {
            snprintf(err_buf, (size_t)err_len, "dlopen libasound.so.2 failed: %s", dlerror());
        }
        pthread_mutex_unlock(&g_alsa_lock);
        return -1;
    }

#define LOAD_SYM(field, sym) do { \
    *(void **)(&g_alsa.field) = dlsym(dl, sym); \
    if (!g_alsa.field) { \
        if (err_buf && err_len > 0) snprintf(err_buf, (size_t)err_len, "missing ALSA symbol: %s", sym); \
        dlclose(dl); \
        memset(&g_alsa, 0, sizeof(g_alsa)); \
        pthread_mutex_unlock(&g_alsa_lock); \
        return -1; \
    } \
} while (0)

    g_alsa.dl = dl;
    LOAD_SYM(pcm_open, "snd_pcm_open");
    LOAD_SYM(pcm_close, "snd_pcm_close");
    LOAD_SYM(pcm_prepare, "snd_pcm_prepare");
    LOAD_SYM(pcm_start, "snd_pcm_start");
    LOAD_SYM(pcm_drop, "snd_pcm_drop");
    LOAD_SYM(pcm_recover, "snd_pcm_recover");
    LOAD_SYM(pcm_delay, "snd_pcm_delay");
    LOAD_SYM(pcm_readi, "snd_pcm_readi");
    LOAD_SYM(pcm_writei, "snd_pcm_writei");
    LOAD_SYM(pcm_wait, "snd_pcm_wait");
    LOAD_SYM(pcm_state, "snd_pcm_state");
    LOAD_SYM(strerror, "snd_strerror");
    LOAD_SYM(hw_malloc, "snd_pcm_hw_params_malloc");
    LOAD_SYM(hw_free, "snd_pcm_hw_params_free");
    LOAD_SYM(hw_any, "snd_pcm_hw_params_any");
    LOAD_SYM(hw_set_access, "snd_pcm_hw_params_set_access");
    LOAD_SYM(hw_set_format, "snd_pcm_hw_params_set_format");
    LOAD_SYM(hw_set_channels, "snd_pcm_hw_params_set_channels");
    LOAD_SYM(hw_set_channels_near, "snd_pcm_hw_params_set_channels_near");
    LOAD_SYM(hw_set_rate_near, "snd_pcm_hw_params_set_rate_near");
    LOAD_SYM(hw_set_period_size_near, "snd_pcm_hw_params_set_period_size_near");
    LOAD_SYM(hw_set_buffer_size_near, "snd_pcm_hw_params_set_buffer_size_near");
    LOAD_SYM(hw_get_period_size, "snd_pcm_hw_params_get_period_size");
    LOAD_SYM(hw_get_buffer_size, "snd_pcm_hw_params_get_buffer_size");
    LOAD_SYM(hw_apply, "snd_pcm_hw_params");
    LOAD_SYM(sw_malloc, "snd_pcm_sw_params_malloc");
    LOAD_SYM(sw_free, "snd_pcm_sw_params_free");
    LOAD_SYM(sw_current, "snd_pcm_sw_params_current");
    LOAD_SYM(sw_set_start_threshold, "snd_pcm_sw_params_set_start_threshold");
    LOAD_SYM(sw_set_avail_min, "snd_pcm_sw_params_set_avail_min");
    LOAD_SYM(sw_apply, "snd_pcm_sw_params");
#undef LOAD_SYM

    g_alsa_loaded = 1;
    pthread_mutex_unlock(&g_alsa_lock);
    return 0;
}

int audio_io_alsa_available(void) {
    return (load_alsa(NULL, 0) == 0) ? 1 : 0;
}

/* Helper: configure ALSA hw_params & sw_params on an opened PCM handle. */
static int configure_alsa_pcm(
    void *pcm,
    int is_capture,
    int desired_rate,
    int fallback_rate,
    int desired_channels,
    int period_ms,
    int buffer_ms,
    int *actual_rate_out,
    int *actual_ch_out,
    snd_pcm_uframes_t *actual_period_out,
    snd_pcm_uframes_t *actual_buffer_out,
    char *err_buf,
    int err_len
) {
    void *hw = NULL;
    void *sw = NULL;
    int rc;

    if ((rc = g_alsa.hw_malloc(&hw)) < 0) goto fail;
    if ((rc = g_alsa.hw_any(pcm, hw)) < 0) goto fail;
    if ((rc = g_alsa.hw_set_access(pcm, hw, SND_PCM_ACCESS_RW_INTERLEAVED)) < 0) goto fail;
    if ((rc = g_alsa.hw_set_format(pcm, hw, SND_PCM_FORMAT_S16_LE)) < 0) goto fail;

    unsigned int ch = (unsigned int)desired_channels;
    if ((rc = g_alsa.hw_set_channels_near(pcm, hw, &ch)) < 0) goto fail;

    unsigned int rate = (unsigned int)desired_rate;
    int dir = 0;
    rc = g_alsa.hw_set_rate_near(pcm, hw, &rate, &dir);
    if (rc < 0 || (rate != (unsigned int)desired_rate && fallback_rate > 0 && rate != (unsigned int)fallback_rate)) {
        /* Re-init hw_params and try fallback_rate (e.g. 48000 Hz) cleanly. */
        if (fallback_rate > 0) {
            g_alsa.hw_any(pcm, hw);
            g_alsa.hw_set_access(pcm, hw, SND_PCM_ACCESS_RW_INTERLEAVED);
            g_alsa.hw_set_format(pcm, hw, SND_PCM_FORMAT_S16_LE);
            ch = (unsigned int)desired_channels;
            g_alsa.hw_set_channels_near(pcm, hw, &ch);
            rate = (unsigned int)fallback_rate;
            dir = 0;
            if ((rc = g_alsa.hw_set_rate_near(pcm, hw, &rate, &dir)) < 0) goto fail;
        } else if (rc < 0) {
            goto fail;
        }
    }

    snd_pcm_uframes_t period = (snd_pcm_uframes_t)((uint64_t)rate * (uint64_t)period_ms / 1000ULL);
    if (period < 64) period = 64;
    dir = 0;
    if ((rc = g_alsa.hw_set_period_size_near(pcm, hw, &period, &dir)) < 0) goto fail;

    snd_pcm_uframes_t buffer = (snd_pcm_uframes_t)((uint64_t)rate * (uint64_t)buffer_ms / 1000ULL);
    if (buffer < period * 2) buffer = period * 2;
    if ((rc = g_alsa.hw_set_buffer_size_near(pcm, hw, &buffer)) < 0) goto fail;

    if ((rc = g_alsa.hw_apply(pcm, hw)) < 0) goto fail;

    snd_pcm_uframes_t got_period = period;
    snd_pcm_uframes_t got_buffer = buffer;
    g_alsa.hw_get_period_size(hw, &got_period, &dir);
    g_alsa.hw_get_buffer_size(hw, &got_buffer);
    g_alsa.hw_free(hw);
    hw = NULL;

    if ((rc = g_alsa.sw_malloc(&sw)) < 0) goto fail;
    if ((rc = g_alsa.sw_current(pcm, sw)) < 0) goto fail;
    if ((rc = g_alsa.sw_set_avail_min(pcm, sw, got_period)) < 0) goto fail;
    if ((rc = g_alsa.sw_set_start_threshold(pcm, sw, is_capture ? 1 : got_period)) < 0) goto fail;
    if ((rc = g_alsa.sw_apply(pcm, sw)) < 0) goto fail;
    g_alsa.sw_free(sw);
    sw = NULL;

    if ((rc = g_alsa.pcm_prepare(pcm)) < 0) goto fail;

    *actual_rate_out = (int)rate;
    *actual_ch_out = (int)ch;
    *actual_period_out = got_period;
    *actual_buffer_out = got_buffer;
    return 0;

fail:
    if (hw) g_alsa.hw_free(hw);
    if (sw) g_alsa.sw_free(sw);
    if (err_buf && err_len > 0) {
        snprintf(err_buf, (size_t)err_len, "ALSA config error (%d): %s", rc, g_alsa.strerror(rc));
    }
    return rc < 0 ? rc : -1;
}

/* -------------------------------------------------------------------------
 * Zero-GIL Playback Engine (audio_io_out_t)
 * ------------------------------------------------------------------------- */

#define FAR_RING_BLOCKS   200  /* 200 x 20ms = 4.0 seconds of far reference */
#define MOUTH_RING_BLOCKS 96   /* 96 x 20ms = 1.92 seconds of mouth frames */

typedef struct {
    uint64_t seq;
    uint32_t ref_gen;
    int16_t *samples; /* chunk_samples */
} far_block_t;

typedef struct {
    double dac_time_s;
    int16_t *samples; /* chunk_samples (mouthless samples already zeroed) */
} mouth_block_t;

typedef struct audio_io_out {
    void *pcm;
    int app_rate;
    int hw_rate;
    int hw_channels;
    int period_ms;
    int chunk_samples; /* app_rate * period_ms / 1000 (e.g., 320 @ 16k/20ms) */
    snd_pcm_uframes_t hw_period_frames;
    snd_pcm_uframes_t hw_buffer_frames;

    /* Playback input ring buffer (mono app_rate int16 + speech flag). */
    pthread_mutex_t play_lock;
    int16_t *play_ring;
    uint8_t *speech_ring; /* 1 = TTS speech (animate mouth), 0 = local cue */
    int play_cap;         /* samples */
    int play_r;
    int play_w;
    int play_len;
    uint32_t pcm_gen;

    /* Hardware-synced AEC far reference ring (post-gain, mono app_rate). */
    pthread_mutex_t far_lock;
    far_block_t far_blocks[FAR_RING_BLOCKS];
    int16_t *far_storage;
    int far_r;
    int far_w;
    int far_count;
    uint32_t ref_gen;
    _Atomic uint64_t far_seq;
    _Atomic uint64_t far_drops;
    _Atomic int track_far_drops;

    /* Mouth observer ring (post-gain, speech-only PCM + exact DAC timestamp). */
    pthread_mutex_t mouth_lock;
    mouth_block_t mouth_blocks[MOUTH_RING_BLOCKS];
    int16_t *mouth_storage;
    int mouth_r;
    int mouth_w;
    int mouth_count;

    /* Live atomic parameters & telemetry. */
    _Atomic float gain;
    _Atomic int running;
    _Atomic int active;
    _Atomic int opus_fed;
    _Atomic int has_data;
    _Atomic int32_t hw_delay_frames;
    _Atomic uint64_t callbacks;
    _Atomic uint64_t underruns;
    _Atomic uint64_t pcm_starvations;
    _Atomic uint64_t last_cb_ns;
    _Atomic uint64_t audible_until_ns;
    _Atomic uint64_t max_gap_us;
    _Atomic uint64_t last_starvation_us;

    upsamp_state_t upsamp;
    pthread_t thread;
    int thread_started;
} audio_io_out_t;

static void *out_thread_fn(void *arg) {
    audio_io_out_t *o = (audio_io_out_t *)arg;
    const int chunk = o->chunk_samples;
    const int max_hw_frames = (int)(o->hw_period_frames * 2 + 64);

    int16_t *mono_buf = (int16_t *)calloc((size_t)chunk, sizeof(int16_t));
    int16_t *mouth_buf = (int16_t *)calloc((size_t)chunk, sizeof(int16_t));
    uint8_t *speech_buf = (uint8_t *)calloc((size_t)chunk, sizeof(uint8_t));
    int16_t *hw_buf = (int16_t *)calloc((size_t)(max_hw_frames * o->hw_channels), sizeof(int16_t));
    if (!mono_buf || !mouth_buf || !speech_buf || !hw_buf) {
        free(mono_buf);
        free(mouth_buf);
        free(speech_buf);
        free(hw_buf);
        atomic_store(&o->active, 0);
        return NULL;
    }

    uint64_t prev_cb_ns = 0;
    int out_had_data = 0;
    uint64_t underrun_start_ns = 0;
    int primed_periods = 0;

    while (atomic_load(&o->running)) {
        /* If ALSA is running, wait up to 100ms for space so close() never hangs. */
        int state = g_alsa.pcm_state(o->pcm);
        if (state == SND_PCM_STATE_RUNNING) {
            int wrc = g_alsa.pcm_wait(o->pcm, 100);
            if (wrc == 0) {
                continue; /* Timeout: re-check running; stall watchdog sees stale last_cb_ns */
            }
            if (wrc < 0) {
                int rrc = g_alsa.pcm_recover(o->pcm, wrc, 1);
                if (rrc < 0) {
                    if (rrc == -ENODEV) break;
                    usleep(10000);
                    continue;
                }
                atomic_fetch_add(&o->underruns, 1);
                primed_periods = 0;
            }
        } else if (state == SND_PCM_STATE_XRUN || state == SND_PCM_STATE_SUSPENDED) {
            int rrc = g_alsa.pcm_recover(o->pcm, state == SND_PCM_STATE_XRUN ? -EPIPE : -ESTRPIPE, 1);
            if (rrc < 0) {
                if (rrc == -ENODEV) break;
                usleep(10000);
                continue;
            }
            atomic_fetch_add(&o->underruns, 1);
            primed_periods = 0;
        } else if (state == SND_PCM_STATE_DISCONNECTED) {
            break;
        }

        if (!atomic_load(&o->running)) break;

        uint64_t now_ns = monotonic_ns();
        if (prev_cb_ns != 0) {
            uint64_t gap_us = (now_ns - prev_cb_ns) / 1000ULL;
            uint64_t prev_max = atomic_load(&o->max_gap_us);
            if (gap_us > prev_max) atomic_store(&o->max_gap_us, gap_us);
        }
        prev_cb_ns = now_ns;
        atomic_store(&o->last_cb_ns, now_ns);
        atomic_fetch_add(&o->callbacks, 1);

        /* Query exact hardware delay currently queued in ALSA/USB before this write. */
        snd_pcm_sframes_t delay_f = 0;
        if (g_alsa.pcm_delay(o->pcm, &delay_f) < 0 || delay_f < 0) {
            delay_f = (snd_pcm_sframes_t)(o->hw_buffer_frames > o->hw_period_frames
                                          ? (o->hw_buffer_frames - o->hw_period_frames)
                                          : o->hw_period_frames);
        }
        atomic_store(&o->hw_delay_frames, (int32_t)delay_f);
        uint64_t delay_ns = (uint64_t)delay_f * 1000000000ULL / (uint64_t)o->hw_rate;

        /* Pop one chunk from playback ring under tiny lock. */
        int submitted = 0;
        int has_speech = 0;
        pthread_mutex_lock(&o->play_lock);
        if (o->play_len > 0) {
            submitted = (o->play_len < chunk) ? o->play_len : chunk;
            int first = o->play_cap - o->play_r;
            if (first > submitted) first = submitted;
            memcpy(mono_buf, o->play_ring + o->play_r, (size_t)first * sizeof(int16_t));
            memcpy(speech_buf, o->speech_ring + o->play_r, (size_t)first);
            if (submitted > first) {
                int rem = submitted - first;
                memcpy(mono_buf + first, o->play_ring, (size_t)rem * sizeof(int16_t));
                memcpy(speech_buf + first, o->speech_ring, (size_t)rem);
            }
            o->play_r = (o->play_r + submitted) % o->play_cap;
            o->play_len -= submitted;
        }
        if (submitted < chunk) {
            memset(mono_buf + submitted, 0, (size_t)(chunk - submitted) * sizeof(int16_t));
            memset(speech_buf + submitted, 0, (size_t)(chunk - submitted));
        }
        if (submitted > 0) {
            uint64_t dur_ns = (uint64_t)submitted * 1000000000ULL / (uint64_t)o->app_rate;
            uint64_t until_ns = now_ns + delay_ns + dur_ns;
            atomic_store(&o->audible_until_ns, until_ns);
        }
        pthread_mutex_unlock(&o->play_lock);

        int has_data = (submitted > 0);
        atomic_store(&o->has_data, has_data);

        /* Mid-TTS PCM starvation detection (only while opus_fed is active). */
        if (atomic_load(&o->opus_fed)) {
            if (has_data) {
                if (underrun_start_ns != 0) {
                    uint64_t starv_us = (now_ns - underrun_start_ns) / 1000ULL;
                    if (starv_us > 50000ULL) {
                        atomic_fetch_add(&o->pcm_starvations, 1);
                        atomic_store(&o->last_starvation_us, starv_us);
                    }
                    underrun_start_ns = 0;
                }
            } else if (out_had_data && underrun_start_ns == 0) {
                underrun_start_ns = now_ns;
            }
        } else {
            underrun_start_ns = 0;
        }
        out_had_data = has_data;

        /* Apply scalar gain right before both speaker and AEC reference. */
        float g = atomic_load(&o->gain);
        if (has_data) {
            audio_io_apply_gain_i16(mono_buf, mono_buf, chunk, g);
            for (int i = 0; i < submitted; ++i) {
                if (speech_buf[i]) {
                    has_speech = 1;
                    mouth_buf[i] = mono_buf[i];
                } else {
                    mouth_buf[i] = 0;
                }
            }
            if (submitted < chunk) {
                memset(mouth_buf + submitted, 0, (size_t)(chunk - submitted) * sizeof(int16_t));
            }
        }

        /* Push exact post-gain chunk (including silence!) to AEC far reference ring. */
        pthread_mutex_lock(&o->far_lock);
        uint64_t seq = atomic_load(&o->far_seq) + 1;
        if (o->far_count == FAR_RING_BLOCKS) {
            o->far_r = (o->far_r + 1) % FAR_RING_BLOCKS;
            o->far_count--;
            if (atomic_load(&o->track_far_drops)) {
                atomic_fetch_add(&o->far_drops, 1);
            }
        }
        far_block_t *fb = &o->far_blocks[o->far_w];
        fb->seq = seq;
        fb->ref_gen = o->ref_gen;
        memcpy(fb->samples, mono_buf, (size_t)chunk * sizeof(int16_t));
        o->far_w = (o->far_w + 1) % FAR_RING_BLOCKS;
        o->far_count++;
        atomic_store(&o->far_seq, seq);
        pthread_mutex_unlock(&o->far_lock);

        /* Push speech chunk to mouth observer ring if non-mouthless audio was played. */
        if (has_speech) {
            double dac_s = (double)(now_ns + delay_ns) / 1e9;
            pthread_mutex_lock(&o->mouth_lock);
            if (o->mouth_count == MOUTH_RING_BLOCKS) {
                o->mouth_r = (o->mouth_r + 1) % MOUTH_RING_BLOCKS;
                o->mouth_count--;
            }
            mouth_block_t *mb = &o->mouth_blocks[o->mouth_w];
            mb->dac_time_s = dac_s;
            memcpy(mb->samples, mouth_buf, (size_t)chunk * sizeof(int16_t));
            o->mouth_w = (o->mouth_w + 1) % MOUTH_RING_BLOCKS;
            o->mouth_count++;
            pthread_mutex_unlock(&o->mouth_lock);
        }

        /* Upsample mono app_rate -> hw_rate/hw_channels.
         * Idle fast-path: if silent and filter history already zeroed, skip FIR. */
        int hw_frames;
        if (!has_data && o->upsamp.prev_sample == 0
                && o->upsamp.hist[0] == 0 && o->upsamp.hist[1] == 0
                && o->upsamp.hist[2] == 0 && o->upsamp.hist[3] == 0
                && (o->hw_rate == o->app_rate || o->hw_rate == o->app_rate * 3 || o->hw_rate == o->app_rate * 2)) {
            hw_frames = (int)((uint64_t)chunk * (uint64_t)o->hw_rate / (uint64_t)o->app_rate);
            if (hw_frames > max_hw_frames) hw_frames = max_hw_frames;
            memset(hw_buf, 0, (size_t)(hw_frames * o->hw_channels) * sizeof(int16_t));
        } else {
            hw_frames = upsamp_process(&o->upsamp, mono_buf, chunk, o->app_rate,
                                       hw_buf, max_hw_frames, o->hw_rate, o->hw_channels);
        }

        /* Write full period to ALSA hw:. */
        int written = 0;
        while (written < hw_frames && atomic_load(&o->running)) {
            snd_pcm_sframes_t rc = g_alsa.pcm_writei(
                o->pcm,
                hw_buf + written * o->hw_channels,
                (snd_pcm_uframes_t)(hw_frames - written)
            );
            if (rc > 0) {
                written += (int)rc;
                ++primed_periods;
            } else if (rc == -EAGAIN) {
                g_alsa.pcm_wait(o->pcm, 20);
            } else {
                int rrc = g_alsa.pcm_recover(o->pcm, (int)rc, 1);
                if (rrc < 0) {
                    if (rrc == -ENODEV) {
                        atomic_store(&o->running, 0);
                    }
                    break;
                }
                if (rc == -EPIPE && primed_periods > 2) {
                    atomic_fetch_add(&o->underruns, 1);
                }
                primed_periods = 0;
            }
        }
    }

    atomic_store(&o->active, 0);
    free(mono_buf);
    free(mouth_buf);
    free(speech_buf);
    free(hw_buf);
    return NULL;
}

audio_io_out_t *audio_io_out_open(
    const char *device,
    int app_rate,
    int period_ms,
    int buffer_ms,
    char *err_buf,
    int err_len
) {
    if (!device || !device[0] || app_rate <= 0) {
        if (err_buf && err_len > 0) snprintf(err_buf, (size_t)err_len, "invalid output parameters");
        return NULL;
    }
    if (period_ms < 5) period_ms = 20;
    if (buffer_ms < period_ms * 2) buffer_ms = period_ms * 3;
    if (load_alsa(err_buf, err_len) != 0) return NULL;

    void *pcm = NULL;
    int hw_rate = 0, hw_ch = 0;
    snd_pcm_uframes_t got_period = 0, got_buffer = 0;

    int rc = g_alsa.pcm_open(&pcm, device, SND_PCM_STREAM_PLAYBACK, 0);
    if (rc == 0) {
        /* Try 2 channels first (USB DACs like Generalplus require stereo on hw:). */
        int fallback_rate = (app_rate == 48000) ? 44100 : 48000;
        rc = configure_alsa_pcm(pcm, 0, app_rate, fallback_rate, 2,
                                period_ms, buffer_ms,
                                &hw_rate, &hw_ch, &got_period, &got_buffer,
                                err_buf, err_len);
        if (rc < 0) {
            g_alsa.pcm_close(pcm);
            pcm = NULL;
        }
    } else if (err_buf && err_len > 0) {
        snprintf(err_buf, (size_t)err_len, "snd_pcm_open(%s) failed (%d): %s",
                 device, rc, g_alsa.strerror(rc));
    }

    /* Fallback from hw:X,0 to plughw:X,0 only if hw: could not be configured. */
    if (!pcm && strncmp(device, "hw:", 3) == 0) {
        char plug_dev[128];
        snprintf(plug_dev, sizeof(plug_dev), "plug%s", device);
        rc = g_alsa.pcm_open(&pcm, plug_dev, SND_PCM_STREAM_PLAYBACK, 0);
        if (rc == 0) {
            rc = configure_alsa_pcm(pcm, 0, app_rate, 48000, 1,
                                    period_ms, buffer_ms,
                                    &hw_rate, &hw_ch, &got_period, &got_buffer,
                                    err_buf, err_len);
            if (rc < 0) {
                g_alsa.pcm_close(pcm);
                pcm = NULL;
            }
        }
    }
    if (!pcm) return NULL;

    audio_io_out_t *o = (audio_io_out_t *)calloc(1, sizeof(*o));
    if (!o) {
        g_alsa.pcm_close(pcm);
        return NULL;
    }

    o->pcm = pcm;
    o->app_rate = app_rate;
    o->hw_rate = hw_rate;
    o->hw_channels = hw_ch;
    o->hw_period_frames = got_period;
    o->hw_buffer_frames = got_buffer;
    /* Align app chunk size precisely to the negotiated ALSA period duration. */
    int chunk = (int)llround((double)got_period * (double)app_rate / (double)hw_rate);
    if (chunk < 80) chunk = app_rate * period_ms / 1000;
    o->chunk_samples = chunk;
    o->period_ms = (int)llround((double)got_period * 1000.0 / (double)hw_rate);

    o->play_cap = app_rate * 4; /* 4.0s mono PCM buffer */
    o->play_ring = (int16_t *)calloc((size_t)o->play_cap, sizeof(int16_t));
    o->speech_ring = (uint8_t *)calloc((size_t)o->play_cap, sizeof(uint8_t));
    o->far_storage = (int16_t *)calloc((size_t)(FAR_RING_BLOCKS * chunk), sizeof(int16_t));
    o->mouth_storage = (int16_t *)calloc((size_t)(MOUTH_RING_BLOCKS * chunk), sizeof(int16_t));
    if (!o->play_ring || !o->speech_ring || !o->far_storage || !o->mouth_storage) {
        free(o->play_ring);
        free(o->speech_ring);
        free(o->far_storage);
        free(o->mouth_storage);
        g_alsa.pcm_close(pcm);
        free(o);
        return NULL;
    }

    for (int i = 0; i < FAR_RING_BLOCKS; ++i) {
        o->far_blocks[i].samples = o->far_storage + (size_t)i * (size_t)chunk;
    }
    for (int i = 0; i < MOUTH_RING_BLOCKS; ++i) {
        o->mouth_blocks[i].samples = o->mouth_storage + (size_t)i * (size_t)chunk;
    }

    pthread_mutex_init(&o->play_lock, NULL);
    pthread_mutex_init(&o->far_lock, NULL);
    pthread_mutex_init(&o->mouth_lock, NULL);
    upsamp_init(&o->upsamp);

    atomic_init(&o->gain, 1.0f);
    atomic_init(&o->running, 1);
    atomic_init(&o->active, 1);
    atomic_init(&o->opus_fed, 0);
    atomic_init(&o->has_data, 0);
    atomic_init(&o->hw_delay_frames, (int32_t)(got_buffer > got_period ? got_buffer - got_period : got_period));
    atomic_init(&o->callbacks, 0);
    atomic_init(&o->underruns, 0);
    atomic_init(&o->pcm_starvations, 0);
    atomic_init(&o->far_drops, 0);
    atomic_init(&o->track_far_drops, 0);
    atomic_init(&o->last_cb_ns, 0);
    atomic_init(&o->audible_until_ns, 0);
    atomic_init(&o->max_gap_us, 0);
    atomic_init(&o->last_starvation_us, 0);
    atomic_init(&o->far_seq, 0);

    if (pthread_create(&o->thread, NULL, out_thread_fn, o) != 0) {
        if (err_buf && err_len > 0) snprintf(err_buf, (size_t)err_len, "pthread_create(out) failed");
        atomic_store(&o->running, 0);
        atomic_store(&o->active, 0);
        pthread_mutex_destroy(&o->play_lock);
        pthread_mutex_destroy(&o->far_lock);
        pthread_mutex_destroy(&o->mouth_lock);
        free(o->play_ring);
        free(o->speech_ring);
        free(o->far_storage);
        free(o->mouth_storage);
        g_alsa.pcm_close(pcm);
        free(o);
        return NULL;
    }
    o->thread_started = 1;
    return o;
}

int audio_io_out_write(
    audio_io_out_t *o,
    const int16_t *pcm,
    int n_samples,
    int is_speech,
    uint32_t generation
) {
    if (!o || !pcm || n_samples <= 0) return 0;
    pthread_mutex_lock(&o->play_lock);
    if (generation != o->pcm_gen) {
        pthread_mutex_unlock(&o->play_lock);
        return 0;
    }
    int avail = o->play_cap - o->play_len;
    if (avail <= 0) {
        pthread_mutex_unlock(&o->play_lock);
        return -1;
    }
    int to_write = (n_samples < avail) ? n_samples : avail;
    int first = o->play_cap - o->play_w;
    if (first > to_write) first = to_write;
    memcpy(o->play_ring + o->play_w, pcm, (size_t)first * sizeof(int16_t));
    memset(o->speech_ring + o->play_w, is_speech ? 1 : 0, (size_t)first);
    if (to_write > first) {
        int rem = to_write - first;
        memcpy(o->play_ring, pcm + first, (size_t)rem * sizeof(int16_t));
        memset(o->speech_ring, is_speech ? 1 : 0, (size_t)rem);
    }
    o->play_w = (o->play_w + to_write) % o->play_cap;
    o->play_len += to_write;
    pthread_mutex_unlock(&o->play_lock);
    return to_write;
}

void audio_io_out_flush(audio_io_out_t *o, uint32_t new_pcm_gen) {
    if (!o) return;
    pthread_mutex_lock(&o->play_lock);
    o->pcm_gen = new_pcm_gen;
    o->play_r = 0;
    o->play_w = 0;
    o->play_len = 0;
    atomic_store(&o->audible_until_ns, 0);
    pthread_mutex_unlock(&o->play_lock);

    pthread_mutex_lock(&o->mouth_lock);
    o->mouth_r = 0;
    o->mouth_w = 0;
    o->mouth_count = 0;
    pthread_mutex_unlock(&o->mouth_lock);
}

void audio_io_out_set_gain(audio_io_out_t *o, float gain) {
    if (!o) return;
    if (gain < 0.0f || !isfinite(gain)) gain = 0.0f;
    atomic_store(&o->gain, gain);
}

void audio_io_out_set_opus_fed(audio_io_out_t *o, int fed) {
    if (!o) return;
    atomic_store(&o->opus_fed, fed ? 1 : 0);
}

void audio_io_out_set_track_far_drops(audio_io_out_t *o, int enable) {
    if (!o) return;
    atomic_store(&o->track_far_drops, enable ? 1 : 0);
}

void audio_io_out_reset_ref(audio_io_out_t *o, uint32_t new_ref_gen) {
    if (!o) return;
    pthread_mutex_lock(&o->far_lock);
    o->ref_gen = new_ref_gen;
    o->far_r = 0;
    o->far_w = 0;
    o->far_count = 0;
    pthread_mutex_unlock(&o->far_lock);
}

int audio_io_out_drain_far(
    audio_io_out_t *o,
    uint64_t through_seq,
    int16_t *pcm_out,
    int max_samples
) {
    if (!o || !pcm_out || max_samples < o->chunk_samples) return 0;
    const int chunk = o->chunk_samples;
    int copied = 0;

    pthread_mutex_lock(&o->far_lock);
    while (o->far_count > 0 && copied + chunk <= max_samples) {
        far_block_t *fb = &o->far_blocks[o->far_r];
        if (through_seq != 0 && fb->seq > through_seq) {
            break;
        }
        if (fb->ref_gen == o->ref_gen) {
            memcpy(pcm_out + copied, fb->samples, (size_t)chunk * sizeof(int16_t));
            copied += chunk;
        }
        o->far_r = (o->far_r + 1) % FAR_RING_BLOCKS;
        o->far_count--;
    }
    pthread_mutex_unlock(&o->far_lock);
    return copied;
}

int audio_io_out_drain_mouth(
    audio_io_out_t *o,
    int16_t *pcm_out,
    int max_samples,
    double *dac_time_s_out
) {
    if (!o || !pcm_out || max_samples < o->chunk_samples) return 0;
    const int chunk = o->chunk_samples;
    pthread_mutex_lock(&o->mouth_lock);
    if (o->mouth_count <= 0) {
        pthread_mutex_unlock(&o->mouth_lock);
        return 0;
    }
    mouth_block_t *mb = &o->mouth_blocks[o->mouth_r];
    memcpy(pcm_out, mb->samples, (size_t)chunk * sizeof(int16_t));
    if (dac_time_s_out) *dac_time_s_out = mb->dac_time_s;
    o->mouth_r = (o->mouth_r + 1) % MOUTH_RING_BLOCKS;
    o->mouth_count--;
    pthread_mutex_unlock(&o->mouth_lock);
    return chunk;
}

void audio_io_out_get_stats(audio_io_out_t *o, audio_io_out_stats_t *st) {
    if (!o || !st) return;
    memset(st, 0, sizeof(*st));
    st->hw_rate = o->hw_rate;
    st->hw_channels = o->hw_channels;
    st->period_frames = (int32_t)o->hw_period_frames;
    st->buffer_frames = (int32_t)o->hw_buffer_frames;
    st->hw_delay_frames = atomic_load(&o->hw_delay_frames);
    pthread_mutex_lock(&o->play_lock);
    st->queued_samples = o->play_len;
    pthread_mutex_unlock(&o->play_lock);
    st->callbacks = atomic_load(&o->callbacks);
    st->underruns = atomic_load(&o->underruns);
    st->pcm_starvations = atomic_load(&o->pcm_starvations);
    st->far_drops = atomic_load(&o->far_drops);
    st->last_cb_ns = atomic_load(&o->last_cb_ns);
    st->audible_until_ns = atomic_load(&o->audible_until_ns);
    st->far_seq = atomic_load(&o->far_seq);
    st->max_gap_ms = (double)atomic_load(&o->max_gap_us) / 1000.0;
    st->last_starvation_ms = (double)atomic_load(&o->last_starvation_us) / 1000.0;
    st->active = atomic_load(&o->active);
    st->has_data = atomic_load(&o->has_data);
}

void audio_io_out_close(audio_io_out_t *o) {
    if (!o) return;
    atomic_store(&o->running, 0);
    if (o->thread_started) {
        pthread_join(o->thread, NULL);
        o->thread_started = 0;
    }
    if (o->pcm) {
        g_alsa.pcm_drop(o->pcm);
        g_alsa.pcm_close(o->pcm);
        o->pcm = NULL;
    }
    pthread_mutex_destroy(&o->play_lock);
    pthread_mutex_destroy(&o->far_lock);
    pthread_mutex_destroy(&o->mouth_lock);
    free(o->play_ring);
    free(o->speech_ring);
    free(o->far_storage);
    free(o->mouth_storage);
    free(o);
}

/* -------------------------------------------------------------------------
 * Zero-GIL Capture Engine (audio_io_in_t)
 * ------------------------------------------------------------------------- */

typedef struct audio_io_in {
    void *pcm;
    int app_rate;
    int hw_rate;
    int hw_channels;
    int app_channels;
    snd_pcm_uframes_t hw_period_frames;
    snd_pcm_uframes_t hw_buffer_frames;

    /* Linked playback handle (for atomic far_seq watermarking). */
    pthread_mutex_t link_lock;
    audio_io_out_t *linked_out;

    /* Capture ring buffer (app_rate interleaved int16, 2.0s capacity). */
    pthread_mutex_t cap_lock;
    pthread_cond_t cap_cond;
    int16_t *cap_ring;
    int cap_frames_cap;
    int cap_r;
    int cap_w;
    int cap_len;
    uint64_t cap_tail_far_seq;
    uint64_t cap_head_adc_ns;
    uint64_t cap_tail_captured_ns;
    uint64_t cap_read_seq;

    _Atomic int running;
    _Atomic int active;
    _Atomic int32_t hw_delay_frames;
    _Atomic uint64_t callbacks;
    _Atomic uint64_t overruns;
    _Atomic uint64_t ring_drops;
    _Atomic uint64_t last_cb_ns;
    _Atomic uint64_t max_gap_us;
    _Atomic uint64_t max_work_us;

    decim3_state_t decim3;
    double generic_phase;
    pthread_t thread;
    int thread_started;
} audio_io_in_t;

static int downsample_input(
    audio_io_in_t *in,
    const int16_t *hw_buf,
    int hw_frames,
    int16_t *app_buf,
    int max_app_frames
) {
    const int hw_ch = in->hw_channels;
    const int app_ch = in->app_channels;
    if (hw_frames <= 0) return 0;

    if (in->hw_rate == in->app_rate) {
        int n = (hw_frames < max_app_frames) ? hw_frames : max_app_frames;
        if (hw_ch == app_ch) {
            memcpy(app_buf, hw_buf, (size_t)(n * app_ch) * sizeof(int16_t));
        } else {
            for (int i = 0; i < n; ++i) {
                for (int c = 0; c < app_ch; ++c) {
                    app_buf[i * app_ch + c] = hw_buf[i * hw_ch + (c < hw_ch ? c : 0)];
                }
            }
        }
        return n;
    }

    if (in->hw_rate == in->app_rate * 3 && hw_ch == app_ch) {
        return decim3_process(&in->decim3, hw_buf, hw_frames, app_buf, max_app_frames);
    }

    /* Generic linear decimation fallback (also handles channel mismatch). */
    const double step = (double)in->hw_rate / (double)in->app_rate;
    double pos = in->generic_phase;
    int out_n = 0;
    while (pos < (double)hw_frames && out_n < max_app_frames) {
        int idx = (int)pos;
        if (idx >= hw_frames) idx = hw_frames - 1;
        for (int c = 0; c < app_ch; ++c) {
            int sc = (c < hw_ch) ? c : 0;
            app_buf[out_n * app_ch + c] = hw_buf[idx * hw_ch + sc];
        }
        pos += step;
        ++out_n;
    }
    in->generic_phase = pos - (double)hw_frames;
    return out_n;
}

static void *in_thread_fn(void *arg) {
    audio_io_in_t *in = (audio_io_in_t *)arg;
    const int hw_period = (int)in->hw_period_frames;
    const int max_app_frames = hw_period + 64;

    int16_t *hw_buf = (int16_t *)calloc((size_t)(hw_period * in->hw_channels), sizeof(int16_t));
    int16_t *app_buf = (int16_t *)calloc((size_t)(max_app_frames * in->app_channels), sizeof(int16_t));
    if (!hw_buf || !app_buf) {
        free(hw_buf);
        free(app_buf);
        atomic_store(&in->active, 0);
        return NULL;
    }

    if (g_alsa.pcm_state(in->pcm) == SND_PCM_STATE_PREPARED) {
        g_alsa.pcm_start(in->pcm);
    }

    uint64_t prev_cb_ns = 0;
    while (atomic_load(&in->running)) {
        int state = g_alsa.pcm_state(in->pcm);
        if (state == SND_PCM_STATE_RUNNING) {
            int wrc = g_alsa.pcm_wait(in->pcm, 50);
            if (wrc == 0) continue;
            if (wrc < 0) {
                int rrc = g_alsa.pcm_recover(in->pcm, wrc, 1);
                if (rrc < 0) {
                    if (rrc == -ENODEV) break;
                    usleep(10000);
                    continue;
                }
                atomic_fetch_add(&in->overruns, 1);
                g_alsa.pcm_start(in->pcm);
                continue;
            }
        } else if (state == SND_PCM_STATE_PREPARED) {
            g_alsa.pcm_start(in->pcm);
        } else if (state == SND_PCM_STATE_XRUN || state == SND_PCM_STATE_SUSPENDED) {
            int rrc = g_alsa.pcm_recover(in->pcm, state == SND_PCM_STATE_XRUN ? -EPIPE : -ESTRPIPE, 1);
            if (rrc < 0) {
                if (rrc == -ENODEV) break;
                usleep(10000);
                continue;
            }
            atomic_fetch_add(&in->overruns, 1);
            g_alsa.pcm_start(in->pcm);
            continue;
        } else if (state == SND_PCM_STATE_DISCONNECTED) {
            break;
        }

        if (!atomic_load(&in->running)) break;

        snd_pcm_sframes_t rc = g_alsa.pcm_readi(in->pcm, hw_buf, in->hw_period_frames);
        if (rc < 0) {
            if (rc == -EAGAIN) continue;
            int rrc = g_alsa.pcm_recover(in->pcm, (int)rc, 1);
            if (rrc < 0) {
                if (rrc == -ENODEV) break;
                usleep(10000);
                continue;
            }
            if (rc == -EPIPE) atomic_fetch_add(&in->overruns, 1);
            g_alsa.pcm_start(in->pcm);
            continue;
        }
        if (rc == 0) continue;

        uint64_t work_start_ns = monotonic_ns();
        if (prev_cb_ns != 0) {
            uint64_t gap_us = (work_start_ns - prev_cb_ns) / 1000ULL;
            uint64_t prev_max = atomic_load(&in->max_gap_us);
            if (gap_us > prev_max) atomic_store(&in->max_gap_us, gap_us);
        }
        prev_cb_ns = work_start_ns;
        atomic_store(&in->last_cb_ns, work_start_ns);
        atomic_fetch_add(&in->callbacks, 1);

        snd_pcm_sframes_t delay_f = 0;
        if (g_alsa.pcm_delay(in->pcm, &delay_f) < 0 || delay_f < 0) {
            delay_f = (snd_pcm_sframes_t)rc;
        }
        atomic_store(&in->hw_delay_frames, (int32_t)delay_f);
        uint64_t chunk_adc_start_ns = work_start_ns;
        uint64_t span_ns = (uint64_t)(delay_f + rc) * 1000000000ULL / (uint64_t)in->hw_rate;
        if (chunk_adc_start_ns > span_ns) chunk_adc_start_ns -= span_ns;

        /* Snapshot exact playback far_seq at the instant capture arrived. */
        uint64_t far_seq = 0;
        pthread_mutex_lock(&in->link_lock);
        if (in->linked_out) {
            far_seq = atomic_load(&in->linked_out->far_seq);
        }
        pthread_mutex_unlock(&in->link_lock);

        int app_n = downsample_input(in, hw_buf, (int)rc, app_buf, max_app_frames);
        if (app_n > 0) {
            const int ch = in->app_channels;
            pthread_mutex_lock(&in->cap_lock);
            int avail = in->cap_frames_cap - in->cap_len;
            if (app_n > avail) {
                /* Drop oldest frames to keep capture live and bounded. */
                int drop = app_n - avail;
                if (drop > in->cap_len) drop = in->cap_len;
                in->cap_r = (in->cap_r + drop) % in->cap_frames_cap;
                in->cap_len -= drop;
                atomic_fetch_add(&in->ring_drops, 1);
                in->cap_head_adc_ns += (uint64_t)drop * 1000000000ULL / (uint64_t)in->app_rate;
            }
            if (in->cap_len == 0) {
                in->cap_head_adc_ns = chunk_adc_start_ns;
            }
            int first = in->cap_frames_cap - in->cap_w;
            if (first > app_n) first = app_n;
            memcpy(in->cap_ring + (size_t)in->cap_w * (size_t)ch,
                   app_buf, (size_t)(first * ch) * sizeof(int16_t));
            if (app_n > first) {
                int rem = app_n - first;
                memcpy(in->cap_ring,
                       app_buf + (size_t)first * (size_t)ch,
                       (size_t)(rem * ch) * sizeof(int16_t));
            }
            in->cap_w = (in->cap_w + app_n) % in->cap_frames_cap;
            in->cap_len += app_n;
            in->cap_tail_far_seq = far_seq;
            in->cap_tail_captured_ns = work_start_ns;
            pthread_cond_signal(&in->cap_cond);
            pthread_mutex_unlock(&in->cap_lock);
        }

        uint64_t work_us = (monotonic_ns() - work_start_ns) / 1000ULL;
        uint64_t prev_w = atomic_load(&in->max_work_us);
        if (work_us > prev_w) atomic_store(&in->max_work_us, work_us);
    }

    atomic_store(&in->active, 0);
    pthread_mutex_lock(&in->cap_lock);
    pthread_cond_broadcast(&in->cap_cond);
    pthread_mutex_unlock(&in->cap_lock);
    free(hw_buf);
    free(app_buf);
    return NULL;
}

audio_io_in_t *audio_io_in_open(
    const char *device,
    int app_rate,
    int hw_rate_hint,
    int channels,
    int period_ms,
    int buffer_ms,
    audio_io_out_t *linked_out,
    char *err_buf,
    int err_len
) {
    if (!device || !device[0] || app_rate <= 0 || (channels != 1 && channels != 2)) {
        if (err_buf && err_len > 0) snprintf(err_buf, (size_t)err_len, "invalid capture parameters");
        return NULL;
    }
    if (period_ms < 5) period_ms = 20;
    if (buffer_ms < period_ms * 2) buffer_ms = period_ms * 4;
    if (load_alsa(err_buf, err_len) != 0) return NULL;

    int desired_rate = (hw_rate_hint > 0) ? hw_rate_hint : app_rate;
    int fallback_rate = (desired_rate == 48000) ? app_rate : 48000;

    void *pcm = NULL;
    int hw_rate = 0, hw_ch = 0;
    snd_pcm_uframes_t got_period = 0, got_buffer = 0;

    int rc = g_alsa.pcm_open(&pcm, device, SND_PCM_STREAM_CAPTURE, 0);
    if (rc == 0) {
        rc = configure_alsa_pcm(pcm, 1, desired_rate, fallback_rate, channels,
                                period_ms, buffer_ms,
                                &hw_rate, &hw_ch, &got_period, &got_buffer,
                                err_buf, err_len);
        if (rc < 0) {
            g_alsa.pcm_close(pcm);
            pcm = NULL;
        }
    } else if (err_buf && err_len > 0) {
        snprintf(err_buf, (size_t)err_len, "snd_pcm_open(%s) failed (%d): %s",
                 device, rc, g_alsa.strerror(rc));
    }

    if (!pcm && strncmp(device, "hw:", 3) == 0) {
        char plug_dev[128];
        snprintf(plug_dev, sizeof(plug_dev), "plug%s", device);
        rc = g_alsa.pcm_open(&pcm, plug_dev, SND_PCM_STREAM_CAPTURE, 0);
        if (rc == 0) {
            rc = configure_alsa_pcm(pcm, 1, desired_rate, 48000, channels,
                                    period_ms, buffer_ms,
                                    &hw_rate, &hw_ch, &got_period, &got_buffer,
                                    err_buf, err_len);
            if (rc < 0) {
                g_alsa.pcm_close(pcm);
                pcm = NULL;
            }
        }
    }
    if (!pcm) return NULL;

    audio_io_in_t *in = (audio_io_in_t *)calloc(1, sizeof(*in));
    if (!in) {
        g_alsa.pcm_close(pcm);
        return NULL;
    }

    in->pcm = pcm;
    in->app_rate = app_rate;
    in->hw_rate = hw_rate;
    in->hw_channels = hw_ch;
    in->app_channels = channels;
    in->hw_period_frames = got_period;
    in->hw_buffer_frames = got_buffer;
    in->linked_out = linked_out;

    in->cap_frames_cap = app_rate * 2; /* 2.0s app-rate ring */
    in->cap_ring = (int16_t *)calloc((size_t)(in->cap_frames_cap * channels), sizeof(int16_t));
    if (!in->cap_ring) {
        g_alsa.pcm_close(pcm);
        free(in);
        return NULL;
    }

    pthread_mutex_init(&in->link_lock, NULL);
    pthread_mutex_init(&in->cap_lock, NULL);
    pthread_condattr_t cattr;
    pthread_condattr_init(&cattr);
    pthread_condattr_setclock(&cattr, CLOCK_MONOTONIC);
    pthread_cond_init(&in->cap_cond, &cattr);
    pthread_condattr_destroy(&cattr);

    decim3_init(&in->decim3, channels);
    atomic_init(&in->running, 1);
    atomic_init(&in->active, 1);
    atomic_init(&in->hw_delay_frames, (int32_t)got_period);
    atomic_init(&in->callbacks, 0);
    atomic_init(&in->overruns, 0);
    atomic_init(&in->ring_drops, 0);
    atomic_init(&in->last_cb_ns, 0);
    atomic_init(&in->max_gap_us, 0);
    atomic_init(&in->max_work_us, 0);

    if (pthread_create(&in->thread, NULL, in_thread_fn, in) != 0) {
        if (err_buf && err_len > 0) snprintf(err_buf, (size_t)err_len, "pthread_create(in) failed");
        atomic_store(&in->running, 0);
        atomic_store(&in->active, 0);
        pthread_cond_destroy(&in->cap_cond);
        pthread_mutex_destroy(&in->cap_lock);
        pthread_mutex_destroy(&in->link_lock);
        free(in->cap_ring);
        g_alsa.pcm_close(pcm);
        free(in);
        return NULL;
    }
    in->thread_started = 1;
    return in;
}

void audio_io_in_set_linked_out(audio_io_in_t *in, audio_io_out_t *linked_out) {
    if (!in) return;
    pthread_mutex_lock(&in->link_lock);
    in->linked_out = linked_out;
    pthread_mutex_unlock(&in->link_lock);
}

void audio_io_in_clear(audio_io_in_t *in) {
    if (!in) return;
    pthread_mutex_lock(&in->cap_lock);
    in->cap_r = 0;
    in->cap_w = 0;
    in->cap_len = 0;
    pthread_mutex_unlock(&in->cap_lock);
}

int audio_io_in_read(
    audio_io_in_t *in,
    int16_t *pcm_out,
    int req_frames,
    int timeout_ms,
    audio_io_in_meta_t *meta
) {
    if (!in || !pcm_out || req_frames <= 0) return -1;
    const int ch = in->app_channels;

    struct timespec deadline;
    clock_gettime(CLOCK_MONOTONIC, &deadline);
    uint64_t add_ns = (uint64_t)(timeout_ms > 0 ? timeout_ms : 1) * 1000000ULL;
    uint64_t total_ns = (uint64_t)deadline.tv_nsec + add_ns;
    deadline.tv_sec += (time_t)(total_ns / 1000000000ULL);
    deadline.tv_nsec = (long)(total_ns % 1000000000ULL);

    pthread_mutex_lock(&in->cap_lock);
    while (in->cap_len < req_frames && atomic_load(&in->running) && atomic_load(&in->active)) {
        int wrc = pthread_cond_timedwait(&in->cap_cond, &in->cap_lock, &deadline);
        if (wrc == ETIMEDOUT) break;
    }
    if (in->cap_len < req_frames) {
        int alive = atomic_load(&in->running) && atomic_load(&in->active);
        pthread_mutex_unlock(&in->cap_lock);
        return alive ? 0 : -1;
    }

    int first = in->cap_frames_cap - in->cap_r;
    if (first > req_frames) first = req_frames;
    memcpy(pcm_out, in->cap_ring + (size_t)in->cap_r * (size_t)ch,
           (size_t)(first * ch) * sizeof(int16_t));
    if (req_frames > first) {
        int rem = req_frames - first;
        memcpy(pcm_out + (size_t)first * (size_t)ch, in->cap_ring,
               (size_t)(rem * ch) * sizeof(int16_t));
    }
    uint64_t head_adc_ns = in->cap_head_adc_ns;
    in->cap_r = (in->cap_r + req_frames) % in->cap_frames_cap;
    in->cap_len -= req_frames;
    in->cap_head_adc_ns = head_adc_ns + (uint64_t)req_frames * 1000000000ULL / (uint64_t)in->app_rate;
    in->cap_read_seq++;

    if (meta) {
        uint64_t pop_far_seq = in->cap_tail_far_seq;
        if (in->cap_len > 0) {
            int out_chunk = in->app_rate / 50; /* default 20ms */
            pthread_mutex_lock(&in->link_lock);
            if (in->linked_out && in->linked_out->chunk_samples > 0) {
                out_chunk = in->linked_out->chunk_samples;
            }
            pthread_mutex_unlock(&in->link_lock);
            uint64_t ahead_chunks = (uint64_t)(in->cap_len / out_chunk);
            pop_far_seq = (pop_far_seq > ahead_chunks) ? (pop_far_seq - ahead_chunks) : 0;
        }
        meta->far_seq = pop_far_seq;
        meta->adc_start_ns = head_adc_ns;
        meta->captured_ns = in->cap_tail_captured_ns;
        meta->overruns = atomic_load(&in->overruns) + atomic_load(&in->ring_drops);
        meta->seq = in->cap_read_seq;
    }
    pthread_mutex_unlock(&in->cap_lock);
    return req_frames;
}

void audio_io_in_get_stats(audio_io_in_t *in, audio_io_in_stats_t *st) {
    if (!in || !st) return;
    memset(st, 0, sizeof(*st));
    st->hw_rate = in->hw_rate;
    st->hw_channels = in->hw_channels;
    st->period_frames = (int32_t)in->hw_period_frames;
    st->buffer_frames = (int32_t)in->hw_buffer_frames;
    st->hw_delay_frames = atomic_load(&in->hw_delay_frames);
    pthread_mutex_lock(&in->cap_lock);
    st->queued_frames = in->cap_len;
    pthread_mutex_unlock(&in->cap_lock);
    st->callbacks = atomic_load(&in->callbacks);
    st->overruns = atomic_load(&in->overruns);
    st->ring_drops = atomic_load(&in->ring_drops);
    st->last_cb_ns = atomic_load(&in->last_cb_ns);
    st->max_gap_ms = (double)atomic_load(&in->max_gap_us) / 1000.0;
    st->max_work_ms = (double)atomic_load(&in->max_work_us) / 1000.0;
    st->active = atomic_load(&in->active);
}

void audio_io_in_close(audio_io_in_t *in) {
    if (!in) return;
    atomic_store(&in->running, 0);
    pthread_mutex_lock(&in->cap_lock);
    pthread_cond_broadcast(&in->cap_cond);
    pthread_mutex_unlock(&in->cap_lock);
    if (in->thread_started) {
        pthread_join(in->thread, NULL);
        in->thread_started = 0;
    }
    if (in->pcm) {
        g_alsa.pcm_drop(in->pcm);
        g_alsa.pcm_close(in->pcm);
        in->pcm = NULL;
    }
    pthread_cond_destroy(&in->cap_cond);
    pthread_mutex_destroy(&in->cap_lock);
    pthread_mutex_destroy(&in->link_lock);
    free(in->cap_ring);
    free(in);
}

#else /* non-Linux stub so DSP symbols compile and test on macOS */

int audio_io_alsa_available(void) { return 0; }

#endif /* __linux__ */
