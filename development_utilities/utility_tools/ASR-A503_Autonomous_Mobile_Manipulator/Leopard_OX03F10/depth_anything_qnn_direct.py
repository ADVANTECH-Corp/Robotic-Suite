#!/usr/bin/env python3
import os
import re
import sys
import glob
import time
import hashlib
import ctypes
import argparse
import subprocess

os.environ.setdefault("QT_QPA_PLATFORM", "xcb")

import numpy as np
import cv2
import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst

# ================= 參數設定 =================
DEMO_DIR = os.path.expanduser(os.environ.get("DEMO_DIR", "~/asr_a503_demo"))
BACKEND_PATH = "/usr/lib/libQnnHtp.so"
SYSTEM_LIB_PATH = "/usr/lib/libQnnSystem.so"
DEFAULT_CAMERA_ID = 3

# 顯示視窗與子母畫面 (PiP) 設定
DISPLAY_W = 640
DISPLAY_H = 360
PIP_SCALE = 0.30   # RGB 子母畫面佔主畫面寬高的比例 (0.30 -> 192x108)
PIP_MARGIN = 10    # 子母畫面距離右下角邊緣的像素間距

def resolve_default_model():
    for path in (
        os.path.join(DEMO_DIR, "depth_anything_qnn_direct", "Depth-Anything-V2.bin"),
        os.path.join(DEMO_DIR, "Depth-Anything-V2.bin"),
        "/opt/model/Depth-Anything-V2.bin",
    ):
        if os.path.isfile(path):
            return path
    return os.path.join(DEMO_DIR, "depth_anything_qnn_direct", "Depth-Anything-V2.bin")

def build_pipeline(camera_id):
    return f"""
qtiqmmfsrc camera={camera_id}
! video/x-raw,format=NV12,width=640,height=360,framerate=15/1
! videoflip method=counterclockwise
! videoconvert
! video/x-raw,format=BGR
! appsink name=sink emit-signals=false drop=true max-buffers=1
"""

def parse_args():
    argv = list(sys.argv[1:])
    if len(argv) >= 2 and argv[0] == "camera":
        argv[0] = "--camera"
    parser = argparse.ArgumentParser(description="GMSL Depth Anything V2 QNN HTP inference on ASR-A503")
    parser.add_argument("-c", "--camera", type=int, default=DEFAULT_CAMERA_ID, help="qtiqmmfsrc camera index (default: 3)")
    parser.add_argument("-m", "--model", type=str, default=None, help="Path to Depth-Anything-V2.bin (default: search ~/asr_a503_demo)")
    return parser.parse_args(argv)

# QNN DataType 常數 (對應 QnnTypes.h)
QNN_DATATYPE_INT_8 = 0x0008
QNN_DATATYPE_INT_16 = 0x0016
QNN_DATATYPE_INT_32 = 0x0032
QNN_DATATYPE_UINT_8 = 0x0108
QNN_DATATYPE_UINT_16 = 0x0116
QNN_DATATYPE_FLOAT_16 = 0x0216
QNN_DATATYPE_FLOAT_32 = 0x0232
QNN_DATATYPE_SFIXED_POINT_8 = 0x0308
QNN_DATATYPE_SFIXED_POINT_16 = 0x0316
QNN_DATATYPE_UFIXED_POINT_8 = 0x0408
QNN_DATATYPE_UFIXED_POINT_16 = 0x0416

