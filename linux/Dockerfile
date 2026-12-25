# Test image for bloomcall's Linux sandbox. Run with:
#   docker run --rm --security-opt seccomp=unconfined --security-opt apparmor=unconfined --security-opt systempaths=unconfined \
#     -v "$PWD":/src:ro bloomcall-linux sh -c 'cp -r /src /tmp/b && cd /tmp/b && python3 -m pytest -q -p no:cacheprovider'
# The shell as PID 1 reaps exited bwrap processes; pytest as PID 1 does not, and the leftover-process checks fail.
FROM ubuntu:24.04
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      python3 python3-pytest git bubblewrap ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN useradd -m tester && git config --system --add safe.directory '*'
USER tester
