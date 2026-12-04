# A "seat": one game running on a virtual screen, streamed to the browser with noVNC. Windows games run
# in Wine; ScummVM games run in the native Linux ScummVM; Windows 9x games (eXoWin9x) boot Windows 98
# in DOSBox-X.
# Arch's Wine is built in WoW64 mode, so 32-bit games run without 32-bit Linux libraries.

# DOSBox-X isn't packaged for Arch, so it's built here (the same release eXoWin9x was tested with).
FROM archlinux:latest AS dosbox-x
ARG DOSBOX_X_TAG=dosbox-x-v2026.10.01
RUN pacman -Syu --noconfirm --needed --disable-sandbox base-devel git automake autoconf libtool nasm \
      sdl2-compat sdl2_net libpcap libslirp fluidsynth ffmpeg libxkbfile libxrandr freetype2 ncurses alsa-lib libpng zlib
RUN git clone --depth 1 --branch ${DOSBOX_X_TAG} https://github.com/joncampbell123/dosbox-x.git /src \
 && cd /src && ./autogen.sh && ./configure --enable-sdl2 --prefix=/usr && make -j"$(nproc)" \
 && make install DESTDIR=/out

FROM archlinux:latest

RUN pacman -Syu --noconfirm --disable-sandbox \
      wine tigervnc unshield libarchive xdotool xorg-xdpyinfo xorg-xrandr ttf-liberation python python-pip \
      pulseaudio libpulse socat \
      scummvm soundfont-fluid mesa \
      sdl2-compat sdl2_net libpcap libslirp fluidsynth ffmpeg libxkbfile freetype2 \
 && pacman -Scc --noconfirm \
 && rm -rf /var/cache/pacman/pkg/*

# websockify bridges the browser's WebSocket to VNC; the noVNC viewer itself is served by the app.
ARG WEBSOCKIFY_VERSION=0.13.0
RUN python -m venv /opt/websockify \
 && /opt/websockify/bin/pip install --no-cache-dir websockify==${WEBSOCKIFY_VERSION}

# Sound: the game plays into a PulseAudio null sink, which start-seat streams to the browser.
# ALSA's default is a null device as a fallback, so a game never fails for lack of a sound card.
RUN printf 'pcm.!default { type null }\nctl.!default { type hw card 0 }\n' > /etc/asound.conf

COPY --from=dosbox-x /out/usr/ /usr/

RUN useradd -m -u 1000 player && install -d -o player -g player /home/player/.wine
ENV WINEPREFIX=/home/player/.wine WINEDEBUG=-all DISPLAY=:1 XDG_RUNTIME_DIR=/tmp/runtime-player \
    WINEDLLOVERRIDES="mscoree,mshtml="
COPY --chmod=755 start-seat.sh /usr/local/bin/start-seat
COPY --chmod=755 seat-agent.py /usr/local/bin/seat-agent
USER player
WORKDIR /home/player
ENV GAMES_ROOT=/games
EXPOSE 6080 6081 6082 7000
ENTRYPOINT ["/usr/local/bin/start-seat"]
CMD ["/usr/local/bin/seat-agent"]
