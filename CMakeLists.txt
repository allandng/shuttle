cmake_minimum_required(VERSION 3.25)
project(shuttle VERSION 1.4.0 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

# Consumers that pull shuttle in via add_subdirectory()/FetchContent want the
# two libraries and nothing else: no test binaries, no bench, no tools, and no
# add_test() entries polluting their ctest run. Both default to ON only when
# shuttle is the top-level project.
option(SHUTTLE_BUILD_TESTS "Build shuttle tests, bench, and tools" ${PROJECT_IS_TOP_LEVEL})
option(SHUTTLE_INSTALL "Generate shuttle install and packaging rules" ${PROJECT_IS_TOP_LEVEL})
# The examples are C, so building them enables the C language (in examples/
# only). Following SHUTTLE_BUILD_TESTS keeps library-only and vendored builds
# CXX-only.
option(SHUTTLE_BUILD_EXAMPLES "Build the C examples (POSIX only)" ${SHUTTLE_BUILD_TESTS})
option(SHUTTLE_WERROR "Treat compiler warnings as errors" OFF)

if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Debug)
endif()

# Sanitizer config: ASan and TSan are mutually exclusive (cannot link both),
# hence separate build trees selected via this cache variable. The flags
# live on an INTERFACE target so individual targets can opt out.
set(SHUTTLE_SAN "off" CACHE STRING "Sanitizer config: off | asan | tsan")

add_library(shuttle_san INTERFACE)
if(SHUTTLE_SAN STREQUAL "asan")
  target_compile_options(shuttle_san INTERFACE -fsanitize=address,undefined -fno-omit-frame-pointer)
  target_link_options(shuttle_san INTERFACE -fsanitize=address,undefined)
elseif(SHUTTLE_SAN STREQUAL "tsan")
  target_compile_options(shuttle_san INTERFACE -fsanitize=thread -fno-omit-frame-pointer)
  target_link_options(shuttle_san INTERFACE -fsanitize=thread)
elseif(NOT SHUTTLE_SAN STREQUAL "off")
  message(FATAL_ERROR "SHUTTLE_SAN must be one of: off, asan, tsan (got '${SHUTTLE_SAN}')")
endif()

# Warning/debug flags are compiler-family specific. MSVC does not understand the
# GNU -W/-g spellings; give it /W3 and nothing else. The sanitizer INTERFACE
# (shuttle_san) is likewise GNU/Clang-only — on Windows CI we never pass
# -DSHUTTLE_SAN, so it stays the empty INTERFACE target the "off" branch builds.
if(MSVC)
  add_compile_options(/W3)
else()
  add_compile_options(-Wall -Wextra -g)
endif()

# Set before the first target so it covers every one of them, shuttle_c
# included. A normal variable: it reaches this directory and below, never a
# project that vendors shuttle.
if(SHUTTLE_WERROR)
  set(CMAKE_COMPILE_WARNING_AS_ERROR ON)
endif()

find_package(Threads REQUIRED)

if(SHUTTLE_BUILD_TESTS)
  enable_testing()
endif()

# shuttle_add_test(<test-name> TIMEOUT <seconds>
#                  SOURCES <file>... [LIBS <lib>...] | TARGET <executable>
#                  [ARGS <arg>...])
#
# The one way to register a test. With SOURCES it also builds the executable,
# named after the test; with TARGET it runs one that already exists (a second
# mode of another test's binary). TIMEOUT is mandatory: a lost wakeup shows up
# as a hang, so a test without a timeout stalls the suite instead of failing.
#
# Whether the executable is sanitized depends on where the call sits relative
# to link_libraries(shuttle_san) below, as for any other target.
function(shuttle_add_test name)
  cmake_parse_arguments(PARSE_ARGV 1 arg "" "TARGET;TIMEOUT" "SOURCES;LIBS;ARGS")
  if(arg_UNPARSED_ARGUMENTS OR arg_KEYWORDS_MISSING_VALUES)
    message(FATAL_ERROR "shuttle_add_test(${name}): bad arguments: "
                        "${arg_UNPARSED_ARGUMENTS} ${arg_KEYWORDS_MISSING_VALUES}")
  endif()
  if(NOT arg_TIMEOUT)
    message(FATAL_ERROR "shuttle_add_test(${name}): TIMEOUT is required")
  endif()
  if(arg_SOURCES AND NOT arg_TARGET)
    set(arg_TARGET ${name})
    add_executable(${name} ${arg_SOURCES})
    target_link_libraries(${name} PRIVATE ${arg_LIBS})
  elseif(arg_SOURCES OR arg_LIBS OR NOT arg_TARGET)
    message(FATAL_ERROR "shuttle_add_test(${name}): pass either SOURCES (and "
                        "optionally LIBS) or TARGET")
  endif()
  add_test(NAME ${name} COMMAND ${arg_TARGET} ${arg_ARGS})
  set_tests_properties(${name} PROPERTIES TIMEOUT ${arg_TIMEOUT})
