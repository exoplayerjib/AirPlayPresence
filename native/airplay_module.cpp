/**
 * In-process C++ pybind11 wrapper around UxPlay's libairplay + GStreamer audio renderer.
 *
 * Copyright (C) 2026 AirPlayPresence contributors
 * SPDX-License-Identifier: GPL-3.0-or-later
 */

#include <pybind11/functional.h>
#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include <glib.h>
#ifdef __unix__
#include <glib-unix.h>
#endif

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <memory>
#include <mutex>
#include <random>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#include "dnssd.h"
#include "logger.h"
#include "raop.h"
#include "audio_activity.h"
#include "audio_renderer.h"
#include "audio_tap.h"

namespace py = pybind11;

namespace {

constexpr double kSampleRate = 44100.0;
constexpr double kDbLow = -30.0;
constexpr double kDbHigh = 0.0;
constexpr double kMaxAudioDelayMs = 1000.0;
constexpr int kMaxSpectrumBands = 512;
constexpr double kRendererRestartInterval = 5.0;

int64_t validate_audio_delay_ms_to_ns(double delay_ms) {
    if (!std::isfinite(delay_ms) || std::abs(delay_ms) > kMaxAudioDelayMs) {
        throw std::invalid_argument("audio_delay_ms must be between -1000 and 1000");
    }
    return static_cast<int64_t>(std::llround(delay_ms * 1'000'000.0));
}

double monotonic_seconds() {
    return std::chrono::duration<double>(std::chrono::steady_clock::now().time_since_epoch()).count();
}

/** Text that came over the network: it need not be UTF-8, and must not raise. */
py::str to_py_text(const std::string &text) {
    PyObject *decoded = PyUnicode_DecodeUTF8(text.data(), static_cast<Py_ssize_t>(text.size()), "replace");
    if (!decoded) {
        throw py::error_already_set();
    }
    return py::reinterpret_steal<py::str>(decoded);
}

std::string make_random_mac() {
    std::random_device rd;
    std::mt19937 gen(rd());
    std::uniform_int_distribution<int> dist(0, 255);
    char buf[18];
    int b0 = (dist(gen) & 0xfe) | 0x02;  // locally administered, unicast
    std::snprintf(buf, sizeof(buf), "%02x:%02x:%02x:%02x:%02x:%02x",
                  b0, dist(gen), dist(gen), dist(gen), dist(gen), dist(gen));
    return std::string(buf);
}

std::vector<char> parse_hw_addr_str(const std::string &mac) {
    std::vector<char> out;
    for (size_t i = 0; i + 1 < mac.size(); i += 3) {
        out.push_back(static_cast<char>(std::strtol(mac.substr(i, 2).c_str(), nullptr, 16)));
    }
    return out;
}

std::string format_hw_addr(const std::string &raw) {
    char buf[18];
    std::snprintf(buf, sizeof(buf), "%02x:%02x:%02x:%02x:%02x:%02x",
                  static_cast<unsigned char>(raw[0]),
                  static_cast<unsigned char>(raw[1]),
                  static_cast<unsigned char>(raw[2]),
                  static_cast<unsigned char>(raw[3]),
                  static_cast<unsigned char>(raw[4]),
                  static_cast<unsigned char>(raw[5]));
    return std::string(buf);
}

std::mutex g_gst_mutex;
bool g_gst_initialized = false;

bool ensure_gstreamer_init() {
    std::lock_guard<std::mutex> lock(g_gst_mutex);
    if (g_gst_initialized) {
        return true;
    }
    if (!gstreamer_init()) {
        return false;
    }
    g_gst_initialized = true;
    return true;
}

/** Current (left, right) band magnitudes, or None while nothing is sounding. */
py::object read_spectrum(int bands) {
    if (bands < 1 || bands > kMaxSpectrumBands) {
        throw std::invalid_argument("bands must be in range 1..512");
    }
    std::vector<float> left;
    std::vector<float> right;
    bool sounding = false;
    {
        py::gil_scoped_release release;
        sounding = AudioTap::instance().spectrum(bands, left, right);
    }
    if (!sounding) {
        return py::none();
    }
    return py::make_tuple(std::move(left), std::move(right));
}

/** Test hook: feed interleaved stereo S16 PCM whose last frame is sounding now. */
void feed_spectrum(const py::bytes &pcm, int rate) {
    const std::string raw = pcm;
    if (rate <= 0 || raw.size() % 4 != 0) {
        throw std::invalid_argument("expected interleaved stereo S16 PCM and a positive rate");
    }
    std::vector<int16_t> samples(raw.size() / 2);
    std::memcpy(samples.data(), raw.data(), raw.size());
    std::vector<float> stereo(samples.size());
    std::transform(samples.begin(), samples.end(), stereo.begin(),
                   [](int16_t v) { return static_cast<float>(v) / 32768.0f; });
    const size_t frames = stereo.size() / 2;
    const auto length = std::chrono::duration_cast<AudioTap::SteadyClock::duration>(
        std::chrono::duration<double>(static_cast<double>(frames) / rate));
    AudioTap::instance().ingest(stereo.data(), frames, rate, AudioTap::SteadyClock::now() - length);
}

/** Test hook: see run_test_pipeline(). */
std::pair<int, std::string> run_pipeline(const std::string &description, double seconds) {
    if (!ensure_gstreamer_init()) {
        throw std::runtime_error("failed to initialize GStreamer (required plugins missing?)");
    }
    return run_test_pipeline(description, seconds);
}

}  // namespace