# ================= C++ QNN Bridge 模板 =================
QNN_BRIDGE_TEMPLATE = r"""
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <dlfcn.h>
#include <fstream>
#include <string>
#include <vector>

#include "QnnCommon.h"
#include "QnnInterface.h"
#include "QnnTypes.h"

#if __has_include("System/QnnSystemInterface.h")
#include "System/QnnSystemInterface.h"
#include "System/QnnSystemContext.h"
#else
#include "QnnSystemInterface.h"
#include "QnnSystemContext.h"
#endif

struct TensorMeta {
    uint32_t dtype;
    float scale;
    int32_t offset;
    uint32_t rank;
    uint32_t dims[8];
    uint32_t byte_size;
};

struct QnnRunner {
    void* backend_lib = nullptr;
    void* system_lib = nullptr;
    QNN_INTERFACE_VER_TYPE qnn_iface{};
    Qnn_BackendHandle_t backend = nullptr;
    Qnn_DeviceHandle_t device = nullptr;
    Qnn_ContextHandle_t context = nullptr;
    Qnn_GraphHandle_t graph = nullptr;

    std::string graph_name;
    std::string in_name;
    std::string out_name;
    std::vector<uint32_t> in_dims_vec;
    std::vector<uint32_t> out_dims_vec;

    Qnn_Tensor_t in_tensor{};
    Qnn_Tensor_t out_tensor{};
    TensorMeta in_meta{};
    TensorMeta out_meta{};
};

static uint32_t dtype_bytes(uint32_t dt) {
    switch (dt) {
        case 0x0008: case 0x0108: case 0x0308: case 0x0408: case 0x0508: return 1;
        case 0x0016: case 0x0116: case 0x0216: case 0x0316: case 0x0416: return 2;
        case 0x0032: case 0x0132: case 0x0232: case 0x0332: case 0x0432: return 4;
        case 0x0064: case 0x0164: return 8;
        default: return 4;
    }
}

static void extract_tensor_meta(const Qnn_Tensor_t& src, Qnn_Tensor_t& dst,
                                std::string& name_store, std::vector<uint32_t>& dims_store,
                                TensorMeta& meta) {
    std::memset(&dst, 0, sizeof(Qnn_Tensor_t));
    dst.version = src.version;

    uint32_t rank = 0;
    const uint32_t* dims = nullptr;
    const char* name = nullptr;
    uint32_t dt = 0;
    Qnn_QuantizeParams_t qp{};

    if (src.version == QNN_TENSOR_VERSION_1) {
        dst.v1 = src.v1;
        rank = src.v1.rank;
        dims = src.v1.dimensions;
        name = src.v1.name;
        dt = (uint32_t)src.v1.dataType;
        qp = src.v1.quantizeParams;
    } else if (src.version == QNN_TENSOR_VERSION_2) {
        dst.v2 = src.v2;
        rank = src.v2.rank;
        dims = src.v2.dimensions;
        name = src.v2.name;
        dt = (uint32_t)src.v2.dataType;
        qp = src.v2.quantizeParams;
    } else {
        std::fprintf(stderr, "[QNN] Unsupported Qnn_Tensor version: %u\n", (uint32_t)src.version);
    }

    name_store = name ? name : "";
    if (dims && rank > 0) {
        dims_store.assign(dims, dims + rank);
    }

    if (dst.version == QNN_TENSOR_VERSION_1) {
        dst.v1.name = name_store.c_str();
        dst.v1.dimensions = dims_store.data();
        dst.v1.memType = QNN_TENSORMEMTYPE_RAW;
    } else if (dst.version == QNN_TENSOR_VERSION_2) {
        dst.v2.name = name_store.c_str();
        dst.v2.dimensions = dims_store.data();
        dst.v2.memType = QNN_TENSORMEMTYPE_RAW;
    }

    meta.dtype = dt;
    meta.scale = qp.scaleOffsetEncoding.scale;
    meta.offset = qp.scaleOffsetEncoding.offset;
    meta.rank = rank;
    uint32_t elem_count = 1;
    for (uint32_t i = 0; i < rank && i < 8; ++i) {
        meta.dims[i] = dims[i];
        elem_count *= dims[i];
    }
    meta.byte_size = elem_count * dtype_bytes(dt);
}

static void bind_tensor_buffer(Qnn_Tensor_t& t, void* buf, uint32_t size) {
    if (t.version == QNN_TENSOR_VERSION_1) {
        t.v1.memType = QNN_TENSORMEMTYPE_RAW;
        t.v1.clientBuf.data = buf;
        t.v1.clientBuf.dataSize = size;
    } else if (t.version == QNN_TENSOR_VERSION_2) {
        t.v2.memType = QNN_TENSORMEMTYPE_RAW;
        t.v2.clientBuf.data = buf;
        t.v2.clientBuf.dataSize = size;
    }
}

extern "C" {

void* qnn_init(const char* model_path, const char* backend_path, const char* sys_lib_path,
               TensorMeta* out_in_meta, TensorMeta* out_out_meta) {
    std::ifstream ifs(model_path, std::ios::binary | std::ios::ate);
    if (!ifs.is_open()) {
        std::fprintf(stderr, "[QNN] Cannot open model: %s\n", model_path);
        return nullptr;
    }
    size_t bin_size = static_cast<size_t>(ifs.tellg());
    ifs.seekg(0, std::ios::beg);
    std::vector<uint8_t> bin_buf(bin_size);
    if (!ifs.read(reinterpret_cast<char*>(bin_buf.data()), bin_size)) {
        std::fprintf(stderr, "[QNN] Failed reading model binary\n");
        return nullptr;
    }

    auto* runner = new QnnRunner();

    // 1. 透過 libQnnSystem.so 解析 Context Binary 內的 Graph 與 Tensor 規格
    runner->system_lib = dlopen(sys_lib_path, RTLD_NOW | RTLD_LOCAL);
    if (!runner->system_lib) {
        std::fprintf(stderr, "[QNN] dlopen system lib failed: %s\n", dlerror());
        delete runner;
        return nullptr;
    }
    typedef Qnn_ErrorHandle_t (*SysGetProvidersFn)(const QnnSystemInterface_t***, uint32_t*);
    auto sys_get_providers = reinterpret_cast<SysGetProvidersFn>(
        dlsym(runner->system_lib, "QnnSystemInterface_getProviders"));
    if (!sys_get_providers) {
        std::fprintf(stderr, "[QNN] dlsym QnnSystemInterface_getProviders failed\n");
        delete runner;
        return nullptr;
    }

    const QnnSystemInterface_t** sys_providers = nullptr;
    uint32_t num_sys = 0;
    if (sys_get_providers(&sys_providers, &num_sys) != QNN_SUCCESS || num_sys == 0) {
        std::fprintf(stderr, "[QNN] QnnSystemInterface_getProviders failed\n");
        delete runner;
        return nullptr;
    }
    auto sys_iface = sys_providers[0]->QNN_SYSTEM_INTERFACE_VER_NAME;

    QnnSystemContext_Handle_t sys_ctx = nullptr;
    if (sys_iface.systemContextCreate(&sys_ctx) != QNN_SUCCESS) {
        std::fprintf(stderr, "[QNN] systemContextCreate failed\n");
        delete runner;
        return nullptr;
    }

    const QnnSystemContext_BinaryInfo_t* bin_info = nullptr;
    Qnn_ContextBinarySize_t bin_info_size = 0;
    if (sys_iface.systemContextGetBinaryInfo(sys_ctx, bin_buf.data(), bin_buf.size(),
                                             &bin_info, &bin_info_size) != QNN_SUCCESS || !bin_info) {
        std::fprintf(stderr, "[QNN] systemContextGetBinaryInfo failed\n");
        sys_iface.systemContextFree(sys_ctx);
        delete runner;
        return nullptr;
    }

    uint32_t num_graphs = 0;
    QnnSystemContext_GraphInfo_t* graphs = nullptr;
    switch (bin_info->version) {
__BIN_INFO_CASES__
        default:
            std::fprintf(stderr, "[QNN] Unknown BinaryInfo version: %u\n", (uint32_t)bin_info->version);
            break;
    }

    if (num_graphs == 0 || !graphs) {
        std::fprintf(stderr, "[QNN] No graphs found in binary (bin_info->version=%u, num_graphs=%u)\n",
                     (uint32_t)bin_info->version, num_graphs);
        sys_iface.systemContextFree(sys_ctx);
        delete runner;
        return nullptr;
    }

    switch (graphs[0].version) {
__GRAPH_INFO_CASES__
        default:
            std::fprintf(stderr, "[QNN] Unknown GraphInfo version: %u\n", (uint32_t)graphs[0].version);
            break;
    }
    sys_iface.systemContextFree(sys_ctx);

    if (runner->graph_name.empty() || runner->in_meta.rank == 0 || runner->out_meta.rank == 0) {
        std::fprintf(stderr, "[QNN] Failed to extract valid graph/tensor metadata\n");
        delete runner;
        return nullptr;
    }

    // 2. 載入 libQnnHtp.so 並建立 Context / Graph
    runner->backend_lib = dlopen(backend_path, RTLD_NOW | RTLD_LOCAL);
    if (!runner->backend_lib) {
        std::fprintf(stderr, "[QNN] dlopen backend failed: %s\n", dlerror());
        delete runner;
        return nullptr;
    }
    typedef Qnn_ErrorHandle_t (*GetProvidersFn)(const QnnInterface_t***, uint32_t*);
    auto get_providers = reinterpret_cast<GetProvidersFn>(
        dlsym(runner->backend_lib, "QnnInterface_getProviders"));
    const QnnInterface_t** providers = nullptr;
    uint32_t num_providers = 0;
    if (!get_providers || get_providers(&providers, &num_providers) != QNN_SUCCESS || num_providers == 0) {
        std::fprintf(stderr, "[QNN] QnnInterface_getProviders failed\n");
        delete runner;
        return nullptr;
    }
    runner->qnn_iface = providers[0]->QNN_INTERFACE_VER_NAME;

    if (runner->qnn_iface.backendCreate(nullptr, nullptr, &runner->backend) != QNN_SUCCESS) {
        std::fprintf(stderr, "[QNN] backendCreate failed\n");
        delete runner;
        return nullptr;
    }
    if (runner->qnn_iface.deviceCreate) {
        Qnn_ErrorHandle_t derr = runner->qnn_iface.deviceCreate(nullptr, nullptr, &runner->device);
        if (derr != QNN_SUCCESS && derr != QNN_COMMON_ERROR_NOT_SUPPORTED) {
            runner->device = nullptr;
        }
    }
    if (runner->qnn_iface.contextCreateFromBinary(
            runner->backend, runner->device, nullptr,
            bin_buf.data(), bin_buf.size(), &runner->context, nullptr) != QNN_SUCCESS) {
        std::fprintf(stderr, "[QNN] contextCreateFromBinary failed\n");
        delete runner;
        return nullptr;
    }
    if (runner->qnn_iface.graphRetrieve(runner->context, runner->graph_name.c_str(), &runner->graph) != QNN_SUCCESS) {
        std::fprintf(stderr, "[QNN] graphRetrieve failed for %s\n", runner->graph_name.c_str());
        delete runner;
        return nullptr;
    }

    *out_in_meta = runner->in_meta;
    *out_out_meta = runner->out_meta;
    return runner;
}

int qnn_execute(void* handle, void* in_buf, uint32_t in_size, void* out_buf, uint32_t out_size) {
    auto* runner = static_cast<QnnRunner*>(handle);
    bind_tensor_buffer(runner->in_tensor, in_buf, in_size);
    bind_tensor_buffer(runner->out_tensor, out_buf, out_size);
    Qnn_ErrorHandle_t err = runner->qnn_iface.graphExecute(
        runner->graph, &runner->in_tensor, 1, &runner->out_tensor, 1, nullptr, nullptr);
    return (err == QNN_SUCCESS) ? 0 : static_cast<int>(err);
}

void qnn_destroy(void* handle) {
    auto* runner = static_cast<QnnRunner*>(handle);
    if (!runner) return;
    if (runner->context && runner->qnn_iface.contextFree) runner->qnn_iface.contextFree(runner->context, nullptr);
    if (runner->device && runner->qnn_iface.deviceFree) runner->qnn_iface.deviceFree(runner->device);
    if (runner->backend && runner->qnn_iface.backendFree) runner->qnn_iface.backendFree(runner->backend);
    if (runner->backend_lib) dlclose(runner->backend_lib);
    if (runner->system_lib) dlclose(runner->system_lib);
    delete runner;
}

} // extern "C"
"""


