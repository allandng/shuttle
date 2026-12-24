"""Regression tests for misuse the binding has to survive.

Each of these crashed the interpreter, served stale bytes, lost a message, or
did the wrong thing silently. The ones that used to crash run in a child
process, so a relapse is a test failure rather than a dead test run.
"""
import array
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import textwrap
import threading
import time

import pytest

import shuttle_ipc
from shuttle_ipc import Channel

try:
    LIBRARY = shuttle_ipc.load_library()
except shuttle_ipc.LibraryNotFoundError as exc:  # pragma: no cover
    pytest.skip("libshuttle_c unavailable: {}".format(exc),
                allow_module_level=True)

CAPACITY = 1 << 20
MAX_PAYLOAD = 1 << 16
PACKAGE_ROOT = str(pathlib.Path(shuttle_ipc.__file__).resolve().parent.parent)

_counter = [0]


def unique_name():
    _counter[0] += 1
    return "/sh-pr-{}-{}".format(os.getpid() % 100000, _counter[0])


@pytest.fixture
def pair():
    name = unique_name()
    producer = Channel.create(name, CAPACITY, MAX_PAYLOAD)
    consumer = Channel.open(name)
    Channel.unlink(name)
    yield producer, consumer
    consumer.close()
    producer.close()


def run_child(body, **env):
    """Run ``body`` in a fresh interpreter and return the CompletedProcess."""
    prelude = textwrap.dedent("""
        import gc, os, signal, threading, time
        import shuttle_ipc
        from shuttle_ipc import Channel
        name = "/sh-pc-%d" % os.getpid()
        producer = Channel.create(name, {}, {})
        consumer = Channel.open(name)
        Channel.unlink(name)
    """).format(CAPACITY, MAX_PAYLOAD)
    return run_python(prelude + textwrap.dedent(body), **env)


def run_python(code, **env):
    full = dict(os.environ, SHUTTLE_C_LIB=LIBRARY.path,
                PYTHONPATH=PACKAGE_ROOT, PYTHONDONTWRITEBYTECODE="1")
    full.update(env)
    return subprocess.run([sys.executable, "-c", code], env=full, timeout=60,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          universal_newlines=True)


def assert_child_ok(proc, expected):
    assert proc.returncode == 0, proc.stdout
    assert proc.stdout.strip() == expected


# --- nothing derived from a view may dangle ---------------------------------
#
# memoryview.release() does not reach a slice of that view or an array built on
# it, so close() used to unmap the segment under them: a segfault on next use.


@pytest.mark.parametrize("derive", ["view[2:5]", "memoryview(view)[2:5]"])
def test_view_derivatives_survive_close(derive):
    assert_child_ok(run_child("""
        producer.write(b"abcdefgh")
        view = consumer.acquire_read().view
        derived = {}
        consumer.close()
        print(bytes(derived))
    """.format(derive)), "b'cde'")


def test_numpy_array_survives_close():
    pytest.importorskip("numpy")
    assert_child_ok(run_child("""
        import numpy as np
        producer.write(bytes(range(10)))
        arr = np.frombuffer(consumer.acquire_read().view, dtype=np.uint8)
        consumer.close()
        print(arr.sum())
    """), "45")


def test_slice_survives_a_garbage_collected_channel():
    """No close() at all: the last reference to the channel just goes away."""
    assert_child_ok(run_child("""
        producer.write(b"abcdefgh")
        derived = consumer.acquire_read().view[2:5]
        del consumer
        gc.collect()
        print(bytes(derived))
    """), "b'cde'")


def test_slice_survives_a_garbage_collected_library():
    """The library must not be dlclosed while a mapping it owns is in use."""
    assert_child_ok(run_child("""
        name = name + "x"
        lib = shuttle_ipc.load_library(os.environ["SHUTTLE_C_LIB"])
        a = Channel.create(name, 4096, 64, library=lib)
        b = Channel.open(name, library=lib)
        Channel.unlink(name, library=lib)
        a.write(b"abcdefgh")
        derived = b.acquire_read().view[2:5]
        del a, b, lib
        gc.collect()
        print(bytes(derived))
        del derived
        gc.collect()
    """), "b'cde'")


def test_writable_slice_survives_close():
    assert_child_ok(run_child("""
        derived = producer.acquire_write(8).view[2:5]
        producer.close()
        derived[:] = b"xyz"
        print("alive")
    """), "alive")


@pytest.mark.skipif(not os.path.exists("/proc/self/maps"),
                    reason="needs /proc/self/maps")