class NativeAirPlayServer {
public:
    NativeAirPlayServer(
        std::string name,
        py::object port_obj = py::none(),
        py::object hw_addr_obj = py::none(),
        std::string audio_device = "autoaudiosink",
        std::string keyfile = "",
        bool nohold = true,
        bool audio_sync = true,
        double audio_delay_ms = 0.0
    )
        : name_(std::move(name)),
          audio_device_(audio_device.empty() ? "autoaudiosink" : std::move(audio_device)),
          keyfile_(std::move(keyfile)),
          nohold_(nohold),
          audio_sync_(audio_sync) {
        audio_delay_alac_ns_.store(validate_audio_delay_ms_to_ns(audio_delay_ms), std::memory_order_relaxed);
        if (!port_obj.is_none()) {
            int p = port_obj.cast<int>();
            if (p <= 0 || p > 65533) {
                throw std::invalid_argument("port must be in range 1..65533");
            }
            requested_port_ = static_cast<unsigned short>(p);
        } else {
            requested_port_ = 0;  // legacy / dynamic
        }
        if (!hw_addr_obj.is_none()) {
            std::string raw = hw_addr_obj.cast<py::bytes>();
            if (raw.size() != 6) {
                throw std::invalid_argument("hw_addr must be exactly 6 bytes");
            }
            mac_address_ = format_hw_addr(raw);
            hw_addr_.assign(raw.begin(), raw.end());
        } else {
            mac_address_ = make_random_mac();
            hw_addr_ = parse_hw_addr_str(mac_address_);
        }
    }

    ~NativeAirPlayServer() {
        stop_impl(/*called_from_dtor=*/true);
    }

    NativeAirPlayServer(const NativeAirPlayServer &) = delete;
    NativeAirPlayServer &operator=(const NativeAirPlayServer &) = delete;

    void set_callbacks(
        py::object on_metadata = py::none(),
        py::object on_cover_art = py::none(),
        py::object on_progress = py::none(),
        py::object on_playback_state = py::none(),
        py::object on_connection = py::none(),
        py::object on_log = py::none()
    ) {
        std::lock_guard<std::mutex> lock(cb_mutex_);
        on_metadata_ = on_metadata.is_none() ? py::object() : std::move(on_metadata);
        on_cover_art_ = on_cover_art.is_none() ? py::object() : std::move(on_cover_art);
        on_progress_ = on_progress.is_none() ? py::object() : std::move(on_progress);
        on_playback_state_ = on_playback_state.is_none() ? py::object() : std::move(on_playback_state);
        on_connection_ = on_connection.is_none() ? py::object() : std::move(on_connection);
        on_log_ = on_log.is_none() ? py::object() : std::move(on_log);
    }

    void start() {
        if (running_.load()) {
            return;
        }
        stopping_.store(false);
        open_connections_.store(0);
        remote_clock_offset_.store(0);
        monitor_progress_.store(true);
        rtptime_start_.store(0);
        rtptime_curr_.store(0);
        rtptime_end_.store(0);
        rtptime_prev_.store(0);
        current_volume_.store(-15.0);
        activity_ = AudioActivity();
        renderer_restarted_at_ = -HUGE_VAL;

        // Release the GIL while initializing GStreamer, RAOP, DNS-SD, and GLib loop
        std::string err;
        {
            py::gil_scoped_release release;
            err = start_native();
        }
        if (!err.empty()) {
            stop_impl(/*called_from_dtor=*/false);
            throw std::runtime_error(err);
        }
    }

    void stop() {
        stop_impl(/*called_from_dtor=*/false);
    }

    bool is_running() const {
        return running_.load();
    }

    int port() const {
        return static_cast<int>(effective_port_.load());
    }

    std::string name() const {
        return name_;
    }

    bool audio_sync() const {
        return audio_sync_;
    }

    double audio_delay_ms() const {
        return static_cast<double>(audio_delay_alac_ns_.load(std::memory_order_relaxed)) / 1'000'000.0;
    }

    void set_audio_delay_ms(double delay_ms) {
        audio_delay_alac_ns_.store(validate_audio_delay_ms_to_ns(delay_ms), std::memory_order_relaxed);
    }

    uint64_t remote_clock_offset() const {
        return remote_clock_offset_.load();
    }

private:
    struct LogLine {
        int level;
        std::string text;
    };

    /**
     * Held around every audio_renderer_* call, since libairplay makes them from
     * several threads. The renderer logs from inside those calls and a log
     * callback needs the GIL, so cb_render_log() only collects the lines and
     * they are passed on once the lock is released. That way nobody waits for
     * the GIL while holding this lock, whatever a GIL holder may be waiting for.
     */
    class RendererLock {
    public:
        explicit RendererLock(NativeAirPlayServer *self) : self_(self), lock_(self->renderer_mutex_) {}

        ~RendererLock() {
            std::vector<LogLine> lines;
            lines.swap(self_->render_log_);
            lock_.unlock();
            for (const LogLine &line : lines) {
                self_->emit_log(line.level, line.text);
            }
        }

