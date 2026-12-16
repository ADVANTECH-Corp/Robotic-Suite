#!/usr/bin/env python3
"""
GMSL Camera Selector GUI (GTK3 + GStreamer) for Advantech ASR-A503 (unicam-qct).
Discovers configured GMSL cameras via `adv-cam-ros plan`, renders live previews
using qtiqmmfsrc + gtksink, and writes the selected camera specification to --out-file.
"""

import argparse
import os
import re
import subprocess
import sys
import time

import gi
gi.require_version("Gst", "1.0")
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gst, Gtk, Gdk, GLib


def discover_gmsl_cameras():
    """Parse `adv-cam-ros plan` to list configured GMSL cameras."""
    try:
        out = subprocess.check_output(["adv-cam-ros", "plan"], text=True, stderr=subprocess.STDOUT)
    except Exception as exc:
        print(f"[ERROR] Failed to run `adv-cam-ros plan`: {exc}", file=sys.stderr)
        return []

    cameras = []
    # Example line:
    # camera=0  deser0 A  RealSense D457  d457_d0a   sensor-mode=3
    # camera=2  deser1 A  Leopard ISX031  isx031_d1a
    pattern = re.compile(
        r"^camera=(\d+)\s+(deser\d+\s+[A-D])\s+(.+?)\s+([a-z0-9_]+_d\d+[a-d])(?:\s+sensor-mode=(\d+))?\s*$"
    )
    for line in out.splitlines():
        m = pattern.match(line.strip())
        if not m:
            continue
        cam_id = int(m.group(1))
        deser_link = m.group(2)
        model_name = m.group(3).strip()
        node_name = m.group(4).strip()
        sensor_mode = m.group(5)
        stream_type = "bayer_uyvy" if sensor_mode else "nv12"
        cameras.append({
            "id": cam_id,
            "deser_link": deser_link,
            "model": model_name,
            "node": node_name,
            "sensor_mode": int(sensor_mode) if sensor_mode else None,
            "type": stream_type,
            "label": f"{model_name} ({deser_link}, camera={cam_id})",
        })
    return cameras


def build_preview_pipeline(cam):
    """Build a unicam-qct GStreamer preview pipeline ending in gtksink."""
    cam_id = cam["id"]
    if cam["type"] == "bayer_uyvy":
        # RealSense D457 / Orbbec Gemini 335Lg (Depth + RGB via advyuv)
        return (
            f"qtiqmmfsrc name=s camera={cam_id} sensor-mode=3 "
            "s.video_0 ! video/x-bayer,format=mono,bpp=(string)16,width=1280,height=720,framerate=30/1 ! fakesink "
            "s.video_1 ! video/x-bayer,format=mono,bpp=(string)16,width=1280,height=720,framerate=30/1 ! "
            "advyuv format=uyvy ! queue leaky=downstream max-size-buffers=1 ! "
            "videoconvert ! gtksink name=vsink sync=false"
        )
    # Leopard ISX031 / Leopard OX03F10 (NV12)
    return (
        f"qtiqmmfsrc camera={cam_id} ! "
        "video/x-raw,format=NV12,width=1280,height=720,framerate=30/1 ! "
        "queue leaky=downstream max-size-buffers=1 ! "
        "videoconvert ! gtksink name=vsink sync=false"
    )