endfunction()

# WaitOnAddress / WakeByAddressAll (the Windows park/wake seam) live in
# Synchronization.lib. Linked into the two libraries so anything instantiating
# the header-only park path resolves them; a harmless no-op name off Windows.
if(WIN32)
  set(SHUTTLE_WIN_SYNC synchronization)
else()
  set(SHUTTLE_WIN_SYNC "")
endif()

# C ABI shared library (Phase 6): deliberately UNsanitized — it is dlopen'd
# by foreign runtimes (python3, the Rust test bins) that lack the sanitizer
# runtime. The code it embeds is sanitizer-verified through other targets.
# Must stay ABOVE the link_libraries(shuttle_san) directive below, which
# sanitizes everything that follows.
add_library(shuttle_c SHARED src/shuttle_c.cpp src/shuttle.cpp)
add_library(shuttle::c ALIAS shuttle_c)
target_include_directories(shuttle_c PUBLIC
    $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/include>
    $<INSTALL_INTERFACE:include>)
target_link_libraries(shuttle_c PRIVATE Threads::Threads ${SHUTTLE_WIN_SYNC})
# ABI v1 is frozen (SHUTTLE_ABI_VERSION 1), so the soname stays libshuttle_c.so.1
# across 1.x releases; only the full version tracks PROJECT_VERSION.
set_target_properties(shuttle_c PROPERTIES
    VERSION ${PROJECT_VERSION}
    SOVERSION 1
    EXPORT_NAME c)  # so find_package() and add_subdirectory() agree on shuttle::c

# Measurement binaries: also pre-sanitizer, and -O2 whatever the build type,
# because instrumentation or -O0 would distort the very latency and CPU figures
# they assert. They spawn processes, hence POSIX-only. Registered as tests with
# the rest of the suite below.
if(SHUTTLE_BUILD_TESTS AND NOT WIN32)
  function(shuttle_add_perf_executable name source)
    add_executable(${name} ${source} src/shuttle.cpp)
    target_include_directories(${name} PRIVATE include)
    target_compile_options(${name} PRIVATE -O2)
    target_link_libraries(${name} PRIVATE Threads::Threads)
  endfunction()

  shuttle_add_perf_executable(shuttle_bench bench/bench_main.cpp)
  shuttle_add_perf_executable(shuttle_nocopy_cpu_test tests/nocopy_cpu_test.cpp)
  shuttle_add_perf_executable(shuttle_wake_under_load_test tests/wake_under_load_test.cpp)
endif()

link_libraries(shuttle_san)  # every target below is sanitizer-instrumented

# Core library: must stay free of any test/bench dependency.
add_library(shuttle_core STATIC src/shuttle.cpp)
add_library(shuttle::core ALIAS shuttle_core)
target_include_directories(shuttle_core PUBLIC
    $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/include>
    $<INSTALL_INTERFACE:include>)
# The core uses pthreads (robust mutexes and condvars in the header) directly, so the
# exported static target carries its own Threads dependency: linking shuttle::core
# alone must be enough to get -pthread.
target_link_libraries(shuttle_core PUBLIC Threads::Threads ${SHUTTLE_WIN_SYNC})
set_target_properties(shuttle_core PROPERTIES EXPORT_NAME core)

