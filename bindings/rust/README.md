# Rust bindings

Two crates for [Shuttle](../../README.md), a shared-memory message channel
between one producer process and one consumer process. The consumer can read a
message where it lies in shared memory, without copying it.

- [`shuttle`](shuttle): the safe API. Use this one.
- [`shuttle-sys`](shuttle-sys): the raw C declarations.

They need Rust 1.64 or newer and have no other dependencies. They are not
published on crates.io; use them from a clone of this repository.

## Install

Build the C library first:

```sh
cmake -B build -S .
cmake --build build --target shuttle_c
```

Then add the crate to your `Cargo.toml`:

```toml
[dependencies]
shuttle = { path = "/path/to/shuttle-repo/bindings/rust/shuttle" }
```

Building needs `SHUTTLE_LIB_DIR`, and running needs `LD_LIBRARY_PATH`
(`DYLD_LIBRARY_PATH` on macOS). Both are the absolute path of the directory that
holds the C library:

```sh
export SHUTTLE_LIB_DIR=/path/to/shuttle-repo/build
export LD_LIBRARY_PATH=$SHUTTLE_LIB_DIR
cargo run
```

You need neither if the library is installed where the system finds it.

## Example

```rust
use shuttle::Channel;

fn main() -> shuttle::Result<()> {
    let mut producer = Channel::create("/demo", 1 << 20, 1 << 16)?.into_producer();
    let mut consumer = Channel::open("/demo")?.into_consumer(); // normally in another process

    producer.write(b"hello")?;
    println!("{:?}", consumer.read_owned()?); // copied into a Vec

    producer.write(b"no copy")?;
    let msg = consumer.acquire_read()?;       // borrowed from shared memory
    println!("{} bytes, first is {}", msg.len(), msg.as_slice()[0]);
    drop(msg);                                // gives the memory back

    Channel::unlink("/demo")                  // removes the name
}
```

The arguments of `create` are the name, the capacity in bytes and the largest
message in bytes. The capacity must be at least the largest message plus 8.
Allow room for several messages, or the producer will wait for the consumer
after each one.

## Zero-copy

**Reading.** `acquire_read` returns a `Borrowed` message, and dropping it
releases the memory. Keeping a slice past that point, or acquiring a second
message before it, does not compile. To see whether another message is waiting,
call `msg.peek_next()`.

**Writing.** `acquire_write` reserves a span to fill in place:

```rust
let mut span = producer.acquire_write(4096)?;
span.as_mut_slice()[..5].copy_from_slice(b"hello");
span.commit(5)?;                              // sends the first 5 bytes
```

A reservation cannot be cancelled. If you drop one without committing it,
nothing is sent, and further writes return `Error::InvalidArgs` until you call
`producer.commit_write(0)`, which sends an empty message.

## Waiting

Calls wait by default. The `try_` variants return `Error::WouldBlock` instead,
and `write_or_drop` discards the message if there is no room.

A silent peer is taken for dead: a waiting call returns `Error::PeerDead` after
about 5 seconds without a sign of life from the other side. A process that is
alive but has nothing to send should call `keepalive()` every second or so.

## What the compiler does not check

- **One producer and one consumer per channel.** Opening the same name twice and
  taking the same role on both handles compiles, and corrupts the channel.
- **Threads.** `Producer` and `Consumer` are not `Send`, because the C API makes
  no promise about threads. Open each one on the thread that uses it.

## More

- `cargo doc --open -p shuttle` for the full Rust API, including file-backed
  channels, statistics and page-aligned payloads.
- [docs/API.md](../../docs/API.md) for the underlying C API and the meaning of
  each error code.

`shuttle-sys` is written by hand rather than generated with bindgen, which would
need libclang. `shuttle-sys/tests/header.rs` checks it against the C header.

## Tests

```sh
SHUTTLE_LIB_DIR=$PWD/build cargo test --manifest-path bindings/rust/Cargo.toml
```
