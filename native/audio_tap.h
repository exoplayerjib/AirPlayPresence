/**
 * Passive PCM tap + spectrum analyser for the terminal visualizer, and the
 * error reports of the pipelines it is attached to.
 *
 * Copyright (C) 2026 AirPlayPresence contributors
 * SPDX-License-Identifier: GPL-3.0-or-later
 */

#pragma once

#include <atomic>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <mutex>
#include <string>
#include <utility>
#include <vector>

/**
 * Keeps the last few seconds of decoded stereo audio together with the moment
 * it becomes audible, so the spectrum can be read for "what is playing now"
 * rather than for whatever the decoder happens to be buffering ahead.
 *
 * Ingesting is a plain copy; the FFT only runs when somebody asks for a frame,
 * so an unwatched visualizer costs nothing.
 */
class AudioTap {
public:
    using SteadyClock = std::chrono::steady_clock;

    static AudioTap &instance();

    /** Append interleaved stereo floats that start sounding at `audible_at`. */
    void ingest(const float *stereo, size_t frames, int rate, SteadyClock::time_point audible_at);

    /** Per-channel band magnitudes, low to high. False when no audio is sounding. */
    bool spectrum(int bands, std::vector<float> &left, std::vector<float> &right);

private:
    AudioTap();

    std::mutex mutex_;
    std::vector<float> ring_;  // interleaved stereo, kRingFrames long
    uint64_t total_ = 0;       // frames ever written
    int rate_ = 0;
    uint64_t anchor_frame_ = 0;
    SteadyClock::time_point anchor_time_{};
};

/**
 * What UxPlay's pipelines said when they failed. Nothing here reads their bus,
 * so every message is dropped as it is posted and only errors leave a trace.
 */
class PipelineErrors {
public:
    static PipelineErrors &instance();

    /** Called on GStreamer's streaming threads. */
    void record(std::string text);

    /** The first error since the last call, or an empty string. */
    std::string take();

    /** True from an error until clear_failed(), whether or not it was taken. */
    bool failed() const { return failed_.load(); }
    void clear_failed() { failed_.store(false); }

private:
    std::mutex mutex_;
    std::string text_;
    std::atomic<bool> failed_{false};
};

/** Test hook: run a pipeline built like UxPlay's; (messages left on its bus, error). */
std::pair<int, std::string> run_test_pipeline(const std::string &description, double seconds);