# --- test suite (POSIX) -------------------------------------------------------
# Almost every test here spawns processes (posix_spawn: the crash-recovery and
# FFI gates) or drives the robust-mutex / EOWNERDEAD path, neither of which
# exists on Windows; the WIN32 block after this one holds what does port.
# shuttle_core brings Threads::Threads along as a PUBLIC dependency.
if(SHUTTLE_BUILD_TESTS AND NOT WIN32)

add_executable(shuttle_inspect tools/inspect.cpp)
target_link_libraries(shuttle_inspect PRIVATE shuttle_core)

shuttle_add_test(shuttle_tests TIMEOUT 60
                 SOURCES tests/test_main.cpp LIBS shuttle_core)
shuttle_add_test(shuttle_shm_smoke TIMEOUT 60
                 SOURCES tests/shm_smoke.cpp LIBS shuttle_core)
shuttle_add_test(shuttle_pshared_smoke TIMEOUT 60
                 SOURCES tests/pshared_smoke.cpp LIBS shuttle_core)
shuttle_add_test(shuttle_lifecycle_test TIMEOUT 60
                 SOURCES tests/lifecycle_test.cpp LIBS shuttle_core)
shuttle_add_test(shuttle_capacity_test TIMEOUT 60
                 SOURCES tests/capacity_test.cpp LIBS shuttle_core)
shuttle_add_test(shuttle_leak_test TIMEOUT 60
                 SOURCES tests/leak_test.cpp LIBS shuttle_core)
shuttle_add_test(shuttle_bipbuffer_test TIMEOUT 60
                 SOURCES tests/bipbuffer_test.cpp LIBS shuttle_core)
shuttle_add_test(shuttle_bipbuffer_edge_test TIMEOUT 60
                 SOURCES tests/bipbuffer_edge_test.cpp LIBS shuttle_core)
shuttle_add_test(shuttle_bipbuffer_oversize_test TIMEOUT 60
                 SOURCES tests/bipbuffer_oversize_test.cpp LIBS shuttle_core)

shuttle_add_test(shuttle_spsc_stress_test TIMEOUT 300
                 SOURCES tests/spsc_stress_test.cpp LIBS shuttle_core)
shuttle_add_test(shuttle_spsc_threads_test TARGET shuttle_spsc_stress_test ARGS threads TIMEOUT 300)
shuttle_add_test(shuttle_spsc_asym_test TIMEOUT 300
                 SOURCES tests/spsc_asym_test.cpp LIBS shuttle_core)
shuttle_add_test(shuttle_spsc_wrap_test TIMEOUT 300
                 SOURCES tests/spsc_wrap_test.cpp LIBS shuttle_core)
shuttle_add_test(shuttle_spsc_wrap_threads_test TARGET shuttle_spsc_wrap_test ARGS threads TIMEOUT 300)
shuttle_add_test(shuttle_park_idle_test TIMEOUT 300
                 SOURCES tests/park_idle_test.cpp LIBS shuttle_core)
shuttle_add_test(shuttle_trickle_test TIMEOUT 300
                 SOURCES tests/trickle_test.cpp LIBS shuttle_core)
shuttle_add_test(shuttle_park_latency_test TIMEOUT 300
                 SOURCES tests/park_latency_test.cpp LIBS shuttle_core)
shuttle_add_test(shuttle_park_hotpath_test TARGET shuttle_park_latency_test ARGS hotpath TIMEOUT 300)
shuttle_add_test(shuttle_crash_heartbeat_test TIMEOUT 300
                 SOURCES tests/crash_heartbeat_test.cpp LIBS shuttle_core)
shuttle_add_test(shuttle_robust_mutex_test TIMEOUT 300
                 SOURCES tests/robust_mutex_test.cpp LIBS shuttle_core)
shuttle_add_test(shuttle_crash_leak_test TIMEOUT 300
                 SOURCES tests/crash_leak_test.cpp LIBS shuttle_core)
shuttle_add_test(shuttle_crash_mutex_test TIMEOUT 300
                 SOURCES tests/crash_mutex_test.cpp LIBS shuttle_core)

# C ABI, driven from C++, Python and Rust through the shared library.
shuttle_add_test(shuttle_cabi_python_test TIMEOUT 300
                 SOURCES tests/cabi_python_test.cpp LIBS shuttle_c shuttle_core)