class TensorMeta(ctypes.Structure):
    _fields_ = [
        ("dtype", ctypes.c_uint32),
        ("scale", ctypes.c_float),
        ("offset", ctypes.c_int32),
        ("rank", ctypes.c_uint32),
        ("dims", ctypes.c_uint32 * 8),
        ("byte_size", ctypes.c_uint32),
    ]


def make_window_borderless(win_name, width, height):
    """透過 X11 _MOTIF_WM_HINTS 移除系統上方標題列與視窗邊框"""
    try:
        x11 = ctypes.CDLL("libX11.so.6")
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x11.XDefaultRootWindow.restype = ctypes.c_ulong
        x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        x11.XInternAtom.restype = ctypes.c_ulong
        x11.XQueryTree.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)), ctypes.POINTER(ctypes.c_uint),
        ]
        x11.XQueryTree.restype = ctypes.c_int
        x11.XFetchName.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_char_p)]
        x11.XFetchName.restype = ctypes.c_int
        x11.XFree.argtypes = [ctypes.c_void_p]
        x11.XChangeProperty.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong,
            ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int,
        ]
        x11.XResizeWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_uint, ctypes.c_uint]
        x11.XFlush.argtypes = [ctypes.c_void_p]
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]

        disp = x11.XOpenDisplay(None)
        if not disp:
            return False

        target_bytes = win_name.encode("utf-8")

        def find_win(win_id):
            name_ptr = ctypes.c_char_p()
            if x11.XFetchName(disp, win_id, ctypes.byref(name_ptr)) and name_ptr.value:
                matched = name_ptr.value == target_bytes
                x11.XFree(name_ptr)
                if matched:
                    return win_id
            root_ret = ctypes.c_ulong()
            parent_ret = ctypes.c_ulong()
            children = ctypes.POINTER(ctypes.c_ulong)()
            nchildren = ctypes.c_uint()
            if x11.XQueryTree(
                disp, win_id, ctypes.byref(root_ret), ctypes.byref(parent_ret),
                ctypes.byref(children), ctypes.byref(nchildren)
            ):
                found = 0
                for i in range(nchildren.value):
                    found = find_win(children[i])
                    if found:
                        break
                if children:
                    x11.XFree(children)
                return found
            return 0

        target_win = find_win(x11.XDefaultRootWindow(disp))
        if target_win:
            motif_atom = x11.XInternAtom(disp, b"_MOTIF_WM_HINTS", 0)
            # flags=2 (MWM_HINTS_DECORATIONS), decorations=0 (隱藏上下邊框與標題列)
            hints = (ctypes.c_ulong * 5)(2, 0, 0, 0, 0)
            x11.XChangeProperty(
                disp, target_win, motif_atom, motif_atom,
                32, 0, ctypes.cast(hints, ctypes.c_void_p), 5
            )
            x11.XResizeWindow(disp, target_win, width, height)
            x11.XFlush(disp)
            x11.XCloseDisplay(disp)
            return True

        x11.XCloseDisplay(disp)
    except Exception:
        pass
    return False


