/**
 * Passive PCM tap + spectrum analyser for the terminal visualizer, and the
 * error reports of the pipelines it is attached to.
 *
 * Copyright (C) 2026 AirPlayPresence contributors
 * SPDX-License-Identifier: GPL-3.0-or-later
 */

#include "audio_tap.h"

#include <gst/audio/audio.h>
#include <gst/gst.h>

#include <algorithm>
#include <atomic>
#include <cmath>
#include <complex>
#include <stdexcept>
#include <thread>

namespace {

constexpr size_t kRingFrames = 1u << 18;  // ~5.9 s at 44.1 kHz
constexpr size_t kFft = 2048;
// Bass bands are narrower than a kFft bin, so they are read from the same FFT
// run over a 4x longer window averaged down 4:1 (all of it is below 400 Hz).
constexpr size_t kBassDecimation = 4;
constexpr size_t kWindowFrames = kFft * kBassDecimation;
constexpr double kCrossoverHz = 400.0;
constexpr double kLowHz = 50.0;
constexpr double kHighHz = 12000.0;
constexpr double kTilt = 0.3;             // lifts treble: music falls off with frequency
constexpr double kPi = 3.14159265358979323846;
constexpr auto kStaleAfter = std::chrono::milliseconds(300);
constexpr int64_t kMaxLeadNs = 3'000'000'000;

/** Hann window and twiddle factors for one FFT size. */
struct Plan {
    explicit Plan(size_t size) : n(size), window(size), twiddle(size / 2) {
        for (size_t i = 0; i < n; ++i) {
            const double turn = 2.0 * kPi * static_cast<double>(i) / static_cast<double>(n);
            window[i] = static_cast<float>(0.5 - 0.5 * std::cos(turn));
            if (i < n / 2) {
                twiddle[i] = {static_cast<float>(std::cos(turn)), static_cast<float>(-std::sin(turn))};
            }
        }
    }
    size_t n;
    std::vector<float> window;
    std::vector<std::complex<float>> twiddle;
};

/** Iterative in-place radix-2 FFT; the plan size must be a power of two. */
void fft(const Plan &plan, std::vector<std::complex<float>> &a) {
    const size_t n = plan.n;
    for (size_t i = 1, j = 0; i < n; ++i) {
        size_t bit = n >> 1;
        for (; j & bit; bit >>= 1) {
            j ^= bit;
        }
        j ^= bit;
        if (i < j) {
            std::swap(a[i], a[j]);
        }
    }
    for (size_t len = 2; len <= n; len <<= 1) {
        const size_t half = len / 2;
        const size_t step = n / len;
        for (size_t start = 0; start < n; start += len) {
            for (size_t k = 0; k < half; ++k) {
                // spelled out: std::complex's operator* adds NaN handling per call
                const std::complex<float> w = plan.twiddle[k * step];
                const std::complex<float> x = a[start + k + half];
                const std::complex<float> odd{x.real() * w.real() - x.imag() * w.imag(),
                                              x.real() * w.imag() + x.imag() * w.real()};
                const std::complex<float> even = a[start + k];
                a[start + k] = even + odd;
                a[start + k + half] = even - odd;
            }
        }
    }
}

struct PowerSpectrum {
    std::vector<float> left;
    std::vector<float> right;
    double bin_hz = 1.0;
};

/** Hann-windowed power spectrum of the newest kFft frames; both channels in one FFT. */
PowerSpectrum analyse(const std::vector<float> &stereo, double rate) {
    static const Plan plan(kFft);
    const size_t n = plan.n;
    const size_t frames = stereo.size() / 2;
    const size_t offset = frames - n;
    std::vector<std::complex<float>> buf(n);
    for (size_t i = 0; i < n; ++i) {
        const float w = plan.window[i];
        buf[i] = {stereo[2 * (offset + i)] * w, stereo[2 * (offset + i) + 1] * w};
    }
    fft(plan, buf);
    PowerSpectrum out;
    out.bin_hz = rate / static_cast<double>(n);
    out.left.assign(n / 2, 0.0f);
    out.right.assign(n / 2, 0.0f);
    const float scale = 2.0f / static_cast<float>(n);  // 1.0 = full-scale sine (Hann gain 1/2)
    for (size_t k = 1; k < n / 2; ++k) {
        // left was packed as the real part, right as the imaginary part
        const std::complex<float> a = buf[k];
        const std::complex<float> b = std::conj(buf[n - k]);
        out.left[k] = std::norm((a + b) * scale);
        out.right[k] = std::norm((a - b) * scale);
    }
    return out;
}

/**
 * RMS level of [lo, hi) Hz. Integrating power over the exact band (fractions of
 * bins included) makes the result independent of the FFT resolution, so there is
 * no step where the bass window hands over to the treble one.
 */
float band_level(const std::vector<float> &power, double bin_hz, double lo, double hi) {
    // bin k covers [k - 1/2, k + 1/2)
    const double from = lo / bin_hz + 0.5;
    const double to = std::min(hi / bin_hz + 0.5, static_cast<double>(power.size()));
    double sum = 0.0;
    for (auto k = static_cast<size_t>(from); static_cast<double>(k) < to; ++k) {
        const double edge = static_cast<double>(k);
        sum += power[k] * (std::min(to, edge + 1.0) - std::max(from, edge));
    }
    return static_cast<float>(std::sqrt(sum));
}

// Latency GStreamer configured on the pipeline that is currently playing.
std::atomic<int64_t> g_latency_ns{0};

/** How far in the future this buffer becomes audible, in nanoseconds. */
int64_t buffer_lead_ns(GstElement *element, GstBuffer *buffer) {
    int64_t lead = g_latency_ns.load(std::memory_order_relaxed);
    // Without audio sync UxPlay pushes untimed buffers: they play on arrival.
    if (GST_BUFFER_PTS_IS_VALID(buffer)) {
        if (GstClock *clock = gst_element_get_clock(element)) {
            const auto now = static_cast<int64_t>(gst_clock_get_time(clock));
            const auto base = static_cast<int64_t>(gst_element_get_base_time(element));
            lead += base + static_cast<int64_t>(GST_BUFFER_PTS(buffer)) - now;
            gst_object_unref(clock);
        }
    }
    return std::clamp<int64_t>(lead, 0, kMaxLeadNs);
}

/** Convert any interleaved GStreamer format to stereo float and hand it to the tap. */
void tap_buffer(GstPad *pad, GstBuffer *buffer) {
    GstCaps *caps = gst_pad_get_current_caps(pad);
    if (!caps) {
        return;
    }
    GstAudioInfo info;
    const gboolean parsed = gst_audio_info_from_caps(&info, caps);
    gst_caps_unref(caps);
    if (!parsed || GST_AUDIO_INFO_LAYOUT(&info) != GST_AUDIO_LAYOUT_INTERLEAVED) {
        return;
    }
    const int channels = GST_AUDIO_INFO_CHANNELS(&info);
    const GstAudioFormatInfo *finfo = info.finfo;
    const bool as_double = finfo->unpack_format == GST_AUDIO_FORMAT_F64;
    if (channels < 1 || (!as_double && finfo->unpack_format != GST_AUDIO_FORMAT_S32)) {
        return;
    }
    GstMapInfo map;
    if (!gst_buffer_map(buffer, &map, GST_MAP_READ)) {
        return;
    }
    const size_t frames = map.size / static_cast<size_t>(GST_AUDIO_INFO_BPF(&info));
    const size_t samples = frames * static_cast<size_t>(channels);
    std::vector<float> stereo(frames * 2);
    const auto fold = [&](const auto &unpacked, double scale) {
        const size_t right = channels > 1 ? 1 : 0;
        for (size_t i = 0; i < frames; ++i) {
            const size_t at = i * static_cast<size_t>(channels);
            stereo[2 * i] = static_cast<float>(static_cast<double>(unpacked[at]) * scale);
            stereo[2 * i + 1] = static_cast<float>(static_cast<double>(unpacked[at + right]) * scale);
        }
    };
    if (as_double) {
        std::vector<double> unpacked(samples);
        finfo->unpack_func(finfo, GST_AUDIO_PACK_FLAG_NONE, unpacked.data(), map.data, static_cast<gint>(samples));
        fold(unpacked, 1.0);
    } else {
        std::vector<int32_t> unpacked(samples);
        finfo->unpack_func(finfo, GST_AUDIO_PACK_FLAG_NONE, unpacked.data(), map.data, static_cast<gint>(samples));
        fold(unpacked, 1.0 / 2147483648.0);
    }
    gst_buffer_unmap(buffer, &map);

    GstElement *element = gst_pad_get_parent_element(pad);
    if (!element) {
        return;
    }
    const auto lead = std::chrono::nanoseconds(buffer_lead_ns(element, buffer));
    gst_object_unref(element);
    AudioTap::instance().ingest(
        stereo.data(), frames, GST_AUDIO_INFO_RATE(&info), AudioTap::SteadyClock::now() + lead);
}

GstPadProbeReturn on_probe(GstPad *pad, GstPadProbeInfo *info, gpointer /*data*/) {
    // A visualizer must never be able to take playback down with it.
    try {
        if (GST_PAD_PROBE_INFO_TYPE(info) & GST_PAD_PROBE_TYPE_BUFFER) {
            tap_buffer(pad, GST_PAD_PROBE_INFO_BUFFER(info));
        } else if (GST_PAD_PROBE_INFO_TYPE(info) & GST_PAD_PROBE_TYPE_EVENT_UPSTREAM) {
            GstEvent *event = GST_PAD_PROBE_INFO_EVENT(info);
            if (GST_EVENT_TYPE(event) == GST_EVENT_LATENCY) {
                GstClockTime latency = 0;
                gst_event_parse_latency(event, &latency);
                if (GST_CLOCK_TIME_IS_VALID(latency)) {
                    g_latency_ns.store(static_cast<int64_t>(latency), std::memory_order_relaxed);
                }
            }
        }
    } catch (...) {
    }
    return GST_PAD_PROBE_OK;
}

/**
 * Runs on whichever thread posts the message, often a streaming thread that a
 * state change is about to join: it may only take note, never log or restart.
 */
GstBusSyncReply on_bus_message(GstBus * /*bus*/, GstMessage *message, gpointer /*data*/) {
    if (GST_MESSAGE_TYPE(message) == GST_MESSAGE_ERROR) {
        GError *error = nullptr;
        gchar *debug = nullptr;
        gst_message_parse_error(message, &error, &debug);
        try {
            std::string text = std::string(GST_MESSAGE_SRC_NAME(message)) + ": " +
                               (error ? error->message : "unknown error");
            if (debug && *debug) {
                text += std::string(" (") + debug + ")";
            }
            std::replace(text.begin(), text.end(), '\n', ' ');
            PipelineErrors::instance().record(std::move(text));
        } catch (...) {
        }
        g_clear_error(&error);
        g_free(debug);
    }
    gst_message_unref(message);  // GST_BUS_DROP leaves this to the handler
    return GST_BUS_DROP;
}

}  // namespace

