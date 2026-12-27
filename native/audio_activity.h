/**
 * Playing or paused, judged by the arrival of audio packets.
 *
 * Copyright (C) 2026 AirPlayPresence contributors
 * SPDX-License-Identifier: GPL-3.0-or-later
 */

#pragma once

#include <algorithm>

/**
 * AirPlay never says "paused": a pause, a seek and a skip all send the same
 * FLUSH, and only what the packets do afterwards tells them apart. So silence
 * counts as a pause, and soon after a FLUSH much less of it is needed.
 *
 * Times are seconds on any monotonic clock. Not thread-safe. The functions that
 * can change the state return its new name, or nullptr when nothing changed.
 */
class AudioActivity {
public:
    static constexpr double kSilence = 5.0;
    static constexpr double kSilenceAfterFlush = 2.0;

    const char *packet(double now) {
        last_packet_ = now;
        if (flushed_ && now - flushed_at_ >= kLeftoverWindow && ++packets_after_flush_ >= kFlowingAgain) {
            flushed_ = false;
        }
        if (active_) {
            return nullptr;
        }
        active_ = true;
        return "playing";
    }

    void flush(double now) {
        flushed_ = true;
        flushed_at_ = now;
        packets_after_flush_ = 0;
    }

    const char *tick(double now) {
        const bool silent = now - last_packet_ >= kSilence;
        const bool flushed_silent = flushed_ && now - std::max(last_packet_, flushed_at_) >= kSilenceAfterFlush;
        if (!active_ || !(silent || flushed_silent)) {
            return nullptr;
        }
        active_ = false;
        return "paused";
    }

    void stop() {
        active_ = false;
        flushed_ = false;
    }

private:
    // UxPlay plays out what it had buffered when the FLUSH came. Those packets
    // arrive at once, so only later ones, and not just a stray one, show that
    // the audio carried on (a seek) and end the FLUSH's shorter patience.
    static constexpr double kLeftoverWindow = 0.5;
    static constexpr int kFlowingAgain = 25;  // 0.2 s of ALAC

    bool active_ = false;
    bool flushed_ = false;
    int packets_after_flush_ = 0;
    double last_packet_ = 0.0;
    double flushed_at_ = 0.0;
};