def find_qnn_include_dir():
    candidates = [
        "/usr/include/QNN",
        "/usr/include/qnn",
        "/usr/local/include/QNN",
    ]
    if os.environ.get("QNN_SDK_ROOT"):
        candidates.insert(0, os.path.join(os.environ["QNN_SDK_ROOT"], "include", "QNN"))
    candidates.extend(glob.glob("/opt/qcom/**/include/QNN", recursive=True))

    for path in candidates:
        if os.path.isfile(os.path.join(path, "QnnInterface.h")):
            return path
    return None


def generate_bridge_cpp(inc_dir):
    sys_ctx_header = os.path.join(inc_dir, "System", "QnnSystemContext.h")
    if not os.path.isfile(sys_ctx_header):
        sys_ctx_header = os.path.join(inc_dir, "QnnSystemContext.h")

    bin_versions = ["1", "2"]
    graph_versions = ["1"]
    if os.path.isfile(sys_ctx_header):
        with open(sys_ctx_header, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
        found_bin = sorted(
            set(re.findall(r"QNN_SYSTEM_CONTEXT_BINARY_INFO_VERSION_(\d+)", content)),
            key=int,
        )
        found_graph = sorted(
            set(re.findall(r"QNN_SYSTEM_CONTEXT_GRAPH_INFO_VERSION_(\d+)", content)),
            key=int,
        )
        if found_bin:
            bin_versions = found_bin
        if found_graph:
            graph_versions = found_graph

    bin_cases = "\n".join(
        f"        case QNN_SYSTEM_CONTEXT_BINARY_INFO_VERSION_{v}:\n"
        f"            num_graphs = bin_info->contextBinaryInfoV{v}.numGraphs;\n"
        f"            graphs = bin_info->contextBinaryInfoV{v}.graphs;\n"
        f"            break;"
        for v in bin_versions
    )

    graph_cases = "\n".join(
        f"        case QNN_SYSTEM_CONTEXT_GRAPH_INFO_VERSION_{v}: {{\n"
        f"            const auto& g = graphs[0].graphInfoV{v};\n"
        f"            runner->graph_name = g.graphName ? g.graphName : \"\";\n"
        f"            if (g.numGraphInputs > 0 && g.graphInputs) {{\n"
        f"                extract_tensor_meta(g.graphInputs[0], runner->in_tensor, runner->in_name, runner->in_dims_vec, runner->in_meta);\n"
        f"            }}\n"
        f"            if (g.numGraphOutputs > 0 && g.graphOutputs) {{\n"
        f"                extract_tensor_meta(g.graphOutputs[0], runner->out_tensor, runner->out_name, runner->out_dims_vec, runner->out_meta);\n"
        f"            }}\n"
        f"            break;\n"
        f"        }}"
        for v in graph_versions
    )

    cpp_code = QNN_BRIDGE_TEMPLATE.replace("__BIN_INFO_CASES__", bin_cases)
    cpp_code = cpp_code.replace("__GRAPH_INFO_CASES__", graph_cases)
    return cpp_code


def build_or_load_bridge():
    inc_dir = find_qnn_include_dir()
    if not inc_dir:
        raise RuntimeError(
            "找不到 QNN C++ Header (QnnInterface.h)。請確認 /usr/include/QNN 是否存在。"
        )

    cpp_code = generate_bridge_cpp(inc_dir)
    code_hash = hashlib.sha256(cpp_code.encode("utf-8")).hexdigest()[:10]
    bridge_so_path = f"/tmp/libqnn_depth_bridge_{code_hash}.so"

    if not os.path.exists(bridge_so_path):
        cpp_path = f"/tmp/qnn_depth_bridge_{code_hash}.cpp"
        with open(cpp_path, "w", encoding="utf-8") as f:
            f.write(cpp_code)

        cmd = [
            "g++", "-O3", "-shared", "-fPIC",
            f"-I{inc_dir}",
            cpp_path,
            "-o", bridge_so_path,
            "-ldl",
        ]
        print(f"[INFO] 正在編譯 QNN HTP Bridge: {' '.join(cmd)}")
        subprocess.run(cmd, check=True)

    lib = ctypes.CDLL(bridge_so_path)
    lib.qnn_init.argtypes = [
        ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p,
        ctypes.POINTER(TensorMeta), ctypes.POINTER(TensorMeta),
    ]
    lib.qnn_init.restype = ctypes.c_void_p

    lib.qnn_execute.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_uint32,
        ctypes.c_void_p, ctypes.c_uint32,
    ]
    lib.qnn_execute.restype = ctypes.c_int

    lib.qnn_destroy.argtypes = [ctypes.c_void_p]
    lib.qnn_destroy.restype = None
    return lib