AudioTap::AudioTap() : ring_(kRingFrames * 2, 0.0f) {}

AudioTap &AudioTap::instance() {
    // Leaked on purpose: a streaming thread may outlive static destruction.
    static AudioTap *tap = new AudioTap();
    return *tap;
}

void AudioTap::ingest(const float *stereo, size_t frames, int rate, SteadyClock::time_point audible_at) {
    if (!stereo || frames == 0 || rate <= 0) {
        return;
    }
    std::lock_guard<std::mutex> lock(mutex_);
    if (rate != rate_) {
        std::fill(ring_.begin(), ring_.end(), 0.0f);
        rate_ = rate;
    }
    anchor_frame_ = total_;
    anchor_time_ = audible_at;
    for (size_t i = 0; i < frames; ++i) {
        const size_t slot = static_cast<size_t>((total_ + i) % kRingFrames) * 2;
        ring_[slot] = stereo[2 * i];
        ring_[slot + 1] = stereo[2 * i + 1];
    }
    total_ += frames;
}

bool AudioTap::spectrum(int bands, std::vector<float> &left, std::vector<float> &right) {
    std::vector<float> window(kWindowFrames * 2, 0.0f);
    int rate = 0;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (total_ == 0 || rate_ <= 0) {
            return false;
        }
        rate = rate_;
        const double elapsed = std::chrono::duration<double>(SteadyClock::now() - anchor_time_).count();
        const double head = static_cast<double>(anchor_frame_) + elapsed * rate;
        const double stale = std::chrono::duration<double>(kStaleAfter).count() * rate;
        if (head > static_cast<double>(total_) + stale) {
            return false;
        }
        const auto end = static_cast<int64_t>(std::min(head, static_cast<double>(total_)));
        const auto oldest = total_ > kRingFrames ? static_cast<int64_t>(total_ - kRingFrames) : int64_t{0};
        for (size_t i = 0; i < kWindowFrames; ++i) {
            const int64_t frame = end - static_cast<int64_t>(kWindowFrames) + static_cast<int64_t>(i);
            if (frame >= oldest) {
                const size_t slot = static_cast<size_t>(static_cast<uint64_t>(frame) % kRingFrames) * 2;
                window[2 * i] = ring_[slot];
                window[2 * i + 1] = ring_[slot + 1];
            }
        }
    }

    std::vector<float> decimated(kFft * 2, 0.0f);
    for (size_t i = 0; i < kWindowFrames; ++i) {
        const size_t at = (i / kBassDecimation) * 2;
        decimated[at] += window[2 * i] / static_cast<float>(kBassDecimation);
        decimated[at + 1] += window[2 * i + 1] / static_cast<float>(kBassDecimation);
    }
    const PowerSpectrum bass = analyse(decimated, static_cast<double>(rate) / kBassDecimation);
    const PowerSpectrum treble = analyse(window, rate);
    const double high = std::min(kHighHz, rate * 0.45);
    const double ratio = std::pow(high / kLowHz, 1.0 / bands);
    left.resize(static_cast<size_t>(bands));
    right.resize(static_cast<size_t>(bands));
    double lo = kLowHz;
    for (int i = 0; i < bands; ++i) {
        const double hi = lo * ratio;
        const double centre = std::sqrt(lo * hi);
        const PowerSpectrum &src = centre < kCrossoverHz ? bass : treble;
        const auto tilt = static_cast<float>(std::pow(centre / 1000.0, kTilt));
        left[static_cast<size_t>(i)] = band_level(src.left, src.bin_hz, lo, hi) * tilt;
        right[static_cast<size_t>(i)] = band_level(src.right, src.bin_hz, lo, hi) * tilt;
        lo = hi;
    }
    return true;
}