        RendererLock(const RendererLock &) = delete;
        RendererLock &operator=(const RendererLock &) = delete;

    private:
        NativeAirPlayServer *self_;
        std::unique_lock<std::mutex> lock_;
    };

    std::string start_native() {
        if (!ensure_gstreamer_init()) {
            return "failed to initialize GStreamer (required plugins missing?)";
        }
        ntp_global_init();

        render_logger_ = logger_init();
        if (render_logger_) {
            logger_set_callback(render_logger_, &NativeAirPlayServer::cb_render_log, this);
            logger_set_level(render_logger_, LOGGER_INFO);
        }

        bool video_sync = false;
        std::string empty_rtp;
        {
            RendererLock lock(this);
            audio_renderer_init(
                render_logger_,
                audio_device_.c_str(),
                &audio_sync_,
                &video_sync,
                empty_rtp.c_str()
            );
        }
        audio_renderer_initialized_ = true;

        int dnssd_error = 0;
        dnssd_ = dnssd_init(
            name_.c_str(),
            static_cast<int>(name_.size()),
            hw_addr_.data(),
            static_cast<int>(hw_addr_.size()),
            0,
            &dnssd_error
        );
        if (!dnssd_ || dnssd_error != 0) {
            return "failed to initialize DNS-SD (error " + std::to_string(dnssd_error) + ")";
        }

        // Mirror UxPlay's default audio-capable AirPlay feature bits (no HLS, no h265)
        dnssd_set_airplay_features(dnssd_, 0, 0);   // AirPlay video off
        dnssd_set_airplay_features(dnssd_, 1, 1);   // photo
        dnssd_set_airplay_features(dnssd_, 2, 1);   // FairPlay DRM
        dnssd_set_airplay_features(dnssd_, 3, 0);
        dnssd_set_airplay_features(dnssd_, 4, 0);   // HLS off
        dnssd_set_airplay_features(dnssd_, 5, 1);
        dnssd_set_airplay_features(dnssd_, 6, 1);
        dnssd_set_airplay_features(dnssd_, 7, 1);
        dnssd_set_airplay_features(dnssd_, 8, 0);
        dnssd_set_airplay_features(dnssd_, 9, 1);   // audio supported
        dnssd_set_airplay_features(dnssd_, 10, 1);
        dnssd_set_airplay_features(dnssd_, 11, 1);  // audio redundancy
        dnssd_set_airplay_features(dnssd_, 12, 1);  // FairPlay secure auth
        dnssd_set_airplay_features(dnssd_, 13, 1);
        dnssd_set_airplay_features(dnssd_, 14, 1);
        dnssd_set_airplay_features(dnssd_, 15, 1);  // metadata: artwork
        dnssd_set_airplay_features(dnssd_, 16, 1);  // metadata: progress
        dnssd_set_airplay_features(dnssd_, 17, 1);  // metadata: DMAP text
        dnssd_set_airplay_features(dnssd_, 18, 1);
        dnssd_set_airplay_features(dnssd_, 19, 1);
        dnssd_set_airplay_features(dnssd_, 20, 1);
        dnssd_set_airplay_features(dnssd_, 21, 1);
        dnssd_set_airplay_features(dnssd_, 22, 1);
        dnssd_set_airplay_features(dnssd_, 23, 0);
        dnssd_set_airplay_features(dnssd_, 24, 0);
        dnssd_set_airplay_features(dnssd_, 25, 1);
        dnssd_set_airplay_features(dnssd_, 26, 0);
        dnssd_set_airplay_features(dnssd_, 27, 1);  // legacy pairing
        dnssd_set_airplay_features(dnssd_, 28, 1);
        dnssd_set_airplay_features(dnssd_, 29, 0);
        dnssd_set_airplay_features(dnssd_, 30, 1);  // RAOP support

        raop_callbacks_t cbs;
        std::memset(&cbs, 0, sizeof(cbs));
        cbs.cls = this;
        cbs.conn_init = &NativeAirPlayServer::cb_conn_init;
        cbs.conn_destroy = &NativeAirPlayServer::cb_conn_destroy;
        cbs.conn_reset = &NativeAirPlayServer::cb_conn_reset;
        cbs.conn_feedback = &NativeAirPlayServer::cb_conn_feedback;
        cbs.report_client_request = &NativeAirPlayServer::cb_report_client_request;
        cbs.audio_process = &NativeAirPlayServer::cb_audio_process;
        cbs.video_process = &NativeAirPlayServer::cb_video_process;
        cbs.video_flush = &NativeAirPlayServer::cb_video_flush;
        cbs.video_pause = &NativeAirPlayServer::cb_video_pause;
        cbs.video_resume = &NativeAirPlayServer::cb_video_resume;
        cbs.video_reset = &NativeAirPlayServer::cb_video_reset;
        cbs.video_set_codec_and_size = &NativeAirPlayServer::cb_video_set_codec_and_size;
        cbs.audio_flush = &NativeAirPlayServer::cb_audio_flush;
        cbs.audio_set_client_volume = &NativeAirPlayServer::cb_audio_set_client_volume;
        cbs.audio_set_volume = &NativeAirPlayServer::cb_audio_set_volume;
        cbs.audio_get_format = &NativeAirPlayServer::cb_audio_get_format;
        cbs.audio_set_metadata = &NativeAirPlayServer::cb_audio_set_metadata;
        cbs.audio_set_coverart = &NativeAirPlayServer::cb_audio_set_coverart;
        cbs.audio_stop_coverart_rendering = &NativeAirPlayServer::cb_audio_stop_coverart_rendering;
        cbs.audio_set_progress = &NativeAirPlayServer::cb_audio_set_progress;
        // Video is not advertised, but any client can still send these requests
        // and libairplay calls the handlers without checking that they exist.
        cbs.on_video_play = &NativeAirPlayServer::cb_on_video_play;
        cbs.on_video_scrub = &NativeAirPlayServer::cb_on_video_scrub;
        cbs.on_video_rate = &NativeAirPlayServer::cb_on_video_rate;
        cbs.on_video_stop = &NativeAirPlayServer::cb_on_video_stop;
        cbs.on_video_acquire_playback_info = &NativeAirPlayServer::cb_on_video_acquire_playback_info;
        cbs.on_video_playlist_remove = &NativeAirPlayServer::cb_on_video_playlist_remove;

        raop_ = raop_init(&cbs);
        if (!raop_) {
            return "failed to initialize raop";
        }
        raop_set_log_callback(raop_, &NativeAirPlayServer::cb_log, this);
        raop_set_log_level(raop_, LOGGER_INFO);

        if (raop_init2(raop_, nohold_ ? 1 : 0, mac_address_.c_str(), keyfile_.c_str())) {
            raop_destroy(raop_);
            raop_ = nullptr;
            return "failed to initialize raop (raop_init2)";
        }

        unsigned short tcp[2] = {0, 0};
        unsigned short udp[3] = {0, 0, 0};
        if (requested_port_ > 0) {
            // raop_set_tcp_ports maps tcp[0] -> mirror_data_lport, tcp[1] -> raop httpd port
            tcp[0] = static_cast<unsigned short>(requested_port_ + 1);
            tcp[1] = requested_port_;
            udp[0] = requested_port_;
            udp[1] = static_cast<unsigned short>(requested_port_ + 1);
            udp[2] = static_cast<unsigned short>(requested_port_ + 2);
        } else {
            // UxPlay legacy port set (bare -p)
            tcp[0] = 7100;
            tcp[1] = 7000;
            udp[0] = 6000;
            udp[1] = 6001;
            udp[2] = 7011;
        }
        raop_set_tcp_ports(raop_, tcp);
        raop_set_udp_ports(raop_, udp);

        unsigned short raop_port = raop_get_port(raop_);
        if (raop_start_httpd(raop_, &raop_port) != 1) {
            return "failed to start AirPlay httpd server";
        }
        raop_set_port(raop_, raop_port);
        effective_port_.store(raop_port);
        raop_set_dnssd(raop_, dnssd_);

        int reg_err = dnssd_register_raop(dnssd_, raop_port);
        if (reg_err != 0) {
            return "dnssd_register_raop failed (error " + std::to_string(reg_err) + ")";
        }
        reg_err = dnssd_register_airplay(dnssd_, raop_port);
        if (reg_err != 0) {
            return "dnssd_register_airplay failed (error " + std::to_string(reg_err) + ")";
        }
        dnssd_registered_ = true;

        // Dedicated GLib context & loop so we never interfere with any host loop
        glib_ctx_ = g_main_context_new();
        glib_loop_ = g_main_loop_new(glib_ctx_, FALSE);

        running_.store(true);
        loop_thread_ = std::thread([this]() { run_glib_loop(); });
        return "";
    }

