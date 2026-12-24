/* Shuttle example, consumer side: read float32 tensors from producer.c in
 * place, without copying them out of shared memory.
 *
 *   ./shuttle_example_consumer [/channel-name]
 */
#define _POSIX_C_SOURCE 200809L /* nanosleep */

#include <shuttle/shuttle_c.h>

#include <stdio.h>
#include <time.h>

enum { OPEN_ATTEMPTS = 3000, OPEN_RETRY_MS = 10 }; /* about 30 seconds */

/* Attach to the channel, waiting for the producer to create it if need be. Only
 * NOT_FOUND means "not yet"; any other error would still be there next time. */
static shuttle_channel* open_when_ready(const char* name, int* err) {
    const struct timespec pause = {0, OPEN_RETRY_MS * 1000000L};
    for (int attempt = 0; attempt < OPEN_ATTEMPTS; ++attempt) {
        shuttle_channel* ch = shuttle_open(name, err);
        if (ch != NULL || *err != SHUTTLE_ERR_NOT_FOUND) return ch;
        nanosleep(&pause, NULL);
    }
    return NULL;
}

/* Returns the number of tensors received, or a negative Shuttle error. */
static int receive_all(shuttle_channel* ch) {
    for (int count = 0;; ++count) {
        /* Borrow the next message where it lies, waiting until there is one.
         * If the producer dies this returns SHUTTLE_ERR_PEER_DEAD after a few
         * seconds instead of waiting forever. */
        const void* payload = NULL;
        size_t bytes = 0;
        int rc = shuttle_acquire_read(ch, &payload, &bytes, 0);
        if (rc < 0) return rc;

        const int end_of_stream = bytes == 0; /* see producer.c */
        if (!end_of_stream) {
            const float* x = payload;
            const size_t n = bytes / sizeof *x;
            double sum = 0;
            for (size_t i = 0; i < n; ++i) sum += x[i];
            printf("tensor %d: %zu floats, mean %.2f\n", count, n,
                   sum / (double)n);
        }

        /* Give the space back. `payload` is invalid from here on: the producer
         * may already be writing the next tensor over it. */
        rc = shuttle_release_read(ch);
        if (rc < 0) return rc;
        if (end_of_stream) return count;
    }
}

int main(int argc, char** argv) {
    const char* name = argc > 1 ? argv[1] : "/shuttle-example";

    int err = 0;
    shuttle_channel* ch = open_when_ready(name, &err);
    if (ch == NULL) {
        fprintf(stderr, "consumer: cannot open %s (error %d)\n", name, err);
        return 1;
    }

    /* A channel has exactly one consumer, so once we are attached nobody needs
     * the name any more. Removing it now rather than at the end means nothing
     * is left behind if either side crashes; both keep their mapping, and the
     * memory is freed when the last one closes. */
    int rc = shuttle_unlink(name);
    if (rc < 0) fprintf(stderr, "consumer: unlink failed (error %d)\n", rc);

    const int count = receive_all(ch);
    shuttle_close(ch);

    if (count < 0) {
        fprintf(stderr, "consumer: receive failed (error %d)\n", count);
        return 1;
    }
    printf("consumer: received %d tensors\n", count);
    return rc < 0;
}
