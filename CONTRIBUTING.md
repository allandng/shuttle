# Contributing

Shuttle is a small, deliberately narrow library: one-way channels between two
processes on the same machine, over shared memory, with a frozen C ABI. Most of
the rules below exist because something in the segment or the ABI is a published
contract that other people's processes depend on. Read them before touching
`include/shuttle/`.
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) explains how the library works, and
[docs/ROADMAP.md](docs/ROADMAP.md) lists what is wanted and what has been
rejected. Report security problems as described in [SECURITY.md](SECURITY.md),
not in a public issue.

## Build and test

```sh
cmake -B build -DSHUTTLE_SAN=asan
cmake --build build -j
ctest --test-dir build --output-on-failure
```

`-DSHUTTLE_SAN=tsan` gives the ThreadSanitizer build; it needs its own build
directory, since ASan and TSan cannot be linked into the same binary. A change
is not done until it is green under **both**.

If a TSan binary built with gcc stops at startup with `FATAL: ThreadSanitizer:
unexpected memory mapping`, the kernel's address randomization is too wide for
it. Run `ctest` under `setarch $(uname -m) -R`, or set
`sudo sysctl -w vm.mmap_rnd_bits=28` as CI does.

A handful of tests measure latency percentiles and CPU ratios. They are only
meaningful on quiet, controlled hardware and will flap on a laptop with a
browser open or on a shared CI runner. Exclude them the way CI does:

```sh
ctest --test-dir build --output-on-failure \
  -E "bench_g71|park_latency|wake_under_load|nocopy_cpu|trickle"
```

The cross-language FFI tests additionally need `python3` + `cffi` and `rustc`.

### Bindings and fuzzers

These are not part of `ctest`. Build `shuttle_c` first, then run what you
touched:

```sh
# Python package
pip install -e 'bindings/python[test]'
SHUTTLE_C_LIB=$PWD/build/libshuttle_c.so python3 -m pytest bindings/python/tests

# Rust crates, including the examples that must not compile
(cd bindings/rust && SHUTTLE_LIB_DIR=$PWD/../../build cargo test)

# Fuzzers (clang only)
CC=clang CXX=clang++ cmake -B build-fuzz -DSHUTTLE_FUZZ=ON -DSHUTTLE_BUILD_TESTS=OFF
cmake --build build-fuzz -j
```

Use the `.dylib` name on macOS. Change a fuzz harness if you change the ring
logic or `validate_header`.

### The two-platform harness

On a Mac with Docker, `make` wraps the four legs so each is one command: native
macOS plus a glibc Linux container, under each sanitizer.

```sh
make test-mac      # native ASan/UBSan
make test-linux    # same suite in the container (--shm-size=512m)
make tsan-mac
make tsan-linux
```

Linux is the hard-guarantee platform; macOS crash recovery is best-effort by
design. A change that touches parking, crash recovery, or the platform seam
needs all four legs, not just the one you develop on. CI runs all four on a pull
request.

## Formatting

`.clang-format` describes the style already in the tree — it was derived from
the source, not imposed on it, and running it over the existing files is close
to a no-op: it changes a few lines in many of them. CI does not check
formatting. Format the code you touch, and leave unrelated lines alone:

```sh
clang-format -i <files you changed>
```

Do not sweep the whole tree. Wholesale reformatting buries real history.

## The rules that are not negotiable

