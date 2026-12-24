# Every leg of the test matrix is one command; `make help` lists them. `test` and
# `tsan` run on this host. The -mac / -linux pairs are the two-platform harness,
# whose Linux half runs in a container. ASan and TSan cannot be linked together,
# hence a build tree each.
#
# --shm-size=512m: Docker's default 64 MB /dev/shm cannot hold the >100 MB
# segments implied by 50 MB payloads + the SRS 2x capacity rule; ftruncate/
# mmap would fail with a confusing ENOSPC/EINVAL.
#
# setarch -R on linux TSan runs: gcc-13 TSan is incompatible with Ubuntu 24.04's
# default ASLR entropy (vm.mmap_rnd_bits=32), so TSan runs with ASLR off there.
# setarch needs personality(2), which Docker's default seccomp profile blocks
# (ADDR_NO_RANDOMIZE arg is not on the allowlist), so the container TSan leg runs
# with seccomp=unconfined. Dev harness running our own code only.

IMAGE := shuttle-linux-dev
DOCKER_RUN := docker run --rm --shm-size=512m -v "$(CURDIR)":/work -w /work $(IMAGE)
DOCKER_RUN_TSAN := docker run --rm --shm-size=512m --security-opt seccomp=unconfined -v "$(CURDIR)":/work -w /work $(IMAGE)

# Settings for the native `test` and `tsan` targets. EXCLUDE is what CI leaves
# out: tests that assert latency and CPU figures, which only hold on a quiet
# machine.
BUILD ?= build
JOBS ?= $(shell getconf _NPROCESSORS_ONLN)
EXCLUDE ?= bench_g71|park_latency|wake_under_load|nocopy_cpu|trickle
CTEST_FLAGS = --output-on-failure $(if $(EXCLUDE),-E "$(EXCLUDE)")

.PHONY: help test tsan test-mac test-linux tsan-mac tsan-linux docker-image clean

help:
	@echo "On this machine (Linux or macOS):"
	@echo "  make test        build and test under ASan + UBSan"
	@echo "  make tsan        build and test under ThreadSanitizer"
	@echo "                   Both skip the timing-sensitive tests, as CI does;"
	@echo "                   add EXCLUDE= to run every test."
	@echo "Two-platform harness, every test included:"
	@echo "  make test-mac    ASan + UBSan, on macOS"
	@echo "  make tsan-mac    ThreadSanitizer, on macOS"
	@echo "  make test-linux  ASan + UBSan, in a glibc Linux container"
	@echo "  make tsan-linux  ThreadSanitizer, in a glibc Linux container"
	@echo "Other:"
	@echo "  make clean       remove build/"

test:
	cmake -B "$(BUILD)/native-asan" -DSHUTTLE_SAN=asan
	cmake --build "$(BUILD)/native-asan" --parallel $(JOBS)
	ctest --test-dir "$(BUILD)/native-asan" $(CTEST_FLAGS)

# setarch only where the entropy really is too high: containers commonly forbid
# the personality(2) call it makes.
tsan:
	cmake -B "$(BUILD)/native-tsan" -DSHUTTLE_SAN=tsan
	cmake --build "$(BUILD)/native-tsan" --parallel $(JOBS)
	bits=$$(cat /proc/sys/vm/mmap_rnd_bits 2>/dev/null || echo 0); \
	if [ "$$bits" -gt 28 ]; then run="setarch $$(uname -m) -R"; else run=; fi; \
	$$run ctest --test-dir "$(BUILD)/native-tsan" $(CTEST_FLAGS)

test-mac:
	cmake -B build/mac-asan -DSHUTTLE_SAN=asan
	cmake --build build/mac-asan -j
	ctest --test-dir build/mac-asan --output-on-failure

tsan-mac:
	cmake -B build/mac-tsan -DSHUTTLE_SAN=tsan
	cmake --build build/mac-tsan -j
	ctest --test-dir build/mac-tsan --output-on-failure

docker-image:
	docker build -t $(IMAGE) docker

test-linux: docker-image
	$(DOCKER_RUN) bash -c 'cmake -B build/linux-asan -DSHUTTLE_SAN=asan \
	  && cmake --build build/linux-asan -j \
	  && ctest --test-dir build/linux-asan --output-on-failure'

tsan-linux: docker-image
	$(DOCKER_RUN_TSAN) bash -c 'cmake -B build/linux-tsan -DSHUTTLE_SAN=tsan \
	  && cmake --build build/linux-tsan -j \
	  && setarch $$(uname -m) -R ctest --test-dir build/linux-tsan --output-on-failure'

clean:
	rm -rf build
