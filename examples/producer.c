/* Shuttle example, producer side: send a few float32 tensors to consumer.c (or
 * consumer.py) without copying them.
 *
 *   ./shuttle_example_producer [/channel-name]
 *
 * This side creates the channel. The two programs can be started in either
 * order. */
#include <shuttle/shuttle_c.h>

#include <stddef.h>
#include <stdio.h>

enum { TENSOR_COUNT = 8, TENSOR_FLOATS = 1024 };

#define TENSOR_BYTES (TENSOR_FLOATS * sizeof(float))

/* Room for the whole stream, so this program can finish before the consumer
 * even starts. With a smaller ring nothing is lost: shuttle_acquire_write just
 * waits until the consumer has made room. */
#define RING_BYTES ((size_t)1 << 20)

static int send_tensor(shuttle_channel* ch, int index) {
    /* Reserve space inside the shared memory itself... */
    void* span = NULL;
    int rc = shuttle_acquire_write(ch, &span, TENSOR_BYTES, 0);
    if (rc < 0) return rc;

    /* ...produce the data directly into it... */
    float* x = span;
    for (int i = 0; i < TENSOR_FLOATS; ++i) x[i] = (float)(index * 100 + i % 2);

    /* ...and publish it. The consumer sees nothing before this call, and `span`
     * must not be touched after it. */
    return shuttle_commit_write(ch, TENSOR_BYTES);
}

/* A channel is a stream of messages and has no "closed" state, so the two sides
 * have to agree on how the stream ends. Here, a zero-length message ends it. */
static int send_end_of_stream(shuttle_channel* ch) {
    return shuttle_write(ch, "", 0, 0);
}

int main(int argc, char** argv) {
    const char* name = argc > 1 ? argv[1] : "/shuttle-example";

    int err = 0;
    shuttle_channel* ch = shuttle_create(name, RING_BYTES, TENSOR_BYTES, &err);
    if (ch == NULL) {
        fprintf(stderr, "producer: cannot create %s (error %d)\n", name, err);
        if (err == SHUTTLE_ERR_EXISTS) {
            fprintf(stderr, "producer: an earlier stream is still there; run "
                            "the consumer to drain and remove it\n");
        }
        return 1;
    }

    /* Test for `rc < 0`, not `rc != SHUTTLE_OK`: every error is negative, but
     * not every positive value is an error. */
    int rc = SHUTTLE_OK;
    for (int i = 0; i < TENSOR_COUNT && rc >= 0; ++i) rc = send_tensor(ch, i);
    if (rc >= 0) rc = send_end_of_stream(ch);

    /* Closing detaches this process only. The channel and the messages in it
     * stay until its name is unlinked, which the consumer does. */
    shuttle_close(ch);

    if (rc < 0) {
        fprintf(stderr, "producer: send failed (error %d)\n", rc);
        shuttle_unlink(name); /* don't leave half a stream behind */
        return 1;
    }
    printf("producer: sent %d tensors\n", TENSOR_COUNT);
    return 0;
}
