# Examples

A producer sends eight float32 tensors through shared memory; a consumer reads
each one in place. `producer.c` and `consumer.c` use the C ABI
(`shuttle/shuttle_c.h`), and `consumer.py` is the same consumer in Python.

They cover what a real pair of programs needs: errors checked on every call, a
consumer that waits for its producer to appear, an agreed end of stream (a
zero-length message), and no shared memory left behind.

## Run them

From the repository root:

```sh
cmake -B build
cmake --build build -j --target shuttle_example_producer shuttle_example_consumer
./build/examples/shuttle_example_consumer &
./build/examples/shuttle_example_producer
```

Either side can start first. If a consumer is never run, the channel stays in
shared memory, and the next producer reports that it already exists; running the
consumer once clears it.

The Python consumer needs [`shuttle-ipc`](../bindings/python/README.md):

```sh
pip install ./bindings/python
./build/examples/shuttle_example_producer
SHUTTLE_C_LIB=$PWD/build/libshuttle_c.so python3 examples/consumer.py
```

On macOS the library is `libshuttle_c.dylib`.

## Build against an installed Shuttle

This directory is also a standalone project that uses `find_package(shuttle)`:

```sh
cmake --install build --prefix "$HOME/shuttle"
cmake -S examples -B build/examples-installed -DCMAKE_PREFIX_PATH="$HOME/shuttle"
cmake --build build/examples-installed
ctest --test-dir build/examples-installed
```

Without CMake, let pkg-config supply the flags:

```sh
export PKG_CONFIG_PATH="$HOME/shuttle/lib/pkgconfig"   # lib64/ or lib/<arch>/ on some systems
cc examples/producer.c -o producer $(pkg-config --cflags --libs shuttle) \
    -Wl,-rpath,"$(pkg-config --variable=libdir shuttle)"
./producer
```

The `-rpath` tells the program where to find the library when it runs. It is not
needed if Shuttle is installed where the system already looks.

`run_pair.sh` is the automated check that `ctest` runs; it is not needed to use
the examples.
