find_package(PkgConfig REQUIRED)
find_package(pybind11 CONFIG REQUIRED)

pkg_check_modules(GLIB2 REQUIRED glib-2.0)
pkg_check_modules(GST_AUDIO REQUIRED gstreamer-1.0>=1.4 gstreamer-app-1.0>=1.4 gstreamer-audio-1.0>=1.4)

if("${GLIB2_VERSION}" VERSION_LESS "2.68")
    add_definitions(-DNEED_G_STRING_REPLACE)
endif()

set(UXPLAY_ROOT "${CMAKE_SOURCE_DIR}/third_party/uxplay")

# Audio-only renderer from UxPlay (avoids X11/video/mux dependencies)
add_library(uxplay_audio_renderer STATIC
    "${UXPLAY_ROOT}/renderers/audio_renderer.c"
)
target_include_directories(uxplay_audio_renderer PUBLIC
    "${UXPLAY_ROOT}/renderers"
    "${UXPLAY_ROOT}/lib"
    ${GLIB2_INCLUDE_DIRS}
    ${GST_AUDIO_INCLUDE_DIRS}
)
target_link_libraries(uxplay_audio_renderer PUBLIC
    airplay
    ${GLIB2_LINK_LIBRARIES}
    ${GST_AUDIO_LINK_LIBRARIES}
)

# Route the renderer's pipeline construction through native/audio_tap.cpp, which
# attaches the visualizer's PCM probe and reads the pipeline's bus without
# modifying the submodule.
target_compile_definitions(uxplay_audio_renderer PRIVATE
    gst_parse_launch=airplay_tap_parse_launch
)

# Route two calls inside libairplay through native/uxplay_guard.cpp, which refuses
# the messages that would crash it. Per file, so that only these callers change.
set_property(SOURCE "${UXPLAY_ROOT}/lib/http_request.c" TARGET_DIRECTORY airplay APPEND PROPERTY
    COMPILE_DEFINITIONS strstr=airplay_guard_strstr
)
set_property(SOURCE "${UXPLAY_ROOT}/lib/raop.c" TARGET_DIRECTORY airplay APPEND PROPERTY
    COMPILE_DEFINITIONS httpd_init=airplay_guard_httpd_init
)

pybind11_add_module(_airplay MODULE
    airplay_module.cpp
    audio_tap.cpp
    uxplay_guard.cpp
)
target_include_directories(_airplay PRIVATE
    "${UXPLAY_ROOT}/lib"
    "${UXPLAY_ROOT}/renderers"
    ${GLIB2_INCLUDE_DIRS}
    ${GST_AUDIO_INCLUDE_DIRS}
)
target_link_libraries(_airplay PRIVATE
    uxplay_audio_renderer
    airplay
    ${GLIB2_LINK_LIBRARIES}
    ${GST_AUDIO_LINK_LIBRARIES}
    m
)

install(TARGETS _airplay DESTINATION airplay_presence)
