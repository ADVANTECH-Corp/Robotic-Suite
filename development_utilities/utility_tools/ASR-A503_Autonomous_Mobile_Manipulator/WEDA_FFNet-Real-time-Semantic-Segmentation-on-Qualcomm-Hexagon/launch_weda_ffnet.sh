#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONTAINER_NAME="ffnet-real-time-semantic-segmentation-on-qualcomm-hexagon"
RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
PIPE_PATH="$RUNTIME_DIR/weda_gmsl.raw"
TMP_OUT="$(mktemp /tmp/weda_gmsl_sel.XXXXXX)"
FEEDER_PID=""

cleanup() {
    if [[ -n "$FEEDER_PID" ]] && kill -0 "$FEEDER_PID" 2>/dev/null; then
        kill -INT "$FEEDER_PID" 2>/dev/null || true
        for _ in 1 2 3 4 5; do
            kill -0 "$FEEDER_PID" 2>/dev/null || break
            sleep 0.2
        done
        kill -KILL "$FEEDER_PID" 2>/dev/null || true
        wait "$FEEDER_PID" 2>/dev/null || true
    fi
    rm -f "$TMP_OUT" "$PIPE_PATH"
}
trap cleanup EXIT

cd "$PROJECT_DIR"

# Optional CLI flags: --camera <N> to skip GUI, --extra-args "<args>" for ffnet-inference.py
DIRECT_CAM_ARGS=()
EXTRA_FFNET_ARGS=()
while [[ $# -gt 0 ]]; do
    case "$1" in
        --camera|-c)
            DIRECT_CAM_ARGS=(--camera "$2")
            shift 2
            ;;
        *)
            EXTRA_FFNET_ARGS+=("$1")
            shift
            ;;
    esac
done

echo "[INFO] Launching GMSL camera selector (adv-cam-ros plan)..."
if ! python3 "$PROJECT_DIR/camera_selector_gst.py" --out-file "$TMP_OUT" "${DIRECT_CAM_ARGS[@]}"; then
    echo "[INFO] Camera selection cancelled."
    exit 0
fi

SPEC="$(cat "$TMP_OUT")"
IFS="|" read -r CAM_ID CAM_TYPE CAM_LABEL <<< "$SPEC"
if [[ -z "${CAM_ID:-}" ]]; then
    echo "[ERROR] No camera selected."
    exit 1
fi

echo "[INFO] Selected GMSL camera: $CAM_LABEL (type=$CAM_TYPE)"
# Allow cam-server to finish releasing preview streams
sleep 1.0

# Determine whether docker requires sudo
if docker info >/dev/null 2>&1; then
    DOCKER_CMD="docker"
else
    DOCKER_CMD="sudo -E docker"
fi

# Start container if it exists but is stopped
if ! $DOCKER_CMD ps --format "{{.Names}}" | grep -qx "$CONTAINER_NAME"; then
    if $DOCKER_CMD ps -a --format "{{.Names}}" | grep -qx "$CONTAINER_NAME"; then
        echo "[INFO] Starting container $CONTAINER_NAME..."
        $DOCKER_CMD start "$CONTAINER_NAME" >/dev/null
    else
        echo "[ERROR] Container '$CONTAINER_NAME' not found."
        echo "        Deploy it first with: sudo -E docker compose -f docker-compose-qcs9075-ubuntu.yml up -d"
        exit 1
    fi
fi

# Replace /ffnet/ffnet-inference.py inside the container with the customized script
if [[ -f "$PROJECT_DIR/ffnet-inference.py" ]]; then
    echo "[INFO] Updating /ffnet/ffnet-inference.py inside container..."
    $DOCKER_CMD cp "$PROJECT_DIR/ffnet-inference.py" "$CONTAINER_NAME:/ffnet/ffnet-inference.py"
fi

# Create raw BGR FIFO shared with the container via $XDG_RUNTIME_DIR
rm -f "$PIPE_PATH"
mkfifo "$PIPE_PATH"

echo "[INFO] Starting host GMSL GStreamer feeder -> $PIPE_PATH"
if [[ "$CAM_TYPE" == "bayer_uyvy" ]]; then
    gst-launch-1.0 -q -e qtiqmmfsrc name=s camera="$CAM_ID" sensor-mode=3 \
        s.video_0 ! "video/x-bayer,format=mono,bpp=(string)16,width=1280,height=720,framerate=30/1" ! fakesink \
        s.video_1 ! "video/x-bayer,format=mono,bpp=(string)16,width=1280,height=720,framerate=30/1" ! \
        advyuv format=uyvy ! queue leaky=downstream max-size-buffers=1 ! \
        videoconvert ! "video/x-raw,format=BGR,width=1280,height=720" ! \
        fdsink fd=1 > "$PIPE_PATH" 2>/tmp/weda_gmsl_feeder.log &
else
    gst-launch-1.0 -q -e qtiqmmfsrc camera="$CAM_ID" ! \
        "video/x-raw,format=NV12,width=1280,height=720,framerate=30/1" ! \
        queue leaky=downstream max-size-buffers=1 ! \
        videoconvert ! "video/x-raw,format=BGR,width=1280,height=720" ! \
        fdsink fd=1 > "$PIPE_PATH" 2>/tmp/weda_gmsl_feeder.log &
fi
FEEDER_PID=$!

EXEC_TTY_FLAGS=(-i)
if [[ -t 0 && -t 1 ]]; then
    EXEC_TTY_FLAGS=(-it)
fi

echo "[INFO] Running WEDA FFNet inside container on $CAM_LABEL..."
set +e
$DOCKER_CMD exec "${EXEC_TTY_FLAGS[@]}" \
    -e DISPLAY="${DISPLAY:-:0}" \
    -e WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}" \
    -e XDG_RUNTIME_DIR="$RUNTIME_DIR" \
    "$CONTAINER_NAME" \
    bash -lc 'cd /ffnet && python3 ffnet-inference.py "$@"' -- \
        -i "raw://$PIPE_PATH" \
        --cam-width 1280 --cam-height 720 --cam-fps 30 \
        --gst-sink waylandsink --no-save --borderless \
        --title "$CAM_LABEL" \
        "${EXTRA_FFNET_ARGS[@]}"
EXIT_CODE=$?
set -e

if [[ $EXIT_CODE -ne 0 ]]; then
    echo "[WARN] Inference exited with code $EXIT_CODE. Host feeder log:"
    tail -15 /tmp/weda_gmsl_feeder.log 2>/dev/null || true
fi
exit $EXIT_CODE
