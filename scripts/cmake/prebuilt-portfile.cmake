# Install the selected immutable SDK assets using the existing SHA256 catalog.
include("${CMAKE_CURRENT_LIST_DIR}/assets.cmake")

set(license lgpl)
if("gpl" IN_LIST FEATURES)
    set(license gpl)
endif()
message(STATUS "FFmpeg prebuilt profile: ${license}")

function(download_and_extract kind)
    set(key "${VCPKG_TARGET_ARCHITECTURE}_${license}_${kind}")
    set(archive "${DOWNLOADS}/${${key}_sha256}-${${key}_file}")
    if(_VCPKG_NO_DOWNLOADS)
        if(NOT EXISTS "${archive}")
            message(FATAL_ERROR "Missing cached asset: ${archive}")
        endif()
        file(SHA256 "${archive}" actual)
        if(NOT actual STREQUAL "${${key}_sha256}")
            message(FATAL_ERROR "Cached asset SHA256 mismatch: ${archive}")
        endif()
    else()
        file(DOWNLOAD "${${key}_url}" "${archive}"
            EXPECTED_HASH "SHA256=${${key}_sha256}" TLS_VERIFY ON)
    endif()
    file(ARCHIVE_EXTRACT INPUT "${archive}" DESTINATION "${CURRENT_PACKAGES_DIR}")
endfunction()

download_and_extract(binary)
if("debug" IN_LIST FEATURES)
    download_and_extract(debug)
endif()

# MSBuild requires the Debug search directories for dual-configuration triplets.
# Only synthesize them when the extracted SDK does not provide native Debug.
if(NOT IS_DIRECTORY "${CURRENT_PACKAGES_DIR}/debug/lib"
   AND NOT VCPKG_BUILD_TYPE STREQUAL "release")
    # MSBuild needs both configuration directories. These are Release binaries.
    file(COPY "${CURRENT_PACKAGES_DIR}/bin/"
        DESTINATION "${CURRENT_PACKAGES_DIR}/debug/bin"
        FILES_MATCHING PATTERN "*.dll")
    file(COPY "${CURRENT_PACKAGES_DIR}/lib/"
        DESTINATION "${CURRENT_PACKAGES_DIR}/debug/lib")
    file(GLOB pcs "${CURRENT_PACKAGES_DIR}/debug/lib/pkgconfig/*.pc")
    foreach(pc IN LISTS pcs)
        file(READ "${pc}" text)
        string(REPLACE [[includedir=${prefix}/include]]
            [[includedir=${prefix}/../include]] text "${text}")
        file(WRITE "${pc}" "${text}")
    endforeach()
    # The copied files are not a native Debug SDK; select the actual Release
    # libraries through the existing CMake fallback, not just its diagnostic.
    set(find_module "${CURRENT_PACKAGES_DIR}/share/ffmpeg/FindFFmpeg.cmake")
    file(READ "${find_module}" text)
    string(REPLACE "# Use the same configuration semantics" "set(_ff_debug_sdk FALSE)\nset(_ff_debug_artifacts FALSE)\n# Use the same configuration semantics" text "${text}")
    file(WRITE "${find_module}" "${text}")
endif()

vcpkg_copy_tools(TOOL_NAMES ffmpeg ffprobe ffplay AUTO_CLEAN)
file(REMOVE "${CURRENT_PACKAGES_DIR}/LICENSE.txt")