def test_close_unmaps_at_once_and_a_slice_only_postpones_it():
    name = unique_name()

    def mappings():
        with open("/proc/self/maps") as maps:
            return sum(name[1:] in line for line in maps)

    producer = Channel.create(name, CAPACITY, MAX_PAYLOAD)
    consumer = Channel.open(name)
    Channel.unlink(name)
    assert mappings() == 2

    producer.write(b"abcdefgh")
    borrow = consumer.acquire_read()
    derived = borrow.view[2:5]
    consumer.close()
    assert borrow.released
    assert mappings() == 2     # the slice still needs it
    del derived
    assert mappings() == 1     # ...and nothing else did

    borrow = producer.acquire_write(8)
    producer.close()           # a borrow with no derivatives postpones nothing
    assert borrow.released
    assert mappings() == 0


# --- close() and other threads ----------------------------------------------


def test_close_while_another_thread_is_blocked():
    """Used to unmap the segment under the blocked call."""
    assert_child_ok(run_child("""
        result = []
        reader = threading.Thread(target=lambda: result.append(consumer.read()))
        reader.start()
        time.sleep(0.3)
        consumer.close()
        time.sleep(0.2)
        producer.write(b"late")
        reader.join()
        print(result)
    """), "[b'late']")


def test_borrow_acquired_across_a_close_is_still_usable(pair):
    producer, consumer = pair
    borrows = []
    thread = threading.Thread(
        target=lambda: borrows.append(consumer.acquire_read(timeout=10)))
    thread.start()
    time.sleep(0.1)
    consumer.close()
    producer.write(b"late")
    thread.join()
    with borrows[0] as view:
        assert bytes(view) == b"late"


def test_concurrent_close_frees_once():
    assert_child_ok(run_child("""
        import sys
        sys.setswitchinterval(1e-6)
        for i in range(300):
            ch = Channel.create(name + str(i), 4096, 64)
            Channel.unlink(name + str(i))
            barrier = threading.Barrier(4)
            def close():
                barrier.wait()
                ch.close()
            threads = [threading.Thread(target=close) for _ in range(4)]
            [t.start() for t in threads]
            [t.join() for t in threads]
        print("ok")
    """), "ok")


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_closing_in_a_forked_child_leaves_the_parent_alone():
    assert_child_ok(run_child("""
        producer.write(b"one")
        borrow = consumer.acquire_read()
        pid = os.fork()
        if pid == 0:
            consumer.close()
            producer.close()
            os._exit(0)
        os.waitpid(pid, 0)
        print(borrow.tobytes(), end=" ")
        borrow.release()
        producer.write(b"two")
        print(consumer.read())
    """), "b'one' b'two'")


# --- misuse that went unnoticed ---------------------------------------------


@pytest.mark.parametrize("kwargs", [{}, {"max_len": 100}])
def test_read_during_a_borrow_is_rejected(pair, kwargs):
    """It used to return the BORROWED message and release it behind the
    guard's back, leaving a live view over bytes the producer could reuse."""
    producer, consumer = pair
    producer.write(b"first")
    producer.write(b"second")
    with consumer.acquire_read() as view:
        with pytest.raises(shuttle_ipc.InvalidArgs):
            consumer.read(**kwargs)
        assert bytes(view) == b"first"
    assert consumer.read(**kwargs) == b"second"


def test_write_during_a_reservation_says_why(pair):
    producer, consumer = pair
    with pytest.raises(KeyError):
        with producer.acquire_write(8):
            raise KeyError("filling the span failed")
    for kwargs in ({}, {"nonblock": True}, {"drop_newest": True}):
        with pytest.raises(shuttle_ipc.InvalidArgs, match="reservation"):
            producer.write(b"x", **kwargs)
    # The documented way out: an empty message, then business as usual.
    producer.commit_write(0)
    producer.write(b"x")
    assert consumer.read() == b""
    assert consumer.read() == b"x"


def test_an_oversized_commit_leaves_the_reservation_usable(pair):
    producer, consumer = pair
    reservation = producer.acquire_write(4)
    with pytest.raises(ValueError):
        reservation.commit(5)
    reservation.view[:] = b"good"
    reservation.commit()
    assert consumer.read() == b"good"


@pytest.mark.parametrize("name", ["/sh-nul\0tail", b"/sh-nul\0tail"])
def test_nul_in_a_name_is_rejected(name, tmp_path):
    """C stops at the NUL, so this used to create and unlink "/sh-nul"."""
    with pytest.raises(shuttle_ipc.InvalidArgs):
        Channel.create(name, CAPACITY, MAX_PAYLOAD)
    with pytest.raises(shuttle_ipc.InvalidArgs):
        Channel.open(name)
    with pytest.raises(shuttle_ipc.InvalidArgs):
        Channel.unlink(name)
    for operation in (Channel.open_file, Channel.unlink_file):
        with pytest.raises(shuttle_ipc.InvalidArgs):
            operation(str(tmp_path / "a\0b"))
    with pytest.raises(shuttle_ipc.InvalidArgs):
        Channel.create_file(str(tmp_path / "a\0b"), CAPACITY, MAX_PAYLOAD)
    assert os.listdir(str(tmp_path)) == []


