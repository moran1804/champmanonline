#!/bin/sh
# Seat start-up: virtual screen (TigerVNC) → noVNC bridge (:6080) → sound stream (:6081)
# → one-time Wine set-up → command.
set -e
GEOMETRY="${SEAT_GEOMETRY:-800x600}"
Xvnc :1 -geometry "$GEOMETRY" -depth 24 -dpi 96 -SecurityTypes None -localhost yes -AlwaysShared \
  -AcceptSetDesktopSize=0 >/tmp/xvnc.log 2>&1 &
for i in $(seq 1 50); do xdpyinfo >/dev/null 2>&1 && break; sleep 0.1; done
# Old games ask for screen sizes TigerVNC doesn't list by default. Offering the exact size keeps the
# picture full-screen and the mouse lined up (Red Alert: 640x400).
for m in "640x400 25.18 640 656 752 800 400 412 414 449 -hsync +vsync" \
         "320x200 12.59 320 328 376 400 200 206 207 224 -hsync +vsync" \
         "320x240 12.59 320 328 376 400 240 245 247 262 -hsync -vsync" \
         "512x384 20.00 512 528 592 640 384 385 388 400 -hsync -vsync"; do
  xrandr --newmode $m >/dev/null 2>&1 && xrandr --addmode VNC-0 "${m%% *}" >/dev/null 2>&1 || true
done
/opt/websockify/bin/websockify 6080 localhost:5901 >/tmp/websockify.log 2>&1 &

# Sound: games play into the "seat" null sink. Each browser connection to :6081 gets the sink's
# output as raw 22.05 kHz mono mu-law (~176 kbit/s), small enough to stream with very little delay.
mkdir -p -m 700 "$XDG_RUNTIME_DIR"
pulseaudio --daemonize=yes --exit-idle-time=-1 -n --log-target=file:/tmp/pulse.log \
  --load="module-null-sink sink_name=seat rate=22050 channels=1 sink_properties=device.description=Seat" \
  --load="module-native-protocol-unix"
for i in $(seq 1 50); do pactl info >/dev/null 2>&1 && break; sleep 0.1; done
pactl set-default-sink seat
socat TCP-LISTEN:4714,bind=127.0.0.1,reuseaddr,fork \
  EXEC:"parec -d seat.monitor --raw --format=ulaw --rate=22050 --channels=1 --latency-msec=20" >/tmp/audio.log 2>&1 &
/opt/websockify/bin/websockify 6081 localhost:4714 >/tmp/websockify-audio.log 2>&1 &
# Raw mouse movement for games that need it (DOSBox-X), played in by the agent (see seat-agent).
/opt/websockify/bin/websockify 6082 localhost:4716 >/tmp/websockify-input.log 2>&1 &

if [ ! -f "$WINEPREFIX/.cmo-ready" ]; then
  wineboot -i >/dev/null 2>&1
  wineserver -w
  # Old games check the Windows version (CM 01/02 asks for "Service Pack 3" otherwise).
  wine reg add 'HKCU\Software\Wine' /v Version /d winxp /f >/dev/null 2>&1
  # D: to G: are CD drives; the agent points them at the game's unpacked discs for each session.
  for l in d e f g; do wine reg add 'HKLM\Software\Wine\Drives' /v $l: /d cdrom /f >/dev/null 2>&1; done
  wineserver -w
  touch "$WINEPREFIX/.cmo-ready"
fi
exec "$@"