target_compile_definitions(shuttle_cabi_python_test PRIVATE
    SHUTTLE_C_LIB="$<TARGET_FILE:shuttle_c>"
    PY_CONSUMER="${CMAKE_CURRENT_SOURCE_DIR}/tests/ffi/py_consumer.py")
shuttle_add_test(shuttle_cabi_rust_test TIMEOUT 300
                 SOURCES tests/cabi_rust_test.cpp LIBS shuttle_c shuttle_core)
target_compile_definitions(shuttle_cabi_rust_test PRIVATE
    SHUTTLE_C_LIBDIR="$<TARGET_FILE_DIR:shuttle_c>"
    RUST_SRC_DIR="${CMAKE_CURRENT_SOURCE_DIR}/tests/ffi/rust"
    RUST_OUT_DIR="${CMAKE_CURRENT_BINARY_DIR}")
shuttle_add_test(shuttle_cabi_errors_test TIMEOUT 300
                 SOURCES tests/cabi_errors_test.cpp LIBS shuttle_c shuttle_core)
target_compile_definitions(shuttle_cabi_errors_test PRIVATE
    SHUTTLE_C_LIB="$<TARGET_FILE:shuttle_c>"
    SHUTTLE_C_LIBDIR="$<TARGET_FILE_DIR:shuttle_c>"
    PY_ERR_PROBE="${CMAKE_CURRENT_SOURCE_DIR}/tests/ffi/err_probe.py"
    RUST_SRC_DIR="${CMAKE_CURRENT_SOURCE_DIR}/tests/ffi/rust"
    RUST_OUT_DIR="${CMAKE_CURRENT_BINARY_DIR}")

# G6.4: sanitizer coverage for the C ABI translation unit ITSELF, which the
# tests above only reach through the unsanitized shuttle_c. So this one does NOT
# link shuttle_c: it compiles src/shuttle_c.cpp into the executable, below
# link_libraries(shuttle_san). Both channel ends run on threads in one process,
# the only configuration TSan can see across.
shuttle_add_test(shuttle_cabi_threads_test TIMEOUT 300
                 SOURCES tests/cabi_threads_test.cpp src/shuttle_c.cpp LIBS shuttle_core)

shuttle_add_test(shuttle_hugepage_test TIMEOUT 300
                 SOURCES tests/hugepage_test.cpp LIBS shuttle_c shuttle_core)
shuttle_add_test(shuttle_hugetlb_test TIMEOUT 300
                 SOURCES tests/hugetlb_test.cpp LIBS shuttle_c shuttle_core)
shuttle_add_test(shuttle_stats_test TIMEOUT 300
                 SOURCES tests/stats_test.cpp LIBS shuttle_c shuttle_core)
shuttle_add_test(shuttle_drop_policy_test TIMEOUT 300
                 SOURCES tests/drop_policy_test.cpp LIBS shuttle_c shuttle_core)
shuttle_add_test(shuttle_aligned_spans_test TIMEOUT 300
                 SOURCES tests/aligned_spans_test.cpp LIBS shuttle_c shuttle_core)
shuttle_add_test(shuttle_filebacked_test TIMEOUT 300
                 SOURCES tests/filebacked_test.cpp LIBS shuttle_c shuttle_core)
shuttle_add_test(shuttle_peek_prefetch_test TIMEOUT 300
                 SOURCES tests/peek_prefetch_test.cpp LIBS shuttle_c shuttle_core)

shuttle_add_test(shuttle_empty_rewind_test TIMEOUT 60
                 SOURCES tests/empty_rewind_test.cpp LIBS shuttle_c shuttle_core)
shuttle_add_test(shuttle_open_race_test TIMEOUT 60
                 SOURCES tests/open_race_test.cpp LIBS shuttle_c shuttle_core)
shuttle_add_test(shuttle_park_kill_test TIMEOUT 120
                 SOURCES tests/park_kill_test.cpp LIBS shuttle_c shuttle_core)
# Compiles the C ABI in, rather than linking the uninstrumented shuttle_c, so
# that ThreadSanitizer sees the timer-thread keepalive case.
shuttle_add_test(shuttle_handle_state_test TIMEOUT 60
                 SOURCES tests/handle_state_test.cpp src/shuttle_c.cpp
                 LIBS shuttle_core)

