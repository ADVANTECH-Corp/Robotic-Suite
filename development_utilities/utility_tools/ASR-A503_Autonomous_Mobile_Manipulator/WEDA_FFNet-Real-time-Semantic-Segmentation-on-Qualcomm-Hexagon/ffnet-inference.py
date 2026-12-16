import argparse
import os
import select
import sys
import time

import cv2
import numpy as np
import onnxruntime as ort

try:
    import gi
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    GST_AVAILABLE = True
except Exception as exc:
    Gst = None
    GST_AVAILABLE = False
    GST_IMPORT_ERROR = exc


def get_cityscapes_info():
    """Define names and RGB colors for Cityscapes 19 classes."""
    info = [
        ("road", [128, 64, 128]),
        ("sidewalk", [244, 35, 232]),
        ("building", [70, 70, 70]),
        ("wall", [102, 102, 156]),
        ("fence", [190, 153, 153]),
        ("pole", [153, 153, 153]),
        ("traffic light", [250, 170, 30]),
        ("traffic sign", [220, 220, 0]),
        ("vegetation", [107, 142, 35]),
        ("terrain", [152, 251, 152]),
        ("sky", [70, 130, 180]),
        ("person", [220, 20, 60]),
        ("rider", [255, 0, 0]),
        ("car", [0, 0, 142]),
        ("truck", [0, 0, 70]),
        ("bus", [0, 60, 100]),
        ("train", [0, 80, 100]),
        ("motorcycle", [0, 0, 230]),
        ("bicycle", [119, 11, 32]),
    ]
    names = [x[0] for x in info]
    colors = np.array([x[1] for x in info], dtype=np.uint8)
    return names, colors


def draw_legend(img, names, colors):
    """Draw a class legend on the left side of the image."""
    h, _, _ = img.shape
    legend_w = 180
    legend_bg = np.zeros((h, legend_w, 3), dtype=np.uint8)

    padding = 10
    square_size = 20
    font_scale = 0.5
    font_thickness = 1

    for i, (name, color) in enumerate(zip(names, colors)):
        y = padding + i * (square_size + 5)
        if y + square_size >= h:
            break
        cv2.rectangle(
            legend_bg,
            (padding, y),
            (padding + square_size, y + square_size),
            (int(color[2]), int(color[1]), int(color[0])),
            -1,
        )
        cv2.putText(
            legend_bg,
            name,
            (padding + square_size + 10, y + square_size - 5),
            cv2.FONT_HERSHEY_SIMPLEX,
            font_scale,
            (255, 255, 255),
            font_thickness,
        )

    return np.hstack((legend_bg, img))


class RawPipeCapture:
    """Read raw BGR frames from a host-fed FIFO pipe (raw:///path/to/fifo)."""

    def __init__(self, pipe_path, width, height, fps=30):
        self.pipe_path = pipe_path
        self.width = int(width)
        self.height = int(height)
        self.fps = float(fps)
        self.frame_size = self.width * self.height * 3
        self._fd = None
        try:
            self._fd = open(pipe_path, "rb", buffering=0)
        except OSError as exc:
            print(f"Error: failed to open raw pipe {pipe_path}: {exc}")
            self._fd = None

    def isOpened(self):
        return self._fd is not None and not self._fd.closed

    def get(self, prop_id):
        if prop_id == cv2.CAP_PROP_FPS:
            return self.fps
        if prop_id == cv2.CAP_PROP_FRAME_COUNT:
            return 0
        if prop_id == cv2.CAP_PROP_FRAME_WIDTH:
            return self.width
        if prop_id == cv2.CAP_PROP_FRAME_HEIGHT:
            return self.height
        return 0

    def read(self):
        if not self.isOpened():
            return False, None
        chunks = []
        remaining = self.frame_size
        while remaining > 0:
            data = self._fd.read(remaining)
            if not data:
                return False, None
            chunks.append(data)
            remaining -= len(data)
        buf = b"".join(chunks) if len(chunks) > 1 else chunks[0]
        frame = np.frombuffer(buf, dtype=np.uint8).reshape((self.height, self.width, 3)).copy()
        return True, frame

    def release(self):
        if self._fd is not None:
            try:
                self._fd.close()
            except Exception:
                pass
            self._fd = None


