cmake_minimum_required(VERSION 3.16)
project(bsmesh CXX)

# bsmesh loads an STL with Bambu Studio's own import code (admesh + MeshDiagnostics), compiled
# straight from the BambuStudio source tree so the result matches what the slicer reports.
set(BAMBU_SRC "$ENV{HOME}/Documents/src/BambuStudio" CACHE PATH "BambuStudio source tree")
if(NOT EXISTS "${BAMBU_SRC}/src/admesh/stl.h")
    message(FATAL_ERROR "BambuStudio sources not found at ${BAMBU_SRC} (set -DBAMBU_SRC=...)")
endif()

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE Release)
endif()

find_package(Boost REQUIRED CONFIG COMPONENTS log nowide)
find_package(Eigen3 REQUIRED NO_MODULE)
find_package(TBB REQUIRED)

set(BS "${BAMBU_SRC}/src")
add_executable(bsmesh
    main.cpp
    log_stub.cpp
    ${BS}/admesh/connect.cpp
    ${BS}/admesh/normals.cpp
    ${BS}/admesh/shared.cpp
    ${BS}/admesh/stlinit.cpp
    ${BS}/admesh/stl_io.cpp
    ${BS}/admesh/util.cpp
    ${BS}/libslic3r/LocalesUtils.cpp
    ${BS}/libslic3r/MeshDiagnostics.cpp
    ${BS}/libslic3r/MeshRaycast.cpp
)
# libslic3r.h (pulled in via Point.hpp) needs the generated version header; only the
# BBL_* flags matter for compilation, so fill in placeholders rather than parse version.inc.
set(SLIC3R_APP_NAME "BambuStudio")
set(SLIC3R_APP_KEY "BambuStudio")
set(BBL_RELEASE_TO_PUBLIC 0)
set(BBL_INTERNAL_TESTING 0)
configure_file(${BS}/libslic3r/libslic3r_version.h.in ${CMAKE_CURRENT_BINARY_DIR}/libslic3r_version.h @ONLY)

# libslic3r headers include their siblings unqualified (e.g. MeshDiagnostics.hpp: <Point.hpp>).
target_include_directories(bsmesh PRIVATE ${BS} ${BS}/libslic3r ${CMAKE_CURRENT_BINARY_DIR})
target_compile_definitions(bsmesh PRIVATE BOOST_LOG_DYN_LINK)
target_link_libraries(bsmesh PRIVATE Boost::log Boost::nowide Eigen3::Eigen TBB::tbb)

# Record which BambuStudio commit the binary was built from.
execute_process(COMMAND git -C ${BAMBU_SRC} log -1 --format=%h
                OUTPUT_VARIABLE BAMBU_COMMIT OUTPUT_STRIP_TRAILING_WHITESPACE ERROR_QUIET)
target_compile_definitions(bsmesh PRIVATE BAMBU_COMMIT="${BAMBU_COMMIT}")