class DirectQnnDepthEstimator:
    def __init__(self, model_path, backend_path, sys_lib_path):
        self.lib = build_or_load_bridge()
        self.in_meta = TensorMeta()
        self.out_meta = TensorMeta()

        self.handle = self.lib.qnn_init(
            model_path.encode("utf-8"),
            backend_path.encode("utf-8"),
            sys_lib_path.encode("utf-8"),
            ctypes.byref(self.in_meta),
            ctypes.byref(self.out_meta),
        )
        if not self.handle:
            raise RuntimeError("QNN HTP 模型初始化失敗，請確認模型路徑與 HTP 權限。")

        self.in_dims = tuple(self.in_meta.dims[: self.in_meta.rank])
        self.out_dims = tuple(self.out_meta.dims[: self.out_meta.rank])
        print(
            f"[INFO] QNN 模型載入成功 | Input: {self.in_dims} (dtype=0x{self.in_meta.dtype:04x}, "
            f"scale={self.in_meta.scale:.6f}, offset={self.in_meta.offset}) | "
            f"Output: {self.out_dims} (dtype=0x{self.out_meta.dtype:04x})"
        )

        # 判斷 NHWC (1, H, W, 3) 或 NCHW (1, 3, H, W)
        if len(self.in_dims) == 4 and self.in_dims[-1] == 3:
            self.is_nchw = False
            self.in_h, self.in_w = self.in_dims[1], self.in_dims[2]
        elif len(self.in_dims) == 4 and self.in_dims[1] == 3:
            self.is_nchw = True
            self.in_h, self.in_w = self.in_dims[2], self.in_dims[3]
        else:
            raise ValueError(f"非預期的輸入維度: {self.in_dims}")

        self.in_np_dtype = self._map_np_dtype(self.in_meta.dtype)
        self.out_np_dtype = self._map_np_dtype(self.out_meta.dtype)

        self.in_buffer = np.zeros(self.in_dims, dtype=self.in_np_dtype)
        self.out_buffer = np.zeros(self.out_dims, dtype=self.out_np_dtype)

    @staticmethod
    def _map_np_dtype(qnn_dt):
        mapping = {
            QNN_DATATYPE_FLOAT_32: np.float32,
            QNN_DATATYPE_FLOAT_16: np.float16,
            QNN_DATATYPE_UINT_8: np.uint8,
            QNN_DATATYPE_UFIXED_POINT_8: np.uint8,
            QNN_DATATYPE_INT_8: np.int8,
            QNN_DATATYPE_SFIXED_POINT_8: np.int8,
            QNN_DATATYPE_UINT_16: np.uint16,
            QNN_DATATYPE_UFIXED_POINT_16: np.uint16,
            QNN_DATATYPE_INT_16: np.int16,
            QNN_DATATYPE_SFIXED_POINT_16: np.int16,
            QNN_DATATYPE_INT_32: np.int32,
        }
        if qnn_dt not in mapping:
            raise ValueError(f"不支援的 QNN DataType: 0x{qnn_dt:04x}")
        return mapping[qnn_dt]

    def infer(self, frame_bgr):
        rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
        resized = cv2.resize(rgb, (self.in_w, self.in_h), interpolation=cv2.INTER_LINEAR)

        if self.in_meta.dtype == QNN_DATATYPE_FLOAT_32:
            arr = resized.astype(np.float32) / 255.0
        elif self.in_meta.dtype in (QNN_DATATYPE_UFIXED_POINT_8, QNN_DATATYPE_UFIXED_POINT_16):
            scale = self.in_meta.scale if self.in_meta.scale > 0 else (1.0 / 255.0)
            info = np.iinfo(self.in_np_dtype)
            arr = np.clip(
                np.round((resized.astype(np.float32) / 255.0) / scale + self.in_meta.offset),
                info.min,
                info.max,
            ).astype(self.in_np_dtype)
        else:
            arr = resized.astype(self.in_np_dtype)

        if self.is_nchw:
            arr = np.transpose(arr, (2, 0, 1))

        np.copyto(self.in_buffer, np.expand_dims(arr, axis=0))

        ret = self.lib.qnn_execute(
            self.handle,
            self.in_buffer.ctypes.data_as(ctypes.c_void_p),
            self.in_meta.byte_size,
            self.out_buffer.ctypes.data_as(ctypes.c_void_p),
            self.out_meta.byte_size,
        )
        if ret != 0:
            raise RuntimeError(f"qnn_execute 失敗，錯誤碼: {ret}")

        depth = np.squeeze(self.out_buffer).astype(np.float32)
        if self.out_meta.dtype in (
            QNN_DATATYPE_UFIXED_POINT_8,
            QNN_DATATYPE_UFIXED_POINT_16,
            QNN_DATATYPE_SFIXED_POINT_8,
            QNN_DATATYPE_SFIXED_POINT_16,
        ) and self.out_meta.scale > 0:
            depth = (depth - self.out_meta.offset) * self.out_meta.scale

        d_min, d_max = float(depth.min()), float(depth.max())
        if d_max - d_min > 1e-6:
            depth_norm = ((depth - d_min) / (d_max - d_min) * 255.0).astype(np.uint8)
        else:
            depth_norm = np.zeros_like(depth, dtype=np.uint8)

        return cv2.applyColorMap(depth_norm, cv2.COLORMAP_INFERNO)

    def close(self):
        if getattr(self, "handle", None):
            self.lib.qnn_destroy(self.handle)
            self.handle = None