def test_file_channels_accept_pathlib(tmp_path):
    path = tmp_path / "chan.seg"
    with Channel.create_file(path, CAPACITY, MAX_PAYLOAD) as producer:
        with Channel.open_file(path) as consumer:
            producer.write(b"via Path")
            assert consumer.read() == b"via Path"
    shuttle_ipc.unlink_file(path)
    assert not path.exists()


# --- interrupts ---------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_ctrl_c_during_read_does_not_lose_the_message():
    """The interrupt is delivered once the blocked call returns — by which
    time a message has arrived. It has to still be there afterwards."""
    assert_child_ok(run_child("""
        def later():
            time.sleep(0.3)
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.2)
            producer.write(b"precious")
        threading.Thread(target=later).start()
        try:
            consumer.read()
        except KeyboardInterrupt:
            print("interrupted", end=" ")
        print(consumer.read(nonblock=True))
    """), "interrupted b'precious'")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_ctrl_c_is_prompt_with_a_timeout():
    proc = run_child("""
        threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGINT)).start()
        start = time.monotonic()
        try:
            consumer.read(timeout=30)
        except KeyboardInterrupt:
            print(time.monotonic() - start < 5)
    """)
    assert_child_ok(proc, "True")


def test_blocked_read_lets_other_threads_run(pair):
    producer, consumer = pair
    result = []
    reader = threading.Thread(target=lambda: result.append(consumer.read()))
    reader.start()
    time.sleep(0.05)
    producer.write(b"x")  # only possible if the reader dropped the GIL
    reader.join(5)
    assert result == [b"x"]


# --- payload types ------------------------------------------------------------


@pytest.mark.parametrize("data, expected", [
    (bytearray(b"abc"), b"abc"),
    (memoryview(b"abcdef")[1:4], b"bcd"),
    (memoryview(bytes(range(8))).cast("I"), bytes(range(8))),
    (array.array("B", [1, 2, 3]), b"\x01\x02\x03"),
    (b"", b""),
    (bytearray(), b""),
    (memoryview(b""), b""),
])
def test_write_accepts_any_contiguous_buffer(pair, data, expected):
    producer, consumer = pair
    producer.write(data)
    assert consumer.read() == expected


@pytest.mark.parametrize("data, error", [
    (memoryview(b"abcdef")[::2], (ValueError, BufferError)),
    ("text", TypeError),
    (5, TypeError),
    (None, TypeError),
])
def test_write_rejects_what_it_cannot_copy(pair, data, error):
    producer, consumer = pair
    with pytest.raises(error):
        producer.write(data)
    assert consumer.peek_next() is None


def test_write_accepts_numpy(pair):
    np = pytest.importorskip("numpy")
    producer, consumer = pair
    grid = np.arange(12, dtype=np.int32).reshape(3, 4)
    grid.flags.writeable = False
    producer.write(grid)
    assert consumer.read() == grid.tobytes()
    producer.write(np.zeros((0, 4)))
    assert consumer.read() == b""
    with pytest.raises(ValueError):
        producer.write(grid[:, ::2])


def test_a_failed_write_does_not_pin_the_payload(pair):
    """The traceback used to hold the export, so appending to the bytearray in
    the handler raised BufferError."""
    producer, _ = pair
    data = bytearray(MAX_PAYLOAD)
    with pytest.raises(shuttle_ipc.WouldBlock) as excinfo:
        while True:
            producer.write(data, nonblock=True)
    data += b"more"
    assert excinfo.value.code == shuttle_ipc.ERR_WOULD_BLOCK


# --- library discovery ----------------------------------------------------------


@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="LD_LIBRARY_PATH")
def test_library_path_is_searched_without_a_toolchain(tmp_path):
    """find_library honors LD_LIBRARY_PATH only by running `ld`, which a slim
    image does not ship."""
    target = tmp_path / "libshuttle_c.so.1"
    shutil.copy(LIBRARY.path, str(target))
    proc = run_python("import shuttle_ipc; print(shuttle_ipc.load_library().path)",
                      SHUTTLE_C_LIB="", PATH="/nonexistent",
                      LD_LIBRARY_PATH="/nowhere:" + str(tmp_path))
    assert_child_ok(proc, str(target))


def test_a_missing_library_says_what_to_do(monkeypatch):
    for var in ("SHUTTLE_C_LIB", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(shuttle_ipc._ffi.ctypes.util, "find_library",
                        lambda name: None)
    with pytest.raises(shuttle_ipc.LibraryNotFoundError) as excinfo:
        shuttle_ipc.resolve_library_path()
    assert "SHUTTLE_C_LIB" in str(excinfo.value)
    assert "cmake" in str(excinfo.value)


def test_a_library_that_is_not_shuttle_is_refused_at_load():
    import _cffi_backend  # any shared object we know is there
    with pytest.raises(shuttle_ipc.LibraryNotFoundError,
                       match="not libshuttle_c"):
        shuttle_ipc.load_library(_cffi_backend.__file__)
