"""Shuttle example: consumer.c in Python. Reads what producer.c sends, in place.

    python3 consumer.py [/channel-name]

Needs the shuttle-ipc package and libshuttle_c; see README.md.
"""
import sys
import time

from shuttle_ipc import Channel, NotFound


def open_when_ready(name, timeout=30.0):
    """Attach to the channel, waiting for the producer to create it."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            return Channel.open(name)
        except NotFound:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def main():
    name = sys.argv[1] if len(sys.argv) > 1 else "/shuttle-example"
    count = 0
    with open_when_ready(name) as channel:
        Channel.unlink(name)  # both sides are attached; see consumer.c
        while True:
            with channel.acquire_read() as payload:  # a memoryview, not a copy
                if len(payload) == 0:  # end of stream; see producer.c
                    break
                with payload.cast("f") as x:
                    print("tensor {}: {} floats, mean {:.2f}".format(
                        count, len(x), sum(x) / len(x)))
            count += 1
    print("consumer: received {} tensors".format(count))


if __name__ == "__main__":
    main()
