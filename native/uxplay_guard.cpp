/**
 * Checks in front of the places where UxPlay trusts what the network sent.
 *
 * Any device on the LAN can reach these before it has paired, and each used to
 * end the process. native/CMakeLists.txt renames one call each in UxPlay's
 * http_request.c and raop.c to the functions below, so the submodule stays
 * unmodified. They only refuse what UxPlay cannot survive.
 *
 * Copyright (C) 2026 AirPlayPresence contributors
 * SPDX-License-Identifier: GPL-3.0-or-later
 */

#include <atomic>
#include <cstddef>
#include <cstdlib>
#include <cstring>
#include <strings.h>

extern "C" {
#include "http_request.h"
#include "http_response.h"
#include "httpd.h"
#include "logger.h"
}

namespace {

constexpr char kHeaderEnd[] = "\r\n\r\n";
constexpr char kContentLength[] = "Content-Length:";
constexpr size_t kContentLengthSize = sizeof(kContentLength) - 1;
constexpr size_t kMaxEventData = 4096;  // MAX_EVENT_DATA in http_request.c
constexpr int kFpSetup2MinSize = 5;     // http_handler_fpsetup2() reads byte 4

using ConnRequest = void (*)(void *, http_request_t *, http_response_t **);
std::atomic<ConnRequest> uxplay_conn_request{nullptr};

/**
 * Can parse_ptth() in http_request.c take this message, whose header has
 * `header_size` bytes? Its search for the length underflows on a header shorter
 * than "Content-Length:", and a huge length wraps around. A body that does not
 * fit the buffer could never arrive in full anyway.
 */
bool can_parse_event(const char *message, size_t header_size) {
    if (header_size < kContentLengthSize) {
        return false;
    }
    for (size_t i = 0; i < header_size - kContentLengthSize; ++i) {
        if (strncasecmp(message + i, kContentLength, kContentLengthSize) == 0) {
            return std::strtoul(message + i + kContentLengthSize, nullptr, 10) < kMaxEventData;
        }
    }
    return true;
}

void guarded_conn_request(void *conn, http_request_t *request, http_response_t **response) {
    const char *url = http_request_get_url(request);
    if (url && std::strcmp(url, "/fp-setup2") == 0) {
        int size = 0;
        const char *data = http_request_get_data(request, &size);
        if (!data || size < kFpSetup2MinSize) {
            *response = http_response_create();
            http_response_init(*response, "HTTP/1.1", 400, "Bad Request");
            http_response_finish(*response, nullptr, 0);
            return;
        }
    }
    uxplay_conn_request.load()(conn, request, response);
}

}  // namespace

/**
 * Stand-in for strstr() in http_request.c, where parse_ptth() looks for the end
 * of the header of a reply on the reverse channel. "Not found" means "not
 * complete yet": UxPlay hangs up once the buffer is full or 60s are over.
 */
extern "C" char *airplay_guard_strstr(const char *message, const char *needle) {
    const char *found = std::strstr(message, needle);
    if (found && std::strcmp(needle, kHeaderEnd) == 0 &&
        !can_parse_event(message, static_cast<size_t>(found - message) + std::strlen(kHeaderEnd))) {
        found = nullptr;
    }
    return const_cast<char *>(found);
}

/** Stand-in for httpd_init() in raop.c, which registers conn_request() there. */
extern "C" httpd_t *airplay_guard_httpd_init(logger_t *logger, httpd_callbacks_t *callbacks, int nohold) {
    httpd_callbacks_t guarded = *callbacks;
    uxplay_conn_request.store(callbacks->conn_request);
    guarded.conn_request = guarded_conn_request;
    return httpd_init(logger, &guarded, nohold);  // copies the callbacks
}