# The measurement binaries defined above link_libraries(shuttle_san).
shuttle_add_test(shuttle_bench_g71 TARGET shuttle_bench TIMEOUT 300)
shuttle_add_test(shuttle_nocopy_cpu_test TARGET shuttle_nocopy_cpu_test TIMEOUT 300)
shuttle_add_test(shuttle_wake_under_load_test TARGET shuttle_wake_under_load_test TIMEOUT 300)

endif()  # SHUTTLE_BUILD_TESTS AND NOT WIN32

# --- Windows-buildable test subset (experimental WP8 backend) ----------------
# A COMPILE + smoke gate, not parity: the pure-logic BipBuffer tests, plus a
# smoke that drives the real Win32 seam (CreateFileMappingW named section +
# WaitOnAddress park/wake) across threads and across two processes. The
# bipbuffer targets link shuttle_core, which forces src/shuttle.cpp and the
# whole platform seam through MSVC.
if(SHUTTLE_BUILD_TESTS AND WIN32)
  shuttle_add_test(shuttle_bipbuffer_test TIMEOUT 120
                   SOURCES tests/bipbuffer_test.cpp LIBS shuttle_core)
  shuttle_add_test(shuttle_bipbuffer_edge_test TIMEOUT 120
                   SOURCES tests/bipbuffer_edge_test.cpp LIBS shuttle_core)
  shuttle_add_test(shuttle_bipbuffer_oversize_test TIMEOUT 120
                   SOURCES tests/bipbuffer_oversize_test.cpp LIBS shuttle_core)
  shuttle_add_test(shuttle_windows_smoke TIMEOUT 120
                   SOURCES tests/windows_smoke.cpp LIBS shuttle_core)
endif()  # SHUTTLE_BUILD_TESTS AND WIN32

# --- examples ----------------------------------------------------------------
if(SHUTTLE_BUILD_EXAMPLES AND NOT WIN32)
  add_subdirectory(examples)
endif()