def is_raw_pipe(source):
    return source.startswith("raw://")


def is_camera_source(source):
    return is_raw_pipe(source) or source.startswith("/dev/video") or source.isdigit()


def open_capture(args):
    if is_raw_pipe(args.input):
        pipe_path = args.input[len("raw://"):]
        cap = RawPipeCapture(pipe_path, args.cam_width, args.cam_height, args.cam_fps)
        if not cap.isOpened():
            sys.exit(1)
        return cap

    source = int(args.input) if args.input.isdigit() else args.input
    cap = cv2.VideoCapture(source)

    if is_camera_source(args.input):
        if args.cam_format:
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*args.cam_format))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, args.cam_width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, args.cam_height)
        cap.set(cv2.CAP_PROP_FPS, args.cam_fps)

    if not cap.isOpened():
        print(f"Error: failed to open input source: {args.input}")
        sys.exit(1)

    return cap


def create_session(model_path):
    opts = ort.SessionOptions()
    opts.log_severity_level = 4

    providers = ["QNNExecutionProvider"]
    provider_options = [{"backend_type": "htp"}]

    try:
        return ort.InferenceSession(
            model_path,
            sess_options=opts,
            providers=providers,
            provider_options=provider_options,
        )
    except Exception as exc:
        print(f"Warning: QNNExecutionProvider failed: {exc}")
        print("Warning: falling back to CPUExecutionProvider.")
        return ort.InferenceSession(
            model_path,
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )


class GstDisplay:
    """Push BGR OpenCV frames to a GStreamer display pipeline."""

    def __init__(self, width, height, fps, sink="waylandsink", sync=False):
        if not GST_AVAILABLE:
            raise RuntimeError(f"GStreamer Python bindings are not available: {GST_IMPORT_ERROR}")

        Gst.init(None)

        self.width = int(width)
        self.height = int(height)
        self.fps_num = max(int(round(fps)), 1)
        self.fps_den = 1
        self.frame_count = 0
        self.duration = Gst.util_uint64_scale_int(1, Gst.SECOND, self.fps_num)

        pipeline_desc = (
            "appsrc name=src is-live=true block=true format=time do-timestamp=false ! "
            "queue leaky=downstream max-size-buffers=2 ! "
            "videoconvert ! "
            f"fpsdisplaysink video-sink={sink} text-overlay=false sync={str(sync).lower()}"
        )

        self.pipeline = Gst.parse_launch(pipeline_desc)
        self.appsrc = self.pipeline.get_by_name("src")
        if self.appsrc is None:
            raise RuntimeError("Failed to get appsrc from GStreamer pipeline")

        caps = Gst.Caps.from_string(
            f"video/x-raw,format=BGR,width={self.width},height={self.height},"
            f"framerate={self.fps_num}/{self.fps_den}"
        )
        self.appsrc.set_property("caps", caps)
        self.appsrc.set_property("format", Gst.Format.TIME)

        self.bus = self.pipeline.get_bus()
        ret = self.pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            raise RuntimeError("Failed to set GStreamer pipeline to PLAYING")

        print(f"GStreamer display enabled: appsrc ! videoconvert ! fpsdisplaysink video-sink={sink}")

    def push(self, frame):
        if frame.shape[1] != self.width or frame.shape[0] != self.height:
            frame = cv2.resize(frame, (self.width, self.height))

        frame = np.ascontiguousarray(frame)
        data = frame.tobytes()

        buf = Gst.Buffer.new_allocate(None, len(data), None)
        buf.fill(0, data)
        buf.duration = self.duration
        buf.pts = buf.dts = self.frame_count * self.duration
        self.frame_count += 1

        retval = self.appsrc.emit("push-buffer", buf)
        if retval != Gst.FlowReturn.OK:
            print(f"Warning: GStreamer push-buffer returned {retval}")

        self._poll_bus()

    def _poll_bus(self):
        while True:
            msg = self.bus.pop_filtered(Gst.MessageType.ERROR | Gst.MessageType.EOS)
            if msg is None:
                break
            if msg.type == Gst.MessageType.ERROR:
                err, debug = msg.parse_error()
                raise RuntimeError(f"GStreamer error: {err}; debug={debug}")
            if msg.type == Gst.MessageType.EOS:
                raise RuntimeError("GStreamer EOS received")

    def close(self):
        try:
            if self.appsrc is not None:
                self.appsrc.emit("end-of-stream")
        except Exception:
            pass
        if self.pipeline is not None:
            self.pipeline.set_state(Gst.State.NULL)