    void run_glib_loop() {
        g_main_context_push_thread_default(glib_ctx_);

        // 1s progress timer (mirrors UxPlay's progress_callback for ALAC audio)
        GSource *prog_src = g_timeout_source_new_seconds(1);
        g_source_set_callback(prog_src, &NativeAirPlayServer::cb_progress_timer, this, nullptr);
        g_source_attach(prog_src, glib_ctx_);
        g_source_unref(prog_src);

#ifdef EXTERNAL_DNS_SD
        const int services[2] = {DNSSD_SERVICE_RAOP, DNSSD_SERVICE_AIRPLAY};
        for (int i = 0; i < 2 && dnssd_; ++i) {
            int fd = dnssd_get_service_fd(dnssd_, services[i]);
            if (fd >= 0) {
                GSource *src = g_unix_fd_source_new(
                    fd, static_cast<GIOCondition>(G_IO_IN | G_IO_HUP | G_IO_ERR)
                );
                auto *ctx = new DnssdWatchCtx{this, services[i]};
                g_source_set_callback(
                    src,
                    reinterpret_cast<GSourceFunc>(&NativeAirPlayServer::cb_dnssd_fd),
                    ctx,
                    [](gpointer p) { delete static_cast<DnssdWatchCtx *>(p); }
                );
                g_source_attach(src, glib_ctx_);
                g_source_unref(src);
            }
        }
#endif

        g_main_loop_run(glib_loop_);
        g_main_context_pop_thread_default(glib_ctx_);
    }

