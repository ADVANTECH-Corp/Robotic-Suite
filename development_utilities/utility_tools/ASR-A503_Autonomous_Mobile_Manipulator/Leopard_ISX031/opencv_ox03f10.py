#!/usr/bin/env python3
"""
Pipeline:
qtiqmmfsrc camera=0 (GMSL) -> NV12 1280x720 -> BGR -> OpenCV Custom Drawing
NPU Acceleration via QNN HTP Delegate & ai-edge-litert.
(With Dynamic Category Box Colors and Red Text Labels, 5 FPS AI Throttling & Box Cache)
"""

import os
import sys
import glob
import time
import signal
import argparse

os.environ.setdefault("QT_QPA_PLATFORM", "xcb")

import cv2
import numpy as np

import gi
gi.require_version("Gst", "1.0")
from gi.repository import Gst

# ???? TFLite Interpreter
try:
    import ai_edge_litert.interpreter as tflite
except ImportError:
    try:
        import tflite_runtime.interpreter as tflite
    except ImportError:
        try:
            import tensorflow.lite as tflite
        except ImportError:
            raise RuntimeError("???? ai-edge-litert: pip install ai-edge-litert")


# ---------------------------------------------------------
# CONFIG (???)
# ---------------------------------------------------------

WIDTH = 720
HEIGHT = 1280
FPS = 30
CAMERA_ID = 2

MODEL_PATH = "yolov8n_det.tflite" 
LABEL_PATH = "labels.txt"
WINDOW_NAME = "IQ-9075 GMSL YOLOv8 NPU Inference"

CANVAS_WIDTH = 720
CANVAS_HEIGHT = 1280

# AI ??? OpenCV ????
CONF_THRESH = 0.40      # ????? (40%)
IOU_THRESH = 0.05       # NMS ??????
FONT_SCALE = 1.0        # ????
FONT_THICKNESS = 2      # ????
BOX_THICKNESS = 3       # ????

# ?? AI ????:30 FPS ?? 6 ? frame ??? AI(????? 5 ?)
AI_INTERVAL_FRAMES = 6  


# ---------------------------------------------------------
# HELPER FUNCTIONS
# ---------------------------------------------------------

def load_labels(path):
    if not os.path.exists(path):
        print(f"[WARNING] Label file {path} not found. Using default indices.")
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f.readlines() if line.strip()]