PipelineErrors &PipelineErrors::instance() {
    static PipelineErrors *errors = new PipelineErrors();  // leaked like the tap
    return *errors;
}

void PipelineErrors::record(std::string text) {
    std::lock_guard<std::mutex> lock(mutex_);
    // One failure posts several errors, and the first one names the cause.
    if (text_.empty()) {
        text_ = std::move(text);
    }
    failed_.store(true);
}

std::string PipelineErrors::take() {
    std::lock_guard<std::mutex> lock(mutex_);
    std::string text;
    text.swap(text_);
    return text;
}

/**
 * Stand-in for gst_parse_launch() inside UxPlay's audio_renderer.c (renamed by
 * a compile definition in CMakeLists.txt, so the submodule stays unmodified).
 * Builds the very same pipeline, then watches the audio entering the volume
 * element: before it, so the bars do not shrink when the phone volume does.
 * Its bus gets a reader too: "level" alone posts ten messages a second, which
 * would otherwise queue up for as long as audio plays.
 */
extern "C" GstElement *airplay_tap_parse_launch(const gchar *description, GError **error) {
    GstElement *pipeline = gst_parse_launch(description, error);
    if (!pipeline || !GST_IS_BIN(pipeline)) {
        return pipeline;
    }
    if (GstElement *volume = gst_bin_get_by_name(GST_BIN(pipeline), "volume")) {
        if (GstPad *pad = gst_element_get_static_pad(volume, "sink")) {
            gst_pad_add_probe(
                pad,
                static_cast<GstPadProbeType>(GST_PAD_PROBE_TYPE_BUFFER | GST_PAD_PROBE_TYPE_EVENT_UPSTREAM),
                on_probe, nullptr, nullptr);
            gst_object_unref(pad);
        }
        gst_object_unref(volume);
    }
    if (GstBus *bus = gst_element_get_bus(pipeline)) {
        gst_bus_set_sync_handler(bus, on_bus_message, nullptr, nullptr);
        gst_object_unref(bus);
    }
    return pipeline;
}

std::pair<int, std::string> run_test_pipeline(const std::string &description, double seconds) {
    GError *error = nullptr;
    GstElement *pipeline = airplay_tap_parse_launch(description.c_str(), &error);
    if (error) {
        const std::string reason = error->message;
        g_clear_error(&error);
        if (pipeline) {
            gst_object_unref(pipeline);
        }
        throw std::invalid_argument(reason);
    }
    gst_element_set_state(pipeline, GST_STATE_PLAYING);
    std::this_thread::sleep_for(std::chrono::duration<double>(seconds));
    int pending = 0;
    GstBus *bus = gst_element_get_bus(pipeline);
    while (GstMessage *message = gst_bus_pop(bus)) {
        gst_message_unref(message);
        ++pending;
    }
    gst_object_unref(bus);
    gst_element_set_state(pipeline, GST_STATE_NULL);
    gst_object_unref(pipeline);
    PipelineErrors::instance().clear_failed();
    return {pending, PipelineErrors::instance().take()};
}