def stdin_q_pressed():
    """Return True when user types q + Enter in a terminal."""
    try:
        if not sys.stdin.isatty():
            return False
        readable, _, _ = select.select([sys.stdin], [], [], 0)
        if readable:
            return sys.stdin.readline().strip().lower() == "q"
    except Exception:
        return False
    return False


def build_arg_parser():
    parser = argparse.ArgumentParser(
        description="FFNet Semantic Segmentation Inference Tool (GMSL raw pipe, video file, or V4L2 camera)"
    )
    parser.add_argument("-i", "--input", required=True, help="Input source: raw:///path/to/fifo, video path, or /dev/videoX")
    parser.add_argument("-o", "--output", default="output.mp4", help="Output video path (disabled with --no-save)")
    parser.add_argument("-m", "--model", default="models/ffnet_122ns_lowres-ffnet-122ns-lowres-w8a8/model.onnx", help="ONNX model path")
    parser.add_argument("--target-width", type=int, default=1024, help="Model/display processing width (default: 1024)")
    parser.add_argument("--target-height", type=int, default=512, help="Model/display processing height (default: 512)")
    parser.add_argument("--cam-width", type=int, default=1280, help="Camera input width (default: 1280)")
    parser.add_argument("--cam-height", type=int, default=720, help="Camera input height (default: 720)")
    parser.add_argument("--cam-fps", type=int, default=30, help="Camera input FPS (default: 30)")
    parser.add_argument("--cam-format", default="MJPG", choices=["MJPG", "YUYV", "YUY2"], help="FourCC for /dev/video* input")
    parser.add_argument("--title", default="", help="Optional overlay title prefix (e.g. camera name)")
    parser.add_argument("--borderless", action="store_true", help="Borderless display hint (default with waylandsink)")
    parser.add_argument("--no-display", action="store_true", help="Disable GStreamer UI display")
    parser.add_argument("--no-save", action="store_true", help="Disable output video writing")
    parser.add_argument("--gst-sink", default="waylandsink", help="GStreamer video sink (default: waylandsink)")
    parser.add_argument("--gst-sync", action="store_true", help="Enable GStreamer sink sync")
    parser.add_argument("--max-frames", type=int, default=0, help="Optional max frames to process (0 = unlimited)")
    parser.add_argument("--save-snapshot", default="", help="Optional path to save one rendered frame PNG")
    return parser