    void stop_impl(bool called_from_dtor) {
        bool already_stopping = stopping_.exchange(true);
        if (already_stopping && !running_.load() && !raop_ && !dnssd_ && !audio_renderer_initialized_) {
            return;
        }
        running_.store(false);

        auto teardown = [this]() {
            if (glib_loop_) {
                // Quit from inside the loop: a direct g_main_loop_quit() is lost
                // when stop() wins the race against the thread entering the loop,
                // and the join below would then wait forever.
                GSource *quit_src = g_idle_source_new();
                g_source_set_callback(
                    quit_src,
                    [](gpointer loop) -> gboolean {
                        g_main_loop_quit(static_cast<GMainLoop *>(loop));
                        return G_SOURCE_REMOVE;
                    },
                    glib_loop_, nullptr);
                g_source_attach(quit_src, glib_ctx_);
                g_source_unref(quit_src);
            }
            if (loop_thread_.joinable()) {
                loop_thread_.join();
            }
            if (glib_loop_) {
                g_main_loop_unref(glib_loop_);
                glib_loop_ = nullptr;
            }
            if (glib_ctx_) {
                g_main_context_unref(glib_ctx_);
                glib_ctx_ = nullptr;
            }
            if (dnssd_) {
                if (dnssd_registered_) {
                    dnssd_unregister_raop(dnssd_);
                    dnssd_unregister_airplay(dnssd_);
                    dnssd_registered_ = false;
                }
            }
            if (raop_) {
                raop_destroy(raop_);
                raop_ = nullptr;
            }
            if (dnssd_) {
                dnssd_destroy(dnssd_);
                dnssd_ = nullptr;
            }
            if (audio_renderer_initialized_) {
                RendererLock lock(this);
                stop_renderer();
                audio_renderer_destroy();
                audio_renderer_initialized_ = false;
            }
            if (render_logger_) {
                logger_destroy(render_logger_);
                render_logger_ = nullptr;
            }
            effective_port_.store(0);
        };

        if (!called_from_dtor && Py_IsInitialized()) {
            {
                py::gil_scoped_release release;
                teardown();
            }
            clear_callbacks();
        } else {
            teardown();
            if (Py_IsInitialized()) {
                py::gil_scoped_acquire gil;
                clear_callbacks();
            }
        }
    }

    void clear_callbacks() {
        std::lock_guard<std::mutex> lock(cb_mutex_);
        on_metadata_ = py::object();
        on_cover_art_ = py::object();
        on_progress_ = py::object();
        on_playback_state_ = py::object();
        on_connection_ = py::object();
        on_log_ = py::object();
    }

    template <typename Fn>
    void invoke_py(Fn &&fn) {
        if (stopping_.load() || !Py_IsInitialized()) {
            return;
        }
        try {
            py::gil_scoped_acquire gil;
            if (stopping_.load()) {
                return;
            }
            try {
                fn();
            } catch (const py::error_already_set &) {
                // Never let Python exceptions escape into C libairplay callbacks.
                // Caught in here, not below, where the GIL is already released.
            }
        } catch (...) {
            // Swallow unexpected C++ exceptions at C ABI boundary
        }
    }

    /** Stop the pipeline; a failure it had is over with it. Needs the renderer lock. */
    void stop_renderer() {
        audio_renderer_stop();
        PipelineErrors::instance().clear_failed();
    }

    /** Restart a pipeline that failed, but not in a tight loop. Needs the renderer lock. */
    void revive_renderer(unsigned char ct) {
        if (!PipelineErrors::instance().failed()) {
            return;
        }
        const double now = monotonic_seconds();
        if (now - renderer_restarted_at_ < kRendererRestartInterval) {
            return;
        }
        renderer_restarted_at_ = now;
        stop_renderer();
        audio_renderer_start(&ct);
    }

    /**
     * Update the activity and announce the state `fn` returns, as one step:
     * packets and the timer run on different threads, and a "paused" delivered
     * after the "playing" that followed it would stick. This mutex is held
     * while waiting for the GIL, so it must never be taken with the GIL held.
     */
    template <typename Fn>
    void update_activity(Fn &&fn) {
        std::lock_guard<std::mutex> lock(activity_mutex_);
        if (const char *state = fn(activity_, monotonic_seconds())) {
            emit_state(state);
        }
    }

    void announce_stopped() {
        update_activity([](AudioActivity &activity, double) {
            activity.stop();
            return "stopped";
        });
    }

    void emit_log(int level, const std::string &text) {
        invoke_py([&]() {
            py::object cb;
            {
                std::lock_guard<std::mutex> lock(cb_mutex_);
                cb = on_log_;
            }
            if (cb) {
                cb(level, to_py_text(text));
            }
        });
    }

    void emit_progress(uint32_t start, uint32_t curr, uint32_t end) {
        if (curr < start || curr > end || end <= start) {
            return;
        }
        double position = static_cast<double>(curr - start) / kSampleRate;
        double duration = static_cast<double>(end - start) / kSampleRate;
        invoke_py([&]() {
            py::object cb;
            {
                std::lock_guard<std::mutex> lock(cb_mutex_);
                cb = on_progress_;
            }
            if (cb) {
                cb(position, duration);
            }
        });
    }

    void emit_state(const char *state) {
        invoke_py([&]() {
            py::object cb;
            {
                std::lock_guard<std::mutex> lock(cb_mutex_);
                cb = on_playback_state_;
            }
            if (cb) {
                cb(std::string(state));
            }
        });
    }