class CameraSelectorWindow(Gtk.Window):
    def __init__(self, cameras):
        super().__init__(title="Select GMSL Camera for WEDA FFNet (ASR-A503)")
        self.set_border_width(12)
        self.set_default_size(1040, 680)
        self.selected_camera = None
        self.pipelines = []

        self.connect("delete-event", self._on_close)
        self.connect("key-press-event", self._on_key_press)

        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.add(vbox)

        header = Gtk.Label()
        header.set_markup(
            "<b>Select a GMSL camera to feed into WEDA FFNet</b>\n"
            "Click any live preview tile or its button below (press Esc to cancel)."
        )
        vbox.pack_start(header, False, False, 0)

        if not cameras:
            empty_lbl = Gtk.Label(
                label="No GMSL cameras found from `adv-cam-ros plan`.\n"
                      "Configure cameras in unicam-qct (SAVE & APPLY) first."
            )
            vbox.pack_start(empty_lbl, True, True, 0)
        else:
            grid = Gtk.Grid(column_spacing=12, row_spacing=12)
            grid.set_column_homogeneous(True)
            grid.set_row_homogeneous(True)
            vbox.pack_start(grid, True, True, 0)

            cols = 2
            for idx, cam in enumerate(cameras):
                tile = self._create_camera_tile(cam)
                grid.attach(tile, idx % cols, idx // cols, 1, 1)

        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        cancel_btn = Gtk.Button(label="Cancel (Esc)")
        cancel_btn.connect("clicked", lambda _b: self._cancel())
        footer.pack_end(cancel_btn, False, False, 0)
        vbox.pack_start(footer, False, False, 0)

        self.show_all()

        # Stagger pipeline startup so cam-server opens each camera cleanly
        for i, (pipeline, status_label) in enumerate(self.pipelines):
            GLib.timeout_add(300 + i * 700, self._start_pipeline, pipeline, status_label)

    def _start_pipeline(self, pipeline, status_label):
        ret = pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            status_label.set_text("Failed to start stream (camera busy?)")
        return False

    def _create_camera_tile(self, cam):
        frame = Gtk.Frame(label=f" {cam["label"]} ")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_border_width(6)
        frame.add(box)

        status_label = Gtk.Label(label="Starting preview...")
        status_label.set_ellipsize(3)

        pipeline_desc = build_preview_pipeline(cam)
        try:
            pipeline = Gst.parse_launch(pipeline_desc)
            vsink = pipeline.get_by_name("vsink")
            video_widget = vsink.get_property("widget")
            video_widget.set_size_request(440, 248)
            video_widget.set_hexpand(True)
            video_widget.set_vexpand(True)

            event_box = Gtk.EventBox()
            event_box.add(video_widget)
            event_box.connect("button-press-event", self._on_tile_clicked, cam)
            box.pack_start(event_box, True, True, 0)

            bus = pipeline.get_bus()
            bus.add_signal_watch()
            bus.connect("message::error", self._on_gst_error, pipeline, status_label)
            bus.connect("message::state-changed", self._on_state_changed, pipeline, status_label)

            self.pipelines.append((pipeline, status_label))
        except Exception as exc:
            err_label = Gtk.Label(label=f"Pipeline setup failed:\n{exc}")
            err_label.set_size_request(440, 248)
            box.pack_start(err_label, True, True, 0)
            status_label.set_text("Preview unavailable")

        box.pack_start(status_label, False, False, 0)

        btn = Gtk.Button(label=f"Use {cam["label"]}")
        btn.connect("clicked", lambda _b, c=cam: self._select_camera(c))
        box.pack_start(btn, False, False, 0)

        return frame

    def _on_state_changed(self, _bus, msg, pipeline, status_label):
        if msg.src != pipeline:
            return
        _, new_state, _ = msg.parse_state_changed()
        if new_state == Gst.State.PLAYING:
            status_label.set_text("Live preview - click image or button to select")

    def _on_gst_error(self, _bus, msg, pipeline, status_label):
        err, _ = msg.parse_error()
        pipeline.set_state(Gst.State.NULL)
        status_label.set_text(f"Preview error: {err.message[:50]}")

    def _on_tile_clicked(self, _widget, event, cam):
        if event.button == 1:
            self._select_camera(cam)
            return True
        return False

    def _select_camera(self, cam):
        self.selected_camera = cam
        self._stop_all_pipelines()
        Gtk.main_quit()

    def _cancel(self):
        self._stop_all_pipelines()
        Gtk.main_quit()

    def _stop_all_pipelines(self):
        # Stop cameras one by one cleanly to avoid cam-server / SMMU issues
        for pipeline, _ in self.pipelines:
            try:
                pipeline.send_event(Gst.Event.new_eos())
                time.sleep(0.1)
                pipeline.set_state(Gst.State.NULL)
                pipeline.get_state(2 * Gst.SECOND)
            except Exception:
                pass
        self.pipelines.clear()

    def _on_key_press(self, _widget, event):
        if event.keyval == Gdk.KEY_Escape:
            self._cancel()
            return True
        return False

    def _on_close(self, _widget, _event):
        self._stop_all_pipelines()
        Gtk.main_quit()
        return False


def main():
    parser = argparse.ArgumentParser(description="Interactive GMSL camera selector for WEDA FFNet")
    parser.add_argument("--out-file", required=True, help="Write selected camera spec (id|type|label) here")
    parser.add_argument("--camera", type=int, default=None, help="Select camera=N directly without opening GUI")
    args = parser.parse_args()

    cameras = discover_gmsl_cameras()
    selected = None

    if args.camera is not None:
        for cam in cameras:
            if cam["id"] == args.camera:
                selected = cam
                break
        if selected is None:
            print(f"[ERROR] camera={args.camera} not found in `adv-cam-ros plan`.", file=sys.stderr)
            sys.exit(1)
    else:
        Gst.init(None)
        Gtk.init(sys.argv)
        win = CameraSelectorWindow(cameras)
        Gtk.main()
        selected = win.selected_camera

    if selected:
        spec = f"{selected["id"]}|{selected["type"]}|{selected["label"]}"
        with open(args.out_file, "w", encoding="utf-8") as f:
            f.write(spec + "\n")
        sys.exit(0)
    sys.exit(1)


if __name__ == "__main__":
    main()