def main():
    args = parse_args()
    camera_id = args.camera
    model_path = os.path.expanduser(args.model) if args.model else resolve_default_model()

    if "DISPLAY" not in os.environ and "WAYLAND_DISPLAY" not in os.environ:
        os.environ["DISPLAY"] = ":0"

    # 確保 DSP skel 搜索路徑完整
    dsp_dirs = [d for d in ("/usr/lib/dsp/cdsp", "/usr/lib/dsp/cdsp1", "/usr/lib/rfsa/adsp") if os.path.isdir(d)]
    if dsp_dirs:
        cur_adsp = os.environ.get("ADSP_LIBRARY_PATH", "")
        os.environ["ADSP_LIBRARY_PATH"] = ";".join(dsp_dirs + ([cur_adsp] if cur_adsp else []))

    print(f"[INFO] Camera : qtiqmmfsrc camera={camera_id}")
    print(f"[INFO] Model  : {model_path}")
    estimator = DirectQnnDepthEstimator(model_path, BACKEND_PATH, SYSTEM_LIB_PATH)

    Gst.init(None)
    pipeline = Gst.parse_launch(build_pipeline(camera_id))
    appsink = pipeline.get_by_name("sink")

    ret = pipeline.set_state(Gst.State.PLAYING)
    if ret == Gst.StateChangeReturn.FAILURE:
        estimator.close()
        raise RuntimeError(f"GStreamer Pipeline 啟動失敗，請檢查 camera={camera_id} 是否被其他程式佔用。")

    win_name = "Leopard OX03F10 Depth Anything V2"
    # WINDOW_GUI_NORMAL 關閉 OpenCV 內建的上下工具列與座標狀態列
    cv2.namedWindow(win_name, cv2.WINDOW_NORMAL | cv2.WINDOW_GUI_NORMAL)
    cv2.resizeWindow(win_name, DISPLAY_W, DISPLAY_H)

    # 預先計算子母畫面 (PiP) 右下角座標
    pip_w = int(DISPLAY_W * PIP_SCALE)
    pip_h = int(DISPLAY_H * PIP_SCALE)
    x2 = DISPLAY_W - PIP_MARGIN
    y2 = DISPLAY_H - PIP_MARGIN
    x1 = x2 - pip_w
    y1 = y2 - pip_h

    print(f"[INFO] 開始即時深度推論 ({DISPLAY_W}x{DISPLAY_H} 無邊框模式)，按 'q' 或 ESC 結束...")
    fps_smooth = 0.0
    prev_time = time.perf_counter()
    borderless_applied = False

    try:
        while True:
            sample = appsink.emit("try-pull-sample", 500 * Gst.MSECOND)
            if sample is None:
                continue

            buf = sample.get_buffer()
            caps = sample.get_caps()
            struct = caps.get_structure(0)
            width = struct.get_value("width")
            height = struct.get_value("height")

            ok, map_info = buf.map(Gst.MapFlags.READ)
            if not ok:
                continue

            try:
                stride = map_info.size // height
                frame_bgr = np.ndarray(
                    shape=(height, width, 3),
                    dtype=np.uint8,
                    buffer=map_info.data,
                    strides=(stride, 3, 1),
                ).copy()
            finally:
                buf.unmap(map_info)

            t0 = time.perf_counter()
            depth_color = estimator.infer(frame_bgr)
            infer_ms = (time.perf_counter() - t0) * 1000.0

            # 1. 深度圖作為 640x360 主畫面
            canvas = cv2.resize(depth_color, (DISPLAY_W, DISPLAY_H), interpolation=cv2.INTER_LINEAR)

            # 2. 原始 RGB 縮放並疊加至右下角 (子母畫面)
            pip_rgb = cv2.resize(frame_bgr, (pip_w, pip_h), interpolation=cv2.INTER_LINEAR)
            canvas[y1:y2, x1:x2] = pip_rgb
            cv2.rectangle(canvas, (x1 - 1, y1 - 1), (x2, y2), (255, 255, 255), 2)

            now = time.perf_counter()
            inst_fps = 1.0 / max(now - prev_time, 1e-6)
            fps_smooth = inst_fps if fps_smooth == 0.0 else (0.85 * fps_smooth + 0.15 * inst_fps)
            prev_time = now

            cv2.putText(
                canvas,
                f"Leopard OX03F10 Depth Anything V2 | FPS: {fps_smooth:.1f} | Infer: {infer_ms:.1f} ms",
                (10, 24),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                (0, 255, 0),
                2,
                cv2.LINE_AA,
            )

            cv2.imshow(win_name, canvas)
            key = cv2.waitKey(1) & 0xFF

            # 視窗映射完成後移除 Ubuntu 視窗管理器的上方標題列
            if not borderless_applied:
                borderless_applied = make_window_borderless(win_name, DISPLAY_W, DISPLAY_H)

            if key in (ord("q"), 27):
                break
    finally:
        pipeline.set_state(Gst.State.NULL)
        estimator.close()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