    void emit_connection(bool connected, const std::string &client_name) {
        invoke_py([&]() {
            py::object cb;
            {
                std::lock_guard<std::mutex> lock(cb_mutex_);
                cb = on_connection_;
            }
            if (cb) {
                cb(connected, to_py_text(client_name));
            }
        });
    }

    struct DnssdWatchCtx {
        NativeAirPlayServer *self;
        int service;
    };

#ifdef EXTERNAL_DNS_SD
    static gboolean cb_dnssd_fd(gint /*fd*/, GIOCondition condition, gpointer data) {
        auto *ctx = static_cast<DnssdWatchCtx *>(data);
        if (!ctx || !ctx->self || ctx->self->stopping_.load() || !ctx->self->dnssd_) {
            return G_SOURCE_REMOVE;
        }
        if ((condition & (G_IO_HUP | G_IO_ERR | G_IO_NVAL)) ||
            dnssd_process_service(ctx->self->dnssd_, ctx->service) != 0) {
            return G_SOURCE_REMOVE;
        }
        return G_SOURCE_CONTINUE;
    }
#endif

    static gboolean cb_progress_timer(gpointer data) {
        auto *self = static_cast<NativeAirPlayServer *>(data);
        if (!self || self->stopping_.load()) {
            return G_SOURCE_REMOVE;
        }
        if (self->monitor_progress_.load()) {
            uint32_t start = self->rtptime_start_.load();
            uint32_t curr = self->rtptime_curr_.load();
            uint32_t end = self->rtptime_end_.load();
            uint32_t prev = self->rtptime_prev_.load();
            if ((start || end) && curr != prev) {
                self->emit_progress(start, curr, end);
                self->rtptime_prev_.store(curr);
            }
        }
        self->update_activity([](AudioActivity &activity, double now) { return activity.tick(now); });
        const std::string error = PipelineErrors::instance().take();
        if (!error.empty()) {
            self->emit_log(LOGGER_ERR, "GStreamer error (audio): " + error);
        }
        return G_SOURCE_CONTINUE;
    }

    static void cb_log(void *cls, int level, const char *msg) {
        auto *self = static_cast<NativeAirPlayServer *>(cls);
        if (!self || !msg) {
            return;
        }
        self->emit_log(level, msg);
    }

    /** Log callback of the renderer: see RendererLock. */
    static void cb_render_log(void *cls, int level, const char *msg) {
        auto *self = static_cast<NativeAirPlayServer *>(cls);
        if (!self || !msg) {
            return;
        }
        self->render_log_.push_back({level, msg});
    }

    static void cb_conn_init(void *cls) {
        auto *self = static_cast<NativeAirPlayServer *>(cls);
        if (!self) return;
        self->open_connections_.fetch_add(1);
        self->emit_connection(true, self->last_client_name_);
    }

    static void cb_conn_destroy(void *cls) {
        auto *self = static_cast<NativeAirPlayServer *>(cls);
        if (!self) return;
        int remaining = self->open_connections_.fetch_sub(1) - 1;
        if (remaining <= 0) {
            self->open_connections_.store(0);
            self->remote_clock_offset_.store(0);
            if (self->audio_renderer_initialized_) {
                RendererLock lock(self);
                self->stop_renderer();
            }
            self->announce_stopped();
            self->emit_connection(false, self->last_client_name_);
        }
    }

    static void cb_conn_feedback(void * /*cls*/) {}

    static void cb_conn_reset(void *cls, int /*reason*/) {
        auto *self = static_cast<NativeAirPlayServer *>(cls);
        if (!self) return;
        self->announce_stopped();
    }

    static void cb_report_client_request(void *cls, char * /*deviceid*/, char * /*model*/, char *name, bool *admit) {
        auto *self = static_cast<NativeAirPlayServer *>(cls);
        if (admit) {
            *admit = true;
        }
        if (self && name) {
            self->last_client_name_ = name;
        }
    }

    static void cb_audio_process(void *cls, raop_ntp_t * /*ntp*/, audio_decode_struct *data) {
        auto *self = static_cast<NativeAirPlayServer *>(cls);
        if (!self || !data || !self->audio_renderer_initialized_) {
            return;
        }
        uint64_t offset = self->remote_clock_offset_.load();
        if (offset == 0) {
            uint64_t local_time = data->ntp_time_local ? data->ntp_time_local : get_local_time();
            offset = local_time - data->ntp_time_remote;
            self->remote_clock_offset_.store(offset);
        }
        data->ntp_time_remote += offset;
        if (data->ct == 2) {
            // ALAC: track RTP timestamp for 1s progress timer
            self->rtptime_curr_.store(data->rtp_time);
            self->monitor_progress_.store(true);
            int64_t delay_ns = self->audio_delay_alac_ns_.load(std::memory_order_relaxed);
            if (delay_ns != 0) {
                int64_t adjusted = static_cast<int64_t>(data->ntp_time_remote) + delay_ns;
                if (adjusted > 0) {
                    data->ntp_time_remote = static_cast<uint64_t>(adjusted);
                }
            }
        } else if (data->ct == 4 || data->ct == 8) {
            // AAC (mirror mode): no progress timestamps available
            self->monitor_progress_.store(false);
        }
        {
            RendererLock lock(self);
            self->revive_renderer(data->ct);
            audio_renderer_render_buffer(data->data, &(data->data_len), &(data->seqnum), &(data->ntp_time_remote));
        }
        self->update_activity([self](AudioActivity &activity, double now) {
            // libairplay reports a disconnect before it joins the audio thread:
            // packets that still get through must not follow "stopped"
            return self->open_connections_.load() > 0 ? activity.packet(now) : nullptr;
        });
    }

