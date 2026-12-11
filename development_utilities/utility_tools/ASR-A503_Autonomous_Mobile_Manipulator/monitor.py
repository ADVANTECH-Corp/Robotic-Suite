import tkinter as tk
from tkinter import ttk
import psutil
import os
import subprocess
import threading

class SystemMonitor:
    def __init__(self, root):
        self.root = root
        self.root.title("System Resource Monitor (IQ9 NPU)")
        self.root.geometry("580x430")
        self.root.configure(padx=25, pady=25)
        
        # ================= 顏色與樣式設定 (Dark Theme) =================
        self.bg_color = "#1e1e1e"      # 視窗背景: 深灰
        self.card_bg = "#2d2d2d"       # 進度條軌道底色
        self.text_color = "#d4d4d4"    # 文字顏色: 柔和淺灰
        self.accent_color = "#007acc"  # 進度條填滿顏色 (科技藍)
        self.muted_color = "#858585"   # 提示字元顏色
        
        self.root.configure(bg=self.bg_color)

        # 字體樣式
        title_font = ("Helvetica", 16, "bold")
        self.label_font = ("Helvetica", 11)
        self.value_font = ("Helvetica", 11, "bold")

        # 標題
        title_label = tk.Label(root, text="SYSTEM RESOURCE MONITOR", font=title_font, bg=self.bg_color, fg="#ffffff")
        title_label.pack(pady=(0, 20))

        # ================= CPU 區塊 =================
        cpu_frame = self.create_canvas_progress_frame("CPU Usage:", "0%")
        self.cpu_canvas = cpu_frame['canvas']
        self.cpu_rect = cpu_frame['rect']
        self.cpu_label = cpu_frame['label']

        # ================= CPU 溫度區塊 =================
        temp_frame = self.create_info_frame("CPU Temperature:")
        self.temp_label = temp_frame['label']

        # ================= Memory 區塊 =================
        mem_frame = self.create_canvas_progress_frame("Memory (RAM):", "0%")
        self.mem_canvas = mem_frame['canvas']
        self.mem_rect = mem_frame['rect']
        self.mem_label = mem_frame['label']

        # ================= NPU 區塊 =================
        npu_frame = self.create_canvas_progress_frame("NPU Usage:", "Connecting...")
        self.npu_canvas = npu_frame['canvas']
        self.npu_rect = npu_frame['rect']
        self.npu_label = npu_frame['label']

        # 用來儲存最新的 NPU Q6 數值
        self.current_npu_val = None

        # 啟動 NPU 背景監控執行緒
        self.npu_thread = threading.Thread(target=self._monitor_npu_background, daemon=True)
        self.npu_thread.start()

        # 啟動 UI 更新迴圈
        self.update_stats()

    def create_canvas_progress_frame(self, title_text, initial_val_text):
        """使用 Canvas 自製高穩定度進度條，徹底解決 Linux 填滿區塊消失的問題"""
        frame = tk.Frame(self.root, bg=self.bg_color)
        frame.pack(fill='x', pady=8)
        
        lbl = tk.Label(frame, text=title_text, font=self.label_font, bg=self.bg_color, fg=self.text_color, width=16, anchor='w')
        lbl.pack(side='left')
        
        # 建立畫布作為進度條底座 (寬 240, 高 16)
        canvas = tk.Canvas(frame, width=240, height=16, bg=self.card_bg, highlightthickness=0)
        canvas.pack(side='left', padx=10)
        
        # 畫出填滿的進度區塊 (初始寬度為 0)
        rect = canvas.create_rectangle(0, 0, 0, 16, fill=self.accent_color, width=0)
        
        val_lbl = tk.Label(frame, text=initial_val_text, font=self.value_font, bg=self.bg_color, fg="#4ec9b0", width=14, anchor='w')
        val_lbl.pack(side='left')
        
        return {'canvas': canvas, 'rect': rect, 'label': val_lbl}

    def update_canvas_progress(self, canvas, rect, percent):
        """更新 Canvas 進度條的填滿長度"""
        percent = max(0, min(100, percent)) # 限制在 0 ~ 100 之間
        fill_width = (percent / 100.0) * 240 # 240 為畫布總寬度
        canvas.coords(rect, 0, 0, fill_width, 16)

    def create_info_frame(self, title_text):
        """建立單純顯示數值的資訊列 (如溫度)"""
        frame = tk.Frame(self.root, bg=self.bg_color)
        frame.pack(fill='x', pady=8)
        
        lbl = tk.Label(frame, text=title_text, font=self.label_font, bg=self.bg_color, fg=self.text_color, width=16, anchor='w')
        lbl.pack(side='left')
        
        val_lbl = tk.Label(frame, text="-- °C", font=self.value_font, bg=self.bg_color, fg="#ce9178", width=14, anchor='w')
        val_lbl.pack(side='left', padx=10)
        
        return {'label': val_lbl}

    def get_cpu_temperature(self):
        """讀取 CPU 溫度"""
        try:
            temps = psutil.sensors_temperatures()
            if temps:
                for name in ['coretemp', 'cpu_thermal', 'acpitz', 'k10temp']:
                    if name in temps and len(temps[name]) > 0:
                        return f"{temps[name][0].current:.1f}"
            
            thermal_path = '/sys/class/thermal/thermal_zone0/temp'
            if os.path.exists(thermal_path):
                with open(thermal_path, 'r') as f:
                    return f"{int(f.read().strip()) / 1000.0:.1f}"
        except Exception:
            pass
        return "N/A"

    def _monitor_npu_background(self):
        """背景持續擷取 NPU Q6 數據，並自動忽略開機瞬間的尖峰值"""
        cmd = "sudo LD_LIBRARY_PATH=/vendor/lib64:/usr/lib:/usr/lib/aarch64-linux-gnu:. ./QcPerfCoreTest 2 100 100 1 | awk '/Q6 Utilization/ { count++; if(count % 10 == 1) { print $4; fflush(); } }'"
        target_dir = "/home/ubuntu/Desktop/libqcperf/build-linux-aarch64-release"
        
        print(f"[System Log] Switching to {target_dir} and starting NPU monitor...")
        
        while True:
            try:
                process = subprocess.Popen(
                    cmd,
                    shell=True,
                    cwd=target_dir, 
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, 
                    text=True
                )
                
                is_first_line = True
                
                for line in iter(process.stdout.readline, ''):
                    line = line.strip()
                    if line:
                        try:
                            val = float(line)
                            if is_first_line:
                                is_first_line = False
                                continue
                            self.current_npu_val = val
                        except ValueError:
                            print(f"[Subprocess Error] {line}")
                
                process.wait()
            except Exception as e:
                print(f"[Error] Exception in background thread: {e}")
            
            import time
            time.sleep(0.1)
        
    def update_stats(self):
        """定時更新 UI 畫面數據"""
        # 1. CPU 更新
        cpu_pct = psutil.cpu_percent(interval=None)
        self.update_canvas_progress(self.cpu_canvas, self.cpu_rect, cpu_pct)
        self.cpu_label.config(text=f"{cpu_pct:.1f}%")

        # 2. 溫度更新
        temp = self.get_cpu_temperature()
        if temp != "N/A":
            self.temp_label.config(text=f"{temp} °C")
        else:
            self.temp_label.config(text="N/A (No Permission)")

        # 3. 記憶體更新
        mem = psutil.virtual_memory()
        self.update_canvas_progress(self.mem_canvas, self.mem_rect, mem.percent)
        used_gb = mem.used / (1024**3)
        total_gb = mem.total / (1024**3)
        self.mem_label.config(text=f"{mem.percent}% ({used_gb:.1f}/{total_gb:.1f}GB)")

        # 4. NPU 更新
        if self.current_npu_val is not None:
            self.update_canvas_progress(self.npu_canvas, self.npu_rect, self.current_npu_val)
            self.npu_label.config(text=f"{self.current_npu_val:.2f}%", fg="#4ec9b0")
        else:
            self.update_canvas_progress(self.npu_canvas, self.npu_rect, 0)
            self.npu_label.config(text="Initializing...", fg=self.muted_color)

        # 每 1000 毫秒 (1秒) 重新呼叫一次
        self.root.after(1000, self.update_stats)

if __name__ == "__main__":
    psutil.cpu_percent()
    root = tk.Tk()
    app = SystemMonitor(root)
    root.mainloop()