def resolve_default_model():
    demo_dir = os.path.expanduser(os.environ.get("DEMO_DIR", "~/asr_a503_demo"))
    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        *sorted(glob.glob(os.path.join(demo_dir, "yolov8_det-tflite-w8a8", "**", "*.tflite"), recursive=True)),
        os.path.join(demo_dir, "yolov8n_det.tflite"),
        os.path.join(demo_dir, "yolov8_det.tflite"),
        os.path.join(script_dir, "yolov8n_det.tflite"),
        os.path.join(script_dir, "yolov8_det.tflite"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return os.path.join(demo_dir, "yolov8_det-tflite-w8a8", "yolov8_det.tflite")

def resolve_default_labels():
    demo_dir = os.path.expanduser(os.environ.get("DEMO_DIR", "~/asr_a503_demo"))
    script_dir = os.path.dirname(os.path.abspath(__file__))
    for path in (
        os.path.join(script_dir, "labels.txt"),
        os.path.join(demo_dir, "yolov8_det-tflite-w8a8", "labels.txt"),
        os.path.join(demo_dir, "labels.txt"),
    ):
        if os.path.isfile(path):
            return path
    return os.path.join(script_dir, "labels.txt")

def parse_args():
    argv = list(sys.argv[1:])
    if len(argv) >= 2 and argv[0] == "camera":
        argv[0] = "--camera"
    parser = argparse.ArgumentParser(description="GMSL YOLOv8n NPU inference on ASR-A503")
    parser.add_argument("-c", "--camera", type=int, default=CAMERA_ID, help="qtiqmmfsrc camera index (default: 2)")
    parser.add_argument("-m", "--model", type=str, default=None, help="Path to YOLOv8n .tflite model (default: search ~/asr_a503_demo)")
    parser.add_argument("-l", "--labels", type=str, default=None, help="Path to labels.txt")
    return parser.parse_args(argv)

def build_pipeline(camera_id):
    pipeline = f"""
    qtiqmmfsrc name=camsrc camera={camera_id}
    ! video/x-raw,format=NV12,width={WIDTH},height={HEIGHT},framerate={FPS}/1
    ! videoflip method=counterclockwise
    ! videoconvert
    ! video/x-raw,format=BGR,width={HEIGHT},height={WIDTH},framerate={FPS}/1
    ! appsink name=sink sync=false max-buffers=2 drop=true emit-signals=false
    """
    return pipeline

def get_dequantized_tensors(interpreter, output_details):
    """??????,?? uint8/int8 ????,?????? float32"""
    tensors = []
    for detail in output_details:
        tensor = interpreter.get_tensor(detail['index'])
        scale, zero_point = detail['quantization']
        if scale > 0.0:
            tensor = (tensor.astype(np.float32) - zero_point) * scale
        tensors.append(tensor)
    return tensors

def postprocess_yolov8(output_tensors, orig_w, orig_h, input_w, input_h):
    if len(output_tensors) < 3:
        return [], [], []

    boxes_tensor = np.squeeze(output_tensors[0])
    confidences = np.squeeze(output_tensors[1])
    class_ids = np.squeeze(output_tensors[2]).astype(np.int32)
    
    #print(f"\n[DEBUG] --- Raw Tensors ---")
    #print(f"  T0 (Boxes) Shape: {boxes_tensor.shape} | Min: {np.min(boxes_tensor):.2f}, Max: {np.max(boxes_tensor):.2f}")
    #print(f"  T1 (Scores) Shape: {confidences.shape} | Min: {np.min(confidences):.4f}, Max: {np.max(confidences):.4f}")
    #print(f"  T2 (Classes) Shape: {class_ids.shape} | Min: {np.min(class_ids)}, Max: {np.max(class_ids)}")

    if boxes_tensor.shape[0] != 8400:
        boxes_tensor = boxes_tensor.T

    boxes_cxcywh = boxes_tensor[:, :4]

    # 1. ???????
    mask = confidences >= CONF_THRESH
    boxes_cxcywh = boxes_cxcywh[mask]
    confidences = confidences[mask]
    class_ids = class_ids[mask]

    if len(confidences) == 0:
        return [], [], []

    # 2. ? 640 ???????????? 1280x720 ??
    scale_x = orig_w / input_w  # 1280 / 640 = 2.0
    scale_y = orig_h / input_h  # 720 / 640  = 1.125

    boxes = []
    for box in boxes_cxcywh:
        x1, y1, x2, y2 = box
        
        rx1 = int(x1 * scale_x)
        ry1 = int(y1 * scale_y)
        rx2 = int(x2 * scale_x)
        ry2 = int(y2 * scale_y)
        
        bw = max(1, rx2 - rx1)
        bh = max(1, ry2 - ry1)
        
        rx1 = max(0, rx1)
        ry1 = max(0, ry1)
        
        boxes.append([rx1, ry1, bw, bh])

    # 3. OpenCV NMS ?????
    indices = cv2.dnn.NMSBoxes(boxes, confidences.tolist(), CONF_THRESH, IOU_THRESH)

    final_boxes, final_confidences, final_class_ids = [], [], []
    if len(indices) > 0:
        for i in indices.flatten():
            final_boxes.append(boxes[i])
            final_confidences.append(confidences[i])
            final_class_ids.append(class_ids[i])

    return final_boxes, final_confidences, final_class_ids

def get_color_by_class(class_id):
    """
    ??????? ID ???????????? BGR ??
    """
    np.random.seed(class_id * 42)
    color = tuple(int(c) for c in np.random.randint(50, 255, size=3))
    return color  # ?? (B, G, R)

def draw_detections(frame, boxes, confidences, class_ids, labels):
    """
    ??????????????,??????????????
    """
    for box, conf, cls_id in zip(boxes, confidences, class_ids):
        x, y, w, h = box
        
        label_name = labels[cls_id] if cls_id < len(labels) else f"Class {cls_id}"
        caption = f"{label_name}"

        box_color = get_color_by_class(cls_id)

        # 1. ?????
        cv2.rectangle(frame, (x, y), (x + w, y + h), box_color, BOX_THICKNESS)

        # 2. ??????
        (text_w, text_h), baseline = cv2.getTextSize(
            caption, cv2.FONT_HERSHEY_SIMPLEX, FONT_SCALE, FONT_THICKNESS
        )

        # 3. ???????????(?????????????)
        text_bg_y1 = y + BOX_THICKNESS
        text_bg_y2 = y + BOX_THICKNESS + text_h + 10
        
        if text_bg_y2 > y + h:
            text_bg_y2 = y + h
            text_bg_y1 = max(y, text_bg_y2 - text_h - 10)

        # ?????(?????)
        cv2.rectangle(
            frame, 
            (x + BOX_THICKNESS, text_bg_y1), 
            (x + BOX_THICKNESS + text_w + 10, text_bg_y2), 
            box_color, 
            -1
        )

        # 4. ??????(?????)
        text_y = text_bg_y2 - 6
        cv2.putText(
            frame,
            caption,
            (x + BOX_THICKNESS + 5, text_y),
            cv2.FONT_HERSHEY_SIMPLEX,
            FONT_SCALE,
            (0, 0, 255),  # ?? ????
            FONT_THICKNESS,
            cv2.LINE_AA
        )

def make_ui_view(frame, fps_display):
    overlay = frame.copy()
    cv2.rectangle(overlay, (10, 10), (450, 80), (17, 24, 39), -1)
    cv2.addWeighted(overlay, 0.7, frame, 0.3, 0, frame)
    
    cv2.putText(frame, f"OX03F10 GMSL Camera | YOLOv8n", (25, 40), 
                cv2.FONT_HERSHEY_SIMPLEX, 0.65, (255, 255, 255), 2, cv2.LINE_AA)
    cv2.putText(frame, f"FPS: {fps_display:.1f} (HTP QNN)", (25, 65), 
                cv2.FONT_HERSHEY_SIMPLEX, 0.65, (0, 255, 100), 2, cv2.LINE_AA)
    return frame


# ---------------------------------------------------------
# MAIN
# ---------------------------------------------------------

def main():
    args = parse_args()
    camera_id = args.camera
    model_path = os.path.expanduser(args.model) if args.model else resolve_default_model()
    label_path = os.path.expanduser(args.labels) if args.labels else resolve_default_labels()

    os.environ.setdefault("XDG_RUNTIME_DIR", "/run/user/1000")
    os.environ.setdefault("WAYLAND_DISPLAY", "wayland-0")
    os.environ.setdefault("ADSP_LIBRARY_PATH", "/usr/lib/dsp/cdsp;.")

    print(f"[INFO] Model  : {model_path}")
    print(f"[INFO] Labels : {label_path}")
    labels = load_labels(label_path)
    print(f"[INFO] Loaded {len(labels)} labels.")

    print("[INFO] Initializing TFLite with Qualcomm QNN HTP Delegate...")
    try:
        qnn_delegate = tflite.load_delegate(
            "libQnnTFLiteDelegate.so",
            options={"backend_type": "htp"}
        )
        interpreter = tflite.Interpreter(
            model_path=model_path,
            experimental_delegates=[qnn_delegate]
        )
        print("[INFO] Successfully initialized QNN NPU acceleration!")
    except Exception as e:
        print(f"[WARNING] QNN Delegate initialization failed ({e}), falling back to CPU.")
        interpreter = tflite.Interpreter(model_path=model_path)

    interpreter.allocate_tensors()
    input_details = interpreter.get_input_details()
    output_details = interpreter.get_output_details()

    input_shape = input_details[0]['shape']
    model_h, model_w = input_shape[1], input_shape[2]
    input_dtype = input_details[0]['dtype']

    print(f"[INFO] Model Input Shape: {model_w}x{model_h}, dtype: {input_dtype}")

    Gst.init(None)
    running = True

    def on_sigint(sig, frame):
        nonlocal running
        running = False
    signal.signal(signal.SIGINT, on_sigint)

    pipeline_desc = build_pipeline(camera_id)

    print(f"[INFO] Camera: qtiqmmfsrc camera={camera_id}")
    print(f"[INFO] Format : NV12 {WIDTH}x{HEIGHT} {FPS}fps")

    try:
        pipeline = Gst.parse_launch(pipeline_desc)
    except Exception as e:
        print("[ERROR] Failed to create pipeline:", e)
        return

    appsink = pipeline.get_by_name("sink")
    if appsink is None:
        print("[ERROR] Failed to get appsink")
        return

    bus = pipeline.get_bus()

    cv2.namedWindow(WINDOW_NAME, cv2.WINDOW_NORMAL | cv2.WINDOW_GUI_NORMAL)
    cv2.resizeWindow(WINDOW_NAME, CANVAS_WIDTH, CANVAS_HEIGHT)

    if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
        print("[ERROR] Failed to set pipeline to PLAYING")
        pipeline.set_state(Gst.State.NULL)
        cv2.destroyAllWindows()
        return

    fps_display = 0.0
    frame_counter = 0
    last_fps_time = time.time()

    # ?? ??????? AI ?????? (Cache)
    cached_boxes = []
    cached_confs = []
    cached_class_ids = []

    try:
        while running:
            msg = bus.timed_pop_filtered(1 * Gst.MSECOND, Gst.MessageType.ERROR | Gst.MessageType.EOS)
            if msg:
                if msg.type == Gst.MessageType.ERROR:
                    err, debug = msg.parse_error()
                    print("[ERROR] GStreamer error:", err, debug)
                    break
                if msg.type == Gst.MessageType.EOS:
                    break

            sample = appsink.emit("try-pull-sample", 100_000_000)
            if sample is None:
                continue

            buffer = sample.get_buffer()
            ok, map_info = buffer.map(Gst.MapFlags.READ)
            if not ok:
                continue
            
            frame = np.frombuffer(map_info.data, dtype=np.uint8).reshape((WIDTH, HEIGHT, 3)).copy()
            buffer.unmap(map_info)


            # ?? ??????:?? AI_INTERVAL_FRAMES (6?frame) ???? AI ??
            if frame_counter % AI_INTERVAL_FRAMES == 0:
                img_resized = cv2.resize(frame, (model_w, model_h))
                if input_dtype == np.float32:
                    input_data = np.expand_dims(img_resized.astype(np.float32) / 255.0, axis=0)
                else:
                    input_data = np.expand_dims(img_resized, axis=0)

                # --- NPU ?? ---
                interpreter.set_tensor(input_details[0]['index'], input_data)
                interpreter.invoke()
                output_tensors = get_dequantized_tensors(interpreter, output_details)

                # ??????
                cached_boxes, cached_confs, cached_class_ids = postprocess_yolov8(
                    output_tensors, HEIGHT, WIDTH, model_w, model_h
                )

            # ?? ????? frame ???? AI,?????????????????
            draw_detections(frame, cached_boxes, cached_confs, cached_class_ids, labels)

            frame_counter += 1
            now = time.time()
            elapsed = now - last_fps_time
            if elapsed >= 1.0:
                fps_display = frame_counter / elapsed
                frame_counter = 0
                last_fps_time = now

            display = make_ui_view(frame, fps_display)
            cv2.imshow(WINDOW_NAME, display)

            key = cv2.waitKey(1) & 0xFF
            if key == ord("q") or key == 27:
                break

    except KeyboardInterrupt:
        pass
    except Exception as e:
        print("[ERROR] Runtime exception:", e)
    finally:
        pipeline.set_state(Gst.State.NULL)
        cv2.destroyAllWindows()
        print("[INFO] Program exited cleanly.")

if __name__ == "__main__":
    main()