**The C ABI is frozen, and changes are additive only.** The eleven v1 functions
([listed in docs/API.md](docs/API.md#abi-versions)) in
`include/shuttle/shuttle_c.h` keep their signatures and their semantics forever.
New capability arrives as a *new
symbol* — that is what `shuttle_create_ex` is — never as a changed parameter
list, a repurposed argument, or a tightened precondition. Errors are plain
integers; no exception may cross the boundary, which is why every ABI entry
point wraps its body in `try`. Every `SHUTTLE_*` constant mirrors a
`shuttle::Err` / flag value in `src/shuttle_c.cpp` under a `static_assert`; if
you add a code or a flag bit, add the mirroring assert in the same commit so
the two can never drift.

**The segment layout is frozen.** Field offsets in `ChannelHeader` are an ABI
contract between processes that may be built from different versions of this
library. Moving, resizing, or reordering a field is a break and must bump
`kVersion`. The `static_assert(offsetof(...))` block in `header.hpp` is the
enforcement — keep it in step with any field you add.

**Unknown flag bits must be ignored by openers.** `ChannelHeader::flags` is the
additive extension point: the creator writes the whole word once, in the cold
identity block, before the release-store that publishes `init_state`, and it is
immutable after. An opener acts only on bits it knows and silently ignores the
rest, so a new bit does *not* by itself need a `kVersion` bump. Correspondingly,
the creator masks `create_flags` down to the known set — an unknown bit must
never be persisted into the segment.

The exception is a flag that changes how bytes are laid out. An old opener would
ignore the bit and misread the data, so the flag must also change something every
opener checks exactly. `SHUTTLE_CREATE_STATS` changes the layout version, and
`SHUTTLE_CREATE_ALIGNED_SPANS` changes `data_offset`.

**`platform.hpp` is the only file allowed to `#ifdef` on platform.** Every
macOS-vs-Linux divergence — robust mutexes, timedwait clocks, shm name limits,
one-shot `ftruncate`, futex vs wait-on-address, THP advice — gets an interface
in the seam with two implementations behind it. If you find yourself reaching
for `__APPLE__` anywhere else, the seam is missing a function; add it there.
Tests, tools and benchmarks follow the same rule. The one exception is
`tests/windows_smoke.cpp`, which is an empty stub anywhere but Windows.

This holds for the experimental Windows backend too: it is a third branch
(`_WIN32` → `SHUTTLE_PLATFORM_WINDOWS`) *inside* `platform.hpp` and nowhere
else. `src/`, `spsc.hpp`, and `header.hpp` must stay free of `_WIN32` — even the
header's park block is a seam-provided type (`ParkArea`), not a pthread type, so
the header carries no platform `#ifdef` and its POSIX offsets never move (a
hard-coded compile-time assert guards that). Windows is compile- + smoke-tested
in a `windows-latest` CI job and is explicitly **not at parity** (the
crash tests and the rest of the `posix_spawn` gate suite are POSIX-only); see
[docs/ROADMAP.md](docs/ROADMAP.md#windows-to-parity). Keep it honest: do not
label a Windows path "supported", and do not weaken a POSIX guarantee to make
the Windows one look closer than it is.

## Testing philosophy

The build was driven gate by gate under one rule: **one new variable per
phase**. Data-structure logic was proven before concurrency was introduced,
concurrency before IPC, memory ordering before wake mechanics, wake mechanics
before crash recovery. When something failed, there was exactly one new thing
it could be.

Contributions are expected to hold that line. A patch that adds a feature *and*
a new concurrency mechanism *and* a new platform path in one step is not
reviewable in this codebase — split it. Prefer tests that verify an invariant
after every operation over tests that check a final answer, and where a test
claims to prove something subtle, make it demonstrate that it *can fail*: the
robust-mutex test ships a deliberately buggy recovery path that leaves the
mutex `ENOTRECOVERABLE`, because a crash-recovery test that always passes
proves nothing. See
[What the tests establish](docs/ARCHITECTURE.md#what-the-tests-establish) for
what the existing suite covers.

Multi-process tests use `posix_spawn`, never `fork` without `exec` — forking a
process with a locked pshared mutex or a sanitizer runtime attached produces
failures that are not the bug you are hunting.

## Before you open a pull request

- The tests pass under both sanitizers.
- [CHANGELOG.md](CHANGELOG.md) has an entry under `[Unreleased]` for anything a
  user would notice.
- [docs/API.md](docs/API.md) matches the code if you changed behavior in the C
  ABI, and the Python and Rust packages cover any new symbol or constant.
- A new measurement goes in [docs/EXPERIMENTS.md](docs/EXPERIMENTS.md) with its
  date, host and command. Do not edit the numbers in old entries.