def main():
    parser = build_arg_parser()
    args = parser.parse_args()

    if not os.path.exists(args.model):
        print(f"Error: model file does not exist: {args.model}")
        sys.exit(1)

    if is_raw_pipe(args.input):
        pipe_path = args.input[len("raw://"):]
        if not os.path.exists(pipe_path):
            print(f"Error: raw pipe does not exist: {pipe_path}")
            sys.exit(1)
    elif not is_camera_source(args.input) and not os.path.exists(args.input):
        print(f"Error: input file does not exist: {args.input}")
        sys.exit(1)

    session = create_session(args.model)
    input_name = session.get_inputs()[0].name
    target_w, target_h = args.target_width, args.target_height
    display_w, display_h = target_w + 180, target_h

    cap = open_capture(args)
    source_fps = cap.get(cv2.CAP_PROP_FPS)
    fps = source_fps if source_fps and source_fps > 0 else args.cam_fps
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    is_live = total_frames <= 0 or is_camera_source(args.input)

    names, colors_rgb = get_cityscapes_info()
    frame_idx = 0
    prev_time = time.time()
    snapshot_saved = False

    out = None
    if not args.no_save:
        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        out = cv2.VideoWriter(args.output, fourcc, fps, (display_w, display_h))
        if not out.isOpened():
            cap.release()
            print(f"Error: failed to open output writer: {args.output}")
            sys.exit(1)

    gst_display = None
    if not args.no_display:
        try:
            gst_display = GstDisplay(display_w, display_h, fps, sink=args.gst_sink, sync=args.gst_sync)
        except Exception as exc:
            cap.release()
            if out is not None:
                out.release()
            print(f"Error: failed to start GStreamer display: {exc}")
            print("Hint: try --no-display, or pass --gst-sink waylandsink / glimagesink / ximagesink.")
            sys.exit(1)

    print(f"Input: {args.input}")
    print(f"Model: {args.model}")
    display_desc = "off" if args.no_display else f"GStreamer {args.gst_sink}"
    print(f"Display: {display_desc}")
    save_desc = "off" if args.no_save else args.output
    print(f"Save: {save_desc}")
    print("Press Ctrl-C to quit. In an interactive terminal, type q + Enter to quit.")

    try:
        while cap.isOpened():
            if stdin_q_pressed():
                print("\nQuit requested from terminal.")
                break

            ret, frame = cap.read()
            if not ret:
                break

            img = cv2.resize(frame, (target_w, target_h))
            input_tensor = np.expand_dims(
                cv2.cvtColor(img, cv2.COLOR_BGR2RGB).transpose(2, 0, 1),
                axis=0,
            ).astype(np.uint8)

            mask_raw = session.run(None, {input_name: input_tensor})[0][0]
            mask_logits_hwc = mask_raw.transpose(1, 2, 0)
            mask_resized_logits = cv2.resize(
                mask_logits_hwc,
                (target_w, target_h),
                interpolation=cv2.INTER_LINEAR,
            )
            mask_idx = np.argmax(mask_resized_logits, axis=2).astype(np.uint8)

            mask_visual = colors_rgb[mask_idx]
            mask_visual_bgr = cv2.cvtColor(mask_visual, cv2.COLOR_RGB2BGR)

            edges = cv2.Laplacian(mask_idx.astype(np.float32), cv2.CV_32F)
            edges = cv2.threshold(np.abs(edges), 0.1, 255, cv2.THRESH_BINARY)[1].astype(np.uint8)

            overlay = cv2.addWeighted(img, 0.4, mask_visual_bgr, 0.6, 0)
            overlay[edges > 0] = [255, 255, 255]

            now = time.time()
            ui_fps = 1.0 / max(now - prev_time, 1e-6)
            prev_time = now
            header_text = f"{args.title} | FPS: {ui_fps:.2f}" if args.title else f"FPS: {ui_fps:.2f}"
            cv2.putText(
                overlay,
                header_text,
                (10, 30),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.8,
                (255, 255, 255),
                2,
                cv2.LINE_AA,
            )

            final_frame = draw_legend(overlay, names, colors_rgb)

            if args.save_snapshot and not snapshot_saved and frame_idx >= 15:
                cv2.imwrite(args.save_snapshot, final_frame)
                snapshot_saved = True
                print(f"\nSaved snapshot: {args.save_snapshot}")

            if out is not None:
                out.write(final_frame)

            if gst_display is not None:
                gst_display.push(final_frame)

            frame_idx += 1
            if args.max_frames > 0 and frame_idx >= args.max_frames:
                break

            if frame_idx % 10 == 0:
                if is_live:
                    print(f"Processed frames: {frame_idx}, FPS: {ui_fps:.1f}", end="\r")
                else:
                    progress = (frame_idx / total_frames) * 100 if total_frames > 0 else 0
                    print(f"Progress: {frame_idx}/{total_frames} ({progress:.1f}%)", end="\r")

    except KeyboardInterrupt:
        print("\nInterrupted by user")
    except RuntimeError as exc:
        print(f"\nRuntime error: {exc}")
    finally:
        cap.release()
        if out is not None:
            out.release()
        if gst_display is not None:
            gst_display.close()

    if out is not None:
        print(f"\nProcessing complete. Output file: {args.output}")
    else:
        print("\nProcessing complete.")


if __name__ == "__main__":
    main()
