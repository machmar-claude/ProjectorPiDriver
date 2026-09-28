#!/bin/bash

# Wait for desktop/X to fully start
sleep 15

# Read the RTSP URL from the file
RTSP_URL=$(cat /home/projektor/rtsp_url.txt)

# Set the display and launch VLC
export DISPLAY=:0
cvlc --no-video-title-show --fullscreen --video-on-top --aspect-ratio 4:3 "$RTSP_URL"