# --- install / packaging -----------------------------------------------------
# Consumed three ways: find_package(shuttle CONFIG) for CMake projects,
# pkg-config for everyone else, and add_subdirectory/FetchContent (which skips
# this block entirely unless SHUTTLE_INSTALL is forced on).
if(SHUTTLE_INSTALL)
  include(GNUInstallDirs)
  include(CMakePackageConfigHelpers)

  # shuttle_san is the INTERFACE flags carrier that link_libraries() above
  # attaches to every target below it, shuttle_core included. CMake refuses to
  # export a target whose link interface names a target outside the export set,
  # so it rides along. In a non-sanitized build (the only kind worth installing)
  # it carries no flags at all.
  set_target_properties(shuttle_san PROPERTIES EXPORT_NAME san)
  install(TARGETS shuttle_san EXPORT shuttleTargets)

  # No INCLUDES DESTINATION here: the $<INSTALL_INTERFACE:include> on both
  # targets already supplies the exported include dir, and naming it twice
  # duplicates the entry in INTERFACE_INCLUDE_DIRECTORIES.
  install(TARGETS shuttle_core shuttle_c
          EXPORT shuttleTargets
          RUNTIME DESTINATION ${CMAKE_INSTALL_BINDIR}
          LIBRARY DESTINATION ${CMAKE_INSTALL_LIBDIR}
          ARCHIVE DESTINATION ${CMAKE_INSTALL_LIBDIR})

  install(DIRECTORY include/shuttle
          DESTINATION ${CMAKE_INSTALL_INCLUDEDIR})

  install(EXPORT shuttleTargets
          NAMESPACE shuttle::
          DESTINATION ${CMAKE_INSTALL_LIBDIR}/cmake/shuttle)

  configure_package_config_file(
      ${CMAKE_CURRENT_SOURCE_DIR}/cmake/shuttleConfig.cmake.in
      ${CMAKE_CURRENT_BINARY_DIR}/shuttleConfig.cmake
      INSTALL_DESTINATION ${CMAKE_INSTALL_LIBDIR}/cmake/shuttle)

  # SameMajorVersion: the C ABI is frozen at v1, so any 1.x satisfies a
  # find_package(shuttle 1.x) request.
  write_basic_package_version_file(
      ${CMAKE_CURRENT_BINARY_DIR}/shuttleConfigVersion.cmake
      VERSION ${PROJECT_VERSION}
      COMPATIBILITY SameMajorVersion)

  install(FILES
          ${CMAKE_CURRENT_BINARY_DIR}/shuttleConfig.cmake
          ${CMAKE_CURRENT_BINARY_DIR}/shuttleConfigVersion.cmake
          DESTINATION ${CMAKE_INSTALL_LIBDIR}/cmake/shuttle)

  # pkg-config: keep libdir/includedir prefix-relative unless GNUInstallDirs
  # handed back absolute paths.
  if(IS_ABSOLUTE "${CMAKE_INSTALL_LIBDIR}")
    set(SHUTTLE_PC_LIBDIR "${CMAKE_INSTALL_LIBDIR}")
  else()
    set(SHUTTLE_PC_LIBDIR "\${exec_prefix}/${CMAKE_INSTALL_LIBDIR}")
  endif()
  if(IS_ABSOLUTE "${CMAKE_INSTALL_INCLUDEDIR}")
    set(SHUTTLE_PC_INCLUDEDIR "${CMAKE_INSTALL_INCLUDEDIR}")
  else()
    set(SHUTTLE_PC_INCLUDEDIR "\${prefix}/${CMAKE_INSTALL_INCLUDEDIR}")
  endif()
  # Filled in at install time: `cmake --install --prefix` can override the
  # configured prefix, and shuttle.pc must name the one actually used.
  install(CODE "
    get_filename_component(SHUTTLE_PC_PREFIX \"\${CMAKE_INSTALL_PREFIX}\" ABSOLUTE)
    set(PROJECT_VERSION [[${PROJECT_VERSION}]])
    set(SHUTTLE_PC_LIBDIR [[${SHUTTLE_PC_LIBDIR}]])
    set(SHUTTLE_PC_INCLUDEDIR [[${SHUTTLE_PC_INCLUDEDIR}]])
    configure_file([[${CMAKE_CURRENT_SOURCE_DIR}/cmake/shuttle.pc.in]]
                   [[${CMAKE_CURRENT_BINARY_DIR}/shuttle.pc]] @ONLY)")
  install(FILES ${CMAKE_CURRENT_BINARY_DIR}/shuttle.pc
          DESTINATION ${CMAKE_INSTALL_LIBDIR}/pkgconfig)
endif()

# --- libFuzzer harnesses (opt-in, clang-only) --------------------------------
# Self-contained: shares no target with anything above, and changes nothing when
# OFF. The targets do inherit link_libraries(shuttle_san), harmlessly: the guard
# below forces SHUTTLE_SAN=off, so it carries no flags.
option(SHUTTLE_FUZZ "Build libFuzzer harnesses (requires clang)" OFF)

if(SHUTTLE_FUZZ)
  # libFuzzer ships with clang's compiler-rt; gcc has no equivalent, so this is
  # a hard requirement rather than a silent skip. Configure with
  # `CC=clang CXX=clang++ cmake -B <dir> -DSHUTTLE_FUZZ=ON`.
  if(NOT CMAKE_CXX_COMPILER_ID MATCHES "Clang")
    message(FATAL_ERROR
      "SHUTTLE_FUZZ=ON requires clang (libFuzzer); this build uses "
      "'${CMAKE_CXX_COMPILER_ID}'. Re-run in a fresh build dir with "
      "CC=clang CXX=clang++.")
  endif()

  # The fuzz targets carry their own sanitizer flags. Crossing them with
  # SHUTTLE_SAN=tsan would fail as a linker error whose text points nowhere near
  # this file, so refuse explicitly.
  if(NOT SHUTTLE_SAN STREQUAL "off")
    message(FATAL_ERROR
      "SHUTTLE_FUZZ=ON is incompatible with SHUTTLE_SAN=${SHUTTLE_SAN}: the "
      "fuzz targets already build with -fsanitize=fuzzer,address,undefined. "
      "Use a separate build directory for the sanitizer test legs.")
  endif()

  # -O1: libFuzzer needs a usable exec/s to get anywhere, and the project's
  # default Debug build type otherwise leaves these unoptimized. -g and the
  # frame pointer keep crash reports readable.
  set(SHUTTLE_FUZZ_FLAGS -fsanitize=fuzzer,address,undefined
                         -fno-omit-frame-pointer -O1 -g)

  # bipbuffer.hpp is header-only, so this harness needs nothing else linked in.
  add_executable(shuttle_bipbuffer_fuzz fuzz/bipbuffer_fuzz.cpp)
  target_include_directories(shuttle_bipbuffer_fuzz PRIVATE include)
  target_compile_options(shuttle_bipbuffer_fuzz PRIVATE ${SHUTTLE_FUZZ_FLAGS})
  target_link_options(shuttle_bipbuffer_fuzz PRIVATE ${SHUTTLE_FUZZ_FLAGS})

  # validate_header lives in src/shuttle.cpp, which is compiled INTO this
  # target rather than linked from shuttle_core on purpose: shuttle_core is
  # built without coverage instrumentation, so linking it would leave the
  # fuzzer blind inside the very function under test.
  add_executable(shuttle_header_fuzz fuzz/header_fuzz.cpp src/shuttle.cpp)
  target_include_directories(shuttle_header_fuzz PRIVATE include)
  target_compile_options(shuttle_header_fuzz PRIVATE ${SHUTTLE_FUZZ_FLAGS})
  target_link_options(shuttle_header_fuzz PRIVATE ${SHUTTLE_FUZZ_FLAGS})
  target_link_libraries(shuttle_header_fuzz PRIVATE Threads::Threads)
endif()

# --- experimental CUDA IPC interop (WP9) — opt-in, additive, self-contained --
# EXPERIMENTAL, and unproven on a real GPU. Two independent pieces:
#
#   * shuttle_cuda_desc_test: the host-only descriptor codec. The cudaIpc*
#     handles are opaque bytes to it, so it has no CUDA dependency and runs
#     everywhere. Compiled WITHOUT SHUTTLE_WITH_CUDA, so only the codec half of
#     src/shuttle_cuda.cpp is in the binary.
#
#   * shuttle_cuda: the device glue, only with SHUTTLE_CUDA=ON and a CUDA
#     toolkit. Never built by CI, which has no GPU and no toolkit. Its handle
#     cache is tested by shuttle_cuda_glue_test against a fake cuda_runtime.h
#     (tests/fake_cuda), which says NOTHING about real GPU behavior.
option(SHUTTLE_CUDA "Build the experimental CUDA IPC glue (requires CUDA toolkit)" OFF)

if(SHUTTLE_BUILD_TESTS)
  shuttle_add_test(shuttle_cuda_desc_test TIMEOUT 60
                   SOURCES tests/cuda_desc_test.cpp src/shuttle_cuda.cpp)
  target_include_directories(shuttle_cuda_desc_test PRIVATE include)
  if(NOT WIN32)
    shuttle_add_test(shuttle_cuda_glue_test TIMEOUT 60
                     SOURCES tests/cuda_glue_test.cpp src/shuttle_cuda.cpp)
    target_include_directories(shuttle_cuda_glue_test PRIVATE include tests/fake_cuda)
    target_compile_definitions(shuttle_cuda_glue_test PRIVATE SHUTTLE_WITH_CUDA)
  endif()
endif()

if(SHUTTLE_CUDA)
  # CUDA::cudart without enabling the CUDA LANGUAGE: the glue is plain C++ that
  # includes <cuda_runtime.h>, so no nvcc is involved.
  find_package(CUDAToolkit REQUIRED)
  add_library(shuttle_cuda STATIC src/shuttle_cuda.cpp)
  add_library(shuttle::cuda ALIAS shuttle_cuda)
  target_include_directories(shuttle_cuda PUBLIC
      $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/include>
      $<INSTALL_INTERFACE:include>)
  target_compile_definitions(shuttle_cuda PRIVATE SHUTTLE_WITH_CUDA)
  target_link_libraries(shuttle_cuda PRIVATE CUDA::cudart)
  set_target_properties(shuttle_cuda PROPERTIES EXPORT_NAME cuda)
endif()