    static void cb_video_process(void * /*cls*/, raop_ntp_t * /*ntp*/, video_decode_struct * /*data*/) {}

    static void cb_video_flush(void * /*cls*/) {}

    static void cb_video_pause(void * /*cls*/) {}

    static void cb_video_resume(void * /*cls*/) {}

    /** A stream ended or another device took over: whatever comes next has its own clock. */
    static void cb_video_reset(void *cls, reset_type_t /*reset_type*/) {
        auto *self = static_cast<NativeAirPlayServer *>(cls);
        if (!self) return;
        self->remote_clock_offset_.store(0);
    }

    static int cb_video_set_codec_and_size(
        void * /*cls*/,
        video_codec_t /*codec*/,
        unsigned short /*width_source*/,
        unsigned short /*height_source*/,
        unsigned short /*x_offset*/,
        unsigned short /*y_offset*/,
        unsigned short /*width*/,
        unsigned short /*height*/
    ) {
        return 0;
    }

    static void cb_on_video_play(void * /*cls*/, const char * /*location*/, const float /*start_position*/) {}

    static void cb_on_video_scrub(void * /*cls*/, const float /*position*/) {}

    static void cb_on_video_rate(void * /*cls*/, const float /*rate*/) {}

    static void cb_on_video_stop(void * /*cls*/) {}

    static void cb_on_video_acquire_playback_info(void * /*cls*/, playback_info_t *info) {
        if (!info) return;
        // libairplay passes uninitialised memory. A position of -1 means "nothing
        // is playing"; a duration of -1 would mean "finished" and hang up.
        *info = playback_info_t{};
        info->position = -1.0;
    }

    static float cb_on_video_playlist_remove(void * /*cls*/) {
        return 0.0f;
    }

    static void cb_audio_flush(void *cls) {
        auto *self = static_cast<NativeAirPlayServer *>(cls);
        if (!self) return;
        if (self->audio_renderer_initialized_) {
            RendererLock lock(self);
            audio_renderer_flush();
        }
        self->update_activity([](AudioActivity &activity, double now) {
            activity.flush(now);
            return "flushed";
        });
    }

    static double cb_audio_set_client_volume(void *cls) {
        auto *self = static_cast<NativeAirPlayServer *>(cls);
        return self ? self->current_volume_.load() : -15.0;
    }

    static void cb_audio_set_volume(void *cls, float volume) {
        auto *self = static_cast<NativeAirPlayServer *>(cls);
        if (!self || !self->audio_renderer_initialized_) {
            return;
        }
        double frac = 0.0;
        if (volume == -144.0f || volume <= -30.0f) {
            frac = 0.0;
            volume = std::max(volume, -30.0f);
        } else if (volume >= 0.0f) {
            frac = 1.0;
            volume = 0.0f;
        } else {
            frac = std::min(1.0, static_cast<double>((30.0f + volume) / 30.0f));
        }
        self->current_volume_.store(static_cast<double>(volume));
        double gst_vol = 0.0;
        if (frac > 0.0) {
            double db = kDbLow + (kDbHigh - kDbLow) * frac;
            gst_vol = std::pow(10.0, 0.05 * db);
        }
        RendererLock lock(self);
        audio_renderer_set_volume(gst_vol);
    }

    static void cb_audio_get_format(
        void *cls,
        unsigned char *ct,
        unsigned short * /*spf*/,
        bool * /*usingScreen*/,
        bool * /*isMedia*/,
        uint64_t * /*audioFormat*/
    ) {
        auto *self = static_cast<NativeAirPlayServer *>(cls);
        if (!self || !ct) return;
        // A device that was just replaced may have sent audio after
        // cb_video_reset(). By now its audio thread is gone for good.
        self->remote_clock_offset_.store(0);
        if (self->audio_renderer_initialized_) {
            RendererLock lock(self);
            audio_renderer_start(ct);
        }
    }

    static void cb_audio_set_metadata(void *cls, const void *buffer, int buflen) {
        auto *self = static_cast<NativeAirPlayServer *>(cls);
        if (!self || !buffer || buflen <= 0) {
            return;
        }
        const char *ptr = static_cast<const char *>(buffer);
        std::string copy(ptr, static_cast<size_t>(buflen));
        self->invoke_py([&]() {
            py::object cb;
            {
                std::lock_guard<std::mutex> lock(self->cb_mutex_);
                cb = self->on_metadata_;
            }
            if (cb) {
                cb(py::bytes(copy));
            }
        });
    }

    static void cb_audio_set_coverart(void *cls, const void *buffer, int buflen) {
        auto *self = static_cast<NativeAirPlayServer *>(cls);
        if (!self || !buffer || buflen <= 0) {
            return;
        }
        const char *ptr = static_cast<const char *>(buffer);
        std::string copy(ptr, static_cast<size_t>(buflen));
        self->invoke_py([&]() {
            py::object cb;
            {
                std::lock_guard<std::mutex> lock(self->cb_mutex_);
                cb = self->on_cover_art_;
            }
            if (cb) {
                cb(py::bytes(copy));
            }
        });
    }

