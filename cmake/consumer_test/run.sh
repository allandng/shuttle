#!/bin/sh
# Install shuttle and consume it every way the README offers: find_package,
# pkg-config and add_subdirectory.
#   run.sh <work-dir>     (created if missing; CC and CXX are honoured)
set -eux

src=$(cd "$(dirname "$0")/../.." && pwd)
mkdir -p "$1"
work=$(cd "$1" && pwd)
prefix=$work/prefix
rm -rf "$prefix"

# Configured without a prefix and installed with one, so that anything which
# captured the configure-time prefix is caught.
cmake -S "$src" -B "$work/shuttle" -DSHUTTLE_BUILD_TESTS=OFF -DCMAKE_BUILD_TYPE=Release
cmake --build "$work/shuttle" --parallel 4
cmake --install "$work/shuttle" --prefix "$prefix"

# find_package, from C++ and from C.
for project in "$src/cmake/consumer_test" "$src/examples"; do
    build=$work/find_package-$(basename "$project")
    cmake -S "$project" -B "$build" -DCMAKE_PREFIX_PATH="$prefix"
    cmake --build "$build"
    ctest --test-dir "$build" --output-on-failure --no-tests=error
done

# pkg-config, no CMake on the consumer's side.
pc=$(find "$prefix" -name shuttle.pc)
PKG_CONFIG_PATH=$(dirname "$pc")
export PKG_CONFIG_PATH
for role in producer consumer; do
    # shellcheck disable=SC2046  # the flags are meant to split
    ${CC:-cc} "$src/examples/$role.c" -o "$work/$role" \
        $(pkg-config --cflags --libs shuttle) \
        "-Wl,-rpath,$(pkg-config --variable=libdir shuttle)"
done
sh "$src/examples/run_pair.sh" "$work/producer" "$work/consumer"

# add_subdirectory. shuttle must add no tests of its own to the consumer's.
build=$work/add_subdirectory
cmake -S "$src/cmake/consumer_test" -B "$build" -DSHUTTLE_SOURCE_DIR="$src"
cmake --build "$build" --parallel 4
ctest --test-dir "$build" --output-on-failure --no-tests=error
ctest --test-dir "$build" -N | grep -qx 'Total Tests: 2'
