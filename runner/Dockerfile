# Sandbox image used to run students' code. Keep it small: the VPS has a 10 GB disk.
#   docker build -t agora-runner:latest runner/
FROM debian:bookworm-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      build-essential clang valgrind \
      libcriterion-dev libncurses-dev \
      python3 bc diffutils procps file less ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# Tests run under the host uid, unknown here: tests may register it so getpwuid/getgrgid find a name.
# The container is thrown away after each run.
RUN chmod 666 /etc/passwd /etc/group

# Coding-style checker (optional): put yours in runner/tools/, copy it here, then set AGORA_STYLE_COMMAND.
# COPY tools/my-checker /usr/local/bin/

# Graphical projects: CSFML to build, xvfb to run them on a virtual display (adds ~300 MB)
RUN apt-get update \
 && apt-get install -y --no-install-recommends libcsfml-dev xvfb xauth \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /work