    static void cb_audio_stop_coverart_rendering(void * /*cls*/) {}

    static void cb_audio_set_progress(void *cls, uint32_t *start, uint32_t *curr, uint32_t *end) {
        auto *self = static_cast<NativeAirPlayServer *>(cls);
        if (!self || !start || !curr || !end) {
            return;
        }
        self->rtptime_start_.store(*start);
        self->rtptime_curr_.store(*curr);
        self->rtptime_end_.store(*end);
        self->emit_progress(*start, *curr, *end);
    }

    std::string name_;
    std::string audio_device_;
    std::string keyfile_;
    bool nohold_ = true;
    bool audio_sync_ = true;
    std::atomic<int64_t> audio_delay_alac_ns_{0};
    unsigned short requested_port_ = 0;
    std::string mac_address_;
    std::vector<char> hw_addr_;
    std::string last_client_name_;

    logger_t *render_logger_ = nullptr;
    dnssd_t *dnssd_ = nullptr;
    raop_t *raop_ = nullptr;
    bool dnssd_registered_ = false;
    bool audio_renderer_initialized_ = false;

    GMainContext *glib_ctx_ = nullptr;
    GMainLoop *glib_loop_ = nullptr;
    std::thread loop_thread_;

    std::atomic<bool> running_{false};
    std::atomic<bool> stopping_{false};
    std::atomic<unsigned short> effective_port_{0};
    std::atomic<int> open_connections_{0};
    std::atomic<uint64_t> remote_clock_offset_{0};
    std::atomic<bool> monitor_progress_{true};
    std::atomic<uint32_t> rtptime_start_{0};
    std::atomic<uint32_t> rtptime_curr_{0};
    std::atomic<uint32_t> rtptime_end_{0};
    std::atomic<uint32_t> rtptime_prev_{0};
    std::atomic<double> current_volume_{-15.0};

    std::mutex renderer_mutex_;  // see RendererLock; also guards the two below
    std::vector<LogLine> render_log_;
    double renderer_restarted_at_ = -HUGE_VAL;

    std::mutex activity_mutex_;  // see update_activity()
    AudioActivity activity_;

    std::mutex cb_mutex_;
    py::object on_metadata_;
    py::object on_cover_art_;
    py::object on_progress_;
    py::object on_playback_state_;
    py::object on_connection_;
    py::object on_log_;
};

PYBIND11_MODULE(_airplay, m) {
    m.doc() = "In-process AirPlay audio receiver wrapping UxPlay libairplay + GStreamer.";

    m.def("spectrum", &read_spectrum, py::arg("bands"),
          "Per-channel (left, right) band magnitudes of the audio playing now, or None.");
    m.def("_feed_spectrum", &feed_spectrum, py::arg("pcm"), py::arg("rate"));
    m.def("_run_pipeline", &run_pipeline, py::arg("description"), py::arg("seconds"),
          py::call_guard<py::gil_scoped_release>());

    py::class_<AudioActivity>(m, "_AudioActivity")
        .def(py::init<>())
        .def("packet", &AudioActivity::packet, py::arg("now"))
        .def("flush", &AudioActivity::flush, py::arg("now"))
        .def("tick", &AudioActivity::tick, py::arg("now"))
        .def("stop", &AudioActivity::stop);

    py::class_<NativeAirPlayServer>(m, "NativeAirPlayServer")
        .def(
            py::init<std::string, py::object, py::object, std::string, std::string, bool, bool, double>(),
            py::arg("name") = "AirPlayPresence",
            py::arg("port") = py::none(),
            py::arg("hw_addr") = py::none(),
            py::arg("audio_device") = "autoaudiosink",
            py::arg("keyfile") = "",
            py::arg("nohold") = true,
            py::arg("audio_sync") = true,
            py::arg("audio_delay_ms") = 0.0
        )
        .def(
            "set_callbacks",
            &NativeAirPlayServer::set_callbacks,
            py::arg("on_metadata") = py::none(),
            py::arg("on_cover_art") = py::none(),
            py::arg("on_progress") = py::none(),
            py::arg("on_playback_state") = py::none(),
            py::arg("on_connection") = py::none(),
            py::arg("on_log") = py::none()
        )
        .def("start", &NativeAirPlayServer::start)
        .def("stop", &NativeAirPlayServer::stop)
        .def("set_audio_delay_ms", &NativeAirPlayServer::set_audio_delay_ms, py::arg("audio_delay_ms"))
        .def_property_readonly("is_running", &NativeAirPlayServer::is_running)
        .def_property_readonly("port", &NativeAirPlayServer::port)
        .def_property_readonly("name", &NativeAirPlayServer::name)
        .def_property_readonly("audio_sync", &NativeAirPlayServer::audio_sync)
        .def_property_readonly("_remote_clock_offset", &NativeAirPlayServer::remote_clock_offset)
        .def_property("audio_delay_ms", &NativeAirPlayServer::audio_delay_ms, &NativeAirPlayServer::set_audio_delay_ms);
}
